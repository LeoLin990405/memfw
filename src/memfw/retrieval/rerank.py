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
    except Exception:
        _log.warning("reranker_error")
        return original
    if len(ordered) != len(original) or _id_multiset(ordered) != _id_multiset(original):
        _log.warning("reranker_invalid")
        return original
    return ordered
