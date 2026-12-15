"""D4/D5 regression & scenario tests for fix-related-projection-staleness.

Covers all 24 OpenSpec scenarios plus Q1 (semantic fingerprint beyond limit)
and Q2 (MCP 50-row pre-fetch window) across CLI, native MCP, and Fleet MCP.
Direct SQLite mutations are documented with their column dependencies (Q4).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.related import RelatedIndex

REMOTE = "public,shared"
ENV_KEYS = (
    "MEMFW_MCP_CLEARANCE",
    "MEMFW_TENANT",
    "MEMFW_ALLOWED_SOURCES",
    "MEMFW_APP",
    "MEMFW_MCP_FLEET_COMPAT",
    "MEMFW_EMBEDDING_URL",
    "MEMFW_USAGE_SIGNAL",
    "MEMFW_RECORD_ACCESS",
    "MEMFW_CATALOG_EMBEDDER_RELATED",
)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _make_vault(tmp_path: Path, name: str = "vault") -> Repository:
    repo = Repository(tmp_path / name)
    repo.init()
    repo.add("合成标题甲", "stalenessmarker alpha", memory_id="m-pub", privacy="public")
    repo.add("合成标题乙", "stalenessmarker beta", memory_id="m-sh", privacy="shared")
    repo.add("合成标题丙", "stalenessmarker gamma", memory_id="m-priv", privacy="local-private")
    RelatedIndex(repo.root / ".memfw-related.sqlite").rebuild_memory(repo)
    return repo


def _cli(repo: Repository, memory_id: str, *extra: str, db: Path | None = None) -> Any:
    args = [
        "memory-related",
        memory_id,
        "--related-db",
        str(db or (repo.root / ".memfw-related.sqlite")),
        "--root",
        str(repo.root),
        *extra,
    ]
    return CliRunner().invoke(app, args)


def _mcp_call(
    root: Path,
    memory_id: str,
    *,
    limit: int = 10,
    fleet: bool = False,
    capsys: pytest.CaptureFixture[str] | None = None,
    gateway: Gateway | None = None,
) -> dict[str, Any]:
    if gateway is None:
        gateway = Gateway(root, fleet_compat=fleet)
    if capsys is not None:
        capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
    )
    if capsys is not None:
        capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "memory_related",
                "arguments": {"memory_id": memory_id, "limit": limit},
            },
        }
    )
    if capsys is not None:
        out = capsys.readouterr().out.strip().splitlines()
        return json.loads(out[-1])["result"]
    raise AssertionError("capsys is required")


def _assert_cli_related_unavailable(result: Any, root: Path) -> None:
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: related_unavailable\n"
    assert "Traceback" not in result.stderr
    assert str(root) not in result.stderr


def _assert_mcp_error(result: dict[str, Any], expected: str) -> None:
    assert result["isError"] is True
    assert result["content"] == [{"type": "text", "text": expected}]


def _strict_json_loads(raw: str) -> Any:
    def _bad_const(tok: str) -> Any:
        raise ValueError(f"non-RFC8259 constant: {tok}")

    return json.loads(raw, parse_constant=_bad_const)


# --- Requirement: 判定路径的标题与路径取自 vault ---


def test_stale_title_updated_without_rebuild_uses_vault_across_three_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Q3: update m-sh title to non-substring '合成标题丁' without rebuilding DB."""
    repo = _make_vault(tmp_path)
    sh_path = repo.root / "memories" / "m-sh.md"
    sh_path.write_text(
        sh_path.read_text(encoding="utf-8").replace("合成标题乙", "合成标题丁"),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    cli_res = _cli(repo, "m-pub")
    assert cli_res.exit_code == 0
    assert "合成标题乙" not in cli_res.stdout
    cli_items = _strict_json_loads(cli_res.stdout)["related"]
    assert len(cli_items) == 1
    assert cli_items[0]["title"] == "合成标题丁"
    assert cli_items[0]["path"] == "memories/m-sh.md"

    for fleet in (False, True):
        mcp_res = _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys)
        assert mcp_res["isError"] is False
        text = mcp_res["content"][0]["text"]
        assert "合成标题乙" not in text
        items = _strict_json_loads(text)["related"]
        assert items[0]["title"] == "合成标题丁"
        assert items[0]["path"] == "memories/m-sh.md"


def test_cross_vault_related_db_does_not_leak_foreign_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-vault --related-db must show vault A title and never foreign private title."""
    repo_a = _make_vault(tmp_path, "vault_a")
    repo_b = Repository(tmp_path / "vault_b")
    repo_b.init()
    repo_b.add("合成标题甲", "stalenessmarker alpha", memory_id="m-pub", privacy="public")
    repo_b.add("他库私有标题", "stalenessmarker beta", memory_id="m-sh", privacy="local-private")
    RelatedIndex(repo_b.root / ".memfw-related.sqlite").rebuild_memory(repo_b)

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    res = _cli(repo_a, "m-pub", db=repo_b.root / ".memfw-related.sqlite")
    assert res.exit_code == 0
    assert "他库私有标题" not in res.stdout
    assert "他库私有标题" not in res.stderr
    items = _strict_json_loads(res.stdout)["related"]
    assert len(items) == 1
    assert items[0]["title"] == "合成标题乙"
    assert items[0]["path"] == "memories/m-sh.md"


@pytest.mark.parametrize("column", ["title", "path"])
def test_blob_title_or_path_fails_closed_across_three_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    column: str,
) -> None:
    """Direct SQLite mutation: depends on related_items(title, path, id)."""
    repo = _make_vault(tmp_path)
    db = repo.root / ".memfw-related.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(f"UPDATE related_items SET {column}=? WHERE id='m-sh'", (b"\x00blob",))
        con.commit()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_cli_related_unavailable(_cli(repo, "m-pub"), repo.root)
    for fleet in (False, True):
        _assert_mcp_error(
            _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys), "related_unavailable"
        )


# --- Requirement: 判定路径只读读取派生库 ---


def test_old_schema_readonly_preserves_sha256_and_directory_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Direct SQLite mutation: depends on related_items(source, id, title, path, hash, text)."""
    repo = _make_vault(tmp_path)
    db = repo.root / ".memfw-related.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE related_items_old AS "
            "SELECT source, id, title, path, hash, text FROM related_items"
        )
        con.execute("DROP TABLE related_items")
        con.execute("ALTER TABLE related_items_old RENAME TO related_items")
        con.commit()

    before_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    before_files = sorted(p.name for p in repo.root.iterdir())
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    cli_res = _cli(repo, "m-pub")
    assert cli_res.exit_code == 0
    assert [r["id"] for r in _strict_json_loads(cli_res.stdout)["related"]] == ["m-sh"]
    for fleet in (False, True):
        mcp_res = _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys)
        assert mcp_res["isError"] is False
        assert [r["id"] for r in _strict_json_loads(mcp_res["content"][0]["text"])["related"]] == [
            "m-sh"
        ]

    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_sha
    assert sorted(p.name for p in repo.root.iterdir()) == before_files


def test_old_schema_0444_db_in_0555_dir_succeeds_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct SQLite mutation: depends on related_items(source, id, title, path, hash, text)."""
    repo = _make_vault(tmp_path)
    ro_dir = tmp_path / "ro_db_dir"
    ro_dir.mkdir()
    db = ro_dir / "rel.sqlite"
    db.write_bytes((repo.root / ".memfw-related.sqlite").read_bytes())
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE related_items_old AS "
            "SELECT source, id, title, path, hash, text FROM related_items"
        )
        con.execute("DROP TABLE related_items")
        con.execute("ALTER TABLE related_items_old RENAME TO related_items")
        con.commit()

    os.chmod(db, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    os.chmod(
        ro_dir,
        stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH,
    )
    try:
        monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
        res = _cli(repo, "m-pub", db=db)
        assert res.exit_code == 0
        assert [r["id"] for r in _strict_json_loads(res.stdout)["related"]] == ["m-sh"]
    finally:
        os.chmod(ro_dir, stat.S_IRWXU)
        os.chmod(db, stat.S_IRUSR | stat.S_IWUSR)


def test_corrupt_non_sqlite_fails_closed_and_preserves_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_vault(tmp_path)
    db = repo.root / ".memfw-related.sqlite"
    db.write_bytes(b"corrupt non-sqlite payload")
    before_sha = hashlib.sha256(db.read_bytes()).hexdigest()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_cli_related_unavailable(_cli(repo, "m-pub"), repo.root)
    for fleet in (False, True):
        _assert_mcp_error(
            _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys), "related_unavailable"
        )
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_sha


# --- Requirement: evidence 确定性排序 ---


def test_unordered_evidence_is_sorted_and_byte_stable_five_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Direct SQLite mutation: depends on related_edges columns."""
    repo = _make_vault(tmp_path)
    db = repo.root / ".memfw-related.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("DROP TABLE related_edges")
        con.execute(
            "CREATE TABLE related_edges ("
            "src_source TEXT NOT NULL, src_id TEXT NOT NULL, "
            "dst_source TEXT NOT NULL, dst_id TEXT NOT NULL, "
            "method TEXT NOT NULL, score REAL NOT NULL, evidence TEXT NOT NULL)"
        )
        for m in ("zeta", "alpha", "mid"):
            con.execute(
                "INSERT INTO related_edges VALUES ('memory','m-pub','memory','m-sh',?,1.0,?)",
                (m, json.dumps({"method": m})),
            )
        con.commit()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    cli_runs = [_cli(repo, "m-pub").stdout for _ in range(5)]
    assert len(set(cli_runs)) == 1
    ev = json.loads(cli_runs[0])["related"][0]["evidence"]
    assert [e["method"] for e in ev] == ["alpha", "mid", "zeta"]
    assert json.loads(cli_runs[0])["related"][0]["methods"] == ["alpha", "mid", "zeta"]

    for fleet in (False, True):
        mcp_runs = [
            _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys)["content"][0]["text"]
            for _ in range(5)
        ]
        assert len(set(mcp_runs)) == 1
        assert [e["method"] for e in json.loads(mcp_runs[0])["related"][0]["evidence"]] == [
            "alpha",
            "mid",
            "zeta",
        ]


def test_non_object_evidence_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Direct SQLite mutation: depends on related_edges(evidence, dst_id)."""
    repo = _make_vault(tmp_path)
    with sqlite3.connect(repo.root / ".memfw-related.sqlite") as con:
        con.execute("UPDATE related_edges SET evidence='[1,2]' WHERE dst_id='m-sh'")
        con.commit()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_cli_related_unavailable(_cli(repo, "m-pub"), repo.root)
    for fleet in (False, True):
        _assert_mcp_error(
            _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys), "related_unavailable"
        )


# --- Requirement: 三个入口统一错误映射 & 非有限数值 ---


def test_missing_related_edges_table_fails_closed_without_sqlite_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Direct SQLite mutation: depends on related_edges table."""
    repo = _make_vault(tmp_path)
    with sqlite3.connect(repo.root / ".memfw-related.sqlite") as con:
        con.execute("DROP TABLE related_edges")
        con.commit()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    res = _cli(repo, "m-pub")
    _assert_cli_related_unavailable(res, repo.root)
    assert "no such table" not in res.stderr
    for fleet in (False, True):
        mcp_res = _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys)
        _assert_mcp_error(mcp_res, "related_unavailable")
        assert "no such table" not in mcp_res["content"][0]["text"]


def test_locked_db_fails_closed_and_mcp_recovers_after_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_vault(tmp_path)
    db = repo.root / ".memfw-related.sqlite"
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    gateways = {fleet: Gateway(repo.root, fleet_compat=fleet) for fleet in (False, True)}
    locker = sqlite3.connect(db, isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        _assert_cli_related_unavailable(_cli(repo, "m-pub"), repo.root)
        for fleet, gw in gateways.items():
            _assert_mcp_error(
                _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys, gateway=gw),
                "related_unavailable",
            )
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    # After lock release, the exact same gateway instances continue serving normally.
    for fleet, gw in gateways.items():
        ok = _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys, gateway=gw)
        assert ok["isError"] is False
        assert [r["id"] for r in json.loads(ok["content"][0]["text"])["related"]] == ["m-sh"]


def test_missing_db_returns_empty_and_healthy_three_entries_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    cli_res = _cli(repo, "m-pub")
    mcp_res = _mcp_call(repo.root, "m-pub", capsys=capsys)
    fleet_res = _mcp_call(repo.root, "m-pub", fleet=True, capsys=capsys)
    expected = json.loads(cli_res.stdout)
    assert [r["id"] for r in expected["related"]] == ["m-sh"]
    assert json.loads(mcp_res["content"][0]["text"]) == expected
    assert json.loads(fleet_res["content"][0]["text"]) == expected

    # Missing DB -> empty list across all three
    (repo.root / ".memfw-related.sqlite").unlink()
    assert json.loads(_cli(repo, "m-pub").stdout)["related"] == []
    assert (
        json.loads(_mcp_call(repo.root, "m-pub", capsys=capsys)["content"][0]["text"])["related"]
        == []
    )
    assert (
        json.loads(_mcp_call(repo.root, "m-pub", fleet=True, capsys=capsys)["content"][0]["text"])[
            "related"
        ]
        == []
    )


def test_fresh_db_strict_json_and_diff_limited_to_stale_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """S14/S23/S24: fresh DB strict JSON + 4 subjects x 3 limits parity; rename changes title."""
    repo = _make_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    # S23: fresh DB matches closed-state (related_from_vault: false) across 4 subjects x 3 limits
    for lim in (1, 10, 50):
        for mid in ("m-pub", "m-sh", "m-priv", "m-nonexist"):
            cfg = repo.read_config()
            cfg["privacy"] = {"related_from_vault": True}
            repo.configure(cfg)
            cli_on = _cli(repo, mid, "--limit", str(lim))
            mcp_on = _mcp_call(repo.root, mid, limit=lim, fleet=False, capsys=capsys)
            fleet_on = _mcp_call(repo.root, mid, limit=lim, fleet=True, capsys=capsys)

            cfg["privacy"] = {"related_from_vault": False}
            repo.configure(cfg)
            cli_off = _cli(repo, mid, "--limit", str(lim))
            mcp_off = _mcp_call(repo.root, mid, limit=lim, fleet=False, capsys=capsys)
            fleet_off = _mcp_call(repo.root, mid, limit=lim, fleet=True, capsys=capsys)

            assert (cli_on.exit_code, cli_on.stdout, cli_on.stderr) == (
                cli_off.exit_code,
                cli_off.stdout,
                cli_off.stderr,
            )
            assert mcp_on == mcp_off
            assert fleet_on == fleet_off

    cfg = repo.read_config()
    cfg.pop("privacy", None)
    repo.configure(cfg)

    cli_before = _strict_json_loads(_cli(repo, "m-pub").stdout)
    mcp_before = _strict_json_loads(
        _mcp_call(repo.root, "m-pub", capsys=capsys)["content"][0]["text"]
    )
    fleet_before = _strict_json_loads(
        _mcp_call(repo.root, "m-pub", fleet=True, capsys=capsys)["content"][0]["text"]
    )

    sh_path = repo.root / "memories" / "m-sh.md"
    sh_path.write_text(
        sh_path.read_text(encoding="utf-8").replace("合成标题乙", "合成标题丁"),
        encoding="utf-8",
    )

    cli_after = _strict_json_loads(_cli(repo, "m-pub").stdout)
    mcp_after = _strict_json_loads(
        _mcp_call(repo.root, "m-pub", capsys=capsys)["content"][0]["text"]
    )
    fleet_after = _strict_json_loads(
        _mcp_call(repo.root, "m-pub", fleet=True, capsys=capsys)["content"][0]["text"]
    )

    for before, after in (
        (cli_before, cli_after),
        (mcp_before, mcp_after),
        (fleet_before, fleet_after),
    ):
        assert len(before["related"]) == 1 and len(after["related"]) == 1
        assert before["related"][0]["title"] == "合成标题乙"
        assert after["related"][0]["title"] == "合成标题丁"
        b_copy = {k: v for k, v in before["related"][0].items() if k != "title"}
        a_copy = {k: v for k, v in after["related"][0].items() if k != "title"}
        assert a_copy == b_copy


@pytest.mark.parametrize("bad_limit", ["0", "-1"])
def test_cli_cleared_nonpositive_limit_matches_v082_and_fails_closed_on_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_limit: str
) -> None:
    """--limit 0 and negative --limit return [] on healthy DB and fail closed on corrupt DB."""
    repo = _make_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    res = _cli(repo, "m-pub", "--limit", bad_limit)
    assert res.exit_code == 0
    assert _strict_json_loads(res.stdout) == {"memory_id": "m-pub", "related": []}

    (repo.root / ".memfw-related.sqlite").write_bytes(b"corrupt")
    _assert_cli_related_unavailable(_cli(repo, "m-pub", "--limit", bad_limit), repo.root)


@pytest.mark.parametrize(
    ("sql", "forbidden"),
    [
        ("UPDATE related_edges SET evidence='{\"weight\": NaN}' WHERE dst_id='m-sh'", "NaN"),
        ("UPDATE related_edges SET score=9e999 WHERE dst_id='m-sh'", "Infinity"),
    ],
)
def test_nonfinite_values_fail_closed_across_three_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sql: str,
    forbidden: str,
) -> None:
    """Direct SQLite mutation: depends on related_edges(evidence, score, dst_id)."""
    repo = _make_vault(tmp_path)
    with sqlite3.connect(repo.root / ".memfw-related.sqlite") as con:
        con.execute(sql)
        con.commit()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    cli_res = _cli(repo, "m-pub")
    _assert_cli_related_unavailable(cli_res, repo.root)
    assert forbidden not in cli_res.stdout
    assert forbidden not in cli_res.stderr
    for fleet in (False, True):
        mcp_res = _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys)
        _assert_mcp_error(mcp_res, "related_unavailable")
        assert forbidden not in mcp_res["content"][0]["text"]


# --- Requirement: 判定路径邻居读取有上限 ---


def _seed_bulk_neighbors(
    repo: Repository,
    count: int,
    *,
    private_prefix: int = 0,
) -> None:
    """Create ``count`` valid memory files + derived projection edges for ``m-hub``."""
    repo.add("Hub", "hub body", memory_id="m-hub", privacy="public")
    hub_text = (repo.root / "memories" / "m-hub.md").read_text(encoding="utf-8")
    items_rows = [("memory", "m-hub", "Hub", "memories/m-hub.md", "h", "hub", "", "")]
    edges_rows = []
    width = max(2, len(str(count - 1)))
    for i in range(count):
        nid = f"m-n{i:0{width}d}"
        priv = "local-private" if i < private_prefix else "public"
        text = (
            hub_text.replace("id: m-hub", f"id: {nid}")
            .replace("title: Hub", f"title: Title {i}")
            .replace("privacy: public", f"privacy: {priv}")
            .replace("hub body", f"body {i}")
        )
        (repo.root / "memories" / f"{nid}.md").write_text(text, encoding="utf-8")
        items_rows.append(
            ("memory", nid, f"Title {i}", f"memories/{nid}.md", "h", f"body {i}", "", "")
        )
        edges_rows.append(
            ("memory", "m-hub", "memory", nid, "lexical", float(5000 - i), '{"method": "lexical"}')
        )
    db = repo.root / ".memfw-related.sqlite"
    with sqlite3.connect(db) as con:
        con.executescript(
            "CREATE TABLE related_items ("
            "source TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, "
            "path TEXT NOT NULL, hash TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', "
            "tenant TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT '', "
            "PRIMARY KEY (source, id));"
            "CREATE TABLE related_edges ("
            "src_source TEXT NOT NULL, src_id TEXT NOT NULL, "
            "dst_source TEXT NOT NULL, dst_id TEXT NOT NULL, "
            "method TEXT NOT NULL, score REAL NOT NULL, "
            "evidence TEXT NOT NULL, "
            "PRIMARY KEY (src_source, src_id, dst_source, dst_id, method));"
        )
        con.executemany("INSERT INTO related_items VALUES (?,?,?,?,?,?,?,?)", items_rows)
        con.executemany("INSERT INTO related_edges VALUES (?,?,?,?,?,?,?)", edges_rows)
        con.commit()


def test_batched_limit_skips_200_withheld_high_score_neighbors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct SQLite mutation: depends on related_items & related_edges."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    _seed_bulk_neighbors(repo, 300, private_prefix=200)

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    res = _cli(repo, "m-hub", "--limit", "10")
    assert res.exit_code == 0
    ids = [r["id"] for r in _strict_json_loads(res.stdout)["related"]]
    assert ids == [f"m-n{i:03d}" for i in range(200, 210)]


@pytest.mark.load_sensitive
def test_2000_neighbors_batched_speedup_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2,000 public neighbors: batched read matches full read output and cuts latency >2x."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    _seed_bulk_neighbors(repo, 2000, private_prefix=0)

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    t_on: list[float] = []
    out_on = ""
    for _ in range(3):
        t0 = time.monotonic()
        res = _cli(repo, "m-hub", "--limit", "10")
        t_on.append(time.monotonic() - t0)
        assert res.exit_code == 0
        out_on = res.stdout

    cfg = repo.read_config()
    cfg["privacy"] = {"related_from_vault": False}
    repo.configure(cfg)
    t_off: list[float] = []
    out_off = ""
    for _ in range(3):
        t0 = time.monotonic()
        res_off = _cli(repo, "m-hub", "--limit", "10")
        t_off.append(time.monotonic() - t0)
        assert res_off.exit_code == 0
        out_off = res_off.stdout

    assert out_on == out_off
    med_on = sorted(t_on)[1]
    med_off = sorted(t_off)[1]
    assert med_on <= med_off * 0.5, (
        f"load1={os.getloadavg()[0]:.2f}, med_on={med_on:.4f}s, med_off={med_off:.4f}s"
    )


def test_withheld_subject_and_missing_id_have_identical_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    priv_res = _cli(repo, "m-priv")
    miss_res = _cli(repo, "m-nonexist")
    assert priv_res.exit_code == 2 and miss_res.exit_code == 2
    assert priv_res.stdout == "" and miss_res.stdout == ""
    assert priv_res.stderr == "error: Memory not found: m-priv\n"
    assert miss_res.stderr == "error: Memory not found: m-nonexist\n"


# --- Requirement: 回滚开关 & 未判定路径 ---


@pytest.mark.parametrize("bad_val", ["false", 0])
def test_non_bool_related_from_vault_reports_config_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_val: object,
) -> None:
    repo = _make_vault(tmp_path)
    cfg = repo.read_config()
    cfg["privacy"] = {"related_from_vault": bad_val}
    repo.configure(cfg)

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    res = _cli(repo, "m-pub")
    assert res.exit_code == 2
    assert res.stdout == ""
    assert res.stderr == "error: config_error\n"

    for fleet in (False, True):
        _assert_mcp_error(_mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys), "config_error")


def test_uncleared_path_ignores_related_from_vault_switch_and_preserves_old_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    sh_path = repo.root / "memories" / "m-sh.md"
    sh_path.write_text(
        sh_path.read_text(encoding="utf-8").replace("合成标题乙", "合成标题丁"),
        encoding="utf-8",
    )
    outputs = []
    for clr in (None, "", "   "):
        if clr is None:
            monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
        else:
            monkeypatch.setenv("MEMFW_MCP_CLEARANCE", clr)
        for val in (None, True, False, "bogus"):
            cfg = repo.read_config()
            if val is None:
                cfg.pop("privacy", None)
            else:
                cfg["privacy"] = {"related_from_vault": val}
            repo.configure(cfg)
            res = _cli(repo, "m-pub")
            assert res.exit_code == 0
            items = json.loads(res.stdout)["related"]
            assert {r["id"] for r in items} == {"m-sh", "m-priv"}
            sh_item = next(r for r in items if r["id"] == "m-sh")
            assert sh_item["title"] == "合成标题乙"
            outputs.append(res.stdout)
    assert len(set(outputs)) == 1

    # Corrupt DB on uncleared / related_clearance=false paths still raises traceback rc=1
    (repo.root / ".memfw-related.sqlite").write_bytes(b"not sqlite")
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS and "proxy" not in k.lower()}
    env["HOME"] = str(tmp_path / "home")
    code = "import sys; from memfw.cli import app; sys.argv[0] = 'memfw'; app()"
    args = [
        sys.executable,
        "-c",
        code,
        "memory-related",
        "m-pub",
        "--related-db",
        str(repo.root / ".memfw-related.sqlite"),
        "--root",
        str(repo.root),
    ]
    p1 = subprocess.run(args, env=env, capture_output=True, text=True, timeout=60)
    assert p1.returncode == 1
    assert "related_unavailable" not in p1.stderr
    assert "DatabaseError" in p1.stderr

    cfg = repo.read_config()
    cfg["privacy"] = {"related_clearance": False, "related_from_vault": "bogus"}
    repo.configure(cfg)
    p2 = subprocess.run(
        args, env={**env, "MEMFW_MCP_CLEARANCE": REMOTE}, capture_output=True, text=True, timeout=60
    )
    assert p2.returncode == 1
    assert "related_unavailable" not in p2.stderr
    assert "DatabaseError" in p2.stderr


def test_related_from_vault_false_restores_stale_title_and_alters_old_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Direct SQLite mutation: depends on related_items(source, id, title, path, hash, text)."""
    repo = _make_vault(tmp_path)
    sh_path = repo.root / "memories" / "m-sh.md"
    sh_path.write_text(
        sh_path.read_text(encoding="utf-8").replace("合成标题乙", "合成标题丁"),
        encoding="utf-8",
    )
    cfg = repo.read_config()
    cfg["privacy"] = {"related_from_vault": False}
    repo.configure(cfg)

    db = repo.root / ".memfw-related.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE related_items_old AS "
            "SELECT source, id, title, path, hash, text FROM related_items"
        )
        con.execute("DROP TABLE related_items")
        con.execute("ALTER TABLE related_items_old RENAME TO related_items")
        con.commit()

    before_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    cli_res = _cli(repo, "m-pub")
    assert cli_res.exit_code == 0
    assert json.loads(cli_res.stdout)["related"][0]["title"] == "合成标题乙"
    assert hashlib.sha256(db.read_bytes()).hexdigest() != before_sha
    for fleet in (False, True):
        mcp_res = _mcp_call(repo.root, "m-pub", fleet=fleet, capsys=capsys)
        assert json.loads(mcp_res["content"][0]["text"])["related"][0]["title"] == "合成标题乙"

    # Live Gateway reloads vault.yaml on the very next tools/call
    gw = Gateway(repo.root)
    res_off = _mcp_call(repo.root, "m-pub", capsys=capsys, gateway=gw)
    assert json.loads(res_off["content"][0]["text"])["related"][0]["title"] == "合成标题乙"
    cfg["privacy"] = {"related_from_vault": True}
    repo.configure(cfg)
    res_on = _mcp_call(repo.root, "m-pub", capsys=capsys, gateway=gw)
    assert json.loads(res_on["content"][0]["text"])["related"][0]["title"] == "合成标题丁"


# --- Supplementary Q1 & Q2 ---


def test_q1_semantic_mismatch_beyond_limit_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Q1: mismatched semantic edge outside limit=1 still fails closed."""
    repo = _make_vault(tmp_path)
    fp_ok = "a" * 64
    fp_bad = "b" * 64
    # Direct SQLite mutation: depends on related_edges.
    with sqlite3.connect(repo.root / ".memfw-related.sqlite") as con:
        con.execute("DELETE FROM related_edges")
        con.execute(
            "INSERT INTO related_edges VALUES "
            "('memory','m-pub','memory','m-sh','lexical',5.0,'{\"method\":\"lexical\"}')"
        )
        con.execute(
            "INSERT INTO related_edges VALUES "
            "('memory','m-pub','memory','m-priv','semantic',0.1,?)",
            (json.dumps({"method": "semantic", "model": fp_bad}),),
        )
        con.commit()

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    monkeypatch.setenv("MEMFW_CATALOG_EMBEDDER_RELATED", "1")
    monkeypatch.setenv("MEMFW_EMBEDDING_URL", "http://127.0.0.1:1/v1/embeddings")

    class _FakeEmb:
        canonical_fingerprint = fp_ok

    monkeypatch.setattr("memfw.notes.index.embedder_from_env", lambda *_a, **_kw: _FakeEmb())
    monkeypatch.setattr("memfw.runtime.settings.embedder_from_env", lambda *_a, **_kw: _FakeEmb())

    _assert_cli_related_unavailable(_cli(repo, "m-pub", "--limit", "1"), repo.root)
    for fleet in (False, True):
        _assert_mcp_error(
            _mcp_call(repo.root, "m-pub", limit=1, fleet=fleet, capsys=capsys),
            "embedder_mismatch",
        )


def test_q2_mcp_keeps_50_row_prefetch_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Q2: 60 neighbors with top 55 local-private -> MCP returns empty list under 50-row window."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    _seed_bulk_neighbors(repo, 60, private_prefix=55)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    for fleet in (False, True):
        mcp_res = _mcp_call(repo.root, "m-hub", limit=10, fleet=fleet, capsys=capsys)
        assert mcp_res["isError"] is False
        assert json.loads(mcp_res["content"][0]["text"])["related"] == []
