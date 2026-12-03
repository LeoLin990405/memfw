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


# ---------------------------------------------------------------------------
# Step 2: C2 (case-insensitive alias & hardlinked DB / sidecar vault boundary)
# ---------------------------------------------------------------------------


def test_c2_case_insensitive_alias_rejected_without_touching_vault(tmp_path: Path) -> None:
    """C2: WORKING (vault) vs working (store dir) on case-insensitive FS fails closed."""
    home = tmp_path / "home"
    home.mkdir()
    vault = home / ".local" / "share" / "memfw" / "WORKING"
    vault.mkdir(parents=True)
    os.chmod(vault, 0o755)
    marker = vault / "vault-marker.txt"
    marker.write_bytes(b"vault-bytes-unchanged")
    os.chmod(marker, 0o644)

    working_alias_dir = home / ".local" / "share" / "memfw" / "working"
    if not working_alias_dir.exists() or not os.path.samefile(vault, working_alias_dir):
        pytest.skip("filesystem is case-sensitive")

    vault_files_before = sorted(p.name for p in vault.iterdir())
    vault_mode_before = os.stat(vault).st_mode & 0o777
    marker_bytes_before = marker.read_bytes()
    marker_mode_before = os.stat(marker).st_mode & 0o777

    store = SqliteWorkingGraphStore(
        working_alias_dir / "alias.sqlite3",
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
    )
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "must fail"}],
        )
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")

    assert sorted(p.name for p in vault.iterdir()) == vault_files_before
    assert (os.stat(vault).st_mode & 0o777) == vault_mode_before
    assert marker.read_bytes() == marker_bytes_before
    assert (os.stat(marker).st_mode & 0o777) == marker_mode_before


def test_c2_hardlinked_main_db_into_vault_rejected_without_modifying_vault(
    tmp_path: Path,
) -> None:
    """C2: hardlinking a valid working DB inside vault rejects read/update and preserves vault."""
    home, vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )
    os.chmod(store.path, 0o644)

    vault_alias = vault / "hardlinked-in-vault.sqlite3"
    os.link(store.path, vault_alias)
    vault_files_before = sorted(p.name for p in vault.iterdir())
    bytes_before = vault_alias.read_bytes()
    mode_before = os.stat(vault_alias).st_mode & 0o777

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read_for_context(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "finding", "text": "must fail"}],
        )

    assert sorted(p.name for p in vault.iterdir()) == vault_files_before
    assert vault_alias.read_bytes() == bytes_before
    assert (os.stat(vault_alias).st_mode & 0o777) == mode_before


def test_c2_hardlinked_journal_sidecar_rejected_without_modifying_vault(
    tmp_path: Path,
) -> None:
    """C2: hardlinked -journal sidecar pointing into vault is rejected before SQLite opens."""
    home, vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )

    vault_file = vault / "sidecar-target.bin"
    vault_file.write_bytes(b"vault-sidecar-bytes")
    os.chmod(vault_file, 0o644)
    journal_path = Path(f"{store.path}-journal")
    os.link(vault_file, journal_path)

    vault_files_before = sorted(p.name for p in vault.iterdir())
    bytes_before = vault_file.read_bytes()
    mode_before = os.stat(vault_file).st_mode & 0o777

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "finding", "text": "must fail"}],
        )

    assert sorted(p.name for p in vault.iterdir()) == vault_files_before
    assert vault_file.read_bytes() == bytes_before
    assert (os.stat(vault_file).st_mode & 0o777) == mode_before


# ---------------------------------------------------------------------------
# Step 3: I1 + Ruling 3 (working_total_limit atomic) & I7 (clock rollback)
# ---------------------------------------------------------------------------


def test_i1_single_session_soft_delete_hits_working_total_limit_atomically(
    tmp_path: Path,
) -> None:
    """I1 + Ruling 3: current session cannot exceed max_rows; over-limit batch rolls back."""
    from memfw.ports.working import WorkingRequestError

    _home, _vault, store = _make_store(tmp_path, max_rows=1000)

    # Accumulate 999 soft-deleted rows + 1 visible row = 1000 rows in one session.
    node_idx = 0
    for _round in range(20):
        batch_size = 50
        add_ops = [
            {
                "op": "add",
                "id": f"n{node_idx + i}",
                "type": "finding",
                "text": f"row {node_idx + i}",
            }
            for i in range(batch_size)
        ]
        res = store.update(app="appx", session_ref="s-solo", ops=add_ops)
        assert all(item["ok"] for item in res["results"])
        # Keep the final node visible on the last round to test atomic edit rollback.
        to_remove = batch_size - 1 if _round == 19 else batch_size
        if to_remove > 0:
            rm_ops = [{"op": "remove", "id": f"n{node_idx + i}"} for i in range(to_remove)]
            rm_res = store.update(app="appx", session_ref="s-solo", ops=rm_ops)
            assert all(item["ok"] for item in rm_res["results"])
        node_idx += batch_size

    state_before = store.read(app="appx", session_ref="s-solo", include_removed=True)
    assert state_before["visible_nodes"] == 1
    assert state_before["removed_nodes"] == 999

    # Mixed batch: edit existing visible node + add 1 new node (1001 > 1000) -> atomic reject!
    with pytest.raises(WorkingRequestError, match=r"^working_total_limit$"):
        store.update(
            app="appx",
            session_ref="s-solo",
            ops=[
                {"op": "edit", "id": "n999", "text": "must-be-rolled-back"},
                {"op": "add", "id": "n1000", "type": "finding", "text": "overflow"},
            ],
        )

    state_after = store.read(app="appx", session_ref="s-solo", include_removed=True)
    assert state_after["visible_nodes"] == 1
    assert state_after["removed_nodes"] == 999
    visible = store.read(app="appx", session_ref="s-solo")["nodes"]
    assert len(visible) == 1
    assert visible[0]["id"] == "n999"
    assert visible[0]["text"] == "row 999"

    # Pure edit without adding new rows still succeeds at exactly max_rows.
    edit_res = store.update(
        app="appx",
        session_ref="s-solo",
        ops=[{"op": "edit", "id": "n999", "text": "edited-in-place"}],
    )
    assert edit_res["results"] == [{"index": 0, "ok": True}]
    assert store.read(app="appx", session_ref="s-solo")["nodes"][0]["text"] == "edited-in-place"


def test_i1_atomic_rollback_preserves_other_sessions_when_current_alone_exceeds_limit(
    tmp_path: Path,
) -> None:
    """I1 + Ruling 3: if current session alone exceeds max_rows, other sessions are NOT evicted."""
    from datetime import timedelta

    from memfw.ports.working import WorkingRequestError

    now = [NOW]
    _home, _vault, store = _make_store(tmp_path, max_rows=1000, clock=lambda: now[0])

    # Seed another older session with 50 rows.
    store.update(
        app="appx",
        session_ref="s-other",
        ops=[
            {"op": "add", "id": f"o{i}", "type": "finding", "text": f"other {i}"} for i in range(50)
        ],
    )
    now[0] = NOW + timedelta(minutes=1)

    # Seed current session with 950 rows (total = 1000).
    for batch in range(19):
        add_ops = [
            {"op": "add", "id": f"c{batch * 50 + i}", "type": "finding", "text": f"cur {i}"}
            for i in range(50)
        ]
        store.update(app="appx", session_ref="s-cur", ops=add_ops)
        rm_ops = [{"op": "remove", "id": f"c{batch * 50 + i}"} for i in range(50)]
        store.update(app="appx", session_ref="s-cur", ops=rm_ops)

    # Adding 20 rows fits (970 <= 1000) once s-other (50) is evicted.
    ok_res = store.update(
        app="appx",
        session_ref="s-cur",
        ops=[
            {"op": "add", "id": f"fit{i}", "type": "finding", "text": f"fit {i}"} for i in range(20)
        ],
    )
    assert all(r["ok"] for r in ok_res["results"])
    assert store.read(app="appx", session_ref="s-other")["nodes"] == []

    # Re-add s-keep (20 rows, total 990), then try adding 40 rows to s-cur (1010 > 1000).
    now[0] = NOW + timedelta(minutes=2)
    store.update(
        app="appx",
        session_ref="s-keep",
        ops=[
            {"op": "add", "id": f"k{i}", "type": "finding", "text": f"keep {i}"} for i in range(20)
        ],
    )
    now[0] = NOW + timedelta(minutes=3)
    with pytest.raises(WorkingRequestError, match=r"^working_total_limit$"):
        store.update(
            app="appx",
            session_ref="s-cur",
            ops=[
                {"op": "add", "id": f"ov{i}", "type": "finding", "text": f"overflow {i}"}
                for i in range(40)
            ],
        )
    # s-keep MUST survive because the rejected transaction rolled back completely.
    assert len(store.read(app="appx", session_ref="s-keep")["nodes"]) == 20


def test_i7_clock_rollback_does_not_regress_session_watermark(tmp_path: Path) -> None:
    """I7: clock rollback on existing session never ages its retention watermark backward."""
    from datetime import timedelta

    now = [NOW]
    _home, _vault, store = _make_store(tmp_path, max_age_days=30, clock=lambda: now[0])

    # Create s1 at T.
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "initial"}],
    )

    # Roll clock back to T - 7 days and edit + add in s1.
    now[0] = NOW - timedelta(days=7)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {"op": "edit", "id": "g1", "text": "edited during rollback"},
            {"op": "add", "id": "f1", "type": "finding", "text": "added during rollback"},
        ],
    )

    # Verify sessions.last_written_epoch remained at T (did NOT regress to T - 7d).
    with sqlite3.connect(store.path) as conn:
        row = conn.execute(
            "SELECT last_written_epoch FROM sessions WHERE app = ? AND session_ref = ?",
            ("appx", "s1"),
        ).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(NOW.timestamp())

    # Advance clock to T + 24 days (24 < 30 days since T, but 31 > 30 days since T - 7d).
    now[0] = NOW + timedelta(days=24)
    store.update(
        app="appx",
        session_ref="s2",
        ops=[{"op": "add", "id": "g2", "type": "goal", "text": "other session"}],
    )

    # s1 MUST survive because its watermark did not move backward!
    s1_nodes = store.read(app="appx", session_ref="s1")["nodes"]
    assert [n["id"] for n in s1_nodes] == ["g1", "f1"]


def test_i7_clock_sampled_after_write_lock_preserves_commit_order(tmp_path: Path) -> None:
    """I7: waiting writer samples clock after acquiring BEGIN IMMEDIATE, not before."""
    from datetime import timedelta

    home, vault, seed = _make_store(tmp_path)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )

    entered_commit = threading.Event()
    release_commit = threading.Event()
    clock_val = [NOW + timedelta(seconds=10)]

    def pause_tx1(_conn: sqlite3.Connection) -> None:
        entered_commit.set()
        assert release_commit.wait(timeout=10.0)

    store1 = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: clock_val[0],
        before_commit_hook=pause_tx1,
    )
    store2 = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: clock_val[0],
    )

    err1: list[BaseException] = []
    err2: list[BaseException] = []

    def run1() -> None:
        try:
            store1.update(
                app="appx",
                session_ref="s1",
                ops=[{"op": "add", "id": "g1", "type": "finding", "text": "tx1"}],
            )
        except BaseException as exc:  # pragma: no cover
            err1.append(exc)

    def run2() -> None:
        try:
            store2.update(
                app="appx",
                session_ref="s1",
                ops=[{"op": "add", "id": "g2", "type": "finding", "text": "tx2"}],
            )
        except BaseException as exc:  # pragma: no cover
            err2.append(exc)

    t1 = threading.Thread(target=run1)
    t1.start()
    assert entered_commit.wait(timeout=5.0)

    # Start t2 while t1 holds BEGIN IMMEDIATE; advance clock BEFORE releasing t1.
    t2 = threading.Thread(target=run2)
    t2.start()
    threading.Event().wait(0.15)
    t_after = NOW + timedelta(seconds=60)
    clock_val[0] = t_after
    release_commit.set()

    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not err1 and not err2

    with sqlite3.connect(seed.path) as conn:
        row = conn.execute(
            "SELECT last_written_epoch FROM sessions WHERE app = ? AND session_ref = ?",
            ("appx", "s1"),
        ).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(t_after.timestamp())
