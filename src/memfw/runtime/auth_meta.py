"""Shared read-only authorization metadata reader for memory visibility checks (D19-R1).

Used by all three visibility re-verification paths:
- ``Runtime.context_closing`` (closing writeback re-verification),
- ``Runtime.memory_used`` (memory id usage reporting),
- ``Runtime.context_usage_item_visible`` (CLI ``memfw eval context-usage``).

Reads ONLY the YAML frontmatter block up to the closing ``---`` delimiter via
unbuffered ``os.read(fd, 1)`` calls so ZERO bytes of the Markdown body are ever
read from the OS kernel or placed into any Python buffer. The ``title`` key is
never materialized, retained, returned, or logged. Missing optional fields use
the existing ``MemoryDocument`` defaults; any unreadable, symlinked, non-regular,
duplicate-key, malformed, deleted, or invalid-privacy document fails closed.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

import yaml

from memfw.context.writeback import to_evidence_ref
from memfw.core.models import MemoryDocument, fold_temporal_aliases
from memfw.ports.privacy import admits, effective_level, sensitivity_key_levels
from memfw.ports.refs import parse_memory_ref
from memfw.ports.types import PATH_REF_RE
from memfw.ports.usage import MEMORY_ID_RULE
from memfw.searchable import is_change_event

if TYPE_CHECKING:
    from memfw.projection import Lifecycle
    from memfw.recall.policy import MemoryMeta

#: Same default the search index gets from ``MemoryDocument`` (``source`` absent).
_DEFAULT_SOURCE: Final[str] = str(MemoryDocument.model_fields["source"].default)
#: Nesting depth of a suggestion's extension fields (r22 I6); deeper cannot be confirmed safe.
_MAX_EXTENSION_DEPTH: Final[int] = 16
_TASK_REF_RE: Final[re.Pattern[str]] = re.compile(r"^task:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_TEXT_TASK_MENTION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_.-])(task:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})(?![A-Za-z0-9_.:-])"
)
_TEXT_MEM_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_.-])mem:([A-Za-z0-9][A-Za-z0-9_-]{0,127})(?![A-Za-z0-9_-])"
)
_TEXT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_-])([A-Za-z0-9][A-Za-z0-9_-]{0,127})(?![A-Za-z0-9_-])"
)
_VALID_STATUSES: Final[frozenset[str]] = frozenset({"confirmed", "unconfirmed", "disputed"})
_ALLOWED_AUTH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "tenant",
        "source",
        "privacy",
        "sensitivity",
        "tags",
        "kind",
        "type",
        "status",
        "lifecycle",
        "superseded_by",
        "superseded",
        "valid_from",
        "valid_to",
        "valid_until",
        "created_at",
        "tier",
        "is_stub",
        "layer",
        "version",
        "deleted",
    }
)


@dataclass(frozen=True, slots=True)
class MemoryAuthMeta:
    """Minimal read-only authorization & lifecycle metadata for one memory file.

    Deliberately excludes ``title`` and ``body`` so neither can ever be retained
    or leaked by visibility checks.
    """

    memory_id: str
    tenant: str = ""
    source: str = _DEFAULT_SOURCE
    privacy: str | None = None
    #: Whether the frontmatter has a ``privacy`` key at all. Only a caller that
    #: preserves presence (native hooks) treats an explicit null as unknown.
    privacy_present: bool = True
    top_level_sensitivity: Any = None
    tags: tuple[str, ...] = ()
    kind: str | None = None
    memory_type: str | None = None
    status: str = "unconfirmed"
    lifecycle: str | None = None
    superseded_by: str | None = None
    valid_from: Any = None
    valid_to: Any = None
    created_at: Any = None
    tier: str = "hot"
    is_stub: bool = False
    layer: str = "current"
    version: int | None = 1
    deleted: bool = False


class _AuthFrontmatterLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate keys and drops non-auth root keys (incl. title)."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._root_mapping_seen = False


def _construct_auth_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    is_root = isinstance(loader, _AuthFrontmatterLoader) and not loader._root_mapping_seen
    if is_root and isinstance(loader, _AuthFrontmatterLoader):
        loader._root_mapping_seen = True
    seen: set[Any] = set()
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, Hashable):
            raise ValueError("unhashable frontmatter key")
        if key in seen:
            raise ValueError(f"duplicate frontmatter key: {key}")
        seen.add(key)
        # Never materialize or retain ``title`` (or any non-auth top-level field).
        if is_root and (key == "title" or key not in _ALLOWED_AUTH_KEYS):
            continue
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_AuthFrontmatterLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_auth_mapping
)


def _read_line_unbuffered(fd: int, remaining: int) -> bytes | None:
    """Read a single line (up to and including ``\\n``) via raw ``os.read(fd, 1)``.

    Never reads a single byte past ``\\n`` and never buffers ahead. Returns
    ``b""`` on immediate EOF, or ``None`` if the line exceeds ``remaining`` bytes.
    """

    buf = bytearray()
    while True:
        chunk = os.read(fd, 1)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if chunk == b"\n":
            return bytes(buf)
        if len(buf) > remaining:
            return None


def _read_frontmatter_bytes_unbuffered(path: Path) -> bytes | None:
    """Read ONLY the YAML frontmatter bytes between opening and closing ``---`` lines.

    Refuses symlinks and non-regular files via ``O_NOFOLLOW`` + ``fstat``. Stops
    immediately after the closing delimiter line so ZERO body bytes are ever read
    from the OS kernel.

    Size (r22 I3): the ordinary Markdown writer puts no cap on the frontmatter,
    so neither does this reader beyond the file itself: at most ``st_size``
    bytes are held, and a block without a closing delimiter fails closed.
    """

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        try:
            file_stat = os.fstat(fd)
        except OSError:
            return None
        if not stat.S_ISREG(file_stat.st_mode):
            return None
        max_bytes = int(file_stat.st_size)

        first = _read_line_unbuffered(fd, 16)
        if first is None or first.rstrip(b"\r\n") != b"---":
            return None

        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            limit = max_bytes - total + 16
            line = _read_line_unbuffered(fd, limit)
            if line is None or not line:
                return None
            if line.rstrip(b"\r\n") == b"---":
                return b"".join(chunks)
            chunks.append(line)
            total += len(line)
        return None
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _parse_optional_timestamp(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value
        return value.astimezone(UTC)
    if isinstance(value, str):
        return value
    return "unparsable"


def read_memory_auth_meta(
    path: Path, *, expected_id: str | None = None
) -> MemoryAuthMeta | None:
    """Read and validate authorization metadata from ``path`` without reading body or title."""

    raw_bytes = _read_frontmatter_bytes_unbuffered(path)
    if raw_bytes is None:
        return None
    try:
        raw_text = raw_bytes.decode("utf-8")
        parsed = yaml.load(raw_text, Loader=_AuthFrontmatterLoader)
    except (UnicodeDecodeError, TypeError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(parsed, dict):
        return None
    try:
        folded = fold_temporal_aliases(parsed, strict=True)
    except ValueError:
        return None

    raw_id = folded.get("id")
    if type(raw_id) is not str or not MEMORY_ID_RULE.fullmatch(raw_id):
        return None
    if expected_id is not None and raw_id != expected_id:
        return None

    if "tenant" in folded:
        raw_tenant = folded["tenant"]
        if type(raw_tenant) is not str:
            return None
        tenant = raw_tenant
    else:
        tenant = ""

    # r22 I2: one source rule, the search index's. The index stores
    # ``MemoryDocument.source``: the ``source`` key, else the model default; a
    # legacy ``source_app`` key is an unknown extension key there and is ignored
    # here too (it is not even materialized by the loader).
    if "source" in folded:
        raw_source = folded["source"]
        if type(raw_source) is not str:
            return None
        source = raw_source
    else:
        source = _DEFAULT_SOURCE

    if "tags" in folded:
        raw_tags = folded["tags"]
        if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags):
            return None
        tags = tuple(raw_tags)
    else:
        tags = ()

    raw_privacy = folded.get("privacy")
    if raw_privacy is None or isinstance(raw_privacy, str):
        privacy: str | None = raw_privacy
    else:
        # Match MemoryDocument.privacy_is_text: non-string becomes text -> unknown -> fail closed.
        privacy = str(raw_privacy)

    raw_kind = folded.get("kind")
    if raw_kind is not None and type(raw_kind) is not str:
        return None

    raw_type = folded.get("type")
    if raw_type is not None and type(raw_type) is not str:
        return None

    if "status" in folded:
        raw_status = folded["status"]
        if type(raw_status) is not str or raw_status not in _VALID_STATUSES:
            return None
        status = raw_status
    else:
        status = "unconfirmed"

    raw_lifecycle = folded.get("lifecycle")
    if raw_lifecycle is not None and type(raw_lifecycle) is not str:
        return None

    raw_superseded = folded.get("superseded_by")
    if raw_superseded is not None and type(raw_superseded) is not str:
        return None

    if "tier" in folded:
        raw_tier = folded["tier"]
        if type(raw_tier) is not str:
            return None
        tier = raw_tier
    else:
        tier = "hot"

    if "layer" in folded:
        raw_layer = folded["layer"]
        if type(raw_layer) is not str:
            return None
        layer = raw_layer
    else:
        layer = "current"

    if "is_stub" in folded:
        raw_stub = folded["is_stub"]
        if type(raw_stub) is not bool:
            return None
        is_stub = raw_stub
    else:
        is_stub = False

    if "version" in folded:
        raw_version = folded["version"]
        if type(raw_version) is not int:
            return None
        version: int | None = raw_version
    else:
        version = 1

    if "deleted" in folded:
        raw_deleted = folded["deleted"]
        if raw_deleted is None:
            deleted = False
        elif type(raw_deleted) is bool:
            deleted = raw_deleted
        else:
            return None
    else:
        deleted = False

    return MemoryAuthMeta(
        memory_id=raw_id,
        tenant=tenant,
        source=source,
        privacy=privacy,
        privacy_present="privacy" in folded,
        top_level_sensitivity=folded.get("sensitivity"),
        tags=tags,
        kind=raw_kind,
        memory_type=raw_type,
        status=status,
        lifecycle=raw_lifecycle,
        superseded_by=raw_superseded,
        valid_from=_parse_optional_timestamp(folded.get("valid_from")),
        valid_to=_parse_optional_timestamp(folded.get("valid_to")),
        created_at=_parse_optional_timestamp(folded.get("created_at")),
        tier=tier,
        is_stub=is_stub,
        layer=layer,
        version=version,
        deleted=deleted,
    )


def read_vault_memory_auth_meta(vault_root: Path, memory_id: str) -> MemoryAuthMeta | None:
    """Resolve ``vault_root / 'memories' / '<memory_id>.md'`` safely and read auth metadata."""

    if type(memory_id) is not str or not MEMORY_ID_RULE.fullmatch(memory_id):
        return None
    memories_dir = vault_root / "memories"
    try:
        if memories_dir.is_symlink() or not memories_dir.is_dir():
            return None
        resolved_dir = memories_dir.resolve()
        file_path = memories_dir / f"{memory_id}.md"
        if file_path.is_symlink() or file_path.resolve().parent != resolved_dir:
            return None
    except OSError:
        return None
    return read_memory_auth_meta(file_path, expected_id=memory_id)


def _is_auth_meta_change_event(meta: MemoryAuthMeta) -> bool:
    if meta.kind in ("change_event", "change-event"):
        return True
    if meta.memory_type in ("change_event", "change-event"):
        return True
    return is_change_event({"tags": list(meta.tags)})


def auth_meta_to_memory_meta(
    meta: MemoryAuthMeta, lifecycle: Lifecycle | None = None
) -> MemoryMeta:
    """Convert ``MemoryAuthMeta`` into recall ``MemoryMeta`` with identical policy rules."""

    from memfw.projection import fleet_paths
    from memfw.recall.builtin import (
        _strictest_privacy,
        _strongest_lifecycle,
        join_lifecycle,
    )
    from memfw.recall.policy import MemoryMeta, classify_privacy

    privacy_values: list[str] = []
    lifecycle_values: list[str] = []
    if meta.lifecycle is not None:
        lifecycle_values.append(meta.lifecycle)
    for tag in meta.tags:
        text = tag.strip()
        lowered = text.lower()
        if lowered.startswith("privacy:"):
            value = text[len("privacy:") :]
            if value in {"public", "none", "null"}:
                privacy_values.append("public")
            elif value in {"shared", "fleet"}:
                privacy_values.append("shared")
            elif value == "local-private":
                privacy_values.append("local-private")
            elif value.strip().lower() in {
                "",
                "public",
                "none",
                "null",
                "shared",
                "fleet",
                "local-private",
            }:
                privacy_values.append("unknown")
            else:
                privacy_values.append(value)
        elif lowered.startswith("lifecycle:"):
            lifecycle_values.append(text[len("lifecycle:") :])
    if meta.privacy is not None:
        if meta.privacy != "" and not meta.privacy.strip():
            privacy_values.append("unknown")
        else:
            privacy_values.append(meta.privacy)
    declared = _strictest_privacy(privacy_values)
    resolved_lifecycle = _strongest_lifecycle(lifecycle_values)
    tag_class: Literal["none", "local-private", "unknown"] = "none"
    saw_sensitivity = False
    saw_shared_sensitivity = False
    for tag in meta.tags:
        text = tag.strip()
        if len(text) < 12 or text[:12].lower() != "sensitivity:":
            continue
        saw_sensitivity = True
        sens_class = text[12:]
        if sens_class == "private":
            if tag_class == "none":
                tag_class = "local-private"
        elif sens_class in {"shared", "fleet"}:
            saw_shared_sensitivity = True
        elif sens_class != "public":
            tag_class = "unknown"
    if not saw_sensitivity:
        tag_class = "none"
    if (
        saw_shared_sensitivity
        and tag_class != "unknown"
        and (
            declared is None
            or (classify_privacy(declared) == "none" and declared not in {"shared", "fleet"})
        )
    ):
        declared = "shared"
    key_levels = sensitivity_key_levels(meta.top_level_sensitivity)
    if "shared" in key_levels:
        candidates: list[str] = []
        if declared is not None:
            candidates.append(declared)
        candidates.append("shared")
        declared = _strictest_privacy(candidates)
    if "unknown" in key_levels:
        tag_class = "unknown"
    elif "local-private" in key_levels and tag_class == "none":
        tag_class = "local-private"

    mem_meta = MemoryMeta(
        memory_id=meta.memory_id,
        tenant=meta.tenant,
        source=meta.source,
        privacy=declared,
        sensitivity_private=tag_class == "local-private",
        sensitivity_class=tag_class,
        status=meta.status,
        lifecycle=resolved_lifecycle,
        superseded_by=meta.superseded_by,
        valid_from=meta.valid_from,
        valid_to=meta.valid_to,
        valid_until=None,
        created_at=meta.created_at,
        tier=meta.tier,
        is_stub=meta.is_stub,
        layer=meta.layer,
        version=meta.version,
        is_change_event=_is_auth_meta_change_event(meta),
    )
    if lifecycle is not None and fleet_paths(meta.tags):
        mem_meta = join_lifecycle(mem_meta, meta.tags, lifecycle)
    return mem_meta


def is_auth_meta_current(meta: MemoryAuthMeta) -> bool:
    """The default-search currency rule, from authorization metadata only (r22 I2).

    Mirrors the index's default temporal clause (``memfw.index.readonly``): a
    memory with any ``valid_to`` or a non-empty ``superseded_by`` (aliases folded)
    is history and default search leaves it out, whatever the time.
    """

    return meta.valid_to is None and not meta.superseded_by


def is_memory_auth_visible(
    meta: MemoryAuthMeta,
    *,
    tenant: str,
    allowed_sources: Sequence[str],
    clearance: frozenset[str] | None,
    legacy_privacy: str,
    policy_name: str = "compat_fts",
    now: datetime | None = None,
    lifecycle: Lifecycle | None = None,
    exclude_change_events: bool = True,
    require_current: bool = False,
    preserve_privacy_presence: bool = False,
) -> bool:
    """Judge visibility strictly from ``MemoryAuthMeta`` without reading body or title.

    ``require_current`` adds the default-search currency rule
    (:func:`is_auth_meta_current`); the CLI usage summary sets it so it counts
    what ``memfw search`` shows. ``memory_used`` and closing keep their rules.
    """

    if meta.deleted:
        return False
    if require_current and not is_auth_meta_current(meta):
        return False
    if meta.tenant != tenant:
        return False
    if allowed_sources and meta.source not in allowed_sources:
        return False
    if exclude_change_events and _is_auth_meta_change_event(meta):
        return False

    # Always validate privacy values fail-closed, even when clearance is None
    # (local operator CLI), so an invalid privacy field is never treated as visible.
    present = meta.privacy_present if preserve_privacy_presence else None
    level = effective_level(
        meta.privacy,
        meta.tags,
        present=present,
        legacy=legacy_privacy,
        sensitivity=meta.top_level_sensitivity,
    )
    if level == "unknown":
        return False
    if clearance is not None:
        try:
            from memfw.core.catalog_admit import admit_privacy_values
        except ImportError:
            if not admits(clearance, level):
                return False
        else:
            if not admit_privacy_values(
                meta.privacy,
                meta.tags,
                clearance=clearance,
                legacy_privacy=legacy_privacy,
                sensitivity=meta.top_level_sensitivity,
                present=present,
            ):
                return False

    if policy_name == "strict":
        from memfw.recall import FilterPolicy, evaluate

        rules = FilterPolicy(tenant=tenant, allowed_sources=tuple(allowed_sources))
        moment = now if now is not None else datetime.now(UTC)
        mem_meta = auth_meta_to_memory_meta(meta, lifecycle=lifecycle)
        return evaluate(mem_meta, rules, now=moment).kept
    if policy_name != "compat_fts":
        return False
    return True


def classify_context_item_id(
    item_id: Any,
) -> tuple[Literal["mem", "task", "external", "invalid"], str]:
    """Classify an item/evidence id into ``mem``, ``task``, ``external``, or ``invalid``."""

    if type(item_id) is not str:
        return ("invalid", "")
    text = item_id.strip()
    if not text or text != item_id:
        return ("invalid", "")
    if text.startswith("mem:"):
        parsed = parse_memory_ref(text)
        if parsed is None:
            return ("invalid", text)
        return ("mem", parsed[0])
    lowered = text.lower()
    if lowered.startswith("mem:"):
        return ("invalid", text)
    if MEMORY_ID_RULE.fullmatch(text):
        return ("mem", text)
    if text.startswith("task:"):
        if _TASK_REF_RE.fullmatch(text):
            return ("task", text)
        return ("invalid", text)
    if lowered.startswith("task:"):
        return ("invalid", text)
    if (
        PATH_REF_RE.fullmatch(text)
        or to_evidence_ref(text) is not None
        or (":" in text and not any(ch.isspace() for ch in text))
    ):
        return ("external", text)
    return ("invalid", text)


def _text_mentions_invisible(
    field_value: Any,
    *,
    memories_dir: Path,
    memory_visible: Callable[[str], bool],
    task_visible: Callable[[str], bool],
    invisible_mem_ids: set[str],
    invisible_task_ids: set[str],
) -> bool:
    """Return True if ``field_value`` mentions any memory or task id invisible to the caller."""

    if not isinstance(field_value, str) or not field_value:
        return False
    for match in _TEXT_TASK_MENTION_RE.finditer(field_value):
        task_id = match.group(1)
        if task_id in invisible_task_ids or not task_visible(task_id):
            invisible_task_ids.add(task_id)
            return True
    for match in _TEXT_MEM_PREFIX_RE.finditer(field_value):
        bare = match.group(1)
        if bare in invisible_mem_ids or not memory_visible(bare):
            invisible_mem_ids.add(bare)
            return True
    for match in _TEXT_TOKEN_RE.finditer(field_value):
        tok = match.group(1)
        if tok in invisible_mem_ids:
            return True
        if MEMORY_ID_RULE.fullmatch(tok):
            try:
                exists = os.path.lexists(memories_dir / f"{tok}.md")
            except OSError:
                exists = False
            if exists and not memory_visible(tok):
                invisible_mem_ids.add(tok)
                return True
    return False


_SUGGESTION_CHECKED_KEYS: Final[frozenset[str]] = frozenset({"evidence", "text", "hint"})


def _extension_value_unsafe(
    value: Any,
    *,
    depth: int,
    memories_dir: Path,
    memory_visible: Callable[[str], bool],
    task_visible: Callable[[str], bool],
    invisible_mem_ids: set[str],
    invisible_task_ids: set[str],
) -> bool:
    """True when an extension value mentions an invisible id or cannot be confirmed safe (I6).

    Plain JSON data only: strings (checked like ``text``/``hint``), numbers,
    booleans and ``None`` pass; lists/tuples and string-keyed dicts are walked
    (keys checked too) up to ``_MAX_EXTENSION_DEPTH``. Anything else fails closed.
    """

    if value is None or isinstance(value, (bool, int, float)):
        return False
    if isinstance(value, str):
        return _text_mentions_invisible(
            value,
            memories_dir=memories_dir,
            memory_visible=memory_visible,
            task_visible=task_visible,
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
        )
    if depth >= _MAX_EXTENSION_DEPTH:
        return True
    children: list[Any]
    if isinstance(value, (list, tuple)):
        children = list(value)
    elif isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            return True
        children = [*value.keys(), *value.values()]
    else:
        return True
    return any(
        _extension_value_unsafe(
            child,
            depth=depth + 1,
            memories_dir=memories_dir,
            memory_visible=memory_visible,
            task_visible=task_visible,
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
        )
        for child in children
    )


def _extension_fields_unsafe(
    entry: dict[Any, Any],
    *,
    memories_dir: Path,
    memory_visible: Callable[[str], bool],
    task_visible: Callable[[str], bool],
    invisible_mem_ids: set[str],
    invisible_task_ids: set[str],
) -> bool:
    """True when any pass-through key of a suggestion (or its value) is unsafe (I6)."""

    for key, value in entry.items():
        if type(key) is not str:
            return True
        if key in _SUGGESTION_CHECKED_KEYS:
            continue
        for part in (key, value):
            if _extension_value_unsafe(
                part,
                depth=0,
                memories_dir=memories_dir,
                memory_visible=memory_visible,
                task_visible=task_visible,
                invisible_mem_ids=invisible_mem_ids,
                invisible_task_ids=invisible_task_ids,
            ):
                return True
    return False


def verify_writeback_outer(
    writeback: dict[str, Any],
    *,
    vault_root: Path,
    memory_visible: Callable[[str], bool],
    task_visible: Callable[[str], bool],
    invisible_mem_ids: set[str],
    invisible_task_ids: set[str],
    max_cited_ids: int,
) -> dict[str, Any]:
    """Outer-layer live visibility verification across ALL closing writeback generators.

    - Re-verifies ``cited_ids`` (``mem:`` via auth_meta, ``task:`` via task.privacy,
      other external refs preserved untouched).
    - Re-verifies every suggestion's ``evidence`` (strips invisible ``mem:`` and all
      ``task:`` refs; keeps external refs untouched; keeps the suggestion even if its
      ``evidence`` becomes empty).
    - Inspects every suggestion's ``text`` and ``hint``: if either mentions any
      invisible ``mem:`` or ``task:`` id, drops the ENTIRE suggestion without text
      replacement.
    - Inspects every other key a generator passes through (r22 I6), nested values
      and dict keys included, by the same rule; a value that is not plain JSON data
      (or nests too deep) cannot be confirmed safe and drops the suggestion.
    """

    memories_dir = vault_root / "memories"

    raw_cited = writeback.get("cited_ids")
    filtered_cited: list[str] = []
    seen_cited: set[str] = set()
    if isinstance(raw_cited, Sequence) and not isinstance(raw_cited, (str, bytes)):
        for item in raw_cited:
            if len(filtered_cited) >= max_cited_ids:
                break
            if type(item) is not str or item in seen_cited or item.startswith("working:"):
                continue
            kind, target = classify_context_item_id(item)
            if kind == "mem":
                if memory_visible(target):
                    seen_cited.add(item)
                    filtered_cited.append(item)
                else:
                    invisible_mem_ids.add(target)
            elif kind == "task":
                if task_visible(target):
                    seen_cited.add(item)
                    filtered_cited.append(item)
                else:
                    invisible_task_ids.add(target)
            elif kind == "external":
                seen_cited.add(item)
                filtered_cited.append(item)

    raw_suggestions = writeback.get("suggestions")
    # Pass 1: filter evidence across ALL suggestions first so invisible_mem_ids /
    # invisible_task_ids are completely populated before checking text/hint (order-independent).
    staged_suggestions: list[dict[str, Any]] = []
    if isinstance(raw_suggestions, Sequence) and not isinstance(raw_suggestions, (str, bytes)):
        for raw_entry in raw_suggestions:
            if not isinstance(raw_entry, dict):
                continue
            entry = dict(raw_entry)
            raw_evidence = entry.get("evidence")
            filtered_ev: list[str] = []
            seen_ev: set[str] = set()
            if isinstance(raw_evidence, Sequence) and not isinstance(raw_evidence, (str, bytes)):
                for ev in raw_evidence:
                    if type(ev) is not str or ev in seen_ev:
                        continue
                    kind, target = classify_context_item_id(ev)
                    if kind == "mem":
                        if memory_visible(target):
                            seen_ev.add(ev)
                            filtered_ev.append(ev)
                        else:
                            invisible_mem_ids.add(target)
                    elif kind == "task":
                        if not task_visible(target):
                            invisible_task_ids.add(target)
                        # task: items never enter evidence (free rule / spec.md:385).
                    elif kind == "external":
                        seen_ev.add(ev)
                        filtered_ev.append(ev)
            entry["evidence"] = filtered_ev
            staged_suggestions.append(entry)

    # Pass 2: drop any suggestion with malformed non-str text/hint or mentioning any invisible id.
    filtered_suggestions: list[dict[str, Any]] = []
    for entry in staged_suggestions:
        raw_text = entry.get("text")
        raw_hint = entry.get("hint")
        if (raw_text is not None and not isinstance(raw_text, str)) or (
            raw_hint is not None and not isinstance(raw_hint, str)
        ):
            continue
        if _text_mentions_invisible(
            raw_text,
            memories_dir=memories_dir,
            memory_visible=memory_visible,
            task_visible=task_visible,
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
        ) or _text_mentions_invisible(
            raw_hint,
            memories_dir=memories_dir,
            memory_visible=memory_visible,
            task_visible=task_visible,
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
        ):
            continue
        if _extension_fields_unsafe(
            entry,
            memories_dir=memories_dir,
            memory_visible=memory_visible,
            task_visible=task_visible,
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
        ):
            continue
        filtered_suggestions.append(entry)

    out = dict(writeback)
    out["cited_ids"] = filtered_cited
    out["suggestions"] = filtered_suggestions
    return out


def filter_working_nodes(
    nodes: Sequence[Mapping[str, Any]],
    *,
    vault_root: Path,
    memory_visible: Callable[[str], bool],
    task_visible: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """Drop working-graph content closing would not show this caller.

    Invisible ``mem:`` and ``task:`` refs are removed at output time. A node
    whose text mentions an invisible id is omitted entirely, the same way a
    closing suggestion is dropped. Other refs stay. Clearance is the caller's:
    when it was never set, the caller passes the remote set.
    """

    invisible_mem_ids: set[str] = set()
    invisible_task_ids: set[str] = set()
    memories_dir = vault_root / "memories"

    def _cited_memory_visible(memory_id: str) -> bool:
        # A dangling ``mem:`` id is a scratch citation, not a vault disclosure.
        # Only a memory that exists and fails the closing check is removed.
        try:
            exists = os.path.lexists(memories_dir / f"{memory_id}.md")
        except OSError:
            exists = False
        if not exists:
            return True
        return memory_visible(memory_id)

    staged: list[dict[str, Any]] = []
    if isinstance(nodes, (str, bytes)) or not isinstance(nodes, Sequence):
        return []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        entry = dict(node)
        raw_source = entry.get("source", ())
        filtered: list[str] = []
        seen: set[str] = set()
        if isinstance(raw_source, Sequence) and not isinstance(raw_source, (str, bytes)):
            for ref in raw_source:
                if type(ref) is not str or ref in seen:
                    continue
                kind, target = classify_context_item_id(ref)
                if kind == "mem":
                    if _cited_memory_visible(target):
                        seen.add(ref)
                        filtered.append(ref)
                    else:
                        invisible_mem_ids.add(target)
                elif kind == "task":
                    if task_visible(target):
                        seen.add(ref)
                        filtered.append(ref)
                    else:
                        invisible_task_ids.add(target)
                elif kind == "external":
                    seen.add(ref)
                    filtered.append(ref)
        entry["source"] = filtered
        staged.append(entry)

    kept: list[dict[str, Any]] = []
    for entry in staged:
        if _text_mentions_invisible(
            entry.get("text"),
            memories_dir=memories_dir,
            memory_visible=_cited_memory_visible,
            task_visible=task_visible,
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
        ):
            continue
        kept.append(entry)
    return kept


__all__ = [
    "MemoryAuthMeta",
    "auth_meta_to_memory_meta",
    "classify_context_item_id",
    "filter_working_nodes",
    "is_auth_meta_current",
    "is_memory_auth_visible",
    "read_memory_auth_meta",
    "read_vault_memory_auth_meta",
    "verify_writeback_outer",
]
