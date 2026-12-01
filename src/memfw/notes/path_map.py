"""Deterministic, fail-closed note path mapping (M8). Stdlib only.

Re-implements QMD 2.5.3's ``handelize`` path-normalisation rule so queries
returning handelized paths can be resolved deterministically back to real
Markdown files without guessing or fuzzy matching. Ambiguous collisions fail
closed.
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from .index import note_file_inside_root

DEFAULT_MAX_NOTES: Final = 50_000
_EXT_RE: Final = re.compile(r"(\.[a-z0-9]+)$", re.IGNORECASE)
_LAST_EXT_RE: Final = re.compile(r"\.[^.]+$")
_DRIVE_RE: Final = re.compile(r"^[A-Za-z]:")

ResolutionStatus = Literal["exact", "handelized", "ambiguous", "not_found", "unsafe"]


def _category(char: str) -> str:
    return unicodedata.category(char)


def _keep(char: str) -> bool:
    """``[\\p{L}\\p{N}$]``: a letter, a number or ``$``."""

    return char == "$" or _category(char)[0] in "LN"


def _emoji_to_hex(segment: str) -> str:
    """``(?:\\p{So}\\p{Mn}?|\\p{Sk})+`` runs -> dash-joined hex code points."""

    out: list[str] = []
    index = 0
    size = len(segment)
    while index < size:
        if _category(segment[index]) not in ("So", "Sk"):
            out.append(segment[index])
            index += 1
            continue
        run: list[str] = []
        while index < size:
            category = _category(segment[index])
            if category == "So":
                run.append(segment[index])
                index += 1
                if index < size and _category(segment[index]) == "Mn":
                    index += 1
            elif category == "Sk":
                run.append(segment[index])
                index += 1
            else:
                break
        out.append("-".join(f"{ord(char):x}" for char in run))
    return "".join(out)


def _clean(text: str) -> str:
    """Replace each run of non-kept characters with ``-``; strip outer dashes."""

    out: list[str] = []
    in_run = False
    for char in text:
        if _keep(char):
            out.append(char)
            in_run = False
        elif not in_run:
            out.append("-")
            in_run = True
    return "".join(out).strip("-")


def handelize(path: str) -> str | None:
    """Deterministic QMD-compatible handle for relative note path ``path``."""

    if not path or not path.strip():
        return None
    segments = [part for part in path.split("/") if part]
    last = segments[-1] if segments else ""
    stem = _LAST_EXT_RE.sub("", last, count=1)
    if not any(char == "$" or _category(char) in ("So", "Sk") or _keep(char) for char in stem):
        return None
    parts = path.replace("___", "/").split("/")
    cleaned: list[str] = []
    for index, segment in enumerate(parts):
        segment = _emoji_to_hex(segment)
        if index == len(parts) - 1:
            match = _EXT_RE.search(segment)
            ext = match.group(1) if match else ""
            name = segment[: -len(ext)] if ext else segment
            cleaned.append(_clean(name) + ext)
        else:
            cleaned.append(_clean(segment))
    result = "/".join(part for part in cleaned if part)
    return result or None


def clean_relative_note_path(raw: object) -> str | None:
    """Return normalized safe POSIX relative path, or ``None`` if unsafe."""

    text = str(raw or "").strip().lstrip("/")
    if not text or "\x00" in text or "\\" in text or _DRIVE_RE.match(text):
        return None
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def exact_disk_file(root: Path, rel: str) -> Path | None:
    """Resolve ``rel`` under ``root`` with strict case-sensitive segment matching & no symlinks."""

    cleaned = clean_relative_note_path(rel)
    if cleaned is None:
        return None
    try:
        root_info = os.lstat(root)
    except OSError:
        return None
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return None

    parts = cleaned.split("/")
    cursor = root
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        matched_entry: os.DirEntry[str] | None = None
        try:
            with os.scandir(cursor) as it:
                for entry in it:
                    if entry.name == part:
                        matched_entry = entry
                        break
        except OSError:
            return None
        if matched_entry is None:
            return None
        try:
            if matched_entry.is_symlink():
                return None
            if is_last and not matched_entry.is_file(follow_symlinks=False):
                return None
            if not is_last and not matched_entry.is_dir(follow_symlinks=False):
                return None
        except OSError:
            return None
        cursor = cursor / part

    if not note_file_inside_root(cursor, root):
        return None
    return cursor


@dataclass(frozen=True, slots=True)
class PathResolution:
    """Result of deterministic note path resolution (never guesses on ambiguity)."""

    status: ResolutionStatus
    resolved: str | None = None


class NotePathMap:
    """Exact + unambiguous handelized mapping over Markdown notes under ``root``."""

    def __init__(
        self,
        *,
        exact_files: frozenset[str],
        handle_to_rel: dict[str, str],
        ambiguous_handles: frozenset[str],
        colliding_files: int = 0,
    ) -> None:
        self.exact_files = exact_files
        self.handle_to_rel = dict(handle_to_rel)
        self.ambiguous_handles = ambiguous_handles
        self.colliding_files = colliding_files

    @classmethod
    def from_root(
        cls,
        root: Path,
        *,
        max_files: int = DEFAULT_MAX_NOTES,
    ) -> NotePathMap:
        """Scan ``root`` without following symlinks or entering hidden directories."""

        try:
            info = os.lstat(root)
        except OSError:
            return cls(
                exact_files=frozenset(),
                handle_to_rel={},
                ambiguous_handles=frozenset(),
            )
        if not stat.S_ISDIR(info.st_mode):
            return cls(
                exact_files=frozenset(),
                handle_to_rel={},
                ambiguous_handles=frozenset(),
            )

        if max_files <= 0:
            return cls(
                exact_files=frozenset(),
                handle_to_rel={},
                ambiguous_handles=frozenset(),
            )
        exact: set[str] = set()
        groups: dict[str, list[str]] = {}
        scanned = 0
        for directory, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = sorted(
                name
                for name in dirs
                if not name.startswith(".")
                and not os.path.islink(os.path.join(directory, name))
            )
            for name in sorted(files):
                if name.startswith(".") or not name.endswith(".md"):
                    continue
                full = Path(directory) / name
                try:
                    finfo = os.lstat(full)
                except OSError:
                    continue
                if stat.S_ISLNK(finfo.st_mode) or not stat.S_ISREG(finfo.st_mode):
                    continue
                rel = full.relative_to(root).as_posix()
                exact.add(rel)
                handle = handelize(rel)
                if handle is not None:
                    groups.setdefault(handle, []).append(rel)
                scanned += 1
                if scanned >= max_files:
                    break
            if scanned >= max_files:
                break

        handle_to_rel: dict[str, str] = {}
        ambiguous: set[str] = set()
        colliding_files = 0
        for handle, rels in groups.items():
            if len(rels) == 1:
                handle_to_rel[handle] = rels[0]
            else:
                ambiguous.add(handle)
                colliding_files += len(rels)

        return cls(
            exact_files=frozenset(exact),
            handle_to_rel=handle_to_rel,
            ambiguous_handles=frozenset(ambiguous),
            colliding_files=colliding_files,
        )

    def resolve(self, requested: str) -> PathResolution:
        """Resolve ``requested`` strictly: exact -> ambiguous fail-closed -> unique handle."""

        cleaned = clean_relative_note_path(requested)
        if cleaned is None:
            return PathResolution(status="unsafe", resolved=None)
        if cleaned in self.exact_files:
            return PathResolution(status="exact", resolved=cleaned)
        if cleaned in self.ambiguous_handles:
            return PathResolution(status="ambiguous", resolved=None)
        if cleaned in self.handle_to_rel:
            return PathResolution(status="handelized", resolved=self.handle_to_rel[cleaned])
        return PathResolution(status="not_found", resolved=None)


__all__ = [
    "DEFAULT_MAX_NOTES",
    "NotePathMap",
    "PathResolution",
    "ResolutionStatus",
    "clean_relative_note_path",
    "exact_disk_file",
    "handelize",
]
