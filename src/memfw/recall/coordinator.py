"""The recall coordinator: route → recall → resolve → filter → fuse → label → metrics.

One ``Coordinator.search`` call:

1. **Route** the query to one or more providers (``DefaultRouter``).
2. **Recall** from each routed provider in a bounded worker thread. The
   worker runs ``available()`` and then ``search()``; both are under the
   provider's budget and the call's total deadline. A provider that is
   unavailable, raises, times out, is still busy with an earlier call, or
   returns malformed output is marked degraded; the others carry on. When
   every routed provider failed and some were left out by the route, those
   run as a fallback wave.
3. **Resolve** refs to memory ids through the resolver for each ref kind,
   also in a bounded worker under the same deadline. A ref nobody resolves
   in time is dropped (``unresolved``). A resolver may instead answer with a
   ``SegmentResolution`` (a note section for ``kh:`` refs; later an
   attachment segment): those never become memory hits.
4. **Filter** with the kernel rules (``memfw.recall.policy``). Missing
   metadata fails closed. Segments get ``segment_verdict`` (tenant, privacy
   class, source restriction).
5. **Fuse** the filtered lists with weighted RRF and a deterministic order;
   segments are fused on their own into ``RecallResult.segments``, so memory
   hits, their order and the metrics' memory counts are what they would be
   without them.
6. **Label** each hit with its providers, and the result with degraded
   providers/resolvers, projection versions and ``fail_closed``.
7. **Metrics**: latency, counts and drop reasons as fixed codes. The query
   text and exception messages or type names from adapter code are never
   recorded.

A worker that overruns cannot be killed. Each provider (and each resolver)
has an in-flight limit (default 1): while an earlier call is still running,
new calls skip it as ``busy``, so a hung adapter holds at most that many
threads instead of one per search.

Memory body text never passes through here; callers read it from the vault
by id. A segment carries only the title, anchor and snippet its own source's
search returns (``SegmentResolution``).
"""

from __future__ import annotations

import contextvars
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import islice
from typing import Any, Literal, Protocol

from ._ports import (
    CHANGE_EVENT_KIND,
    MEMORY_ID_RE,
    Availability,
    Candidate,
    ExtraValue,
    ProviderUnavailable,
    RecallBudget,
    RecallProvider,
    RefKind,
    check_name,
    validate_candidate,
)
from ._ports import (
    PATH_REF_RE as PATH_REF_RE,
)
from .fusion import DEFAULT_RRF_K, FusedHit, FusionConfig, fill_fuse, rrf_fuse
from .policy import FilterPolicy, MemoryMeta, Verdict, evaluate, segment_verdict
from .resolve import AnyResolution, Resolution, Resolver, SegmentResolution, valid_segment
from .routing import DefaultRouter, RouteDecision

_log = logging.getLogger(__name__)

ProviderStatus = Literal["ok", "unavailable", "timeout", "error", "invalid", "busy"]

DEFAULT_TOTAL_TIMEOUT = 4.0
# Leave headroom for the platform's rounding when converting to its clock units.
MAX_WAIT_SECONDS = threading.TIMEOUT_MAX / 2
MAX_LIMIT = 200

#: True admits an ID. False rejects it. A string also records a private reason.
CandidateAdmission = Callable[[str], bool | str]

_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9._:+-]{1,128}$")


class Router(Protocol):
    def route(
        self, query: str, providers: Sequence[str], *, lexical: frozenset[str]
    ) -> RouteDecision: ...


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Per-provider settings.

    ``overfetch`` multiplies the requested limit; ``max_inflight`` caps the
    calls to this provider that may run at once across searches.
    """

    weight: float = 1.0
    budget: RecallBudget = field(default_factory=RecallBudget)
    lexical: bool | None = None
    overfetch: int = 1
    max_inflight: int = 1

    def __post_init__(self) -> None:
        if (
            isinstance(self.weight, bool)
            or not isinstance(self.weight, int | float)
            or not math.isfinite(self.weight)
            or self.weight < 0
        ):
            raise ValueError("weight must be a finite number >= 0")
        if self.overfetch < 1:
            raise ValueError("overfetch must be at least 1")
        if self.max_inflight < 1:
            raise ValueError("max_inflight must be at least 1")


@dataclass(frozen=True, slots=True)
class ProviderReport:
    """What one provider did in one call. ``reason`` is a fixed code."""

    name: str
    status: ProviderStatus
    reason: str = ""
    latency_ms: float = 0.0
    candidates: int = 0
    invalid: int = 0
    kept: int = 0
    #: This provider's candidates are subject to request-specific admission.
    caller_admission: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "reason": self.reason,
            "latency_ms": round(self.latency_ms, 3),
            "candidates": self.candidates,
            "invalid": self.invalid,
            "kept": self.kept,
        }


@dataclass(frozen=True, slots=True)
class RecallHit:
    """One fused result. Ids, scores and labels only; no body text."""

    memory_id: str
    score: float
    providers: tuple[str, ...]
    ranks: Mapping[str, int]
    provider_scores: Mapping[str, float]
    labels: tuple[str, ...] = ()
    extra: Mapping[str, ExtraValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SegmentHit:
    """One fused non-memory result (a note section; later an attachment segment).

    ``source`` labels where it comes from (``notes``); ``ref`` is the first
    ref a provider gave for it. ``title``, ``anchor`` and ``snippet`` are
    the resolver's, which match what that source's own search returns.
    """

    source: str
    ref: str
    path: str
    anchor: str
    title: str
    snippet: str
    score: float
    providers: tuple[str, ...]
    ranks: Mapping[str, int]
    labels: tuple[str, ...] = ()
    #: The MM0 level the resolver read (``public``/``shared``/``local-private``).
    privacy: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "ref": self.ref,
            "path": self.path,
            "anchor": self.anchor,
            "title": self.title,
            "snippet": self.snippet,
            "score": self.score,
            "providers": list(self.providers),
            "ranks": dict(self.ranks),
            "labels": list(self.labels),
            "privacy": self.privacy,
        }


@dataclass(frozen=True, slots=True)
class RecallLabels:
    route: str
    providers: tuple[str, ...]
    degraded: Mapping[str, str]
    projection_versions: Mapping[str, str]
    fail_closed: bool
    fallback_reason: str = ""
    resolvers_degraded: Mapping[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "providers": list(self.providers),
            "degraded": dict(self.degraded),
            "projection_versions": dict(self.projection_versions),
            "fail_closed": self.fail_closed,
            "fallback_reason": self.fallback_reason,
            "resolvers_degraded": dict(self.resolvers_degraded),
        }


@dataclass(frozen=True, slots=True)
class RecallMetrics:
    """Counts and timings for one call. Never contains the query."""

    total_ms: float
    route: str
    providers: tuple[ProviderReport, ...]
    resolved: int
    returned: int
    dropped: Mapping[str, int]
    privacy_source_mismatch: int = 0
    resolver_errors: int = 0
    #: Segments returned (``RecallResult.segments``); ``resolved``/``returned``
    #: count memories only.
    segments: int = 0

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "total_ms": round(self.total_ms, 3),
            "route": self.route,
            "providers": [report.as_dict() for report in self.providers],
            "resolved": self.resolved,
            "returned": self.returned,
            "dropped": dict(sorted(self.dropped.items())),
            "privacy_source_mismatch": self.privacy_source_mismatch,
            "resolver_errors": self.resolver_errors,
        }
        if self.segments:
            # Only when there are any: memory-only output keeps its shape.
            out["segments"] = self.segments
        return out


@dataclass(frozen=True, slots=True)
class RecallResult:
    hits: tuple[RecallHit, ...]
    labels: RecallLabels
    metrics: RecallMetrics
    #: Non-memory results, fused apart from ``hits`` (empty unless a
    #: resolver answered with ``SegmentResolution``s).
    segments: tuple[SegmentHit, ...] = ()
    _admission_rejections: tuple[tuple[str, str], ...] = field(
        default=(), repr=False, compare=False,
    )

    @property
    def ids(self) -> list[str]:
        return [hit.memory_id for hit in self.hits]


class _Slot:
    """Result holder for one worker thread."""

    __slots__ = ("done", "error", "finished_at", "value")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: object = None
        self.error: BaseException | None = None
        self.finished_at = 0.0


@dataclass(frozen=True, slots=True)
class _Unavailable:
    reason: str


@dataclass(slots=True)
class _Outcome:
    report: ProviderReport
    candidates: list[Candidate]
    projection_version: str = ""


def _code(reason: object, default: str) -> str:
    """A provider-supplied reason, kept only if it already is a short code."""

    return reason if isinstance(reason, str) and _CODE_RE.fullmatch(reason) else default


def _version(value: object) -> str:
    return value if isinstance(value, str) and _VERSION_RE.fullmatch(value) else ""


class InflightRegistry:
    """In-flight worker counts, shareable between coordinators.

    A worker thread cannot be killed, so ``max_inflight`` only bounds the
    threads a hung provider holds if every coordinator that runs it counts in
    the same place. A caller that builds a coordinator per request passes one
    registry to all of them.
    """

    __slots__ = ("counts", "lock", "_changed")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self._changed = threading.Condition(self.lock)

    def reserve(
        self,
        key: str,
        limit: int,
        total_limit: int | None = None,
        *,
        deadline: float | None = None,
    ) -> bool:
        with self._changed:
            while self.counts.get(key, 0) >= limit or (
                total_limit is not None and sum(self.counts.values()) >= total_limit
            ):
                if deadline is None:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(min(remaining, MAX_WAIT_SECONDS))
            if deadline is not None and time.monotonic() >= deadline:
                return False
            self.counts[key] = self.counts.get(key, 0) + 1
            return True

    def release(self, key: str) -> None:
        with self._changed:
            self.counts[key] -= 1
            self._changed.notify_all()


class Coordinator:
    """Runs recall providers and turns their refs into filtered, fused memory ids."""

    def __init__(
        self,
        providers: Sequence[RecallProvider],
        *,
        resolvers: Mapping[RefKind, Resolver],
        configs: Mapping[str, ProviderConfig] | None = None,
        router: Router | None = None,
        total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
        rrf_k: int = DEFAULT_RRF_K,
        fusion: FusionConfig | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        timer: Callable[[], float] = time.monotonic,
        metrics_sink: Callable[[RecallMetrics], None] | None = None,
        inflight: InflightRegistry | None = None,
        admission: Callable[[MemoryMeta | None, FilterPolicy, datetime], Verdict] | None = None,
        candidate_admit: CandidateAdmission | None = None,
        candidate_admit_providers: frozenset[str] | None = None,
        candidate_admit_optional: frozenset[str] | None = None,
        fanout_limit: int | None = None,
        deadline_monotonic: float | None = None,
        source_deadlines: Mapping[str, float] | None = None,
        log_resolver_errors: bool = True,
    ) -> None:
        names: list[str] = []
        for provider in providers:
            check_name(provider.name, what="provider")
            if provider.name in names:
                raise ValueError(f"duplicate provider {provider.name!r}")
            names.append(provider.name)
        if (
            isinstance(total_timeout, bool)
            or not isinstance(total_timeout, int | float)
            or not 0 < total_timeout <= MAX_WAIT_SECONDS
        ):
            raise ValueError("total_timeout must be positive and within the platform wait limit")
        if fusion is not None and not isinstance(fusion, FusionConfig):
            raise ValueError("fusion must be a FusionConfig")
        if fanout_limit is not None and (
            isinstance(fanout_limit, bool) or not isinstance(fanout_limit, int) or fanout_limit < 1
        ):
            raise ValueError("fanout_limit must be a positive integer")
        self.providers: dict[str, RecallProvider] = {p.name: p for p in providers}
        self.order: tuple[str, ...] = tuple(names)
        self.resolvers = dict(resolvers)
        self.configs = dict(configs or {})
        unknown = set(self.configs) - set(names)
        if unknown:
            raise ValueError("config for unknown provider(s)")
        self.router: Router = router or DefaultRouter()
        self.total_timeout = float(total_timeout)
        self.deadline_monotonic = deadline_monotonic
        self.source_deadlines = dict(source_deadlines or {})
        self.rrf_k = rrf_k
        self.fusion: FusionConfig = fusion if fusion is not None else FusionConfig()
        self.clock = clock
        self.timer = timer
        self.metrics_sink = metrics_sink
        self.log_resolver_errors = log_resolver_errors
        self.admission = admission
        self.candidate_admit = candidate_admit
        self.candidate_admit_providers = candidate_admit_providers
        # These providers are filtered with the adapters, but a failed check
        # does not degrade them or drop their hits.
        self.candidate_admit_optional = candidate_admit_optional or frozenset()
        self.fanout_limit = fanout_limit
        self.last_metrics: RecallMetrics | None = None
        self._registry = inflight if inflight is not None else InflightRegistry()

    # -- configuration -------------------------------------------------

    def config(self, name: str) -> ProviderConfig:
        return self.configs.get(name) or ProviderConfig()

    def _uses_candidate_admission(self, name: str) -> bool:
        return self.candidate_admit is not None and (
            self.candidate_admit_providers is None or name in self.candidate_admit_providers
        )

    def lexical(self) -> frozenset[str]:
        out = set()
        for name, provider in self.providers.items():
            flag = self.config(name).lexical
            if flag is None:
                flag = bool(getattr(provider, "lexical", False))
            if flag:
                out.add(name)
        return frozenset(out)

    def inflight(self, key: str) -> int:
        """Running workers for ``provider:<name>`` or ``resolver:<kind>``."""

        with self._registry.lock:
            return self._registry.counts.get(key, 0)

    # -- workers -------------------------------------------------------

    def _spawn(self, key: str, limit: int, call: Callable[[], object]) -> _Slot | None:
        """Start ``call`` in a daemon thread unless ``key`` is at its in-flight limit."""

        if not self._registry.reserve(key, limit, self.fanout_limit):
            return None
        slot = _Slot()
        # The request thread binds the privacy switch. Provider workers must
        # see it; a fresh thread does not inherit context on Python 3.14.
        context = contextvars.copy_context()

        def run() -> None:
            try:
                slot.value = context.run(call)
            except BaseException as exc:  # noqa: BLE001 - reported as degraded
                slot.error = exc
            finally:
                slot.finished_at = self.timer()
                self._registry.release(key)
                slot.done.set()

        thread = threading.Thread(target=run, name=f"memfw-recall-{key}", daemon=True)
        try:
            thread.start()
        except BaseException:
            self._registry.release(key)
            raise
        return slot

    # -- search --------------------------------------------------------

    def search(self, query: str, *, limit: int = 10, policy: FilterPolicy) -> RecallResult:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query required")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        limit = min(limit, MAX_LIMIT)
        started = self.timer()
        deadline = started + self.total_timeout
        if self.deadline_monotonic is not None:
            deadline = min(deadline, self.deadline_monotonic)
        # The total budget pays for resolution as well as retrieval. Reserve
        # a short final window so a hung source cannot discard healthy hits.
        provider_deadline = deadline - min(0.05, max(0.0, deadline - started) / 10)
        active_order = tuple(name for name in self.order if self.config(name).weight > 0.0)
        active_lexical = frozenset(name for name in self.lexical() if name in active_order)
        decision = self.router.route(query, active_order, lexical=active_lexical)
        routed = tuple(
            name
            for name in decision.providers
            if name in self.providers and self.config(name).weight > 0.0
        )
        outcomes = self._recall(
            query, routed, limit=limit, policy=policy, deadline=provider_deadline,
        )
        fatal_mismatch = self._has_fatal_embedder_mismatch(outcomes)
        fallback_reason = ""
        if (
            not fatal_mismatch
            and routed
            and not any(item.report.status == "ok" for item in outcomes.values())
        ):
            rest = tuple(name for name in active_order if name not in routed)
            if rest and self.timer() < provider_deadline:
                fallback_reason = "routed_providers_failed"
                outcomes.update(
                    self._recall(
                        query, rest, limit=limit, policy=policy, deadline=provider_deadline,
                    )
                )
        tried = tuple(name for name in active_order if name in outcomes)
        if self._has_fatal_embedder_mismatch(outcomes):
            return self._fatal_embedder_mismatch(
                decision=decision,
                outcomes=outcomes,
                tried=tried,
                started=started,
            )
        ok = [name for name in tried if outcomes[name].report.status == "ok"]
        candidates = [candidate for name in ok for candidate in outcomes[name].candidates]
        resolutions, resolver_degraded = self._resolve(candidates, deadline=deadline)
        now = self.clock()
        verdicts: dict[str, Verdict] = {}
        change_event_ids: set[str] = set()
        affected_sources: set[str] = set()
        rejected_ids: set[str] = set()
        admission_rejections: tuple[tuple[str, str], ...] = ()
        if self.candidate_admit is not None:
            # Resolve and apply the normal metadata policy before any caller I/O.
            required_ids: dict[str, None] = {}
            optional_ids: dict[str, None] = {}
            required_sources: set[str] = set()
            optional_sources: set[str] = set()
            optional_names = self.candidate_admit_optional
            for candidate in candidates:
                resolved = resolutions.get((candidate.ref_kind, candidate.ref))
                if not isinstance(resolved, Resolution):
                    continue
                memory_id = resolved.memory_id
                if memory_id not in verdicts:
                    verdicts[memory_id] = self._verdict(resolved, policy, now)
                    if resolved.meta is not None and resolved.meta.is_change_event:
                        change_event_ids.add(memory_id)
                if not (
                    verdicts[memory_id].kept
                    and self._uses_candidate_admission(candidate.provider)
                ):
                    continue
                if candidate.provider in optional_names:
                    optional_ids[memory_id] = None
                    optional_sources.add(candidate.provider)
                else:
                    required_ids[memory_id] = None
                    required_sources.add(candidate.provider)
            # Adapter ids run first. A shared id must not wait behind a builtin
            # row that can time out or raise before the adapter is judged.
            for memory_id in required_ids:
                optional_ids.pop(memory_id, None)
            affected_sources = required_sources | optional_sources
            rejected_ids, admission_rejections, admission_failure = (
                self._check_candidate_admission(
                    (*required_ids, *optional_ids),
                    self.candidate_admit,
                    deadline=deadline,
                )
            )
            if admission_failure:
                # Builtin FTS joined the filter so a successful check pages only
                # eligible hits. A failed check degrades adapters only; builtin
                # hits stay, and the later row projection applies since/status.
                resolver_degraded["candidate_admission"] = admission_failure
                affected_sources -= optional_sources
                for name in required_sources:
                    outcomes[name].report = replace(
                        outcomes[name].report,
                        status=admission_failure,
                        reason=f"candidate_admission_{admission_failure}",
                    )
                ok = [name for name in ok if name not in required_sources]
        unresolved_refs: set[tuple[str, str]] = set()
        lists: list[tuple[str, list[str]]] = []
        first_candidate: dict[str, Candidate] = {}
        scores_by_id: dict[str, dict[str, float]] = {}
        segment_verdicts: dict[str, Verdict] = {}
        segment_lists: list[tuple[str, list[str]]] = []
        segment_first: dict[str, tuple[Candidate, SegmentResolution]] = {}
        for name in ok:
            kept: list[str] = []
            kept_segments: list[str] = []
            for candidate in outcomes[name].candidates:
                resolution = resolutions.get((candidate.ref_kind, candidate.ref))
                if resolution is None:
                    unresolved_refs.add((candidate.ref_kind, candidate.ref))
                    continue
                if isinstance(resolution, SegmentResolution):
                    key = resolution.key
                    seg_verdict = segment_verdicts.get(key)
                    if seg_verdict is None:
                        seg_verdict = segment_verdict(
                            source=resolution.source,
                            tenant=resolution.tenant,
                            privacy=resolution.privacy,
                            policy=policy,
                        )
                        segment_verdicts[key] = seg_verdict
                    if seg_verdict.kept and key not in kept_segments:
                        kept_segments.append(key)
                        segment_first.setdefault(key, (candidate, resolution))
                    continue
                memory_id = resolution.memory_id
                verdict = verdicts.get(memory_id)
                if verdict is None:
                    verdict = self._verdict(resolution, policy, now)
                    verdicts[memory_id] = verdict
                    if (
                        verdict.kept
                        and resolution.meta is not None
                        and resolution.meta.is_change_event
                    ):
                        change_event_ids.add(memory_id)
                if not verdict.kept or (name in affected_sources and memory_id in rejected_ids):
                    continue
                if memory_id not in kept:
                    kept.append(memory_id)
                    first_candidate.setdefault(memory_id, candidate)
                    scores_by_id.setdefault(memory_id, {})[name] = float(candidate.score)
            outcomes[name].report = replace(
                outcomes[name].report, kept=len(kept) + len(kept_segments),
            )
            lists.append((name, kept))
            if kept_segments:
                segment_lists.append((name, kept_segments))
        dropped: dict[str, int] = {}
        if unresolved_refs:
            dropped["unresolved"] = len(unresolved_refs)
        admission_drops = rejected_ids.difference(first_candidate)
        if admission_drops:
            dropped["caller_admission"] = len(admission_drops)
        mismatch = 0
        for verdict in verdicts.values():
            if verdict.reason is not None:
                dropped[verdict.reason] = dropped.get(verdict.reason, 0) + 1
            if verdict.privacy_mismatch:
                mismatch += 1
        for verdict in segment_verdicts.values():
            if verdict.reason is not None:
                dropped[verdict.reason] = dropped.get(verdict.reason, 0) + 1
        weights = {name: self.config(name).weight for name in ok}
        item_weights = {mid: verdict.weight for mid, verdict in verdicts.items() if verdict.kept}
        if self.fusion.mode == "fill":
            fused = fill_fuse(
                lists,
                primary_providers=self.fusion.primary_providers,
                memory_reserved_slots=self.fusion.memory_reserved_slots,
                weights=weights,
                item_weights=item_weights,
                k=self.rrf_k,
                limit=limit,
            )
        else:
            fused = rrf_fuse(
                lists, weights=weights, item_weights=item_weights, k=self.rrf_k, limit=limit
            )
        fail_closed = not ok
        segments: tuple[SegmentHit, ...] = ()
        if segment_lists and not fail_closed:
            fused_segments = rrf_fuse(
                segment_lists,
                weights={name: weights[name] for name, _ in segment_lists},
                k=self.rrf_k,
                limit=limit,
            )
            segments = tuple(
                _segment_hit(item, *segment_first[item.memory_id], segment_verdicts)
                for item in fused_segments
            )
        hits = (
            ()
            if fail_closed
            else tuple(
                RecallHit(
                    memory_id=item.memory_id,
                    score=item.score,
                    providers=item.providers,
                    ranks=item.ranks,
                    provider_scores=dict(scores_by_id.get(item.memory_id, {})),
                    labels=verdicts[item.memory_id].labels,
                    extra=_hit_extra(
                        first_candidate[item.memory_id],
                        is_event=item.memory_id in change_event_ids,
                    ),
                )
                for item in fused
            )
        )
        degraded = {
            name: _degraded_code(outcomes[name].report)
            for name in tried
            if outcomes[name].report.status != "ok"
        }
        versions = {
            name: outcomes[name].projection_version
            for name in ok
            if outcomes[name].projection_version
        }
        labels = RecallLabels(
            route=decision.kind,
            providers=tuple(ok),
            degraded=degraded,
            projection_versions=versions,
            fail_closed=fail_closed,
            fallback_reason=fallback_reason or ("all_providers_failed" if fail_closed else ""),
            resolvers_degraded=resolver_degraded,
        )
        metrics = RecallMetrics(
            total_ms=max(0.0, self.timer() - started) * 1000.0,
            route=decision.kind,
            providers=tuple(outcomes[name].report for name in tried),
            resolved=len(
                {res.memory_id for res in resolutions.values() if isinstance(res, Resolution)}
            ),
            returned=len(hits),
            dropped=dropped,
            privacy_source_mismatch=mismatch,
            resolver_errors=len(resolver_degraded),
            segments=len(segments),
        )
        self.last_metrics = metrics
        if self.metrics_sink is not None:
            try:
                self.metrics_sink(metrics)
            except Exception:  # noqa: BLE001 - metrics never break a search
                _log.warning("recall metrics sink failed")
        return RecallResult(
            hits=hits, labels=labels, metrics=metrics, segments=segments,
            _admission_rejections=admission_rejections,
        )

    def _has_fatal_embedder_mismatch(self, outcomes: Mapping[str, _Outcome]) -> bool:
        return any(
            item.report.reason == "embedder_mismatch"
            and bool(
                getattr(self.providers.get(name), "fail_closed_on_embedder_mismatch", False)
            )
            for name, item in outcomes.items()
        )

    def _fatal_embedder_mismatch(
        self,
        *,
        decision: RouteDecision,
        outcomes: Mapping[str, _Outcome],
        tried: Sequence[str],
        started: float,
    ) -> RecallResult:
        """Close the whole recall before resolve, filter or another provider's fusion."""

        degraded = {
            name: _degraded_code(outcomes[name].report)
            for name in tried
            if outcomes[name].report.status != "ok"
        }
        labels = RecallLabels(
            route=decision.kind,
            providers=(),
            degraded=degraded,
            projection_versions={},
            fail_closed=True,
            fallback_reason="embedder_mismatch",
        )
        metrics = RecallMetrics(
            total_ms=max(0.0, self.timer() - started) * 1000.0,
            route=decision.kind,
            providers=tuple(outcomes[name].report for name in tried),
            resolved=0,
            returned=0,
            dropped={},
            segments=0,
        )
        self.last_metrics = metrics
        if self.metrics_sink is not None:
            try:
                self.metrics_sink(metrics)
            except Exception:  # noqa: BLE001 - metrics never break a search
                _log.warning("recall metrics sink failed")
        return RecallResult(hits=(), labels=labels, metrics=metrics, segments=())

    # -- steps ---------------------------------------------------------

    def _verdict(self, resolution: Resolution, policy: FilterPolicy, now: datetime) -> Verdict:
        meta = resolution.meta
        if meta is not None and meta.memory_id != resolution.memory_id:
            return Verdict("id_mismatch")
        if self.admission is not None:
            return self.admission(meta, policy, now)
        return evaluate(meta, policy, now=now)

    def _check_candidate_admission(
        self, identifiers: tuple[str, ...], admit: CandidateAdmission, *, deadline: float,
    ) -> tuple[set[str], tuple[tuple[str, str], ...], Literal["timeout", "busy", "error"] | None]:
        if not identifiers:
            return set(), (), None

        def check() -> dict[str, str | None] | None:
            rejected: dict[str, str | None] = {}
            for memory_id in identifiers:
                if self.timer() >= deadline:
                    return None
                decision = admit(memory_id)
                if decision is not True:
                    rejected[memory_id] = decision if isinstance(decision, str) else None
            return rejected

        if self.timer() >= deadline:
            return set(identifiers), (), "timeout"
        slot = self._spawn("resolver:candidate_admission", 1, check)
        if slot is None:
            return set(identifiers), (), "busy"
        wait = min(MAX_WAIT_SECONDS, max(0.0, deadline - self.timer()))
        if not slot.done.wait(wait) or slot.finished_at > deadline:
            return set(identifiers), (), "timeout"
        if slot.error is not None:
            return set(identifiers), (), "error"
        # A worker that stops mid-batch returns no decisions.
        if not isinstance(slot.value, dict):
            return set(identifiers), (), "timeout"
        reasons = tuple((key, value) for key, value in slot.value.items() if value is not None)
        return set(slot.value), reasons, None

    def _recall(
        self,
        query: str,
        names: Sequence[str],
        *,
        limit: int,
        policy: FilterPolicy,
        deadline: float,
    ) -> dict[str, _Outcome]:
        outcomes: dict[str, _Outcome] = {}
        ordered = list(names)
        if self.fanout_limit is None:
            waves: list[list[str]] = [ordered]
        else:
            size = self.fanout_limit
            waves = [ordered[index : index + size] for index in range(0, len(ordered), size)]
        for wave in waves:
            running: list[tuple[str, _Slot, float, float, int, bool]] = []
            for name in wave:
                provider = self.providers[name]
                config = self.config(name)
                began = self.timer()
                source_deadline = self.source_deadlines.get(name, deadline)
                if began >= min(deadline, source_deadline):
                    outcomes[name] = _Outcome(ProviderReport(name, "timeout", "timeout"), [])
                    continue
                caller_admission = self._uses_candidate_admission(name)
                # Resolve and admit up to this provider's budget before fusion limits the output.
                max_candidates = config.budget.max_candidates
                validate: Callable[[object], _Outcome] | None = None
                if caller_admission:
                    fetch = max_candidates
                    validate = partial(
                        self._validated, name, latency=0.0, fetch=fetch, bounded=True,
                    )
                else:
                    fetch = min(limit * config.overfetch, max_candidates)
                slot = self._spawn(
                    f"provider:{name}",
                    config.max_inflight,
                    _provider_call(
                        provider, query, fetch, config.budget, policy, validate=validate,
                    ),
                )
                if slot is None:
                    outcomes[name] = _Outcome(ProviderReport(name, "busy", "busy"), [])
                    continue
                own_timeout = min(config.budget.timeout_seconds, MAX_WAIT_SECONDS)
                cutoff = min(source_deadline, began + own_timeout)
                running.append((name, slot, began, cutoff, fetch, caller_admission))
            for name, slot, began, own_deadline, fetch, caller_admission in running:
                cutoff = min(own_deadline, deadline)
                wait_seconds = min(MAX_WAIT_SECONDS, max(0.0, cutoff - self.timer()))
                if not slot.done.wait(timeout=wait_seconds) or slot.finished_at > cutoff:
                    outcomes[name] = _Outcome(
                        ProviderReport(name, "timeout", "timeout", self._ms(began)), []
                    )
                    continue
                latency = max(0.0, slot.finished_at - began) * 1000.0
                if slot.error is not None:
                    if isinstance(slot.error, ProviderUnavailable):
                        fallback_code = (
                            "embedder_mismatch"
                            if str(slot.error) == "embedder_mismatch"
                            else "unavailable"
                        )
                        reason = _code(getattr(slot.error, "code", None), fallback_code)
                        report = ProviderReport(name, "unavailable", reason, latency)
                    else:
                        report = ProviderReport(name, "error", "exception", latency)
                    outcomes[name] = _Outcome(report, [])
                    continue
                if isinstance(slot.value, _Unavailable):
                    report = ProviderReport(name, "unavailable", slot.value.reason, latency)
                    outcomes[name] = _Outcome(report, [])
                    continue
                if caller_admission:
                    assert isinstance(slot.value, _Outcome)
                    slot.value.report = replace(
                        slot.value.report, latency_ms=latency, caller_admission=True,
                    )
                    outcomes[name] = slot.value
                else:
                    outcomes[name] = self._validated(name, slot.value, latency, fetch)
        return outcomes

    def _validated(
        self, name: str, value: object, latency: float, fetch: int, *, bounded: bool = False,
    ) -> _Outcome:
        """Check a provider's return value. Never raises; bad output is ``invalid``."""

        try:
            if isinstance(value, str | bytes) or not isinstance(value, Sequence):
                return _Outcome(ProviderReport(name, "invalid", "not_a_sequence", latency), [])
            items: Iterable[Any]
            if bounded:
                total = len(value)
                items = islice(value, min(total, fetch))
            else:
                items = list(value)
                total = len(items)
            good: list[Candidate] = []
            invalid = 0
            for item in items:
                try:
                    validate_candidate(item)
                except Exception:  # noqa: BLE001 - any failure is an invalid candidate
                    invalid += 1
                    continue
                if item.provider != name:
                    invalid += 1
                    continue
                good.append(item)
            good = good[:fetch]
            version = _version(getattr(self.providers[name], "projection_version", ""))
        except Exception:  # noqa: BLE001 - hostile return value
            return _Outcome(ProviderReport(name, "invalid", "bad_output", latency), [])
        if total and not good:
            return _Outcome(
                ProviderReport(name, "invalid", "no_valid_candidates", latency, total, invalid), []
            )
        return _Outcome(ProviderReport(name, "ok", "", latency, total, invalid), good, version)

    def _resolve(
        self, candidates: Sequence[Candidate], *, deadline: float
    ) -> tuple[dict[tuple[str, str], AnyResolution], dict[str, str]]:
        """Resolve per ref kind in bounded workers. Failures leave refs unresolved."""

        by_kind: dict[str, set[str]] = {}
        for candidate in candidates:
            by_kind.setdefault(candidate.ref_kind, set()).add(candidate.ref)
        out: dict[tuple[str, str], AnyResolution] = {}
        degraded: dict[str, str] = {}
        running: list[tuple[str, list[str], _Slot]] = []
        for kind in sorted(by_kind):
            resolver = self.resolvers.get(kind)  # type: ignore[call-overload]
            if resolver is None:
                continue
            if self.timer() >= deadline:
                degraded[kind] = "timeout"
                continue
            refs = sorted(by_kind[kind])
            slot = self._spawn(f"resolver:{kind}", 1, _resolver_call(resolver, refs))
            if slot is None:
                degraded[kind] = "busy"
                continue
            running.append((kind, refs, slot))
        for kind, refs, slot in running:
            if (
                not slot.done.wait(timeout=min(MAX_WAIT_SECONDS, max(0.0, deadline - self.timer())))
                or slot.finished_at > deadline
            ):
                degraded[kind] = "timeout"
                continue
            if slot.error is not None:
                degraded[kind] = "error"
                if self.log_resolver_errors:
                    _log.warning("recall resolver for %s failed", kind)
                continue
            try:
                found = slot.value
                if not isinstance(found, Mapping):
                    raise TypeError("resolver must return a mapping")
                for ref in refs:
                    resolution = found.get(ref)
                    if (
                        type(resolution) is Resolution
                        and isinstance(resolution.memory_id, str)
                        and MEMORY_ID_RE.fullmatch(resolution.memory_id)
                        and (resolution.meta is None or type(resolution.meta) is MemoryMeta)
                    ):
                        out[(kind, ref)] = resolution
                    elif valid_segment(resolution):
                        out[(kind, ref)] = resolution  # type: ignore[assignment]
            except Exception:  # noqa: BLE001 - malformed resolver output
                degraded[kind] = "invalid"
        return out, degraded

    def _ms(self, began: float) -> float:
        return max(0.0, self.timer() - began) * 1000.0


def _provider_call(
    provider: RecallProvider,
    query: str,
    limit: int,
    budget: RecallBudget,
    policy: FilterPolicy,
    *,
    validate: Callable[[object], _Outcome] | None = None,
) -> Callable[[], object]:
    """Wrap availability, search, and optional validation in the bounded worker."""

    def call() -> object:
        try:
            availability = provider.available()
        except Exception:  # noqa: BLE001
            return _Unavailable("availability_error")
        if not isinstance(availability, Availability):
            return _Unavailable("availability_error")
        if not availability.available:
            return _Unavailable(_code(availability.reason, "unavailable"))
        value = provider.search(
            query, limit=limit, budget=budget, tenant=policy.tenant, as_of=policy.as_of
        )
        return validate(value) if validate is not None else value

    return call


def _resolver_call(resolver: Resolver, refs: list[str]) -> Callable[[], object]:
    def call() -> object:
        return resolver.resolve(refs)

    return call


def _hit_extra(candidate: Candidate, *, is_event: bool) -> dict[str, ExtraValue]:
    extra = dict(candidate.extra)
    if is_event:
        extra["kind"] = CHANGE_EVENT_KIND
    return extra


def _segment_hit(
    item: FusedHit,
    candidate: Candidate,
    resolution: SegmentResolution,
    verdicts: Mapping[str, Verdict],
) -> SegmentHit:
    return SegmentHit(
        source=resolution.source,
        ref=candidate.ref,
        path=resolution.path,
        anchor=resolution.anchor,
        title=resolution.title,
        snippet=resolution.snippet,
        score=item.score,
        providers=item.providers,
        ranks=item.ranks,
        labels=verdicts[item.memory_id].labels,
        privacy=resolution.privacy,
    )


def _degraded_code(report: ProviderReport) -> str:
    if not report.reason or report.reason == report.status:
        return report.status
    return f"{report.status}:{report.reason}"


__all__ = [
    "DEFAULT_TOTAL_TIMEOUT",
    "MAX_LIMIT",
    "Coordinator",
    "InflightRegistry",
    "ProviderConfig",
    "ProviderReport",
    "ProviderStatus",
    "RecallHit",
    "RecallLabels",
    "RecallMetrics",
    "RecallResult",
    "Router",
    "SegmentHit",
]
