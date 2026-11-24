"""Fleet-memory compatibility layer (``mcp-fleet-compat-v1``, S4).

Off by default. When activated (``explicit > MEMFW_MCP_FLEET_COMPAT > vault.yaml
mcp.fleet_compat > False``), exposes the 16 Fleet-compatible tools alongside the
existing ``memfw-mcp`` tools while enforcing tightened privacy clearance,
first-``initialize`` caller locking, ``operator`` rejection, path-traversal
and symlink guards, no-existence-oracle ``not found`` errors, ``retrieval_health``
reporting, and non-authoritative candidate staging.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from memfw.conversations.store import DATA_NOTICE, check_id, safe_text
from memfw.core.errors import IntegrityError, MemfwError
from memfw.core.models import MemoryDocument, fold_temporal_aliases
from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.mcp.base import GatewayBase
from memfw.mcp.protocol import _client_message, _flag
from memfw.notes.index import (
    HEADING_RE,
    WIKILINK_RE,
    NoteHit,
    NoteParseError,
    NotesIndex,
    note_file_inside_root,
    split_frontmatter,
)
from memfw.notes.mcp import NotesGateway
from memfw.notes.path_map import NotePathMap, clean_relative_note_path, exact_disk_file
from memfw.notes.retrieval import NotesRetriever, RetrievalConfig, query_coverage
from memfw.okf.export import validate_okf_bundle
from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    MALFORMED_CLEARANCE,
    PRIVACY_LEVELS,
    REMOTE_CLEARANCE,
    SENSITIVITY_KEY,
    admits,
    field_level,
    legacy_default,
    sensitivity_key_levels,
    strictest,
    tag_levels,
)
from memfw.projection import FLEET_PATH_PREFIX, Lifecycle, fleet_paths, join_meta, stable_id
from memfw.recall.boundary import RecallBoundary
from memfw.recall.kernel import SourceScope
from memfw.recall.policy import GRANTABLE_PRIVACY, FilterPolicy
from memfw.related import RelatedIndex
from memfw.retrieval import health
from memfw.runtime.memories import vault_status
from memfw.runtime.recall_adapters import RecallAdapterError
from memfw.runtime.usage import env_switch
from memfw.searchable import CHANGE_EVENT_KIND, PROGRESS_INTENT, is_change_event

FLEET_COMPAT_ENV = "MEMFW_MCP_FLEET_COMPAT"
SESSION_ID_ENV = "MEMFW_SESSION_ID"

_APP_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ABS_PATH_RE = re.compile(r"(?:^|[\s'\"(=:])(?:/|~/|[A-Za-z]:\\)[^\s'\"]+")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MAX_FM_LINES = 200
_MAX_MEMORY_FILE_BYTES = 2 * 1024 * 1024
_MAX_NOTE_EXPLORE_BYTES = 300 * 1024
_MAX_VAULT_YAML_BYTES = 1024 * 1024
_MAX_PROPOSAL_JSON_BYTES = 256 * 1024
_MAX_CONCEPT_BYTES = 256 * 1024

_VALID_COMPAT_CLEARANCE = frozenset({"public", "shared", "fleet", "local-private"})
_VALID_RECALL_INTENTS = frozenset({"fact", "decision", "progress", "knowledge", "any"})
_VALID_NOTES_SOURCES = frozenset({"auto", "qmd", "memfw", "local", "groove"})
_VALID_AUTO_SOURCES = frozenset({"memfw", "qmd", "local"})
_VALID_PROPOSE_LIFECYCLES = frozenset({"active", "superseded", "retired"})
_VALID_OKF_STATUSES = frozenset({"pending", "approved", "rejected", "deployed"})

_INTENT_WEIGHTS: dict[str, dict[str, float]] = {
    "any": {"memory": 1.0, "notes": 1.0, "conversations": 1.0},
    "fact": {"memory": 1.2, "notes": 1.1, "conversations": 0.7},
    "decision": {"memory": 1.2, "notes": 0.8, "conversations": 1.1},
    "progress": {"memory": 0.9, "notes": 0.7, "conversations": 1.3},
    "knowledge": {"memory": 1.0, "notes": 1.3, "conversations": 0.6},
}

_FILE_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_DIR_OPEN_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)


class _DuplicateYamlKeyError(ValueError):
    pass


class _UniqueSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader rejecting duplicate mapping keys at any nesting depth."""


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise _DuplicateYamlKeyError(f"duplicate frontmatter key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
)


# ---------------------------------------------------------------------------
# Required configuration & clearance helpers
# ---------------------------------------------------------------------------


def _map_clearance_token(token: str) -> str:
    cleaned = token.strip().lower()
    return "shared" if cleaned == "fleet" else cleaned


def parse_compat_clearance(raw: str | frozenset[str] | None) -> frozenset[str] | None:
    """Parse compat clearance, mapping ``fleet`` -> ``shared`` and failing closed."""

    if raw is None:
        return None
    if isinstance(raw, frozenset):
        mapped = {_map_clearance_token(str(tok)) for tok in raw if str(tok).strip()}
        if not mapped or not mapped <= set(PRIVACY_LEVELS):
            return MALFORMED_CLEARANCE
        return frozenset(mapped)
    if isinstance(raw, str):
        if not raw.strip():
            return None
        parts = [_map_clearance_token(part) for part in raw.split(",") if part.strip()]
        cleaned = frozenset(parts)
        if not cleaned or not cleaned <= set(PRIVACY_LEVELS):
            return MALFORMED_CLEARANCE
        return cleaned
    return MALFORMED_CLEARANCE


def compat_clearance_is_valid(raw: str | None) -> bool:
    """True when ``raw`` is unset/blank or lists only valid compat clearance levels."""

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return True
    if not isinstance(raw, str):
        return False
    tokens = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return bool(tokens) and tokens <= _VALID_COMPAT_CLEARANCE


def _read_regular_file_nofollow(path: Path, *, max_bytes: int) -> bytes:
    """Open and read a regular file without following symlinks on the leaf."""

    fd = os.open(path, _FILE_OPEN_FLAGS)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        if info.st_size > max_bytes:
            raise ValueError("file exceeds maximum size")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise ValueError("file exceeds maximum size")
    return data


def _read_vault_yaml_safe(root: Path) -> dict[str, Any] | None:
    """Read ``<root>/vault.yaml`` safely; return ``None`` if missing/unreadable/invalid."""

    vault_yaml = Path(root).expanduser() / "vault.yaml"
    try:
        raw = _read_regular_file_nofollow(vault_yaml, max_bytes=_MAX_VAULT_YAML_BYTES)
        parsed = yaml.safe_load(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def resolve_fleet_compat(
    explicit: bool | None,
    root: Path,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Resolve ``fleet_compat`` using ``explicit > MEMFW_MCP_FLEET_COMPAT > vault.yaml > False``."""

    if explicit is not None:
        return bool(explicit)
    env = os.environ if environ is None else environ
    env_val = env_switch(env, FLEET_COMPAT_ENV)
    if env_val is not None:
        return env_val
    cfg = _read_vault_yaml_safe(root)
    if cfg is None:
        return False
    mcp = cfg.get("mcp")
    if not isinstance(mcp, Mapping):
        return False
    return mcp.get("fleet_compat") is True


# ---------------------------------------------------------------------------
# Input validation & path/error sanitization helpers
# ---------------------------------------------------------------------------


def _check_no_dash_or_ctrl(
    val: Any,
    field: str,
    *,
    allow_empty: bool = False,
    reject_newlines: bool = True,
) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{field} must be a string")
    if "\x00" in val:
        raise ValueError(f"invalid {field}")
    pattern = _CTRL_CHARS_RE if reject_newlines else _CTRL_KEEP_NEWLINE_RE
    if pattern.search(val):
        raise ValueError(f"invalid {field}")
    stripped = val.strip()
    if not allow_empty and not stripped:
        raise ValueError(f"{field} is required")
    if stripped.startswith("-"):
        raise ValueError(f"invalid {field}")
    return stripped


def _check_app_name(val: Any, field: str, *, required: bool = False) -> str | None:
    if val is None:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(val, str):
        raise ValueError(f"{field} must be a string")
    if "\x00" in val or _CTRL_CHARS_RE.search(val) or ".." in val or "/" in val or "\\" in val:
        raise ValueError(f"invalid {field}")
    norm = val.strip().lower()
    if not norm:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if norm.startswith("-") or norm == "operator" or not _APP_RE.fullmatch(norm):
        raise ValueError(f"invalid {field}")
    return norm


def _check_session_id(val: Any, field: str = "session_id") -> str:
    cleaned = _check_no_dash_or_ctrl(val, field)
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError(f"invalid {field}")
    return str(check_id(cleaned, field))


def _check_int(
    val: Any,
    field: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if val is None:
        if default is not None:
            return default
        raise ValueError(f"{field} is required")
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and val < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and val > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return val


def _parse_iso_dt(val: Any, field: str) -> datetime | None:
    if val is None:
        return None
    cleaned = _check_no_dash_or_ctrl(val, field)
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"invalid {field}")
    text = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
            parsed_date = date.fromisoformat(cleaned)
            return datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 date or timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _optional_iso_dt(val: Any) -> datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        parsed = val
    elif isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=UTC)
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _sanitize_err(msg: str, *roots: Path) -> str:
    """Strip root paths, tracebacks, and internal filesystem paths from an error."""

    text = str(msg or "").strip()
    if not text:
        return "internal error"
    if "Traceback (most recent call last)" in text:
        sys.stderr.write(f"memfw compat MCP error: {text}\n")
        sys.stderr.flush()
        return "internal error"
    first_line = text.splitlines()[0].strip()
    if len(first_line) > 300:
        first_line = first_line[:297] + "..."
    bases: set[str] = set()
    for root in roots:
        for cand in (root, root.expanduser()):
            bases.add(str(cand))
            try:
                bases.add(str(cand.resolve()))
            except OSError:
                pass
    sanitized = first_line
    for base in sorted(bases, key=len, reverse=True):
        if base and base != "/":
            sanitized = sanitized.replace(base.rstrip("/") + "/", "").replace(base, ".")
    if sanitized != first_line or _ABS_PATH_RE.search(sanitized):
        sys.stderr.write(f"memfw compat MCP sanitized: {first_line}\n")
        sys.stderr.flush()
    if _ABS_PATH_RE.search(sanitized):
        return "internal error"
    lowered = sanitized.lower()
    if "sqlite" in lowered or "like or glob" in lowered or "pattern too complex" in lowered:
        return "internal error"
    return sanitized or "internal error"


def _check_safe_rel_path(raw: Any, *, allow_fleet_prefix: bool = False) -> tuple[str, bool]:
    """Validate relative path (no leading ``-``, ``/``, ``\\``, ``..``, ``~``, drive, ctrl).

    Returns ``(normalized_rel, had_fleet_prefix)``.
    """

    if not isinstance(raw, str):
        raise ValueError("invalid path")
    if "\x00" in raw or _CTRL_CHARS_RE.search(raw):
        raise ValueError("invalid path")
    trimmed = raw.strip()
    if not trimmed or trimmed.startswith("-"):
        raise ValueError("invalid path")
    had_fleet = False
    if allow_fleet_prefix and trimmed.startswith(FLEET_PATH_PREFIX):
        had_fleet = True
        trimmed = trimmed[len(FLEET_PATH_PREFIX) :]
    if (
        not trimmed
        or trimmed.startswith(("-", "/", "~"))
        or "\\" in trimmed
        or _DRIVE_RE.match(trimmed)
    ):
        raise ValueError("invalid path")
    parts = trimmed.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid path")
    return "/".join(parts), had_fleet


def _no_symlink_under_root(path: Path, resolved_root: Path) -> bool:
    """True when ``path`` sits strictly inside ``resolved_root`` with no symlinked components."""

    try:
        rel = path.relative_to(resolved_root)
    except ValueError:
        return False
    if not rel.parts:
        return False
    cursor = resolved_root
    for part in rel.parts:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
    return True


def _open_regular_under_root(path: Path, resolved_root: Path, *, max_bytes: int) -> bytes:
    """Safely read ``path`` under ``resolved_root`` without following symlinks."""

    if not _no_symlink_under_root(path, resolved_root):
        raise FileNotFoundError("not found")
    data = _read_regular_file_nofollow(path, max_bytes=max_bytes)
    try:
        if path.resolve().parent != resolved_root and resolved_root not in path.resolve().parents:
            raise FileNotFoundError("not found")
    except OSError as exc:
        raise FileNotFoundError("not found") from exc
    return data


# ---------------------------------------------------------------------------
# Live frontmatter, compat privacy (``fleet`` == ``shared``) & memory helpers
# ---------------------------------------------------------------------------


def _compat_privacy_level(metadata: Mapping[str, Any], legacy_privacy: str) -> str:
    """Compat privacy level: ``fleet`` maps to ``shared``; unrecognised stays ``unknown``."""

    if "privacy" in metadata:
        raw_p = metadata.get("privacy")
        if raw_p is None:
            base = legacy_default(legacy_privacy)
        elif isinstance(raw_p, str):
            norm = raw_p.strip().lower()
            base = "shared" if norm == "fleet" else field_level(norm)
        else:
            base = "unknown"
    else:
        base = legacy_default(legacy_privacy)

    raw_tags = metadata.get("tags")
    if isinstance(raw_tags, list):
        tags_arg: Iterable[Any] = raw_tags
    elif isinstance(raw_tags, str):
        tags_arg = [item.strip() for item in raw_tags.split(",") if item.strip()]
    else:
        tags_arg = ()
    t_levels = tag_levels(tags_arg)
    s_levels = sensitivity_key_levels(metadata.get(SENSITIVITY_KEY))
    return str(strictest([base, *t_levels, *s_levels]))


def _parse_live_memory_markdown(
    text: str, *, max_fm_lines: int = _MAX_FM_LINES
) -> tuple[dict[str, Any], str]:
    """Parse live memory Markdown with strict frontmatter rules.

    Rejects missing opening/closing ``---``, frontmatter > ``max_fm_lines``,
    top-level YAML flow mappings ``{ ... }``, YAML aliases/anchors, and duplicate keys.
    """

    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0] != "---":
        raise ValueError("missing opening frontmatter")
    closing_idx: int | None = None
    scan_limit = min(len(lines), max_fm_lines + 2)
    for idx in range(1, scan_limit):
        if lines[idx] == "---":
            closing_idx = idx
            break
    if closing_idx is None or (closing_idx - 1) > max_fm_lines:
        raise ValueError("unclosed or oversized frontmatter")
    fm_text = "\n".join(lines[1:closing_idx])
    if fm_text.lstrip().startswith("{"):
        raise ValueError("flow-map frontmatter is rejected")
    if fm_text.strip():
        for token in yaml.scan(fm_text, Loader=yaml.SafeLoader):
            if isinstance(token, (yaml.AliasToken, yaml.AnchorToken)):
                raise ValueError("YAML aliases/anchors are not allowed")
        node = yaml.compose(fm_text, Loader=yaml.SafeLoader)
        if node is None:
            parsed: Any = {}
        else:
            if not isinstance(node, yaml.MappingNode) or node.flow_style:
                raise ValueError("frontmatter must be a block YAML mapping")
            parsed = yaml.load(fm_text, Loader=_UniqueSafeLoader)
    else:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ValueError("frontmatter must be a mapping")
    body = "\n".join(lines[closing_idx + 1 :]).lstrip("\n")
    if body.endswith("\n"):
        body = body[:-1]
    return dict(parsed), body


@dataclass(frozen=True, slots=True)
class _LiveMemory:
    memory_id: str
    rel_path: str
    raw_text: str
    frontmatter: dict[str, Any]
    body: str
    privacy_level: str


def _inspect_live_memory_file(
    path: Path,
    resolved_root: Path,
    *,
    legacy_privacy: str,
    expected_id: str | None = None,
) -> _LiveMemory:
    """Strictly read and validate one memory file under ``resolved_root/memories``."""

    raw_bytes = _open_regular_under_root(path, resolved_root, max_bytes=_MAX_MEMORY_FILE_BYTES)
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FileNotFoundError("not found") from exc
    try:
        fm, body = _parse_live_memory_markdown(raw_text)
    except (ValueError, yaml.YAMLError, _DuplicateYamlKeyError) as exc:
        raise FileNotFoundError("not found") from exc
    fm = fold_temporal_aliases(fm, strict=False)
    mem_id = str(fm.get("id") or path.stem)
    if expected_id is not None and mem_id != expected_id:
        raise FileNotFoundError("not found")
    if not _MEM_ID_RE.fullmatch(mem_id):
        raise FileNotFoundError("not found")
    level = _compat_privacy_level(fm, legacy_privacy)
    rel_path = path.relative_to(resolved_root).as_posix()
    return _LiveMemory(
        memory_id=mem_id,
        rel_path=rel_path,
        raw_text=raw_text,
        frontmatter=fm,
        body=body,
        privacy_level=level,
    )


def _find_memory_by_fleet_path(
    resolved_root: Path, fleet_rel: str, legacy_privacy: str
) -> _LiveMemory | None:
    """Resolve ``fleet_path:<rel>`` via ``stable_id`` first, else safe scan."""

    memories_dir = resolved_root / "memories"
    if not _no_symlink_under_root(memories_dir, resolved_root):
        return None
    candidate_id = stable_id(fleet_rel)
    candidate_path = memories_dir / f"{candidate_id}.md"
    target_tag = f"{FLEET_PATH_PREFIX}{fleet_rel}"
    if candidate_path.exists():
        try:
            loaded = _inspect_live_memory_file(
                candidate_path,
                resolved_root,
                legacy_privacy=legacy_privacy,
                expected_id=candidate_id,
            )
            tags = loaded.frontmatter.get("tags") or []
            if isinstance(tags, list) and target_tag in [str(t) for t in tags]:
                return loaded
        except (FileNotFoundError, OSError):
            pass
    try:
        entries = sorted(os.scandir(memories_dir), key=lambda e: e.name)
    except OSError:
        return None
    for entry in entries:
        if not entry.name.endswith(".md") or entry.is_symlink():
            continue
        try:
            loaded = _inspect_live_memory_file(
                memories_dir / entry.name,
                resolved_root,
                legacy_privacy=legacy_privacy,
                expected_id=entry.name[:-3],
            )
        except (FileNotFoundError, OSError):
            continue
        tags = loaded.frontmatter.get("tags") or []
        if isinstance(tags, list) and target_tag in [str(t) for t in tags]:
            return loaded
    return None


def _resolve_memory_by_path(
    raw_path: Any, resolved_root: Path, *, legacy_privacy: str
) -> _LiveMemory:
    """Resolve ``memories/<id>.md``, ``<id>.md``, ``fleet_path:<rel>``, or ``<rel>``."""

    try:
        cleaned, had_fleet = _check_safe_rel_path(raw_path, allow_fleet_prefix=True)
    except ValueError as exc:
        raise FileNotFoundError("not found") from exc
    if had_fleet:
        found = _find_memory_by_fleet_path(resolved_root, cleaned, legacy_privacy)
        if found is None:
            raise FileNotFoundError("not found")
        return found
    memories_dir = resolved_root / "memories"
    mem_id: str | None = None
    if cleaned.startswith("memories/") and cleaned.endswith(".md"):
        stem = cleaned[len("memories/") : -3]
        if "/" not in stem and _MEM_ID_RE.fullmatch(stem):
            mem_id = stem
    elif "/" not in cleaned and cleaned.endswith(".md"):
        stem = cleaned[:-3]
        if _MEM_ID_RE.fullmatch(stem):
            mem_id = stem
    if mem_id is not None:
        return _inspect_live_memory_file(
            memories_dir / f"{mem_id}.md",
            resolved_root,
            legacy_privacy=legacy_privacy,
            expected_id=mem_id,
        )
    found = _find_memory_by_fleet_path(resolved_root, cleaned, legacy_privacy)
    if found is None:
        raise FileNotFoundError("not found")
    return found


def _meta_item_for(
    memory_id: str,
    tags: Sequence[str],
    lifecycle: Lifecycle | None,
) -> tuple[Mapping[str, Any] | None, bool]:
    """Return ``(meta_item, join_failed)`` when ``tags`` carry ``fleet_path:``."""

    if lifecycle is None or not fleet_paths(tags):
        return None, False
    if lifecycle.unreadable or lifecycle.meta is None:
        return None, True
    joined = join_meta(memory_id, list(tags), lifecycle.meta)
    if joined.status != "ok" or joined.item is None:
        return None, True
    return joined.item, False


def _evaluate_doc_lifecycle(
    fm: Mapping[str, Any],
    meta_item: Mapping[str, Any] | None,
    *,
    now: datetime,
    as_of: datetime | None,
    include_history: bool,
) -> tuple[str, str | None, bool]:
    """Compute ``(effective_lifecycle, superseded_by, is_retired_or_inactive)``."""

    raw_tags = fm.get("tags") or []
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    lifecycles: list[str] = []
    for tag in tags:
        if tag.lower().startswith("lifecycle:"):
            val = tag.split(":", 1)[1].strip().lower()
            if val:
                lifecycles.append(val)
    if isinstance(fm.get("lifecycle"), str) and fm["lifecycle"].strip():
        lifecycles.append(fm["lifecycle"].strip().lower())
    if meta_item is not None:
        meta_lc = meta_item.get("lifecycle")
        if isinstance(meta_lc, str) and meta_lc.strip():
            lifecycles.append(meta_lc.strip().lower())
        meta_ov = meta_item.get("lifecycle_override")
        if isinstance(meta_ov, str) and meta_ov.strip():
            lifecycles.append(meta_ov.strip().lower())

    sup_by = str(fm.get("superseded_by") or "").strip() or None
    if meta_item is not None and not sup_by:
        meta_sup = str(meta_item.get("superseded_by") or "").strip()
        if meta_sup:
            sup_by = meta_sup
    if sup_by:
        lifecycles.append("superseded")

    if "retired" in lifecycles:
        eff_lc = "retired"
    elif "superseded" in lifecycles:
        eff_lc = "superseded"
    elif lifecycles:
        non_active = [lc for lc in lifecycles if lc not in ("", "active")]
        eff_lc = non_active[0] if non_active else "active"
    else:
        eff_lc = "active"

    if include_history:
        return eff_lc, sup_by, False
    if eff_lc != "active" or sup_by is not None:
        if as_of is not None and eff_lc == "superseded":
            pass
        else:
            return eff_lc, sup_by, True

    check_at = as_of if as_of is not None else now
    for key in ("valid_to", "valid_until"):
        dt = _optional_iso_dt(fm.get(key))
        if dt is not None and dt <= check_at:
            return eff_lc, sup_by, True
        if meta_item is not None:
            mdt = _optional_iso_dt(meta_item.get(key))
            if mdt is not None and mdt <= check_at:
                return eff_lc, sup_by, True
    return eff_lc, sup_by, False


def _okf_block(
    fm: Mapping[str, Any],
    meta_item: Mapping[str, Any] | None,
    *,
    effective_lifecycle: str,
    privacy_level: str,
) -> dict[str, Any]:
    raw_okf_status = fm.get("okf_status")
    if raw_okf_status is None and meta_item is not None:
        raw_okf_status = meta_item.get("okf_status")
    okf_status = str(raw_okf_status).strip() if raw_okf_status else None

    raw_stale = fm.get("stale_after")
    if raw_stale is None and meta_item is not None:
        raw_stale = meta_item.get("stale_after")
    stale_after = (
        raw_stale.isoformat()
        if isinstance(raw_stale, (datetime, date))
        else (str(raw_stale).strip() if raw_stale else None)
    )

    about = fm.get("about")
    concept_id = fm.get("concept_id")
    if concept_id is None and isinstance(about, list) and about:
        concept_id = str(about[0])
    elif concept_id is None and isinstance(about, str) and about.strip():
        concept_id = about.strip()

    sources = fm.get("sources")
    if isinstance(sources, list):
        sources_count = len(sources)
    elif isinstance(fm.get("sources_count"), int) and not isinstance(fm.get("sources_count"), bool):
        sources_count = int(fm["sources_count"])
    else:
        sources_count = 0

    trust = fm.get("trust")
    if trust is None and meta_item is not None:
        trust = meta_item.get("trust")
    if trust is None:
        trust = fm.get("epistemic")

    return {
        "type": fm.get("okf_type") or fm.get("type"),
        "status": okf_status,
        "trust": trust,
        "lifecycle": effective_lifecycle,
        "privacy": privacy_level,
        "stale_after": stale_after,
        "sources_count": sources_count,
        "concept_id": str(concept_id) if concept_id is not None else None,
    }


def _is_stale_for_fresh_only(
    fm: Mapping[str, Any],
    meta_item: Mapping[str, Any] | None,
    okf_block: Mapping[str, Any],
    *,
    now: datetime,
) -> bool:
    if str(okf_block.get("status") or "").lower() == "deprecated":
        return True
    stale_dt = _optional_iso_dt(okf_block.get("stale_after"))
    if stale_dt is not None and stale_dt <= now:
        return True
    for key in ("valid_to", "valid_until"):
        vdt = _optional_iso_dt(fm.get(key))
        if vdt is not None and vdt <= now:
            return True
        if meta_item is not None:
            mdt = _optional_iso_dt(meta_item.get(key))
            if mdt is not None and mdt <= now:
                return True
    return False


def _probe_row_to_search_row(
    live: _LiveMemory,
    probe_item: Mapping[str, Any],
    *,
    why: str = "lexical",
) -> dict[str, Any]:
    fm = live.frontmatter
    recorded_at = (
        readonly.recorded_at_text(fm)
        or probe_item.get("recorded_at")
        or readonly.iso_string(fm.get("created_at"))
        or None
    )
    row: dict[str, Any] = {
        "id": live.memory_id,
        "title": str(fm.get("title") or probe_item.get("title") or ""),
        "summary": str(
            probe_item.get("summary")
            or fm.get("summary")
            or " ".join(live.body.split())[:500]
        ),
        "layer": str(fm.get("layer") or probe_item.get("layer") or "current"),
        "tier": str(fm.get("tier") or probe_item.get("tier") or "hot"),
        "updated_at": readonly.iso_string(fm.get("updated_at")),
        "valid_from": readonly.optional_text(fm.get("valid_from")),
        "valid_to": readonly.optional_text(fm.get("valid_to")),
        "superseded_by": readonly.optional_text(fm.get("superseded_by")),
        "recorded_at": recorded_at,
        "type": fm.get("type"),
        "score": float(probe_item.get("score") or 0.0),
        "source": str(fm.get("source") or probe_item.get("source") or "manual"),
        "content_hash": "sha256:" + hashlib.sha256(live.raw_text.encode("utf-8")).hexdigest(),
        "epistemic": fm.get("epistemic"),
        "causal": fm.get("causal") or "none",
    }
    readonly.read_path.annotate(
        row,
        provenance=str(fm.get("provenance") or ""),
        source=row["source"],
        index_version=fm.get("version") or "",
        sot_version=fm.get("version") or "",
        why=str(probe_item.get("why") or why),
    )
    if is_change_event({"tags": fm.get("tags") or []}):
        row["kind"] = CHANGE_EVENT_KIND
    return row


def _estimate_hit_tokens(row: Mapping[str, Any]) -> int:
    title = str(row.get("title") or "")
    summary = str(row.get("summary") or "")
    return max(1, (len(title) + len(summary)) // 4 + 16)


# ---------------------------------------------------------------------------
# Notes compat helpers (``fleet`` privacy, safe explore, routing)
# ---------------------------------------------------------------------------


def _compat_note_admitted(
    notes_root: Path,
    rel: str,
    clearance: frozenset[str],
    legacy_privacy: str,
) -> bool:
    """Check note visibility from live Markdown without following symlinks."""

    cleaned = clean_relative_note_path(rel)
    if cleaned is None:
        return False
    resolved_root = notes_root.expanduser().resolve()
    disk = exact_disk_file(resolved_root, cleaned)
    resolved_rel = cleaned
    if disk is None:
        resolution = NotePathMap.from_root(resolved_root).resolve(cleaned)
        if resolution.status not in {"exact", "handelized"} or resolution.resolved is None:
            return False
        resolved_rel = resolution.resolved
        disk = exact_disk_file(resolved_root, resolved_rel)
    if disk is None or not note_file_inside_root(disk, resolved_root):
        return False
    try:
        raw = _read_regular_file_nofollow(disk, max_bytes=_MAX_MEMORY_FILE_BYTES)
        text = raw.decode("utf-8", errors="replace")
        fm, _body, _offset = split_frontmatter(text)
    except (OSError, ValueError, NoteParseError):
        return False
    level = _compat_privacy_level(fm, legacy_privacy)
    return admits(clearance, level)


def _parse_markdown_explore(body: str) -> dict[str, Any]:
    """Extract headings, sections, links, and content_chars from Markdown body."""

    headings: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []
    current_heading = ""
    current_level = 0
    buf: list[str] = []

    def flush() -> None:
        text = "\n".join(buf).strip()
        if current_heading or text:
            sections.append(
                {
                    "heading": current_heading,
                    "level": current_level,
                    "content": text,
                    "chars": len(text),
                }
            )

    for lineno, line in enumerate(body.splitlines(), start=1):
        match = HEADING_RE.match(line)
        if match:
            flush()
            buf = []
            current_level = len(match.group(1))
            current_heading = match.group(2).strip()
            headings.append({"level": current_level, "text": current_heading, "line": lineno})
        else:
            buf.append(line)
    flush()

    links: list[str] = []
    seen: set[str] = set()
    for target in WIKILINK_RE.findall(body):
        cleaned = target.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            links.append(cleaned)
    for target in _MD_LINK_RE.findall(body):
        cleaned = target.strip()
        if not cleaned or cleaned.startswith(("http://", "https://", "mailto:", "#")):
            continue
        cleaned = cleaned.split("#", 1)[0].strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            links.append(cleaned)

    return {
        "headings": headings,
        "sections": sections,
        "links": links,
        "content_chars": len(body),
    }


# ---------------------------------------------------------------------------
# Ontology & stale-concept helpers for ``recall``
# ---------------------------------------------------------------------------


def _scan_concepts_safe(resolved_root: Path) -> list[dict[str, Any]]:
    """Read concept frontmatter under ``concepts/*.md`` and ``concepts/*/*.md`` safely."""

    concepts_dir = resolved_root / "concepts"
    if not _no_symlink_under_root(concepts_dir, resolved_root):
        return []
    candidates: list[Path] = []
    try:
        for entry in sorted(os.scandir(concepts_dir), key=lambda e: e.name):
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            full = concepts_dir / entry.name
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".md"):
                candidates.append(full)
            elif entry.is_dir(follow_symlinks=False):
                for sub in sorted(os.scandir(full), key=lambda e: e.name):
                    if (
                        not sub.name.startswith(".")
                        and not sub.is_symlink()
                        and sub.is_file(follow_symlinks=False)
                        and sub.name.endswith(".md")
                    ):
                        candidates.append(full / sub.name)
    except OSError:
        return []

    records: list[dict[str, Any]] = []
    for path in candidates:
        try:
            raw = _open_regular_under_root(path, resolved_root, max_bytes=_MAX_CONCEPT_BYTES)
            fm, _ = _parse_live_memory_markdown(raw.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError, yaml.YAMLError, _DuplicateYamlKeyError):
            continue
        oid = str(fm.get("oid") or path.stem).strip()
        if not oid:
            continue
        labels: list[str] = [oid]
        pref = fm.get("pref_label")
        if isinstance(pref, str) and pref.strip():
            labels.append(pref.strip())
        for key in ("alt_labels", "same_as"):
            raw_list = fm.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, str) and item.strip():
                        labels.append(item.strip())
                    elif isinstance(item, Mapping) and isinstance(item.get("label"), str):
                        lbl = item["label"].strip()
                        if lbl:
                            labels.append(lbl)
        records.append({"oid": oid, "labels": list(dict.fromkeys(labels))})
    return records


def _expand_ontology_terms(resolved_root: Path, query: str) -> dict[str, Any]:
    records = _scan_concepts_safe(resolved_root)
    if not records:
        return {"expanded": [], "matched_oids": []}
    q_lower = query.strip().lower()
    q_tokens = set(re.findall(r"[a-z0-9_-]+|[\u4e00-\u9fff]+", q_lower))
    expanded: list[str] = []
    matched_oids: list[str] = []
    for rec in records:
        labels_lower = [lbl.lower() for lbl in rec["labels"]]
        hit = any(lbl == q_lower or lbl in q_tokens or lbl in q_lower for lbl in labels_lower)
        if hit:
            matched_oids.append(rec["oid"])
            for lbl in rec["labels"]:
                if lbl.lower() not in q_lower and lbl not in expanded:
                    expanded.append(lbl)
    return {"expanded": expanded[:20], "matched_oids": matched_oids}


def _collect_visible_concept_latest(
    resolved_root: Path,
    *,
    tenant: str,
    allowed_sources: tuple[str, ...],
    clearance: frozenset[str],
    legacy_privacy: str,
    lifecycle: Lifecycle | None,
    now: datetime,
) -> tuple[dict[str, tuple[datetime, str]], dict[str, _LiveMemory]]:
    """Map ``concept -> (newest_ts, newest_memory_id)`` over visible, active memories."""

    memories_dir = resolved_root / "memories"
    if not _no_symlink_under_root(memories_dir, resolved_root):
        return {}, {}
    latest_by_concept: dict[str, tuple[datetime, str]] = {}
    docs_by_id: dict[str, _LiveMemory] = {}
    try:
        entries = sorted(os.scandir(memories_dir), key=lambda e: e.name)
    except OSError:
        return {}, {}
    for entry in entries:
        if not entry.name.endswith(".md") or entry.is_symlink():
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        try:
            live = _inspect_live_memory_file(
                memories_dir / entry.name,
                resolved_root,
                legacy_privacy=legacy_privacy,
                expected_id=entry.name[:-3],
            )
        except (FileNotFoundError, OSError):
            continue
        fm = live.frontmatter
        if str(fm.get("tenant") or "") != tenant:
            continue
        src = str(fm.get("source") or "")
        if allowed_sources and src not in allowed_sources:
            continue
        if not admits(clearance, live.privacy_level):
            continue
        tags = fm.get("tags") or []
        tags_list = [str(t) for t in tags] if isinstance(tags, list) else []
        meta_item, join_failed = _meta_item_for(live.memory_id, tags_list, lifecycle)
        if join_failed:
            continue
        _lc, _sup, retired = _evaluate_doc_lifecycle(
            fm, meta_item, now=now, as_of=None, include_history=False
        )
        if retired:
            continue
        docs_by_id[live.memory_id] = live
        ts = (
            _optional_iso_dt(fm.get("recorded_at"))
            or _optional_iso_dt(fm.get("updated_at"))
            or _optional_iso_dt(fm.get("created_at"))
            or datetime.min.replace(tzinfo=UTC)
        )
        raw_about = fm.get("about")
        concepts: list[str] = []
        if isinstance(raw_about, str) and raw_about.strip():
            concepts.append(raw_about.strip())
        elif isinstance(raw_about, list):
            concepts.extend(str(item).strip() for item in raw_about if str(item).strip())
        cid = fm.get("concept_id")
        if isinstance(cid, str) and cid.strip() and cid.strip() not in concepts:
            concepts.append(cid.strip())
        for concept in concepts:
            cur = latest_by_concept.get(concept)
            if cur is None or (ts, live.memory_id) > cur:
                latest_by_concept[concept] = (ts, live.memory_id)
    return latest_by_concept, docs_by_id


# ---------------------------------------------------------------------------
# Tool schemas (for optional Wave 2b schema wiring)
# ---------------------------------------------------------------------------


COMPAT_ONLY_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "memory_explore",
        "description": "Search memories and read bounded bodies of the top hits in one step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_tokens": {"type": "integer", "default": 2000},
                "top": {"type": "integer", "default": 2, "minimum": 1, "maximum": 10},
                "max_lines": {"type": "integer", "default": 120},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_propose",
        "description": "Stage a human-reviewed lifecycle proposal for a visible memory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "lifecycle": {"type": "string", "enum": ["active", "superseded", "retired"]},
                "reason": {"type": "string"},
                "superseded_by": {"type": "string"},
            },
            "required": ["path", "lifecycle"],
        },
    },
    {
        "name": "notes_search",
        "description": "Search configured local or QMD notes without silent source fan-out.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                "source": {
                    "type": "string",
                    "enum": ["auto", "qmd", "memfw", "local", "groove"],
                    "default": "auto",
                },
                "min_query_coverage": {"type": "number"},
                "mode": {"type": "string", "enum": ["fts", "vector", "hybrid"]},
                "path_prefix": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "course": {"type": "string"},
                "tenant": {"type": "string"},
                "candidates": {"type": "integer"},
                "rrf_k": {"type": "integer"},
                "task_id": {"type": "string"},
                "rerank_candidates": {"type": "integer"},
                "rerank_model": {"type": "string"},
                "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
                "since": {"type": "number"},
                "until": {"type": "number"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "notes_explore",
        "description": "Search notes and parse headings, sections, and links from top matches.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 3, "minimum": 1, "maximum": 20},
                "source": {
                    "type": "string",
                    "enum": ["auto", "qmd", "memfw", "local", "groove"],
                    "default": "auto",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "recall",
        "description": (
            "Intent-weighted multi-source recall across memories, notes, and conversations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "intent": {
                    "type": "string",
                    "enum": ["fact", "decision", "progress", "knowledge", "any"],
                    "default": "any",
                },
                "since": {"type": "string"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "conversation_list",
        "description": "List shared sessions newest first (singular alias of conversations_list).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string"},
                "agent": {"type": "string"},
                "since": {"type": "string"},
                "limit": {"type": "integer", "default": 20, "maximum": 50},
                "offset": {"type": "integer", "default": 0},
            },
        },
    },
    {
        "name": "conversation_search",
        "description": "Search shared conversations (singular alias of conversations_search).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "app": {"type": "string"},
                "agent": {"type": "string"},
                "since": {"type": "string"},
                "limit": {"type": "integer", "default": 10, "maximum": 50},
                "offset": {"type": "integer", "default": 0},
                "mode": {"type": "string", "enum": ["default", "two_stage"], "default": "default"},
                "task_type": {"type": "string"},
                "outcome": {"type": "string"},
                "project": {"type": "string"},
                "component": {"type": "string"},
                "intent_like": {"type": "string"},
                "archived_only": {"type": "boolean", "default": False},
                "with_archive_state": {"type": "boolean", "default": False},
                "windows": {"type": "integer", "default": 2},
                "window_turns": {"type": "integer", "default": 1},
                "max_bytes": {"type": "integer", "default": 16384},
            },
            "required": ["query"],
        },
    },
    {
        "name": "conversation_get",
        "description": "Read redacted paginated turns of a shared session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "app": {"type": "string"},
                "start": {"type": "integer", "default": 0},
                "end": {"type": "integer"},
                "max_bytes": {"type": "integer", "default": 16384},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "conversation_handoff",
        "description": "Build a redacted continuation pack for another agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "app": {"type": "string"},
                "for_app": {"type": "string"},
                "for_agent": {"type": "string"},
                "max_bytes": {"type": "integer", "default": 16384},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "candidates_stats",
        "description": "Metadata-only counts and age summary of pending and decided candidates.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "okf_propose",
        "description": "Stage a non-authoritative OKF bundle deployment proposal for human review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["bundle", "reason"],
        },
    },
    {
        "name": "okf_status",
        "description": "Summarize local OKF deployment proposal states without exposing paths.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


# ---------------------------------------------------------------------------
# FleetCompatTools Mixin
# ---------------------------------------------------------------------------


class FleetCompatTools(GatewayBase):
    """Fleet-memory compatibility tools mixed into ``memfw.mcp.server.Gateway``."""

    def fleet_compat_enabled(self) -> bool:
        return bool(getattr(self, "_fleet_compat", False))

    def compat_initialize(self, params: Mapping[str, Any]) -> None:
        """Lock ``caller_app`` on first ``initialize`` when server ``app`` is unset."""

        if self.app:
            self._initialize_seen = True
            return
        if getattr(self, "_initialize_seen", False):
            return
        self._initialize_seen = True
        client_info = params.get("clientInfo") if isinstance(params, Mapping) else None
        raw_name = client_info.get("name") if isinstance(client_info, Mapping) else None
        if isinstance(raw_name, str):
            norm = raw_name.strip().lower()
            if norm == "operator":
                self._locked_caller_app = ""
                self._operator_init_rejected = True
                return
            if _APP_RE.fullmatch(norm):
                self._locked_caller_app = norm
                self._operator_init_rejected = False
                return
        self._locked_caller_app = ""
        self._operator_init_rejected = False

    def effective_caller_app(self) -> str:
        return self.app if self.app else str(getattr(self, "_locked_caller_app", "") or "")

    def _active_clearance(self) -> frozenset[str]:
        return self.runtime.clearance if self.runtime.clearance is not None else REMOTE_CLEARANCE

    def _resolved_root(self) -> Path:
        return self.root.expanduser().resolve()

    def _compat_visible_document(self, document: MemoryDocument) -> bool:
        if document.tenant != self.tenant:
            return False
        if self.allowed_sources and document.source not in self.allowed_sources:
            return False
        raw_p = document.privacy
        if raw_p is None:
            base = legacy_default(self.runtime.legacy_privacy())
        else:
            norm = raw_p.strip().lower()
            base = "shared" if norm == "fleet" else field_level(norm)
        level = strictest(
            [
                base,
                *tag_levels(document.tags),
                *sensitivity_key_levels(document.top_level_sensitivity),
            ]
        )
        return bool(admits(self._active_clearance(), level))

    def compat_handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        """Return handlers for all 16 Fleet tools plus the 4 plural conversation tools."""

        return {
            "memory_search": self._compat_memory_search,
            "memory_explore": self._compat_memory_explore,
            "memory_get": self._compat_memory_get,
            "memory_status": self._compat_memory_status,
            "memory_remember": self._compat_memory_remember,
            "memory_propose": self._compat_memory_propose,
            "notes_search": self._compat_notes_search,
            "notes_explore": self._compat_notes_explore,
            "recall": self._compat_recall,
            "conversation_list": self._compat_conversation_list,
            "conversations_list": self._compat_conversation_list,
            "conversation_search": self._compat_conversation_search,
            "conversations_search": self._compat_conversation_search,
            "conversation_get": self._compat_conversation_get,
            "conversations_get": self._compat_conversation_get,
            "conversation_handoff": self._compat_conversation_handoff,
            "conversations_handoff": self._compat_conversation_handoff,
            "candidates_stats": self._compat_candidates_stats,
            "okf_propose": self._compat_okf_propose,
            "okf_status": self._compat_okf_status,
        }

    # --- (1) memory_search --------------------------------------------------

    def _compat_memory_search(
        self,
        args: dict[str, Any],
        *,
        shadow_allowed: bool = True,
        allow_missing_after_search: bool = False,
    ) -> dict[str, Any]:
        del shadow_allowed
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        query = raw_query
        limit = _check_int(args.get("limit", 10), "limit", default=10, minimum=1, maximum=50)
        max_tokens = _check_int(
            args.get("max_tokens", 2000), "max_tokens", default=2000, minimum=1
        )
        include_retired = _flag(args, "include_retired", False)
        fresh_only = _flag(args, "fresh_only", False)
        status_filter = args.get("status")
        if status_filter is not None and not isinstance(status_filter, str):
            raise ValueError("status must be a string")
        if isinstance(status_filter, str) and "\x00" in status_filter:
            raise ValueError("invalid status")
        status_wanted = status_filter.strip() if isinstance(status_filter, str) else ""

        mode = str(args.get("mode") or "hybrid")
        source = str(args.get("source") or "")
        include_history = _flag(args, "include_history", False)
        as_of = str(args["as_of"]) if args.get("as_of") else None
        rounds = (
            _check_int(args["rounds"], "rounds", minimum=1, maximum=2)
            if args.get("rounds") is not None
            else None
        )
        scope = args.get("scope")
        policy_raw = args.get("policy")
        policy = "compat_fts" if policy_raw is None or policy_raw == "" else str(policy_raw)
        if policy_raw is not None and not isinstance(policy_raw, str):
            raise ValueError("policy must be a string")
        labels = _flag(args, "labels", False)
        include_change_events = _flag(args, "include_change_events", False)
        intent_raw = args.get("intent")
        if intent_raw is not None and not isinstance(intent_raw, str):
            raise ValueError("intent must be a string")
        search_scope = args.get("search_scope")
        if search_scope is not None and not isinstance(search_scope, str):
            raise ValueError("search_scope must be a string")

        if source and self.allowed_sources and source not in self.allowed_sources:
            raise ValueError("source is not allowed for this account")

        repository = self._repo()
        resolved_root = repository.root
        clearance = self._active_clearance()
        legacy_privacy = self.runtime.legacy_privacy()
        now = datetime.now(UTC)

        wiring = self.runtime.recall_wiring(repository)
        try:
            lifecycle: Lifecycle | None = self.runtime.configured_lifecycle(repository)
        except Exception:
            lifecycle = Lifecycle(meta=None, unreadable=True)

        if wiring.lifecycle_source is not None and (
            lifecycle is None or lifecycle.unreadable
        ) and not include_retired:
            rh = health.derive(
                result_count=0,
                reasons=["meta_index_stale"],
                score_kind="bm25" if mode == "fts" else "rank",
            )
            return {
                "mode": mode,
                "degraded": True,
                "errors": ["meta_index_stale"],
                "model_versions": {},
                "results": [],
                "output_meta": {
                    "max_tokens": max_tokens,
                    "estimated_tokens": 0,
                    "truncated": False,
                    "dropped_by_budget": 0,
                    "withheld": {"privacy": 0, "tenant": 0, "retired": 0, "other": 0},
                    "live_read_errors": 0,
                },
                "retrieval_health": rh,
            }

        fetch_limit = min(50, max(limit, 20))
        caller_app = self.effective_caller_app() or self.app
        base_payload: dict[str, Any] = self.runtime.search(
            query,
            fetch_limit,
            mode=mode,
            source=source,
            include_history=bool(include_history or include_retired),
            as_of=as_of,
            rounds=rounds,
            scope=scope,
            policy=policy,
            labels=labels,
            client_message=_client_message,
            app=caller_app,
            include_change_events=include_change_events,
            intent=intent_raw,
            search_scope=search_scope,
        )

        withheld_privacy = 0
        withheld_tenant = 0
        withheld_retired = 0
        withheld_other = 0
        live_read_errors = 0
        meta_index_stale = bool(lifecycle is not None and lifecycle.unreadable)
        as_of_dt = _optional_iso_dt(as_of)

        # Probe the lexical index without clearance to count withheld matches
        # accurately and recover any ``privacy: fleet`` docs that ``Runtime.search``
        # treated as ``unknown``.
        probe_results: list[dict[str, Any]] = []
        if search_scope != "events" and str(scope or "").strip() != "events":
            try:
                scope_str = str(scope or "")
                probe_scope = (
                    "" if scope_str.strip() in ("memories", "events", "all") else scope_str
                )
                probe_payload = readonly.search_vault(
                    resolved_root,
                    query,
                    limit=50,
                    source=source,
                    tenant=self.tenant,
                    include_history=True,
                    as_of=as_of,
                    scope=probe_scope,
                    clearance=None,
                    include_change_events=include_change_events,
                )
                probe_results = list(probe_payload.get("results") or [])
            except Exception:
                probe_results = []

        base_rows = list(base_payload.get("results") or [])
        base_ids = {str(r.get("id") or "") for r in base_rows}

        admitted_rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def evaluate_and_keep(
            row: dict[str, Any], *, from_probe: bool, allow_missing: bool
        ) -> None:
            nonlocal withheld_privacy, withheld_tenant, withheld_retired
            nonlocal withheld_other, live_read_errors
            mem_id = str(row.get("id") or "")
            if not mem_id or mem_id in seen_ids:
                return
            row_source = str(row.get("source") or "")
            if self.allowed_sources and row_source not in self.allowed_sources:
                withheld_other += 1
                return
            mem_path = resolved_root / "memories" / f"{mem_id}.md"
            try:
                live = _inspect_live_memory_file(
                    mem_path,
                    resolved_root,
                    legacy_privacy=legacy_privacy,
                    expected_id=mem_id,
                )
            except FileNotFoundError:
                if allow_missing and not from_probe:
                    seen_ids.add(mem_id)
                    copied = dict(row)
                    copied.setdefault(
                        "okf",
                        _okf_block({}, None, effective_lifecycle="active", privacy_level="public"),
                    )
                    admitted_rows.append(copied)
                else:
                    if not from_probe:
                        live_read_errors += 1
                    withheld_other += 1
                return

            fm = live.frontmatter
            if str(fm.get("tenant") or "") != self.tenant:
                withheld_tenant += 1
                return
            live_source = str(fm.get("source") or "")
            if self.allowed_sources and live_source not in self.allowed_sources:
                withheld_other += 1
                return
            if not admits(clearance, live.privacy_level):
                withheld_privacy += 1
                return

            raw_tags = fm.get("tags") or []
            tags_list = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
            meta_item, join_failed = _meta_item_for(mem_id, tags_list, lifecycle)
            if join_failed and not include_retired:
                withheld_other += 1
                return

            eff_lc, _sup_by, is_retired = _evaluate_doc_lifecycle(
                fm,
                meta_item,
                now=now,
                as_of=as_of_dt,
                include_history=bool(include_history),
            )
            if is_retired and not include_retired:
                withheld_retired += 1
                return

            okf = _okf_block(
                fm,
                meta_item,
                effective_lifecycle=eff_lc,
                privacy_level=live.privacy_level,
            )
            if status_wanted and str(okf.get("status") or "") != status_wanted:
                return
            if fresh_only and _is_stale_for_fresh_only(fm, meta_item, okf, now=now):
                return

            seen_ids.add(mem_id)
            copied = dict(row)
            copied["okf"] = okf
            admitted_rows.append(copied)

        for row in base_rows:
            evaluate_and_keep(row, from_probe=False, allow_missing=allow_missing_after_search)

        for pitem in probe_results:
            pid = str(pitem.get("id") or "")
            if not pid or pid in base_ids or pid in seen_ids:
                continue
            mem_path = resolved_root / "memories" / f"{pid}.md"
            try:
                live = _inspect_live_memory_file(
                    mem_path,
                    resolved_root,
                    legacy_privacy=legacy_privacy,
                    expected_id=pid,
                )
            except FileNotFoundError:
                continue
            rebuilt = _probe_row_to_search_row(live, pitem)
            evaluate_and_keep(rebuilt, from_probe=True, allow_missing=False)

        pre_limit = admitted_rows[:limit]
        pre_budget_count = len(pre_limit)
        kept_rows: list[dict[str, Any]] = []
        used_tokens = 0
        dropped_by_budget = 0
        for row in pre_limit:
            cost = _estimate_hit_tokens(row)
            if used_tokens + cost > max_tokens:
                dropped_by_budget += 1
                continue
            used_tokens += cost
            kept_rows.append(row)

        budget_truncated = dropped_by_budget > 0

        # Filter events list if present (e.g. search_scope="all" or intent="progress")
        filtered_events: list[dict[str, Any]] | None = None
        if "events" in base_payload and isinstance(base_payload["events"], list):
            filtered_events = []
            for ev in base_payload["events"]:
                ev_id = str(ev.get("id") or "")
                if not ev_id:
                    continue
                try:
                    live_ev = _inspect_live_memory_file(
                        resolved_root / "memories" / f"{ev_id}.md",
                        resolved_root,
                        legacy_privacy=legacy_privacy,
                        expected_id=ev_id,
                    )
                except FileNotFoundError:
                    continue
                if str(live_ev.frontmatter.get("tenant") or "") != self.tenant:
                    continue
                if not admits(clearance, live_ev.privacy_level):
                    withheld_privacy += 1
                    continue
                ev_copy = dict(ev)
                ev_copy["okf"] = _okf_block(
                    live_ev.frontmatter,
                    None,
                    effective_lifecycle="active",
                    privacy_level=live_ev.privacy_level,
                )
                filtered_events.append(ev_copy)

        # Build retrieval_health
        base_health = dict(base_payload.get(health.HEALTH_KEY) or {})
        base_reasons = set(base_health.get("reasons") or ()) - {
            "no_match",
            "withheld_only",
            "empty_degraded",
            "page_empty",
            "all_sources_failed",
        }
        if withheld_privacy > 0:
            base_reasons.add(f"withheld:privacy:{withheld_privacy}")
        if withheld_tenant > 0:
            base_reasons.add(f"withheld:tenant:{withheld_tenant}")
        if withheld_retired > 0:
            base_reasons.add(f"withheld:retired:{withheld_retired}")
        if withheld_other > 0:
            base_reasons.add(f"withheld:other:{withheld_other}")
        if meta_index_stale:
            base_reasons.add("meta_index_stale")
        if live_read_errors > 0:
            base_reasons.add(f"qmd_live_read_errors:{live_read_errors}")

        withheld_total = withheld_privacy + withheld_tenant + withheld_retired + withheld_other
        # When semantic is simply unconfigured (not failed) and all matching results were
        # withheld, surface withheld_only instead of masking policy withholding.
        if (
            len(kept_rows) == 0
            and withheld_total > 0
            and self.embedder is None
            and "semantic_unavailable" in base_reasons
        ):
            other_degraded = {
                r
                for r in base_reasons
                if r != "semantic_unavailable" and health.affects_mode(r) in ("yes", "fallback")
            }
            if not other_degraded:
                base_reasons.discard("semantic_unavailable")

        score_kind = str(base_health.get("score_kind") or ("bm25" if mode == "fts" else "rank"))
        is_fallback = base_health.get("mode") == "fallback" or "fts_fallback" in base_reasons
        is_failed = "all_sources_failed" in (base_health.get("reasons") or ())
        rh = health.derive(
            result_count=len(kept_rows),
            reasons=base_reasons,
            score_kind=score_kind,
            fallback=is_fallback,
            failed=is_failed,
            page_empty=(len(kept_rows) == 0 and pre_budget_count > 0),
        )

        out = dict(base_payload)
        out["results"] = kept_rows
        if filtered_events is not None:
            out["events"] = filtered_events
        out["output_meta"] = {
            "max_tokens": max_tokens,
            "estimated_tokens": used_tokens,
            "truncated": budget_truncated,
            "dropped_by_budget": dropped_by_budget,
            "withheld": {
                "privacy": withheld_privacy,
                "tenant": withheld_tenant,
                "retired": withheld_retired,
                "other": withheld_other,
            },
            "live_read_errors": live_read_errors,
        }
        out[health.HEALTH_KEY] = rh
        return out

    # --- (2) memory_explore -------------------------------------------------

    def _compat_memory_explore(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        max_tokens = _check_int(
            args.get("max_tokens", 2000), "max_tokens", default=2000, minimum=1
        )
        top = _check_int(args.get("top", 2), "top", default=2, minimum=1, maximum=10)
        max_lines = _check_int(
            args.get("max_lines", 120), "max_lines", default=120, minimum=1, maximum=2000
        )

        search_payload = self._compat_memory_search(
            {
                "query": raw_query,
                "max_tokens": max_tokens,
                "limit": max(top, 10),
            },
            shadow_allowed=False,
            allow_missing_after_search=True,
        )

        resolved_root = self._resolved_root()
        clearance = self._active_clearance()
        legacy_privacy = self.runtime.legacy_privacy()
        items: list[dict[str, Any]] = []
        skipped_without_path = 0
        had_read_error = False

        for hit in list(search_payload.get("results") or [])[:top]:
            mem_id = str(hit.get("id") or "")
            raw_path = hit.get("path")
            if not mem_id and not raw_path:
                skipped_without_path += 1
                continue
            try:
                if isinstance(raw_path, str) and raw_path.strip():
                    live = _resolve_memory_by_path(
                        raw_path, resolved_root, legacy_privacy=legacy_privacy
                    )
                else:
                    live = _inspect_live_memory_file(
                        resolved_root / "memories" / f"{mem_id}.md",
                        resolved_root,
                        legacy_privacy=legacy_privacy,
                        expected_id=mem_id,
                    )
                if str(live.frontmatter.get("tenant") or "") != self.tenant:
                    raise FileNotFoundError("not found")
                src_val = str(live.frontmatter.get("source") or "")
                if self.allowed_sources and src_val not in self.allowed_sources:
                    raise FileNotFoundError("not found")
                if not admits(clearance, live.privacy_level):
                    raise FileNotFoundError("not found")
                body_lines = live.body.splitlines()
                content = "\n".join(body_lines[:max_lines])
                item: dict[str, Any] = {
                    "result": hit,
                    "path": live.rel_path,
                    "content": content,
                }
                if "okf" in hit:
                    item["okf"] = hit["okf"]
                items.append(item)
            except Exception as exc:
                had_read_error = True
                safe_err = (
                    "not found"
                    if isinstance(exc, FileNotFoundError)
                    else _sanitize_err(str(exc), self.root)
                )
                items.append({"result": hit, "read_error": safe_err})

        rh = dict(search_payload.get(health.HEALTH_KEY) or {})
        if rh.get("mode") != "empty" and had_read_error:
            reasons = set(rh.get("reasons") or ())
            reasons.add("source_error:memory_get")
            rh = health.derive(
                result_count=len(search_payload.get("results") or ()),
                reasons=reasons,
                score_kind=str(rh.get("score_kind") or "rank"),
                fallback=(rh.get("mode") == "fallback"),
            )

        out: dict[str, Any] = {
            "query": raw_query,
            "mode": str(search_payload.get("mode") or "hybrid"),
            "search": search_payload,
            "items": items,
            health.HEALTH_KEY: rh,
        }
        if skipped_without_path:
            out["skipped_without_path"] = skipped_without_path
        return out

    # --- (3) memory_get -----------------------------------------------------

    def _compat_memory_get(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_id = args.get("memory_id")
        raw_path = args.get("path")
        max_lines = _check_int(args.get("max_lines", 200), "max_lines", default=200, minimum=1)

        has_id = raw_id is not None and str(raw_id).strip() != ""
        has_path = raw_path is not None and str(raw_path).strip() != ""
        if not has_id and not has_path:
            raise ValueError("memory_id or path is required")

        repository = self._repo()
        resolved_root = repository.root
        legacy_privacy = self.runtime.legacy_privacy()
        clearance = self._active_clearance()

        live_by_id: _LiveMemory | None = None
        if raw_id is not None:
            if not isinstance(raw_id, str) or "\x00" in raw_id or _CTRL_CHARS_RE.search(raw_id):
                raise FileNotFoundError("not found")
            id_str = raw_id.strip()
            if id_str:
                if (
                    id_str.startswith("-")
                    or "/" in id_str
                    or "\\" in id_str
                    or ".." in id_str
                    or not _MEM_ID_RE.fullmatch(id_str)
                ):
                    raise FileNotFoundError("not found")
                live_by_id = _inspect_live_memory_file(
                    resolved_root / "memories" / f"{id_str}.md",
                    resolved_root,
                    legacy_privacy=legacy_privacy,
                    expected_id=id_str,
                )

        live_by_path: _LiveMemory | None = None
        if raw_path is not None:
            if not isinstance(raw_path, str):
                raise FileNotFoundError("not found")
            if raw_path.strip():
                live_by_path = _resolve_memory_by_path(
                    raw_path, resolved_root, legacy_privacy=legacy_privacy
                )

        if live_by_id is not None and live_by_path is not None:
            if live_by_id.memory_id != live_by_path.memory_id:
                raise FileNotFoundError("not found")

        live = live_by_path if live_by_path is not None else live_by_id
        if live is None:
            raise FileNotFoundError("not found")

        fm = live.frontmatter
        if str(fm.get("tenant") or "") != self.tenant:
            raise FileNotFoundError("not found")
        if self.allowed_sources and str(fm.get("source") or "") not in self.allowed_sources:
            raise FileNotFoundError("not found")
        if not admits(clearance, live.privacy_level):
            raise FileNotFoundError("not found")

        tags_raw = fm.get("tags") or []
        tags_list = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
        lifecycle = self.runtime.configured_lifecycle(repository)
        meta_item, join_failed = _meta_item_for(live.memory_id, tags_list, lifecycle)
        if join_failed:
            raise FileNotFoundError("not found")

        if has_path:
            lines = live.body.splitlines()
            truncated = len(lines) > max_lines
            bounded_content = "\n".join(lines[:max_lines])
            eff_lc, _, _ = _evaluate_doc_lifecycle(
                fm, meta_item, now=datetime.now(UTC), as_of=None, include_history=True
            )
            payload: dict[str, Any] = {
                "path": live.rel_path,
                "requested_path": str(raw_path),
                "content": bounded_content,
                "truncated": truncated,
                "id": live.memory_id,
                "title": str(fm.get("title") or ""),
                "okf": _okf_block(
                    fm,
                    meta_item,
                    effective_lifecycle=eff_lc,
                    privacy_level=live.privacy_level,
                ),
            }
            if meta_item is not None:
                payload["meta_index"] = {
                    k: v
                    for k, v in meta_item.items()
                    if not isinstance(v, str) or not v.startswith("/")
                }
            return payload

        try:
            document = repository.parse(live.raw_text, expected_id=live.memory_id)
        except IntegrityError as exc:
            raise FileNotFoundError("not found") from exc

        return {
            "id": document.id,
            "title": document.title,
            "body": document.body,
            "layer": document.layer.value,
            "tier": document.tier.value,
            "type": document.type,
            "source": document.source,
            "provenance": document.provenance,
            "tags": list(document.tags),
            "epistemic": document.epistemic,
            "causal": document.causal,
            "causal_record": (
                document.causal_record.model_dump(mode="json")
                if document.causal_record is not None
                else None
            ),
            "limitations": list(document.limitations),
            "experience": (
                document.experience.model_dump(mode="json")
                if document.experience is not None
                else None
            ),
        }

    # --- (4) & (14) candidates_stats + memory_status ------------------------

    def _candidates_stats_raw(self, repository: Repository) -> dict[str, Any]:
        """Metadata-only scan of ``_candidates/`` and proposal decision events."""

        resolved_root = repository.root
        candidates_root = resolved_root / "_candidates"
        by_dir: dict[str, int] = {}
        pending_total = 0
        oldest_mtime: float | None = None

        if candidates_root.exists() and _no_symlink_under_root(candidates_root, resolved_root):
            try:
                top_entries = sorted(os.scandir(candidates_root), key=lambda e: e.name)
            except OSError:
                top_entries = []
            for top_entry in top_entries:
                if top_entry.name.startswith(".") or top_entry.is_symlink():
                    continue
                if not top_entry.is_dir(follow_symlinks=False):
                    continue
                sub_name = top_entry.name
                sub_path = candidates_root / sub_name
                sub_count = 0
                stack = [sub_path]
                while stack:
                    cur_dir = stack.pop()
                    try:
                        entries = list(os.scandir(cur_dir))
                    except OSError:
                        continue
                    for entry in entries:
                        if entry.name.startswith(".") or entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(cur_dir / entry.name)
                        elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".md"):
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            sub_count += 1
                            if oldest_mtime is None or st.st_mtime < oldest_mtime:
                                oldest_mtime = st.st_mtime
                if sub_count:
                    by_dir[sub_name] = sub_count
                    pending_total += sub_count

        oldest_pending_days: float | None = None
        if oldest_mtime is not None:
            age_days = max(0.0, (time.time() - oldest_mtime) / 86400.0)
            oldest_pending_days = round(age_days, 2)

        approved = 0
        rejected = 0
        try:
            decisions: dict[str, str] = {}
            erased: set[str] = set()
            for event in repository.events():
                pid = event.details.get("proposal_id")
                if not isinstance(pid, str):
                    continue
                kind_val = str(getattr(event.kind, "value", event.kind))
                if kind_val == "proposal_erase":
                    erased.add(pid)
                elif kind_val in ("human_decision", "simulated_decision"):
                    dec = event.details.get("decision")
                    if dec in ("approve", "reject", "applied"):
                        decisions[pid] = dec
            for pid, dec in decisions.items():
                if pid in erased:
                    continue
                if dec == "approve":
                    approved += 1
                elif dec == "reject":
                    rejected += 1
        except (MemfwError, OSError, ValueError):
            pass

        return {
            "pending_total": pending_total,
            "by_dir": by_dir,
            "oldest_pending_days": oldest_pending_days,
            "approved": approved,
            "rejected": rejected,
        }

    def _compat_candidates_stats(self, _args: dict[str, Any]) -> dict[str, Any]:
        repository = self._repo()
        return self._candidates_stats_raw(repository)

    def _compat_memory_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        repository = self._repo()
        base = vault_status(repository, visible=self._compat_visible_document)
        candidates = self._candidates_stats_raw(repository)

        issues: list[str] = []
        info: list[str] = []
        if self.embedder is None:
            issues.append("no_embedder")
        oldest_days = candidates.get("oldest_pending_days")
        if oldest_days is not None and oldest_days >= 7:
            issues.append(f"candidates_backlog:{candidates['pending_total']}:{int(oldest_days)}d")

        if (
            not repository.index_path.is_file()
            or not MemoryIndex(repository.index_path).schema_is_current()
        ):
            issues.append("index_stale:vault:0h")

        wiring = self.runtime.recall_wiring(repository)
        try:
            lifecycle = self.runtime.configured_lifecycle(repository)
        except Exception:
            lifecycle = Lifecycle(meta=None, unreadable=True)
        if wiring.lifecycle_source is not None:
            if lifecycle is None or lifecycle.unreadable:
                issues.append("index_stale:meta_index:0h")
            elif lifecycle.meta is not None and lifecycle.meta.generated_at:
                gen_dt = _optional_iso_dt(lifecycle.meta.generated_at)
                if gen_dt is not None:
                    age_h = max(0, int((datetime.now(UTC) - gen_dt).total_seconds() // 3600))
                    if age_h >= 24:
                        issues.append(f"index_stale:meta_index:{age_h}h")

        adapter_summaries: list[dict[str, Any]] = []
        try:
            adapters = self.runtime.recall_adapters(repository)
        except RecallAdapterError as exc:
            adapters = ()
            issues.append(f"recall_adapter_error:{exc.code}")
        for loaded in adapters:
            name = str(getattr(loaded.provider, "name", "adapter"))
            avail = True
            reason = ""
            try:
                av = loaded.provider.available()
                avail = bool(getattr(av, "ok", True))
                if not avail:
                    reason = str(getattr(av, "reason", "") or "unavailable")
            except Exception:
                avail = False
                reason = "unavailable"
            adapter_summaries.append(
                {
                    "name": name,
                    "available": avail,
                    "weight": loaded.weight,
                    **({"reason": reason} if reason else {}),
                }
            )

        info.append(f"adapters_mode:{'configured' if adapter_summaries else 'off'}")
        cfg = _read_vault_yaml_safe(repository.root) or {}
        if cfg.get("max_bytes") is None and cfg.get("max_count") is None:
            info.append("decay_all_retain")

        base["candidates"] = candidates
        base["recall_adapters"] = adapter_summaries
        base["state"] = "degraded" if issues else "ok"
        base["issues"] = issues
        base["info"] = info
        return base

    # --- (5) memory_remember ------------------------------------------------

    def _compat_memory_remember(self, args: dict[str, Any]) -> dict[str, Any]:
        content = args.get("content")
        if not isinstance(content, str) or "\x00" in content or not content.strip():
            raise ValueError("content required")
        raw_title = args.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            raise ValueError("title must be a string")
        title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else "agent-memory"
        )

        raw_tags = args.get("tags")
        if raw_tags is not None:
            if not isinstance(raw_tags, list) or not all(isinstance(x, str) for x in raw_tags):
                raise ValueError("tags must be a list of strings")
            tags = list(raw_tags)
        else:
            tags = []

        raw_related = args.get("related")
        if raw_related is not None:
            if not isinstance(raw_related, list) or not all(
                isinstance(x, str) for x in raw_related
            ):
                raise ValueError("related must be a list of strings")
            related = list(raw_related)
        else:
            related = []

        raw_privacy = args.get("privacy")
        mapped_privacy: str | None
        if raw_privacy is None:
            mapped_privacy = None
        elif isinstance(raw_privacy, str):
            norm = raw_privacy.strip().lower()
            if norm == "fleet":
                mapped_privacy = "shared"
            elif norm in PRIVACY_LEVELS:
                mapped_privacy = norm
            else:
                raise ValueError("privacy must be one of: public, shared, fleet, local-private")
        else:
            raise ValueError("privacy must be a string")

        return self.runtime.remember(
            content,
            title,
            tags=tags,
            related=related,
            privacy=mapped_privacy,
        )

    # --- (6) memory_propose -------------------------------------------------

    def _compat_memory_propose(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_path = args.get("path")
        lifecycle = args.get("lifecycle")
        if not isinstance(lifecycle, str) or lifecycle not in _VALID_PROPOSE_LIFECYCLES:
            raise ValueError("lifecycle must be one of: active, superseded, retired")

        raw_reason = args.get("reason", "")
        if raw_reason is None:
            raw_reason = ""
        if not isinstance(raw_reason, str) or "\x00" in raw_reason or len(raw_reason) > 200:
            raise ValueError("reason must be a string of at most 200 characters")
        reason = raw_reason

        raw_sup = args.get("superseded_by", "")
        if raw_sup is None:
            raw_sup = ""
        if not isinstance(raw_sup, str):
            raise ValueError("superseded_by must be a string")
        sup_trimmed = raw_sup.strip()
        if sup_trimmed:
            _check_safe_rel_path(sup_trimmed, allow_fleet_prefix=True)

        if isinstance(raw_path, str) and raw_path.strip().startswith("-"):
            raise ValueError("invalid path")

        repository = self._repo()
        resolved_root = repository.root
        legacy_privacy = self.runtime.legacy_privacy()
        clearance = self._active_clearance()

        if not isinstance(raw_path, str) or not raw_path.strip():
            raise FileNotFoundError("not found")

        target = _resolve_memory_by_path(raw_path, resolved_root, legacy_privacy=legacy_privacy)
        if str(target.frontmatter.get("tenant") or "") != self.tenant:
            raise FileNotFoundError("not found")
        target_source = str(target.frontmatter.get("source") or "")
        if self.allowed_sources and target_source not in self.allowed_sources:
            raise FileNotFoundError("not found")
        if not admits(clearance, target.privacy_level):
            raise FileNotFoundError("not found")

        resolved_sup_rel = ""
        if sup_trimmed:
            if sup_trimmed == raw_path.strip() or sup_trimmed == target.rel_path:
                raise ValueError("superseded_by cannot refer to target path")
            sup_live = _resolve_memory_by_path(
                sup_trimmed, resolved_root, legacy_privacy=legacy_privacy
            )
            if str(sup_live.frontmatter.get("tenant") or "") != self.tenant:
                raise FileNotFoundError("not found")
            sup_source = str(sup_live.frontmatter.get("source") or "")
            if self.allowed_sources and sup_source not in self.allowed_sources:
                raise FileNotFoundError("not found")
            if not admits(clearance, sup_live.privacy_level):
                raise FileNotFoundError("not found")
            if sup_live.memory_id == target.memory_id:
                raise ValueError("superseded_by cannot refer to target memory")
            resolved_sup_rel = sup_live.rel_path

        caller = self.effective_caller_app() or "anonymous"
        proposal_id = f"prop-{uuid.uuid4().hex[:12]}"
        created_at = datetime.now(UTC).isoformat()
        proposal = {
            "proposal_id": proposal_id,
            "target_id": target.memory_id,
            "path": target.rel_path,
            "lifecycle": lifecycle,
            "reason": reason,
            "superseded_by": resolved_sup_rel,
            "proposed_by": caller,
            "created_at": created_at,
            "status": "pending",
        }
        self._write_safe_json_record(
            resolved_root, ("_candidates", "proposals"), f"{proposal_id}.json", proposal
        )
        return {
            "proposal": proposal,
            "requires_human_approval": True,
            "authority": False,
        }

    # --- safe atomic staging helpers ----------------------------------------

    @staticmethod
    def _open_dir_chain(resolved_root: Path, parts: tuple[str, ...]) -> int:
        root_fd = os.open(resolved_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        cur = root_fd
        try:
            for part in parts:
                try:
                    os.mkdir(part, 0o700, dir_fd=cur)
                except FileExistsError:
                    pass
                nxt = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur)
                if cur != root_fd:
                    os.close(cur)
                cur = nxt
            return cur
        except BaseException:
            if cur != root_fd:
                os.close(cur)
            raise
        finally:
            if cur != root_fd:
                os.close(root_fd)

    def _write_safe_json_record(
        self,
        resolved_root: Path,
        dir_parts: tuple[str, ...],
        filename: str,
        payload: Mapping[str, Any],
    ) -> None:
        dir_fd = self._open_dir_chain(resolved_root, dir_parts)
        tmp_name = f".{filename}.{uuid.uuid4().hex}.tmp"
        fd: int | None = None
        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.link(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            os.close(dir_fd)

    # --- (7) & (8) notes_search + notes_explore -----------------------------

    def _resolve_notes_target(
        self, args: dict[str, Any]
    ) -> tuple[str, str, dict[str, Any] | None]:
        """Validate source and routing for ``notes_search`` / ``notes_explore``.

        Returns ``(resolved_source, notes_auto_source, error_payload_or_none)``.
        """

        raw_source = args.get("source", "auto")
        if raw_source is None:
            raw_source = "auto"
        if (
            not isinstance(raw_source, str)
            or raw_source.strip().lower() not in _VALID_NOTES_SOURCES
        ):
            return "", "", {"ok": False, "error": "unsupported notes source"}
        source = raw_source.strip().lower()

        cfg = _read_vault_yaml_safe(self.root) or {}
        mcp = cfg.get("mcp")
        mcp_map = mcp if isinstance(mcp, Mapping) else {}
        allow_local = mcp_map.get("notes_allow_local") is True
        raw_auto = mcp_map.get("notes_auto_source")
        if raw_auto is None or (isinstance(raw_auto, str) and not raw_auto.strip()):
            auto_source = "qmd"
        elif isinstance(raw_auto, str) and raw_auto.strip().lower() in _VALID_AUTO_SOURCES:
            auto_source = raw_auto.strip().lower()
        else:
            return "", "", {"ok": False, "error": "invalid mcp.notes_auto_source configuration"}

        target = auto_source if source == "auto" else source
        if target == "groove":
            return (
                target,
                auto_source,
                {
                    "ok": False,
                    "reason_code": "not_supported",
                    "error": "notes source 'groove' is not supported",
                },
            )
        if target == "local" and not allow_local:
            return (
                target,
                auto_source,
                {
                    "ok": False,
                    "error": "local notes source is disabled (set mcp.notes_allow_local: true)",
                },
            )
        return target, auto_source, None

    def _notes_backend(self, repository: Repository) -> tuple[Path, NotesIndex, str, Any] | None:
        """Return ``(notes_root, notes_index, legacy_privacy, related_index)`` if available."""

        injected = getattr(self, "_notes_gateway", None)
        if isinstance(injected, NotesGateway):
            return (
                injected.root,
                injected.index,
                injected.legacy_privacy_default,
                injected.related,
            )
        wiring = self.runtime.recall_wiring(repository)
        if wiring.notes is None:
            return None
        notes_root = wiring.notes.root.expanduser().resolve()
        notes_db = wiring.notes.index.expanduser()
        if not notes_root.is_dir() or not notes_db.is_file():
            return None
        allow_remote = self.runtime.embedding_allow_remote(repository)
        index = NotesIndex(
            notes_db,
            embedder=None,
            allow_remote=allow_remote,
            legacy_privacy_default=wiring.notes.legacy_privacy,
        )
        return notes_root, index, wiring.notes.legacy_privacy, None

    def _run_qmd_notes(
        self, query: str, limit: int, args: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Query an injected QMD gateway if one is configured; else ``None``."""

        injected = getattr(self, "_notes_gateway", None)
        if injected is None or isinstance(injected, NotesGateway):
            return None
        if hasattr(injected, "call"):
            raw = injected.call("notes_search", {**args, "query": query, "limit": limit})
            if isinstance(raw, Mapping):
                return dict(raw)
        if hasattr(injected, "search"):
            raw = injected.search(query, limit=limit)
            if isinstance(raw, Mapping):
                return dict(raw)
        return None

    def _compat_notes_search(
        self,
        args: dict[str, Any],
        *,
        default_limit: int = 5,
    ) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        query = raw_query.strip()
        limit = _check_int(
            args.get("limit", default_limit),
            "limit",
            default=default_limit,
            minimum=1,
            maximum=20,
        )

        raw_cov = args.get("min_query_coverage")
        min_cov: float | None = None
        if raw_cov is not None:
            if isinstance(raw_cov, bool) or not isinstance(raw_cov, (int, float)):
                raise ValueError("min_query_coverage must be a number")
            cov_val = float(raw_cov)
            if not math.isfinite(cov_val) or not 0.0 <= cov_val <= 1.0:
                raise ValueError("min_query_coverage must be between 0.0 and 1.0")
            min_cov = cov_val

        target, _auto, route_err = self._resolve_notes_target(args)
        if route_err is not None:
            return route_err

        if target == "qmd":
            qmd_raw = self._run_qmd_notes(query, limit, args)
            if qmd_raw is None:
                return {
                    "ok": False,
                    "reason_code": "not_supported",
                    "error": "notes source 'qmd' is not configured",
                    health.HEALTH_KEY: health.derive(
                        result_count=0,
                        reasons=["source_unavailable:qmd"],
                        score_kind="none",
                    ),
                }
            clearance = self._active_clearance()
            filtered_hits: list[dict[str, Any]] = []
            withheld_privacy = 0
            for item in list(qmd_raw.get("results") or []):
                if not isinstance(item, Mapping):
                    continue
                priv = str(item.get("privacy") or "public").strip().lower()
                if priv == "fleet":
                    priv = "shared"
                if priv not in PRIVACY_LEVELS or not admits(clearance, priv):
                    withheld_privacy += 1
                    continue
                filtered_hits.append({"source": "qmd", **dict(item)})
            qmd_reasons: set[str] = set()
            if withheld_privacy:
                qmd_reasons.add(f"withheld:privacy:{withheld_privacy}")
            return {
                "query": query,
                "ok": True,
                "sources": ["qmd"],
                "results": filtered_hits[:limit],
                "errors": [],
                "source_count": 1,
                health.HEALTH_KEY: health.derive(
                    result_count=len(filtered_hits[:limit]),
                    reasons=qmd_reasons,
                    score_kind="rank",
                ),
            }

        repository = self._repo()
        backend = self._notes_backend(repository)
        if backend is None:
            return {
                "query": query,
                "ok": True,
                "sources": [target],
                "results": [],
                "errors": [],
                "source_count": 0,
                health.HEALTH_KEY: health.derive(
                    result_count=0,
                    reasons=["source_unavailable:notes"],
                    score_kind="none",
                ),
            }
        notes_root, notes_index, legacy_privacy, _related = backend
        clearance = self._active_clearance()

        mode_raw = str(args.get("mode") or "hybrid")
        if mode_raw not in ("fts", "vector", "hybrid"):
            raise ValueError("mode must be fts, vector or hybrid")
        candidates_cap = _check_int(
            args.get("candidates", 50), "candidates", default=50, minimum=1, maximum=500
        )
        rrf_k = _check_int(args.get("rrf_k", 60), "rrf_k", default=60, minimum=1, maximum=1000)
        rerank_cands = _check_int(
            args.get("rerank_candidates", 0),
            "rerank_candidates",
            default=0,
            minimum=0,
            maximum=500,
        )
        tags_arg = [str(tag) for tag in (args.get("tags") or [])]
        raw_meta = args.get("metadata")
        meta_arg = (
            {str(k): str(v) for k, v in raw_meta.items()} if isinstance(raw_meta, Mapping) else None
        )

        withheld_privacy = 0

        def admit_note(hit: NoteHit) -> bool:
            nonlocal withheld_privacy
            if _compat_note_admitted(notes_root, hit.path, clearance, legacy_privacy):
                return True
            withheld_privacy += 1
            return False

        injected = getattr(self, "_notes_gateway", None)
        reranker = injected.reranker if isinstance(injected, NotesGateway) else None
        trace_store = injected.feedback_store if isinstance(injected, NotesGateway) else None
        allow_remote = (
            injected.allow_remote
            if isinstance(injected, NotesGateway)
            else self.runtime.embedding_allow_remote(repository)
        )

        retriever = NotesRetriever(
            notes_index,
            config=RetrievalConfig(
                mode=mode_raw,  # type: ignore[arg-type]
                candidates=candidates_cap,
                final_k=limit,
                rrf_k=rrf_k,
                rerank_candidates=rerank_cands,
                min_query_coverage=min_cov,
            ),
            reranker=reranker,
            trace_store=trace_store,
            allow_remote=allow_remote,
            admit=admit_note,
        )
        result = retriever.search(
            query,
            limit=limit,
            task_id=args.get("task_id"),
            tenant=str(args.get("tenant") or ""),
            source=str(args.get("source") or ""),
            path_prefix=args.get("path_prefix"),
            tags=tags_arg,
            course=args.get("course"),
            metadata=meta_arg or None,
            since=args.get("since"),
            until=args.get("until"),
        )

        # Re-check visibility & coverage on the cleared pool (no existence oracle).
        seen_paths: set[tuple[str, int | None]] = set()
        withheld_privacy = 0
        pool: list[NoteHit] = []
        for hit in result.candidate_hits or result.hits:
            key = (hit.path, hit.section_id)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            if _compat_note_admitted(notes_root, hit.path, clearance, legacy_privacy):
                pool.append(hit)
            else:
                withheld_privacy += 1
        visible = [
            hit
            for hit in result.hits
            if _compat_note_admitted(notes_root, hit.path, clearance, legacy_privacy)
        ]

        abstained = result.abstained
        abstain_reason = result.abstain_reason
        if min_cov is not None:
            if not pool:
                visible = []
                abstained = True
                abstain_reason = "no candidates"
            else:
                top_hit = pool[0]
                cov = query_coverage(
                    query, f"{top_hit.title} {top_hit.heading} {top_hit.content}"
                )
                if cov < min_cov:
                    visible = []
                    abstained = True
                    abstain_reason = f"top query coverage {cov:.3f} < {min_cov:.3f}"
                else:
                    visible = visible or pool[:limit]
                    abstained = False
                    abstain_reason = ""

        rows: list[dict[str, Any]] = []
        for hit in visible[:limit]:
            d = hit.as_dict()
            d["source"] = target
            d["snippet"] = str(d.get("content") or "")[:400]
            rows.append(d)

        sanitized_errors = [_sanitize_err(str(e), self.root, notes_root) for e in result.errors]
        reasons: set[str] = set()
        if withheld_privacy > 0:
            reasons.add(f"withheld:privacy:{withheld_privacy}")
        if notes_index.embedder is None and mode_raw != "fts":
            if rows or withheld_privacy == 0:
                reasons.add("semantic_unavailable")
            reasons.add("keyword_only")
        rh = health.derive(
            result_count=len(rows),
            reasons=reasons,
            score_kind="bm25" if result.mode_used == "fts" else "rank",
        )
        return {
            "query": query,
            "ok": True,
            "sources": [target],
            "results": rows,
            "errors": sanitized_errors,
            "source_count": 1,
            "abstained": abstained,
            "abstain_reason": abstain_reason,
            "trace_id": result.trace_id,
            health.HEALTH_KEY: rh,
        }

    def _compat_notes_explore(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        limit = _check_int(args.get("limit", 3), "limit", default=3, minimum=1, maximum=20)
        search_payload = self._compat_notes_search({**args, "limit": limit}, default_limit=3)
        if search_payload.get("ok") is False:
            return search_payload

        repository = self._repo()
        backend = self._notes_backend(repository)
        notes_root = backend[0] if backend is not None else self.root
        legacy_privacy = backend[2] if backend is not None else LEGACY_PRIVACY_FALLBACK
        related_idx: RelatedIndex | None = backend[3] if backend is not None else None
        clearance = self._active_clearance()

        explored: list[dict[str, Any]] = []
        errors: list[str] = list(search_payload.get("errors") or [])
        had_read_error = False

        for hit in list(search_payload.get("results") or []):
            item = dict(hit)
            raw_rel = str(item.get("path") or "")
            try:
                if backend is None:
                    raise FileNotFoundError("not found")
                resolved_root = notes_root.expanduser().resolve()
                resolution = NotePathMap.from_root(resolved_root).resolve(raw_rel)
                if resolution.status not in {"exact", "handelized"} or resolution.resolved is None:
                    raise FileNotFoundError("not found")
                rel = resolution.resolved
                disk = exact_disk_file(resolved_root, rel)
                if disk is None or not note_file_inside_root(disk, resolved_root):
                    raise FileNotFoundError("not found")
                raw = _read_regular_file_nofollow(disk, max_bytes=_MAX_NOTE_EXPLORE_BYTES)
                text = raw.decode("utf-8")
                fm, body, _offset = split_frontmatter(text)
                level = _compat_privacy_level(fm, legacy_privacy)
                if not admits(clearance, level):
                    raise FileNotFoundError("not found")
                parsed = _parse_markdown_explore(body)
                item["path"] = rel
                item["headings"] = parsed["headings"]
                item["sections"] = parsed["sections"]
                item["links"] = parsed["links"]
                item["content_chars"] = parsed["content_chars"]
                if related_idx is not None:
                    neighbors = [
                        n
                        for n in related_idx.related("notes", rel, limit=10)
                        if n.get("path")
                        and _compat_note_admitted(
                            resolved_root, str(n["path"]), clearance, legacy_privacy
                        )
                    ]
                    item["graph"] = neighbors
            except Exception as exc:
                had_read_error = True
                safe_msg = (
                    "not found"
                    if isinstance(exc, FileNotFoundError)
                    else _sanitize_err(str(exc), self.root, notes_root)
                )
                item["read_error"] = safe_msg
                errors.append(safe_msg)
            explored.append(item)

        rh = dict(search_payload.get(health.HEALTH_KEY) or {})
        if had_read_error:
            reasons = set(rh.get("reasons") or ())
            reasons.add("source_error:notes_get")
            rh = health.derive(
                result_count=len(explored),
                reasons=reasons,
                score_kind=str(rh.get("score_kind") or "rank"),
            )

        return {
            "query": str(search_payload.get("query") or raw_query),
            "ok": True,
            "search": search_payload,
            "results": explored,
            "errors": errors,
            health.HEALTH_KEY: rh,
        }

    # --- (9) recall ---------------------------------------------------------

    def _compat_recall(self, args: dict[str, Any]) -> dict[str, Any]:
        # Strict validation: return {"ok": False, "error": ...} WITHOUT retrieval_health.
        raw_query = args.get("query")
        if (
            not isinstance(raw_query, str)
            or "\r" in raw_query
            or "\n" in raw_query
            or "\x00" in raw_query
        ):
            return {"ok": False, "error": "query must be a single-line string"}
        if _CTRL_CHARS_RE.search(raw_query):
            return {"ok": False, "error": "query contains control characters"}
        query = raw_query.strip()
        if not query or len(query) > 500 or query.startswith("-"):
            return {"ok": False, "error": "query must be 1..500 chars and not start with '-'"}

        raw_intent = args.get("intent", "any")
        intent = "any" if raw_intent is None else raw_intent
        if not isinstance(intent, str) or intent not in _VALID_RECALL_INTENTS:
            return {
                "ok": False,
                "error": "intent must be one of: fact, decision, progress, knowledge, any",
            }

        try:
            limit = _check_int(args.get("limit", 10), "limit", default=10, minimum=1, maximum=50)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        since_raw = args.get("since")
        since_dt: datetime | None = None
        since_iso: str | None = None
        if since_raw is not None:
            try:
                since_dt = _parse_iso_dt(since_raw, "since")
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if since_dt is not None:
                since_iso = since_dt.isoformat()

        started_mono = time.monotonic()
        now = datetime.now(UTC)
        repository = self._repo()
        resolved_root = repository.root
        clearance = self._active_clearance()
        legacy_privacy = self.runtime.legacy_privacy()
        caller_app = self.effective_caller_app()
        current_session_id = os.environ.get(SESSION_ID_ENV, "").strip()
        weights = _INTENT_WEIGHTS[intent]

        ontology_info = _expand_ontology_terms(resolved_root, query)
        try:
            lifecycle: Lifecycle | None = self.runtime.configured_lifecycle(repository)
        except Exception:
            lifecycle = Lifecycle(meta=None, unreadable=True)
        meta_index_stale = bool(lifecycle is not None and lifecycle.unreadable)

        withheld_privacy = 0
        withheld_tenant = 0
        withheld_retired = 0
        withheld_other = 0
        own_session_excluded = 0

        # 1) Memory source via RecallKernel (+ ontology-expanded fallback query)
        self.runtime.ensure_index(repository)
        scope_rows: list[SourceScope] = []
        memory_hits_list: list[dict[str, Any]] = []
        progress_events: list[dict[str, Any]] = []

        try:
            kernel = self.runtime.build_recall_kernel(
                repository,
                include_history=False,
                include_builtin=True,
            )
            boundary = RecallBoundary(
                tier="fast",
                filters=FilterPolicy(
                    tenant=self.tenant,
                    privacy_clearance=GRANTABLE_PRIVACY,
                    allowed_sources=tuple(self.allowed_sources),
                    include_history=False,
                    check_privacy=False,
                    check_status=False,
                    temporal_mode="index",
                    change_event_mode="exclude",
                ),
                limit=min(50, max(limit * 3, 20)),
                sources=tuple(kernel.providers.keys()),
                scope="memories",
                intent=intent,
            )
            outcome = kernel.search(query, boundary)
            scope_rows.extend(row for row in outcome.scope if row.source != "events")
            cand_hits = list(outcome.hits)

            # Also run expanded ontology query if aliases exist
            if ontology_info["expanded"]:
                exp_query = " ".join([query, *ontology_info["expanded"][:5]])[:500]
                try:
                    exp_outcome = kernel.search(exp_query, boundary)
                    seen_mem = {h.memory_id for h in cand_hits}
                    for h in exp_outcome.hits:
                        if h.memory_id not in seen_mem:
                            cand_hits.append(h)
                            seen_mem.add(h.memory_id)
                except Exception:
                    pass

            for hit in cand_hits:
                mem_path = resolved_root / "memories" / f"{hit.memory_id}.md"
                try:
                    live = _inspect_live_memory_file(
                        mem_path,
                        resolved_root,
                        legacy_privacy=legacy_privacy,
                        expected_id=hit.memory_id,
                    )
                except FileNotFoundError:
                    withheld_other += 1
                    continue
                fm = live.frontmatter
                if str(fm.get("tenant") or "") != self.tenant:
                    withheld_tenant += 1
                    continue
                if self.allowed_sources and str(fm.get("source") or "") not in self.allowed_sources:
                    withheld_other += 1
                    continue
                if not admits(clearance, live.privacy_level):
                    withheld_privacy += 1
                    continue
                tags_raw = fm.get("tags") or []
                tags_list = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
                meta_item, join_failed = _meta_item_for(live.memory_id, tags_list, lifecycle)
                if join_failed:
                    withheld_other += 1
                    continue
                eff_lc, sup_by, retired = _evaluate_doc_lifecycle(
                    fm, meta_item, now=now, as_of=None, include_history=False
                )
                if retired:
                    withheld_retired += 1
                    continue
                doc_ts = (
                    _optional_iso_dt(fm.get("recorded_at"))
                    or _optional_iso_dt(fm.get("updated_at"))
                    or _optional_iso_dt(fm.get("created_at"))
                )
                if since_dt is not None and doc_ts is not None and doc_ts < since_dt:
                    continue
                raw_about = fm.get("about")
                about_list = (
                    [raw_about.strip()]
                    if isinstance(raw_about, str) and raw_about.strip()
                    else (
                        [str(a).strip() for a in raw_about if str(a).strip()]
                        if isinstance(raw_about, list)
                        else []
                    )
                )
                memory_hits_list.append(
                    {
                        "source": "memory",
                        "id": live.memory_id,
                        "title": str(fm.get("title") or ""),
                        "snippet": " ".join(live.body.split())[:400],
                        "providers": list(hit.providers),
                        "recall_labels": list(hit.labels),
                        "recorded_at": readonly.recorded_at_text(fm),
                        "updated_at": readonly.iso_string(fm.get("updated_at")),
                        "about": about_list,
                        "superseded_by": sup_by,
                        "_ts": doc_ts,
                        "okf": _okf_block(
                            fm,
                            meta_item,
                            effective_lifecycle=eff_lc,
                            privacy_level=live.privacy_level,
                        ),
                    }
                )

            if intent == PROGRESS_INTENT:
                for ev in outcome.events:
                    try:
                        live_ev = _inspect_live_memory_file(
                            resolved_root / "memories" / f"{ev.memory_id}.md",
                            resolved_root,
                            legacy_privacy=legacy_privacy,
                            expected_id=ev.memory_id,
                        )
                    except FileNotFoundError:
                        continue
                    if str(live_ev.frontmatter.get("tenant") or "") != self.tenant:
                        continue
                    if not admits(clearance, live_ev.privacy_level):
                        continue
                    progress_events.append(
                        {
                            "id": live_ev.memory_id,
                            "title": str(live_ev.frontmatter.get("title") or ""),
                            "kind": CHANGE_EVENT_KIND,
                            "recorded_at": readonly.recorded_at_text(live_ev.frontmatter),
                        }
                    )
        except RecallAdapterError as exc:
            scope_rows.append(SourceScope("memory", "error", exc.code, 0, 0, 0))
        except Exception:
            scope_rows.append(SourceScope("memory", "error", "error", 0, 0, 0))

        # 2) Notes source (when configured or injected)
        note_hits_list: list[dict[str, Any]] = []
        notes_t0 = time.monotonic()
        notes_backend = self._notes_backend(repository)
        notes_fallback_used = False
        if notes_backend is not None:
            notes_root, notes_index, notes_legacy, _ = notes_backend
            try:
                def admit_recall_note(nhit: NoteHit) -> bool:
                    nonlocal withheld_privacy
                    if _compat_note_admitted(notes_root, nhit.path, clearance, notes_legacy):
                        return True
                    withheld_privacy += 1
                    return False

                notes_ret = NotesRetriever(
                    notes_index,
                    config=RetrievalConfig(
                        mode="hybrid",
                        candidates=50,
                        final_k=min(20, max(limit * 2, 10)),
                    ),
                    allow_remote=self.runtime.embedding_allow_remote(repository),
                    admit=admit_recall_note,
                )
                n_res = notes_ret.search(
                    query,
                    limit=min(20, max(limit * 2, 10)),
                    since=since_dt.timestamp() if since_dt is not None else None,
                )
                if n_res.degraded and n_res.mode_used == "fts" and notes_index.embedder is not None:
                    notes_fallback_used = True
                for nhit in n_res.hits:
                    if not _compat_note_admitted(notes_root, nhit.path, clearance, notes_legacy):
                        continue
                    note_hits_list.append(
                        {
                            "source": "notes",
                            "path": nhit.path,
                            "title": nhit.title,
                            "heading": nhit.heading,
                            "snippet": nhit.content[:400],
                            "providers": ["notes"],
                        }
                    )
                scope_rows.append(
                    SourceScope(
                        "notes",
                        "ok",
                        "",
                        n_res.candidates,
                        int((time.monotonic() - notes_t0) * 1000),
                        len(note_hits_list),
                    )
                )
            except Exception:
                scope_rows.append(
                    SourceScope(
                        "notes",
                        "error",
                        "error",
                        0,
                        int((time.monotonic() - notes_t0) * 1000),
                        0,
                    )
                )

        # 3) Conversations source (when conversation_store is configured)
        conv_hits_list: list[dict[str, Any]] = []
        conv_t0 = time.monotonic()
        cfg = _read_vault_yaml_safe(resolved_root) or {}
        if cfg.get("conversation_store"):
            if (
                not caller_app
                or caller_app.strip().lower() == "operator"
                or getattr(self, "_operator_init_rejected", False)
            ):
                scope_rows.append(
                    SourceScope("conversations", "unavailable", "no_caller_app", 0, 0, 0)
                )
            else:
                try:
                    share = self.runtime.conversation_share(caller_app)
                    conv_res = share.search(
                        query,
                        since=since_iso,
                        limit=min(50, max(limit * 3, 20)),
                        offset=0,
                    )
                    raw_conv = list(conv_res.get("results") or [])
                    for item in raw_conv:
                        sid = str(item.get("session_id") or "")
                        if current_session_id and sid == current_session_id:
                            own_session_excluded += 1
                            continue
                        conv_hits_list.append(
                            {
                                "source": "conversations",
                                "app": item.get("app"),
                                "session_id": sid,
                                "ref": item.get("ref"),
                                "role": item.get("role"),
                                "ts": item.get("ts"),
                                "snippet": item.get("snippet"),
                                "providers": ["conversations"],
                            }
                        )
                    scope_rows.append(
                        SourceScope(
                            "conversations",
                            "ok",
                            "",
                            len(raw_conv),
                            int((time.monotonic() - conv_t0) * 1000),
                            len(conv_hits_list),
                        )
                    )
                except Exception:
                    scope_rows.append(
                        SourceScope(
                            "conversations",
                            "unavailable",
                            "conversations_unavailable",
                            0,
                            int((time.monotonic() - conv_t0) * 1000),
                            0,
                        )
                    )

        # RRF fusion across sources using intent weights
        fused_entries: list[tuple[float, int, str, dict[str, Any]]] = []
        channels = (
            ("memory", weights["memory"], memory_hits_list),
            ("notes", weights["notes"], note_hits_list),
            ("conversations", weights["conversations"], conv_hits_list),
        )
        for src_idx, (_cat, w, items_list) in enumerate(channels):
            for rank, item in enumerate(items_list, start=1):
                score = round(w / (60.0 + rank), 6)
                fused_entries.append((score, rank, f"{src_idx}:{rank}", {**item, "score": score}))
        fused_entries.sort(key=lambda tup: (-tup[0], tup[1], tup[2]))
        final_results = [entry[3] for entry in fused_entries[:limit]]

        # Stale concept tagging (visible non-retired memories only)
        has_memory_hits = any(r.get("source") == "memory" for r in final_results)
        if has_memory_hits:
            latest_by_concept, _ = _collect_visible_concept_latest(
                resolved_root,
                tenant=self.tenant,
                allowed_sources=tuple(self.allowed_sources),
                clearance=clearance,
                legacy_privacy=legacy_privacy,
                lifecycle=lifecycle,
                now=now,
            )
            for row in final_results:
                if row.get("source") != "memory":
                    continue
                row_ts = row.pop("_ts", None) or datetime.min.replace(tzinfo=UTC)
                sup_by = row.pop("superseded_by", None)
                mem_id = str(row.get("id") or "")
                about_list = list(row.get("about") or [])
                if sup_by:
                    row["possibly_stale"] = True
                    row["newer_ref"] = sup_by
                    row["stale_concept"] = about_list[0] if about_list else "supersession"
                    continue
                for concept in about_list:
                    latest = latest_by_concept.get(concept)
                    if latest is not None and latest[1] != mem_id and latest[0] > row_ts:
                        row["possibly_stale"] = True
                        row["newer_ref"] = latest[1]
                        row["stale_concept"] = concept
                        break
        else:
            for row in final_results:
                row.pop("_ts", None)
                row.pop("superseded_by", None)

        by_source = health.source_breakdown_from_scope(scope_rows, hits=final_results)
        reasons: set[str] = set()
        degraded_map: dict[str, str] = {}
        for srow in scope_rows:
            if srow.status != "ok":
                degraded_map[srow.source] = srow.reason or srow.status
                label = re.sub(r"[^a-z0-9_.-]+", "_", srow.source.lower()).strip("_") or "unknown"
                if not re.fullmatch(health.NAME_PATTERN, label):
                    label = "unknown"
                if srow.status == "timeout":
                    reasons.add(f"source_timeout:{label}")
                elif srow.status == "busy":
                    reasons.add(f"source_busy:{label}")
                elif srow.status == "unavailable":
                    reasons.add(f"source_unavailable:{label}")
                elif srow.status == "skipped":
                    reasons.add(f"source_skipped:{label}")
                else:
                    reasons.add(f"source_error:{label}")
            elif srow.reason == "fallback_forced":
                label = re.sub(r"[^a-z0-9_.-]+", "_", srow.source.lower()).strip("_") or "unknown"
                reasons.add(f"source_fallback:{label}")
        if notes_fallback_used:
            reasons.add("source_fallback:notes")
        if self.embedder is None:
            reasons.add("semantic_unavailable")
        if meta_index_stale:
            reasons.add("meta_index_stale")
        if withheld_privacy > 0:
            reasons.add(f"withheld:privacy:{withheld_privacy}")
        if withheld_tenant > 0:
            reasons.add(f"withheld:tenant:{withheld_tenant}")
        if withheld_retired > 0:
            reasons.add(f"withheld:retired:{withheld_retired}")
        if withheld_other > 0:
            reasons.add(f"withheld:other:{withheld_other}")

        all_failed = (
            bool(scope_rows)
            and all(r.status != "ok" for r in scope_rows)
            and not final_results
        )
        # Multi-source recall never emits single-source ``fallback`` mode;
        # sub-source degradation stays ``degraded``.
        rh = health.derive(
            result_count=len(final_results),
            reasons=reasons,
            score_kind="rank",
            fallback=False,
            failed=all_failed,
            by_source=by_source,
        )

        payload: dict[str, Any] = {
            "ok": True,
            "query": query,
            "intent": intent,
            "since": since_iso,
            "limit": limit,
            "notice": DATA_NOTICE,
            "ontology": ontology_info,
            "sources": [r.source for r in scope_rows],
            "degraded": degraded_map,
            "results": final_results,
            "output_meta": {
                "own_session_excluded": own_session_excluded,
                "withheld": {
                    "privacy": withheld_privacy,
                    "tenant": withheld_tenant,
                    "retired": withheld_retired,
                    "other": withheld_other,
                },
            },
            "elapsed_ms": int((time.monotonic() - started_mono) * 1000),
            health.HEALTH_KEY: rh,
        }
        if intent == PROGRESS_INTENT:
            payload["events"] = progress_events[:5]
        return payload

    # --- (10)-(13) conversation_* + conversations_* -------------------------

    def _open_compat_share(self) -> tuple[str, Any]:
        if getattr(self, "_operator_init_rejected", False):
            raise ValueError("'operator' is reserved; cannot access shared conversations")
        caller = self.effective_caller_app()
        if not caller:
            raise ValueError("conversation tools need the calling app")
        if caller.strip().lower() == "operator":
            raise ValueError("'operator' is not permitted")
        return caller, self.runtime.conversation_share(caller)

    @staticmethod
    def _compat_app_agent_args(args: dict[str, Any]) -> tuple[str | None, str | None]:
        app_norm = _check_app_name(args.get("app"), "app")
        agent_norm = _check_app_name(args.get("agent"), "agent")
        if app_norm is not None and agent_norm is not None and app_norm != agent_norm:
            raise ValueError("app and agent name different apps; pass one")
        return app_norm, agent_norm

    def _compat_conversation_list(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share = self._open_compat_share()
        app_norm, agent_norm = self._compat_app_agent_args(args)
        raw_since = args.get("since")
        since_dt = _parse_iso_dt(raw_since, "since") if raw_since is not None else None
        limit = _check_int(args.get("limit", 20), "limit", default=20, minimum=1, maximum=50)
        offset = _check_int(args.get("offset", 0), "offset", default=0, minimum=0)
        out = dict(
            share.list_sessions(
                app=app_norm,
                agent=agent_norm,
                since=str(args["since"]).strip() if since_dt is not None else None,
                limit=limit,
                offset=offset,
            )
        )
        out["as_app"] = caller
        return out

    def _compat_conversation_search(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share = self._open_compat_share()
        app_norm, agent_norm = self._compat_app_agent_args(args)
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query:
            raise ValueError("query must be a string")
        raw_since = args.get("since")
        since_dt = _parse_iso_dt(raw_since, "since") if raw_since is not None else None
        limit = _check_int(args.get("limit", 10), "limit", default=10, minimum=1, maximum=50)
        offset = _check_int(args.get("offset", 0), "offset", default=0, minimum=0)

        extra: dict[str, Any] = {}
        for key in ("mode", "task_type", "outcome", "project", "component", "intent_like"):
            val = args.get(key)
            if val is not None and val != "":
                if not isinstance(val, str) or "\x00" in val:
                    raise ValueError(f"invalid {key}")
                extra[key] = val
        for key in ("windows", "window_turns", "max_bytes"):
            if args.get(key) is not None:
                extra[key] = _check_int(args[key], key, minimum=1)
        for key in ("archived_only", "with_archive_state"):
            if _flag(args, key, False):
                extra[key] = True

        out = dict(
            share.search(
                raw_query,
                app=app_norm,
                agent=agent_norm,
                since=str(args["since"]).strip() if since_dt is not None else None,
                limit=limit,
                offset=offset,
                **extra,
            )
        )
        # Defense-in-depth secondary redaction over returned snippets
        for row in out.get("results") or ():
            if isinstance(row, dict) and isinstance(row.get("snippet"), str):
                cleaned, withheld = safe_text(row["snippet"])
                if withheld:
                    row["snippet"] = cleaned
        out["as_app"] = caller
        return out

    def _compat_conversation_get(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share = self._open_compat_share()
        session_id = _check_session_id(args.get("session_id"), "session_id")
        app_norm = _check_app_name(args.get("app"), "app")
        start = _check_int(args.get("start", 0), "start", default=0, minimum=0)
        end = _check_int(args["end"], "end", minimum=start) if args.get("end") is not None else None
        max_bytes = _check_int(
            args.get("max_bytes", 16384), "max_bytes", default=16384, minimum=1
        )
        out = dict(
            share.get(
                session_id,
                app=app_norm,
                start=start,
                end=end,
                max_bytes=max_bytes,
            )
        )
        out["as_app"] = caller
        return out

    def _compat_conversation_handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share = self._open_compat_share()
        session_id = _check_session_id(args.get("session_id"), "session_id")
        app_norm = _check_app_name(args.get("app"), "app")
        for_app = _check_app_name(args.get("for_app"), "for_app")
        for_agent = _check_app_name(args.get("for_agent"), "for_agent")
        if for_app is not None and for_agent is not None and for_app != for_agent:
            raise ValueError("for_app and for_agent name different apps")
        target = for_agent if for_agent is not None else for_app
        max_bytes = _check_int(
            args.get("max_bytes", 16384), "max_bytes", default=16384, minimum=1
        )
        out = dict(
            share.handoff(
                session_id,
                app=app_norm,
                for_agent=target,
                max_bytes=max_bytes,
            )
        )
        out["as_app"] = caller
        if target is not None:
            out["for_app"] = target
        return out

    # --- (15) & (16) okf_propose + okf_status -------------------------------

    def _compat_okf_propose(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_bundle = args.get("bundle")
        bundle_rel, had_fleet = _check_safe_rel_path(raw_bundle, allow_fleet_prefix=False)
        del had_fleet
        reason = _check_no_dash_or_ctrl(args.get("reason"), "reason", reject_newlines=False)
        if len(reason) > 500:
            raise ValueError("reason too long")

        repository = self._repo()
        resolved_root = repository.root
        bundle_dir = resolved_root / bundle_rel
        if not _no_symlink_under_root(bundle_dir, resolved_root) or not bundle_dir.is_dir():
            raise ValueError("invalid bundle")

        # Walk bundle without following symlinks and hash all regular files deterministically.
        digest = hashlib.sha256()
        file_count = 0
        for dirpath, dirnames, filenames in os.walk(bundle_dir, followlinks=False):
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                sub = Path(dirpath) / dname
                if os.path.islink(sub):
                    raise ValueError("symlinks are not allowed inside bundle")
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if os.path.islink(fpath):
                    raise ValueError("symlinks are not allowed inside bundle")
                raw = _read_regular_file_nofollow(fpath, max_bytes=16 * 1024 * 1024)
                rel_member = fpath.relative_to(bundle_dir).as_posix()
                digest.update(rel_member.encode("utf-8") + b"\x00")
                digest.update(raw + b"\x00")
                file_count += 1
        if file_count == 0:
            raise ValueError("bundle is empty")

        validation = validate_okf_bundle(bundle_dir)
        if not validation.valid:
            raise ValueError("invalid OKF bundle")

        manifest: dict[str, Any] = {}
        manifest_path = bundle_dir / "manifest.json"
        if manifest_path.exists():
            try:
                raw_m = _read_regular_file_nofollow(
                    manifest_path, max_bytes=_MAX_PROPOSAL_JSON_BYTES
                )
                loaded_m = json.loads(raw_m.decode("utf-8"))
                if isinstance(loaded_m, dict):
                    manifest = loaded_m
            except (OSError, UnicodeDecodeError, ValueError):
                manifest = {}

        concept_count = int(manifest.get("concept_count") or validation.concept_count)
        generated_at = str(manifest.get("generated_at") or datetime.now(UTC).isoformat())
        created_at = datetime.now(UTC).isoformat()
        created_by = self.effective_caller_app() or "anonymous"
        approval_id = f"okf-{uuid.uuid4().hex[:12]}"
        bundle_sha256 = digest.hexdigest()

        record: dict[str, Any] = {
            "approval_id": approval_id,
            "status": "pending",
            "bundle_ref": bundle_rel,
            "bundle_sha256": bundle_sha256,
            "concept_count": concept_count,
            "generated_at": generated_at,
            "reason": reason,
            "created_at": created_at,
            "created_by": created_by,
            "requires_human_approval": True,
            "authority": False,
        }
        self._write_safe_json_record(
            resolved_root, ("_okf_proposals", approval_id), "proposal.json", record
        )
        return record

    def _compat_okf_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        repository = self._repo()
        resolved_root = repository.root
        buckets: dict[str, list[dict[str, Any]]] = {
            "pending": [],
            "approved": [],
            "rejected": [],
            "deployed": [],
        }

        queue_roots = [
            resolved_root / "_okf_proposals",
            resolved_root / "_candidates" / "okf",
        ]
        for qroot in queue_roots:
            if not qroot.exists() or not _no_symlink_under_root(qroot, resolved_root):
                continue
            try:
                entries = sorted(os.scandir(qroot), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                target_file: Path | None = None
                if entry.is_dir(follow_symlinks=False):
                    cand = qroot / entry.name / "proposal.json"
                    if cand.exists() and not cand.is_symlink():
                        target_file = cand
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".json"):
                    target_file = qroot / entry.name
                if target_file is None:
                    continue
                try:
                    raw = _open_regular_under_root(
                        target_file, resolved_root, max_bytes=_MAX_PROPOSAL_JSON_BYTES
                    )
                    loaded = json.loads(raw.decode("utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(loaded, Mapping):
                    continue
                status = str(loaded.get("status") or "pending").strip().lower()
                if status not in _VALID_OKF_STATUSES:
                    continue
                sanitized = self._sanitize_okf_record(loaded, status=status)
                buckets[status].append(sanitized)

        return buckets

    def _sanitize_okf_record(self, raw: Mapping[str, Any], *, status: str) -> dict[str, Any]:
        """Whitelist safe OKF proposal fields and strip any filesystem paths."""

        allowed_keys = (
            "approval_id",
            "status",
            "bundle_ref",
            "bundle_sha256",
            "concept_count",
            "generated_at",
            "reason",
            "created_at",
            "created_by",
            "decided_at",
            "decided_by",
            "requires_human_approval",
            "authority",
        )
        out: dict[str, Any] = {}
        for key in allowed_keys:
            if key not in raw:
                continue
            val = raw[key]
            if isinstance(val, str):
                if key == "bundle_ref":
                    val = val.strip().lstrip("/")
                    if ".." in val or "\\" in val:
                        val = Path(val).name
                elif _ABS_PATH_RE.search(val):
                    val = _sanitize_err(val, self.root)
            out[key] = val
        out["status"] = status
        out.setdefault("requires_human_approval", True)
        out.setdefault("authority", False)
        return out


__all__ = [
    "COMPAT_ONLY_TOOL_SCHEMAS",
    "FLEET_COMPAT_ENV",
    "SESSION_ID_ENV",
    "FleetCompatTools",
    "compat_clearance_is_valid",
    "parse_compat_clearance",
    "resolve_fleet_compat",
]
