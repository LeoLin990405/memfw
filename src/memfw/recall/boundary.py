"""Caller boundary for one bounded recall. No network and no filesystem.

The rules here are the ones in ``docs/recall-kernel.md``. A skipped source is
not an ok empty result. ``tier`` other than ``fast`` is rejected by
``RecallKernel.search`` before any provider runs; this module only describes
the value.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ._ports import RecallBudget, validate_searchable_scope
from .coordinator import MAX_WAIT_SECONDS
from .policy import FilterPolicy

FAST_TIER = "fast"
FAST_SOURCES: tuple[str, ...] = ("fts", "conversations")
SKIP_REASONS: frozenset[str] = frozenset({"caller_skip", "not_configured", "deadline"})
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

    def requested(self) -> tuple[str, ...]:
        if self.sources is None:
            return FAST_SOURCES
        return tuple(self.sources)


def reject_before_search(boundary: RecallBoundary) -> None:
    """Raise before a provider is touched. ``tier`` is checked first."""

    if boundary.tier != FAST_TIER:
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
