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
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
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
    check_queue_not_overlapping_notes,
    collect_notes_roots,
    detect_media_kind,
    load_config_file,
    require_canonical_privacy,
)
from .errors import (
    BAD_TOOL_RESULT,
    FILE_NOT_FOUND,
    INTERNAL_ERROR,
    INVALID_CANDIDATE,
    INVALID_CONFIG,
    INVALID_LEDGER,
    JOB_TIMEOUT,
    OCR_FAILED,
    SOURCE_CHANGED,
    TOOL_ERROR,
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
_OCR_DPI: Final[int] = 200
_JOB_RESULT_MAX_CHARS: Final[int] = 200
_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")


def _snapshot_regular_source(source: Path) -> tuple[str, tuple[int, int, int, int]]:
    """Validate ``source`` is a readable regular file and return ``(sha256, stat_sig)``."""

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
        stat_sig = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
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

    return digest.hexdigest().lower(), stat_sig


def _verify_source_unchanged(
    resolved_source: Path,
    *,
    expected_sha256: str,
    expected_stat_sig: tuple[int, int, int, int],
) -> None:
    """Re-stat and re-hash ``resolved_source`` after OCR; fail with ``source_changed``."""

    try:
        live_sha256, live_stat_sig = _snapshot_regular_source(resolved_source)
    except OcrIngestError:
        raise OcrIngestError(SOURCE_CHANGED, exit_code=1) from None
    if live_sha256 != expected_sha256 or live_stat_sig != expected_stat_sig:
        raise OcrIngestError(SOURCE_CHANGED, exit_code=1)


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
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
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


@contextmanager
def _pinned_private_subdir(parent: Path, name: str) -> Iterator[tuple[Path, int, tuple[int, int]]]:
    """Create a ``0700`` private subdir and keep its ``dir_fd`` and ``(dev, ino)`` pinned."""

    sub = parent / name
    os.mkdir(sub, CANDIDATE_DIR_MODE)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(sub, dir_flags)
    try:
        os.fchmod(dir_fd, CANDIDATE_DIR_MODE)
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("not a directory")
        identity = (info.st_dev, info.st_ino)
        yield sub.resolve(strict=True), dir_fd, identity
    finally:
        os.close(dir_fd)


def _read_output_file_confined(
    raw_path: str,
    allowed_dir: Path,
    *,
    allowed_dir_fd: int,
    expected_identity: tuple[int, int],
    tool: str,
) -> str:
    """Safely read a server-written UTF-8 file confined inside a pinned ``allowed_dir_fd``."""

    if not raw_path or "\x00" in raw_path:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)

    # Confirm the path on disk still refers to the exact pinned directory (never replaced).
    try:
        live_st = os.lstat(allowed_dir)
    except OSError:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool) from None
    if stat.S_ISLNK(live_st.st_mode) or not stat.S_ISDIR(live_st.st_mode):
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)
    if (live_st.st_dev, live_st.st_ino) != expected_identity:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)

    candidate = Path(raw_path)
    if ".." in candidate.parts:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)

    if candidate.is_absolute():
        try:
            rel = candidate.relative_to(allowed_dir)
        except ValueError:
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool) from None
        rel_parts = rel.parts
    else:
        rel_parts = candidate.parts

    if not rel_parts:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)
    for part in rel_parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    cur_fd = allowed_dir_fd
    owns_cur = False
    file_fd = -1
    try:
        for seg in rel_parts[:-1]:
            next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            if owns_cur:
                os.close(cur_fd)
            cur_fd = next_fd
            owns_cur = True

        file_fd = os.open(rel_parts[-1], file_flags, dir_fd=cur_fd)
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)
        if info.st_nlink != 1:
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)
        if info.st_size > MAX_OUTPUT_FILE_BYTES:
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)

        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            raw = handle.read(MAX_OUTPUT_FILE_BYTES + 1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool) from None
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if owns_cur:
            os.close(cur_fd)

    if len(raw) > MAX_OUTPUT_FILE_BYTES:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool) from None


def _require_json_mapping(res: ToolResult, *, tool: str) -> Mapping[str, Any]:
    if not res.is_json or not isinstance(res.payload, Mapping):
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=tool)
    return res.payload


def _map_mcp_error(exc: McpStdioError, *, fallback_tool: str | None) -> OcrIngestError:
    err_tool = exc.tool or fallback_tool
    if exc.code in ("mcp_tool_error", "mcp_error"):
        return OcrIngestError(TOOL_ERROR, exit_code=1, tool=err_tool, rpc_code=exc.rpc_code)
    if exc.code == "mcp_timeout":
        return OcrIngestError(JOB_TIMEOUT, exit_code=1, tool=err_tool)
    if exc.code in ("mcp_bad_result", "mcp_message_too_large", "mcp_flood"):
        return OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool=err_tool)
    return OcrIngestError(TOOL_ERROR, exit_code=1, tool=err_tool, rpc_code=exc.rpc_code)


def _call_tool_checked(
    client: McpStdioClient,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    timeout: float | None = None,
) -> ToolResult:
    try:
        return client.call_tool(tool_name, arguments, timeout=timeout)
    except McpStdioError as exc:
        raise _map_mcp_error(exc, fallback_tool=tool_name) from None


def _parse_pdf_info(res: ToolResult) -> tuple[int, bool]:
    """Strictly parse ``pdf_info`` per O2 spec: ``pages`` and ``words_per_page >= 50``."""

    payload = _require_json_mapping(res, tool="pdf_info")

    raw_pages = payload.get("pages")
    if isinstance(raw_pages, bool) or not isinstance(raw_pages, int) or raw_pages < 1:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_info")

    has_wpp = "words_per_page" in payload and payload["words_per_page"] is not None
    has_rec = "recommendation" in payload and payload["recommendation"] is not None
    if not has_wpp and not has_rec:
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_info")

    if has_rec and not isinstance(payload["recommendation"], str):
        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_info")

    if has_wpp:
        raw_wpp = payload["words_per_page"]
        if isinstance(raw_wpp, bool) or not isinstance(raw_wpp, int | float):
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_info")
        wpp_val = float(raw_wpp)
        if not math.isfinite(wpp_val) or wpp_val < 0.0:
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_info")
        return raw_pages, wpp_val >= 50.0

    rec_val = str(payload["recommendation"])
    if rec_val == "pdf_text":
        return raw_pages, True
    if rec_val in ("ocr_pdf", "ocr_submit"):
        return raw_pages, False
    raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_info")


def _poll_async_job(
    client: McpStdioClient,
    job_id: str,
    *,
    poll_seconds: float,
    deadline: float,
) -> None:
    """Poll ``ocr_job_status`` strictly using boolean ``running`` until ``False`` or timeout."""

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise OcrIngestError(JOB_TIMEOUT, exit_code=1, tool="ocr_job_status")

        status_res = _call_tool_checked(
            client,
            "ocr_job_status",
            {"job_id": job_id},
            timeout=remaining,
        )
        status_payload = _require_json_mapping(status_res, tool="ocr_job_status")

        running = status_payload.get("running")
        if not isinstance(running, bool):
            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="ocr_job_status")

        if running is False:
            return

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise OcrIngestError(JOB_TIMEOUT, exit_code=1, tool="ocr_job_status")
        time.sleep(min(poll_seconds, remaining))
        if time.monotonic() >= deadline:
            raise OcrIngestError(JOB_TIMEOUT, exit_code=1, tool="ocr_job_status")


def _run_ocr_via_mcp(
    source: Path,
    media: MediaKind,
    cfg: IngestConfig,
) -> tuple[str, str, int]:
    """Invoke the local MCP stdio OCR server and return ``(body, engine, pages)``."""

    try:
        resolved_source = source.resolve(strict=True)
    except OSError:
        raise OcrIngestError(UNREADABLE_FILE, exit_code=1) from None

    try:
        raw_workdir = tempfile.mkdtemp(prefix="memfw-ocr-work-")
        os.chmod(raw_workdir, CANDIDATE_DIR_MODE)
        workdir = Path(raw_workdir).resolve(strict=True)
    except OSError:
        raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None

    try:
        # Leave total_timeout=None so initialize/pdf_info/ocr_submit do not consume
        # the async polling --job-timeout budget (which starts after ocr_submit returns).
        mcp_cfg = McpStdioConfig(
            command=cfg.server_command,
            env=cfg.server_env,
            tmpdir=workdir,
            initialize_timeout=30.0,
            default_timeout=max(30.0, cfg.job_timeout),
            total_timeout=None,
        )
        try:
            with create_mcp_client(mcp_cfg) as client:
                if media == "image":
                    res = _call_tool_checked(
                        client,
                        "ocr_image",
                        {"path": str(resolved_source), "lang": cfg.ocr_lang},
                    )
                    img_payload = _require_json_mapping(res, tool="ocr_image")
                    texts = img_payload.get("texts")
                    if not isinstance(texts, list) or not all(
                        isinstance(item, str) for item in texts
                    ):
                        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="ocr_image")
                    body = "\n".join(texts)
                    return body, "image", 1

                info_res = _call_tool_checked(
                    client,
                    "pdf_info",
                    {"path": str(resolved_source)},
                )
                pages_val, has_text_layer = _parse_pdf_info(info_res)

                if has_text_layer:
                    with _pinned_private_subdir(workdir, "pdf_text") as (
                        out_dir,
                        out_dir_fd,
                        out_dir_id,
                    ):
                        text_res = _call_tool_checked(
                            client,
                            "pdf_text",
                            {"path": str(resolved_source), "out_dir": str(out_dir)},
                        )
                        text_payload = _require_json_mapping(text_res, tool="pdf_text")
                        raw_text_path = text_payload.get("text_path")
                        if not isinstance(raw_text_path, str) or not raw_text_path.strip():
                            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="pdf_text")
                        body = _read_output_file_confined(
                            raw_text_path,
                            out_dir,
                            allowed_dir_fd=out_dir_fd,
                            expected_identity=out_dir_id,
                            tool="pdf_text",
                        )
                        return body, "pdftotext", pages_val

                if pages_val <= cfg.async_pages:
                    with _pinned_private_subdir(workdir, "ocr") as (
                        out_dir,
                        out_dir_fd,
                        out_dir_id,
                    ):
                        ocr_res = _call_tool_checked(
                            client,
                            "ocr_pdf",
                            {
                                "path": str(resolved_source),
                                "engine": cfg.ocr_engine,
                                "dpi": _OCR_DPI,
                                "lang": cfg.ocr_lang,
                                "out_dir": str(out_dir),
                            },
                        )
                        ocr_payload = _require_json_mapping(ocr_res, tool="ocr_pdf")
                        raw_engine = ocr_payload.get("engine")
                        if (
                            not isinstance(raw_engine, str)
                            or raw_engine not in _ALLOWED_PDF_OCR_ENGINES
                        ):
                            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="ocr_pdf")
                        raw_out_file = ocr_payload.get("output_file")
                        if not isinstance(raw_out_file, str) or not raw_out_file.strip():
                            raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="ocr_pdf")
                        body = _read_output_file_confined(
                            raw_out_file,
                            out_dir,
                            allowed_dir_fd=out_dir_fd,
                            expected_identity=out_dir_id,
                            tool="ocr_pdf",
                        )
                        return body, raw_engine, pages_val

                with _pinned_private_subdir(workdir, "ocr") as (
                    out_dir,
                    out_dir_fd,
                    out_dir_id,
                ):
                    submit_res = _call_tool_checked(
                        client,
                        "ocr_submit",
                        {
                            "path": str(resolved_source),
                            "engine": cfg.ocr_engine,
                            "dpi": _OCR_DPI,
                            "lang": cfg.ocr_lang,
                            "out_dir": str(out_dir),
                        },
                    )
                    submit_payload = _require_json_mapping(submit_res, tool="ocr_submit")
                    raw_job_id = submit_payload.get("job_id")
                    if not isinstance(raw_job_id, str) or not raw_job_id.strip():
                        raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="ocr_submit")

                    # Polling budget starts strictly AFTER ocr_submit returns.
                    poll_deadline = time.monotonic() + cfg.job_timeout
                    _poll_async_job(
                        client,
                        raw_job_id,
                        poll_seconds=cfg.poll_seconds,
                        deadline=poll_deadline,
                    )

                    result_res = _call_tool_checked(
                        client,
                        "ocr_job_result",
                        {"job_id": raw_job_id, "max_chars": _JOB_RESULT_MAX_CHARS},
                        timeout=max(5.0, cfg.job_timeout),
                    )
                    result_payload = _require_json_mapping(result_res, tool="ocr_job_result")
                    if (
                        "output_file" in result_payload
                        and result_payload["output_file"] is not None
                    ):
                        raw_out = result_payload["output_file"]
                        if not isinstance(raw_out, str) or not raw_out.strip():
                            raise OcrIngestError(
                                BAD_TOOL_RESULT, exit_code=1, tool="ocr_job_result"
                            )
                        body = _read_output_file_confined(
                            raw_out,
                            out_dir,
                            allowed_dir_fd=out_dir_fd,
                            expected_identity=out_dir_id,
                            tool="ocr_job_result",
                        )
                        return body, cfg.ocr_engine, pages_val

                    if result_payload.get("status") == "no output yet":
                        raise OcrIngestError(OCR_FAILED, exit_code=1, tool="ocr_job_result")

                    raise OcrIngestError(BAD_TOOL_RESULT, exit_code=1, tool="ocr_job_result")
        except McpStdioError as exc:
            raise _map_mcp_error(exc, fallback_tool=None) from None
        except OcrIngestError:
            raise
        except OSError:
            raise OcrIngestError(INTERNAL_ERROR, exit_code=1) from None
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
) -> None:
    """Atomically stage and install ``<candidates_dir>/<candidate_id>``.

    Never deletes or overwrites an existing pending candidate directory.
    """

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

        if target_exists:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

        os.rename(stage_dir, target_dir)
        staged = False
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
        ocr_engine=getattr(ns, "ocr_engine", None),
        ocr_lang=getattr(ns, "ocr_lang", None),
    )
    canonical_privacy = require_canonical_privacy(cfg.privacy)

    notes_roots = collect_notes_roots(getattr(ns, "notes_roots", None), config_data)
    check_queue_not_overlapping_notes(cfg.candidates_dir, notes_roots)

    source_sha256, source_stat_sig = _snapshot_regular_source(source)
    try:
        resolved_source = source.resolve(strict=True)
    except OSError:
        raise OcrIngestError(UNREADABLE_FILE, exit_code=2) from None
    candidate_id = source_sha256[:16]
    title = _resolve_title(ns.title, source)
    source_name = _validate_source_name(source)
    force = bool(getattr(ns, "force", False))

    supersedes: str | None = None
    with candidates_lock(cfg.candidates_dir):
        pending_exists = _has_pending_candidate(cfg.candidates_dir, source_sha256, candidate_id)
        records = read_ledger(cfg.candidates_dir)
        approved_record = latest_approved_for_source(records, source_sha256)
        if pending_exists or (approved_record is not None and not force):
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

    body, engine, pages = _run_ocr_via_mcp(resolved_source, media, cfg)
    _verify_source_unchanged(
        resolved_source,
        expected_sha256=source_sha256,
        expected_stat_sig=source_stat_sig,
    )
    quality = _compute_quality(body, pages, cfg.min_chars_per_page)

    with candidates_lock(cfg.candidates_dir):
        pending_exists = _has_pending_candidate(cfg.candidates_dir, source_sha256, candidate_id)
        records = read_ledger(cfg.candidates_dir)
        approved_record = latest_approved_for_source(records, source_sha256)
        if pending_exists or (approved_record is not None and not force):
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

        created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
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

        candidate_meta: dict[str, Any] = {
            "id": candidate_id,
            "source_sha256": source_sha256,
            "source_name": source_name,
            "title": title,
            "engine": engine,
            "pages": pages,
            "quality": quality,
            "privacy": canonical_privacy,
            "created_at": created_at,
        }
        if supersedes is not None:
            candidate_meta["supersedes"] = supersedes
        _assert_no_rooted_metadata(candidate_meta)
        candidate_json_bytes = (
            json.dumps(candidate_meta, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")

        _stage_and_install_candidate(
            candidates_dir=cfg.candidates_dir,
            candidate_id=candidate_id,
            note_bytes=note_bytes,
            candidate_json_bytes=candidate_json_bytes,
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
