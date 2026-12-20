"""``memory_search`` below the interface (A3b): every mode, row building, freshness.

Moved from ``memfw.mcp.tools_search``: the MCP server parses and checks the
arguments, opens the vault (``Runtime.open_repository``) and calls
``Runtime.search``, which lands in ``memory_search`` here. Error texts that
may name vault paths go through the interface's ``client_message`` (the MCP
server passes its ``_client_message``), so the payload is byte-identical to
what the server built before.
"""

from __future__ import annotations

import hashlib
import inspect
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memfw.core.errors import MemfwError, SearchIndexUnavailableError
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.index import readonly
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.ports.privacy import legacy_default_from_config
from memfw.retrieval.multihop import search_multihop
from memfw.searchable import (
    CHANGE_EVENT_KIND,
    PROGRESS_EVENTS_LIMIT,
    PROGRESS_INTENT,
    SEARCHABLE_SCOPES,
    is_change_event,
    validate_searchable_scope,
)

from .index import is_search_index_fresh
from .recall_adapters import RecallConfigError

if TYPE_CHECKING:
    from .runtime import Runtime
    from .vault_yaml import VaultYamlSnapshot

#: ``client_message(text, root)``: a message safe to return to the caller.
ClientMessage = Callable[[str, Path], str]


_FRONTMATTER_SCAN_BYTES = 64 * 1024


def _frontmatter_scalar(raw: bytes, key: str) -> str:
    """One top-level scalar from the frontmatter, by a prefix line scan.

    Like ``frontmatter_version`` this never calls the YAML parser, so the
    search path stays free of it. Quotes are stripped; null is empty.
    """

    if not raw.startswith(b"---\n"):
        return ""
    end = raw.find(b"\n---\n", 4)
    block = raw[4:] if end < 0 else raw[4:end]
    prefix = key.encode("ascii") + b":"
    for line in block.splitlines():
        if not line.startswith(prefix):
            continue
        value = line[len(prefix) :].strip()
        if len(value) >= 2 and value[0] in b"'\"" and value[-1:] == value[:1]:
            value = value[1:-1].strip()
        if value in {b"null", b"Null", b"NULL", b"~"}:
            return ""
        return value.decode("utf-8", "replace")
    return ""


def _recorded_at_of(path: Path) -> str | None:
    """``recorded_at`` of one memory file, as the shared HTTP reader reports it."""

    try:
        with path.open("rb") as handle:
            raw = handle.read(_FRONTMATTER_SCAN_BYTES)
    except OSError:
        return None
    stamps = {key: _frontmatter_scalar(raw, key) for key in ("recorded_at", "created_at")}
    result: str | None = readonly.recorded_at_text(stamps)
    return result


_YAML_DOUBLE_ESCAPES: dict[str, str] = {
    "0": "\x00",
    "a": "\x07",
    "b": "\x08",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\x0b",
    "f": "\x0c",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\u0085",
    "_": "\u00a0",
    "L": "\u2028",
    "P": "\u2029",
}


def _strip_yaml_comment(line: str) -> str:
    """Strip an unquoted YAML ``# comment`` from ``line``."""

    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        else:
            prev = line[i - 1] if i > 0 else ""
            if ch == "'" and (i == 0 or prev in (" ", "\t", "[", ",", ":", "-", "{")):
                in_single = True
            elif ch == '"' and (i == 0 or prev in (" ", "\t", "[", ",", ":", "-", "{")):
                in_double = True
            elif ch == "#" and (i == 0 or prev in (" ", "\t", "'", '"', "]", "}")):
                return line[:i]
        i += 1
    return line


def _unquote_yaml_scalar(token: str) -> str | None:
    """Decode one YAML single-quoted, double-quoted, or plain scalar; ``None`` if invalid/null."""

    s = token.strip()
    if not s:
        return None
    if s[0] == "'":
        out: list[str] = []
        i = 1
        n = len(s)
        closed = False
        while i < n:
            ch = s[i]
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                closed = True
                i += 1
                break
            out.append(ch)
            i += 1
        if not closed or i != n:
            return None
        return "".join(out)
    if s[0] == '"':
        out = []
        i = 1
        n = len(s)
        closed = False
        while i < n:
            ch = s[i]
            if ch == '"':
                closed = True
                i += 1
                break
            if ch == "\\":
                i += 1
                if i >= n:
                    return None
                esc = s[i]
                if esc in _YAML_DOUBLE_ESCAPES:
                    out.append(_YAML_DOUBLE_ESCAPES[esc])
                    i += 1
                elif esc in ("x", "u", "U"):
                    width = 2 if esc == "x" else (4 if esc == "u" else 8)
                    hex_part = s[i + 1 : i + 1 + width]
                    if len(hex_part) != width:
                        return None
                    try:
                        code = int(hex_part, 16)
                    except ValueError:
                        return None
                    if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                        return None
                    out.append(chr(code))
                    i += 1 + width
                else:
                    return None
                continue
            out.append(ch)
            i += 1
        if not closed or i != n:
            return None
        return "".join(out)
    if s in {"null", "Null", "NULL", "~"} or s.startswith(("[", "{", "]", "}")):
        return None
    return s


def _scan_flow(text: str) -> tuple[list[str], int | None, bool, bool]:
    """Tokenize a YAML flow list ``[...]`` at quote/bracket depth 0.

    Returns ``(tokens, closed_at, has_error, unclosed_quote)``.
    """

    s = text.strip()
    if not s.startswith("["):
        return [], None, True, False
    n = len(s)
    depth = 1
    brace_depth = 0
    in_single = False
    in_double = False
    escaped = False
    token_start = 1
    tokens: list[str] = []
    closed_at: int | None = None
    i = 1
    while i < n:
        ch = s[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        else:
            prev = s[i - 1]
            if ch == "'" and prev in (" ", "\t", "\n", "[", ",", "{"):
                in_single = True
            elif ch == '"' and prev in (" ", "\t", "\n", "[", ",", "{"):
                in_double = True
            elif ch == "[":
                depth += 1
            elif ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
                if brace_depth < 0:
                    return [], None, True, False
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    if brace_depth != 0:
                        return [], None, True, False
                    tokens.append(s[token_start:i])
                    closed_at = i
                    break
                if depth < 0:
                    return [], None, True, False
            elif ch == "," and depth == 1 and brace_depth == 0:
                tokens.append(s[token_start:i])
                token_start = i + 1
        i += 1
    unclosed_quote = in_single or in_double or escaped
    if closed_at is None or unclosed_quote:
        return [], closed_at, True, unclosed_quote
    if s[closed_at + 1 :].strip():
        return [], closed_at, True, False
    return tokens, closed_at, False, False


def _parse_flow_list(text: str) -> list[str]:
    """Parse an inline YAML flow list ``[...]``; fail open to ``[]`` on malformed syntax."""

    tokens, _closed_at, has_error, _unclosed_quote = _scan_flow(text)
    if has_error:
        return []
    tags: list[str] = []
    for idx, raw_token in enumerate(tokens):
        cleaned = raw_token.strip()
        if not cleaned:
            if idx == len(tokens) - 1:
                continue
            return []
        value = _unquote_yaml_scalar(cleaned)
        if value is None:
            if cleaned.startswith(('"', "'")):
                return []
            continue
        if value:
            tags.append(value)
    return tags


def _parse_flow_from_lines(first: str, lines: list[str], start: int) -> list[str]:
    """Parse an inline or multi-line YAML flow list starting with ``first`` at ``lines[start]``."""

    _, closed_at, _, unclosed_quote = _scan_flow(first)
    if unclosed_quote:
        return []
    if closed_at is not None:
        return _parse_flow_list(first)
    parts = [first]
    for line in lines[start + 1 :]:
        nxt = _strip_yaml_comment(line).strip()
        if not nxt:
            continue
        if not line.startswith((" ", "\t")) and not nxt.startswith(("]", ",", '"', "'")):
            return []
        parts.append(nxt)
        combined = " ".join(parts)
        _, combined_closed, _, combined_unclosed = _scan_flow(combined)
        if combined_unclosed:
            return []
        if combined_closed is not None:
            return _parse_flow_list(combined)
    return []


def _frontmatter_tags(raw: bytes) -> list[str]:
    """Extract top-level ``tags:`` strings from raw frontmatter without YAML parsing."""

    text = raw.replace(b"\r\n", b"\n")
    if not text.startswith(b"---\n"):
        return []
    end = text.find(b"\n---\n", 3)
    if end < 0 and text.endswith(b"\n---"):
        end = len(text) - 4
    block = text[4:] if end < 0 else text[4:end]
    lines = block.decode("utf-8", "replace").splitlines()
    tags: list[str] = []
    in_tags = False
    for idx, line in enumerate(lines):
        if not in_tags:
            if not line.startswith("tags:"):
                continue
            rest = _strip_yaml_comment(line[5:]).strip()
            if not rest:
                in_tags = True
                continue
            if rest.startswith("["):
                return _parse_flow_from_lines(rest, lines, idx)
            return tags
        stripped_raw = line.strip()
        if not stripped_raw or stripped_raw.startswith("#"):
            continue
        if not line.startswith((" ", "\t", "-")):
            break
        if stripped_raw == "---":
            break
        if stripped_raw == "-":
            continue
        if stripped_raw.startswith("-") and stripped_raw[1] in (" ", "\t"):
            item_text = _strip_yaml_comment(stripped_raw[1:]).strip()
            if not item_text:
                continue
            value = _unquote_yaml_scalar(item_text)
            if value is None:
                if item_text.startswith(('"', "'")):
                    return []
                continue
            if value:
                tags.append(value)
            continue
        if not tags and stripped_raw.startswith("[") and line.startswith((" ", "\t")):
            return _parse_flow_from_lines(stripped_raw, lines, idx)
        break
    return tags


def _frontmatter_epistemic(raw: bytes) -> tuple[str | None, str]:
    return (
        _frontmatter_scalar(raw, "epistemic") or None,
        _frontmatter_scalar(raw, "causal") or "none",
    )


def _frontmatter_scan(path: Path) -> tuple[str | None, str, list[str]]:
    """Read ``(epistemic, causal, tags)`` from one memory file without YAML parsing."""

    try:
        with path.open("rb") as handle:
            raw = handle.read(_FRONTMATTER_SCAN_BYTES)
    except OSError:
        return None, "none", []
    return (*_frontmatter_epistemic(raw), _frontmatter_tags(raw))


def _epistemic_labels_of(path: Path) -> tuple[str | None, str]:
    """``(epistemic, causal)`` from one memory file's frontmatter.

    The search fast path does not parse every hit through ``MemoryDocument``,
    so the two labels are read from the same frontmatter prefix scan. A missing
    ``epistemic`` stays ``None`` (old files had no such field); a missing
    ``causal`` means ``none`` because that is the field's default.
    """

    try:
        with path.open("rb") as handle:
            raw = handle.read(_FRONTMATTER_SCAN_BYTES)
    except OSError:
        return None, "none"
    return _frontmatter_epistemic(raw)


def _content_hash(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


_FRESHNESS_LIMIT = 10
_FRESHNESS_CACHE_CAP = 2048
FRESHNESS_READ_ATTEMPTS = 3
_StatKey = tuple[str, int, int, int, int]


def frontmatter_version(raw: bytes) -> str:
    """Top-level ``version:`` line from bytes already read for the hash.

    This is a prefix scan of the frontmatter block. It does not call the YAML
    parser. A missing or unreadable version is empty and must not be replaced
    with the index version. ``yaml.safe_dump`` writes ``version: 2``.
    """

    if not raw.startswith(b"---\n"):
        return ""
    end = raw.find(b"\n---\n", 4)
    if end < 0:
        return ""
    for line in raw[4:end].splitlines():
        if not line.startswith(b"version:"):
            continue
        value = line.split(b":", 1)[1].strip()
        if len(value) >= 2 and value[0] in b"'\"" and value[-1:] == value[:1]:
            value = value[1:-1].strip()
        if not value or value in {b"null", b"Null", b"NULL", b"~"}:
            return ""
        return value.decode("utf-8", "replace")
    return ""


def _stat_key(path: Path, stat: os.stat_result) -> _StatKey:
    return (str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class RawHashCache:
    """LRU of raw-byte hashes keyed by path, inode, size, mtime, and ctime.

    A user edit cannot preserve ctime, so a file whose mtime was restored
    still misses. The cached value is the hash plus the version line from
    those same bytes. The stat key is taken before and after the read, and
    the pair is stored only when those keys match.
    """

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._items: dict[_StatKey, tuple[str, str]] = {}
        self._lock = threading.Lock()

    def lookup(self, path: Path) -> tuple[str, str, bool]:
        """Return ``(sha256-hash, version, consistent)``.

        A missing file is ``("", "", True)``. When the stat key still
        differs after every attempt, nothing is stored and the third value
        is false so the caller can fail closed.
        """

        for _attempt in range(FRESHNESS_READ_ATTEMPTS):
            try:
                before = path.stat()
            except OSError:
                return "", "", True
            key = _stat_key(path, before)
            with self._lock:
                found = self._items.get(key)
                if found is not None:
                    self._items.pop(key)
                    self._items[key] = found
                    return (*found, True)
            try:
                raw = path.read_bytes()
                after = path.stat()
            except OSError:
                return "", "", True
            # The key has to name the bytes just read. A mid-read replace
            # must not publish the old digest under the new stat key.
            if _stat_key(path, after) != key:
                continue
            stored = (
                "sha256:" + hashlib.sha256(raw).hexdigest(),
                frontmatter_version(raw),
            )
            with self._lock:
                self._items.pop(key, None)
                self._items[key] = stored
                while len(self._items) > self._cap:
                    self._items.pop(next(iter(self._items)))
            return (*stored, True)
        return "", "", False


RAW_HASH_CACHE = RawHashCache(_FRESHNESS_CACHE_CAP)


def _hash_matches(live: str, indexed: str) -> bool:
    if not live or not indexed:
        return True
    return live.removeprefix("sha256:") == indexed.removeprefix("sha256:")


def _annotate_hit(row: dict[str, Any], document: Any, item: dict[str, Any], *, why: str) -> None:
    """Stamp the shared read-path fields.

    The projection version is whatever the index stored. A missing projection
    version stays empty, so an unknown index cannot look like the live file.
    """

    if "index_version" in item and item["index_version"] is not None:
        index_version = item["index_version"]
    else:
        index_version = ""
    readonly.read_path.annotate(
        row,
        provenance=str(document.provenance or ""),
        source=str(document.source or ""),
        index_version=index_version,
        sot_version=document.version,
        why=why,
    )
    # Retrieval labels: an answer must be able to say "this is a hypothesis".
    row["epistemic"] = document.epistemic
    row["causal"] = document.causal
    projection_hash = str(item.get("projection_hash") or "")
    if projection_hash:
        row["projection_hash"] = projection_hash
        live = str(row.get("content_hash") or "").removeprefix("sha256:")
        if live != projection_hash:
            row["stale"] = True


def _index_row(
    repository: Repository, item: dict[str, Any], offset: int, *, why: str
) -> dict[str, Any]:
    """A ``memory_search`` row from an index item (one that has ``memory_type``).

    The first ``_FRESHNESS_LIMIT`` rows (by ``offset``) are checked against the
    live file and marked ``stale`` when it changed since it was indexed.
    """

    memory_path = repository.root / "memories" / f"{item['id']}.md"
    checked = offset < _FRESHNESS_LIMIT
    if checked:
        live_hash, live_version, consistent = RAW_HASH_CACHE.lookup(memory_path)
    else:
        live_hash, live_version, consistent = "", "", True
    index_version = item["index_version"] if item.get("index_version") is not None else ""
    indexed_hash = str(item.get("content_hash") or "")
    row = {
        "id": item["id"],
        "title": item["title"],
        "layer": item["layer"],
        "tier": item["tier"],
        "updated_at": item["updated_at"],
        "valid_from": item["valid_from"],
        "valid_to": item["valid_to"],
        "superseded_by": item["superseded_by"],
        # Alias and multihop items do not carry it: read the file.
        "recorded_at": item.get("recorded_at") or _recorded_at_of(memory_path),
        "type": item["memory_type"],
        "score": item["score"],
        "source": item["source"],
        # An inconsistent read has no digest. Do not fill in the
        # indexed hash, which would look like a verified live one.
        "content_hash": ("" if checked and not consistent else (live_hash or indexed_hash)),
    }
    # The two labels an answering agent must see. An old file has no
    # epistemic type; ``causal`` defaults to ``none``.
    if "tags" in item:
        epistemic_label, causal_label = _epistemic_labels_of(memory_path)
        scanned_tags: list[str] = []
    else:
        epistemic_label, causal_label, scanned_tags = _frontmatter_scan(memory_path)
    row["epistemic"] = epistemic_label
    row["causal"] = causal_label
    if item.get("kind") == CHANGE_EVENT_KIND or (
        is_change_event(item) if "tags" in item else is_change_event({"tags": scanned_tags})
    ):
        row["kind"] = CHANGE_EVENT_KIND
    readonly.read_path.annotate(
        row,
        provenance=str(item.get("provenance") or ""),
        source=str(item.get("source") or ""),
        index_version=index_version,
        # Past the first 10, the file is not read. Keep the index
        # version so a skipped check is not reported as stale.
        sot_version=live_version if checked else index_version,
        why=str(item.get("why") or why),
    )
    if checked:
        if not consistent:
            row["stale"] = True
        if indexed_hash and not _hash_matches(live_hash, indexed_hash):
            row["stale"] = True
        projection_hash = str(item.get("projection_hash") or "")
        if projection_hash:
            row["projection_hash"] = projection_hash
            if live_hash.removeprefix("sha256:") != projection_hash:
                row["stale"] = True
    return row


def _document_row(
    repository: Repository, document: MemoryDocument, item: dict[str, Any], *, why: str
) -> dict[str, Any]:
    """A ``memory_search`` row built from the vault document itself.

    ``item`` carries the score and, optionally, ``why``, ``content_hash``,
    ``index_version`` and ``projection_hash`` from the path that found it.
    """

    row = {
        "id": document.id,
        "title": document.title,
        "layer": document.layer.value,
        "tier": document.tier.value,
        "updated_at": document.updated_at.isoformat(),
        "valid_from": document.valid_from.isoformat() if document.valid_from else None,
        "valid_to": document.valid_to.isoformat() if document.valid_to else None,
        "superseded_by": document.superseded_by,
        "recorded_at": (document.recorded_at or document.created_at).isoformat(),
        "type": document.type,
        "score": item["score"],
        "source": document.source,
        "content_hash": item.get("content_hash")
        or _content_hash(repository.root / "memories" / f"{document.id}.md"),
    }
    _annotate_hit(row, document, item, why=str(item.get("why") or why))
    if is_change_event(document) or item.get("kind") == CHANGE_EVENT_KIND:
        row["kind"] = CHANGE_EVENT_KIND
    return row


_MAX_SCOPE_CHARS = 512


def checked_scope(scope: object) -> str:
    """Same rule as HTTP ``/search``: optional string of at most 512 characters."""
    if scope is None:
        return ""
    if not isinstance(scope, str):
        raise ValueError("scope must be a string")
    if len(scope) > _MAX_SCOPE_CHARS:
        raise ValueError("scope too long")
    return scope.strip()


def resolve_scopes(scope: object, search_scope: str | None) -> tuple[str, str]:
    """Resolve ``(doc_scope, ontology_scope)`` from ``scope`` and ``search_scope``."""

    if search_scope is not None:
        doc_scope = validate_searchable_scope(search_scope, allow_empty=False)
        cleaned = checked_scope(scope)
        ontology_scope = "" if cleaned in SEARCHABLE_SCOPES or cleaned == "" else cleaned
        return doc_scope, ontology_scope
    cleaned = checked_scope(scope)
    if cleaned in SEARCHABLE_SCOPES:
        return cleaned, ""
    return "memories", cleaned


def _alias_candidates(
    runtime: Runtime,
    repository: Repository,
    query: str,
    *,
    directory: Path,
    source: str,
    include_history: bool,
    as_of: str | None,
    scope: str = "",
    client_message: ClientMessage,
    candidate_admit: Callable[[str], bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Alias rows for modes that do not go through ``search_vault``.

    The caller fuses these with the lexical page. A missing ``concepts/``
    directory costs one stat and adds nothing.
    """

    if directory.is_symlink() or not directory.is_dir():
        return [], [], None
    try:
        from memfw.ontology.expand import matching_memories
        from memfw.ontology.model import OntologyError
    except ImportError:
        return [], [], "alias expansion unavailable"
    try:
        hits, ambiguities = matching_memories(
            repository.root,
            query,
            tenant=runtime.tenant,
            source=source,
            include_history=include_history,
            as_of=as_of,
            scope=scope,
            concepts_dir=directory,
        )
    except (OntologyError, ValueError) as exc:
        return [], [], client_message(str(exc), repository.root)
    rows: list[dict[str, Any]] = []
    for memory_id, why in hits:
        if candidate_admit is not None and not candidate_admit(memory_id):
            continue
        path = repository.root / "memories" / f"{memory_id}.md"
        meta = readonly.read_metadata(path)
        if not meta:
            continue
        if str(meta.get("tenant") or "") != runtime.tenant:
            continue
        if source and str(meta.get("source") or "") != source:
            continue
        if runtime.allowed_sources and str(meta.get("source") or "") not in runtime.allowed_sources:
            continue
        version = meta.get("version")
        row = {
            "id": memory_id,
            "title": str(meta.get("title") or ""),
            "layer": str(meta.get("layer") or ""),
            "tier": str(meta.get("tier") or ""),
            "updated_at": readonly.iso_string(meta.get("updated_at")),
            "valid_from": readonly.optional_text(readonly.iso_string(meta.get("valid_from"))),
            "valid_to": readonly.optional_text(readonly.iso_string(meta.get("valid_to"))),
            "superseded_by": readonly.optional_text(readonly.iso_string(meta.get("superseded_by"))),
            "recorded_at": readonly.recorded_at_text(meta),
            "type": meta.get("type"),
            "score": 1.0,
            "source": str(meta.get("source") or ""),
            "content_hash": _content_hash(path),
            "why": why,
        }
        readonly.read_path.annotate(
            row,
            provenance=str(meta.get("provenance") or ""),
            source=str(meta.get("source") or ""),
            index_version=version,
            sot_version=version,
            why=why,
        )
        if is_change_event(meta):
            row["kind"] = CHANGE_EVENT_KIND
        rows.append(row)
    return rows, ambiguities, None


def _privacy_admit_key(runtime: Runtime, vault_yaml: VaultYamlSnapshot) -> Any:
    """What ``runtime.privacy_admits`` decides by, besides the document; ``None``: unknown.

    The clearance and the legacy privacy default of this ``vault.yaml``
    (``privacy_admits`` reads both), and the method itself. ``None`` when
    ``privacy_admits`` is not the class's own method (replaced on the
    instance) or ``vault.yaml`` cannot be read: the CJK joint admission is
    then computed for every search instead of reused per vault generation.
    """

    if runtime.clearance is None:
        return None
    method = getattr(runtime.privacy_admits, "__func__", None)
    if method is None or getattr(runtime.privacy_admits, "__self__", None) is not runtime:
        return None
    try:
        legacy = legacy_default_from_config(vault_yaml.checked_config())
        clearance = frozenset(runtime.clearance)
    except Exception:  # noqa: BLE001 - an unreadable setting gets no cache
        return None
    return ("privacy_admits", method, clearance, legacy)


def _retriever(
    runtime: Runtime, repository: Repository, vault_yaml: VaultYamlSnapshot,
    *, read_only: bool = False,
) -> MemoryHybridRetriever:
    # ``record_access`` off (session-safe, C6): no memory_access event, no warming.
    record = runtime.record_access(vault_yaml=vault_yaml)
    return MemoryHybridRetriever(
        repository,
        vault_yaml=vault_yaml,
        embedder=runtime.embedder,
        tenant=runtime.tenant,
        entity_enabled=runtime.entity_enabled,
        allowed_sources=runtime.allowed_sources,
        record_access=record,
        autowarm=record,
        # MM0: a hit the clearance withholds (``_cleared_rows`` drops its row)
        # is neither warmed nor access-logged, as in ``two_stage``. No
        # clearance: none, exactly as before.
        admit=(
            None if runtime.clearance is None
            else partial(runtime.privacy_admits, vault_yaml=vault_yaml)
        ),
        admit_key=_privacy_admit_key(runtime, vault_yaml),
        embedding_allow_remote=runtime.embedding_allow_remote(repository, vault_yaml=vault_yaml),
        legacy_privacy_default=legacy_default_from_config(vault_yaml.config),
        read_only=read_only,
        cjk_short_scoring=runtime.cjk_short_scoring(repository, vault_yaml=vault_yaml),
        cjk_short_scoring_max_sections=runtime.cjk_short_scoring_max_sections(
            repository, vault_yaml=vault_yaml,
        ),
    )


def _corroborate(
    repository: Repository, rows: list[dict[str, Any]], *, app: str | None,
    vault_yaml: VaultYamlSnapshot,
) -> None:
    """``labels=true``: the U5 ``corroboration`` field on every row (imported on first use)."""

    from .corroboration import rows_corroboration

    rows_corroboration(repository, rows, app=app, vault_yaml=vault_yaml)


def _supports_kwarg(target: Any, name: str) -> bool:
    """Return True if ``target`` accepts keyword argument ``name`` or ``**kwargs``."""

    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _is_change_event_row(row: Mapping[str, Any]) -> bool:
    return row.get("kind") == CHANGE_EVENT_KIND


#: Source name of the change-event channel's scope row (``memfw.recall.kernel``).
EVENTS_SCOPE_SOURCE = "events"


def _provider_scope_rows(
    recall_metrics: Mapping[str, Any],
    hits: Sequence[Mapping[str, Any]] | None,
    notes: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """One scope row per provider of a ``two_stage`` round (searchable-memory-v1 §3).

    The same fields as the recall kernel's ``SourceScope`` minus timings
    (``recall_metrics`` keeps those), so the row is stable between calls.
    ``hits`` credits ``hit_count`` with the final rows that name the provider;
    ``None`` is the events round, whose hits stay on the events row.
    ``notes`` are the note sections returned in ``payload["notes"]``: the
    notes channel's own hits, counted in every round, events open or not.
    This differs on purpose from the kernel's ``SourceScope.hit_count``, which
    leaves ``result.segments`` out (source-split-report-v1 §3 item 6):
    searchable-memory-v1 §3 has every channel count its own returned hits.
    Rows are per provider, so a provider that answers both memory and note
    refs counts both. A provider that did not answer ``ok`` counts no hit, as
    in the kernel.
    """

    out: list[dict[str, Any]] = []
    for report in recall_metrics.get("providers") or ():
        name = str(report.get("name") or "")
        status = str(report.get("status") or "error")
        ok = status == "ok"
        count = 0
        if ok:
            own = [*(hits or ()), *notes]
            count = sum(1 for hit in own if name in (hit.get("providers") or ()))
        out.append(
            {
                "source": name,
                "status": status,
                "reason": "" if ok else str(report.get("reason") or status),
                "candidate_count": int(report.get("candidates") or 0),
                "hit_count": count,
            }
        )
    return out


def _events_scope_row(event_rows: Sequence[Mapping[str, Any]], hit_count: int) -> dict[str, Any]:
    """The one extra scope row for the events round (``source: events``).

    Status and reason are the first provider's that was not ``ok``; then
    ``hit_count`` is 0, as ``memfw.recall.kernel._events_channel_row`` does.
    """

    status = "ok"
    reason = ""
    candidates = 0
    for row in event_rows:
        candidates += int(row.get("candidate_count") or 0)
        if status == "ok" and row.get("status") != "ok":
            status = str(row.get("status") or "error")
            reason = str(row.get("reason") or "")
    return {
        "source": EVENTS_SCOPE_SOURCE,
        "status": status,
        "reason": reason,
        "candidate_count": candidates,
        "hit_count": hit_count if status == "ok" else 0,
    }


def _attach_scope_rows(
    payload: dict[str, Any],
    doc_scope: str,
    events_round_metrics: Mapping[str, Any] | None,
) -> None:
    """Set ``payload["scopes"]`` for a ``two_stage`` answer (searchable-memory-v1 §3).

    Each row counts its own channel only. Note sections sit in
    ``payload["notes"]``, apart from ``results``, so the notes provider's row
    counts them in every case below; a memory provider's row counts the
    memory rows in ``results``.

    ``scope="events"``: the only round is the events round, so memory
    provider rows count no hit and the events row counts ``results``. A second
    events round (``scope="all"`` or ``intent="progress"``;
    ``events_round_metrics`` is its ``recall_metrics``): provider rows count
    ``results`` and ``notes`` only, and the events row counts ``events``.
    Otherwise events are off and there is no events row. Call it after the
    rows are final, so the counts match what is returned.
    """

    if "recall_metrics" not in payload and doc_scope != "events" and events_round_metrics is None:
        return
    main_metrics = payload.get("recall_metrics") or {}
    results = list(payload.get("results") or [])
    notes = list(payload.get("notes") or [])
    if doc_scope == "events":
        rows = _provider_scope_rows(main_metrics, None, notes)
        rows.append(_events_scope_row(rows, len(results)))
    else:
        rows = _provider_scope_rows(main_metrics, results, notes)
        if events_round_metrics is not None:
            event_rows = _provider_scope_rows(events_round_metrics, None)
            rows.append(_events_scope_row(event_rows, len(payload.get("events") or [])))
    payload["scopes"] = rows


def _withhold_private_events(
    runtime: Runtime, repository: Repository, rows: list[dict[str, Any]],
    *, vault_yaml: VaultYamlSnapshot,
) -> list[dict[str, Any]]:
    """Drop the change-event rows the strict recall policy withholds for privacy.

    searchable-memory-v1 §5/§6 row 2: a change event is returned only under
    the existing privacy rules. ``policy=strict`` already drops a private
    event (``recall_metrics.dropped.privacy``); the other paths (``mode=fts``
    and the other modes, ``policy=compat_fts``) apply no privacy rule without
    a Runtime clearance. Every change-event row is therefore judged here
    exactly as the strict filter judges it: the vault document's privacy
    class (the ``privacy`` field, ``privacy:`` tags and ``sensitivity:``
    tags/key, strictest wins, plus the lifecycle meta-index's ``privacy``
    when the event joins it, as ``VaultIdResolver`` reads it; see
    ``memfw.recall.builtin.document_meta``) must be in the strict policy's
    default clearance. An event that cannot be read, or whose meta-index
    cannot be read, is dropped (fail closed). Ordinary memories are returned
    unchanged, so the compatibility behaviour of memory rows does not move.
    """

    if not any(_is_change_event_row(row) for row in rows):
        return rows
    from memfw.projection import Lifecycle, load_lifecycle
    from memfw.recall.builtin import document_meta
    from memfw.recall.policy import DEFAULT_CLEARANCE

    # The same meta-index the strict resolver reads: the operator's
    # ``lifecycle_source``, else the vault's default file.
    try:
        source = runtime.recall_wiring(repository, vault_yaml=vault_yaml).lifecycle_source
        lifecycle = load_lifecycle(repository.root, source)
    except Exception:  # noqa: BLE001 - a bad wiring must not widen access
        lifecycle = Lifecycle(unreadable=True)

    kept: list[dict[str, Any]] = []
    for row in rows:
        if not _is_change_event_row(row):
            kept.append(row)
            continue
        try:
            document = repository.get(str(row.get("id") or ""))
        except (MemfwError, OSError, ValueError):
            continue
        meta = document_meta(document, lifecycle)
        if lifecycle.unreadable and meta.lifecycle_join == "unjoined":
            continue  # the meta-index's privacy cannot be read
        privacy, _mismatch = meta.privacy_class()
        if privacy != "unknown" and privacy in DEFAULT_CLEARANCE:
            kept.append(row)
    return kept


def _withhold_private_events_in(
    runtime: Runtime, repository: Repository, payload: dict[str, Any],
    *, vault_yaml: VaultYamlSnapshot,
) -> None:
    """``_withhold_private_events`` on ``results`` and, when present, ``events``."""

    payload["results"] = _withhold_private_events(
        runtime, repository, list(payload.get("results") or []), vault_yaml=vault_yaml,
    )
    if payload.get("events"):
        payload["events"] = _withhold_private_events(
            runtime, repository, list(payload["events"]), vault_yaml=vault_yaml,
        )


def _filter_rows(
    rows: list[dict[str, Any]], *, only_events: bool, include_events: bool
) -> list[dict[str, Any]]:
    if only_events:
        return [row for row in rows if _is_change_event_row(row)]
    if include_events:
        return rows
    return [row for row in rows if not _is_change_event_row(row)]


def _build_rows(
    repository: Repository, items: Sequence[dict[str, Any]], *, why: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for offset, item in enumerate(items):
        if "memory_type" in item:
            rows.append(_index_row(repository, item, offset, why=why))
            continue
        document = repository.get(item["id"])
        rows.append(_document_row(repository, document, item, why=why))
    return rows


def _fts_raw(
    runtime: Runtime,
    repository: Repository,
    query: str,
    page: int,
    *,
    vault_yaml: VaultYamlSnapshot,
    source: str,
    include_history: bool,
    as_of: str | None,
    fts_scope: str,
    include_change_events: bool | None,
    client_message: ClientMessage,
    cjk_short_admission: readonly.CjkShortAdmission | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    if not read_only:
        runtime.ensure_index(repository)
    # With an allow-list and no explicit source, ask the shared reader
    # once per allowed source so the SQL filters by source before the
    # page cap: filtering one capped page afterwards could return
    # fewer than ``limit`` hits, or none, while allowed hits exist.
    sources = [source] if source or not runtime.allowed_sources else runtime.allowed_sources
    merged: list[dict[str, Any]] = []
    merged_events: list[dict[str, Any]] | None = None
    fts_errors: list[str] = []
    fts_ambiguity: list[Any] = []
    fts_degraded = False
    supports_inc = _supports_kwarg(readonly.search_vault, "include_change_events")
    fetch_limit = (
        max(page, 50)
        if (fts_scope in ("events", "all") and not supports_inc) or runtime.clearance is not None
        else page
    )
    extra_kwargs: dict[str, Any] = {}
    if _supports_kwarg(readonly.search_vault, "vault_yaml"):
        extra_kwargs["vault_yaml"] = vault_yaml
    if supports_inc and include_change_events is not None:
        extra_kwargs["include_change_events"] = include_change_events
    if cjk_short_admission is not None:
        extra_kwargs["cjk_short_admission"] = cjk_short_admission
    if read_only and _supports_kwarg(readonly.search_vault, "immutable"):
        extra_kwargs["immutable"] = True
    for each in dict.fromkeys(sources):
        payload = readonly.search_vault(
            repository.root,
            query,
            limit=fetch_limit,
            source=each,
            tenant=runtime.tenant,
            include_history=include_history,
            as_of=as_of,
            scope=fts_scope,
            clearance=runtime.clearance,
            **extra_kwargs,
        )
        fts_degraded = fts_degraded or bool(payload.get("degraded"))
        merged.extend(
            item
            for item in payload["results"]
            if not runtime.allowed_sources or item["source"] in runtime.allowed_sources
        )
        if "events" in payload:
            if merged_events is None:
                merged_events = []
            merged_events.extend(
                item
                for item in payload["events"]
                if not runtime.allowed_sources or item["source"] in runtime.allowed_sources
            )
        for message in payload.get("errors") or []:
            text = client_message(str(message), repository.root)
            if text not in fts_errors:
                fts_errors.append(text)
        for entry in payload.get("ambiguity") or []:
            if entry not in fts_ambiguity:
                fts_ambiguity.append(entry)
    if len(sources) > 1:
        merged.sort(key=lambda item: -float(item.get("score") or 0.0))
        if merged_events is not None:
            merged_events.sort(key=lambda item: -float(item.get("score") or 0.0))
    out: dict[str, Any] = {
        "mode": "fts",
        "degraded": fts_degraded,
        "errors": fts_errors,
        "model_versions": {},
        "results": merged[:fetch_limit],
    }
    if merged_events is not None:
        out["events"] = merged_events[:fetch_limit]
    if fts_ambiguity:
        out["ambiguity"] = fts_ambiguity
    return out


def _clamped_page(limit: int, *, mode: str) -> int:
    raw = int(limit)
    floor = 0 if mode in ("hybrid", "vector") else 1
    return max(floor, min(raw, 50))


def _single_mode_channel(
    runtime: Runtime,
    repository: Repository,
    query: str,
    limit: int,
    *,
    vault_yaml: VaultYamlSnapshot,
    mode: str,
    source: str,
    include_history: bool,
    as_of: str | None,
    rounds: int | None,
    ontology_scope: str,
    target_scope: str,
    include_change_events: bool,
    client_message: ClientMessage,
    cjk_short_admission: readonly.CjkShortAdmission | None = None,
    read_only: bool = False,
) -> tuple[
    dict[str, Any], list[dict[str, Any]], list[Any], str | None, list[dict[str, Any]] | None
]:
    from memfw.core.ops_config import resolve_concepts_dir

    try:
        concepts = resolve_concepts_dir(repository.root, snapshot=vault_yaml)
        expand = concepts.is_dir() and not concepts.is_symlink()
    except ValueError:
        concepts = None
        expand = False
    page = _clamped_page(limit, mode=mode)
    if mode == "fts":
        fts_scope = (
            "events"
            if target_scope == "events"
            else ("all" if target_scope == "all" and not ontology_scope else ontology_scope)
        )
        include_arg = (
            include_change_events
            if target_scope == "memories" and include_change_events
            else None
        )
        result = _fts_raw(
            runtime,
            repository,
            query,
            page,
            vault_yaml=vault_yaml,
            source=source,
            include_history=include_history,
            as_of=as_of,
            fts_scope=fts_scope,
            include_change_events=include_arg,
            client_message=client_message,
            cjk_short_admission=cjk_short_admission,
            read_only=read_only,
        )
        rows = _build_rows(repository, result["results"], why="lexical")
        rows = _cleared_rows(runtime, repository, rows, vault_yaml=vault_yaml)
        rows = _filter_rows(
            rows,
            only_events=(target_scope == "events"),
            include_events=(target_scope == "memories" and include_change_events),
        )[:page]
        event_rows: list[dict[str, Any]] | None = None
        if target_scope == "all":
            if "events" in result:
                raw_events = result["events"]
            else:
                raw_events = _fts_raw(
                    runtime,
                    repository,
                    query,
                    page,
                    vault_yaml=vault_yaml,
                    source=source,
                    include_history=include_history,
                    as_of=as_of,
                    fts_scope="events",
                    include_change_events=None,
                    client_message=client_message,
                    cjk_short_admission=cjk_short_admission,
                    read_only=read_only,
                )["results"]
            built_events = _build_rows(repository, raw_events, why="lexical")
            cleared_events = _cleared_rows(runtime, repository, built_events, vault_yaml=vault_yaml)
            seen_ids = {str(row["id"]) for row in rows}
            event_rows = [
                row
                for row in _filter_rows(cleared_events, only_events=True, include_events=True)
                if str(row["id"]) not in seen_ids
            ][:page]
        return result, rows, list(result.get("ambiguity") or []), None, event_rows

    candidate_admit = readonly.cjk_id_admission(query, cjk_short_admission)
    if mode == "multihop":
        if not read_only:
            runtime.ensure_index(repository)
        parsed_as_of = None
        if as_of:
            parsed_as_of = datetime.fromisoformat(as_of)
            if parsed_as_of.tzinfo is None or parsed_as_of.utcoffset() is None:
                raise ValueError("as_of must include a timezone")
        extra_mh: dict[str, Any] = {}
        if candidate_admit is not None:
            extra_mh["candidate_admit"] = candidate_admit
        if target_scope == "events":
            if _supports_kwarg(search_multihop, "only_change_events"):
                extra_mh["only_change_events"] = True
            elif _supports_kwarg(search_multihop, "include_change_events"):
                extra_mh["include_change_events"] = True
        elif include_change_events and _supports_kwarg(search_multihop, "include_change_events"):
            extra_mh["include_change_events"] = True
        need_oversample = (
            target_scope == "events" and "only_change_events" not in extra_mh
        ) or (
            target_scope == "memories"
            and not include_change_events
            and not _supports_kwarg(search_multihop, "include_change_events")
        )
        result = search_multihop(
            repository,
            query,
            limit=50 if (expand or need_oversample) else page,
            tenant=runtime.tenant,
            source=source,
            allowed_sources=runtime.allowed_sources,
            include_history=include_history,
            as_of=parsed_as_of,
            rounds=rounds,
            **extra_mh,
        )
    else:
        retriever = _retriever(runtime, repository, vault_yaml, read_only=read_only)
        extra_hr: dict[str, Any] = {}
        if candidate_admit is not None:
            extra_hr["cjk_admit"] = candidate_admit
        if target_scope == "events":
            if _supports_kwarg(retriever.search, "only_change_events"):
                extra_hr["only_change_events"] = True
            elif _supports_kwarg(retriever.search, "include_change_events"):
                extra_hr["include_change_events"] = True
        elif include_change_events and _supports_kwarg(retriever.search, "include_change_events"):
            extra_hr["include_change_events"] = True
        need_oversample = (
            target_scope == "events" and "only_change_events" not in extra_hr
        ) or (
            target_scope == "memories"
            and not include_change_events
            and not _supports_kwarg(retriever.search, "include_change_events")
        )
        result = retriever.search(
            query,
            limit=(
                50
                if (expand or need_oversample or runtime.clearance is not None) and page
                else page
            ),
            mode=mode,
            source=source,
            include_history=include_history,
            as_of=as_of,
            tenant=runtime.tenant,
            **extra_hr,
        )

    if "embedder_mismatch" in result.get("errors", []):
        return result, [], [], None, None

    why = "lexical" if result["mode"] == "fts" else "semantic"
    rows = _build_rows(repository, result["results"], why=why)
    alias_rows: list[dict[str, Any]] = []
    ambiguities: list[Any] = []
    alias_note: str | None = None
    if expand and page and concepts is not None:
        alias_rows, ambiguities, alias_note = _alias_candidates(
            runtime,
            repository,
            query,
            directory=concepts,
            source=source,
            include_history=include_history,
            as_of=as_of,
            scope=ontology_scope,
            client_message=client_message,
            candidate_admit=candidate_admit,
        )
        if alias_rows:
            alias_rows = _cleared_rows(runtime, repository, alias_rows, vault_yaml=vault_yaml)
            alias_rows = _filter_rows(
                alias_rows,
                only_events=(target_scope == "events"),
                include_events=(target_scope == "memories" and include_change_events),
            )
    if alias_rows:
        from memfw.ontology.expand import fuse_rows

        rows = fuse_rows(rows, alias_rows, limit=max(page, 50))
    rows = _cleared_rows(runtime, repository, rows, vault_yaml=vault_yaml)
    rows = _filter_rows(
        rows,
        only_events=(target_scope == "events"),
        include_events=(target_scope == "memories" and include_change_events),
    )
    if (
        target_scope == "events"
        and mode in ("hybrid", "vector")
        and not rows
        and page > 0
        and (runtime.embedder is None or result["mode"] == "fts")
    ):
        fts_events = _fts_raw(
            runtime,
            repository,
            query,
            page,
            vault_yaml=vault_yaml,
            source=source,
            include_history=include_history,
            as_of=as_of,
            fts_scope="events",
            include_change_events=None,
            client_message=client_message,
            cjk_short_admission=cjk_short_admission,
            read_only=read_only,
        )
        rows = _build_rows(repository, fts_events["results"], why="lexical")
        rows = _cleared_rows(runtime, repository, rows, vault_yaml=vault_yaml)
        rows = _filter_rows(rows, only_events=True, include_events=True)
    if len(rows) > page:
        rows = rows[:page]
    return result, rows, ambiguities, alias_note, None


def _is_fatal_embedder_mismatch(payload: Mapping[str, Any]) -> bool:
    recall = payload.get("recall")
    if not isinstance(recall, Mapping):
        return False
    return (
        bool(recall.get("fail_closed"))
        and recall.get("fallback_reason") == "embedder_mismatch"
    )


def tier_metadata(tier: str, scopes: Sequence[Any]) -> dict[str, Any]:
    """Only public source status. Pre-admission counts can disclose hidden matches."""
    return {
        "tier": tier,
        "scopes": [
            {"source": row.source, "status": row.status, "reason": row.reason} for row in scopes
        ],
    }


def _tier_search(
    runtime: Runtime,
    repository: Repository,
    query: str,
    limit: int,
    *,
    tier: str,
    source: str,
    include_history: bool,
    as_of: str | None,
    scope: str,
    doc_scope: str,
    intent: str | None,
    include_change_events: bool,
    vault_yaml: VaultYamlSnapshot,
    cjk_short_admission: readonly.CjkShortAdmission | None,
    read_only: bool,
    tier_admit: Callable[[str], bool | str] | None,
) -> dict[str, Any]:
    from memfw.recall.boundary import HEAVY_SOURCES, RecallBoundary
    from memfw.recall.builtin import meta_from_document
    from memfw.recall.policy import FilterPolicy, evaluate

    readonly.check_query_text(query.strip())
    parsed = datetime.fromisoformat(readonly.normalise_as_of(as_of)) if as_of else None
    if vault_yaml.error_code:
        raise RecallConfigError("bad_config", diagnostic=vault_yaml.error_code)
    if read_only:
        if not is_search_index_fresh(repository, strict_readonly=True):
            raise SearchIndexUnavailableError("search index missing or stale")
    elif not runtime.diagnostic_recall:
        runtime.ensure_index(repository)
    kernel = runtime.build_recall_kernel(
        repository,
        source=source,
        include_history=include_history,
        scope=scope,
        cjk_short_admission=cjk_short_admission,
        vault_yaml=vault_yaml,
    )
    previous = kernel.candidate_admit_for_query

    def admission(needle: str) -> Callable[[str], bool | str]:
        prior = previous(needle) if previous else None

        def check(ref: str) -> bool | str:
            try:
                document = repository.get(ref)
            except (MemfwError, OSError, ValueError):
                return False
            if document.id != ref or not runtime.visible(document, vault_yaml=vault_yaml):
                return False
            if tier_admit is not None:
                verdict = tier_admit(ref)
                if verdict is not True:
                    return verdict
            return prior(ref) if prior else True

        return check

    kernel.candidate_admit_for_query = admission
    policy = FilterPolicy(
        tenant=runtime.tenant,
        allowed_sources=tuple(runtime.allowed_sources),
        source=source,
        as_of=parsed,
        include_history=include_history,
        change_event_mode="include" if include_change_events else "exclude",
    )
    boundary = RecallBoundary(
        tier=tier,
        filters=policy,
        scope=doc_scope,
        intent=intent,
        sources=(
            tuple(dict.fromkeys((*kernel.providers, *HEAVY_SOURCES)))
            if tier == "accurate"
            else tuple(kernel.providers)
        ),
        limit=_clamped_page(limit, mode="two_stage"),
        timeout_seconds=runtime.provider_timeout,
        total_timeout_seconds=runtime.total_timeout,
    )
    outcome = kernel.search(query, boundary)

    def render(hits: Sequence[Any], events: bool) -> list[dict[str, Any]]:
        from dataclasses import replace
        from datetime import UTC

        rows = []
        current = replace(policy, change_event_mode="only") if events else policy
        for hit in hits:
            try:
                document = repository.get(hit.memory_id)
            except (MemfwError, OSError, ValueError):
                continue
            if document.id != hit.memory_id or not runtime.visible(document, vault_yaml=vault_yaml):
                continue
            if not evaluate(meta_from_document(document), current, now=datetime.now(UTC)).kept:
                continue
            row = _document_row(
                repository,
                document,
                {"score": hit.score},
                why="related"
                if "sag" in hit.providers
                else ("lexical" if "fts" in hit.providers else "semantic"),
            )
            row.update(providers=list(hit.providers), recall_labels=list(hit.labels))
            if is_change_event(document):
                row["kind"] = CHANGE_EVENT_KIND
            rows.append(row)
        return rows

    payload = {
        "mode": "two_stage",
        "policy": "strict",
        "degraded": outcome.partial,
        "errors": [],
        "model_versions": {},
        "results": render(outcome.hits, doc_scope == "events"),
        **tier_metadata(tier, outcome.scope),
    }
    notes = note_rows(outcome.segments, clearance=runtime.clearance)
    if notes:
        payload["notes"] = notes
    if doc_scope == "all" or (doc_scope == "memories" and intent == PROGRESS_INTENT):
        payload["events"] = render(outcome.events, True)
    return payload


def memory_search(
    runtime: Runtime,
    repository: Repository,
    query: str,
    limit: int,
    *,
    tier: str = "fast",
    tier_admit: Callable[[str], bool | str] | None = None,
    mode: str,
    source: str,
    include_history: bool,
    as_of: str | None,
    rounds: int | None,
    scope: str,
    policy: str,
    labels: bool,
    client_message: ClientMessage,
    app: str | None = None,
    include_change_events: bool = False,
    intent: str | None = None,
    search_scope: str | None = None,
    cjk_short_admission: readonly.CjkShortAdmission | None = None,
    vault_yaml: VaultYamlSnapshot | None = None,
    shadow_keep: Callable[[MemoryDocument], bool] | None = None,
    shadow_event_keep: Callable[[MemoryDocument], bool] | None = None,
    shadow_log_runner: Any | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    """One ``memory_search`` call on the caller's open vault.

    ``Runtime.search`` has checked the arguments (non-empty query, known
    ``policy``, only with ``two_stage``; ``scope`` cleaned; ``source``
    allowed) and opened ``repository``. ``labels`` adds the U5
    ``corroboration`` field to every row, in every mode, as ``app`` sees it.

    Balanced and accurate use fixed waves and reject explicit rounds.
    They run no shadow search, so shadow_keep, shadow_event_keep and
    shadow_log_runner are ignored. Live admission uses tier_admit.
    """

    from memfw.recall.boundary import TIERS

    if tier not in TIERS:
        raise ValueError("tier")
    doc_scope, ontology_scope = resolve_scopes(scope, search_scope)
    vault_yaml = runtime.vault_yaml_snapshot(repository.root) if vault_yaml is None else vault_yaml
    # A bad ``search.fts.cjk_short_scoring`` value is a configuration error
    # in every mode, not only where the setting applies (never silently off).
    # A ``search``/``search.fts`` that is not a mapping is refused only by
    # ``_retriever``, which applies the setting; other modes ignore it, as
    # 0.8.1 did.
    runtime.cjk_short_scoring(repository, vault_yaml=vault_yaml, strict=False)
    runtime.cjk_short_scoring_max_sections(repository, vault_yaml=vault_yaml, strict=False)
    if tier != "fast":
        if rounds is not None:
            raise ValueError(f"rounds is not supported for tier={tier}")
        # Fleet supplies these hooks even when no shadow search runs.
        del shadow_keep, shadow_event_keep, shadow_log_runner
        payload = _tier_search(
            runtime, repository, query, limit, tier=tier, source=source, tier_admit=tier_admit,
            include_history=include_history, as_of=as_of, scope=ontology_scope,
            doc_scope=doc_scope, intent=intent, include_change_events=include_change_events,
            vault_yaml=vault_yaml, cjk_short_admission=cjk_short_admission, read_only=read_only,
        )
        if labels:
            for key in ("results", "events"):
                if payload.get(key):
                    _corroborate(repository, payload[key], app=app, vault_yaml=vault_yaml)
        return payload
    if mode == "two_stage":
        if vault_yaml.error_code:
            raise RecallConfigError("bad_config", diagnostic=vault_yaml.error_code)
        change_event_mode = (
            "only"
            if doc_scope == "events"
            else ("include" if doc_scope == "memories" and include_change_events else "exclude")
        )
        two_stage_payload = _search_two_stage(
            runtime,
            repository,
            query,
            limit,
            source=source,
            include_history=include_history,
            as_of=as_of,
            scope=ontology_scope,
            policy=policy,
            client_message=client_message,
            change_event_mode=change_event_mode,
            cjk_short_admission=cjk_short_admission,
            vault_yaml=vault_yaml,
            shadow_keep=shadow_keep,
            shadow_log_runner=shadow_log_runner,
            read_only=read_only,
        )
        if _is_fatal_embedder_mismatch(two_stage_payload):
            _attach_scope_rows(two_stage_payload, doc_scope, None)
            return two_stage_payload
        events_round_metrics: Mapping[str, Any] | None = None
        if intent is not None and intent != PROGRESS_INTENT:
            two_stage_payload["events"] = []
        elif doc_scope == "all" or (doc_scope == "memories" and intent == PROGRESS_INTENT):
            page = _clamped_page(limit, mode="two_stage")
            events_limit = page if doc_scope == "all" else min(page, PROGRESS_EVENTS_LIMIT)
            events_payload = _search_two_stage(
                runtime,
                repository,
                query,
                events_limit,
                source=source,
                include_history=include_history,
                as_of=as_of,
                scope=ontology_scope,
                policy=policy,
                client_message=client_message,
                change_event_mode="only",
                cjk_short_admission=cjk_short_admission,
                vault_yaml=vault_yaml,
                shadow_keep=shadow_event_keep if shadow_event_keep is not None else shadow_keep,
                shadow_log_runner=shadow_log_runner,
                read_only=read_only,
            )
            if _is_fatal_embedder_mismatch(events_payload):
                two_stage_payload["results"] = []
                two_stage_payload["events"] = []
                two_stage_payload["degraded"] = True
                two_stage_payload.pop("notes", None)
                for message in events_payload["errors"]:
                    if message not in two_stage_payload["errors"]:
                        two_stage_payload["errors"].append(message)
                events_round_metrics = events_payload.get("recall_metrics") or {}
                _attach_scope_rows(two_stage_payload, doc_scope, events_round_metrics)
                return two_stage_payload
            seen_ids = {str(row["id"]) for row in two_stage_payload["results"]}
            two_stage_payload["events"] = [
                row
                for row in events_payload["results"]
                if _is_change_event_row(row) and str(row["id"]) not in seen_ids
            ][:events_limit]
            for message in events_payload["errors"]:
                if message not in two_stage_payload["errors"]:
                    two_stage_payload["errors"].append(message)
            events_round_metrics = events_payload.get("recall_metrics") or {}
        _withhold_private_events_in(runtime, repository, two_stage_payload, vault_yaml=vault_yaml)
        _attach_scope_rows(two_stage_payload, doc_scope, events_round_metrics)
        if labels:
            _corroborate(repository, two_stage_payload["results"], app=app, vault_yaml=vault_yaml)
            if two_stage_payload.get("events"):
                _corroborate(
                    repository, two_stage_payload["events"], app=app, vault_yaml=vault_yaml,
                )
        if runtime.diagnostic_recall:
            return two_stage_payload
        return _knowledge_features(runtime, repository, two_stage_payload, query, vault_yaml)

    vault_yaml.checked_config()
    main_target = "all" if (doc_scope == "all" and mode == "fts") else (
        "events" if doc_scope == "events" else "memories"
    )
    main_include = doc_scope == "memories" and include_change_events
    result, rows, ambiguities, alias_note, fts_events = _single_mode_channel(
        runtime,
        repository,
        query,
        limit,
        vault_yaml=vault_yaml,
        mode=mode,
        source=source,
        include_history=include_history,
        as_of=as_of,
        rounds=rounds,
        ontology_scope=ontology_scope,
        target_scope=main_target,
        include_change_events=main_include,
        client_message=client_message,
        cjk_short_admission=cjk_short_admission,
        read_only=read_only,
    )
    if "embedder_mismatch" in result.get("errors", []):
        # A closed semantic projection has no page to supplement. In particular,
        # ontology aliases and knowledge lanes must not turn it into a success.
        return {
            "mode": result["mode"],
            "degraded": True,
            "errors": [
                client_message(str(item), repository.root) for item in result["errors"]
            ],
            "model_versions": result["model_versions"],
            "results": [],
        }
    rows = _withhold_private_events(runtime, repository, rows, vault_yaml=vault_yaml)
    if labels and rows:
        # Opt-in (U2): the Runtime computes them with the compat_fts policy
        # these modes filter by; without the flag rows are unchanged.
        found = runtime.open_question_labels(
            repository,
            [str(row["id"]) for row in rows],
            policy_name=policy,
            source=source,
            include_history=include_history,
            as_of=(
                datetime.fromisoformat(readonly.normalise_as_of(as_of))
                if as_of is not None
                else None
            ),
            scope=ontology_scope,
            vault_yaml=vault_yaml,
            strict_readonly=read_only,
        )
        for row in rows:
            row["recall_labels"] = list(found.get(str(row["id"]), ()))
        _corroborate(repository, rows, app=app, vault_yaml=vault_yaml)
    errors = [client_message(str(item), repository.root) for item in result["errors"]]
    if alias_note:
        errors.append(alias_note)
    payload = {
        "mode": result["mode"],
        "degraded": result["degraded"],
        "errors": errors,
        "model_versions": result["model_versions"],
        "results": rows,
    }
    if intent is not None and intent != PROGRESS_INTENT:
        payload["events"] = []
    elif doc_scope == "all" or (doc_scope == "memories" and intent == PROGRESS_INTENT):
        page = _clamped_page(limit, mode=mode)
        events_limit = page if doc_scope == "all" else min(page, PROGRESS_EVENTS_LIMIT)
        if events_limit <= 0:
            payload["events"] = []
        elif fts_events is not None:
            payload["events"] = fts_events[:events_limit]
        else:
            evt_res, evt_rows, _amb, evt_alias_note, _ = _single_mode_channel(
                runtime,
                repository,
                query,
                events_limit,
                vault_yaml=vault_yaml,
                mode=mode,
                source=source,
                include_history=include_history,
                as_of=as_of,
                rounds=rounds,
                ontology_scope=ontology_scope,
                target_scope="events",
                include_change_events=True,
                client_message=client_message,
                cjk_short_admission=cjk_short_admission,
                read_only=read_only,
            )
            if "embedder_mismatch" in evt_res.get("errors", []):
                return {
                    "mode": evt_res["mode"],
                    "degraded": True,
                    "errors": [
                        client_message(str(item), repository.root)
                        for item in evt_res["errors"]
                    ],
                    "model_versions": evt_res["model_versions"],
                    "results": [],
                }
            seen_ids = {str(row["id"]) for row in rows}
            payload["events"] = [
                row
                for row in evt_rows
                if _is_change_event_row(row) and str(row["id"]) not in seen_ids
            ][:events_limit]
            for message in evt_res["errors"]:
                text = client_message(str(message), repository.root)
                if text not in payload["errors"]:
                    payload["errors"].append(text)
            if evt_alias_note and evt_alias_note not in payload["errors"]:
                payload["errors"].append(evt_alias_note)
    _withhold_private_events_in(runtime, repository, payload, vault_yaml=vault_yaml)
    if ambiguities:
        payload["ambiguity"] = ambiguities
    if "route" in result:
        payload["route"] = result["route"]
    return _knowledge_features(runtime, repository, payload, query, vault_yaml)


def _cleared_rows(
    runtime: Runtime, repository: Repository, rows: list[dict[str, Any]],
    *, vault_yaml: VaultYamlSnapshot,
) -> list[dict[str, Any]]:
    """Drop rows the Runtime's privacy clearance does not admit (MM0).

    No clearance (the default) returns ``rows`` unchanged. Otherwise every row
    is checked against its Markdown file, whatever mode produced it, so a
    stale index or a provider cannot widen access; an unreadable memory is
    dropped. A page may then hold fewer than ``limit`` rows.
    """

    if runtime.clearance is None:
        return rows
    kept: list[dict[str, Any]] = []
    for row in rows:
        try:
            document = repository.get(str(row.get("id") or ""))
        except (MemfwError, OSError, ValueError):
            continue
        if runtime.privacy_admits(document, vault_yaml=vault_yaml):
            kept.append(row)
    return kept


def _search_two_stage(
    runtime: Runtime,
    repository: Repository,
    query: str,
    limit: int,
    *,
    vault_yaml: VaultYamlSnapshot,
    source: str,
    include_history: bool,
    as_of: str | None,
    scope: str,
    policy: str,
    client_message: ClientMessage,
    change_event_mode: str = "exclude",
    cjk_short_admission: readonly.CjkShortAdmission | None = None,
    shadow_keep: Callable[[MemoryDocument], bool] | None = None,
    shadow_log_runner: Any | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    """``mode=two_stage``: recall through the coordinator, then build rows.

    Providers: FTS always, plus hybrid when an embedder is configured, plus
    the operator's ``runtime.recall.adapters`` (``Runtime.recall_adapters``;
    none by default). An adapter hit has no index row, so its row is built
    from the vault document. The coordinator resolves every candidate against the vault and filters
    it with ``policy`` before fusing, so a row is built only for a memory
    that passed the filter. Rows are then built by the same code as the
    other modes, from the provider's own index row when it returned one,
    so freshness (``stale``, ``index_version``, ``sot_version``,
    ``content_hash``) matches ``mode=fts``.

    Ontology alias expansion is not applied in this mode (yet):
    ``concepts/`` aliases do not add rows here. Provider exception
    messages never reach the payload; the coordinator keeps only fixed
    codes.
    """

    # The same input rules as ``search_vault`` (``mode=fts``), and the same
    # errors, before any provider runs.
    needle = query.strip()
    readonly.check_query_text(needle)
    page = _clamped_page(limit, mode="two_stage")
    # Like ``mode=fts``: a timestamp without a timezone is read as UTC.
    parsed_as_of = (
        datetime.fromisoformat(readonly.normalise_as_of(as_of)) if as_of is not None else None
    )
    # Before the coordinator starts its deadline: a rebuild may take a while.
    if read_only:
        if not is_search_index_fresh(repository, strict_readonly=True):
            raise SearchIndexUnavailableError("search index missing or stale")
    elif not runtime.diagnostic_recall:
        runtime.ensure_index(repository)
    recall_kwargs: dict[str, Any] = {}
    if _supports_kwarg(runtime.recall, "change_event_mode"):
        recall_kwargs["change_event_mode"] = change_event_mode
    if _supports_kwarg(runtime.recall, "vault_yaml"):
        recall_kwargs["vault_yaml"] = vault_yaml
    if cjk_short_admission is not None:
        recall_kwargs["cjk_short_admission"] = cjk_short_admission
    if shadow_keep is not None:
        recall_kwargs["shadow_keep"] = shadow_keep
    if shadow_log_runner is not None:
        recall_kwargs["shadow_log_runner"] = shadow_log_runner
    if read_only and _supports_kwarg(runtime.recall, "read_only"):
        recall_kwargs["read_only"] = True
    outcome = runtime.recall(
        repository,
        query,
        limit=max(page, 50) if runtime.clearance is not None else page,
        policy_name=policy,
        source=source,
        include_history=include_history,
        as_of=parsed_as_of,
        scope=scope,
        **recall_kwargs,
    )
    result = outcome.result
    seen = outcome.observed
    rows: list[dict[str, Any]] = []
    for hit in result.hits:
        item: dict[str, Any] | None = None
        for name in hit.providers:
            found = seen.get(name, ({}, []))[0].get(hit.memory_id)
            if found is not None:
                item = found
                break
        why = "semantic" if item is None or "memory_type" not in item else "lexical"
        if item is not None and "memory_type" in item:
            # The policy already checked both; never widen on a race.
            if str(item.get("tenant") or "") != runtime.tenant:
                continue
            if runtime.allowed_sources and item.get("source") not in runtime.allowed_sources:
                continue
            row = _index_row(repository, item, len(rows), why=why)
        else:
            try:
                document = repository.get(hit.memory_id)
            except (MemfwError, OSError, ValueError):
                continue  # removed or unreadable since it was resolved
            if not runtime.visible(document, vault_yaml=vault_yaml):
                continue  # the policy already checked; never widen on a race
            base = dict(item or {})
            extra_why = hit.extra.get("why")
            if not base.get("why") and isinstance(extra_why, str) and extra_why:
                base["why"] = extra_why
            base["score"] = hit.score
            row = _document_row(repository, document, base, why=why)
        if hit.extra.get("kind") == CHANGE_EVENT_KIND:
            row["kind"] = CHANGE_EVENT_KIND
        row["score"] = hit.score
        row["providers"] = list(hit.providers)
        row["recall_labels"] = list(hit.labels)
        rows.append(row)
    rows = _cleared_rows(runtime, repository, rows, vault_yaml=vault_yaml)
    rows = _filter_rows(
        rows,
        only_events=(change_event_mode == "only"),
        include_events=(change_event_mode == "include"),
    )[:page]
    errors: list[str] = []
    ambiguities: list[Any] = []
    payload_degraded = False
    # Providers that answered with a degraded page (their own fallback), by
    # name: the fixed signal ``retrieval_health`` reads (``source_fallback``).
    degraded_sources: list[str] = []
    for name in result.labels.providers:
        for raw in seen.get(name, ({}, []))[1]:
            if raw.get("degraded"):
                payload_degraded = True
                if name not in degraded_sources:
                    degraded_sources.append(name)
            for message in raw.get("errors") or []:
                text = client_message(str(message), repository.root)
                if text not in errors:
                    errors.append(text)
            for entry in raw.get("ambiguity") or []:
                if entry not in ambiguities:
                    ambiguities.append(entry)
    for code in outcome.errors:
        # A post-filter warm or access event failed; the rows stand.
        payload_degraded = True
        if code not in errors:
            errors.append(code)
    labels = result.labels
    if any(code == "unavailable:embedder_mismatch" for code in labels.degraded.values()):
        payload_degraded = True
        if "embedder_mismatch" not in errors:
            errors.append("embedder_mismatch")
    metrics = result.metrics.as_dict()
    notes = note_rows(result.segments, clearance=runtime.clearance)
    if runtime.clearance is not None:
        # Pre-clearance candidate totals can reveal even hits beyond the page.
        # Preserve detailed metrics for callers without a clearance boundary.
        # Unresolved refs preserve the broken-link diagnostic. A missing or
        # withheld ref gives the same resolution outcome.
        unresolved = result.metrics.dropped.get("unresolved")
        metrics.update(
            returned=len(rows), resolved=len(rows),
            dropped={"unresolved": unresolved} if unresolved else {},
            privacy_source_mismatch=0,
        )
        visible = [*rows, *notes]
        for report in metrics["providers"]:
            kept = sum(report["name"] in row["providers"] for row in visible)
            report.update(candidates=kept, invalid=0, kept=kept)
        metrics.pop("segments", None)
        if notes:
            metrics["segments"] = len(notes)
    payload = {
        "mode": "two_stage",
        "policy": policy,
        # The one flag to read: true when any provider or resolver
        # degraded, the call failed closed, or a provider reported a
        # degraded page (``recall`` says which).
        "degraded": bool(
            labels.degraded or labels.resolvers_degraded or labels.fail_closed or payload_degraded
        ),
        "errors": errors,
        "model_versions": {},
        "results": rows,
        "recall": labels.as_dict(),
        "recall_metrics": metrics,
    }
    if ambiguities:
        payload["ambiguity"] = ambiguities
    if degraded_sources:
        # Only when a provider's page was degraded: otherwise the shape is unchanged.
        payload["degraded_sources"] = sorted(degraded_sources)
    if notes:
        # Only when a notes resolver answered: memory-only output is unchanged.
        payload["notes"] = notes
    return payload


def note_rows(
    segments: Sequence[Any], *, clearance: frozenset[str] | None = None
) -> list[dict[str, Any]]:
    """``two_stage`` rows for the note sections the coordinator returned.

    Kept apart from ``results`` (memories) and labelled ``source: notes``.
    ``title``, ``heading`` and ``content`` are what ``notes_search`` returns
    for the section; nothing else of the note is added. A Runtime privacy
    clearance (MM0) applies to them as to memory rows.
    """

    return [
        {
            "source": "notes",
            "ref": segment.ref,
            "path": segment.path,
            "title": segment.title,
            "heading": segment.anchor,
            "content": segment.snippet,
            "score": segment.score,
            "providers": list(segment.providers),
            "recall_labels": list(segment.labels),
        }
        for segment in segments
        if segment.source == "notes" and (clearance is None or segment.privacy in clearance)
    ]


def _knowledge_features(
    runtime: Runtime, repository: Repository, payload: dict[str, Any], query: str,
    vault_yaml: VaultYamlSnapshot,
) -> dict[str, Any]:
    """Opt-in knowledge lanes, kept apart from memory RRF/access/warming.

    With both switches unset this function returns the payload untouched and
    imports neither the graph nor the card integration.
    """

    if os.environ.get("MEMFW_KNOWLEDGE_LINKS") == "1":
        from .graph import GraphError, memory_cited_by

        for row in payload.get("notes") or []:
            try:
                cited = memory_cited_by(
                    repository,
                    str(row.get("ref") or ""),
                    tenant=runtime.tenant,
                    clearance=runtime.clearance,
                    allowed_sources=runtime.allowed_sources,
                    vault_yaml=vault_yaml,
                )
            except GraphError:
                row["cited_by"] = []
                row["cited_by_error"] = "graph_unavailable"
            else:
                row["cited_by"] = cited["memory_ids"]
                if cited["truncated"]:
                    row["cited_by_truncated"] = True
    if os.environ.get("MEMFW_KNOWLEDGE_CARDS") == "1":
        from memfw.ports.privacy import REMOTE_CLEARANCE

        from .cards import search_cards

        payload["cards"] = search_cards(
            repository,
            # The card lane is lexical and independent of the memory page/RRF.
            query,
            tenant=runtime.tenant,
            clearance=REMOTE_CLEARANCE if runtime.clearance is None else runtime.clearance,
            allowed_sources=runtime.allowed_sources,
            limit=20,
            vault_yaml=vault_yaml,
        )
    return payload


__all__ = [
    "FRESHNESS_READ_ATTEMPTS",
    "RAW_HASH_CACHE",
    "ClientMessage",
    "RawHashCache",
    "checked_scope",
    "frontmatter_version",
    "memory_search",
    "note_rows",
    "resolve_scopes",
]
