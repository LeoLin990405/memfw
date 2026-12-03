"""Regression tests for rev3 audit fixes (C1, C2, I1-I8, M1-M2, Rulings 1-4)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.ports.working import WorkingStoreError
from memfw.runtime.runtime import build_runtime
from memfw.working.store import SqliteWorkingGraphStore, working_store_path

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _make_store(
    tmp_path: Path,
    *,
    max_rows: int = 10_000,
    max_age_days: int = 30,
    clock: Any = None,
    before_connect_hook: Any = None,
    before_commit_hook: Any = None,
) -> tuple[Path, Path, SqliteWorkingGraphStore]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    path = working_store_path(vault, home=home)
    store = SqliteWorkingGraphStore(
        path,
        vault_root=vault,
        home=home,
        max_rows=max_rows,
        max_age_days=max_age_days,
        clock=clock or (lambda: NOW),
        before_connect_hook=before_connect_hook,
        before_commit_hook=before_commit_hook,
    )
    return home, vault, store


def _probe_other_process_write_lock(db_path: Path) -> str:
    """Ask a child process to attempt BEGIN IMMEDIATE with a short timeout."""
    code = (
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1], timeout=0.05, isolation_level=None)\n"
        "try:\n"
        "    c.execute('BEGIN IMMEDIATE')\n"
        "    c.execute('ROLLBACK')\n"
        "    print('ACQUIRED')\n"
        "except sqlite3.OperationalError:\n"
        "    print('LOCKED')\n"
        "finally:\n"
        "    c.close()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(db_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


# ---------------------------------------------------------------------------
# Step 1: C1 (concurrent read must not release SQLite fcntl lock) & I4 (WAL)
# ---------------------------------------------------------------------------


def test_c1_concurrent_read_preserves_committing_tx_lock_across_processes(
    tmp_path: Path,
) -> None:
    """C1: in-process read/read_for_context while update holds BEGIN IMMEDIATE keeps lock."""
    home, vault, seed = _make_store(tmp_path)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )

    entered_commit = threading.Event()
    release_commit = threading.Event()

    def pause_before_commit(_conn: sqlite3.Connection) -> None:
        entered_commit.set()
        assert release_commit.wait(timeout=10.0)

    writer = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
        before_commit_hook=pause_before_commit,
    )
    reader = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
    )

    writer_result: dict[str, Any] = {}
    writer_err: list[BaseException] = []

    def run_writer() -> None:
        try:
            writer_result.update(
                writer.update(
                    app="appx",
                    session_ref="s1",
                    ops=[{"op": "add", "id": "g1", "type": "finding", "text": "tx1"}],
                )
            )
        except BaseException as exc:  # pragma: no cover
            writer_err.append(exc)

    t = threading.Thread(target=run_writer)
    t.start()
    try:
        assert entered_commit.wait(timeout=5.0)
        # Before concurrent read: another process cannot acquire write lock.
        assert _probe_other_process_write_lock(seed.path) == "LOCKED"

        # Run BOTH read() and read_for_context() to completion in the same process.
        read_res = reader.read(app="appx", session_ref="s1")
        assert [n["id"] for n in read_res["nodes"]] == ["g0"]
        ctx_res = reader.read_for_context(app="appx", session_ref="s1")
        assert [n["id"] for n in ctx_res] == ["g0"]

        # After concurrent reads finish: write lock MUST still be held!
        assert _probe_other_process_write_lock(seed.path) == "LOCKED"

        # Start a competing real SqliteWorkingGraphStore.update() in a second process.
        competitor_code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from memfw.working.store import SqliteWorkingGraphStore\n"
            "s = SqliteWorkingGraphStore(Path(sys.argv[1]), vault_root=Path(sys.argv[2]), "
            "home=Path(sys.argv[3]))\n"
            "r = s.update(app='appx', session_ref='s1', "
            "ops=[{'op': 'add', 'id': 'g2', 'type': 'finding', 'text': 'tx2'}])\n"
            "print(json.dumps(r))\n"
        )
        comp = subprocess.Popen(
            [sys.executable, "-c", competitor_code, str(seed.path), str(vault), str(home)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Give competitor time to hit SQLite busy wait while tx1 is still paused.
            try:
                comp.wait(timeout=0.3)
                raise AssertionError(
                    f"Competitor exited before tx1 released lock: rc={comp.returncode}, "
                    f"stdout={comp.stdout.read() if comp.stdout else ''}"
                )
            except subprocess.TimeoutExpired:
                pass
            release_commit.set()
            stdout, stderr = comp.communicate(timeout=10.0)
            assert comp.returncode == 0, f"competitor failed: {stderr}"
        finally:
            release_commit.set()
            if comp.poll() is None:
                comp.kill()
                comp.wait()
    finally:
        release_commit.set()
        t.join(timeout=10.0)

    assert not writer_err
    assert writer_result["results"] == [{"index": 0, "ok": True}]

    # Re-open and confirm BOTH committed writes match their success responses.
    final = reader.read(app="appx", session_ref="s1")
    assert [n["id"] for n in final["nodes"]] == ["g0", "g1", "g2"]


def test_c1_read_preserves_external_sqlite_connection_lock(tmp_path: Path) -> None:
    """C1: store.read() does not release an fcntl lock held by an external sqlite3 connection."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )

    ext = sqlite3.connect(str(store.path), isolation_level=None)
    try:
        ext.execute("BEGIN IMMEDIATE")
        ext.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('probe', '1')")
        assert _probe_other_process_write_lock(store.path) == "LOCKED"

        res = store.read(app="appx", session_ref="s1")
        assert [n["id"] for n in res["nodes"]] == ["g0"]

        assert _probe_other_process_write_lock(store.path) == "LOCKED"
    finally:
        ext.execute("ROLLBACK")
        ext.close()


def test_i4_wal_mode_db_rejected_without_creating_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I4: WAL-mode working DB is rejected across read, context working slot, and closing."""
    home = tmp_path / "home"
    home.mkdir()
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {
        "context": {"extended": True, "recall": False, "metering": False},
        "working": {"enabled": True},
    }
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)

    store_path = working_store_path(vault, home=home)
    seed = SqliteWorkingGraphStore(store_path, vault_root=vault, home=home, clock=lambda: NOW)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    # Switch DB to WAL and close cleanly (header bytes 18=2, 19=2; no -wal/-shm left).
    conn = sqlite3.connect(str(store_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.commit()
    conn.close()

    working_dir = store_path.parent
    files_before = sorted(os.listdir(working_dir))
    assert files_before == [store_path.name]
    bytes_before = store_path.read_bytes()
    assert bytes_before[18] == 2 and bytes_before[19] == 2

    # 1. Direct store.read and store.read_for_context reject WAL with zero sidecars.
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        seed.read(app="appx", session_ref="s1")
    assert sorted(os.listdir(working_dir)) == files_before
    assert store_path.read_bytes() == bytes_before

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        seed.read_for_context(app="appx", session_ref="s1")
    assert sorted(os.listdir(working_dir)) == files_before
    assert store_path.read_bytes() == bytes_before

    # 2. Runtime memory_context with working slot degrades only working slot, zero sidecars.
    rt = build_runtime(vault)
    ctx = rt.memory_context(
        v=2,
        phase="start",
        slots=["working"],
        session_ref="s1",
        app="appx",
    )
    working_slot = next(s for s in ctx["slots"] if s["name"] == "working")
    assert working_slot["degraded"] == "unavailable"
    assert working_slot["entries"] == []
    assert sorted(os.listdir(working_dir)) == files_before
    assert store_path.read_bytes() == bytes_before

    # 3. Runtime closing degrades without creating sidecars.
    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="s1",
        app="appx",
    )
    assert closing_res["phase"] == "closing"
    assert sorted(os.listdir(working_dir)) == files_before
    assert store_path.read_bytes() == bytes_before


def test_i4_regular_wal_or_shm_sidecar_rejected(tmp_path: Path) -> None:
    """I4: presence of regular -wal or -shm sidecar files is rejected before SQLite opens."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{store.path}{suffix}")
        sidecar.write_bytes(b"preexisting-sidecar")
        try:
            with pytest.raises(WorkingStoreError, match="store_unavailable"):
                store.read(app="appx", session_ref="s1")
            assert sidecar.read_bytes() == b"preexisting-sidecar"
        finally:
            sidecar.unlink()
