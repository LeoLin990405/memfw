"""Regression tests for FTS5 query punctuation sanitization and injection safety."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from memfw.code_retrieval import CodeIndex
from memfw.history.index import SourceRoot, TranscriptIndex
from memfw.history.simple_fts import (
    ConversationQueryPlan,
    _fts_match_scores,
    plan_conversation_query,
    search_with_simple_fts,
)
from memfw.index import _search_connection
from memfw.notes.index import NotesIndex
from memfw.ports.types import RecallBudget
from memfw.recall.boundary import RecallBoundary
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.simple_fts import (
    SimpleFtsProvider,
    SimpleUnavailable,
    search_memory_fts,
)


class _Resolver:
    def __init__(self, metas: dict[str, MemoryMeta]) -> None:
        self.metas = metas

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {ref: Resolution(ref, self.metas[ref]) for ref in refs if ref in self.metas}


def _refuse_simple(_conn: sqlite3.Connection) -> None:
    raise SimpleUnavailable()


# All required syntax-breaking and adversarial query shapes
PUNCT_AND_INJECTION_CASES: list[tuple[str, str]] = [
    ("trailing_qmark", "How many filaments does the river sketch use?"),
    ("matched_quotes", 'river "sketch" filaments'),
    ("unmatched_quote", 'river "sketch'),
    ("asterisk", "river* sketch"),
    ("colon_col_filter", "col:river"),
    ("col_memory_id_filter", "memory_id:doc_noise"),
    ("brace_col_filter", "{body}:river"),
    ("neg_col_filter", "-body:river"),
    ("parens_group", "(river sketch)"),
    ("unbalanced_parens", "((river sketch"),
    ("near_injection", "NEAR(river sketch)"),
    ("near_distance_injection", "NEAR(river sketch, 5)"),
    ("operators_symbols", "^river +sketch -missing"),
    ("trailing_operator", "river AND"),
    ("leading_not", "NOT river"),
    ("ascii_punct_bag", r"river; sketch! @#$%&=[]{}\\|',./<>~"),
    ("nul_control_chars", "river\x00\x07sketch"),
    ("mixed_cjk_fullwidth_qmark", "BM25 算法？"),
    ("cjk_fullwidth_qmark", "木牌潮汐？"),
    ("cjk_col_filter", "col:木牌"),
    ("cjk_near_injection", "NEAR(木牌 潮汐)"),
]

EMPTY_AFTER_SANITIZE_CASES: list[str] = [
    "",
    "   ",
    "???",
    "*():^+-",
    "？！。……——",
    '"""',
    "\x00\t\n",
]

GOLD_MATCH_CASES: list[tuple[str, str, str]] = [
    # (case_id, query, gold_doc_id)
    ("trailing_qmark_match", "filaments river sketch?", "doc_river"),
    ("quoted_phrase_punct", 'river "sketch"!', "doc_river"),
    ("unmatched_quote_match", '"river sketch', "doc_river"),
    ("asterisk_match", "river* sketch", "doc_river"),
    ("colon_match", "topic:river sketch", "doc_river"),
    ("col_injection_still_finds_text", "col:river", "doc_col_word"),
    ("parens_match", "(river sketch)", "doc_river"),
    ("near_injection_finds_words", "NEAR(river sketch)", "doc_river"),
    # ``^river +sketch`` is the valid FTS5 expression ``^river + sketch``: the
    # phrase "river sketch" at the start of the column. Only doc_river_no_near
    # starts that way, so SQLite itself returns it and not doc_river.
    ("caret_plus_minus_match", "^river +sketch", "doc_river_no_near"),
    ("mixed_cjk_fullwidth_q", "BM25 算法？", "doc_mix"),
    ("cjk_fullwidth_q", "木牌潮汐？", "doc_cjk"),
    ("bare_keyword_not", "NOT", "doc_kw_not"),
    ("bare_keyword_and", "AND", "doc_kw_and"),
    ("bare_keyword_or", "OR", "doc_kw_or"),
    ("bare_keyword_near", "NEAR", "doc_kw_near"),
]

# Valid FTS5 expressions run as written (fix-fts-phrase-060 spec
# "Valid FTS queries pass through unchanged"): for these cases the MATCH
# parameter must be the query itself and the rows must equal SQLite's own
# execution of that string on the same table, not a sanitized rewrite.
NATIVE_PARITY_CASES = frozenset({"near_injection_finds_words", "caret_plus_minus_match"})


class _MatchRecorder:
    """Connection stand-in that records every MATCH parameter it binds."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.match_params: list[str] = []

    def execute(self, sql: str, params: Sequence[object] = ()) -> sqlite3.Cursor:
        if "MATCH" in sql:
            self.match_params.append(str(params[0]))
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


_MEMORY_MATCH_SQL = (
    "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
    "ORDER BY rank LIMIT ?"
)
_HISTORY_MATCH_SQL = (
    "SELECT rowid, bm25(conversation_turns_fts) FROM conversation_turns_fts"
    " WHERE conversation_turns_fts MATCH ?"
)


def _native_memory_ids(conn: sqlite3.Connection, query: str, limit: int) -> list[str]:
    return [str(row[0]) for row in conn.execute(_MEMORY_MATCH_SQL, (query, limit))]


def _seed_recall_docs(provider: SimpleFtsProvider) -> dict[str, MemoryMeta]:
    docs = {
        "doc_river": "Moss topic NEAR river sketch filaments count four",
        "doc_river_no_near": "river sketch entry without proximity keyword",
        "doc_col_word": "col river sample entry",
        "doc_noise": "unrelated obsidian pebble entry",
        "doc_mix": "BM25 算法用来给文档打分",
        "doc_cjk": "城北渡口把潮汐表钉在木牌上",
        "doc_kw_not": "NOT keyword literal token entry",
        "doc_kw_and": "AND keyword literal token entry",
        "doc_kw_or": "OR keyword literal token entry",
        "doc_kw_near": "NEAR keyword literal token entry",
    }
    for doc_id, body in docs.items():
        provider.index(doc_id, body)
    return {
        doc_id: MemoryMeta(memory_id=doc_id, tenant="", status="current", source="vault")
        for doc_id in docs
    }


# ---------------------------------------------------------------------------
# 1. Shared helper tests (memfw.ports.fts)
# ---------------------------------------------------------------------------


def test_shared_fts_helper_sanitizes_and_neutralizes_syntax() -> None:
    from memfw.ports.fts import fts_safe_tokens, sanitize_fts_query

    assert fts_safe_tokens("How many filaments?") == ["How", "many", "filaments"]
    assert fts_safe_tokens("BM25_v2 test123") == ["BM25_v2", "test123"]
    assert fts_safe_tokens("col:river NEAR(a b)") == ["col", "river", "NEAR", "a", "b"]
    assert fts_safe_tokens("BM25 算法？") == ["BM25", "算法"]
    assert sanitize_fts_query("How many filaments?") == '"How" "many" "filaments"'
    assert sanitize_fts_query("col:river") == '"col" "river"'
    assert sanitize_fts_query("NEAR(river sketch)") == '"NEAR" "river" "sketch"'
    assert sanitize_fts_query("NOT") == '"NOT"'
    for empty_q in EMPTY_AFTER_SANITIZE_CASES:
        assert fts_safe_tokens(empty_q) == []
        assert sanitize_fts_query(empty_q) is None


# ---------------------------------------------------------------------------
# 2. Entry point: memfw.recall.simple_fts.search_memory_fts (direct)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case_id,query", PUNCT_AND_INJECTION_CASES)
def test_search_memory_fts_direct_never_raises_unavailable(
    case_id: str, query: str
) -> None:
    del case_id
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    _seed_recall_docs(provider)
    rows = search_memory_fts(conn, query, 10)
    assert isinstance(rows, list)
    conn.close()


@pytest.mark.parametrize("case_id,query,gold_id", GOLD_MATCH_CASES)
def test_search_memory_fts_direct_retrieves_gold_doc(
    case_id: str, query: str, gold_id: str
) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    _seed_recall_docs(provider)
    # Direct search_memory_fts skips SimpleFtsProvider's jieba query segmentation;
    # test space-delimited CJK tokens directly here (unsegmented CJK is covered via Kernel).
    effective = "木牌 潮汐？" if case_id == "cjk_fullwidth_q" else query
    recorder = _MatchRecorder(conn)
    rows = search_memory_fts(recorder, effective, 10)  # type: ignore[arg-type]
    assert gold_id in rows
    if case_id in NATIVE_PARITY_CASES:
        assert recorder.match_params == [query]
        assert rows == _native_memory_ids(conn, query, 10)
    conn.close()


@pytest.mark.parametrize("query", EMPTY_AFTER_SANITIZE_CASES)
def test_search_memory_fts_empty_after_sanitize_returns_empty(query: str) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    _seed_recall_docs(provider)
    assert search_memory_fts(conn, query, 10) == []
    conn.close()


# ---------------------------------------------------------------------------
# 3. Entry point: SimpleFtsProvider + RecallKernel (unicode61 + simple)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case_id,query,gold_id", GOLD_MATCH_CASES)
def test_recall_kernel_unicode61_ok_and_retrieves_gold(
    case_id: str, query: str, gold_id: str
) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    metas = _seed_recall_docs(provider)
    kernel = RecallKernel([provider], resolvers={"memory_id": _Resolver(metas)})
    boundary = RecallBoundary(
        tier="fast",
        sources=("fts",),
        limit=10,
        filters=FilterPolicy.compat_fts(tenant="", include_history=True),
    )
    recorder = _MatchRecorder(conn)
    provider.connection = recorder  # type: ignore[assignment]
    outcome = kernel.search(query, boundary)
    assert outcome.partial is False
    assert outcome.scope[0].status == "ok"
    assert outcome.scope[0].reason == ""
    assert gold_id in outcome.ids
    if case_id in NATIVE_PARITY_CASES:
        assert recorder.match_params == [query]
        assert list(outcome.ids) == _native_memory_ids(conn, query, 10)
    assert "doc_noise" not in kernel.search("memory_id:doc_noise", boundary).ids
    conn.close()


@pytest.mark.parametrize("case_id,query", PUNCT_AND_INJECTION_CASES)
def test_recall_kernel_punctuation_and_injection_never_unavailable(
    case_id: str, query: str
) -> None:
    del case_id
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
    metas = _seed_recall_docs(provider)
    kernel = RecallKernel([provider], resolvers={"memory_id": _Resolver(metas)})
    boundary = RecallBoundary(
        tier="fast",
        sources=("fts",),
        limit=10,
        filters=FilterPolicy.compat_fts(tenant="", include_history=True),
    )
    outcome = kernel.search(query, boundary)
    assert outcome.partial is False
    assert outcome.scope[0].status == "ok"
    conn.close()


@pytest.mark.parametrize("query", EMPTY_AFTER_SANITIZE_CASES)
def test_recall_kernel_empty_after_sanitize_returns_ok_and_does_not_poison_reason(
    query: str,
) -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    # Emulate an active "simple" tokenizer where an empty-after-sanitize query
    # must NOT fail prepare_query and corrupt tokenizer_reason to simple_unavailable.
    provider = SimpleFtsProvider(
        conn,
        loader=_refuse_simple,
        segment=lambda text: " ".join(f'"{tok}"' for tok in text.split() if tok),
    )
    metas = _seed_recall_docs(provider)
    provider.tokenizer = "simple"
    provider.tokenizer_reason = ""
    kernel = RecallKernel([provider], resolvers={"memory_id": _Resolver(metas)})
    boundary = RecallBoundary(
        tier="fast",
        sources=("fts",),
        limit=10,
        filters=FilterPolicy.compat_fts(tenant="", include_history=True),
    )
    # Direct provider call always returns [] (never unavailable, never poisons reason)
    assert provider.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None) == []
    assert provider.tokenizer_reason == ""
    if not query.strip():
        # Kernel-level contract rejects empty/whitespace-only strings before calling providers
        with pytest.raises(ValueError, match="query required"):
            kernel.search(query, boundary)
    else:
        outcome = kernel.search(query, boundary)
        assert outcome.partial is False
        assert outcome.scope[0].status == "ok"
        assert outcome.ids == []
    assert provider.tokenizer_reason == ""
    conn.close()


def test_recall_kernel_simple_passthrough_segmenter_blocks_injection() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    # Simulate a careless segment callback that passes raw query text back unchanged
    provider = SimpleFtsProvider(
        conn,
        loader=_refuse_simple,
        segment=lambda text: text,
    )
    metas = _seed_recall_docs(provider)
    provider.tokenizer = "simple"
    provider.tokenizer_reason = ""
    assert provider.tokenizer == "simple"
    kernel = RecallKernel([provider], resolvers={"memory_id": _Resolver(metas)})
    boundary = RecallBoundary(
        tier="fast",
        sources=("fts",),
        limit=10,
        filters=FilterPolicy.compat_fts(tenant="", include_history=True),
    )
    for _cid, query in PUNCT_AND_INJECTION_CASES:
        outcome = kernel.search(query, boundary)
        assert outcome.partial is False
        assert outcome.scope[0].status == "ok"
    # Verify column filter injection cannot retrieve doc_noise via memory_id:doc_noise
    assert "doc_noise" not in kernel.search("memory_id:doc_noise", boundary).ids
    for cid, query, gold_id in GOLD_MATCH_CASES:
        effective = "木牌 潮汐？" if cid == "cjk_fullwidth_q" else query
        outcome = kernel.search(effective, boundary)
        assert gold_id in outcome.ids
    # Raw bare operator like NOT passed to segmenter still matches doc_kw_not
    res = provider.search("NOT", limit=5, budget=RecallBudget(), tenant="", as_of=None)
    assert "doc_kw_not" in [r.ref for r in res]
    conn.close()


# ---------------------------------------------------------------------------
# 4. Entry point: memfw.history.simple_fts (_fts_match_scores + search_with_simple_fts)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case_id,query", PUNCT_AND_INJECTION_CASES)
def test_history_simple_fts_match_scores_handles_punct_and_injection(
    case_id: str, query: str
) -> None:
    del case_id
    fts_conn = sqlite3.connect(":memory:")
    fts_conn.execute(
        "CREATE VIRTUAL TABLE conversation_turns_fts USING fts5(text, tokenize='unicode61')"
    )
    fts_conn.execute(
        "INSERT INTO conversation_turns_fts(rowid, text) VALUES "
        "(1, 'river sketch filaments col BM25 算法')"
    )
    scores = _fts_match_scores(fts_conn, query)
    assert isinstance(scores, dict)
    fts_conn.close()


@pytest.mark.parametrize("case_id,query,gold_id", GOLD_MATCH_CASES)
def test_history_simple_fts_match_scores_retrieves_gold(
    case_id: str, query: str, gold_id: str
) -> None:
    del gold_id
    fts_conn = sqlite3.connect(":memory:")
    fts_conn.execute(
        "CREATE VIRTUAL TABLE conversation_turns_fts USING fts5(text, tokenize='unicode61')"
    )
    bodies = [
        (1, "Moss topic NEAR river sketch filaments count four"),
        (2, "col river sample entry"),
        (3, "BM25 算法 用来 给 文档 打分"),
        (4, "城北渡口把潮汐表钉在木牌上 木牌 潮汐"),
        (5, "NOT AND OR NEAR literal keyword entry"),
        (6, "river sketch opening line entry"),
    ]
    fts_conn.executemany(
        "INSERT INTO conversation_turns_fts(rowid, text) VALUES (?, ?)", bodies
    )
    effective = "木牌 潮汐？" if case_id == "cjk_fullwidth_q" else query
    recorder = _MatchRecorder(fts_conn)
    scores = _fts_match_scores(recorder, effective)  # type: ignore[arg-type]
    assert len(scores) >= 1
    if case_id in NATIVE_PARITY_CASES:
        assert recorder.match_params == [query]
        native = {
            int(row[0]): float(row[1])
            for row in fts_conn.execute(_HISTORY_MATCH_SQL, (query,))
        }
        assert scores == native
    fts_conn.close()


@pytest.mark.parametrize("query", EMPTY_AFTER_SANITIZE_CASES)
def test_history_simple_fts_match_scores_empty_returns_empty_dict(query: str) -> None:
    fts_conn = sqlite3.connect(":memory:")
    fts_conn.execute(
        "CREATE VIRTUAL TABLE conversation_turns_fts USING fts5(text, tokenize='unicode61')"
    )
    fts_conn.execute("INSERT INTO conversation_turns_fts(rowid, text) VALUES (1, 'river sketch')")
    assert _fts_match_scores(fts_conn, query) == {}
    fts_conn.close()


def test_history_search_with_simple_fts_sanitizes_punctuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    monkeypatch.setattr("memfw.history.simple_fts.FTS5_TOKENIZER", "unicode61")

    db_path = tmp_path / "conversations.sqlite"
    store_conn = sqlite3.connect(db_path)
    store_conn.row_factory = sqlite3.Row
    store_conn.execute(
        "CREATE TABLE conversation_turns ("
        "agent TEXT, session_id TEXT, offset INTEGER, turn INTEGER, role TEXT, ts TEXT, "
        "text TEXT, tool_calls TEXT, withheld INTEGER DEFAULT 0)"
    )
    store_conn.execute(
        "INSERT INTO conversation_turns VALUES "
        "('gemini', 's1', 0, 1, 'user', '2026-11-23T00:00:00Z', "
        "'BM25 算法 木牌 潮汐 col river', NULL, 0)"
    )
    store_conn.commit()

    def _mock_loader(c: sqlite3.Connection) -> None:
        # Mock simple_query that wraps whitespace terms, or echoes unsafe punctuation if uncleaned
        c.create_function(
            "simple_query",
            1,
            lambda q: str(q),
        )

    def _ts_key(ts: str | None) -> str | None:
        return ts

    for query in ("BM25 算法？", "木牌潮汐？", "col:木牌", "NEAR(木牌 潮汐)", "river?", "river*"):
        plan = plan_conversation_query(query, path="", loader=_mock_loader)
        rows = search_with_simple_fts(
            db_path,
            store_conn,
            plan,
            where_scope="agent = ?",
            scope_params=("gemini",),
            since_clause=None,
            since_value=None,
            ts_key_fn=_ts_key,
            limit=10,
            offset=0,
            simple_path="",
            simple_loader=_mock_loader,
        )
        assert rows is not None
        assert len(rows) == 1

    # Also test punctuation-only and column-filter/operator injection terms directly
    empty_plan = ConversationQueryPlan(
        raw="???",
        terms=("???", "*"),
        has_cjk=False,
        match_mode="and",
        tokenizer="literal",
        tokenizer_reason="",
    )
    assert (
        search_with_simple_fts(
            db_path,
            store_conn,
            empty_plan,
            where_scope="agent = ?",
            scope_params=("gemini",),
            since_clause=None,
            since_value=None,
            ts_key_fn=_ts_key,
            limit=10,
            offset=0,
            simple_path="",
            simple_loader=_mock_loader,
        )
        == []
    )
    inj_plan = ConversationQueryPlan(
        raw="col:river BM25?",
        terms=("col:river", "BM25?"),
        has_cjk=False,
        match_mode="and",
        tokenizer="literal",
        tokenizer_reason="",
    )
    inj_rows = search_with_simple_fts(
        db_path,
        store_conn,
        inj_plan,
        where_scope="agent = ?",
        scope_params=("gemini",),
        since_clause=None,
        since_value=None,
        ts_key_fn=_ts_key,
        limit=10,
        offset=0,
        simple_path="",
        simple_loader=_mock_loader,
    )
    assert inj_rows is not None and len(inj_rows) == 1
    store_conn.close()


# ---------------------------------------------------------------------------
# 5. Already-sanitized entry points regression audit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case_id,query", [*PUNCT_AND_INJECTION_CASES, ("punct_only", "???")])
def test_already_sanitized_entry_points_handle_punct_and_injection(
    tmp_path: Path, case_id: str, query: str
) -> None:
    del case_id
    # history/index.py
    src_dir = tmp_path / "hist_src"
    src_dir.mkdir(exist_ok=True)
    (src_dir / "s.jsonl").write_text(
        json.dumps(
            {
                "role": "user",
                "text": "river sketch filaments BM25 算法 木牌 潮汐",
                "ts": "2026-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    tidx = TranscriptIndex(tmp_path / "hist.sqlite", [SourceRoot("s", src_dir)])
    tidx.refresh()
    res_h = tidx.search(query)
    assert isinstance(res_h["results"], list)

    # notes/index.py
    nconn = sqlite3.connect(":memory:")
    nconn.row_factory = sqlite3.Row
    nconn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT, path TEXT)")
    nconn.execute(
        "CREATE TABLE sections "
        "(id INTEGER PRIMARY KEY, note_id INTEGER, heading TEXT, content TEXT)"
    )
    nconn.execute(
        "CREATE VIRTUAL TABLE sections_fts USING fts5("
        "heading, content, content='sections', content_rowid='id', tokenize='unicode61')"
    )
    nconn.execute("INSERT INTO notes(id, title, path) VALUES (1, 'N1', 'n1.md')")
    nconn.execute(
        "INSERT INTO sections(id, note_id, heading, content) "
        "VALUES (1, 1, 'H', 'river sketch filaments BM25 算法 木牌 潮汐')"
    )
    nconn.execute(
        "INSERT INTO sections_fts(rowid, heading, content) "
        "VALUES (1, 'H', 'river sketch filaments BM25 算法 木牌 潮汐')"
    )
    nidx = NotesIndex.__new__(NotesIndex)
    nidx.fts_tokenizer = "unicode61"
    res_n = nidx._fts_search(nconn, query, 10)
    assert isinstance(res_n, list)
    nconn.close()

    # code_retrieval.py
    cdb = tmp_path / "code.db"
    cc = sqlite3.connect(cdb)
    cc.execute("CREATE VIRTUAL TABLE code_fts USING fts5(content)")
    cc.execute(
        "INSERT INTO code_fts(rowid, content) VALUES "
        "(1, 'river sketch filaments BM25 木牌 潮汐')"
    )
    cc.commit()
    cc.close()
    cidx = CodeIndex(cdb)
    res_c = cidx._lexical(query, 10)
    assert isinstance(res_c, list)

    # index/__init__.py
    mconn = sqlite3.connect(":memory:")
    mconn.row_factory = sqlite3.Row
    mconn.execute(
        "CREATE TABLE memory_rows "
        "(id TEXT PRIMARY KEY, title TEXT, search_body TEXT, summary TEXT, tags TEXT)"
    )
    mconn.execute(
        "CREATE TABLE memory_temporal (id TEXT PRIMARY KEY, valid_to TEXT, superseded_by TEXT)"
    )
    mconn.execute(
        "CREATE VIRTUAL TABLE memory_fts USING fts5("
        "id, title, summary, tags, body, tokenize='unicode61')"
    )
    mconn.execute(
        "INSERT INTO memory_rows VALUES "
        "('m1', 'R', 'river sketch filaments BM25 木牌 潮汐', 's', 't')"
    )
    mconn.execute(
        "INSERT INTO memory_fts VALUES "
        "('m1', 'R', 's', 't', 'river sketch filaments BM25 木牌 潮汐')"
    )
    res_m = _search_connection(mconn, query, "unicode61", 10)
    assert isinstance(res_m, list)
    mconn.close()


def test_already_sanitized_entry_points_retrieve_gold_with_punct(tmp_path: Path) -> None:
    # TranscriptIndex
    src_dir = tmp_path / "hist_src2"
    src_dir.mkdir()
    (src_dir / "s.jsonl").write_text(
        json.dumps(
            {
                "role": "user",
                "text": "river sketch filaments BM25 算法 木牌 潮汐",
                "ts": "2026-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    tidx = TranscriptIndex(tmp_path / "hist2.sqlite", [SourceRoot("s", src_dir)])
    tidx.refresh()
    assert len(tidx.search("river sketch filaments?")["results"]) == 1
    assert len(tidx.search("BM25 算法？")["results"]) == 1
    assert tidx.search("???")["results"] == []

    # NotesIndex
    nconn = sqlite3.connect(":memory:")
    nconn.row_factory = sqlite3.Row
    nconn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT, path TEXT)")
    nconn.execute(
        "CREATE TABLE sections "
        "(id INTEGER PRIMARY KEY, note_id INTEGER, heading TEXT, content TEXT)"
    )
    nconn.execute(
        "CREATE VIRTUAL TABLE sections_fts USING fts5("
        "heading, content, content='sections', content_rowid='id', tokenize='unicode61')"
    )
    nconn.execute("INSERT INTO notes(id, title, path) VALUES (1, 'N1', 'n1.md')")
    nconn.execute(
        "INSERT INTO sections(id, note_id, heading, content) "
        "VALUES (1, 1, 'H', 'river sketch filaments BM25 算法 木牌 潮汐')"
    )
    nconn.execute(
        "INSERT INTO sections_fts(rowid, heading, content) "
        "VALUES (1, 'H', 'river sketch filaments BM25 算法 木牌 潮汐')"
    )
    nidx = NotesIndex.__new__(NotesIndex)
    nidx.fts_tokenizer = "unicode61"
    assert [row[0] for row in nidx._fts_search(nconn, "river sketch?", 10)] == [1]
    assert [row[0] for row in nidx._fts_search(nconn, "BM25 算法？", 10)] == [1]
    assert nidx._fts_search(nconn, "???", 10) == []
    assert nidx._fts_search(nconn, '"col:river"', 10) == []
    nconn.close()

    # CodeIndex
    cdb = tmp_path / "code2.db"
    cc = sqlite3.connect(cdb)
    cc.execute("CREATE VIRTUAL TABLE code_fts USING fts5(content)")
    cc.execute(
        "INSERT INTO code_fts(rowid, content) VALUES "
        "(7, 'river sketch filaments BM25 算法 木牌 潮汐')"
    )
    cc.commit()
    cc.close()
    cidx = CodeIndex(cdb)
    assert cidx._lexical("river sketch?", 10) == [7]
    assert cidx._lexical("BM25 算法？", 10) == [7]
    assert cidx._lexical("???", 10) == []

    # Memory Index (_search_connection)
    mconn = sqlite3.connect(":memory:")
    mconn.row_factory = sqlite3.Row
    mconn.execute(
        "CREATE TABLE memory_rows "
        "(id TEXT PRIMARY KEY, title TEXT, search_body TEXT, summary TEXT, tags TEXT)"
    )
    mconn.execute(
        "CREATE TABLE memory_temporal (id TEXT PRIMARY KEY, valid_to TEXT, superseded_by TEXT)"
    )
    mconn.execute(
        "CREATE VIRTUAL TABLE memory_fts USING fts5("
        "id, title, summary, tags, body, tokenize='unicode61')"
    )
    mconn.execute(
        "INSERT INTO memory_rows VALUES "
        "('m1', 'R', 'river sketch filaments BM25 算法 木牌 潮汐', 's', 't')"
    )
    mconn.execute(
        "INSERT INTO memory_fts VALUES "
        "('m1', 'R', 's', 't', 'river sketch filaments BM25 算法 木牌 潮汐')"
    )
    assert [row[0] for row in _search_connection(mconn, "river sketch?", "unicode61", 10)] == ["m1"]
    assert [row[0] for row in _search_connection(mconn, "BM25 算法？", "unicode61", 10)] == ["m1"]
    assert _search_connection(mconn, "???", "unicode61", 10) == []
    mconn.close()


# ---------------------------------------------------------------------------
# 6. Adversarial review round-2 hardening: boolean expression grammar & bypasses
# ---------------------------------------------------------------------------


def test_shared_fts_boolean_expr_validator_and_coercion() -> None:
    from memfw.ports.fts import coerce_safe_fts_expr, is_valid_fts_boolean_expr

    for valid in (
        '"a"',
        '"a" "b"',
        '"a""b"',
        '"123"*',
        '("a" OR "b") AND "c"',
        '("a")AND("b")',
        '("木牌" OR "mupai") AND ("潮汐" OR "chaoxi")',
        "a* AND b*",
        "( t+i+d+u* OR ti+du* OR tidu* )",
        '( b+m* OR bm* ) AND "25"* AND "算" AND "法"',
        '( h+e+l+l+o* OR hello* ) AND "_" AND ( w+o+r+l+d* OR world* )',
        "( n+o+t* OR not* )",
    ):
        assert is_valid_fts_boolean_expr(valid), valid
        assert coerce_safe_fts_expr(valid, "fallback") == valid

    for invalid in (
        "",
        "()",
        '""',
        '""""',
        '"   "',
        '"?"',
        "river",
        "foo OR bar",
        "foo AND baz NOT bar",
        "river NOT sketch",
        "river OR sketch",
        "river AND sketch",
        "col:river AND sketch",
        'NOT "sketch"',
        '"river" NOT "sketch"',
        'text:"river"',
        "((river",
        'river"sketch',
        '"river" OR col:bad',
        '("a")("b")',
        '("a") ("b")',
        '"a" ("b")',
        '("a") "b"',
        'a+b* ("456")',
        '("123"*) def*',
        "NOT*",
        "OR*",
        "col:a*",
        "a**",
        '"a"**',
        "a+*",
        "+a*",
        "a++b*",
        '"a" AND',
        '"a\x00b"',
        '"a\ud800b"',
        '("a" OR)',
    ):
        assert not is_valid_fts_boolean_expr(invalid), invalid
        assert coerce_safe_fts_expr(invalid, "safe fallback") == '"safe" "fallback"'


def test_recall_simple_passthrough_blocks_unquoted_operator_and_col_bypass() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda text: text)
    provider.index("doc_only_river", "river entry without sketch")
    provider.index("doc_river_not", "river NOT sketch literal entry")
    provider.index("doc_river_or", "river OR sketch literal entry")
    provider.index("doc_river_and", "river AND sketch literal entry")
    provider.index("doc_unrelated", "unrelated entry body")
    provider.tokenizer = "simple"
    provider.tokenizer_reason = ""

    def search_ids(q: str) -> list[str]:
        rows = provider.search(q, limit=10, budget=RecallBudget(), tenant="", as_of=None)
        return [r.ref for r in rows]

    # A valid boolean or prefix is executed as written. NOT excludes the
    # documents that contain "sketch", including the one that also has the
    # word NOT. OR, AND, and the prefix hit every river/sketch document.
    operators = {
        "doc_only_river",
        "doc_river_not",
        "doc_river_or",
        "doc_river_and",
    }
    assert search_ids("river NOT sketch") == []
    assert set(search_ids("river OR sketch")) == operators
    assert set(search_ids("river AND sketch")) == operators
    assert set(search_ids("riv*")) == operators
    assert search_ids("river* NOT?") == ["doc_river_not"]

    # Column filter emitted by a compromised/careless segment callback must be coerced away
    provider.segment = lambda _text: "body:unrelated"
    rows = provider.search("river?", limit=10, budget=RecallBudget(), tenant="", as_of=None)
    assert "doc_unrelated" not in [r.ref for r in rows]
    assert "doc_only_river" in [r.ref for r in rows]
    conn.close()


def test_recall_unicode61_preserves_structured_segmenter_and_symbol_heavy_cjk() -> None:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    # 1. Valid structured segmenter output on unicode61 connection must still work cleanly
    structured = SimpleFtsProvider(
        conn,
        loader=_refuse_simple,
        segment=lambda _text: '("木牌" OR "mupai") AND ("潮汐" OR "chaoxi")',
    )
    structured.index("dock", "城北渡口把潮汐表钉在木牌上")
    structured.index("other", "南门木牌写着停航")
    assert structured.tokenizer == "unicode61"
    rows = structured.search(
        "木牌潮汐？", limit=10, budget=RecallBudget(), tenant="", as_of=None
    )
    assert [r.ref for r in rows] == ["dock"]

    # 2. Falling back to jieba _and_then_or after 16+ symbol runs must keep CJK terms
    structured.segment = lambda _text: ""
    symbol_prefix = " ".join("#" * count for count in range(2, 20))
    fb_rows = structured.search(
        f"{symbol_prefix} 潮汐", limit=10, budget=RecallBudget(), tenant="", as_of=None
    )
    assert [r.ref for r in fb_rows] == ["dock"]
    conn.close()


def test_history_simple_fts_blocks_operator_and_pathological_udf_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.history.simple_fts import _simple_term_exprs

    monkeypatch.delenv("MEMFW_FORCE_FALLBACK", raising=False)
    monkeypatch.setattr("memfw.history.simple_fts.FTS5_TOKENIZER", "unicode61")

    db_path = tmp_path / "conversations.sqlite"
    store_conn = sqlite3.connect(db_path)
    store_conn.row_factory = sqlite3.Row
    store_conn.execute(
        "CREATE TABLE conversation_turns ("
        "agent TEXT, session_id TEXT, offset INTEGER, turn INTEGER, role TEXT, ts TEXT, "
        "text TEXT, tool_calls TEXT, withheld INTEGER DEFAULT 0)"
    )
    store_conn.execute(
        "INSERT INTO conversation_turns VALUES "
        "('gemini', 's_only_foo', 0, 1, 'user', '2026-11-23T00:00:00Z', '算法 foo', NULL, 0)"
    )
    store_conn.execute(
        "INSERT INTO conversation_turns VALUES "
        "('gemini', 's_foo_baz', 1, 2, 'user', '2026-11-23T00:01:00Z', '算法 foo baz', NULL, 0)"
    )
    store_conn.execute(
        "INSERT INTO conversation_turns VALUES ('gemini', 's_literal_ops', 2, 3, 'user', "
        "'2026-11-23T00:02:00Z', '算法 foo OR bar AND baz NOT', NULL, 0)"
    )
    store_conn.commit()

    def _passthrough_loader(c: sqlite3.Connection) -> None:
        c.create_function("simple_query", 1, lambda q: str(q))

    def _search_sessions(query: str) -> list[str]:
        plan = plan_conversation_query(query, path="", loader=_passthrough_loader)
        rows = search_with_simple_fts(
            db_path,
            store_conn,
            plan,
            where_scope="agent = ?",
            scope_params=("gemini",),
            since_clause=None,
            since_value=None,
            ts_key_fn=lambda ts: ts,
            limit=10,
            offset=0,
            simple_path="",
            simple_loader=_passthrough_loader,
        )
        assert rows is not None
        return [str(r["session_id"]) for r in rows]

    # foo:OR:bar & foo:AND:baz:NOT:bar must match literal tokens, NOT execute OR/NOT operators
    assert _search_sessions("算法 foo:OR:bar") == ["s_literal_ops"]
    assert _search_sessions("算法 foo:AND:baz:NOT:bar") == ["s_literal_ops"]

    # Direct _simple_term_exprs check against pathological UDF outputs
    probe_conn = sqlite3.connect(":memory:")
    for bad_udf_output in (
        "col:river AND sketch",
        'NOT "sketch"',
        '"river" NOT "sketch"',
        'text:"river"',
        "((river",
        'river"sketch',
        '"river" OR col:bad',
    ):
        probe_conn.create_function(
            "simple_query", 1, lambda _q, out=bad_udf_output: out
        )
        assert _simple_term_exprs(probe_conn, ["river"]) == ['"river"']
    probe_conn.close()
    store_conn.close()
