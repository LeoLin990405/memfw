"""Paired comparison of bm25s and an in-process sparse+dense hybrid.

Qdrant is not contacted. ``qdrant_client`` is not installed here, so the
hybrid arm fuses a bm25s ranking with a hashed dense ranking through
equal-weight RRF, k=60. Chinese text is cut with jieba before either index is built.
A sample smaller than 20 queries does not choose a replacement.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass

from memfw.note_keywords import plan_note_query, record_note_keywords

_MIN_N = 20
_DENSE_DIM = 64
_Z = 1.959963984540054


@dataclass(frozen=True, slots=True)
class FabricatedDoc:
    doc_id: str
    text: str


@dataclass(frozen=True, slots=True)
class FabricatedQuery:
    text: str
    gold_id: str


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


def compare_sparse_hybrid(
    docs: Sequence[FabricatedDoc],
    queries: Sequence[FabricatedQuery],
    *,
    limit: int = 5,
) -> dict[str, object]:
    """Search every query with bm25s and with the in-process hybrid.

    Document ids in the result are the caller-supplied ``doc_id`` values.
    The integer positions bm25s returns are mapped back before any hit check.
    """

    import bm25s

    if limit < 1:
        raise ValueError("limit")
    if not docs or not queries:
        raise ValueError("empty")
    ids = [doc.doc_id for doc in docs]
    tokens = [cut_chinese(doc.text) for doc in docs]
    dense_docs = [_dense(row) for row in tokens]
    model = bm25s.BM25()
    model.index(tokens, show_progress=False)
    bm25_ms: list[float] = []
    hybrid_ms: list[float] = []
    bm25_hit: list[bool] = []
    hybrid_hit: list[bool] = []
    for item in queries:
        plan = plan_note_query(item.text)
        query_tokens = cut_chinese(plan.search_text)
        started = time.perf_counter()
        sparse_positions = _bm25_order(model, tokens, query_tokens, limit)
        bm25_ms.append((time.perf_counter() - started) * 1000.0)
        sparse_ids = [ids[int(position)] for position in sparse_positions]
        if plan.shadow_text:
            shadow_started = time.perf_counter()
            try:
                shadow_positions = _bm25_order(
                    model, tokens, cut_chinese(plan.shadow_text), limit
                )
            except Exception:
                record_note_keywords("note_keywords_shadow_error")
            else:
                record_note_keywords(
                    "note_keywords_shadow",
                    primary_hits=len(sparse_ids),
                    shadow_hits=len(shadow_positions),
                    elapsed_ms=int((time.perf_counter() - shadow_started) * 1000),
                )
        elif plan.reason:
            record_note_keywords(plan.reason)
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
        bm25_hit.append(item.gold_id in sparse_ids[:limit])
        hybrid_hit.append(item.gold_id in hybrid_ids[:limit])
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
    return {
        "n": n,
        "limit": limit,
        "sparse_backend": "bm25s",
        "bm25s_version": bm25s.__version__,
        "tokenizer": "jieba",
        "qdrant_used": False,
        "qdrant_reason": "client_missing",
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
