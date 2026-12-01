"""Paired comparison of bm25s and a sparse+dense hybrid.

By default (``qdrant_provider=None``), Qdrant is not contacted and the hybrid
arm fuses a bm25s ranking with an in-process hashed dense ranking through
equal-weight RRF, k=60. An opt-in ``RecallProvider`` may be passed via
``qdrant_provider`` to evaluate a live or fake Qdrant backend on the dense arm,
falling back cleanly to the in-process dense ranking if it is unavailable or
fails. Chinese text is cut with jieba before indexing. A sample smaller than
20 queries does not choose a replacement.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from memfw.note_keywords import plan_note_query, record_note_keywords
from memfw.ports import ProviderUnavailable, RecallBudget

_MIN_N = 20
_DENSE_DIM = 64
_Z = 1.959963984540054
_REASON_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True, slots=True)
class FabricatedDoc:
    doc_id: str
    text: str


@dataclass(frozen=True, slots=True)
class FabricatedQuery:
    text: str
    gold_id: str


def _clean_qdrant_reason(value: object, default: str) -> str:
    """Keep only fixed short reason codes matching ``[A-Za-z0-9_-]{1,64}``."""

    if isinstance(value, str) and _REASON_RE.fullmatch(value):
        return value
    return default


def _checked_timeout(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError("qdrant_timeout_seconds must be a positive finite number")
    return float(value)


def _extract_known_refs(candidates: object, known_ids: set[str], limit: int) -> list[str]:
    if isinstance(candidates, str | bytes | Mapping) or not isinstance(candidates, Iterable):
        raise TypeError("candidates must be an iterable")
    seen: set[str] = set()
    refs: list[str] = []
    for candidate in candidates:
        ref = getattr(candidate, "ref", None)
        if isinstance(ref, str) and ref in known_ids and ref not in seen:
            seen.add(ref)
            refs.append(ref)
            if len(refs) >= limit:
                break
    return refs


def _rrf_ids(lists: list[list[str]], *, k: int = 60, limit: int) -> list[str]:
    """Equal-weight reciprocal rank fusion. Same k and tie break as recall's fuse.

    This copy stays in retrieval so the read layer does not import ``memfw.recall``.
    """

    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    first_list: dict[str, int] = {}
    for order, ids in enumerate(lists):
        seen: set[str] = set()
        position = 0
        for memory_id in ids:
            if memory_id in seen:
                continue
            seen.add(memory_id)
            position += 1
            scores[memory_id] = scores.get(memory_id, 0.0) + 1.0 / (k + position)
            best_rank[memory_id] = min(best_rank.get(memory_id, position), position)
            first_list.setdefault(memory_id, order)
    ordered = sorted(
        scores,
        key=lambda memory_id: (
            -scores[memory_id],
            best_rank[memory_id],
            first_list[memory_id],
            memory_id,
        ),
    )
    return ordered[:limit]


def cut_chinese(text: str) -> list[str]:
    """Jieba tokens, dropping blanks. Raises if jieba cannot be imported."""

    import jieba

    jieba.setLogLevel(20)
    return [token for token in jieba.lcut(text) if token.strip()]


def _dense(tokens: Sequence[str]) -> list[float]:
    vector = [0.0] * _DENSE_DIM
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        bucket = digest[0] % _DENSE_DIM
        sign = 1.0 if digest[1] % 2 == 0 else -1.0
        vector[bucket] += sign
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _bm25_order(model: object, tokens: list[list[str]], query: list[str], limit: int) -> list[str]:
    import bm25s

    if not isinstance(model, bm25s.BM25):
        raise TypeError("model")
    found = model.retrieve([query], k=min(limit, len(tokens)), show_progress=False)
    positions = [int(index) for index in found.documents[0]]
    return [str(index) for index in positions]


def _bm25_positions(
    model: object, tokens: list[list[str]], query: list[str], limit: int
) -> tuple[list[str], list[str]]:
    """Return baseline raw indices and positive-score (> 0.0) indices from one retrieve."""

    import bm25s

    if not isinstance(model, bm25s.BM25):
        raise TypeError("model")
    found = model.retrieve([query], k=min(limit, len(tokens)), show_progress=False)
    raw = [str(int(index)) for index in found.documents[0]]
    scores = getattr(found, "scores", None)
    if scores is None:
        return raw, raw
    positive = [
        str(int(index))
        for index, score in zip(found.documents[0], scores[0], strict=True)
        if float(score) > 0.0
    ]
    return raw, positive


def _sparse_pass(
    model: object,
    ids: list[str],
    tokens: list[list[str]],
    queries: Sequence[FabricatedQuery],
    *,
    limit: int,
) -> tuple[list[list[str]], list[list[str]], list[float], list[bool], list[bool]]:
    bm25_ms: list[float] = []
    raw_hits: list[bool] = []
    pos_hits: list[bool] = []
    raw_lists: list[list[str]] = []
    pos_lists: list[list[str]] = []
    for item in queries:
        plan = plan_note_query(item.text)
        query_tokens = cut_chinese(plan.search_text)
        started = time.perf_counter()
        raw_positions, pos_positions = _bm25_positions(model, tokens, query_tokens, limit)
        bm25_ms.append((time.perf_counter() - started) * 1000.0)
        raw_ids = [ids[int(position)] for position in raw_positions]
        pos_ids = [ids[int(position)] for position in pos_positions]
        if plan.shadow_text:
            shadow_started = time.perf_counter()
            try:
                shadow_positions = _bm25_order(model, tokens, cut_chinese(plan.shadow_text), limit)
            except Exception:
                record_note_keywords("note_keywords_shadow_error")
            else:
                record_note_keywords(
                    "note_keywords_shadow",
                    primary_hits=len(raw_ids),
                    shadow_hits=len(shadow_positions),
                    elapsed_ms=int((time.perf_counter() - shadow_started) * 1000),
                )
        elif plan.reason:
            record_note_keywords(plan.reason)
        raw_lists.append(raw_ids)
        pos_lists.append(pos_ids)
        raw_hits.append(item.gold_id in raw_ids[:limit])
        pos_hits.append(item.gold_id in pos_ids[:limit])
    return raw_lists, pos_lists, bm25_ms, raw_hits, pos_hits


def _inprocess_dense_hybrid(
    docs: Sequence[FabricatedDoc],
    ids: list[str],
    tokens: list[list[str]],
    queries: Sequence[FabricatedQuery],
    sparse_lists: list[list[str]],
    *,
    limit: int,
) -> tuple[list[float], list[bool]]:
    dense_docs = [_dense(row) for row in tokens]
    hybrid_ms: list[float] = []
    hybrid_hit: list[bool] = []
    for item, sparse_ids in zip(queries, sparse_lists, strict=True):
        started = time.perf_counter()
        query_dense = _dense(cut_chinese(item.text))
        dense_order = sorted(
            range(len(docs)),
            key=lambda index: _cosine(dense_docs[index], query_dense),
            reverse=True,
        )
        dense_ids = [ids[index] for index in dense_order[:limit]]
        hybrid_ids = _rrf_ids([sparse_ids, dense_ids], limit=limit)
        hybrid_ms.append((time.perf_counter() - started) * 1000.0)
        hybrid_hit.append(item.gold_id in hybrid_ids[:limit])
    return hybrid_ms, hybrid_hit


def _qdrant_hybrid(
    qdrant_provider: Any,
    ids: list[str],
    queries: Sequence[FabricatedQuery],
    sparse_lists: list[list[str]],
    *,
    limit: int,
    timeout_seconds: float,
    tenant: str,
) -> tuple[bool, str, list[float], list[bool], list[float], list[bool], str]:
    try:
        availability = qdrant_provider.available()
    except Exception as exc:
        return (
            False,
            _clean_qdrant_reason(getattr(exc, "code", None), "availability_error"),
            [],
            [],
            [],
            [],
            "",
        )
    if not getattr(availability, "available", False):
        return (
            False,
            _clean_qdrant_reason(getattr(availability, "reason", None), "unavailable"),
            [],
            [],
            [],
            [],
            "",
        )
    budget = RecallBudget(timeout_seconds=timeout_seconds)
    doc_id_set = set(ids)
    qdrant_ms: list[float] = []
    qdrant_hit: list[bool] = []
    hybrid_ms: list[float] = []
    hybrid_hit: list[bool] = []
    for item, sparse_ids in zip(queries, sparse_lists, strict=True):
        started_hybrid = time.perf_counter()
        try:
            started_q = time.perf_counter()
            candidates = qdrant_provider.search(
                item.text,
                limit=limit,
                budget=budget,
                tenant=tenant,
                as_of=None,
            )
            q_elapsed = (time.perf_counter() - started_q) * 1000.0
            qdrant_ids = _extract_known_refs(candidates, doc_id_set, limit)
        except Exception as exc:
            default_code = (
                "unavailable"
                if isinstance(exc, ProviderUnavailable)
                or type(exc).__name__ == "ProviderUnavailable"
                else "error"
            )
            return (
                False,
                _clean_qdrant_reason(getattr(exc, "code", None), default_code),
                [],
                [],
                [],
                [],
                "",
            )
        qdrant_ms.append(q_elapsed)
        qdrant_hit.append(item.gold_id in qdrant_ids[:limit])
        hybrid_ids = _rrf_ids([sparse_ids, qdrant_ids], k=60, limit=limit)
        hybrid_ms.append((time.perf_counter() - started_hybrid) * 1000.0)
        hybrid_hit.append(item.gold_id in hybrid_ids[:limit])
    projection_version = str(getattr(qdrant_provider, "projection_version", "") or "")
    return True, "", qdrant_ms, qdrant_hit, hybrid_ms, hybrid_hit, projection_version


def compare_sparse_hybrid(
    docs: Sequence[FabricatedDoc],
    queries: Sequence[FabricatedQuery],
    *,
    limit: int = 5,
    qdrant_provider: Any = None,
    qdrant_timeout_seconds: float = 2.0,
    tenant: str = "",
) -> dict[str, object]:
    """Search every query with bm25s and with sparse+dense RRF hybrid.

    Document ids in the result are the caller-supplied ``doc_id`` values.
    The integer positions bm25s returns are mapped back before any hit check.
    When ``qdrant_provider`` is ``None`` (the default), the dense arm uses the
    in-process hashed vectors and returns the baseline dictionary unchanged.
    """

    import bm25s

    if limit < 1:
        raise ValueError("limit")
    if not docs or not queries:
        raise ValueError("empty")
    if qdrant_provider is not None:
        timeout_seconds = _checked_timeout(qdrant_timeout_seconds)
        if not isinstance(tenant, str):
            raise ValueError("tenant must be a string")
    else:
        timeout_seconds = 0.0

    ids = [doc.doc_id for doc in docs]
    tokens = [cut_chinese(doc.text) for doc in docs]
    model = bm25s.BM25()
    model.index(tokens, show_progress=False)
    raw_lists, pos_lists, bm25_ms, bm25_hit, pos_bm25_hit = _sparse_pass(
        model,
        ids,
        tokens,
        queries,
        limit=limit,
    )

    qdrant_used = False
    qdrant_reason = "client_missing"
    qdrant_hits = 0
    qdrant_p50_ms = 0.0
    qdrant_projection_version = ""

    if qdrant_provider is None:
        hybrid_ms, hybrid_hit = _inprocess_dense_hybrid(
            docs, ids, tokens, queries, raw_lists, limit=limit
        )
    else:
        (
            qdrant_used,
            qdrant_reason,
            qdrant_ms,
            qdrant_hit,
            hybrid_ms,
            hybrid_hit,
            qdrant_projection_version,
        ) = _qdrant_hybrid(
            qdrant_provider,
            ids,
            queries,
            pos_lists,
            limit=limit,
            timeout_seconds=timeout_seconds,
            tenant=tenant,
        )
        if qdrant_used:
            bm25_hit = pos_bm25_hit
            qdrant_hits = sum(qdrant_hit)
            qdrant_p50_ms = _percentile(qdrant_ms, 0.5)
        else:
            hybrid_ms, hybrid_hit = _inprocess_dense_hybrid(
                docs, ids, tokens, queries, raw_lists, limit=limit
            )

    n11 = n10 = n01 = n00 = 0
    for left, right in zip(hybrid_hit, bm25_hit, strict=True):
        if left and right:
            n11 += 1
        elif left and not right:
            n10 += 1
        elif right and not left:
            n01 += 1
        else:
            n00 += 1
    n = len(queries)
    effect = (n10 - n01) / n
    discordant = n10 + n01
    variance = (discordant / n - effect * effect) / n
    half = _Z * math.sqrt(max(variance, 0.0))
    if n < _MIN_N:
        decision = "样本不足"
    elif n10 - n01 > 0 and effect - half > 0:
        decision = "换hybrid"
    else:
        decision = "不换"
    report: dict[str, object] = {
        "n": n,
        "limit": limit,
        "sparse_backend": "bm25s",
        "bm25s_version": bm25s.__version__,
        "tokenizer": "jieba",
        "qdrant_used": qdrant_used,
        "qdrant_reason": qdrant_reason,
        "bm25s_hits": sum(bm25_hit),
        "hybrid_hits": sum(hybrid_hit),
        "n11": n11,
        "n10": n10,
        "n01": n01,
        "n00": n00,
        "effect": effect,
        "ci_low": effect - half,
        "ci_high": effect + half,
        "bm25s_p50_ms": _percentile(bm25_ms, 0.5),
        "hybrid_p50_ms": _percentile(hybrid_ms, 0.5),
        "decision": decision,
    }
    if qdrant_provider is not None:
        report["qdrant_hits"] = qdrant_hits
        report["qdrant_p50_ms"] = qdrant_p50_ms
        report["qdrant_projection_version"] = qdrant_projection_version
    return report
