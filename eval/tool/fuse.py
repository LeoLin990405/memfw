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
    elif arm["fusion"] == "rrf":
        width = max(limit, sum(len(ids) for _name, ids in lists))
        ordered = rrf_ids(lists, weights if isinstance(weights, dict) else {}, limit=width)
    else:
        raise ValueError("invalid_fusion")
    floor = arm.get("memory_floor")
    if floor is not None:
        ordered = apply_memory_floor(lists, ordered, floor, limit)
    else:
        ordered = ordered[:limit]
    return [{"id": item, "status": status.get(item, "current")} for item in ordered]


def apply_memory_floor(
    lists: Sequence[tuple[str, Sequence[str]]],
    ordered: Sequence[str],
    floor: int,
    limit: int,
) -> list[str]:
    """Reserve the first ``floor`` slots for the memory channel, then others."""

    if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
        raise ValueError("invalid_floor")
    memory = next((ids for name, ids in lists if name == "memory"), ())
    reserved: list[str] = []
    seen: set[str] = set()
    for item in memory:
        if item in seen:
            continue
        seen.add(item)
        reserved.append(item)
        if len(reserved) == floor:
            break
    rest: list[str] = []
    for item in ordered:
        if item in seen:
            continue
        if any(item in ids for name, ids in lists if name != "memory"):
            seen.add(item)
            rest.append(item)
    for item in memory:
        if item in seen:
            continue
        seen.add(item)
        rest.append(item)
    return (reserved + rest)[:limit]


__all__ = ["RRF_K", "apply_memory_floor", "fuse_hits", "rrf_ids"]
