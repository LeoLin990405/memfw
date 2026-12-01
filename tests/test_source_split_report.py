"""Tests for M6 source-split reporting (kernel SourceScope.hit_count & health.by_source)."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import pytest

from memfw.ports.types import Availability, Candidate, RecallBudget, RefKind
from memfw.recall.boundary import RecallBoundary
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

POLICY = FilterPolicy()


class _StubProvider:
    def __init__(
        self,
        name: str,
        candidates: Sequence[tuple[RefKind, str]] = (),
        *,
        available: Availability | None = None,
        block: threading.Event | None = None,
        tokenizer_reason: str = "",
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self._candidates = list(candidates)
        self._available = available or Availability.ok()
        self._block = block
        self.tokenizer_reason = tokenizer_reason
        self._error = error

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
    ) -> Sequence[Candidate]:
        del query, budget, tenant, as_of
        if self._error is not None:
            raise self._error
        if self._block is not None:
            self._block.wait(5.0)
        return [
            Candidate(
                ref=ref,
                ref_kind=ref_kind,
                score=1.0 / (idx + 1),
                provider=self.name,
                rank=idx + 1,
            )
            for idx, (ref_kind, ref) in enumerate(self._candidates[:limit])
        ]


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


def _meta(memory_id: str, *, privacy: str = "public") -> MemoryMeta:
    return MemoryMeta(memory_id=memory_id, tenant="", source="manual", privacy=privacy)


def _boundary(**overrides: Any) -> RecallBoundary:
    params: dict[str, Any] = {"tier": "fast", "filters": POLICY}
    params.update(overrides)
    return RecallBoundary(**params)


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("fts", "memory"),
        ("FTS", "memory"),
        ("  hybrid ", "memory"),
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
        ("memories-v2", "memory"),
        ("fts-zh", "memory"),
        ("local_memory", "memory"),
        ("notes", "notes"),
        ("note", "notes"),
        ("qmd-notes", "notes"),
        ("qmd_notes", "notes"),
        ("notes-fts", "notes"),
        ("note_chunk", "notes"),
        ("hybrid_notes", "notes"),
        ("conversations", "conversations"),
        ("conversation", "conversations"),
        ("conv", "conversations"),
        ("sessions", "conversations"),
        ("session", "conversations"),
        ("conv-v3", "conversations"),
        ("conv-notes", "conversations"),
        ("conversation_2", "conversations"),
        ("memory-notes", "notes"),
        ("sessions-1", "other"),
        ("custom-plugin", "other"),
        ("", "other"),
        ("   ", "other"),
    ],
)
def test_source_category_matrix(raw_name: str, expected: str) -> None:
    assert SOURCE_CATEGORIES == ("memory", "notes", "conversations")
    assert source_category(raw_name) == expected


def test_source_scope_hit_count_and_dedup_by_source_for_fused_hits() -> None:
    # "shared" comes from both fts and qmd; "fts-only" from fts; "qmd-only" dropped by limit=2.
    fts = _StubProvider(
        "fts",
        [("memory_id", "shared"), ("memory_id", "fts-only")],
    )
    qmd = _StubProvider(
        "qmd",
        [("memory_id", "shared"), ("memory_id", "qmd-dropped")],
    )
    notes = _StubProvider("notes", [("path", "Notes/a.md")])
    convs = _StubProvider("conversations", [("memory_id", "conv-1")])

    metas = {
        "shared": _meta("shared"),
        "fts-only": _meta("fts-only"),
        "qmd-dropped": _meta("qmd-dropped"),
        "conv-1": _meta("conv-1"),
    }
    seg = SegmentResolution(
        source="notes",
        path="Notes/a.md",
        anchor="top",
        title="A",
        snippet="note text",
        privacy="public",
    )
    kernel = RecallKernel(
        [fts, qmd, notes, convs],
        resolvers={
            "memory_id": _MemResolver(metas),
            "path": _SegResolver({"Notes/a.md": seg}),
        },
    )

    outcome = kernel.search(
        "shared query",
        _boundary(
            sources=("fts", "qmd", "notes", "conversations"),
            skip=frozenset({"conversations"}),
            limit=2,
        ),
    )

    assert len(outcome.hits) == 2
    by_name = {row.source: row for row in outcome.scope}
    # Both fts and qmd contributed to fused "shared" (ranked #1); qmd-dropped did not make top-2.
    assert by_name["fts"].candidate_count == 2
    assert by_name["fts"].hit_count == 2
    assert by_name["qmd"].candidate_count == 2
    assert by_name["qmd"].hit_count == 1
    # Segments are separate from outcome.hits and must NOT inflate SourceScope.hit_count.
    assert by_name["notes"].candidate_count == 1
    assert by_name["notes"].hit_count == 0
    assert by_name["conversations"].status == "skipped"
    assert by_name["conversations"].hit_count == 0

    health = health_for_outcome(outcome)
    by_source = health["by_source"]
    assert set(by_source) == {"memory", "notes", "conversations"}
    assert by_source["memory"] == {
        "status": "ok",
        "sources": ["fts", "qmd"],
        "ok_sources": ["fts", "qmd"],
        "degraded_sources": [],
        "candidate_count": 4,
        # Deduplicated: 2 unique hits in memory category (NOT fts 2 + qmd 1 = 3).
        "hit_count": 2,
    }
    assert by_source["notes"] == {
        "status": "ok",
        "sources": ["notes"],
        "ok_sources": ["notes"],
        "degraded_sources": [],
        "candidate_count": 1,
        "hit_count": 0,
    }
    assert by_source["conversations"] == {
        "status": "unavailable",
        "sources": ["conversations"],
        "ok_sources": [],
        "degraded_sources": ["conversations"],
        "candidate_count": 0,
        "hit_count": 0,
    }


def test_source_breakdown_statuses_fallback_forced_and_filtered_zero_hits() -> None:
    gate = threading.Event()
    fts = _StubProvider(
        "fts",
        [("memory_id", "priv-mem")],
        tokenizer_reason="fallback_forced",
    )
    qmd = _StubProvider("qmd", [("memory_id", "q1")], block=gate)
    metas = {"priv-mem": _meta("priv-mem", privacy="local-private"), "q1": _meta("q1")}
    kernel = RecallKernel(
        [fts, qmd],
        resolvers={"memory_id": _MemResolver(metas)},
    )
    try:
        outcome = kernel.search(
            "privacy filtered",
            _boundary(
                sources=("fts", "qmd"),
                timeout_seconds=0.05,
                total_timeout_seconds=0.2,
                filters=FilterPolicy(privacy_clearance=frozenset({"public"})),
            ),
        )
    finally:
        gate.set()

    by_name = {row.source: row for row in outcome.scope}
    assert outcome.found is False
    assert outcome.hits == ()
    assert by_name["fts"].status == "ok"
    assert by_name["fts"].reason == "fallback_forced"
    assert by_name["fts"].candidate_count == 1
    assert by_name["fts"].hit_count == 0
    assert by_name["qmd"].status == "timeout"
    assert by_name["qmd"].hit_count == 0

    health = health_for_outcome(outcome)
    assert health["mode"] == "empty"
    assert "fallback_forced:fts" in health["reasons"]
    assert "source_timeout:qmd" in health["reasons"]
    assert health["by_source"] == {
        "memory": {
            "status": "degraded",
            "sources": ["fts", "qmd"],
            "ok_sources": ["fts"],
            "degraded_sources": ["fts", "qmd"],
            "candidate_count": 1,
            "hit_count": 0,
        },
        "notes": {
            "status": "not_requested",
            "sources": [],
            "ok_sources": [],
            "degraded_sources": [],
            "candidate_count": 0,
            "hit_count": 0,
        },
        "conversations": {
            "status": "not_requested",
            "sources": [],
            "ok_sources": [],
            "degraded_sources": [],
            "candidate_count": 0,
            "hit_count": 0,
        },
    }


def test_source_breakdown_fallback_forced_single_ok_source_is_degraded() -> None:
    fts = _StubProvider(
        "fts",
        [("memory_id", "m1")],
        tokenizer_reason="fallback_forced",
    )
    kernel = RecallKernel([fts], resolvers={"memory_id": _MemResolver({"m1": _meta("m1")})})
    outcome = kernel.search("forced", _boundary(sources=("fts",)))
    assert outcome.scope[0].hit_count == 1
    assert outcome.scope[0].reason == "fallback_forced"

    health = health_for_outcome(outcome)
    assert health["mode"] == "degraded"
    assert health["by_source"]["memory"]["status"] == "degraded"
    assert health["by_source"]["memory"]["ok_sources"] == ["fts"]
    assert health["by_source"]["memory"]["degraded_sources"] == ["fts"]
    assert health["by_source"]["memory"]["hit_count"] == 1


def test_source_breakdown_handles_mapping_scope_and_other_category() -> None:
    scope = [
        {
            "source": "fts",
            "status": "ok",
            "reason": "",
            "candidate_count": 3,
            "hit_count": 2,
        },
        {
            "source": "custom-ext",
            "status": "unavailable",
            "reason": "unavailable",
            "candidate_count": 0,
            "hit_count": True,  # bool ignored safely
        },
    ]
    breakdown = source_breakdown_from_scope(scope)
    assert set(breakdown) == {"memory", "notes", "conversations", "other"}
    assert breakdown["memory"]["hit_count"] == 2
    assert breakdown["memory"]["status"] == "ok"
    assert breakdown["other"] == {
        "status": "unavailable",
        "sources": ["custom-ext"],
        "ok_sources": [],
        "degraded_sources": ["custom-ext"],
        "candidate_count": 0,
        "hit_count": 0,
    }

    fake_outcome = RecallOutcome(
        found=True,
        hits=(),
        partial=False,
        scope=(SourceScope("fts", "ok", "", 0, 0),),  # 5-arg backwards compatibility
    )
    assert fake_outcome.scope[0].hit_count == 0
    assert source_breakdown_for_outcome(fake_outcome)["memory"]["hit_count"] == 0


def test_derive_and_from_recall_preserve_six_keys_when_by_source_omitted() -> None:
    base = derive(result_count=1)
    assert set(base) == {"schema", "mode", "confidence", "reasons", "score_kind", "note"}

    rec = from_recall(
        {
            "degraded": {},
            "providers": ["fts", "hybrid"],
            "resolvers_degraded": {},
            "fail_closed": False,
            "fallback_reason": "",
        },
        None,
        result_count=1,
    )
    assert set(rec) == {"schema", "mode", "confidence", "reasons", "score_kind", "note"}

    with_split = derive(result_count=1, by_source={"memory": {"status": "ok"}})
    assert "by_source" in with_split
    assert with_split["by_source"] == {"memory": {"status": "ok"}}

    rec_split = from_recall(
        {
            "degraded": {},
            "providers": ["fts", "hybrid"],
            "resolvers_degraded": {},
            "fail_closed": False,
            "fallback_reason": "",
        },
        None,
        result_count=1,
        by_source={"memory": {"status": "ok"}},
    )
    assert rec_split["by_source"] == {"memory": {"status": "ok"}}


def test_cross_category_fused_hit_and_hits_fallback_edges() -> None:
    # A single fused hit spanning memory ("fts") and conversations ("conversations") credits both.
    fts = _StubProvider("fts", [("memory_id", "cross-1")])
    convs = _StubProvider("conversations", [("memory_id", "cross-1")])
    kernel = RecallKernel(
        [fts, convs],
        resolvers={"memory_id": _MemResolver({"cross-1": _meta("cross-1")})},
    )
    outcome = kernel.search("cross category", _boundary(sources=("fts", "conversations")))
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].hit_count == 1
    assert by_name["conversations"].hit_count == 1
    by_source = health_for_outcome(outcome)["by_source"]
    assert by_source["memory"]["hit_count"] == 1
    assert by_source["conversations"]["hit_count"] == 1

    # Non-empty hits without providers sum scope hit_count; empty hits=() zeroes it.
    scope = [
        {"source": "fts", "status": "ok", "candidate_count": 2, "hit_count": 2},
        {"source": "fts", "status": "ok", "candidate_count": -3, "hit_count": "bad"},
        {"source": "notes", "status": "ok", "candidate_count": 1, "hit_count": 1},
    ]
    no_prov = source_breakdown_from_scope(scope, hits=[{"id": "x"}])
    assert no_prov["memory"]["sources"] == ["fts"]
    assert no_prov["memory"]["candidate_count"] == 2
    assert no_prov["memory"]["hit_count"] == 2
    assert no_prov["notes"]["hit_count"] == 1

    empty_hits = source_breakdown_from_scope(scope, hits=())
    assert empty_hits["memory"]["hit_count"] == 0
    assert empty_hits["notes"]["hit_count"] == 0


def test_non_ok_statuses_clean_degraded_and_escalation_hit_recount() -> None:
    gate = threading.Event()
    fts = _StubProvider("fts", [("memory_id", "m1")])
    err_p = _StubProvider("qmd", [], error=RuntimeError("boom"))
    unavail_p = _StubProvider("bm25s", [], available=Availability.missing("offline"))
    slow_p = _StubProvider("vector", [("memory_id", "v1")], block=gate)
    kernel = RecallKernel(
        [fts, err_p, unavail_p, slow_p],
        resolvers={"memory_id": _MemResolver({"m1": _meta("m1"), "v1": _meta("v1")})},
    )
    try:
        outcome = kernel.search(
            "degraded matrix",
            _boundary(
                sources=("fts", "qmd", "bm25s", "vector", "notes"),
                timeout_seconds=0.05,
                total_timeout_seconds=0.25,
            ),
        )
    finally:
        gate.set()

    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].status == "ok" and by_name["fts"].hit_count == 1
    assert by_name["qmd"].status == "error" and by_name["qmd"].hit_count == 0
    assert by_name["bm25s"].status == "unavailable" and by_name["bm25s"].hit_count == 0
    assert by_name["vector"].status == "timeout" and by_name["vector"].hit_count == 0
    assert by_name["notes"].status == "skipped" and by_name["notes"].reason == "not_configured"
    assert by_name["notes"].hit_count == 0

    by_source = health_for_outcome(outcome)["by_source"]
    assert by_source["memory"]["status"] == "degraded"
    assert by_source["memory"]["ok_sources"] == ["fts"]
    assert by_source["memory"]["degraded_sources"] == ["qmd", "bm25s", "vector"]
    assert by_source["notes"]["status"] == "unavailable"

    # Escalation _fuse re-truncation recounts SourceScope.hit_count to match final hits.
    p1 = _StubProvider("fts", [("memory_id", "fts-1"), ("memory_id", "fts-2")])
    p2 = _StubProvider("qmd", [("memory_id", "fts-2"), ("memory_id", "qmd-dropped")])
    esc_kernel = RecallKernel(
        [p1, p2],
        resolvers={
            "memory_id": _MemResolver(
                {
                    "fts-1": _meta("fts-1"),
                    "fts-2": _meta("fts-2"),
                    "qmd-dropped": _meta("qmd-dropped"),
                }
            )
        },
    )
    esc_outcome = search_with_escalation(
        esc_kernel,
        "escalate",
        _boundary(sources=("fts", "conversations"), limit=2),
        [SourceHint(source="qmd", kind="project", benefit=1.0, cost=1.0)],
        max_steps=1,
    )
    assert esc_outcome.ids == ["fts-2", "fts-1"]
    esc_scope = {row.source: row for row in esc_outcome.scope}
    assert esc_scope["fts"].hit_count == 2
    assert esc_scope["qmd"].hit_count == 1
    assert esc_scope["conversations"].hit_count == 0


def test_no_top_10_memory_slot_reservation_alters_ranking() -> None:
    # M6 explicitly defers top-10 reserved memory slots; pure RRF ordering remains untouched.
    convs = _StubProvider(
        "conversations",
        [("memory_id", f"conv-{i}") for i in range(10)],
    )
    fts = _StubProvider("fts", [("memory_id", "mem-only")])
    metas = {f"conv-{i}": _meta(f"conv-{i}") for i in range(10)}
    metas["mem-only"] = _meta("mem-only")
    kernel = RecallKernel([convs, fts], resolvers={"memory_id": _MemResolver(metas)})
    outcome = kernel.search(
        "ranking order",
        _boundary(sources=("conversations", "fts"), limit=10),
    )
    assert outcome.ids[0] == "conv-0"
    assert outcome.ids[1] == "mem-only"
    assert len(outcome.ids) == 10
    assert "conv-9" not in outcome.ids  # purely rank-tied #10 dropped after earlier convs+mem-only
