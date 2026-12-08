"""Zero-body recall shadow log and a bounded per-source fan-out.

A shadow line records a hash, ids, names, a duration and a reason code.
It never records the query text, a title, a body, a user name or a path.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.ops_config import PathInsideVaultError, directory_identity, open_directory_outside_vault
from .recall_adapters import RecallAdapterError

_HEX = re.compile(r"^[0-9a-f]{64}$")
_CODE = re.compile(r"^[A-Za-z0-9_-]{0,64}$")
#: Reason codes may keep a colon (e.g. ``unavailable:embedder_mismatch``).
_REASON = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z$")
_WRITE_MODES = frozenset({"shadow", "on"})
_SHADOW_ID_LIMIT = 20
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_warned_reasons: set[str] = set()
_warning_lock = threading.Lock()
_writer_guard = threading.Lock()
_writer_locks: dict[str, threading.Lock] = {}


def _writer_lock(path: Path) -> threading.Lock:
    """One lock for every append and rollback of this shadow file."""

    key = str(path)
    with _writer_guard:
        lock = _writer_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _writer_locks[key] = lock
        return lock


def _isolate_short_write(descriptor: int, end: int) -> None:
    """Drop a short write, or end its tail so the next line is not glued on.

    Truncating back to ``end`` removes this attempt. If that fails, one newline
    is written so the partial bytes close a line of their own. If the newline
    also fails, the partial tail stays at the end of the file.
    """

    try:
        os.ftruncate(descriptor, end)
    except OSError:
        try:
            os.write(descriptor, b"\n")
        except OSError:
            return
        return


def warn_recall_shadow_failure(
    reason: str, *, emit: Callable[[str], object] | None = None,
) -> None:
    """Report one fixed diagnostic per failure reason for the process."""
    with _warning_lock:
        if reason in _warned_reasons:
            return
        _warned_reasons.add(reason)
    if emit is None:
        emit = logging.getLogger(__name__).warning
    emit("shadow_log_failed")


@dataclass(frozen=True, slots=True)
class SourceFanoutResult:
    """One source after a bounded wait. ``value`` is omitted when degraded."""

    value: object | None = None
    degraded: bool = False
    reason: str = ""
    elapsed_ms: float = 0.0


def _utc(now: datetime | None = None) -> str:
    value = now if now is not None else datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _shadow_path_boundary(path: Path, vault: Path) -> tuple[Path, tuple[int, int] | None]:
    try:
        expanded = path.expanduser()
        root = vault.expanduser().resolve()
        vault_identity = directory_identity(root)
    except (OSError, RuntimeError) as exc:
        raise RecallAdapterError("bad_shadow_log") from exc
    if not expanded.is_absolute() or not expanded.name or ".." in expanded.parts:
        raise RecallAdapterError("bad_shadow_log")
    if expanded.anchor == "//":
        expanded = Path("/", *expanded.parts[1:])
    if expanded.is_relative_to(root):
        raise RecallAdapterError("bad_shadow_log")
    return expanded, vault_identity


def validate_shadow_path(path: Path, vault: Path) -> Path:
    """Check syntax and vault containment without following any log components."""

    expanded, vault_identity = _shadow_path_boundary(path, vault)
    if _DIRECTORY and _NOFOLLOW:
        try:
            with open_directory_outside_vault(expanded, vault_identity):
                pass
        except PathInsideVaultError as exc:
            raise RecallAdapterError("bad_shadow_log") from exc
        except OSError:
            # Filesystem failures on the optional log remain append-time errors.
            pass
    return expanded


def append_recall_shadow(
    path: Path | str,
    *,
    vault: Path,
    query_sha256: str,
    mode: str,
    adapter: str,
    source: str,
    ids: Sequence[str],
    elapsed_ms: float,
    degraded: bool,
    reason: str,
    ts: str | None = None,
    may_append: Callable[[], bool] | None = None,
) -> None:
    """Append one JSON line outside ``vault``. Refuse a symlink. Mode ``0600``."""

    if mode not in _WRITE_MODES:
        raise RecallAdapterError("bad_adapter_mode")
    if not isinstance(query_sha256, str) or _HEX.fullmatch(query_sha256) is None:
        raise RecallAdapterError("bad_shadow_log")
    if not isinstance(adapter, str) or _CODE.fullmatch(adapter) is None:
        raise RecallAdapterError("bad_shadow_log")
    if not isinstance(source, str) or _CODE.fullmatch(source) is None:
        raise RecallAdapterError("bad_shadow_log")
    if not isinstance(degraded, bool):
        raise RecallAdapterError("bad_shadow_log")
    if not isinstance(reason, str) or _REASON.fullmatch(reason) is None:
        raise RecallAdapterError("bad_shadow_log")
    if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, (int, float)):
        raise RecallAdapterError("bad_shadow_log")
    elapsed = float(elapsed_ms)
    if not math.isfinite(elapsed) or elapsed < 0:
        raise RecallAdapterError("bad_shadow_log")
    clean_ids: list[str] = []
    for item in ids:
        if not isinstance(item, str) or _ID.fullmatch(item) is None:
            raise RecallAdapterError("bad_shadow_log")
        clean_ids.append(item)
    clean_ids = clean_ids[:_SHADOW_ID_LIMIT]
    stamp = _utc() if ts is None else ts
    if not isinstance(stamp, str) or _TS.fullmatch(stamp) is None:
        raise RecallAdapterError("bad_shadow_log")
    if not (_DIRECTORY and _NOFOLLOW and _NONBLOCK):
        raise RecallAdapterError("bad_shadow_log")
    target, vault_identity = _shadow_path_boundary(Path(path), vault)
    row: dict[str, Any] = {
        "adapter": adapter,
        "count": len(clean_ids),
        "degraded": degraded,
        "elapsed_ms": elapsed,
        "ids": clean_ids,
        "mode": mode,
        "query_sha256": query_sha256,
        "reason": reason,
        "source": source,
        "ts": stamp,
    }
    payload = (json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | _NOFOLLOW | _NONBLOCK
    if may_append is not None and not may_append():
        raise RecallAdapterError("shadow_log_failed")
    # The same lock covers the size read, the append, and any rollback. Another
    # writer of this file cannot land a complete line in that window. A budgeted
    # caller rechecks may_append between short acquires and does not hold the
    # lock once that budget is gone.
    lock = _writer_lock(target)
    acquired = False
    try:
        if may_append is None:
            acquired = lock.acquire()
        else:
            while not acquired:
                if not may_append():
                    raise RecallAdapterError("shadow_log_failed")
                acquired = lock.acquire(timeout=0.05)
        try:
            with open_directory_outside_vault(
                target.parent, vault_identity, create_missing=True,
            ) as parent_fd:
                assert parent_fd is not None
                descriptor = os.open(target.name, flags, 0o600, dir_fd=parent_fd)
                try:
                    metadata = os.fstat(descriptor)
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                        raise RecallAdapterError("bad_shadow_log")
                    os.fchmod(descriptor, 0o600)
                    if may_append is not None and not may_append():
                        raise RecallAdapterError("shadow_log_failed")
                    end = metadata.st_size
                    written = os.write(descriptor, payload)
                    if written != len(payload):
                        _isolate_short_write(descriptor, end)
                        warn_recall_shadow_failure("short_write")
                        raise RecallAdapterError("shadow_log_failed")
                finally:
                    os.close(descriptor)
        except (OSError, PathInsideVaultError) as exc:
            raise RecallAdapterError("bad_shadow_log") from exc
    finally:
        if acquired:
            lock.release()


def run_bounded_fanout(
    jobs: Mapping[str, Callable[[], object]],
    *,
    max_inflight: int,
    timeouts: Mapping[str, float],
    default_timeout: float,
) -> dict[str, SourceFanoutResult]:
    """Run ``jobs`` with at most ``max_inflight`` overlapping calls.

    A source that misses its wait is ``degraded`` with reason ``timeout``.
    The other sources are still returned. A timed-out worker is not killed;
    its later result is ignored.
    """

    if isinstance(max_inflight, bool) or not isinstance(max_inflight, int) or max_inflight < 1:
        raise RecallAdapterError("bad_max_inflight")
    if isinstance(default_timeout, bool) or not isinstance(default_timeout, (int, float)):
        raise RecallAdapterError("bad_provider_timeout")
    if not math.isfinite(float(default_timeout)) or float(default_timeout) <= 0:
        raise RecallAdapterError("bad_provider_timeout")
    gate = threading.Semaphore(max_inflight)
    done: dict[str, SourceFanoutResult] = {}
    lock = threading.Lock()

    def runner(name: str, call: Callable[[], object]) -> None:
        gate.acquire()
        began = time.monotonic()
        try:
            try:
                value = call()
            except Exception:
                result = SourceFanoutResult(
                    degraded=True,
                    reason="error",
                    elapsed_ms=(time.monotonic() - began) * 1000.0,
                )
            else:
                result = SourceFanoutResult(
                    value=value,
                    elapsed_ms=(time.monotonic() - began) * 1000.0,
                )
        finally:
            gate.release()
        with lock:
            done.setdefault(name, result)

    threads: list[tuple[str, threading.Thread, float]] = []
    for name, call in jobs.items():
        thread = threading.Thread(
            target=runner,
            args=(name, call),
            name=f"memfw-recall-{name}",
            daemon=True,
        )
        thread.start()
        threads.append((name, thread, time.monotonic()))
    for name, thread, began in threads:
        limit = timeouts.get(name, default_timeout)
        if isinstance(limit, bool) or not isinstance(limit, (int, float)):
            raise RecallAdapterError("bad_source_timeouts")
        if not math.isfinite(float(limit)):
            raise RecallAdapterError("bad_source_timeouts")
        remaining = float(limit) - (time.monotonic() - began)
        thread.join(timeout=max(0.0, remaining))
        if thread.is_alive():
            with lock:
                done.setdefault(
                    name,
                    SourceFanoutResult(
                        degraded=True,
                        reason="timeout",
                        elapsed_ms=(time.monotonic() - began) * 1000.0,
                    ),
                )
        elif name not in done:
            with lock:
                done[name] = SourceFanoutResult(degraded=True, reason="error")
    return done
