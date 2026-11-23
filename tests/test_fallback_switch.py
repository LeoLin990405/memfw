"""Contract tests for MEMFW_FORCE_FALLBACK. Both arms call the shipped functions.

``external`` leaves the variable unset. ``fallback`` sets one component name.
A behaviour that only one arm can assert is named in that test's docstring.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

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
from memfw.recall.simple_fts import SimpleFtsProvider, SimpleUnavailable, segment_with_library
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


def _library_file(path: str) -> str:
    if os.path.isfile(path):
        return path
    suffixed = path + ".dylib"
    if os.path.isfile(suffixed):
        return suffixed
    return ""


def _require_library() -> str:
    path = os.environ.get("MEMFW_SIMPLE_PATH", "")
    if not path:
        pytest.skip("MEMFW_SIMPLE_PATH not set")
    if not _library_file(path):
        pytest.skip("MEMFW_SIMPLE_PATH file missing")
    return path


def _other_form(path: str) -> str:
    if path.endswith(".dylib"):
        return path[: -len(".dylib")]
    return path + ".dylib"


@pytest.mark.parametrize("form", ["given", "other"])
def test_real_simple_extension_answers_chinese_and_ascii(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """Known difference: the extension's jieba_query is AND only.

    ``木牌绳子`` stays empty. The unicode61 fallback ORs when AND is empty.
    """

    given = _require_library()
    path = given if form == "given" else _other_form(given)
    monkeypatch.setenv("MEMFW_SIMPLE_PATH", path)
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(connection)
    assert provider.tokenizer == "simple"
    assert provider.tokenizer_reason == ""
    provider.index("dock", "城北渡口把潮汐表钉在木牌上")
    provider.index("sign", "南门木牌写着停航")
    provider.index("rope", "仓库里只有旧绳子")
    provider.index("memA", "zebra launch codename")
    both = provider.search("木牌潮汐", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in both] == ["dock"]
    either = provider.search("木牌绳子", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in either] == []
    zebra = provider.search("zebra", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert [row.ref for row in zebra] == ["memA"]


def test_force_simple_does_not_load_a_real_library(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _require_library()
    monkeypatch.setenv("MEMFW_SIMPLE_PATH", path)
    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
    calls: list[str] = []

    def spy(connection: sqlite3.Connection, library: str) -> None:
        del connection
        calls.append(library)

    monkeypatch.setattr("memfw.recall.simple_fts.load_simple", spy)
    provider = SimpleFtsProvider(sqlite3.connect(":memory:"))
    assert calls == []
    assert provider.tokenizer == "unicode61"
    assert provider.tokenizer_reason == "fallback_forced"


def test_real_simple_finds_chinese_mixed_and_pinyin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMFW_SIMPLE_PATH", _require_library())
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    provider = SimpleFtsProvider(sqlite3.connect(":memory:"))
    assert provider.tokenizer == "simple"
    assert provider.tokenizer_reason == ""
    provider.index("cn", "梯度下降是一种优化算法")
    provider.index("mix", "BM25 算法用来给文档打分")
    provider.index("py", "拼音检索用 tidu xiajiang 这个例子")

    def ids(query: str) -> list[str]:
        rows = provider.search(query, limit=5, budget=RecallBudget(), tenant="", as_of=None)
        return [row.ref for row in rows]

    assert "cn" in ids("梯度下降")
    assert "mix" in ids("BM25算法")
    assert "cn" in ids("tidu")


def test_simple_query_and_jieba_query_hit_counts() -> None:
    """Record both query functions. The provider default stays simple_query."""

    library = _library_file(_require_library())
    dictionary = os.path.join(os.path.dirname(library), "dict")
    if not os.path.isdir(dictionary):
        pytest.skip("sibling dict directory missing")
    connection = sqlite3.connect(":memory:")
    connection.enable_load_extension(True)
    try:
        connection.load_extension(library)
    finally:
        connection.enable_load_extension(False)
    connection.execute("CREATE VIRTUAL TABLE t USING fts5(id UNINDEXED, body, tokenize='simple')")
    connection.executemany(
        "INSERT INTO t(id, body) VALUES (?, ?)",
        (
            ("cn", "梯度下降是一种优化算法"),
            ("mix", "BM25 算法用来给文档打分"),
            ("py", "拼音检索用 tidu xiajiang 这个例子"),
        ),
    )
    connection.execute("SELECT jieba_dict(?)", (dictionary,))
    counts: dict[str, dict[str, int]] = {}
    for query in ("梯度下降", "BM25算法", "tidu"):
        counts[query] = {}
        for function in ("simple_query", "jieba_query"):
            expression = connection.execute(f"SELECT {function}(?)", (query,)).fetchone()
            assert expression is not None
            matched = connection.execute(
                "SELECT id FROM t WHERE t MATCH ?", (expression[0],)
            ).fetchall()
            counts[query][function] = len(matched)
    assert counts == {
        "梯度下降": {"simple_query": 1, "jieba_query": 1},
        "BM25算法": {"simple_query": 1, "jieba_query": 1},
        "tidu": {"simple_query": 2, "jieba_query": 2},
    }


def test_empty_path_does_not_reread_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader-injected provider passes "" and must not load MEMFW_SIMPLE_PATH."""

    monkeypatch.setenv("MEMFW_SIMPLE_PATH", "should-not-be-read")
    calls: list[str] = []

    def spy(_connection: sqlite3.Connection, library: str) -> None:
        calls.append(library)
        raise SimpleUnavailable()

    monkeypatch.setattr("memfw.recall.simple_fts.prepare_extension", spy)
    with pytest.raises(SimpleUnavailable):
        segment_with_library("zebra", "")
    assert calls == []
    with pytest.raises(SimpleUnavailable):
        segment_with_library("zebra", None)
    assert calls == ["should-not-be-read"]


def test_missing_sibling_dict_stays_on_unicode61(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A library path with no sibling dict must not create a simple table.

    The extension aborts if that table is created before ``jieba_dict``.
    """

    library = tmp_path / "libsimple.dylib"
    library.write_bytes(b"not-a-library")
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    monkeypatch.delenv("MEMFW_SIMPLE_PATH", raising=False)
    provider = SimpleFtsProvider(sqlite3.connect(":memory:"), library_path=str(library))
    assert provider.tokenizer == "unicode61"
    assert provider.tokenizer_reason == "simple_unavailable"


@pytest.mark.parametrize("mode", ["external", "fallback"])
def test_fallback_index_shares_fallback_terms_rule(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Both simple fallback arms enforce <2 drop, casefold dedup, and max 16 terms on index."""

    def loader(_connection: sqlite3.Connection) -> None:
        raise SimpleUnavailable()

    def segment(text: str) -> str:
        return text

    if mode == "fallback":
        monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "simple")
    else:
        monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)

    provider = _fts(loader, segment)
    assert provider.tokenizer == "unicode61"
    expected_reason = "fallback_forced" if mode == "fallback" else "simple_unavailable"
    assert provider.tokenizer_reason == expected_reason

    provider.index("short_only", "a b c x")
    provider.index("dedup_case", "x Alpha alpha ALPHA y Beta beta")
    twenty_terms = " ".join(f"term{index:02d}" for index in range(1, 21))
    provider.index("cap16", twenty_terms)

    rows = dict(
        provider.connection.execute("SELECT memory_id, body FROM memfw_boundary_fts").fetchall()
    )
    assert rows["short_only"] == ""
    assert rows["dedup_case"] == "Alpha Beta"
    assert rows["cap16"].split() == [f"term{index:02d}" for index in range(1, 17)]

    assert [
        row.ref
        for row in provider.search("term16", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    ] == ["cap16"]
    assert (
        provider.search("term17", limit=5, budget=RecallBudget(), tenant="", as_of=None) == []
    )


def test_datasketch_name_is_accepted_without_an_implementation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known difference: Gemini owns the datasketch fallback. This round only accepts the name."""

    monkeypatch.setenv("MEMFW_FORCE_FALLBACK", "datasketch")
    assert forced("datasketch") is True
    assert forced("simple") is False
    assert weights_for("fast", ("fts",)) == {"fts": 1.0}
