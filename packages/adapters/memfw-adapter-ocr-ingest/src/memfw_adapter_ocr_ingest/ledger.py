"""Append-only candidate ledger, advisory locking, and strict frontmatter parsing.

Canonical ledger record fields per ``ocr-ingest`` spec:
- ``approved``: ``event``, ``id``, ``source_sha256``, ``path``, ``note_sha256``, ``at``
- ``rejected``: ``event``, ``id``, ``source_sha256``, ``trash_dir``, ``at``
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import stat
import time
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import yaml

from .errors import (
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    INVALID_LEDGER,
    LOCK_TIMEOUT,
    OcrIngestError,
)

LEDGER_FILENAME: Final[str] = "ledger.jsonl"
LOCK_FILENAME: Final[str] = ".ledger.lock"
TRASH_DIRNAME: Final[str] = "_trash"
PENDING_TRASH_PREFIX: Final[str] = ".pending-"
PUBLISH_MARKER_PREFIX: Final[str] = ".publish-"
PUBLISH_MARKER_SUFFIX: Final[str] = ".json"
DEFAULT_LOCK_TIMEOUT: Final[float] = 30.0
CANDIDATE_DIR_MODE: Final[int] = 0o700
CANDIDATE_FILE_MODE: Final[int] = 0o600

_LOCK_POLL_INTERVAL: Final[float] = 0.02
_PENDING_TRASH_RE: Final[re.Pattern[str]] = re.compile(
    r"\A\.pending-([0-9a-f]{16})--([^./][^/]*)\Z"
)


def ensure_candidates_dir(candidates_dir: Path) -> None:
    """Create ``candidates_dir`` and any missing ancestors with ``0700``, rejecting symlinks."""

    # Collect missing tail segments without modifying any pre-existing ancestors.
    missing: list[Path] = []
    probe = candidates_dir
    while True:
        try:
            st = os.lstat(probe)
            break
        except FileNotFoundError:
            missing.append(probe)
            parent = probe.parent
            if parent == probe:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
            probe = parent
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    if not missing:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    else:
        for seg_path in reversed(missing):
            try:
                os.mkdir(seg_path, CANDIDATE_DIR_MODE)
            except FileExistsError:
                pass
            except OSError:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

            seg_flags = (
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                seg_fd = os.open(seg_path, seg_flags)
            except OSError:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
            try:
                seg_info = os.fstat(seg_fd)
                if not stat.S_ISDIR(seg_info.st_mode):
                    raise OcrIngestError(INVALID_CONFIG, exit_code=2)
                os.fchmod(seg_fd, CANDIDATE_DIR_MODE)
            except OcrIngestError:
                raise
            except OSError:
                raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
            finally:
                os.close(seg_fd)

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(candidates_dir, flags)
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        os.fchmod(fd, CANDIDATE_DIR_MODE)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    finally:
        os.close(fd)


@contextmanager
def candidates_lock(
    candidates_dir: Path,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> Iterator[None]:
    """Acquire an exclusive advisory flock on ``candidates_dir/.ledger.lock``."""

    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout < 0.0
    ):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    ensure_candidates_dir(candidates_dir)
    lock_path = candidates_dir / LOCK_FILENAME
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)

    try:
        fd = os.open(lock_path, flags, CANDIDATE_FILE_MODE)
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    acquired = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        os.fchmod(fd, CANDIDATE_FILE_MODE)

        deadline = time.monotonic() + float(timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise OcrIngestError(LOCK_TIMEOUT, exit_code=1) from None
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise OcrIngestError(LOCK_TIMEOUT, exit_code=1) from None
                time.sleep(min(_LOCK_POLL_INTERVAL, remaining))

        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def read_ledger(candidates_dir: Path) -> list[dict[str, Any]]:
    """Read all JSON object lines from ``candidates_dir/ledger.jsonl`` (fail closed)."""

    ledger_path = candidates_dir / LEDGER_FILENAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(ledger_path, flags)
    except FileNotFoundError:
        return []
    except OSError:
        raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(INVALID_LEDGER, exit_code=1)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read()
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None
    finally:
        if fd >= 0:
            os.close(fd)

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None

    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None
        if not isinstance(parsed, dict):
            raise OcrIngestError(INVALID_LEDGER, exit_code=1)
        records.append(parsed)
    return records


def append_ledger(candidates_dir: Path, record: Mapping[str, Any]) -> None:
    """Append one compact JSON object line to ``ledger.jsonl`` with ``0600`` + ``fsync``."""

    ensure_candidates_dir(candidates_dir)
    try:
        line = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
        payload = line.encode("utf-8")
    except (TypeError, ValueError):
        raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None

    ledger_path = candidates_dir / LEDGER_FILENAME
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(ledger_path, flags, CANDIDATE_FILE_MODE)
    except OSError:
        raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(INVALID_LEDGER, exit_code=1)
        os.fchmod(fd, CANDIDATE_FILE_MODE)
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OcrIngestError(INVALID_LEDGER, exit_code=1)
            written += n
        os.fsync(fd)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None
    finally:
        os.close(fd)


def _is_approved_record(record: Mapping[str, Any]) -> bool:
    event = record.get("event")
    if event is not None:
        return bool(event == "approved")
    return bool(record.get("status") == "approved")


def latest_approved_for_source(
    records: Sequence[Mapping[str, Any]],
    source_sha256: str,
) -> dict[str, Any] | None:
    """Return the latest approved ledger record matching ``source_sha256``, or ``None``."""

    if not source_sha256:
        return None
    needle = source_sha256.lower()
    for record in reversed(records):
        if not _is_approved_record(record):
            continue
        candidate_sha = record.get("source_sha256")
        if isinstance(candidate_sha, str) and candidate_sha.lower() == needle:
            return dict(record)
    return None


def latest_approved_for_path(
    records: Sequence[Mapping[str, Any]],
    rel_path: str,
) -> dict[str, Any] | None:
    """Return the latest approved ledger record matching ``rel_path``, or ``None``."""

    if not rel_path:
        return None
    needle = unicodedata.normalize("NFC", rel_path)
    for record in reversed(records):
        if not _is_approved_record(record):
            continue
        target = record.get("path")
        if target is None:
            target = record.get("rel_path")
        if target is None:
            target = record.get("target_rel_path")
        if isinstance(target, str) and unicodedata.normalize("NFC", target) == needle:
            return dict(record)
    return None


def has_rejected_trash(
    records: Sequence[Mapping[str, Any]],
    candidate_id: str,
    trash_dir: str,
) -> bool:
    """Return ``True`` if ``records`` has a ``rejected`` entry matching ``(id, trash_dir)``."""

    for record in reversed(records):
        if record.get("event") != "rejected":
            continue
        if record.get("id") == candidate_id and record.get("trash_dir") == trash_dir:
            return True
    return False


def has_any_pending_trash(candidates_dir: Path) -> bool:
    """Read-only check whether ``_trash`` holds any ``.pending-*`` interrupted reject move."""

    trash_root = candidates_dir / TRASH_DIRNAME
    try:
        st = os.lstat(trash_root)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False

    try:
        with os.scandir(trash_root) as entries:
            for entry in entries:
                if _PENDING_TRASH_RE.match(entry.name) is not None:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            return True
                    except OSError:
                        continue
    except OSError:
        return False
    return False


def has_pending_trash_for(candidates_dir: Path, candidate_id: str) -> bool:
    """Read-only check whether ``_trash`` holds a pending move for ``candidate_id``."""

    trash_root = candidates_dir / TRASH_DIRNAME
    try:
        st = os.lstat(trash_root)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False

    prefix = f"{PENDING_TRASH_PREFIX}{candidate_id}--"
    try:
        with os.scandir(trash_root) as entries:
            for entry in entries:
                if entry.name.startswith(prefix):
                    m = _PENDING_TRASH_RE.match(entry.name)
                    if m is not None and m.group(1) == candidate_id:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                return True
                        except OSError:
                            continue
    except OSError:
        return False
    return False


def _fsync_dir_path(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def recover_pending_trash(candidates_dir: Path) -> dict[str, str]:
    """Reconcile interrupted two-phase reject moves under ``_trash/.pending-*``.

    MUST be called while holding ``candidates_lock(candidates_dir)``.
    Returns a mapping ``{candidate_id: trash_rel}`` for any ``after_ledger``
    rejects that were finalized into their committed ``_trash/<final_name>`` path.
    """

    trash_root = candidates_dir / TRASH_DIRNAME
    try:
        st = os.lstat(trash_root)
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return {}

    pending_entries: list[tuple[str, str, str]] = []
    try:
        with os.scandir(trash_root) as entries:
            for entry in entries:
                m = _PENDING_TRASH_RE.match(entry.name)
                if m is None:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                cid, final_name = m.group(1), m.group(2)
                if final_name in (".", "..") or "\x00" in final_name or "/" in final_name:
                    continue
                pending_entries.append((entry.name, cid, final_name))
    except OSError:
        return {}

    if not pending_entries:
        return {}

    records = read_ledger(candidates_dir)
    finalized: dict[str, str] = {}
    moved_back = False
    moved_trash = False

    for pending_name, cid, final_name in sorted(pending_entries):
        pending_path = trash_root / pending_name
        trash_rel = f"{TRASH_DIRNAME}/{final_name}"
        if has_rejected_trash(records, cid, trash_rel):
            dest_path = trash_root / final_name
            try:
                os.lstat(dest_path)
            except FileNotFoundError:
                os.rename(pending_path, dest_path)
                moved_trash = True
                finalized[cid] = trash_rel
            except OSError:
                raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None
        else:
            orig_path = candidates_dir / cid
            try:
                os.lstat(orig_path)
            except FileNotFoundError:
                os.rename(pending_path, orig_path)
                moved_back = True
            except OSError:
                raise OcrIngestError(INVALID_LEDGER, exit_code=1) from None

    if moved_trash or moved_back:
        _fsync_dir_path(trash_root)
    if moved_back:
        _fsync_dir_path(candidates_dir)
    return finalized


def parse_frontmatter(raw: bytes) -> tuple[dict[str, Any], str]:
    """Strictly parse YAML frontmatter delimited by ``---`` lines, returning ``(meta, body)``."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    if text.startswith("---\r\n"):
        pos = 5
    elif text.startswith("---\n"):
        pos = 4
    else:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    yaml_lines: list[str] = []
    body: str | None = None
    length = len(text)
    while pos <= length:
        nl = text.find("\n", pos)
        if nl == -1:
            line = text[pos:]
            next_pos = length + 1
        else:
            line = text[pos:nl]
            next_pos = nl + 1
        clean_line = line[:-1] if line.endswith("\r") else line
        if clean_line == "---":
            body = "" if nl == -1 else text[nl + 1 :]
            break
        yaml_lines.append(clean_line)
        pos = next_pos

    if body is None:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    try:
        parsed = yaml.safe_load("\n".join(yaml_lines))
    except yaml.YAMLError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    if not isinstance(parsed, dict) or not all(isinstance(k, str) for k in parsed):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    return dict(parsed), body


__all__ = [
    "CANDIDATE_DIR_MODE",
    "CANDIDATE_FILE_MODE",
    "DEFAULT_LOCK_TIMEOUT",
    "LEDGER_FILENAME",
    "LOCK_FILENAME",
    "PENDING_TRASH_PREFIX",
    "PUBLISH_MARKER_PREFIX",
    "PUBLISH_MARKER_SUFFIX",
    "TRASH_DIRNAME",
    "append_ledger",
    "candidates_lock",
    "ensure_candidates_dir",
    "has_any_pending_trash",
    "has_pending_trash_for",
    "has_rejected_trash",
    "latest_approved_for_path",
    "latest_approved_for_source",
    "parse_frontmatter",
    "read_ledger",
    "recover_pending_trash",
]
