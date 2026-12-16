"""Read a SQLite database and its committed WAL without opening either in SQLite.

The WAL checksum and recovery logic comes from the remember-router read-only
suggestion path (introduced in 619c56fd, reviewed at c7b99335). A valid WAL
prefix ends at the first truncated, wrong-salt, or bad-checksum frame. Only
transactions with a valid commit frame in that prefix are applied.

The input files are checked and read through regular-file descriptors without
following symlinks. A concurrent change retries the read. A rollback journal
that can require recovery makes the snapshot unavailable. In non-anchored mode,
an external SQLite write lock (PENDING, RESERVED, or exclusive lock in the shared
range) probed via non-blocking ``F_GETLK``/``F_OFD_GETLK`` also retries and makes
the snapshot unavailable. Valid WAL page sizes and stray committed WAL frames
beside non-WAL main headers are checked before applying frames.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import struct
import subprocess
import sys
from pathlib import Path

# ``typing`` is only needed by type checkers. The anchored snapshot runs this
# file in a ``-I -B -S`` child for every read, so it must not import it.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

_WAL_MAGIC = (0x377F0682, 0x377F0683)
_WAL_VERSION = 3007000
_WAL_HEADER = 32
_WAL_FRAME_HEADER = 24
_SQLITE_HEADER = b"SQLite format 3\x00"
_SNAPSHOT_ATTEMPTS = 5
_NOFOLLOW = getattr(os, "O_NOFOLLOW", None)
_NONBLOCK = getattr(os, "O_NONBLOCK", None)
# SQLite's pending-byte lock lives at 1 GiB. RESERVED is the next byte.
# The shared-lock range is the 510 bytes after that. See lockingv3.html.
_PENDING_BYTE = 0x40000000
_RESERVED_BYTE = _PENDING_BYTE + 1
_SHARED_FIRST = _PENDING_BYTE + 2
_SHARED_SIZE = 510

_FLOCK_STRUCT: type[Any] | None = None


def _get_flock_struct() -> type[Any]:
    global _FLOCK_STRUCT
    if _FLOCK_STRUCT is not None:
        return _FLOCK_STRUCT
    import ctypes

    class _DarwinFlock(ctypes.Structure):
        _fields_ = (
            ("l_start", ctypes.c_int64),
            ("l_len", ctypes.c_int64),
            ("l_pid", ctypes.c_int32),
            ("l_type", ctypes.c_short),
            ("l_whence", ctypes.c_short),
        )

    class _SystemVFlock(ctypes.Structure):
        _fields_ = (
            ("l_type", ctypes.c_short),
            ("l_whence", ctypes.c_short),
            ("l_start", ctypes.c_int64),
            ("l_len", ctypes.c_int64),
            ("l_pid", ctypes.c_int32),
        )

    _FLOCK_STRUCT = _DarwinFlock if sys.platform == "darwin" else _SystemVFlock
    return _FLOCK_STRUCT


def _wal_checksum(data: bytes, big_endian: bool, s0: int, s1: int) -> tuple[int, int]:
    """SQLite's cumulative WAL checksum over a multiple of eight bytes."""
    words = struct.unpack(f"{'>' if big_endian else '<'}{len(data) // 4}I", data)
    for index in range(0, len(words), 2):
        s0 = (s0 + words[index] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[index + 1] + s0) & 0xFFFFFFFF
    return s0, s1


def _valid_wal_header(wal: bytes) -> tuple[int, bool, int, int, int, int] | None:
    """Return page size, endianness, salts, and the header checksum state.

    ``None`` means these bytes are not a WAL header this reader can trust
    (too short, wrong magic, illegal page size, or a bad checksum). A header
    that passes those checks with an unsupported version is an error.
    """
    if len(wal) < _WAL_HEADER:
        return None
    magic, version, page_size, _sequence, salt1, salt2, check1, check2 = struct.unpack_from(
        ">8I", wal
    )
    if magic not in _WAL_MAGIC:
        return None
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
        return None
    big_endian = bool(magic & 1)
    checksum0, checksum1 = _wal_checksum(wal[:24], big_endian, 0, 0)
    if (checksum0, checksum1) != (check1, check2):
        return None
    if version != _WAL_VERSION:
        raise sqlite3.OperationalError("unsupported WAL format")
    return page_size, big_endian, salt1, salt2, checksum0, checksum1


def _wal_has_committed_frame(wal: bytes, header: tuple[int, bool, int, int, int, int]) -> bool:
    """Return whether a checksum-valid frame in this WAL commits a transaction."""
    page_size, big_endian, salt1, salt2, checksum0, checksum1 = header
    frame = _WAL_FRAME_HEADER + page_size
    offset = _WAL_HEADER
    while offset + frame <= len(wal):
        page_number, commit_size, frame_salt1, frame_salt2, frame_check1, frame_check2 = (
            struct.unpack_from(">6I", wal, offset)
        )
        if page_number == 0 or (frame_salt1, frame_salt2) != (salt1, salt2):
            return False
        page = wal[offset + _WAL_FRAME_HEADER : offset + frame]
        checksum0, checksum1 = _wal_checksum(
            wal[offset : offset + 8], big_endian, checksum0, checksum1
        )
        checksum0, checksum1 = _wal_checksum(page, big_endian, checksum0, checksum1)
        if (checksum0, checksum1) != (frame_check1, frame_check2):
            return False
        if commit_size:
            return True
        offset += frame
    return False


def _apply_wal(database: bytes, wal: bytes) -> bytes:
    header = _valid_wal_header(wal)
    if header is None:
        return database
    page_size, big_endian, salt1, salt2, s0, s1 = header
    if database:
        database_page_size = int.from_bytes(database[16:18], "big")
        if page_size != (65536 if database_page_size == 1 else database_page_size):
            raise sqlite3.OperationalError("WAL page size does not match database")

    pages: dict[int, bytes] = {}
    pending: dict[int, bytes] = {}
    size_in_pages = 0
    frame = _WAL_FRAME_HEADER + page_size
    offset = _WAL_HEADER
    base_pages = len(database) // page_size
    # At most one additional page is reserved for SQLite's lock byte.
    lock_page = (1 << 30) // page_size + 1

    while offset + frame <= len(wal):
        page_number, commit_size, frame_salt1, frame_salt2, frame_check1, frame_check2 = (
            struct.unpack_from(">6I", wal, offset)
        )
        if page_number == 0 or (frame_salt1, frame_salt2) != (salt1, salt2):
            break
        page = wal[offset + _WAL_FRAME_HEADER : offset + frame]
        s0, s1 = _wal_checksum(wal[offset : offset + 8], big_endian, s0, s1)
        s0, s1 = _wal_checksum(page, big_endian, s0, s1)
        if (s0, s1) != (frame_check1, frame_check2):
            break

        pending[page_number] = page
        if commit_size:
            pages.update(pending)
            pending.clear()
            # A damaged but checksummed commit size cannot allocate an image
            # larger than the page data available from the base image and WAL.
            frame_count = (offset - _WAL_HEADER) // frame + 1
            skipped_lock_page = int(base_pages < lock_page <= commit_size)
            if commit_size > base_pages + frame_count + skipped_lock_page:
                raise sqlite3.OperationalError("WAL commit size exceeds available pages")
            size_in_pages = commit_size
        offset += frame

    if not size_in_pages:
        return database
    size = size_in_pages * page_size
    output = bytearray(database[:size])
    output.extend(bytes(size - len(output)))
    for page_number, page in pages.items():
        if page_number <= size_in_pages:
            start = (page_number - 1) * page_size
            output[start : start + page_size] = page
    return bytes(output)


class _SnapshotChanged(Exception):
    """An input was replaced or modified while being read."""


class SqliteSnapshotTimeoutError(sqlite3.OperationalError):
    """Anchored snapshot subprocess exceeded caller timeout."""


def _file_state(path: Path, dir_fd: int | None) -> os.stat_result | None:
    try:
        if dir_fd is None:
            info = path.lstat()
        else:
            info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise sqlite3.OperationalError("snapshot input is not a regular file")
    return info


def _file_version(info: os.stat_result | None, *, anchored: bool) -> tuple[int, ...] | None:
    if info is None:
        return None
    if anchored:
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_mode,
            info.st_uid,
            info.st_nlink,
        )
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _sqlite_write_lock_held(descriptor: int) -> bool:
    """Return whether another process holds a SQLite writer lock.

    A shared-lock probe conflicts with PENDING, RESERVED, and an exclusive
    lock in the shared range. It does not conflict with readers. ``F_GETLK``
    queries that state and does not acquire a lock. On Linux, SQLite may use
    OFD locks, which ``F_GETLK`` does not see, so ``F_OFD_GETLK`` is probed
    too when the platform defines it.
    """
    import errno
    import fcntl

    flock_type = _get_flock_struct()
    commands = [fcntl.F_GETLK]
    ofd_getlk = getattr(fcntl, "F_OFD_GETLK", None)
    if isinstance(ofd_getlk, int):
        commands.append(ofd_getlk)
    for start, length in (
        (_PENDING_BYTE, 1),
        (_RESERVED_BYTE, 1),
        (_SHARED_FIRST, _SHARED_SIZE),
    ):
        for command in commands:
            probe = flock_type(
                l_type=fcntl.F_RDLCK,
                l_whence=os.SEEK_SET,
                l_start=start,
                l_len=length,
                l_pid=0,
            )
            try:
                reported = fcntl.fcntl(descriptor, command, bytes(probe))
            except OSError as exc:
                if command != fcntl.F_GETLK and exc.errno in {errno.EINVAL, errno.ENOTSUP}:
                    continue
                raise sqlite3.OperationalError("sqlite lock probe failed") from exc
            if not isinstance(reported, (bytes, bytearray)):
                raise sqlite3.OperationalError("sqlite lock probe failed")
            if flock_type.from_buffer_copy(reported).l_type != fcntl.F_UNLCK:
                return True
    return False


def _open_regular_file(path: str, flags: int) -> int:
    if _NOFOLLOW is None or _NONBLOCK is None:
        raise sqlite3.OperationalError("safe snapshot file opening is not supported")
    return os.open(path, flags | _NOFOLLOW | _NONBLOCK)


def _read_verified_file(
    path: Path,
    expected: os.stat_result | None,
    dir_fd: int | None,
    *,
    size: int = -1,
    anchored: bool = False,
    probe_write_lock: bool = False,
) -> tuple[bytes, os.stat_result | None]:
    if expected is None:
        return b"", None
    if _NOFOLLOW is None or _NONBLOCK is None:
        raise sqlite3.OperationalError("safe snapshot file opening is not supported")
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        if dir_fd is None:
            handle = open(path, "rb", opener=_open_regular_file)
        else:
            descriptor = os.open(path, flags, dir_fd=dir_fd)
            handle = os.fdopen(descriptor, "rb")
    except FileNotFoundError as exc:
        raise _SnapshotChanged from exc
    with handle:
        descriptor = handle.fileno()
        opened = os.fstat(descriptor)
        version = _file_version(expected, anchored=anchored)
        if not stat.S_ISREG(opened.st_mode) or _file_version(opened, anchored=anchored) != version:
            raise _SnapshotChanged
        if probe_write_lock and _sqlite_write_lock_held(descriptor):
            raise _SnapshotChanged
        read_size = opened.st_size if size < 0 else min(size, opened.st_size)
        data = handle.read(read_size)
        if probe_write_lock and _sqlite_write_lock_held(descriptor):
            raise _SnapshotChanged
        if (
            len(data) != read_size
            or _file_version(os.fstat(descriptor), anchored=anchored) != version
        ):
            raise _SnapshotChanged
    return data, opened


def _snapshot_bytes(
    path: Path,
    *,
    dir_fd: int | None = None,
    expected_id: tuple[int, int] | None = None,
) -> tuple[bytes, os.stat_result]:
    anchored = expected_id is not None
    wal_path = path.with_name(path.name + "-wal")
    journal_path = path.with_name(path.name + "-journal")
    paths = (path, wal_path, journal_path)
    for _attempt in range(_SNAPSHOT_ATTEMPTS):
        main_info, wal_info, journal_info = (_file_state(candidate, dir_fd) for candidate in paths)
        if expected_id is not None:
            if main_info is None or (main_info.st_dev, main_info.st_ino) != expected_id:
                raise sqlite3.OperationalError("snapshot source identity changed")
            # 0600 is the published store. 0400 is still owner-private and is
            # what a read-only entry must open without creating sidecars.
            if stat.S_IMODE(main_info.st_mode) not in (0o600, 0o400):
                raise sqlite3.OperationalError("snapshot database is not private")
            for info in (main_info, wal_info, journal_info):
                if info is not None and (
                    info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077
                ):
                    raise sqlite3.OperationalError("snapshot source is not private")
        before = tuple(
            _file_version(info, anchored=anchored) for info in (main_info, wal_info, journal_info)
        )
        try:
            database, snapshot_info = _read_verified_file(
                path,
                main_info,
                dir_fd,
                anchored=anchored,
                probe_write_lock=not anchored,
            )
            if snapshot_info is None:
                raise sqlite3.OperationalError("unable to open database file")
            wal, _ = _read_verified_file(wal_path, wal_info, dir_fd, anchored=anchored)
            journal, _ = _read_verified_file(
                journal_path,
                journal_info,
                dir_fd,
                size=1,
                anchored=anchored,
            )
        except _SnapshotChanged:
            continue
        after = tuple(
            _file_version(_file_state(candidate, dir_fd), anchored=anchored) for candidate in paths
        )
        if before == after:
            break
    else:
        raise sqlite3.OperationalError("database changed while being read")

    # SQLite can leave a rollback journal with a zeroed header in PERSIST mode.
    if journal and journal[0] != 0:
        raise sqlite3.OperationalError("rollback journal recovery is required")
    is_sqlite = len(database) >= 100 and database.startswith(_SQLITE_HEADER)
    if expected_id is not None:
        if not is_sqlite or database[18:20] != b"\2\2":
            raise sqlite3.OperationalError("private snapshot source is not a WAL database")
        if wal:
            database = _apply_wal(database, wal)
    else:
        wal_mode = bool(is_sqlite and database[18] == 2)
        header = _valid_wal_header(wal) if wal else None
        if header is not None and is_sqlite:
            database_page_size = int.from_bytes(database[16:18], "big")
            if header[0] != (65536 if database_page_size == 1 else database_page_size):
                raise sqlite3.OperationalError("WAL page size does not match database")
        if header is not None and not wal_mode and _wal_has_committed_frame(wal, header):
            raise sqlite3.OperationalError(
                "committed WAL frames on a database that is not in WAL mode"
            )
        if wal and (not database or wal_mode):
            database = _apply_wal(database, wal)
    if database.startswith(_SQLITE_HEADER) and len(database) >= 100:
        if database[18] == 2 or database[19] == 2:
            # The private deserialized image has no WAL of its own.
            database = database[:18] + b"\1\1" + database[20:]
    return database, snapshot_info


def open_sqlite_snapshot(
    path: Path,
    *,
    dir_fd: int | None = None,
    expected_id: tuple[int, int] | None = None,
    timeout: float = 5.0,
) -> tuple[sqlite3.Connection, os.stat_result]:
    """Open a private query-only snapshot and return the main file's stat.

    With a verified directory fd and file identity, read a private WAL database
    by its leaf name. Extract original-file bytes in a separate process so
    descriptor closes do not release the caller's POSIX SQLite locks.
    """
    if dir_fd is None and expected_id is None:
        data, info = _snapshot_bytes(path)
    elif dir_fd is not None and expected_id is not None and path.name and path == Path(path.name):
        if timeout <= 0:
            raise SqliteSnapshotTimeoutError("private WAL snapshot timed out")
        try:
            child = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-S",
                    str(Path(__file__).resolve()),
                    str(dir_fd),
                    path.name,
                    str(expected_id[0]),
                    str(expected_id[1]),
                ],
                pass_fds=(dir_fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise SqliteSnapshotTimeoutError("private WAL snapshot timed out") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise sqlite3.OperationalError("private WAL snapshot unavailable") from exc
        data = child.stdout
        verified_info = _file_state(path, dir_fd)
        if verified_info is None or (verified_info.st_dev, verified_info.st_ino) != expected_id:
            raise sqlite3.OperationalError("snapshot source identity changed")
        info = verified_info
    else:
        raise ValueError("anchored snapshots require a leaf name, directory and file identity")
    connection = sqlite3.connect(":memory:")
    try:
        if data:
            deserialize = getattr(connection, "deserialize", None)
            if deserialize is None:
                raise sqlite3.OperationalError("SQLite deserialization is not supported")
            deserialize(data)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA query_only=ON")
        connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except BaseException:
        connection.close()
        raise
    return connection, info


if __name__ == "__main__":
    fd_arg, name_arg, dev_arg, ino_arg = sys.argv[1:]
    image, _info = _snapshot_bytes(
        Path(name_arg),
        dir_fd=int(fd_arg),
        expected_id=(int(dev_arg), int(ino_arg)),
    )
    sys.stdout.buffer.write(image)
