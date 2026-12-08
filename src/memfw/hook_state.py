"""Filesystem state for native hooks, scoped to the local hook state directory."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

from memfw.ports.usage import SESSION_REF_RULE, validate_compat_app_name

_COMMANDS = frozenset({"session-start", "closing", "ingest-conversation"})
_REASONS = frozenset(
    {
        "bad_args",
        "no_vault",
        "vault_unreadable",
        "remote_not_allowed",
        "context_unavailable",
        "timeout",
        "context_error",
        "queue_full",
        "internal",
    }
)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
_LOCK = "degraded.lock"
_LOCK_WAIT = 0.05
_TRANSIENT_IO = frozenset(
    {errno.EINTR, errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY, errno.ENOLCK, errno.ESTALE}
)
_DEGRADED = "degraded.jsonl"
_LOG_ROWS = 1000
_LOG_BYTES = 1024 * 1024
_QUEUE = "ingest-queue"
_QUEUE_CAP = 200
_REQUEST_NAME = re.compile(r"[0-9a-f]{16}\.json")
_REQUEST_SCHEMA = "memfw-hook-ingest-request/1"
_REQUEST_BYTES = 1024
_AGENT_CONFIG_ROOTS = frozenset({".agents", ".claude", ".codex", ".gemini"})


class HookFailure(Exception):
    """A hook failure carrying only a public reason token."""

    def __init__(self, reason: str) -> None:
        self.reason = reason if reason in _REASONS else "internal"
        super().__init__(self.reason)


class _LockBusy(Exception):
    """The state lock was still held when the caller's deadline was reached."""


class _BlockedDeadline(BaseException):
    """The caller's ITIMER elapsed while this write had SIGALRM blocked.

    BaseException so a lock or I/O handler cannot turn it into a different
    reason. The runtime maps it back to ``timeout`` after the temp name is gone.
    """


def is_agent_path(path: Path) -> bool:
    """Protect conventional native config roots, including shared agent skills."""
    return any(part.casefold() in _AGENT_CONFIG_ROOTS for part in path.parts)


def _inode(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def _open_dir(parent: int, name: str) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
        return os.open(name, _DIR_FLAGS, dir_fd=parent)


def _private_directory(fd: int, *, tighten: bool = False) -> None:
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid != os.geteuid() or mode & 0o700 != 0o700 or mode & 0o022:
        raise HookFailure("internal")
    if tighten and mode != 0o700:
        os.fchmod(fd, 0o700)


@contextmanager
def _state_directory(
    state: Path, vault: Path | None, output: str
) -> Iterator[tuple[int, tuple[int, int] | None]]:
    target = state.absolute()
    if (
        target.anchor != "/"
        or len(target.parts) < 2
        or ".." in target.parts
        or is_agent_path(target)
    ):
        raise HookFailure("internal")
    if (
        sys.platform == "darwin"
        and len(target.parts) > 2
        and target.parts[1] in {"etc", "tmp", "var"}
    ):
        # macOS provides these three aliases to fixed directories under /private.
        target = Path("/private") / target.relative_to("/")
    vault_inode = None
    if vault is not None:
        canonical = vault.resolve()
        if (target / output).is_relative_to(canonical) or target / _LOCK == canonical:
            raise HookFailure("internal")
        # Compare identities too for case-insensitive volumes and vault aliases.
        with suppress(FileNotFoundError, NotADirectoryError):
            vault_inode = _inode(canonical.stat())

    fd = os.open("/", _DIR_FLAGS)
    try:
        if _inode(os.fstat(fd)) == vault_inode:
            raise HookFailure("internal")
        for component in target.parts[1:]:
            child = _open_dir(fd, component)
            os.close(fd)
            fd = child
            if _inode(os.fstat(fd)) == vault_inode:
                raise HookFailure("internal")
        _private_directory(fd)
        yield fd, vault_inode
    finally:
        os.close(fd)


def _regular_owned(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise HookFailure("internal")


def _named_file(parent: int, name: str) -> os.stat_result | None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _regular_owned(info)
    return info


def _open_existing(parent: int, name: str, before: os.stat_result) -> int:
    fd = os.open(name, os.O_RDONLY | _FILE_FLAGS, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        _regular_owned(opened)
        if _inode(opened) != _inode(before):
            raise HookFailure("internal")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _state_lock(parent: int, stop: float | None = None) -> Iterator[None]:
    if stop is None:
        stop = time.monotonic() + _LOCK_WAIT
    created = False
    try:
        fd = os.open(
            _LOCK, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600, dir_fd=parent
        )
        created = True
    except FileExistsError:
        before = _named_file(parent, _LOCK)
        if before is None:
            raise HookFailure("internal") from None
        fd = _open_existing(parent, _LOCK, before)

    try:
        if created:
            os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        _regular_owned(info)
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise HookFailure("internal")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = stop - time.monotonic()
                if remaining <= 0:
                    raise _LockBusy from None
                time.sleep(min(remaining, 0.002))
        current = _named_file(parent, _LOCK)
        if current is None or _inode(current) != _inode(info):
            raise HookFailure("internal")
        yield
    finally:
        os.close(fd)


@contextmanager
def _block_alarm() -> Iterator[None]:
    """Do not let SIGALRM abort a record write or its temp-file cleanup.

    The hook's hard timeout uses ITIMER_REAL. Under a scheduling stall that
    timer used to land inside the append, and also between creating a temp
    file and the cleanup that removes it. Blocking the signal for this
    section, then discarding a pending alarm, keeps the deadline cooperative.
    """

    off_main = threading.current_thread() is not threading.main_thread()
    if not hasattr(signal, "pthread_sigmask") or off_main:
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
    remaining, interval = signal.setitimer(signal.ITIMER_REAL, 0)
    started = time.monotonic()
    try:
        yield
    finally:
        # Discard a pending SIGALRM, then put back whatever deadline is left
        # so a caller that still has a hard timeout (ingest) is not disarmed.
        signal.setitimer(signal.ITIMER_REAL, 0)
        ignored = signal.signal(signal.SIGALRM, signal.SIG_IGN)
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        finally:
            signal.signal(signal.SIGALRM, ignored)
        left = remaining - (time.monotonic() - started)
        if left > 0:
            signal.setitimer(signal.ITIMER_REAL, left, interval)
        elif remaining > 0:
            # Ingest is still inside the hard timeout. Discarding the pending
            # alarm and not arming another one used to let that write return
            # success after --timeout. The temp name is already gone.
            raise _BlockedDeadline


def _read_file(parent: int, name: str, before: os.stat_result, limit: int) -> bytes:
    with os.fdopen(_open_existing(parent, name, before), "rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise HookFailure("internal")
    return data


def _unlink_temp(parent: int, temporary: str) -> None:
    for _ in range(3):
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            return
        except OSError:
            continue
        else:
            return


def _atomic_write(
    parent: int, name: str, data: bytes, before: os.stat_result | None, *, prefix: str
) -> None:
    temporary = f".{prefix}.{secrets.token_hex(12)}.tmp"
    with _block_alarm():
        fd: int | None = None
        try:
            fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600, dir_fd=parent
            )
            stream = os.fdopen(fd, "wb")
            fd = None
            try:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
            finally:
                stream.close()
            current = _named_file(parent, name)
            if (current and _inode(current)) != (before and _inode(before)):
                raise HookFailure("internal")
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                _unlink_temp(parent, temporary)
            finally:
                if fd is not None:
                    os.close(fd)


def _json_line(record: dict[str, object]) -> bytes:
    return (json.dumps(record, separators=(",", ":")) + "\n").encode()


def _valid_agent(agent: str | None) -> str | None:
    if agent is None:
        return None
    with suppress(ValueError):
        return validate_compat_app_name(agent) or None
    return None


def _append_degraded(
    state_dir: Path,
    vault_root: Path | None,
    command: str,
    agent: str | None,
    reason: str,
    elapsed_ms: int,
    stop: float,
) -> None:
    with _state_directory(state_dir, vault_root, _DEGRADED) as (state, _), _state_lock(state, stop):
        before = _named_file(state, _DEGRADED)
        previous = (
            _read_file(state, _DEGRADED, before, _LOG_BYTES).splitlines(keepends=True)
            if before is not None
            else []
        )
        if previous and not previous[-1].endswith(b"\n"):
            previous[-1] += b"\n"
        record = _json_line(
            {
                "schema": "memfw-hook-degraded/1",
                "at": datetime.now(UTC).isoformat(),
                "command": command,
                "agent": _valid_agent(agent),
                "reason": HookFailure(reason).reason,
                "elapsed_ms": max(0, elapsed_ms),
            }
        )
        _atomic_write(
            state,
            _DEGRADED,
            b"".join(previous[-(_LOG_ROWS - 1) :]) + record,
            before,
            prefix=_LOCK,
        )


def record_degraded(
    state_dir: Path,
    vault_root: Path | None,
    command: str,
    agent: str | None,
    reason: str,
    elapsed_ms: int,
    *,
    deadline: float | None = None,
) -> None:
    """Append one metadata line and keep the latest 1000 lines, on a best-effort basis.

    ``deadline`` is a monotonic clock time. The runtime hook passes the
    record deadline (assembly deadline plus at least 0.30s). Direct callers
    keep the short lock wait. A lock that is still busy, or a transient I/O
    error, is retried until that deadline; the attempt then stops without
    raising.
    Temporary files created for the append are removed before return.
    """

    if command not in _COMMANDS:
        return
    stop = time.monotonic() + _LOCK_WAIT if deadline is None else deadline
    with _block_alarm():
        while time.monotonic() < stop:
            try:
                _append_degraded(state_dir, vault_root, command, agent, reason, elapsed_ms, stop)
                return
            except _LockBusy:
                return
            except OSError as exc:
                if exc.errno not in _TRANSIENT_IO or time.monotonic() >= stop:
                    return
                time.sleep(min(0.002, stop - time.monotonic()))
            except (HookFailure, ValueError, RuntimeError):
                return


def _request_time(
    queue: int, name: str, before: os.stat_result | None, record: dict[str, object]
) -> str:
    now = datetime.now(UTC)
    if before is None:
        requests = 0
        with os.scandir(queue) as entries:
            for entry in entries:
                if _REQUEST_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    requests += 1
                    if requests >= _QUEUE_CAP:
                        raise HookFailure("queue_full")
        return now.isoformat()

    existing = json.loads(_read_file(queue, name, before, _REQUEST_BYTES))
    if not isinstance(existing, dict) or set(existing) != record.keys() | {"requested_at"}:
        raise HookFailure("internal")
    if any(existing[key] != value for key, value in record.items()):
        raise HookFailure("internal")
    at = existing["requested_at"]
    if not isinstance(at, str):
        raise HookFailure("internal")
    previous = datetime.fromisoformat(at)
    if previous.utcoffset() is None:
        raise HookFailure("internal")
    return max(now, previous).isoformat()


def enqueue(state_dir: Path, vault_root: Path | None, agent: str, session_ref: str) -> None:
    """Store or refresh a single ingest request without starting a consumer."""
    if _valid_agent(agent) != agent or not SESSION_REF_RULE.fullmatch(session_ref):
        raise HookFailure("internal")
    name = hashlib.sha256(f"{agent}\0{session_ref}".encode()).hexdigest()[:16] + ".json"
    record: dict[str, object] = {
        "schema": _REQUEST_SCHEMA,
        "app": agent,
        "session_ref": session_ref,
    }
    try:
        with (
            _state_directory(state_dir, vault_root, _QUEUE) as (state, vault_inode),
            _state_lock(state),
        ):
            queue = _open_dir(state, _QUEUE)
            try:
                if _inode(os.fstat(queue)) == vault_inode:
                    raise HookFailure("internal")
                _private_directory(queue, tighten=True)
                before = _named_file(queue, name)
                record["requested_at"] = _request_time(queue, name, before, record)
                _atomic_write(queue, name, _json_line(record), before, prefix="request")
            finally:
                os.close(queue)
    except _LockBusy:
        raise HookFailure("internal") from None
    except (OSError, ValueError, RuntimeError):
        raise HookFailure("internal") from None
