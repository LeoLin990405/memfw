"""Escalation adds one catalog source at a time and does not invent one."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from memfw.ports.types import Availability, Candidate, RecallBudget
from memfw.recall.boundary import RecallBoundary
from memfw.recall.escalate import (
    SourceHint,
    expand_query,
    next_source,
    search_with_escalation,
)
from memfw.recall.kernel import RecallKernel, SourceScope
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution

POLICY = FilterPolicy()


class FakeProvider:
    def __init__(self, name: str, refs: Sequence[str] = ()) -> None:
        self.name = name
        self.refs = list(refs)
        self.calls = 0
        self.lexical = True

    def available(self) -> Availability:
        self.calls += 1
        return Availability.ok()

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
        self.calls += 1
        return [
            Candidate(
                ref=ref,
                ref_kind="memory_id",
                score=1.0 / (index + 1),
                provider=self.name,
                rank=index + 1,
            )
            for index, ref in enumerate(self.refs[:limit])
        ]


class MetaResolver:
    def __init__(self, metas: dict[str, MemoryMeta]) -> None:
        self.metas = metas

    def resolve(self, refs: Sequence[str]) -> dict[str, Resolution]:
        return {ref: Resolution(ref, self.metas[ref]) for ref in refs if ref in self.metas}


def _meta(memory_id: str) -> MemoryMeta:
    return MemoryMeta(memory_id=memory_id, tenant="", source="manual")


def _kernel(*providers: FakeProvider) -> RecallKernel:
    metas = {ref: _meta(ref) for provider in providers for ref in provider.refs}
    metas.setdefault("a", _meta("a"))
    return RecallKernel(providers, resolvers={"memory_id": MetaResolver(metas)})


def _boundary(**changes: object) -> RecallBoundary:
    values: dict[str, object] = {
        "tier": "fast",
        "filters": POLICY,
        "sources": ("fts",),
    }
    values.update(changes)
    return RecallBoundary(**values)  # type: ignore[arg-type]


def test_expand_query_returns_nothing() -> None:
    assert expand_query("造出来的问句") == ()


def test_next_source_picks_the_higher_ratio_and_ignores_experience() -> None:
    scope = (SourceScope("fts", "skipped", "not_configured", 0, 0),)
    catalog = (
        SourceHint("pages", "folder", benefit=1.0, cost=1.0),
        SourceHint("notes", "category", benefit=3.0, cost=1.0),
    )
    assert next_source(scope, catalog, experience=("pages",)) == "notes"


def test_empty_catalog_does_not_call_another_provider() -> None:
    notes = FakeProvider("notes", ["a"])
    kernel = _kernel(FakeProvider("fts", []), notes)
    outcome = search_with_escalation(kernel, "empty catalog", _boundary(), ())
    assert notes.calls == 0
    assert outcome.found is False
    assert [row.source for row in outcome.scope] == ["fts"]


def test_one_step_adds_only_the_best_catalog_source() -> None:
    notes = FakeProvider("notes", ["a"])
    pages = FakeProvider("pages", ["a"])
    kernel = _kernel(notes, pages)
    catalog = (
        SourceHint("pages", "folder", benefit=1.0, cost=1.0),
        SourceHint("notes", "category", benefit=4.0, cost=2.0),
    )
    outcome = search_with_escalation(
        kernel, "one step", _boundary(), catalog, max_steps=1
    )
    assert notes.calls > 0
    assert pages.calls == 0
    assert outcome.ids == ["a"]
    assert "notes" in {row.source for row in outcome.scope}


def test_two_steps_stop_before_a_third_source() -> None:
    notes = FakeProvider("notes", [])
    pages = FakeProvider("pages", ["a"])
    extra = FakeProvider("extra", ["a"])
    kernel = _kernel(notes, pages, extra)
    catalog = (
        SourceHint("notes", "category", benefit=3.0, cost=1.0),
        SourceHint("pages", "folder", benefit=2.0, cost=1.0),
        SourceHint("extra", "project", benefit=1.0, cost=1.0),
    )
    outcome = search_with_escalation(
        kernel, "two steps", _boundary(), catalog, max_steps=2
    )
    assert notes.calls > 0
    assert pages.calls > 0
    assert extra.calls == 0
    assert outcome.ids == ["a"]


def test_max_steps_above_two_rejects_before_search() -> None:
    notes = FakeProvider("notes", ["a"])
    kernel = _kernel(FakeProvider("fts", ["a"]), notes)
    try:
        search_with_escalation(
            kernel,
            "too many",
            _boundary(),
            (SourceHint("notes", "category", benefit=1.0, cost=1.0),),
            max_steps=3,
        )
    except ValueError as exc:
        assert str(exc) == "max_steps"
    else:
        raise AssertionError("max_steps ran")
    assert notes.calls == 0


def test_found_false_escalates_exactly_one_catalog_source() -> None:
    notes = FakeProvider("notes", ["a"])
    pages = FakeProvider("pages", ["a"])
    kernel = _kernel(FakeProvider("fts", []), notes, pages)
    outcome = search_with_escalation(
        kernel,
        "complete empty",
        _boundary(),
        (
            SourceHint("notes", "category", benefit=9.0, cost=1.0),
            SourceHint("pages", "folder", benefit=1.0, cost=1.0),
        ),
    )
    assert notes.calls > 0
    assert pages.calls == 0
    assert outcome.found is True
    assert outcome.ids == ["a"]
    assert "notes" in {row.source for row in outcome.scope}


def test_escalation_searches_only_the_new_source_and_fuses() -> None:
    fts = FakeProvider("fts", ["kept"])
    notes = FakeProvider("notes", ["added"])
    kernel = _kernel(fts, notes)
    outcome = search_with_escalation(
        kernel,
        "only the new source",
        _boundary(sources=("fts", "conversations")),
        (SourceHint("notes", "category", benefit=2.0, cost=1.0),),
    )
    assert fts.calls == 2
    assert notes.calls == 2
    assert outcome.ids == ["kept", "added"]
    assert {row.source for row in outcome.scope} >= {"fts", "notes", "conversations"}
    assert outcome.partial is True


def test_deadline_records_the_unsent_source() -> None:
    notes = FakeProvider("notes", ["a"])
    kernel = _kernel(notes)
    calls = {"n": 0}

    def clock() -> float:
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 10.0

    outcome = search_with_escalation(
        kernel,
        "deadline",
        _boundary(),
        (SourceHint("notes", "task_type", benefit=1.0, cost=1.0),),
        timer=clock,
    )
    assert notes.calls == 0
    assert outcome.found is False
    assert outcome.partial is True
    assert outcome.scope[-1].source == "notes"
    assert outcome.scope[-1].status == "skipped"
    assert outcome.scope[-1].reason == "deadline"
