"""Approve one staged OCR candidate into the notes tree and vault sidecar store."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import yaml

from .config import (
    load_config_file,
    require_canonical_privacy,
    validate_candidate_id,
    validate_dest_subdir,
)
from .errors import (
    CANDIDATE_NOT_FOUND,
    INTERNAL_ERROR,
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    INVALID_PRIVACY,
    TARGET_MODIFIED,
    UNSAFE_DEST,
    OcrIngestError,
)
from .ledger import (
    CANDIDATE_FILE_MODE,
    append_ledger,
    candidates_lock,
    latest_approved_for_path,
    parse_frontmatter,
    read_ledger,
)
from .slug import make_slug, note_rel_path

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9a-f]{64}\Z")
_DIR_OPEN_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_FILE_READ_FLAGS: Final[int] = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
_TEMP_CREATE_FLAGS: Final[int] = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
)
_DEST_DIR_MODE: Final[int] = 0o755
_NOTE_META_DIRNAME: Final[str] = "note-meta"


def _open_dir_nofollow(
    path: str | Path,
    *,
    dir_fd: int | None = None,
    error_code: str = UNSAFE_DEST,
    missing_code: str | None = None,
) -> int:
    """Open an existing directory without following symlinks and verify ``S_ISDIR``."""

    try:
        fd = os.open(path, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise OcrIngestError(missing_code or error_code, exit_code=2) from None
    except OSError:
        raise OcrIngestError(error_code, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OcrIngestError(error_code, exit_code=2)
    except OcrIngestError:
        os.close(fd)
        raise
    except OSError:
        os.close(fd)
        raise OcrIngestError(error_code, exit_code=2) from None

    return fd


def _verify_existing_dest_prefix(
    root_fd: int,
    segments: Sequence[str],
) -> int | None:
    """Walk existing ``segments`` under ``root_fd`` using ``O_NOFOLLOW`` without creating dirs.

    Returns an open fd for the final directory if every segment already exists,
    or ``None`` as soon as a missing segment is encountered. Any symlink or
    non-directory segment fails closed with ``UNSAFE_DEST``.
    """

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
                raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

            try:
                info = os.fstat(nxt_fd)
                if not stat.S_ISDIR(info.st_mode):
                    os.close(nxt_fd)
                    raise OcrIngestError(UNSAFE_DEST, exit_code=2)
            except OcrIngestError:
                raise
            except OSError:
                os.close(nxt_fd)
                raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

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


def _ensure_dir_chain_nofollow(root_fd: int, segments: Sequence[str]) -> int:
    """Walk and create ``segments`` under ``root_fd`` using ``dir_fd`` + ``O_NOFOLLOW``."""

    cur_fd = root_fd
    owns_cur = False
    try:
        for seg in segments:
            try:
                nxt_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(seg, _DEST_DIR_MODE, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                except OSError:
                    raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None
                try:
                    nxt_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except OSError:
                    raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None
            except OSError:
                raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

            try:
                info = os.fstat(nxt_fd)
                if not stat.S_ISDIR(info.st_mode):
                    os.close(nxt_fd)
                    raise OcrIngestError(UNSAFE_DEST, exit_code=2)
            except OcrIngestError:
                raise
            except OSError:
                os.close(nxt_fd)
                raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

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
    error_code: str,
) -> bytes:
    """Read all bytes from a regular file under ``dir_fd`` without following symlinks."""

    try:
        fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        raise OcrIngestError(error_code, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(error_code, exit_code=2)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(error_code, exit_code=2) from None
    finally:
        if fd >= 0:
            os.close(fd)


def _check_existing_target(
    dest_dir_fd: int,
    note_filename: str,
    expected_sha256: str | None,
) -> None:
    """Verify target note in ``dest_dir_fd`` is absent or an unedited earlier ingest."""

    try:
        fd = os.open(note_filename, _FILE_READ_FLAGS, dir_fd=dest_dir_fd)
    except FileNotFoundError:
        return
    except OSError:
        raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(UNSAFE_DEST, exit_code=2)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            existing_bytes = handle.read()
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None
    finally:
        if fd >= 0:
            os.close(fd)

    existing_sha256 = hashlib.sha256(existing_bytes).hexdigest()
    if expected_sha256 is None or existing_sha256 != expected_sha256:
        raise OcrIngestError(TARGET_MODIFIED, exit_code=1)


def _check_existing_sidecar(meta_dir_fd: int, sidecar_filename: str) -> None:
    """Verify an existing sidecar file under ``meta_dir_fd`` is a regular file, not a symlink."""

    try:
        fd = os.open(sidecar_filename, _FILE_READ_FLAGS, dir_fd=meta_dir_fd)
    except FileNotFoundError:
        return
    except OSError:
        raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(UNSAFE_DEST, exit_code=2)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None
    finally:
        os.close(fd)


def _stage_temp_file(dir_fd: int, prefix: str, payload: bytes) -> str:
    """Create a ``0600`` temp file under ``dir_fd``, write ``payload``, and ``fsync``."""

    for _ in range(8):
        name = f"{prefix}{secrets.token_hex(8)}"
        try:
            fd = os.open(name, _TEMP_CREATE_FLAGS, CANDIDATE_FILE_MODE, dir_fd=dir_fd)
        except FileExistsError:
            continue
        except OSError:
            raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

        try:
            os.fchmod(fd, CANDIDATE_FILE_MODE)
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                count = os.write(fd, view[written:])
                if count <= 0:
                    raise OcrIngestError(UNSAFE_DEST, exit_code=2)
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
            raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None
        else:
            os.close(fd)
            return name

    raise OcrIngestError(UNSAFE_DEST, exit_code=2)


def _fsync_dir(dir_fd: int) -> None:
    """Fsync a directory fd, tolerating ``EINVAL`` on filesystems that disallow dir fsync."""

    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None


def _verify_dir_chain_identity(
    root_path: Path,
    segments: Sequence[str],
    expected_root_fd: int,
    expected_leaf_fd: int,
) -> None:
    """Re-walk ``root_path/segments`` with ``O_NOFOLLOW`` and confirm inode identity."""

    fresh_root_fd = _open_dir_nofollow(root_path, error_code=UNSAFE_DEST)
    fresh_leaf_fd: int | None = None
    try:
        old_root_st = os.fstat(expected_root_fd)
        new_root_st = os.fstat(fresh_root_fd)
        if (old_root_st.st_dev, old_root_st.st_ino) != (new_root_st.st_dev, new_root_st.st_ino):
            raise OcrIngestError(UNSAFE_DEST, exit_code=2)

        fresh_leaf_fd = _verify_existing_dest_prefix(fresh_root_fd, segments)
        if fresh_leaf_fd is None:
            raise OcrIngestError(UNSAFE_DEST, exit_code=2)

        old_leaf_st = os.fstat(expected_leaf_fd)
        new_leaf_st = os.fstat(fresh_leaf_fd)
        if (old_leaf_st.st_dev, old_leaf_st.st_ino) != (new_leaf_st.st_dev, new_leaf_st.st_ino):
            raise OcrIngestError(UNSAFE_DEST, exit_code=2)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None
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


def _extract_expected_note_sha256(prev_approved: Mapping[str, Any] | None) -> str | None:
    if prev_approved is None:
        return None
    raw = prev_approved.get("note_sha256")
    if not isinstance(raw, str):
        raw = prev_approved.get("target_sha256")
    if isinstance(raw, str) and _SHA256_HEX_RE.match(raw.lower()):
        return raw.lower()
    return None


def _read_and_validate_candidate(
    cand_dir_fd: int,
) -> tuple[bytes, str, str, str]:
    """Read ``note.md`` from ``cand_dir_fd`` and validate frontmatter fields.

    Returns ``(raw_note_bytes, privacy, title, source_sha256)``.
    """

    raw_note_bytes = _read_regular_file_nofollow(
        "note.md",
        dir_fd=cand_dir_fd,
        error_code=INVALID_CANDIDATE,
    )
    meta, _body = parse_frontmatter(raw_note_bytes)

    if "privacy" not in meta:
        raise OcrIngestError(INVALID_PRIVACY, exit_code=2)
    privacy = require_canonical_privacy(meta["privacy"])

    raw_title = meta.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)

    raw_source_sha = meta.get("source_sha256")
    if not isinstance(raw_source_sha, str) or not _SHA256_HEX_RE.match(raw_source_sha):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)

    return raw_note_bytes, privacy, raw_title, raw_source_sha


def _validate_path_arg(value: object, *, error_code: str) -> Path:
    if not isinstance(value, Path):
        raise OcrIngestError(error_code, exit_code=2)
    raw = str(value)
    if not raw or "\x00" in raw:
        raise OcrIngestError(error_code, exit_code=2)
    return value


def approve_candidate(
    candidate_id: str,
    *,
    candidates_dir: Path,
    notes_root: Path,
    vault: Path,
    dest: str | None,
    before_replace_hook: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Approve one pending candidate into ``notes_root/<dest>`` and ``vault/note-meta``.

    Fail-closed on all path, privacy, candidate, and human-edit checks; writes
    nothing outside ``candidates_dir`` on error.
    """

    cid = validate_candidate_id(candidate_id)
    dest_segments = validate_dest_subdir(dest)
    candidates_path = _validate_path_arg(candidates_dir, error_code=INVALID_CONFIG)
    notes_root_path = _validate_path_arg(notes_root, error_code=UNSAFE_DEST)
    vault_path = _validate_path_arg(vault, error_code=UNSAFE_DEST)

    notes_root_fd = _open_dir_nofollow(notes_root_path, error_code=UNSAFE_DEST)
    vault_fd = -1
    try:
        preflight_dest_fd = _verify_existing_dest_prefix(notes_root_fd, dest_segments)
        if preflight_dest_fd is not None:
            os.close(preflight_dest_fd)

        vault_fd = _open_dir_nofollow(vault_path, error_code=UNSAFE_DEST)
        preflight_meta_fd = _verify_existing_dest_prefix(vault_fd, (_NOTE_META_DIRNAME,))
        if preflight_meta_fd is not None:
            os.close(preflight_meta_fd)

        try:
            cand_root_st = os.lstat(candidates_path)
        except FileNotFoundError:
            raise OcrIngestError(CANDIDATE_NOT_FOUND, exit_code=2) from None
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
        if stat.S_ISLNK(cand_root_st.st_mode) or not stat.S_ISDIR(cand_root_st.st_mode):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)

        with candidates_lock(candidates_path):
            candidates_dir_fd = _open_dir_nofollow(
                candidates_path,
                error_code=INVALID_CONFIG,
                missing_code=CANDIDATE_NOT_FOUND,
            )
            cand_dir_fd = -1
            dest_dir_fd = -1
            meta_dir_fd = -1
            tmp_note_name: str | None = None
            tmp_meta_name: str | None = None
            try:
                cand_dir_fd = _open_dir_nofollow(
                    cid,
                    dir_fd=candidates_dir_fd,
                    error_code=INVALID_CANDIDATE,
                    missing_code=CANDIDATE_NOT_FOUND,
                )
                try:
                    cand_dir_stat = os.fstat(cand_dir_fd)
                except OSError:
                    raise OcrIngestError(INVALID_CANDIDATE, exit_code=2) from None

                raw_note_bytes, privacy, title, source_sha256 = _read_and_validate_candidate(
                    cand_dir_fd
                )

                slug = make_slug(title, cid)
                note_filename = f"{slug}.md"
                rel = note_rel_path(dest_segments, slug)
                rel_sha256 = hashlib.sha256(rel.encode("utf-8")).hexdigest()
                sidecar_filename = f"{rel_sha256}.md"
                note_sha256 = hashlib.sha256(raw_note_bytes).hexdigest()

                ledger = read_ledger(candidates_path)
                prev_approved = latest_approved_for_path(ledger, rel)
                expected_sha256 = _extract_expected_note_sha256(prev_approved)

                target_existed_before = False
                existing_dest_fd = _verify_existing_dest_prefix(notes_root_fd, dest_segments)
                if existing_dest_fd is not None:
                    try:
                        _check_existing_target(existing_dest_fd, note_filename, expected_sha256)
                        try:
                            os.lstat(note_filename, dir_fd=existing_dest_fd)
                            target_existed_before = True
                        except OSError:
                            target_existed_before = False
                    finally:
                        os.close(existing_dest_fd)

                existing_meta_fd = _verify_existing_dest_prefix(vault_fd, (_NOTE_META_DIRNAME,))
                if existing_meta_fd is not None:
                    try:
                        _check_existing_sidecar(existing_meta_fd, sidecar_filename)
                    finally:
                        os.close(existing_meta_fd)

                dest_dir_fd = _ensure_dir_chain_nofollow(notes_root_fd, dest_segments)
                meta_dir_fd = _ensure_dir_chain_nofollow(vault_fd, (_NOTE_META_DIRNAME,))

                sidecar_bytes = _render_sidecar(rel, privacy)
                tmp_note_name = _stage_temp_file(dest_dir_fd, ".tmp-note-", raw_note_bytes)
                tmp_meta_name = _stage_temp_file(meta_dir_fd, ".tmp-meta-", sidecar_bytes)

                if before_replace_hook is not None:
                    before_replace_hook()
                _verify_dir_chain_identity(
                    notes_root_path,
                    dest_segments,
                    notes_root_fd,
                    dest_dir_fd,
                )
                _verify_dir_chain_identity(
                    vault_path,
                    (_NOTE_META_DIRNAME,),
                    vault_fd,
                    meta_dir_fd,
                )
                _check_existing_target(dest_dir_fd, note_filename, expected_sha256)
                _check_existing_sidecar(meta_dir_fd, sidecar_filename)

                note_installed = False
                try:
                    os.replace(
                        tmp_note_name,
                        note_filename,
                        src_dir_fd=dest_dir_fd,
                        dst_dir_fd=dest_dir_fd,
                    )
                    tmp_note_name = None
                    note_installed = True
                    _fsync_dir(dest_dir_fd)

                    os.replace(
                        tmp_meta_name,
                        sidecar_filename,
                        src_dir_fd=meta_dir_fd,
                        dst_dir_fd=meta_dir_fd,
                    )
                    tmp_meta_name = None
                    _fsync_dir(meta_dir_fd)
                except OcrIngestError:
                    if note_installed and not target_existed_before:
                        try:
                            os.unlink(note_filename, dir_fd=dest_dir_fd)
                        except OSError:
                            pass
                    raise
                except OSError:
                    if note_installed and not target_existed_before:
                        try:
                            os.unlink(note_filename, dir_fd=dest_dir_fd)
                        except OSError:
                            pass
                    raise OcrIngestError(UNSAFE_DEST, exit_code=2) from None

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

                cand_path = candidates_path / cid
                try:
                    live_cand_st = os.lstat(cand_path)
                    if (
                        not stat.S_ISLNK(live_cand_st.st_mode)
                        and stat.S_ISDIR(live_cand_st.st_mode)
                        and (live_cand_st.st_dev, live_cand_st.st_ino)
                        == (cand_dir_stat.st_dev, cand_dir_stat.st_ino)
                    ):
                        shutil.rmtree(cand_path)
                except OSError:
                    raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None

                return {
                    "status": "approved",
                    "id": cid,
                    "path": rel,
                    "sidecar": f"{_NOTE_META_DIRNAME}/{sidecar_filename}",
                    "note_sha256": note_sha256,
                    "privacy": privacy,
                }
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

    result = approve_candidate(
        getattr(ns, "candidate_id", ""),
        candidates_dir=candidates_dir,
        notes_root=notes_root,
        vault=vault,
        dest=dest,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


__all__ = [
    "approve_candidate",
    "run_cli",
]
