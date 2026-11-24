"""Reciprocal rank fusion with per-provider weights and a total order.

``score(id) = Σ_p weight_p · w_id / (k + rank_p(id))`` where ``rank_p`` is the
1-based position of ``id`` in provider ``p``'s filtered list and ``w_id`` the
filter weight (e.g. ``disputed`` lowers it). Ties break by best rank, then by
the position of the first provider that returned the id (provider order is
the route order), then by id, so the output never depends on dict or thread
order.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Literal

from ._ports import check_name

DEFAULT_RRF_K = 60
FusionMode = Literal["rrf", "fill"]
DEFAULT_FUSION_MODE: FusionMode = "rrf"
DEFAULT_FILL_MEMORY_RESERVED_SLOTS = 7
DEFAULT_PRIMARY_MEMORY_PROVIDERS: frozenset[str] = frozenset({"fts", "hybrid", "memory"})
MAX_RESERVED_SLOTS = 200


@dataclass(frozen=True, slots=True)
class FusionConfig:
    """Recall fusion policy configuration (default ``mode='rrf'``)."""

    mode: FusionMode = DEFAULT_FUSION_MODE
    memory_reserved_slots: int | None = None
    primary_providers: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("rrf", "fill"):
            raise ValueError("fusion mode must be 'rrf' or 'fill'")
        if self.memory_reserved_slots is not None:
            if (
                isinstance(self.memory_reserved_slots, bool)
                or not isinstance(self.memory_reserved_slots, int)
                or not 0 <= self.memory_reserved_slots <= MAX_RESERVED_SLOTS
            ):
                raise ValueError(
                    f"memory_reserved_slots must be an integer between 0 and {MAX_RESERVED_SLOTS}"
                )
            if self.mode != "fill":
                raise ValueError("memory_reserved_slots is only valid when mode='fill'")
        if self.primary_providers is not None:
            if isinstance(self.primary_providers, str | bytes) or not isinstance(
                self.primary_providers, Sequence | AbstractSet
            ):
                raise ValueError("primary_providers must be a sequence of provider names")
            cleaned: list[str] = []
            seen: set[str] = set()
            for raw in self.primary_providers:
                if not isinstance(raw, str):
                    raise ValueError("primary_providers entries must be strings")
                check_name(raw, what="provider")
                if raw not in seen:
                    seen.add(raw)
                    cleaned.append(raw)
            if not cleaned:
                raise ValueError("primary_providers must not be empty")
            object.__setattr__(self, "primary_providers", tuple(cleaned))

    @property
    def effective_reserved_slots(self) -> int | None:
        """Resolved memory reservation count for ``fill`` mode, else ``memory_reserved_slots``."""

        if self.mode == "fill" and self.memory_reserved_slots is None:
            return DEFAULT_FILL_MEMORY_RESERVED_SLOTS
        return self.memory_reserved_slots


@dataclass(frozen=True, slots=True)
class FusedHit:
    memory_id: str
    score: float
    providers: tuple[str, ...]
    ranks: Mapping[str, int] = field(default_factory=dict)


def rrf_fuse(
    lists: Sequence[tuple[str, Sequence[str]]],
    *,
    weights: Mapping[str, float] | None = None,
    item_weights: Mapping[str, float] | None = None,
    k: int = DEFAULT_RRF_K,
    limit: int | None = None,
) -> list[FusedHit]:
    """Fuse ranked id lists, given as ``(provider, ids)`` in route order.

    A duplicate id inside one list keeps its first (best) position. A
    provider weight of 0 removes its contribution but keeps it in
    ``providers`` for labelling.
    """

    if k < 1:
        raise ValueError("k must be at least 1")
    weights = weights or {}
    item_weights = item_weights or {}
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    first_provider: dict[str, int] = {}
    seen_by: dict[str, list[str]] = {}
    ranks: dict[str, dict[str, int]] = {}
    for order, (provider, ids) in enumerate(lists):
        weight = float(weights.get(provider, 1.0))
        if weight < 0:
            raise ValueError("provider weights must not be negative")
        position = 0
        local: set[str] = set()
        for memory_id in ids:
            if memory_id in local:
                continue
            local.add(memory_id)
            position += 1
            contribution = weight * float(item_weights.get(memory_id, 1.0)) / (k + position)
            scores[memory_id] = scores.get(memory_id, 0.0) + contribution
            best_rank[memory_id] = min(best_rank.get(memory_id, position), position)
            first_provider.setdefault(memory_id, order)
            seen_by.setdefault(memory_id, []).append(provider)
            ranks.setdefault(memory_id, {})[provider] = position
    ordered = sorted(
        scores,
        key=lambda memory_id: (
            -scores[memory_id],
            best_rank[memory_id],
            first_provider[memory_id],
            memory_id,
        ),
    )
    if limit is not None:
        ordered = ordered[: max(0, limit)]
    return [
        FusedHit(
            memory_id=memory_id,
            score=scores[memory_id],
            providers=tuple(seen_by[memory_id]),
            ranks=dict(ranks[memory_id]),
        )
        for memory_id in ordered
    ]


def fill_fuse(
    lists: Sequence[tuple[str, Sequence[str]]],
    *,
    primary_providers: Collection[str] | None = None,
    memory_reserved_slots: int | None = None,
    weights: Mapping[str, float] | None = None,
    item_weights: Mapping[str, float] | None = None,
    k: int = DEFAULT_RRF_K,
    limit: int | None = None,
) -> list[FusedHit]:
    """Reserve top primary memory slots, fill with secondary providers, then backfill.

    Each returned :class:`FusedHit` keeps its full combined ``score``,
    ``providers``, and ``ranks`` from weighted RRF while ordering candidates in
    three deterministic phases:

    1. Reserve up to ``min(reserved, cap)`` top hits from ``primary_providers``;
    2. Fill remaining slots up to ``cap`` from unseen secondary/adapter hits;
    3. Backfill any still-open slots from the remaining tail of ``primary_providers``.
    """

    if memory_reserved_slots is None:
        reserved = DEFAULT_FILL_MEMORY_RESERVED_SLOTS
    else:
        if (
            isinstance(memory_reserved_slots, bool)
            or not isinstance(memory_reserved_slots, int)
            or not 0 <= memory_reserved_slots <= MAX_RESERVED_SLOTS
        ):
            raise ValueError(
                f"memory_reserved_slots must be an integer between 0 and {MAX_RESERVED_SLOTS}"
            )
        reserved = memory_reserved_slots

    combined = rrf_fuse(lists, weights=weights, item_weights=item_weights, k=k, limit=None)
    if not combined:
        return []
    cap = len(combined) if limit is None else max(0, limit)
    if cap == 0:
        return []

    by_id = {hit.memory_id: hit for hit in combined}
    primary_set = (
        DEFAULT_PRIMARY_MEMORY_PROVIDERS
        if primary_providers is None
        else frozenset(primary_providers)
    )
    primary_lists = [(provider, ids) for provider, ids in lists if provider in primary_set]
    secondary_lists = [(provider, ids) for provider, ids in lists if provider not in primary_set]

    primary_ranked = (
        rrf_fuse(primary_lists, weights=weights, item_weights=item_weights, k=k, limit=None)
        if primary_lists
        else []
    )
    secondary_ranked = (
        rrf_fuse(secondary_lists, weights=weights, item_weights=item_weights, k=k, limit=None)
        if secondary_lists
        else []
    )

    ordered: list[FusedHit] = []
    selected: set[str] = set()

    primary_cap = min(reserved, cap)
    for hit in primary_ranked:
        if len(ordered) >= primary_cap:
            break
        if hit.memory_id in selected:
            continue
        selected.add(hit.memory_id)
        ordered.append(by_id[hit.memory_id])

    for hit in secondary_ranked:
        if len(ordered) >= cap:
            break
        if hit.memory_id in selected:
            continue
        selected.add(hit.memory_id)
        ordered.append(by_id[hit.memory_id])

    for hit in primary_ranked:
        if len(ordered) >= cap:
            break
        if hit.memory_id in selected:
            continue
        selected.add(hit.memory_id)
        ordered.append(by_id[hit.memory_id])

    return ordered


__all__ = [
    "DEFAULT_FILL_MEMORY_RESERVED_SLOTS",
    "DEFAULT_FUSION_MODE",
    "DEFAULT_PRIMARY_MEMORY_PROVIDERS",
    "DEFAULT_RRF_K",
    "MAX_RESERVED_SLOTS",
    "FusedHit",
    "FusionConfig",
    "FusionMode",
    "fill_fuse",
    "rrf_fuse",
]
