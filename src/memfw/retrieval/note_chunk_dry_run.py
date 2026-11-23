"""Read-only unified note chunking dry-run over a notes tree (M8)."""

from __future__ import annotations

import errno
import hashlib
import math
import os
import stat
from collections import Counter
from pathlib import Path
from typing import Any, Final

from memfw.notes.path_map import handelize
from memfw.retrieval.note_chunks import (
    MAX_CHUNK_CHARS,
    MIN_CHUNK_CHARS,
    bm25_inputs,
    chunk_note,
    qdrant_inputs,
    qmd_inputs,
)

DRY_RUN_SCHEMA: Final = "note-chunk-dry-run/1"
DEFAULT_MAX_FILE_BYTES: Final = 2 * 1024 * 1024
_ALLOWED_PRIVACIES: Final = frozenset({"public", "shared", "local-private"})


def _safe_privacy(raw: str) -> str:
    norm = str(raw or "").strip().lower()
    if not norm:
        return "unset"
    if norm == "private":
        return "local-private"
    return norm if norm in _ALLOWED_PRIVACIES else "other"


def _heading_depth(heading: str) -> str:
    if not heading or heading == "(root)":
        return "0"
    depth = len(heading.split(" / "))
    return str(min(6, max(1, depth)))


def _percentile(sorted_values: list[int], q: float) -> int:
    if not sorted_values:
        return 0
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = math.ceil(q * len(sorted_values)) - 1
    return sorted_values[max(0, min(len(sorted_values) - 1, idx))]


def _median(sorted_values: list[int]) -> int:
    n = len(sorted_values)
    if n == 0:
        return 0
    mid = n // 2
    if n % 2 == 1:
        return sorted_values[mid]
    return (sorted_values[mid - 1] + sorted_values[mid]) // 2


def dry_run_note_chunks(
    root: Path | str,
    *,
    max_files: int | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> dict[str, Any]:
    """Run read-only ``chunk_note`` dry-run stats without exposing bodies, titles, or paths."""

    if max_files is not None and (isinstance(max_files, bool) or max_files < 1):
        raise ValueError("max_files must be a positive integer")
    if isinstance(max_file_bytes, bool) or max_file_bytes < 1:
        raise ValueError("max_file_bytes must be a positive integer")

    candidate = Path(root).expanduser()
    try:
        info = os.lstat(candidate)
    except FileNotFoundError:
        raise ValueError("notes root does not exist") from None
    except OSError:
        raise ValueError("notes root is unreadable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("notes root must be a plain directory")
    resolved_root = candidate.resolve()
    root_hash = "sha256:" + hashlib.sha256(str(resolved_root).encode("utf-8")).hexdigest()[:16]

    files_scanned = 0
    files_chunked = 0
    files_empty = 0
    files_skipped = 0
    files_errors = 0
    truncated = False

    lengths: list[int] = []
    over_max = 0
    under_min = 0
    heading_depths: Counter[str] = Counter()
    by_privacy: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    handle_counts: Counter[str] = Counter()

    qmd_total = 0
    bm25_total = 0
    qdrant_total = 0
    pageindex_notes = 0
    pageindex_nodes = 0

    def _on_walk_error(_exc: OSError) -> None:
        nonlocal files_errors
        reasons["unreadable"] += 1
        files_errors += 1

    for directory, dirs, files in os.walk(resolved_root, followlinks=False, onerror=_on_walk_error):
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            full_dir = os.path.join(directory, dname)
            if dname.startswith("."):
                reasons["hidden_skipped"] += 1
                files_skipped += 1
            elif os.path.islink(full_dir):
                reasons["symlink_dir_skipped"] += 1
                files_skipped += 1
            else:
                kept_dirs.append(dname)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            if fname.startswith("."):
                reasons["hidden_skipped"] += 1
                files_skipped += 1
                continue
            full = Path(directory) / fname
            try:
                finfo = os.lstat(full)
            except OSError:
                reasons["unreadable"] += 1
                files_errors += 1
                continue
            if stat.S_ISLNK(finfo.st_mode) or not stat.S_ISREG(finfo.st_mode):
                reasons["symlink_skipped"] += 1
                files_skipped += 1
                continue
            if not fname.endswith(".md"):
                reasons["non_markdown"] += 1
                files_skipped += 1
                continue
            if max_files is not None and files_scanned >= max_files:
                truncated = True
                break

            files_scanned += 1
            rel = full.relative_to(resolved_root).as_posix()
            handle = handelize(rel)
            if handle is not None:
                handle_counts[handle] += 1

            if finfo.st_size > max_file_bytes:
                reasons["too_large"] += 1
                files_skipped += 1
                continue

            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(full, flags)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    reasons["symlink_skipped"] += 1
                    files_skipped += 1
                else:
                    reasons["unreadable"] += 1
                    files_errors += 1
                continue
            try:
                with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle_io:
                    fd_stat = os.fstat(handle_io.fileno())
                    if not stat.S_ISREG(fd_stat.st_mode):
                        reasons["symlink_skipped"] += 1
                        files_skipped += 1
                        continue
                    if fd_stat.st_size > max_file_bytes:
                        reasons["too_large"] += 1
                        files_skipped += 1
                        continue
                    text = handle_io.read()
            except OSError:
                reasons["unreadable"] += 1
                files_errors += 1
                continue

            chunked = chunk_note(rel, text)
            if not chunked.chunks:
                files_empty += 1
                reasons["empty_note"] += 1
                continue

            files_chunked += 1
            qmd_total += len(qmd_inputs(chunked.chunks))
            bm25_total += len(bm25_inputs(chunked.chunks))
            qdrant_total += len(qdrant_inputs(chunked.chunks))
            if chunked.pageindex:
                pageindex_notes += 1
                pageindex_nodes += len(chunked.pageindex)

            for chunk in chunked.chunks:
                clen = len(chunk.text)
                lengths.append(clen)
                if clen > MAX_CHUNK_CHARS:
                    over_max += 1
                if len("".join(chunk.text.split())) < MIN_CHUNK_CHARS:
                    under_min += 1
                heading_depths[_heading_depth(chunk.heading)] += 1
                by_privacy[_safe_privacy(chunk.privacy)] += 1
        if truncated:
            break

    ambiguous_handles = sum(1 for count in handle_counts.values() if count > 1)
    colliding_files = sum(count for count in handle_counts.values() if count > 1)
    if ambiguous_handles > 0:
        reasons["path_collision"] = ambiguous_handles

    lengths.sort()
    return {
        "schema": DRY_RUN_SCHEMA,
        "root_hash": root_hash,
        "files": {
            "scanned": files_scanned,
            "chunked": files_chunked,
            "empty": files_empty,
            "skipped": files_skipped,
            "errors": files_errors,
            "truncated": truncated,
        },
        "chunks": {
            "total": len(lengths),
            "min_chars": lengths[0] if lengths else 0,
            "median_chars": _median(lengths),
            "p95_chars": _percentile(lengths, 0.95),
            "max_chars": lengths[-1] if lengths else 0,
            "over_max_chars": over_max,
            "under_min_chars": under_min,
            "heading_depths": {k: heading_depths[k] for k in sorted(heading_depths)},
            "by_privacy": {k: by_privacy[k] for k in sorted(by_privacy)},
        },
        "exports": {
            "qmd_inputs": qmd_total,
            "bm25_inputs": bm25_total,
            "qdrant_inputs": qdrant_total,
            "pageindex_notes": pageindex_notes,
            "pageindex_nodes": pageindex_nodes,
        },
        "collisions": {
            "ambiguous_handles": ambiguous_handles,
            "colliding_files": colliding_files,
        },
        "reason_codes": {k: reasons[k] for k in sorted(reasons)},
    }


__all__ = [
    "DEFAULT_MAX_FILE_BYTES",
    "DRY_RUN_SCHEMA",
    "dry_run_note_chunks",
]
