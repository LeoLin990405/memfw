"""Contract tests for MEMFW_FORCE_FALLBACK. Both arms call the shipped functions.

``external`` leaves the variable unset. ``fallback`` sets one component name.
A behaviour that only one arm can assert is named in that test's docstring.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence

import pytest
from memfw_adapter_qmd.provider import MemorySettings, QmdMemoryProvider

from memfw.fallback import forced
from memfw.ports.fallback import forced as ports_forced
from memfw.ports.types import RecallBudget
from memfw.recall.boundary import RecallBoundary
from memfw.recall.conversations_provider import ConversationRecallProvider
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.simple_fts import SimpleFtsProvider, SimpleUnavailable
from memfw.retrieval.fusion_weights import fit_weights, weights_for
from memfw.retrieval.health import health_for_outcome
from memfw.retrieval.rerank import FakeReranker, OverlapReranker, rerank_for_tier

ROWS = (
    {"id": "a", "text": "alpha beta"},
    {"id": "b", "text": "beta"},
    {"id": "c", "text": "gamma"},
)
JUDGMENTS = {
    "qrels": {"q1": {"d1": 1}, "q2": {"d2": 1}},
    "runs": {
        "bm25s": {"q1": {"d1": 2.0, "d2": 0.1}, "q2": {"d1": 0.2, "d2": 1.5}},
        "dense": {"q1": {"d1": 0.4, "d2": 1.2}, "q2": {"d1": 1.1, "d2": 0.3}},
    },
}


def test_public_forced_is_the_ports_function() -> None:
    assert forced is ports_forced


@pytest.mark.parametrize(
    ("raw", "name", "want"),
    [
        ("", "simple", False),
        ("simple", "simple", True),
        ("simple", "qmd", False),
        (" simple , qmd ", "qmd", True),
        ("Simple", "simple", False),
        ("all", "datasketch", True),
        ("all", "nope", False),
        ("simple,nope", "nope", False),
        ("simple,nope", "simple", True),
        ("all,nope", "reranker", True),
    ],
)
def test_forced_reads_the_environment_every_call(
    monkeypatch: pytest.MonkeyPatch, raw: str, name: str, want: bool
) -> None:
    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", raw)
    assert forced(name) is want


def test_unset_variable_forces_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    assert forced("simple") is False
    assert forced("all") is False


class _MetaResolver:
    def __init__(self, metas: Mapping[str, MemoryMeta]) -> None:
        self.metas = dict(metas)

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {ref: Resolution(ref, self.metas[ref]) for ref in refs if ref in self.metas}


def _boundary(*sources: str) -> RecallBoundary:
    return RecallBoundary(tier="fast", filters=FilterPolicy(), sources=sources)


def _fts(loader: object, segment: object) -> SimpleFtsProvider:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    return SimpleFtsProvider(connection, loader=loader, segment=segment)  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_simple_ascii_row_survives_either_arm(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """The off arm is ``simple_unavailable`` because the extension is not installed.

    A loader that returns without registering ``simple`` cannot create the
    table. The off arm therefore uses a loader that fails, and proves the
    switch does not relabel that failure as ``fallback_forced``.
    """

    calls = {"loader": 0}

    def loader(_connection: sqlite3.Connection) -> None:
        calls["loader"] += 1
        raise SimpleUnavailable()

    def segment(text: str) -> str:
        return text

    if mode == "fallback":
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
    else:
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    provider = _fts(loader, segment)
    provider.index("memA", "zebra launch codename")
    rows = provider.search("zebra", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in rows] == ["memA"]
    assert provider.tokenizer == "unicode61"
    if mode == "external":
        assert provider.tokenizer_reason == "simple_unavailable"
        assert calls["loader"] == 1
    else:
        assert provider.tokenizer_reason == "fallback_forced"
        assert calls["loader"] == 0


def test_chinese_and_or_is_the_simple_fallback_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Known difference: only the fallback arm asserts jieba AND/OR.

    The external arm would need the simple extension. It is not installed
    here, so an injected loader is not evidence of simple's Chinese results.
    """

    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")

    def loader(_connection: sqlite3.Connection) -> None:
        raise AssertionError("loader")

    def segment(_text: str) -> str:
        raise AssertionError("segment")

    provider = _fts(loader, segment)
    provider.index("dock", "城北渡口把潮汐表钉在木牌上")
    provider.index("sign", "南门木牌写着停航")
    provider.index("rope", "仓库里只有旧绳子")
    both = provider.search("木牌潮汐", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in both] == ["dock"]
    either = provider.search("木牌绳子", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert {row.ref for row in either} == {"dock", "sign", "rope"}
    metas = {
        name: MemoryMeta(memory_id=name, tenant="", source="manual")
        for name in ("dock", "sign", "rope")
    }
    kernel = RecallKernel([provider], resolvers={"memory_id": _MetaResolver(metas)})
    outcome = kernel.search("潮汐表", _boundary("fts"))
    assert outcome.ids == ["dock"]
    assert outcome.partial is False
    assert outcome.scope[0].status == "ok"
    assert outcome.scope[0].reason == "fallback_forced"
    health = health_for_outcome(outcome)
    assert "fallback_forced:fts" in health["reasons"]
    assert health["mode"] == "degraded"


class _Share:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def search(self, query: str, *, limit: int = 10) -> dict[str, object]:
        self.queries.append(query)
        return {"results": [{"ref": f"app:sess@{limit}"}]}


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_conversation_query_shape(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Known difference: the conversation fallback sends the original query.

    It does not segment with jieba. That is the provider's existing fallback.
    """

    share = _Share()
    if mode == "fallback":
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")

        def segment(_text: str) -> str:
            raise AssertionError("segment")

        provider = ConversationRecallProvider(share, segment=segment)
        provider.search("北京", limit=2, budget=RecallBudget(), tenant="", as_of=None)
        assert share.queries == ["北京"]
        assert provider.tokenizer_reason == "fallback_forced"
    else:
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        provider = ConversationRecallProvider(share, segment=lambda text: text + " 切")
        provider.search("北京", limit=2, budget=RecallBudget(), tenant="", as_of=None)
        assert share.queries == ["北京 切"]
        assert provider.tokenizer_reason == ""


def _qmd() -> QmdMemoryProvider:
    settings = MemorySettings.from_mapping(
        {"manifest": "missing-manifest", "endpoint": "http://127.0.0.1:9/mcp"}
    )
    return QmdMemoryProvider(settings)


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_qmd_force_lets_fts_answer(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    if mode == "fallback":
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "qmd")
    else:
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    qmd = _qmd()
    availability = qmd.available()
    assert availability.available is False
    if mode == "fallback":
        assert qmd._client is None
        assert availability.reason == "fallback_forced"
    else:
        assert qmd._client is not None
        assert availability.reason != "fallback_forced"

    def loader(_connection: sqlite3.Connection) -> None:
        raise SimpleUnavailable()

    fts = _fts(loader, lambda text: text)
    fts.index("memA", "zebra launch codename")
    kernel = RecallKernel(
        [fts, qmd],
        resolvers={
            "memory_id": _MetaResolver(
                {"memA": MemoryMeta(memory_id="memA", tenant="", source="manual")}
            )
        },
    )
    outcome = kernel.search("zebra", _boundary("fts", "qmd"))
    assert outcome.ids == ["memA"]
    by_source = {row.source: row for row in outcome.scope}
    assert by_source["fts"].status == "ok"
    assert by_source["qmd"].status == "unavailable"
    assert outcome.partial is True
    health = health_for_outcome(outcome)
    assert "source_unavailable:qmd" in health["reasons"]
    if mode == "fallback":
        assert by_source["qmd"].reason == "fallback_forced"
        assert "fallback_forced:qmd" in health["reasons"]
        assert health["mode"] == "degraded"
    else:
        assert by_source["qmd"].reason != "fallback_forced"
        assert "fallback_forced:qmd" not in health["reasons"]


class _Boom:
    def rerank(
        self, query: str, candidates: Sequence[Mapping[str, object]]
    ) -> list[Mapping[str, object]]:
        del query, candidates
        raise AssertionError("reranker called")


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_reranker_switch(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Known difference: the rerank fallback does not add a health code.

    ``rerank_for_tier`` returns only the list. Health has no rerank scope row.
    """

    if mode == "fallback":
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "reranker")
        overlap = [row["id"] for row in OverlapReranker().rerank("beta", ROWS)]
        fast = rerank_for_tier("fast", "beta", ROWS, _Boom())
        balanced = rerank_for_tier("balanced", "beta", ROWS, _Boom())
        assert [row["id"] for row in fast] == overlap
        assert [row["id"] for row in balanced] == overlap
    else:
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
        fast = rerank_for_tier("fast", "beta", ROWS, FakeReranker(["c", "b", "a"]))
        assert [row["id"] for row in fast] == ["a", "b", "c"]
        balanced = rerank_for_tier("balanced", "beta", ROWS, FakeReranker(["c", "b", "a"]))
        assert [row["id"] for row in balanced] == ["c", "b", "a"]


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_ranx_fit_switch(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    if mode == "fallback":
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "ranx")
    else:
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    with pytest.raises(ValueError, match="^split$"):
        fit_weights(JUDGMENTS, split="held-out")
    if mode == "fallback":
        import builtins

        real_import = builtins.__import__

        def guarded(name: str, *args: object, **kwargs: object) -> object:
            if name == "ranx" or name.startswith("ranx."):
                raise AssertionError(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", guarded)
        fitted = fit_weights(JUDGMENTS, split="dev")
        assert fitted["reason"] == "fallback_forced"
        assert fitted["weights"] == {"fts": 1.0, "conversations": 1.0}
    else:
        fitted = fit_weights(JUDGMENTS, split="dev")
        assert fitted["reason"] == "ranx"
        assert set(fitted["weights"]) == {"bm25s", "dense"}
    assert weights_for("fast", ("fts", "qmd")) == {"fts": 1.0, "qmd": 1.0}


def test_datasketch_name_is_accepted_without_an_implementation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known difference: Gemini owns the datasketch fallback. This round only accepts the name."""

    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "datasketch")
    assert forced("datasketch") is True
    assert forced("simple") is False
    assert weights_for("fast", ("fts",)) == {"fts": 1.0}
