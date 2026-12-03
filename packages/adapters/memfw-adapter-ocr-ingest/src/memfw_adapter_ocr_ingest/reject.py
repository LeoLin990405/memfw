"""Candidate rejection for ``memfw-ocr-ingest reject``."""

from __future__ import annotations

import argparse
import errno
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .config import MAX_CONFIG_BYTES, load_config_file, validate_candidate_id
from .errors import (
    CANDIDATE_NOT_FOUND,
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    OcrIngestError,
)
from .ledger import (
    CANDIDATE_DIR_MODE,
    append_ledger,
    candidates_lock,
    parse_frontmatter,
)

CANDIDATE_JSON_FILENAME: Final[str] = "candidate.json"
NOTE_FILENAME: Final[str] = "note.md"
TRASH_DIRNAME: Final[str] = "_trash"
MAX_METADATA_BYTES: Final[int] = MAX_CONFIG_BYTES
_MAX_TRASH_SUFFIX_ATTEMPTS: Final[int] = 10000


def _resolve_candidates_dir(ns: argparse.Namespace) -> Path:
    """Resolve ``candidates_dir`` from CLI args or optional ``--config`` YAML."""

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
    return resolved


def _read_regular_file_at(dir_fd: int, filename: str, max_bytes: int) -> bytes | None:
    """Open ``filename`` relative to ``dir_fd`` with ``O_NOFOLLOW`` and bounded read."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > max_bytes:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
    return raw


def _read_frontmatter_bytes_at(dir_fd: int, filename: str, max_bytes: int) -> bytes | None:
    """Read only the leading YAML frontmatter block from ``filename`` (``O_NOFOLLOW``)."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

    chunks: list[bytes] = []
    total = 0
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            first = handle.readline(max_bytes + 1)
            if not first:
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
            chunks.append(first)
            total += len(first)
            if total > max_bytes:
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
            while True:
                line = handle.readline(max_bytes - total + 1)
                if not line:
                    break
                chunks.append(line)
                total += len(line)
                if total > max_bytes:
                    raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
                stripped = line.rstrip(b"\r\n")
                if stripped == b"---":
                    break
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None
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

    raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)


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


def _move_to_trash(candidate_dir: Path, trash_root: Path, base_name: str) -> str:
    """Atomically rename ``candidate_dir`` into ``trash_root`` without overwriting."""

    for suffix in range(_MAX_TRASH_SUFFIX_ATTEMPTS):
        trash_name = base_name if suffix == 0 else f"{base_name}-{suffix}"
        dest_path = trash_root / trash_name
        try:
            os.lstat(dest_path)
        except FileNotFoundError:
            try:
                os.rename(candidate_dir, dest_path)
            except OSError as exc:
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    continue
                raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
            return trash_name
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    raise OcrIngestError(INVALID_CONFIG, exit_code=2)


def reject_candidate(candidates_dir: Path, candidate_id: str) -> dict[str, Any]:
    """Move ``candidate_id`` to ``_trash/<id>-<UTC>/`` and append a ``rejected`` ledger entry."""

    valid_id = validate_candidate_id(candidate_id)

    raw_dir = str(candidates_dir)
    if not raw_dir or "\x00" in raw_dir:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    try:
        root_st = os.lstat(candidates_dir)
    except FileNotFoundError:
        raise OcrIngestError(CANDIDATE_NOT_FOUND, exit_code=2) from None
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    with candidates_lock(candidates_dir):
        candidate_dir = candidates_dir / valid_id
        try:
            cand_st = os.lstat(candidate_dir)
        except FileNotFoundError:
            raise OcrIngestError(CANDIDATE_NOT_FOUND, exit_code=2) from None
        except OSError:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

        if stat.S_ISLNK(cand_st.st_mode) or not stat.S_ISDIR(cand_st.st_mode):
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)

        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            cand_fd = os.open(candidate_dir, dir_flags)
        except FileNotFoundError:
            raise OcrIngestError(CANDIDATE_NOT_FOUND, exit_code=2) from None
        except OSError:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

        try:
            cand_info = os.fstat(cand_fd)
            if not stat.S_ISDIR(cand_info.st_mode):
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
            source_sha256 = _extract_source_sha256(cand_fd)
        finally:
            os.close(cand_fd)

        trash_root = _ensure_trash_dir(candidates_dir)

        now = datetime.now(UTC)
        utc_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        base_name = f"{valid_id}-{stamp}"

        trash_name = _move_to_trash(candidate_dir, trash_root, base_name)

        append_ledger(
            candidates_dir,
            {
                "event": "rejected",
                "id": valid_id,
                "source_sha256": source_sha256,
                "trash_dir": trash_name,
                "at": utc_iso,
            },
        )

    return {
        "status": "rejected",
        "id": valid_id,
        "trash_dir": trash_name,
    }


def run_cli(ns: argparse.Namespace) -> int:
    """Execute ``memfw-ocr-ingest reject``."""

    candidates_dir = _resolve_candidates_dir(ns)
    result = reject_candidate(candidates_dir, ns.candidate_id)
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
