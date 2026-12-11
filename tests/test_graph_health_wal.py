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


def test_snapshot_retries_after_first_read_sees_old_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry only after the first open has observed the old inode.

    Replacing the path before ``os.open`` still returns ``new`` when the inode
    comparison is deleted, because the descriptor is already the new file.
    """
    database = tmp_path / "projection.sqlite"
    replacement = tmp_path / "replacement.sqlite"
    for path, value in [(database, "old"), (replacement, "new")]:
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("CREATE TABLE row_values (value TEXT)")
            writer.execute("INSERT INTO row_values VALUES (?)", (value,))
    original_open = os.open
    original_inode = database.stat().st_ino
    seen: list[int] = []

    def open_old_then_replace(path: str, flags: int, *args: int) -> int:
        descriptor = original_open(path, flags, *args)
        if Path(path) == database:
            seen.append(os.fstat(descriptor).st_ino)
            if len(seen) == 1:
                replacement.replace(database)
        return descriptor

    monkeypatch.setattr(os, "open", open_old_then_replace)
    snapshot = open_projection_sqlite_readonly(database)
    assert seen[0] == original_inode
    assert len(seen) >= 2
    assert seen[1] != original_inode
    assert snapshot is not None
    with closing(snapshot):
        assert snapshot.execute("SELECT value FROM row_values").fetchone()[0] == "new"


def test_snapshot_unavailable_after_more_than_five_replacements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More than five inode changes while reading makes the snapshot unavailable."""
    sources = []
    for index in range(6):
        path = tmp_path / f"generation-{index}.sqlite"
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("CREATE TABLE row_values (value TEXT)")
            writer.execute("INSERT INTO row_values VALUES (?)", (str(index),))
        sources.append(path)
    database = tmp_path / "projection.sqlite"
    database.write_bytes(sources[0].read_bytes())
    original_open = os.open
    opened = {"count": 0}

    def replace_after_each_open(path: str, flags: int, *args: int) -> int:
        descriptor = original_open(path, flags, *args)
        if Path(path) == database:
            opened["count"] += 1
            swap = tmp_path / f"swap-{opened['count']}.sqlite"
            swap.write_bytes(sources[opened["count"]].read_bytes())
            swap.replace(database)
        return descriptor

    monkeypatch.setattr(os, "open", replace_after_each_open)
    assert open_projection_sqlite_readonly(database) is None
    assert opened["count"] == 5


class _FrozenStat:
    """Stat view with one field replaced. Other snapshot keys stay put."""

    def __init__(self, info: os.stat_result, inode: int) -> None:
        self.st_mode = info.st_mode
        self.st_ino = inode
        self.st_dev = info.st_dev
        self.st_size = info.st_size
        self.st_mtime_ns = info.st_mtime_ns
        self.st_ctime_ns = info.st_ctime_ns


def test_snapshot_retries_when_only_inode_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry when size and timestamps match and only the inode changes.

    A real rename also changes ctime, so the older retry test still passes
    after ``st_ino`` is removed from ``_file_version``. This view freezes
    ``st_dev``, ``st_size``, ``st_mtime_ns`` and ``st_ctime_ns``.
    """
    database = tmp_path / "projection.sqlite"
    replacement = tmp_path / "replacement.sqlite"
    for path, value in [(database, "old"), (replacement, "new")]:
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("CREATE TABLE row_values (value TEXT)")
            writer.execute("INSERT INTO row_values VALUES (?)", (value,))
    assert database.stat().st_size == replacement.stat().st_size
    original = database.stat()
    new_bytes = replacement.read_bytes()
    inode_before = 11
    inode_after = 22
    main_lstats = {"count": 0}
    database_fds: set[int] = set()
    real_open = os.open
    real_path_lstat = Path.lstat
    real_fstat = os.fstat

    def open_and_note(path: str, flags: int, *args: int) -> int:
        descriptor = real_open(path, flags, *args)
        if Path(path) == database:
            database_fds.add(descriptor)
        return descriptor

    def lstat_same_metadata(self: Path):
        # 3.11 Path.lstat() goes through os.stat; 3.14 calls os.lstat. Patch the method.
        if self != database:
            return real_path_lstat(self)
        main_lstats["count"] += 1
        if main_lstats["count"] == 1:
            return _FrozenStat(original, inode_before)
        if main_lstats["count"] == 2:
            # The first read has already returned. Later attempts see new bytes.
            database.write_bytes(new_bytes)
        return _FrozenStat(original, inode_after)

    def fstat_matches_attempt(descriptor: int):
        info = real_fstat(descriptor)
        if descriptor not in database_fds:
            return info
        inode = inode_before if main_lstats["count"] <= 1 else inode_after
        return _FrozenStat(original, inode)

    monkeypatch.setattr(os, "open", open_and_note)
    monkeypatch.setattr(Path, "lstat", lstat_same_metadata)
    monkeypatch.setattr(os, "fstat", fstat_matches_attempt)
    snapshot = open_projection_sqlite_readonly(database)
    assert main_lstats["count"] >= 3
    assert snapshot is not None
    with closing(snapshot):
        assert snapshot.execute("SELECT value FROM row_values").fetchone()[0] == "new"


def _committed_donor_wal(database: Path, donor: Path, table: str, page_size: int | None) -> bytes:
    """Return a WAL that commits ``DELETE FROM table`` on a copy of ``database``."""
    donor.write_bytes(database.read_bytes())
    with closing(sqlite3.connect(donor, isolation_level=None)) as connection:
        if page_size is not None:
            connection.execute(f"PRAGMA page_size={page_size}")
            connection.execute("VACUUM")
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute(f"DELETE FROM {table}")
        wal = _sidecar(donor, "wal").read_bytes()
    assert int.from_bytes(wal[8:12], "big") == (page_size or 4096)
    frame = 24 + int.from_bytes(wal[8:12], "big")
    commit_sizes = [
        int.from_bytes(wal[offset + 4 : offset + 8], "big")
        for offset in range(32, len(wal) - frame + 1, frame)
    ]
    assert any(commit_sizes)
    return wal


@pytest.mark.parametrize("page_size", [None, 512], ids=["same_page", "other_page"])
@pytest.mark.parametrize(
    ("kind", "other", "table", "reason"),
    [
        ("related", "typed", "related_edges", "related_projection_unreadable"),
        ("typed", "related", "edges", "typed_projection_unreadable"),
    ],
)
def test_stray_committed_wal_beside_rollback_projection_is_unavailable(
    tmp_path: Path, kind: str, other: str, table: str, reason: str, page_size: int | None
) -> None:
    """Either projection with a committed stray WAL is unavailable; the other stays usable."""
    repo = Repository(tmp_path / "vault")
    home = tmp_path / "home"
    repo.init()
    repo.add("Alpha", "source", memory_id="m-a", privacy="shared", related=["m-b"])
    repo.add("Beta", "target", memory_id="m-b", privacy="shared", related=["m-a"])
    typed = projection_path(repo.root, home=home)
    store = SqliteProjectionStore(typed, forbid=repo.root, identity=vault_identity(repo))
    rebuild(repo, store=store)
    related_dir = tmp_path / "external"
    related_dir.mkdir()
    related = related_dir / "related.sqlite"
    RelatedIndex(related).rebuild_memory(repo)
    (repo.root / ".memfw.lock").unlink(missing_ok=True)
    database = related if kind == "related" else typed

    base_code, base_payload = run_graph_health(repo, related_db=related, home=home)
    assert base_code == EXIT_OK
    assert base_payload["projections"][kind]["status"] == "ok"
    assert base_payload["projections"][other]["status"] == "ok"
    assert base_payload["graphs"][kind]["edges"] > 0
    header = database.read_bytes()[:100]
    assert header[18:20] == b"\x01\x01"
    assert int.from_bytes(header[16:18], "big") == 4096

    donor_dir = tmp_path / "donor"
    donor_dir.mkdir()
    wal = _committed_donor_wal(database, donor_dir / "donor.sqlite", table, page_size)
    _sidecar(database, "wal").write_bytes(wal)

    roots = [repo.root, related_dir, home]
    fingerprints = [_fingerprint(root) for root in roots]
    code, payload = run_graph_health(repo, related_db=related, home=home)
    assert [_fingerprint(root) for root in roots] == fingerprints
    assert code == EXIT_OK
    assert payload["projections"][kind] == {
        "status": "unavailable",
        "projected_at": None,
        "reason": reason,
    }
    assert payload["projections"][other] == base_payload["projections"][other]
    assert payload["graphs"][kind] is None
    assert payload["graphs"]["merged"] == payload["graphs"][other]
    for suffix in ("shm", "journal"):
        assert not _sidecar(database, suffix).exists()
