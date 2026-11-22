"""One-step escalation from a source catalog. No network and no experience data.

``next_source`` reads only the catalog the caller passes. An experience list
is accepted and ignored. ``expand_query`` returns nothing, so a paraphrase
is not invented here. ``max_steps`` above 2 is rejected before any search.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from .boundary import RecallBoundary
from .kernel import RecallKernel, RecallOutcome, SourceScope

MAX_ESCALATION_STEPS = 2
CATALOG_KINDS = frozenset({"project", "task_type", "folder", "category"})


@dataclass(frozen=True, slots=True)
class SourceHint:
    """One cheap place to look. ``benefit / cost`` is the only rank."""

    source: str
    kind: str
    benefit: float
    cost: float


def expand_query(query: str) -> tuple[str, ...]:
    """No ontology expansion in this version. The query is not rewritten."""

    del query
    return ()


def next_source(
    scope: Sequence[SourceScope],
    catalog: Sequence[SourceHint],
    experience: Sequence[str] | None = None,
) -> str | None:
    """The single next source, or ``None`` when the catalog has nothing new."""

    del experience
    seen = {row.source for row in scope}
    best_score = None
    best_name = None
    for hint in catalog:
        if hint.kind not in CATALOG_KINDS or hint.source in seen:
            continue
        if hint.cost <= 0 or hint.benefit < 0:
            continue
        score = hint.benefit / hint.cost
        if best_score is None or score > best_score or (
            score == best_score and (best_name is None or hint.source < best_name)
        ):
            best_score = score
            best_name = hint.source
    return best_name


def _enough(outcome: RecallOutcome) -> bool:
    """Stop only when a hit came back and every requested source is ok.

    ``found`` false is not a stop. A catalog source can still be added,
    one level at a time, until ``max_steps`` or the deadline.
    """

    return outcome.found and not outcome.partial


def _unsent(outcome: RecallOutcome, source: str) -> RecallOutcome:
    scope = outcome.scope + (SourceScope(source, "skipped", "deadline", 0, 0),)
    return RecallOutcome(found=outcome.found, hits=outcome.hits, partial=True, scope=scope)


def search_with_escalation(
    kernel: RecallKernel,
    query: str,
    boundary: RecallBoundary,
    catalog: Sequence[SourceHint],
    *,
    max_steps: int = 1,
    timer: Callable[[], float] | None = None,
) -> RecallOutcome:
    """Search once, then add at most ``max_steps`` catalog sources, one at a time."""

    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 0 <= max_steps:
        raise ValueError("max_steps")
    if max_steps > MAX_ESCALATION_STEPS:
        raise ValueError("max_steps")
    clock = timer or time.monotonic
    started = clock()
    deadline = started + boundary.total_timeout_seconds
    outcome = kernel.search(query, boundary)
    steps = 0
    while steps < max_steps and not _enough(outcome):
        name = next_source(outcome.scope, catalog)
        if name is None:
            break
        if clock() >= deadline:
            return _unsent(outcome, name)
        remaining = deadline - clock()
        if remaining <= 0:
            return _unsent(outcome, name)
        requested = tuple(row.source for row in outcome.scope) + (name,)
        widened = replace(
            boundary,
            sources=requested,
            total_timeout_seconds=remaining,
        )
        outcome = kernel.search(query, widened)
        steps += 1
    return outcome
