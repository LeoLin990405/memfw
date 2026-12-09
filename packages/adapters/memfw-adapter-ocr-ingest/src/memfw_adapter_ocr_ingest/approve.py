"""Approve one staged OCR candidate into the notes tree and vault sidecar store."""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import yaml

from .config import (
    CANONICAL_PRIVACY_CLASSES,
    MAX_CONFIG_BYTES,
    check_queue_not_overlapping_notes,
    load_config_file,
    validate_candidate_id,
    validate_dest_subdir,
)
from .errors import (
    INTERNAL_ERROR,
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    INVALID_LEDGER,
    LOCK_TIMEOUT,
    NOT_FOUND,
    PUBLISH_CONFLICT,
    TARGET_EXISTS,
    TARGET_MODIFIED,
    UNSAFE_CANDIDATE,
    UNSAFE_DEST,
    UNSAFE_VAULT,
    OcrIngestError,
)
from .ledger import (
    CANDIDATE_DIR_MODE,
    CANDIDATE_FILE_MODE,
    DEFAULT_LOCK_TIMEOUT,
    PUBLISH_MARKER_PREFIX,
    PUBLISH_MARKER_SUFFIX,
    append_ledger,
    candidates_lock,
    has_any_pending_trash,
    latest_approved_for_path,
    parse_frontmatter,
    read_ledger,
    recover_pending_trash,
)
from .reject import _ensure_trash_dir, _pick_trash_name
from .reject import _fsync_dir as _fsync_dir_path
from .slug import make_slug, note_rel_path

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9a-f]{64}\Z")
_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")
_DIR_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_FILE_READ_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)
_TEMP_CREATE_FLAGS: Final[int] = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
)
_DEST_DIR_MODE: Final[int] = 0o755
_NOTE_META_DIRNAME: Final[str] = "note-meta"
_CANDIDATE_JSON_FILENAME: Final[str] = "candidate.json"
_DEST_LOCK_POLL_INTERVAL: Final[float] = 0.02
_TEMP_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9a-f]{16}\Z")
_BACKUP_OLD_NOTE: Final[str] = "old-note"
_BACKUP_OLD_META: Final[str] = "old-meta"
_MARKER_VERSION: Final[int] = 2
_INTERIM_PRIVACY: Final[str] = "local-private"
_MAX_NAME_BYTES: Final[int] = 255


@contextmanager
def _dest_dir_lock(dest_dir_fd: int, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """Coordinate concurrent cross-queue writes on ``dest_dir_fd`` without creating files."""

    deadline = time.monotonic() + float(timeout)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(dest_dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise OcrIngestError(LOCK_TIMEOUT, exit_code=1) from None
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise OcrIngestError(LOCK_TIMEOUT, exit_code=1) from None
                time.sleep(min(_DEST_LOCK_POLL_INTERVAL, remaining))
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(dest_dir_fd, fcntl.LOCK_UN)
            except OSError:
                pass


def _read_optional_regular_file_with_sig(
    name: str,
    *,
    dir_fd: int,
    unsafe_code: str,
) -> tuple[bytes | None, tuple[int, int, int, int] | None]:
    """Read an optional regular file and its ``(dev, ino, size, mtime_ns)`` signature."""

    try:
        lst = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, None
    except OSError:
        raise OcrIngestError(unsafe_code, exit_code=1) from None

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OcrIngestError(unsafe_code, exit_code=1)

    try:
        fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, None
    except OSError:
        raise OcrIngestError(unsafe_code, exit_code=1) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(unsafe_code, exit_code=1)
        sig = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(), sig
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(unsafe_code, exit_code=1) from None
    finally:
        if fd >= 0:
            os.close(fd)


def _install_new_note_no_overwrite(
    dest_dir_fd: int,
    tmp_note_name: str,
    note_filename: str,
) -> None:
    """Atomically install a new note via ``os.link`` so concurrent files cannot be overwritten."""

    try:
        os.link(
            tmp_note_name,
            note_filename,
            src_dir_fd=dest_dir_fd,
            dst_dir_fd=dest_dir_fd,
        )
    except FileExistsError:
        try:
            st = os.lstat(note_filename, dir_fd=dest_dir_fd)
        except OSError:
            raise OcrIngestError(TARGET_MODIFIED, exit_code=1) from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OcrIngestError(UNSAFE_DEST, exit_code=1) from None
        raise OcrIngestError(TARGET_MODIFIED, exit_code=1) from None
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.ENOSYS):
            os.replace(
                tmp_note_name,
                note_filename,
                src_dir_fd=dest_dir_fd,
                dst_dir_fd=dest_dir_fd,
            )
            return
        raise OcrIngestError(UNSAFE_DEST, exit_code=1) from None

    try:
        os.unlink(tmp_note_name, dir_fd=dest_dir_fd)
    except OSError:
        pass


def _publish_marker_name(candidate_id: str) -> str:
    return f"{PUBLISH_MARKER_PREFIX}{candidate_id}{PUBLISH_MARKER_SUFFIX}"


def _maybe_fail_approve(stage: str) -> None:
    """Test-only failpoint hook gated on both ``MEMFW_TESTING=1`` and stage match.

    ``MEMFW_TEST_FAIL_OCR_APPROVE=<stage>`` raises (a caught failure);
    ``MEMFW_TEST_KILL_OCR_APPROVE=<stage>`` ends the process at once with
    ``os._exit(137)`` (no ``finally``/``except`` runs), which is how SIGKILL,
    OOM or power loss look to the files on disk.
    """

    if os.environ.get("MEMFW_TESTING") != "1":
        return
    if os.environ.get("MEMFW_TEST_KILL_OCR_APPROVE") == stage:
        os._exit(137)
    if os.environ.get("MEMFW_TEST_FAIL_OCR_APPROVE") == stage:
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1)


def _open_dir_nofollow(
    path: str | Path,
    *,
    dir_fd: int | None = None,
    error_code: str = UNSAFE_DEST,
    missing_code: str | None = None,
    exit_code: int = 1,
) -> int:
    """Open an existing directory without following symlinks and verify ``S_ISDIR``."""

    try:
        fd = os.open(path, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise OcrIngestError(missing_code or error_code, exit_code=exit_code) from None
    except OSError:
        raise OcrIngestError(error_code, exit_code=exit_code) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OcrIngestError(error_code, exit_code=exit_code)
    except OcrIngestError:
        os.close(fd)
        raise
    except OSError:
        os.close(fd)
        raise OcrIngestError(error_code, exit_code=exit_code) from None

    return fd


def _verify_existing_dest_prefix(
    root_fd: int,
    segments: Sequence[str],
    *,
    error_code: str = UNSAFE_DEST,
) -> int | None:
    """Walk existing ``segments`` under ``root_fd`` using ``O_NOFOLLOW`` without creating dirs."""

    cur_fd = root_fd
    owns_cur = False
    if not segments:
        return None
    try:
        for seg in segments:
            try:
                nxt_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                return None
            except OSError:
                raise OcrIngestError(error_code, exit_code=1) from None

            try:
                info = os.fstat(nxt_fd)
                if not stat.S_ISDIR(info.st_mode):
                    os.close(nxt_fd)
                    raise OcrIngestError(error_code, exit_code=1)
            except OcrIngestError:
                raise
            except OSError:
                os.close(nxt_fd)
                raise OcrIngestError(error_code, exit_code=1) from None

            if owns_cur:
                os.close(cur_fd)
            cur_fd = nxt_fd
            owns_cur = True

        result = cur_fd
        owns_cur = False
        return result
    finally:
        if owns_cur:
            os.close(cur_fd)


def _ensure_dir_chain_nofollow(
    root_fd: int,
    segments: Sequence[str],
    *,
    dir_mode: int = _DEST_DIR_MODE,
    enforce_mode_on_create: bool = False,
    error_code: str = UNSAFE_DEST,
) -> int:
    """Walk and create ``segments`` under ``root_fd`` using ``dir_fd`` + ``O_NOFOLLOW``."""

    cur_fd = root_fd
    owns_cur = False
    try:
        for seg in segments:
            created = False
            try:
                nxt_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(seg, dir_mode, dir_fd=cur_fd)
                    created = True
                except FileExistsError:
                    pass
                except OSError:
                    raise OcrIngestError(error_code, exit_code=1) from None
                try:
                    nxt_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except OSError:
                    raise OcrIngestError(error_code, exit_code=1) from None
            except OSError:
                raise OcrIngestError(error_code, exit_code=1) from None

            try:
                info = os.fstat(nxt_fd)
                if not stat.S_ISDIR(info.st_mode):
                    os.close(nxt_fd)
                    raise OcrIngestError(error_code, exit_code=1)
                if created and enforce_mode_on_create:
                    os.fchmod(nxt_fd, dir_mode)
            except OcrIngestError:
                raise
            except OSError:
                os.close(nxt_fd)
                raise OcrIngestError(error_code, exit_code=1) from None

            if owns_cur:
                os.close(cur_fd)
            cur_fd = nxt_fd
            owns_cur = True

        result = cur_fd
        owns_cur = False
        return result
    finally:
        if owns_cur:
            os.close(cur_fd)


def _read_regular_file_nofollow(
    name: str,
    *,
    dir_fd: int,
    missing_code: str,
    symlink_code: str,
    error_code: str,
    max_bytes: int | None = None,
) -> bytes:
    """Read bytes from an existing regular file under ``dir_fd`` without following symlinks."""

    try:
        lst = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        raise OcrIngestError(missing_code, exit_code=1) from None
    except OSError:
        raise OcrIngestError(error_code, exit_code=1) from None

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OcrIngestError(symlink_code, exit_code=1)

    try:
        fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise OcrIngestError(missing_code, exit_code=1) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OcrIngestError(symlink_code, exit_code=1) from None
        raise OcrIngestError(error_code, exit_code=1) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(symlink_code, exit_code=1)
        if max_bytes is not None and info.st_size > max_bytes:
            raise OcrIngestError(error_code, exit_code=1)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            if max_bytes is not None:
                data = handle.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise OcrIngestError(error_code, exit_code=1)
                return data
            return handle.read()
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(error_code, exit_code=1) from None
    finally:
        if fd >= 0:
            os.close(fd)


def _read_optional_regular_file_nofollow(
    name: str,
    *,
    dir_fd: int,
    unsafe_code: str,
    max_bytes: int | None = None,
) -> bytes | None:
    """Read an optional regular file under ``dir_fd``, returning ``None`` if absent.

    Fails closed with ``unsafe_code`` (exit 1) if symlink, FIFO, device, or directory.
    """

    try:
        lst = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OcrIngestError(unsafe_code, exit_code=1) from None

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OcrIngestError(unsafe_code, exit_code=1)

    try:
        fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OcrIngestError(unsafe_code, exit_code=1) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(unsafe_code, exit_code=1)
        if max_bytes is not None and info.st_size > max_bytes:
            raise OcrIngestError(unsafe_code, exit_code=1)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            if max_bytes is not None:
                data = handle.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise OcrIngestError(unsafe_code, exit_code=1)
                return data
            return handle.read()
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(unsafe_code, exit_code=1) from None
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_supersedes_value(raw: object) -> str:
    """Validate and NFC-normalize a relative POSIX ``supersedes`` path from ``candidate.json``."""

    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    if (
        raw.startswith("/")
        or "\x00" in raw
        or "\\" in raw
        or "//" in raw
        or _DRIVE_RE.match(raw)
    ):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    for seg in raw.split("/"):
        if seg in ("", ".", "..") or not seg.strip():
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
        if any(unicodedata.category(ch)[0] == "C" for ch in seg):
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    normalized = unicodedata.normalize("NFC", raw)
    if normalized.startswith("/") or "\x00" in normalized or "\\" in normalized:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    return normalized


def _read_and_validate_candidate(
    cand_dir_fd: int,
    cid: str,
) -> tuple[bytes, str, str, str, str | None]:
    """Read and validate ``note.md`` and optional ``candidate.json`` from ``cand_dir_fd``.

    Returns ``(raw_note_bytes, privacy, title, source_sha256, supersedes)``.
    """

    raw_note_bytes = _read_regular_file_nofollow(
        "note.md",
        dir_fd=cand_dir_fd,
        missing_code=INVALID_CANDIDATE,
        symlink_code=UNSAFE_CANDIDATE,
        error_code=INVALID_CANDIDATE,
    )
    meta, _body = parse_frontmatter(raw_note_bytes)

    raw_privacy = meta.get("privacy")
    if (
        not isinstance(raw_privacy, str)
        or not raw_privacy
        or raw_privacy != raw_privacy.strip()
        or raw_privacy not in CANONICAL_PRIVACY_CLASSES
    ):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    raw_title = meta.get("title")
    if (
        not isinstance(raw_title, str)
        or not raw_title.strip()
        or "\x00" in raw_title
        or "\n" in raw_title
        or "\r" in raw_title
    ):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    raw_source_sha = meta.get("source_sha256")
    if not isinstance(raw_source_sha, str) or not _SHA256_HEX_RE.match(raw_source_sha.lower()):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    source_sha256 = raw_source_sha.lower()
    # The id is the source hash prefix (spec); a candidate whose frontmatter
    # names another source is not this candidate (M-1).
    if source_sha256[: len(cid)] != cid:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    supersedes: str | None = None
    raw_json = _read_optional_regular_file_nofollow(
        _CANDIDATE_JSON_FILENAME,
        dir_fd=cand_dir_fd,
        unsafe_code=UNSAFE_CANDIDATE,
        max_bytes=MAX_CONFIG_BYTES,
    )
    if raw_json is not None:
        try:
            parsed_json = json.loads(raw_json.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None
        if not isinstance(parsed_json, dict):
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

        json_id = parsed_json.get("id")
        if json_id is not None and json_id != cid:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

        json_sha = parsed_json.get("source_sha256")
        if json_sha is not None:
            if not isinstance(json_sha, str) or not _SHA256_HEX_RE.match(json_sha.lower()):
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
            if json_sha.lower() != source_sha256:
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

        raw_supersedes = parsed_json.get("supersedes")
        if raw_supersedes is not None:
            supersedes = _validate_supersedes_value(raw_supersedes)

    return raw_note_bytes, raw_privacy, raw_title, source_sha256, supersedes


def _extract_expected_note_sha256(prev_approved: Mapping[str, Any]) -> str:
    raw = prev_approved.get("note_sha256")
    if not isinstance(raw, str):
        raw = prev_approved.get("target_sha256")
    if isinstance(raw, str) and _SHA256_HEX_RE.match(raw.lower()):
        return raw.lower()
    raise OcrIngestError(INVALID_LEDGER, exit_code=1)


def _extract_expected_source_sha256(prev_approved: Mapping[str, Any]) -> str:
    raw = prev_approved.get("source_sha256")
    if isinstance(raw, str) and _SHA256_HEX_RE.match(raw.lower()):
        return raw.lower()
    raise OcrIngestError(INVALID_LEDGER, exit_code=1)


def _check_target_for_publish(
    dest_dir_fd: int,
    note_filename: str,
    *,
    rel: str,
    prev_approved: Mapping[str, Any] | None,
    source_sha256: str,
    supersedes: str | None,
    allow_supersede: bool,
) -> tuple[bool, bytes | None]:
    """Apply the O2 C1 decision order for an existing target note.

    Returns ``(target_existed, old_note_bytes)``.
    """

    existing_bytes = _read_optional_regular_file_nofollow(
        note_filename,
        dir_fd=dest_dir_fd,
        unsafe_code=UNSAFE_DEST,
    )
    if existing_bytes is None:
        return False, None

    # 1. Ledger has no approved record for this path -> cannot prove ownership
    if prev_approved is None:
        raise OcrIngestError(TARGET_MODIFIED, exit_code=1)

    # 2. Source identity check: compare both ledger & candidate source_sha256 + supersedes
    prev_source_sha = _extract_expected_source_sha256(prev_approved)
    same_source = prev_source_sha == source_sha256
    supersedes_matches = supersedes is not None and supersedes == rel

    if not same_source:
        if not (supersedes_matches and allow_supersede):
            raise OcrIngestError(
                TARGET_EXISTS,
                exit_code=1,
                replaces=rel if supersedes_matches else None,
            )

    # 3. Human-edit check: existing target SHA-256 must match latest approved note_sha256
    expected_note_sha = _extract_expected_note_sha256(prev_approved)
    actual_note_sha = hashlib.sha256(existing_bytes).hexdigest()
    if actual_note_sha != expected_note_sha:
        raise OcrIngestError(TARGET_MODIFIED, exit_code=1)

    # 4. Same source (or human-authorized supersede) and unmodified -> safe to replace
    return True, existing_bytes


def _stage_temp_file(
    dir_fd: int,
    prefix: str,
    payload: bytes,
    *,
    error_code: str = UNSAFE_DEST,
) -> str:
    """Create a ``0600`` temp file under ``dir_fd``, write ``payload``, and ``fsync``."""

    for _ in range(8):
        name = f"{prefix}{secrets.token_hex(8)}"
        try:
            fd = os.open(name, _TEMP_CREATE_FLAGS, CANDIDATE_FILE_MODE, dir_fd=dir_fd)
        except FileExistsError:
            continue
        except OSError:
            raise OcrIngestError(error_code, exit_code=1) from None

        try:
            os.fchmod(fd, CANDIDATE_FILE_MODE)
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                count = os.write(fd, view[written:])
                if count <= 0:
                    raise OcrIngestError(error_code, exit_code=1)
                written += count
            os.fsync(fd)
        except OcrIngestError:
            os.close(fd)
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        except OSError:
            os.close(fd)
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass
            raise OcrIngestError(error_code, exit_code=1) from None
        else:
            os.close(fd)
            return name

    raise OcrIngestError(error_code, exit_code=1)


def _fsync_dir(dir_fd: int, *, error_code: str = UNSAFE_DEST) -> None:
    """Fsync a directory fd, tolerating ``EINVAL`` on filesystems that disallow dir fsync."""

    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise OcrIngestError(error_code, exit_code=1) from None


def _install_bytes_atomically(
    dir_fd: int,
    filename: str,
    payload: bytes,
    *,
    tmp_prefix: str,
    error_code: str,
) -> None:
    """Install ``payload`` as ``filename`` via same-dir temp file + ``rename``; raise on failure."""

    tmp_name = _stage_temp_file(dir_fd, tmp_prefix, payload, error_code=error_code)
    try:
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise OcrIngestError(error_code, exit_code=1) from None
    _fsync_dir(dir_fd, error_code=error_code)


def _unlink_strict(dir_fd: int, filename: str, *, error_code: str) -> None:
    """Remove ``filename`` (absent is fine) and fsync the directory; raise on failure."""

    try:
        os.unlink(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except OSError:
        raise OcrIngestError(error_code, exit_code=1) from None
    _fsync_dir(dir_fd, error_code=error_code)


def _backup_name(cid: str, kind: str) -> str:
    return f"{PUBLISH_MARKER_PREFIX}{cid}.{kind}"


def _write_backup(candidates_dir_fd: int, cid: str, kind: str, payload: bytes) -> None:
    """Durably keep the pre-publish bytes of a target in the (0700) candidates root."""

    _install_bytes_atomically(
        candidates_dir_fd,
        _backup_name(cid, kind),
        payload,
        tmp_prefix=f".tmp-publish-{cid}-",
        error_code=INTERNAL_ERROR,
    )


def _read_backup(candidates_dir_fd: int, cid: str, kind: str, expected_sha: str) -> bytes:
    data = _read_optional_regular_file_nofollow(
        _backup_name(cid, kind),
        dir_fd=candidates_dir_fd,
        unsafe_code=PUBLISH_CONFLICT,
    )
    if data is None or hashlib.sha256(data).hexdigest() != expected_sha:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    return data


def _remove_temp_residue(dir_fd: int, prefixes: Sequence[str]) -> None:
    """Best-effort removal of this candidate's ``.tmp-*`` files left by a killed approve."""

    try:
        names = os.listdir(dir_fd)
    except OSError:
        return
    removed = False
    for name in names:
        if not any(
            name.startswith(prefix) and _TEMP_SUFFIX_RE.match(name[len(prefix) :])
            for prefix in prefixes
        ):
            continue
        try:
            st = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISREG(st.st_mode):
                os.unlink(name, dir_fd=dir_fd)
                removed = True
        except OSError:
            continue
    if removed:
        try:
            os.fsync(dir_fd)
        except OSError:
            pass


def _finish_publish_cleanup(candidates_dir_fd: int, cid: str) -> None:
    """Drop backups and temp residue first, the marker last (marker = "not finished")."""

    for kind in (_BACKUP_OLD_NOTE, _BACKUP_OLD_META):
        try:
            os.unlink(_backup_name(cid, kind), dir_fd=candidates_dir_fd)
        except OSError:
            pass
    _remove_temp_residue(candidates_dir_fd, (f".tmp-publish-{cid}-",))
    try:
        os.fsync(candidates_dir_fd)
    except OSError:
        pass
    _unlink_publish_marker(candidates_dir_fd, cid)


def _rollback_files(
    *,
    dest_dir_fd: int,
    meta_dir_fd: int,
    cid: str,
    note_filename: str,
    sidecar_filename: str,
    undo_note: bool,
    old_note_bytes: bytes | None,
    undo_meta: bool,
    old_sidecar_bytes: bytes | None,
    meta_is_final: bool,
    interim_sidecar_bytes: bytes,
) -> None:
    """Put note and sidecar back to their pre-publish bytes; raise if any step fails.

    While the note is being put back the sidecar is first made ``local-private``
    (the interim sidecar), so at no instant does the catalog see a note under a
    looser privacy than the strictest of the old and new versions.

    When neither file existed before (a new publish), the sidecar goes first and
    the note second (r3, M-c): a note without a sidecar is catalogued as
    ``local-private``, while a sidecar without its note makes the whole catalog
    build fail with ``unknown_note_sidecar``.
    """

    if undo_note and old_note_bytes is None and undo_meta and old_sidecar_bytes is None:
        _unlink_strict(meta_dir_fd, sidecar_filename, error_code=UNSAFE_VAULT)
        _maybe_fail_approve("rollback_after_meta_removed")
        _unlink_strict(dest_dir_fd, note_filename, error_code=UNSAFE_DEST)
        _maybe_fail_approve("rollback_after_note")
        return
    if undo_note and meta_is_final:
        _install_bytes_atomically(
            meta_dir_fd,
            sidecar_filename,
            interim_sidecar_bytes,
            tmp_prefix=f".tmp-meta-{cid}-",
            error_code=UNSAFE_VAULT,
        )
        _maybe_fail_approve("rollback_after_interim")
    if undo_note:
        if old_note_bytes is not None:
            _install_bytes_atomically(
                dest_dir_fd,
                note_filename,
                old_note_bytes,
                tmp_prefix=f".tmp-note-{cid}-",
                error_code=UNSAFE_DEST,
            )
        else:
            _unlink_strict(dest_dir_fd, note_filename, error_code=UNSAFE_DEST)
        _maybe_fail_approve("rollback_after_note")
    if undo_meta:
        if old_sidecar_bytes is not None:
            _install_bytes_atomically(
                meta_dir_fd,
                sidecar_filename,
                old_sidecar_bytes,
                tmp_prefix=f".tmp-meta-{cid}-",
                error_code=UNSAFE_VAULT,
            )
        else:
            _unlink_strict(meta_dir_fd, sidecar_filename, error_code=UNSAFE_VAULT)


def _write_publish_marker(candidates_dir_fd: int, cid: str, data: Mapping[str, Any]) -> None:
    payload = (json.dumps(dict(data), ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    marker_name = _publish_marker_name(cid)
    tmp_name = _stage_temp_file(
        candidates_dir_fd,
        f".tmp-publish-{cid}-",
        payload,
        error_code=INTERNAL_ERROR,
    )
    try:
        os.replace(
            tmp_name,
            marker_name,
            src_dir_fd=candidates_dir_fd,
            dst_dir_fd=candidates_dir_fd,
        )
        _fsync_dir(candidates_dir_fd, error_code=INTERNAL_ERROR)
    except OSError:
        try:
            os.unlink(tmp_name, dir_fd=candidates_dir_fd)
        except OSError:
            pass
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None


def _read_publish_marker(candidates_dir_fd: int, cid: str) -> dict[str, Any] | None:
    marker_name = _publish_marker_name(cid)
    raw = _read_optional_regular_file_nofollow(
        marker_name,
        dir_fd=candidates_dir_fd,
        unsafe_code=PUBLISH_CONFLICT,
        max_bytes=MAX_CONFIG_BYTES,
    )
    if raw is None:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1) from None
    if not isinstance(parsed, dict):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    return parsed


def _unlink_publish_marker(candidates_dir_fd: int, cid: str) -> None:
    marker_name = _publish_marker_name(cid)
    try:
        os.unlink(marker_name, dir_fd=candidates_dir_fd)
    except FileNotFoundError:
        return
    except OSError:
        return
    try:
        os.fsync(candidates_dir_fd)
    except OSError:
        pass


def _verify_dir_chain_identity(
    root_path: Path,
    segments: Sequence[str],
    expected_root_fd: int,
    expected_leaf_fd: int,
    *,
    error_code: str = UNSAFE_DEST,
) -> None:
    """Re-walk ``root_path/segments`` with ``O_NOFOLLOW`` and confirm inode identity."""

    fresh_root_fd = _open_dir_nofollow(root_path, error_code=error_code, exit_code=1)
    fresh_leaf_fd: int | None = None
    try:
        old_root_st = os.fstat(expected_root_fd)
        new_root_st = os.fstat(fresh_root_fd)
        if (old_root_st.st_dev, old_root_st.st_ino) != (new_root_st.st_dev, new_root_st.st_ino):
            raise OcrIngestError(error_code, exit_code=1)

        fresh_leaf_fd = _verify_existing_dest_prefix(
            fresh_root_fd, segments, error_code=error_code
        )
        if fresh_leaf_fd is None:
            raise OcrIngestError(error_code, exit_code=1)

        old_leaf_st = os.fstat(expected_leaf_fd)
        new_leaf_st = os.fstat(fresh_leaf_fd)
        if (old_leaf_st.st_dev, old_leaf_st.st_ino) != (new_leaf_st.st_dev, new_leaf_st.st_ino):
            raise OcrIngestError(error_code, exit_code=1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(error_code, exit_code=1) from None
    finally:
        if fresh_leaf_fd is not None:
            os.close(fresh_leaf_fd)
        os.close(fresh_root_fd)


def _render_sidecar(rel_path: str, privacy: str) -> bytes:
    """Render a ``catalog-store-v1`` section 5 note sidecar."""

    dumped = yaml.safe_dump(
        {
            "path": rel_path,
            "tenant": "",
            "privacy": privacy,
            "about": [],
        },
        sort_keys=False,
        allow_unicode=True,
        width=10000,
    )
    return f"---\n{dumped}---\n".encode()


def _validate_path_arg(value: object, *, error_code: str, exit_code: int) -> Path:
    if not isinstance(value, Path):
        raise OcrIngestError(error_code, exit_code=exit_code)
    raw = str(value)
    if not raw or "\x00" in raw:
        raise OcrIngestError(error_code, exit_code=exit_code)
    return value


def _marker_exists_readonly(candidates_path: Path, cid: str) -> bool:
    try:
        os.lstat(candidates_path / _publish_marker_name(cid))
        return True
    except OSError:
        return False


def _remove_candidate_dir(
    candidates_path: Path,
    cid: str,
    expected_stat: os.stat_result | None,
) -> None:
    cand_path = candidates_path / cid
    try:
        live_cand_st = os.lstat(cand_path)
    except FileNotFoundError:
        return
    except OSError:
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None

    if stat.S_ISLNK(live_cand_st.st_mode) or not stat.S_ISDIR(live_cand_st.st_mode):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
    if expected_stat is not None and (live_cand_st.st_dev, live_cand_st.st_ino) != (
        expected_stat.st_dev,
        expected_stat.st_ino,
    ):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)

    try:
        shutil.rmtree(cand_path)
    except OSError:
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None


def _move_candidate_to_trash(
    candidates_path: Path,
    cid: str,
    expected_stat: os.stat_result | None,
) -> None:
    """Move an unreadable candidate directory into ``_trash`` instead of deleting it.

    Used when a committed publish is finished but the candidate can no longer
    be read (a kill inside the post-commit removal, or a candidate someone
    damaged). Its bytes stay recoverable under ``_trash/<id>-<UTC>`` (int082b
    N-a); the same symlink and identity checks as the delete apply.
    """

    cand_path = candidates_path / cid
    try:
        live_cand_st = os.lstat(cand_path)
    except FileNotFoundError:
        return
    except OSError:
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None

    if stat.S_ISLNK(live_cand_st.st_mode) or not stat.S_ISDIR(live_cand_st.st_mode):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
    if expected_stat is not None and (live_cand_st.st_dev, live_cand_st.st_ino) != (
        expected_stat.st_dev,
        expected_stat.st_ino,
    ):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)

    trash_root = _ensure_trash_dir(candidates_path)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final_name = _pick_trash_name(trash_root, f"{cid}-{stamp}")
    try:
        os.rename(cand_path, trash_root / final_name)
    except OSError:
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None
    _fsync_dir_path(trash_root)
    _fsync_dir_path(candidates_path)


def _build_approve_result(
    *,
    cid: str,
    rel: str,
    sidecar_filename: str,
    note_sha256: str,
    privacy: str,
    replaces: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "approved",
        "id": cid,
        "path": rel,
        "sidecar": f"{_NOTE_META_DIRNAME}/{sidecar_filename}",
        "note_sha256": note_sha256,
        "privacy": privacy,
    }
    if replaces is not None:
        result["replaces"] = replaces
    return result


@dataclass(frozen=True)
class _PublishMarker:
    """Validated ``.publish-<id>.json``: everything needed to finish or undo a publish."""

    path: str
    note_sha256: str
    sidecar_sha256: str
    source_sha256: str
    target_existed_before: bool
    old_note_sha256: str | None
    old_sidecar_sha256: str | None
    interim_sidecar_sha256: str | None
    privacy: str | None
    replaces: str | None
    ledger_count_before: int


def _marker_sha(raw: Mapping[str, Any], key: str, *, optional: bool) -> str | None:
    value = raw.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _SHA256_HEX_RE.match(value):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    return value


def _validate_marker_rel(raw_path: object, dest_segments: Sequence[str]) -> str:
    """The marker ``path`` must be a plain ``<dest>/<name>.md`` under the human's ``--dest``."""

    if not isinstance(raw_path, str) or unicodedata.normalize("NFC", raw_path) != raw_path:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    parts = raw_path.split("/")
    if tuple(parts[:-1]) != tuple(dest_segments):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    name = parts[-1]
    if (
        not name.endswith(".md")
        or len(name) <= len(".md")
        or name.startswith(".")
        or "\\" in name
        or len(name.encode("utf-8")) > _MAX_NAME_BYTES
        or any(unicodedata.category(ch)[0] == "C" for ch in name)
    ):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    return raw_path


def _parse_publish_marker(
    raw: Mapping[str, Any], cid: str, dest_segments: Sequence[str]
) -> _PublishMarker:
    if raw.get("id") != cid:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    path = _validate_marker_rel(raw.get("path"), dest_segments)
    target_existed_before = raw.get("target_existed_before")
    if not isinstance(target_existed_before, bool):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    version = raw.get("version")
    if version is None:
        # Marker written before r2 (no backups, no interim sidecar).
        legacy = True
    elif version == _MARKER_VERSION and not isinstance(version, bool):
        legacy = False
    else:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    privacy = raw.get("privacy")
    if privacy is not None and privacy not in CANONICAL_PRIVACY_CLASSES:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    replaces = raw.get("replaces")
    if replaces is not None and replaces != path:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    old_note_sha = _marker_sha(raw, "old_note_sha256", optional=True)
    if not legacy and target_existed_before != (old_note_sha is not None):
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    # Only ledger records appended after the marker was written can be this
    # publish's commit (r3, I-A): an identical earlier approval of the same
    # bytes (``add --force`` of the same file) must not count as one.
    count_before = raw.get("ledger_count_before")
    if isinstance(count_before, bool) or not isinstance(count_before, int):
        if not legacy:
            raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
        count_before = 0
    if count_before < 0:
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    return _PublishMarker(
        path=path,
        note_sha256=str(_marker_sha(raw, "note_sha256", optional=False)),
        sidecar_sha256=str(_marker_sha(raw, "sidecar_sha256", optional=False)),
        source_sha256=str(_marker_sha(raw, "source_sha256", optional=False)),
        target_existed_before=target_existed_before,
        old_note_sha256=old_note_sha,
        old_sidecar_sha256=_marker_sha(raw, "old_sidecar_sha256", optional=True),
        interim_sidecar_sha256=(
            None if legacy else _marker_sha(raw, "interim_sidecar_sha256", optional=False)
        ),
        privacy=privacy if isinstance(privacy, str) else None,
        replaces=replaces if isinstance(replaces, str) else None,
        ledger_count_before=count_before,
    )


def _recover_interrupted_publish(
    raw_marker: Mapping[str, Any],
    *,
    cid: str,
    dest_segments: Sequence[str],
    allow_supersede: bool,
    notes_root_fd: int,
    vault_fd: int,
    candidates_path: Path,
    candidates_dir_fd: int,
    cand_dir_fd: int,
    cand_dir_stat: os.stat_result | None,
) -> dict[str, Any] | None:
    """Finish (after the commit point) or undo (before it) an interrupted publish.

    Returns the approve result when the ledger already holds the commit; returns
    ``None`` after putting the note and sidecar back to their pre-publish bytes,
    so the caller runs the normal publish path (with every Q-A10 check) again.
    Anything it cannot recognise stops with ``publish_conflict`` and writes nothing.
    """

    marker = _parse_publish_marker(raw_marker, cid, dest_segments)
    rel = marker.path
    note_filename = rel.rsplit("/", 1)[-1]
    sidecar_filename = f"{hashlib.sha256(rel.encode('utf-8')).hexdigest()}.md"

    cand_privacy: str | None = None
    cand_supersedes: str | None = None
    # A kill inside the post-commit rmtree leaves a half-removed candidate
    # directory; that must not block finishing a committed publish (r3, M-d).
    # The error is raised below unless the ledger shows the commit.
    cand_unreadable: OcrIngestError | None = None
    if cand_dir_fd >= 0:
        try:
            raw_note_bytes, read_privacy, title, source_sha256, cand_supersedes = (
                _read_and_validate_candidate(cand_dir_fd, cid)
            )
        except OcrIngestError as exc:
            if exc.code not in (INVALID_CANDIDATE, UNSAFE_CANDIDATE):
                raise
            cand_unreadable = exc
        else:
            cand_privacy = read_privacy
            expected_rel = note_rel_path(dest_segments, make_slug(title, cid))
            if (
                expected_rel != rel
                or hashlib.sha256(raw_note_bytes).hexdigest() != marker.note_sha256
                or hashlib.sha256(_render_sidecar(rel, read_privacy)).hexdigest()
                != marker.sidecar_sha256
                or source_sha256 != marker.source_sha256
                or (marker.privacy is not None and marker.privacy != read_privacy)
            ):
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)

    ledger = read_ledger(candidates_path)
    if marker.ledger_count_before > len(ledger):
        # The ledger is append-only under the candidates lock; a shorter one
        # than the marker saw was rewritten behind our back.  Stop.
        raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
    committed = any(
        rec.get("event") == "approved"
        and rec.get("id") == cid
        and rec.get("path") == rel
        and rec.get("note_sha256") == marker.note_sha256
        and rec.get("source_sha256") == marker.source_sha256
        for rec in ledger[marker.ledger_count_before :]
    )
    if cand_unreadable is not None and not committed:
        raise cand_unreadable

    rec_dest_fd = _verify_existing_dest_prefix(notes_root_fd, dest_segments, error_code=UNSAFE_DEST)
    rec_meta_fd: int | None = None
    try:
        rec_meta_fd = _verify_existing_dest_prefix(
            vault_fd, (_NOTE_META_DIRNAME,), error_code=UNSAFE_VAULT
        )

        if committed:
            # The ledger record alone does not prove the publish is on disk: a
            # forged marker plus a forged record would otherwise "finish" a
            # publish that never happened.  The note and the final sidecar must
            # hold exactly the bytes the marker names (int082b N-a).
            committed_note = (
                _read_optional_regular_file_nofollow(
                    note_filename, dir_fd=rec_dest_fd, unsafe_code=UNSAFE_DEST
                )
                if rec_dest_fd is not None
                else None
            )
            committed_sidecar = (
                _read_optional_regular_file_nofollow(
                    sidecar_filename, dir_fd=rec_meta_fd, unsafe_code=UNSAFE_VAULT
                )
                if rec_meta_fd is not None
                else None
            )
            if (
                committed_note is None
                or hashlib.sha256(committed_note).hexdigest() != marker.note_sha256
                or committed_sidecar is None
                or hashlib.sha256(committed_sidecar).hexdigest() != marker.sidecar_sha256
            ):
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            privacy_out = marker.privacy or cand_privacy
            if privacy_out is None:
                side_meta, _ = parse_frontmatter(committed_sidecar)
                value = side_meta.get("privacy")
                if isinstance(value, str) and value in CANONICAL_PRIVACY_CLASSES:
                    privacy_out = value
            if privacy_out is None:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            if cand_unreadable is not None:
                # Never rmtree a candidate we could not read: keep its bytes.
                _move_candidate_to_trash(candidates_path, cid, cand_dir_stat)
            else:
                _remove_candidate_dir(candidates_path, cid, cand_dir_stat)
            _maybe_fail_approve("after_candidate_removed")
            if rec_dest_fd is not None:
                _remove_temp_residue(rec_dest_fd, (f".tmp-note-{cid}-",))
            if rec_meta_fd is not None:
                _remove_temp_residue(rec_meta_fd, (f".tmp-meta-{cid}-",))
            _finish_publish_cleanup(candidates_dir_fd, cid)
            return _build_approve_result(
                cid=cid,
                rel=rel,
                sidecar_filename=sidecar_filename,
                note_sha256=marker.note_sha256,
                privacy=privacy_out,
                replaces=marker.replaces,
            )

        # Not committed: only the human-run approve may undo, and only for a
        # candidate that is still here (its bytes are what the marker names).
        if cand_dir_fd < 0:
            raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)

        disk_note: bytes | None = None
        if rec_dest_fd is not None:
            disk_note = _read_optional_regular_file_nofollow(
                note_filename, dir_fd=rec_dest_fd, unsafe_code=UNSAFE_DEST
            )
        disk_sidecar = None
        if rec_meta_fd is not None:
            disk_sidecar = _read_optional_regular_file_nofollow(
                sidecar_filename, dir_fd=rec_meta_fd, unsafe_code=UNSAFE_VAULT
            )

        # Classify the note: absent / new / old; anything else is a human edit.
        if disk_note is None:
            if marker.target_existed_before:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            note_state = "absent"
        else:
            disk_note_sha = hashlib.sha256(disk_note).hexdigest()
            # "old" first: when old and new bytes are equal nothing needs undoing.
            if marker.target_existed_before and disk_note_sha == marker.old_note_sha256:
                note_state = "old"
            elif disk_note_sha == marker.note_sha256:
                note_state = "new"
            else:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)

        # Classify the sidecar: old (incl. absent) / interim / new.
        if disk_sidecar is None:
            if marker.old_sidecar_sha256 is not None:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            meta_state = "old"
        else:
            disk_meta_sha = hashlib.sha256(disk_sidecar).hexdigest()
            if disk_meta_sha == marker.old_sidecar_sha256:
                meta_state = "old"
            elif disk_meta_sha == marker.sidecar_sha256:
                meta_state = "new"
            elif disk_meta_sha == marker.interim_sidecar_sha256:
                meta_state = "interim"
            else:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)

        # Q-A10 on the pre-publish state before any undo (also covers what used
        # to be the "backfill" branch): the bytes we would put back, or the note
        # we would remove, must be ones the ledger vouches for.
        prev_approved = latest_approved_for_path(ledger, rel)
        if marker.target_existed_before or (note_state == "new" and prev_approved is not None):
            if prev_approved is None:
                raise OcrIngestError(TARGET_MODIFIED, exit_code=1)
            same_source = _extract_expected_source_sha256(prev_approved) == marker.source_sha256
            supersedes_matches = cand_supersedes is not None and cand_supersedes == rel
            if not same_source and not (supersedes_matches and allow_supersede):
                raise OcrIngestError(
                    TARGET_EXISTS,
                    exit_code=1,
                    replaces=rel if supersedes_matches else None,
                )
            pre_note_sha = (
                marker.old_note_sha256
                if marker.target_existed_before
                else marker.note_sha256
            )
            if pre_note_sha != _extract_expected_note_sha256(prev_approved):
                raise OcrIngestError(TARGET_MODIFIED, exit_code=1)

        undo_note = note_state == "new"
        undo_meta = meta_state != "old"
        old_note_bytes: bytes | None = None
        if undo_note and marker.target_existed_before:
            if marker.old_note_sha256 is None:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            old_note_bytes = _read_backup(
                candidates_dir_fd, cid, _BACKUP_OLD_NOTE, marker.old_note_sha256
            )
        old_sidecar_bytes: bytes | None = None
        if undo_meta and marker.old_sidecar_sha256 is not None:
            old_sidecar_bytes = _read_backup(
                candidates_dir_fd, cid, _BACKUP_OLD_META, marker.old_sidecar_sha256
            )
        interim_bytes = _render_sidecar(rel, _INTERIM_PRIVACY)
        if (
            marker.interim_sidecar_sha256 is not None
            and hashlib.sha256(interim_bytes).hexdigest() != marker.interim_sidecar_sha256
        ):
            raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)

        if undo_note or undo_meta:
            if rec_dest_fd is None and undo_note:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            if rec_meta_fd is None and undo_meta:
                raise OcrIngestError(PUBLISH_CONFLICT, exit_code=1)
            lock_fd = rec_dest_fd if rec_dest_fd is not None else rec_meta_fd
            assert lock_fd is not None
            with _dest_dir_lock(lock_fd):
                _rollback_files(
                    dest_dir_fd=rec_dest_fd if rec_dest_fd is not None else -1,
                    meta_dir_fd=rec_meta_fd if rec_meta_fd is not None else -1,
                    cid=cid,
                    note_filename=note_filename,
                    sidecar_filename=sidecar_filename,
                    undo_note=undo_note,
                    old_note_bytes=old_note_bytes,
                    undo_meta=undo_meta,
                    old_sidecar_bytes=old_sidecar_bytes,
                    meta_is_final=meta_state == "new",
                    interim_sidecar_bytes=interim_bytes,
                )
        if rec_dest_fd is not None:
            _remove_temp_residue(rec_dest_fd, (f".tmp-note-{cid}-",))
        if rec_meta_fd is not None:
            _remove_temp_residue(rec_meta_fd, (f".tmp-meta-{cid}-",))
        _finish_publish_cleanup(candidates_dir_fd, cid)
        return None
    finally:
        if rec_meta_fd is not None:
            os.close(rec_meta_fd)
        if rec_dest_fd is not None:
            os.close(rec_dest_fd)


def approve_candidate(
    candidate_id: str,
    *,
    candidates_dir: Path,
    notes_root: Path,
    vault: Path,
    dest: str | None,
    allow_supersede: bool = False,
    before_replace_hook: Callable[[], None] | None = None,
    after_final_check_hook: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Approve one pending candidate into ``notes_root/<dest>`` and ``vault/note-meta``.

    Fail-closed on all path, privacy, candidate, source-identity, and human-edit checks;
    uses ``ledger.jsonl`` ``approved`` record as the single commit point and leaves
    the entire workspace byte-identical on any pre-commit refusal.
    """

    cid = validate_candidate_id(candidate_id)
    dest_segments = validate_dest_subdir(dest)
    candidates_path = _validate_path_arg(candidates_dir, error_code=INVALID_CONFIG, exit_code=2)
    notes_root_path = _validate_path_arg(notes_root, error_code=UNSAFE_DEST, exit_code=1)
    vault_path = _validate_path_arg(vault, error_code=UNSAFE_VAULT, exit_code=1)

    # Decision 2: reject queue/notes overlap before any lock, symlink rejection, or write.
    check_queue_not_overlapping_notes(candidates_path, (notes_root_path,))

    notes_root_fd = _open_dir_nofollow(notes_root_path, error_code=UNSAFE_DEST, exit_code=1)
    vault_fd = -1
    try:
        preflight_dest_fd = _verify_existing_dest_prefix(
            notes_root_fd, dest_segments, error_code=UNSAFE_DEST
        )
        if preflight_dest_fd is not None:
            os.close(preflight_dest_fd)

        vault_fd = _open_dir_nofollow(vault_path, error_code=UNSAFE_VAULT, exit_code=1)
        preflight_meta_fd = _verify_existing_dest_prefix(
            vault_fd, (_NOTE_META_DIRNAME,), error_code=UNSAFE_VAULT
        )
        if preflight_meta_fd is not None:
            os.close(preflight_meta_fd)

        # Pre-lock read-only validation: never create .ledger.lock or touch files on error.
        try:
            cand_root_st = os.lstat(candidates_path)
        except FileNotFoundError:
            raise OcrIngestError(NOT_FOUND, exit_code=1) from None
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
        if stat.S_ISLNK(cand_root_st.st_mode) or not stat.S_ISDIR(cand_root_st.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)

        cand_path_pre = candidates_path / cid
        has_marker_pre = _marker_exists_readonly(candidates_path, cid)
        has_pending_trash_pre = has_any_pending_trash(candidates_path)

        try:
            cand_st_pre = os.lstat(cand_path_pre)
        except FileNotFoundError:
            cand_st_pre = None
        except OSError:
            raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None

        if cand_st_pre is not None:
            if stat.S_ISLNK(cand_st_pre.st_mode) or not stat.S_ISDIR(cand_st_pre.st_mode):
                raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
        elif not has_marker_pre and not has_pending_trash_pre:
            raise OcrIngestError(NOT_FOUND, exit_code=1)

        # Read-only preflight check when no recovery is pending so refusals never touch lock.
        if cand_st_pre is not None and not has_marker_pre and not has_pending_trash_pre:
            pre_cand_fd = _open_dir_nofollow(
                cand_path_pre,
                error_code=UNSAFE_CANDIDATE,
                missing_code=NOT_FOUND,
                exit_code=1,
            )
            try:
                pre_note, _pre_priv, pre_title, pre_src_sha, pre_supersedes = (
                    _read_and_validate_candidate(pre_cand_fd, cid)
                )
            finally:
                os.close(pre_cand_fd)
            del pre_note
            pre_slug = make_slug(pre_title, cid)
            pre_note_name = f"{pre_slug}.md"
            pre_rel = note_rel_path(dest_segments, pre_slug)
            pre_rel_sha = hashlib.sha256(pre_rel.encode("utf-8")).hexdigest()
            pre_sidecar_name = f"{pre_rel_sha}.md"
            pre_ledger = read_ledger(candidates_path)
            pre_prev = latest_approved_for_path(pre_ledger, pre_rel)

            pre_dest_fd = _verify_existing_dest_prefix(
                notes_root_fd, dest_segments, error_code=UNSAFE_DEST
            )
            if pre_dest_fd is not None:
                try:
                    _check_target_for_publish(
                        pre_dest_fd,
                        pre_note_name,
                        rel=pre_rel,
                        prev_approved=pre_prev,
                        source_sha256=pre_src_sha,
                        supersedes=pre_supersedes,
                        allow_supersede=allow_supersede,
                    )
                finally:
                    os.close(pre_dest_fd)

            pre_meta_fd = _verify_existing_dest_prefix(
                vault_fd, (_NOTE_META_DIRNAME,), error_code=UNSAFE_VAULT
            )
            if pre_meta_fd is not None:
                try:
                    _read_optional_regular_file_nofollow(
                        pre_sidecar_name,
                        dir_fd=pre_meta_fd,
                        unsafe_code=UNSAFE_VAULT,
                    )
                finally:
                    os.close(pre_meta_fd)

        with candidates_lock(candidates_path):
            recover_pending_trash(candidates_path)

            candidates_dir_fd = _open_dir_nofollow(
                candidates_path,
                error_code=INVALID_CONFIG,
                missing_code=NOT_FOUND,
                exit_code=1,
            )
            cand_dir_fd = -1
            dest_dir_fd = -1
            meta_dir_fd = -1
            tmp_note_name: str | None = None
            tmp_meta_name: str | None = None
            try:
                marker = _read_publish_marker(candidates_dir_fd, cid)

                # Validate candidate directory (must exist unless marker recovery after removal)
                cand_dir_stat: os.stat_result | None = None
                try:
                    raw_cand_st = os.lstat(cid, dir_fd=candidates_dir_fd)
                except FileNotFoundError:
                    raw_cand_st = None
                except OSError:
                    raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None

                if raw_cand_st is not None:
                    if stat.S_ISLNK(raw_cand_st.st_mode) or not stat.S_ISDIR(raw_cand_st.st_mode):
                        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
                    cand_dir_fd = _open_dir_nofollow(
                        cid,
                        dir_fd=candidates_dir_fd,
                        error_code=UNSAFE_CANDIDATE,
                        missing_code=NOT_FOUND,
                        exit_code=1,
                    )
                    try:
                        cand_dir_stat = os.fstat(cand_dir_fd)
                    except OSError:
                        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None
                elif marker is None:
                    raise OcrIngestError(NOT_FOUND, exit_code=1)

                # Recovery path when an interrupted publish marker exists
                if marker is not None:
                    recovered = _recover_interrupted_publish(
                        marker,
                        cid=cid,
                        dest_segments=dest_segments,
                        allow_supersede=allow_supersede,
                        notes_root_fd=notes_root_fd,
                        vault_fd=vault_fd,
                        candidates_path=candidates_path,
                        candidates_dir_fd=candidates_dir_fd,
                        cand_dir_fd=cand_dir_fd,
                        cand_dir_stat=cand_dir_stat,
                    )
                    if recovered is not None:
                        return recovered
                    # Undone: the note and sidecar hold their pre-publish bytes and
                    # the marker is gone; publish again with every check.

                # Normal publish path
                raw_note_bytes, privacy, title, source_sha256, supersedes = (
                    _read_and_validate_candidate(cand_dir_fd, cid)
                )

                slug = make_slug(title, cid)
                note_filename = f"{slug}.md"
                rel = note_rel_path(dest_segments, slug)
                rel_sha256 = hashlib.sha256(rel.encode("utf-8")).hexdigest()
                sidecar_filename = f"{rel_sha256}.md"
                note_sha256 = hashlib.sha256(raw_note_bytes).hexdigest()
                sidecar_bytes = _render_sidecar(rel, privacy)
                sidecar_sha256 = hashlib.sha256(sidecar_bytes).hexdigest()

                ledger = read_ledger(candidates_path)
                prev_approved = latest_approved_for_path(ledger, rel)

                target_existed_before = False
                old_note_bytes: bytes | None = None
                existing_dest_fd = _verify_existing_dest_prefix(
                    notes_root_fd, dest_segments, error_code=UNSAFE_DEST
                )
                if existing_dest_fd is not None:
                    try:
                        target_existed_before, old_note_bytes = _check_target_for_publish(
                            existing_dest_fd,
                            note_filename,
                            rel=rel,
                            prev_approved=prev_approved,
                            source_sha256=source_sha256,
                            supersedes=supersedes,
                            allow_supersede=allow_supersede,
                        )
                    finally:
                        os.close(existing_dest_fd)

                old_sidecar_bytes: bytes | None = None
                existing_meta_fd = _verify_existing_dest_prefix(
                    vault_fd, (_NOTE_META_DIRNAME,), error_code=UNSAFE_VAULT
                )
                if existing_meta_fd is not None:
                    try:
                        old_sidecar_bytes = _read_optional_regular_file_nofollow(
                            sidecar_filename,
                            dir_fd=existing_meta_fd,
                            unsafe_code=UNSAFE_VAULT,
                        )
                    finally:
                        os.close(existing_meta_fd)

                dest_dir_fd = _ensure_dir_chain_nofollow(
                    notes_root_fd,
                    dest_segments,
                    dir_mode=_DEST_DIR_MODE,
                    enforce_mode_on_create=False,
                    error_code=UNSAFE_DEST,
                )
                meta_dir_fd = _ensure_dir_chain_nofollow(
                    vault_fd,
                    (_NOTE_META_DIRNAME,),
                    dir_mode=CANDIDATE_DIR_MODE,
                    enforce_mode_on_create=True,
                    error_code=UNSAFE_VAULT,
                )

                # Temp names carry the candidate id so a later approve can clear
                # what a killed one left behind.
                _remove_temp_residue(dest_dir_fd, (f".tmp-note-{cid}-",))
                _remove_temp_residue(meta_dir_fd, (f".tmp-meta-{cid}-",))
                tmp_note_name = _stage_temp_file(
                    dest_dir_fd, f".tmp-note-{cid}-", raw_note_bytes, error_code=UNSAFE_DEST
                )
                tmp_meta_name = _stage_temp_file(
                    meta_dir_fd, f".tmp-meta-{cid}-", sidecar_bytes, error_code=UNSAFE_VAULT
                )

                with _dest_dir_lock(dest_dir_fd):
                    if before_replace_hook is not None:
                        before_replace_hook()

                    _verify_dir_chain_identity(
                        notes_root_path,
                        dest_segments,
                        notes_root_fd,
                        dest_dir_fd,
                        error_code=UNSAFE_DEST,
                    )
                    _verify_dir_chain_identity(
                        vault_path,
                        (_NOTE_META_DIRNAME,),
                        vault_fd,
                        meta_dir_fd,
                        error_code=UNSAFE_VAULT,
                    )
                    target_existed_now, current_old_note_bytes = _check_target_for_publish(
                        dest_dir_fd,
                        note_filename,
                        rel=rel,
                        prev_approved=prev_approved,
                        source_sha256=source_sha256,
                        supersedes=supersedes,
                        allow_supersede=allow_supersede,
                    )
                    if target_existed_now:
                        target_existed_before = True
                        old_note_bytes = current_old_note_bytes
                        _, old_note_sig = _read_optional_regular_file_with_sig(
                            note_filename,
                            dir_fd=dest_dir_fd,
                            unsafe_code=UNSAFE_DEST,
                        )
                    else:
                        old_note_sig = None

                    old_sidecar_bytes = _read_optional_regular_file_nofollow(
                        sidecar_filename,
                        dir_fd=meta_dir_fd,
                        unsafe_code=UNSAFE_VAULT,
                    )

                    # Every replacement names the replaced path, not only the
                    # ones that carry ``supersedes`` (M-1).
                    replaces_rel = rel if target_existed_before else None
                    interim_sidecar_bytes = _render_sidecar(rel, _INTERIM_PRIVACY)

                    # The marker goes down before anything in the notes tree or
                    # vault changes; it says "publish in progress" until the
                    # ledger commit, and carries every hash needed to finish or
                    # undo after a crash (I-1).
                    _write_publish_marker(
                        candidates_dir_fd,
                        cid,
                        {
                            "version": _MARKER_VERSION,
                            "state": "in_progress",
                            "id": cid,
                            "path": rel,
                            "privacy": privacy,
                            "note_sha256": note_sha256,
                            "sidecar_sha256": sidecar_sha256,
                            "interim_sidecar_sha256": hashlib.sha256(
                                interim_sidecar_bytes
                            ).hexdigest(),
                            "source_sha256": source_sha256,
                            "target_existed_before": target_existed_before,
                            "old_note_sha256": (
                                hashlib.sha256(old_note_bytes).hexdigest()
                                if target_existed_before and old_note_bytes is not None
                                else None
                            ),
                            "old_sidecar_sha256": (
                                hashlib.sha256(old_sidecar_bytes).hexdigest()
                                if old_sidecar_bytes is not None
                                else None
                            ),
                            "replaces": replaces_rel,
                            "ledger_count_before": len(ledger),
                        },
                    )

                    note_installed = False
                    meta_stage = "none"
                    ledger_committed = False
                    try:
                        _maybe_fail_approve("after_marker")
                        if target_existed_before and old_note_bytes is not None:
                            _write_backup(
                                candidates_dir_fd, cid, _BACKUP_OLD_NOTE, old_note_bytes
                            )
                        if old_sidecar_bytes is not None:
                            _write_backup(
                                candidates_dir_fd, cid, _BACKUP_OLD_META, old_sidecar_bytes
                            )
                        _maybe_fail_approve("after_backup")

                        # Interim sidecar first: while the note changes, the catalog
                        # sees it as local-private, never looser than old or new.
                        # A brand-new target with no sidecar yet gets none until
                        # the note is in place (r3, M-c): without a sidecar the
                        # catalog already holds the note as local-private, and a
                        # sidecar whose note is missing fails the whole catalog.
                        if target_existed_before or old_sidecar_bytes is not None:
                            _install_bytes_atomically(
                                meta_dir_fd,
                                sidecar_filename,
                                interim_sidecar_bytes,
                                tmp_prefix=f".tmp-meta-{cid}-",
                                error_code=UNSAFE_VAULT,
                            )
                            meta_stage = (
                                "final" if interim_sidecar_bytes == sidecar_bytes else "interim"
                            )
                            if meta_stage == "final" and tmp_meta_name is not None:
                                # The staged final sidecar is not needed; drop it
                                # while the marker still names this publish, so
                                # a kill can never strand it (r3, M-f).
                                _unlink_strict(
                                    meta_dir_fd, tmp_meta_name, error_code=UNSAFE_VAULT
                                )
                                tmp_meta_name = None

                        _maybe_fail_approve("before_note_rename")

                        if after_final_check_hook is not None:
                            after_final_check_hook()

                        if not target_existed_before:
                            _install_new_note_no_overwrite(
                                dest_dir_fd, tmp_note_name, note_filename
                            )
                            tmp_note_name = None
                            note_installed = True
                            _fsync_dir(dest_dir_fd, error_code=UNSAFE_DEST)
                        else:
                            live_bytes, live_sig = _read_optional_regular_file_with_sig(
                                note_filename,
                                dir_fd=dest_dir_fd,
                                unsafe_code=UNSAFE_DEST,
                            )
                            if (
                                live_bytes is None
                                or live_sig != old_note_sig
                                or (
                                    old_note_bytes is not None
                                    and hashlib.sha256(live_bytes).hexdigest()
                                    != hashlib.sha256(old_note_bytes).hexdigest()
                                )
                            ):
                                raise OcrIngestError(TARGET_MODIFIED, exit_code=1)
                            os.replace(
                                tmp_note_name,
                                note_filename,
                                src_dir_fd=dest_dir_fd,
                                dst_dir_fd=dest_dir_fd,
                            )
                            tmp_note_name = None
                            note_installed = True
                            _fsync_dir(dest_dir_fd, error_code=UNSAFE_DEST)

                        _maybe_fail_approve("after_note_rename")

                        if meta_stage != "final":
                            assert tmp_meta_name is not None
                            os.replace(
                                tmp_meta_name,
                                sidecar_filename,
                                src_dir_fd=meta_dir_fd,
                                dst_dir_fd=meta_dir_fd,
                            )
                            tmp_meta_name = None
                            meta_stage = "final"
                            _fsync_dir(meta_dir_fd, error_code=UNSAFE_VAULT)

                        _maybe_fail_approve("before_ledger")

                        utc_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                        append_ledger(
                            candidates_path,
                            {
                                "event": "approved",
                                "id": cid,
                                "source_sha256": source_sha256,
                                "path": rel,
                                "note_sha256": note_sha256,
                                "at": utc_iso,
                            },
                        )
                        ledger_committed = True

                        _maybe_fail_approve("after_ledger")

                        _remove_candidate_dir(candidates_path, cid, cand_dir_stat)
                        _maybe_fail_approve("after_candidate_removed")
                        _finish_publish_cleanup(candidates_dir_fd, cid)
                    except BaseException as exc:
                        if not ledger_committed:
                            keep_for_retry = (
                                not target_existed_before
                                and note_installed
                                and meta_stage == "final"
                            )
                            # A new note with its final sidecar stays for the
                            # spec's list warning + approve retry; everything
                            # else is undone now.  If the undo itself fails the
                            # marker and backups stay, so list warns and the next
                            # approve finishes the undo.
                            if not keep_for_retry:
                                try:
                                    _rollback_files(
                                        dest_dir_fd=dest_dir_fd,
                                        meta_dir_fd=meta_dir_fd,
                                        cid=cid,
                                        note_filename=note_filename,
                                        sidecar_filename=sidecar_filename,
                                        undo_note=note_installed,
                                        old_note_bytes=(
                                            old_note_bytes if target_existed_before else None
                                        ),
                                        undo_meta=meta_stage != "none",
                                        old_sidecar_bytes=old_sidecar_bytes,
                                        meta_is_final=meta_stage == "final",
                                        interim_sidecar_bytes=interim_sidecar_bytes,
                                    )
                                except BaseException:
                                    pass
                                else:
                                    _finish_publish_cleanup(candidates_dir_fd, cid)
                        if isinstance(exc, OcrIngestError):
                            raise
                        if isinstance(exc, OSError):
                            raise OcrIngestError(UNSAFE_DEST, exit_code=1) from None
                        raise

                return _build_approve_result(
                    cid=cid,
                    rel=rel,
                    sidecar_filename=sidecar_filename,
                    note_sha256=note_sha256,
                    privacy=privacy,
                    replaces=replaces_rel,
                )
            finally:
                if tmp_note_name is not None and dest_dir_fd >= 0:
                    try:
                        os.unlink(tmp_note_name, dir_fd=dest_dir_fd)
                    except OSError:
                        pass
                if tmp_meta_name is not None and meta_dir_fd >= 0:
                    try:
                        os.unlink(tmp_meta_name, dir_fd=meta_dir_fd)
                    except OSError:
                        pass
                if meta_dir_fd >= 0:
                    os.close(meta_dir_fd)
                if dest_dir_fd >= 0:
                    os.close(dest_dir_fd)
                if cand_dir_fd >= 0:
                    os.close(cand_dir_fd)
                os.close(candidates_dir_fd)
    finally:
        if vault_fd >= 0:
            os.close(vault_fd)
        os.close(notes_root_fd)


def _resolve_path_option(
    cli_value: Path | None,
    config_data: Mapping[str, Any],
    key: str,
) -> Path:
    if cli_value is not None:
        return cli_value
    raw = config_data.get(key)
    if isinstance(raw, Path):
        return raw
    if isinstance(raw, str) and raw.strip() and "\x00" not in raw:
        return Path(raw)
    raise OcrIngestError(INVALID_CONFIG, exit_code=2)


def run_cli(ns: argparse.Namespace) -> int:
    """Execute the ``memfw-ocr-ingest approve`` subcommand."""

    config_data: dict[str, Any] = {}
    config_path = getattr(ns, "config", None)
    if config_path is not None:
        config_data = load_config_file(config_path)

    candidates_dir = _resolve_path_option(
        getattr(ns, "candidates_dir", None),
        config_data,
        "candidates_dir",
    )
    notes_root = _resolve_path_option(
        getattr(ns, "notes_root", None),
        config_data,
        "notes_root",
    )
    vault = _resolve_path_option(
        getattr(ns, "vault", None),
        config_data,
        "vault",
    )
    dest = getattr(ns, "dest", None)
    if dest is None:
        dest = config_data.get("dest")
    if dest is None:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    allow_supersede = bool(getattr(ns, "allow_supersede", False))

    result = approve_candidate(
        getattr(ns, "candidate_id", ""),
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest=dest,
        allow_supersede=allow_supersede,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


__all__ = [
    "approve_candidate",
    "run_cli",
]
