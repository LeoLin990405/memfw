"""Unit tests for fix-cjk-trigram-recall (D2: CJK segmentation, D3: short CJK ranking)."""

from __future__ import annotations

import importlib.abc
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.index.fts_terms import fts_query, fts_terms, query_terms
from memfw.index.readonly import _connect_index, fts_query_terms, search_vault
from memfw.retrieval.health import _error_reasons


def _build_trigram_vault(tmp_path: Path, docs: list[tuple[str, str, str, list[str]]]) -> Path:
    """Create a synthetic vault and verify its index uses the trigram tokenizer."""

    repo = Repository(tmp_path / "vault")
    repo.init()
    for memory_id, title, body, tags in docs:
        repo.add(title, body, memory_id=memory_id, tags=tags, tenant="synth-tenant")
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

    traced_sql: list[str] = []
    real_connect = _connect_index

    def tracing_connect(base: Path) -> sqlite3.Connection:
        conn = real_connect(base)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr("memfw.index.readonly._connect_index", tracing_connect)

    payload = search_vault(root, query, limit=10, tenant="synth-tenant")
    ids = [item["id"] for item in payload["results"]]
    assert "doc-backup" in ids
    assert "doc-other" not in ids
    assert payload["degraded"] is False
    assert payload["errors"] == []

    # No FTS MATCH statement handed to SQLite may contain the whole unsegmented clause.
    fts_statements = [stmt for stmt in traced_sql if "MATCH" in stmt.upper()]
    for stmt in fts_statements:
        assert full_clause not in stmt
    assert full_clause not in fts_query_terms(query, "trigram")
    assert full_clause not in query_terms(query, "trigram")


def test_d2_mixed_cjk_and_ascii_rules(tmp_path: Path) -> None:
    """CJK runs use jieba; non-CJK runs keep trigram \\w+ rules; shared builder agrees."""

    mixed = "现在负责备份迁移的是哪台机器？旧方案是迁到 NAS 吗"
    terms = fts_query_terms(mixed, "trigram")
    assert terms == query_terms(mixed, "trigram") == fts_terms(mixed)
    assert "NAS" in terms
    assert "备份" in terms
    assert "迁移" in terms
    assert "现在负责备份迁移的是哪台机器" not in terms
    assert "旧方案是迁到" not in terms

    # Adjacent CJK and ASCII without spaces split cleanly at the CJK boundary.
    adjacent = "用NAS备份foo_bar-baz迁移"
    adj_terms = fts_query_terms(adjacent, "trigram")
    assert adj_terms == query_terms(adjacent, "trigram")
    assert "NAS" in adj_terms
    assert "备份" in adj_terms
    assert "foo_bar" in adj_terms
    assert "baz" in adj_terms
    assert "迁移" in adj_terms
    assert fts_query(adjacent) is not None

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
