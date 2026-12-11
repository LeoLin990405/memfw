"""Candidate rejection for ``memfw-ocr-ingest reject``."""

from __future__ import annotations

import argparse
import errno
import json
import os
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .config import (
    MAX_CONFIG_BYTES,
    check_queue_not_overlapping_notes,
    collect_notes_roots,
    load_config_file,
    validate_candidate_id,
)
from .errors import (
    INTERNAL_ERROR,
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    NOT_FOUND,
    PUBLISH_IN_PROGRESS,
    UNSAFE_CANDIDATE,
    OcrIngestError,
)
from .ledger import (
    CANDIDATE_DIR_MODE,
    PENDING_TRASH_PREFIX,
    PUBLISH_MARKER_PREFIX,
    PUBLISH_MARKER_SUFFIX,
    TRASH_DIRNAME,
    append_ledger,
    candidates_lock,
    has_any_pending_trash,
    parse_frontmatter,
    recover_pending_trash,
)

CANDIDATE_JSON_FILENAME: Final[str] = "candidate.json"
NOTE_FILENAME: Final[str] = "note.md"
MAX_METADATA_BYTES: Final[int] = MAX_CONFIG_BYTES
_MAX_TRASH_SUFFIX_ATTEMPTS: Final[int] = 10000
_FILE_READ_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)


def _maybe_fail_reject(stage: str) -> None:
    """Test-only failpoint hook gated on both ``MEMFW_TESTING=1`` and stage match."""

    if (
        os.environ.get("MEMFW_TESTING") == "1"
        and os.environ.get("MEMFW_TEST_FAIL_OCR_REJECT") == stage
    ):
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1)


def _resolve_candidates_dir_and_notes(ns: argparse.Namespace) -> tuple[Path, tuple[Path, ...]]:
    """Resolve ``candidates_dir`` and optional ``notes_roots`` from CLI or ``--config``."""

    cfg_data: dict[str, Any] = {}
    cfg_path = getattr(ns, "config", None)
    if cfg_path is not None:
        cfg_data = load_config_file(Path(cfg_path))

    raw = getattr(ns, "candidates_dir", None)
    if raw is None:
        raw = cfg_data.get("candidates_dir")

    if isinstance(raw, Path):
        resolved = raw
    elif isinstance(raw, str):
        if not raw.strip():
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        resolved = Path(raw)
    else:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    raw_str = str(resolved)
    if not raw_str or "\x00" in raw_str:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    notes_roots = collect_notes_roots(getattr(ns, "notes_roots", None), cfg_data)
    return resolved, notes_roots


def _read_regular_file_at(dir_fd: int, filename: str, max_bytes: int) -> bytes | None:
    """Open ``filename`` relative to ``dir_fd`` with ``O_NOFOLLOW`` and bounded read."""

    try:
        lst = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)

    try:
        fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
        if info.st_size > max_bytes:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > max_bytes:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    return raw


def _read_frontmatter_bytes_at(dir_fd: int, filename: str, max_bytes: int) -> bytes | None:
    """Read only the leading YAML frontmatter block from ``filename`` (``O_NOFOLLOW``)."""

    try:
        lst = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)

    try:
        fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    chunks: list[bytes] = []
    total = 0
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            first = handle.readline(max_bytes + 1)
            if not first:
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
            chunks.append(first)
            total += len(first)
            if total > max_bytes:
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
            while True:
                line = handle.readline(max_bytes - total + 1)
                if not line:
                    break
                chunks.append(line)
                total += len(line)
                if total > max_bytes:
                    raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
                stripped = line.rstrip(b"\r\n")
                if stripped == b"---":
                    break
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None
    finally:
        if fd >= 0:
            os.close(fd)

    return b"".join(chunks)


def _extract_source_sha256(cand_dir_fd: int) -> str:
    """Read ``source_sha256`` from ``candidate.json`` or fallback to ``note.md`` frontmatter."""

    raw_json = _read_regular_file_at(cand_dir_fd, CANDIDATE_JSON_FILENAME, MAX_METADATA_BYTES)
    if raw_json is not None:
        try:
            parsed = json.loads(raw_json.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            sha = parsed.get("source_sha256")
            if isinstance(sha, str) and sha.strip():
                return sha.strip()

    raw_note = _read_frontmatter_bytes_at(cand_dir_fd, NOTE_FILENAME, MAX_METADATA_BYTES)
    if raw_note is not None:
        meta, _ = parse_frontmatter(raw_note)
        sha = meta.get("source_sha256")
        if isinstance(sha, str) and sha.strip():
            return sha.strip()

    raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)


def _fsync_dir(path: Path) -> None:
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


def _ensure_trash_dir(candidates_dir: Path) -> Path:
    """Create ``candidates_dir/_trash`` if missing, reject symlinks/files, enforce ``0700``."""

    trash_root = candidates_dir / TRASH_DIRNAME
    try:
        st = os.lstat(trash_root)
    except FileNotFoundError:
        try:
            os.mkdir(trash_root, CANDIDATE_DIR_MODE)
        except FileExistsError:
            pass
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(trash_root, flags)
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

    return trash_root


def _pick_trash_name(trash_root: Path, base_name: str) -> str:
    """Choose a non-colliding trash directory name: ``base``, ``base-2``, ``base-3``, ..."""

    try:
        existing_names = set(os.listdir(trash_root))
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    # Also treat any pending entry targeting `name` as reserved.
    reserved: set[str] = set(existing_names)
    for name in existing_names:
        if name.startswith(PENDING_TRASH_PREFIX) and "--" in name:
            reserved.add(name.split("--", 1)[1])

    for attempt in range(_MAX_TRASH_SUFFIX_ATTEMPTS):
        candidate_name = base_name if attempt == 0 else f"{base_name}-{attempt + 1}"
        if candidate_name not in reserved:
            return candidate_name

    raise OcrIngestError(INVALID_CONFIG, exit_code=2)


def _read_candidate_source_sha_readonly(candidate_dir: Path) -> str:
    try:
        cand_st = os.lstat(candidate_dir)
    except FileNotFoundError:
        raise OcrIngestError(NOT_FOUND, exit_code=1) from None
    except OSError:
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None

    if stat.S_ISLNK(cand_st.st_mode) or not stat.S_ISDIR(cand_st.st_mode):
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        cand_fd = os.open(candidate_dir, dir_flags)
    except FileNotFoundError:
        raise OcrIngestError(NOT_FOUND, exit_code=1) from None
    except OSError:
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None

    try:
        cand_info = os.fstat(cand_fd)
        if not stat.S_ISDIR(cand_info.st_mode):
            raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1)
        return _extract_source_sha256(cand_fd)
    finally:
        os.close(cand_fd)


def _refuse_if_publish_in_progress(candidates_dir: Path, candidate_id: str) -> None:
    """An approve of this candidate has not reached its commit point (I-2).

    Rejecting now would archive the candidate while its note and sidecar may
    already sit in the notes tree and vault, and leave the publish impossible to
    finish or undo.  Refuse without writing; ``approve`` finishes or undoes it.
    """

    marker = candidates_dir / f"{PUBLISH_MARKER_PREFIX}{candidate_id}{PUBLISH_MARKER_SUFFIX}"
    try:
        os.lstat(marker)
    except FileNotFoundError:
        return
    except OSError:
        pass
    raise OcrIngestError(PUBLISH_IN_PROGRESS, exit_code=1)


def reject_candidate(
    candidates_dir: Path,
    candidate_id: str,
    *,
    notes_roots: Sequence[Path] = (),
) -> dict[str, Any]:
    """Move ``candidate_id`` to ``_trash/<id>-<UTC>/`` with ledger commit point."""

    valid_id = validate_candidate_id(candidate_id)

    raw_dir = str(candidates_dir)
    if not raw_dir or "\x00" in raw_dir:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    check_queue_not_overlapping_notes(candidates_dir, notes_roots)

    try:
        root_st = os.lstat(candidates_dir)
    except FileNotFoundError:
        raise OcrIngestError(NOT_FOUND, exit_code=1) from None
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    # Pre-lock check on _trash if present (reject symlink before creating lock)
    trash_pre = candidates_dir / TRASH_DIRNAME
    try:
        trash_pre_st = os.lstat(trash_pre)
    except FileNotFoundError:
        trash_pre_st = None
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
    if trash_pre_st is not None and (
        stat.S_ISLNK(trash_pre_st.st_mode) or not stat.S_ISDIR(trash_pre_st.st_mode)
    ):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    _refuse_if_publish_in_progress(candidates_dir, valid_id)

    # Pre-lock validation of candidate so missing/unsafe/invalid candidate creates no lock
    candidate_dir = candidates_dir / valid_id
    pending_trash_pre = has_any_pending_trash(candidates_dir)
    try:
        os.lstat(candidate_dir)
        cand_present_pre = True
    except FileNotFoundError:
        cand_present_pre = False
    except OSError:
        raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None

    if cand_present_pre:
        _read_candidate_source_sha_readonly(candidate_dir)
    elif not pending_trash_pre:
        raise OcrIngestError(NOT_FOUND, exit_code=1)

    with candidates_lock(candidates_dir):
        _refuse_if_publish_in_progress(candidates_dir, valid_id)
        recovered = recover_pending_trash(candidates_dir)
        if valid_id in recovered:
            try:
                os.lstat(candidate_dir)
            except FileNotFoundError:
                return {
                    "status": "rejected",
                    "id": valid_id,
                    "trash_dir": recovered[valid_id],
                }
            except OSError:
                raise OcrIngestError(UNSAFE_CANDIDATE, exit_code=1) from None

        source_sha256 = _read_candidate_source_sha_readonly(candidate_dir)
        trash_root = _ensure_trash_dir(candidates_dir)

        now = datetime.now(UTC)
        utc_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        base_name = f"{valid_id}-{stamp}"

        final_name = _pick_trash_name(trash_root, base_name)
        trash_rel = f"{TRASH_DIRNAME}/{final_name}"
        pending_path = trash_root / f"{PENDING_TRASH_PREFIX}{valid_id}--{final_name}"
        final_path = trash_root / final_name

        # Step 1: Move candidate into _trash/.pending-<id>--<final_name>
        try:
            os.rename(candidate_dir, pending_path)
        except OSError:
            raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None
        _fsync_dir(trash_root)
        _fsync_dir(candidates_dir)

        _maybe_fail_reject("before_ledger")

        # Step 2 (COMMIT POINT): Append rejected record to ledger.jsonl
        append_ledger(
            candidates_dir,
            {
                "event": "rejected",
                "id": valid_id,
                "source_sha256": source_sha256,
                "trash_dir": trash_rel,
                "at": utc_iso,
            },
        )

        _maybe_fail_reject("after_ledger")

        # Step 3: Rename _trash/.pending-<id>--<final_name> -> _trash/<final_name>
        try:
            os.rename(pending_path, final_path)
        except OSError:
            raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None
        _fsync_dir(trash_root)

    return {
        "status": "rejected",
        "id": valid_id,
        "trash_dir": trash_rel,
    }


def run_cli(ns: argparse.Namespace) -> int:
    """Execute ``memfw-ocr-ingest reject``."""

    candidates_dir, notes_roots = _resolve_candidates_dir_and_notes(ns)
    result = reject_candidate(candidates_dir, ns.candidate_id, notes_roots=notes_roots)
    print(json.dumps(result, ensure_ascii=False))
    return 0


__all__ = [
    "CANDIDATE_JSON_FILENAME",
    "MAX_METADATA_BYTES",
    "NOTE_FILENAME",
    "TRASH_DIRNAME",
    "reject_candidate",
    "run_cli",
]
