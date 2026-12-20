"""One-step escalation from a source catalog. No network and no experience data.

``next_source`` reads only the catalog the caller passes. An experience list
is accepted and ignored. ``expand_query`` returns nothing, so a paraphrase
is not invented here. ``max_steps`` above 2 is rejected before any search.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from ._ports import PROGRESS_EVENTS_LIMIT, PROGRESS_INTENT, validate_searchable_scope
from .boundary import RecallBoundary, bounded_limit
from .coordinator import RecallHit
from .fusion import FusionConfig, fill_fuse, rrf_fuse
from .kernel import (
    EVENTS_SCOPE_SOURCE,
    RecallKernel,
    RecallOutcome,
    SourceScope,
    TieredOutcome,
    count_provider_hits,
)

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
    return RecallOutcome(
        found=outcome.found,
        hits=outcome.hits,
        partial=True,
        scope=scope,
        events=outcome.events,
    )


def _ranked_lists(hits: Sequence[RecallHit]) -> list[tuple[str, list[str]]]:
    """Rebuild each source's id list from the ranks already on the hits."""

    buckets: dict[str, list[tuple[int, str]]] = {}
    order: list[str] = []
    for hit in hits:
        pairs = hit.ranks.items() or (("", len(buckets.get("", ())) + 1),)
        for provider, rank in pairs:
            if provider not in buckets:
                order.append(provider)
                buckets[provider] = []
            buckets[provider].append((int(rank), hit.memory_id))
    lists: list[tuple[str, list[str]]] = []
    for provider in order:
        ranked = [memory_id for _rank, memory_id in sorted(buckets[provider])]
        lists.append((provider or "prior", ranked))
    return lists


def _fuse_hit_list(
    previous_hits: Sequence[RecallHit],
    added_hits: Sequence[RecallHit],
    source: str,
    limit: int,
    *,
    excluded_ids: frozenset[str] = frozenset(),
    fusion: FusionConfig | None = None,
) -> tuple[RecallHit, ...]:
    filtered_prev = [hit for hit in previous_hits if hit.memory_id not in excluded_ids]
    filtered_added = [hit for hit in added_hits if hit.memory_id not in excluded_ids]
    if not filtered_prev and not filtered_added:
        return ()
    lists = _ranked_lists(filtered_prev)
    if source:
        lists.append((source, [hit.memory_id for hit in filtered_added]))
    if not lists:
        fused = []
    elif fusion is not None and fusion.mode == "fill":
        fused = fill_fuse(
            lists,
            primary_providers=fusion.primary_providers,
            memory_reserved_slots=fusion.memory_reserved_slots,
            limit=limit,
        )
    else:
        fused = rrf_fuse(lists, limit=limit)
    carried: dict[str, RecallHit] = {}
    for hit in (*filtered_prev, *filtered_added):
        prior = carried.get(hit.memory_id)
        if prior is None:
            carried[hit.memory_id] = hit
            continue
        scores = dict(prior.provider_scores)
        scores.update(hit.provider_scores)
        carried[hit.memory_id] = replace(prior, provider_scores=scores)
    return tuple(
        RecallHit(
            memory_id=item.memory_id,
            score=item.score,
            providers=item.providers,
            ranks=dict(item.ranks),
            provider_scores=dict(carried[item.memory_id].provider_scores)
            if item.memory_id in carried
            else {},
            labels=carried[item.memory_id].labels if item.memory_id in carried else (),
            extra=dict(carried[item.memory_id].extra) if item.memory_id in carried else {},
        )
        for item in fused
    )


def _recount_scope(
    scope: Sequence[SourceScope],
    hits: Sequence[RecallHit],
    events: Sequence[RecallHit],
    *,
    events_only: bool = False,
) -> tuple[SourceScope, ...]:
    """Credit memory hits to provider rows and events hits only to the events row."""

    hit_counts = {} if events_only else count_provider_hits(hits)
    provider_rows: list[SourceScope] = []
    seen_providers: set[str] = set()
    event_rows: list[SourceScope] = []
    for row in scope:
        if row.source == EVENTS_SCOPE_SOURCE:
            event_rows.append(row)
            continue
        if row.source in seen_providers:
            continue
        seen_providers.add(row.source)
        provider_rows.append(
            replace(
                row,
                hit_count=hit_counts.get(row.source, 0) if row.status == "ok" else 0,
            )
        )
    if not event_rows:
        return tuple(provider_rows)
    channel_hits = hits if events_only else events
    if channel_hits:
        status, reason, hit_count = "ok", "", len(channel_hits)
    else:
        bad = next((row for row in event_rows if row.status != "ok"), None)
        if bad is None:
            status, reason, hit_count = "ok", "", 0
        else:
            status, reason, hit_count = bad.status, bad.reason, 0
    provider_rows.append(
        SourceScope(
            EVENTS_SCOPE_SOURCE,
            status,
            reason,
            sum(row.candidate_count for row in event_rows),
            sum(row.elapsed_ms for row in event_rows),
            hit_count,
        )
    )
    return tuple(provider_rows)


def _fuse(
    previous: RecallOutcome,
    added: RecallOutcome,
    limit: int,
    *,
    event_limit: int | None = None,
    fusion: FusionConfig | None = None,
    events_only: bool = False,
) -> RecallOutcome:
    """Keep the first hit list and fuse it with the one new source. No re-search."""

    provider_rows = [row for row in added.scope if row.source != EVENTS_SCOPE_SOURCE]
    source = provider_rows[0].source if provider_rows else ""
    hits = _fuse_hit_list(previous.hits, added.hits, source, limit, fusion=fusion)
    effective_event_limit = limit if event_limit is None else event_limit
    events = (
        ()
        if events_only
        else _fuse_hit_list(
            previous.events,
            added.events,
            source,
            effective_event_limit,
            excluded_ids=frozenset(hit.memory_id for hit in hits),
        )
    )
    scope = _recount_scope((*previous.scope, *added.scope), hits, events, events_only=events_only)
    return RecallOutcome(
        found=bool(hits or events),
        hits=hits,
        partial=previous.partial or added.partial,
        scope=scope,
        events=events,
    )


def search_with_escalation(
    kernel: RecallKernel,
    query: str,
    boundary: RecallBoundary,
    catalog: Sequence[SourceHint],
    *,
    max_steps: int = 1,
    timer: Callable[[], float] | None = None,
) -> RecallOutcome:
    """Search once, then add catalog sources one at a time without searching again.

    Each added step calls only the new source. Its hits are fused with the
    hits already in hand. Sources from the first search are not called again.
    """

    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 0 <= max_steps:
        raise ValueError("max_steps")
    if max_steps > MAX_ESCALATION_STEPS:
        raise ValueError("max_steps")
    disabled = frozenset(
        name for name, cfg in kernel.provider_configs.items() if cfg.weight <= 0.0
    )
    active_catalog = [hint for hint in catalog if hint.source not in disabled]
    clock = timer or time.monotonic
    started = clock()
    deadline = started + boundary.total_timeout_seconds
    outcome = kernel.search(query, boundary)
    searchable_scope = validate_searchable_scope(boundary.scope, allow_empty=False)
    limit = bounded_limit(boundary)
    event_limit = (
        min(limit, PROGRESS_EVENTS_LIMIT)
        if searchable_scope == "memories" and boundary.intent == PROGRESS_INTENT
        else limit
    )
    steps = 0
    while steps < max_steps and not _enough(outcome):
        name = next_source(outcome.scope, active_catalog)
        if name is None:
            break
        if clock() >= deadline:
            return _unsent(outcome, name)
        remaining = deadline - clock()
        if remaining <= 0:
            return _unsent(outcome, name)
        added = kernel.search(
            query,
            replace(
                boundary,
                sources=(name,),
                skip=boundary.skip & frozenset({name}),
                total_timeout_seconds=remaining,
            ),
        )
        outcome = _fuse(
            outcome,
            added,
            limit,
            event_limit=event_limit,
            fusion=kernel.fusion,
            events_only=(searchable_scope == "events"),
        )
        steps += 1
    return outcome


def _merge_wave(
    previous: Sequence[RecallHit],
    added: Sequence[RecallHit],
    limit: int,
) -> tuple[RecallHit, ...]:
    """Add disjoint RRF contributions without losing provider or policy weights."""
    merged = {hit.memory_id: hit for hit in previous}
    for hit in added:
        prior = merged.get(hit.memory_id)
        if prior is None:
            merged[hit.memory_id] = hit
        else:
            merged[hit.memory_id] = replace(
                prior,
                score=prior.score + hit.score,
                providers=prior.providers + hit.providers,
                ranks={**prior.ranks, **hit.ranks},
                provider_scores={**prior.provider_scores, **hit.provider_scores},
            )
    # Stable sort preserves earlier waves on ties.
    return tuple(sorted(merged.values(), key=lambda hit: -hit.score)[:limit])


def tiered_search(kernel: RecallKernel, query: str, boundary: RecallBoundary) -> RecallOutcome:
    """Run one primary wave, then isolated single-source rounds on one clock."""
    from copy import copy

    from .boundary import HEAVY_SOURCES
    from .sag import SagProvider

    if not boundary.filters.check_privacy or boundary.filters.temporal_mode != "strict":
        raise ValueError("tier requires strict filters")
    clock = kernel.timer or time.monotonic
    deadline = clock() + boundary.total_timeout_seconds
    if boundary.deadline_monotonic is not None:
        deadline = min(deadline, boundary.deadline_monotonic)
    # Respect the coordinator's final resolution window across waves. A
    # timed-out provider must not spend that reserve on a new graph call.
    dispatch_end = deadline - min(0.05, boundary.total_timeout_seconds / 10)
    # Per-call provider map: concurrent requests must never share seed ids.
    work = copy(kernel)
    work.providers = dict(kernel.providers)
    work.fusion = FusionConfig()
    resolver = kernel.resolvers.get("memory_id")
    guard = getattr(resolver, "tier_resolvers", None)
    if guard is not None:
        work.resolvers = guard(kernel.resolvers)
    # A caller admission failure cannot leave optional seed ids available
    # for expansion. All waves require the same caller check.
    work.candidate_admit_providers = None
    work.candidate_admit_optional = frozenset()
    reader = getattr(resolver, "structure_edges", None)
    sources = boundary.requested(tuple(work.providers))
    primary = tuple(name for name in sources if name not in HEAVY_SOURCES and name != "sag")
    base = replace(
        boundary,
        sources=primary,
        deadline_monotonic=deadline,
        skip=boundary.skip.intersection(primary),
    )
    outcome = work._search_once(query, base)
    if boundary.tier == "balanced" and boundary.sources is not None:
        # A tier exclusion is informational. Preserve any real provider failure.
        excluded = tuple(
            SourceScope(name, "skipped", "tier", 0, 0)
            for name in HEAVY_SOURCES
            if name in sources
        )
        if excluded:
            outcome = replace(outcome, scope=(*outcome.scope, *excluded))
    if validate_searchable_scope(boundary.scope, allow_empty=False) == "events":
        return outcome
    limit = bounded_limit(boundary)
    stages = ["sag"] if primary or "sag" in sources else []
    if boundary.tier == "accurate":
        stages.extend(name for name in HEAVY_SOURCES if name in sources)
    steps = 0
    for name in stages:
        if work._is_zero_weight(name):
            continue
        end = min(deadline, dict(boundary.source_deadlines).get(name, deadline))
        remaining = end - clock()
        reason = ""
        if name in boundary.skip:
            reason = "caller_skip"
        elif reader is None if name == "sag" else name not in work.providers:
            reason = "not_configured"
        elif name == "sag" and not outcome.hits:
            reason = "no_seeds"
        elif remaining <= 0 or clock() >= dispatch_end:
            reason = "deadline"
        elif name != "sag" and steps >= MAX_ESCALATION_STEPS:
            reason = "step_limit"
        if reason:
            outcome = replace(
                outcome,
                partial=True,
                scope=(
                    *outcome.scope,
                    SourceScope(name, "skipped", reason, 0, 0),
                ),
            )
            continue
        if name == "sag":
            assert reader is not None
            cutoff = min(end, clock() + boundary.timeout_seconds)

            def _sag_expired(limit_ts: float = cutoff) -> bool:
                return clock() >= limit_ts

            work.providers[name] = SagProvider(
                tuple(outcome.ids),
                boundary.filters,
                reader,
                _sag_expired,
            )
        else:
            steps += 1
        added = work._search_once(
            query,
            replace(
                base,
                sources=(name,),
                skip=frozenset(),
                scope="memories",
                intent=None,
                deadline_monotonic=end,
                total_timeout_seconds=remaining,
                timeout_seconds=min(remaining, boundary.timeout_seconds),
            ),
        )
        if added.hits:
            hits = _merge_wave(outcome.hits, added.hits, limit)
        else:
            hits = outcome.hits
        segments = (*outcome.segments, *added.segments) if added.segments else outcome.segments
        if isinstance(outcome, TieredOutcome):
            outcome = replace(
                outcome,
                hits=hits,
                segments=segments,
                found=bool(hits or outcome.events or segments),
                scope=_recount_scope((*outcome.scope, *added.scope), hits, outcome.events),
                partial=outcome.partial or added.partial,
                _admission_rejections=outcome._admission_rejections + added._admission_rejections,
            )
        else:
            outcome = replace(
                outcome,
                hits=hits,
                found=bool(hits or outcome.events or outcome.segments),
                scope=_recount_scope((*outcome.scope, *added.scope), hits, outcome.events),
                partial=outcome.partial or added.partial,
                _admission_rejections=outcome._admission_rejections + added._admission_rejections,
            )
    return outcome
