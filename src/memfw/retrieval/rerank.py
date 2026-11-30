"""Rerank candidates without adding any. Fast tier does not reorder.

``FakeReranker`` opens the pipe. It is not a model and it cannot invent ids.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Protocol

from memfw.fallback import forced

_log = logging.getLogger(__name__)


class Reranker(Protocol):
    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        """Return the same ids, possibly in a new order."""


def _ids(candidates: Sequence[Mapping[str, object]]) -> list[object]:
    return [item.get("id") for item in candidates]


def _same_ids(
    before: Sequence[Mapping[str, object]], after: Sequence[Mapping[str, object]]
) -> None:
    left = _ids(before)
    right = _ids(after)
    if left != right and sorted(map(str, left)) != sorted(map(str, right)):
        raise ValueError("rerank changed the id set")
    if len(after) != len(before):
        raise ValueError("rerank changed the id set")


class NullReranker:
    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        del query
        return list(candidates)


class OverlapReranker:
    """Order by shared whitespace tokens. Ties keep the original order."""

    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        tokens = set(str(query).split())

        def key(pair: tuple[int, Mapping[str, object]]) -> tuple[int, int]:
            index, item = pair
            words = set(str(item.get("text") or "").split())
            return (-len(tokens & words), index)

        ordered = [item for _index, item in sorted(enumerate(candidates), key=key)]
        _same_ids(candidates, ordered)
        return ordered


class FakeReranker:
    """Reorder to ``order`` when those ids are already present. Never adds one."""

    def __init__(self, order: Sequence[object]) -> None:
        self.order = list(order)

    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        del query
        by_id = {item.get("id"): item for item in candidates}
        ordered = [by_id[item] for item in self.order if item in by_id]
        seen = {item.get("id") for item in ordered}
        ordered.extend(item for item in candidates if item.get("id") not in seen)
        _same_ids(candidates, ordered)
        return ordered


class HttpReranker:
    """Mapping-candidate adapter for the shared HTTP provider and public tiers."""

    def __init__(
        self,
        endpoint: str,
        *,
        model: str,
        timeout: float = 60.0,
        retries: int = 1,
        max_doc_chars: int = 4000,
        api_format: str | None = None,
        batch_size: int = 20,
        allow_remote: bool | None = None,
        backend: str | None = None,
    ) -> None:
        from memfw.notes.retrieval import HttpRerankerProvider

        self.provider = HttpRerankerProvider(
            endpoint,
            model=model,
            timeout=timeout,
            retries=retries,
            max_doc_chars=max_doc_chars,
            api_format=api_format,  # type: ignore[arg-type]
            batch_size=batch_size,
            backend=backend,  # type: ignore[arg-type]
            allow_remote=allow_remote,
        )
        self.name = self.provider.name
        self.endpoint = endpoint
        self.allow_remote = allow_remote

    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        if not candidates:
            return []
        from memfw.notes import http as notes_http
        from memfw.notes.index import NoteHit, remote_embedding_allowed

        allow_remote = self.allow_remote
        if allow_remote is None:
            allow_remote = remote_embedding_allowed()
        if (
            not allow_remote and notes_http.embedder_sends_off_host(self.provider)
        ) or self.provider._remote_blocked():
            raise RuntimeError("reranker_error")
        hits = [
            NoteHit(
                path=str(index),
                title="",
                heading="",
                content=str(item.get("text") or ""),
                score=0.0,
                rank=index,
                source="http-rerank-input",
            )
            for index, item in enumerate(candidates)
        ]
        ordered = self.provider.rerank(query, hits, top_k=len(hits))
        return [candidates[int(hit.path)] for hit in ordered]


def _id_multiset(candidates: Sequence[Mapping[str, object]]) -> list[str]:
    return sorted(str(item.get("id")) for item in candidates)


def rerank_for_tier(
    tier: str,
    query: str,
    candidates: Sequence[Mapping[str, object]],
    reranker: Reranker | None = None,
) -> list[Mapping[str, object]]:
    if forced("reranker"):
        return OverlapReranker().rerank(query, candidates)
    if tier == "fast" or reranker is None:
        return list(candidates)
    original = list(candidates)
    try:
        ordered = list(reranker.rerank(query, candidates))
    except Exception as exc:
        from memfw.notes.retrieval import RerankerInvalidResponse

        _log.warning(
            "reranker_invalid" if isinstance(exc, RerankerInvalidResponse) else "reranker_error"
        )
        return original
    if len(ordered) != len(original) or _id_multiset(ordered) != _id_multiset(original):
        _log.warning("reranker_invalid")
        return original
    return ordered
