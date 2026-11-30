"""Shared single-writer lock for catalogue database updates."""

from __future__ import annotations

import errno
import fcntl
import math
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .errors import CatalogError, CatalogLockTimeoutError

_LOCK_POLL_INTERVAL_SECONDS = 0.02
DEFAULT_CATALOG_LOCK_TIMEOUT_SECONDS = 30.0
_CATALOG_LOCK_TIMEOUT_ENV = "MEMFW_CATALOG_LOCK_TIMEOUT"


def configured_catalog_lock_timeout_seconds() -> float:
    """Read the shared writer timeout setting, defaulting to the contract's 30 seconds."""

    raw = os.environ.get(_CATALOG_LOCK_TIMEOUT_ENV)
    if raw is None or raw == "":
        return DEFAULT_CATALOG_LOCK_TIMEOUT_SECONDS
    try:
        if not raw.isascii() or not raw.isdigit():
            raise ValueError
        value = int(raw, 10)
        if value <= 0:
            raise ValueError
        timeout = float(value)
    except (OverflowError, ValueError) as exc:
        raise CatalogError("invalid_lock_timeout") from exc
    return timeout


def checked_lock_timeout(timeout_seconds: float) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds < 0.0
    ):
        raise ValueError("invalid_lock_timeout")
    return float(timeout_seconds)


@contextmanager
def exclusive_catalog_lock(
    destination: Path, *, timeout_seconds: float
) -> Iterator[None]:
    """Hold the exclusive, hardened `<db>.lock` flock for a writer operation."""
    timeout = checked_lock_timeout(timeout_seconds)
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
        deadline = time.monotonic() + timeout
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
