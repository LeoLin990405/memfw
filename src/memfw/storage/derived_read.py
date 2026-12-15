"""The one read path of the delete cascade and ``memfw forget residue``.

Every file-system read the cascade (:mod:`memfw.storage.cascade`) and the
residue check (:mod:`memfw.curation.residue`) make with the cascade switch on
goes through this module: the registry, the default and registered store
locations, the bm25s index directories, the projection files, the explicit
``--handoff-dir`` / ``--okf-export`` / ``--worker-state`` / manifest paths and
the candidate tree. A read that does not succeed never raises out of here as
anything but :class:`Unverified`, and :func:`reason_for` maps every failure to
one of three fixed codes, the same on every Python version:

* ``permission_denied``: a ``PermissionError`` (``EACCES``, ``EPERM``), on the
  file itself or on any directory on the way;
* ``os_error``: any other ``OSError``, a location that is a symlink, a
  directory where a file belongs (or a file where a directory belongs), a
  FIFO or another non-regular file, and a symlink loop;
* ``parse_error``: the bytes were read but are not what the writer writes
  (not UTF-8, not JSON, not SQLite, a value of the wrong type, a path with a
  NUL byte).

``ENOENT`` and ``ENOTDIR`` mean "nothing there" and are not failures.

Failures are noted (store name and code only, never a path) in the
innermost :func:`collect_unverified` block of the calling context; the CLI
turns that set into one stderr line (:func:`unverified_warning`). Nothing
here prints, logs a path, or lets a traceback reach the user.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Final, TypeVar

_T = TypeVar("_T")

REASON_PERMISSION_DENIED: Final = "permission_denied"
REASON_OS_ERROR: Final = "os_error"
REASON_PARSE_ERROR: Final = "parse_error"
#: Every ``reason`` code (fixed).
REASONS: Final = (REASON_PERMISSION_DENIED, REASON_OS_ERROR, REASON_PARSE_ERROR)

_O_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)
_O_DIRECTORY: Final = getattr(os, "O_DIRECTORY", 0)

_COLLECTOR: ContextVar[set[tuple[str, str]] | None] = ContextVar(
    "memfw_derived_unverified", default=None
)


class Unverified(Exception):
    """A read that could not be completed; ``reason`` is one of :data:`REASONS`."""

    def __init__(self, reason: str) -> None:
        super().__init__("derived store location cannot be verified")
        self.reason = reason


def reason_for(error: BaseException) -> str:
    """The fixed reason code for ``error`` (module docstring)."""

    if isinstance(error, Unverified):
        return error.reason
    cause = error.__cause__
    if isinstance(error, ValueError) and isinstance(cause, OSError):
        # A path check that wrapped the OS error (``resolve_cache_dir``).
        return reason_for(cause)
    if isinstance(error, PermissionError):
        return REASON_PERMISSION_DENIED
    if isinstance(error, (UnicodeDecodeError, json.JSONDecodeError, RecursionError, TypeError)):
        return REASON_PARSE_ERROR
    if isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.OperationalError):
        # "file is not a database", "database disk image is malformed".
        return REASON_PARSE_ERROR
    if isinstance(error, ValueError):
        # A NUL byte in a path, a value of the wrong shape.
        return REASON_PARSE_ERROR
    return REASON_OS_ERROR


@contextmanager
def guard() -> Iterator[None]:
    """Turn any exception raised inside into :class:`Unverified` (with its reason)."""

    try:
        yield
    except Unverified:
        raise
    except Exception as exc:  # noqa: BLE001 - every failure maps to a fixed code
        raise Unverified(reason_for(exc)) from None


def attempt(action: Callable[[], _T], *, location: bool = False) -> _T:
    """``action()`` under :func:`guard`.

    ``location``: ``action`` only computes or checks where a store lives (no
    content is parsed), so a refusal it raises as ``ValueError`` (a symlink on
    the way, a path inside the vault) is ``os_error``, not ``parse_error``.
    """

    try:
        with guard():
            return action()
    except Unverified as exc:
        if location and exc.reason == REASON_PARSE_ERROR:
            raise Unverified(REASON_OS_ERROR) from None
        raise


# --- reporting ---------------------------------------------------------------


@contextmanager
def collect_unverified() -> Iterator[set[tuple[str, str]]]:
    """Collect ``(store, reason)`` for reads that failed inside this block (this context only)."""

    noted: set[tuple[str, str]] = set()
    token = _COLLECTOR.set(noted)
    try:
        yield noted
    finally:
        _COLLECTOR.reset(token)


def note(store: str, reason: str) -> None:
    """Record that a read for ``store`` failed with ``reason``."""

    current = _COLLECTOR.get()
    if current is not None:
        current.add((store, reason))


def unverified_warning(noted: set[tuple[str, str]]) -> str | None:
    """The one stderr line for failed reads (store names and codes only), or None."""

    if not noted:
        return None
    listed = ", ".join(f"{store}: {reason}" for store, reason in sorted(noted))
    return f"warning: some derived stores could not be read ({listed}); they count as residue"


# --- locations ---------------------------------------------------------------


def lstat(path: Path | str, *, follow: bool = False) -> os.stat_result | None:
    """``os.lstat(path)`` (``os.stat`` with ``follow``); None when nothing is there.

    Nothing there is ``ENOENT`` or ``ENOTDIR`` (with ``follow``, also a
    dangling symlink); a symlink loop is ``os_error``.
    """

    try:
        return os.stat(path) if follow else os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except Exception as exc:  # noqa: BLE001
        raise Unverified(reason_for(exc)) from None


def regular_file(path: Path | str, *, follow: bool = False) -> bool:
    """True for a regular file, False when nothing is there; :class:`Unverified` otherwise.

    A symlink (not followed unless ``follow``: an explicit path the caller
    named), a directory, a FIFO or any other non-regular file is
    ``os_error``: it is not what a writer leaves there.
    """

    info = lstat(path, follow=follow)
    if info is None:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise Unverified(REASON_OS_ERROR)
    return True


def directory(path: Path | str) -> bool:
    """True for a directory, False when nothing is there; :class:`Unverified` otherwise."""

    info = lstat(path)
    if info is None:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise Unverified(REASON_OS_ERROR)
    return True


def file_identity(path: Path | str) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of what ``path`` points at (following symlinks), or None."""

    try:
        info = os.stat(path)
    except Exception:  # noqa: BLE001 - only used to recognise a file already handled
        return None
    return (info.st_dev, info.st_ino)


def plain_absolute(value: object) -> Path:
    """``value`` as an absolute path with no symlink anywhere along it.

    Not a non-empty string, not absolute, or a NUL byte: ``parse_error``.
    A component that is a symlink (or a loop): ``os_error``. A component that
    cannot be inspected: its reason. A missing component is fine (the caller
    then finds nothing there).
    """

    if not isinstance(value, str) or not value or "\0" in value:
        raise Unverified(REASON_PARSE_ERROR)
    path = Path(value)
    if not path.is_absolute() or os.path.normpath(value) != value:
        raise Unverified(REASON_PARSE_ERROR)
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        info = lstat(current)
        if info is None:
            break
        if stat.S_ISLNK(info.st_mode):
            raise Unverified(REASON_OS_ERROR)
    return path


# --- reading -----------------------------------------------------------------


def read_bytes(
    path: Path | str, *, limit: int | None = None, follow: bool = False
) -> bytes | None:
    """The bytes of the regular file at ``path`` (at most ``limit + 1``); None when missing.

    Opened without following a final symlink (unless ``follow``) and without
    blocking on a FIFO; anything but a regular file is ``os_error``.
    """

    # Look before opening: a missing file is answered by ``lstat`` alone.
    if not regular_file(path, follow=follow):
        return None
    flags = os.O_RDONLY | _O_NONBLOCK | (0 if follow else _O_NOFOLLOW)
    try:
        descriptor = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except Exception as exc:  # noqa: BLE001
        raise Unverified(reason_for(exc)) from None
    try:
        with guard():
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise Unverified(REASON_OS_ERROR)
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return stream.read() if limit is None else stream.read(limit + 1)
    finally:
        os.close(descriptor)


def read_json(path: Path | str, *, follow: bool = False) -> object:
    """The parsed JSON of the regular file at ``path``; None when missing.

    Not UTF-8 or not JSON: ``parse_error``.
    """

    raw = read_bytes(path, follow=follow)
    if raw is None:
        return None
    with guard():
        return json.loads(raw.decode("utf-8"))


def entries(path: Path | str) -> list[os.DirEntry[str]] | None:
    """The entries of the directory at ``path``, sorted by name; None when missing.

    A symlink or a non-directory in its place is ``os_error``.
    """

    if not directory(path):
        return None
    with guard():
        with os.scandir(path) as listing:
            return sorted(listing, key=lambda entry: entry.name)


def is_dir_entry(entry: os.DirEntry[str]) -> bool:
    """Whether ``entry`` is a directory (not following symlinks)."""

    with guard():
        return entry.is_dir(follow_symlinks=False)


def is_file_entry(entry: os.DirEntry[str]) -> bool:
    """Whether ``entry`` is a regular file (not following symlinks)."""

    with guard():
        return entry.is_file(follow_symlinks=False)


def walk_files(
    base: Path,
    *,
    keep: Callable[[str], bool],
    skip_top: frozenset[str] = frozenset(),
    skip_dir: Callable[[Path, list[os.DirEntry[str]] | None], bool] | None = None,
) -> Iterator[Path]:
    """Regular files under the directory ``base`` whose name passes ``keep``, sorted.

    Symlinked directories and files inside are not followed and not listed
    (the tree's own content rule); a directory that cannot be listed raises
    :class:`Unverified`. ``skip_top`` names subdirectories of ``base`` not
    entered. ``skip_dir``, when given, is called with ``(path, None)`` before
    entering a subdirectory and with ``(path, listing)`` after listing it;
    returning True skips the subdirectory and its subtree. It is never called
    for ``base`` itself: the scan root is always scanned.
    """

    stack: list[tuple[Path, bool]] = [(base, True)]
    while stack:
        current, top = stack.pop()
        if not top and skip_dir is not None and skip_dir(current, None):
            continue
        listing = entries(current)
        if listing is None:
            continue
        if not top and skip_dir is not None and skip_dir(current, listing):
            continue
        subdirs: list[Path] = []
        for entry in listing:
            if is_dir_entry(entry):
                if not (top and entry.name in skip_top):
                    subdirs.append(current / entry.name)
            elif is_file_entry(entry) and keep(entry.name):
                yield current / entry.name
        stack.extend((path, False) for path in reversed(subdirs))


def sqlite_check(path: Path | str, *, follow: bool = False) -> None:
    """Raise :class:`Unverified` unless ``path`` can be opened for reading.

    A permission error on the file itself is ``permission_denied`` before
    SQLite turns it into a generic "unable to open" error.
    """

    flags = os.O_RDONLY | _O_NONBLOCK | (0 if follow else _O_NOFOLLOW)
    try:
        descriptor = os.open(path, flags)
    except Exception as exc:  # noqa: BLE001
        raise Unverified(reason_for(exc)) from None
    os.close(descriptor)


__all__ = [
    "REASONS",
    "REASON_OS_ERROR",
    "REASON_PARSE_ERROR",
    "REASON_PERMISSION_DENIED",
    "Unverified",
    "attempt",
    "collect_unverified",
    "directory",
    "entries",
    "file_identity",
    "guard",
    "is_dir_entry",
    "is_file_entry",
    "lstat",
    "note",
    "plain_absolute",
    "read_bytes",
    "read_json",
    "reason_for",
    "regular_file",
    "sqlite_check",
    "unverified_warning",
    "walk_files",
]
