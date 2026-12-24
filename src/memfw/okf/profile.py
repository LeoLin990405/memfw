"""Shared OKF v0.3 profile definitions (``okf-profile-v1``).

Target spec: Open Knowledge Format v0.3 pinned to commit
``527e81aff55992be21507e97004286789126f88c``.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import yaml
from yaml.events import AliasEvent
from yaml.nodes import Node

OKF_V03_VERSION = "0.3"


@dataclass(frozen=True, slots=True)
class OkfDeclaration:
    """A declared OKF version, kept as a kind plus a token.

    Validity (is this 0.3?) is separate from agreement. A number agrees with
    the text of that same number, and only the number 0.3 is version 0.3.
    Booleans never share a token with a string the bundle can write.
    """

    kind: str
    token: str


def parse_okf_declaration(value: object) -> OkfDeclaration:
    if isinstance(value, str):
        text = value.strip()
        return OkfDeclaration("text", text) if text else OkfDeclaration("absent", "")
    if isinstance(value, bool):
        return OkfDeclaration("bool", "true" if value else "false")
    if isinstance(value, float) and value == value and str(value) == OKF_V03_VERSION:
        return OkfDeclaration("number", OKF_V03_VERSION)
    if isinstance(value, int):
        return OkfDeclaration("number", str(value))
    if isinstance(value, float):
        if value != value:
            token = "nan"
        elif value == float("inf"):
            token = "inf"
        elif value == float("-inf"):
            token = "-inf"
        else:
            token = str(value)
        return OkfDeclaration("number", token)
    if value is None:
        return OkfDeclaration("absent", "")
    return OkfDeclaration("other", type(value).__name__)


def declaration_is_v03(declaration: OkfDeclaration) -> bool:
    return declaration.kind in {"text", "number"} and declaration.token == OKF_V03_VERSION


def declarations_agree(left: OkfDeclaration, right: OkfDeclaration) -> bool:
    if left.kind == "absent" or right.kind == "absent":
        return left.kind == right.kind
    if declaration_is_v03(left) and declaration_is_v03(right):
        return True
    if {left.kind, right.kind} == {"number", "text"}:
        return left.token == right.token
    return left.kind == right.kind and left.token == right.token


def declared_okf_version(value: object) -> str | None:
    """One version token for callers that only need the declared text.

    A missing or blank value is undeclared. Unquoted YAML 0.3 is the string
    "0.3". Agreement between two declarations uses :func:`declarations_agree`.
    """

    declaration = parse_okf_declaration(value)
    if declaration.kind == "absent":
        return None
    if declaration.kind == "bool":
        return f"bool:{declaration.token}"
    if declaration.kind == "other":
        return f"other:{declaration.token}"
    return declaration.token


OKF_SPEC_COMMIT = "527e81aff55992be21507e97004286789126f88c"
MAX_BUNDLE_ENTRIES = 10_000
MAX_BUNDLE_FILE_BYTES = 2 * 1024 * 1024
SUPPORTED_OKF_VERSIONS = frozenset({"0.2", "0.3"})
RESERVED_FILES = frozenset({"index.md", "log.md"})
BUNDLE_METADATA_FILES = frozenset({"manifest.json", "normalize.diff"})
MEMFW_PREFIX = "x-memfw-"

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.S)

#: §2.1 OKF standard concept keys.
OKF_STANDARD_KEYS = frozenset(
    {
        "type",
        "title",
        "description",
        "tags",
        "status",
        "superseded_by",
        "sources",
        "generated",
        "verified",
        "resource",
        "stale_after",
    }
)

#: §2.2 Defined ``x-memfw-*`` extension keys allowed on concepts.
MEMFW_CONCEPT_EXTENSION_KEYS = frozenset(
    {
        "x-memfw-class",
        "x-memfw-privacy",
        "x-memfw-sensitivity",
        "x-memfw-tenant",
        "x-memfw-scope",
        "x-memfw-created",
        "x-memfw-updated",
        "x-memfw-status-original",
        "x-memfw-progress",
        "x-memfw-id",
    }
)

#: §1 Extension key allowed on root ``index.md``.
MEMFW_ROOT_INDEX_EXTENSION_KEYS = frozenset({"x-memfw-lint-ignore"})

#: Unprefixed legacy keys mapped to ``(prefixed_key, conflict_suffix)`` (§2.2).
UNPREFIXED_TO_MEMFW: dict[str, tuple[str, str]] = {
    "privacy": ("x-memfw-privacy", "privacy"),
    "sensitivity": ("x-memfw-sensitivity", "sensitivity"),
    "tenant": ("x-memfw-tenant", "tenant"),
    "scope": ("x-memfw-scope", "scope"),
    "created": ("x-memfw-created", "created"),
    "created_at": ("x-memfw-created", "created"),
    "updated": ("x-memfw-updated", "updated"),
    "updated_at": ("x-memfw-updated", "updated"),
    "modified_at": ("x-memfw-updated", "updated"),
    "oid": ("x-memfw-id", "id"),
    "id": ("x-memfw-id", "id"),
}

#: Reverse map from canonical suffix -> tuple of unprefixed legacy aliases.
CONFLICT_SUFFIX_ALIASES: dict[str, tuple[str, ...]] = {
    "privacy": ("privacy",),
    "sensitivity": ("sensitivity",),
    "tenant": ("tenant",),
    "scope": ("scope",),
    "created": ("created", "created_at"),
    "updated": ("updated", "updated_at", "modified_at"),
    "id": ("oid", "id"),
}

#: §3 Allowed concept types.
MEMORY_TYPES = frozenset(
    {"user", "feedback", "project", "reference", "lesson", "decision", "fact", "index"}
)
KNOWLEDGE_TYPES = frozenset(
    {"note", "concept", "course-note", "book-note", "paper-note", "index"}
)
EXPERIENCE_TYPES = frozenset({"lesson", "incident", "activity-log"})
ANY_TYPES = frozenset({"wrapper", "unclassified"})
VALID_TYPES = MEMORY_TYPES | KNOWLEDGE_TYPES | EXPERIENCE_TYPES | ANY_TYPES

#: §3 Normalization map: observed type -> (target_type, extra_fields).
TYPE_NORMALIZATION_MAP: dict[str, tuple[str, dict[str, str]]] = {
    "reference": ("reference", {}),
    "architecture-guide": ("reference", {}),
    "design": ("reference", {}),
    "feedback": ("feedback", {}),
    "project": ("project", {}),
    "index": ("index", {}),
    "user": ("user", {}),
    "user-model": ("user", {}),
    "redirect-note": ("wrapper", {"status": "deprecated"}),
    "memory-bridge": ("wrapper", {"status": "deprecated"}),
    "wrapper": ("wrapper", {"status": "deprecated"}),
    "legacy-wrapper": ("wrapper", {"status": "deprecated"}),
    "academic-course-wrapper": ("wrapper", {"status": "deprecated"}),
    "lesson": ("lesson", {}),
    "agent-memory-daily": ("activity-log", {"x-memfw-class": "experience"}),
    "academic-course-note": ("course-note", {}),
    "academic-book-chapter-note": ("book-note", {}),
    "academic-note": ("note", {}),
    "auxiliary-note": ("note", {}),
    "concept": ("concept", {}),
}

#: §4 Allowed OKF v0.3 status values.
VALID_STATUSES = frozenset({"draft", "stable", "deprecated"})

#: §4 Status migration map: original -> (normalized_status, optional x-memfw-progress).
STATUS_NORMALIZATION_MAP: dict[str, tuple[str, str | None]] = {
    "active": ("stable", None),
    "canonical": ("stable", None),
    "current": ("stable", None),
    "stable": ("stable", None),
    "complete": ("stable", None),
    "completed": ("stable", None),
    "upgraded": ("stable", None),
    "migrated": ("stable", None),
    "recorded": ("stable", None),
    "已读": ("stable", "read"),
    "candidate": ("draft", None),
    "partial": ("draft", None),
    "draft": ("draft", None),
    "not-started": ("draft", "unread"),
    "retired": ("deprecated", None),
    "archived": ("deprecated", None),
    "compatibility-shim": ("deprecated", None),
    "migrated-wrapper": ("deprecated", None),
    "deprecated": ("deprecated", None),
}

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_OFFSET_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|z|[+-]\d{2}:\d{2})$"
)
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\[\]\r\n]+)\]\]")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]\r\n]+\]\([^)\r\n]+\)")
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


class NoAliasLoader(yaml.SafeLoader):
    """YAML SafeLoader that refuses anchors/aliases and keeps timestamps as verbatim strings.

    Keeping timestamps as strings prevents PyYAML from raising ``ValueError`` on
    malformed unquoted dates (e.g. ``2026-02-30`` or ``+99:99``) and preserves
    the exact surface text for offset validation and conflict comparison.
    """

    def compose_node(self, parent: Node | None, index: Any) -> Node:
        if self.check_event(AliasEvent):
            raise yaml.YAMLError("YAML aliases are not accepted in OKF frontmatter")
        event = self.peek_event()  # type: ignore[no-untyped-call]
        if getattr(event, "anchor", None) is not None:
            raise yaml.YAMLError("YAML anchors are not accepted in OKF frontmatter")
        node = super().compose_node(parent, index)
        # Composer.compose_node never returns None; narrow for both stub generations.
        assert node is not None
        return node


def _construct_timestamp_str(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> str:
    return str(loader.construct_scalar(node))


NoAliasLoader.add_constructor("tag:yaml.org,2002:timestamp", _construct_timestamp_str)


def is_absent(value: Any) -> bool:
    """Return True when ``value`` counts as absent under OKF v0.3 §2.1."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def parse_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """Parse YAML frontmatter from ``text`` without allowing aliases.

    Returns ``(frontmatter_dict_or_None, body, error_reason_or_None)``.
    ``frontmatter_dict_or_None`` is ``None`` when no frontmatter block exists.
    """
    match = FRONTMATTER_RE.match(text)
    if match is None:
        return None, text, None
    try:
        loaded = yaml.load(match.group(1), Loader=NoAliasLoader)  # noqa: S506
    except (yaml.YAMLError, RecursionError, ValueError) as exc:
        return None, text[match.end() :], f"invalid YAML: {exc}"
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        return None, text[match.end() :], "frontmatter is not a mapping"
    return loaded, text[match.end() :], None


def parse_bundle_manifest(data: bytes | None) -> dict[str, Any]:
    if data is None:
        return {}
    manifest = json.loads(data.decode("utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("expected an object")
    return manifest


@dataclass(frozen=True, slots=True)
class BundleIndexCheck:
    issues: list[str]
    required_on_import: bool


def check_bundle_index(data: bytes | None, manifest_version: object = None) -> BundleIndexCheck:
    """Check root metadata and version agreement, including the legacy import exception."""
    front = None
    try:
        if data is not None:
            front, _, _ = parse_frontmatter(data.decode("utf-8"))
    except UnicodeDecodeError:
        pass
    raw_index = front.get("okf_version") if front is not None else None
    index_declaration = parse_okf_declaration(raw_index)
    manifest_declaration = parse_okf_declaration(manifest_version)
    manifest_v03 = declaration_is_v03(manifest_declaration)
    index_v03 = declaration_is_v03(index_declaration)
    mismatch = (
        index_declaration.kind != "absent"
        and manifest_declaration.kind != "absent"
        and not declarations_agree(index_declaration, manifest_declaration)
    )
    issues: list[str] = []
    if mismatch:
        issues.append("okf_version_mismatch")
    if data is None:
        issues.append("okf_missing_index")
    elif front is None:
        issues.append("okf_invalid_index")
    elif index_v03:
        fields = ["title", "description"]
        if "license" in front:
            fields.append("license")
        issues.extend(
            f"okf_index_field:{key}" for key in fields
            if not isinstance(front.get(key), str) or not front[key].strip()
        )
    elif not (
        index_declaration.kind == "text" and index_declaration.token == "0.2"
    ):
        issues.append("okf_index_field:okf_version")
    return BundleIndexCheck(issues, manifest_v03 or index_v03 or mismatch)


def normalize_tags_value(raw: Any) -> list[str]:
    """Normalize OKF ``tags`` (§2.1: list of strings or scalar as one-item list)."""
    if is_absent(raw):
        return []
    if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
        text = str(raw).strip()
        return [text] if text else []
    if isinstance(raw, list):
        items: list[str] = []
        for entry in raw:
            if isinstance(entry, (str, int, float)) and not isinstance(entry, bool):
                text = str(entry).strip()
                if text and text not in items:
                    items.append(text)
        return items
    return []


def _parse_offset_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is not None and value.utcoffset() is not None:
            return value.astimezone(UTC)
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _DATETIME_OFFSET_RE.match(text):
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def is_valid_date_or_offset_datetime(value: Any) -> bool:
    """Validate §2.2 date (``YYYY-MM-DD``) or date-time with timezone offset."""
    if isinstance(value, bool):
        return False
    if isinstance(value, datetime):
        return value.tzinfo is not None and value.utcoffset() is not None
    if isinstance(value, date):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if _DATE_ONLY_RE.match(text):
        try:
            date.fromisoformat(text)
            return True
        except ValueError:
            return False
    return _parse_offset_datetime(text) is not None


def canonical_compare_value(value: Any) -> tuple[str, Any]:
    """Type-tagged canonical value for conflict equality checks (§2.2).

    Distinguishes ``bool`` from ``int`` (so ``True != 1``) and compares valid
    offset datetimes by UTC instant (so ``...Z`` equals ``...+00:00``).
    """
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", value)
    dt_utc = _parse_offset_datetime(value)
    if dt_utc is not None:
        return ("datetime", dt_utc.isoformat())
    if isinstance(value, date) and not isinstance(value, datetime):
        return ("date", value.isoformat())
    if isinstance(value, str):
        text = value.strip()
        if _DATE_ONLY_RE.match(text):
            try:
                return ("date", date.fromisoformat(text).isoformat())
            except ValueError:
                pass
        return ("str", text)
    return (type(value).__name__, value)


def resolve_okf_path(containing_file: str, target_path: str) -> str | None:
    """Resolve ``target_path`` per OKF v0.3 §6 relative to ``containing_file``.

    - Paths with a leading ``/`` resolve from bundle root.
    - Paths without a leading ``/`` resolve strictly from ``containing_file``'s
      parent directory (never falling back to bundle root).
    - Rejects URI schemes (e.g. ``https:``), backslashes, NUL bytes, and
      traversal escaping above the bundle root.
    """
    raw = target_path.strip()
    if not raw or "\\" in raw or "\x00" in raw or _URI_SCHEME_RE.match(raw):
        return None
    if raw.startswith("/"):
        joined = raw.lstrip("/")
    else:
        parent = PurePosixPath(containing_file).parent.as_posix()
        joined = raw if parent in ("", ".") else f"{parent}/{raw}"
    norm = posixpath.normpath(joined)
    if norm in ("", ".") or norm == ".." or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def _read_fd_bounded(descriptor: int, cap: int) -> bytes:
    chunks: list[bytes] = []
    remaining = cap + 1
    while remaining > 0:
        chunk = os.read(descriptor, min(remaining, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > cap:
        raise ValueError(f"file exceeds {cap}-byte cap")
    return data


def read_regular_file_nofollow(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> bytes:
    """Read a regular file without following a symlink at the final component."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("refusing symlink input")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("input is not a regular file")
    descriptor = os.open(path, _FILE_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("input is not a regular file")
        return _read_fd_bounded(descriptor, max_bytes)
    finally:
        os.close(descriptor)


def read_relative_file_nofollow(
    root: Path, rel_posix: str, *, max_bytes: int = 2 * 1024 * 1024
) -> bytes:
    """Walk every component of ``rel_posix`` under ``root`` using ``dir_fd`` + ``O_NOFOLLOW``."""
    parts = PurePosixPath(rel_posix).parts
    if not parts or any(p in ("", ".", "..", "/") for p in parts):
        raise ValueError("invalid relative path")
    root_info = os.lstat(root)
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise ValueError("bundle root must be a non-symlink directory")
    cur_fd = os.open(root, _DIR_FLAGS)
    try:
        for dirname in parts[:-1]:
            info = os.stat(dirname, dir_fd=cur_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("symlink or non-directory component is not allowed")
            next_fd = os.open(dirname, _DIR_FLAGS, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        filename = parts[-1]
        info = os.stat(filename, dir_fd=cur_fd, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("symlink or non-regular file is not allowed")
        file_fd = os.open(filename, _FILE_FLAGS, dir_fd=cur_fd)
        try:
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise ValueError("not a regular file")
            return _read_fd_bounded(file_fd, max_bytes)
        finally:
            os.close(file_fd)
    finally:
        os.close(cur_fd)


def walk_bundle_nofollow(
    root: Path,
    *,
    max_entries: int = MAX_BUNDLE_ENTRIES,
    max_file_bytes: int = MAX_BUNDLE_FILE_BYTES,
) -> dict[str, bytes]:
    """Read every regular file under ``root`` using ``dir_fd`` + ``O_NOFOLLOW``.

    Refuses a symlinked ``root``, any symlink or non-regular file inside ``root``,
    or entry/size cap breaches. Dot-files and dot-directories are skipped (§1).
    """
    root_info = os.lstat(root)
    if stat.S_ISLNK(root_info.st_mode):
        raise ValueError("bundle root must not be a symlink")
    if not stat.S_ISDIR(root_info.st_mode):
        raise ValueError("bundle root is not a directory")
    files: dict[str, bytes] = {}
    count = [0]

    def _walk(dir_fd: int, prefix: str) -> None:
        for name in sorted(os.listdir(dir_fd)):
            if name.startswith("."):
                continue
            count[0] += 1
            if count[0] > max_entries:
                raise ValueError(f"bundle exceeds {max_entries} entries")
            rel = f"{prefix}{name}"
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"{rel}: symlink is not allowed in bundle")
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
                try:
                    _walk(child, f"{rel}/")
                finally:
                    os.close(child)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"{rel}: not a regular file")
            descriptor = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError(f"{rel}: not a regular file")
                files[rel] = _read_fd_bounded(descriptor, max_file_bytes)
            finally:
                os.close(descriptor)

    root_fd = os.open(root, _DIR_FLAGS)
    try:
        _walk(root_fd, "")
    finally:
        os.close(root_fd)
    return files


@dataclass(frozen=True, slots=True)
class WikilinkStats:
    resolved: int = 0
    unresolved: int = 0
    ambiguous: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "resolved": self.resolved,
            "unresolved": self.unresolved,
            "ambiguous": self.ambiguous,
        }


def _inline_code_segments(line: str) -> list[tuple[bool, str]]:
    """Split a paragraph into prose and exact-run backtick code spans."""
    segments: list[tuple[bool, str]] = []
    n = len(line)
    pos = 0
    plain_start = 0
    while pos < n:
        if line[pos] == "`":
            tick_end = pos
            while tick_end < n and line[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - pos
            if _is_escaped(line, pos):
                pos += 1
                continue
            # Search for matching exact-length closing backtick run.
            search = tick_end
            close_pos = -1
            while search < n:
                if line[search] == "`":
                    run_end = search
                    while run_end < n and line[run_end] == "`":
                        run_end += 1
                    if run_end - search == tick_len:
                        close_pos = run_end
                        break
                    search = run_end
                else:
                    search += 1
            if close_pos != -1:
                if pos > plain_start:
                    segments.append((False, line[plain_start:pos]))
                segments.append((True, line[pos:close_pos]))
                pos = close_pos
                plain_start = pos
            else:
                pos = tick_end
        else:
            pos += 1
    if plain_start < n:
        segments.append((False, line[plain_start:]))
    return segments


def _is_closing_fence(stripped_line: str, fence_char: str, fence_len: int) -> bool:
    s = stripped_line.lstrip(" \t")
    if not s or s[0] != fence_char:
        return False
    run = 0
    while run < len(s) and s[run] == fence_char:
        run += 1
    if run < fence_len:
        return False
    return s[run:].strip(" \t") == ""


def _markdown_segments(body: str) -> list[tuple[bool, str]]:
    """Split Markdown into code and prose, keeping source bytes in order."""
    segments: list[tuple[bool, str]] = []
    prose: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    def flush_prose() -> None:
        if prose:
            segments.extend(_inline_code_segments("".join(prose)))
            prose.clear()

    for line in body.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if fence_char is not None:
            if _is_closing_fence(stripped, fence_char, fence_len):
                fence_char = None
            segments.append((True, line))
            continue
        if not stripped.strip():
            flush_prose()
            segments.append((False, line))
            continue

        if not prose and (line.startswith("    ") or line.startswith("\t")):
            segments.append((True, line))
            continue
        match = _FENCE_OPEN_RE.match(stripped)
        if match:
            marker, info = match.groups()
            if marker[0] == "~" or "`" not in info:
                flush_prose()
                fence_char, fence_len = marker[0], len(marker)
                segments.append((True, line))
                continue
        prose.append(line)

    flush_prose()
    return segments


def _strip_code_spans(body: str) -> str:
    """Blank out code while preserving line breaks for prose checks."""
    return "".join(
        "".join(char for char in segment if char in "\r\n") if is_code else segment
        for is_code, segment in _markdown_segments(body)
    )


def _is_escaped(text: str, pos: int) -> bool:
    slashes = 0
    idx = pos - 1
    while idx >= 0 and text[idx] == "\\":
        slashes += 1
        idx -= 1
    return (slashes % 2) == 1


def has_wikilinks_only(body: str) -> bool:
    """Return True when non-code ``body`` uses unescaped ``[[wikilinks]]`` without MD links."""
    cleaned = _strip_code_spans(body)
    has_wiki = any(not _is_escaped(cleaned, m.start()) for m in _WIKILINK_RE.finditer(cleaned))
    return has_wiki and not bool(_MD_LINK_RE.search(cleaned))


def _match_wikilink_target(
    raw_target: str,
    current_rel: str,
    bundle_files: Sequence[str],
    title_to_files: Mapping[str, Sequence[str]],
) -> list[str]:
    """Find candidate bundle-relative ``.md`` paths matching a wikilink target."""
    target = raw_target.strip()
    if not target:
        return []

    # 1. Explicit relative path (./ or ../) resolved from containing file's directory (OKF v0.3 §6).
    if target.startswith(("./", "../")):
        with_md = target if target.endswith(".md") else f"{target}.md"
        resolved_exact = resolve_okf_path(current_rel, with_md)
        if resolved_exact is not None:
            exact = [p for p in bundle_files if p == resolved_exact]
            if exact:
                return exact
            ci = [p for p in bundle_files if p.lower() == resolved_exact.lower()]
            if ci:
                return sorted(set(ci))
        return []

    clean_target = target.lstrip("/")
    target_with_md = clean_target if clean_target.endswith(".md") else f"{clean_target}.md"
    target_lower = clean_target.lower()
    target_md_lower = target_with_md.lower()

    # 2. Exact relative path match (case-exact first, then case-insensitive).
    exact_matches = [p for p in bundle_files if p in (clean_target, target_with_md)]
    if exact_matches:
        return sorted(set(exact_matches))
    ci_path_matches = [p for p in bundle_files if p.lower() in (target_lower, target_md_lower)]
    if ci_path_matches:
        return sorted(set(ci_path_matches))

    # 3. Stem match (accepts both [[stem]] and [[stem.md]] for basename lookups).
    candidates_set: set[str] = set()
    if "/" not in clean_target:
        stem_query = clean_target[:-3] if clean_target.lower().endswith(".md") else clean_target
        stem_query_lower = stem_query.lower()
        stem_exact = [p for p in bundle_files if PurePosixPath(p).stem == stem_query]
        if stem_exact:
            candidates_set.update(stem_exact)
        else:
            stem_ci = [p for p in bundle_files if PurePosixPath(p).stem.lower() == stem_query_lower]
            candidates_set.update(stem_ci)

    # 4. Title match (for Obsidian title wikilinks like [[Alpha Target]]).
    if not candidates_set:
        if clean_target in title_to_files:
            candidates_set.update(title_to_files[clean_target])
        else:
            for title_key, paths in title_to_files.items():
                if title_key.lower() == target_lower:
                    candidates_set.update(paths)

    return sorted(candidates_set)


def _encode_link_dest(rel_path: str, anchor: str | None = None) -> str:
    encoded_path = quote(rel_path, safe="/._-~")
    if anchor:
        encoded_anchor = quote(anchor, safe="._-~")
        return f"{encoded_path}#{encoded_anchor}"
    return encoded_path


def convert_wikilinks(
    body: str,
    current_rel: str,
    bundle_files: Sequence[str],
    *,
    title_to_files: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, WikilinkStats]:
    """Convert uniquely resolvable ``[[wikilinks]]`` to relative Markdown links (§5).

    Skips fenced code blocks, inline code spans, and backslash-escaped wikilinks.
    Unresolved and ambiguous wikilinks remain verbatim plain text and are counted.
    """
    titles = title_to_files or {}
    current_dir = PurePosixPath(current_rel).parent.as_posix()
    resolved = 0
    unresolved = 0
    ambiguous = 0

    def _replace_plain_segment(segment: str) -> str:
        nonlocal resolved, unresolved, ambiguous

        def _sub(match: re.Match[str]) -> str:
            nonlocal resolved, unresolved, ambiguous
            if _is_escaped(segment, match.start()):
                return match.group(0)
            inner = match.group(1)
            target_part, sep, alias_part = inner.partition("|")
            target_file_part, hash_sep, anchor_part = target_part.partition("#")
            anchor = anchor_part.strip() if hash_sep and anchor_part.strip() else None

            # Same-file anchor self-link: [[#Heading]] or [[#Heading|Display]]
            if not target_file_part.strip() and anchor is not None:
                resolved += 1
                display = alias_part.strip() if sep and alias_part.strip() else f"#{anchor}"
                return f"[{display}](#{quote(anchor, safe='._-~')})"

            matches = _match_wikilink_target(target_file_part, current_rel, bundle_files, titles)
            if len(matches) == 1:
                resolved += 1
                dest = matches[0]
                rel_link = (
                    dest
                    if current_dir in ("", ".")
                    else posixpath.relpath(dest, start=current_dir)
                )
                link_dest = _encode_link_dest(rel_link, anchor)
                display = alias_part.strip() if sep and alias_part.strip() else target_part.strip()
                return f"[{display}]({link_dest})"
            if len(matches) > 1:
                ambiguous += 1
            else:
                unresolved += 1
            return match.group(0)

        return _WIKILINK_RE.sub(_sub, segment)

    converted = "".join(
        segment if is_code else _replace_plain_segment(segment)
        for is_code, segment in _markdown_segments(body)
    )
    return converted, WikilinkStats(
        resolved=resolved,
        unresolved=unresolved,
        ambiguous=ambiguous,
    )


__all__ = [
    "ANY_TYPES",
    "BUNDLE_METADATA_FILES",
    "CONFLICT_SUFFIX_ALIASES",
    "EXPERIENCE_TYPES",
    "FRONTMATTER_RE",
    "KNOWLEDGE_TYPES",
    "MEMFW_CONCEPT_EXTENSION_KEYS",
    "MEMFW_PREFIX",
    "MEMFW_ROOT_INDEX_EXTENSION_KEYS",
    "MEMORY_TYPES",
    "NoAliasLoader",
    "OKF_SPEC_COMMIT",
    "OKF_STANDARD_KEYS",
    "OKF_V03_VERSION",
    "RESERVED_FILES",
    "STATUS_NORMALIZATION_MAP",
    "SUPPORTED_OKF_VERSIONS",
    "TYPE_NORMALIZATION_MAP",
    "UNPREFIXED_TO_MEMFW",
    "VALID_STATUSES",
    "VALID_TYPES",
    "WikilinkStats",
    "canonical_compare_value",
    "convert_wikilinks",
    "OkfDeclaration",
    "declaration_is_v03",
    "declarations_agree",
    "declared_okf_version",
    "parse_okf_declaration",
    "has_wikilinks_only",
    "is_absent",
    "is_valid_date_or_offset_datetime",
    "normalize_tags_value",
    "parse_frontmatter",
    "read_regular_file_nofollow",
    "read_relative_file_nofollow",
    "resolve_okf_path",
    "walk_bundle_nofollow",
]
