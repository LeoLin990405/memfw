"""Regressions for graph-health r5: writer locks, stray WAL, fixed CLI errors."""

from __future__ import annotations

import os
import sqlite3
import stat
import struct
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.graph_health import _sqlite_snapshot
from memfw.graph_health.projections import (
    load_related_projection,
    open_projection_sqlite_readonly,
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
    # Small cache forces dirty pages into the main file before commit.
    # OFF has no journal, so SQLite cannot roll those pages back.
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

_READER = """\
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1])
connection.execute("BEGIN")
connection.execute("SELECT value FROM row_values").fetchone()
sys.stdout.write("READY\\n")
sys.stdout.flush()
sys.stdin.readline()
"""


def _committed_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE row_values(value TEXT)")
        connection.execute("INSERT INTO row_values VALUES ('committed')")
        connection.commit()


def _fingerprint(root: Path) -> tuple[tuple[str, int, int], ...]:
    rows: list[tuple[str, int, int]] = []
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        size = info.st_size if stat.S_ISREG(info.st_mode) else 0
        rows.append((str(path.relative_to(root)), info.st_mode, size))
    return tuple(rows)


def _start(script: str, database: Path, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", script, str(database), *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _expect_line(proc: subprocess.Popen[str], expected: str) -> None:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if line != expected:
        err = ""
        if proc.stderr is not None:
            err = proc.stderr.read()
        raise AssertionError(f"expected {expected!r}, got {line!r}, stderr={err!r}")


def _release(proc: subprocess.Popen[str]) -> None:
    assert proc.stdin is not None
    proc.stdin.write("\n")
    proc.stdin.flush()


def _stop(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.parametrize(
    ("mode", "spill"),
    [
        ("MEMORY", "spill"),
        ("OFF", "hold"),
        ("DELETE", "spill"),
        ("PERSIST", "spill"),
        ("TRUNCATE", "spill"),
    ],
)
def test_active_writer_makes_snapshot_unavailable(tmp_path: Path, mode: str, spill: str) -> None:
    """A live writer is unavailable; rollback restores the committed row.

    MEMORY spills dirty pages and still rolls back through its in-memory journal.
    OFF cannot roll back pages already written to the main file, so that case
    only holds the RESERVED lock. DELETE, PERSIST and TRUNCATE keep a journal.
    The reader must not create a sidecar while the writer is held.
    """
    database = tmp_path / "projection.sqlite"
    _committed_db(database)
    proc = _start(_WRITER, database, mode, spill)
    try:
        _expect_line(proc, "READY\n")
        before = _fingerprint(tmp_path)
        assert open_projection_sqlite_readonly(database) is None
        assert _fingerprint(tmp_path) == before
        _release(proc)
        _expect_line(proc, "ROLLED\n")
        proc.wait(timeout=5)
    finally:
        _stop(proc)
    assert proc.returncode == 0
    snapshot = open_projection_sqlite_readonly(database)
    assert snapshot is not None
    with closing(snapshot):
        row = snapshot.execute("SELECT value FROM row_values").fetchone()
    assert row is not None
    assert row[0] == "committed"


def test_shared_reader_does_not_hide_the_committed_snapshot(tmp_path: Path) -> None:
    database = tmp_path / "projection.sqlite"
    _committed_db(database)
    proc = _start(_READER, database)
    try:
        _expect_line(proc, "READY\n")
        snapshot = open_projection_sqlite_readonly(database)
        assert snapshot is not None
        with closing(snapshot):
            row = snapshot.execute("SELECT value FROM row_values").fetchone()
        assert row is not None
        assert row[0] == "committed"
        _release(proc)
        proc.wait(timeout=5)
    finally:
        _stop(proc)
    assert proc.returncode == 0


def _delete_wal(directory: Path, page_size: int, *, copy_from: Path | None) -> bytes:
    donor = directory / "donor.sqlite"
    if copy_from is None:
        with closing(sqlite3.connect(donor)) as connection:
            connection.execute(f"PRAGMA page_size={page_size}")
            connection.execute("CREATE TABLE row_values(value TEXT)")
            connection.execute("INSERT INTO row_values VALUES ('donor')")
            connection.commit()
    else:
        donor.write_bytes(copy_from.read_bytes())
    with closing(sqlite3.connect(donor)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("DELETE FROM row_values")
        connection.commit()
        assert connection.execute("SELECT count(*) FROM row_values").fetchone() == (0,)
        wal = donor.with_name(donor.name + "-wal").read_bytes()
    assert len(wal) > 32
    return wal


@pytest.mark.parametrize("write_version", [1, 2])
@pytest.mark.parametrize("same_page", [True, False])
def test_stray_wal_checks_page_size_then_refuses_non_wal_header(
    tmp_path: Path, write_version: int, same_page: bool
) -> None:
    """Valid WAL header: page-size mismatch is unavailable for either header.

    The same page size on a WAL-mode header still applies committed frames.
    The same page size on a rollback header is unavailable, not a silent ignore.
    """
    database = tmp_path / "projection.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA page_size=4096")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE row_values(value TEXT)")
        connection.execute("INSERT INTO row_values VALUES ('kept')")
        connection.commit()
    donor_dir = tmp_path / "donor"
    donor_dir.mkdir()
    if same_page:
        wal = _delete_wal(donor_dir, 4096, copy_from=database)
    else:
        wal = _delete_wal(donor_dir, 512, copy_from=None)
    if write_version == 2:
        image = bytearray(database.read_bytes())
        image[18] = 2
        image[19] = 2
        database.write_bytes(image)
    database.with_name(database.name + "-wal").write_bytes(wal)
    before = _fingerprint(tmp_path)
    opened = open_projection_sqlite_readonly(database)
    assert _fingerprint(tmp_path) == before
    if same_page and write_version == 2:
        assert opened is not None
        with closing(opened):
            count = opened.execute("SELECT count(*) FROM row_values").fetchone()
        assert count is not None
        assert count[0] == 0
        return
    assert opened is None


def _graph_health_cli(cwd: Path, vault: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "200",
            "PYTHONWARNINGS": "ignore::SyntaxWarning",
            "_TYPER_FORCE_DISABLE_TERMINAL": "1",
        }
    )
    env.pop("FORCE_COLOR", None)
    env.pop("MEMFW_TENANT", None)
    env.pop("MEMFW_MCP_CLEARANCE", None)
    for key in list(env):
        if "proxy" in key.lower():
            env.pop(key, None)
    proc = subprocess.run(
        [
            str(Path(sys.executable).parent / "memfw"),
            "graph",
            "health",
            "--json",
            "--root",
            str(vault),
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return proc


@pytest.mark.parametrize(
    "addition",
    [
        "budget_mode: [body]\n",
        "budget_scope: {a: 1}\n",
        "knowledge_protection_boost: " + ("9" * 400) + "\n",
    ],
)
def test_malformed_vault_yaml_is_fixed_cli_error(tmp_path: Path, addition: str) -> None:
    vault = tmp_path / "vault"
    home = tmp_path / "home"
    Repository(vault).init()
    config = vault / "vault.yaml"
    config.write_text(config.read_text() + addition)
    proc = _graph_health_cli(tmp_path, vault, home)
    assert proc.returncode == 2
    assert proc.stderr == "error: graph_health_failed\n"
    assert proc.stdout == ""
    assert "Traceback" not in proc.stderr


def _wal_checksum(data: bytes, s0: int, s1: int) -> tuple[int, int]:
    words = struct.unpack(f">{len(data) // 4}I", data)
    for index in range(0, len(words), 2):
        s0 = (s0 + words[index] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[index + 1] + s0) & 0xFFFFFFFF
    return s0, s1


def _uncommitted_wal(page_size: int, frames: int) -> bytes:
    """A big-endian WAL with a valid header and only checksum-valid non-commit frames."""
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


def test_rollback_header_with_uncommitted_wal_of_other_page_size_is_unavailable(
    tmp_path: Path,
) -> None:
    """Only the WAL page-size pre-check rejects this input.

    The main header is in rollback mode and the WAL has a valid header but no
    commit frame, so the committed-frame check does not apply and the WAL would
    not be applied either. A page size that differs from the main database
    still makes the snapshot unavailable.
    """
    database = tmp_path / "projection.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA page_size=4096")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE related_items(id TEXT, hash TEXT, source TEXT)")
        connection.commit()
    image = database.read_bytes()
    assert image[18:20] == b"\x01\x01"
    assert int.from_bytes(image[16:18], "big") == 4096
    wal = _uncommitted_wal(512, frames=2)
    header = _sqlite_snapshot._valid_wal_header(wal)
    assert header is not None
    assert header[0] == 512
    assert not _sqlite_snapshot._wal_has_committed_frame(wal, header)
    database.with_name(database.name + "-wal").write_bytes(wal)

    before = _fingerprint(tmp_path)
    assert open_projection_sqlite_readonly(database) is None
    status, edges = load_related_projection(database, [])
    assert _fingerprint(tmp_path) == before
    assert (status.status, status.projected_at, status.reason) == (
        "unavailable",
        None,
        "related_projection_unreadable",
    )
    assert edges is None


def test_deeply_nested_memory_frontmatter_is_fixed_cli_error(tmp_path: Path) -> None:
    """A RecursionError while loading memories maps to the fixed graph error."""
    vault = tmp_path / "vault"
    home = tmp_path / "home"
    repository = Repository(vault)
    repository.init()
    repository.add("Alpha", "body", memory_id="m-a", privacy="shared")
    (memory,) = vault.rglob("m-a*.md")
    text = memory.read_text()
    assert text.startswith("---\n")
    memory.write_text("---\nnested: " + "[" * 5000 + "]" * 5000 + "\n" + text[4:])
    with pytest.raises(RecursionError):
        repository.list()

    proc = _graph_health_cli(tmp_path, vault, home)
    assert proc.returncode == 2
    assert proc.stderr == "error: graph_health_failed\n"
    assert proc.stdout == ""
