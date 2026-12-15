"""Regression tests for rev3 audit fixes (C1, C2, I1-I8, M1-M2, Rulings 1-4)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.ports.working import WorkingStoreError
from memfw.runtime.runtime import build_runtime
from memfw.working.store import SqliteWorkingGraphStore, working_store_path
from tests._case_fs import skip_or_fail_case_insensitive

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
    """C1/F3: reads wait for local mutation and keep its cross-process SQLite lock intact."""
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
    readers = ThreadPoolExecutor(max_workers=2)
    try:
        assert entered_commit.wait(timeout=5.0)
        # Before concurrent read: another process cannot acquire write lock.
        assert _probe_other_process_write_lock(seed.path) == "LOCKED"

        direct_read = readers.submit(reader.read, app="appx", session_ref="s1")
        context_read = readers.submit(reader.read_for_context, app="appx", session_ref="s1")
        for read in (direct_read, context_read):
            with pytest.raises(TimeoutError):
                read.result(timeout=0.15)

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
            # The competing writer also waits until the local transaction ends.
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
        readers.shutdown()

    for nodes in (direct_read.result()["nodes"], context_read.result()):
        assert [n["id"] for n in nodes] in (["g0", "g1"], ["g0", "g1", "g2"])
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


def test_i4_wal_mode_db_read_without_creating_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I4/D14: WAL-mode read, working slot and closing leave disk unchanged."""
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

    assert [n["id"] for n in seed.read(app="appx", session_ref="s1")["nodes"]] == ["g1"]
    assert [n["id"] for n in seed.read_for_context(app="appx", session_ref="s1")] == ["g1"]
    assert sorted(os.listdir(working_dir)) == files_before
    assert store_path.read_bytes() == bytes_before

    rt = build_runtime(vault)
    ctx = rt.memory_context(
        v=2,
        phase="start",
        slots=["working"],
        session_ref="s1",
        app="appx",
    )
    working_slot = next(s for s in ctx["slots"] if s["name"] == "working")
    assert not working_slot.get("degraded")
    assert [entry["id"] for entry in working_slot["entries"]] == ["working:g1"]
    assert sorted(os.listdir(working_dir)) == files_before
    assert store_path.read_bytes() == bytes_before

    # Closing still uses the working generator for a graph containing only a goal.
    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="s1",
        app="appx",
    )
    assert closing_res["phase"] == "closing"
    assert closing_res["writeback"]["generator"] == "working"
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
        skip_or_fail_case_insensitive("filesystem is case-sensitive")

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


# ---------------------------------------------------------------------------
# Step 4: I2 + I3 + Ruling 3 (handoff ID completeness, omitted_count, budget)
# ---------------------------------------------------------------------------


def _setup_handoff_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    turns: list[Any] | None = None,
    working_enabled: bool = True,
) -> tuple[Path, Repository, Path]:
    from tests.conversation_fixtures import turn, write_store

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)

    conv_db = tmp_path / "conversations.sqlite3"
    default_turns = [
        turn(
            "appx",
            "sess-1",
            0,
            "user",
            "Goal: verify synthetic handoff budgeting.",
            "2026-12-02T10:00:00Z",
        ),
        turn(
            "appx",
            "sess-1",
            1,
            "assistant",
            "Decided to keep system untouched.",
            "2026-12-02T10:01:00Z",
        ),
    ]
    write_store(conv_db, turns if turns is not None else default_turns)

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["conversation_store"] = {"path": str(conv_db)}
    cfg["conversation_share"] = {"enabled": True}
    if working_enabled:
        cfg["runtime"] = {"working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return home, repo, conv_db


def _mcp_call(gw: Any, name: str, args: dict[str, Any]) -> tuple[bool, Any]:
    import json

    replies: list[dict[str, Any]] = []
    gw.respond = replies.append
    gw.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    res = replies[-1]["result"]
    text = res["content"][0]["text"]
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = text
    return bool(res.get("isError")), parsed


def test_i2_handoff_long_ids_never_truncated_and_reports_omitted_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I2 + Ruling 3: 200 nodes with 64-char IDs at max_bytes=4096 keep full IDs + omitted_count."""
    import json

    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    gw = Gateway(repo.root, app="appx")

    expected_ids: set[str] = set()
    for batch in range(4):
        ops = []
        for j in range(50):
            nid = f"n{batch * 50 + j:03d}-" + ("x" * 59)  # 64 chars (max legal ID length)
            assert len(nid) == 64
            expected_ids.add(nid)
            ops.append({"op": "add", "id": nid, "type": "finding", "text": "中" * 120})
        gw.runtime.working_update(app="appx", session_ref="sess-1", ops=ops)

    _, base_pack = _mcp_call(
        gw, "conversations_handoff", {"session_id": "sess-1", "app": "appx", "max_bytes": 4096}
    )
    is_err, pack = _mcp_call(
        gw,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1", "max_bytes": 4096},
    )
    assert is_err is False
    raw = json.dumps(pack, ensure_ascii=False).encode("utf-8")
    assert len(raw) <= 4096
    assert pack["system"] == base_pack["system"]

    wg = pack["working_graph"]
    wg_bytes = len(json.dumps(wg, ensure_ascii=False).encode("utf-8"))
    assert wg_bytes <= 2048
    assert wg["truncated"] is True
    assert wg["omitted_count"] > 0
    assert len(wg["nodes"]) + len(wg["truncated_ids"]) + wg["omitted_count"] == 200
    for tid in wg["truncated_ids"]:
        assert tid in expected_ids
        assert len(tid) == 64


def test_ruling3_zero_remaining_budget_omits_working_graph_with_budget_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 3: when base pack fills max_bytes=4096, working_graph is omitted with budget."""
    import json

    from memfw.mcp.server import Gateway
    from tests.conversation_fixtures import turn

    # Craft turns so base pack leaves less than the minimal working_graph shell under 4096.
    long_sid = "sess-" + ("1" * 100)
    big_turns = [
        turn("appx", long_sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-02T10:00:00Z"),
        turn("appx", long_sid, 1, "assistant", "Note: " + ("b" * 740), "2026-12-02T10:01:00Z"),
    ]
    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch, turns=big_turns)
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref=long_sid,
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "wg goal"}],
    )

    _, base_pack = _mcp_call(
        gw, "conversations_handoff", {"session_id": long_sid, "app": "appx", "max_bytes": 4096}
    )
    assert len(json.dumps(base_pack, ensure_ascii=False).encode("utf-8")) > 3820

    is_err, pack = _mcp_call(
        gw,
        "conversations_handoff",
        {"session_id": long_sid, "app": "appx", "session_ref": long_sid, "max_bytes": 4096},
    )
    assert is_err is False
    assert "working_graph" not in pack
    assert pack["working_omitted"] == "budget"
    assert pack["system"] == base_pack["system"]


def test_i3_cli_and_fleet_final_utf8_bytes_respect_max_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I3 + Ruling 3: CLI indented JSON, CLI markdown, and fleet output all obey max_bytes."""
    import json

    from typer.testing import CliRunner

    from memfw.cli import app as cli_app
    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    gw = Gateway(repo.root, app="appx")
    for batch in range(4):
        ops = [
            {
                "op": "add",
                "id": f"n{batch * 50 + j:03d}-long-identifier",
                "type": "finding",
                "text": "多字节内容" * 40,
            }
            for j in range(50)
        ]
        gw.runtime.working_update(app="appx", session_ref="sess-1", ops=ops)

    # 1. CLI --format json (indented JSON + trailing newline) <= 4096 UTF-8 bytes
    cli_runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"})
    res_json = cli_runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--as-app",
            "appx",
            "--app",
            "appx",
            "--session-ref",
            "sess-1",
            "--max-bytes",
            "4096",
            "--format",
            "json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    assert len(res_json.stdout.encode("utf-8")) <= 4096
    cli_payload = json.loads(res_json.stdout)
    assert "working_graph" in cli_payload
    wg = cli_payload["working_graph"]
    assert len(wg["nodes"]) + len(wg["truncated_ids"]) + wg["omitted_count"] == 200

    # 2. CLI --format md <= 4096 UTF-8 bytes
    res_md = cli_runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--as-app",
            "appx",
            "--app",
            "appx",
            "--session-ref",
            "sess-1",
            "--max-bytes",
            "4096",
            "--format",
            "md",
        ],
    )
    assert res_md.exit_code == 0, res_md.output
    assert len(res_md.stdout.encode("utf-8")) <= 4096

    # 3. Fleet compat conversation_handoff (with as_app + for_app outer fields) <= 4096 UTF-8 bytes
    gw_fleet = Gateway(repo.root, app="appx", fleet_compat=True)
    is_err, fleet_pack = _mcp_call(
        gw_fleet,
        "conversation_handoff",
        {
            "session_id": "sess-1",
            "app": "appx",
            "for_app": "appx",
            "session_ref": "sess-1",
            "max_bytes": 4096,
        },
    )
    assert is_err is False
    assert fleet_pack["as_app"] == "appx"
    assert fleet_pack["for_app"] == "appx"
    assert len(json.dumps(fleet_pack, ensure_ascii=False).encode("utf-8")) <= 4096


# ---------------------------------------------------------------------------
# Step 5: Ruling 2 + I8 (session_mismatch, cross-vendor default, app_unpinned)
# ---------------------------------------------------------------------------


def test_ruling2_handoff_session_mismatch_omits_working_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 2: handoff attaches working_graph only when session_ref == source session_id."""
    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref="wg-other",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "other graph"}],
    )
    gw.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g2", "type": "goal", "text": "matching graph"}],
    )

    _, base = _mcp_call(gw, "conversations_handoff", {"session_id": "sess-1", "app": "appx"})
    is_err, mismatch = _mcp_call(
        gw,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "wg-other"},
    )
    assert is_err is False
    assert "working_graph" not in mismatch
    assert mismatch["working_omitted"] == "session_mismatch"
    assert mismatch["system"] == base["system"]

    # Opt-out with include_working=False omits both working_graph and working_omitted.
    is_err, opt_out = _mcp_call(
        gw,
        "conversations_handoff",
        {
            "session_id": "sess-1",
            "app": "appx",
            "session_ref": "wg-other",
            "include_working": False,
        },
    )
    assert is_err is False
    assert opt_out == base

    # Exact match attaches working_graph.
    is_err, matched = _mcp_call(
        gw,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    assert is_err is False
    assert "working_omitted" not in matched
    assert [n["id"] for n in matched["working_graph"]["nodes"]] == ["g2"]


def test_ruling2_cross_vendor_handoff_defaults_off_and_explicit_opt_in_attaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 2: cross-vendor (for_agent != owner app) omits working_graph unless explicit."""
    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "session goal"}],
    )

    # Cross-vendor without include_working -> default False (no working_graph).
    is_err, cross_default = _mcp_call(
        gw,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1", "for_agent": "appz"},
    )
    assert is_err is False
    assert "working_graph" not in cross_default
    assert "working_omitted" not in cross_default

    # Cross-vendor WITH explicit include_working=True -> attaches working_graph.
    is_err, cross_explicit = _mcp_call(
        gw,
        "conversations_handoff",
        {
            "session_id": "sess-1",
            "app": "appx",
            "session_ref": "sess-1",
            "for_agent": "appz",
            "include_working": True,
        },
    )
    assert is_err is False
    assert [n["id"] for n in cross_explicit["working_graph"]["nodes"]] == ["g1"]

    # Same-vendor (for_agent == owner app) without include_working -> default True.
    is_err, same_vendor = _mcp_call(
        gw,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1", "for_agent": "appx"},
    )
    assert is_err is False
    assert [n["id"] for n in same_vendor["working_graph"]["nodes"]] == ["g1"]


def test_i8_ruling2_fleet_unpinned_app_fails_closed_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I8 + D14: unpinned fleet tools protect the graph at each entry point."""
    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    cfg = repo.read_config()
    cfg["runtime"] = {
        "context": {"extended": True, "recall": False, "metering": False},
        "working": {"enabled": True},
    }
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    # Pinned appx writes a node.
    gw_pinned = Gateway(repo.root, app="appx", fleet_compat=True)
    is_err, _ = _mcp_call(
        gw_pinned,
        "working_update",
        {
            "session_ref": "sess-1",
            "ops": [{"op": "add", "id": "g1", "type": "goal", "text": "appx private"}],
        },
    )
    assert is_err is False

    # Unpinned fleet gateway (no server-side app configured).
    gw_unpinned = Gateway(repo.root, fleet_compat=True)
    replies: list[dict[str, Any]] = []
    gw_unpinned.respond = replies.append  # type: ignore[method-assign]

    # Before initialize: working_read / working_update fail closed with app_unpinned.
    is_err, text = _mcp_call(gw_unpinned, "working_read", {"session_ref": "sess-1"})
    assert is_err is True and text == "app_unpinned"
    is_err, text = _mcp_call(
        gw_unpinned,
        "working_update",
        {"session_ref": "sess-1", "ops": [{"op": "add", "id": "x", "type": "goal", "text": "hi"}]},
    )
    assert is_err is True and text == "app_unpinned"

    # Client self-declares clientInfo.name="appx" via initialize.
    gw_unpinned.handle(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "initialize",
            "params": {"clientInfo": {"name": "appx", "version": "1.0"}},
        }
    )

    # Working tools STILL fail closed with app_unpinned (cannot hijack appx's namespace!).
    is_err, text = _mcp_call(gw_unpinned, "working_read", {"session_ref": "sess-1"})
    assert is_err is True and text == "app_unpinned"
    is_err, text = _mcp_call(
        gw_unpinned,
        "working_update",
        {"session_ref": "sess-1", "ops": [{"op": "add", "id": "x", "type": "goal", "text": "hi"}]},
    )
    assert is_err is True and text == "app_unpinned"

    # The working slot degrades within the pack. Closing stays a normal pack
    # and does not read the pinned app's graph.
    is_err, working_ctx = _mcp_call(
        gw_unpinned,
        "memory_context",
        {"v": 2, "phase": "start", "slots": ["working"], "session_ref": "sess-1"},
    )
    assert is_err is False
    (slot,) = working_ctx["slots"]
    assert slot["entries"] == []
    assert slot["degraded"] == "app_unpinned"

    is_err, closing = _mcp_call(
        gw_unpinned,
        "memory_context",
        {"v": 2, "phase": "closing", "session_ref": "sess-1"},
    )
    assert is_err is False, closing
    assert "appx private" not in str(closing)
    writeback = closing.get("writeback") if isinstance(closing, dict) else None
    if isinstance(writeback, dict):
        assert writeback.get("generator") != "working"

    # Non-working memory_context still works normally.
    is_err, core_ctx = _mcp_call(
        gw_unpinned,
        "memory_context",
        {"v": 2, "phase": "start", "slots": ["core"]},
    )
    assert is_err is False
    assert core_ctx["v"] == 2

    # Fleet conversation_handoff omits working_graph with working_omitted="app_unpinned".
    is_err, handoff = _mcp_call(
        gw_unpinned,
        "conversation_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    assert is_err is False
    assert "working_graph" not in handoff
    assert handoff["working_omitted"] == "app_unpinned"

    # Reserved clientInfo.name="operator" also gets clean app_unpinned (not legacy text).
    gw_op = Gateway(repo.root, fleet_compat=True)
    gw_op.respond = lambda _msg: None  # type: ignore[method-assign]
    gw_op.handle(
        {
            "jsonrpc": "2.0",
            "id": 100,
            "method": "initialize",
            "params": {"clientInfo": {"name": "operator", "version": "1.0"}},
        }
    )
    is_err, text = _mcp_call(gw_op, "working_read", {"session_ref": "sess-1"})
    assert is_err is True and text == "app_unpinned"


# ---------------------------------------------------------------------------
# Step 6: I5 (strict row decoding) & I6 (surrogate Unicode + OSError normalization)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("parents_json", '[{"bad": 1}]'),
        ("parents_json", '[["nested"]]'),
        ("source_json", "[123]"),
        ("source_json", '["wg:s1/g1"]'),
        ("status", "invalid_status"),
        ("updated_at", "not-a-timestamp"),
        ("removed", 2),
        ("text", "x" * 501),
    ],
)
def test_i5_corrupted_row_rejected_across_read_context_closing_and_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    column: str,
    bad_value: Any,
) -> None:
    """I5: corrupted row columns/elements map to store_unavailable; update commits 0 ops."""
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
    store = SqliteWorkingGraphStore(store_path, vault_root=vault, home=home, clock=lambda: NOW)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "f1", "type": "finding", "text": "valid finding"}],
    )

    with sqlite3.connect(str(store_path)) as conn:
        conn.execute(
            f"UPDATE nodes SET {column} = ?"
            " WHERE app = 'appx' AND session_ref = 's1' AND id = 'f1'",
            (bad_value,),
        )
        conn.commit()

    with pytest.raises(WorkingStoreError, match=r"^store_unavailable$"):
        store.read(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match=r"^store_unavailable$"):
        store.read_for_context(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match=r"^store_unavailable$"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f2", "type": "finding", "text": "must not commit"}],
        )

    # Confirm f2 was NOT committed.
    with sqlite3.connect(str(store_path)) as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM nodes").fetchall()]
    assert ids == ["f1"]

    # working slot degrades ONLY working slot; closing produces no suggestions from corrupted row.
    rt = build_runtime(vault)
    ctx = rt.memory_context(
        v=2,
        phase="start",
        slots=["core", "working"],
        session_ref="s1",
        app="appx",
    )
    by_name = {s["name"]: s for s in ctx["slots"]}
    assert by_name["working"]["degraded"] == "unavailable"
    assert by_name["working"]["entries"] == []
    assert by_name["core"].get("degraded") is None

    closing_res = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="s1",
        app="appx",
    )
    assert closing_res["writeback"]["suggestions"] == []


def test_i6_unpaired_surrogate_in_text_or_source_fails_only_that_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I6: unpaired UTF-16 surrogates in text/source return per-op errors; valid siblings commit."""
    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    gw = Gateway(repo.root, app="appx")

    is_err, payload = _mcp_call(
        gw,
        "working_update",
        {
            "session_ref": "s-uni",
            "ops": [
                {"op": "add", "id": "ok1", "type": "finding", "text": "valid sibling"},
                {"op": "add", "id": "bad1", "type": "finding", "text": "bad \ud800 text"},
                {
                    "op": "add",
                    "id": "bad2",
                    "type": "finding",
                    "text": "ok text",
                    "source": ["mem:mem-\ud800"],
                },
            ],
        },
    )
    assert is_err is False
    assert payload["results"] == [
        {"index": 0, "ok": True},
        {"index": 1, "ok": False, "error": "invalid_text"},
        {"index": 2, "ok": False, "error": "invalid_source"},
    ]
    assert payload["visible_nodes"] == 1

    is_err_r, read_out = _mcp_call(gw, "working_read", {"session_ref": "s-uni"})
    assert is_err_r is False
    assert [n["id"] for n in read_out["nodes"]] == ["ok1"]


def test_i6_permission_chmod_failure_normalized_without_path_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I6: OSError during permission tightening normalizes to store_unavailable in MCP & CLI."""
    import json

    from typer.testing import CliRunner

    from memfw.cli import app as cli_app
    from memfw.mcp.server import Gateway

    home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch)
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref="s-perm",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )
    db_path = working_store_path(repo.root, home=home)
    os.chmod(db_path, 0o644)

    def _boom_chmod(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("denied /synthetic-only-path/working.sqlite3")

    monkeypatch.setattr(os, "chmod", _boom_chmod)

    # MCP normalizes to exact store_unavailable without leaking path.
    is_err, text = _mcp_call(
        gw,
        "working_update",
        {
            "session_ref": "s-perm",
            "ops": [{"op": "add", "id": "g1", "type": "finding", "text": "fail"}],
        },
    )
    assert is_err is True
    assert text == "store_unavailable"
    assert "synthetic-only-path" not in text

    # CLI exits 1 with store_unavailable and no path leakage.
    cli_runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
    res = cli_runner.invoke(
        cli_app,
        [
            "working",
            "update",
            "--root",
            str(repo.root),
            "--as-app",
            "appx",
            "--session-ref",
            "s-perm",
            "--ops",
            "-",
        ],
        input=json.dumps([{"op": "add", "id": "g1", "type": "finding", "text": "fail"}]),
    )
    assert res.exit_code == 1
    assert "store_unavailable" in res.output
    assert "synthetic-only-path" not in res.output


# ---------------------------------------------------------------------------
# Step 7: Ruling 1 (schema), Ruling 4 (read-only + metering), M1, M2
# ---------------------------------------------------------------------------


def test_ruling1_tools_schema_rules_across_switch_combinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 1: handoff params exposed only when working on; memory_context only when both on."""
    from memfw.mcp.server import Gateway

    _home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch, working_enabled=False)

    def _set_flags(*, extended: bool, working: bool) -> None:
        cfg = repo.read_config()
        cfg["runtime"] = {
            "context": {"extended": extended, "recall": False, "metering": False},
            "working": {"enabled": working},
        }
        repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    # Closed state (normal and fleet)
    _set_flags(extended=False, working=False)
    base_normal = {t["name"]: t for t in Gateway(repo.root, app="appx").tools()}
    base_fleet = {t["name"]: t for t in Gateway(repo.root, app="appx", fleet_compat=True).tools()}
    assert "session_ref" not in base_normal["conversations_handoff"]["inputSchema"]["properties"]
    assert (
        "include_working" not in base_normal["conversations_handoff"]["inputSchema"]["properties"]
    )
    assert "session_ref" not in base_fleet["conversation_handoff"]["inputSchema"]["properties"]
    assert "working_update" not in base_normal and "working_read" not in base_normal

    # Working ON, extended OFF: handoff exposes 2 new params; memory_context untouched.
    _set_flags(extended=False, working=True)
    wg_only_list = Gateway(repo.root, app="appx").tools()
    wg_only = {t["name"]: t for t in wg_only_list}
    assert [t["name"] for t in wg_only_list[-2:]] == ["working_update", "working_read"]
    assert wg_only["memory_context"] == base_normal["memory_context"]
    handoff_props = wg_only["conversations_handoff"]["inputSchema"]["properties"]
    assert "session_ref" in handoff_props and "include_working" in handoff_props
    for name, tool in base_normal.items():
        if name != "conversations_handoff":
            assert wg_only[name] == tool

    # Fleet with working ON, extended OFF: conversation_handoff exposes 2 new params.
    wg_fleet_list = Gateway(repo.root, app="appx", fleet_compat=True).tools()
    wg_fleet = {t["name"]: t for t in wg_fleet_list}
    assert [t["name"] for t in wg_fleet_list[-2:]] == ["working_update", "working_read"]
    fleet_h_props = wg_fleet["conversation_handoff"]["inputSchema"]["properties"]
    assert "session_ref" in fleet_h_props and "include_working" in fleet_h_props

    # Both ON: memory_context adds working to slots enum; handoff exposes 2 params; resources same.
    _set_flags(extended=True, working=True)
    gw_both = Gateway(repo.root, app="appx")
    both = {t["name"]: t for t in gw_both.tools()}
    enum = both["memory_context"]["inputSchema"]["properties"]["slots"]["items"]["enum"]
    assert enum[-1] == "working"
    assert "session_ref" in both["conversations_handoff"]["inputSchema"]["properties"]
    assert gw_both.resources() == Gateway(repo.root, app="appx").resources()


def test_ruling4_readonly_guarantee_and_metering_id_count_only_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 4: read/slot/closing never write vault/working DB; metering logs IDs/counts only."""
    import hashlib

    home = tmp_path / "home"
    home.mkdir()
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)

    cfg = repo.read_config()
    cfg["runtime"] = {
        "usage": {"enabled": True},
        "context": {"extended": True, "recall": False, "metering": True},
        "working": {"enabled": True},
    }
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    secret_body = "unique-node-body-never-in-usage-db-ruling4"
    rt = build_runtime(vault)
    rt.working_update(
        app="appx",
        session_ref="s-ro",
        ops=[
            {"op": "add", "id": "g1", "type": "goal", "text": "goal text"},
            {"op": "add", "id": "f1", "type": "finding", "text": secret_body},
        ],
    )

    def _snap(root: Path) -> dict[str, str]:
        return {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    wg_path = working_store_path(vault, home=home)
    vault_before = _snap(vault)
    wg_dir_before = _snap(wg_path.parent)

    # Execute all three read-only entrypoints with L3 metering enabled.
    rt.working_read(app="appx", session_ref="s-ro")
    ctx = rt.memory_context(v=2, phase="start", slots=["working"], session_ref="s-ro", app="appx")
    assert len(ctx["slots"][0]["entries"]) == 2
    closing_out = rt.memory_context(v=2, phase="closing", session_ref="s-ro", app="appx")
    assert len(closing_out["writeback"]["suggestions"]) == 1

    # Vault and working store directory MUST be 100% byte-identical.
    assert _snap(vault) == vault_before
    assert _snap(wg_path.parent) == wg_dir_before

    # L3 usage DB may contain working entry IDs and closing suggestion_count, NEVER node text.
    usage_dir = home / ".local" / "share" / "memfw" / "usage"
    usage_dbs = list(usage_dir.glob("*.sqlite3")) if usage_dir.exists() else []
    assert usage_dbs
    raw_usage = b"".join(p.read_bytes() for p in usage_dbs)
    assert secret_body.encode("utf-8") not in raw_usage
    assert b"working:f1" in raw_usage


def test_m1_cli_no_working_validates_session_ref_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1: CLI --no-working still validates --session-ref when working graph is enabled."""
    import json

    from typer.testing import CliRunner

    from memfw.cli import app as cli_app

    home, repo, _db = _setup_handoff_env(tmp_path, monkeypatch, working_enabled=True)
    cli_runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})

    # Invalid session_ref with --no-working MUST fail with exit 2 (same as MCP).
    bad = cli_runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--as-app",
            "appx",
            "--app",
            "appx",
            "--no-working",
            "--session-ref",
            "../x",
            "--format",
            "json",
        ],
    )
    assert bad.exit_code == 2
    assert "invalid_argument:session_ref:invalid" in bad.output

    # Valid session_ref with --no-working succeeds, omits working_graph, creates no store.
    ok = cli_runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--as-app",
            "appx",
            "--app",
            "appx",
            "--no-working",
            "--session-ref",
            "sess-1",
            "--format",
            "json",
        ],
    )
    assert ok.exit_code == 0, ok.output
    assert "working_graph" not in json.loads(ok.stdout)
    assert not (home / ".local" / "share" / "memfw" / "working").exists()

    # When working graph is disabled, --no-working --session-ref ../x is ignored (closed state).
    cfg = repo.read_config()
    cfg["runtime"] = {"working": {"enabled": False}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    closed = cli_runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--as-app",
            "appx",
            "--app",
            "appx",
            "--no-working",
            "--session-ref",
            "../x",
            "--format",
            "json",
        ],
    )
    assert closed.exit_code == 0, closed.output
    assert "working_graph" not in json.loads(closed.stdout)


def test_m2_conversation_turn_ref_canonical_decimal_matches_offset_and_turn(
    tmp_path: Path,
) -> None:
    """M2 (landed spec r19): #t<n> accepts canonical decimal (#t0, #t7), rejects #t01."""
    from memfw.ports.refs import is_valid_evidence_ref, parse_conversation_turn_ref

    assert parse_conversation_turn_ref("conversation:appx/sess-1#t0") == ("appx", "sess-1", 0)
    assert parse_conversation_turn_ref("conversation:appx/sess-1#t7") == ("appx", "sess-1", 7)
    assert is_valid_evidence_ref("appx:sess-1@0", allow_working_graph=False) is True
    assert is_valid_evidence_ref("appx:sess-1@01", allow_working_graph=False) is False
    assert is_valid_evidence_ref("conv:appx:sess-1#turn1", allow_working_graph=False) is True
    assert is_valid_evidence_ref("conv:appx:sess-1#turn01", allow_working_graph=False) is False

    for bad in (
        "conversation:appx/sess-1#t01",
        "conversation:appx/sess-1#t007",
        "conversation:appx/sess-1#t",
        "conversation:appx/sess-1#t-1",
        "conversation:appx/sess-1#t+1",
        "conversation:appx/sess-1#t1.5",
        "conversation:appx/sess-1#t²",
        "conversation:appx/sess-1#t" + ("9" * 19),
    ):
        assert parse_conversation_turn_ref(bad) is None, bad

    # Verify #t0 accepted verbatim and #t01 rejected with invalid_source (no node created).
    _home, _vault, store = _make_store(tmp_path)
    res = store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "f0",
                "type": "finding",
                "text": "from turn 0",
                "source": ["conversation:appx/sess-1#t0"],
            },
            {
                "op": "add",
                "id": "f01",
                "type": "finding",
                "text": "leading zero rejected",
                "source": ["conversation:appx/sess-1#t01"],
            },
        ],
    )
    assert res["results"] == [
        {"index": 0, "ok": True},
        {"index": 1, "ok": False, "error": "invalid_source"},
    ]
    nodes = store.read(app="appx", session_ref="s1")["nodes"]
    assert [n["id"] for n in nodes] == ["f0"]
    assert nodes[0]["source"] == ["conversation:appx/sess-1#t0"]
