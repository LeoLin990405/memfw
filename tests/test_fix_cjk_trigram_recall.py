"""Unit tests for fix-cjk-trigram-recall (D2: CJK segmentation, D3: short CJK ranking)."""

from __future__ import annotations

import importlib.abc
import json
import os
import signal
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.index.fts_terms import query_terms
from memfw.index.readonly import _connect_index, fts_query, fts_query_terms, search_vault
from memfw.retrieval.health import _error_reasons


def _build_trigram_vault(
    tmp_path: Path, docs: list[tuple[str, str, str, list[str]]], *, privacy: str | None = None
) -> Path:
    """Create a synthetic vault and verify its index uses the trigram tokenizer."""

    repo = Repository(tmp_path / "vault")
    repo.init()
    for memory_id, title, body, tags in docs:
        repo.add(
            title, body, memory_id=memory_id, tags=tags, tenant="synth-tenant", privacy=privacy
        )
    MemoryIndex(repo.index_path).rebuild(repo)
    with sqlite3.connect(repo.index_path) as conn:
        schema = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
        ).fetchone()[0]
    assert "trigram" in schema.lower(), f"expected trigram tokenizer, got: {schema}"
    return repo.root


class _BlockJiebaFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: Any = None,
    ) -> Any:
        if fullname == "jieba" or fullname.startswith("jieba."):
            raise ImportError("synthetic jieba import failure")
        return None


# ---------------------------------------------------------------------------
# D2: Read-only FTS query terms on a trigram index
# ---------------------------------------------------------------------------


def test_d2_chinese_clause_is_segmented_and_not_sent_unsegmented_to_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement: Read-only FTS query terms on a trigram index
    Scenario: Chinese clause is segmented
    """

    root = _build_trigram_vault(
        tmp_path,
        [
            ("doc-backup", "备份计划", "当前主机负责日常备份以及跨盘迁移任务", []),
            ("doc-other", "天气记录", "今日晴朗微风适合外出", []),
        ],
    )
    query = "现在负责备份迁移的是哪台机器？"
    full_clause = "现在负责备份迁移的是哪台机器"

    matches: list[str] = []
    real_fts_cursor = readonly._fts_cursor

    def tracing_fts_cursor(connection: sqlite3.Connection, sql: str, match: str, bind: Any) -> Any:
        matches.append(match)
        return real_fts_cursor(connection, sql, match, bind)

    monkeypatch.setattr(readonly, "_fts_cursor", tracing_fts_cursor)

    payload = search_vault(root, query, limit=10, tenant="synth-tenant")
    ids = [item["id"] for item in payload["results"]]
    assert "doc-backup" in ids
    assert "doc-other" not in ids
    assert payload["degraded"] is False
    assert payload["errors"] == []

    # No FTS MATCH statement handed to SQLite may contain the whole unsegmented clause.
    search_vault(root, f"{query} NAS", limit=10, tenant="synth-tenant")
    assert matches
    assert all(full_clause not in match for match in matches)
    assert full_clause not in fts_query_terms(query, "trigram")
    assert query_terms("备份迁移", "unicode61") == ["备份", "迁移"]


def test_d2_mixed_cjk_and_ascii_rules(tmp_path: Path) -> None:
    """CJK runs reuse query_terms(..., 'unicode61'); non-CJK runs keep trigram \\w+ rules."""

    mixed = "现在负责备份迁移的是哪台机器？旧方案是迁到 NAS 吗"
    terms = fts_query_terms(mixed, "trigram")
    assert "NAS" in terms
    assert "备份" in terms
    assert "迁移" in terms
    assert "现在负责备份迁移的是哪台机器" not in terms
    assert "旧方案是迁到" not in terms

    # Adjacent CJK and ASCII without spaces split cleanly at the CJK boundary.
    adjacent = "用NAS备份foo_bar-baz迁移"
    adj_terms = fts_query_terms(adjacent, "trigram")
    assert adj_terms == ["NAS", "备份", "foo_bar", "baz", "迁移"]
    assert fts_query(adjacent, "trigram") is not None

    # 3+ char CJK word kept as a single token by jieba still goes to FTS.
    root = _build_trigram_vault(
        tmp_path,
        [("doc-db", "数据库说明", "关系型数据库维护记录", [])],
    )
    payload = search_vault(root, "查看数据库说明", limit=10, tenant="synth-tenant")
    assert [item["id"] for item in payload["results"]] == ["doc-db"]
    assert payload["results"][0]["raw_score"] is not None


def test_d2_queries_without_cjk_are_unchanged_and_skip_jieba(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement: Read-only FTS query terms on a trigram index
    Scenario: queries without CJK are unchanged
    """

    root = _build_trigram_vault(
        tmp_path,
        [
            ("en-01", "Alpha router guide", "router alpha failover checklist AI ML", []),
            ("en-02", "Beta router log", "router latency summary", []),
            ("en-03", "Gamma storage note", "storage pool scrubbing Q3 AI", []),
            ("en-04", "Delta cafe menu", "café naïve résumé notes", []),
        ],
    )
    queries = (
        "router",
        "router failover",
        "Alpha ROUTER checklist",
        "router AI",
        "AI ML",
        "AI",
        "Q3 storage",
        "café résumé",
        "foo* AND NEAR(a b)",
        "...",
    )

    # First verify against direct baseline SQLite bm25 / substring semantics
    # while jieba is completely blocked (proving non-CJK never loads jieba).
    for name in list(sys.modules):
        if name == "jieba" or name.startswith("jieba."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "jieba", None)

    for q in queries:
        payload = search_vault(root, q, limit=10, tenant="synth-tenant")
        assert payload["degraded"] is False, q
        assert payload["errors"] == [], q

    # Check exact id, order, raw_score and score against direct SQLite FTS5 bm25.
    with sqlite3.connect(root / "index.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        expected_router = conn.execute(
            "SELECT r.id, bm25(memory_fts) AS raw_score "
            "FROM memory_fts JOIN memory_rows r ON r.id = memory_fts.id "
            "WHERE memory_fts MATCH '\"router\" OR \"failover\"' "
            "ORDER BY raw_score, r.id"
        ).fetchall()
    res_router = search_vault(root, "router failover", limit=10, tenant="synth-tenant")["results"]
    assert [r["id"] for r in res_router] == [row["id"] for row in expected_router]
    for item, row in zip(res_router, expected_router, strict=True):
        raw = float(row["raw_score"])
        x = max(0.0, -raw)
        assert item["raw_score"] == raw
        assert item["score"] == x / (1.0 + x)

    # Non-CJK short-only query stays ordered by id with 1/(1+rank) scores.
    res_short = search_vault(root, "AI ML", limit=10, tenant="synth-tenant")["results"]
    assert [r["id"] for r in res_short] == ["en-01", "en-03"]
    assert [r["raw_score"] for r in res_short] == [None, None]
    assert [r["score"] for r in res_short] == [1.0, 0.5]

    # Mixed FTS + non-CJK short query keeps exact baseline order and scores.
    with sqlite3.connect(root / "index.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        expected_only_router = conn.execute(
            "SELECT r.id, bm25(memory_fts) AS raw_score "
            "FROM memory_fts JOIN memory_rows r ON r.id = memory_fts.id "
            "WHERE memory_fts MATCH '\"router\"' "
            "ORDER BY raw_score, r.id"
        ).fetchall()
    res_mix = search_vault(root, "router AI", limit=10, tenant="synth-tenant")["results"]
    assert [r["id"] for r in res_mix] == [
        *(row["id"] for row in expected_only_router),
        "en-03",
    ]
    for item, row in zip(res_mix[:2], expected_only_router, strict=True):
        raw = float(row["raw_score"])
        x = max(0.0, -raw)
        assert item["raw_score"] == raw
        assert item["score"] == x / (1.0 + x)
    assert res_mix[2]["raw_score"] is None
    assert res_mix[2]["score"] == min(1.0 / 3.0, res_mix[1]["score"])


@pytest.mark.parametrize("missing", ["jieba", "memfw.index.fts_terms"])
def test_d2_segmenter_unavailable_via_sys_modules_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Requirement: Read-only FTS query terms on a trigram index
    Scenario: segmenter unavailable is visible
    """

    root = _build_trigram_vault(
        tmp_path,
        [("doc-1", "备份迁移", "负责备份迁移任务", [])],
    )
    monkeypatch.setitem(sys.modules, missing, None)
    payload = search_vault(root, "现在负责备份迁移的是哪台机器？", limit=10, tenant="synth-tenant")
    assert payload["degraded"] is True
    assert payload["errors"]
    assert any("query terms unavailable" in err for err in payload["errors"])
    assert isinstance(payload["results"], list)
    assert "source_error:query_terms" in _error_reasons(payload["errors"])


def test_d2_segmenter_unavailable_via_import_hook_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Import hook blocking jieba triggers visible degradation without raising."""

    root = _build_trigram_vault(
        tmp_path,
        [("doc-1", "备份迁移", "负责备份迁移任务", [])],
    )
    for name in list(sys.modules):
        if name == "jieba" or name.startswith("jieba."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(sys, "meta_path", [_BlockJiebaFinder(), *sys.meta_path])

    payload = search_vault(root, "现在负责备份迁移的是哪台机器？", limit=10, tenant="synth-tenant")
    assert payload["degraded"] is True
    assert payload["errors"]
    assert "source_error:query_terms" in _error_reasons(payload["errors"])
    assert isinstance(payload["results"], list)


# ---------------------------------------------------------------------------
# D3: Relevance order for short CJK terms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("id_both", "id_one"),
    [("mem-z-both", "mem-a-one"), ("mem-a-both", "mem-z-one")],
)
def test_d3_added_short_term_with_at_least_equal_idf_ranks_at_least_as_high(
    tmp_path: Path, id_both: str, id_one: str
) -> None:
    """Requirement: Relevance order for short CJK terms
    Scenario: added short term with at least equal IDF ranks at least as high
    """

    root = _build_trigram_vault(
        tmp_path,
        [
            (id_both, "记录甲", "负责每日备份以及冷备迁移流程", []),
            (id_one, "记录乙", "仅记录一次普通迁移流程", []),
        ],
    )
    payload = search_vault(root, "备份迁移", limit=10, tenant="synth-tenant")
    results = payload["results"]
    assert [item["id"] for item in results] == [id_both, id_one]
    assert results[0]["raw_score"] < results[1]["raw_score"] < 0
    assert 0.0 < results[1]["score"] < results[0]["score"] <= 1.0


def test_d3_idf_prefers_rarer_content_terms_over_common_filler_terms(tmp_path: Path) -> None:
    """Without a stopword list, IDF ranks rarer content words above frequent question words."""

    docs: list[tuple[str, str, str, list[str]]] = [
        (f"mem-a-noise-{i:02d}", "日常说明", "现在由值班人员负责巡检工作", []) for i in range(6)
    ]
    docs.append(("mem-z-gold", "主机记录", "存储备份与跨盘迁移方案", []))
    docs.append(("mem-m-partial", "部分记录", "单盘备份清单", []))
    root = _build_trigram_vault(tmp_path, docs)

    payload = search_vault(root, "现在负责备份迁移的是哪台机器？", limit=10, tenant="synth-tenant")
    results = payload["results"]
    ids = [item["id"] for item in results]
    assert ids[0] == "mem-z-gold"
    assert ids.index("mem-z-gold") < ids.index("mem-m-partial")
    scores = [item["score"] for item in results]
    assert scores == sorted(scores, reverse=True)


def test_d3_tags_only_short_term_match_receives_positive_score(tmp_path: Path) -> None:
    """Short terms matched only in tags contribute to relevance score."""

    root = _build_trigram_vault(
        tmp_path,
        [
            ("mem-z-tags", "普通标题", "正文不含关键词", ["备份", "迁移"]),
            ("mem-a-body", "普通标题", "正文只包含迁移", []),
        ],
    )
    payload = search_vault(root, "备份迁移", limit=10, tenant="synth-tenant")
    results = payload["results"]
    assert [item["id"] for item in results] == ["mem-z-tags", "mem-a-body"]
    assert results[0]["score"] > results[1]["score"] > 0.0


def test_d3_equal_relevance_breaks_ties_deterministically_by_id(tmp_path: Path) -> None:
    """Equal short-term relevance breaks ties by memory id ascending."""

    root = _build_trigram_vault(
        tmp_path,
        [
            ("mem-b", "说明", "执行备份与迁移", []),
            ("mem-a", "说明", "执行备份与迁移", []),
        ],
    )
    payload = search_vault(root, "备份迁移", limit=10, tenant="synth-tenant")
    results = payload["results"]
    assert [item["id"] for item in results] == ["mem-a", "mem-b"]
    assert results[0]["score"] == results[1]["score"] > 0.0


def test_d3_fts_matched_rows_keep_relative_order_and_outscore_substring_hits(
    tmp_path: Path,
) -> None:
    """Requirement: Relevance order for short CJK terms
    Scenario: FTS-matched rows keep their relative order
    """

    root = _build_trigram_vault(
        tmp_path,
        [
            ("fts-1", "Alpha NAS", "NAS storage node NAS primary NAS rack", []),
            ("fts-2", "Beta NAS", "general inventory mentioning NAS once in a long paragraph", []),
            ("sub-z-both", "本地记录", "负责备份以及迁移任务", []),
            ("sub-a-one", "其他记录", "仅提及迁移", []),
        ],
    )
    fts_only = search_vault(root, "NAS", limit=10, tenant="synth-tenant")["results"]
    fts_only_ids = [item["id"] for item in fts_only]
    assert set(fts_only_ids) == {"fts-1", "fts-2"}

    combined = search_vault(root, "NAS 备份迁移", limit=10, tenant="synth-tenant")["results"]
    combined_ids = [item["id"] for item in combined]
    assert combined_ids[:2] == fts_only_ids
    assert combined_ids[2:] == ["sub-z-both", "sub-a-one"]

    # FTS rows retain exact raw_score and score; substring rows stay below FTS and ordered.
    for item, ref in zip(combined[:2], fts_only, strict=True):
        assert item["raw_score"] == ref["raw_score"]
        assert item["score"] == ref["score"]
    assert combined[2]["raw_score"] < combined[3]["raw_score"] < 0
    assert combined[1]["score"] >= combined[2]["score"] > combined[3]["score"] > 0.0


def test_d3_pagination_across_batches_with_privacy_filtering_has_no_dupes_or_gaps(
    tmp_path: Path,
) -> None:
    """Multi-batch pagination when privacy filters drop rows has no duplicates or missing hits."""

    repo = Repository(tmp_path / "vault")
    repo.init()
    # 55 private docs matching short terms (fills > 1 batch of MAX_LIMIT=50)
    for i in range(55):
        repo.add(
            f"私密记录 {i}",
            "私密备份以及私密迁移流程",
            memory_id=f"priv-{i:03d}",
            tenant="synth-tenant",
            privacy="local-private",
        )
    # 1 public FTS doc + 2 public short-term docs
    repo.add(
        "公开NAS",
        "NAS 公共节点",
        memory_id="pub-fts",
        tenant="synth-tenant",
        privacy="public",
    )
    repo.add(
        "公开双词",
        "公开备份和迁移指引",
        memory_id="pub-z-both",
        tenant="synth-tenant",
        privacy="public",
    )
    repo.add(
        "公开单词",
        "公开迁移指引",
        memory_id="pub-a-one",
        tenant="synth-tenant",
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    payload = search_vault(
        repo.root, "NAS 备份迁移", limit=10, tenant="synth-tenant", clearance="public"
    )
    ids = [item["id"] for item in payload["results"]]
    assert ids == ["pub-fts", "pub-z-both", "pub-a-one"]
    assert len(ids) == len(set(ids))


def test_d3_more_short_terms_beats_tiny_one_term_stub_in_large_corpus(tmp_path: Path) -> None:
    """Long multi-term doc still beats a tiny 1-term stub in a 50-doc vault."""

    docs: list[tuple[str, str, str, list[str]]] = [
        (f"mem-bg-{i:02d}", "日常记录", "无关背景文本内容说明" * 5, []) for i in range(48)
    ]
    # Long memory matching BOTH 备份 and 迁移 with a lexicographically larger id
    docs.append(("mem-z-long-both", "详述", "背景信息" * 500 + "备份" + "迁移", []))
    # Tiny stub matching ONLY 迁移 with a lexicographically smaller id
    docs.append(("mem-a-tiny-one", "短", "迁移", []))
    root = _build_trigram_vault(tmp_path, docs)

    payload = search_vault(root, "备份迁移", limit=10, tenant="synth-tenant")
    ids = [item["id"] for item in payload["results"]]
    assert ids == ["mem-z-long-both", "mem-a-tiny-one"]
    assert payload["results"][0]["score"] > payload["results"][1]["score"] > 0.0


def test_d3_two_char_cjk_query_ranks_by_relevance_not_id_alone(tmp_path: Path) -> None:
    """A 2-char CJK query (len <= 2) ranks by relevance score rather than id alone."""

    root = _build_trigram_vault(
        tmp_path,
        [
            ("mem-a-weak", "其他笔记", "长篇普通记录" * 40 + "最后提一次备份", []),
            ("mem-z-strong", "备份策略", "备份备份备份核心备份流程", ["备份"]),
        ],
    )
    payload = search_vault(root, "备份", limit=10, tenant="synth-tenant")
    results = payload["results"]
    assert [item["id"] for item in results] == ["mem-z-strong", "mem-a-weak"]
    assert results[0]["raw_score"] < results[1]["raw_score"] < 0
    assert results[0]["score"] > results[1]["score"] > 0.0


def test_d3_multi_batch_pagination_caches_short_ranking_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-batch pagination computes the short-term SQL scan and ranking only once."""

    repo = Repository(tmp_path / "vault")
    repo.init()
    for i in range(55):
        repo.add(
            f"私密记录 {i}",
            "私密备份以及迁移说明",
            memory_id=f"priv-{i:03d}",
            tenant="synth-tenant",
            privacy="local-private",
        )
    repo.add("公开双词", "备份迁移", memory_id="pub-both", tenant="synth-tenant", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)

    traced_sql: list[str] = []
    real_connect = _connect_index

    def tracing_connect(base: Path) -> sqlite3.Connection:
        conn = real_connect(base)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr("memfw.index.readonly._connect_index", tracing_connect)
    payload = search_vault(
        repo.root, "备份迁移", limit=10, tenant="synth-tenant", clearance="public"
    )
    assert [item["id"] for item in payload["results"]] == ["pub-both"]
    sub_scans = [stmt for stmt in traced_sql if "instr(lower(" in stmt.lower()]
    assert len(sub_scans) == 1


@pytest.mark.parametrize("query", ["迁", "迁移"])
def test_short_cjk_missing_segmenter_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    root = _build_trigram_vault(tmp_path, [("doc-1", "迁移", "测试迁移", [])])
    monkeypatch.setitem(sys.modules, "memfw.index.fts_terms", None)
    payload = search_vault(root, query, tenant="synth-tenant")
    assert payload["degraded"]
    assert "source_error:query_terms" in _error_reasons(payload["errors"])


def test_short_cjk_ranking_reports_native_score_with_skewed_idf(tmp_path: Path) -> None:
    docs = [
        ("both", "甲", "备份迁移" + "普通正文" * 100, []),
        ("one", "乙", "迁移" * 50, []),
        *((f"extra-{n}", "丙", "备份", []) for n in range(6)),
    ]
    root = _build_trigram_vault(tmp_path, docs)
    rows = search_vault(root, "备份迁移", tenant="synth-tenant")["results"]
    assert [row["id"] for row in rows[:2]] == ["one", "both"]
    assert all(isinstance(row["raw_score"], float) and row["raw_score"] < 0 for row in rows)
    assert rows[0]["raw_score"] < rows[1]["raw_score"]


@pytest.mark.parametrize("query", ["迁移", "备份迁移", "NAS 备份迁移"])
def test_short_cjk_public_scores_and_order_ignore_denied_index_rows(
    tmp_path: Path, query: str
) -> None:
    root = _build_trigram_vault(
        tmp_path,
        [
            ("both", "甲", "备份迁移" + "普通正文" * 100, []),
            ("one", "乙", "迁移" * 50, []),
            ("fts", "NAS primary", "NAS storage node", []),
            ("fts-alt", "NAS fallback", "general inventory for the storage rack", []),
            *((f"extra-{i}", "丙", "备份", []) for i in range(6)),
        ],
        privacy="public",
    )
    repo = Repository(root)

    def visible_scores() -> list[tuple[str, float, float]]:
        rows = search_vault(root, query, tenant="synth-tenant", clearance="public")["results"]
        return [(row["id"], row["score"], row["raw_score"]) for row in rows]

    before = visible_scores()
    assert {"one", "both"} <= {identifier for identifier, _, _ in before}
    if "NAS" in query:
        assert [identifier for identifier, _, _ in before[:2]] == ["fts", "fts-alt"]
    for i in range(8):
        repo.add(
            "内部 NAS",
            "内部迁移" * 100,
            memory_id=f"private-{i}",
            tenant="synth-tenant",
            privacy="local-private",
        )
    repo.add("旧 NAS", "旧迁移", memory_id="stale", tenant="synth-tenant", privacy="public")
    repo.add(
        "背景资料",
        "内部参考" * 600,
        memory_id="nonmatch",
        tenant="synth-tenant",
        privacy="local-private",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    # An indexed public row may lose its Markdown after the index was built.
    (root / "memories" / "stale.md").unlink()
    after = visible_scores()
    assert {identifier for identifier, _, _ in before} == {identifier for identifier, _, _ in after}
    assert after == before
    wider = search_vault(
        root, query, tenant="synth-tenant", clearance=frozenset({"public", "local-private"})
    )["results"]
    assert any(row["id"].startswith("private-") for row in wider)


@pytest.mark.parametrize("catalog_admission", [False, True])
@pytest.mark.parametrize("replacement", ["fifo", "symlink"])
def test_short_cjk_ignores_nonregular_markdown_in_admission_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_admission: bool,
    replacement: str,
) -> None:
    root = _build_trigram_vault(
        tmp_path,
        [("hit", "公开笔记", "迁移", []), ("nonmatch", "背景资料", "普通记录", [])],
        privacy="public",
    )
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1" if catalog_admission else "0")
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    indexed_path = root / "memories" / "nonmatch.md"
    outside_path = tmp_path / "outside.md"
    indexed_path.rename(outside_path)

    def search() -> list[dict[str, Any]]:
        return search_vault(root, "迁移", tenant="synth-tenant", clearance="public")["results"]

    expected = search()
    assert [row["id"] for row in expected] == ["hit"]
    if replacement == "symlink":
        indexed_path.symlink_to(outside_path)
        assert search() == expected
        return

    if not hasattr(os, "mkfifo") or not hasattr(signal, "setitimer"):
        pytest.skip("FIFO regression needs POSIX signals and named pipes")
    os.mkfifo(indexed_path)

    def deadline(_signum: int, _frame: Any) -> None:
        pytest.fail("short CJK search blocked opening a FIFO")

    # No process opens the FIFO for writing. SIGALRM bounds the old blocking open.
    previous_handler = signal.signal(signal.SIGALRM, deadline)
    try:
        signal.setitimer(signal.ITIMER_REAL, 2)
        assert search() == expected
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


@pytest.mark.parametrize(
    ("fleet_compat", "tool", "arguments", "sidecar_private"),
    [
        (False, "memory_search", {"mode": "two_stage"}, False),
        (True, "memory_search", {"mode": "two_stage"}, False),
        (True, "recall", {}, False),
        (True, "memory_search", {"mode": "fts"}, True),
        (True, "memory_search", {"mode": "fts", "status": "confirmed"}, True),
        (True, "memory_search", {"mode": "two_stage"}, True),
        (True, "recall", {}, True),
    ],
)
def test_public_mcp_ranking_ignores_denied_short_cjk_rows(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fleet_compat: bool,
    tool: str,
    arguments: dict[str, str],
    sidecar_private: bool,
) -> None:
    from memfw.mcp.server import Gateway

    root = _build_trigram_vault(
        tmp_path,
        [("both", "甲", "备份迁移" + "普通正文" * 100, []), ("one", "乙", "迁移" * 50, [])],
        privacy="public",
    )
    repo = Repository(root)
    metadata = []

    def write_sidecar() -> None:
        status = root / "status"
        status.mkdir(exist_ok=True)
        (status / "memory-meta-index.json").write_text(
            json.dumps({"items": metadata}), encoding="utf-8"
        )

    if "status" in arguments:
        # Twenty higher-scoring rows fill the base page. The compatible FTS
        # probe supplies the two lower-scoring rows after the status filter.
        for identifier in ("both", "one"):
            relative = f"{identifier}.md"
            repo.update(identifier, tags=[f"fleet_path:{relative}"])
            metadata.append({"path": relative, "okf_status": "confirmed"})
        for i in range(20):
            repo.add(
                "备份迁移",
                "备份迁移" * 30,
                memory_id=f"decoy-{i:02}",
                tenant="synth-tenant",
                privacy="public",
            )
        write_sidecar()
        MemoryIndex(repo.index_path).rebuild(repo)
        base = search_vault(root, "备份迁移", tenant="synth-tenant", limit=20)
        assert len(base["results"]) == 20
        assert all(row["id"].startswith("decoy-") for row in base["results"])

    def results() -> list[tuple[str, float, float | None]]:
        gateway = Gateway(
            root, tenant="synth-tenant", clearance="public", fleet_compat=fleet_compat,
        )
        gateway.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {"query": "备份迁移", **arguments}},
            }
        )
        response = json.loads(capsys.readouterr().out.splitlines()[-1])["result"]
        assert not response.get("isError", False)
        payload = json.loads(response["content"][0]["text"])
        return [(row["id"], row["score"], row.get("raw_score")) for row in payload["results"]]

    before = results()
    assert [identifier for identifier, _, _ in before] == ["both", "one"]
    for i in range(6):
        relative = f"synthetic-{i}.md"
        repo.add(
            "内部",
            "备份",
            memory_id=f"private-{i}",
            tenant="synth-tenant",
            privacy="public" if sidecar_private else "local-private",
            tags=[f"fleet_path:{relative}"] if sidecar_private else [],
        )
        metadata.append({"path": relative, "privacy": "local-private"})
    if sidecar_private:
        write_sidecar()
    MemoryIndex(repo.index_path).rebuild(repo)
    after = results()
    assert {identifier for identifier, _, _ in after} == {"both", "one"}
    assert after == before
