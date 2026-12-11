"""I4 regression: ``summarize_context_usage`` must read one stable snapshot.

The audit fixture: a WAL-mode usage store starts with 1 returned / 1 reported
item. Right after the ``context_assemblies`` SELECT returns, another connection
deletes the assembly and both report tables in one transaction, commits,
checkpoints (TRUNCATE) and closes, leaving no sidecars. The final state is
0/0. A strict read-only summary must be consistent (1/1 or 0/0) or raise
``UsageStoreSnapshotUnavailableError`` (CLI: ``snapshot_unavailable``, exit 3);
it must never mix the two states into 1/0.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import memfw.usage as usage_mod
from memfw.cli import app as cli_app
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.usage import UsageSignal
from memfw.usage import (
    SqliteUsageSink,
    UsageStoreSnapshotUnavailableError,
    projection_path,
)

UNAVAILABLE = {"status": "unavailable", "reason": "snapshot_unavailable"}
_REAL_CONNECT = sqlite3.connect


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir(exist_ok=True)
    xdg.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    for var in ("MEMFW_MCP_CLEARANCE", "MEMFW_ALLOWED_SOURCES", "MEMFW_TENANT", "MEMFW_APP"):
        monkeypatch.delenv(var, raising=False)


def _make_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    runtime_cfg = dict(config.get("runtime", {}))
    runtime_cfg["usage"] = {"enabled": True}
    runtime_cfg["context"] = {"extended": True, "metering": True}
    runtime_cfg["search"] = {"record_access": False}
    config["runtime"] = runtime_cfg
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return repo


def _seed_wal_store(store_path: Path, memory_id: str) -> None:
    """One assembly + one report, then convert to WAL and close with no sidecars."""

    moment = datetime.now(UTC) - timedelta(minutes=5)
    sink = SqliteUsageSink(store_path)
    sink.record_context_assembly(
        at=moment,
        app="alpha",
        session_ref="sess-i4",
        phase="start",
        pack_version="2",
        call_id="call-i4",
        slots=[("core", 60, 0, "", 2000, (memory_id,))],
    )
    sink.record(UsageSignal((memory_id,), "sess-i4", "alpha", moment))
    conn = _REAL_CONNECT(store_path)
    try:
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        assert mode is not None and str(mode[0]).lower() == "wal"
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    assert _sidecars(store_path) == []


def _sidecars(store_path: Path) -> list[str]:
    return sorted(
        suffix for suffix in ("-wal", "-shm", "-journal") if Path(f"{store_path}{suffix}").exists()
    )


def _delete_all_and_checkpoint(store_path: Path) -> None:
    conn = _REAL_CONNECT(store_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM context_assemblies")
        conn.execute("DELETE FROM used")
        conn.execute("DELETE FROM used_items")
        conn.execute("COMMIT")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    assert _sidecars(store_path) == []


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return self._rows


def _install_mid_read_mutation(monkeypatch: pytest.MonkeyPatch, store_path: Path) -> dict[str, int]:
    """After the reader's ``FROM context_assemblies`` SELECT returns, mutate the store once."""

    state = {"mutations": 0}

    class _MutatingConnection(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            cursor = super().execute(sql, *args, **kwargs)
            if "FROM context_assemblies" in sql and state["mutations"] == 0:
                rows = cursor.fetchall()
                state["mutations"] += 1
                _delete_all_and_checkpoint(store_path)
                return _Rows(rows)
            return cursor

    def _connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if isinstance(database, str) and "mode=ro" in database:
            kwargs["factory"] = _MutatingConnection
        return _REAL_CONNECT(database, *args, **kwargs)

    monkeypatch.setattr(usage_mod.sqlite3, "connect", _connect)
    return state


def _assert_consistent(summary: dict[str, Any]) -> None:
    pair = (summary["returned_items"], summary["reported_items"])
    assert pair in {(1, 1), (0, 0)}, f"torn snapshot {pair}"


def test_i4_mid_read_mutation_never_mixes_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_path = tmp_path / "usage" / "usage.sqlite3"
    _seed_wal_store(store_path, "m-i4")
    initial = SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)
    assert (initial["returned_items"], initial["reported_items"]) == (1, 1)

    state = _install_mid_read_mutation(monkeypatch, store_path)
    try:
        summary = SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)
    except UsageStoreSnapshotUnavailableError:
        summary = None
    assert state["mutations"] == 1
    if summary is not None:
        _assert_consistent(summary)
    assert _sidecars(store_path) == []

    monkeypatch.undo()
    final = SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)
    assert (final["returned_items"], final["reported_items"]) == (0, 0)


def test_i4_cli_mid_read_mutation_unavailable_or_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("I4", "body", memory_id="m-i4-cli", privacy="public", layer=Layer.ANCHOR)
    store_path = projection_path(repo.root)
    _seed_wal_store(store_path, "m-i4-cli")

    runner = CliRunner()
    args = ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    res = runner.invoke(cli_app, args)
    assert res.exit_code == 0, res.stdout
    data = json.loads(res.stdout)
    assert (data["returned_items"], data["reported_items"]) == (1, 1)

    state = _install_mid_read_mutation(monkeypatch, store_path)
    res = runner.invoke(cli_app, args)
    assert state["mutations"] == 1
    data = json.loads(res.stdout)
    if res.exit_code == 3:
        assert data == UNAVAILABLE
    else:
        assert res.exit_code == 0, res.stdout
        _assert_consistent(data)
    assert str(store_path) not in res.stdout


def test_i4_quiet_store_reads_one_to_one_without_side_effects(tmp_path: Path) -> None:
    store_path = tmp_path / "usage" / "usage.sqlite3"
    _seed_wal_store(store_path, "m-i4-quiet")
    store_dir = store_path.parent
    before_files = sorted(p.name for p in store_dir.iterdir())
    before_dir_mtime = os.stat(store_dir).st_mtime_ns
    before_db = os.stat(store_path)

    summary = SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)
    assert summary["exists"] is True
    assert (summary["returned_items"], summary["reported_items"]) == (1, 1)
    assert summary["use_rate"] == 1.0

    assert sorted(p.name for p in store_dir.iterdir()) == before_files
    assert _sidecars(store_path) == []
    assert os.stat(store_dir).st_mtime_ns == before_dir_mtime
    after_db = os.stat(store_path)
    assert after_db.st_mtime_ns == before_db.st_mtime_ns
    assert after_db.st_size == before_db.st_size


def test_i4_missing_store_still_reports_not_exists(tmp_path: Path) -> None:
    store_path = tmp_path / "usage" / "usage.sqlite3"
    assert SqliteUsageSink(store_path).summarize_context_usage(days=7) == {"exists": False}
    assert not store_path.exists()
    assert not store_path.parent.exists()
