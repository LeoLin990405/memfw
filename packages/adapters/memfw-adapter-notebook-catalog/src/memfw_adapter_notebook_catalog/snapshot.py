"""Private, atomic, single-writer snapshot storage for notebook catalog sync.

Layout inside ``<snapshot-dir>`` (mode ``0700``):

- ``.sync.lock`` (``0600``): non-blocking exclusive ``flock`` lock file.
- ``catalog.<gen>.jsonl`` (``0600``): one compact UTF-8 JSON object per notebook.
- ``meta.json`` (``0600``): commit pointer and snapshot metadata.

Commits write the data file first, read it back with the same LF-only reader
used by ``load_snapshot``, then replace ``meta.json`` in one ``os.replace``.
JSONL rows split only on LF (U+000A). U+2028, U+2029 and U+0085 stay inside a row.
An unreadable new generation is discarded and the previous snapshot stays.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
META_FILENAME = "meta.json"
DEFAULT_DATA_FILENAME = "catalog.jsonl"
LOCK_FILENAME = ".sync.lock"
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024


class SnapshotError(RuntimeError):
    """Snapshot error carrying only a closed-vocabulary reason code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """Metadata for a single notebook source."""

    name: str
    display_name: str = ""
    mime_type: str = ""
    state: str = ""
    create_time: str = ""


@dataclass(frozen=True, slots=True)
class NotebookRecord:
    """Metadata for a single notebook and its sources."""

    name: str
    display_name: str = ""
    create_time: str = ""
    sources: tuple[SourceRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class SnapshotMeta:
    """Validated metadata stored in ``meta.json``."""

    schema_version: int
    synced_at: str
    notebook_count: int
    source_count: int
    truncated: bool
    data_file: str = DEFAULT_DATA_FILENAME


@dataclass(frozen=True, slots=True)
class LoadedSnapshot:
    """Fully parsed snapshot paired with its file stat cache key."""

    meta: SnapshotMeta
    notebooks: tuple[NotebookRecord, ...]
    stat_key: tuple[int, int, int, int, int, int]


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp with explicit UTC or numeric offset."""

    if not isinstance(value, str) or not value or value.strip() != value:
        raise SnapshotError("invalid_snapshot")
    if "T" not in value and "t" not in value and " " not in value:
        raise SnapshotError("invalid_snapshot")
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise SnapshotError("invalid_snapshot") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SnapshotError("invalid_snapshot")
    return parsed.astimezone(UTC)


def _validate_data_filename(name: Any) -> str:
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise SnapshotError("invalid_snapshot")
    if name in (META_FILENAME, LOCK_FILENAME) or name.startswith("."):
        raise SnapshotError("invalid_snapshot")
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise SnapshotError("invalid_snapshot")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise SnapshotError("invalid_snapshot")
    if Path(name).name != name:
        raise SnapshotError("invalid_snapshot")
    return name


def _require_non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SnapshotError("invalid_snapshot")
    return value


def _classify_dir_open_error(snapshot_dir: Path, exc: OSError) -> SnapshotError:
    if exc.errno == errno.ELOOP:
        return SnapshotError("symlink_forbidden")
    if exc.errno == errno.ENOTDIR:
        try:
            if stat.S_ISLNK(os.lstat(snapshot_dir).st_mode):
                return SnapshotError("symlink_forbidden")
        except OSError:
            pass
    return SnapshotError("io_error")


def ensure_snapshot_dir(snapshot_dir: Path) -> None:
    """Create ``snapshot_dir`` if absent, reject symlinks, and enforce mode ``0700``."""

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(snapshot_dir, flags)
    except FileNotFoundError:
        try:
            snapshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            raise SnapshotError("io_error") from None
        try:
            dir_fd = os.open(snapshot_dir, flags)
        except OSError as exc:
            raise _classify_dir_open_error(snapshot_dir, exc) from None
    except OSError as exc:
        raise _classify_dir_open_error(snapshot_dir, exc) from None

    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise SnapshotError("io_error")
        os.fchmod(dir_fd, 0o700)
    except SnapshotError:
        raise
    except OSError:
        raise SnapshotError("io_error") from None
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


@contextmanager
def acquire_sync_lock(snapshot_dir: Path) -> Iterator[None]:
    """Acquire a non-blocking exclusive lock on ``<snapshot-dir>/.sync.lock``."""

    ensure_snapshot_dir(snapshot_dir)
    lock_path = snapshot_dir / LOCK_FILENAME
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SnapshotError("symlink_forbidden") from None
        raise SnapshotError("io_error") from None

    locked = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SnapshotError("io_error")
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            raise SnapshotError("lock_busy") from None
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise SnapshotError("lock_busy") from None
            raise SnapshotError("io_error") from None
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _write_exclusive_file(path: Path, payload: bytes) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SnapshotError("symlink_forbidden") from None
        raise SnapshotError("io_error") from None

    try:
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise SnapshotError("io_error")
            written += chunk
        os.fsync(fd)
    except SnapshotError:
        raise
    except OSError:
        raise SnapshotError("io_error") from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _unlink_quiet(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _serialize_notebooks(notebooks: Sequence[NotebookRecord]) -> bytes:
    lines: list[str] = []
    for nb in notebooks:
        record = {
            "name": nb.name,
            "displayName": nb.display_name,
            "createTime": nb.create_time,
            "sources": [
                {
                    "name": src.name,
                    "displayName": src.display_name,
                    "mimeType": src.mime_type,
                    "state": src.state,
                    "createTime": src.create_time,
                }
                for src in nb.sources
            ],
        }
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def write_snapshot_atomic(
    snapshot_dir: Path,
    notebooks: Sequence[NotebookRecord],
    *,
    synced_at: str,
    truncated: bool,
) -> SnapshotMeta:
    """Write a complete snapshot and atomically commit ``meta.json``."""

    parse_iso_utc(synced_at)
    ensure_snapshot_dir(snapshot_dir)

    meta_path = snapshot_dir / META_FILENAME
    try:
        existing_meta_stat = os.lstat(meta_path)
    except FileNotFoundError:
        existing_meta_stat = None
    except OSError:
        raise SnapshotError("io_error") from None
    if existing_meta_stat is not None and stat.S_ISLNK(existing_meta_stat.st_mode):
        raise SnapshotError("symlink_forbidden")

    old_data_file: str | None = None
    if existing_meta_stat is not None:
        try:
            old_data_file = read_snapshot_meta(snapshot_dir).data_file
        except SnapshotError:
            old_data_file = None

    data_bytes = _serialize_notebooks(notebooks)
    if len(data_bytes) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("io_error")

    notebook_count = len(notebooks)
    source_count = sum(len(nb.sources) for nb in notebooks)
    gen = secrets.token_hex(8)
    pid = os.getpid()
    data_filename = f"catalog.{gen}.jsonl"
    tmp_data_path = snapshot_dir / f".tmp-catalog-{pid}-{gen}.jsonl"
    final_data_path = snapshot_dir / data_filename
    tmp_meta_path = snapshot_dir / f".tmp-meta-{pid}-{gen}.json"

    meta = SnapshotMeta(
        schema_version=SCHEMA_VERSION,
        synced_at=synced_at,
        notebook_count=notebook_count,
        source_count=source_count,
        truncated=bool(truncated),
        data_file=data_filename,
    )
    meta_payload = {
        "schema_version": meta.schema_version,
        "synced_at": meta.synced_at,
        "notebook_count": meta.notebook_count,
        "source_count": meta.source_count,
        "truncated": meta.truncated,
        "data_file": meta.data_file,
    }
    meta_bytes = (
        json.dumps(meta_payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")

    committed = False
    try:
        _write_exclusive_file(tmp_data_path, data_bytes)
        try:
            reread = _notebooks_from_jsonl(tmp_data_path.read_bytes())
        except SnapshotError:
            raise SnapshotError("schema_mismatch") from None
        if len(reread) != notebook_count or sum(len(nb.sources) for nb in reread) != source_count:
            raise SnapshotError("schema_mismatch")
        os.replace(tmp_data_path, final_data_path)
        _write_exclusive_file(tmp_meta_path, meta_bytes)
        os.replace(tmp_meta_path, meta_path)
        committed = True
        _fsync_dir(snapshot_dir)
    except SnapshotError:
        if not committed:
            _unlink_quiet(tmp_meta_path)
            _unlink_quiet(tmp_data_path)
            _unlink_quiet(final_data_path)
        raise
    except OSError:
        if not committed:
            _unlink_quiet(tmp_meta_path)
            _unlink_quiet(tmp_data_path)
            _unlink_quiet(final_data_path)
        raise SnapshotError("io_error") from None
    except BaseException:
        if not committed:
            _unlink_quiet(tmp_meta_path)
            _unlink_quiet(tmp_data_path)
            _unlink_quiet(final_data_path)
        raise

    if old_data_file is not None and old_data_file != data_filename:
        try:
            safe_old = _validate_data_filename(old_data_file)
            old_path = snapshot_dir / safe_old
            old_stat = os.lstat(old_path)
            if stat.S_ISREG(old_stat.st_mode):
                _unlink_quiet(old_path)
        except (SnapshotError, OSError):
            pass

    return meta


def _check_readable_dir(snapshot_dir: Path) -> None:
    try:
        info = os.lstat(snapshot_dir)
    except FileNotFoundError:
        raise SnapshotError("missing") from None
    except OSError:
        raise SnapshotError("invalid_snapshot") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SnapshotError("invalid_snapshot")


def _read_regular_file(path: Path, *, missing_code: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise SnapshotError(missing_code) from None
    except OSError:
        raise SnapshotError("invalid_snapshot") from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SnapshotError("invalid_snapshot")
        if info.st_size > MAX_SNAPSHOT_BYTES:
            raise SnapshotError("invalid_snapshot")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_SNAPSHOT_BYTES + 1)
    except SnapshotError:
        raise
    except OSError:
        raise SnapshotError("invalid_snapshot") from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if len(data) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("invalid_snapshot")
    return data


def read_snapshot_meta(snapshot_dir: Path) -> SnapshotMeta:
    """Read and validate ``meta.json`` from ``snapshot_dir``."""

    _check_readable_dir(snapshot_dir)
    raw = _read_regular_file(snapshot_dir / META_FILENAME, missing_code="missing")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SnapshotError("invalid_snapshot") from None

    if not isinstance(payload, Mapping):
        raise SnapshotError("invalid_snapshot")

    schema_version = payload.get("schema_version")
    if (
        not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version != SCHEMA_VERSION
    ):
        raise SnapshotError("invalid_snapshot")

    synced_at = payload.get("synced_at")
    if not isinstance(synced_at, str):
        raise SnapshotError("invalid_snapshot")
    parse_iso_utc(synced_at)

    notebook_count = _require_non_negative_int(payload.get("notebook_count"))
    source_count = _require_non_negative_int(payload.get("source_count"))
    truncated = payload.get("truncated")
    if not isinstance(truncated, bool):
        raise SnapshotError("invalid_snapshot")

    if "data_file" in payload:
        data_file = _validate_data_filename(payload["data_file"])
    else:
        data_file = DEFAULT_DATA_FILENAME

    return SnapshotMeta(
        schema_version=schema_version,
        synced_at=synced_at,
        notebook_count=notebook_count,
        source_count=source_count,
        truncated=truncated,
        data_file=data_file,
    )


def snapshot_stat_key(
    snapshot_dir: Path, meta: SnapshotMeta
) -> tuple[int, int, int, int, int, int]:
    """Return a cache key from ``lstat`` of ``meta.json`` and its data file."""

    _check_readable_dir(snapshot_dir)
    data_file = _validate_data_filename(meta.data_file)
    try:
        meta_stat = os.lstat(snapshot_dir / META_FILENAME)
    except FileNotFoundError:
        raise SnapshotError("missing") from None
    except OSError:
        raise SnapshotError("invalid_snapshot") from None

    try:
        data_stat = os.lstat(snapshot_dir / data_file)
    except (FileNotFoundError, OSError):
        raise SnapshotError("invalid_snapshot") from None

    if stat.S_ISLNK(meta_stat.st_mode) or not stat.S_ISREG(meta_stat.st_mode):
        raise SnapshotError("invalid_snapshot")
    if stat.S_ISLNK(data_stat.st_mode) or not stat.S_ISREG(data_stat.st_mode):
        raise SnapshotError("invalid_snapshot")

    return (
        meta_stat.st_mtime_ns,
        meta_stat.st_size,
        meta_stat.st_ino,
        data_stat.st_mtime_ns,
        data_stat.st_size,
        data_stat.st_ino,
    )


def read_snapshot_meta_and_stat_key(
    snapshot_dir: Path,
) -> tuple[SnapshotMeta, tuple[int, int, int, int, int, int]]:
    """Read ``meta.json`` and its stat key, retrying once across atomic generation rotation."""

    meta = read_snapshot_meta(snapshot_dir)
    try:
        return meta, snapshot_stat_key(snapshot_dir, meta)
    except SnapshotError as exc:
        if exc.code != "invalid_snapshot":
            raise
        refreshed = read_snapshot_meta(snapshot_dir)
        if refreshed.data_file == meta.data_file:
            raise
        return refreshed, snapshot_stat_key(snapshot_dir, refreshed)


def _read_snapshot_data_once(
    snapshot_dir: Path, meta: SnapshotMeta
) -> tuple[tuple[int, int, int, int, int, int], bytes]:
    """Stat ``meta.json`` and open/read ``meta.data_file`` once.

    Lets ``FileNotFoundError`` on ``meta.data_file`` propagate so ``load_snapshot``
    can retry once across a concurrent atomic generation rotation.
    """

    data_file = _validate_data_filename(meta.data_file)
    try:
        meta_stat = os.lstat(snapshot_dir / META_FILENAME)
    except FileNotFoundError:
        raise SnapshotError("missing") from None
    except OSError:
        raise SnapshotError("invalid_snapshot") from None
    if stat.S_ISLNK(meta_stat.st_mode) or not stat.S_ISREG(meta_stat.st_mode):
        raise SnapshotError("invalid_snapshot")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(snapshot_dir / data_file, flags)
    except FileNotFoundError:
        raise
    except OSError:
        raise SnapshotError("invalid_snapshot") from None

    try:
        data_stat = os.fstat(fd)
        if not stat.S_ISREG(data_stat.st_mode):
            raise SnapshotError("invalid_snapshot")
        if data_stat.st_size > MAX_SNAPSHOT_BYTES:
            raise SnapshotError("invalid_snapshot")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_SNAPSHOT_BYTES + 1)
    except SnapshotError:
        raise
    except OSError:
        raise SnapshotError("invalid_snapshot") from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if len(data) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("invalid_snapshot")

    stat_key = (
        meta_stat.st_mtime_ns,
        meta_stat.st_size,
        meta_stat.st_ino,
        data_stat.st_mtime_ns,
        data_stat.st_size,
        data_stat.st_ino,
    )
    return stat_key, data


def _opt_str(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping.get(key)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise SnapshotError("invalid_snapshot")


def _parse_source_record(raw: Any) -> SourceRecord:
    if not isinstance(raw, Mapping):
        raise SnapshotError("invalid_snapshot")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SnapshotError("invalid_snapshot")
    return SourceRecord(
        name=name,
        display_name=_opt_str(raw, "displayName"),
        mime_type=_opt_str(raw, "mimeType"),
        state=_opt_str(raw, "state"),
        create_time=_opt_str(raw, "createTime"),
    )


def _parse_notebook_record(raw: Any) -> NotebookRecord:
    if not isinstance(raw, Mapping):
        raise SnapshotError("invalid_snapshot")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SnapshotError("invalid_snapshot")
    sources_raw = raw.get("sources")
    if not isinstance(sources_raw, list):
        raise SnapshotError("invalid_snapshot")
    sources = tuple(_parse_source_record(item) for item in sources_raw)
    return NotebookRecord(
        name=name,
        display_name=_opt_str(raw, "displayName"),
        create_time=_opt_str(raw, "createTime"),
        sources=sources,
    )


def _notebooks_from_jsonl(data: bytes) -> list[NotebookRecord]:
    """Parse catalog bytes. Splits only on LF, matching the writer."""

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SnapshotError("invalid_snapshot") from None
    if text.startswith("\ufeff"):
        raise SnapshotError("invalid_snapshot")
    notebooks: list[NotebookRecord] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            raise SnapshotError("invalid_snapshot") from None
        notebooks.append(_parse_notebook_record(obj))
    return notebooks


def load_snapshot(snapshot_dir: Path) -> LoadedSnapshot:
    """Load and validate both ``meta.json`` and its JSONL notebook catalog."""

    meta: SnapshotMeta | None = None
    stat_key: tuple[int, int, int, int, int, int] | None = None
    raw: bytes | None = None
    for attempt in range(2):
        meta = read_snapshot_meta(snapshot_dir)
        try:
            stat_key, raw = _read_snapshot_data_once(snapshot_dir, meta)
            break
        except FileNotFoundError:
            if attempt == 0:
                continue
            raise SnapshotError("invalid_snapshot") from None

    assert meta is not None and stat_key is not None and raw is not None
    notebooks = _notebooks_from_jsonl(raw)

    if len(notebooks) != meta.notebook_count:
        raise SnapshotError("invalid_snapshot")
    if sum(len(nb.sources) for nb in notebooks) != meta.source_count:
        raise SnapshotError("invalid_snapshot")

    return LoadedSnapshot(meta=meta, notebooks=tuple(notebooks), stat_key=stat_key)


__all__ = [
    "DEFAULT_DATA_FILENAME",
    "LOCK_FILENAME",
    "LoadedSnapshot",
    "MAX_SNAPSHOT_BYTES",
    "META_FILENAME",
    "NotebookRecord",
    "SCHEMA_VERSION",
    "SnapshotError",
    "SnapshotMeta",
    "SourceRecord",
    "acquire_sync_lock",
    "ensure_snapshot_dir",
    "load_snapshot",
    "parse_iso_utc",
    "read_snapshot_meta",
    "read_snapshot_meta_and_stat_key",
    "snapshot_stat_key",
    "write_snapshot_atomic",
]
