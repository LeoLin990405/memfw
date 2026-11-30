"""Projection registration and read-only health access for opt-in builds."""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import sqlite3
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from memfw_catalog_contract import authority_content_head_from_hashes

from .builder import CatalogError
from .placement import placement_enabled, placement_summary
from .store import _open_readonly, create_schema

_STATUSES = frozenset({"ok", "stale", "failed"})
_DEFAULT_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0
_LOCK_POLL_INTERVAL_SECONDS: Final[float] = 0.02
_AUTHORITY_META_KEYS = (
    "memory_meta_items_sha256",
    # Older catalogues have only the aggregate head and no per-projection
    # snapshot inputs; retain that conservative compatibility path.
    "authority_head",
)


class CatalogLockTimeoutError(CatalogError, TimeoutError):
    """Raised when `<db>.lock` cannot be acquired within the configured timeout."""


def _checked_lock_timeout(timeout_seconds: float) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds < 0.0
    ):
        raise ValueError("invalid_lock_timeout")
    return float(timeout_seconds)


@contextmanager
def _exclusive_catalog_lock(destination: Path, *, timeout_seconds: float) -> Iterator[None]:
    """Serialize writes to `destination` via the same `<db>.lock` used by `CatalogBuilder`."""
    if destination.is_symlink():
        raise CatalogError("catalog_database_symlink")
    lock_path = destination.with_name(destination.name + ".lock")
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise CatalogError("catalog_lock_invalid") from exc
        raise
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CatalogError("catalog_lock_invalid")
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise CatalogLockTimeoutError("catalog_lock_timeout") from exc
                time.sleep(min(_LOCK_POLL_INTERVAL_SECONDS, remaining))
        if destination.is_symlink():
            raise CatalogError("catalog_database_symlink")
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        else:
            os.close(descriptor)


def _checked_counts(counts: Mapping[str, object]) -> tuple[int, dict[str, int]]:
    admitted = counts.get("admitted", 0)
    skipped = counts.get("skipped", {})
    if (
        not isinstance(admitted, int)
        or isinstance(admitted, bool)
        or admitted < 0
        or not isinstance(skipped, Mapping)
    ):
        raise ValueError("projection_accounting_mismatch")
    checked: dict[str, int] = {}
    for reason, value in skipped.items():
        if (
            not isinstance(reason, str)
            or not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
        ):
            raise ValueError("projection_accounting_mismatch")
        checked[reason] = value
    return admitted, checked


def _validate_counts(
    connection: sqlite3.Connection,
    kind_set: tuple[str, ...],
    counts: Mapping[str, object],
) -> dict[str, object]:
    admitted, skipped = _checked_counts(counts)
    kinds = set(kind_set)
    denominator = sum(
        1 for (kind,) in connection.execute("SELECT kind FROM objects") if kind in kinds
    )
    if admitted + sum(skipped.values()) != denominator:
        raise ValueError("projection_accounting_mismatch")
    return {"admitted": admitted, "skipped": skipped}


def _authority_heads(connection: sqlite3.Connection) -> frozenset[str]:
    placeholders = ",".join("?" for _ in _AUTHORITY_META_KEYS)
    rows = connection.execute(
        f"SELECT key, value FROM meta WHERE key IN ({placeholders})",
        _AUTHORITY_META_KEYS,
    ).fetchall()
    values = {str(key): str(value) for key, value in rows}
    accepted: set[str] = set()
    # The catalogue-level inventory head is the rebuild identity (catalog-store-v1 §4).
    # Registration must accept it even when memory_meta_items_sha256 is present:
    # recomputing from mem: content_hash rows alone cannot reconstruct the builder's
    # L0 file snapshot (full refs, notes, sidecars, candidates, …).
    inventory = values.get("authority_head")
    if inventory:
        accepted.add(inventory)
    meta_items_sha256 = values.get("memory_meta_items_sha256")
    if meta_items_sha256:
        files = [
            (str(ref)[4:], str(content_hash))
            for ref, content_hash in connection.execute(
                "SELECT ref, content_hash FROM objects WHERE ref LIKE 'mem:%'"
            )
        ]
        accepted.add(authority_content_head_from_hashes(files, meta_items_sha256))
        accepted.add(authority_content_head_from_hashes(files, "unavailable"))
    return frozenset(accepted)

def _validate_authority(connection: sqlite3.Connection, authority_head: str) -> None:
    if authority_head not in _authority_heads(connection):
        raise ValueError("projection_authority_mismatch")


def validate_projection_counts(
    database: str | os.PathLike[str],
    *,
    kind_set: tuple[str, ...],
    counts: Mapping[str, object],
    authority_head: str | None = None,
) -> None:
    """Check accounting and snapshot identity before replacing a projection."""

    path = Path(database)
    if not path.exists():
        raise ValueError("projection_accounting_mismatch")
    uri = f"{path.absolute().as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        _validate_counts(connection, kind_set, counts)
        if authority_head is not None:
            _validate_authority(connection, authority_head)


def record_projection(
    database: str | os.PathLike[str],
    *,
    name: str,
    kind_set: tuple[str, ...],
    authority_head: str,
    embedder_fingerprint: str,
    counts: Mapping[str, object],
    status: str = "ok",
    built_at: datetime | None = None,
    lock_timeout_seconds: float = _DEFAULT_LOCK_TIMEOUT_SECONDS,
) -> int:
    """Record one successful build after checking its accounting invariant."""

    if status not in _STATUSES:
        raise ValueError("invalid_projection_status")
    timeout = _checked_lock_timeout(lock_timeout_seconds)
    destination = Path(database).absolute()
    with _exclusive_catalog_lock(destination, timeout_seconds=timeout):
        connection = sqlite3.connect(destination)
        try:
            with connection:
                create_schema(connection)
                checked = _validate_counts(connection, kind_set, counts)
                _validate_authority(connection, authority_head)
                generation_row = connection.execute(
                    "SELECT COALESCE(MAX(generation), 0) + 1 FROM projections"
                ).fetchone()
                generation = int(generation_row[0])
                stamp = (built_at or datetime.now(UTC)).isoformat().replace("+00:00", "Z")
                connection.execute(
                    """
                    INSERT INTO projections(
                        name, kind_set, generation, built_at, authority_head,
                        embedder_fingerprint, counts, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        kind_set=excluded.kind_set,
                        generation=excluded.generation,
                        built_at=excluded.built_at,
                        authority_head=excluded.authority_head,
                        embedder_fingerprint=excluded.embedder_fingerprint,
                        counts=excluded.counts,
                        status=excluded.status
                    """,
                    (
                        name,
                        json.dumps(kind_set),
                        generation,
                        stamp,
                        authority_head,
                        embedder_fingerprint,
                        json.dumps(checked, sort_keys=True),
                        status,
                    ),
                )
                return generation
        finally:
            connection.close()


def projection_health(database: str | os.PathLike[str]) -> list[dict[str, object]]:
    """Read registered health against the catalogue's current authority snapshot."""

    path = Path(database)
    if not path.exists():
        raise FileNotFoundError(path)
    uri = f"{path.absolute().as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        rows = connection.execute(
            """
            SELECT name, kind_set, generation, built_at, authority_head,
                   embedder_fingerprint, counts, status
            FROM projections ORDER BY name
            """
        ).fetchall()
        authority_heads = _authority_heads(connection)
        catalog_row = connection.execute(
            "SELECT value FROM meta WHERE key = 'authority_head'"
        ).fetchone()
    catalog_head = str(catalog_row[0]) if catalog_row is not None else None
    return [
        {
            "name": row[0],
            "kind_set": json.loads(row[1]),
            "generation": row[2],
            "built_at": row[3],
            "authority_head": row[4],
            "embedder_fingerprint": row[5],
            "counts": json.loads(row[6]),
            "status": row[7],
            "fresh": row[7] == "ok"
            and (row[4] in authority_heads or (row[0] == "shadow" and row[4] == catalog_head)),
        }
        for row in rows
    ]


def retrieval_health(
    database: str | os.PathLike[str], *, include_placement: bool = True
) -> list[dict[str, object]]:
    """The retrieval-health view, with placement only on direct shadow reports."""

    rows = projection_health(database)
    if not include_placement or not placement_enabled():
        return rows
    shadow = next((row for row in rows if row["name"] == "shadow"), None)
    if shadow is None:
        return rows
    connection = _open_readonly(database)
    try:
        summary = placement_summary(connection)
    finally:
        connection.close()
    shadow["placement"] = summary
    return rows


def configured_catalog_database() -> Path | None:
    """The explicit opt-in registration destination, or ``None``."""

    value = os.environ.get("MEMFW_CATALOG_DB")
    return Path(value) if value else None


__all__ = [
    "CatalogLockTimeoutError",
    "configured_catalog_database",
    "projection_health",
    "record_projection",
    "retrieval_health",
    "validate_projection_counts",
]
