"""Regression tests for committed WAL reads without projection writes."""

from __future__ import annotations

import os
import sqlite3
import struct
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

from memfw.core.local_data import vault_identity
from memfw.core.repository import Repository
from memfw.edges import SqliteProjectionStore, projection_path, rebuild
from memfw.graph_health.metrics import EXIT_OK
from memfw.graph_health.projections import open_projection_sqlite_readonly, run_graph_health
from memfw.related import RelatedIndex


def _fingerprint(root: Path) -> dict[Path, tuple[int, int, str]]:
    snapshot = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        if path.is_symlink():
            content = os.readlink(path)
        elif path.is_file():
            content = sha256(path.read_bytes()).hexdigest()
        else:
            content = ""
        snapshot[path] = (info.st_mode, info.st_mtime_ns, content)
    return snapshot


def _sidecar(database: Path, suffix: str) -> Path:
    return database.with_name(f"{database.name}-{suffix}")


@pytest.mark.parametrize(
    ("kind", "table", "sidecar_only"),
    [("related", "related_edges", False), ("typed", "edges", True)],
)
def test_report_reads_committed_projection_edges(
    tmp_path: Path, kind: str, table: str, sidecar_only: bool
) -> None:
    repo = Repository(tmp_path / "vault")
    home = tmp_path / "home"
    repo.init()
    repo.add("Alpha", "source", memory_id="m-a", privacy="shared", related=["m-b"])
    repo.add("Beta", "target", memory_id="m-b", privacy="shared")
    typed = projection_path(repo.root, home=home)
    store = SqliteProjectionStore(typed, forbid=repo.root, identity=vault_identity(repo))
    rebuild(repo, store=store)
    related_dir = tmp_path / "external"
    related_dir.mkdir()
    related = related_dir / "related.sqlite"
    RelatedIndex(related).rebuild_memory(repo)
    (repo.root / ".memfw.lock").unlink(missing_ok=True)
    database = related if kind == "related" else typed
    wal = _sidecar(database, "wal")
    shm = _sidecar(database, "shm")

    before_code, before_payload = run_graph_health(repo, related_db=related, home=home)
    assert before_code == EXIT_OK
    assert before_payload["graphs"][kind]["edges"] > 0

    def assert_report() -> None:
        roots = [repo.root, related_dir, home]
        fingerprints = [_fingerprint(root) for root in roots]
        code, payload = run_graph_health(repo, related_db=related, home=home)
        assert [_fingerprint(root) for root in roots] == fingerprints
        assert code == EXIT_OK
        assert payload["graphs"][kind]["edges"] == 0
        assert payload["projections"][kind] == {
            "status": "stale" if kind == "typed" else "ok",
            "projected_at": datetime.fromtimestamp(database.stat().st_mtime, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "reason": None,
        }

    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with writer:
            writer.execute(f"DELETE FROM {table}")
        assert wal.stat().st_size > 32
        with closing(sqlite3.connect(database)) as reader:
            assert reader.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        # Make the base image visibly older than the projection update and vault.
        os.utime(database, (1, 1))
        if not sidecar_only:
            assert_report()
            return
        base_image, wal_image = database.read_bytes(), wal.read_bytes()

    # Restore the pre-checkpoint main and WAL images without a shared-memory file.
    database.write_bytes(base_image)
    os.utime(database, (1, 1))
    wal.write_bytes(wal_image)
    assert not shm.exists()
    assert_report()
    assert not shm.exists()


def test_snapshot_excludes_uncommitted_wal_frames(tmp_path: Path) -> None:
    database = tmp_path / "projection.sqlite"
    wal = _sidecar(database, "wal")
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA page_size=512")
        writer.execute("CREATE TABLE row_values (value BLOB)")
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with writer:
            writer.execute("INSERT INTO row_values VALUES ('committed')")
        committed_size = wal.stat().st_size
        writer.execute("PRAGMA cache_size=5")
        writer.execute("PRAGMA cache_spill=ON")
        writer.execute("BEGIN")
        writer.executemany("INSERT INTO row_values VALUES (?)", [(b"x" * 400,)] * 100)
        # Cache spill produced frames before COMMIT.
        assert wal.stat().st_size > committed_size
        assert writer.execute("SELECT count(*) FROM row_values").fetchone() == (101,)
        with closing(sqlite3.connect(database)) as reader:
            assert reader.execute("SELECT value FROM row_values").fetchall() == [("committed",)]
        before = _fingerprint(tmp_path)
        snapshot = open_projection_sqlite_readonly(database)
        assert snapshot is not None
        with closing(snapshot):
            assert [tuple(row) for row in snapshot.execute("SELECT value FROM row_values")] == [
                ("committed",)
            ]
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                snapshot.execute("DELETE FROM row_values")
        assert _fingerprint(tmp_path) == before


def test_snapshot_rejects_symlinked_wal(tmp_path: Path) -> None:
    database = tmp_path / "projection.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE edges (id INT)")
        writer.execute("PRAGMA journal_mode=WAL")
    target = tmp_path / "wal-target"
    target.write_bytes(b"")
    _sidecar(database, "wal").symlink_to(target)
    before = _fingerprint(tmp_path)

    snapshot = open_projection_sqlite_readonly(database)
    if snapshot is not None:
        snapshot.close()
    assert snapshot is None
    assert _fingerprint(tmp_path) == before


def test_snapshot_refuses_checksummed_unsupported_wal_version(tmp_path: Path) -> None:
    database = tmp_path / "projection.sqlite"
    wal = _sidecar(database, "wal")
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE row_values (value TEXT)")
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("INSERT INTO row_values VALUES ('committed')")
        base_image = database.read_bytes()
        wal_image = bytearray(wal.read_bytes())

    # Keep a valid WAL header checksum with a version SQLite cannot read.
    # Recovery must reject it, even though the base image opens by itself.
    struct.pack_into(">I", wal_image, 4, 3007001)
    checksum_order = ">" if wal_image[3] & 1 else "<"
    first, second = 0, 0
    for left, right in struct.iter_unpack(f"{checksum_order}2I", wal_image[:24]):
        first = (first + left + second) & 0xFFFFFFFF
        second = (second + right + first) & 0xFFFFFFFF
    struct.pack_into(">2I", wal_image, 24, first, second)

    reference = tmp_path / "reference"
    reference.mkdir()
    native = reference / database.name
    native.write_bytes(base_image)
    _sidecar(native, "wal").write_bytes(wal_image)
    with closing(sqlite3.connect(native)) as reader, pytest.raises(sqlite3.OperationalError):
        reader.execute("SELECT value FROM row_values").fetchall()

    database.write_bytes(base_image)
    wal.write_bytes(wal_image)
    before = _fingerprint(tmp_path)
    snapshot = open_projection_sqlite_readonly(database)
    if snapshot is not None:
        snapshot.close()
    assert snapshot is None
    assert _fingerprint(tmp_path) == before


def test_snapshot_refuses_uncheckpointed_rollback_journal(tmp_path: Path) -> None:
    database = tmp_path / "projection.sqlite"
    journal = _sidecar(database, "journal")
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA page_size=512")
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("CREATE TABLE row_values (value BLOB)")
        writer.execute("PRAGMA cache_size=5")
        writer.execute("PRAGMA cache_spill=ON")
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany("INSERT INTO row_values VALUES (?)", [(b"x" * 400,)] * 100)
        # The pager has moved uncommitted content into the main file.
        assert journal.read_bytes()[:8] == bytes.fromhex("d9d505f920a163d7")
        before = _fingerprint(tmp_path)
        snapshot = open_projection_sqlite_readonly(database)
        if snapshot is not None:
            snapshot.close()
        assert snapshot is None
        assert _fingerprint(tmp_path) == before


def test_snapshot_retries_database_replaced_between_stat_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "projection.sqlite"
    replacement = tmp_path / "replacement.sqlite"
    for path, value in [(database, "old"), (replacement, "new")]:
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("CREATE TABLE row_values (value TEXT)")
            writer.execute("INSERT INTO row_values VALUES (?)", (value,))
    original_open = os.open

    def replace_before_open(path: str, flags: int, *args: int) -> int:
        if Path(path) == database and replacement.exists():
            replacement.replace(database)
        return original_open(path, flags, *args)

    monkeypatch.setattr(os, "open", replace_before_open)
    snapshot = open_projection_sqlite_readonly(database)
    assert snapshot is not None
    with closing(snapshot):
        assert snapshot.execute("SELECT value FROM row_values").fetchone()[0] == "new"
