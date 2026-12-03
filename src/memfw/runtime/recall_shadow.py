"""Zero-body recall shadow log and a bounded per-source fan-out.

A shadow line records a hash, ids, names, a duration and a reason code.
It never records the query text, a title, a body, a user name or a path.
"""

from __future__ import annotations

import json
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

from .recall_adapters import RecallAdapterError

_HEX = re.compile(r"^[0-9a-f]{64}$")
_CODE = re.compile(r"^[A-Za-z0-9_-]{0,64}$")
#: Reason codes may keep a colon (e.g. ``unavailable:embedder_mismatch``).
_REASON = re.compile(r"^[A-Za-z0-9_.:-]{0,64}$")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z$")
_WRITE_MODES = frozenset({"shadow", "on"})
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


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


def _outside_vault(path: Path, vault: Path) -> Path:
    expanded = path.expanduser()
    if not expanded.is_absolute():
        raise RecallAdapterError("bad_shadow_log")
    try:
        resolved = expanded.resolve()
        root = vault.expanduser().resolve()
    except OSError as exc:
        raise RecallAdapterError("bad_shadow_log") from exc
    if resolved == root or root in resolved.parents:
        raise RecallAdapterError("bad_shadow_log")
    return expanded


def _ensure_parent(parent: Path) -> None:
    """Create missing parents at 0700; never mkdir through a symlink.

    Walks from ``parent`` upward with ``lstat``. Creating a new component
    whose existing parent is a symlink is refused (the
    ``link/sub/file`` → ``real/sub/file`` escape). An intermediate system
    symlink such as Darwin ``/var`` → ``/private/var`` is fine when the
    mkdir parent itself is already a real directory (e.g. ``/var/tmp``).
    Existing directories keep their mode; only new components use ``0700``.
    """

    if not parent.is_absolute():
        raise RecallAdapterError("bad_shadow_log")
    to_create: list[Path] = []
    cursor = parent
    while True:
        try:
            info = os.lstat(cursor)
        except FileNotFoundError:
            to_create.append(cursor)
            if cursor.parent == cursor:
                raise RecallAdapterError("bad_shadow_log") from None
            cursor = cursor.parent
            continue
        if stat.S_ISLNK(info.st_mode):
            # Would mkdir (or treat as parent) through a symlink.
            raise RecallAdapterError("bad_shadow_log")
        if not stat.S_ISDIR(info.st_mode):
            raise RecallAdapterError("bad_shadow_log")
        break
    for path in reversed(to_create):
        parent_info = os.lstat(path.parent)
        if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
            raise RecallAdapterError("bad_shadow_log")
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise RecallAdapterError("bad_shadow_log") from None
        except OSError as exc:
            raise RecallAdapterError("bad_shadow_log") from exc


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
    stamp = _utc() if ts is None else ts
    if not isinstance(stamp, str) or _TS.fullmatch(stamp) is None:
        raise RecallAdapterError("bad_shadow_log")
    target = _outside_vault(Path(path), vault)
    if target.is_symlink():
        raise RecallAdapterError("bad_shadow_log")
    _ensure_parent(target.parent)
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
    try:
        descriptor = os.open(target, flags, 0o600)
    except OSError as exc:
        raise RecallAdapterError("bad_shadow_log") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RecallAdapterError("bad_shadow_log")
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)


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
