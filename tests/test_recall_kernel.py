"""Bounded recall entry: skip is not ok, a hung source keeps the other hits."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime

from memfw.ports.types import Availability, Candidate, RecallBudget
from memfw.recall.boundary import RecallBoundary
from memfw.recall.conversations_provider import ConversationRecallProvider
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.simple_fts import SimpleUnavailable, prepare_query
from memfw.retrieval.health import health_for_outcome

POLICY = FilterPolicy()


class FakeProvider:
    def __init__(
        self,
        name: str,
        refs: Sequence[str] = (),
        *,
        block: threading.Event | None = None,
    ) -> None:
        self.name = name
        self.refs = list(refs)
        self.block = block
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
        if self.block is not None:
            self.block.wait(5)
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
    def __init__(self, metas: Mapping[str, MemoryMeta]) -> None:
        self.metas = dict(metas)

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {ref: Resolution(ref, self.metas[ref]) for ref in refs if ref in self.metas}


def _meta(memory_id: str) -> MemoryMeta:
    return MemoryMeta(memory_id=memory_id, tenant="", source="manual")


def _kernel(*providers: FakeProvider) -> RecallKernel:
    metas = {ref: _meta(ref) for provider in providers for ref in provider.refs}
    metas.setdefault("a", _meta("a"))
    metas.setdefault("c", _meta("c"))
    return RecallKernel(providers, resolvers={"memory_id": MetaResolver(metas)})


def _boundary(**changes: object) -> RecallBoundary:
    values: dict[str, object] = {"tier": "fast", "filters": POLICY}
    values.update(changes)
    return RecallBoundary(**values)  # type: ignore[arg-type]


def test_hung_source_keeps_the_other_hits() -> None:
    release = threading.Event()
    fast = FakeProvider("fts", ["a"])
    hung = FakeProvider("conversations", ["c"], block=release)
    kernel = _kernel(fast, hung)
    started = time.monotonic()
    try:
        outcome = kernel.search(
            "bounded recall keeps finished hits",
            _boundary(timeout_seconds=0.05, total_timeout_seconds=1.0),
        )
    finally:
        release.set()
    assert time.monotonic() - started < 2.0
    assert outcome.ids == ["a"]
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].status == "ok"
    assert by_name["conversations"].status == "timeout"
    assert outcome.partial is True
    assert outcome.found is True


def test_skipped_source_is_not_ok_and_blocks_not_found() -> None:
    fast = FakeProvider("fts", [])
    other = FakeProvider("conversations", [])
    kernel = _kernel(fast, other)
    outcome = kernel.search(
        "bounded recall skip",
        _boundary(sources=("fts", "conversations"), skip=frozenset({"fts"})),
    )
    assert fast.calls == 0
    assert other.calls > 0
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["fts"].status == "skipped"
    assert by_name["fts"].reason == "caller_skip"
    assert by_name["fts"].status != "ok"
    assert outcome.found is False
    assert outcome.partial is True
    health = health_for_outcome(outcome)
    assert "source_skipped:fts" in health["reasons"]
    assert health["mode"] == "empty"
    assert "no_match" not in health["reasons"]


def test_all_ok_empty_is_not_found() -> None:
    kernel = _kernel(FakeProvider("fts", []), FakeProvider("conversations", []))
    outcome = kernel.search("bounded recall empty", _boundary())
    assert outcome.found is False
    assert outcome.partial is False
    assert {row.status for row in outcome.scope} == {"ok"}
    health = health_for_outcome(outcome)
    assert health["mode"] == "empty"
    assert "no_match" in health["reasons"]


def test_unknown_tier_rejects_before_search() -> None:
    provider = FakeProvider("fts", ["a"])
    kernel = _kernel(provider)
    try:
        kernel.search("bounded recall", _boundary(tier="unsupported"))
    except ValueError as exc:
        assert str(exc) == "tier"
    else:
        raise AssertionError("unsupported tier ran")
    assert provider.calls == 0


def test_missing_conversation_provider_is_skipped() -> None:
    kernel = _kernel(FakeProvider("fts", ["a"]))
    outcome = kernel.search("bounded recall", _boundary())
    by_name = {row.source: row for row in outcome.scope}
    assert by_name["conversations"].status == "skipped"
    assert by_name["conversations"].reason == "not_configured"
    assert outcome.partial is True
    assert outcome.ids == ["a"]


def test_deadline_does_not_call_providers() -> None:
    provider = FakeProvider("fts", ["a"])
    values = iter((0.0, 10.0))

    def timer() -> float:
        return next(values)

    kernel = RecallKernel(
        [provider],
        resolvers={"memory_id": MetaResolver({"a": _meta("a")})},
        timer=timer,
    )
    outcome = kernel.search(
        "bounded recall deadline",
        _boundary(sources=("fts",), total_timeout_seconds=4.0),
    )
    assert provider.calls == 0
    assert outcome.scope[0].status == "skipped"
    assert outcome.scope[0].reason == "deadline"
    assert outcome.found is False
    assert outcome.partial is True


def test_default_order_matches_unweighted_coordinator() -> None:
    from memfw.recall import Coordinator
    from memfw.recall.routing import AllProvidersRouter

    left = FakeProvider("fts", ["a", "b"])
    right = FakeProvider("qmd", ["b", "c"])
    metas = {name: _meta(name) for name in "abc"}
    resolvers = {"memory_id": MetaResolver(metas)}
    kernel = RecallKernel([left, right], resolvers=resolvers)
    outcome = kernel.search(
        "memory design notes overall",
        _boundary(sources=("fts", "qmd")),
    )
    again_left = FakeProvider("fts", ["a", "b"])
    again_right = FakeProvider("qmd", ["b", "c"])
    direct = Coordinator(
        [again_left, again_right], resolvers=resolvers, router=AllProvidersRouter()
    )
    result = direct.search("memory design notes overall", limit=10, policy=POLICY)
    assert outcome.ids == result.ids
    assert outcome.ids[0] == "b"


def test_prepare_query_keeps_the_original_when_segmentation_is_empty() -> None:
    def empty(_: str) -> str:
        return "  "

    def boom(_: str) -> str:
        raise SimpleUnavailable()

    kept, reason = prepare_query("北京", empty)
    assert kept == "北京"
    assert reason == "simple_unavailable"
    kept, reason = prepare_query("北京", boom)
    assert kept == "北京"
    assert reason == "simple_unavailable"
    kept, reason = prepare_query("北京", lambda text: text)
    assert kept == "北京"
    assert reason == ""


def test_fts_fallback_still_returns_rows_when_simple_is_missing() -> None:
    from memfw.recall.simple_fts import SimpleFtsProvider

    def refuse(_: sqlite3.Connection) -> None:
        raise SimpleUnavailable()

    connection = sqlite3.connect(":memory:")
    provider = SimpleFtsProvider(
        connection, loader=refuse, segment=lambda _text: ""
    )
    assert provider.tokenizer_reason == "simple_unavailable"
    connection.execute(
        "INSERT INTO memfw_boundary_fts(memory_id, body) VALUES (?, ?)",
        ("memA", "zebra launch codename"),
    )
    rows = provider.search("zebra", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in rows] == ["memA"]


def test_missing_simple_finds_fabricated_chinese_through_the_kernel() -> None:
    from memfw.recall.simple_fts import SimpleFtsProvider, extension_load_reason

    assert extension_load_reason() in {"enabled", "attribute_missing", "sqlite_error"}

    def refuse(_: sqlite3.Connection) -> None:
        raise SimpleUnavailable()

    # The kernel runs this provider on the coordinator's worker thread.
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(connection, loader=refuse, segment=lambda _text: "")
    assert provider.tokenizer_reason == "simple_unavailable"
    provider.index("dock", "城北渡口把潮汐表钉在木牌上")
    provider.index("sign", "南门木牌写着停航")
    provider.index("rope", "仓库里只有旧绳子")
    stored = connection.execute(
        "SELECT body FROM memfw_boundary_fts WHERE memory_id = ?",
        ("dock",),
    ).fetchone()
    assert stored is not None
    assert " " in stored[0]
    assert "潮汐" in stored[0]

    both = provider.search(
        "木牌潮汐", limit=5, budget=RecallBudget(), tenant="", as_of=None
    )
    assert [row.ref for row in both] == ["dock"]
    tide = provider.search("潮汐表", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in tide] == ["dock"]
    either = provider.search(
        "木牌绳子", limit=5, budget=RecallBudget(), tenant="", as_of=None
    )
    assert {row.ref for row in either} == {"dock", "sign", "rope"}

    kernel = RecallKernel(
        [provider],
        resolvers={
            "memory_id": MetaResolver(
                {"dock": _meta("dock"), "sign": _meta("sign"), "rope": _meta("rope")}
            )
        },
    )
    outcome = kernel.search("潮汐表", _boundary(sources=("fts",)))
    assert outcome.found is True
    assert outcome.partial is False
    assert outcome.ids == ["dock"]
    assert outcome.scope[0].status == "ok"
    assert outcome.scope[0].reason == ""


class _Share:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def search(self, query: str, *, limit: int = 10) -> dict[str, object]:
        self.queries.append(query)
        return {"results": [{"ref": f"app:sess@{limit}", "snippet": "hidden body"}]}


def test_conversation_provider_uses_share_search_and_drops_snippet() -> None:
    share = _Share()
    provider = ConversationRecallProvider(share, segment=lambda text: text + " 切")
    rows = provider.search(
        "北京", limit=3, budget=RecallBudget(), tenant="", as_of=None
    )
    assert share.queries == ["北京 切"]
    assert rows[0].ref == "app:sess@3"
    assert rows[0].extra == {"kind": "conversation"}
    assert "hidden" not in str(rows[0].extra)
    failed = ConversationRecallProvider(share, segment=lambda _text: "")
    failed.search("北京", limit=2, budget=RecallBudget(), tenant="", as_of=None)
    assert failed.tokenizer_reason == "simple_unavailable"
    assert share.queries[-1] == "北京"


def test_fast_boundary_defaults_filters() -> None:
    boundary = RecallBoundary(tier="fast")
    assert boundary.filters == FilterPolicy()
    assert boundary.sources is None
    assert boundary.skip == frozenset()


def test_skip_outside_sources_is_scoped_and_not_partial() -> None:
    fts = FakeProvider("fts", ["a"])
    other = FakeProvider("qmd", ["z"])
    kernel = _kernel(fts, other)
    outcome = kernel.search(
        "bounded recall",
        _boundary(sources=("fts",), skip=frozenset({"qmd", "missing"})),
    )
    assert other.calls == 0
    assert outcome.ids == ["a"]
    assert outcome.partial is False
    by_name = {row.source: row for row in outcome.scope}
    assert set(by_name) == {"fts", "qmd"}
    assert by_name["qmd"].status == "skipped"
    assert by_name["qmd"].reason == "caller_skip"
    assert by_name["qmd"].candidate_count == 0
    assert by_name["qmd"].elapsed_ms == 0
