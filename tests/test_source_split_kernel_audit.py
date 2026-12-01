"""Audit & regression tests for source-split recall (contracts/source-split-report-v1.md)."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.ports.types import Availability, Candidate, RecallBudget, RefKind
from memfw.recall.boundary import RecallBoundary
from memfw.recall.coordinator import InflightRegistry, ProviderConfig, RecallHit
from memfw.recall.escalate import SourceHint, search_with_escalation
from memfw.recall.kernel import RecallKernel, RecallOutcome, SourceScope
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution, SegmentResolution
from memfw.retrieval.health import (
    SOURCE_CATEGORIES,
    derive,
    from_recall,
    health_for_outcome,
    source_breakdown_for_outcome,
    source_breakdown_from_scope,
    source_category,
)
from memfw.runtime import build_runtime

POLICY = FilterPolicy()


class _AuditProvider:
    def __init__(
        self,
        name: str,
        candidates: Sequence[tuple[RefKind, str] | Candidate] = (),
        *,
        available: Availability | None = None,
        block: threading.Event | None = None,
        entered: threading.Event | None = None,
        tokenizer_reason: str = "",
        error: Exception | None = None,
        raw_override: object = None,
    ) -> None:
        self.name = name
        self._candidates = list(candidates)
        self._available = available or Availability.ok()
        self._block = block
        self._entered = entered
        self.tokenizer_reason = tokenizer_reason
        self._error = error
        self._raw_override = raw_override

    def available(self) -> Availability:
        return self._available

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Any:
        del query, budget, tenant, as_of
        if self._entered is not None:
            self._entered.set()
        if self._error is not None:
            raise self._error
        if self._block is not None:
            self._block.wait(5.0)
        if self._raw_override is not None:
            return self._raw_override
        out: list[Candidate] = []
        for idx, item in enumerate(self._candidates[:limit]):
            if isinstance(item, Candidate):
                out.append(item)
            else:
                ref_kind, ref = item
                out.append(
                    Candidate(
                        ref=ref,
                        ref_kind=ref_kind,
                        score=1.0 / (idx + 1),
                        provider=self.name,
                        rank=idx + 1,
                    )
                )
        return out


class _MemResolver:
    def __init__(self, metas: Mapping[str, MemoryMeta]) -> None:
        self._metas = dict(metas)

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {ref: Resolution(ref, self._metas[ref]) for ref in refs if ref in self._metas}


class _SegResolver:
    def __init__(self, segments: Mapping[str, SegmentResolution]) -> None:
        self._segments = dict(segments)

    def resolve(self, refs: Sequence[str]) -> Mapping[str, SegmentResolution]:
        return {ref: self._segments[ref] for ref in refs if ref in self._segments}


def _meta(
    memory_id: str,
    *,
    privacy: str = "public",
    tenant: str = "",
    is_change_event: bool = False,
) -> MemoryMeta:
    return MemoryMeta(
        memory_id=memory_id,
        tenant=tenant,
        source="manual",
        privacy=privacy,
        is_change_event=is_change_event,
    )


def _boundary(**overrides: Any) -> RecallBoundary:
    params: dict[str, Any] = {"tier": "fast", "filters": POLICY}
    params.update(overrides)
    return RecallBoundary(**params)


def _hit(
    memory_id: str,
    providers: tuple[str, ...],
    *,
    is_event: bool = False,
) -> RecallHit:
    return RecallHit(
        memory_id=memory_id,
        score=0.5,
        providers=providers,
        ranks={p: 1 for p in providers},
        provider_scores={p: 1.0 for p in providers},
        extra={"kind": "change-event"} if is_event else {},
    )


# ---------------------------------------------------------------------------
# §2 SOURCE_CATEGORIES & source_category matrix + precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        # conversations exact & prefixes
        ("conversations", "conversations"),
        ("conversation", "conversations"),
        ("conv", "conversations"),
        ("sessions", "conversations"),
        ("session", "conversations"),
        ("conversations-v2", "conversations"),
        ("conversations_live", "conversations"),
        ("conversation-main", "conversations"),
        ("conversation_2", "conversations"),
        ("conv-local", "conversations"),
        ("conv_archive", "conversations"),
        # notes exact, prefixes, suffixes
        ("notes", "notes"),
        ("note", "notes"),
        ("qmd-notes", "notes"),
        ("qmd_notes", "notes"),
        ("notes-fts", "notes"),
        ("notes_vec", "notes"),
        ("note-chunk", "notes"),
        ("note_kw", "notes"),
        ("hybrid-notes", "notes"),
        ("hybrid_notes", "notes"),
        # memory exact, prefixes, suffixes
        ("fts", "memory"),
        ("hybrid", "memory"),
        ("vector", "memory"),
        ("dense", "memory"),
        ("bm25", "memory"),
        ("bm25s", "memory"),
        ("qdrant", "memory"),
        ("qmd", "memory"),
        ("memory", "memory"),
        ("memories", "memory"),
        ("vault", "memory"),
        ("pageindex", "memory"),
        ("graphrag", "memory"),
        ("lightrag", "memory"),
        ("memory-custom", "memory"),
        ("memory_extra", "memory"),
        ("memories-a", "memory"),
        ("memories_b", "memory"),
        ("fts-zh", "memory"),
        ("fts_en", "memory"),
        ("custom-memory", "memory"),
        ("custom_memory", "memory"),
        # Precedence: conversations -> notes -> memory -> other
        ("conv-notes", "conversations"),
        ("conv_memory", "conversations"),
        ("notes-memory", "notes"),
        ("note_memory", "notes"),
        ("memory-notes", "notes"),
        ("fts_notes", "notes"),
        # Normalization & other
        ("  QMD-Notes \n", "notes"),
        ("\tFTS ", "memory"),
        ("SESSIONS", "conversations"),
        ("sessions-1", "other"),
        ("session_1", "other"),
        ("vault-2", "other"),
        ("qmd-2", "other"),
        ("unknown-src", "other"),
        ("???", "other"),
        ("", "other"),
        ("   ", "other"),
    ],
)
def test_source_category_complete_matrix_and_precedence(raw_name: str, expected: str) -> None:
    assert SOURCE_CATEGORIES == ("memory", "notes", "conversations")
    assert source_category(raw_name) == expected


# ---------------------------------------------------------------------------
# §3 & §4 Non-masking across all 3 categories & all status / fallback modes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_category", "healthy_categories"),
    [
        ("memory", ("notes", "conversations")),
        ("notes", ("memory", "conversations")),
        ("conversations", ("memory", "notes")),
    ],
)
@pytest.mark.parametrize(
    ("mode_case", "expected_cat_status"),
    [
        ("not_requested", "not_requested"),
        ("caller_skip", "unavailable"),
        ("not_configured", "unavailable"),
        ("deadline", "unavailable"),
        ("timeout", "unavailable"),
        ("unavailable", "unavailable"),
        ("error", "unavailable"),
        ("invalid", "unavailable"),
        ("busy", "unavailable"),
        ("fallback_forced", "degraded"),
    ],
)
def test_non_masking_for_each_category_and_status(
    bad_category: str,
    healthy_categories: tuple[str, str],
    mode_case: str,
    expected_cat_status: str,
) -> None:
    """Degradation/omission in one source is never hidden by healthy sibling sources or mode."""

    source_names = {
        "memory": "fts",
        "notes": "notes",
        "conversations": "conversations",
    }
    bad_name = source_names[bad_category]
    healthy_hits_per_cat = 4

    providers: list[Any] = []
    metas: dict[str, MemoryMeta] = {}
    for cat in healthy_categories:
        pname = source_names[cat]
        refs: list[tuple[RefKind, str]] = []
        for idx in range(healthy_hits_per_cat):
            mid = f"{cat}-{idx}"
            refs.append(("memory_id", mid))
            metas[mid] = _meta(mid)
        providers.append(_AuditProvider(pname, refs))

    gate = threading.Event()
    entered = threading.Event()
    inflight = InflightRegistry()
    skip: frozenset[str] = frozenset()
    timeout_seconds = 0.5
    total_timeout_seconds = 1.5
    requested = [source_names[c] for c in SOURCE_CATEGORIES]

    bad_hit_id = f"{bad_category}-fb"
    metas[bad_hit_id] = _meta(bad_hit_id)

    if mode_case == "not_requested":
        requested = [source_names[c] for c in healthy_categories]
    elif mode_case == "caller_skip":
        skip = frozenset({bad_name})
        providers.append(_AuditProvider(bad_name, [("memory_id", bad_hit_id)]))
    elif mode_case == "not_configured":
        pass  # bad_name omitted from providers
    elif mode_case == "deadline":
        providers.append(_AuditProvider(bad_name, [("memory_id", bad_hit_id)]))
    elif mode_case == "timeout":
        timeout_seconds = 0.05
        total_timeout_seconds = 0.5
        providers.append(_AuditProvider(bad_name, [("memory_id", bad_hit_id)], block=gate))
    elif mode_case == "unavailable":
        providers.append(
            _AuditProvider(bad_name, [], available=Availability.missing("offline"))
        )
    elif mode_case == "error":
        providers.append(_AuditProvider(bad_name, [], error=RuntimeError("boom")))
    elif mode_case == "invalid":
        providers.append(_AuditProvider(bad_name, [], raw_override="not-a-sequence"))
    elif mode_case == "busy":
        # Occupy bad_name's inflight slot before running kernel.search
        blocker_provider = _AuditProvider(
            bad_name, [("memory_id", bad_hit_id)], block=gate, entered=entered
        )
        blocker_kernel = RecallKernel(
            [blocker_provider],
            resolvers={"memory_id": _MemResolver(metas)},
            inflight=inflight,
        )
        t = threading.Thread(
            target=lambda: blocker_kernel.search(
                "hold slot",
                _boundary(
                    sources=(bad_name,),
                    timeout_seconds=1.0,
                    total_timeout_seconds=2.0,
                ),
            ),
            daemon=True,
        )
        t.start()
        assert entered.wait(2.0)
        providers.append(_AuditProvider(bad_name, [("memory_id", bad_hit_id)]))
    elif mode_case == "fallback_forced":
        providers.append(
            _AuditProvider(
                bad_name,
                [("memory_id", bad_hit_id)],
                tokenizer_reason="fallback_forced",
            )
        )

    try:
        if mode_case == "deadline":
            # Construct a direct outcome representing healthy siblings + deadline-skipped source
            # (search_with_escalation _unsent can also produce deadline alongside healthy siblings).
            base_kernel = RecallKernel(
                providers,
                resolvers={"memory_id": _MemResolver(metas)},
            )
            base_out = base_kernel.search(
                "healthy siblings",
                _boundary(sources=tuple(source_names[c] for c in healthy_categories), limit=20),
            )
            outcome = RecallOutcome(
                found=base_out.found,
                hits=base_out.hits,
                partial=True,
                scope=base_out.scope + (SourceScope(bad_name, "skipped", "deadline", 0, 0, 0),),
            )
        else:
            kernel = RecallKernel(
                providers,
                resolvers={"memory_id": _MemResolver(metas)},
                inflight=inflight,
            )
            outcome = kernel.search(
                "audit query",
                _boundary(
                    sources=tuple(requested),
                    skip=skip,
                    limit=20,
                    timeout_seconds=timeout_seconds,
                    total_timeout_seconds=total_timeout_seconds,
                ),
            )
    finally:
        gate.set()

    by_name = {row.source: row for row in outcome.scope}
    if mode_case != "not_requested":
        assert bad_name in by_name
        if mode_case == "fallback_forced":
            assert by_name[bad_name].status == "ok"
            assert by_name[bad_name].reason == "fallback_forced"
            assert by_name[bad_name].hit_count == 1
        else:
            assert by_name[bad_name].status != "ok"
            assert by_name[bad_name].hit_count == 0
    else:
        assert bad_name not in by_name

    health = health_for_outcome(outcome)
    by_source = health["by_source"]
    assert set(by_source) == {"memory", "notes", "conversations"}

    # Healthy categories remain fully healthy with their 4 hits, never hidden.
    for hcat in healthy_categories:
        hname = source_names[hcat]
        assert by_source[hcat] == {
            "status": "ok",
            "sources": [hname],
            "ok_sources": [hname],
            "degraded_sources": [],
            "candidate_count": healthy_hits_per_cat,
            "hit_count": healthy_hits_per_cat,
        }

    # Degraded/missing category exposes its exact per-source status regardless of aggregate hits!
    bad_entry = by_source[bad_category]
    assert bad_entry["status"] == expected_cat_status
    if mode_case == "not_requested":
        assert bad_entry == {
            "status": "not_requested",
            "sources": [],
            "ok_sources": [],
            "degraded_sources": [],
            "candidate_count": 0,
            "hit_count": 0,
        }
        assert health["mode"] == "full"
    elif mode_case == "fallback_forced":
        assert bad_entry == {
            "status": "degraded",
            "sources": [bad_name],
            "ok_sources": [bad_name],
            "degraded_sources": [bad_name],
            "candidate_count": 1,
            "hit_count": 1,
        }
        assert health["mode"] == "degraded"
        assert f"fallback_forced:{bad_name}" in health["reasons"]
    else:
        assert bad_entry["sources"] == [bad_name]
        assert bad_entry["ok_sources"] == []
        assert bad_entry["degraded_sources"] == [bad_name]
        assert bad_entry["hit_count"] == 0
        assert health["mode"] == "degraded"


def test_partial_category_degradation_not_masked_by_healthy_sibling_in_same_category() -> None:
    """Inside memory, healthy fts with high hits cannot mask degraded qmd/bm25s."""

    fts = _AuditProvider("fts", [("memory_id", f"m{i}") for i in range(6)])
    qmd = _AuditProvider("qmd", [], available=Availability.missing("embedder_mismatch"))
    bad_cand = Candidate(ref="x", ref_kind="memory_id", score=1.0, provider="wrong_name", rank=1)
    bm25s = _AuditProvider("bm25s", [], raw_override=[bad_cand, bad_cand])
    notes = _AuditProvider("notes", [("memory_id", f"n{i}") for i in range(4)])

    metas = {f"m{i}": _meta(f"m{i}") for i in range(6)}
    metas.update({f"n{i}": _meta(f"n{i}") for i in range(4)})

    kernel = RecallKernel(
        [fts, qmd, bm25s, notes],
        resolvers={"memory_id": _MemResolver(metas)},
    )
    outcome = kernel.search(
        "partial memory degradation",
        _boundary(sources=("fts", "qmd", "bm25s", "notes"), limit=20),
    )

    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].hit_count == 6
    assert by_name["qmd"].status == "unavailable"
    assert by_name["qmd"].reason == "embedder_mismatch"
    assert by_name["qmd"].hit_count == 0
    # bm25s returned 2 invalid candidates -> candidate_count == 2, invalid status, hit_count == 0
    assert by_name["bm25s"].status == "invalid"
    assert by_name["bm25s"].candidate_count == 2
    assert by_name["bm25s"].hit_count == 0

    health = health_for_outcome(outcome)
    mem_bucket = health["by_source"]["memory"]
    assert mem_bucket == {
        "status": "degraded",
        "sources": ["fts", "qmd", "bm25s"],
        "ok_sources": ["fts"],
        "degraded_sources": ["qmd", "bm25s"],
        "candidate_count": 8,
        "hit_count": 6,
    }
    assert health["by_source"]["notes"]["status"] == "ok"
    assert health["by_source"]["notes"]["hit_count"] == 4
    assert health["by_source"]["conversations"]["status"] == "not_requested"
    assert "embedder_mismatch:qmd" in health["reasons"]
    assert "source_error:bm25s" in health["reasons"]


# ---------------------------------------------------------------------------
# §3 candidate_count vs hit_count, FilterPolicy, limit, and segments exclusion
# ---------------------------------------------------------------------------


def test_candidate_count_vs_hit_count_filters_limit_and_segments_excluded() -> None:
    # fts yields 4 raw candidates (with limit=4):
    # - m-priv: dropped by FilterPolicy (privacy)
    # - m-unres: dropped as unresolved
    # - Notes/s1.md: resolved to SegmentResolution (goes to segments, NOT hits)
    # - m-top1: 1 surviving memory
    # qmd yields 4 valid memories; combined 5 surviving memories are truncated by limit=4.
    fts = _AuditProvider(
        "fts",
        [
            ("memory_id", "m-priv"),
            ("memory_id", "m-unres"),
            ("path", "Notes/s1.md"),
            ("memory_id", "m-top1"),
        ],
    )
    qmd = _AuditProvider(
        "qmd",
        [("memory_id", f"q{i}") for i in range(1, 5)],
    )
    notes = _AuditProvider("notes", [("path", "Notes/s1.md"), ("path", "Notes/s2.md")])
    metas = {
        "m-priv": _meta("m-priv", privacy="local-private"),
        "m-top1": _meta("m-top1"),
        **{f"q{i}": _meta(f"q{i}") for i in range(1, 5)},
    }
    segments = {
        "Notes/s1.md": SegmentResolution(
            source="notes",
            path="Notes/s1.md",
            anchor="h1",
            title="T1",
            snippet="S1",
            privacy="public",
        ),
        "Notes/s2.md": SegmentResolution(
            source="notes",
            path="Notes/s2.md",
            anchor="h2",
            title="T2",
            snippet="S2",
            privacy="public",
        ),
    }
    kernel = RecallKernel(
        [fts, qmd, notes],
        resolvers={"memory_id": _MemResolver(metas), "path": _SegResolver(segments)},
    )
    outcome = kernel.search(
        "filter and segment audit",
        _boundary(
            sources=("fts", "qmd", "notes"),
            limit=4,
            filters=FilterPolicy(privacy_clearance=frozenset({"none"})),
        ),
    )

    assert len(outcome.hits) == 4
    assert "m-top1" in outcome.ids
    assert "q4" not in outcome.ids  # dropped by limit=4 truncation
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].candidate_count == 4
    assert by_name["fts"].hit_count == 1
    assert by_name["qmd"].candidate_count == 4
    assert by_name["qmd"].hit_count == 3
    assert by_name["notes"].candidate_count == 2
    assert by_name["notes"].hit_count == 0

    by_source = health_for_outcome(outcome)["by_source"]
    assert by_source["memory"]["candidate_count"] == 8
    assert by_source["memory"]["hit_count"] == 4
    assert by_source["notes"]["candidate_count"] == 2
    assert by_source["notes"]["hit_count"] == 0


def test_kernel_deadline_skip_all_categories() -> None:
    fts = _AuditProvider("fts", [("memory_id", "m1")])
    notes = _AuditProvider("notes", [("memory_id", "n1")])
    convs = _AuditProvider("conversations", [("memory_id", "c1")])
    ticks = iter((0.0, 10.0))

    kernel = RecallKernel(
        [fts, notes, convs],
        resolvers={
            "memory_id": _MemResolver(
                {"m1": _meta("m1"), "n1": _meta("n1"), "c1": _meta("c1")}
            )
        },
        timer=lambda: next(ticks),
    )
    outcome = kernel.search(
        "deadline skip",
        _boundary(sources=("fts", "notes", "conversations"), total_timeout_seconds=4.0),
    )
    assert outcome.found is False
    assert outcome.partial is True
    for row in outcome.scope:
        assert row.status == "skipped"
        assert row.reason == "deadline"
        assert row.candidate_count == 0
        assert row.hit_count == 0

    health = health_for_outcome(outcome)
    assert health["mode"] == "empty"
    for cat in SOURCE_CATEGORIES:
        assert health["by_source"][cat]["status"] == "unavailable"
        assert health["by_source"][cat]["hit_count"] == 0
        assert health["by_source"][cat]["ok_sources"] == []
        assert len(health["by_source"][cat]["degraded_sources"]) == 1


# ---------------------------------------------------------------------------
# §3.3 & §4.3 Shared hit dedup vs fallback scope sum
# ---------------------------------------------------------------------------


def test_shared_hit_credit_dedup_and_fallback_scope_sum() -> None:
    scope = [
        SourceScope("fts", "ok", "", 3, 5, 2),
        SourceScope("qmd", "ok", "", 4, 7, 1),
        SourceScope("notes", "ok", "", 2, 3, 1),
        SourceScope("conversations", "ok", "", 2, 4, 1),
    ]
    # Shared memory hit ("fts", "qmd") + fts-only hit + cross-category ("notes", "conversations")
    hits = (
        _hit("m-shared", ("fts", "qmd")),
        _hit("m-fts", ("fts",)),
        _hit("cross", ("notes", "conversations")),
    )
    deduped = source_breakdown_from_scope(scope, hits=hits)
    assert deduped["memory"]["hit_count"] == 2
    assert deduped["memory"]["candidate_count"] == 7
    assert deduped["notes"]["hit_count"] == 1
    assert deduped["conversations"]["hit_count"] == 1

    # hits=None or hits without providers falls back to summing SourceScope.hit_count
    sum_none = source_breakdown_from_scope(scope, hits=None)
    assert sum_none["memory"]["hit_count"] == 3  # 2 + 1
    sum_no_provs = source_breakdown_from_scope(scope, hits=[{"id": "opaque"}])
    assert sum_no_provs["memory"]["hit_count"] == 3
    # Empty providers sequence on a non-event hit also triggers fallback sum per §4.3.2
    sum_empty_provs = source_breakdown_from_scope(scope, hits=[{"id": "opaque", "providers": []}])
    assert sum_empty_provs["memory"]["hit_count"] == 3

    # hits=() explicitly means 0 hits
    zero_hits = source_breakdown_from_scope(scope, hits=())
    assert zero_hits["memory"]["hit_count"] == 0
    assert zero_hits["notes"]["hit_count"] == 0


# ---------------------------------------------------------------------------
# Multi-wave escalation, change-event handling, duplicate sources & skips
# ---------------------------------------------------------------------------


def test_multi_wave_escalation_recounts_hits_and_preserves_fallback_forced() -> None:
    fts = _AuditProvider(
        "fts",
        [("memory_id", "m1"), ("memory_id", "m2")],
        tokenizer_reason="fallback_forced",
    )
    notes = _AuditProvider("notes", [("memory_id", "m2"), ("memory_id", "n1")])
    qmd = _AuditProvider("qmd", [("memory_id", "m1"), ("memory_id", "q1")])
    metas = {mid: _meta(mid) for mid in ("m1", "m2", "n1", "q1")}

    kernel = RecallKernel(
        [fts, notes, qmd],
        resolvers={"memory_id": _MemResolver(metas)},
    )
    catalog = (
        SourceHint(source="notes", kind="category", benefit=3.0, cost=1.0),
        SourceHint(source="qmd", kind="category", benefit=2.0, cost=1.0),
    )
    # conversations missing -> partial=True so escalation runs all 2 steps
    outcome = search_with_escalation(
        kernel,
        "multi wave audit",
        _boundary(sources=("fts", "conversations"), limit=2),
        catalog,
        max_steps=2,
    )

    assert len(outcome.hits) == 2
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].reason == "fallback_forced"
    assert by_name["fts"].hit_count == sum("fts" in h.providers for h in outcome.hits)
    assert by_name["notes"].hit_count == sum("notes" in h.providers for h in outcome.hits)
    assert by_name["qmd"].hit_count == sum("qmd" in h.providers for h in outcome.hits)
    assert by_name["conversations"].status == "skipped"
    assert by_name["conversations"].hit_count == 0

    health = health_for_outcome(outcome)
    assert "fallback_forced:fts" in health["reasons"]
    assert health["by_source"]["memory"]["status"] == "degraded"
    assert health["by_source"]["memory"]["ok_sources"] == ["fts", "qmd"]
    assert health["by_source"]["memory"]["degraded_sources"] == ["fts"]
    assert health["by_source"]["memory"]["hit_count"] == sum(
        1 for h in outcome.hits if any(source_category(p) == "memory" for p in h.providers)
    )
    assert health["by_source"]["conversations"]["status"] == "unavailable"


def test_change_event_only_hits_do_not_leak_scope_hit_count_into_by_source() -> None:
    """Change-event hits belong to the events channel and must not inflate memory/notes/conv."""

    scope = [
        SourceScope("fts", "ok", "", 2, 4, 2),
        SourceScope("events", "ok", "", 2, 4, 2),
    ]
    event_hits = (_hit("evt-1", ("fts",), is_event=True),)
    breakdown = source_breakdown_from_scope(scope, hits=event_hits)
    assert set(breakdown) == {"memory", "notes", "conversations"}
    assert breakdown["memory"]["hit_count"] == 0

    # Mixed [change-event, ordinary memory hit] counts only the ordinary hit
    mixed_hits = (_hit("evt-1", ("fts",), is_event=True), _hit("m-1", ("fts",)))
    mixed_breakdown = source_breakdown_from_scope(scope, hits=mixed_hits)
    assert mixed_breakdown["memory"]["hit_count"] == 1


def test_kernel_events_and_all_scopes_keep_events_separate_from_by_source() -> None:
    fts = _AuditProvider(
        "fts",
        [("memory_id", "mem-1"), ("memory_id", "evt-1"), ("memory_id", "evt-2")],
    )
    metas = {
        "mem-1": _meta("mem-1", is_change_event=False),
        "evt-1": _meta("evt-1", is_change_event=True),
        "evt-2": _meta("evt-2", is_change_event=True),
    }
    kernel = RecallKernel([fts], resolvers={"memory_id": _MemResolver(metas)})

    evt_out = kernel.search(
        "events only",
        _boundary(sources=("fts",), scope="events", limit=5),
    )
    assert set(evt_out.ids) == {"evt-1", "evt-2"}
    evt_scope = {row.source: row for row in evt_out.scope}
    assert evt_scope["fts"].hit_count == 0
    assert evt_scope["events"].hit_count == 2
    evt_health = health_for_outcome(evt_out)
    assert set(evt_health["by_source"]) == {"memory", "notes", "conversations"}
    assert evt_health["by_source"]["memory"]["hit_count"] == 0

    all_out = kernel.search(
        "both channels",
        _boundary(sources=("fts",), scope="all", limit=5),
    )
    assert all_out.ids == ["mem-1"]
    assert {ev.memory_id for ev in all_out.events} == {"evt-1", "evt-2"}
    all_scope = {row.source: row for row in all_out.scope}
    assert all_scope["fts"].hit_count == 1
    assert all_scope["events"].hit_count == 2
    all_health = health_for_outcome(all_out)
    assert set(all_health["by_source"]) == {"memory", "notes", "conversations"}
    assert all_health["by_source"]["memory"]["hit_count"] == 1


def test_escalation_events_scope_keeps_provider_hits_zero_and_updates_events() -> None:
    fts = _AuditProvider("fts", [("memory_id", "evt-1"), ("memory_id", "evt-3")])
    qmd = _AuditProvider("qmd", [("memory_id", "evt-2")])
    metas = {
        "evt-1": _meta("evt-1", is_change_event=True),
        "evt-2": _meta("evt-2", is_change_event=True),
        "evt-3": _meta("evt-3", is_change_event=True),
    }
    kernel = RecallKernel([fts, qmd], resolvers={"memory_id": _MemResolver(metas)})

    evt_esc = search_with_escalation(
        kernel,
        "events escalate",
        _boundary(sources=("fts", "conversations"), scope="events", limit=2),
        [SourceHint(source="qmd", kind="category", benefit=1.0, cost=1.0)],
        max_steps=1,
    )
    assert len(evt_esc.hits) == 2
    assert evt_esc.events == ()
    esc_scope = {row.source: row for row in evt_esc.scope}
    assert esc_scope["fts"].hit_count == 0
    assert esc_scope["qmd"].hit_count == 0
    assert esc_scope["conversations"].hit_count == 0
    assert esc_scope["events"].hit_count == 2
    assert health_for_outcome(evt_esc)["by_source"]["memory"]["hit_count"] == 0


def test_escalation_outside_skip_does_not_duplicate_scope_or_flip_partial() -> None:
    empty_fts = _AuditProvider("fts", [])
    mem_qmd = _AuditProvider("qmd", [("memory_id", "m1")])
    mem_notes = _AuditProvider("notes", [("memory_id", "m2")])
    mem_kernel = RecallKernel(
        [empty_fts, mem_qmd, mem_notes],
        resolvers={"memory_id": _MemResolver({"m1": _meta("m1"), "m2": _meta("m2")})},
    )
    skip_esc = search_with_escalation(
        mem_kernel,
        "outside skip",
        _boundary(sources=("fts",), skip=frozenset({"notes"}), limit=5),
        [SourceHint(source="qmd", kind="category", benefit=1.0, cost=1.0)],
        max_steps=1,
    )
    assert [row.source for row in skip_esc.scope] == ["fts", "notes", "qmd"]
    assert skip_esc.partial is False
    assert skip_esc.ids == ["m1"]


def test_duplicate_boundary_sources_do_not_crash_or_duplicate_scope() -> None:
    fts = _AuditProvider("fts", [("memory_id", "m1")])
    kernel = RecallKernel([fts], resolvers={"memory_id": _MemResolver({"m1": _meta("m1")})})

    outcome = kernel.search(
        "dedup requested",
        _boundary(sources=("fts", "fts"), limit=5),
    )
    assert outcome.ids == ["m1"]
    assert [row.source for row in outcome.scope] == ["fts"]
    assert outcome.scope[0].hit_count == 1

    skipped = kernel.search(
        "dedup skipped",
        _boundary(sources=("fts", "fts"), skip=frozenset({"fts"})),
    )
    assert [row.source for row in skipped.scope] == ["fts"]
    assert skipped.scope[0].status == "skipped"
    assert skipped.scope[0].hit_count == 0


# ---------------------------------------------------------------------------
# §4.2, §4.3 Backward compat, "other" omission, zero leakage
# ---------------------------------------------------------------------------


def test_backward_compat_five_arg_six_keys_other_omission_and_zero_weight() -> None:
    s5 = SourceScope("fts", "ok", "", 2, 5)
    assert s5.hit_count == 0

    base = derive(result_count=0)
    assert set(base) == {"schema", "mode", "confidence", "reasons", "score_kind", "note"}
    assert "by_source" not in base

    rec = from_recall(
        {
            "degraded": {},
            "providers": ["fts"],
            "resolvers_degraded": {},
            "fail_closed": False,
            "fallback_reason": "",
        },
        None,
        result_count=1,
    )
    assert set(rec) == {"schema", "mode", "confidence", "reasons", "score_kind", "note"}
    assert "by_source" not in rec

    # Empty source name or events row must NOT create an "other" bucket
    no_other = source_breakdown_from_scope(
        [
            {"source": "", "status": "error", "candidate_count": 1, "hit_count": 1},
            {"source": "   ", "status": "error", "candidate_count": 1, "hit_count": 1},
            SourceScope("events", "ok", "", 3, 2, 2),
        ],
        hits=(),
    )
    assert set(no_other) == {"memory", "notes", "conversations"}

    # Zero-weight provider is omitted from scope & by_source
    fts = _AuditProvider("fts", [("memory_id", "m1")])
    zero = _AuditProvider("custom-zero", [("memory_id", "m2")])
    kernel = RecallKernel(
        [fts, zero],
        resolvers={"memory_id": _MemResolver({"m1": _meta("m1"), "m2": _meta("m2")})},
        provider_configs={"custom-zero": ProviderConfig(weight=0.0)},
    )
    outcome = kernel.search("zero weight", _boundary(sources=("fts", "custom-zero")))
    assert [r.source for r in outcome.scope] == ["fts"]
    assert "other" not in health_for_outcome(outcome)["by_source"]


def test_zero_leakage_of_query_title_snippet_or_path() -> None:
    secret_query = "QUERY_SENTINEL_9981"
    secret_path = "Notes/SECRET_DIR_8812/secret_file_7734.md"
    secret_title = "SECRET_TITLE_5544"
    secret_snippet = "SECRET_SNIPPET_3322"

    fts = _AuditProvider("fts", [("memory_id", "m-secret")])
    notes = _AuditProvider("notes", [("path", secret_path)])
    kernel = RecallKernel(
        [fts, notes],
        resolvers={
            "memory_id": _MemResolver({"m-secret": _meta("m-secret")}),
            "path": _SegResolver(
                {
                    secret_path: SegmentResolution(
                        source="notes",
                        path=secret_path,
                        anchor="sec",
                        title=secret_title,
                        snippet=secret_snippet,
                        privacy="public",
                    )
                }
            ),
        },
    )
    outcome = kernel.search(
        secret_query,
        _boundary(sources=("fts", "notes", "conversations")),
    )
    health_json = json.dumps(health_for_outcome(outcome), ensure_ascii=False)
    scope_repr = repr(outcome.scope)
    breakdown_json = json.dumps(source_breakdown_for_outcome(outcome), ensure_ascii=False)
    for text in (health_json, scope_repr, breakdown_json):
        for sentinel in (secret_query, secret_path, secret_title, secret_snippet):
            assert sentinel not in text


def test_runtime_build_recall_kernel_end_to_end_source_split(tmp_path: Path) -> None:
    from memfw.core.repository import Repository
    from memfw.index import MemoryIndex
    from memfw.notes import NotesIndex

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add("Synthetic Memory Alpha", "audit kernel calibration alpha", memory_id="m-alpha")
    MemoryIndex(repo.index_path).rebuild(repo)

    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    (notes_root / "runbook.md").write_text(
        "---\nprivacy: public\n---\n# Runbook\n\ncalibration procedure\n",
        encoding="utf-8",
    )
    notes_db = tmp_path / "notes.sqlite3"
    NotesIndex(notes_db).index(notes_root)
    repo.configure(
        {
            "runtime": {
                "recall": {
                    "notes": {
                        "root": str(notes_root),
                        "index": str(notes_db),
                        "legacy_privacy": "public",
                    }
                }
            }
        }
    )

    runtime = build_runtime(vault, record_access=False)
    kernel = runtime.build_recall_kernel()
    # Verify kh: scheme resolver is wired without breaking memory SourceScope.hit_count
    assert "path" in kernel.resolvers
    resolved = kernel.resolvers["path"].resolve(["kh:runbook.md#Runbook"])
    assert "kh:runbook.md#Runbook" in resolved

    outcome = kernel.search(
        "calibration",
        _boundary(sources=("fts", "conversations"), limit=5),
    )

    assert outcome.ids == ["m-alpha"]
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].status == "ok"
    assert by_name["fts"].hit_count == 1
    assert by_name["conversations"].status == "skipped"
    assert by_name["conversations"].reason == "not_configured"
    assert by_name["conversations"].hit_count == 0

    health = health_for_outcome(outcome)
    assert health["by_source"]["memory"]["status"] == "ok"
    assert health["by_source"]["memory"]["hit_count"] == 1
    assert health["by_source"]["notes"]["status"] == "not_requested"
    assert health["by_source"]["conversations"]["status"] == "unavailable"
