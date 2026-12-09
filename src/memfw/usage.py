"""Usage projection: the ``memory_used`` signals, in a disposable SQLite file (C5).

``SqliteUsageSink`` is the persistent ``memfw.ports.UsageSink``. It writes one
row per (signal, memory id) to a file **outside the vault**, in memfw's local
data directory and keyed by the vault (``projection_path``):
``~/.local/share/memfw/usage/<key>.sqlite3``, where ``<key>`` is
``memfw.core.local_data.vault_key`` (the first 24 hex digits of the sha256 of
the vault's resolved path; in its stored letter case while the
delete-cascade switch is on). Outside the vault it
never counts toward the physical-size budget (``measure_physical_disk_bytes``,
which drives budget enforcement) or the transaction fingerprint, however many
signals arrive. Columns:

``memory_id``, ``session_ref``, ``app``, ``at`` (ISO 8601). Ids, an opaque
session token, an app name and a time; never query or body text.

Like every projection it is never the authority for anything and never
writes back into the vault: no memory, no ``events.jsonl`` entry, no
``vault.yaml`` change. Unlike the other projections its rows are not derived
from the vault, so "rebuild" means start empty: the file may be deleted at
any time (``reset()``), and only usage signals are lost. Nothing in memfw
ranks or filters by it; the C4 coverage/waste eval reads it (``counts``,
``rows``). The file is created with mode 0600 (``O_EXCL``/``O_NOFOLLOW``, so a
planted file or symlink is refused) and kept at 0600; its directory is
0700 (an existing one the user owns is tightened to 0700 on every write).

**Retention.** Every ``record`` prunes in the same transaction: rows older
than ``max_age_days`` (default ``DEFAULT_MAX_AGE_DAYS`` = 90, measured from
the new signal's time; an index on ``at_epoch`` keeps this a range delete),
then the oldest rows beyond ``max_rows`` (default ``DEFAULT_MAX_ROWS`` =
100000: about 7.4 MB at the cap with short ids, plus about 1.5 MB for the
``at_epoch`` index), as a rowid range below the ``max_rows``-th newest rowid,
so a write never sorts the table. Together with the 100-id cap per signal
this bounds the file.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from memfw.core import local_data
from memfw.core.ops_config import PathInsideVaultError
from memfw.ports.context import MAX_METERING_SLOT_IDS
from memfw.ports.usage import UsageSignal

SCHEMA_VERSION: Final = 1
FILENAME: Final = "usage.sqlite3"
#: Under the home directory: memfw's local data directory (``memfw.core.local_data``).
DATA_DIR: Final = local_data.DATA_ROOT / "usage"
DEFAULT_MAX_ROWS: Final = 100_000
DEFAULT_MAX_AGE_DAYS: Final = 90
CONTEXT_METERING_TIMEOUT_S: Final[float] = 0.05

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS used ("
    " memory_id TEXT NOT NULL, session_ref TEXT NOT NULL, app TEXT NOT NULL, at TEXT NOT NULL,"
    " at_epoch REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS used_memory ON used (memory_id)",
    # Added after schema 1 shipped; IF NOT EXISTS adds it to an existing file.
    "CREATE INDEX IF NOT EXISTS used_at ON used (at_epoch)",
)

_CONTEXT_SCHEMA = (
    # ADR-engine-02: v=2 context assembly metering (ids and numbers only, never text).
    "CREATE TABLE IF NOT EXISTS context_assemblies ("
    " at TEXT NOT NULL, at_epoch REAL NOT NULL, app TEXT NOT NULL,"
    " session_ref TEXT NOT NULL, phase TEXT NOT NULL, pack_version TEXT NOT NULL,"
    " slot TEXT NOT NULL, used_tokens_est INTEGER NOT NULL, overflow INTEGER NOT NULL,"
    " degraded TEXT NOT NULL, budget_tokens INTEGER NOT NULL, item_ids_json TEXT NOT NULL,"
    " cited_count INTEGER NOT NULL DEFAULT 0, suggestion_count INTEGER NOT NULL DEFAULT 0,"
    " call_id TEXT NOT NULL DEFAULT '', scope_hash TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS context_assemblies_at ON context_assemblies (at_epoch)",
    "CREATE INDEX IF NOT EXISTS context_assemblies_at_text ON context_assemblies (at)",
    "CREATE INDEX IF NOT EXISTS context_assemblies_session"
    " ON context_assemblies (session_ref, app, at_epoch)",
    # ADR-engine-02: non-memory item ids reported via memory_used (scoped by session & app).
    "CREATE TABLE IF NOT EXISTS used_items ("
    " item_id TEXT NOT NULL, session_ref TEXT NOT NULL, app TEXT NOT NULL, at TEXT NOT NULL,"
    " at_epoch REAL NOT NULL, scope_hash TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS used_items_item ON used_items (item_id)",
    "CREATE INDEX IF NOT EXISTS used_items_at ON used_items (at_epoch)",
    "CREATE INDEX IF NOT EXISTS used_items_at_text ON used_items (at)",
    "CREATE INDEX IF NOT EXISTS used_items_session ON used_items (session_ref, app, at_epoch)",
)

_CONTEXT_AT_TEXT_INDEXES: Final[dict[str, str]] = {
    "context_assemblies": (
        "CREATE INDEX IF NOT EXISTS context_assemblies_at_text ON context_assemblies (at)"
    ),
    "used_items": "CREATE INDEX IF NOT EXISTS used_items_at_text ON used_items (at)",
}

_RETENTION_TABLES: Final[tuple[str, ...]] = ("used", "context_assemblies", "used_items")
_HOLD_METERING_COMMIT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]+")


def _test_hold_metering_commit_s() -> float:
    """Test-only hold (seconds) between INSERT and COMMIT in context metering.

    Active only when ``MEMFW_TESTING=1`` and ``MEMFW_TEST_HOLD_METERING_COMMIT``
    is a strict decimal integer in ``1..5000`` (milliseconds); otherwise ``0.0``.
    """

    if os.environ.get("MEMFW_TESTING") != "1":
        return 0.0
    raw = os.environ.get("MEMFW_TEST_HOLD_METERING_COMMIT", "")
    if not _HOLD_METERING_COMMIT_RE.fullmatch(raw):
        return 0.0
    ms = int(raw)
    if ms < 1 or ms > 5000:
        return 0.0
    return ms / 1000.0


def _require_utc(moment: datetime, *, name: str = "at") -> datetime:
    """Validate ``moment`` is a timezone-aware datetime and normalize it to UTC."""

    if not isinstance(moment, datetime):
        raise TypeError(f"{name} must be a datetime")
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return moment.astimezone(UTC)


def _cutoff_bounds(at: datetime, max_age_days: int) -> tuple[float, str, str]:
    """Return ``(cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso)`` for age retention.

    ``cutoff_bound_iso`` adds a 24-hour upper slack so an indexed range scan on
    ``at < ?`` covers every valid ISO-8601 timezone offset (``-12:00`` ..
    ``+14:00``), ``Z``, space-separated UTC timestamps, and date-only strings
    before ``julianday(at) < julianday(cutoff_utc_iso)`` filters exact age.
    """

    at_utc = _require_utc(at)
    cutoff_utc = at_utc - timedelta(days=max_age_days)
    return (
        cutoff_utc.timestamp(),
        cutoff_utc.isoformat(),
        (cutoff_utc + timedelta(hours=24)).isoformat(),
    )


class UsageStoreError(OSError):
    """The usage file is not a private regular file, or not a usage projection."""


class UsageStoreTimeoutError(UsageStoreError):
    """The usage projection could not be written within its bounded sync wait."""


class UsageStoreSnapshotUnavailableError(UsageStoreError):
    """Strict read-only snapshot is unavailable (symlink, non-regular file, or active sidecar)."""


def vault_key(root: Path | str) -> str:
    """The first 24 hex digits of sha256 of the vault's canonical path (``local_data``)."""

    return local_data.vault_key(root)


def projection_path(root: Path | str, *, home: Path | None = None) -> Path:
    """Where the vault's usage projection lives: outside it, under the home directory."""

    return local_data.projection_file(root, "usage", home=home)


def _ensure_store_dir(path: Path, vault_root: Path | None) -> None:
    """The store directory, private and outside the vault (as ``SqliteUsageSink.record``)."""

    try:
        local_data.ensure_private_dir(path, vault_root=vault_root)
    except PathInsideVaultError as exc:
        raise UsageStoreError(
            "refusing to write the usage projection inside the vault"
        ) from exc
    except NotADirectoryError as exc:
        raise UsageStoreError("usage directory is not a directory") from exc


def _private_file(path: Path) -> None:
    """Create ``path`` with mode 0600, or check that it is a regular file; keep it 0600."""

    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        os.close(os.open(path, flags, 0o600))
    except FileExistsError:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            raise UsageStoreError("usage projection is not a regular file") from None
    os.chmod(path, 0o600)


_SNAPSHOT_MAX_BYTES: Final = 64 * 1024 * 1024


def _require_no_sqlite_sidecars(directory: int, filename: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.stat(filename + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise UsageStoreError("usage projection has active sidecars")


def _snapshot_usage(path: Path) -> bytes:
    """Read a stable, standalone usage file without following any path links."""
    if not path.is_absolute() or ".." in path.parts:
        raise UsageStoreError("invalid usage projection path")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(path.anchor, directory_flags)
        stack.callback(os.close, directory)
        for component in path.parts[1:-1]:
            directory = os.open(component, directory_flags, dir_fd=directory)
            stack.callback(os.close, directory)
        _require_no_sqlite_sidecars(directory, path.name)
        fd = os.open(path.name, file_flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_uid != os.geteuid()
                or before.st_size > _SNAPSHOT_MAX_BYTES
            ):
                raise UsageStoreError("unsafe usage projection")
            snapshot = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
        _require_no_sqlite_sidecars(directory, path.name)
        if (
            len(snapshot) != before.st_size
            or after.st_nlink != 1
            or (after.st_mtime_ns, after.st_ctime_ns) != (before.st_mtime_ns, before.st_ctime_ns)
        ):
            raise UsageStoreError("usage projection changed during snapshot")

    if not snapshot.startswith(b"SQLite format 3\0"):
        raise UsageStoreError("invalid usage projection header")
    if snapshot[18:20] == b"\x02\x02":
        # SQLite cannot deserialize a WAL-format database. With no sidecars,
        # mark only the in-memory copy as rollback format before loading it.
        snapshot = snapshot[:18] + b"\x01\x01" + snapshot[20:]
    return snapshot


class SqliteUsageSink:
    """``UsageSink`` over ``usage.sqlite3`` (one row per signal and id).

    ``snapshot_reads`` keeps closing-history reads from creating SQLite sidecars.
    Existing sidecars make history unavailable in this mode.
    """

    name = "sqlite"

    def __init__(
        self,
        path: Path | str,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_age_days: int = DEFAULT_MAX_AGE_DAYS,
        vault_root: Path | None = None,
        snapshot_reads: bool = False,
    ) -> None:
        if type(max_rows) is not int or max_rows < 1:
            raise ValueError("max_rows must be a positive integer")
        if type(max_age_days) is not int or max_age_days < 1:
            raise ValueError("max_age_days must be a positive integer")
        self.path = Path(path)
        self.max_rows = max_rows
        self.max_age_days = max_age_days
        self.vault_root = vault_root
        self._snapshot_reads = snapshot_reads

    def _prune_table(
        self,
        connection: sqlite3.Connection,
        table: str,
        cutoff_epoch: float,
        cutoff_utc_iso: str,
        cutoff_bound_iso: str,
    ) -> None:
        connection.execute(f"DELETE FROM {table} WHERE at_epoch < ?", (cutoff_epoch,))
        if table != "used":
            connection.execute(
                f"DELETE FROM {table} WHERE at < ? AND julianday(at) < julianday(?)",
                (cutoff_bound_iso, cutoff_utc_iso),
            )
        connection.execute(
            f"DELETE FROM {table} WHERE rowid <="
            f" (SELECT rowid FROM {table} ORDER BY rowid DESC LIMIT 1 OFFSET ?)",
            (self.max_rows,),
        )

    def _prune_locked(
        self,
        connection: sqlite3.Connection,
        cutoff_epoch: float,
        cutoff_utc_iso: str,
        cutoff_bound_iso: str,
    ) -> None:
        """Apply age and row-count retention uniformly across all usage tables."""

        for table in _RETENTION_TABLES:
            self._prune_table(connection, table, cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso)

    def _init_schema(self, connection: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )

    def _init_context_schema(self, connection: sqlite3.Connection) -> None:
        self._init_schema(connection)
        for statement in _CONTEXT_SCHEMA:
            connection.execute(statement)
        for table in ("context_assemblies", "used_items"):
            columns = {
                str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "scope_hash" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN scope_hash TEXT NOT NULL DEFAULT ''"
                )

    def record(self, signal: UsageSignal) -> None:
        if not isinstance(signal, UsageSignal):
            raise TypeError("record() takes a UsageSignal")
        try:
            local_data.ensure_private_dir(self.path.parent, vault_root=self.vault_root)
        except PathInsideVaultError as exc:
            raise UsageStoreError(
                "refusing to write the usage projection inside the vault"
            ) from exc
        except NotADirectoryError as exc:
            raise UsageStoreError("usage directory is not a directory") from exc
        _private_file(self.path)
        at = signal.at.isoformat()
        cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso = _cutoff_bounds(
            signal.at, self.max_age_days
        )
        epoch = signal.at.timestamp()
        rows = [
            (memory_id, signal.session_ref, signal.app, at, epoch)
            for memory_id in signal.memory_ids
        ]
        try:
            with closing(sqlite3.connect(self.path, timeout=5.0)) as connection:
                connection.execute("PRAGMA journal_mode = DELETE")
                with connection:
                    self._init_schema(connection)
                    connection.executemany(
                        "INSERT INTO used (memory_id, session_ref, app, at, at_epoch)"
                        " VALUES (?, ?, ?, ?, ?)",
                        rows,
                    )
                    self._prune_table(
                        connection, "used", cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso
                    )
                    existing_context = {
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                            " AND name IN ('context_assemblies', 'used_items')"
                        ).fetchall()
                    }
                    for table in ("context_assemblies", "used_items"):
                        if table in existing_context:
                            connection.execute(_CONTEXT_AT_TEXT_INDEXES[table])
                            self._prune_table(
                                connection, table, cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso
                            )
        except sqlite3.Error as exc:
            raise UsageStoreError(f"usage projection not written: {exc}") from exc
        os.chmod(self.path, 0o600)

    def _run_context_write_tx(
        self,
        *,
        timeout: float,
        cancel: threading.Event | None,
        commit_tx: Callable[[Callable[[], None]], bool] | None,
        body: Callable[[sqlite3.Connection], None],
    ) -> None:
        """Execute a manual ``BEGIN IMMEDIATE`` metering write with cancellable commit/rollback."""

        bounded = max(0.001, float(timeout))
        deadline = time.monotonic() + bounded
        committed = False
        try:
            with closing(
                sqlite3.connect(self.path, timeout=bounded, isolation_level=None)
            ) as connection:

                def _rollback() -> None:
                    try:
                        connection.set_progress_handler(None, 0)
                    except sqlite3.Error:
                        pass
                    if connection.in_transaction:
                        try:
                            connection.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass

                try:
                    connection.set_progress_handler(
                        lambda: (
                            1
                            if (cancel is not None and cancel.is_set())
                            or time.monotonic() > deadline
                            else 0
                        ),
                        500,
                    )
                    remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
                    connection.execute(f"PRAGMA busy_timeout = {remaining_ms}")
                    mode_row = connection.execute("PRAGMA journal_mode").fetchone()
                    if not mode_row or str(mode_row[0]).lower() != "delete":
                        connection.execute("PRAGMA journal_mode = DELETE")
                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    if (cancel is not None and cancel.is_set()) or remaining_ms <= 0:
                        raise UsageStoreTimeoutError("usage projection timed out")
                    connection.execute(f"PRAGMA busy_timeout = {remaining_ms}")
                    connection.execute("BEGIN IMMEDIATE")
                    self._init_context_schema(connection)
                    body(connection)
                    hold_s = _test_hold_metering_commit_s()
                    if hold_s > 0.0:
                        if cancel is not None:
                            cancel.wait(hold_s)
                        else:
                            time.sleep(hold_s)

                    remaining_s = deadline - time.monotonic()
                    if (cancel is not None and cancel.is_set()) or remaining_s <= 0:
                        raise UsageStoreTimeoutError("usage projection timed out")
                    connection.set_progress_handler(None, 0)
                    connection.execute(
                        f"PRAGMA busy_timeout = {max(1, int(remaining_s * 1000))}"
                    )

                    def _do_commit() -> None:
                        connection.execute("COMMIT")

                    if commit_tx is not None:
                        if not commit_tx(_do_commit):
                            _rollback()
                            raise UsageStoreTimeoutError("usage projection timed out")
                    else:
                        _do_commit()
                    committed = True
                except BaseException:
                    _rollback()
                    raise
        except UsageStoreTimeoutError:
            raise
        except sqlite3.OperationalError as exc:
            lowered = str(exc).lower()
            if "locked" in lowered or "busy" in lowered or "interrupted" in lowered:
                raise UsageStoreTimeoutError(f"usage projection timed out: {exc}") from exc
            raise UsageStoreError(f"usage projection not written: {exc}") from exc
        except sqlite3.Error as exc:
            raise UsageStoreError(f"usage projection not written: {exc}") from exc
        if committed:
            os.chmod(self.path, 0o600)

    def record_context_assembly(
        self,
        *,
        at: datetime,
        app: str,
        session_ref: str,
        phase: str,
        pack_version: str,
        call_id: str,
        slots: Sequence[tuple[str, int, int, str, int, Sequence[str]]],
        scope_hash: str = "",
        timeout: float = CONTEXT_METERING_TIMEOUT_S,
        cancel: threading.Event | None = None,
        commit_tx: Callable[[Callable[[], None]], bool] | None = None,
    ) -> None:
        """Record one v=2 context assembly (one row per slot; ids and numbers only)."""

        at_utc = _require_utc(at)
        if not slots:
            return
        _ensure_store_dir(self.path.parent, self.vault_root)
        _private_file(self.path)
        at_iso = at.isoformat()
        epoch = at_utc.timestamp()
        cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso = _cutoff_bounds(at_utc, self.max_age_days)
        rows = [
            (
                at_iso,
                epoch,
                app,
                session_ref,
                phase,
                pack_version,
                slot_name,
                int(used_tokens_est),
                int(overflow),
                degraded,
                int(budget_tokens),
                json.dumps(list(item_ids)[:MAX_METERING_SLOT_IDS], ensure_ascii=True),
                0,
                0,
                call_id,
                scope_hash,
            )
            for slot_name, used_tokens_est, overflow, degraded, budget_tokens, item_ids in slots
        ]

        def _write(connection: sqlite3.Connection) -> None:
            connection.executemany(
                "INSERT INTO context_assemblies ("
                " at, at_epoch, app, session_ref, phase, pack_version, slot,"
                " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
                " cited_count, suggestion_count, call_id, scope_hash"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            self._prune_locked(connection, cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso)

        self._run_context_write_tx(
            timeout=timeout,
            cancel=cancel,
            commit_tx=commit_tx,
            body=_write,
        )

    def record_context_closing(
        self,
        *,
        at: datetime,
        app: str,
        session_ref: str,
        call_id: str,
        cited_count: int,
        suggestion_count: int,
        scope_hash: str = "",
        timeout: float = CONTEXT_METERING_TIMEOUT_S,
        cancel: threading.Event | None = None,
        commit_tx: Callable[[Callable[[], None]], bool] | None = None,
    ) -> None:
        """Record one ``phase="closing"`` call (single row with ``slot="closing"``)."""

        at_utc = _require_utc(at)
        _ensure_store_dir(self.path.parent, self.vault_root)
        _private_file(self.path)
        at_iso = at.isoformat()
        epoch = at_utc.timestamp()
        cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso = _cutoff_bounds(at_utc, self.max_age_days)

        def _write(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO context_assemblies ("
                " at, at_epoch, app, session_ref, phase, pack_version, slot,"
                " used_tokens_est, overflow, degraded, budget_tokens, item_ids_json,"
                " cited_count, suggestion_count, call_id, scope_hash"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    at_iso,
                    epoch,
                    app,
                    session_ref,
                    "closing",
                    "",
                    "closing",
                    0,
                    0,
                    "",
                    0,
                    "[]",
                    int(cited_count),
                    int(suggestion_count),
                    call_id,
                    scope_hash,
                ),
            )
            self._prune_locked(connection, cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso)

        self._run_context_write_tx(
            timeout=timeout,
            cancel=cancel,
            commit_tx=commit_tx,
            body=_write,
        )

    def record_used_items(
        self,
        item_ids: Sequence[str],
        *,
        session_ref: str,
        app: str,
        at: datetime,
        scope_hash: str = "",
    ) -> None:
        """Record non-memory item ids reported by ``memory_used``."""

        at_utc = _require_utc(at)
        if not item_ids:
            return
        _ensure_store_dir(self.path.parent, self.vault_root)
        _private_file(self.path)
        at_iso = at.isoformat()
        epoch = at_utc.timestamp()
        cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso = _cutoff_bounds(at_utc, self.max_age_days)
        rows = [(item_id, session_ref, app, at_iso, epoch, scope_hash) for item_id in item_ids]
        try:
            with closing(sqlite3.connect(self.path, timeout=5.0)) as connection:
                connection.execute("PRAGMA journal_mode = DELETE")
                with connection:
                    self._init_context_schema(connection)
                    connection.executemany(
                        "INSERT INTO used_items"
                        " (item_id, session_ref, app, at, at_epoch, scope_hash)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                    self._prune_locked(connection, cutoff_epoch, cutoff_utc_iso, cutoff_bound_iso)
        except sqlite3.Error as exc:
            raise UsageStoreError(f"usage projection not written: {exc}") from exc
        os.chmod(self.path, 0o600)

    def _validate_strict_readonly_store(self) -> bool:
        """Validate ``self.path`` for strict read-only immutable reads before ``sqlite3.connect``.

        Returns ``False`` when ``self.path`` does not exist (and is not a symlink).
        Returns ``True`` when ``self.path`` is a regular file with no active
        ``-wal`` or ``-journal`` sidecars.
        Raises :class:`UsageStoreSnapshotUnavailableError` on symlinks, non-regular
        files, unreadable sidecar metadata, or non-empty/symlinked ``-wal``/``-journal``.
        """

        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return False
        except OSError:
            raise UsageStoreSnapshotUnavailableError(
                "usage store unavailable in strict readonly mode"
            ) from None
        if stat.S_ISLNK(st.st_mode):
            raise UsageStoreSnapshotUnavailableError(
                "usage store symlink unavailable in strict readonly mode"
            )
        if not stat.S_ISREG(st.st_mode):
            raise UsageStoreSnapshotUnavailableError(
                "usage store is not a regular file in strict readonly mode"
            )
        for suffix in ("-wal", "-journal"):
            sidecar = Path(f"{self.path}{suffix}")
            try:
                sidecar_st = os.lstat(sidecar)
            except FileNotFoundError:
                continue
            except OSError:
                raise UsageStoreSnapshotUnavailableError(
                    "usage store sidecar unavailable in strict readonly mode"
                ) from None
            if (
                stat.S_ISLNK(sidecar_st.st_mode)
                or not stat.S_ISREG(sidecar_st.st_mode)
                or sidecar_st.st_size > 0
            ):
                raise UsageStoreSnapshotUnavailableError(
                    "usage store has active sidecar in strict readonly mode"
                )
        return True

    def _strict_snapshot_fingerprint(self) -> tuple[Any, ...]:
        """``lstat`` fingerprint of the store and its ``-wal``/``-journal`` sidecars.

        Main file: ``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)``; each
        sidecar: ``None`` when absent, else ``(st_size,)``. Any change between two
        fingerprints means a writer touched the store in between.
        """

        try:
            st = os.lstat(self.path)
        except OSError:
            raise UsageStoreSnapshotUnavailableError(
                "usage store unavailable in strict readonly mode"
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise UsageStoreSnapshotUnavailableError(
                "usage store is not a regular file in strict readonly mode"
            )
        parts: list[Any] = [
            (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns),
        ]
        for suffix in ("-wal", "-journal"):
            try:
                sidecar_st = os.lstat(Path(f"{self.path}{suffix}"))
            except FileNotFoundError:
                parts.append(None)
                continue
            except OSError:
                raise UsageStoreSnapshotUnavailableError(
                    "usage store sidecar unavailable in strict readonly mode"
                ) from None
            parts.append((sidecar_st.st_size,))
        return tuple(parts)

    def _read_strict_snapshot(
        self,
        queries: Sequence[tuple[str, tuple[Any, ...]]],
    ) -> list[list[tuple[Any, ...]]] | None:
        """Run ``queries`` on ONE immutable read-only connection as a verified snapshot.

        Returns ``None`` when the store does not exist. The store is validated and
        fingerprinted before the connection opens and again after it closes; if a
        sidecar became active or the fingerprint changed (a writer committed or
        checkpointed during the read window), the rows may mix two states, so
        :class:`UsageStoreSnapshotUnavailableError` is raised instead of returning them.
        A missing table/column yields ``[]`` for that query only.
        """

        if not self._validate_strict_readonly_store():
            return None
        before = self._strict_snapshot_fingerprint()
        uri = f"{self.path.resolve().as_uri()}?mode=ro&immutable=1"
        results: list[list[tuple[Any, ...]]] = []
        failure: BaseException | None = None
        try:
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.execute("PRAGMA query_only = ON")
                for sql, params in queries:
                    try:
                        results.append(connection.execute(sql, tuple(params)).fetchall())
                    except sqlite3.OperationalError as exc:
                        lowered = str(exc).lower()
                        if "no such table" in lowered or "no such column" in lowered:
                            results.append([])
                            continue
                        raise
        except (sqlite3.Error, OSError) as exc:
            failure = exc
        # Verify the snapshot after the connection is closed (also when the read
        # failed: a torn read during a concurrent write is a snapshot problem).
        if not self._validate_strict_readonly_store():
            raise UsageStoreSnapshotUnavailableError(
                "usage store disappeared during strict readonly snapshot"
            )
        if self._strict_snapshot_fingerprint() != before:
            raise UsageStoreSnapshotUnavailableError(
                "usage store changed during strict readonly snapshot"
            )
        if failure is not None:
            lowered = str(failure).lower()
            if isinstance(failure, sqlite3.OperationalError) and (
                "locked" in lowered or "busy" in lowered or "interrupted" in lowered
            ):
                raise UsageStoreTimeoutError("usage projection timed out") from None
            raise UsageStoreError("unreadable usage projection") from None
        return results

    def _read_optional(
        self,
        sql: str,
        parameters: Iterable[Any] = (),
        *,
        timeout: float | None = None,
        strict_readonly: bool = False,
    ) -> list[tuple[Any, ...]]:
        """Read-only query that returns ``[]`` when the store or table does not exist yet."""

        if strict_readonly:
            if not self._validate_strict_readonly_store():
                return []
            uri = f"{self.path.resolve().as_uri()}?mode=ro&immutable=1"
        elif self._snapshot_reads:
            uri = ""
        else:
            if not self.path.is_file() or self.path.is_symlink():
                return []
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
        try:
            if self._snapshot_reads:
                return self._read_snapshot(sql, parameters, timeout)
            if timeout is not None:
                bounded = max(0.001, float(timeout))
                deadline = time.monotonic() + bounded
                with closing(sqlite3.connect(uri, uri=True, timeout=bounded)) as connection:
                    if strict_readonly:
                        connection.execute("PRAGMA query_only = ON")
                    connection.execute(f"PRAGMA busy_timeout = {max(1, int(bounded * 1000))}")
                    connection.set_progress_handler(
                        lambda: 1 if time.monotonic() > deadline else 0,
                        500,
                    )
                    return connection.execute(sql, tuple(parameters)).fetchall()
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                if strict_readonly:
                    connection.execute("PRAGMA query_only = ON")
                return connection.execute(sql, tuple(parameters)).fetchall()
        except sqlite3.OperationalError as exc:
            lowered = str(exc).lower()
            if "no such table" in lowered or "no such column" in lowered:
                return []
            if "locked" in lowered or "busy" in lowered or "interrupted" in lowered:
                raise UsageStoreTimeoutError("usage projection timed out") from None
            raise UsageStoreError("unreadable usage projection") from None
        except (sqlite3.Error, OSError):
            raise UsageStoreError("unreadable usage projection") from None

    def _read_snapshot(
        self, sql: str, parameters: Iterable[Any], timeout: float | None
    ) -> list[tuple[Any, ...]]:
        deadline = time.monotonic() + timeout if timeout is not None else None
        try:
            snapshot = _snapshot_usage(self.path)
        except FileNotFoundError:
            return []
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("PRAGMA temp_store = MEMORY")
            connection.execute("PRAGMA trusted_schema = OFF")
            connection.deserialize(snapshot)
            connection.execute("PRAGMA query_only = ON")
            if deadline is not None:
                if time.monotonic() >= deadline:
                    raise UsageStoreTimeoutError("usage projection timed out")
                connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 500)
            return connection.execute(sql, tuple(parameters)).fetchall()

    def returned_item_ids(
        self,
        *,
        session_ref: str,
        app: str,
        now: datetime | None = None,
        limit: int | None = None,
        scope_hash: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, ...]:
        """Distinct item ids returned by ``memory_context`` for ``(session_ref, app)`` in window.

        Ordered by first returned time (earliest ``at_epoch``, then ``rowid``).
        When ``scope_hash`` is provided, only rows matching that non-empty caller
        authorization scope are returned (legacy rows with empty ``scope_hash``
        fail closed).
        """

        moment = _require_utc(now, name="now") if now is not None else datetime.now(UTC)
        if not session_ref:
            return ()
        if scope_hash is not None and not scope_hash:
            return ()
        cutoff_epoch, cutoff_utc_iso, _ = _cutoff_bounds(moment, self.max_age_days)
        sql = (
            "SELECT item_ids_json FROM context_assemblies"
            " WHERE session_ref = ? AND app = ? AND slot != 'closing'"
            " AND at_epoch >= ?"
            " AND (julianday(at) IS NULL OR julianday(at) >= julianday(?))"
        )
        params: list[Any] = [session_ref, app, cutoff_epoch, cutoff_utc_iso]
        if scope_hash is not None:
            sql += " AND scope_hash = ?"
            params.append(scope_hash)
        sql += " ORDER BY at_epoch ASC, rowid ASC"
        rows = self._read_optional(sql, params, timeout=timeout)
        seen: set[str] = set()
        ordered: list[str] = []
        for (raw_json,) in rows:
            try:
                items = json.loads(raw_json)
            except (TypeError, ValueError):
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, str) and item and item not in seen:
                    seen.add(item)
                    ordered.append(item)
                    if limit is not None and len(ordered) >= limit:
                        return tuple(ordered)
        return tuple(ordered)

    def session_used_ids(
        self,
        *,
        session_ref: str,
        app: str,
        now: datetime | None = None,
        scope_hash: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, ...]:
        """Distinct memory + item ids reported via ``memory_used`` for ``(session_ref, app)``."""

        moment = _require_utc(now, name="now") if now is not None else datetime.now(UTC)
        if not session_ref:
            return ()
        cutoff_epoch, cutoff_utc_iso, _ = _cutoff_bounds(moment, self.max_age_days)
        read_deadline = (
            time.monotonic() + max(0.001, float(timeout)) if timeout is not None else None
        )
        seen: set[str] = set()
        ordered: list[str] = []
        for table, column in (("used", "memory_id"), ("used_items", "item_id")):
            if table == "used_items" and scope_hash is not None and not scope_hash:
                continue
            step_timeout: float | None = None
            if read_deadline is not None:
                remaining = read_deadline - time.monotonic()
                if remaining <= 0:
                    raise UsageStoreTimeoutError("usage projection timed out")
                step_timeout = remaining
            sql = (
                f"SELECT {column} FROM {table}"
                " WHERE session_ref = ? AND app = ? AND at_epoch >= ?"
                " AND (julianday(at) IS NULL OR julianday(at) >= julianday(?))"
            )
            params: list[Any] = [session_ref, app, cutoff_epoch, cutoff_utc_iso]
            if table == "used_items" and scope_hash is not None:
                sql += " AND scope_hash = ?"
                params.append(scope_hash)
            sql += " ORDER BY at_epoch ASC, rowid ASC"
            rows = self._read_optional(sql, params, timeout=step_timeout)
            for (item_id,) in rows:
                if isinstance(item_id, str) and item_id not in seen:
                    seen.add(item_id)
                    ordered.append(item_id)
        return tuple(ordered)

    def summarize_context_usage(
        self,
        *,
        days: int = 7,
        now: datetime | None = None,
        item_visible: Callable[[str], bool] | None = None,
        strict_readonly: bool = True,
    ) -> dict[str, Any]:
        """Read-only summary for ``memfw eval context-usage`` (never leaks ids/sessions/apps)."""

        moment = _require_utc(now, name="now") if now is not None else datetime.now(UTC)
        cutoff_epoch, cutoff_utc_iso, _ = _cutoff_bounds(moment, days)
        window: tuple[Any, ...] = (cutoff_epoch, cutoff_utc_iso)
        queries: tuple[tuple[str, tuple[Any, ...]], ...] = (
            (
                "SELECT at, app, session_ref, phase, pack_version, slot, used_tokens_est,"
                " item_ids_json, suggestion_count, call_id"
                " FROM context_assemblies"
                " WHERE at_epoch >= ?"
                " AND (julianday(at) IS NULL OR julianday(at) >= julianday(?))"
                " ORDER BY rowid ASC",
                window,
            ),
            (
                "SELECT memory_id, session_ref, app FROM used"
                " WHERE at_epoch >= ?"
                " AND (julianday(at) IS NULL OR julianday(at) >= julianday(?))",
                window,
            ),
            (
                "SELECT item_id, session_ref, app FROM used_items"
                " WHERE at_epoch >= ?"
                " AND (julianday(at) IS NULL OR julianday(at) >= julianday(?))",
                window,
            ),
        )
        if strict_readonly:
            # I4: all three tables from one verified snapshot (one connection,
            # fingerprint before/after), or snapshot_unavailable.
            snapshot = self._read_strict_snapshot(queries)
            if snapshot is None:
                return {"exists": False}
            assembly_rows, used_mem_rows, used_item_rows = snapshot
        else:
            assembly_rows, used_mem_rows, used_item_rows = (
                self._read_optional(sql, params) for sql, params in queries
            )

        phase_calls: dict[str, set[tuple[str, ...]]] = {}
        slot_tokens: dict[str, list[int]] = {}
        slot_capped: dict[str, int] = {}
        returned_by_session: dict[tuple[str, str], set[str]] = {}
        no_session_ref_calls: set[tuple[str, ...]] = set()
        closing_calls = 0
        closing_suggestions = 0
        vis_cache: dict[str, bool] = {}

        def _is_visible(item_id: str) -> bool:
            if item_visible is None:
                return True
            cached = vis_cache.get(item_id)
            if cached is not None:
                return cached
            try:
                allowed = bool(item_visible(item_id))
            except Exception:  # noqa: BLE001 - fail closed
                allowed = False
            vis_cache[item_id] = allowed
            return allowed

        for (
            at_iso,
            app_name,
            session_ref,
            phase,
            pack_version,
            slot_name,
            used_tokens_est,
            raw_ids_json,
            suggestion_count,
            call_id,
        ) in assembly_rows:
            phase_key = str(phase) if phase else "none"
            call_key = (
                (str(call_id),)
                if call_id
                else (str(at_iso), str(session_ref), str(app_name), phase_key, str(pack_version))
            )
            phase_calls.setdefault(phase_key, set()).add(call_key)
            session_str = str(session_ref or "")
            if not session_str:
                no_session_ref_calls.add(call_key)
            if slot_name == "closing":
                closing_calls += 1
                closing_suggestions += int(suggestion_count or 0)
                continue
            slot_str = str(slot_name)
            slot_tokens.setdefault(slot_str, []).append(int(used_tokens_est or 0))
            try:
                parsed_ids = json.loads(raw_ids_json)
            except (TypeError, ValueError):
                parsed_ids = []
            if isinstance(parsed_ids, list):
                if len(parsed_ids) >= MAX_METERING_SLOT_IDS:
                    slot_capped[slot_str] = slot_capped.get(slot_str, 0) + 1
                if session_str:
                    bucket = returned_by_session.setdefault((session_str, str(app_name)), set())
                    for item_id in parsed_ids:
                        if isinstance(item_id, str) and item_id and _is_visible(item_id):
                            bucket.add(item_id)

        reported_by_session: dict[tuple[str, str], set[str]] = {}
        for item_id, session_ref, app_name in (*used_mem_rows, *used_item_rows):
            if isinstance(item_id, str) and item_id and session_ref and _is_visible(item_id):
                reported_by_session.setdefault((str(session_ref), str(app_name)), set()).add(
                    item_id
                )

        returned_total = 0
        reported_total = 0
        for session_key, returned_set in returned_by_session.items():
            returned_total += len(returned_set)
            if session_key[0]:
                reported_total += len(returned_set & reported_by_session.get(session_key, set()))

        use_rate = round(reported_total / returned_total, 6) if returned_total else None

        def _pct(values: Sequence[int], p: float) -> float | None:
            if not values:
                return None
            ordered = sorted(values)
            rank = max(1, math.ceil(p / 100.0 * len(ordered)))
            return float(ordered[rank - 1])

        slots_summary = {
            name: {
                "calls": len(samples),
                "used_tokens_p50": _pct(samples, 50.0),
                "used_tokens_p95": _pct(samples, 95.0),
                "capped_id_lists": slot_capped.get(name, 0),
            }
            for name, samples in sorted(slot_tokens.items())
        }
        return {
            "exists": True,
            "days": days,
            "calls_by_phase": {k: len(v) for k, v in sorted(phase_calls.items())},
            "slots": slots_summary,
            "returned_items": returned_total,
            "reported_items": reported_total,
            "no_session_ref": len(no_session_ref_calls),
            "use_rate": use_rate,
            "closing": {
                "calls": closing_calls,
                "suggestions": closing_suggestions,
            },
        }

    def _read(self, sql: str, parameters: Iterable[Any] = ()) -> list[tuple[Any, ...]]:
        if not self.path.is_file() or self.path.is_symlink():
            return []
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                return connection.execute(sql, tuple(parameters)).fetchall()
        except (sqlite3.Error, OSError):
            raise UsageStoreError("unreadable usage projection") from None

    def rows(self) -> list[dict[str, str]]:
        """Every row, in insertion order (a missing file has none)."""

        return [
            {"memory_id": memory_id, "session_ref": session_ref, "app": app, "at": at}
            for memory_id, session_ref, app, at in self._read(
                "SELECT memory_id, session_ref, app, at FROM used ORDER BY rowid"
            )
        ]

    def counts(self, memory_ids: Iterable[str] | None = None) -> dict[str, int]:
        """How many signals named each id (all ids, or only ``memory_ids``)."""

        rows = self._read("SELECT memory_id, COUNT(*) FROM used GROUP BY memory_id")
        found = {str(memory_id): int(count) for memory_id, count in rows}
        if memory_ids is None:
            return found
        return {memory_id: found.get(memory_id, 0) for memory_id in dict.fromkeys(memory_ids)}

    def reset(self) -> None:
        """Delete the projection (it starts empty on the next signal)."""

        for suffix in ("", "-journal"):
            Path(f"{self.path}{suffix}").unlink(missing_ok=True)


__all__ = [
    "CONTEXT_METERING_TIMEOUT_S",
    "DATA_DIR",
    "DEFAULT_MAX_AGE_DAYS",
    "DEFAULT_MAX_ROWS",
    "FILENAME",
    "SCHEMA_VERSION",
    "SqliteUsageSink",
    "UsageStoreError",
    "UsageStoreSnapshotUnavailableError",
    "UsageStoreTimeoutError",
    "projection_path",
    "vault_key",
]
