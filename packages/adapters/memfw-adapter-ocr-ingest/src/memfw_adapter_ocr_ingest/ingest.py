"""D3 ``add`` subcommand: local OCR ingestion into staged Markdown candidates."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import yaml
from memfw_mcp_stdio import (
    McpStdioClient,
    McpStdioConfig,
    McpStdioError,
    ToolResult,
    create_mcp_client,
)

from .config import (
    IngestConfig,
    MediaKind,
    detect_media_kind,
    load_config_file,
    require_canonical_privacy,
)
from .errors import (
    FILE_NOT_FOUND,
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    INVALID_LEDGER,
    JOB_FAILED,
    JOB_TIMEOUT,
    UNREADABLE_FILE,
    OcrIngestError,
)
from .ledger import (
    CANDIDATE_DIR_MODE,
    CANDIDATE_FILE_MODE,
    candidates_lock,
    latest_approved_for_source,
    parse_frontmatter,
    read_ledger,
)

MAX_OUTPUT_FILE_BYTES: Final[int] = 64 << 20
_HASH_CHUNK_SIZE: Final[int] = 65536
_INGEST_VERSION: Final[str] = "ocr-v1"
_ALLOWED_PDF_OCR_ENGINES: Final[frozenset[str]] = frozenset({"paddle", "mineru"})
_FAILED_STATUSES: Final[frozenset[str]] = frozenset(
    {"failed", "error", "errored", "cancelled", "canceled", "killed"}
)
_DONE_STATUSES: Final[frozenset[str]] = frozenset(
    {"done", "finished", "completed", "complete", "success", "succeeded"}
)
_RUNNING_STATUSES: Final[frozenset[str]] = frozenset(
    {"running", "pending", "queued", "in_progress", "processing"}
)
_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")


def _hash_regular_source(source: Path) -> str:
    """Validate ``source`` is a readable regular file and return lowercase SHA-256."""

    try:
        st = os.stat(source)
    except (FileNotFoundError, NotADirectoryError):
        raise OcrIngestError(FILE_NOT_FOUND, exit_code=2) from None
    except OSError:
        raise OcrIngestError(UNREADABLE_FILE, exit_code=2) from None

    if not stat.S_ISREG(st.st_mode):
        raise OcrIngestError(UNREADABLE_FILE, exit_code=2)

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(source, flags)
    except (FileNotFoundError, NotADirectoryError):
        raise OcrIngestError(FILE_NOT_FOUND, exit_code=2) from None
    except OSError:
        raise OcrIngestError(UNREADABLE_FILE, exit_code=2) from None

    digest = hashlib.sha256()
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(UNREADABLE_FILE, exit_code=2)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            while True:
                chunk = handle.read(_HASH_CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(UNREADABLE_FILE, exit_code=2) from None
    finally:
        if fd >= 0:
            os.close(fd)

    return digest.hexdigest().lower()


def _resolve_title(raw_title: object, source: Path) -> str:
    """Validate ``--title`` or default to ``source.stem`` (fail closed on bad values)."""

    if raw_title is None:
        title = source.stem.strip()
    else:
        if not isinstance(raw_title, str):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)
        title = raw_title.strip()

    if not title or title.startswith("/"):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    if "\x00" in title or "\n" in title or "\r" in title:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return title


def _validate_source_name(source: Path) -> str:
    """Extract and validate basename-only ``source_name``."""

    name = source.name
    if not name or name.startswith("/") or "/" in name:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    if "\x00" in name or "\n" in name or "\r" in name:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)
    return name


def _validate_supersedes_path(raw: object) -> str:
    """Validate a relative POSIX note path from an approved ledger record."""

    if not isinstance(raw, str):
        raise OcrIngestError(INVALID_LEDGER, exit_code=1)
    if not raw or raw != raw.strip():
        raise OcrIngestError(INVALID_LEDGER, exit_code=1)
    if raw.startswith("/") or "\x00" in raw or "\\" in raw or "//" in raw or _DRIVE_RE.match(raw):
        raise OcrIngestError(INVALID_LEDGER, exit_code=1)

    for seg in raw.split("/"):
        if seg in ("", ".", "..") or not seg.strip():
            raise OcrIngestError(INVALID_LEDGER, exit_code=1)
        if any(unicodedata.category(ch)[0] == "C" for ch in seg):
            raise OcrIngestError(INVALID_LEDGER, exit_code=1)

    normalized = unicodedata.normalize("NFC", raw)
    if normalized.startswith("/") or "\x00" in normalized or "\\" in normalized:
        raise OcrIngestError(INVALID_LEDGER, exit_code=1)
    return normalized


def _extract_supersedes_path(record: Mapping[str, Any]) -> str:
    raw = record.get("path")
    if raw is None:
        raw = record.get("rel_path")
    if raw is None:
        raw = record.get("target_rel_path")
    return _validate_supersedes_path(raw)


def _read_regular_file_limited(path: Path, max_bytes: int) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        return None
    return raw


def _read_pending_source_sha256(entry_dir: Path) -> str | None:
    raw_json = _read_regular_file_limited(entry_dir / "candidate.json", 1 << 20)
    if raw_json is not None:
        try:
            parsed = json.loads(raw_json.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            sha = parsed.get("source_sha256")
            if isinstance(sha, str) and sha:
                return sha.lower()

    raw_note = _read_regular_file_limited(entry_dir / "note.md", MAX_OUTPUT_FILE_BYTES)
    if raw_note is not None:
        try:
            meta, _ = parse_frontmatter(raw_note)
        except OcrIngestError:
            return None
        sha = meta.get("source_sha256")
        if isinstance(sha, str) and sha:
            return sha.lower()

    return None


def _has_pending_candidate(candidates_dir: Path, source_sha256: str, candidate_id: str) -> bool:
    """Return ``True`` if any pending candidate dir already tracks ``source_sha256``."""

    direct = candidates_dir / candidate_id
    try:
        direct_st = os.lstat(direct)
    except OSError:
        direct_st = None
    if direct_st is not None and stat.S_ISDIR(direct_st.st_mode):
        if _read_pending_source_sha256(direct) == source_sha256:
            return True

    try:
        with os.scandir(candidates_dir) as entries:
            for entry in entries:
                if (
                    entry.name.startswith(".")
                    or entry.name.startswith("_")
                    or entry.name == candidate_id
                ):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if _read_pending_source_sha256(Path(entry.path)) == source_sha256:
                    return True
    except OSError:
        return False

    return False


def _make_private_subdir(parent: Path, name: str) -> Path:
    sub = parent / name
    os.mkdir(sub, CANDIDATE_DIR_MODE)
    os.chmod(sub, CANDIDATE_DIR_MODE)
    return sub


def _read_output_file_confined(raw_path: str, allowed_dir: Path) -> str:
    """Safely read a server-written UTF-8 file confined strictly inside ``allowed_dir``."""

    if not raw_path or "\x00" in raw_path:
        raise OcrIngestError("mcp_bad_result", exit_code=1)

    try:
        allowed_root = allowed_dir.resolve(strict=True)
    except OSError:
        raise OcrIngestError("mcp_bad_result", exit_code=1) from None

    candidate = Path(raw_path)
    if ".." in candidate.parts:
        raise OcrIngestError("mcp_bad_result", exit_code=1)

    if candidate.is_absolute():
        rel: Path | None = None
        for base in (allowed_root, allowed_dir):
            try:
                rel = candidate.relative_to(base)
                break
            except ValueError:
                continue
        if rel is None:
            raise OcrIngestError("mcp_bad_result", exit_code=1)
        rel_parts = rel.parts
    else:
        rel_parts = candidate.parts

    if not rel_parts:
        raise OcrIngestError("mcp_bad_result", exit_code=1)
    for part in rel_parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise OcrIngestError("mcp_bad_result", exit_code=1)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    cur_fd = -1
    file_fd = -1
    try:
        cur_fd = os.open(allowed_root, dir_flags)
        for seg in rel_parts[:-1]:
            next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd

        file_fd = os.open(rel_parts[-1], file_flags, dir_fd=cur_fd)
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError("mcp_bad_result", exit_code=1)
        if info.st_nlink != 1:
            raise OcrIngestError("mcp_bad_result", exit_code=1)
        if info.st_size > MAX_OUTPUT_FILE_BYTES:
            raise OcrIngestError("mcp_bad_result", exit_code=1)

        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            raw = handle.read(MAX_OUTPUT_FILE_BYTES + 1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError("mcp_bad_result", exit_code=1) from None
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if cur_fd >= 0:
            os.close(cur_fd)

    if len(raw) > MAX_OUTPUT_FILE_BYTES:
        raise OcrIngestError("mcp_bad_result", exit_code=1)

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise OcrIngestError("mcp_bad_result", exit_code=1) from None


def _extract_body_from_tool_result(
    res: ToolResult,
    *,
    allowed_dir: Path,
    path_keys: tuple[str, ...],
) -> str:
    """Extract document body text from an MCP ``ToolResult``."""

    if not res.is_json or isinstance(res.payload, str):
        return str(res.payload)

    if not isinstance(res.payload, Mapping):
        raise OcrIngestError("mcp_bad_result", exit_code=1)

    payload = res.payload
    saw_empty_inline = False

    for key in ("markdown", "text", "content"):
        val = payload.get(key)
        if isinstance(val, str):
            if val:
                return val
            saw_empty_inline = True

    texts = payload.get("texts")
    if isinstance(texts, list) and all(isinstance(item, str) for item in texts):
        joined = "\n".join(item for item in texts if item)
        if joined:
            return joined
        saw_empty_inline = True

    for key in path_keys:
        if key in payload and payload[key] is not None:
            raw_path = payload[key]
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise OcrIngestError("mcp_bad_result", exit_code=1)
            return _read_output_file_confined(raw_path, allowed_dir)

    if saw_empty_inline:
        return ""

    raise OcrIngestError("mcp_bad_result", exit_code=1)


def _extract_positive_int(payload: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        val = payload.get(key)
        if not isinstance(val, bool) and isinstance(val, int) and val > 0:
            return val
    return None


def _detect_pdf_text_layer(payload: Mapping[str, Any]) -> bool:
    for key in ("has_text_layer", "text_layer", "has_text"):
        val = payload.get(key)
        if isinstance(val, bool):
            return val

    rec = payload.get("recommendation")
    if isinstance(rec, str):
        norm = rec.strip().lower()
        if norm.startswith("pdf_text"):
            return True
        if norm.startswith("ocr_pdf"):
            return False

    for key in ("text_layer_words", "words_per_page"):
        val = payload.get(key)
        if not isinstance(val, bool) and isinstance(val, int | float):
            as_float = float(val)
            if math.isfinite(as_float):
                return as_float > 0.0

    return False


def _extract_ocr_engine(payload: Any, fallback: str) -> str:
    if isinstance(payload, Mapping):
        eng = payload.get("engine")
        if isinstance(eng, str) and eng in _ALLOWED_PDF_OCR_ENGINES:
            return eng
    return fallback


def _poll_async_job(
    client: McpStdioClient,
    job_id: str,
    *,
    poll_seconds: float,
    deadline: float,
) -> str | None:
    """Poll ``ocr_job_status`` until completion, failure, or timeout."""

    observed_engine: str | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise OcrIngestError(JOB_TIMEOUT, exit_code=1)

        status_res = client.call_tool(
            "ocr_job_status",
            {"job_id": job_id},
            timeout=remaining,
        )
        if not status_res.is_json or not isinstance(status_res.payload, Mapping):
            raise OcrIngestError("mcp_bad_result", exit_code=1)

        status_payload = status_res.payload
        if observed_engine is None:
            eng = _extract_ocr_engine(status_payload, fallback="")
            if eng:
                observed_engine = eng

        raw_status = status_payload.get("status", status_payload.get("state", ""))
        if raw_status is None:
            status_val = ""
        elif isinstance(raw_status, str):
            status_val = raw_status.strip().lower()
        else:
            raise OcrIngestError("mcp_bad_result", exit_code=1)

        if status_val in _FAILED_STATUSES:
            raise OcrIngestError(JOB_FAILED, exit_code=1)

        if status_val in _DONE_STATUSES or (
            status_val == "" and status_payload.get("running") is False
        ):
            return observed_engine

        if status_val in _RUNNING_STATUSES or status_payload.get("running") is True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise OcrIngestError(JOB_TIMEOUT, exit_code=1)
            time.sleep(min(poll_seconds, remaining))
            if time.monotonic() >= deadline:
                raise OcrIngestError(JOB_TIMEOUT, exit_code=1)
            continue

        raise OcrIngestError("mcp_bad_result", exit_code=1)


def _run_ocr_via_mcp(
    source: Path,
    media: MediaKind,
    cfg: IngestConfig,
) -> tuple[str, str, int]:
    """Invoke the local MCP stdio OCR server and return ``(body, engine, pages)``."""

    try:
        raw_workdir = tempfile.mkdtemp(prefix="memfw-ocr-work-")
        os.chmod(raw_workdir, CANDIDATE_DIR_MODE)
        workdir = Path(raw_workdir).resolve(strict=True)
    except OSError:
        raise OcrIngestError(UNREADABLE_FILE, exit_code=1) from None

    try:
        start_monotonic = time.monotonic()
        deadline = start_monotonic + cfg.job_timeout
        mcp_cfg = McpStdioConfig(
            command=cfg.server_command,
            env=cfg.server_env,
            tmpdir=workdir,
            initialize_timeout=min(30.0, cfg.job_timeout),
            default_timeout=cfg.job_timeout,
            total_timeout=cfg.job_timeout,
        )
        try:
            with create_mcp_client(mcp_cfg) as client:
                if media == "image":
                    res = client.call_tool("ocr_image", {"path": str(source)})
                    body = _extract_body_from_tool_result(
                        res,
                        allowed_dir=workdir,
                        path_keys=("output_file", "markdown_path", "text_path"),
                    )
                    pages = 1
                    if res.is_json and isinstance(res.payload, Mapping):
                        maybe_pages = _extract_positive_int(
                            res.payload, ("pages", "page_count", "num_pages")
                        )
                        if maybe_pages is not None:
                            pages = maybe_pages
                    return body, "image", pages

                info_res = client.call_tool("pdf_info", {"path": str(source)})
                if not info_res.is_json or not isinstance(info_res.payload, Mapping):
                    raise OcrIngestError("mcp_bad_result", exit_code=1)

                pages_val = _extract_positive_int(
                    info_res.payload, ("pages", "page_count", "num_pages")
                )
                if pages_val is None:
                    raise OcrIngestError("mcp_bad_result", exit_code=1)

                if _detect_pdf_text_layer(info_res.payload):
                    out_dir = _make_private_subdir(workdir, "pdf_text")
                    text_res = client.call_tool(
                        "pdf_text",
                        {"path": str(source), "out_dir": str(out_dir)},
                    )
                    body = _extract_body_from_tool_result(
                        text_res,
                        allowed_dir=out_dir,
                        path_keys=("text_path", "output_file", "markdown_path"),
                    )
                    return body, "pdftotext", pages_val

                if pages_val <= cfg.async_pages:
                    out_dir = _make_private_subdir(workdir, "ocr")
                    ocr_res = client.call_tool(
                        "ocr_pdf",
                        {"path": str(source), "out_dir": str(out_dir)},
                    )
                    body = _extract_body_from_tool_result(
                        ocr_res,
                        allowed_dir=out_dir,
                        path_keys=("output_file", "markdown_path", "text_path"),
                    )
                    engine = _extract_ocr_engine(
                        ocr_res.payload if ocr_res.is_json else None,
                        fallback="paddle",
                    )
                    return body, engine, pages_val

                out_dir = _make_private_subdir(workdir, "ocr")
                submit_res = client.call_tool(
                    "ocr_submit",
                    {"path": str(source), "out_dir": str(out_dir)},
                )
                if not submit_res.is_json or not isinstance(submit_res.payload, Mapping):
                    raise OcrIngestError("mcp_bad_result", exit_code=1)

                raw_job_id = submit_res.payload.get("job_id")
                if raw_job_id is None:
                    raw_job_id = submit_res.payload.get("id")
                if not isinstance(raw_job_id, str) or not raw_job_id.strip():
                    raise OcrIngestError("mcp_bad_result", exit_code=1)

                submitted_engine = _extract_ocr_engine(submit_res.payload, fallback="") or None
                polled_engine = _poll_async_job(
                    client,
                    raw_job_id,
                    poll_seconds=cfg.poll_seconds,
                    deadline=deadline,
                )

                result_timeout = max(0.1, deadline - time.monotonic())
                result_res = client.call_tool(
                    "ocr_job_result",
                    {"job_id": raw_job_id},
                    timeout=result_timeout,
                )
                body = _extract_body_from_tool_result(
                    result_res,
                    allowed_dir=out_dir,
                    path_keys=("output_file", "markdown_path", "text_path"),
                )
                engine = _extract_ocr_engine(
                    result_res.payload if result_res.is_json else None,
                    fallback=submitted_engine or polled_engine or "paddle",
                )
                return body, engine, pages_val
        except McpStdioError as exc:
            raise OcrIngestError(exc.code, exit_code=1) from None
        except OSError:
            raise OcrIngestError(UNREADABLE_FILE, exit_code=1) from None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _compute_quality(body: str, pages: int, min_chars_per_page: int) -> str:
    non_ws = sum(1 for ch in body if not ch.isspace())
    if non_ws == 0 or (non_ws / pages) < min_chars_per_page:
        return "low"
    return "ok"


def _assert_no_rooted_metadata(meta: Mapping[str, Any]) -> None:
    for val in meta.values():
        if isinstance(val, str) and val.startswith("/"):
            raise OcrIngestError(INVALID_CONFIG, exit_code=2)


def _write_private_file(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, CANDIDATE_FILE_MODE)
    try:
        os.fchmod(fd, CANDIDATE_FILE_MODE)
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _stage_and_install_candidate(
    *,
    candidates_dir: Path,
    candidate_id: str,
    note_bytes: bytes,
    candidate_json_bytes: bytes,
    force: bool,
) -> None:
    """Atomically stage and install ``<candidates_dir>/<candidate_id>``."""

    stage_dir = candidates_dir / f".tmp-{candidate_id}-{secrets.token_hex(6)}"
    target_dir = candidates_dir / candidate_id
    staged = False
    try:
        os.mkdir(stage_dir, CANDIDATE_DIR_MODE)
        os.chmod(stage_dir, CANDIDATE_DIR_MODE)
        staged = True

        _write_private_file(stage_dir / "note.md", note_bytes)
        _write_private_file(stage_dir / "candidate.json", candidate_json_bytes)
        _fsync_dir(stage_dir)

        try:
            os.lstat(target_dir)
            target_exists = True
        except FileNotFoundError:
            target_exists = False

        if not target_exists:
            os.rename(stage_dir, target_dir)
            staged = False
        else:
            if not force:
                raise OcrIngestError(INVALID_CANDIDATE, exit_code=2)
            old_dir = candidates_dir / f".old-{candidate_id}-{secrets.token_hex(6)}"
            os.rename(target_dir, old_dir)
            try:
                os.rename(stage_dir, target_dir)
                staged = False
            except BaseException:
                try:
                    os.rename(old_dir, target_dir)
                except OSError:
                    pass
                raise
            shutil.rmtree(old_dir, ignore_errors=True)

        _fsync_dir(candidates_dir)
    except OcrIngestError:
        if staged:
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    except OSError:
        if staged:
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None
    except BaseException:
        if staged:
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def run_cli(ns: argparse.Namespace) -> int:
    """Execute the ``memfw-ocr-ingest add`` command."""

    source = Path(ns.source)
    media = detect_media_kind(source)

    config_data: dict[str, Any] = {}
    if ns.config is not None:
        config_data = load_config_file(Path(ns.config))

    cfg = IngestConfig.from_mapping(
        config_data,
        candidates_dir=ns.candidates_dir,
        server_command=getattr(ns, "server_command", None),
        async_pages=ns.async_pages,
        poll_seconds=ns.poll_seconds,
        job_timeout=ns.job_timeout,
        min_chars_per_page=ns.min_chars_per_page,
        privacy=ns.privacy,
    )
    canonical_privacy = require_canonical_privacy(cfg.privacy)

    source_sha256 = _hash_regular_source(source)
    candidate_id = source_sha256[:16]
    title = _resolve_title(ns.title, source)
    source_name = _validate_source_name(source)
    force = bool(getattr(ns, "force", False))

    supersedes: str | None = None
    with candidates_lock(cfg.candidates_dir):
        pending_exists = _has_pending_candidate(cfg.candidates_dir, source_sha256, candidate_id)
        records = read_ledger(cfg.candidates_dir)
        approved_record = latest_approved_for_source(records, source_sha256)
        if (pending_exists or approved_record is not None) and not force:
            print(
                json.dumps(
                    {
                        "status": "duplicate",
                        "id": candidate_id,
                        "source_sha256": source_sha256,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if force and approved_record is not None:
            supersedes = _extract_supersedes_path(approved_record)

    body, engine, pages = _run_ocr_via_mcp(source, media, cfg)
    quality = _compute_quality(body, pages, cfg.min_chars_per_page)

    with candidates_lock(cfg.candidates_dir):
        pending_exists = _has_pending_candidate(cfg.candidates_dir, source_sha256, candidate_id)
        records = read_ledger(cfg.candidates_dir)
        approved_record = latest_approved_for_source(records, source_sha256)
        if (pending_exists or approved_record is not None) and not force:
            print(
                json.dumps(
                    {
                        "status": "duplicate",
                        "id": candidate_id,
                        "source_sha256": source_sha256,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if force and approved_record is not None:
            supersedes = _extract_supersedes_path(approved_record)

        created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        frontmatter: dict[str, Any] = {
            "title": title,
            "source_sha256": source_sha256,
            "source_name": source_name,
            "engine": engine,
            "pages": pages,
            "created_at": created_at,
            "quality": quality,
            "privacy": canonical_privacy,
            "ingest": _INGEST_VERSION,
        }
        if supersedes is not None:
            frontmatter["supersedes"] = supersedes

        _assert_no_rooted_metadata(frontmatter)

        fm_yaml = yaml.safe_dump(
            frontmatter,
            sort_keys=False,
            allow_unicode=True,
            width=4096,
        )
        if not fm_yaml.endswith("\n"):
            fm_yaml += "\n"
        note_bytes = f"---\n{fm_yaml}---\n{body}".encode()

        candidate_meta: dict[str, Any] = {"id": candidate_id, **frontmatter}
        _assert_no_rooted_metadata(candidate_meta)
        candidate_json_bytes = (
            json.dumps(candidate_meta, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")

        _stage_and_install_candidate(
            candidates_dir=cfg.candidates_dir,
            candidate_id=candidate_id,
            note_bytes=note_bytes,
            candidate_json_bytes=candidate_json_bytes,
            force=force,
        )

    print(
        json.dumps(
            {
                "status": "added",
                "id": candidate_id,
                "quality": quality,
                "engine": engine,
                "pages": pages,
                "privacy": canonical_privacy,
            },
            ensure_ascii=False,
        )
    )
    return 0


__all__ = [
    "MAX_OUTPUT_FILE_BYTES",
    "run_cli",
]
