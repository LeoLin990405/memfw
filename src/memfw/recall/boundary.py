"""Caller boundary for one bounded recall. No network and no filesystem.

The rules here are the ones in ``docs/recall-kernel.md``. A skipped source is
not an ok empty result. Unknown tiers are rejected before provider dispatch.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ._ports import RecallBudget, validate_searchable_scope
from .coordinator import MAX_WAIT_SECONDS
from .policy import FilterPolicy

FAST_TIER = "fast"
TIERS = ("fast", "balanced", "accurate")
PRIMARY_SOURCES = ("fts", "bm25s", "dense", "hybrid", "notes", "wiki")
HEAVY_SOURCES = ("pageindex", "lightrag", "graphrag")
FAST_SOURCES: tuple[str, ...] = ("fts", "conversations")
SKIP_REASONS: frozenset[str] = frozenset(
    {"caller_skip", "not_configured", "deadline", "no_seeds", "step_limit", "tier"}
)
MAX_LIMIT = 200


@dataclass(frozen=True, slots=True)
class RecallBoundary:
    """One call's time, sources and filters. ``tier`` is required."""

    tier: str
    filters: FilterPolicy = field(default_factory=FilterPolicy)
    total_timeout_seconds: float = 4.0
    timeout_seconds: float = 1.5
    limit: int = 10
    sources: tuple[str, ...] | None = None
    skip: frozenset[str] = frozenset()
    scope: str = "memories"
    intent: str | None = None
    deadline_monotonic: float | None = None
    source_deadlines: tuple[tuple[str, float], ...] = ()

    def requested(self, configured: tuple[str, ...] = ()) -> tuple[str, ...]:
        if self.sources is not None:
            return tuple(self.sources)
        if self.tier == FAST_TIER:
            return FAST_SOURCES
        primary = tuple(name for name in PRIMARY_SOURCES if name == "fts" or name in configured)
        return primary + (HEAVY_SOURCES if self.tier == "accurate" else ())


def reject_before_search(boundary: RecallBoundary) -> None:
    """Raise before a provider is touched. ``tier`` is checked first."""

    if not isinstance(boundary.tier, str) or boundary.tier not in TIERS:
        raise ValueError("tier")
    if (
        isinstance(boundary.total_timeout_seconds, bool)
        or not isinstance(boundary.total_timeout_seconds, int | float)
        or not 0 < boundary.total_timeout_seconds <= MAX_WAIT_SECONDS
    ):
        raise ValueError("total_timeout_seconds")
    if (
        isinstance(boundary.timeout_seconds, bool)
        or not isinstance(boundary.timeout_seconds, int | float)
        or not 0 < boundary.timeout_seconds <= MAX_WAIT_SECONDS
    ):
        raise ValueError("timeout_seconds")
    if (
        isinstance(boundary.limit, bool)
        or not isinstance(boundary.limit, int)
        or boundary.limit < 1
    ):
        raise ValueError("limit")
    RecallBudget(timeout_seconds=float(boundary.timeout_seconds))
    validate_searchable_scope(boundary.scope, allow_empty=False)


def bounded_limit(boundary: RecallBoundary) -> int:
    return min(boundary.limit, MAX_LIMIT)
