"""Sidecar-free SQLite reads for observational status collectors."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from stat import S_ISREG


class StatusDatabaseUnavailable(Exception):
    """An unlocked immutable reader cannot safely report this source."""


FileSignature = tuple[int, int, int, int, int]


def status_file_signature(path: Path, *, regular_only: bool = False) -> FileSignature | None:
    """Identify source changes without reading file contents or touching mtimes."""
    try:
        metadata = path.lstat() if regular_only else path.stat()
    except FileNotFoundError:
        return None
    if regular_only and not S_ISREG(metadata.st_mode):
        raise StatusDatabaseUnavailable("SQLite input is not a regular file")
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
        metadata.st_size,
    )


@contextmanager
def open_status_database(path: Path) -> Iterator[sqlite3.Connection]:
    """Read a stable, checkpointed database without creating SQLite sidecars."""
    path = path.absolute()
    companions = tuple(path.with_name(path.name + suffix) for suffix in ("-wal", "-journal"))
    source = (path, *companions)

    def signatures() -> tuple[FileSignature | None, ...]:
        return tuple(status_file_signature(entry, regular_only=True) for entry in source)

    before = signatures()
    if before[0] is None:
        raise FileNotFoundError(path)
    if any(signature is not None and signature[-1] > 0 for signature in before[1:]):
        # Immutable mode can ignore committed WAL frames. A regular read-only
        # connection can create or update sidecars when a journal is present.
        raise StatusDatabaseUnavailable("SQLite source has uncheckpointed journal state")
    uri = f"{path.as_uri()}?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA temp_store=MEMORY")
            yield connection
    finally:
        if signatures() != before:
            raise StatusDatabaseUnavailable("SQLite source changed during status read")
