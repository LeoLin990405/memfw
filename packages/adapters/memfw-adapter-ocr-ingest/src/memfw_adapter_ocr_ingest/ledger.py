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
DEFAULT_LOCK_TIMEOUT: Final[float] = 30.0
CANDIDATE_DIR_MODE: Final[int] = 0o700
CANDIDATE_FILE_MODE: Final[int] = 0o600

_LOCK_POLL_INTERVAL: Final[float] = 0.02


def ensure_candidates_dir(candidates_dir: Path) -> None:
    """Create ``candidates_dir`` if missing, reject symlinks/files, enforce ``0700``."""

    try:
        st = os.lstat(candidates_dir)
    except FileNotFoundError:
        try:
            candidates_dir.mkdir(parents=True, exist_ok=True, mode=CANDIDATE_DIR_MODE)
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)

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
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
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


def parse_frontmatter(raw: bytes) -> tuple[dict[str, Any], str]:
    """Strictly parse YAML frontmatter delimited by ``---`` lines, returning ``(meta, body)``."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

    if text.startswith("---\r\n"):
        pos = 5
    elif text.startswith("---\n"):
        pos = 4
    else:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)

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
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)

    try:
        parsed = yaml.safe_load("\n".join(yaml_lines))
    except yaml.YAMLError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

    if not isinstance(parsed, dict) or not all(isinstance(k, str) for k in parsed):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)

    return dict(parsed), body


__all__ = [
    "CANDIDATE_DIR_MODE",
    "CANDIDATE_FILE_MODE",
    "DEFAULT_LOCK_TIMEOUT",
    "LEDGER_FILENAME",
    "LOCK_FILENAME",
    "append_ledger",
    "candidates_lock",
    "ensure_candidates_dir",
    "latest_approved_for_path",
    "latest_approved_for_source",
    "parse_frontmatter",
    "read_ledger",
]
