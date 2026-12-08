"""TDD regression tests for D19 R2 & R6 (CLI runtime settings & strict read-only usage store)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.ports.usage import UsageSignal
from memfw.runtime import build_runtime
from memfw.usage import (
    SqliteUsageSink,
    UsageStoreError,
    UsageStoreSnapshotUnavailableError,
    projection_path,
)

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)


def _make_vault(tmp_path: Path, name: str = "vault") -> Repository:
    repo = Repository(tmp_path / name)
    repo.init()
    config = repo.read_config()
    runtime_cfg = dict(config.get("runtime", {}))
    runtime_cfg["usage"] = {"enabled": True}
    runtime_cfg["context"] = {"extended": True, "metering": True}
    runtime_cfg["search"] = {"record_access": False}
    config["runtime"] = runtime_cfg
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return repo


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


def _seed_usage_rows(
    store_path: Path,
    item_ids: list[str],
    *,
    session_ref: str = "sess-r2",
    app: str = "alpha",
    at: datetime | None = None,
) -> None:
    moment = at or (datetime.now(UTC) - timedelta(minutes=5))
    sink = SqliteUsageSink(store_path)
    sink.record_context_assembly(
        at=moment,
        app=app,
        session_ref=session_ref,
        phase="start",
        pack_version="2",
        call_id=f"call-{session_ref}",
        slots=[("core", 60, 0, "", 2000, tuple(item_ids))],
    )
    sink.record(UsageSignal(tuple(item_ids), session_ref, app, moment))


def _run_context_usage_json(vault: Path) -> tuple[int, str]:
    runner = CliRunner()
    res = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(vault), "--days", "7", "--json"]
    )
    return res.exit_code, res.stdout


# ---------------------------------------------------------------------------
# R2: memfw eval context-usage uses _cli_runtime(vault) env resolution
# ---------------------------------------------------------------------------


def test_r2_eval_context_usage_respects_memfw_mcp_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Pub", "body pub", memory_id="m-pub", privacy="public", layer=Layer.ANCHOR)
    repo.add("Shr", "body shr", memory_id="m-shr", privacy="shared", layer=Layer.ANCHOR)
    repo.add("Loc", "body loc", memory_id="m-loc", privacy="local-private", layer=Layer.ANCHOR)

    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt.usage_clock = lambda: recent
    pack = rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="sess-clr", app="alpha", now=recent
    )
    returned = [entry["id"] for slot in pack["slots"] for entry in slot["entries"]]
    assert set(returned) == {"m-pub", "m-shr", "m-loc"}
    rt.memory_used(["m-pub", "m-shr", "m-loc"], "sess-clr", app="alpha")

    # Remote clearance ("public,shared") hides local-private.
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 2
    assert data["reported_items"] == 2

    # Strict public-only clearance hides both shared and local-private.
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 1
    assert data["reported_items"] == 1

    # Local clearance admits all three.
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared,local-private")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 3
    assert data["reported_items"] == 3

    # Malformed clearance fails closed to public only (same as memfw search).
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "not-a-clearance")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 1
    assert data["reported_items"] == 1


def test_r2_eval_context_usage_respects_memfw_allowed_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Manual", "body a", memory_id="m-src-a", source="manual", layer=Layer.ANCHOR)
    repo.add("Imported", "body b", memory_id="m-src-b", source="import-ext", layer=Layer.ANCHOR)

    _seed_usage_rows(projection_path(repo.root), ["m-src-a", "m-src-b"], session_ref="sess-src")

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "manual")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 1
    assert data["reported_items"] == 1

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "manual,import-ext")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 2
    assert data["reported_items"] == 2

    monkeypatch.setenv("MEMFW_ALLOWED_SOURCES", "unrelated-source")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 0
    assert data["reported_items"] == 0


def test_r2_eval_context_usage_respects_memfw_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Tenant A", "body a", memory_id="m-ten-a", tenant="alpha", layer=Layer.ANCHOR)
    repo.add("Tenant B", "body b", memory_id="m-ten-b", tenant="beta", layer=Layer.ANCHOR)

    _seed_usage_rows(projection_path(repo.root), ["m-ten-a", "m-ten-b"], session_ref="sess-ten")

    monkeypatch.setenv("MEMFW_TENANT", "alpha")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 1
    assert data["reported_items"] == 1

    monkeypatch.setenv("MEMFW_TENANT", "beta")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 1
    assert data["reported_items"] == 1

    monkeypatch.setenv("MEMFW_TENANT", "gamma")
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    data = json.loads(out)
    assert data["returned_items"] == 0
    assert data["reported_items"] == 0


# ---------------------------------------------------------------------------
# R6: Strict read-only SqliteUsageSink & snapshot_unavailable contract
# ---------------------------------------------------------------------------


def test_r6_exception_class_hierarchy() -> None:
    assert issubclass(UsageStoreSnapshotUnavailableError, UsageStoreError)


def test_r6_clean_wal_usage_store_no_sidecars_no_dir_mtime_change(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Clean WAL", "body", memory_id="m-wal-1", privacy="public", layer=Layer.ANCHOR)
    store_path = projection_path(repo.root)
    _seed_usage_rows(store_path, ["m-wal-1"], session_ref="sess-wal-clean")

    # Convert usage store to WAL mode, checkpoint, and close cleanly so no -wal/-shm remain.
    conn = sqlite3.connect(store_path)
    try:
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        assert mode is not None and str(mode[0]).lower() == "wal"
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()

    store_dir = store_path.parent
    assert not Path(f"{store_path}-wal").exists()
    assert not Path(f"{store_path}-shm").exists()

    before_files = sorted(p.name for p in store_dir.iterdir())
    before_dir_mtime = os.stat(store_dir).st_mtime_ns
    before_db_mtime = os.stat(store_path).st_mtime_ns
    before_db_sha = hashlib.sha256(store_path.read_bytes()).hexdigest()

    # 1) Direct SqliteUsageSink.summarize_context_usage(strict_readonly=True)
    summary = SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)
    assert summary["exists"] is True
    assert summary["returned_items"] == 1
    assert summary["reported_items"] == 1

    assert sorted(p.name for p in store_dir.iterdir()) == before_files
    assert os.stat(store_dir).st_mtime_ns == before_dir_mtime
    assert os.stat(store_path).st_mtime_ns == before_db_mtime
    assert hashlib.sha256(store_path.read_bytes()).hexdigest() == before_db_sha

    # 2) CLI memfw eval context-usage --json
    code, out = _run_context_usage_json(repo.root)
    assert code == 0, out
    cli_data = json.loads(out)
    assert cli_data["exists"] is True
    assert cli_data["returned_items"] == 1
    assert cli_data["reported_items"] == 1

    assert sorted(p.name for p in store_dir.iterdir()) == before_files
    assert not Path(f"{store_path}-shm").exists()
    assert not Path(f"{store_path}-wal").exists()
    assert os.stat(store_dir).st_mtime_ns == before_dir_mtime
    assert os.stat(store_path).st_mtime_ns == before_db_mtime
    assert hashlib.sha256(store_path.read_bytes()).hexdigest() == before_db_sha


def test_r6_active_nonempty_wal_raises_and_cli_unavailable_zero_sidecars(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Active WAL", "body", memory_id="m-wal-act", privacy="public", layer=Layer.ANCHOR)
    store_path = projection_path(repo.root)
    _seed_usage_rows(store_path, ["m-wal-act"], session_ref="sess-wal-act")

    # Convert to WAL and keep a writer connection with uncheckpointed non-empty -wal.
    writer = sqlite3.connect(store_path)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        now_live = datetime.now(UTC)
        writer.execute(
            "INSERT INTO used (memory_id, session_ref, app, at, at_epoch) VALUES (?, ?, ?, ?, ?)",
            ("m-wal-act", "sess-wal-live", "alpha", now_live.isoformat(), now_live.timestamp()),
        )
        writer.commit()

        wal_path = Path(f"{store_path}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0

        store_dir = store_path.parent
        before_files = sorted(p.name for p in store_dir.iterdir())
        before_dir_mtime = os.stat(store_dir).st_mtime_ns
        before_db_mtime = os.stat(store_path).st_mtime_ns
        before_db_sha = hashlib.sha256(store_path.read_bytes()).hexdigest()

        with pytest.raises(UsageStoreSnapshotUnavailableError):
            SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)

        # Default strict_readonly=True on summarize_context_usage also raises.
        with pytest.raises(UsageStoreSnapshotUnavailableError):
            SqliteUsageSink(store_path).summarize_context_usage(days=7)

        code, out = _run_context_usage_json(repo.root)
        assert code == 3, out
        assert json.loads(out) == {"status": "unavailable", "reason": "snapshot_unavailable"}
        assert str(store_path) not in out

        assert sorted(p.name for p in store_dir.iterdir()) == before_files
        assert os.stat(store_dir).st_mtime_ns == before_dir_mtime
        assert os.stat(store_path).st_mtime_ns == before_db_mtime
        assert hashlib.sha256(store_path.read_bytes()).hexdigest() == before_db_sha
    finally:
        writer.close()

    # Also test a non-empty -wal sidecar with NO -shm present to prove zero -shm is created.
    shm_path = Path(f"{store_path}-shm")
    wal_path = Path(f"{store_path}-wal")
    shm_path.unlink(missing_ok=True)
    wal_path.write_bytes(b"uncheckpointed-wal-bytes")
    assert not shm_path.exists()

    before_files = sorted(p.name for p in store_path.parent.iterdir())
    before_dir_mtime = os.stat(store_path.parent).st_mtime_ns

    with pytest.raises(UsageStoreSnapshotUnavailableError):
        SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)

    code, out = _run_context_usage_json(repo.root)
    assert code == 3, out
    assert json.loads(out) == {"status": "unavailable", "reason": "snapshot_unavailable"}
    assert not shm_path.exists()
    assert sorted(p.name for p in store_path.parent.iterdir()) == before_files
    assert os.stat(store_path.parent).st_mtime_ns == before_dir_mtime


def test_r6_active_nonempty_journal_raises_and_cli_unavailable_zero_sidecars(
    tmp_path: Path,
) -> None:
    repo = _make_vault(tmp_path)
    repo.add("Journal", "body", memory_id="m-jrn-1", privacy="public", layer=Layer.ANCHOR)
    store_path = projection_path(repo.root)
    _seed_usage_rows(store_path, ["m-jrn-1"], session_ref="sess-jrn")

    journal_path = Path(f"{store_path}-journal")
    journal_path.write_bytes(b"active-rollback-journal-bytes")

    store_dir = store_path.parent
    before_files = sorted(p.name for p in store_dir.iterdir())
    before_dir_mtime = os.stat(store_dir).st_mtime_ns
    before_db_sha = hashlib.sha256(store_path.read_bytes()).hexdigest()

    with pytest.raises(UsageStoreSnapshotUnavailableError):
        SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)

    code, out = _run_context_usage_json(repo.root)
    assert code == 3, out
    assert json.loads(out) == {"status": "unavailable", "reason": "snapshot_unavailable"}
    assert str(store_path) not in out

    assert not Path(f"{store_path}-shm").exists()
    assert not Path(f"{store_path}-wal").exists()
    assert sorted(p.name for p in store_dir.iterdir()) == before_files
    assert os.stat(store_dir).st_mtime_ns == before_dir_mtime
    assert hashlib.sha256(store_path.read_bytes()).hexdigest() == before_db_sha


def test_r6_symlink_usage_store_valid_and_dangling(tmp_path: Path) -> None:
    # Case A: symlink pointing to a valid usage DB.
    repo_valid = _make_vault(tmp_path, name="vault-sym-valid")
    repo_valid.add("Sym", "body", memory_id="m-sym-1", privacy="public", layer=Layer.ANCHOR)
    real_db = tmp_path / "real_usage.sqlite3"
    _seed_usage_rows(real_db, ["m-sym-1"], session_ref="sess-sym")

    link_path = projection_path(repo_valid.root)
    link_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    link_path.symlink_to(real_db)

    before_link_dir = sorted(p.name for p in link_path.parent.iterdir())
    before_link_mtime = os.stat(link_path.parent).st_mtime_ns

    with pytest.raises(UsageStoreSnapshotUnavailableError):
        SqliteUsageSink(link_path).summarize_context_usage(days=7, strict_readonly=True)

    code, out = _run_context_usage_json(repo_valid.root)
    assert code == 3, out
    assert json.loads(out) == {"status": "unavailable", "reason": "snapshot_unavailable"}
    assert str(link_path) not in out
    assert str(real_db) not in out
    assert sorted(p.name for p in link_path.parent.iterdir()) == before_link_dir
    assert os.stat(link_path.parent).st_mtime_ns == before_link_mtime

    # Case B: dangling symlink.
    repo_dangling = _make_vault(tmp_path, name="vault-sym-dangling")
    dangling_path = projection_path(repo_dangling.root)
    dangling_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dangling_path.symlink_to(tmp_path / "does-not-exist.sqlite3")
    assert dangling_path.is_symlink()
    assert not dangling_path.exists()

    before_dangling_dir = sorted(p.name for p in dangling_path.parent.iterdir())
    before_dangling_mtime = os.stat(dangling_path.parent).st_mtime_ns

    with pytest.raises(UsageStoreSnapshotUnavailableError):
        SqliteUsageSink(dangling_path).summarize_context_usage(days=7, strict_readonly=True)

    code, out = _run_context_usage_json(repo_dangling.root)
    assert code == 3, out
    assert json.loads(out) == {"status": "unavailable", "reason": "snapshot_unavailable"}
    assert str(dangling_path) not in out
    assert sorted(p.name for p in dangling_path.parent.iterdir()) == before_dangling_dir
    assert os.stat(dangling_path.parent).st_mtime_ns == before_dangling_mtime


def test_r6_symlink_sidecar_raises_and_cli_unavailable(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    repo.add("SymSidecar", "body", memory_id="m-symside-1", privacy="public", layer=Layer.ANCHOR)
    store_path = projection_path(repo.root)
    _seed_usage_rows(store_path, ["m-symside-1"], session_ref="sess-symside")

    wal_link = Path(f"{store_path}-wal")
    wal_link.symlink_to(tmp_path / "missing-target")

    with pytest.raises(UsageStoreSnapshotUnavailableError):
        SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)

    code, out = _run_context_usage_json(repo.root)
    assert code == 3, out
    assert json.loads(out) == {"status": "unavailable", "reason": "snapshot_unavailable"}
    assert not Path(f"{store_path}-shm").exists()


def test_r6_missing_non_symlink_usage_store_returns_exists_false_without_creating(
    tmp_path: Path,
) -> None:
    repo = _make_vault(tmp_path)
    store_path = projection_path(repo.root)
    assert not store_path.exists() and not store_path.is_symlink()

    summary = SqliteUsageSink(store_path).summarize_context_usage(days=7, strict_readonly=True)
    assert summary == {"exists": False}
    assert not store_path.exists()

    code, out = _run_context_usage_json(repo.root)
    assert code == 3, out
    assert json.loads(out) == {"exists": False}
    assert not store_path.exists()
    assert not Path(f"{store_path}-wal").exists()
    assert not Path(f"{store_path}-shm").exists()


def test_r6_strict_readonly_uri_special_chars_and_non_strict_preserved(tmp_path: Path) -> None:
    special_dir = tmp_path / "dir with space #1?q"
    special_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    store_path = special_dir / "usage #test?v=1.sqlite3"
    _seed_usage_rows(store_path, ["m-sp-1"], session_ref="sess-sp", at=NOW)

    before_files = sorted(p.name for p in special_dir.iterdir())
    before_dir_mtime = os.stat(special_dir).st_mtime_ns

    sink = SqliteUsageSink(store_path)
    summary = sink.summarize_context_usage(days=7, now=NOW, strict_readonly=True)
    assert summary["exists"] is True
    assert summary["returned_items"] == 1
    assert summary["reported_items"] == 1
    assert sorted(p.name for p in special_dir.iterdir()) == before_files
    assert os.stat(special_dir).st_mtime_ns == before_dir_mtime

    # Non-strict readers (used by closing path) still work even with active WAL.
    writer = sqlite3.connect(store_path)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(
            "INSERT INTO used (memory_id, session_ref, app, at, at_epoch) VALUES (?, ?, ?, ?, ?)",
            ("m-sp-2", "sess-sp", "alpha", NOW.isoformat(), NOW.timestamp()),
        )
        writer.commit()
        returned = sink.returned_item_ids(session_ref="sess-sp", app="alpha", now=NOW)
        used = sink.session_used_ids(session_ref="sess-sp", app="alpha", now=NOW)
        assert returned == ("m-sp-1",)
        assert "m-sp-2" in used
    finally:
        writer.close()
