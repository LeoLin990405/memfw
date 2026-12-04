"""Configurable notes retrieval pipeline: rewrite, recall, fusion, rerank.

The index is the recall engine. This module owns the policy layer that a
deployment can tune without changing the stored index. No concrete model is
loaded here: rerankers and language models are injected through protocols.
"""

from __future__ import annotations

import json
import re
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from math import isfinite
from typing import Literal, Protocol, TypedDict

from . import http as notes_http
from .feedback import CandidateTrace, FeedbackStore, RetrievalTrace
from .index import (
    SEMANTIC_QUERY_WITHHELD,
    NoteHit,
    NotesIndex,
    _validate_change_event_mode,
    remote_embedding_allowed,
)

#: ``errors`` codes: an off-host reranker or query rewriter was skipped (no
#: query or passage sent) because the operator did not opt in.
RERANK_WITHHELD = "rerank_withheld"
REWRITE_WITHHELD = "rewrite_withheld"
DEFAULT_RERANK_MODEL = "bge-reranker-v2-m3-Q8_0"
DEFAULT_RERANK_BATCH_SIZE = 20
_STRICT_RERANK_BATCH_INT_RE = re.compile(r"^[0-9]+$")


def parse_rerank_batch_size(value: object) -> int:
    """Parse and validate a strict ASCII decimal integer in ``[1, 32]``."""

    if isinstance(value, bool):
        raise ValueError("batch_size must be an integer within [1, 32]")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and _STRICT_RERANK_BATCH_INT_RE.fullmatch(value):
        parsed = int(value, 10)
    else:
        raise ValueError("batch_size must be an integer within [1, 32]")
    if not 1 <= parsed <= 32:
        raise ValueError("batch_size must be an integer within [1, 32]")
    return parsed


#: Rerank backend used when rerank is enabled and no ``backend`` is configured.
DEFAULT_RERANK_BACKEND = "llama.cpp"
#: Backend name -> wire format. llama.cpp ``/v1/rerank`` speaks the Jina/QMD format.
RERANK_BACKENDS: dict[str, Literal["tei", "jina"]] = {"llama.cpp": "jina", "tei": "tei"}
_RERANK_FORMAT_BACKENDS = {"jina": "llama.cpp", "tei": "tei"}


def resolve_rerank_backend(
    backend: object = None, api_format: object = None
) -> tuple[str, Literal["tei", "jina"]]:
    """Return ``(backend, wire_format)``; no backend and no format means llama.cpp.

    ``backend`` is ``llama.cpp`` or ``tei``; ``api_format`` (the older wire-format
    switch) is ``jina`` or ``tei``. Both may be given only when they agree.
    """

    if backend is not None and (not isinstance(backend, str) or backend not in RERANK_BACKENDS):
        raise ValueError("rerank backend must be llama.cpp or tei")
    if api_format is not None and (
        not isinstance(api_format, str) or api_format not in _RERANK_FORMAT_BACKENDS
    ):
        raise ValueError("api_format must be tei or jina")
    if backend is None:
        backend = _RERANK_FORMAT_BACKENDS[api_format] if api_format else DEFAULT_RERANK_BACKEND
    wire = RERANK_BACKENDS[backend]
    if api_format is not None and api_format != wire:
        raise ValueError("rerank backend and api_format disagree")
    return backend, wire


Mode = Literal["fts", "vector", "hybrid"]


class _IndexAdmissionArgs(TypedDict, total=False):
    path_admit: Callable[[str], bool]


class RerankerProvider(Protocol):
    """Score query-document pairs and return a re-ordered candidate list."""

    name: str

    def rerank(self, query: str, candidates: Sequence[NoteHit], *, top_k: int) -> list[NoteHit]: ...


class NoOpReranker:
    name = "none"

    def rerank(self, query: str, candidates: Sequence[NoteHit], *, top_k: int) -> list[NoteHit]:
        del query
        return list(candidates[:top_k])


class RerankerInvalidResponse(RuntimeError):
    """A syntactically valid HTTP response that violates rerank id conservation."""


class HttpRerankerProvider:
    """TEI and Jina/QMD/llama.cpp rerank client with bounded truncation."""

    def __init__(
        self,
        endpoint: str,
        *,
        model: str,
        timeout: float = 60.0,
        retries: int = 1,
        max_doc_chars: int = 4000,
        api_format: Literal["tei", "jina"] | None = None,
        batch_size: int = DEFAULT_RERANK_BATCH_SIZE,
        backend: Literal["llama.cpp", "tei"] | None = None,
        allow_remote: bool | None = None,
    ) -> None:
        if max_doc_chars < 1:
            raise ValueError("max_doc_chars must be positive")
        resolved_backend, wire_format = resolve_rerank_backend(backend, api_format)
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or not 1 <= batch_size <= 32
        ):
            raise ValueError("batch_size must be an integer within [1, 32]")
        self.endpoint = endpoint
        self.model = model
        self.name = f"http-rerank:{model}"
        self.timeout = timeout
        self.retries = max(0, retries)
        self.max_doc_chars = max_doc_chars
        self.backend = resolved_backend
        self.api_format = wire_format
        self.batch_size = batch_size
        self.allow_remote = allow_remote

    def _remote_blocked(self) -> bool:
        allow = remote_embedding_allowed() if self.allow_remote is None else self.allow_remote
        return not allow and notes_http.embedder_sends_off_host(self)

    def _request_batch(self, query: str, candidates: Sequence[NoteHit]) -> list[tuple[float, int]]:
        if self._remote_blocked():
            raise RuntimeError("reranker_error")
        documents = [hit.content[: self.max_doc_chars] for hit in candidates]
        if self.api_format == "tei":
            request_body: dict[str, object] = {"query": query, "texts": documents}
        else:
            request_body = {
                "model": self.model,
                "query": query,
                "documents": documents,
                "top_n": len(candidates),
            }
        payload = json.dumps(request_body).encode("utf-8")
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                request = urllib.request.Request(
                    self.endpoint,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                )
                with notes_http.open_http(request, timeout=self.timeout) as response:
                    status = getattr(response, "status", None)
                    if status is None and callable(getattr(response, "getcode", None)):
                        status = response.getcode()
                    if status is not None and (
                        isinstance(status, bool) or not isinstance(status, int) or status != 200
                    ):
                        raise RuntimeError("reranker_error")
                    body = json.loads(response.read().decode("utf-8"))
                if self.api_format == "tei":
                    rows = body
                else:
                    rows = body.get("results") if isinstance(body, dict) else None
                if not isinstance(rows, list) or len(rows) != len(candidates):
                    raise RerankerInvalidResponse("reranker_invalid")
                scored: list[tuple[float, int]] = []
                seen: set[int] = set()
                for row in rows:
                    if not isinstance(row, dict):
                        raise RerankerInvalidResponse("reranker_invalid")
                    index = row.get("index")
                    score = (
                        row.get("score") if self.api_format == "tei" else row.get("relevance_score")
                    )
                    if (
                        isinstance(index, bool)
                        or not isinstance(index, int)
                        or index < 0
                        or index >= len(candidates)
                        or index in seen
                        or isinstance(score, bool)
                        or not isinstance(score, (int, float))
                    ):
                        raise RerankerInvalidResponse("reranker_invalid")
                    try:
                        numeric_score = float(score)
                    except (OverflowError, ValueError) as exc:
                        raise RerankerInvalidResponse("reranker_invalid") from exc
                    if not isfinite(numeric_score):
                        raise RerankerInvalidResponse("reranker_invalid")
                    seen.add(index)
                    scored.append((numeric_score, index))
                if seen != set(range(len(candidates))):
                    raise RerankerInvalidResponse("reranker_invalid")
                return scored
            except RerankerInvalidResponse:
                raise
            except Exception as exc:  # noqa: BLE001 - retry/degrade boundary
                last = exc
                if attempt < self.retries:
                    continue
        raise RuntimeError("reranker_error") from last

    def rerank(self, query: str, candidates: Sequence[NoteHit], *, top_k: int) -> list[NoteHit]:
        if not candidates or top_k == 0:
            return []
        if top_k < 0:
            raise ValueError("top_k must be non-negative")
        if self._remote_blocked():
            return list(candidates[:top_k])
        scored: list[tuple[float, int, NoteHit]] = []
        for start in range(0, len(candidates), self.batch_size):
            batch = candidates[start : start + self.batch_size]
            for score, index in self._request_batch(query, batch):
                scored.append((score, start + index, batch[index]))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            NoteHit(
                path=hit.path,
                title=hit.title,
                heading=hit.heading,
                content=hit.content,
                score=score,
                rank=position,
                source=f"rerank:{hit.source}",
                tags=hit.tags,
                section_id=hit.section_id,
                content_hash=hit.content_hash,
            )
            for position, (score, _index, hit) in enumerate(scored[:top_k], start=1)
        ]


@dataclass(frozen=True)
class QueryRewrite:
    original: str
    queries: tuple[str, ...]
    model: str = "none"
    evidence: dict[str, str] = field(default_factory=dict)


class LanguageModelProvider(Protocol):
    """A language model used only for bounded candidate generation tasks."""

    name: str

    def rewrite_query(self, query: str, *, limit: int = 3) -> QueryRewrite: ...


class NullLanguageModel:
    name = "none"

    def rewrite_query(self, query: str, *, limit: int = 3) -> QueryRewrite:
        del limit
        return QueryRewrite(original=query, queries=(query,), model=self.name)


class SparseRetriever(Protocol):
    """Reserved interface; not wired until it beats the existing FTS5 baseline."""

    name: str

    def search(self, query: str, *, limit: int) -> list[NoteHit]: ...


@dataclass(frozen=True)
class RetrievalConfig:
    mode: Mode = "hybrid"
    candidates: int = 50
    final_k: int = 10
    rrf_k: int = 60
    rerank_candidates: int = 0
    rewrite: bool = False
    max_rewrites: int = 3
    auto_degrade: bool = True
    min_query_coverage: float | None = None

    def __post_init__(self) -> None:
        if self.mode not in {"fts", "vector", "hybrid"}:
            raise ValueError("mode must be fts, vector or hybrid")
        if self.candidates < 1:
            raise ValueError("candidates must be positive")
        if self.final_k < 1:
            raise ValueError("final_k must be positive")
        if self.rrf_k < 1:
            raise ValueError("rrf_k must be positive")
        if self.rerank_candidates < 0:
            raise ValueError("rerank_candidates must be non-negative")
        if self.max_rewrites < 1:
            raise ValueError("max_rewrites must be positive")


@dataclass
class RetrievalResult:
    query: str
    hits: list[NoteHit]
    mode_used: str
    degraded: bool = False
    rewrites: list[str] = field(default_factory=list)
    reranked: bool = False
    errors: list[str] = field(default_factory=list)
    candidates: int = 0
    candidate_hits: list[NoteHit] = field(default_factory=list)
    trace_id: str | None = None
    task_id: str | None = None
    abstained: bool = False
    abstain_reason: str = ""


def _dedupe(hits: Sequence[NoteHit]) -> list[NoteHit]:
    seen: set[tuple[str, int | None]] = set()
    output: list[NoteHit] = []
    for hit in hits:
        key = (hit.path, hit.section_id)
        if key in seen:
            continue
        seen.add(key)
        output.append(hit)
    return output


def query_coverage(query: str, text: str) -> float:
    """Fraction of query terms present in a candidate, for opt-in abstention."""

    try:
        import jieba
    except ImportError:
        # The optional coverage check cannot establish a match without its tokenizer.
        return 0.0

    def terms(value: str) -> set[str]:
        output: list[str] = []
        for word in jieba.lcut(value.lower()):
            word = word.strip()
            if not word or re.fullmatch(r"[\W_]+", word):
                continue
            if len(word) == 1 and "\u4e00" <= word <= "\u9fff":
                continue
            output.append(word)
        output.extend(re.findall(r"[a-z][a-z0-9-]+", value.lower()))
        return set(output)

    query_terms = terms(query)
    if not query_terms:
        return 0.0
    return len(query_terms & terms(text)) / len(query_terms)


class NotesRetriever:
    """Policy pipeline over :class:`NotesIndex`.

    Rewrites are additive: the original query is always searched first. A
    failed reranker or language model never suppresses lexical/vector results.
    """

    def __init__(
        self,
        index: NotesIndex,
        *,
        config: RetrievalConfig | None = None,
        reranker: RerankerProvider | None = None,
        language_model: LanguageModelProvider | None = None,
        sparse: SparseRetriever | None = None,
        trace_store: FeedbackStore | None = None,
        allow_remote: bool | None = None,
        admit: Callable[[NoteHit], bool] | None = None,
    ) -> None:
        self.index = index
        self.config = config or RetrievalConfig()
        self.reranker = reranker
        self.language_model = language_model
        self.sparse = sparse
        self.trace_store = trace_store
        #: The locality rule of the embedder, for the reranker and the query
        #: rewriter too: one off this machine (``embedder_sends_off_host``)
        #: gets no query and no passage unless ``allow_remote`` (``None``:
        #: ``MEMFW_EMBEDDING_ALLOW_REMOTE``). Withheld, it is skipped and the
        #: search reports ``rerank_withheld`` / ``rewrite_withheld``.
        if allow_remote is None:
            allow_remote = remote_embedding_allowed()
        self.rerank_withheld = reranker is not None and (
            (isinstance(reranker, HttpRerankerProvider) and reranker._remote_blocked())
            or (
                (not allow_remote or getattr(reranker, "allow_remote", None) is False)
                and notes_http.embedder_sends_off_host(reranker)
            )
        )
        self.rewrite_withheld = (
            language_model is not None
            and not allow_remote
            and notes_http.embedder_sends_off_host(language_model)
        )
        #: The caller's admission (a clearance): a hit it refuses is dropped
        #: before anything else sees it (the reranker included).
        self.admit = admit

    def _rerank_is_withheld(self) -> bool:
        if self.rerank_withheld:
            return True
        return isinstance(self.reranker, HttpRerankerProvider) and self.reranker._remote_blocked()

    def _record_trace(
        self,
        result: RetrievalResult,
        *,
        task_id: str | None,
        tenant: str,
        source: str,
    ) -> RetrievalResult:
        if self.trace_store is None or not task_id:
            return result
        trace_id = str(uuid.uuid4())
        model_versions: dict[str, str] = {}
        embedder = self.index.embedder
        if embedder is not None:
            model_versions["embedding"] = str(
                getattr(embedder, "fingerprint", "") or getattr(embedder, "model", "")
            )
        if self.reranker is not None:
            model_versions["reranker"] = str(getattr(self.reranker, "name", ""))
        if self.language_model is not None:
            model_versions["language_model"] = str(getattr(self.language_model, "name", ""))
        trace_hits = result.candidate_hits or result.hits
        candidates = tuple(
            CandidateTrace(
                path=hit.path,
                rank=hit.rank,
                score=float(hit.score),
                section_id=hit.section_id,
                content_hash=hit.content_hash,
                source=hit.source,
            )
            for hit in trace_hits
        )
        try:
            self.trace_store.record_trace(
                RetrievalTrace(
                    trace_id=trace_id,
                    task_id=task_id,
                    query=result.query,
                    mode=result.mode_used,
                    rewrites=tuple(result.rewrites),
                    candidates=candidates,
                    model_versions=model_versions,
                    tenant=tenant,
                    source=source,
                    include_content=False,
                )
            )
        except Exception as exc:  # noqa: BLE001 - telemetry must not break search
            result.errors.append(f"trace: {exc}")
            return result
        result.trace_id = trace_id
        result.task_id = task_id
        return result

    def _rewrite(self, query: str, errors: list[str]) -> list[str]:
        if not self.config.rewrite or self.language_model is None:
            return [query]
        if self.rewrite_withheld:
            errors.append(REWRITE_WITHHELD)
            return [query]
        try:
            rewrite = self.language_model.rewrite_query(query, limit=self.config.max_rewrites)
        except Exception as exc:  # noqa: BLE001 - query rewrite is optional
            errors.append(f"rewrite: {exc}")
            return [query]
        candidates = [query]
        for candidate in rewrite.queries:
            text = str(candidate).strip()
            if text and text not in candidates:
                candidates.append(text)
            if len(candidates) >= self.config.max_rewrites:
                break
        return candidates

    def search(
        self,
        query: str,
        *,
        limit: int | None = None,
        path_prefix: str | None = None,
        tags: Sequence[str] = (),
        course: str | None = None,
        metadata: dict[str, str] | None = None,
        since: float | None = None,
        until: float | None = None,
        change_event_mode: str = "include",
        task_id: str | None = None,
        tenant: str = "",
        source: str = "",
        path_admit: Callable[[str], bool] | None = None,
    ) -> RetrievalResult:
        _validate_change_event_mode(change_event_mode)
        final_k = limit or self.config.final_k
        errors: list[str] = []
        if getattr(self.index, "remote_gated", False) and self.config.mode != "fts":
            # An off-host embedder without the opt-in: no query is embedded.
            errors.append(SEMANTIC_QUERY_WITHHELD)
        rewrites = self._rewrite(query, errors)
        fused: dict[tuple[str, int | None], tuple[float, NoteHit, int]] = {}
        admission: _IndexAdmissionArgs = (
            {"path_admit": path_admit} if path_admit is not None else {}
        )
        for text in rewrites:
            hits = self.index.search(
                text,
                limit=self.config.candidates,
                path_prefix=path_prefix,
                tags=tags,
                course=course,
                metadata=metadata,
                since=since,
                until=until,
                change_event_mode=change_event_mode,
                mode=self.config.mode,
                candidates=self.config.candidates,
                rrf_k=self.config.rrf_k,
                **admission,
            )
            for rank, hit in enumerate(hits, start=1):
                if self.admit is not None and not self.admit(hit):
                    continue  # never fused, reranked or returned (its rank stays used)
                contribution = 1.0 / (self.config.rrf_k + rank)
                key = (hit.path, hit.section_id)
                if key in fused:
                    score, previous, best_rank = fused[key]
                    fused[key] = (score + contribution, previous, min(best_rank, rank))
                else:
                    fused[key] = (contribution, hit, rank)
        ranked = sorted(fused.values(), key=lambda item: (-item[0], item[1].path))
        candidates: list[NoteHit] = []
        for position, (score, hit, _) in enumerate(ranked, start=1):
            candidates.append(
                NoteHit(
                    path=hit.path,
                    title=hit.title,
                    heading=hit.heading,
                    content=hit.content,
                    score=score,
                    rank=position,
                    source=hit.source,
                    tags=hit.tags,
                    section_id=hit.section_id,
                    content_hash=hit.content_hash,
                )
            )
        if not candidates:
            if self.config.mode in {"vector", "hybrid"} and self.config.auto_degrade:
                fallback = NotesRetriever(
                    self.index,
                    config=RetrievalConfig(
                        mode="fts",
                        candidates=self.config.candidates,
                        final_k=final_k,
                        rrf_k=self.config.rrf_k,
                        auto_degrade=False,
                        min_query_coverage=self.config.min_query_coverage,
                    ),
                    admit=self.admit,
                ).search(
                    query,
                    limit=final_k,
                    path_prefix=path_prefix,
                    tags=tags,
                    course=course,
                    metadata=metadata,
                    since=since,
                    until=until,
                    change_event_mode=change_event_mode,
                    path_admit=path_admit,
                )
                # With an admission (a clearance) the note is silent: "nothing
                # vector-recalled" must read the same whether nothing matched
                # or every match was withheld, so no oracle.
                fallback.errors = [
                    *errors,
                    *fallback.errors,
                    *(() if self.admit is not None else ("vector recall unavailable; used FTS",)),
                ]
                return self._record_trace(fallback, task_id=task_id, tenant=tenant, source=source)
            return self._record_trace(
                RetrievalResult(
                    query=query,
                    hits=[],
                    abstained=self.config.min_query_coverage is not None,
                    abstain_reason=(
                        "no candidates" if self.config.min_query_coverage is not None else ""
                    ),
                    mode_used=self.config.mode,
                    degraded=self.config.mode != "fts",
                    rewrites=rewrites,
                    errors=errors,
                ),
                task_id=task_id,
                tenant=tenant,
                source=source,
            )
        # Degraded means vector recall contributed nothing. Judge it before the
        # reranker relabels sources as "rerank:<source>".
        vector_recall = any(hit.source in {"vector", "hybrid"} for hit in candidates)
        reranked = False
        withheld = False
        if (
            self.reranker is not None
            and self.config.rerank_candidates > 0
            and self._rerank_is_withheld()
        ):
            errors.append(RERANK_WITHHELD)
            withheld = True
        elif self.reranker is not None and self.config.rerank_candidates > 0:
            head = candidates[: self.config.rerank_candidates]
            tail = candidates[self.config.rerank_candidates :]
            try:
                reranked_head = self.reranker.rerank(query, head, top_k=len(head))
                if isinstance(self.reranker, HttpRerankerProvider):
                    before = sorted((hit.path, str(hit.section_id)) for hit in head)
                    after = sorted((hit.path, str(hit.section_id)) for hit in reranked_head)
                    if len(reranked_head) != len(head) or before != after:
                        raise RerankerInvalidResponse("reranker_invalid")
                    candidates = [*reranked_head, *tail]
                else:
                    # Legacy injected rerankers keep the pre-HTTP partial-result behaviour.
                    if not reranked_head:
                        raise RuntimeError("reranker returned no candidates")
                    known = {(hit.path, hit.section_id) for hit in head}
                    valid = [hit for hit in reranked_head if (hit.path, hit.section_id) in known]
                    if not valid:
                        raise RuntimeError("reranker returned unknown candidates")
                    candidates = _dedupe([*valid, *tail])
                reranked = True
            except RerankerInvalidResponse:
                errors.append("reranker_invalid")
            except Exception as exc:  # noqa: BLE001 - degrade without suppressing hits
                if isinstance(self.reranker, HttpRerankerProvider):
                    errors.append("reranker_error")
                else:
                    errors.append(f"rerank: {exc}")
        for rank, hit in enumerate(candidates[:final_k], start=1):
            candidates[rank - 1] = NoteHit(
                path=hit.path,
                title=hit.title,
                heading=hit.heading,
                content=hit.content,
                score=hit.score,
                rank=rank,
                source=hit.source,
                tags=hit.tags,
                section_id=hit.section_id,
                content_hash=hit.content_hash,
            )
        hits = candidates[:final_k]
        abstained = False
        reason = ""
        threshold = self.config.min_query_coverage
        if threshold is not None and hits:
            coverage = query_coverage(
                query,
                hits[0].title + " " + hits[0].heading + " " + hits[0].content,
            )
            if coverage < threshold:
                abstained = True
                reason = f"top query coverage {coverage:.3f} < {threshold:.3f}"
                hits = []
        return self._record_trace(
            RetrievalResult(
                query=query,
                hits=hits,
                mode_used=self.config.mode,
                degraded=(self.config.mode != "fts" and not vector_recall) or withheld,
                rewrites=rewrites,
                reranked=reranked,
                errors=errors,
                candidates=len(candidates),
                candidate_hits=list(candidates),
                abstained=abstained,
                abstain_reason=reason,
            ),
            task_id=task_id,
            tenant=tenant,
            source=source,
        )
