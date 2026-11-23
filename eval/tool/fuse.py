"""fill and reciprocal-rank fusion for one arm.

RRF uses ``weight / (60 + rank)`` with rank starting at 1. This matches the
constant in ``memfw.recall.fusion`` without importing that package.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

RRF_K = 60


def rrf_ids(
    lists: Sequence[tuple[str, Sequence[str]]],
    weights: Mapping[str, float],
    *,
    limit: int,
    k: int = RRF_K,
) -> list[str]:
    """Fuse ranked id lists. Duplicate ids inside one list keep the first rank."""

    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    first_channel: dict[str, int] = {}
    for order, (name, ids) in enumerate(lists):
        weight = float(weights.get(name, 1.0))
        if weight < 0:
            raise ValueError("invalid_weight")
        seen: set[str] = set()
        rank = 0
        for item in ids:
            if item in seen:
                continue
            seen.add(item)
            rank += 1
            scores[item] = scores.get(item, 0.0) + weight / (k + rank)
            best_rank[item] = min(best_rank.get(item, rank), rank)
            first_channel.setdefault(item, order)
    ordered = sorted(
        scores,
        key=lambda item: (-scores[item], best_rank[item], first_channel[item], item),
    )
    return ordered[:limit]


def fuse_hits(
    channels: Sequence[dict],
    arm: Mapping[str, object],
    limit: int,
) -> list[dict[str, str]]:
    """Turn channel hits into one ranked list of ``{id, status}``."""

    lists: list[tuple[str, list[str]]] = []
    status: dict[str, str] = {}
    for channel in channels:
        ids: list[str] = []
        for hit in channel.get("hits", []):
            item = hit["id"]
            ids.append(item)
            status.setdefault(item, hit.get("status") or "current")
        lists.append((channel["name"], ids))
    weights = arm.get("weights") or {}
    if arm["fusion"] == "fill":
        ordered: list[str] = []
        seen: set[str] = set()
        for _name, ids in lists:
            for item in ids:
                if item in seen:
                    continue
                seen.add(item)
                ordered.append(item)
        ordered = ordered[:limit]
    elif arm["fusion"] == "rrf":
        ordered = rrf_ids(lists, weights if isinstance(weights, dict) else {}, limit=limit)
    else:
        raise ValueError("invalid_fusion")
    return [{"id": item, "status": status.get(item, "current")} for item in ordered]


__all__ = ["RRF_K", "fuse_hits", "rrf_ids"]
