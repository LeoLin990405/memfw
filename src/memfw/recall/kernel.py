"""Bounded recall entry. One search inside the caller's boundary.

This does not replace ``Coordinator.search``. Sources outside the boundary are
not called, including the coordinator's old unrouted fallback wave: only the
providers named here are constructed into the coordinator.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ._ports import RecallBudget, RefKind
from .boundary import RecallBoundary, bounded_limit, reject_before_search
from .coordinator import (
    Coordinator,
    InflightRegistry,
    ProviderConfig,
    ProviderReport,
    RecallHit,
    RecallResult,
)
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


@dataclass(frozen=True, slots=True)
class RecallOutcome:
    found: bool
    hits: tuple[RecallHit, ...]
    partial: bool
    scope: tuple[SourceScope, ...]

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
) -> SourceScope:
    return SourceScope(
        source,
        status,
        reason,
        candidate_count,
        elapsed_ms,
        hit_count,
        projection_version,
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
    )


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
    ) -> None:
        self.providers = {provider.name: provider for provider in providers}
        unknown = set(provider_configs or {}) - set(self.providers)
        if unknown:
            raise ValueError("config for unknown provider(s)")
        self.resolvers = dict(resolvers)
        self.timer = timer
        self.provider_configs = dict(provider_configs or {})
        self.inflight = inflight

    def search(self, query: str, boundary: RecallBoundary) -> RecallOutcome:
        reject_before_search(boundary)
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query required")
        requested = boundary.requested()
        rows: dict[str, SourceScope] = {}
        runnable: list[str] = []
        for name in requested:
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
        if runnable:
            result = self._delegate(query, boundary, runnable)
            hits = result.hits
            hit_counts = count_provider_hits(hits)
            reports = {item.name: item for item in result.metrics.providers}
            versions = result.labels.projection_versions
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
                rows[name] = row
        requested_names = set(requested)
        for name in sorted(boundary.skip):
            if name in requested_names or name not in self.providers:
                continue
            rows[name] = _scope(name, "skipped", "caller_skip", 0, 0)
        extra = [
            name
            for name in sorted(boundary.skip)
            if name in rows and name not in requested_names
        ]
        scope = tuple(rows[name] for name in (*requested, *extra))
        return RecallOutcome(
            found=bool(hits),
            hits=hits,
            partial=any(rows[name].status != "ok" for name in requested),
            scope=scope,
        )

    def _past_deadline(self, boundary: RecallBoundary) -> bool:
        if self.timer is None:
            return False
        started = self.timer()
        return self.timer() >= started + boundary.total_timeout_seconds

    def _delegate(
        self, query: str, boundary: RecallBoundary, names: Sequence[str]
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
                configs[name] = replace(cfg, budget=capped_budget)
            else:
                configs[name] = ProviderConfig(
                    budget=RecallBudget(timeout_seconds=timeout)
                )
        kwargs: dict[str, Any] = {
            "resolvers": self.resolvers,
            "router": AllProvidersRouter(),
            "configs": configs,
            "total_timeout": float(boundary.total_timeout_seconds),
        }
        if self.timer is not None:
            kwargs["timer"] = self.timer
        if self.inflight is not None:
            kwargs["inflight"] = self.inflight
        coordinator = Coordinator([self.providers[name] for name in names], **kwargs)
        return coordinator.search(query, limit=bounded_limit(boundary), policy=boundary.filters)
