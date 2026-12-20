"""Bounded recall entry. One search inside the caller's boundary.

This does not replace ``Coordinator.search``. Sources outside the boundary are
not called, including the coordinator's old unrouted fallback wave: only the
providers named here are constructed into the coordinator.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ._ports import (
    CHANGE_EVENT_KIND,
    FTS_TERM_FALLBACK_ENV,
    PROGRESS_EVENTS_LIMIT,
    PROGRESS_INTENT,
    RecallBudget,
    RefKind,
    resolve_fts_term_fallback,
    validate_searchable_scope,
)
from .boundary import RecallBoundary, bounded_limit, reject_before_search
from .coordinator import (
    CandidateAdmission,
    Coordinator,
    InflightRegistry,
    ProviderConfig,
    ProviderReport,
    RecallHit,
    RecallResult,
    SegmentHit,
)
from .fusion import FusionConfig
from .resolve import Resolver
from .routing import AllProvidersRouter

SourceStatus = str


@dataclass(frozen=True, slots=True)
class SourceScope:
    source: str
    status: SourceStatus
    reason: str
    candidate_count: int
    elapsed_ms: int
    hit_count: int = 0
    projection_version: str = ""
    #: Rows kept after caller admission, before fusion and the output limit.
    admitted_count: int | None = None


@dataclass(frozen=True, slots=True)
class RecallOutcome:
    found: bool
    hits: tuple[RecallHit, ...]
    partial: bool
    scope: tuple[SourceScope, ...]
    events: tuple[RecallHit, ...] = ()
    _admission_rejections: tuple[tuple[str, str], ...] = field(
        default=(), repr=False, compare=False,
    )

    @property
    def tier(self) -> str:
        return "fast"

    @property
    def segments(self) -> tuple[SegmentHit, ...]:
        return ()

    @property
    def ids(self) -> list[str]:
        return [hit.memory_id for hit in self.hits]

    @property
    def projection_versions(self) -> dict[str, str]:
        return {
            row.source: row.projection_version
            for row in self.scope
            if row.status == "ok" and row.projection_version
        }


@dataclass(frozen=True, slots=True)
class TieredOutcome(RecallOutcome):
    """Keep the serialized fields of a default fast outcome unchanged."""

    tier: str = "balanced"
    segments: tuple[SegmentHit, ...] = ()


def count_provider_hits(hits: Sequence[RecallHit]) -> dict[str, int]:
    """Count final returned hits credited to each provider name."""

    counts: dict[str, int] = {}
    for hit in hits:
        for prov in dict.fromkeys(hit.providers):
            counts[prov] = counts.get(prov, 0) + 1
    return counts


def _scope(
    source: str,
    status: str,
    reason: str,
    candidate_count: int,
    elapsed_ms: int,
    hit_count: int = 0,
    projection_version: str = "",
    admitted_count: int | None = None,
) -> SourceScope:
    return SourceScope(
        source,
        status,
        reason,
        candidate_count,
        elapsed_ms,
        hit_count,
        projection_version,
        admitted_count,
    )


def _from_report(
    report: ProviderReport,
    *,
    hit_count: int = 0,
    projection_version: str = "",
) -> SourceScope:
    reason = "" if report.status == "ok" else (report.reason or report.status)
    count = hit_count if report.status == "ok" else 0
    version = projection_version if report.status == "ok" else ""
    return _scope(
        report.name,
        report.status,
        reason,
        report.candidates,
        int(report.latency_ms),
        count,
        version,
        admitted_count=report.kept if report.caller_admission else None,
    )


def _event_overfetch(event_limit: int, max_candidates: int = 50) -> int:
    # Providers return mixed candidates before Coordinator applies change_event_mode,
    # so fetch up to max_candidates when looking exclusively for change events.
    return max(1, (max_candidates + event_limit - 1) // max(1, event_limit))


def _adapt_providers_for_mode(providers: Sequence[Any], mode: str) -> list[Any]:
    """Adapt providers that support ``with_change_event_mode``; keep others unchanged."""

    adapted: list[Any] = []
    for provider in providers:
        adapt = getattr(provider, "with_change_event_mode", None)
        adapted.append(adapt(mode) if callable(adapt) else provider)
    return adapted


def _adapt_providers_for_term_fallback(
    providers: Sequence[Any],
    mode: str,
    *,
    explicit: bool,
    env_set: bool,
) -> list[Any]:
    """Adapt providers that support ``with_term_fallback`` when kernel/env dictates it."""

    adapted: list[Any] = []
    for provider in providers:
        adapt = getattr(provider, "with_term_fallback", None)
        provider_explicit = bool(getattr(provider, "_explicit_term_fallback", False))
        if callable(adapt) and (explicit or (env_set and not provider_explicit)):
            adapted.append(adapt(mode))
        else:
            adapted.append(provider)
    return adapted


#: Scope row for the change-event channel. Absent when that channel is off.
EVENTS_SCOPE_SOURCE = "events"


def _events_channel_row(
    event_rows: Mapping[str, SourceScope], hit_count: int
) -> SourceScope:
    """One scope row for the events round. Its ``hit_count`` is not copied onto providers."""

    status = "ok"
    reason = ""
    candidates = 0
    elapsed = 0
    for row in event_rows.values():
        candidates += row.candidate_count
        elapsed += row.elapsed_ms
        if status == "ok" and row.status != "ok":
            status = row.status
            reason = row.reason
    if status != "ok":
        hit_count = 0
    return _scope(EVENTS_SCOPE_SOURCE, status, reason, candidates, elapsed, hit_count)


class RecallKernel:
    """``search`` validates the boundary, then calls only the requested providers."""

    def __init__(
        self,
        providers: Sequence[Any],
        *,
        resolvers: Mapping[RefKind, Resolver],
        timer: Callable[[], float] | None = None,
        provider_configs: Mapping[str, ProviderConfig] | None = None,
        inflight: InflightRegistry | None = None,
        fusion: FusionConfig | None = None,
        fts_term_fallback: str | None = None,
        total_timeout: float | None = None,
        fanout_limit: int | None = None,
        candidate_admit_for_query: Callable[[str], CandidateAdmission | None] | None = None,
        candidate_admit_providers: frozenset[str] | None = None,
        candidate_admit_optional: frozenset[str] | None = None,
    ) -> None:
        resolved_fallback = resolve_fts_term_fallback(explicit=fts_term_fallback)
        env_set = bool(os.environ.get(FTS_TERM_FALLBACK_ENV))
        adapted_providers = _adapt_providers_for_term_fallback(
            providers,
            resolved_fallback,
            explicit=fts_term_fallback is not None,
            env_set=env_set,
        )
        self.providers = {provider.name: provider for provider in adapted_providers}
        unknown = set(provider_configs or {}) - set(self.providers)
        if unknown:
            raise ValueError("config for unknown provider(s)")
        if fusion is not None and not isinstance(fusion, FusionConfig):
            raise ValueError("fusion must be a FusionConfig")
        self.resolvers = dict(resolvers)
        self.timer = timer
        self.provider_configs = dict(provider_configs or {})
        self.inflight = inflight
        self.total_timeout = total_timeout
        self.fanout_limit = fanout_limit
        self.fusion: FusionConfig = fusion if fusion is not None else FusionConfig()
        self.fts_term_fallback = resolved_fallback
        self.candidate_admit_for_query = candidate_admit_for_query
        self.candidate_admit_providers = candidate_admit_providers
        self.candidate_admit_optional = candidate_admit_optional

    def _is_zero_weight(self, name: str) -> bool:
        cfg = self.provider_configs.get(name)
        return cfg is not None and cfg.weight <= 0.0

    def search(self, query: str, boundary: RecallBoundary) -> RecallOutcome:
        reject_before_search(boundary)
        if self.total_timeout is not None:
            boundary = replace(
                boundary, total_timeout_seconds=min(
                    self.total_timeout, boundary.total_timeout_seconds
                ),
            )
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query required")
        if boundary.tier != "fast":
            from .escalate import tiered_search

            return tiered_search(self, query, boundary)
        return self._search_once(query, boundary)

    def _search_once(self, query: str, boundary: RecallBoundary) -> RecallOutcome:
        searchable_scope = validate_searchable_scope(boundary.scope, allow_empty=False)
        requested = tuple(dict.fromkeys(boundary.requested()))
        rows: dict[str, SourceScope] = {}
        active_requested: list[str] = []
        runnable: list[str] = []
        for name in requested:
            if self._is_zero_weight(name):
                continue
            active_requested.append(name)
            if name in boundary.skip:
                rows[name] = _scope(name, "skipped", "caller_skip", 0, 0)
            elif name not in self.providers:
                rows[name] = _scope(name, "skipped", "not_configured", 0, 0)
            else:
                runnable.append(name)
        if runnable and self._past_deadline(boundary):
            for name in runnable:
                rows[name] = _scope(name, "skipped", "deadline", 0, 0)
            runnable = []
        hits: tuple[RecallHit, ...] = ()
        events: tuple[RecallHit, ...] = ()
        admission_rejections: tuple[tuple[str, str], ...] = ()
        segments: tuple[SegmentHit, ...] = ()
        events_row: SourceScope | None = None
        if runnable:
            limit = bounded_limit(boundary)
            if searchable_scope == "events":
                event_boundary = replace(
                    boundary,
                    filters=replace(boundary.filters, change_event_mode="only"),
                )
                result = self._delegate(
                    query,
                    event_boundary,
                    runnable,
                    limit=limit,
                    overfetch=_event_overfetch(limit),
                )
                admission_rejections = result._admission_rejections
                hits = tuple(
                    hit
                    for hit in result.hits
                    if hit.extra.get("kind") == CHANGE_EVENT_KIND
                )
                reports = {item.name: item for item in result.metrics.providers}
                # The only round is the events channel. Provider rows keep status
                # and candidates, but event hits stay on the events row.
                event_rows = self._rows_for(
                    runnable,
                    reports,
                    versions=result.labels.projection_versions,
                )
                rows.update(event_rows)
                events_row = _events_channel_row(event_rows, len(hits))
            else:
                needs_events = (
                    searchable_scope == "all" or boundary.intent == PROGRESS_INTENT
                )
                clock = self.timer or time.monotonic
                run_started = clock() if needs_events else 0.0
                memory_mode = (
                    "include"
                    if searchable_scope == "memories"
                    and boundary.filters.change_event_mode == "include"
                    else "exclude"
                )
                memory_boundary = replace(
                    boundary,
                    filters=replace(boundary.filters, change_event_mode=memory_mode),
                )
                result = self._delegate(query, memory_boundary, runnable, limit=limit)
                hits = result.hits
                if boundary.tier != "fast":
                    segments = result.segments
                admission_rejections = result._admission_rejections
                rows.update(
                    self._rows_for(
                        runnable,
                        {item.name: item for item in result.metrics.providers},
                        hits=hits,
                        versions=result.labels.projection_versions,
                    )
                )
                if needs_events:
                    remaining = (run_started + float(boundary.total_timeout_seconds)) - clock()
                    if remaining <= 0:
                        events_row = _scope(
                            EVENTS_SCOPE_SOURCE, "skipped", "deadline", 0, 0
                        )
                    else:
                        event_limit = (
                            min(limit, PROGRESS_EVENTS_LIMIT)
                            if searchable_scope == "memories"
                            else limit
                        )
                        event_boundary = replace(
                            boundary,
                            total_timeout_seconds=remaining,
                            timeout_seconds=min(float(boundary.timeout_seconds), remaining),
                            filters=replace(boundary.filters, change_event_mode="only"),
                        )
                        event_result = self._delegate(
                            query,
                            event_boundary,
                            runnable,
                            limit=event_limit,
                            overfetch=_event_overfetch(event_limit),
                        )
                        hit_ids = {hit.memory_id for hit in hits}
                        events = tuple(
                            ev
                            for ev in event_result.hits
                            if ev.memory_id not in hit_ids
                            and ev.extra.get("kind") == CHANGE_EVENT_KIND
                        )[:event_limit]
                        event_reports = {
                            item.name: item for item in event_result.metrics.providers
                        }
                        event_rows = self._rows_for(
                            runnable,
                            event_reports,
                            versions=event_result.labels.projection_versions,
                        )
                        events_row = _events_channel_row(event_rows, len(events))
        requested_names = set(requested)
        for name in sorted(boundary.skip):
            if name in requested_names or name not in self.providers or self._is_zero_weight(name):
                continue
            rows[name] = _scope(name, "skipped", "caller_skip", 0, 0)
        extra = [
            name
            for name in sorted(boundary.skip)
            if name in rows and name not in requested_names
        ]
        scope = tuple(rows[name] for name in (*active_requested, *extra))
        if events_row is not None:
            scope = scope + (events_row,)
        outcome_type = RecallOutcome if boundary.tier == "fast" else TieredOutcome
        extra_fields = {} if boundary.tier == "fast" else {
            "tier": boundary.tier, "segments": segments,
        }
        return outcome_type(
            **extra_fields,
            found=bool(hits or events or segments),
            hits=hits,
            partial=any(rows[name].status != "ok" for name in active_requested),
            scope=scope,
            events=events,
            _admission_rejections=admission_rejections,
        )

    def _rows_for(
        self,
        runnable: Sequence[str],
        reports: Mapping[str, ProviderReport],
        *,
        hits: Sequence[RecallHit] | None = None,
        versions: Mapping[str, str] | None = None,
    ) -> dict[str, SourceScope]:
        """Provider rows for one round.

        ``hits`` credits ``hit_count``. Pass ``None`` for an events round so
        those hits are not added to memory, notes, or conversation rows.
        """

        hit_counts = count_provider_hits(hits) if hits is not None else {}
        versions = versions or {}
        out: dict[str, SourceScope] = {}
        for name in runnable:
            report = reports.get(name)
            row = (
                _from_report(
                    report,
                    hit_count=hit_counts.get(name, 0),
                    projection_version=versions.get(name, ""),
                )
                if report is not None
                else _scope(name, "error", "absent", 0, 0)
            )
            provider = self.providers.get(name)
            token_reason = getattr(provider, "tokenizer_reason", "")
            if row.status == "ok" and token_reason == "fallback_forced":
                # Status stays ok, so escalation does not treat this as partial.
                row = replace(row, reason="fallback_forced")
            out[name] = row
        return out

    def _past_deadline(self, boundary: RecallBoundary) -> bool:
        if boundary.deadline_monotonic is not None:
            clock = self.timer or time.monotonic
            return clock() >= boundary.deadline_monotonic
        if self.timer is None:
            return False
        started = self.timer()
        return self.timer() >= started + boundary.total_timeout_seconds

    def _delegate(
        self,
        query: str,
        boundary: RecallBoundary,
        names: Sequence[str],
        *,
        limit: int | None = None,
        overfetch: int = 1,
    ) -> RecallResult:
        timeout = float(boundary.timeout_seconds)
        configs: dict[str, ProviderConfig] = {}
        for name in names:
            if name in self.provider_configs:
                cfg = self.provider_configs[name]
                capped_budget = RecallBudget(
                    timeout_seconds=min(float(cfg.budget.timeout_seconds), timeout),
                    max_candidates=cfg.budget.max_candidates,
                )
                configs[name] = replace(cfg, budget=capped_budget, overfetch=overfetch)
            else:
                configs[name] = ProviderConfig(
                    budget=RecallBudget(timeout_seconds=timeout),
                    overfetch=overfetch,
                )
        kwargs: dict[str, Any] = {
            "resolvers": self.resolvers,
            "router": AllProvidersRouter(),
            "configs": configs,
            "total_timeout": float(boundary.total_timeout_seconds),
            "fanout_limit": self.fanout_limit,
            "fusion": None if boundary.filters.change_event_mode == "only" else self.fusion,
        }
        if self.timer is not None:
            kwargs["timer"] = self.timer
        if self.inflight is not None:
            kwargs["inflight"] = self.inflight
        if boundary.deadline_monotonic is not None:
            kwargs["deadline_monotonic"] = boundary.deadline_monotonic
        if boundary.source_deadlines:
            kwargs["source_deadlines"] = dict(boundary.source_deadlines)
        if self.candidate_admit_for_query is not None:
            kwargs["candidate_admit"] = self.candidate_admit_for_query(query)
            kwargs["candidate_admit_providers"] = self.candidate_admit_providers
            if self.candidate_admit_optional:
                kwargs["candidate_admit_optional"] = self.candidate_admit_optional
        providers = _adapt_providers_for_mode(
            [self.providers[name] for name in names],
            boundary.filters.change_event_mode,
        )
        coordinator = Coordinator(providers, **kwargs)
        effective_limit = bounded_limit(boundary) if limit is None else limit
        return coordinator.search(query, limit=effective_limit, policy=boundary.filters)
