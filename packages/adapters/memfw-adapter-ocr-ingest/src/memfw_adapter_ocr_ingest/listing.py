"""Pending candidate listing for ``memfw-ocr-ingest list``."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from .config import (
    CANONICAL_PRIVACY_CLASSES,
    MAX_CONFIG_BYTES,
    check_queue_not_overlapping_notes,
    collect_notes_roots,
    load_config_file,
    validate_candidate_id,
)
from .errors import INVALID_CANDIDATE, INVALID_CONFIG, OcrIngestError
from .ledger import PUBLISH_MARKER_PREFIX, PUBLISH_MARKER_SUFFIX

CANDIDATE_JSON_FILENAME: Final[str] = "candidate.json"
MAX_CANDIDATE_JSON_BYTES: Final[int] = MAX_CONFIG_BYTES
LIST_ITEM_KEYS: Final[tuple[str, ...]] = (
    "id",
    "title",
    "engine",
    "pages",
    "quality",
    "privacy",
    "created_at",
)
_TABLE_COLUMNS: Final[tuple[tuple[str, str], ...]] = (
    ("id", "ID"),
    ("quality", "QUALITY"),
    ("pages", "PAGES"),
    ("engine", "ENGINE"),
    ("privacy", "PRIVACY"),
    ("created_at", "CREATED_AT"),
    ("title", "TITLE"),
)
_PUBLISH_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    rf"\A{re.escape(PUBLISH_MARKER_PREFIX)}([0-9a-f]{{16}}){re.escape(PUBLISH_MARKER_SUFFIX)}\Z"
)
_FILE_READ_FLAGS: Final[int] = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)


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


def _read_candidate_summary(root_fd: int, candidate_id: str) -> dict[str, Any] | None:
    """Read metadata-only summary from ``<candidate_id>/candidate.json`` (never ``note.md``)."""

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        cand_fd = os.open(candidate_id, dir_flags, dir_fd=root_fd)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
            return None
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    file_fd = -1
    try:
        cand_info = os.fstat(cand_fd)
        if not stat.S_ISDIR(cand_info.st_mode):
            return None

        try:
            file_fd = os.open(CANDIDATE_JSON_FILENAME, _FILE_READ_FLAGS, dir_fd=cand_fd)
        except FileNotFoundError:
            return None
        except OSError:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

        file_info = os.fstat(file_fd)
        if not stat.S_ISREG(file_info.st_mode) or file_info.st_size > MAX_CANDIDATE_JSON_BYTES:
            raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

        with os.fdopen(file_fd, "rb") as handle:
            file_fd = -1
            raw = handle.read(MAX_CANDIDATE_JSON_BYTES + 1)
    except OcrIngestError:
        raise
    except OSError:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(cand_fd)

    if len(raw) > MAX_CANDIDATE_JSON_BYTES:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1) from None

    if not isinstance(parsed, dict):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    raw_id = parsed.get("id")
    if raw_id is not None and raw_id != candidate_id:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    title = parsed.get("title")
    engine = parsed.get("engine")
    pages = parsed.get("pages")
    quality = parsed.get("quality")
    created_at = parsed.get("created_at")
    privacy = parsed.get("privacy")

    if not isinstance(title, str):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    if not isinstance(engine, str):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 0:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    if not isinstance(quality, str) or not quality:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    if not isinstance(created_at, str) or not created_at:
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)
    if (
        not isinstance(privacy, str)
        or not privacy
        or privacy != privacy.strip()
        or privacy not in CANONICAL_PRIVACY_CLASSES
    ):
        raise OcrIngestError(INVALID_CANDIDATE, exit_code=1)

    return {
        "id": candidate_id,
        "title": title,
        "engine": engine,
        "pages": pages,
        "quality": quality,
        "privacy": privacy,
        "created_at": created_at,
    }


def _sort_key(item: dict[str, Any]) -> tuple[int, str, str]:
    return (0 if item["quality"] == "low" else 1, str(item["created_at"]), str(item["id"]))


def find_incomplete_publishes(candidates_dir: Path) -> list[str]:
    """Read-only scan for incomplete approve publish markers (sorted candidate IDs)."""

    raw_str = str(candidates_dir)
    if not raw_str or "\x00" in raw_str:
        return []

    try:
        st = os.lstat(candidates_dir)
    except OSError:
        return []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return []

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(candidates_dir, dir_flags)
    except OSError:
        return []

    incomplete: list[str] = []
    try:
        try:
            names = os.listdir(root_fd)
        except OSError:
            return []
        for name in names:
            match = _PUBLISH_MARKER_RE.match(name)
            if match is None:
                continue
            try:
                entry_st = os.lstat(name, dir_fd=root_fd)
            except OSError:
                continue
            if stat.S_ISLNK(entry_st.st_mode) or not stat.S_ISREG(entry_st.st_mode):
                continue
            incomplete.append(match.group(1))
    finally:
        os.close(root_fd)

    incomplete.sort()
    return incomplete


def list_candidates(
    candidates_dir: Path,
    *,
    notes_roots: Sequence[Path] = (),
) -> list[dict[str, Any]]:
    """Return pending candidate summaries ordered ``low`` quality first, then ``created_at``."""

    raw_str = str(candidates_dir)
    if not raw_str or "\x00" in raw_str:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    check_queue_not_overlapping_notes(candidates_dir, notes_roots)

    try:
        st = os.lstat(candidates_dir)
    except FileNotFoundError:
        return []
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OcrIngestError(INVALID_CONFIG, exit_code=2)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(candidates_dir, dir_flags)
    except FileNotFoundError:
        return []
    except OSError:
        raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None

    items: list[dict[str, Any]] = []
    try:
        try:
            info = os.fstat(root_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise OcrIngestError(INVALID_CONFIG, exit_code=2)
            names = os.listdir(root_fd)
        except OcrIngestError:
            raise
        except OSError:
            raise OcrIngestError(INVALID_CONFIG, exit_code=2) from None
        for name in names:
            if name.startswith(".") or name.startswith("_"):
                continue
            try:
                entry_st = os.lstat(name, dir_fd=root_fd)
            except OSError:
                continue
            if stat.S_ISLNK(entry_st.st_mode) or not stat.S_ISDIR(entry_st.st_mode):
                continue
            try:
                valid_id = validate_candidate_id(name)
            except OcrIngestError:
                continue
            summary = _read_candidate_summary(root_fd, valid_id)
            if summary is not None:
                items.append(summary)
    finally:
        os.close(root_fd)

    items.sort(key=_sort_key)
    return items


def _sanitize_cell(value: object) -> str:
    return " ".join(str(value).split())


def _format_table(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""

    headers = [label for _, label in _TABLE_COLUMNS]
    rows = [[_sanitize_cell(item[key]) for key, _ in _TABLE_COLUMNS] for item in items]
    widths = [
        max(len(headers[col]), *(len(row[col]) for row in rows))
        for col in range(len(_TABLE_COLUMNS))
    ]

    def _render(cells: list[str]) -> str:
        padded = [
            cells[idx].ljust(widths[idx]) if idx < len(cells) - 1 else cells[idx]
            for idx in range(len(cells))
        ]
        return "  ".join(padded)

    lines = [_render(headers)]
    lines.extend(_render(row) for row in rows)
    return "\n".join(lines)


def run_cli(ns: argparse.Namespace) -> int:
    """Execute ``memfw-ocr-ingest list`` (strictly read-only)."""

    candidates_dir, notes_roots = _resolve_candidates_dir_and_notes(ns)
    items = list_candidates(candidates_dir, notes_roots=notes_roots)
    incomplete = find_incomplete_publishes(candidates_dir)
    if incomplete:
        print(f"warning: publish_incomplete {' '.join(incomplete)}", file=sys.stderr)
    if bool(getattr(ns, "as_json", False)):
        print(json.dumps(items, ensure_ascii=False))
    else:
        table = _format_table(items)
        if table:
            print(table)
    return 0


__all__ = [
    "CANDIDATE_JSON_FILENAME",
    "LIST_ITEM_KEYS",
    "MAX_CANDIDATE_JSON_BYTES",
    "find_incomplete_publishes",
    "list_candidates",
    "run_cli",
]
