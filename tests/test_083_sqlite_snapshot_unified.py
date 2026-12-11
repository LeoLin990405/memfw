"""Canon TDD tests for unify-sqlite-snapshot (M-8(a) and M-8(c))."""

from __future__ import annotations

import os
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.core.sqlite_snapshot import open_sqlite_snapshot
from memfw.working.store import (
    SqliteWorkingGraphStore,
    WorkingTimeoutError,
    working_store_path,
)

_WRITER = """\
import sqlite3
import sys

mode = sys.argv[2]
spill = sys.argv[3] == "spill"
connection = sqlite3.connect(sys.argv[1])
got = connection.execute(f"PRAGMA journal_mode={mode}").fetchone()
if got is None or got[0] != mode.lower():
    sys.stderr.write(f"journal_mode={got!r}\\n")
    sys.exit(2)
if spill:
    connection.execute("PRAGMA cache_size=2")
connection.execute("BEGIN IMMEDIATE")
connection.execute("UPDATE row_values SET value='dirty'")
if spill:
    connection.execute("CREATE TABLE spill(blob BLOB)")
    connection.executemany("INSERT INTO spill VALUES (?)", [(b"x" * 1500,)] * 20)
sys.stdout.write("READY\\n")
sys.stdout.flush()
sys.stdin.readline()
connection.rollback()
sys.stdout.write("ROLLED\\n")
sys.stdout.flush()
"""


def _committed_db(path: Path, *, page_size: int = 4096) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA page_size={page_size}")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE row_values(value TEXT)")
        connection.execute("INSERT INTO row_values VALUES ('committed')")
        connection.commit()


def _start_writer(database: Path, mode: str, spill: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _WRITER, str(database), mode, spill],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _expect_line(proc: subprocess.Popen[str], expected: str) -> None:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if line != expected:
        err = proc.stderr.read() if proc.stderr is not None else ""
        raise AssertionError(f"expected {expected!r}, got {line!r}, stderr={err!r}")


def _release_writer(proc: subprocess.Popen[str]) -> None:
    assert proc.stdin is not None
    proc.stdin.write("\n")
    proc.stdin.flush()


def _stop_writer(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


def _committed_delete_wal(directory: Path, page_size: int, *, copy_from: Path | None) -> bytes:
    donor = directory / "donor.sqlite"
    if copy_from is None:
        _committed_db(donor, page_size=page_size)
    else:
        donor.write_bytes(copy_from.read_bytes())
    with closing(sqlite3.connect(donor)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("DELETE FROM row_values")
        connection.commit()
        assert connection.execute("SELECT count(*) FROM row_values").fetchone() == (0,)
        return donor.with_name(donor.name + "-wal").read_bytes()


def _wal_checksum(data: bytes, s0: int, s1: int) -> tuple[int, int]:
    words = struct.unpack(f">{len(data) // 4}I", data)
    for index in range(0, len(words), 2):
        s0 = (s0 + words[index] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[index + 1] + s0) & 0xFFFFFFFF
    return s0, s1


def _uncommitted_wal(page_size: int, frames: int) -> bytes:
    salt1, salt2 = 0x01020304, 0x05060708
    head = struct.pack(">6I", 0x377F0683, 3007000, page_size, 0, salt1, salt2)
    s0, s1 = _wal_checksum(head, 0, 0)
    out = bytearray(head + struct.pack(">2I", s0, s1))
    for page_number in range(1, frames + 1):
        prefix = struct.pack(">2I", page_number, 0)
        page = bytes([page_number]) * page_size
        s0, s1 = _wal_checksum(prefix, s0, s1)
        s0, s1 = _wal_checksum(page, s0, s1)
        out += prefix + struct.pack(">4I", salt1, salt2, s0, s1) + page
    return bytes(out)


@pytest.mark.parametrize(
    ("mode", "spill"),
    [
        ("MEMORY", "spill"),
        ("OFF", "hold"),
    ],
)
def test_non_anchored_rejects_active_sqlite_writer_lock(
    tmp_path: Path, mode: str, spill: str
) -> None:
    """M-8(a) S3: core non-anchored snapshot must reject MEMORY/OFF active writer locks."""
    database = tmp_path / "db.sqlite"
    _committed_db(database)
    proc = _start_writer(database, mode, spill)
    try:
        _expect_line(proc, "READY\n")
        with pytest.raises(sqlite3.OperationalError):
            open_sqlite_snapshot(database)
        _release_writer(proc)
        _expect_line(proc, "ROLLED\n")
        proc.wait(timeout=5)
    finally:
        _stop_writer(proc)
    assert proc.returncode == 0
    conn, _ = open_sqlite_snapshot(database)
    with closing(conn):
        assert conn.execute("SELECT value FROM row_values").fetchone()[0] == "committed"


def test_non_anchored_rejects_stray_committed_wal_on_rollback_header(tmp_path: Path) -> None:
    """M-8(a) S4a: stray committed WAL on rollback-mode db must be rejected."""
    database = tmp_path / "db.sqlite"
    _committed_db(database, page_size=4096)
    donor_dir = tmp_path / "donor"
    donor_dir.mkdir()
    wal = _committed_delete_wal(donor_dir, 4096, copy_from=database)
    database.with_name(database.name + "-wal").write_bytes(wal)
    with pytest.raises(sqlite3.OperationalError, match="committed WAL frames"):
        open_sqlite_snapshot(database)


def test_non_anchored_rejects_stray_committed_wal_page_size_mismatch(tmp_path: Path) -> None:
    """M-8(a) S4c: stray committed WAL with mismatched page size must be rejected."""
    database = tmp_path / "db.sqlite"
    _committed_db(database, page_size=4096)
    donor_dir = tmp_path / "donor"
    donor_dir.mkdir()
    wal = _committed_delete_wal(donor_dir, 512, copy_from=None)
    database.with_name(database.name + "-wal").write_bytes(wal)
    with pytest.raises(sqlite3.OperationalError, match="page size"):
        open_sqlite_snapshot(database)


def test_non_anchored_rejects_stray_uncommitted_wal_page_size_mismatch(tmp_path: Path) -> None:
    """M-8(a) S4d: stray uncommitted WAL with mismatched page size must be rejected."""
    database = tmp_path / "db.sqlite"
    _committed_db(database, page_size=4096)
    database.with_name(database.name + "-wal").write_bytes(_uncommitted_wal(512, frames=2))
    with pytest.raises(sqlite3.OperationalError, match="page size"):
        open_sqlite_snapshot(database)


def test_non_anchored_rejects_empty_main_with_committed_wal(tmp_path: Path) -> None:
    """M-8(a): empty main database beside committed WAL frames must be rejected."""
    database = tmp_path / "empty.sqlite"
    database.write_bytes(b"")
    donor_dir = tmp_path / "donor"
    donor_dir.mkdir()
    wal = _committed_delete_wal(donor_dir, 4096, copy_from=None)
    database.with_name(database.name + "-wal").write_bytes(wal)
    with pytest.raises(sqlite3.OperationalError, match="committed WAL frames"):
        open_sqlite_snapshot(database)


def test_non_anchored_reads_0644_world_readable_db(tmp_path: Path) -> None:
    """S10: non-anchored snapshot does not enforce owner-only privacy."""
    database = tmp_path / "public.sqlite"
    _committed_db(database)
    os.chmod(database, 0o644)
    conn, _ = open_sqlite_snapshot(database)
    with closing(conn):
        assert conn.execute("SELECT value FROM row_values").fetchone()[0] == "committed"


def _create_wal_working_store(tmp_path: Path) -> SqliteWorkingGraphStore:
    vault = tmp_path / "vault"
    home = tmp_path / "home"
    vault.mkdir()
    home.mkdir()
    Repository(vault).init()
    store_path = working_store_path(vault, home=home)
    store = SqliteWorkingGraphStore(store_path, vault_root=vault, home=home)
    store.update(
        app="appx",
        session_ref="s-1",
        ops=[{"op": "add", "id": "n1", "type": "finding", "text": "synthetic wal node"}],
    )
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.commit()
    return store


def test_wg_anchored_snapshot_forwards_remaining_deadline_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-8(c): WorkingStore._read_connection forwards remaining caller budget as timeout."""
    store = _create_wal_working_store(tmp_path)
    recorded_timeouts: list[float | None] = []
    real_run = subprocess.run

    def spy_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        timeout_arg = kwargs.get("timeout")
        val = float(timeout_arg) if isinstance(timeout_arg, (int, float)) else None
        recorded_timeouts.append(val)
        return real_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("memfw.core.sqlite_snapshot.subprocess.run", spy_run)
    result = store.read(app="appx", session_ref="s-1", deadline=time.monotonic() + 0.35)
    assert len(result["nodes"]) == 1
    assert len(recorded_timeouts) == 1
    forwarded = recorded_timeouts[0]
    assert forwarded is not None
    assert 0.0 < forwarded <= 0.35


def test_anchored_snapshot_nonpositive_timeout_does_not_spawn_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-8(c): timeout <= 0 skips child process spawn and raises SqliteSnapshotTimeoutError."""
    from memfw.core import sqlite_snapshot

    store = _create_wal_working_store(tmp_path)
    spawned = False

    def fail_spawn(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal spawned
        spawned = True
        raise AssertionError("subprocess.run must not be called when budget is exhausted")

    monkeypatch.setattr("memfw.core.sqlite_snapshot.subprocess.run", fail_spawn)
    fd = os.open(store.path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        st = os.stat(store.path, follow_symlinks=False)
        timeout_exc = getattr(
            sqlite_snapshot, "SqliteSnapshotTimeoutError", sqlite3.OperationalError
        )
        with pytest.raises(timeout_exc):
            open_sqlite_snapshot(
                Path(store.path.name),
                dir_fd=fd,
                expected_id=(st.st_dev, st.st_ino),
                timeout=0.0,
            )
        assert spawned is False
    finally:
        os.close(fd)


def test_wg_expired_deadline_does_not_spawn_snapshot_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-8(c): already-expired deadline fails immediately with WorkingTimeoutError."""
    store = _create_wal_working_store(tmp_path)
    spawned = False

    def fail_spawn(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal spawned
        spawned = True
        raise AssertionError("subprocess.run must not be called when deadline <= 0")

    monkeypatch.setattr("memfw.core.sqlite_snapshot.subprocess.run", fail_spawn)
    with pytest.raises(WorkingTimeoutError):
        store.read(app="appx", session_ref="s-1", deadline=time.monotonic() - 1.0)
    assert spawned is False


def test_wg_anchored_snapshot_timeout_maps_to_working_timeout_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-8(c): slow snapshot subprocess exceeding remaining budget raises WorkingTimeoutError."""
    store = _create_wal_working_store(tmp_path)
    real_run = subprocess.run

    def slow_child_run(
        cmd: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        slow_cmd = [sys.executable, "-c", "import time; time.sleep(3.0)"]
        return real_run(slow_cmd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("memfw.core.sqlite_snapshot.subprocess.run", slow_child_run)
    t0 = time.monotonic()
    with pytest.raises(WorkingTimeoutError):
        store.read(app="appx", session_ref="s-1", deadline=t0 + 0.15)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
