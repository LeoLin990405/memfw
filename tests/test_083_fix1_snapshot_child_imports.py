"""0.8.3-a fix round 1, M-e (sqlitesnap audit M-1): the anchored child does not load ``typing``.

``open_sqlite_snapshot`` with a directory fd and file identity reads the WAL
image in a ``python -I -B -S <sqlite_snapshot.py>`` child. ``from typing import
Any`` (used only in annotations) made that child import ``typing`` on every
snapshot. The test captures the exact command line the product builds, runs it
again with ``-X importtime`` and checks the imported module list.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from memfw.core import sqlite_snapshot


def _wal_database(directory: Path) -> tuple[Path, sqlite3.Connection]:
    """A WAL database with committed frames still in ``-wal``; keep the writer open.

    Closing the last connection would checkpoint and remove ``-wal``.
    """

    directory.mkdir(mode=0o700)
    database = directory / "db"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v INTEGER)")
    connection.executemany("INSERT INTO t VALUES (?, 0)", [(i,) for i in range(50)])
    connection.commit()
    connection.execute("UPDATE t SET v = 2")
    connection.commit()
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{database}{suffix}")
        if path.exists():
            path.chmod(0o600)
    assert Path(f"{database}-wal").stat().st_size > 0, "fixture: committed frames stay in -wal"
    return database, connection


def _imported_modules(importtime_stderr: str) -> set[str]:
    return {
        line.split("|")[-1].strip()
        for line in importtime_stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }


@pytest.mark.skipif(os.name != "posix", reason="anchored snapshots need POSIX dir fds")
def test_anchored_snapshot_child_does_not_import_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, writer = _wal_database(tmp_path / "snap")
    info = database.stat()
    captured: list[list[str]] = []
    real_run = subprocess.run

    def spy(argv: Any, *args: Any, **kwargs: Any) -> Any:
        captured.append([str(part) for part in argv])
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(sqlite_snapshot.subprocess, "run", spy)
    fd = os.open(database.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        connection, _ = sqlite_snapshot.open_sqlite_snapshot(
            Path("db"), dir_fd=fd, expected_id=(info.st_dev, info.st_ino)
        )
        try:
            row = connection.execute("SELECT count(*), sum(v) FROM t").fetchone()
            assert tuple(row) == (50, 100)
        finally:
            connection.close()
        (argv,) = captured
        assert argv[1:4] == ["-I", "-B", "-S"], argv
        assert Path(argv[4]).name == "sqlite_snapshot.py"

        timed = real_run(
            [argv[0], "-X", "importtime", *argv[1:]],
            pass_fds=(fd,),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=60,
        )
    finally:
        os.close(fd)
        writer.close()

    modules = _imported_modules(timed.stderr.decode("utf-8", errors="replace"))
    assert "sqlite3" in modules, "precondition: the child's own imports are listed"
    assert "typing" not in modules
    assert not {name for name in modules if name.startswith("memfw")}
