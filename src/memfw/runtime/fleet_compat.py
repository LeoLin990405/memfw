"""Fleet-memory compatibility engine (``mcp-fleet-compat-v1``, S4) in L4 runtime.

Off by default. When activated (``explicit > MEMFW_MCP_FLEET_COMPAT > vault.yaml
mcp.fleet_compat > False``), exposes the 16 Fleet-compatible tools (plus the 4
plural conversation aliases = 20 handlers) while enforcing tightened privacy
clearance, first-``initialize`` caller locking, ``operator`` rejection,
path-traversal and symlink guards, no-existence-oracle ``not found`` errors,
``retrieval_health`` reporting, and non-authoritative candidate staging.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml

from memfw.conversations.store import DATA_NOTICE, check_id, safe_text
from memfw.core import parse_cache
from memfw.core.errors import IntegrityError, MemfwError
from memfw.core.markdown_parse import libyaml_safe
from memfw.core.models import (
    MEMORY_EVENT_KINDS,
    EventKind,
    MemoryDocument,
    fold_temporal_aliases,
)
from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.notes.index import (
    HEADING_RE,
    WIKILINK_RE,
    NoteHit,
    NoteParseError,
    NotesIndex,
    note_file_inside_root,
    split_frontmatter,
)
from memfw.notes.path_map import NotePathMap, clean_relative_note_path, exact_disk_file
from memfw.notes.retrieval import NotesRetriever, RetrievalConfig, query_coverage
from memfw.okf.export import validate_okf_bundle
from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    MALFORMED_CLEARANCE,
    PRIVACY_LEVELS,
    REMOTE_CLEARANCE,
    SENSITIVITY_KEY,
    ConfigFlagError,
    admits,
    bind_unified,
    config_flag,
    current_unified,
    is_looser,
    legacy_default,
    legacy_default_from_config,
    reset_unified,
    strictest,
    unified_read_level,
)
from memfw.ports.usage import validate_compat_app_name
from memfw.projection import (
    DEFAULT_LIFECYCLE_SOURCE,
    FLEET_PATH_PREFIX,
    Lifecycle,
    ProjectionError,
    fleet_paths,
    join_meta,
    parse_meta_index,
    stable_id,
)
from memfw.recall.boundary import HEAVY_SOURCES, TIERS, RecallBoundary
from memfw.recall.builtin import open_question_labels_for
from memfw.recall.kernel import SourceScope
from memfw.recall.policy import (
    GRANTABLE_PRIVACY,
    FilterPolicy,
    MemoryMeta,
    evaluate,
)
from memfw.related import RelatedIndex
from memfw.retrieval import health
from memfw.runtime.memories import vault_status
from memfw.runtime.notes_gateway_loader import (
    DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS,
    BoundedGatewayRunner,
    NotesGatewayState,
    PendingGatewayCall,
)
from memfw.runtime.recall_adapters import (
    FailedAdapter,
    LoadedAdapter,
    RecallAdapterError,
    _configured_source,
    load_adapters_isolated,
    parse_entries_isolated,
    public_config_token,
)
from memfw.runtime.recall_wiring import RecallConfigError, RecallWiring
from memfw.runtime.runtime import (
    _POINTER_RESERVED_NAMES,
    _sanitize_pointer_row,
    _start_pointer_adapter,
)
from memfw.runtime.usage import env_switch
from memfw.runtime.vault_yaml import (
    UniqueCSafeLoader,
    UniqueSafeLoader,
    VaultYamlReadError,
    VaultYamlSnapshot,
    read_vault_yaml,
)
from memfw.searchable import CHANGE_EVENT_KIND, PROGRESS_INTENT, is_change_event
from memfw.storage.transactions import bounded_lock_wait

FLEET_COMPAT_ENV = "MEMFW_MCP_FLEET_COMPAT"
FLEET_APP_ENV = "FLEET_MEMORY_APP"
SESSION_ID_ENV = "MEMFW_SESSION_ID"

DEFAULT_LEGACY_PATH_PREFIXES: tuple[str, ...] = (
    "fleet-memory/",
    "fleet-memory-legacy/",
)
_CANDIDATES_EXCLUDED_DIRS = frozenset({"approved", "rejected"})
DEFAULT_COMPAT_APP_ALIASES: dict[str, str] = {
    "claude-code": "claude",
    "claude-desktop": "claude",
    "claude-ai": "claude",
    "claude-cli": "claude",
    "claude code": "claude",
    "codex-cli": "codex",
    "openai-codex": "codex",
    "cursor-agent": "cursor",
    "cursor-app": "cursor-ide",
    "cursor-desktop": "cursor-ide",
    "kimi-cli": "kimi",
    "kimi-app": "kimi-desktop",
    "dsh": "deepseek",
    "deepseek-cli": "deepseek",
    "mmx": "minimax",
    "zcode": "glm",
    "zhipu": "glm",
    "step": "stepfun",
    "stepcode": "stepfun",
    "gemini-cli": "gemini",
    "agy": "antigravity",
    "antigravity-cli": "antigravity",
    "antigravity-ide": "antigravity",
    "jetski": "antigravity",
    "qwen-code": "qwen",
    "typeless-app": "typeless",
    "grok-cli": "grok",
    "opencode-cli": "opencode",
}

_APP_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_HISTORY_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ABS_PATH_RE = re.compile(
    r"(?:^|[\s'\"(=:])(?:(?:/|[A-Za-z]:\\)[^\s'\"]+|~[^\s'\"/\\]*[/\\][^\s'\"]*)"
)
_TILDE_REF_RE = re.compile(
    r"(?:^|[\s'\"(=:])~(?:[A-Za-z_][A-Za-z0-9._-]*)?(?:[/\\][^\s'\"]*)?(?=$|[\s'\",);:])"
)
_INTERNAL_ERR_MARKERS = (
    "sqlite",
    "file is not a database",
    "no such table",
    "no such column",
    "has no column named",
    "ambiguous column name",
    "unable to open database",
    "constraint failed",
    "readonly database",
    "database is locked",
    "database disk image",
    "database schema",
    "disk i/o error",
    "database or disk is full",
    "syntax error near",
    "fts5:",
    "malformed database",
    "like or glob",
    "pattern too complex",
    "traceback",
)
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")

_MAX_FM_LINES = 200
_MAX_MEMORY_FILE_BYTES = 2 * 1024 * 1024
_MAX_NOTE_HEADER_BYTES = 64 * 1024
_MAX_NOTE_EXPLORE_BYTES = 300 * 1024
_MAX_META_INDEX_BYTES = 32 * 1024 * 1024
_MAX_PROPOSAL_JSON_BYTES = 256 * 1024
_MAX_CONCEPT_BYTES = 256 * 1024
_MAX_BUNDLE_ENTRIES = 10_000
_MAX_TOTAL_BUNDLE_BYTES = 16 * 1024 * 1024
_MAX_BUNDLE_DEPTH = 64
_MAX_CANDIDATE_DIRS = 10_000

_VALID_COMPAT_CLEARANCE = frozenset({"public", "shared", "fleet", "local-private"})
_VALID_RECALL_INTENTS = frozenset({"fact", "decision", "progress", "knowledge", "any"})
_VALID_NOTES_SOURCES = frozenset({"auto", "qmd", "memfw", "local", "groove"})
_VALID_AUTO_SOURCES = frozenset({"memfw", "qmd", "local"})
_VAULT_CONFIG_READ_ERRORS = frozenset({"config_too_large", "config_unreadable"})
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
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_UNPARSABLE_SENTINEL = "unparsable"

# Test-only. Production leaves this as None. See set_fleet_path_open_hook.
_FLEET_PATH_OPEN_HOOK: Callable[[str], None] | None = None


def set_fleet_path_open_hook(hook: Callable[[str], None] | None) -> None:
    """Install a test-only hook between path components. Default is ``None``.

    Import ``memfw.runtime.fleet_compat.set_fleet_path_open_hook``. ``hook`` is
    called with the relative POSIX path of each directory component after that
    directory's descriptor is open and before the next component is opened.
    For ``a/b.md`` the argument is ``"a"``. The next open uses that descriptor,
    not a fresh lookup of the path, so replacing the directory with a symlink
    inside the hook does not change which directory is read. Pass ``None`` to
    clear the hook. Not used by product callers.
    """

    global _FLEET_PATH_OPEN_HOOK
    _FLEET_PATH_OPEN_HOOK = hook


def _read_some(fd: int, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = os.read(fd, count - len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


@contextmanager
def _regular_fd_under_root(path: Path, resolved_root: Path) -> Iterator[int]:
    """Yield a file descriptor opened one component at a time with ``O_NOFOLLOW``.

    Starts at ``resolved_root``. Each directory component uses
    ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW``. The last component uses
    ``O_RDONLY | O_NOFOLLOW``. The full path string is not opened. Every
    descriptor is closed on the way out, including when opening fails.
    """

    try:
        relative = path.relative_to(resolved_root)
    except ValueError as exc:
        raise FileNotFoundError("not found") from exc
    parts = relative.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise FileNotFoundError("not found")
    opened: list[int] = []
    try:
        root_fd = os.open(os.fspath(resolved_root), os.O_RDONLY | os.O_DIRECTORY)
        opened.append(root_fd)
        current = root_fd
        file_fd = -1
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            flags = _FILE_OPEN_FLAGS if last else _DIR_OPEN_FLAGS
            try:
                nxt = os.open(part, flags, dir_fd=current)
            except OSError as exc:
                raise FileNotFoundError("not found") from exc
            opened.append(nxt)
            if last:
                file_fd = nxt
                break
            hook = _FLEET_PATH_OPEN_HOOK
            if hook is not None:
                hook("/".join(parts[: index + 1]))
            current = nxt
        if file_fd < 0:
            raise FileNotFoundError("not found")
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError("not found")
        yield file_fd
    finally:
        for fd in reversed(opened):
            try:
                os.close(fd)
            except OSError:
                pass


_HOSTILE_READ_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    UnicodeDecodeError,
    RecursionError,
    yaml.YAMLError,
)


# ---------------------------------------------------------------------------
# Configuration, clearance & caller app helpers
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


def load_compat_app_aliases(
    root: Path,
    *,
    snapshot: VaultYamlSnapshot | None = None,
) -> dict[str, str]:
    """Return built-in public client aliases merged with safe ``mcp.app_aliases``."""

    merged = dict(DEFAULT_COMPAT_APP_ALIASES)
    mcp = _read_mcp_config(root) if snapshot is None else snapshot.mcp
    raw_aliases = mcp.get("app_aliases")
    if not isinstance(raw_aliases, Mapping):
        return merged
    for raw_key, raw_target in raw_aliases.items():
        if not isinstance(raw_key, str) or not isinstance(raw_target, str):
            continue
        if (
            "\x00" in raw_key
            or _CTRL_CHARS_RE.search(raw_key)
            or ".." in raw_key
            or "/" in raw_key
            or "\\" in raw_key
        ):
            continue
        if (
            "\x00" in raw_target
            or _CTRL_CHARS_RE.search(raw_target)
            or ".." in raw_target
            or "/" in raw_target
            or "\\" in raw_target
        ):
            continue
        key = raw_key.strip().lower()
        target = raw_target.strip().lower()
        if not key or key.startswith("-") or key == "operator":
            continue
        if (
            not target
            or target.startswith("-")
            or target == "operator"
            or not _APP_RE.fullmatch(target)
        ):
            continue
        merged[key] = target
    return merged


def normalize_compat_app_name(
    app: str,
    *,
    aliases: Mapping[str, str] | None = None,
    root: Path | None = None,
) -> str:
    """Validate and alias-normalize a Fleet compat caller app name.

    Rejects ``operator`` before and after alias lookup so aliases can never
    escalate to or bypass ``operator``.
    """

    if not isinstance(app, str):
        raise ValueError("caller app must be a string")
    if "\x00" in app or _CTRL_CHARS_RE.search(app) or ".." in app or "/" in app or "\\" in app:
        raise ValueError("invalid caller app")
    norm = app.strip().lower()
    if not norm:
        return ""
    if norm.startswith("-") or norm == "operator":
        raise ValueError("'operator' and dash-prefixed names are rejected for caller app")
    alias_map: Mapping[str, str]
    if aliases is not None:
        alias_map = aliases
    elif root is not None:
        alias_map = load_compat_app_aliases(root)
    else:
        alias_map = DEFAULT_COMPAT_APP_ALIASES
    mapped = alias_map.get(norm, norm)
    if (
        not isinstance(mapped, str)
        or mapped.startswith("-")
        or mapped == "operator"
        or not _APP_RE.fullmatch(mapped)
    ):
        raise ValueError("invalid caller app")
    return mapped


def resolve_compat_startup_app(
    explicit: str | None,
    root: Path,
    environ: Mapping[str, str] | None = None,
    *,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """Resolve startup caller app: ``explicit > MEMFW_APP > FLEET_MEMORY_APP`` with aliases."""

    env = os.environ if environ is None else environ
    if explicit is not None:
        raw = explicit
    else:
        memfw_app = env.get("MEMFW_APP", "")
        raw = memfw_app if memfw_app.strip() else env.get(FLEET_APP_ENV, "")
    return normalize_compat_app_name(raw, aliases=aliases, root=root)


def load_compat_legacy_path_prefixes(
    root: Path,
    *,
    vault_yaml: VaultYamlSnapshot | None = None,
) -> tuple[str, ...]:
    """Return default legacy collection prefixes merged with ``mcp.legacy_path_prefixes``."""

    prefixes: set[str] = set(DEFAULT_LEGACY_PATH_PREFIXES)
    mcp_config = _read_mcp_config(root) if vault_yaml is None else vault_yaml.mcp
    raw_prefixes = mcp_config.get("legacy_path_prefixes")
    if not isinstance(raw_prefixes, (list, tuple)):
        return tuple(sorted(prefixes, key=lambda p: (-len(p), p)))
    for item in raw_prefixes:
        if not isinstance(item, str) or "\x00" in item or _CTRL_CHARS_RE.search(item):
            continue
        trimmed = item.strip().rstrip("/")
        if not trimmed or trimmed == "memories":
            continue
        try:
            cleaned, _ = _check_safe_rel_path(trimmed, allow_fleet_prefix=False)
        except ValueError:
            continue
        if cleaned and cleaned != "memories":
            prefixes.add(f"{cleaned}/")
    return tuple(sorted(prefixes, key=lambda p: (-len(p), p)))


def _read_vault_yaml_safe(
    root: Path,
    snapshot: VaultYamlSnapshot | None = None,
) -> dict[str, Any]:
    """Read a configuration mapping, preserving the fixed read diagnostic."""

    snapshot = read_vault_yaml(root) if snapshot is None else snapshot
    return snapshot.checked_config() or {}


def _read_mcp_config(root: Path) -> Mapping[str, Any]:
    return read_vault_yaml(root).mcp


def fleet_compat_override(
    explicit: bool | None,
    environ: Mapping[str, str] | None = None,
) -> bool | None:
    """Return the command-line or environment setting ahead of vault configuration."""

    if explicit is not None:
        return bool(explicit)
    return env_switch(os.environ if environ is None else environ, FLEET_COMPAT_ENV)


def resolve_fleet_compat(
    explicit: bool | None,
    root: Path,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Resolve ``fleet_compat`` using ``explicit > MEMFW_MCP_FLEET_COMPAT > vault.yaml > False``."""

    override = fleet_compat_override(explicit, environ)
    if override is not None:
        return override
    return _read_mcp_config(root).get("fleet_compat") is True


# ---------------------------------------------------------------------------
# Input validation & path/error sanitization helpers
# ---------------------------------------------------------------------------


def _flag(arguments: Mapping[str, Any], key: str, default: bool) -> bool:
    value = arguments.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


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


_COMPAT_APP_ARG_KEYS: tuple[tuple[str, bool], ...] = (
    ("app", False),
    ("agent", False),
    ("for_app", False),
    ("for_agent", False),
    ("as_app", True),
)


def validate_compat_tool_app_args(args: Mapping[str, Any]) -> None:
    """Reject ``operator`` and malformed app/agent/for_app/for_agent/as_app arguments."""

    for key, required in _COMPAT_APP_ARG_KEYS:
        if key in args and args[key] is not None:
            _check_app_name(args[key], key, required=required)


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


def _check_clamped_limit(val: Any, *, default: int = 10, maximum: int = 50) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError("limit must be an integer")
    if val <= 0:
        raise ValueError("limit must be >= 1")
    return max(1, min(val, maximum))


def _check_optional_str(val: Any, field: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str) or "\x00" in val:
        raise ValueError(f"{field} must be a string")
    return val


def _check_optional_finite_number(val: Any, field: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        num = float(val)
    except OverflowError as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field} must be a finite number")
    return num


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


def _parse_strict_iso_dt(val: Any) -> tuple[datetime | None, bool]:
    """Parse an optional timestamp strictly, distinguishing absent vs unparsable.

    Returns ``(parsed_utc_dt, is_unparsable)``. Absent (``None`` or blank
    string) returns ``(None, False)``. Non-empty unparsable values (including
    ``bool`` or non-ISO strings/numbers) return ``(None, True)``.
    """

    if val is None:
        return None, False
    if isinstance(val, bool):
        return None, True
    if isinstance(val, datetime):
        parsed = val
    elif isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=UTC), False
    elif isinstance(val, str):
        text = val.strip()
        if not text:
            return None, False
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None, True
    else:
        return None, True
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC), False


def _optional_iso_dt(val: Any) -> datetime | None:
    parsed, _bad = _parse_strict_iso_dt(val)
    return parsed


def _sanitize_err(msg: str, *roots: Path, exc: BaseException | None = None) -> str:
    """Strip root paths, SQLite internals, tracebacks, and internal paths from an error."""

    if exc is not None and isinstance(exc, sqlite3.Error):
        sys.stderr.write(f"memfw compat MCP sqlite error: {exc}\n")
        sys.stderr.flush()
        return "internal error"
    text = str(msg or "").strip()
    if not text:
        return "internal error"
    if "Traceback (most recent call last)" in text or "traceback" in text.lower():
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
    has_tilde = bool(_TILDE_REF_RE.search(sanitized))
    if sanitized != first_line or _ABS_PATH_RE.search(sanitized) or has_tilde:
        sys.stderr.write(f"memfw compat MCP sanitized: {first_line}\n")
        sys.stderr.flush()
    if _ABS_PATH_RE.search(sanitized) or has_tilde:
        return "internal error"
    lowered = sanitized.lower()
    if any(marker in lowered for marker in _INTERNAL_ERR_MARKERS):
        return "internal error"
    return sanitized or "internal error"


def _root_path_strings(*roots: Path) -> tuple[str, ...]:
    """Return distinct non-trivial filesystem path strings for ``roots``."""

    bases: set[str] = set()
    for root in roots:
        for cand in (root, root.expanduser()):
            cand_str = str(cand)
            if cand.is_absolute() or (len(cand_str) > 1 and ("/" in cand_str or "\\" in cand_str)):
                bases.add(cand_str)
            try:
                bases.add(str(cand.resolve()))
            except OSError:
                pass
    return tuple(sorted((b for b in bases if b and b not in ("/", ".")), key=len, reverse=True))


def _is_unsafe_meta_str(text: str, root_bases: Sequence[str]) -> bool:
    """True when ``text`` contains NUL, filesystem paths, ``~`` home refs, or root paths."""

    if "\x00" in text:
        return True
    trimmed = text.strip()
    if (
        trimmed.startswith(("/", "~", "\\"))
        or _DRIVE_RE.match(trimmed)
        or _ABS_PATH_RE.search(text)
        or _TILDE_REF_RE.search(text)
    ):
        return True
    return any(base in text for base in root_bases)


def _sanitize_meta_index_value(val: Any, *roots: Path, depth: int = 0) -> Any:
    """Recursively scrub paths, ``~`` home refs, NUL bytes, and root paths from meta-index."""

    if depth > 16:
        return "redacted"
    root_bases = _root_path_strings(*roots)
    if isinstance(val, str):
        return "redacted" if _is_unsafe_meta_str(val, root_bases) else val
    if isinstance(val, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in val.items():
            key_str = str(k)
            if _is_unsafe_meta_str(key_str, root_bases):
                continue
            cleaned[key_str] = _sanitize_meta_index_value(v, *roots, depth=depth + 1)
        return cleaned
    if isinstance(val, (list, tuple)):
        return [_sanitize_meta_index_value(item, *roots, depth=depth + 1) for item in val]
    if val is None or isinstance(val, (bool, int, float)):
        return val
    return "redacted"


def _check_safe_rel_path(raw: Any, *, allow_fleet_prefix: bool = False) -> tuple[str, bool]:
    """Validate relative path (no leading ``-``, ``/``, ``\\``, ``..``, ``~``, drive, ctrl)."""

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
    """Read ``path`` under ``resolved_root`` without following any symlink component."""

    with _regular_fd_under_root(path, resolved_root) as fd:
        info = os.fstat(fd)
        if info.st_size > max_bytes:
            raise ValueError("file exceeds maximum size")
        data = _read_some(fd, max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("file exceeds maximum size")
    return data


# ---------------------------------------------------------------------------
# Live frontmatter, compat privacy (``fleet`` == ``shared``) & memory helpers
# ---------------------------------------------------------------------------


class _UnreadableHistory:
    """Newest history object exists and its frontmatter cannot be read."""


_UNREADABLE_HISTORY = _UnreadableHistory()
_MEMORY_UNIFIED_TOOLS = frozenset({"memory_search", "memory_explore", "memory_get", "recall"})
_NOTES_BASELINE_TOOLS = frozenset({"notes_search", "notes_explore"})


def _bind_notes_baseline(method: Callable[..., Any]) -> Callable[..., Any]:
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        token = bind_unified(False)
        try:
            return method(self, *args, **kwargs)
        finally:
            reset_unified(token)

    return wrapped


def _request_unified(engine: FleetCompatEngine) -> bool:
    """Vault privacy switch for one Fleet request. Unreadable config stays on.

    This does not accept a ``vault_yaml_snapshot``. The handler accepts that
    snapshot once; a second accept would mix two generations in one request.
    """

    try:
        return engine._repo().privacy_missing_unified()
    except ConfigFlagError:
        raise
    except (MemfwError, OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return True


def _compat_privacy_level(
    privacy: Any,
    tags: Iterable[Any] = (),
    *,
    present: bool | None = None,
    legacy: str = LEGACY_PRIVACY_FALLBACK,
    sensitivity: Any = None,
) -> str:
    """Compat privacy level: ``fleet`` maps to ``shared``; unrecognised stays ``unknown``."""

    mapped_privacy = (
        "shared" if isinstance(privacy, str) and privacy.strip().lower() == "fleet" else privacy
    )
    if isinstance(tags, str):
        norm_tags: Iterable[Any] = [item.strip() for item in tags.split(",") if item.strip()]
    elif isinstance(tags, Iterable) and not isinstance(tags, (bytes, bytearray, Mapping)):
        norm_tags = tags
    else:
        norm_tags = ()
    unified = current_unified()
    try:
        from memfw.core.catalog_admit import contract_privacy_band
    except ImportError:
        return str(
            unified_read_level(
                mapped_privacy,
                norm_tags,
                present=present,
                legacy=legacy,
                sensitivity=sensitivity,
                unified=unified,
            )
        )
    return contract_privacy_band(
        mapped_privacy,
        norm_tags,
        legacy_privacy=legacy,
        sensitivity=sensitivity,
        present=present,
        unified=unified,
    )


def _fm_privacy_level(metadata: Mapping[str, Any], legacy_privacy: str) -> str:
    """Compat privacy level for a parsed Markdown frontmatter mapping."""

    return _compat_privacy_level(
        metadata.get("privacy"),
        metadata.get("tags") or (),
        present=None,
        legacy=legacy_privacy,
        sensitivity=metadata.get(SENSITIVITY_KEY),
    )


def _history_content_hash(path: Path) -> str | None:
    name = path.name
    if name.endswith(".meta.json"):
        stem = name[: -len(".meta.json")]
    elif name.endswith(".md"):
        stem = name[:-3]
    else:
        return None
    return stem if _HISTORY_HASH_RE.fullmatch(stem) else None


def _history_base_hash(path: Path) -> str | None:
    if not path.name.endswith(".meta.json"):
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    base = payload.get("base_hash")
    if isinstance(base, str) and _HISTORY_HASH_RE.fullmatch(base):
        return base
    return None


def _event_version_hashes(root: Path, memory_id: str) -> list[str] | None:
    """Oldest-to-newest ``after_hash`` values, or ``None`` when the log cannot be read."""

    try:
        events = Repository(root).events()
    except (MemfwError, OSError, ValueError, TypeError, IntegrityError):
        return None
    hashes: list[str] = []
    for event in events:
        if event.memory_id != memory_id or event.kind not in MEMORY_EVENT_KINDS:
            continue
        after = event.after_hash
        if event.kind in {EventKind.DELETE, EventKind.EXTERNAL_DELETE}:
            hashes.clear()
            continue
        if isinstance(after, str) and _HISTORY_HASH_RE.fullmatch(after):
            hashes.append(after)
    return hashes


def _base_hash_tip(paths_by_hash: dict[str, list[Path]]) -> str | None:
    parents: set[str] = set()
    for digest, paths in paths_by_hash.items():
        for path in paths:
            base = _history_base_hash(path)
            if base is not None and base in paths_by_hash and base != digest:
                parents.add(base)
    tips = [digest for digest in paths_by_hash if digest not in parents]
    if len(tips) == 1:
        return tips[0]
    return None


def _mapping_from_frontmatter_document(raw: str) -> dict[str, Any]:
    """Parse one frontmatter document. A fenced string is not one YAML document."""

    text = raw.replace("\r\n", "\n")
    if not text.endswith("\n"):
        text += "\n"
    stripped = text.lstrip("\n")
    if stripped.startswith("---") or any(line.strip() == "---" for line in text.split("\n")):
        metadata, _body = _parse_live_memory_markdown(stripped)
        return metadata
    loaded = yaml.load(text, Loader=UniqueSafeLoader)
    if not isinstance(loaded, dict):
        raise ValueError("frontmatter must be a mapping")
    return dict(loaded)


def _history_frontmatter(root: Path, memory_id: str) -> dict[str, Any] | None | _UnreadableHistory:
    """Frontmatter of the newest history version.

    ``None`` means there is no history object. ``_UNREADABLE_HISTORY`` means the
    newest object is missing or did not parse; callers must not use an older
    copy or the index. Order is the event ``after_hash`` chain, else ``base_hash``.
    """

    if not _MEM_ID_RE.fullmatch(memory_id):
        return None
    directory = root / ".history" / memory_id
    try:
        if directory.is_symlink() or not directory.is_dir():
            return None
        paths_by_hash: dict[str, list[Path]] = {}
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            digest = _history_content_hash(path)
            if digest is None:
                continue
            paths_by_hash.setdefault(digest, []).append(path)
    except OSError:
        return None
    if not paths_by_hash:
        return None
    chosen: str | None = None
    chain = _event_version_hashes(root, memory_id)
    if chain:
        newest = chain[-1]
        if newest not in paths_by_hash:
            return _UNREADABLE_HISTORY
        chosen = newest
    if chosen is None:
        chosen = _base_hash_tip(paths_by_hash)
    if chosen is None:
        return _UNREADABLE_HISTORY
    ordered = sorted(
        paths_by_hash[chosen],
        key=lambda item: (item.name.endswith(".meta.json"), item.name),
    )
    for path in ordered:
        parsed = _frontmatter_file(path)
        if parsed is not None:
            return parsed
    return _UNREADABLE_HISTORY


def _frontmatter_file(path: Path) -> dict[str, Any] | None:
    """Frontmatter of one history ``*.md`` or ``*.meta.json``. Unreadable → ``None``."""

    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".md":
            metadata, _body = _parse_live_memory_markdown(text)
            return metadata
        if not path.name.endswith(".meta.json"):
            return None
        payload = json.loads(text)
        if not isinstance(payload, dict):
            return None
        version = payload.get("schema_version")
        stored = payload.get("metadata")
        raw = payload.get("frontmatter")
        if version == 2 or (version != 3 and isinstance(stored, dict) and not isinstance(raw, str)):
            return dict(stored) if isinstance(stored, dict) else None
        if isinstance(raw, str) and raw.strip():
            return _mapping_from_frontmatter_document(raw)
        if isinstance(stored, dict):
            return dict(stored)
        return None
    except (OSError, UnicodeError, ValueError, yaml.YAMLError, json.JSONDecodeError):
        return None


def _indexed_frontmatter(root: Path, memory_id: str) -> dict[str, Any] | None:
    """Frontmatter last stored by the hybrid index. The section text is not read."""

    if not _MEM_ID_RE.fullmatch(memory_id):
        return None
    database = root / ".memory-hybrid.sqlite"
    try:
        if database.is_symlink() or not database.is_file():
            return None
        uri = database.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            row = connection.execute(
                "SELECT frontmatter FROM notes WHERE path = ?",
                (f"{memory_id}.md",),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if row is None or not isinstance(row[0], str):
        return None
    try:
        loaded = json.loads(row[0])
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _stamp_recovered_privacy(row: dict[str, Any], level: str) -> None:
    """Label a kept disappeared hit no wider than the level recovered for it.

    A missing block is created at that level. An existing ``public`` / ``none``
    label on a ``shared`` hit is tightened. A stricter label is left alone.
    """

    okf = row.get("okf")
    if not isinstance(okf, dict):
        row["okf"] = _okf_block({}, None, effective_lifecycle="active", privacy_level=level)
        return
    current = okf.get("privacy")
    label = "public" if current == "none" else current
    if not isinstance(label, str) or is_looser(label, level):
        replaced = dict(okf)
        replaced["privacy"] = level
        row["okf"] = replaced


def _disappeared_privacy_level(root: Path, memory_id: str, legacy_privacy: str) -> str:
    """Privacy of a memory whose live file is gone.

    The newest history version wins. A missing or unparsable newest version is
    ``local-private`` and does not fall through to an older copy or the index.
    No history object at all may still use the index. Nothing readable is
    ``local-private``.
    """

    metadata = _history_frontmatter(root, memory_id)
    if metadata is _UNREADABLE_HISTORY:
        return "local-private"
    if metadata is None:
        metadata = _indexed_frontmatter(root, memory_id)
    if not isinstance(metadata, dict):
        return "local-private"
    token = bind_unified(True)
    try:
        return _fm_privacy_level(metadata, legacy_privacy)
    finally:
        reset_unified(token)


def _strict_block_mapping_with(fm_text: str, loader: Any) -> Any:
    for token in yaml.scan(fm_text, Loader=loader):
        if isinstance(token, (yaml.AliasToken, yaml.AnchorToken)):
            raise ValueError("YAML aliases/anchors are not allowed")
    node = yaml.compose(fm_text, Loader=loader)
    if node is None:
        return {}
    if not isinstance(node, yaml.MappingNode) or node.flow_style:
        raise ValueError("frontmatter must be a block YAML mapping")
    return yaml.load(fm_text, Loader=loader)  # noqa: S506 - SafeLoader based


def _strict_block_mapping(fm_text: str) -> Any:
    """Scan, compose and load ``fm_text``: libyaml first, the Python loader as referee.

    Any exception on the libyaml path re-runs the whole check with the
    pure-Python ``UniqueSafeLoader``, whose value or exception stands, so the
    accepted inputs and every error text are the Python loader's. Text that
    ``libyaml_safe`` refuses (libyaml accepts some of it that PyYAML does not)
    goes straight to Python.
    """

    if UniqueCSafeLoader is not None and libyaml_safe(fm_text):
        try:
            return _strict_block_mapping_with(fm_text, UniqueCSafeLoader)
        except Exception:  # noqa: BLE001 - the Python loader below decides
            pass
    return _strict_block_mapping_with(fm_text, UniqueSafeLoader)


def _parse_live_memory_markdown(
    text: str, *, max_fm_lines: int = _MAX_FM_LINES
) -> tuple[dict[str, Any], str]:
    """Parse live memory Markdown with strict frontmatter rules."""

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
        parsed: Any = _strict_block_mapping(fm_text)
    else:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ValueError("frontmatter must be a mapping")
    body = "\n".join(lines[closing_idx + 1 :]).lstrip("\n")
    if body.endswith("\n"):
        body = body[:-1]
    return dict(parsed), body


def _read_live_memory_cached(
    cache: parse_cache.MemoryParseCache,
    path: Path,
    resolved_root: Path,
) -> tuple[str, dict[str, Any], str]:
    """``_open_regular_under_root`` + decode + parse, keyed by the file signature.

    The same descriptor (opened one component at a time with ``O_NOFOLLOW``)
    gives the signature and, on a miss, the bytes; every check and every error
    is the uncached path's own. Only a successful parse is stored.
    """

    key = (os.fspath(path), "live")
    with _regular_fd_under_root(path, resolved_root) as fd:
        info = os.fstat(fd)
        if info.st_size > _MAX_MEMORY_FILE_BYTES:
            raise ValueError("file exceeds maximum size")
        signature = parse_cache.file_signature(info)
        cached = cache.live_lookup(key, signature)
        if cached is not None:
            return cached
        data = _read_some(fd, _MAX_MEMORY_FILE_BYTES + 1)
    if len(data) > _MAX_MEMORY_FILE_BYTES:
        raise ValueError("file exceeds maximum size")
    raw_text = data.decode("utf-8")
    fm_raw, body = _parse_live_memory_markdown(raw_text)
    cache.live_store(key, signature, raw_text, fm_raw, body)
    return raw_text, fm_raw, body


@dataclass(frozen=True, slots=True)
class _LiveMemory:
    memory_id: str
    rel_path: str
    raw_text: str
    frontmatter: dict[str, Any]
    body: str
    privacy_level: str
    raw_valid_until: Any = None


def _inspect_live_memory_file(
    path: Path,
    resolved_root: Path,
    *,
    legacy_privacy: str,
    expected_id: str | None = None,
) -> _LiveMemory:
    """Strictly read and validate one memory file under ``resolved_root/memories``."""

    try:
        cache = parse_cache.for_root(resolved_root)
        if cache is not None:
            raw_text, fm_raw, body = _read_live_memory_cached(cache, path, resolved_root)
        else:
            raw_bytes = _open_regular_under_root(
                path,
                resolved_root,
                max_bytes=_MAX_MEMORY_FILE_BYTES,
            )
            raw_text = raw_bytes.decode("utf-8")
            fm_raw, body = _parse_live_memory_markdown(raw_text)
        raw_valid_until = fm_raw.get("valid_until")
        fm = fold_temporal_aliases(fm_raw, strict=False)
        raw_id = fm.get("id")
        mem_id = str(raw_id) if raw_id not in (None, "") else path.stem
        if expected_id is not None and mem_id != expected_id:
            raise FileNotFoundError("not found")
        if not _MEM_ID_RE.fullmatch(mem_id):
            raise FileNotFoundError("not found")
        level = _fm_privacy_level(fm, legacy_privacy)
        rel_path = path.relative_to(resolved_root).as_posix()
    except _HOSTILE_READ_ERRORS as exc:
        raise FileNotFoundError("not found") from exc
    return _LiveMemory(
        memory_id=mem_id,
        rel_path=rel_path,
        raw_text=raw_text,
        frontmatter=fm,
        body=body,
        privacy_level=level,
        raw_valid_until=raw_valid_until,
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
    except FileNotFoundError as exc:
        if not _is_enoent_error(exc):
            raise
    except _HOSTILE_READ_ERRORS as exc:
        raise FileNotFoundError("not found") from exc
    try:
        entries = sorted(os.scandir(memories_dir), key=lambda e: e.name)
    except OSError:
        return None
    for entry in entries:
        try:
            if (
                not entry.name.endswith(".md")
                or entry.is_symlink()
                or not entry.is_file(follow_symlinks=False)
            ):
                continue
            loaded = _inspect_live_memory_file(
                memories_dir / entry.name,
                resolved_root,
                legacy_privacy=legacy_privacy,
                expected_id=entry.name[:-3],
            )
            tags = loaded.frontmatter.get("tags") or []
            if isinstance(tags, list) and target_tag in [str(t) for t in tags]:
                return loaded
        except _HOSTILE_READ_ERRORS:
            continue
    return None


def _is_enoent_error(exc: BaseException) -> bool:
    """True when ``exc`` or any chained ``__cause__`` is an ``ENOENT`` OS error."""

    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if getattr(cur, "errno", None) == errno.ENOENT:
            return True
        cur = cur.__cause__
    return False


def _filename_dash_underscore_variants(rel: str) -> tuple[str, ...]:
    """Return safe ``-`` <-> ``_`` filename fallback variants for ``rel``."""

    parts = rel.split("/")
    fname = parts[-1]
    if not fname or fname.startswith("-"):
        return ()
    parent = "/".join(parts[:-1])
    raw_names = (
        fname.replace("-", "_"),
        fname.replace("_", "-"),
        fname.translate(str.maketrans("-_", "_-")),
    )
    variants: list[str] = []
    seen: set[str] = {fname}
    for cand_name in raw_names:
        if not cand_name or cand_name.startswith("-") or cand_name in seen:
            continue
        seen.add(cand_name)
        joined = f"{parent}/{cand_name}" if parent else cand_name
        try:
            safe_joined, _ = _check_safe_rel_path(joined, allow_fleet_prefix=False)
        except ValueError:
            continue
        variants.append(safe_joined)
    return tuple(variants)


def _resolve_single_memory_candidate(
    cleaned: str,
    *,
    had_fleet: bool,
    resolved_root: Path,
    legacy_privacy: str,
) -> _LiveMemory | None:
    """Resolve one validated relative path without weakening ``O_NOFOLLOW`` or hostile checks."""

    if had_fleet:
        return _find_memory_by_fleet_path(resolved_root, cleaned, legacy_privacy)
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
        try:
            return _inspect_live_memory_file(
                memories_dir / f"{mem_id}.md",
                resolved_root,
                legacy_privacy=legacy_privacy,
                expected_id=mem_id,
            )
        except FileNotFoundError as exc:
            if not _is_enoent_error(exc):
                raise
    return _find_memory_by_fleet_path(resolved_root, cleaned, legacy_privacy)


def _resolve_memory_by_path(
    raw_path: Any,
    resolved_root: Path,
    *,
    legacy_privacy: str,
    legacy_prefixes: Sequence[str] | None = None,
) -> _LiveMemory:
    """Resolve ``memories/<id>.md``, ``<id>.md``, ``fleet_path:<rel>``, or ``<rel>``.

    Supports stripping configurable legacy collection prefixes (default
    ``fleet-memory/`` and ``fleet-memory-legacy/``) and ``-`` <-> ``_`` filename
    fallback on genuine ``ENOENT`` miss only. Never weakens ``O_NOFOLLOW``,
    traversal rejection, hostile frontmatter rejection, or no-existence-oracle
    ``not found`` errors.
    """

    try:
        cleaned, had_fleet = _check_safe_rel_path(raw_path, allow_fleet_prefix=True)
    except ValueError as exc:
        raise FileNotFoundError("not found") from exc

    effective_prefixes = (
        DEFAULT_LEGACY_PATH_PREFIXES
        if legacy_prefixes is None
        else tuple(sorted(set(legacy_prefixes), key=lambda p: (-len(p), p)))
    )
    bases: list[tuple[str, bool]] = [(cleaned, had_fleet)]
    for prefix in effective_prefixes:
        if prefix and cleaned.startswith(prefix):
            remainder = cleaned[len(prefix) :]
            if not remainder:
                raise FileNotFoundError("not found")
            try:
                stripped, _ = _check_safe_rel_path(remainder, allow_fleet_prefix=False)
            except ValueError as exc:
                raise FileNotFoundError("not found") from exc
            if stripped and (stripped, had_fleet) not in bases:
                bases.append((stripped, had_fleet))

    # 1) Exact match pass (raw, then prefix-stripped)
    for base, is_fleet in bases:
        found = _resolve_single_memory_candidate(
            base,
            had_fleet=is_fleet,
            resolved_root=resolved_root,
            legacy_privacy=legacy_privacy,
        )
        if found is not None:
            return found

    # 2) Filename `-` <-> `_` fallback pass on genuine miss only
    for base, is_fleet in bases:
        for variant in _filename_dash_underscore_variants(base):
            found = _resolve_single_memory_candidate(
                variant,
                had_fleet=is_fleet,
                resolved_root=resolved_root,
                legacy_privacy=legacy_privacy,
            )
            if found is not None:
                return found

    raise FileNotFoundError("not found")


def _meta_item_for(
    memory_id: str,
    tags: Sequence[str],
    lifecycle: Lifecycle | None,
) -> tuple[Mapping[str, Any] | None, bool]:
    """Return ``(meta_item, join_failed)`` when ``tags`` carry ``fleet_path:``."""

    if lifecycle is None or not fleet_paths(tags):
        return None, False
    if lifecycle.meta is None and not lifecycle.unreadable:
        return None, False
    if lifecycle.unreadable or lifecycle.meta is None:
        return None, True
    joined = join_meta(memory_id, list(tags), lifecycle.meta)
    if joined.status != "ok" or joined.item is None:
        return None, True
    return joined.item, False


def _meta_privacy_admitted(
    base_privacy: str,
    meta_item: Mapping[str, Any] | None,
    clearance: frozenset[str],
    legacy_privacy: str,
) -> tuple[bool, str]:
    """Compute effective privacy with ``meta_item`` override and check ``clearance``."""

    eff_privacy = base_privacy
    if meta_item is not None and "privacy" in meta_item and meta_item.get("privacy") is not None:
        meta_priv = _compat_privacy_level(
            meta_item.get("privacy"), (), present=True, legacy=legacy_privacy
        )
        eff_privacy = str(strictest([eff_privacy, meta_priv]))
    return bool(admits(clearance, eff_privacy)), eff_privacy


def _strongest_lifecycle_value(lifecycles: Sequence[str]) -> str | None:
    if not lifecycles:
        return None

    def _rank(val: str) -> int:
        norm = val.strip().lower()
        if norm == "retired":
            return 3
        if norm == "superseded":
            return 2
        if norm not in ("", "active"):
            return 1
        return 0

    return max(lifecycles, key=_rank)


def _extract_lifecycles(
    fm: Mapping[str, Any],
    meta_item: Mapping[str, Any] | None,
) -> tuple[str, str | None]:
    """Compute ``(effective_lifecycle, superseded_by)`` from frontmatter and meta-index."""

    raw_tags = fm.get("tags") or []
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    lifecycles: list[str] = []
    for tag in tags:
        if tag.lower().startswith("lifecycle:"):
            val = tag.split(":", 1)[1].strip().lower()
            if val:
                lifecycles.append(val)
    raw_fm_lc = fm.get("lifecycle")
    if isinstance(raw_fm_lc, str) and raw_fm_lc.strip():
        lifecycles.append(raw_fm_lc.strip().lower())
    elif raw_fm_lc is not None and not isinstance(raw_fm_lc, str):
        lifecycles.append(_UNPARSABLE_SENTINEL)

    if meta_item is not None:
        meta_lc = meta_item.get("lifecycle")
        if isinstance(meta_lc, str) and meta_lc.strip():
            lifecycles.append(meta_lc.strip().lower())
        elif meta_lc is not None and not isinstance(meta_lc, str):
            lifecycles.append(_UNPARSABLE_SENTINEL)
        meta_ov = meta_item.get("lifecycle_override")
        if isinstance(meta_ov, str) and meta_ov.strip():
            lifecycles.append(meta_ov.strip().lower())
        elif meta_ov is not None and not isinstance(meta_ov, bool):
            lifecycles.append(_UNPARSABLE_SENTINEL)

    sup_by = str(fm.get("superseded_by") or "").strip() or None
    if meta_item is not None and not sup_by:
        meta_sup = str(meta_item.get("superseded_by") or "").strip()
        if meta_sup:
            sup_by = meta_sup
    if sup_by:
        lifecycles.append("superseded")

    strongest = _strongest_lifecycle_value(lifecycles)
    eff_lc = strongest if strongest else "active"
    return eff_lc, sup_by


def _evaluate_doc_lifecycle(
    fm: Mapping[str, Any],
    meta_item: Mapping[str, Any] | None,
    *,
    now: datetime,
    as_of: datetime | None,
    include_history: bool,
    raw_valid_until: Any = None,
) -> tuple[str, str | None, bool]:
    """Compute ``(effective_lifecycle, superseded_by, is_retired_or_inactive)``."""

    eff_lc, sup_by = _extract_lifecycles(fm, meta_item)

    if include_history:
        return eff_lc, sup_by, False
    if eff_lc != "active" or sup_by is not None:
        if as_of is not None and eff_lc == "superseded":
            pass
        else:
            return eff_lc, sup_by, True

    check_at = as_of if as_of is not None else now
    for candidate in (
        fm.get("valid_to"),
        fm.get("valid_until"),
        raw_valid_until,
        meta_item.get("valid_to") if meta_item is not None else None,
        meta_item.get("valid_until") if meta_item is not None else None,
    ):
        dt, bad = _parse_strict_iso_dt(candidate)
        if bad or (dt is not None and dt <= check_at):
            return eff_lc, sup_by, True
    return eff_lc, sup_by, False


def _strict_earlier_or_bad(first: Any, second: Any) -> Any:
    """Combine two temporal values, keeping ``unparsable`` if either fails parsing."""

    dt1, bad1 = _parse_strict_iso_dt(first)
    dt2, bad2 = _parse_strict_iso_dt(second)
    if bad1 or bad2:
        return _UNPARSABLE_SENTINEL
    if dt1 is not None and dt2 is not None:
        return min(dt1, dt2)
    return dt1 if dt1 is not None else dt2


def _build_strict_memory_meta(
    live: _LiveMemory,
    *,
    tags_list: Sequence[str],
    meta_item: Mapping[str, Any] | None,
    join_failed: bool,
    eff_lc: str,
    sup_by: str | None,
) -> MemoryMeta:
    """Build ``MemoryMeta`` from a live memory and joined meta-index row."""

    fm = live.frontmatter
    raw_tenant = fm.get("tenant")
    tenant_val = (
        raw_tenant
        if isinstance(raw_tenant, str)
        else ("" if raw_tenant is None else str(raw_tenant))
    )
    if "source" in fm:
        raw_source = fm.get("source")
        source_val = raw_source if isinstance(raw_source, str) else str(raw_source or "")
    else:
        source_val = "manual"
    status_val = fm.get("status", "unconfirmed")
    status_arg = status_val if isinstance(status_val, str) else None
    meta_valid_until = meta_item.get("valid_until") if meta_item is not None else None
    valid_until_val = _strict_earlier_or_bad(live.raw_valid_until, meta_valid_until)
    raw_meta_valid_to = meta_item.get("valid_to") if meta_item is not None else None
    if raw_meta_valid_to is not None and not isinstance(raw_meta_valid_to, (str, date, datetime)):
        meta_valid_to_val: Any = _UNPARSABLE_SENTINEL
    else:
        meta_valid_to_val = raw_meta_valid_to
    raw_tier = fm.get("tier")
    tier_val = str(raw_tier or "hot").strip().lower()
    is_stub_val = bool(fm.get("is_stub"))
    layer_val = str(fm.get("layer") or "current")
    join_state: str = "unjoined" if join_failed else ("ok" if meta_item is not None else "")
    return MemoryMeta(
        memory_id=live.memory_id,
        tenant=tenant_val,
        source=source_val,
        privacy="none",
        status=status_arg,
        lifecycle=eff_lc,
        superseded_by=sup_by,
        valid_from=fm.get("valid_from"),
        valid_to=fm.get("valid_to"),
        valid_until=valid_until_val,
        created_at=fm.get("created_at"),
        tier=tier_val,
        is_stub=is_stub_val,
        layer=layer_val,
        lifecycle_join=join_state,  # type: ignore[arg-type]
        meta_valid_to=meta_valid_to_val,
        is_change_event=is_change_event({"tags": list(tags_list)}),
    )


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
    raw_valid_until: Any = None,
) -> bool:
    if str(okf_block.get("status") or "").lower() == "deprecated":
        return True
    for stale_cand in (
        okf_block.get("stale_after"),
        fm.get("stale_after"),
        meta_item.get("stale_after") if meta_item is not None else None,
    ):
        stale_dt, stale_bad = _parse_strict_iso_dt(stale_cand)
        if stale_bad or (stale_dt is not None and stale_dt <= now):
            return True
    for candidate in (
        fm.get("valid_to"),
        fm.get("valid_until"),
        raw_valid_until,
        meta_item.get("valid_to") if meta_item is not None else None,
        meta_item.get("valid_until") if meta_item is not None else None,
    ):
        vdt, vbad = _parse_strict_iso_dt(candidate)
        if vbad or (vdt is not None and vdt <= now):
            return True
    return False


@dataclass(frozen=True, slots=True)
class _ShortCjkAdmission:
    predicate: readonly.CjkShortAdmission
    visibility_key: tuple[object, ...]

    def __call__(
        self,
        memory_id: str,
        matches: bool,
        key: readonly.CjkShortDocumentKey | None,
    ) -> bool:
        return self.predicate(memory_id, matches, key)


@dataclass(frozen=True, slots=True)
class _FleetSearchAdmission:
    tenant: str
    allowed_sources: Sequence[str]
    clearance: frozenset[str]
    legacy_privacy: str
    lifecycle: Lifecycle | None
    now: datetime
    source: str = ""
    as_of: datetime | None = None
    since: datetime | None = None
    include_history: bool = False
    include_retired: bool = False
    strict_policy: FilterPolicy | None = None
    status: str = ""
    fresh_only: bool = False

    def _inspect_candidate(self, root: Path, memory_id: str) -> _LiveMemory:
        return _inspect_live_memory_file(
            root / "memories" / f"{memory_id}.md",
            root,
            legacy_privacy=self.legacy_privacy,
            expected_id=memory_id,
        )

    def adapter_candidate_decision(self, root: Path, memory_id: str) -> bool | str:
        try:
            live = self._inspect_candidate(root, memory_id)
        except FileNotFoundError:
            return "other"
        reason, _, _ = self.project_row(live)
        return True if reason is None else reason

    def project_row(self, live: _LiveMemory) -> tuple[str | None, dict[str, Any], str | None]:
        """Apply the existing policy helpers and prepare metadata for a Fleet result."""

        fm = live.frontmatter
        raw_tenant = fm.get("tenant")
        if not isinstance(raw_tenant, (str, type(None))) or str(raw_tenant or "") != self.tenant:
            return "tenant", {}, None
        live_source = str(fm.get("source") or "") if "source" in fm else "manual"
        if (self.source and live_source != self.source) or (
            self.allowed_sources and live_source not in self.allowed_sources
        ):
            return "other", {}, None
        if not admits(self.clearance, live.privacy_level):
            return "privacy", {}, None

        raw_tags = fm.get("tags") or []
        tags_list = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
        meta_item, join_failed = _meta_item_for(live.memory_id, tags_list, self.lifecycle)
        allowed, eff_privacy = _meta_privacy_admitted(
            live.privacy_level, meta_item, self.clearance, self.legacy_privacy
        )
        if not allowed:
            return "privacy", {}, None
        if join_failed:
            return "other", {}, None

        eff_lc, sup_by, retired = _evaluate_doc_lifecycle(
            fm,
            meta_item,
            now=self.now,
            as_of=self.as_of,
            include_history=self.include_history,
            raw_valid_until=live.raw_valid_until,
        )
        if self.strict_policy is not None:
            meta = _build_strict_memory_meta(
                live,
                tags_list=tags_list,
                meta_item=meta_item,
                join_failed=join_failed,
                eff_lc=eff_lc,
                sup_by=sup_by,
            )
            verdict = evaluate(meta, self.strict_policy, now=self.now)
            if not verdict.kept:
                return str(verdict.reason or "other"), {}, None
        elif retired and not self.include_retired:
            return "compat_retired", {}, None

        if self.since is not None:
            doc_ts = _recall_document_timestamp(fm)
            if doc_ts is not None and doc_ts < self.since:
                return "since", {}, None

        okf = _okf_block(fm, meta_item, effective_lifecycle=eff_lc, privacy_level=eff_privacy)
        if self.status and str(okf.get("status") or "") != self.status:
            return "status_filter", {}, None
        if self.fresh_only and _is_stale_for_fresh_only(
            fm, meta_item, okf, now=self.now, raw_valid_until=live.raw_valid_until
        ):
            return "fresh_only", {}, None
        return None, okf, sup_by

    def short_cjk(
        self,
        root: Path,
        retired_matches: dict[str, str],
        *,
        event_admission: _FleetSearchAdmission | None = None,
    ) -> readonly.CjkShortAdmission:
        def keep(memory_id: str, matches: bool, key: readonly.CjkShortDocumentKey | None) -> bool:
            try:
                if key is not None and key[1][3] <= 64 * 1024:
                    live = _cached_cjk_live_metadata(root, memory_id, self.legacy_privacy, key)
                    if live is None:
                        return False
                else:
                    live = self._inspect_candidate(root, memory_id)
            except FileNotFoundError:
                return False
            admission = (
                event_admission
                if (event_admission is not None and is_change_event(live.frontmatter))
                else self
            )
            reason, _, _ = admission.project_row(live)
            if (
                matches
                and (
                    reason in ("compat_retired", "retired")
                    or (reason is not None and health.withheld_category(reason) == "retired")
                )
                and len(retired_matches) < 50
            ):
                retired_matches[memory_id] = reason
            return reason is None

        lifecycle = self.lifecycle
        lifecycle_revision = (
            lifecycle.meta.items_sha256
            if lifecycle is not None and lifecycle.meta is not None
            else None
        )
        event_policy = event_admission.strict_policy if event_admission is not None else None
        # The cache stores parsed metadata. Each call still evaluates live time
        # predicates against its own now, including expiry and stale-after.
        return _ShortCjkAdmission(
            keep,
            (
                self.tenant,
                tuple(self.allowed_sources),
                self.clearance,
                self.legacy_privacy,
                lifecycle_revision,
                bool(lifecycle is not None and lifecycle.unreadable),
                self.source,
                self.as_of,
                self.since,
                self.include_history,
                self.include_retired,
                self.status,
                self.fresh_only,
                self.strict_policy.change_event_mode if self.strict_policy is not None else None,
                event_policy.change_event_mode if event_policy is not None else None,
            ),
        )


@functools.lru_cache(maxsize=4096)
def _cached_cjk_live_metadata(
    root: Path, memory_id: str, legacy_privacy: str, key: readonly.CjkShortDocumentKey
) -> _LiveMemory | None:
    live = _inspect_live_memory_file(
        root / "memories" / f"{memory_id}.md",
        root,
        legacy_privacy=legacy_privacy,
        expected_id=memory_id,
    )
    if readonly.cjk_file_signature(root, memory_id) != key[1]:
        return None
    return replace(live, raw_text="", body="")


def _recall_document_timestamp(fm: Mapping[str, Any]) -> datetime | None:
    return (
        _optional_iso_dt(fm.get("recorded_at"))
        or _optional_iso_dt(fm.get("updated_at"))
        or _optional_iso_dt(fm.get("created_at"))
    )


def _progress_event_visible(
    live: _LiveMemory,
    *,
    tenant: str,
    allowed_sources: Iterable[str],
    clearance: frozenset[str],
    legacy_privacy: str,
    lifecycle: Any,
    now: datetime,
) -> bool:
    """Return whether one progress event survives the caller's projection.

    The progress prefilter and the final projection both use this predicate, so
    an event the caller cannot see does not occupy a page slot and is checked
    again before it is returned.
    """

    fm = live.frontmatter
    if str(fm.get("tenant") or "") != tenant:
        return False
    event_source = str(fm.get("source") or "") if "source" in fm else "manual"
    if allowed_sources and event_source not in allowed_sources:
        return False
    if not admits(clearance, live.privacy_level):
        return False
    raw_tags = fm.get("tags") or []
    tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
    meta_item, join_failed = _meta_item_for(live.memory_id, tags, lifecycle)
    if join_failed:
        return False
    admitted, _privacy = _meta_privacy_admitted(
        live.privacy_level,
        meta_item,
        clearance,
        legacy_privacy,
    )
    if not admitted:
        return False
    _lifecycle, _superseded_by, retired = _evaluate_doc_lifecycle(
        fm,
        meta_item,
        now=now,
        as_of=None,
        include_history=False,
        raw_valid_until=live.raw_valid_until,
    )
    return not retired


def _events_since_before_page(
    hits: Sequence[Any],
    *,
    root: Path,
    since: datetime | None,
    legacy_privacy: str,
    page: int,
    deadline: float,
    visible: Callable[[_LiveMemory], bool],
) -> tuple[list[Any], dict[str, _LiveMemory]]:
    """Admit visible events before they fill the page.

    ``hits`` is the candidate budget, ranked strongest first. An event the
    caller cannot see does not take a slot. When ``since`` is set, an older
    event does not take a slot either. A missing file is skipped. A document
    with no timestamp is kept. The returned parse is what the live projection
    checks again, so this loop does not read the file twice. Each read
    observes ``deadline``. Once the page is full, the loop stops.
    """

    kept: list[Any] = []
    parsed: dict[str, _LiveMemory] = {}
    for hit in hits:
        if len(kept) >= page:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError
        memory_id = getattr(hit, "memory_id", None)
        if not isinstance(memory_id, str) or not memory_id:
            continue
        try:
            live = _inspect_live_memory_file(
                root / "memories" / f"{memory_id}.md",
                root,
                legacy_privacy=legacy_privacy,
                expected_id=memory_id,
            )
        except FileNotFoundError:
            continue
        if since is not None:
            event_ts = _recall_document_timestamp(live.frontmatter)
            if event_ts is not None and event_ts < since:
                continue
        if not visible(live):
            continue
        kept.append(hit)
        parsed[memory_id] = live
    return kept, parsed


def _live_summary(live: _LiveMemory) -> str:
    raw = live.frontmatter.get("summary")
    return str(raw) if raw else " ".join(live.body.split())[:500]


def _live_matches_query(live: _LiveMemory, query: str) -> bool:
    """Return True if ``query`` matches the live document's searchable text."""

    fm = live.frontmatter
    parts: list[str] = []
    for key in ("title", "summary"):
        val = fm.get(key)
        if val not in (None, ""):
            parts.append(str(val))
    for key in ("tags", "about", "applies_to"):
        val = fm.get(key)
        if isinstance(val, str):
            if val:
                parts.append(val)
        elif isinstance(val, Iterable) and not isinstance(val, (bytes, bytearray, Mapping)):
            parts.extend(str(item) for item in val if item not in (None, ""))
    if live.body:
        parts.append(live.body)
    haystack = "\n".join(parts).casefold()
    needle = " ".join(query.split()).casefold()
    if not needle:
        return False
    if needle in haystack:
        return True
    terms = readonly.fts_query_terms(query)
    if not terms:
        return False
    return any(term.casefold() in haystack for term in terms)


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
        "title": str(fm.get("title") or ""),
        "summary": _live_summary(live),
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
# Notes compat helpers (``fleet`` privacy, safe explore, duck-typed gateway)
# ---------------------------------------------------------------------------

_LocalNotesBackend = tuple[Path, NotesIndex, str, RelatedIndex | None]


def _is_local_notes_gateway(injected: Any) -> bool:
    """Duck-type a ``NotesGateway``-compatible local notes object without importing L5."""

    return (
        injected is not None
        and isinstance(getattr(injected, "root", None), Path)
        and getattr(injected, "index", None) is not None
        and hasattr(injected, "legacy_privacy_default")
    )


def _clean_safe_note_rel(raw: Any) -> str | None:
    """Validate relative note path, rejecting leading ``/``, ``~``, ``-``, and unsafe parts."""

    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or stripped.startswith(("/", "~", "-")):
        return None
    return clean_relative_note_path(stripped)


def _read_note_header_privacy(
    head_bytes: bytes,
    legacy_privacy: str,
) -> tuple[bool, str]:
    """Check note frontmatter privacy from bounded header bytes (``<= 64 KiB`` / 200 lines).

    Returns ``(ok_header, privacy_level)``. Fails closed when frontmatter opens
    with ``---`` and does not close within ``_MAX_FM_LINES`` / ``_MAX_NOTE_HEADER_BYTES``.
    """

    try:
        head_text = head_bytes.decode("utf-8", errors="replace")
        if not head_text.startswith("---"):
            return True, _fm_privacy_level({}, legacy_privacy)
        lines = head_text.splitlines()
        if not lines or lines[0].strip() != "---":
            return True, _fm_privacy_level({}, legacy_privacy)
        scan_limit = min(len(lines), _MAX_FM_LINES + 2)
        closing_idx: int | None = None
        hard_closing_idx: int | None = None
        for idx in range(1, scan_limit):
            if lines[idx].strip() == "---":
                if closing_idx is None:
                    closing_idx = idx
                if lines[idx][:1] not in (" ", "\t"):
                    hard_closing_idx = idx
                    break
        if closing_idx is None or (closing_idx - 1) > _MAX_FM_LINES:
            return False, "unknown"
        if hard_closing_idx is None and (
            len(head_bytes) >= _MAX_NOTE_HEADER_BYTES or len(lines) > _MAX_FM_LINES + 2
        ):
            return False, "unknown"
        fm, _body, _offset = split_frontmatter(head_text)
    except (
        OSError,
        UnicodeDecodeError,
        NoteParseError,
        ValueError,
        TypeError,
        RecursionError,
        yaml.YAMLError,
    ):
        return False, "unknown"
    return True, _fm_privacy_level(fm, legacy_privacy)


def _compat_note_admitted(
    notes_root: Path,
    rel: str,
    clearance: frozenset[str],
    legacy_privacy: str,
    *,
    get_path_map: Callable[[], NotePathMap] | None = None,
) -> bool:
    """Check note visibility from live Markdown without following symlinks."""

    cleaned = _clean_safe_note_rel(rel)
    if cleaned is None:
        return False
    resolved_root = notes_root.expanduser().resolve()
    disk = exact_disk_file(resolved_root, cleaned)
    if disk is None:
        pmap = get_path_map() if get_path_map is not None else NotePathMap.from_root(resolved_root)
        resolution = pmap.resolve(cleaned)
        if resolution.status not in {"exact", "handelized"} or resolution.resolved is None:
            return False
        disk = exact_disk_file(resolved_root, resolution.resolved)
    if disk is None or not note_file_inside_root(disk, resolved_root):
        return False
    try:
        raw = _open_regular_under_root(disk, resolved_root, max_bytes=_MAX_MEMORY_FILE_BYTES)
        text = raw.decode("utf-8", errors="replace")
        fm, _body, _offset = split_frontmatter(text)
    except (OSError, ValueError, NoteParseError, RecursionError, yaml.YAMLError):
        return False
    level = _fm_privacy_level(fm, legacy_privacy)
    return bool(admits(clearance, level))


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


def _scan_concepts_safe(
    resolved_root: Path,
    snapshot: VaultYamlSnapshot | None = None,
) -> list[dict[str, Any]]:
    """Read concept frontmatter under configured ``concepts_dir`` (default ``concepts/``)."""

    from memfw.core.ops_config import resolve_concepts_dir

    default_dir = resolved_root / "concepts"
    try:
        concepts_dir = resolve_concepts_dir(resolved_root, snapshot=snapshot)
    except ValueError:
        return []
    if concepts_dir == default_dir:
        if not _no_symlink_under_root(concepts_dir, resolved_root):
            return []
        scan_dir = concepts_dir
        anchor_root = resolved_root
    else:
        if concepts_dir.is_symlink() or not concepts_dir.is_dir():
            return []
        scan_dir = concepts_dir.resolve()
        anchor_root = scan_dir
    candidates: list[Path] = []
    try:
        for entry in sorted(os.scandir(scan_dir), key=lambda e: e.name):
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            full = scan_dir / entry.name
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
            raw = _open_regular_under_root(path, anchor_root, max_bytes=_MAX_CONCEPT_BYTES)
            fm, _ = _parse_live_memory_markdown(raw.decode("utf-8"))
        except _HOSTILE_READ_ERRORS:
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


def _expand_ontology_terms(
    resolved_root: Path,
    query: str,
    snapshot: VaultYamlSnapshot | None = None,
) -> dict[str, Any]:
    records = _scan_concepts_safe(resolved_root, snapshot)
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
    deadline: float | None = None,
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
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError
        try:
            if (
                not entry.name.endswith(".md")
                or entry.is_symlink()
                or not entry.is_file(follow_symlinks=False)
            ):
                continue
            live = _inspect_live_memory_file(
                memories_dir / entry.name,
                resolved_root,
                legacy_privacy=legacy_privacy,
                expected_id=entry.name[:-3],
            )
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
            if (
                meta_item is not None
                and "privacy" in meta_item
                and meta_item.get("privacy") is not None
            ):
                meta_priv = _compat_privacy_level(
                    meta_item.get("privacy"), (), present=True, legacy=legacy_privacy
                )
                if not admits(clearance, strictest([live.privacy_level, meta_priv])):
                    continue
            _lc, _sup, retired = _evaluate_doc_lifecycle(
                fm,
                meta_item,
                now=now,
                as_of=None,
                include_history=False,
                raw_valid_until=live.raw_valid_until,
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
        except _HOSTILE_READ_ERRORS:
            continue
    return latest_by_concept, docs_by_id


def _safe_health_label(source_name: str, *, default: str = "unknown") -> str:
    label = source_name.strip().lower()
    return label if re.fullmatch(health.NAME_PATTERN, label) else default


# Codes that fail-close a memory-only adapter list. A missing module
# (``not_importable``) and a factory error stay per-item: memory rows still
# return, and the public key is ``adapter_<index>`` when the module never
# loaded. ``not_a_provider`` stays fail-closed so a hostile provider cannot
# publish its text.
_MEMORY_FAIL_CLOSED_CODES = frozenset(
    {
        "bad_config",
        "bad_entry",
        "bad_factory",
        "bad_options",
        "bad_weight",
        "bad_timeout",
        "reserved_option",
        "not_a_provider",
    }
)


def _item_declares_pointer_source(item: Any) -> bool:
    """Explicit ``source`` marks a pointer entry before its provider is imported."""

    if not isinstance(item, Mapping) or "source" not in item:
        return False
    source = _configured_source(item.get("source"))
    return source is not None and source not in _POINTER_RESERVED_NAMES


def _recall_list_has_pointer(config: Mapping[str, Any], loaded: Sequence[LoadedAdapter]) -> bool:
    """True when this adapter list is the pointer path, not a memory-only config."""

    section = config.get("runtime")
    recall = section.get("recall") if isinstance(section, Mapping) else None
    raw = recall.get("adapters") if isinstance(recall, Mapping) else None
    if isinstance(raw, list) and any(_item_declares_pointer_source(item) for item in raw):
        return True
    for adapter in loaded:
        if adapter.source and adapter.source not in _POINTER_RESERVED_NAMES:
            return True
        try:
            pointer = callable(getattr(adapter.provider, "search_pointers", None))
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - a hostile provider is not a pointer
            pointer = False
        if pointer:
            return True
    return False


# ---------------------------------------------------------------------------
# FleetCompatEngine
# ---------------------------------------------------------------------------


#: ``vault.yaml`` ``mcp.fleet_recall_labels`` (add-fleet-recall-labels).
FLEET_RECALL_LABELS_KEY = "fleet_recall_labels"
#: Value used when the key is absent: off (constitution §2.1; planner ruling Q1).
FLEET_RECALL_LABELS_DEFAULT = False
#: Upper bound on the label step, inside the memory deadline when one is set.
FLEET_RECALL_LABELS_BUDGET_SECONDS = 1.5
#: Bounded caller grace wait after timeout for ``memory_labels`` / ``memory_metadata``.
RECALL_WORKER_GRACE_SECONDS = 0.1
_RECALL_GRACE_SOURCES = frozenset({"memory_labels", "memory_metadata"})
#: ``vault.yaml`` ``runtime.recall.memory_metadata_deadline`` (repair exception: default on).
MEMORY_METADATA_DEADLINE_KEY = "memory_metadata_deadline"


def _fleet_recall_labels_enabled(vault_yaml: VaultYamlSnapshot | None) -> bool:
    """Whether Fleet ``recall`` fills open-question ``recall_labels``.

    Absent key: :data:`FLEET_RECALL_LABELS_DEFAULT`. ``false`` turns it off, and
    so does any value that is not a boolean (fail closed to the 0.8.1 output).
    No readable ``vault.yaml``: off.
    """

    if vault_yaml is None or vault_yaml.error_code:
        return False
    mcp_map = vault_yaml.mcp
    if FLEET_RECALL_LABELS_KEY not in mcp_map:
        return FLEET_RECALL_LABELS_DEFAULT
    return mcp_map[FLEET_RECALL_LABELS_KEY] is True


def _memory_metadata_deadline_enabled(vault_yaml: VaultYamlSnapshot | None) -> bool:
    """Whether ``memory_metadata`` enforces its recall deadline (repair exception).

    Only YAML boolean ``false`` turns it off; missing keys, ``true``, any
    non-boolean value, or unreadable snapshots keep it on without ``config_error``.
    """

    if vault_yaml is None or vault_yaml.error_code or not isinstance(vault_yaml.config, Mapping):
        return True
    runtime_map = vault_yaml.config.get("runtime")
    if not isinstance(runtime_map, Mapping):
        return True
    recall_map = runtime_map.get("recall")
    if not isinstance(recall_map, Mapping):
        return True
    if MEMORY_METADATA_DEADLINE_KEY not in recall_map:
        return True
    return recall_map[MEMORY_METADATA_DEADLINE_KEY] is not False


def _projection_keep(
    root: Path,
    admission: _FleetSearchAdmission,
) -> Callable[[MemoryDocument], bool]:
    """The admission snapshot Fleet uses when it projects a response row."""

    legacy_privacy = admission.legacy_privacy
    unified = current_unified()

    def keep(document: MemoryDocument) -> bool:
        token = bind_unified(unified)
        try:
            try:
                live = _inspect_live_memory_file(
                    root / "memories" / f"{document.id}.md",
                    root,
                    legacy_privacy=legacy_privacy,
                    expected_id=document.id,
                )
            except FileNotFoundError:
                return False
            reason, _, _ = admission.project_row(live)
            return reason is None
        finally:
            reset_unified(token)

    return keep


class FleetCompatEngine:
    """L4 runtime engine implementing all 20 Fleet-compatibility tool handlers."""

    def __init__(
        self,
        gateway: Any,
        *,
        client_message: Callable[[str, Path], str],
    ) -> None:
        self.gateway = gateway
        self._client_message = client_message
        self._locked_caller_app: str = str(getattr(gateway, "_locked_caller_app", "") or "")
        self._initialize_seen: bool = bool(getattr(gateway, "_initialize_seen", False))
        self._operator_init_rejected: bool = bool(
            getattr(gateway, "_operator_init_rejected", False)
        )
        self._notes_gateway_runner = BoundedGatewayRunner()
        self._pointer_adapter_runner = BoundedGatewayRunner()
        self._recall_log_runner = BoundedGatewayRunner()

    def _sync_gateway_state(self) -> None:
        for attr, val in (
            ("_locked_caller_app", self._locked_caller_app),
            ("_initialize_seen", self._initialize_seen),
            ("_operator_init_rejected", self._operator_init_rejected),
        ):
            if hasattr(self.gateway, attr):
                try:
                    setattr(self.gateway, attr, val)
                except (AttributeError, TypeError):
                    pass

    @property
    def _root(self) -> Path:
        return Path(self.gateway.root).expanduser()

    def _resolved_root(self) -> Path:
        return self._root.resolve()

    @property
    def _runtime(self) -> Any:
        return self.gateway.runtime

    @property
    def _tenant(self) -> str:
        val = getattr(self.gateway, "tenant", None)
        if val is None:
            val = self._runtime.tenant
        return str(val or "")

    @property
    def _allowed_sources(self) -> tuple[str, ...]:
        raw = getattr(self.gateway, "allowed_sources", None)
        if raw is None:
            raw = self._runtime.allowed_sources
        return tuple(raw or ())

    @property
    def _embedder(self) -> Any:
        if hasattr(self.gateway, "embedder"):
            return self.gateway.embedder
        return self._runtime.embedder

    @property
    def _notes_gateway(self) -> Any:
        return getattr(self.gateway, "_notes_gateway", None)

    @property
    def _notes_gateway_state(self) -> NotesGatewayState | None:
        raw = getattr(self.gateway, "_notes_gateway_state", None)
        return raw if isinstance(raw, NotesGatewayState) else None

    def _notes_state_for_snapshot(self, snapshot: VaultYamlSnapshot) -> NotesGatewayState | None:
        state = self._notes_gateway_state
        if state is None:  # Programmatically injected gateways keep their configuration.
            return None
        config = snapshot.config or {}
        if "mcp" in config and not isinstance(config["mcp"], Mapping):
            return NotesGatewayState(status="config_error", error_code="config_unreadable")
        raw = snapshot.mcp.get("notes_gateway")
        if raw is None:
            return NotesGatewayState(status="unconfigured")
        configured = self.gateway._notes_gateway_config
        if raw is not configured:
            # The factory receives typed YAML. Python equality treats true and 1 alike.
            try:
                matches = yaml.safe_dump(raw) == yaml.safe_dump(configured)
            except (ValueError, TypeError, RecursionError, yaml.YAMLError):
                matches = False
            if not matches:
                return NotesGatewayState(status="config_error", error_code="config_changed")
            self.gateway._notes_gateway_config = raw
        return state

    def _has_remote_notes_gateway(self) -> bool:
        state = self._notes_gateway_state
        if state is not None:
            return state.status == "ready"
        injected = self._notes_gateway
        return injected is not None and not _is_local_notes_gateway(injected)

    def _notes_gateway_timeout(self) -> float:
        state = self._notes_gateway_state
        if state is not None:
            return state.timeout_seconds
        return DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS

    def _notes_gateway_clearance(self) -> frozenset[str]:
        active = self._active_clearance()
        state = self._notes_gateway_state
        if state is not None and state.status == "ready":
            return active & state.clearance
        return active

    def _repo(self) -> Repository:
        repo_fn = getattr(self.gateway, "_repo", None)
        if callable(repo_fn):
            repo: Repository = repo_fn()
            return repo
        opened: Repository = self._runtime.open_repository()
        return opened

    def _active_clearance(self) -> frozenset[str]:
        clr: frozenset[str] | None = self._runtime.clearance
        return clr if clr is not None else REMOTE_CLEARANCE

    def compat_initialize(self, params: Mapping[str, Any]) -> None:
        """Lock ``caller_app`` on first ``initialize`` when server ``app`` is unset."""

        gw_app = str(getattr(self.gateway, "app", "") or "")
        if gw_app:
            self._initialize_seen = True
            self._sync_gateway_state()
            return
        if self._initialize_seen or getattr(self.gateway, "_initialize_seen", False):
            self._initialize_seen = True
            self._sync_gateway_state()
            return
        self._initialize_seen = True
        client_info = params.get("clientInfo") if isinstance(params, Mapping) else None
        raw_name = client_info.get("name") if isinstance(client_info, Mapping) else None
        if isinstance(raw_name, str):
            norm = raw_name.strip().lower()
            if norm == "operator":
                self._locked_caller_app = ""
                self._operator_init_rejected = True
                self._sync_gateway_state()
                return
            try:
                aliases = getattr(self.gateway, "_compat_app_aliases", None)
                mapped = normalize_compat_app_name(raw_name, aliases=aliases, root=self._root)
            except ValueError:
                mapped = ""
            if mapped:
                self._locked_caller_app = mapped
                self._operator_init_rejected = False
                self._sync_gateway_state()
                return
        self._locked_caller_app = ""
        self._operator_init_rejected = False
        self._sync_gateway_state()

    def _bound_caller_app(self) -> str:
        """Return bound caller app (startup or locked ``clientInfo.name``), else ``""``."""

        if self._operator_init_rejected or getattr(self.gateway, "_operator_init_rejected", False):
            return ""
        gw_app = str(getattr(self.gateway, "app", "") or "")
        if gw_app:
            return gw_app
        return self._locked_caller_app or str(getattr(self.gateway, "_locked_caller_app", "") or "")

    def effective_caller_app(self) -> str:
        """Caller identity: ``MEMFW_APP > FLEET_MEMORY_APP > clientInfo.name > "unknown"``."""

        bound = self._bound_caller_app()
        return bound if bound else "unknown"

    def _compat_visible_document(self, document: MemoryDocument, legacy_privacy: str) -> bool:
        if document.tenant != self._tenant:
            return False
        if self._allowed_sources and document.source not in self._allowed_sources:
            return False
        level = _compat_privacy_level(
            document.privacy,
            document.tags,
            present=None,
            legacy=legacy_privacy,
            sensitivity=document.top_level_sensitivity,
        )
        return bool(admits(self._active_clearance(), level))

    def _load_lifecycle_strict(
        self,
        repository: Repository,
        *,
        wiring: RecallWiring | None = None,
        vault_yaml: VaultYamlSnapshot | None = None,
        surface_config_error: bool = False,
    ) -> tuple[Lifecycle | None, bool]:
        """Load ``lifecycle_source`` or default ``<vault>/status/memory-meta-index.json``.

        Returns ``(lifecycle, wiring_failed)``. When ``lifecycle_source`` is unset,
        checks ``<vault>/status/memory-meta-index.json`` with ``O_NOFOLLOW | O_NONBLOCK``
        and ``_no_symlink_under_root``; symlinks, non-regular files, and corrupt JSON
        yield ``Lifecycle(meta=None, unreadable=True)`` while an absent default file
        yields ``(None, False)``.
        """

        try:
            wiring = (
                wiring
                if wiring is not None
                else self._runtime.recall_wiring(repository, vault_yaml=vault_yaml)
            )
        except RecallConfigError:
            if surface_config_error:
                raise
            return Lifecycle(meta=None, unreadable=True), True
        except (RecallAdapterError, MemfwError, OSError, ValueError):
            return Lifecycle(meta=None, unreadable=True), True

        if wiring.lifecycle_source is not None:
            try:
                lc: Lifecycle | None = self._runtime.configured_lifecycle(repository, wiring=wiring)
            except (RecallAdapterError, MemfwError, OSError, ValueError, ProjectionError):
                return Lifecycle(meta=None, unreadable=True), False
            if lc is None:
                return Lifecycle(meta=None, unreadable=True), False
            return lc, False

        resolved_root = repository.root
        status_dir = resolved_root / DEFAULT_LIFECYCLE_SOURCE.parent
        try:
            st_dir = os.lstat(status_dir)
        except FileNotFoundError:
            return None, False
        except OSError:
            return Lifecycle(meta=None, unreadable=True), False
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
            return Lifecycle(meta=None, unreadable=True), False

        default_meta = resolved_root / DEFAULT_LIFECYCLE_SOURCE
        try:
            st_meta = os.lstat(default_meta)
        except FileNotFoundError:
            return None, False
        except OSError:
            return Lifecycle(meta=None, unreadable=True), False
        if stat.S_ISLNK(st_meta.st_mode) or not stat.S_ISREG(st_meta.st_mode):
            return Lifecycle(meta=None, unreadable=True), False

        try:
            raw = _open_regular_under_root(
                default_meta, resolved_root, max_bytes=_MAX_META_INDEX_BYTES
            )
            parsed = json.loads(raw.decode("utf-8"))
            meta = parse_meta_index(parsed)
        except (OSError, UnicodeDecodeError, ValueError, ProjectionError):
            return Lifecycle(meta=None, unreadable=True), False
        return Lifecycle(meta=meta, unreadable=False), False

    def handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        """Return handlers for all 16 Fleet tools plus the 4 plural conversation tools."""

        def _wrap(
            name: str, fn: Callable[[dict[str, Any]], Any]
        ) -> Callable[[dict[str, Any]], Any]:
            def _guarded(args: dict[str, Any]) -> Any:
                if name != "recall":
                    validate_compat_tool_app_args(args)
                if name in _NOTES_BASELINE_TOOLS:
                    token = bind_unified(False)
                elif name in _MEMORY_UNIFIED_TOOLS and name != "recall":
                    token = bind_unified(_request_unified(self))
                else:
                    token = None
                try:
                    return fn(args)
                finally:
                    if token is not None:
                        reset_unified(token)

            return _guarded

        raw_handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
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
        return {name: _wrap(name, fn) for name, fn in raw_handlers.items()}

    # --- (1) memory_search --------------------------------------------------

    def _memory_request_config(self) -> tuple[Repository, VaultYamlSnapshot]:
        repository = self._repo()
        vault_yaml: VaultYamlSnapshot = self._runtime.vault_yaml_snapshot(repository.root)
        vault_yaml.checked_config()
        if vault_yaml.generation is None:
            raise ValueError("vault root does not exist")
        return repository, vault_yaml

    def _compat_memory_search(
        self,
        args: dict[str, Any],
        *,
        shadow_allowed: bool = True,
        allow_missing_after_search: bool = False,
        request_config: tuple[Repository, VaultYamlSnapshot] | None = None,
    ) -> dict[str, Any]:
        del shadow_allowed
        tier = args.get("tier", "fast")
        if tier not in TIERS:
            raise ValueError("tier")
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        query = raw_query
        limit = _check_clamped_limit(args.get("limit"), default=10, maximum=50)
        max_tokens = _check_int(args.get("max_tokens", 2000), "max_tokens", default=2000, minimum=1)
        include_retired = _flag(args, "include_retired", False)
        fresh_only = _flag(args, "fresh_only", False)

        status_filter = args.get("status")
        if status_filter is not None and not isinstance(status_filter, str):
            raise ValueError("status must be a string")
        if isinstance(status_filter, str) and "\x00" in status_filter:
            raise ValueError("invalid status")
        status_wanted = status_filter.strip() if isinstance(status_filter, str) else ""

        mode_raw = args.get("mode")
        if mode_raw is not None and not isinstance(mode_raw, str):
            raise ValueError("mode must be a string")
        mode = str(mode_raw or "hybrid")
        source_raw = args.get("source")
        if source_raw is not None and not isinstance(source_raw, str):
            raise ValueError("source must be a string")
        source = str(source_raw or "")
        include_history = _flag(args, "include_history", False)

        raw_as_of = args.get("as_of")
        as_of: str | None = None
        as_of_dt: datetime | None = None
        if raw_as_of is not None and raw_as_of != "":
            if not isinstance(raw_as_of, str):
                raise ValueError("as_of must be an ISO-8601 timestamp")
            as_of = raw_as_of
            as_of_dt = _parse_iso_dt(raw_as_of, "as_of")

        rounds = (
            _check_int(args["rounds"], "rounds", minimum=1, maximum=2)
            if args.get("rounds") is not None
            else None
        )
        scope = args.get("scope")
        policy_raw = args.get("policy")
        if policy_raw is not None and not isinstance(policy_raw, str):
            raise ValueError("policy must be a string")
        policy = "compat_fts" if policy_raw is None or policy_raw == "" else str(policy_raw)
        labels = _flag(args, "labels", False)
        include_change_events = _flag(args, "include_change_events", False)
        intent_raw = args.get("intent")
        if intent_raw is not None and not isinstance(intent_raw, str):
            raise ValueError("intent must be a string")
        search_scope = args.get("search_scope")
        if search_scope is not None and not isinstance(search_scope, str):
            raise ValueError("search_scope must be a string")

        if source and self._allowed_sources and source not in self._allowed_sources:
            raise ValueError("source is not allowed for this account")

        repository, vault_yaml = (
            self._memory_request_config() if request_config is None else request_config
        )
        resolved_root = repository.root
        clearance = self._active_clearance()
        legacy_privacy = legacy_default_from_config(vault_yaml.config)
        now = datetime.now(UTC)

        lifecycle, wiring_failed = self._load_lifecycle_strict(
            repository,
            vault_yaml=vault_yaml,
            surface_config_error=True,
        )
        meta_unreadable = wiring_failed or bool(lifecycle is not None and lifecycle.unreadable)
        if meta_unreadable:
            score_kind = "bm25" if mode == "fts" else ("cosine" if mode == "vector" else "rank")
            rh = health.derive(
                result_count=0,
                reasons=["meta_index_stale", "source_error:meta_index"],
                score_kind=score_kind,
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
                    "withheld_total": 0,
                    "live_read_errors": 0,
                },
                health.HEALTH_KEY: rh,
            }

        if mode == "vector" and self._embedder is None:
            rh = health.derive(
                result_count=0,
                reasons=["semantic_unavailable"],
                score_kind="cosine",
            )
            return {
                "mode": "vector",
                "degraded": True,
                "errors": ["semantic_unavailable"],
                "model_versions": {},
                "results": [],
                "output_meta": {
                    "max_tokens": max_tokens,
                    "estimated_tokens": 0,
                    "truncated": False,
                    "dropped_by_budget": 0,
                    "withheld": {"privacy": 0, "tenant": 0, "retired": 0, "other": 0},
                    "withheld_total": 0,
                    "live_read_errors": 0,
                },
                health.HEALTH_KEY: rh,
            }

        if search_scope in ("memories", "events", "all"):
            doc_scope = search_scope
        elif isinstance(scope, str) and scope.strip() in ("memories", "events", "all"):
            doc_scope = scope.strip()
        else:
            doc_scope = "memories"

        strict_change_event_mode = (
            "only"
            if doc_scope == "events"
            else ("include" if doc_scope == "memories" and include_change_events else "exclude")
        )
        strict_policy: FilterPolicy | None = None
        if policy == "strict":
            strict_policy = FilterPolicy.strict(
                tenant=self._tenant,
                allowed_sources=self._allowed_sources,
                source=source,
                as_of=as_of_dt,
                include_history=bool(include_history),
                include_retired=bool(include_retired),
                check_privacy=False,
                change_event_mode=strict_change_event_mode,
            )

        admission = _FleetSearchAdmission(
            tenant=self._tenant,
            allowed_sources=self._allowed_sources,
            clearance=clearance,
            legacy_privacy=legacy_privacy,
            lifecycle=lifecycle,
            now=now,
            source=source,
            as_of=as_of_dt,
            include_history=bool(include_history),
            include_retired=include_retired,
            strict_policy=strict_policy,
            status=status_wanted,
            fresh_only=fresh_only,
        )

        fetch_limit = min(50, max(20, limit))
        if mode == "vector" and doc_scope != "events":
            # No 50-row lexical probe follows vector search. Read the candidate
            # budget before status and lifecycle filters, then slice to the page.
            # Event pages keep the original width, including a small page.
            fetch_limit = 50
        caller_app = self._bound_caller_app()
        retired_matches: dict[str, str] = {}
        event_view = (
            replace(admission, strict_policy=replace(strict_policy, change_event_mode="include"))
            if strict_policy is not None
            else admission
        )
        event_admission = (
            event_view
            if strict_policy is not None
            and (doc_scope == "all" or (doc_scope == "memories" and intent_raw == PROGRESS_INTENT))
            else None
        )
        cjk_short_admission = admission.short_cjk(
            resolved_root,
            retired_matches,
            event_admission=event_admission,
        )
        history_for_search = bool(include_history or (include_retired and policy != "strict"))
        dispatch = self._runtime.search
        if tier != "fast":
            from .search import checked_scope, memory_search

            scope = checked_scope(scope)
            mode = "two_stage"
            dispatch = functools.partial(
                memory_search, self._runtime, tier=tier,
                tier_admit=functools.partial(admission.adapter_candidate_decision, resolved_root),
            )
        base_payload: dict[str, Any] = dispatch(
            query=query,
            limit=fetch_limit,
            mode=mode,
            source=source,
            include_history=history_for_search,
            as_of=as_of,
            rounds=rounds,
            scope=scope,
            policy=policy,
            labels=labels,
            client_message=self._client_message,
            app=caller_app,
            include_change_events=include_change_events,
            intent=intent_raw,
            search_scope=search_scope,
            cjk_short_admission=cjk_short_admission,
            repository=repository,
            vault_yaml=vault_yaml,
            shadow_keep=_projection_keep(resolved_root, admission),
            shadow_event_keep=_projection_keep(resolved_root, event_view),
            shadow_log_runner=self._recall_log_runner,
        )

        withheld_privacy = 0
        withheld_tenant = 0
        withheld_retired = 0
        withheld_other = 0
        live_read_errors = 0
        meta_index_stale = meta_unreadable

        # Probe lexical index when appropriate (NEVER when mode == "vector").
        probe_results: list[dict[str, Any]] = []
        if tier == "fast" and mode != "vector" and doc_scope != "events":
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
                    tenant=self._tenant,
                    include_history=True,
                    as_of=as_of,
                    scope=probe_scope,
                    cjk_short_include_history=history_for_search,
                    clearance=None,
                    cjk_short_clearance=clearance,
                    cjk_short_admission=cjk_short_admission,
                    include_change_events=include_change_events,
                    vault_yaml=vault_yaml,
                )
                probe_results = list(probe_payload.get("results") or [])
            except Exception:
                probe_results = []

        base_rows = list(base_payload.get("results") or [])
        base_ids = {str(r.get("id") or "") for r in base_rows}

        admitted_rows: list[dict[str, Any]] = []
        evaluated_ids: set[str] = set()
        seen_ids: set[str] = set()

        def count_drop_reason(reason: str) -> None:
            nonlocal withheld_privacy, withheld_tenant, withheld_retired, withheld_other
            if reason in ("change_event", "not_change_event", "status_filter", "fresh_only"):
                return
            cat = "retired" if reason == "compat_retired" else health.withheld_category(reason)
            if cat == "privacy":
                withheld_privacy += 1
            elif cat == "tenant":
                withheld_tenant += 1
            elif cat == "retired":
                withheld_retired += 1
            else:
                withheld_other += 1

        def evaluate_and_keep(
            row: dict[str, Any], *, from_probe: bool, allow_missing: bool
        ) -> None:
            nonlocal withheld_privacy, withheld_tenant, withheld_retired
            nonlocal withheld_other, live_read_errors
            mem_id = str(row.get("id") or "")
            if not mem_id or mem_id in evaluated_ids:
                return
            evaluated_ids.add(mem_id)
            row_source = str(row.get("source") or "")
            if self._allowed_sources and row_source and row_source not in self._allowed_sources:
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
                if allow_missing and not from_probe and policy != "strict":
                    # The live file vanished after the hit was built. Keep an
                    # admitted public/shared copy (a transient miss still reports
                    # source_error). Drop anything the clearance does not admit,
                    # including a copy we cannot prove.
                    unified_on = config_flag(
                        vault_yaml.config,
                        "privacy",
                        "missing_default_unified",
                        default=True,
                    )
                    level = (
                        _disappeared_privacy_level(resolved_root, mem_id, legacy_privacy)
                        if unified_on
                        else "public"
                    )
                    if unified_on and not admits(clearance, level):
                        withheld_privacy += 1
                        return
                    seen_ids.add(mem_id)
                    copied = dict(row)
                    if _MEM_ID_RE.fullmatch(mem_id):
                        copied.setdefault("path", f"memories/{mem_id}.md")
                    if unified_on:
                        _stamp_recovered_privacy(copied, level)
                    else:
                        copied.setdefault(
                            "okf",
                            _okf_block(
                                {}, None, effective_lifecycle="active", privacy_level="public"
                            ),
                        )
                    admitted_rows.append(copied)
                else:
                    if not from_probe:
                        live_read_errors += 1
                    withheld_other += 1
                return

            live_hex = hashlib.sha256(live.raw_text.encode("utf-8")).hexdigest()
            raw_row_hash = str(row.get("content_hash") or "")
            raw_proj_hash = str(row.get("projection_hash") or "")
            idx_ver = row.get("index_version")
            sot_ver = row.get("sot_version")
            live_title = str(live.frontmatter.get("title") or "")
            raw_row_title = row.get("title")
            raw_row_summary = row.get("summary")
            hash_or_text_mismatch = (
                (bool(raw_row_hash) and raw_row_hash.removeprefix("sha256:") != live_hex)
                or (bool(raw_proj_hash) and raw_proj_hash.removeprefix("sha256:") != live_hex)
                or (
                    idx_ver not in (None, "")
                    and sot_ver not in (None, "")
                    and str(idx_ver) != str(sot_ver)
                )
                or (raw_row_title is not None and str(raw_row_title) != live_title)
                or (raw_row_summary is not None and str(raw_row_summary) != _live_summary(live))
            )
            # Adapter/semantic rows built live by two_stage carry stale=True and
            # index_version="" because they have no SQLite index row; do not force
            # a lexical substring match unless the row content itself is stale.
            lexical_row = row.get("why") not in ("semantic", "related")
            needs_live_query_check = (
                from_probe
                or hash_or_text_mismatch
                or (bool(row.get("stale")) and (mode != "two_stage" or lexical_row))
                or (mode in ("fts", "hybrid") and lexical_row and not base_payload.get("ambiguity"))
            )
            if needs_live_query_check and not _live_matches_query(live, query):
                return

            reason, okf, _ = admission.project_row(live)
            if reason is not None:
                count_drop_reason(reason)
                return

            seen_ids.add(mem_id)
            copied = dict(row)
            copied["path"] = live.rel_path
            copied["title"] = live_title
            if "summary" in copied or from_probe:
                copied["summary"] = _live_summary(live)
            copied["okf"] = okf
            admitted_rows.append(copied)

        for row in base_rows:
            evaluate_and_keep(row, from_probe=False, allow_missing=allow_missing_after_search)

        for pitem in probe_results:
            pid = str(pitem.get("id") or "")
            if not pid or pid in base_ids or pid in evaluated_ids:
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

        for memory_id, reason in retired_matches.copy().items():
            if memory_id not in evaluated_ids:
                count_drop_reason(reason)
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

        # Filter events list if present (enforce allowed_sources, lifecycle, strict, clearance)
        filtered_events: list[dict[str, Any]] | None = None
        if "events" in base_payload and isinstance(base_payload["events"], list):
            filtered_events = []
            seen_ev_ids: set[str] = set()
            for ev in base_payload["events"]:
                if not isinstance(ev, Mapping):
                    continue
                ev_id = str(ev.get("id") or "")
                if not ev_id or not _MEM_ID_RE.fullmatch(ev_id) or ev_id in seen_ev_ids:
                    continue
                seen_ev_ids.add(ev_id)
                try:
                    live_ev = _inspect_live_memory_file(
                        resolved_root / "memories" / f"{ev_id}.md",
                        resolved_root,
                        legacy_privacy=legacy_privacy,
                        expected_id=ev_id,
                    )
                except FileNotFoundError:
                    continue
                event_reason, ev_okf, _ = event_view.project_row(live_ev)
                if event_reason is not None:
                    if event_reason == "privacy" and ev_id not in evaluated_ids:
                        withheld_privacy += 1
                    continue
                ev_copy = dict(ev)
                ev_copy["path"] = live_ev.rel_path
                ev_copy["okf"] = ev_okf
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
        if (
            len(kept_rows) == 0
            and withheld_total > 0
            and self._embedder is None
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
        if "tier" in args:
            out["tier"] = tier
            out.setdefault("scopes", [])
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
            "withheld_total": withheld_total,
            "live_read_errors": live_read_errors,
        }
        out[health.HEALTH_KEY] = rh
        return out

    # --- (2) memory_explore -------------------------------------------------

    def _compat_memory_explore(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        max_tokens = _check_int(args.get("max_tokens", 2000), "max_tokens", default=2000, minimum=1)
        top = _check_int(args.get("top", 2), "top", default=2, minimum=1, maximum=10)
        max_lines = _check_int(
            args.get("max_lines", 120), "max_lines", default=120, minimum=1, maximum=2000
        )

        repository, vault_yaml = self._memory_request_config()
        search_payload = self._compat_memory_search(
            {
                "query": raw_query,
                "max_tokens": max_tokens,
                "limit": max(top, 10),
            },
            shadow_allowed=False,
            allow_missing_after_search=True,
            request_config=(repository, vault_yaml),
        )

        resolved_root = repository.root
        clearance = self._active_clearance()
        legacy_privacy = legacy_default_from_config(vault_yaml.config)
        legacy_prefixes = load_compat_legacy_path_prefixes(resolved_root, vault_yaml=vault_yaml)
        items: list[dict[str, Any]] = []
        skipped_without_path = 0
        had_read_error = False
        remaining_body_chars = max(1, max_tokens * 4)

        for hit in list(search_payload.get("results") or [])[:top]:
            mem_id = str(hit.get("id") or "")
            raw_path = hit.get("path")
            if not mem_id and not raw_path:
                skipped_without_path += 1
                continue
            try:
                if isinstance(raw_path, str) and raw_path.strip():
                    live = _resolve_memory_by_path(
                        raw_path,
                        resolved_root,
                        legacy_privacy=legacy_privacy,
                        legacy_prefixes=legacy_prefixes,
                    )
                else:
                    live = _inspect_live_memory_file(
                        resolved_root / "memories" / f"{mem_id}.md",
                        resolved_root,
                        legacy_privacy=legacy_privacy,
                        expected_id=mem_id,
                    )
                if str(live.frontmatter.get("tenant") or "") != self._tenant:
                    raise FileNotFoundError("not found")
                src_val = (
                    str(live.frontmatter.get("source") or "")
                    if "source" in live.frontmatter
                    else "manual"
                )
                if self._allowed_sources and src_val not in self._allowed_sources:
                    raise FileNotFoundError("not found")
                if not admits(clearance, live.privacy_level):
                    raise FileNotFoundError("not found")
                body_lines = live.body.splitlines()
                content = "\n".join(body_lines[:max_lines])
                budget_truncated = False
                if len(content) > remaining_body_chars:
                    content = content[:remaining_body_chars]
                    budget_truncated = True
                remaining_body_chars = max(0, remaining_body_chars - len(content))
                item: dict[str, Any] = {
                    "result": hit,
                    "path": live.rel_path,
                    "content": content,
                }
                if budget_truncated or len(body_lines) > max_lines:
                    item["truncated"] = True
                if "okf" in hit:
                    item["okf"] = hit["okf"]
                items.append(item)
            except Exception as exc:
                had_read_error = True
                safe_err = (
                    "not found"
                    if isinstance(exc, FileNotFoundError)
                    else _sanitize_err(str(exc), self._root, resolved_root, exc=exc)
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

        repository, vault_yaml = self._memory_request_config()
        resolved_root = repository.root
        legacy_privacy = legacy_default_from_config(vault_yaml.config)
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
                legacy_prefixes = load_compat_legacy_path_prefixes(
                    resolved_root,
                    vault_yaml=vault_yaml,
                )
                live_by_path = _resolve_memory_by_path(
                    raw_path,
                    resolved_root,
                    legacy_privacy=legacy_privacy,
                    legacy_prefixes=legacy_prefixes,
                )

        if live_by_id is not None and live_by_path is not None:
            if live_by_id.memory_id != live_by_path.memory_id:
                raise FileNotFoundError("not found")

        live = live_by_path if live_by_path is not None else live_by_id
        if live is None:
            raise FileNotFoundError("not found")

        fm = live.frontmatter
        if str(fm.get("tenant") or "") != self._tenant:
            raise FileNotFoundError("not found")
        live_source = str(fm.get("source") or "") if "source" in fm else "manual"
        if self._allowed_sources and live_source not in self._allowed_sources:
            raise FileNotFoundError("not found")
        if not admits(clearance, live.privacy_level):
            raise FileNotFoundError("not found")

        tags_raw = fm.get("tags") or []
        tags_list = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
        lifecycle, wiring_failed = self._load_lifecycle_strict(repository, vault_yaml=vault_yaml)
        meta_item, join_failed = _meta_item_for(live.memory_id, tags_list, lifecycle)
        if wiring_failed or join_failed:
            raise FileNotFoundError("not found")
        admitted, eff_privacy = _meta_privacy_admitted(
            live.privacy_level, meta_item, clearance, legacy_privacy
        )
        if not admitted:
            raise FileNotFoundError("not found")

        if has_path:
            lines = live.body.splitlines()
            truncated = len(lines) > max_lines
            bounded_content = "\n".join(lines[:max_lines])
            eff_lc, _, _ = _evaluate_doc_lifecycle(
                fm,
                meta_item,
                now=datetime.now(UTC),
                as_of=None,
                include_history=True,
                raw_valid_until=live.raw_valid_until,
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
                    privacy_level=eff_privacy,
                ),
            }
            if meta_item is not None:
                sanitized_meta = _sanitize_meta_index_value(meta_item, self._root, resolved_root)
                if isinstance(sanitized_meta, dict):
                    payload["meta_index"] = sanitized_meta
            return payload

        try:
            document = repository.parse(live.raw_text, expected_id=live.memory_id)
        except (IntegrityError, ValueError) as exc:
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

    @staticmethod
    def _candidates_stats_with_age(
        repository: Repository, *, strict: bool = False
    ) -> tuple[dict[str, Any], float | None]:
        """Metadata-only scan of ``_candidates/`` and proposal decision events.

        Returns ``(public_stats, oldest_pending_age_days)`` where
        ``public_stats["oldest_pending_days"]`` is ``int | None`` (floor days for
        fleet-memory parity) while ``oldest_pending_age_days`` keeps fractional
        days so fractional ``backlog_min_days`` thresholds take effect.
        """

        resolved_root = repository.root
        candidates_root = resolved_root / "_candidates"
        by_dir: dict[str, int] = {}
        pending_total = 0
        oldest_mtime: float | None = None

        if candidates_root.exists() and _no_symlink_under_root(candidates_root, resolved_root):
            try:
                top_entries = sorted(os.scandir(candidates_root), key=lambda e: e.name)
            except OSError:
                if strict:
                    raise
                top_entries = []
            visited_dirs = 0
            for top_entry in top_entries:
                if (
                    top_entry.name.startswith(".")
                    or top_entry.name.lower() in _CANDIDATES_EXCLUDED_DIRS
                    or top_entry.is_symlink()
                ):
                    continue
                if not top_entry.is_dir(follow_symlinks=False):
                    continue
                sub_name = top_entry.name
                sub_path = candidates_root / sub_name
                sub_count = 0
                stack = [sub_path]
                while stack and visited_dirs < _MAX_CANDIDATE_DIRS:
                    cur_dir = stack.pop()
                    visited_dirs += 1
                    try:
                        entries = list(os.scandir(cur_dir))
                    except OSError:
                        if strict:
                            raise
                        continue
                    for entry in entries:
                        if entry.name.startswith(".") or entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.lower() in _CANDIDATES_EXCLUDED_DIRS:
                                continue
                            stack.append(cur_dir / entry.name)
                        elif entry.is_file(follow_symlinks=False) and (
                            entry.name.endswith(".md")
                            or (sub_name == "proposals" and entry.name.endswith(".json"))
                        ):
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                if strict:
                                    raise
                                continue
                            sub_count += 1
                            if oldest_mtime is None or st.st_mtime < oldest_mtime:
                                oldest_mtime = st.st_mtime
                if sub_count:
                    by_dir[sub_name] = sub_count
                    pending_total += sub_count

        oldest_pending_age_days: float | None = None
        oldest_pending_days: int | None = None
        if oldest_mtime is not None:
            age_seconds = max(0.0, time.time() - oldest_mtime)
            oldest_pending_age_days = age_seconds / 86400.0
            oldest_pending_days = int(oldest_pending_age_days)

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
            if strict:
                raise

        return (
            {
                "pending_total": pending_total,
                "by_dir": by_dir,
                "oldest_pending_days": oldest_pending_days,
                "approved": approved,
                "rejected": rejected,
            },
            oldest_pending_age_days,
        )

    def _candidates_stats_raw(self, repository: Repository) -> dict[str, Any]:
        """Metadata-only scan of ``_candidates/`` and proposal decision events."""
        stats, _ = self._candidates_stats_with_age(repository)
        return stats

    def _compat_candidates_stats(self, _args: dict[str, Any]) -> dict[str, Any]:
        repository = self._repo()
        return self._candidates_stats_raw(repository)

    def _compat_memory_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        from memfw.core.ops_config import (
            StatusConfig,
            parse_status_config,
            read_pipeline_state_summary,
        )

        repository, snapshot = self._memory_request_config()
        cfg = snapshot.config or {}
        legacy_privacy = legacy_default_from_config(cfg)
        base = vault_status(
            repository,
            visible=lambda doc: self._compat_visible_document(doc, legacy_privacy),
        )
        candidates, oldest_age_days = self._candidates_stats_with_age(repository)

        issues: list[str] = []
        info: list[str] = []
        try:
            status_cfg = parse_status_config(cfg, root=repository.root)
        except ValueError:
            status_cfg = StatusConfig()
            issues.append("status_config_error:bad_config")

        if self._embedder is None:
            issues.append("no_embedder")
        if oldest_age_days is not None and oldest_age_days >= status_cfg.backlog_min_days:
            issues.append(
                f"candidates_backlog:{candidates['pending_total']}:{int(oldest_age_days)}d"
            )

        if (
            not repository.index_path.is_file()
            or not MemoryIndex(repository.index_path).schema_is_current()
        ):
            issues.append("index_stale:vault:0h")

        def adapter_issue(exc: RecallAdapterError) -> str:
            # Config diagnostics stay on the exception. The public label is the
            # shared config token, or the same fallback as an unreadable section.
            label = exc.public_code if isinstance(exc, RecallConfigError) else "bad_config"
            safe_code = _safe_health_label(str(label), default="bad_config")
            return f"recall_adapter_error:{safe_code}"

        wiring = None
        try:
            wiring = self._runtime.recall_wiring(repository, vault_yaml=snapshot)
        except RecallAdapterError as exc:
            issues.append(adapter_issue(exc))
        except (MemfwError, OSError, ValueError):
            issues.append("recall_adapter_error:bad_config")

        if wiring is not None:
            lifecycle, wiring_failed = self._load_lifecycle_strict(repository, wiring=wiring)
            if wiring.lifecycle_source is not None or lifecycle is not None:
                if wiring_failed or lifecycle is None or lifecycle.unreadable:
                    issues.append("index_stale:meta_index:0h")
                elif lifecycle.meta is not None and lifecycle.meta.generated_at:
                    gen_dt = _optional_iso_dt(lifecycle.meta.generated_at)
                    if gen_dt is not None:
                        age_hours = max(0.0, (datetime.now(UTC) - gen_dt).total_seconds() / 3600.0)
                        if age_hours >= status_cfg.stale_after_hours:
                            issues.append(f"index_stale:meta_index:{int(age_hours)}h")

        if status_cfg.pipeline_state_dir is not None:
            pipeline_summary = read_pipeline_state_summary(status_cfg.pipeline_state_dir)
            base["pipeline"] = pipeline_summary
            if not pipeline_summary.get("available"):
                issues.append("pipeline_state_unavailable")
            for stage_name in pipeline_summary.get("unhealthy_stages") or ():
                issues.append(f"pipeline_stage_unhealthy:{stage_name}")

        adapter_summaries: list[dict[str, Any]] = []
        try:
            adapters = self._runtime.recall_adapters(repository, vault_yaml=snapshot)
        except RecallAdapterError as exc:
            adapters = ()
            issues.append(adapter_issue(exc))
        except (MemfwError, OSError, ValueError):
            adapters = ()
            issues.append("recall_adapter_error:bad_config")
        for loaded in adapters:
            name = str(getattr(loaded.provider, "name", "adapter"))
            avail = True
            reason = ""
            try:
                av = loaded.provider.available()
                # Availability.ok is a constructor. The boolean field is available.
                avail = bool(getattr(av, "available", True))
                if not avail:
                    raw_reason = str(getattr(av, "reason", "") or "unavailable")
                    reason = _safe_health_label(
                        _sanitize_err(raw_reason, self._root, repository.root),
                        default="unavailable",
                    )
            except Exception:
                avail = False
                reason = "unavailable"
            if not avail:
                issue = f"unavailable:{reason or 'unavailable'}"
                if issue not in issues:
                    issues.append(issue)
            adapter_summaries.append(
                {
                    "name": name,
                    "available": avail,
                    "weight": loaded.weight,
                    **({"reason": reason} if reason else {}),
                }
            )

        info.append(f"adapters_mode:{'configured' if adapter_summaries else 'off'}")
        if cfg.get("max_bytes") is None and cfg.get("max_count") is None:
            info.append("decay_all_retain")
        # Only a configured key is reported, so an untouched vault keeps its reply.
        mcp_map = snapshot.mcp if not snapshot.error_code else {}
        if FLEET_RECALL_LABELS_KEY in mcp_map:
            effective = _fleet_recall_labels_enabled(snapshot)
            info.append(f"fleet_recall_labels:{'on' if effective else 'off'}")
            if not isinstance(mcp_map[FLEET_RECALL_LABELS_KEY], bool):
                info.append("fleet_recall_labels_not_boolean")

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
            if not isinstance(raw_tags, list) or not all(
                isinstance(x, str) and "\x00" not in x for x in raw_tags
            ):
                raise ValueError("tags must be a list of strings")
            tags = list(raw_tags)
        else:
            tags = []

        raw_related = args.get("related")
        if raw_related is not None:
            if not isinstance(raw_related, list) or not all(
                isinstance(x, str) and "\x00" not in x for x in raw_related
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

        res: dict[str, Any] = self._runtime.remember(
            content,
            title,
            tags=tags,
            related=related,
            privacy=mapped_privacy,
        )
        return res

    # --- (6) memory_propose -------------------------------------------------

    def _compat_memory_propose(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_path = args.get("path")
        lifecycle = args.get("lifecycle")
        if not isinstance(lifecycle, str) or lifecycle not in _VALID_PROPOSE_LIFECYCLES:
            raise ValueError("lifecycle must be one of: active, superseded, retired")

        raw_reason = args.get("reason", "")
        if raw_reason is None:
            raw_reason = ""
        if (
            not isinstance(raw_reason, str)
            or "\x00" in raw_reason
            or _CTRL_KEEP_NEWLINE_RE.search(raw_reason)
            or len(raw_reason) > 200
        ):
            raise ValueError("reason must be a string of at most 200 characters")
        reason = raw_reason

        raw_sup = args.get("superseded_by", "")
        if raw_sup is None:
            raw_sup = ""
        if not isinstance(raw_sup, str):
            raise ValueError("superseded_by must be a string")
        sup_trimmed = raw_sup.strip()

        repository, vault_yaml = self._memory_request_config()
        resolved_root = repository.root
        legacy_privacy = legacy_default_from_config(vault_yaml.config)
        clearance = self._active_clearance()

        if not isinstance(raw_path, str) or not raw_path.strip():
            raise FileNotFoundError("not found")

        lifecycle_state, wiring_failed = self._load_lifecycle_strict(
            repository,
            vault_yaml=vault_yaml,
        )
        meta_unreadable = wiring_failed or bool(
            lifecycle_state is not None and lifecycle_state.unreadable
        )
        if meta_unreadable:
            raise FileNotFoundError("not found")

        def _ensure_propose_visible(mem: _LiveMemory) -> None:
            if str(mem.frontmatter.get("tenant") or "") != self._tenant:
                raise FileNotFoundError("not found")
            mem_source = (
                str(mem.frontmatter.get("source") or "")
                if "source" in mem.frontmatter
                else "manual"
            )
            if self._allowed_sources and mem_source not in self._allowed_sources:
                raise FileNotFoundError("not found")
            if not admits(clearance, mem.privacy_level):
                raise FileNotFoundError("not found")
            tags_raw = mem.frontmatter.get("tags") or []
            tags_list = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []
            meta_item, join_failed = _meta_item_for(mem.memory_id, tags_list, lifecycle_state)
            if join_failed:
                raise FileNotFoundError("not found")
            admitted, _ = _meta_privacy_admitted(
                mem.privacy_level, meta_item, clearance, legacy_privacy
            )
            if not admitted:
                raise FileNotFoundError("not found")

        legacy_prefixes = load_compat_legacy_path_prefixes(resolved_root, vault_yaml=vault_yaml)
        target = _resolve_memory_by_path(
            raw_path,
            resolved_root,
            legacy_privacy=legacy_privacy,
            legacy_prefixes=legacy_prefixes,
        )
        _ensure_propose_visible(target)

        resolved_sup_rel = ""
        if sup_trimmed:
            sup_live = _resolve_memory_by_path(
                sup_trimmed,
                resolved_root,
                legacy_privacy=legacy_privacy,
                legacy_prefixes=legacy_prefixes,
            )
            _ensure_propose_visible(sup_live)
            if (
                sup_live.memory_id == target.memory_id
                or sup_trimmed == raw_path.strip()
                or sup_trimmed == target.rel_path
            ):
                raise ValueError("superseded_by cannot refer to target memory")
            resolved_sup_rel = sup_live.rel_path

        caller = self.effective_caller_app()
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
        cur = os.open(resolved_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in parts:
                try:
                    os.mkdir(part, 0o700, dir_fd=cur)
                except FileExistsError:
                    pass
                nxt = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur)
                prev = cur
                cur = nxt
                os.close(prev)
            return cur
        except BaseException:
            os.close(cur)
            raise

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

    @staticmethod
    def _notes_gateway_config_error() -> dict[str, Any]:
        return {
            "ok": False,
            "reason_code": "config_error",
            "error": "notes gateway configuration is invalid",
            health.HEALTH_KEY: health.derive(
                result_count=0,
                reasons=["source_error:qmd"],
                score_kind="none",
                failed=True,
            ),
        }

    def _resolve_notes_target(
        self,
        args: dict[str, Any],
        snapshot: VaultYamlSnapshot,
    ) -> tuple[str, str, dict[str, Any] | None]:
        """Validate source and routing for ``notes_search`` / ``notes_explore``."""

        raw_source = args.get("source", "auto")
        if raw_source is None:
            raw_source = "auto"
        if (
            not isinstance(raw_source, str)
            or "\x00" in raw_source
            or raw_source.strip().lower() not in _VALID_NOTES_SOURCES
        ):
            return "", "", {"ok": False, "error": "unsupported notes source"}
        source = raw_source.strip().lower()

        if snapshot.error_code:
            return "", "", self._notes_gateway_config_error()

        mcp_map = snapshot.mcp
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

    def _notes_backend(
        self,
        repository: Repository,
        *,
        wiring: RecallWiring | None = None,
        vault_yaml: VaultYamlSnapshot | None = None,
    ) -> _LocalNotesBackend | None:
        """Return ``(notes_root, notes_index, legacy_privacy, related_index)`` if available."""

        injected = self._notes_gateway
        if self._notes_gateway_state is None and _is_local_notes_gateway(injected):
            raw_legacy = getattr(injected, "legacy_privacy_default", LEGACY_PRIVACY_FALLBACK)
            return (
                injected.root,
                injected.index,
                legacy_default(raw_legacy),
                getattr(injected, "related", None),
            )
        try:
            wiring = (
                wiring
                if wiring is not None
                else self._runtime.recall_wiring(repository, vault_yaml=vault_yaml)
            )
        except (RecallAdapterError, MemfwError, OSError, ValueError):
            return None
        notes = wiring.notes
        if notes is None or notes.tenant != self._tenant:
            return None
        tenant = notes.tenant
        live_tenant_matches = self._live_note_matches_tenant
        try:
            notes_root = notes.root.expanduser().resolve()
            notes_db = notes.index.expanduser()
            if not notes_root.is_dir() or not notes_db.is_file():
                return None
            allow_remote = self._runtime.embedding_allow_remote(repository, vault_yaml=vault_yaml)

            class TenantNotesIndex(NotesIndex):
                def _filters(
                    self,
                    connection: sqlite3.Connection,
                    **kwargs: Any,
                ) -> tuple[list[str], list[object]]:
                    # FTS treats join errors as no matches. Verify the tenant join
                    # separately so a damaged index still reports a backend error.
                    connection.execute(
                        "SELECT n.frontmatter FROM sections s "
                        "JOIN notes n ON n.id=s.note_id LIMIT 0"
                    )
                    clauses, params = super()._filters(connection, **kwargs)
                    # Scope candidates before ranking/limits, including local recall.
                    clauses.append(
                        "(json_type(n.frontmatter, '$.tenant') IS NULL OR "
                        "(json_type(n.frontmatter, '$.tenant') = 'text' AND "
                        "json_extract(n.frontmatter, '$.tenant') = ?))"
                    )
                    params.append(tenant)
                    return clauses, params

                def search(self, query: str, **kwargs: Any) -> list[NoteHit]:
                    hits = super().search(query, **kwargs)
                    return [hit for hit in hits if live_tenant_matches(notes_root, hit.path)]

            index = TenantNotesIndex(
                notes_db,
                embedder=None,
                allow_remote=allow_remote,
                legacy_privacy_default=notes.legacy_privacy,
            )
        except (OSError, ValueError, RuntimeError, MemfwError):
            return None
        return notes_root, index, notes.legacy_privacy, None

    def _live_note_matches_tenant(self, root: Path, path: str) -> bool:
        """A note may have moved to another tenant since indexing."""
        rel = _clean_safe_note_rel(path)
        if rel is None:
            return False
        try:
            raw = _open_regular_under_root(root / rel, root, max_bytes=_MAX_MEMORY_FILE_BYTES)
        except (OSError, ValueError):
            return False
        return bool(self._runtime._note_matches_tenant(raw.decode("utf-8", errors="replace")))

    def _notes_request_config(self) -> tuple[Path, VaultYamlSnapshot]:
        root = self._root
        try:
            root = root.resolve()
        except (OSError, RuntimeError):
            # Let the bounded reader classify an unresolvable configured root.
            pass
        return root, self._runtime.vault_yaml_snapshot(root)

    def _accepted_local_notes_backend(
        self,
        root: Path,
        snapshot: VaultYamlSnapshot,
    ) -> _LocalNotesBackend | None:
        if snapshot.generation is None:
            raise ValueError("vault root does not exist")
        return self._notes_backend(Repository(root), vault_yaml=snapshot)

    def _qmd_legacy_privacy(
        self,
        wiring: RecallWiring | None = None,
        *,
        vault_yaml: VaultYamlSnapshot | None = None,
    ) -> str:
        state = self._notes_gateway_state
        if state is not None and state.status == "ready":
            return state.legacy_privacy
        injected = self._notes_gateway
        raw_legacy = getattr(injected, "legacy_privacy_default", None) or getattr(
            injected, "legacy_privacy", None
        )
        if isinstance(raw_legacy, str):
            return str(legacy_default(raw_legacy))
        try:
            wiring = (
                wiring if wiring is not None else self._runtime.recall_wiring(vault_yaml=vault_yaml)
            )
            if wiring.notes is not None:
                return str(legacy_default(wiring.notes.legacy_privacy))
        except (RecallAdapterError, MemfwError, OSError, ValueError):
            pass
        return LEGACY_PRIVACY_FALLBACK

    @staticmethod
    def _gateway_hit_privacy_level(item: Mapping[str, Any], legacy_privacy: str) -> str:
        raw_tags = item.get("tags")
        if "tags" in item and raw_tags is not None:
            if isinstance(raw_tags, (list, tuple)):
                if not all(isinstance(t, str) for t in raw_tags):
                    return "unknown"
                norm_tags: Any = raw_tags
            elif isinstance(raw_tags, str):
                norm_tags = raw_tags
            else:
                return "unknown"
        else:
            norm_tags = ()
        level = _compat_privacy_level(
            item.get("privacy"),
            norm_tags,
            present=("privacy" in item),
            legacy=legacy_privacy,
            sensitivity=item.get(SENSITIVITY_KEY),
        )
        if "privacy_class" in item:
            cls_level = _compat_privacy_level(
                item.get("privacy_class"),
                (),
                present=True,
                legacy=legacy_privacy,
            )
            if cls_level not in PRIVACY_LEVELS or level not in PRIVACY_LEVELS:
                return "unknown"
            return str(strictest([level, cls_level]))
        return level

    def _normalize_gateway_hit(
        self,
        item: Any,
        *,
        source_name: str,
        clearance: frozenset[str],
        legacy_privacy: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if not isinstance(item, Mapping):
            return None, None
        cleaned_path = _clean_safe_note_rel(item.get("path"))
        if cleaned_path is None:
            return None, None
        item_level = self._gateway_hit_privacy_level(item, legacy_privacy)
        if item_level not in PRIVACY_LEVELS or not admits(clearance, item_level):
            return None, cleaned_path
        try:
            score_val = _check_optional_finite_number(item.get("score"), "score") or 0.0
        except ValueError:
            score_val = 0.0
        raw_title = item.get("title")
        title_val = raw_title[:512] if isinstance(raw_title, str) else ""
        raw_snippet = item.get("snippet")
        snippet_val = raw_snippet[:4000] if isinstance(raw_snippet, str) else ""
        normalized: dict[str, Any] = {
            "source": source_name,
            "path": cleaned_path,
            "title": title_val,
            "score": score_val,
            "snippet": snippet_val,
        }
        if "privacy" in item and isinstance(item["privacy"], str):
            normalized["privacy"] = item["privacy"].strip()[:64]
        if "privacy_class" in item and isinstance(item["privacy_class"], str):
            normalized["privacy_class"] = item["privacy_class"].strip()[:64]
        if SENSITIVITY_KEY in item and isinstance(item[SENSITIVITY_KEY], str):
            normalized[SENSITIVITY_KEY] = item[SENSITIVITY_KEY].strip()[:64]
        if "tags" in item:
            raw_tags = item["tags"]
            if isinstance(raw_tags, (list, tuple)) and all(isinstance(t, str) for t in raw_tags):
                normalized["tags"] = [t.strip()[:128] for t in list(raw_tags)[:64]]
        return normalized, None

    def _invoke_gateway_search(
        self, injected: Any, query: str, limit: int, args: dict[str, Any]
    ) -> dict[str, Any] | None:
        state = self._notes_gateway_state
        if state is not None:
            if state.search is None:
                return None
            raw = state.search(query, limit)
            if not isinstance(raw, list) or not all(
                isinstance(row, dict)
                and all(isinstance(row.get(field), str) for field in ("path", "title", "snippet"))
                and isinstance(row.get("score"), (int, float))
                and not isinstance(row.get("score"), bool)
                for row in raw
            ):
                raise TypeError("invalid notes gateway search result")
            return {"ok": True, "results": [dict(row) for row in raw]}

        if hasattr(injected, "call"):
            raw = injected.call("notes_search", {**args, "query": query, "limit": limit})
            if isinstance(raw, Mapping):
                out = dict(raw)
                res_field = out.get("results")
                if res_field is not None and not isinstance(res_field, (list, tuple)):
                    raise TypeError("invalid notes gateway search result")
                return out
        search_fn = getattr(injected, "search", None)
        if callable(search_fn):
            raw = search_fn(query, limit)
            if isinstance(raw, (list, tuple)):
                return {"ok": True, "results": list(raw)}
            if isinstance(raw, Mapping):
                out = dict(raw)
                res_field = out.get("results")
                if res_field is not None and not isinstance(res_field, (list, tuple)):
                    raise TypeError("invalid notes gateway search result")
                return out
            raise TypeError("invalid notes gateway search result")
        return None

    def _run_qmd_notes(self, query: str, limit: int, args: dict[str, Any]) -> dict[str, Any] | None:
        """Query a configured or injected QMD gateway bounded by timeout; else ``None``."""

        injected = self._notes_gateway
        if not self._has_remote_notes_gateway():
            return None
        status, value = self._notes_gateway_runner.run(
            lambda: self._invoke_gateway_search(injected, query, limit, args),
            self._notes_gateway_timeout(),
        )
        if status == "ok":
            return value if isinstance(value, dict) else None
        if status == "timeout":
            raise TimeoutError("notes gateway timed out")
        if status == "busy":
            raise RuntimeError("notes gateway busy")
        if isinstance(value, Exception):
            raise value
        raise RuntimeError("notes gateway failed")

    def _extract_gateway_note_body(
        self,
        raw_text: str,
        *,
        hit: Mapping[str, Any],
        clearance: frozenset[str],
        legacy_privacy: str,
    ) -> str:
        # Enforce privacy BEFORE enforcing the 300 KiB size cap to prevent an
        # existence/size oracle on oversized private notes.
        hit_level = self._gateway_hit_privacy_level(hit, legacy_privacy)
        if hit_level not in PRIVACY_LEVELS or not admits(clearance, hit_level):
            raise FileNotFoundError("not found")

        stripped_bom = raw_text.lstrip("\ufeff")
        head_text = (
            stripped_bom[:_MAX_NOTE_HEADER_BYTES]
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u2028", "\n")
            .replace("\u2029", "\n")
        )
        head_lines = head_text.split("\n")
        first_line = head_lines[0] if head_lines else ""
        has_fm = False
        if first_line == "---":
            has_fm = True
        elif first_line.strip() == "---":
            # Reject indented or trailing-whitespace frontmatter opener fail-closed.
            raise FileNotFoundError("not found")

        closing_idx: int | None = None
        if has_fm:
            scan_limit = min(len(head_lines), _MAX_FM_LINES + 2)
            for idx in range(1, scan_limit):
                if head_lines[idx] == "---":
                    closing_idx = idx
                    break
            if closing_idx is None:
                raise FileNotFoundError("not found")
            fm_lines = head_lines[1:closing_idx]
            if len(fm_lines) > _MAX_FM_LINES:
                raise FileNotFoundError("not found")
            fm_text = "\n".join(fm_lines)
            try:
                for token in yaml.scan(fm_text):
                    if isinstance(token, (yaml.AliasToken, yaml.AnchorToken)):
                        raise FileNotFoundError("not found")
                node = yaml.compose(fm_text, Loader=UniqueSafeLoader) if fm_text.strip() else None
            except FileNotFoundError:
                raise
            except (yaml.YAMLError, RecursionError, ValueError) as exc:
                raise FileNotFoundError("not found") from exc

            if node is not None:
                if not isinstance(node, yaml.MappingNode) or node.flow_style:
                    raise FileNotFoundError("not found")
                try:
                    parsed = yaml.load(fm_text, Loader=UniqueSafeLoader)
                except (yaml.YAMLError, RecursionError, ValueError) as exc:
                    raise FileNotFoundError("not found") from exc
                if not isinstance(parsed, Mapping):
                    raise FileNotFoundError("not found")
            else:
                parsed = {}

            if any(k in parsed for k in ("privacy", "privacy_class", SENSITIVITY_KEY)):
                fm_level = self._gateway_hit_privacy_level(parsed, legacy_privacy)
                if fm_level not in PRIVACY_LEVELS or not admits(clearance, fm_level):
                    raise FileNotFoundError("not found")
            if "tags" in parsed and parsed["tags"] is not None:
                raw_fm_tags = parsed["tags"]
                if isinstance(raw_fm_tags, list):
                    if not all(isinstance(t, str) for t in raw_fm_tags):
                        raise FileNotFoundError("not found")
                elif not isinstance(raw_fm_tags, str):
                    raise FileNotFoundError("not found")
                tag_level = _compat_privacy_level(
                    "public",
                    raw_fm_tags,
                    present=True,
                    legacy=legacy_privacy,
                )
                if tag_level not in PRIVACY_LEVELS or not admits(clearance, tag_level):
                    raise FileNotFoundError("not found")

        raw_bytes = raw_text.encode("utf-8")
        if len(raw_bytes) > _MAX_NOTE_EXPLORE_BYTES:
            raise ValueError("file exceeds maximum size")

        if not has_fm:
            return stripped_bom

        assert closing_idx is not None
        full_lines = (
            stripped_bom.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u2028", "\n")
            .replace("\u2029", "\n")
            .split("\n")
        )
        return "\n".join(full_lines[closing_idx + 1 :])

    @_bind_notes_baseline
    def _compat_notes_search(
        self,
        args: dict[str, Any],
        *,
        default_limit: int = 5,
        snapshot: VaultYamlSnapshot | None = None,
        local_backend: Callable[[], _LocalNotesBackend | None] | None = None,
    ) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        query = raw_query.strip()
        limit = _check_clamped_limit_or_strict(
            args.get("limit", default_limit), default=default_limit, maximum=20
        )

        raw_cov = args.get("min_query_coverage")
        min_cov = _check_optional_finite_number(raw_cov, "min_query_coverage")
        if min_cov is not None and not 0.0 <= min_cov <= 1.0:
            raise ValueError("min_query_coverage must be between 0.0 and 1.0")

        mode_opt = _check_optional_str(args.get("mode"), "mode")
        mode_raw = mode_opt if mode_opt else "hybrid"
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

        raw_tags = args.get("tags")
        if raw_tags is None:
            tags_arg: list[str] = []
        elif isinstance(raw_tags, (list, tuple)) and all(
            isinstance(tag, str) and "\x00" not in tag for tag in raw_tags
        ):
            tags_arg = list(raw_tags)
        else:
            raise ValueError("tags must be a list of strings")

        raw_meta = args.get("metadata")
        if raw_meta is None:
            meta_arg: dict[str, str] | None = None
        elif isinstance(raw_meta, Mapping) and all(
            isinstance(k, str) and isinstance(v, str) and "\x00" not in k and "\x00" not in v
            for k, v in raw_meta.items()
        ):
            meta_arg = {k: v for k, v in raw_meta.items()} or None
        else:
            raise ValueError("metadata must be a mapping of strings")

        since_val = _check_optional_finite_number(args.get("since"), "since")
        until_val = _check_optional_finite_number(args.get("until"), "until")
        path_prefix = _check_optional_str(args.get("path_prefix"), "path_prefix")
        course = _check_optional_str(args.get("course"), "course")
        task_id = _check_optional_str(args.get("task_id"), "task_id")
        tenant_arg = _check_optional_str(args.get("tenant"), "tenant") or ""
        _rerank_model = _check_optional_str(args.get("rerank_model"), "rerank_model")

        root = self._root
        if snapshot is None:
            root, snapshot = self._notes_request_config()
        target, _auto, route_err = self._resolve_notes_target(args, snapshot)
        if route_err is not None:
            return route_err

        if target == "qmd":
            gw_state = self._notes_state_for_snapshot(snapshot)
            if gw_state is not None and gw_state.status == "config_error":
                return self._notes_gateway_config_error()
            try:
                qmd_raw = (
                    None
                    if gw_state is not None and gw_state.status == "unconfigured"
                    else self._run_qmd_notes(query, limit, args)
                )
            except TimeoutError:
                return {
                    "query": query,
                    "ok": False,
                    **({"reason_code": "source_timeout:qmd"} if gw_state is not None else {}),
                    "sources": ["qmd"],
                    "results": [],
                    "errors": ["notes gateway timed out"],
                    "error": "notes gateway timed out",
                    "source_count": 0,
                    health.HEALTH_KEY: health.derive(
                        result_count=0,
                        reasons=["source_timeout:qmd"],
                        score_kind="none",
                        failed=True,
                    ),
                }
            except Exception:
                err_text = "notes gateway error"
                return {
                    "query": query,
                    "ok": False,
                    **({"reason_code": "source_error:qmd"} if gw_state is not None else {}),
                    "sources": ["qmd"],
                    "results": [],
                    "errors": [err_text],
                    "error": err_text,
                    "source_count": 0,
                    health.HEALTH_KEY: health.derive(
                        result_count=0,
                        reasons=["source_error:qmd"],
                        score_kind="none",
                        failed=True,
                    ),
                }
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

            raw_qmd_errors = qmd_raw.get("errors")
            if isinstance(raw_qmd_errors, (list, tuple)):
                sanitized_qmd_errors = [
                    _sanitize_err(str(err), self._root)
                    for err in raw_qmd_errors
                    if str(err).strip()
                ]
            elif raw_qmd_errors is not None and str(raw_qmd_errors).strip():
                sanitized_qmd_errors = [_sanitize_err(str(raw_qmd_errors), self._root)]
            else:
                sanitized_qmd_errors = []

            if qmd_raw.get("ok") is False:
                raw_err = qmd_raw.get("error")
                err_msg = (
                    _sanitize_err(str(raw_err), self._root)
                    if raw_err is not None and str(raw_err).strip()
                    else (sanitized_qmd_errors[0] if sanitized_qmd_errors else "qmd search failed")
                )
                fail_payload: dict[str, Any] = {
                    "query": query,
                    "ok": False,
                    "sources": ["qmd"],
                    "results": [],
                    "errors": sanitized_qmd_errors or [err_msg],
                    "error": err_msg,
                    "source_count": 0,
                    health.HEALTH_KEY: health.derive(
                        result_count=0,
                        reasons=["source_error:qmd"],
                        score_kind="none",
                        failed=True,
                    ),
                }
                if isinstance(qmd_raw.get("reason_code"), str):
                    fail_payload["reason_code"] = qmd_raw["reason_code"]
                return fail_payload

            raw_results_field = qmd_raw.get("results")
            if raw_results_field is not None and not isinstance(raw_results_field, (list, tuple)):
                return {
                    "query": query,
                    "ok": False,
                    "sources": ["qmd"],
                    "results": [],
                    "errors": ["notes gateway returned invalid results"],
                    "error": "notes gateway returned invalid results",
                    "source_count": 0,
                    health.HEALTH_KEY: health.derive(
                        result_count=0,
                        reasons=["source_error:qmd"],
                        score_kind="none",
                        failed=True,
                    ),
                }
            clearance = self._notes_gateway_clearance()
            legacy_privacy = self._qmd_legacy_privacy(vault_yaml=snapshot)
            filtered_hits: list[dict[str, Any]] = []
            withheld_qmd_paths: set[str] = set()
            for item in list(raw_results_field or []):
                normalized_hit, withheld_path = self._normalize_gateway_hit(
                    item,
                    source_name="qmd",
                    clearance=clearance,
                    legacy_privacy=legacy_privacy,
                )
                if withheld_path is not None:
                    withheld_qmd_paths.add(withheld_path)
                    continue
                if normalized_hit is not None:
                    filtered_hits.append(normalized_hit)

            qmd_degraded = bool(qmd_raw.get("degraded")) or bool(sanitized_qmd_errors)
            qmd_reasons: set[str] = set()
            if qmd_degraded:
                qmd_reasons.add("source_error:qmd")
            if withheld_qmd_paths:
                qmd_reasons.add(f"withheld:privacy:{len(withheld_qmd_paths)}")
            if min_cov is not None:
                filtered_hits = [
                    hit
                    for hit in filtered_hits
                    if query_coverage(query, f"{hit['title']} {hit['snippet']}") >= min_cov
                ]
            kept_qmd = filtered_hits[:limit]
            return {
                "query": query,
                "ok": True,
                "sources": ["qmd"],
                "results": kept_qmd,
                "errors": sanitized_qmd_errors,
                "source_count": 1,
                health.HEALTH_KEY: health.derive(
                    result_count=len(kept_qmd),
                    reasons=qmd_reasons,
                    score_kind="rank",
                ),
            }

        backend = (
            self._accepted_local_notes_backend(root, snapshot)
            if local_backend is None
            else local_backend()
        )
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

        withheld_paths: set[str] = set()

        def admit_path(path: str) -> bool:
            return _compat_note_admitted(notes_root, path, clearance, legacy_privacy)

        def admit_note(hit: NoteHit) -> bool:
            if admit_path(hit.path):
                return True
            withheld_paths.add(hit.path)
            return False

        injected = self._notes_gateway
        is_local_gw = self._notes_gateway_state is None and _is_local_notes_gateway(injected)
        reranker = getattr(injected, "reranker", None) if is_local_gw else None
        trace_store = getattr(injected, "feedback_store", None) if is_local_gw else None
        allow_remote = (
            getattr(injected, "allow_remote", None)
            if is_local_gw
            else self._runtime.embedding_allow_remote(vault_yaml=snapshot)
        )

        # Request fields may narrow the bound tenant, never select another one.
        tenant = self._tenant
        if (args.get("tenant") is not None and tenant_arg != tenant) or (
            meta_arg and meta_arg.get("tenant", tenant) != tenant
        ):
            return {"ok": False, "error": "tenant does not match the local notes scope"}

        if is_local_gw:
            notes = self._runtime.recall_wiring(vault_yaml=snapshot).notes
            if (notes.tenant if notes is not None else "") != tenant:
                return {"ok": False, "error": "tenant does not match the local notes scope"}

        def admit_scoped_note(hit: NoteHit) -> bool:
            if is_local_gw and not self._live_note_matches_tenant(notes_root, hit.path):
                return False
            return admit_note(hit)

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
            admit=admit_scoped_note,
        )
        note_scope: dict[str, Any] = {"path_admit": admit_path} if readonly.has_cjk(query) else {}
        result = retriever.search(
            query,
            limit=limit,
            task_id=task_id,
            tenant=tenant,
            source=str(args.get("source") or ""),
            path_prefix=path_prefix,
            tags=tags_arg,
            course=course,
            metadata=meta_arg,
            since=since_val,
            until=until_val,
            **note_scope,
        )

        # Defense-in-depth re-check on cleared pool (preserve withheld_paths!).
        seen_keys: set[tuple[str, int | None]] = set()
        pool: list[NoteHit] = []
        for hit in result.candidate_hits or result.hits:
            key = (hit.path, hit.section_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if _compat_note_admitted(notes_root, hit.path, clearance, legacy_privacy):
                pool.append(hit)
            else:
                withheld_paths.add(hit.path)

        visible: list[NoteHit] = []
        for hit in result.hits:
            if _compat_note_admitted(notes_root, hit.path, clearance, legacy_privacy):
                visible.append(hit)
            else:
                withheld_paths.add(hit.path)

        abstained = result.abstained
        abstain_reason = result.abstain_reason
        if min_cov is not None:
            if not pool:
                visible = []
                abstained = True
                abstain_reason = "no candidates"
            else:
                top_hit = pool[0]
                cov = query_coverage(query, f"{top_hit.title} {top_hit.heading} {top_hit.content}")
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

        withheld_privacy = len(withheld_paths)
        sanitized_errors = [_sanitize_err(str(e), self._root, notes_root) for e in result.errors]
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

    def _explore_read_note(
        self,
        disk: Path,
        clearance: frozenset[str],
        legacy_privacy: str,
        *,
        root: Path,
    ) -> tuple[dict[str, Any], str]:
        """Read note header for clearance check BEFORE enforcing ``_MAX_NOTE_EXPLORE_BYTES``."""

        try:
            with _regular_fd_under_root(disk, root) as fd:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise FileNotFoundError("not found")
                head_bytes = _read_some(fd, _MAX_NOTE_HEADER_BYTES)
                header_ok, header_level = _read_note_header_privacy(head_bytes, legacy_privacy)
                if not header_ok or not admits(clearance, header_level):
                    raise FileNotFoundError("not found")
                if info.st_size > _MAX_NOTE_EXPLORE_BYTES:
                    raise ValueError("file exceeds maximum size")
                remaining = _MAX_NOTE_EXPLORE_BYTES - len(head_bytes)
                tail_bytes = _read_some(fd, remaining + 1)
                raw = head_bytes + tail_bytes
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise FileNotFoundError("not found") from exc
        if len(raw) > _MAX_NOTE_EXPLORE_BYTES:
            raise ValueError("file exceeds maximum size")
        try:
            text = raw.decode("utf-8")
            fm, body, _offset = split_frontmatter(text)
        except (
            UnicodeDecodeError,
            NoteParseError,
            ValueError,
            RecursionError,
            yaml.YAMLError,
        ) as exc:
            raise FileNotFoundError("not found") from exc
        level = _fm_privacy_level(fm, legacy_privacy)
        if not admits(clearance, level):
            raise FileNotFoundError("not found")
        return fm, body

    @_bind_notes_baseline
    def _compat_notes_explore(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query or not raw_query.strip():
            raise ValueError("query required")
        limit = _check_int(args.get("limit", 3), "limit", default=3, minimum=1, maximum=20)
        root, snapshot = self._notes_request_config()

        @functools.cache
        def local_backend() -> _LocalNotesBackend | None:
            return self._accepted_local_notes_backend(root, snapshot)

        search_payload = self._compat_notes_search(
            {**args, "limit": limit},
            default_limit=3,
            snapshot=snapshot,
            local_backend=local_backend,
        )
        if not isinstance(search_payload, dict) or search_payload.get("ok") is False:
            return search_payload if isinstance(search_payload, dict) else {"ok": False}
        if snapshot.generation is None:
            raise ValueError("vault root does not exist")

        injected_gw = self._notes_gateway
        gw_read_fn = None
        if search_payload.get("sources") == ["qmd"] and self._has_remote_notes_gateway():
            state = self._notes_gateway_state
            gw_read_fn = state.read if state is not None else getattr(injected_gw, "read", None)
        use_gateway_read = callable(gw_read_fn)

        backend = None if use_gateway_read else local_backend()
        notes_root = backend[0] if backend is not None else self._root
        legacy_privacy = (
            self._qmd_legacy_privacy(vault_yaml=snapshot)
            if use_gateway_read
            else (backend[2] if backend is not None else LEGACY_PRIVACY_FALLBACK)
        )
        related_idx: RelatedIndex | None = backend[3] if backend is not None else None
        clearance = (
            self._notes_gateway_clearance() if use_gateway_read else self._active_clearance()
        )

        resolved_root: Path | None = (
            notes_root.expanduser().resolve() if backend is not None else None
        )
        cached_path_map: NotePathMap | None = None

        def get_path_map() -> NotePathMap:
            nonlocal cached_path_map
            assert resolved_root is not None
            if cached_path_map is None:
                cached_path_map = NotePathMap.from_root(resolved_root)
            return cached_path_map

        explored: list[dict[str, Any]] = []
        errors: list[str] = list(search_payload.get("errors") or [])
        had_read_error = False
        gw_timeout = self._notes_gateway_timeout()

        for hit in list(search_payload.get("results") or []):
            item = dict(hit)
            for spoof_key in ("read_error", "headings", "sections", "links", "content_chars"):
                item.pop(spoof_key, None)
            raw_rel = str(item.get("path") or "")
            try:
                cleaned = _clean_safe_note_rel(raw_rel)
                if cleaned is None:
                    raise FileNotFoundError("not found")
                if use_gateway_read:
                    assert callable(gw_read_fn)
                    r_status, r_val = self._notes_gateway_runner.run(
                        functools.partial(gw_read_fn, cleaned),
                        gw_timeout,
                    )
                    if r_status == "timeout":
                        raise TimeoutError("notes gateway read timed out")
                    if r_status == "busy":
                        raise RuntimeError("notes gateway busy")
                    if r_status == "error":
                        if isinstance(r_val, Exception):
                            raise r_val
                        raise RuntimeError("notes gateway read failed")
                    if not isinstance(r_val, str):
                        raise ValueError("invalid note content")
                    body = self._extract_gateway_note_body(
                        r_val,
                        hit=hit,
                        clearance=clearance,
                        legacy_privacy=legacy_privacy,
                    )
                    parsed = _parse_markdown_explore(body)
                    item["path"] = cleaned
                    item["headings"] = parsed["headings"]
                    item["sections"] = parsed["sections"]
                    item["links"] = parsed["links"]
                    item["content_chars"] = parsed["content_chars"]
                else:
                    if backend is None or resolved_root is None:
                        raise FileNotFoundError("not found")
                    rel = cleaned
                    disk = exact_disk_file(resolved_root, rel)
                    if disk is None:
                        resolution = get_path_map().resolve(cleaned)
                        if (
                            resolution.status not in {"exact", "handelized"}
                            or resolution.resolved is None
                        ):
                            raise FileNotFoundError("not found")
                        rel = resolution.resolved
                        disk = exact_disk_file(resolved_root, rel)
                    if disk is None or not note_file_inside_root(disk, resolved_root):
                        raise FileNotFoundError("not found")

                    _fm, body = self._explore_read_note(
                        disk, clearance, legacy_privacy, root=resolved_root
                    )
                    parsed = _parse_markdown_explore(body)
                    item["path"] = rel
                    item["headings"] = parsed["headings"]
                    item["sections"] = parsed["sections"]
                    item["links"] = parsed["links"]
                    item["content_chars"] = parsed["content_chars"]
                    if related_idx is not None:
                        neighbors: list[dict[str, Any]] = []
                        for n in related_idx.related("notes", rel, limit=10):
                            if not isinstance(n, Mapping) or n.get("source") not in (
                                "notes",
                                "notes_sections",
                            ):
                                continue
                            n_path = n.get("path") or (
                                n.get("id") if n.get("source") == "notes" else None
                            )
                            if n_path and _compat_note_admitted(
                                resolved_root,
                                str(n_path),
                                clearance,
                                legacy_privacy,
                                get_path_map=get_path_map,
                            ):
                                neighbors.append(dict(n))
                        item["graph"] = neighbors
            except Exception as exc:
                had_read_error = True
                if isinstance(exc, FileNotFoundError):
                    safe_msg = "not found"
                elif use_gateway_read:
                    if isinstance(exc, TimeoutError):
                        safe_msg = "notes gateway read timed out"
                    elif isinstance(exc, ValueError) and str(exc) == "file exceeds maximum size":
                        safe_msg = "file exceeds maximum size"
                    else:
                        safe_msg = "notes gateway read failed"
                else:
                    safe_msg = _sanitize_err(str(exc), self._root, notes_root, exc=exc)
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

    def _source_excluded(self, name: str) -> bool:
        """Non-empty caller allowlist that does not name ``name`` exactly."""

        allowed = self._allowed_sources
        return bool(allowed) and name not in allowed

    def _pointer_public_name(self, adapter: LoadedAdapter) -> str | None:
        """Declared ``SPEC.source_name`` is the public id. Config cannot rename it.

        With no declaration the identity is always ``adapter_<index>``.
        The provider ``name`` and ``options.label`` are not an identity, and a
        written ``source`` is only a label. Self-reporting a built-in name
        (``manual`` included) returns ``None`` so the caller degrades that item
        as ``adapter_<index>`` and does not run it.
        """

        blocked = _POINTER_RESERVED_NAMES | {"manual"}
        declared = adapter.declared_source
        if isinstance(declared, str) and declared and declared not in blocked:
            return declared
        raw = getattr(adapter.provider, "name", None)
        if isinstance(raw, str) and raw in blocked:
            return None
        return f"adapter_{adapter.index}"

    def _begin_pointer_adapters(
        self,
        repository: Repository,
        vault_yaml: VaultYamlSnapshot,
        recall_wiring: RecallWiring,
        *,
        query: str,
        limit: int,
    ) -> tuple[
        list[tuple[str, LoadedAdapter, Any]],
        list[FailedAdapter],
        tuple[LoadedAdapter, ...],
    ]:
        """Load adapters per entry and start pointer calls before the memory kernel."""

        config = vault_yaml.config if isinstance(vault_yaml.config, Mapping) else {}
        indexed, parse_failed = parse_entries_isolated(config)
        # An allowlisted-out source is not loaded and is not a fault.
        # A written ``source`` is not the identity of an undeclared adapter, so
        # keep the entry when ``adapter_<index>`` itself is on the allowlist.
        visible = [
            (idx, entry)
            for idx, entry in indexed
            if not (
                entry.source
                and self._source_excluded(entry.source)
                and self._source_excluded(f"adapter_{idx}")
            )
        ]
        parse_failed = tuple(item for item in parse_failed if not self._source_excluded(item.name))
        loaded, load_failed = load_adapters_isolated(
            [entry for _, entry in visible],
            root=repository.root,
            embedder=self._embedder,
            taken=("fts", "hybrid") if self._embedder is not None else ("fts",),
            indices=[idx for idx, _ in visible],
        )
        # No pointer in the list: this is the 0.8.1 memory-adapter contract.
        # One bad entry fail-closes the recall as config_error and does not
        # publish the raw code. A pointer list keeps per-item isolation.
        if not _recall_list_has_pointer(config, loaded):
            fatal = next(
                (
                    item
                    for item in (*parse_failed, *load_failed)
                    if item.code in _MEMORY_FAIL_CLOSED_CODES
                ),
                None,
            )
            if fatal is not None:
                raise RecallConfigError(fatal.code) from None
        failures: list[FailedAdapter] = [*parse_failed, *load_failed]
        jobs: list[tuple[str, LoadedAdapter, Any]] = []
        memory: list[LoadedAdapter] = []
        seen: set[str] = {item.name for item in failures}
        for adapter in loaded:
            if not callable(getattr(adapter.provider, "search_pointers", None)):
                memory.append(adapter)
                continue
            if adapter.weight <= 0:
                continue
            public = self._pointer_public_name(adapter)
            if public is None or public in seen:
                fail_name = f"adapter_{adapter.index}"
                failures.append(FailedAdapter(fail_name, "duplicate_name"))
                seen.add(fail_name)
                continue
            seen.add(public)
            if self._source_excluded(public):
                continue
            fallback_timeout = (
                adapter.timeout_seconds
                if adapter.timeout_seconds is not None
                else DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS
            )
            handle = _start_pointer_adapter(
                adapter,
                query=query,
                limit=limit,
                timeout=recall_wiring.timeout_for(public, fallback_timeout),
                tenant=self._tenant,
                runner=self._pointer_adapter_runner,
            )
            jobs.append((public, adapter, handle))
        return jobs, failures, tuple(memory)

    def _finish_pointer_adapters(
        self,
        jobs: list[tuple[str, LoadedAdapter, Any]],
        failures: list[FailedAdapter],
        *,
        clearance: frozenset[str] | None,
    ) -> tuple[
        list[tuple[str, float, list[dict[str, Any]], bool]],
        list[str],
        list[SourceScope],
    ]:
        """Wait out pointer calls. Published ``score`` stays the provider value."""

        scopes: list[SourceScope] = []
        extras: list[str] = []
        channels: list[tuple[str, float, list[dict[str, Any]], bool]] = []

        def _blocked(name: str) -> bool:
            return self._source_excluded(name)

        for failed in failures:
            if _blocked(failed.name):
                continue
            label = _safe_health_label(failed.name)
            if failed.code in {"bad_weight", "bad_timeout", "config_error"}:
                scopes.append(SourceScope(failed.name, "error", failed.code, 0, 0, 0))
                if failed.code == "config_error":
                    continue
            else:
                scopes.append(
                    SourceScope(
                        failed.name,
                        "unavailable",
                        f"source_error:{label}",
                        0,
                        0,
                        0,
                    )
                )
            extras.append(f"source_unavailable:{label}")
            extras.append(f"source_error:{label}")
        for public, adapter, handle in jobs:
            if _blocked(public):
                continue
            label = _safe_health_label(public)
            result = handle.wait()
            if result.status == "ok":
                admitted: list[dict[str, Any]] = []
                for raw in result.rows:
                    clean, _withheld = _sanitize_pointer_row(
                        raw,
                        source_name=public,
                        clearance=clearance,
                    )
                    if clean is None or _blocked(str(clean.get("source") or "")):
                        continue
                    admitted.append(clean)
                scopes.append(
                    SourceScope(
                        public,
                        "ok",
                        "",
                        len(result.rows),
                        result.elapsed_ms,
                        len(admitted),
                    )
                )
                channels.append((public, 0.5 * float(adapter.weight), admitted, True))
                continue
            if result.status == "unavailable" and result.code == "index_stale":
                scopes.append(
                    SourceScope(
                        public,
                        "unavailable",
                        "unavailable:index_stale",
                        0,
                        result.elapsed_ms,
                        0,
                    )
                )
                extras.append(f"source_unavailable:{label}")
                continue
            if result.status == "unavailable":
                scopes.append(
                    SourceScope(
                        public,
                        "unavailable",
                        f"source_unavailable:{label}",
                        0,
                        result.elapsed_ms,
                        0,
                    )
                )
                extras.append(f"source_unavailable:{label}")
                continue
            if result.status == "timeout":
                scopes.append(
                    SourceScope(
                        public,
                        "timeout",
                        f"source_timeout:{label}",
                        0,
                        result.elapsed_ms,
                        0,
                    )
                )
                extras.append(f"source_unavailable:{label}")
                extras.append(f"source_timeout:{label}")
                continue
            if result.status == "busy":
                scopes.append(
                    SourceScope(
                        public,
                        "busy",
                        f"source_busy:{label}",
                        0,
                        result.elapsed_ms,
                        0,
                    )
                )
                extras.append(f"source_unavailable:{label}")
                extras.append(f"source_busy:{label}")
                continue
            scopes.append(
                SourceScope(
                    public,
                    "error",
                    f"source_error:{label}",
                    0,
                    result.elapsed_ms,
                    0,
                )
            )
            extras.append(f"source_unavailable:{label}")
            extras.append(f"source_error:{label}")
        return channels, extras, scopes

    def _compat_recall(
        self,
        args: dict[str, Any],
        *,
        started_mono: float | None = None,
    ) -> dict[str, Any]:
        if started_mono is None:
            started_mono = time.monotonic()
        try:
            validate_compat_tool_app_args(args)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        tier = args.get("tier", "fast")
        if tier not in TIERS:
            return {"ok": False, "error": "tier"}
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

        now = datetime.now(UTC)
        clearance = self._active_clearance()
        legacy_privacy = LEGACY_PRIVACY_FALLBACK
        caller_app = self._bound_caller_app()
        current_session_id = os.environ.get(SESSION_ID_ENV, "").strip()
        weights = _INTENT_WEIGHTS[intent]

        # A changed config is read on a bounded worker. Until it completes, the last
        # validated total is the only explicit budget the server can enforce.
        cached_wiring: RecallWiring | None = self._runtime.fleet_recall_cached_wiring()
        config_timeout = (
            cached_wiring.total_timeout_seconds
            if cached_wiring is not None and cached_wiring.total_timeout_set
            else self._runtime.total_timeout
        )

        def load_config() -> tuple[
            Repository,
            VaultYamlSnapshot,
            RecallWiring,
            NotesGatewayState | None,
        ]:
            try:
                repo = self._repo()
            except VaultYamlReadError as exc:
                raise RecallConfigError(exc.code) from None
            except OSError:
                raise RecallConfigError("config_unreadable") from None
            snapshot, wiring = self._runtime.fleet_recall_config(repo)
            config_flag(snapshot.config, "privacy", "missing_default_unified", default=True)
            return repo, snapshot, wiring, self._notes_state_for_snapshot(snapshot)

        config_deadline = started_mono + config_timeout
        repository: Repository | None = None
        vault_yaml: VaultYamlSnapshot | None = None
        recall_wiring: RecallWiring | None = None
        wiring_error: RecallAdapterError | None = None
        gw_state = self._notes_gateway_state
        config_status, config_result = self._notes_gateway_runner.submit(
            load_config,
            key="recall:configuration",
        ).wait(config_deadline)
        if config_status == "ok":
            repository, vault_yaml, recall_wiring, gw_state = config_result
        elif config_status == "error":
            if not isinstance(config_result, RecallAdapterError):
                raise config_result
            wiring_error = config_result

        unified = (
            config_flag(vault_yaml.config, "privacy", "missing_default_unified", default=True)
            if vault_yaml is not None
            else True
        )
        unified_token = bind_unified(unified)
        try:
            return self._compat_recall_run(
                tier=tier,
                explicit_tier="tier" in args,
                started_mono=started_mono,
                query=query,
                intent=intent,
                limit=limit,
                since_dt=since_dt,
                since_iso=since_iso,
                now=now,
                clearance=clearance,
                legacy_privacy=legacy_privacy,
                caller_app=caller_app,
                current_session_id=current_session_id,
                weights=weights,
                cached_wiring=cached_wiring,
                config_status=config_status,
                repository=repository,
                vault_yaml=vault_yaml,
                recall_wiring=recall_wiring,
                wiring_error=wiring_error,
                gw_state=gw_state,
            )
        finally:
            reset_unified(unified_token)

    def _compat_recall_run(
        self,
        *,
        tier: str,
        explicit_tier: bool,
        started_mono: float,
        query: str,
        intent: str,
        limit: int,
        since_dt: datetime | None,
        since_iso: str | None,
        now: datetime,
        clearance: frozenset[str],
        legacy_privacy: str,
        caller_app: str,
        current_session_id: str,
        weights: Mapping[str, float],
        cached_wiring: RecallWiring | None,
        config_status: str,
        repository: Repository | None,
        vault_yaml: VaultYamlSnapshot | None,
        recall_wiring: RecallWiring | None,
        wiring_error: RecallAdapterError | None,
        gw_state: NotesGatewayState | None,
    ) -> dict[str, Any]:

        resolved_root = repository.root if repository is not None else self._root
        limits = recall_wiring or cached_wiring or RecallWiring()
        total_cap = limits.max_inflight if limits.max_inflight_set else None
        recall_deadline = (
            started_mono + limits.total_timeout_seconds if limits.total_timeout_set else math.inf
        )
        memory_deadline = min(
            recall_deadline,
            started_mono + limits.timeout_for("memory", math.inf),
        )

        def wiring_reason(exc: RecallAdapterError) -> str:
            # Config and load failures share one public token. Other adapter
            # codes (for example a shadow-log failure) stay as their own reason.
            return public_config_token(exc) or exc.code

        def run_source(
            source: str,
            search: Callable[[], Any],
            *,
            error_status: Literal["error", "unavailable"] = "error",
            error_reason: str = "",
            deadline: float = math.inf,
            grace_seconds: float = 0.0,
        ) -> tuple[SourceScope, Any]:
            if wiring_error is not None:
                return SourceScope(source, "error", wiring_reason(wiring_error), 0, 0, 0), None
            if config_status != "ok":
                return SourceScope(source, "timeout", f"source_timeout:{source}", 0, 0, 0), None
            began = time.monotonic()
            cutoff = min(
                recall_deadline,
                deadline,
                started_mono + limits.timeout_for(source, math.inf),
            )
            if began >= cutoff:
                return SourceScope(source, "timeout", f"source_timeout:{source}", 0, 0, 0), None
            pending = self._notes_gateway_runner.submit(
                search,
                registry=self._runtime.recall_inflight,
                key=f"source:{source}",
                total_limit=total_cap,
            )
            status, value = pending.wait(cutoff)
            if status == "timeout" and grace_seconds > 0.0 and source in _RECALL_GRACE_SOURCES:
                grace = min(
                    grace_seconds,
                    max(0.0, recall_deadline + RECALL_WORKER_GRACE_SECONDS - time.monotonic()),
                )
                if grace > 0.0:
                    done_event = threading.Event()
                    pending.add_done_callback(done_event.set)
                    done_event.wait(grace)
            elapsed = int((time.monotonic() - began) * 1000)
            if status == "ok":
                return SourceScope(source, "ok", "", 0, elapsed, 0), value
            if status == "timeout" or (status == "error" and isinstance(value, TimeoutError)):
                reason = f"source_timeout:{source}"
                return SourceScope(source, "timeout", reason, 0, elapsed, 0), None
            if status == "busy":
                return SourceScope(source, "busy", f"source_busy:{source}", 0, elapsed, 0), None
            reason = error_reason or f"source_error:{source}"
            return SourceScope(source, error_status, reason, 0, elapsed, 0), None

        ontology_info: dict[str, Any] = {"expanded": [], "matched_oids": []}
        lifecycle: Lifecycle | None = None
        meta_index_stale = config_status != "ok"

        withheld_privacy_ids: set[str] = set()
        withheld_tenant_ids: set[str] = set()
        withheld_retired_ids: set[str] = set()
        withheld_other_ids: set[str] = set()
        withheld_note_paths: set[str] = set()
        own_session_excluded = 0

        # Remote notes can overlap memory unless the request has a single worker slot.
        injected_gw = self._notes_gateway
        has_gw_config_error = gw_state is not None and gw_state.status == "config_error"
        config_read_failed = (
            wiring_error is not None and wiring_error.code in _VAULT_CONFIG_READ_ERRORS
        )
        use_remote_notes_gw = (
            gw_state.status == "ready" if gw_state is not None else self._has_remote_notes_gateway()
        )
        notes_limit = min(20, max(limit * 2, 10))
        notes_pending: (
            PendingGatewayCall[tuple[list[dict[str, Any]], set[str], int, bool]] | None
        ) = None
        notes_deadline: float | None = None

        def search_remote_notes() -> tuple[list[dict[str, Any]], set[str], int, bool]:
            assert notes_deadline is not None
            cutoff = notes_deadline
            raw = self._invoke_gateway_search(
                injected_gw,
                query,
                notes_limit,
                {"query": query, "limit": notes_limit, "source": "qmd"},
            )
            if not isinstance(raw, Mapping) or raw.get("ok") is False:
                raise TypeError("invalid notes gateway response")
            raw_items = raw.get("results")
            if raw_items is not None and not isinstance(raw_items, (list, tuple)):
                raise TypeError("invalid notes gateway results")
            if time.monotonic() >= cutoff:
                raise TimeoutError
            gw_clearance = self._notes_gateway_clearance()
            gw_legacy = self._qmd_legacy_privacy(recall_wiring, vault_yaml=vault_yaml)
            hits: list[dict[str, Any]] = []
            withheld: set[str] = set()
            for item in raw_items or ():
                if time.monotonic() >= cutoff:
                    raise TimeoutError
                norm_hit, withheld_path = self._normalize_gateway_hit(
                    item,
                    source_name="notes",
                    clearance=gw_clearance,
                    legacy_privacy=gw_legacy,
                )
                if withheld_path is not None:
                    withheld.add(withheld_path)
                elif norm_hit is not None:
                    hits.append(
                        {
                            "source": "notes",
                            "path": norm_hit["path"],
                            "title": norm_hit["title"],
                            "snippet": norm_hit["snippet"][:400],
                            "providers": ["notes"],
                        }
                    )
            raw_errors = raw.get("errors")
            has_errors = bool(raw.get("degraded")) or (
                isinstance(raw_errors, (list, tuple))
                and any(str(error).strip() for error in raw_errors)
            )
            return hits, withheld, len(raw_items or ()), has_errors

        def start_remote_notes(
            *,
            wait_for_slot: bool = False,
        ) -> PendingGatewayCall[tuple[list[dict[str, Any]], set[str], int, bool]] | None:
            nonlocal notes_deadline
            if not use_remote_notes_gw or config_status != "ok":
                return None
            submitted = time.monotonic()
            if notes_deadline is None:
                notes_deadline = min(
                    recall_deadline,
                    started_mono + limits.timeout_for("notes", math.inf),
                    submitted + self._notes_gateway_timeout(),
                )
            if submitted >= notes_deadline:
                return None
            return self._notes_gateway_runner.submit(
                search_remote_notes,
                registry=self._runtime.recall_inflight,
                total_limit=total_cap,
                reservation_deadline=notes_deadline if wait_for_slot else None,
            )

        if total_cap != 1:
            notes_pending = start_remote_notes()

        # 1) Memory source via RecallKernel (+ ontology-expanded fallback query)
        scope_rows: list[SourceScope] = []
        memory_hits_list: list[dict[str, Any]] = []
        progress_events: list[dict[str, Any]] = []

        retired_matches: dict[str, str] = {}

        def prepare_memory_recall() -> tuple[dict[str, Any], _FleetSearchAdmission, bool, Any]:
            assert repository is not None and vault_yaml is not None
            legacy = legacy_default_from_config(vault_yaml.config)
            if time.monotonic() >= memory_deadline:
                raise TimeoutError
            ontology = _expand_ontology_terms(resolved_root, query, vault_yaml)
            if time.monotonic() >= memory_deadline:
                raise TimeoutError
            loaded, wiring_failed = self._load_lifecycle_strict(repository, wiring=recall_wiring)
            if time.monotonic() >= memory_deadline:
                raise TimeoutError
            # A rebuild waits for the vault lock. If another process holds it, this
            # worker must end at the memory deadline, not sit on its slot until the
            # holder lets go (that starved every later request with source_busy).
            with bounded_lock_wait(memory_deadline):
                self._runtime.ensure_index(repository)
            if time.monotonic() >= memory_deadline:
                raise TimeoutError
            admission = _FleetSearchAdmission(
                tenant=self._tenant,
                allowed_sources=self._allowed_sources,
                clearance=clearance,
                legacy_privacy=legacy,
                lifecycle=loaded,
                now=now,
                since=since_dt,
            )
            kernel_extra: dict[str, Any] = {}
            if memory_adapters is not None:
                kernel_extra["preloaded_adapters"] = memory_adapters
            kernel = self._runtime.build_recall_kernel(
                repository,
                include_history=False,
                include_builtin=True,
                cjk_short_admission=admission.short_cjk(resolved_root, retired_matches),
                adapter_candidate_admit=functools.partial(
                    admission.adapter_candidate_decision,
                    resolved_root,
                ),
                wiring=recall_wiring,
                vault_yaml=vault_yaml,
                **kernel_extra,
            )
            if tier != "fast":
                kernel.candidate_admit_for_query = lambda _query: functools.partial(
                    admission.adapter_candidate_decision, resolved_root,
                )
            return ontology, admission, wiring_failed, kernel

        pointer_jobs: list[tuple[str, LoadedAdapter, Any]] = []
        pointer_failures: list[FailedAdapter] = []
        memory_adapters: tuple[LoadedAdapter, ...] | None = None
        if (
            config_status == "ok"
            and repository is not None
            and vault_yaml is not None
            and recall_wiring is not None
            and recall_wiring.adapters_in_primary
        ):
            try:
                pointer_jobs, pointer_failures, memory_adapters = self._begin_pointer_adapters(
                    repository,
                    vault_yaml,
                    recall_wiring,
                    query=query,
                    limit=limit,
                )
            except RecallAdapterError as exc:
                wiring_error = exc

        shadow_boundary: RecallBoundary | None = None
        admission: _FleetSearchAdmission | None = None
        preparation_status = config_status
        try:
            if wiring_error is not None:
                raise wiring_error
            if config_status != "ok" or time.monotonic() >= memory_deadline:
                raise TimeoutError
            preparation = self._notes_gateway_runner.submit(
                prepare_memory_recall,
                registry=self._runtime.recall_inflight,
                key="source:memory_setup",
                total_limit=total_cap,
            )
            preparation_status, prepared = preparation.wait(memory_deadline)
            if preparation_status in ("timeout", "busy"):
                raise TimeoutError
            if preparation_status == "error":
                if isinstance(prepared, Exception):
                    raise prepared
                raise RuntimeError("memory recall setup failed")
            ontology_info, admission, wiring_failed, kernel = prepared
            lifecycle, legacy_privacy = admission.lifecycle, admission.legacy_privacy
            meta_index_stale = wiring_failed or bool(lifecycle is not None and lifecycle.unreadable)
            boundary = RecallBoundary(
                tier=tier,
                filters=FilterPolicy(
                    tenant=self._tenant,
                    privacy_clearance=GRANTABLE_PRIVACY,
                    allowed_sources=self._allowed_sources,
                    include_history=False,
                    check_privacy=False,
                    check_status=False,
                    temporal_mode="index",
                    change_event_mode="exclude",
                ),
                limit=min(50, max(limit * 3, 20)),
                sources=(
                    tuple(dict.fromkeys((*kernel.providers, *HEAVY_SOURCES)))
                    if tier == "accurate"
                    else tuple(kernel.providers)
                ),
                scope="memories",
                intent=intent,
                total_timeout_seconds=limits.total_timeout_seconds,
                deadline_monotonic=memory_deadline if math.isfinite(memory_deadline) else None,
                source_deadlines=tuple(
                    (name, started_mono + limits.timeout_for(name, math.inf))
                    for name in kernel.providers
                    if limits.timeout_for(name, math.inf) < math.inf
                ),
            )
            if tier != "fast":
                policy_clearance = (
                    GRANTABLE_PRIVACY if "local-private" in clearance else frozenset({"none"})
                )
                boundary = replace(
                    boundary,
                    filters=FilterPolicy(
                        tenant=self._tenant,
                        privacy_clearance=policy_clearance,
                        allowed_sources=self._allowed_sources,
                        check_privacy=True,
                        temporal_mode="strict",
                    ),
                )
            if limits.provider_timeout_set or limits.source_timeouts:
                boundary = replace(
                    boundary,
                    timeout_seconds=max(
                        limits.provider_timeout_seconds,
                        *(seconds for _, seconds in limits.source_timeouts),
                        0.0,
                    ),
                )
            outcome = kernel.search(query, boundary)
            # Record the boundary before the progress prefilter. File reads
            # run on the memory source worker below, so a blocked read still
            # ends as this request's memory timeout and the on-mode shadow
            # line keeps this boundary's degraded row.
            shadow_boundary = boundary
            # The progress kernel keeps five events on the memory-scoped page.
            # With or without since, choose the 50-candidate budget here.
            # Events this caller cannot see are dropped before the middle page
            # (``boundary.limit``). A since bound also drops older events there.
            # The live projection checks the same predicate, and the timestamp,
            # again on the parse this loop returns. More than 50 invisible
            # events can still hide a later visible one.
            progress_candidates: Sequence[Any] = ()
            if intent == PROGRESS_INTENT:
                wide_events = kernel.search(
                    query,
                    replace(boundary, scope="events", intent=None, limit=50),
                )
                # ``scope="events"`` places that budget on ``hits``. An empty
                # budget must not erase events the memory-scoped progress
                # round already returned; those rows are filtered on the
                # worker under the same deadline.
                progress_candidates = wide_events.hits or outcome.events

                def _visible_progress_event(live: _LiveMemory) -> bool:
                    return _progress_event_visible(
                        live,
                        tenant=self._tenant,
                        allowed_sources=self._allowed_sources,
                        clearance=clearance,
                        legacy_privacy=legacy_privacy,
                        lifecycle=lifecycle,
                        now=now,
                    )

            scope_rows.extend(row for row in outcome.scope if row.source != "events")
            cand_hits = list(outcome.hits)
            admission_rejections = dict(outcome._admission_rejections)

            if tier == "fast" and ontology_info["expanded"] and time.monotonic() < memory_deadline:
                exp_query = " ".join([query, *ontology_info["expanded"][:5]])[:500]
                try:
                    exp_outcome = kernel.search(exp_query, boundary)
                    for memory_id, reason in exp_outcome._admission_rejections:
                        admission_rejections.setdefault(memory_id, reason)
                    seen_mem = {h.memory_id for h in cand_hits}
                    for h in exp_outcome.hits:
                        if h.memory_id not in seen_mem:
                            cand_hits.append(h)
                            seen_mem.add(h.memory_id)
                except Exception:
                    pass

            if time.monotonic() >= memory_deadline:
                raise TimeoutError

            def collect_live_hits() -> tuple[
                list[dict[str, Any]],
                list[dict[str, Any]],
                set[str],
                set[str],
                set[str],
                set[str],
            ]:
                memory_hits_list: list[dict[str, Any]] = []
                progress_events: list[dict[str, Any]] = []
                rejected = admission_rejections.copy()
                # A hit whose live file is gone (or refused by the strict parse)
                # is counted by its recovered privacy only while the switch is
                # on; ``false`` restores the v0.8.2 ``other``, as Fleet
                # ``memory_search`` gates the same branch.
                missing_unified = vault_yaml is None or config_flag(
                    vault_yaml.config, "privacy", "missing_default_unified", default=True
                )

                for hit in cand_hits:
                    if time.monotonic() >= memory_deadline:
                        raise TimeoutError
                    mem_path = resolved_root / "memories" / f"{hit.memory_id}.md"
                    try:
                        live = _inspect_live_memory_file(
                            mem_path,
                            resolved_root,
                            legacy_privacy=legacy_privacy,
                            expected_id=hit.memory_id,
                        )
                    except FileNotFoundError:
                        if not missing_unified:
                            rejected[hit.memory_id] = "other"
                            continue
                        level = _disappeared_privacy_level(
                            resolved_root, hit.memory_id, legacy_privacy
                        )
                        if not admits(clearance, level):
                            rejected[hit.memory_id] = "privacy"
                        else:
                            rejected[hit.memory_id] = "other"
                        continue
                    if time.monotonic() >= memory_deadline:
                        raise TimeoutError
                    fm = live.frontmatter
                    reason, okf, sup_by = admission.project_row(live)
                    if reason is not None:
                        rejected[live.memory_id] = reason
                        continue
                    rejected.pop(live.memory_id, None)
                    doc_ts = _recall_document_timestamp(fm)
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
                            "okf": okf,
                        }
                    )

                if intent == PROGRESS_INTENT:
                    if time.monotonic() >= memory_deadline:
                        raise TimeoutError
                    progress_events_source, progress_event_lives = _events_since_before_page(
                        progress_candidates,
                        root=resolved_root,
                        since=since_dt,
                        legacy_privacy=legacy_privacy,
                        page=boundary.limit,
                        deadline=memory_deadline,
                        visible=_visible_progress_event,
                    )
                    seen_prog_ev: set[str] = set()
                    for ev in progress_events_source:
                        if time.monotonic() >= memory_deadline:
                            raise TimeoutError
                        if not ev.memory_id or ev.memory_id in seen_prog_ev:
                            continue
                        seen_prog_ev.add(ev.memory_id)
                        live_ev = progress_event_lives.get(ev.memory_id)
                        if live_ev is None:
                            try:
                                live_ev = _inspect_live_memory_file(
                                    resolved_root / "memories" / f"{ev.memory_id}.md",
                                    resolved_root,
                                    legacy_privacy=legacy_privacy,
                                    expected_id=ev.memory_id,
                                )
                            except FileNotFoundError:
                                continue
                        if time.monotonic() >= memory_deadline:
                            raise TimeoutError
                        ev_fm = live_ev.frontmatter
                        if not _progress_event_visible(
                            live_ev,
                            tenant=self._tenant,
                            allowed_sources=self._allowed_sources,
                            clearance=clearance,
                            legacy_privacy=legacy_privacy,
                            lifecycle=lifecycle,
                            now=now,
                        ):
                            continue
                        if since_dt is not None:
                            event_ts = _recall_document_timestamp(ev_fm)
                            if event_ts is not None and event_ts < since_dt:
                                continue
                        progress_events.append(
                            {
                                "id": live_ev.memory_id,
                                "title": str(ev_fm.get("title") or ""),
                                "kind": CHANGE_EVENT_KIND,
                                "recorded_at": readonly.recorded_at_text(ev_fm),
                            }
                        )
                withheld: dict[str, set[str]] = {
                    category: set() for category in health.WITHHELD_CATEGORIES
                }
                for memory_id, reason in rejected.items():
                    if reason == "since":
                        continue
                    category = (
                        "retired"
                        if reason == "compat_retired"
                        else health.withheld_category(reason)
                    )
                    withheld[category].add(memory_id)
                return (
                    memory_hits_list,
                    progress_events,
                    withheld["privacy"],
                    withheld["tenant"],
                    withheld["retired"],
                    withheld["other"],
                )

            if cand_hits or outcome.events or admission_rejections:
                live_scope, live_result = run_source(
                    "memory",
                    collect_live_hits,
                    deadline=memory_deadline,
                )
                if live_result is None:
                    scope_rows.append(live_scope)
                else:
                    (
                        memory_hits_list,
                        progress_events,
                        withheld_privacy_ids,
                        withheld_tenant_ids,
                        withheld_retired_ids,
                        withheld_other_ids,
                    ) = live_result
        except RecallAdapterError as exc:
            scope_rows.append(SourceScope("memory", "error", wiring_reason(exc), 0, 0, 0))
        except TimeoutError:
            if preparation_status == "busy":
                scope_rows.append(SourceScope("memory", "busy", "source_busy:memory", 0, 0, 0))
            else:
                scope_rows.append(
                    SourceScope(
                        "memory",
                        "timeout",
                        "source_timeout:memory",
                        0,
                        0,
                        0,
                    )
                )
        except Exception:
            scope_rows.append(SourceScope("memory", "error", "error", 0, 0, 0))

        # Local notes and conversations also spend the remaining request budget.
        note_hits_list: list[dict[str, Any]] = []
        notes_fallback_used = False
        notes_scope_row: SourceScope | None = None
        if (
            not has_gw_config_error
            and not use_remote_notes_gw
            and (limits.notes is not None or _is_local_notes_gateway(injected_gw))
        ):

            def search_local_notes() -> tuple[list[dict[str, Any]], set[str], bool, int] | None:
                assert repository is not None
                backend = self._notes_backend(
                    repository,
                    wiring=recall_wiring,
                    vault_yaml=vault_yaml,
                )
                if backend is None:
                    return None
                notes_root, notes_index, notes_legacy, _ = backend
                withheld: set[str] = set()

                def admit_path(path: str) -> bool:
                    return _compat_note_admitted(notes_root, path, clearance, notes_legacy)

                def admit_recall_note(nhit: NoteHit) -> bool:
                    if admit_path(nhit.path):
                        return True
                    withheld.add(nhit.path)
                    return False

                notes_ret = NotesRetriever(
                    notes_index,
                    config=RetrievalConfig(mode="hybrid", candidates=50, final_k=notes_limit),
                    allow_remote=self._runtime.embedding_allow_remote(
                        repository,
                        vault_yaml=vault_yaml,
                    ),
                    admit=admit_recall_note,
                )
                note_scope: dict[str, Any] = (
                    {"path_admit": admit_path} if readonly.has_cjk(query) else {}
                )
                result = notes_ret.search(
                    query,
                    limit=notes_limit,
                    since=since_dt.timestamp() if since_dt is not None else None,
                    **note_scope,
                )
                hits = [
                    {
                        "source": "notes",
                        "path": hit.path,
                        "title": hit.title,
                        "heading": hit.heading,
                        "snippet": hit.content[:400],
                        "providers": ["notes"],
                    }
                    for hit in result.hits
                    if admit_recall_note(hit)
                ]
                fallback = bool(
                    result.degraded
                    and result.mode_used == "fts"
                    and notes_index.embedder is not None
                )
                return hits, withheld, fallback, result.candidates

            notes_scope_row, local_result = run_source("notes", search_local_notes)
            if local_result is not None:
                note_hits_list, withheld_note_paths, notes_fallback_used, candidates = local_result
                notes_scope_row = replace(
                    notes_scope_row,
                    candidate_count=candidates,
                    hit_count=len(note_hits_list),
                )
            elif notes_scope_row.status == "ok":
                notes_scope_row = None

        conv_hits_list: list[dict[str, Any]] = []
        conv_scope_row: SourceScope | None = None
        caller_ready = bool(
            caller_app
            and caller_app.strip().lower() != "operator"
            and not self._operator_init_rejected
            and not getattr(self.gateway, "_operator_init_rejected", False)
        )

        def search_conversations() -> tuple[list[dict[str, Any]], int, int] | None:
            cfg = _read_vault_yaml_safe(resolved_root, vault_yaml)
            if not cfg.get("conversation_store"):
                return None
            cutoff = min(
                recall_deadline,
                started_mono + limits.timeout_for("conversations", math.inf),
            )
            if time.monotonic() >= cutoff:
                raise TimeoutError
            if not caller_ready:
                return [], 0, 0
            assert repository is not None and vault_yaml is not None
            share = self._runtime.conversation_share(
                caller_app,
                repository=repository,
                vault_yaml=vault_yaml,
            )
            source = getattr(share, "source", None)
            if source is not None and hasattr(source, "deadline"):
                # Interrupt the store query at the cutoff this source is awaited
                # for, so an abandoned search frees its slot and read lock.
                source.deadline = cutoff
            result = share.search(
                query,
                since=since_iso,
                limit=min(50, max(limit * 3, 20)),
                offset=0,
            )
            raw_items = list(result.get("results") or [])
            hits = []
            excluded = 0
            for item in raw_items:
                if current_session_id and str(item.get("session_id") or "") == current_session_id:
                    excluded += 1
                    continue
                hits.append(
                    {
                        "source": "conversations",
                        "app": item.get("app"),
                        "session_id": item.get("session_id"),
                        "ref": item.get("ref"),
                        "role": item.get("role"),
                        "ts": item.get("ts"),
                        "snippet": item.get("snippet"),
                        "providers": ["conversations"],
                    }
                )
            return hits, excluded, len(raw_items)

        if config_status == "ok" and time.monotonic() < recall_deadline:
            conv_scope_row, conv_result = run_source(
                "conversations",
                search_conversations,
                error_status="unavailable",
                error_reason="conversations_unavailable",
            )
            if conv_result is not None:
                conv_hits_list, own_session_excluded, candidates = conv_result
                if caller_ready:
                    conv_scope_row = replace(
                        conv_scope_row,
                        candidate_count=candidates,
                        hit_count=len(conv_hits_list),
                    )
                else:
                    conv_scope_row = SourceScope(
                        "conversations",
                        "unavailable",
                        "no_caller_app",
                        0,
                        0,
                        0,
                    )
            elif conv_scope_row.status in {"ok", "busy"}:
                conv_scope_row = None

        # Make one bounded reservation attempt after the other sources if the first was busy.
        if use_remote_notes_gw and (notes_pending is None or notes_pending.busy):
            notes_pending = start_remote_notes(wait_for_slot=True)

        # Collect parallel remote notes gateway result (bounded by source timeout)
        if config_read_failed:
            notes_scope_row = SourceScope("notes", "error", "config_error", 0, 0, 0)
        elif gw_state is not None and has_gw_config_error:
            reason = (
                "config_error"
                if gw_state.error_code in {*_VAULT_CONFIG_READ_ERRORS, "config_changed"}
                else "source_error:notes"
            )
            notes_scope_row = SourceScope("notes", "error", reason, 0, 0, 0)
        elif use_remote_notes_gw and notes_pending is None:
            if wiring_error is not None:
                notes_scope_row = SourceScope("notes", "error", "source_error:notes", 0, 0, 0)
            else:
                notes_scope_row = SourceScope("notes", "timeout", "source_timeout:notes", 0, 0, 0)
        elif notes_pending is not None:
            assert notes_deadline is not None
            n_status, n_val = notes_pending.wait(notes_deadline)
            elapsed_notes_ms = int((time.monotonic() - notes_pending.started_monotonic) * 1000)
            if n_status in ("busy", "timeout") or (
                n_status == "error" and isinstance(n_val, TimeoutError)
            ):
                notes_scope_row = SourceScope(
                    "notes", "timeout", "source_timeout:notes", 0, elapsed_notes_ms, 0
                )
            elif n_status != "ok":
                notes_scope_row = SourceScope(
                    "notes", "error", "source_error:notes", 0, elapsed_notes_ms, 0
                )
            else:
                note_hits_list, withheld_note_paths, candidates, has_errors = n_val
                notes_scope_row = SourceScope(
                    "notes",
                    "error" if has_errors else "ok",
                    "source_error:notes" if has_errors else "",
                    candidates,
                    elapsed_notes_ms,
                    len(note_hits_list),
                )

        if notes_scope_row is not None:
            scope_rows.append(notes_scope_row)
        if conv_scope_row is not None:
            scope_rows.append(conv_scope_row)

        pointer_channels, pointer_extra_reasons, pointer_scopes = self._finish_pointer_adapters(
            pointer_jobs,
            pointer_failures,
            clearance=clearance,
        )
        scope_rows.extend(pointer_scopes)

        # RRF is the sort key. Memory, notes and conversations still publish that
        # key as score. Pointer rows keep the provider's raw score.
        fused_entries: list[tuple[float, int, str, dict[str, Any]]] = []
        channels: list[tuple[Any, float, list[dict[str, Any]], bool]] = [
            ("memory", weights["memory"], memory_hits_list, False),
            ("notes", weights["notes"], note_hits_list, False),
            ("conversations", weights["conversations"], conv_hits_list, False),
            *pointer_channels,
        ]
        for src_idx, (_cat, w, items_list, keep_raw_score) in enumerate(channels):
            for rank, item in enumerate(items_list, start=1):
                score = round(w / (60.0 + rank), 6)
                published = item if keep_raw_score else {**item, "score": score}
                fused_entries.append((score, rank, f"{src_idx}:{rank}", published))
        fused_entries.sort(key=lambda tup: (-tup[0], tup[1], tup[2]))
        final_results = [entry[3] for entry in fused_entries[:limit]]

        # Stale concept tagging (visible non-retired memories only)
        has_memory_hits = any(r.get("source") == "memory" for r in final_results)
        if has_memory_hits:
            metadata_deadline_on = _memory_metadata_deadline_enabled(vault_yaml)
            metadata_deadline = min(
                memory_deadline,
                started_mono + limits.timeout_for("memory_metadata", math.inf),
            )
            worker_metadata_deadline = (
                metadata_deadline
                if metadata_deadline_on and math.isfinite(metadata_deadline)
                else None
            )
            concept_scope, latest = run_source(
                "memory_metadata",
                functools.partial(
                    _collect_visible_concept_latest,
                    resolved_root,
                    tenant=self._tenant,
                    allowed_sources=self._allowed_sources,
                    clearance=clearance,
                    legacy_privacy=legacy_privacy,
                    lifecycle=lifecycle,
                    now=now,
                    deadline=worker_metadata_deadline,
                ),
                deadline=metadata_deadline,
                grace_seconds=RECALL_WORKER_GRACE_SECONDS if metadata_deadline_on else 0.0,
            )
            if latest is None:
                scope_rows.append(concept_scope)
            latest_by_concept = latest[0] if latest is not None else {}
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

        # Open-question labels on returned memory rows (add-fleet-recall-labels).
        label_rows = [row for row in final_results if row.get("source") == "memory"]
        if (
            label_rows
            and _fleet_recall_labels_enabled(vault_yaml)
            and repository is not None
            and admission is not None
            and shadow_boundary is not None
        ):
            # One instant is both the wait cutoff and the worker's deadline: the
            # worker checks it before each file, so a slow scan stops and frees
            # its slot when the caller stops waiting. It folds in every limit
            # ``run_source`` applies (the total and memory deadlines are in
            # ``memory_deadline``; ``source_timeouts.memory_labels`` here).
            labels_deadline = min(
                memory_deadline,
                time.monotonic() + FLEET_RECALL_LABELS_BUDGET_SECONDS,
                started_mono + limits.timeout_for("memory_labels", math.inf),
            )
            labels_scope, found_labels = run_source(
                "memory_labels",
                functools.partial(
                    open_question_labels_for,
                    repository,
                    [str(row.get("id") or "") for row in label_rows],
                    shadow_boundary.filters,
                    now=now,
                    # A question labels a row only when it could be a row itself
                    # (tenant, source, clearance, lifecycle); ``since`` is not a
                    # visibility rule, so it does not hide a question.
                    keep=_projection_keep(resolved_root, replace(admission, since=None)),
                    lifecycle=lifecycle,
                    deadline=labels_deadline,
                    relevant_only=True,
                    # A read refused mid-write (pending transaction) fails the
                    # step as ``source_error:memory_labels`` instead of
                    # silently dropping that file's labels.
                    raise_pending=True,
                    max_bytes=_MAX_MEMORY_FILE_BYTES,
                ),
                deadline=labels_deadline,
                grace_seconds=RECALL_WORKER_GRACE_SECONDS,
            )
            if found_labels is None:
                scope_rows.append(labels_scope)
            else:
                for row in label_rows:
                    extra = found_labels.get(str(row.get("id") or ""))
                    if extra:
                        row["recall_labels"] = [*row.get("recall_labels", ()), *extra]

        withheld_privacy = len(withheld_privacy_ids) + len(withheld_note_paths)
        withheld_tenant = len(withheld_tenant_ids)
        withheld_retired = len(withheld_retired_ids | retired_matches.keys())
        withheld_other = len(withheld_other_ids)

        by_source = health.source_breakdown_from_scope(scope_rows, hits=final_results)
        reasons: set[str] = set(pointer_extra_reasons)
        degraded_map: dict[str, str] = {}
        for srow in scope_rows:
            if srow.status != "ok":
                degraded_map[srow.source] = srow.reason or srow.status
                label = _safe_health_label(srow.source)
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
                label = _safe_health_label(srow.source)
                reasons.add(f"source_fallback:{label}")
        if notes_fallback_used:
            reasons.add("source_fallback:notes")
        if self._embedder is None:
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
            bool(scope_rows) and all(r.status != "ok" for r in scope_rows) and not final_results
        )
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
        if explicit_tier:
            from .search import tier_metadata

            payload.update(tier_metadata(tier, scope_rows))
        if intent == PROGRESS_INTENT:
            visible_events = progress_events
            if since_dt is not None:
                visible_events = []
                for event in progress_events:
                    recorded = _optional_iso_dt(event.get("recorded_at"))
                    if recorded is not None and recorded < since_dt:
                        continue
                    visible_events.append(event)
            payload["events"] = visible_events[:5]
        if (
            shadow_boundary is not None
            and admission is not None
            and repository is not None
            and limits.shadow_log is not None
            and limits.adapter_mode != "off"
        ):
            # Submit and return. On-mode uses the shared runner inside the
            # recorder; shadow mode schedules its own budget. Neither waits.
            self._record_compat_recall_shadow(
                repository,
                limits,
                shadow_boundary,
                query,
                memory_hits_list,
                degraded_map,
                started_mono,
                admission,
                vault_yaml=vault_yaml,
            )
        return payload

    def _record_compat_recall_shadow(
        self,
        repository: Repository,
        wiring: RecallWiring,
        boundary: RecallBoundary,
        query: str,
        memory_rows: Sequence[Mapping[str, Any]],
        degraded: Mapping[str, str],
        started: float,
        admission: _FleetSearchAdmission,
        *,
        vault_yaml: VaultYamlSnapshot | None = None,
        may_append: Callable[[], bool] | None = None,
    ) -> bool | None:
        unified = current_unified()

        def evaluate_adapters(deadline: float) -> tuple[list[str], dict[str, str]]:
            token = bind_unified(unified)
            try:
                kernel = self._runtime.build_recall_kernel(
                    repository,
                    include_builtin=False,
                    shadow=True,
                    wiring=wiring,
                    adapter_candidate_admit=functools.partial(
                        admission.adapter_candidate_decision,
                        repository.root,
                    ),
                    vault_yaml=vault_yaml,
                )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return [], {"shadow": "timeout"}
                shadow_boundary = replace(
                    boundary,
                    sources=tuple(kernel.providers),
                    intent=None,
                    total_timeout_seconds=remaining,
                    deadline_monotonic=deadline,
                    source_deadlines=(),
                )
                outcome = kernel.search(query, shadow_boundary)
                return outcome.ids, {
                    row.source: (
                        f"unavailable:{row.reason}" if row.status == "unavailable" else row.reason
                    )
                    for row in outcome.scope
                    if row.status != "ok"
                }
            finally:
                reset_unified(token)

        written: bool | None = self._runtime.record_recall_shadow(
            wiring,
            repository,
            query,
            "memory",
            [str(row["id"]) for row in memory_rows],
            degraded,
            started=started,
            timeout=boundary.total_timeout_seconds,
            evaluate=evaluate_adapters,
            keep=_projection_keep(repository.root, admission),
            may_append=may_append,
            vault_yaml=vault_yaml,
            log_runner=self._recall_log_runner,
            log_key="recall:shadow_log",
        )
        return written

    # --- (10)-(13) conversation_* + conversations_* -------------------------

    def _open_compat_share(self) -> tuple[str, Any, Mapping[str, str]]:
        if self._operator_init_rejected or getattr(self.gateway, "_operator_init_rejected", False):
            raise ValueError("'operator' is reserved; cannot access shared conversations")
        caller = self._bound_caller_app()
        if not caller:
            raise ValueError("conversation tools need the calling app")
        if caller.strip().lower() == "operator":
            raise ValueError("'operator' is not permitted")
        repository = self._repo()
        snapshot = self._runtime.vault_yaml_snapshot(repository.root)
        share = self._runtime.conversation_share(caller, repository=repository, vault_yaml=snapshot)
        return caller, share, load_compat_app_aliases(repository.root, snapshot=snapshot)

    @staticmethod
    def _normalize_optional_app_arg(
        val: Any,
        field: str,
        aliases: Mapping[str, str],
    ) -> str | None:
        checked = _check_app_name(val, field)
        if checked is None:
            return None
        try:
            mapped = normalize_compat_app_name(checked, aliases=aliases)
        except ValueError as exc:
            raise ValueError(f"invalid {field}") from exc
        return mapped or None

    def _compat_app_agent_args(
        self,
        args: dict[str, Any],
        aliases: Mapping[str, str],
    ) -> tuple[str | None, str | None]:
        app_norm = self._normalize_optional_app_arg(args.get("app"), "app", aliases)
        agent_norm = self._normalize_optional_app_arg(args.get("agent"), "agent", aliases)
        if app_norm is not None and agent_norm is not None and app_norm != agent_norm:
            raise ValueError("app and agent name different apps; pass one")
        return app_norm, agent_norm

    def _compat_conversation_list(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share, aliases = self._open_compat_share()
        app_norm, agent_norm = self._compat_app_agent_args(args, aliases)
        raw_since = args.get("since")
        since_dt = (
            _parse_iso_dt(raw_since, "since") if raw_since is not None and raw_since != "" else None
        )
        limit = _check_int(args.get("limit", 20), "limit", default=20, minimum=1, maximum=50)
        offset = _check_int(args.get("offset", 0), "offset", default=0, minimum=0)
        out = dict(
            share.list_sessions(
                app=app_norm,
                agent=agent_norm,
                since=str(raw_since).strip() if since_dt is not None else None,
                limit=limit,
                offset=offset,
            )
        )
        out["as_app"] = caller
        return out

    def _compat_conversation_search(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share, aliases = self._open_compat_share()
        app_norm, agent_norm = self._compat_app_agent_args(args, aliases)
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or "\x00" in raw_query:
            raise ValueError("query must be a string")
        raw_since = args.get("since")
        since_dt = (
            _parse_iso_dt(raw_since, "since") if raw_since is not None and raw_since != "" else None
        )
        limit = _check_int(args.get("limit", 10), "limit", default=10, minimum=1, maximum=50)
        offset = _check_int(args.get("offset", 0), "offset", default=0, minimum=0)

        extra: dict[str, Any] = {}
        for key in ("mode", "task_type", "outcome", "project", "component", "intent_like"):
            val = args.get(key)
            if val is not None and val != "":
                if not isinstance(val, str) or "\x00" in val:
                    raise ValueError(f"invalid {key}")
                extra[key] = val
        for key in ("windows", "window_turns"):
            if args.get(key) is not None:
                extra[key] = _check_int(args[key], key, minimum=0)
        if args.get("max_bytes") is not None:
            extra["max_bytes"] = _check_int(args["max_bytes"], "max_bytes", minimum=1)
        for key in ("archived_only", "with_archive_state", "with_session_card"):
            if _flag(args, key, False):
                extra[key] = True

        out = dict(
            share.search(
                raw_query,
                app=app_norm,
                agent=agent_norm,
                since=str(raw_since).strip() if since_dt is not None else None,
                limit=limit,
                offset=offset,
                **extra,
            )
        )
        for row in out.get("results") or ():
            if isinstance(row, dict) and isinstance(row.get("snippet"), str):
                cleaned, withheld = safe_text(row["snippet"])
                if withheld:
                    row["snippet"] = cleaned
        out["as_app"] = caller
        return out

    def _compat_conversation_get(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, share, aliases = self._open_compat_share()
        session_id = _check_session_id(args.get("session_id"), "session_id")
        app_norm = self._normalize_optional_app_arg(args.get("app"), "app", aliases)
        start = _check_int(args.get("start", 0), "start", default=0, minimum=0)
        end = _check_int(args["end"], "end", minimum=start) if args.get("end") is not None else None
        max_bytes = _check_int(args.get("max_bytes", 16384), "max_bytes", default=16384, minimum=1)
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
        caller, share, aliases = self._open_compat_share()
        session_id = _check_session_id(args.get("session_id"), "session_id")
        app_norm = self._normalize_optional_app_arg(args.get("app"), "app", aliases)
        for_app = self._normalize_optional_app_arg(args.get("for_app"), "for_app", aliases)
        for_agent = self._normalize_optional_app_arg(args.get("for_agent"), "for_agent", aliases)
        if for_app is not None and for_agent is not None and for_app != for_agent:
            raise ValueError("for_app and for_agent name different apps")
        target = for_agent if for_agent is not None else for_app
        max_bytes = _check_int(args.get("max_bytes", 16384), "max_bytes", default=16384, minimum=1)
        extra_wg: dict[str, Any] = {}
        if "session_ref" in args:
            extra_wg["session_ref"] = args["session_ref"]
        if "include_working" in args:
            extra_wg["include_working"] = args["include_working"]
        fleet_extra: dict[str, Any] = {"as_app": caller}
        if target is not None:
            fleet_extra["for_app"] = target

        def _fleet_sizer(candidate: Any) -> int:
            return len(json.dumps({**candidate, **fleet_extra}, ensure_ascii=False).encode("utf-8"))

        out = dict(
            share.handoff(
                session_id,
                app=app_norm,
                for_agent=target,
                max_bytes=max_bytes,
                output_sizer=_fleet_sizer,
                working_app_unpinned=not bool(getattr(self.gateway, "app", "")),
                **extra_wg,
            )
        )
        out.update(fleet_extra)
        return out

    # --- (15) & (16) okf_propose + okf_status -------------------------------

    @staticmethod
    def _walk_and_hash_bundle(bundle_dir: Path) -> tuple[str, int, bytes | None]:
        """Strictly walk ``bundle_dir`` via ``O_NOFOLLOW | O_NONBLOCK`` and compute SHA-256."""

        digest = hashlib.sha256()
        file_count = 0
        total_entries = 0
        total_bytes = 0
        manifest_raw: bytes | None = None

        try:
            root_fd = os.open(bundle_dir, _DIR_OPEN_FLAGS)
        except OSError as exc:
            raise ValueError("invalid bundle") from exc

        stack: list[tuple[int, str, int]] = [(root_fd, "", 0)]
        try:
            while stack:
                cur_fd, rel_prefix, depth = stack.pop()
                dirs_to_push: list[tuple[int, str, int]] = []
                try:
                    if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                        raise ValueError("invalid bundle")
                    names = sorted(os.listdir(cur_fd))
                    file_names: list[str] = []

                    for name in names:
                        st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                        if stat.S_ISLNK(st.st_mode):
                            raise ValueError("symlinks are not allowed inside bundle")
                        total_entries += 1
                        if total_entries > _MAX_BUNDLE_ENTRIES:
                            raise ValueError("bundle exceeds maximum entry limit")
                        if stat.S_ISDIR(st.st_mode):
                            if depth + 1 > _MAX_BUNDLE_DEPTH:
                                raise ValueError("bundle exceeds maximum directory depth")
                            sub_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                            sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                            dirs_to_push.append((sub_fd, sub_rel, depth + 1))
                        elif stat.S_ISREG(st.st_mode):
                            file_names.append(name)
                        else:
                            raise ValueError("unsupported file type in bundle")

                    for fname in file_names:
                        rel_member = f"{rel_prefix}/{fname}" if rel_prefix else fname
                        ffd = os.open(fname, _FILE_OPEN_FLAGS, dir_fd=cur_fd)
                        try:
                            fst = os.fstat(ffd)
                            if not stat.S_ISREG(fst.st_mode):
                                raise ValueError("unsupported file type in bundle")
                            remaining = _MAX_TOTAL_BUNDLE_BYTES - total_bytes
                            if fst.st_size > remaining:
                                raise ValueError("bundle exceeds maximum size")
                            with os.fdopen(ffd, "rb") as stream:
                                ffd = -1
                                raw = stream.read(remaining + 1)
                        finally:
                            if ffd >= 0:
                                os.close(ffd)
                        if len(raw) > remaining:
                            raise ValueError("bundle exceeds maximum size")
                        total_bytes += len(raw)
                        file_count += 1
                        digest.update(rel_member.encode("utf-8") + b"\x00")
                        digest.update(raw + b"\x00")
                        if rel_member == "manifest.json" and len(raw) <= _MAX_PROPOSAL_JSON_BYTES:
                            manifest_raw = raw

                    # Push in reverse order so DFS visits directories in sorted order
                    stack.extend(reversed(dirs_to_push))
                    dirs_to_push.clear()
                finally:
                    for orphan_fd, _, _ in dirs_to_push:
                        try:
                            os.close(orphan_fd)
                        except OSError:
                            pass
                    dirs_to_push.clear()
                    try:
                        os.close(cur_fd)
                    except OSError:
                        pass
        except BaseException:
            while stack:
                leftover_fd, _, _ = stack.pop()
                try:
                    os.close(leftover_fd)
                except OSError:
                    pass
            raise

        if file_count == 0:
            raise ValueError("bundle is empty")
        return digest.hexdigest(), file_count, manifest_raw

    def _compat_okf_propose(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_bundle = args.get("bundle")
        bundle_rel, _had_fleet = _check_safe_rel_path(raw_bundle, allow_fleet_prefix=False)
        reason = _check_no_dash_or_ctrl(args.get("reason"), "reason", reject_newlines=False)
        if len(reason) > 500:
            raise ValueError("reason too long")

        repository = self._repo()
        resolved_root = repository.root
        bundle_dir = resolved_root / bundle_rel
        if not _no_symlink_under_root(bundle_dir, resolved_root) or not bundle_dir.is_dir():
            raise ValueError("invalid bundle")

        bundle_sha256, _file_count, manifest_raw = self._walk_and_hash_bundle(bundle_dir)

        try:
            validation = validate_okf_bundle(bundle_dir)
        except (
            OSError,
            UnicodeDecodeError,
            ValueError,
            TypeError,
            AttributeError,
            MemfwError,
            RecursionError,
            yaml.YAMLError,
        ) as exc:
            raise ValueError("invalid OKF bundle") from exc
        if not validation.valid:
            raise ValueError("invalid OKF bundle")

        manifest: dict[str, Any] = {}
        if manifest_raw is not None:
            try:
                loaded_m = json.loads(manifest_raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError("invalid OKF bundle") from exc
            if not isinstance(loaded_m, dict):
                raise ValueError("invalid OKF bundle")
            manifest = loaded_m

        raw_cc = manifest.get("concept_count")
        concept_count = (
            raw_cc
            if isinstance(raw_cc, int) and not isinstance(raw_cc, bool)
            else int(validation.concept_count)
        )
        generated_at = str(manifest.get("generated_at") or datetime.now(UTC).isoformat())
        created_at = datetime.now(UTC).isoformat()
        created_by = self.effective_caller_app()
        approval_id = f"okf-{uuid.uuid4().hex[:12]}"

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
                    try:
                        st = os.lstat(cand)
                        if not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode):
                            target_file = cand
                    except OSError:
                        target_file = None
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
                sanitized = self._sanitize_okf_record(
                    loaded, status=status, resolved_root=resolved_root
                )
                buckets[status].append(sanitized)

        return buckets

    def _sanitize_okf_record(
        self, raw: Mapping[str, Any], *, status: str, resolved_root: Path | None = None
    ) -> dict[str, Any]:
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
        roots = (self._root, resolved_root) if resolved_root is not None else (self._root,)
        out: dict[str, Any] = {}
        for key in allowed_keys:
            if key not in raw:
                continue
            val = raw[key]
            if key == "bundle_ref":
                if not isinstance(val, str):
                    val = "redacted"
                else:
                    trimmed = val.strip()
                    if (
                        not trimmed
                        or trimmed.startswith(("/", "~", "\\"))
                        or _DRIVE_RE.match(trimmed)
                        or ":" in trimmed
                        or ".." in trimmed
                        or "\\" in trimmed
                        or "\x00" in trimmed
                        or _CTRL_CHARS_RE.search(trimmed)
                        or _ABS_PATH_RE.search(trimmed)
                        or _TILDE_REF_RE.search(trimmed)
                    ):
                        val = "redacted"
                    else:
                        val = trimmed
            elif isinstance(val, str):
                if _TILDE_REF_RE.search(val):
                    val = "redacted"
                elif (
                    _ABS_PATH_RE.search(val)
                    or str(self._root) in val
                    or (resolved_root is not None and str(resolved_root) in val)
                ):
                    val = _sanitize_err(val, *roots)
            elif val is not None and not isinstance(val, (int, float, bool)):
                val = _sanitize_meta_index_value(val, *roots)
            out[key] = val
        out["status"] = status
        out.setdefault("requires_human_approval", True)
        out.setdefault("authority", False)
        return out


def _check_clamped_limit_or_strict(val: Any, *, default: int, maximum: int) -> int:
    return _check_int(val, "limit", default=default, minimum=1, maximum=maximum)


__all__ = [
    "DEFAULT_COMPAT_APP_ALIASES",
    "DEFAULT_LEGACY_PATH_PREFIXES",
    "FLEET_APP_ENV",
    "FLEET_COMPAT_ENV",
    "SESSION_ID_ENV",
    "FleetCompatEngine",
    "compat_clearance_is_valid",
    "load_compat_app_aliases",
    "load_compat_legacy_path_prefixes",
    "normalize_compat_app_name",
    "parse_compat_clearance",
    "resolve_compat_startup_app",
    "resolve_fleet_compat",
    "validate_compat_app_name",
    "validate_compat_tool_app_args",
]
