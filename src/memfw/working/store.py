"""SQLite-backed session working graph store outside the vault (L3b).

Stored at ``<home>/.local/share/memfw/working/<vault_key>.sqlite3``, isolated by
``(app, session_ref)``. Hardened against symlink and TOCTOU attacks via
``dir_fd`` + ``O_NOFOLLOW`` + exclusive rename initialization + ``(dev, ino)``
re-verification. Never writes the vault and never leaks filesystem or SQLite
details in client-facing errors.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from memfw.core import local_data
from memfw.core.sqlite_snapshot import SqliteSnapshotTimeoutError, open_sqlite_snapshot
from memfw.ports.refs import is_valid_evidence_ref
from memfw.ports.working import (
    CUSTOM_TYPE_RULE,
    MAX_PARENTS,
    MAX_SOURCES,
    MAX_TEXT_CHARS,
    MAX_VISIBLE_NODES,
    NODE_ID_RULE,
    NODE_STATUS_SET,
    WORKING_DEFAULT_MAX_AGE_DAYS,
    WORKING_DEFAULT_MAX_ROWS,
    WORKING_IO_TIMEOUT_S,
    WORKING_MAX_AGE_DAYS,
    WORKING_MIN_AGE_DAYS,
    WORKING_MIN_MAX_ROWS,
    WorkingRequestError,
    WorkingStoreError,
    WorkingTimeoutError,
    validate_app_identity,
    validate_include_removed,
    validate_ops_container,
    validate_session_ref,
)

SCHEMA_VERSION: Final = 1
META_KIND: Final = "working"
_SQLITE_HEADER: Final = b"SQLite format 3\x00"
_SQLITE_HEADER_SIZE: Final = 100
_SQLITE_LEGACY_FORMAT_VERSION: Final = 1
_SQLITE_READONLY_ROLLBACK: Final = 776
_O_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY: Final = getattr(os, "O_DIRECTORY", 0)
_HEADER_PROBE_SCRIPT: Final = (
    "import os, stat, sys\n"
    "dir_fd = int(sys.argv[1])\n"
    "name = sys.argv[2]\n"
    "flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)\n"
    "fd = os.open(name, flags, dir_fd=dir_fd)\n"
    "try:\n"
    "    st = os.fstat(fd)\n"
    "    if (\n"
    "        not stat.S_ISREG(st.st_mode)\n"
    "        or st.st_nlink != 1\n"
    "        or st.st_uid != os.getuid()\n"
    "        or stat.S_IMODE(st.st_mode) != 0o600\n"
    "    ):\n"
    "        sys.exit(2)\n"
    "    hdr = os.read(fd, 100)\n"
    "finally:\n"
    "    os.close(fd)\n"
    "sys.stdout.write(f'{st.st_dev} {st.st_ino} {hdr.hex()}')\n"
)


_LOCK_POLL_S: Final = 0.02
_io_deadline: ContextVar[float | None] = ContextVar("memfw_working_io_deadline", default=None)


def _begin_deadline(deadline: float | None) -> Token[float | None]:
    """Start one shared budget for the locks and SQLite waits in this call."""

    if deadline is None:
        deadline = time.monotonic() + WORKING_IO_TIMEOUT_S
    return _io_deadline.set(deadline)


def _active_deadline() -> float:
    value = _io_deadline.get()
    if value is None:
        return time.monotonic() + WORKING_IO_TIMEOUT_S
    return value


def _connect_timeout() -> float:
    """Seconds SQLite may still wait, never past the caller's remaining budget."""

    remaining = _active_deadline() - time.monotonic()
    if remaining <= 0:
        raise WorkingTimeoutError()
    return min(WORKING_IO_TIMEOUT_S, remaining)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _orphan_temp_pid(name: str) -> int | None:
    prefix = ".tmp-working-"
    if not name.startswith(prefix) or ".sqlite3" not in name:
        return None
    pid_text, sep, _tail = name[len(prefix) :].partition("-")
    if not sep or not pid_text.isdigit():
        return None
    return int(pid_text)


def _reap_orphan_temps(dir_fd: int) -> None:
    """Drop our own unpublished temp files whose creating process is gone.

    Called only while this process holds the exclusive directory lock. A live
    pid, another user's file, or a non-regular name is left alone.
    """

    try:
        names = os.listdir(dir_fd)
    except OSError:
        return
    for name in names:
        pid = _orphan_temp_pid(name)
        if pid is None or _pid_alive(pid):
            continue
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            continue
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass


@contextmanager
def _dir_lock(dir_fd: int, *, exclusive: bool) -> Iterator[None]:
    """Take the directory lock before SQLite locks, through connection close.

    The wait shares the caller's remaining budget (``WORKING_IO_TIMEOUT_S``
    when the caller did not pass one). A blocking ``flock`` would pin every
    session, so this polls ``LOCK_NB`` until the deadline.
    """

    if fcntl is None:
        yield
        return
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    mode = mode | fcntl.LOCK_NB
    while True:
        remaining = _active_deadline() - time.monotonic()
        if remaining <= 0:
            raise WorkingTimeoutError()
        try:
            fcntl.flock(dir_fd, mode)
            break
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise WorkingStoreError("store_unavailable") from exc
            time.sleep(min(_LOCK_POLL_S, remaining))
    try:
        yield
    finally:
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _publish_new_store(dir_fd: int, temp_name: str, filename: str) -> None:
    """Rename within the directory without overwriting a competing destination.

    Exclusive rename is implemented for Darwin (``renameatx_np`` / ``RENAME_EXCL``,
    verified on APFS) and Linux (``renameat2`` / ``RENAME_NOREPLACE``). Linux,
    old glibc, exFAT and network filesystems are not verified here. When the
    primitive is missing, this raises ``ENOTSUP`` and the caller returns
    ``store_unavailable``; the first publish does not fall back to a replacing
    rename.
    """

    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        flag = 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename = getattr(libc, "renameat2", None)
        flag = 1  # RENAME_NOREPLACE
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(dir_fd, os.fsencode(temp_name), dir_fd, os.fsencode(filename), flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


_SCHEMA: Final[tuple[str, ...]] = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sessions ("
    " app TEXT NOT NULL,"
    " session_ref TEXT NOT NULL,"
    " last_written_at TEXT NOT NULL,"
    " last_written_epoch REAL NOT NULL,"
    " PRIMARY KEY (app, session_ref))",
    "CREATE INDEX IF NOT EXISTS sessions_last_written ON sessions (last_written_epoch)",
    "CREATE TABLE IF NOT EXISTS nodes ("
    " seq INTEGER PRIMARY KEY AUTOINCREMENT,"
    " app TEXT NOT NULL,"
    " session_ref TEXT NOT NULL,"
    " id TEXT NOT NULL,"
    " type TEXT NOT NULL,"
    " text TEXT NOT NULL,"
    " status TEXT NOT NULL,"
    " parents_json TEXT NOT NULL,"
    " source_json TEXT NOT NULL,"
    " removed INTEGER NOT NULL DEFAULT 0,"
    " created_at TEXT NOT NULL,"
    " updated_at TEXT NOT NULL,"
    " UNIQUE (app, session_ref, id))",
    "CREATE INDEX IF NOT EXISTS nodes_session_seq ON nodes (app, session_ref, seq)",
)


def working_store_path(root: Path | str, *, home: Path | None = None) -> Path:
    """``<home>/.local/share/memfw/working/<vault_key>.sqlite3``.

    0.8.1 checks the data directory while resolving it (inside the vault, a
    symlink on the way, control characters). A refused location is the
    working graph's ``store_unavailable``, as every other storage refusal.
    """

    try:
        return local_data.projection_file(root, "working", home=home)
    except (OSError, ValueError):
        raise WorkingStoreError("store_unavailable") from None


_UTC_MIN: Final = datetime.min.replace(tzinfo=UTC)
_UTC_MAX: Final = datetime.max.replace(tzinfo=UTC)


def _to_utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC) if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _format_ts(moment: datetime) -> str:
    return _to_utc(moment).isoformat(timespec="microseconds")


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return _to_utc(dt)


def _next_updated_ts(moment: datetime, previous: str) -> str | None:
    prev_dt = _parse_ts(previous)
    if prev_dt == _UTC_MAX:
        return None
    cur_dt = _to_utc(moment)
    if cur_dt <= prev_dt:
        cur_dt = prev_dt + timedelta(microseconds=1)
    return _format_ts(cur_dt)


def _normalize_max_age_days(value: Any) -> int:
    if type(value) is int and WORKING_MIN_AGE_DAYS <= value <= WORKING_MAX_AGE_DAYS:
        return value
    return WORKING_DEFAULT_MAX_AGE_DAYS


def _normalize_max_rows(value: Any) -> int:
    if type(value) is int and value >= WORKING_MIN_MAX_ROWS:
        return value
    return WORKING_DEFAULT_MAX_ROWS


@dataclass
class _NodeState:
    seq: int | None
    id: str
    type: str
    text: str
    status: str
    parents: list[str]
    source: list[str]
    removed: bool
    created_at: str
    updated_at: str
    dirty: bool = False
    is_new: bool = False


def _has_cycle(
    node_id: str,
    candidate_parents: list[str],
    nodes: dict[str, _NodeState],
) -> bool:
    """True if adding ``candidate_parents`` to ``node_id`` creates a cycle."""

    if node_id in candidate_parents:
        return True
    stack = list(candidate_parents)
    visited: set[str] = set()
    while stack:
        current = stack.pop()
        if current == node_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        state = nodes.get(current)
        if state is not None:
            for parent_id in state.parents:
                if parent_id not in visited:
                    stack.append(parent_id)
    return False


def _validate_node_id(value: object) -> str | None:
    if type(value) is not str or not NODE_ID_RULE.fullmatch(value):
        return None
    return value


def _validate_node_type(value: object) -> str | None:
    if type(value) is not str or not CUSTOM_TYPE_RULE.fullmatch(value):
        return None
    return value


def _validate_text(value: object) -> tuple[str | None, str | None]:
    """Return ``(text, error_code)``."""

    if type(value) is not str or not value.strip():
        return None, "invalid_text"
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None, "invalid_text"
    if len(value) > MAX_TEXT_CHARS:
        return None, "text_too_long"
    return value, None


def _validate_status(value: object) -> str | None:
    if type(value) is not str or value not in NODE_STATUS_SET:
        return None
    return value


def _validate_sources(value: object) -> tuple[list[str] | None, str | None]:
    """Return ``(sources, error_code)``."""

    if type(value) is not list:
        return None, "invalid_source"
    if len(value) > MAX_SOURCES:
        return None, "too_many_sources"
    out: list[str] = []
    for item in value:
        if not is_valid_evidence_ref(item, allow_working_graph=False):
            return None, "invalid_source"
        out.append(str(item))
    return out, None


def _decode_node_row(
    *,
    seq: object,
    node_id: object,
    node_type: object,
    text: object,
    status: object,
    parents_json: object,
    source_json: object,
    removed_int: object,
    created_at: object,
    updated_at: object,
) -> _NodeState:
    """Strictly decode and validate one SQLite ``nodes`` row against write invariants (I5).

    Any malformed JSON, wrong container/element type, out-of-range value, bad timestamp,
    or invalid removed flag raises ``WorkingStoreError("store_unavailable")``.
    """

    parsed_seq: int | None = None
    if seq is not None:
        if type(seq) is not int or seq < 0:
            raise WorkingStoreError("store_unavailable")
        parsed_seq = seq

    valid_id = _validate_node_id(node_id)
    if valid_id is None:
        raise WorkingStoreError("store_unavailable")

    valid_type = _validate_node_type(node_type)
    if valid_type is None:
        raise WorkingStoreError("store_unavailable")

    valid_text, text_err = _validate_text(text)
    if text_err is not None or valid_text is None:
        raise WorkingStoreError("store_unavailable")

    valid_status = _validate_status(status)
    if valid_status is None:
        raise WorkingStoreError("store_unavailable")

    if type(removed_int) is not int or removed_int not in (0, 1):
        raise WorkingStoreError("store_unavailable")
    is_removed = bool(removed_int)

    if type(parents_json) is not str or type(source_json) is not str:
        raise WorkingStoreError("store_unavailable")
    try:
        parents_raw = json.loads(parents_json)
        source_raw = json.loads(source_json)
    except (ValueError, TypeError) as exc:
        raise WorkingStoreError("store_unavailable") from exc

    if type(parents_raw) is not list or len(parents_raw) > MAX_PARENTS:
        raise WorkingStoreError("store_unavailable")
    parents: list[str] = []
    for raw_pid in parents_raw:
        pid = _validate_node_id(raw_pid)
        if pid is None:
            raise WorkingStoreError("store_unavailable")
        parents.append(pid)

    sources, src_err = _validate_sources(source_raw)
    if src_err is not None or sources is None:
        raise WorkingStoreError("store_unavailable")

    if type(created_at) is not str or type(updated_at) is not str:
        raise WorkingStoreError("store_unavailable")
    try:
        created_at.encode("utf-8")
        updated_at.encode("utf-8")
        _parse_ts(created_at)
        _parse_ts(updated_at)
    except (ValueError, OverflowError, UnicodeEncodeError) as exc:
        raise WorkingStoreError("store_unavailable") from exc

    return _NodeState(
        seq=parsed_seq,
        id=valid_id,
        type=valid_type,
        text=valid_text,
        status=valid_status,
        parents=parents,
        source=sources,
        removed=is_removed,
        created_at=created_at,
        updated_at=updated_at,
    )


class SqliteWorkingGraphStore:
    """TOCTOU-hardened SQLite store for per-(app, session_ref) working graphs."""

    def __init__(
        self,
        path: Path | str,
        *,
        vault_root: Path | str | None = None,
        home: Path | None = None,
        max_age_days: int = WORKING_DEFAULT_MAX_AGE_DAYS,
        max_rows: int = WORKING_DEFAULT_MAX_ROWS,
        clock: Callable[[], datetime] | None = None,
        before_connect_hook: Callable[[], None] | None = None,
        before_commit_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        self.path = Path(path)
        self.vault_root = Path(vault_root) if vault_root is not None else None
        self.home = home
        self.max_age_days = _normalize_max_age_days(max_age_days)
        self.max_rows = _normalize_max_rows(max_rows)
        self.clock: Callable[[], datetime] = (
            clock if clock is not None else lambda: datetime.now(UTC)
        )
        #: Test-only seam between fd verification and sqlite3.connect (TOCTOU testing).
        self.before_connect_hook = before_connect_hook
        #: Test-only seam immediately before transaction commit (atomicity testing).
        self.before_commit_hook = before_commit_hook

    # --- path / fd security helpers ------------------------------------------

    def _vault_dev_ino_and_ancestors(
        self,
    ) -> tuple[tuple[int, int], set[tuple[int, int]]] | None:
        """Return ``(vault_id, strict_ancestor_ids)`` when ``self.vault_root`` exists."""

        if self.vault_root is None:
            return None
        try:
            vault_st = os.stat(self.vault_root)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        vault_id = (vault_st.st_dev, vault_st.st_ino)
        ancestors: set[tuple[int, int]] = set()
        try:
            resolved = self.vault_root.expanduser().resolve()
            for anc in resolved.parents:
                try:
                    a_st = os.stat(anc)
                except OSError:
                    break
                a_id = (a_st.st_dev, a_st.st_ino)
                if a_id != vault_id:
                    ancestors.add(a_id)
        except OSError:
            pass
        return vault_id, ancestors

    def _assert_dir_fd_outside_vault(self, dir_fd: int) -> None:
        """Verify ``dir_fd`` and its ancestor chain are distinct from ``vault_root`` by (dev, ino).

        Defeats case-insensitive filesystem aliases (e.g. ``WORKING`` vs ``working``),
        bind mounts, and symlinked prefixes before any ``mkdir`` or ``fchmod`` runs (C2).
        """

        vault_info = self._vault_dev_ino_and_ancestors()
        if vault_info is None:
            return
        vault_id, vault_ancestors = vault_info
        try:
            cur_st = os.fstat(dir_fd)
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        cur_id = (cur_st.st_dev, cur_st.st_ino)
        if cur_id == vault_id:
            raise WorkingStoreError("store_unavailable")
        if cur_id in vault_ancestors:
            return

        # Walk up via opened directory descriptors ("..") until we either:
        # - hit vault_id -> reject (dir_fd is inside vault_root),
        # - hit a strict ancestor of vault_root -> proven disjoint (directory tree),
        # - or reach filesystem root.
        walk_fd: int | None = None
        dir_flags = os.O_RDONLY | _O_DIRECTORY
        try:
            step_fd = dir_fd
            while True:
                p_st = os.stat("..", dir_fd=step_fd)
                p_id = (p_st.st_dev, p_st.st_ino)
                if p_id == vault_id:
                    raise WorkingStoreError("store_unavailable")
                if p_id == cur_id or p_id in vault_ancestors:
                    break
                cur_id = p_id
                next_fd = os.open("..", dir_flags, dir_fd=step_fd)
                if walk_fd is not None:
                    os.close(walk_fd)
                walk_fd = next_fd
                step_fd = walk_fd
        except WorkingStoreError:
            raise
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        finally:
            if walk_fd is not None:
                os.close(walk_fd)

    def _assert_outside_vault(self) -> None:
        if self.vault_root is None:
            return
        try:
            vault_abs = self.vault_root.expanduser().absolute()
            vault_resolved = vault_abs.resolve()
            store_parent_abs = self.path.parent.expanduser().absolute()
            base_home = (
                (self.home if self.home is not None else Path.home()).expanduser().absolute()
            )
            try:
                rel = store_parent_abs.relative_to(base_home)
                resolved_parent = base_home.resolve() / rel
            except ValueError:
                resolved_parent = store_parent_abs.parent.resolve() / store_parent_abs.name
            fully_resolved_parent = store_parent_abs.resolve()
            for candidate, target in (
                (store_parent_abs, vault_abs),
                (resolved_parent, vault_resolved),
                (fully_resolved_parent, vault_resolved),
            ):
                if candidate == target or target in candidate.parents:
                    raise WorkingStoreError("store_unavailable")

            # Also check every existing ancestor of store_parent_abs by (st_dev, st_ino)
            # to catch case-insensitive filesystem aliases before any mkdir/chmod occurs.
            vault_info = self._vault_dev_ino_and_ancestors()
            if vault_info is not None:
                vault_id, _ = vault_info
                for anc in (store_parent_abs, *store_parent_abs.parents):
                    try:
                        st = os.stat(anc)
                    except OSError:
                        continue
                    if (st.st_dev, st.st_ino) == vault_id:
                        raise WorkingStoreError("store_unavailable")
        except WorkingStoreError:
            raise
        except (OSError, RuntimeError) as exc:
            raise WorkingStoreError("store_unavailable") from exc

    def _open_working_dir_fd(self, *, create: bool) -> int | None:
        """Open ``self.path.parent`` safely without following symlinks in memfw's sub-tree.

        Returns ``None`` on ``create=False`` when the directory does not yet exist.
        Raises ``WorkingStoreError("store_unavailable")`` if any memfw directory segment
        is a symlink or non-directory.
        """

        self._assert_outside_vault()
        target_dir = self.path.parent
        base_home = self.home if self.home is not None else Path.home()
        rel_parts: tuple[str, ...] | None = None
        try:
            rel = target_dir.relative_to(base_home)
            rel_parts = rel.parts
        except ValueError:
            rel_parts = None

        if rel_parts is not None and rel_parts:
            return self._walk_dir_fd(base_home, rel_parts, create=create)
        # Fallback when store path is placed directly in a custom directory.
        return self._open_leaf_dir_fd(target_dir, create=create)

    def _walk_dir_fd(self, base: Path, parts: tuple[str, ...], *, create: bool) -> int | None:
        dir_flags = os.O_RDONLY | _O_DIRECTORY
        nofollow_flags = dir_flags | _O_NOFOLLOW
        try:
            cur_fd = os.open(base, dir_flags)
        except FileNotFoundError:
            if not create:
                return None
            try:
                base.mkdir(parents=True, exist_ok=True, mode=0o700)
                cur_fd = os.open(base, dir_flags)
            except OSError as exc:
                raise WorkingStoreError("store_unavailable") from exc
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc

        for idx, part in enumerate(parts):
            is_leaf = idx == len(parts) - 1
            try:
                self._assert_dir_fd_outside_vault(cur_fd)
            except WorkingStoreError:
                os.close(cur_fd)
                raise
            try:
                next_fd = os.open(part, nofollow_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    os.close(cur_fd)
                    return None
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                except OSError as exc:
                    os.close(cur_fd)
                    raise WorkingStoreError("store_unavailable") from exc
                try:
                    next_fd = os.open(part, nofollow_flags, dir_fd=cur_fd)
                except OSError as exc:
                    os.close(cur_fd)
                    raise WorkingStoreError("store_unavailable") from exc
            except OSError as exc:
                os.close(cur_fd)
                raise WorkingStoreError("store_unavailable") from exc
            os.close(cur_fd)
            cur_fd = next_fd
            try:
                self._assert_dir_fd_outside_vault(cur_fd)
            except WorkingStoreError:
                os.close(cur_fd)
                raise
            if is_leaf and create:
                try:
                    self._tighten_dir_fd(cur_fd)
                except WorkingStoreError:
                    os.close(cur_fd)
                    raise
        return cur_fd

    def _open_leaf_dir_fd(self, directory: Path, *, create: bool) -> int | None:
        flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
        try:
            dir_fd = os.open(directory, flags)
        except FileNotFoundError:
            if not create:
                return None
            try:
                self._assert_outside_vault()
                directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.mkdir(directory, 0o700)
            except FileExistsError:
                pass
            except OSError as exc:
                raise WorkingStoreError("store_unavailable") from exc
            try:
                dir_fd = os.open(directory, flags)
            except OSError as exc:
                raise WorkingStoreError("store_unavailable") from exc
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        try:
            self._assert_dir_fd_outside_vault(dir_fd)
            if create:
                self._tighten_dir_fd(dir_fd)
        except WorkingStoreError:
            os.close(dir_fd)
            raise
        return dir_fd

    @staticmethod
    def _tighten_dir_fd(dir_fd: int) -> None:
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise WorkingStoreError("store_unavailable")
            getuid = getattr(os, "getuid", None)
            if stat.S_IMODE(info.st_mode) != 0o700 and (getuid is None or info.st_uid == getuid()):
                os.fchmod(dir_fd, 0o700)
        except WorkingStoreError:
            raise
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc

    @staticmethod
    def _check_sidecars(dir_fd: int, filename: str, *, allow_wal: bool = False) -> bool:
        """Validate existing sidecars and report whether WAL artifacts are present."""

        has_wal_sidecars = False
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                st = os.stat(f"{filename}{suffix}", dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise WorkingStoreError("store_unavailable") from exc
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise WorkingStoreError("store_unavailable")
            getuid = getattr(os, "getuid", None)
            if getuid is not None and (st.st_uid != getuid() or (st.st_mode & 0o077) != 0):
                raise WorkingStoreError("store_unavailable")
            if suffix != "-journal":
                if not allow_wal:
                    raise WorkingStoreError("store_unavailable")
                has_wal_sidecars = True
        return has_wal_sidecars

    @staticmethod
    def _has_journal_sidecar(dir_fd: int, filename: str) -> bool:
        try:
            os.stat(f"{filename}-journal", dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        return True

    @staticmethod
    def _is_hot_journal_error(exc: sqlite3.OperationalError) -> bool:
        return (
            getattr(exc, "sqlite_errorcode", None) == _SQLITE_READONLY_ROLLBACK
            or getattr(exc, "sqlite_errorname", "") == "SQLITE_READONLY_ROLLBACK"
        )

    @staticmethod
    def _verify_meta_rows(conn: sqlite3.Connection) -> None:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('kind', 'schema_version')"
            ).fetchall()
        )
        if rows.get("kind") != META_KIND or rows.get("schema_version") != str(SCHEMA_VERSION):
            raise WorkingStoreError("store_unavailable")

    @staticmethod
    def _verify_existing_file_stat(
        st: os.stat_result, *, allow_owner_readonly: bool = False
    ) -> None:
        """Require a regular, single-link, owner-private database file.

        Writes require mode 0600. Reads also accept 0400, so a read-only
        entry can open the store without chmod or a sidecar create.
        """

        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise WorkingStoreError("store_unavailable")
        mode = stat.S_IMODE(st.st_mode)
        allowed = (0o600, 0o400) if allow_owner_readonly else (0o600,)
        getuid = getattr(os, "getuid", None)
        if getuid is not None and (st.st_uid != getuid() or mode not in allowed):
            raise WorkingStoreError("store_unavailable")

    def _verify_same_regular_file(
        self,
        dir_fd: int,
        filename: str,
        expected_id: tuple[int, int],
        *,
        allow_wal: bool = False,
        allow_owner_readonly: bool = False,
    ) -> bool:
        """Re-walk parent dir and verify ``filename`` + sidecars have not been swapped."""

        fresh_dir_fd = self._open_working_dir_fd(create=False)
        if fresh_dir_fd is None:
            raise WorkingStoreError("store_unavailable")
        try:
            orig_dir_st = os.fstat(dir_fd)
            fresh_dir_st = os.fstat(fresh_dir_fd)
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        finally:
            os.close(fresh_dir_fd)
        if (orig_dir_st.st_dev, orig_dir_st.st_ino) != (fresh_dir_st.st_dev, fresh_dir_st.st_ino):
            raise WorkingStoreError("store_unavailable")

        try:
            st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        self._verify_existing_file_stat(st, allow_owner_readonly=allow_owner_readonly)
        if (st.st_dev, st.st_ino) != expected_id:
            raise WorkingStoreError("store_unavailable")
        return self._check_sidecars(dir_fd, filename, allow_wal=allow_wal)

    def _probe_header_legacy_delete_subprocess(
        self, dir_fd: int, filename: str, expected_id: tuple[int, int]
    ) -> None:
        """Read the 100-byte SQLite header in a short-lived child process (O(1) memory).

        Used only on the rare hot-journal recovery path before opening ``mode=rw``.
        Opening and closing the database file in a child process never disturbs POSIX
        ``fcntl`` locks held by SQLite connections in the parent process (C1/N7/N8).
        """

        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-S", "-c", _HEADER_PROBE_SCRIPT, str(dir_fd), filename],
                pass_fds=(dir_fd,),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_connect_timeout(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkingStoreError("store_unavailable") from exc
        if proc.returncode != 0:
            raise WorkingStoreError("store_unavailable")
        parts = proc.stdout.split()
        if len(parts) != 3:
            raise WorkingStoreError("store_unavailable")
        try:
            dev = int(parts[0])
            ino = int(parts[1])
            hdr = bytes.fromhex(parts[2])
        except ValueError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        if (
            (dev, ino) != expected_id
            or len(hdr) != _SQLITE_HEADER_SIZE
            or hdr[: len(_SQLITE_HEADER)] != _SQLITE_HEADER
            or hdr[18] != _SQLITE_LEGACY_FORMAT_VERSION
            or hdr[19] != _SQLITE_LEGACY_FORMAT_VERSION
        ):
            raise WorkingStoreError("store_unavailable")

    def _stat_and_verify_existing_db(
        self,
        dir_fd: int,
        filename: str,
        *,
        allow_wal: bool = False,
        allow_owner_readonly: bool = False,
    ) -> tuple[int, int] | None:
        """Inspect existing ``filename`` via ``fstatat`` and sidecar checks (O(1) memory).

        Never calls ``os.open``/``os.close`` on the database inode so in-process SQLite
        POSIX ``fcntl`` locks are never disturbed (C1). SQLite format and schema
        validation happen when selecting the read connection.
        Returns ``None`` if the file does not exist.
        """

        try:
            st = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc

        self._verify_existing_file_stat(st, allow_owner_readonly=allow_owner_readonly)
        if st.st_size < _SQLITE_HEADER_SIZE:
            raise WorkingStoreError("store_unavailable")
        file_id = (st.st_dev, st.st_ino)
        self._check_sidecars(dir_fd, filename, allow_wal=allow_wal)
        return file_id

    def _verify_meta_kind_ro(
        self,
        dir_fd: int,
        filename: str,
        expected_id: tuple[int, int],
        *,
        allow_hot_journal: bool = False,
    ) -> None:
        """Verify ``meta.kind == 'working'`` read-only via ``mode=ro&nolock=1``.

        ``mode=ro&nolock=1`` refuses WAL-mode databases without creating ``-wal`` or
        ``-shm`` sidecars and refuses hot-journal writes, while using the default Unix
        VFS so in-process SQLite POSIX ``fcntl`` locks remain intact (C1/N3/N7).

        When ``allow_hot_journal`` is True (write paths only) and SQLite reports
        ``SQLITE_READONLY_ROLLBACK`` with a verified ``-journal`` sidecar present,
        verify the 100-byte legacy DELETE header in a child process and inspect
        ``meta`` via ``mode=ro&immutable=1`` before permitting ``mode=rw`` rollback (N8).
        """

        uri = f"{self.path.absolute().as_uri()}?mode=ro&nolock=1"
        self._verify_same_regular_file(dir_fd, filename, expected_id)
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=_connect_timeout())) as conn:
                self._verify_same_regular_file(dir_fd, filename, expected_id)
                self._verify_meta_rows(conn)
            return
        except sqlite3.OperationalError as exc:
            if not (
                allow_hot_journal
                and self._is_hot_journal_error(exc)
                and self._has_journal_sidecar(dir_fd, filename)
            ):
                raise WorkingStoreError("store_unavailable") from exc
        except (sqlite3.Error, OSError, WorkingStoreError) as exc:
            raise WorkingStoreError("store_unavailable") from exc

        # Hot-journal recovery pre-check on write paths only (N8):
        # prove the DB is legacy DELETE (1, 1) and kind == 'working' before mode=rw.
        self._verify_same_regular_file(dir_fd, filename, expected_id)
        self._probe_header_legacy_delete_subprocess(dir_fd, filename, expected_id)
        imm_uri = f"{self.path.absolute().as_uri()}?mode=ro&immutable=1"
        try:
            with closing(sqlite3.connect(imm_uri, uri=True, timeout=_connect_timeout())) as conn:
                self._verify_same_regular_file(dir_fd, filename, expected_id)
                self._verify_meta_rows(conn)
        except (sqlite3.Error, OSError, WorkingStoreError) as exc:
            raise WorkingStoreError("store_unavailable") from exc

    def _initialize_new_store(self, dir_fd: int, filename: str) -> tuple[int, int]:
        """Build the 0600 SQLite store privately, then exclusively publish it."""

        tmp_name = f".tmp-working-{os.getpid()}-{secrets.token_hex(8)}.sqlite3"
        tmp_path = self.path.parent / tmp_name
        tmp_fd: int | None = None
        temp_id: tuple[int, int] | None = None
        try:
            tmp_fd = os.open(
                tmp_name,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | _O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            temp_stat = os.fstat(tmp_fd)
            temp_id = (temp_stat.st_dev, temp_stat.st_ino)
            os.fchmod(tmp_fd, 0o600)
            os.close(tmp_fd)
            tmp_fd = None

            self._verify_same_regular_file(dir_fd, tmp_name, temp_id)
            tmp_uri = f"{tmp_path.absolute().as_uri()}?mode=rw"
            with closing(sqlite3.connect(tmp_uri, uri=True, timeout=_connect_timeout())) as conn:
                self._verify_same_regular_file(dir_fd, tmp_name, temp_id)
                conn.execute("PRAGMA journal_mode = DELETE")
                with conn:
                    for stmt in _SCHEMA:
                        conn.execute(stmt)
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('kind', ?)",
                        (META_KIND,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
            with _dir_lock(dir_fd, exclusive=True):
                _reap_orphan_temps(dir_fd)
                self._verify_same_regular_file(dir_fd, tmp_name, temp_id)
                try:
                    _publish_new_store(dir_fd, tmp_name, filename)
                except FileExistsError:
                    # A concurrent initializer may have published its database.
                    pass
                else:
                    self._verify_same_regular_file(dir_fd, filename, temp_id)
        except (sqlite3.Error, OSError) as exc:
            raise WorkingStoreError("store_unavailable") from exc
        finally:
            if tmp_fd is not None:
                os.close(tmp_fd)
            if temp_id is not None:
                for suffix in ("", "-journal", "-wal", "-shm"):
                    try:
                        os.unlink(f"{tmp_name}{suffix}", dir_fd=dir_fd)
                    except OSError:
                        pass

        with _dir_lock(dir_fd, exclusive=False):
            file_id = self._stat_and_verify_existing_db(dir_fd, filename)
        if file_id is None:
            raise WorkingStoreError("store_unavailable")
        return file_id

    @contextmanager
    def _read_connection(
        self, dir_fd: int, file_id: tuple[int, int]
    ) -> Iterator[sqlite3.Connection]:
        filename = self.path.name
        if self.before_connect_hook is not None:
            self.before_connect_hook()
        with _dir_lock(dir_fd, exclusive=False), ExitStack() as stack:
            use_snapshot = self._verify_same_regular_file(
                dir_fd,
                filename,
                file_id,
                allow_wal=True,
                allow_owner_readonly=True,
            )
            try:
                if not use_snapshot:
                    # The default rollback-mode VFS streams queries. nolock
                    # also prevents any WAL sidecar opens if the mode changed.
                    uri = f"{self.path.absolute().as_uri()}?mode=ro&nolock=1"
                    try:
                        conn = stack.enter_context(
                            closing(sqlite3.connect(uri, uri=True, timeout=_connect_timeout()))
                        )
                        use_snapshot = self._verify_same_regular_file(
                            dir_fd,
                            filename,
                            file_id,
                            allow_wal=True,
                            allow_owner_readonly=True,
                        )
                        if not use_snapshot:
                            self._verify_meta_rows(conn)
                    except sqlite3.OperationalError as exc:
                        code = getattr(exc, "sqlite_errorcode", None)
                        if code not in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY):
                            raise
                        # Checkpointed WAL, or a directory that forbids sidecars.
                        use_snapshot = True
                if use_snapshot:
                    conn, _info = open_sqlite_snapshot(
                        Path(filename),
                        dir_fd=dir_fd,
                        expected_id=file_id,
                        timeout=_connect_timeout(),
                    )
                    stack.enter_context(closing(conn))
                    self._verify_same_regular_file(
                        dir_fd,
                        filename,
                        file_id,
                        allow_wal=True,
                        allow_owner_readonly=True,
                    )
                    self._verify_meta_rows(conn)
                yield conn
            except SqliteSnapshotTimeoutError as exc:
                raise WorkingTimeoutError() from exc
            except (sqlite3.Error, OSError) as exc:
                raise WorkingStoreError("store_unavailable") from exc

    # --- public API ----------------------------------------------------------

    def read(
        self,
        *,
        app: str,
        session_ref: object,
        include_removed: object = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Read nodes for ``(app, session_ref)`` in creation order. Never creates files."""

        token = _begin_deadline(deadline)
        try:
            return self._read_body(
                app=app, session_ref=session_ref, include_removed=include_removed
            )
        finally:
            _io_deadline.reset(token)

    def _read_body(
        self,
        *,
        app: str,
        session_ref: object,
        include_removed: object = False,
    ) -> dict[str, Any]:

        norm_app = validate_app_identity(app)
        ref = validate_session_ref(session_ref)
        show_removed = validate_include_removed(include_removed)

        try:
            dir_fd = self._open_working_dir_fd(create=False)
            if dir_fd is None:
                return {
                    "session_ref": ref,
                    "nodes": [],
                    "visible_nodes": 0,
                    "removed_nodes": 0,
                }
            try:
                with _dir_lock(dir_fd, exclusive=False):
                    file_id = self._stat_and_verify_existing_db(
                        dir_fd,
                        self.path.name,
                        allow_wal=True,
                        allow_owner_readonly=True,
                    )
                if file_id is None:
                    return {
                        "session_ref": ref,
                        "nodes": [],
                        "visible_nodes": 0,
                        "removed_nodes": 0,
                    }
                with self._read_connection(dir_fd, file_id) as conn:
                    rows = conn.execute(
                        "SELECT id, type, text, status, parents_json, source_json,"
                        " removed, created_at, updated_at"
                        " FROM nodes WHERE app = ? AND session_ref = ? ORDER BY seq ASC",
                        (norm_app, ref),
                    ).fetchall()
            finally:
                os.close(dir_fd)
        except WorkingStoreError:
            raise
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc

        nodes_out: list[dict[str, Any]] = []
        visible_count = 0
        removed_count = 0
        for (
            node_id,
            node_type,
            text,
            status,
            parents_json,
            source_json,
            removed_int,
            created_at,
            updated_at,
        ) in rows:
            state = _decode_node_row(
                seq=None,
                node_id=node_id,
                node_type=node_type,
                text=text,
                status=status,
                parents_json=parents_json,
                source_json=source_json,
                removed_int=removed_int,
                created_at=created_at,
                updated_at=updated_at,
            )
            if state.removed:
                removed_count += 1
            else:
                visible_count += 1
            if state.removed and not show_removed:
                continue
            entry: dict[str, Any] = {
                "id": state.id,
                "type": state.type,
                "text": state.text,
                "status": state.status,
                "parents": list(state.parents),
                "source": list(state.source),
                "created_at": state.created_at,
                "updated_at": state.updated_at,
            }
            if show_removed:
                entry["removed"] = state.removed
            nodes_out.append(entry)

        return {
            "session_ref": ref,
            "nodes": nodes_out,
            "visible_nodes": visible_count,
            "removed_nodes": removed_count,
        }

    def read_for_context(
        self, *, app: str, session_ref: str, deadline: float | None = None
    ) -> list[dict[str, Any]]:
        """Read visible nodes for context/closing without creating any files."""

        token = _begin_deadline(deadline)
        try:
            return self._read_for_context_body(app=app, session_ref=session_ref)
        finally:
            _io_deadline.reset(token)

    def _read_for_context_body(self, *, app: str, session_ref: str) -> list[dict[str, Any]]:
        """Read visible nodes for context/closing without creating any files.

        Always validates store integrity (symlink, file identity, SQLite header,
        ``meta.kind``) before short-circuiting on invalid ``app`` / ``session_ref``
        so tampered or unreadable stores surface as ``WorkingStoreError``.
        """

        try:
            dir_fd = self._open_working_dir_fd(create=False)
            if dir_fd is None:
                return []
            try:
                with _dir_lock(dir_fd, exclusive=False):
                    file_id = self._stat_and_verify_existing_db(
                        dir_fd,
                        self.path.name,
                        allow_wal=True,
                        allow_owner_readonly=True,
                    )
                if file_id is None:
                    return []
                with self._read_connection(dir_fd, file_id) as conn:
                    try:
                        norm_app = validate_app_identity(app)
                        ref = validate_session_ref(session_ref)
                    except WorkingRequestError:
                        return []
                    rows = conn.execute(
                        "SELECT id, type, text, status, parents_json, source_json,"
                        " removed, created_at, updated_at"
                        " FROM nodes"
                        " WHERE app = ? AND session_ref = ?"
                        " ORDER BY seq ASC",
                        (norm_app, ref),
                    ).fetchall()
            finally:
                os.close(dir_fd)
        except WorkingStoreError:
            raise
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc

        nodes_out: list[dict[str, Any]] = []
        for (
            node_id,
            node_type,
            text,
            status,
            parents_json,
            source_json,
            removed_int,
            created_at,
            updated_at,
        ) in rows:
            state = _decode_node_row(
                seq=None,
                node_id=node_id,
                node_type=node_type,
                text=text,
                status=status,
                parents_json=parents_json,
                source_json=source_json,
                removed_int=removed_int,
                created_at=created_at,
                updated_at=updated_at,
            )
            if state.removed:
                continue
            nodes_out.append(
                {
                    "id": state.id,
                    "type": state.type,
                    "text": state.text,
                    "status": state.status,
                    "parents": list(state.parents),
                    "source": list(state.source),
                    "created_at": state.created_at,
                    "updated_at": state.updated_at,
                }
            )
        return nodes_out

    def update(
        self,
        *,
        app: str,
        session_ref: object,
        ops: object,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Execute ``ops`` sequentially in one transaction with retention pruning."""

        token = _begin_deadline(deadline)
        try:
            return self._update_body(app=app, session_ref=session_ref, ops=ops)
        finally:
            _io_deadline.reset(token)

    def _update_body(
        self,
        *,
        app: str,
        session_ref: object,
        ops: object,
    ) -> dict[str, Any]:

        norm_app = validate_app_identity(app)
        ref = validate_session_ref(session_ref)
        op_list = validate_ops_container(ops)

        try:
            dir_fd = self._open_working_dir_fd(create=True)
            assert dir_fd is not None
            try:
                with _dir_lock(dir_fd, exclusive=False):
                    file_id = self._stat_and_verify_existing_db(dir_fd, self.path.name)
                if file_id is None:
                    file_id = self._initialize_new_store(dir_fd, self.path.name)
                if self.before_connect_hook is not None:
                    self.before_connect_hook()
                with _dir_lock(dir_fd, exclusive=False):
                    self._verify_meta_kind_ro(
                        dir_fd, self.path.name, file_id, allow_hot_journal=True
                    )

                if self.before_connect_hook is not None:
                    self.before_connect_hook()
                # SQLite can spill dirty pages before COMMIT. Keep readers and
                # other local writers out through any rollback and connection close.
                with _dir_lock(dir_fd, exclusive=True):
                    _reap_orphan_temps(dir_fd)
                    return self._execute_update_tx(
                        dir_fd=dir_fd,
                        file_id=file_id,
                        app=norm_app,
                        session_ref=ref,
                        op_list=op_list,
                    )
            finally:
                os.close(dir_fd)
        except (WorkingRequestError, WorkingStoreError):
            raise
        except OSError as exc:
            raise WorkingStoreError("store_unavailable") from exc

    def _execute_update_tx(
        self,
        *,
        dir_fd: int,
        file_id: tuple[int, int],
        app: str,
        session_ref: str,
        op_list: list[Any],
    ) -> dict[str, Any]:
        self._verify_meta_kind_ro(dir_fd, self.path.name, file_id, allow_hot_journal=True)
        uri = f"{self.path.absolute().as_uri()}?mode=rw"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=_connect_timeout(), isolation_level=None)
        except sqlite3.Error as exc:
            raise WorkingStoreError("store_unavailable") from exc

        try:
            self._verify_same_regular_file(dir_fd, self.path.name, file_id)
            conn.execute("PRAGMA cache_size = -65536")
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._verify_meta_rows(conn)

                # Sample retention/write clock AFTER acquiring the write lock so
                # lock-wait ordering never moves a session's watermark backward (I7).
                moment = _to_utc(self.clock())
                now_iso = _format_ts(moment)
                now_epoch = moment.timestamp()
                age_delta = timedelta(days=self.max_age_days)
                cutoff_dt = _UTC_MIN if (moment - _UTC_MIN) <= age_delta else (moment - age_delta)
                cutoff_epoch = cutoff_dt.timestamp()

                rows = conn.execute(
                    "SELECT seq, id, type, text, status, parents_json, source_json,"
                    " removed, created_at, updated_at"
                    " FROM nodes WHERE app = ? AND session_ref = ? ORDER BY seq ASC",
                    (app, session_ref),
                ).fetchall()
                nodes: dict[str, _NodeState] = {}
                for (
                    seq,
                    node_id,
                    node_type,
                    text,
                    status,
                    parents_json,
                    source_json,
                    removed_int,
                    created_at,
                    updated_at,
                ) in rows:
                    state = _decode_node_row(
                        seq=seq,
                        node_id=node_id,
                        node_type=node_type,
                        text=text,
                        status=status,
                        parents_json=parents_json,
                        source_json=source_json,
                        removed_int=removed_int,
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    nodes[state.id] = state

                results: list[dict[str, Any]] = []
                any_succeeded = False
                for index, raw_op in enumerate(op_list):
                    err = self._apply_op(raw_op, nodes, moment)
                    if err is None:
                        any_succeeded = True
                        results.append({"index": index, "ok": True})
                    else:
                        results.append({"index": index, "ok": False, "error": err})

                for state in nodes.values():
                    if state.is_new:
                        conn.execute(
                            "INSERT INTO nodes (app, session_ref, id, type, text, status,"
                            " parents_json, source_json, removed, created_at, updated_at)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                app,
                                session_ref,
                                state.id,
                                state.type,
                                state.text,
                                state.status,
                                json.dumps(state.parents, ensure_ascii=False),
                                json.dumps(state.source, ensure_ascii=False),
                                1 if state.removed else 0,
                                state.created_at,
                                state.updated_at,
                            ),
                        )
                    elif state.dirty:
                        conn.execute(
                            "UPDATE nodes SET type = ?, text = ?, status = ?,"
                            " parents_json = ?, source_json = ?, removed = ?, updated_at = ?"
                            " WHERE app = ? AND session_ref = ? AND id = ?",
                            (
                                state.type,
                                state.text,
                                state.status,
                                json.dumps(state.parents, ensure_ascii=False),
                                json.dumps(state.source, ensure_ascii=False),
                                1 if state.removed else 0,
                                state.updated_at,
                                app,
                                session_ref,
                                state.id,
                            ),
                        )

                if any_succeeded:
                    conn.execute(
                        "INSERT INTO sessions"
                        " (app, session_ref, last_written_at, last_written_epoch)"
                        " VALUES (?, ?, ?, ?)"
                        " ON CONFLICT(app, session_ref) DO UPDATE SET"
                        " last_written_at = CASE"
                        "   WHEN excluded.last_written_epoch > sessions.last_written_epoch"
                        "   THEN excluded.last_written_at"
                        "   ELSE sessions.last_written_at"
                        " END,"
                        " last_written_epoch = MAX("
                        "   sessions.last_written_epoch, excluded.last_written_epoch"
                        " )",
                        (app, session_ref, now_iso, now_epoch),
                    )

                self._prune_in_tx(conn, app, session_ref, cutoff_epoch)
                remaining_rows = int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
                if remaining_rows > self.max_rows:
                    raise WorkingRequestError("working_total_limit")
                self._verify_same_regular_file(dir_fd, self.path.name, file_id)
                if self.before_commit_hook is not None:
                    self.before_commit_hook(conn)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except (sqlite3.Error, OSError):
                    pass
                raise
        except (WorkingRequestError, WorkingStoreError):
            raise
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
            raise WorkingStoreError("store_unavailable") from exc
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

        visible_nodes = sum(1 for state in nodes.values() if not state.removed)
        return {"results": results, "visible_nodes": visible_nodes}

    def _prune_in_tx(
        self,
        conn: sqlite3.Connection,
        current_app: str,
        current_session_ref: str,
        cutoff_epoch: float,
    ) -> None:
        expired = conn.execute(
            "SELECT app, session_ref FROM sessions"
            " WHERE last_written_epoch < ? AND NOT (app = ? AND session_ref = ?)",
            (cutoff_epoch, current_app, current_session_ref),
        ).fetchall()
        for old_app, old_ref in expired:
            conn.execute(
                "DELETE FROM nodes WHERE app = ? AND session_ref = ?",
                (old_app, old_ref),
            )
            conn.execute(
                "DELETE FROM sessions WHERE app = ? AND session_ref = ?",
                (old_app, old_ref),
            )

        total_rows = int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
        while total_rows > self.max_rows:
            victim = conn.execute(
                "SELECT app, session_ref FROM sessions"
                " WHERE NOT (app = ? AND session_ref = ?)"
                " ORDER BY last_written_epoch ASC, app ASC, session_ref ASC LIMIT 1",
                (current_app, current_session_ref),
            ).fetchone()
            if victim is None:
                break
            old_app, old_ref = victim
            deleted = conn.execute(
                "DELETE FROM nodes WHERE app = ? AND session_ref = ?",
                (old_app, old_ref),
            ).rowcount
            conn.execute(
                "DELETE FROM sessions WHERE app = ? AND session_ref = ?",
                (old_app, old_ref),
            )
            total_rows -= max(0, int(deleted))

    # --- per-op validation & execution ---------------------------------------

    def _apply_op(
        self,
        raw_op: Any,
        nodes: dict[str, _NodeState],
        moment: datetime,
    ) -> str | None:
        if not isinstance(raw_op, dict):
            return "invalid_op"
        kind = raw_op.get("op")
        if kind == "add":
            return self._op_add(raw_op, nodes, moment)
        if kind == "edit":
            return self._op_edit(raw_op, nodes, moment)
        if kind == "link":
            return self._op_link(raw_op, nodes, moment)
        if kind == "remove":
            return self._op_remove(raw_op, nodes, moment)
        return "invalid_op"

    def _op_add(
        self,
        op: dict[str, Any],
        nodes: dict[str, _NodeState],
        moment: datetime,
    ) -> str | None:
        node_id = _validate_node_id(op.get("id"))
        if node_id is None:
            return "invalid_id"
        if node_id in nodes:
            return "duplicate_id"

        node_type = _validate_node_type(op.get("type"))
        if node_type is None:
            return "invalid_type"

        text, text_err = _validate_text(op.get("text"))
        if text_err is not None or text is None:
            return text_err or "invalid_text"

        if "status" in op:
            status = _validate_status(op.get("status"))
            if status is None:
                return "invalid_status"
        else:
            status = "open"

        if "source" in op:
            sources, src_err = _validate_sources(op.get("source"))
            if src_err is not None or sources is None:
                return src_err or "invalid_source"
        else:
            sources = []

        parents: list[str] = []
        if "parents" in op:
            raw_parents = op.get("parents")
            if type(raw_parents) is not list:
                return "invalid_op"
            if len(raw_parents) > MAX_PARENTS:
                return "too_many_parents"
            seen: set[str] = set()
            for raw_pid in raw_parents:
                pid = _validate_node_id(raw_pid)
                if pid is None:
                    return "invalid_id"
                parent = nodes.get(pid)
                if parent is None:
                    return "not_found"
                if parent.removed:
                    return "removed"
                if pid not in seen:
                    seen.add(pid)
                    parents.append(pid)

        visible_count = sum(1 for state in nodes.values() if not state.removed)
        if visible_count >= MAX_VISIBLE_NODES:
            return "node_limit"

        if node_type == "answer" and any(
            not state.removed and state.type == "answer" for state in nodes.values()
        ):
            return "answer_exists"

        ts = _format_ts(moment)
        nodes[node_id] = _NodeState(
            seq=None,
            id=node_id,
            type=node_type,
            text=text,
            status=status,
            parents=parents,
            source=sources,
            removed=False,
            created_at=ts,
            updated_at=ts,
            dirty=True,
            is_new=True,
        )
        return None

    def _op_edit(
        self,
        op: dict[str, Any],
        nodes: dict[str, _NodeState],
        moment: datetime,
    ) -> str | None:
        node_id = _validate_node_id(op.get("id"))
        if node_id is None:
            return "invalid_id"
        target = nodes.get(node_id)
        if target is None:
            return "not_found"
        if target.removed:
            return "removed"

        new_text = target.text
        new_type = target.type
        new_status = target.status
        new_source = target.source

        if "text" in op:
            text, text_err = _validate_text(op.get("text"))
            if text_err is not None or text is None:
                return text_err or "invalid_text"
            new_text = text

        if "type" in op:
            node_type = _validate_node_type(op.get("type"))
            if node_type is None:
                return "invalid_type"
            if node_type == "answer" and target.type != "answer":
                if any(
                    not state.removed and state.type == "answer" and state.id != node_id
                    for state in nodes.values()
                ):
                    return "answer_exists"
            new_type = node_type

        if "status" in op:
            status = _validate_status(op.get("status"))
            if status is None:
                return "invalid_status"
            new_status = status

        if "source" in op:
            sources, src_err = _validate_sources(op.get("source"))
            if src_err is not None or sources is None:
                return src_err or "invalid_source"
            new_source = sources

        updated_at = _next_updated_ts(moment, target.updated_at)
        if updated_at is None:
            return "timestamp_exhausted"
        target.text = new_text
        target.type = new_type
        target.status = new_status
        target.source = new_source
        target.updated_at = updated_at
        target.dirty = True
        return None

    def _op_link(
        self,
        op: dict[str, Any],
        nodes: dict[str, _NodeState],
        moment: datetime,
    ) -> str | None:
        node_id = _validate_node_id(op.get("id"))
        if node_id is None:
            return "invalid_id"
        target = nodes.get(node_id)
        if target is None:
            return "not_found"
        if target.removed:
            return "removed"

        raw_parents = op.get("parents")
        if type(raw_parents) is not list:
            return "invalid_op"
        if len(raw_parents) > MAX_PARENTS:
            return "too_many_parents"

        to_add: list[str] = []
        for raw_pid in raw_parents:
            pid = _validate_node_id(raw_pid)
            if pid is None:
                return "invalid_id"
            if pid == node_id:
                return "cycle"
            parent = nodes.get(pid)
            if parent is None:
                return "not_found"
            if parent.removed:
                return "removed"
            to_add.append(pid)

        merged = list(dict.fromkeys([*target.parents, *to_add]))
        if len(merged) > MAX_PARENTS:
            return "too_many_parents"
        if _has_cycle(node_id, to_add, nodes):
            return "cycle"

        updated_at = _next_updated_ts(moment, target.updated_at)
        if updated_at is None:
            return "timestamp_exhausted"
        target.parents = merged
        target.updated_at = updated_at
        target.dirty = True
        return None

    def _op_remove(
        self,
        op: dict[str, Any],
        nodes: dict[str, _NodeState],
        moment: datetime,
    ) -> str | None:
        node_id = _validate_node_id(op.get("id"))
        if node_id is None:
            return "invalid_id"
        target = nodes.get(node_id)
        if target is None:
            return "not_found"
        if target.removed:
            return "removed"
        updated_at = _next_updated_ts(moment, target.updated_at)
        if updated_at is None:
            return "timestamp_exhausted"
        target.removed = True
        target.updated_at = updated_at
        target.dirty = True
        return None


__all__ = [
    "META_KIND",
    "SCHEMA_VERSION",
    "SqliteWorkingGraphStore",
    "working_store_path",
]
