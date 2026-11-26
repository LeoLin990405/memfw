"""Typeless local dictation database reader (read-only, ``local-private``).

Reads synthetic or local Typeless SQLite stores (table ``history_v2``) using
:func:`memfw.history.sources.base.open_sqlite_readonly` with an explicit column
allowlist (``refined_text``, ``created_at``, ``audio_context`` plus safe row
ordering and deletion/status filters). Unrecognised, encrypted, audio, and
device-telemetry columns/files are never queried or opened.

All processing is strictly local and never invokes cloud models or network I/O.
Candidate helper payloads are always memory candidates (``candidate_kind=
"memory"``) defaulting to ``privacy="local-private"`` and never meta rules.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from ...ports.privacy import imported_value
from ...ports.types import ExtraValue, IngestItem
from ..parse import render
from ..redact import has_secret, redact
from .base import (
    ConversationRecord,
    SessionLocator,
    inside,
    iso_timestamp,
    open_sqlite_readonly,
    relative_key,
    sqlite_tables,
    walk_files,
)

PARSER_VERSION = "1"

logger = logging.getLogger(__name__)

AGENT = "typeless"
DEFAULT_ROOTS: tuple[str, ...] = (
    "Library/Application Support/Typeless",
    ".config/Typeless",
)
TABLE_NAME = "history_v2"
DEFAULT_PRIVACY = "local-private"
CLOUD_ALLOWED = False
ALLOWED_CANDIDATE_KINDS: frozenset[str] = frozenset({"memory"})

MAX_TEXT_CHARS = 16_000
MAX_SQL_CELL_CHARS = 65_536
MAX_AUDIO_CONTEXT_INPUT_CHARS = 65_536
MAX_AUDIO_CONTEXT_SUMMARY_CHARS = 1_024
MAX_FIELD_CHARS = 512
MAX_CANDIDATE_TITLE_CHARS = 120
MAX_CANDIDATE_BODY_CHARS = 4_000

_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_DROPPED_STATUSES = frozenset(
    {"dismissed", "error", "deleted", "failed", "cancelled", "canceled"}
)
_ALLOWLISTED_COLUMNS = (
    "id",
    "refined_text",
    "created_at",
    "audio_context",
    "updated_at",
    "status",
    "mode",
    "deleted",
    "is_deleted",
    "deleted_at",
)
_CWD_KEYS = ("cwd", "workspace", "workspace_path", "working_dir")
_PROJECT_KEYS = ("project", "project_name", "repo")
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}")
_SESSION_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+=-]{0,199}$")


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1] + "…"


def _decode_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return ""


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "deleted"}
    return False


def _is_encrypted_mapping(mapping: Mapping[str, Any]) -> bool:
    """Return True for an encrypted envelope (typeless-ingest-v1 §4.2, 070-N18).

    ``_encrypted``/``encrypted`` set to ``True``, or the mere presence of either
    ``_key`` or ``_data`` (any value), marks the whole object as an envelope.
    """

    if mapping.get("_encrypted") is True or mapping.get("encrypted") is True:
        return True
    return "_key" in mapping or "_data" in mapping


# Envelope scan limits (typeless-ingest-v1 §4.2 "解码层数", Leo 2026-11-26, 070-N18).
# Exceeding any of them fails closed: the whole ``audio_context`` is ignored (no cwd,
# project or summary) and ``AUDIO_CONTEXT_TOO_DEEP`` is logged at DEBUG on this
# module's logger (``record.reason``; ``record.limit`` names the limit hit).
AUDIO_CONTEXT_TOO_DEEP = "audio_context_too_deep"
# A top-level audio_context that starts with ``"``, ``{`` or ``[`` (after a BOM) but
# does not parse is ignored as a whole and logged with this code (fix070r3 I2).
AUDIO_CONTEXT_UNPARSABLE = "audio_context_unparsable"
_MAX_ENVELOPE_DECODE_DEPTH = 64  # JSON decodes along one path, counted from raw text
_MAX_ENVELOPE_SCAN_ITEMS = 262_144  # total items ever pushed on the worklist
# Bracket nesting cap per JSON text, checked before every ``json.loads`` (fix070r3,
# cross-version). It is NOT the contract's 64 *encoding* layers (how many times a
# string was JSON-encoded); it caps ``{``/``[`` nesting inside one JSON text. Why
# 512: CPython's json scanner and our recursive ``_strip_encrypted``/``render`` hit
# RecursionError near the default limit of 1000 at interpreter-dependent depths
# (3.11 fails between ~950 and 5000, 3.14 later), so behaviour differed by version.
# A fixed 512 sits well below both, keeps the review's 257-level plaintext, and
# makes the outcome the same everywhere: <= 512 kept, > 512 dropped as
# ``audio_context_too_deep`` / ``limit=nest_depth``. ``RecursionError`` stays as a
# backstop (``limit=recursion``) for a lowered ``sys.getrecursionlimit()``.
_MAX_JSON_BRACKET_DEPTH = 512
_ENVELOPE_WORK_FACTOR = 16  # decoded chars <= factor * input length + slack
_ENVELOPE_WORK_SLACK = 4_096


class _DecodeLimitExceeded(Exception):
    """Internal: an envelope scan hit a hard limit (``limit`` names which)."""

    def __init__(self, limit: str) -> None:
        super().__init__(limit)
        self.limit = limit


def _log_too_deep(limit: str, field: str, reason: str = AUDIO_CONTEXT_TOO_DEEP) -> None:
    logger.debug(
        "%s: %s in %s; dropped",
        reason,
        limit,
        field,
        extra={"reason": reason, "limit": limit, "field": field},
    )


_BOM = "\ufeff"
_JSON_START = ("{", "[", '"')
# An envelope key written as a JSON object key, at any escaping level
# (``"_key":``, ``\\"_key\\":``, ``\\u0022_key\\u0022:`` ...). Used only on
# JSON-looking strings that fail to parse, so an unterminated or truncated envelope
# can never be kept as plain text (fix070r3 I2).
_ENVELOPE_KEY_TEXT = re.compile(
    r'(?:\\*"|\\+u0022)(?:_key|_data|_encrypted|encrypted)(?:\\*"|\\+u0022)\s*:'
)


_JSON_STRING_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"?', re.S)
_NON_BRACKET = re.compile(r"[^\[\]{}]+")


def _bracket_depth(text: str) -> int:
    """Max ``{``/``[`` nesting of ``text`` outside string literals (no recursion)."""

    brackets = _NON_BRACKET.sub("", _JSON_STRING_LITERAL.sub("", text))
    depth = deepest = 0
    for ch in brackets:
        if ch in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
        elif depth:
            depth -= 1
    return deepest


def _check_bracket_depth(text: str) -> None:
    if text[:1] in "[{" and _bracket_depth(text) > _MAX_JSON_BRACKET_DEPTH:
        raise _DecodeLimitExceeded("nest_depth")


def _strip_text(text: str) -> str:
    """Strip whitespace and any leading BOMs (fix070r3 nit)."""

    out = text.strip()
    while out.startswith(_BOM):
        out = out[len(_BOM):].strip()
    return out


def _contains_envelope(value: Any, decodes: int = 0) -> bool:
    """Return True when ``value`` holds an encrypted envelope anywhere (070-N18).

    Walks dicts and lists and decodes every string that parses as JSON (object,
    array, or a re-encoded string) with an explicit worklist; there is no fixed
    "depth means encrypted" rule, so legitimate plaintext encoded five, six or
    eight times is kept (fix070r3 C2), and an envelope is found at any depth.

    Termination (strictly shrinking). Only strings are ever decoded. Let L be the
    length of a stripped string ``t`` that ``json.loads`` accepts:
    * ``t`` is a JSON string literal: it has two delimiting quotes, every escape
      (``\\x`` 2 chars, ``\\uXXXX`` 6 chars, a surrogate pair 12 chars) yields at
      most 2 code points from >= 2 source chars, and plain chars map 1:1, so the
      decoded string has length <= L - 2. It can never equal ``t``.
    * ``t`` is an object/array: every string inside (values *and* keys, both are
      scanned, fix070r3 I3) is a disjoint substring of ``t`` that is itself a
      string literal (so <= its own length - 2), and the brackets are not part of
      any of them, so the decoded strings' total length is < L.
    Hence the total length of strings still to decode strictly decreases with each
    decode, and the loop ends. On top of that proof the loop is also hard-bounded
    and raises ``_DecodeLimitExceeded`` (callers fail closed and log
    ``AUDIO_CONTEXT_TOO_DEEP``): <= ``_MAX_ENVELOPE_DECODE_DEPTH`` JSON decodes along
    one path (``decodes`` = loads already applied by the caller to reach ``value``),
    <= ``_MAX_ENVELOPE_SCAN_ITEMS`` worklist items, and decoded characters <=
    ``_ENVELOPE_WORK_FACTOR`` x input length + ``_ENVELOPE_WORK_SLACK``.
    ``RecursionError`` is mapped to the same. Every JSON text is also capped at
    ``_MAX_JSON_BRACKET_DEPTH`` bracket nesting before it is parsed, the same cap
    on the top-level path and inside string fields, so <= 512 levels is kept and
    deeper is dropped on every interpreter (fix070r3 I1 + 3.11 parity).

    A string that looks like JSON (``{``, ``[``, ``"`` after BOM/whitespace) but
    does not parse is plain text, unless it carries an envelope key in JSON key
    form (``_ENVELOPE_KEY_TEXT``); then it counts as an envelope.
    """

    if isinstance(value, str):
        budget = _ENVELOPE_WORK_FACTOR * len(value) + _ENVELOPE_WORK_SLACK
    else:
        budget = _ENVELOPE_WORK_FACTOR * MAX_AUDIO_CONTEXT_INPUT_CHARS + _ENVELOPE_WORK_SLACK
    # Worklist entries: (item, decode depth).
    stack: list[tuple[Any, int]] = [(value, decodes)]
    pushed = 1
    work = 0
    try:
        while stack:
            item, decodes = stack.pop()
            if isinstance(item, (dict, list)):
                if isinstance(item, dict):
                    if _is_encrypted_mapping(item):
                        return True
                    children = [*item.keys(), *item.values()]
                else:
                    children = item
                pushed += len(children)
                if pushed > _MAX_ENVELOPE_SCAN_ITEMS:
                    raise _DecodeLimitExceeded("scan_items")
                stack.extend((child, decodes) for child in children)
            elif isinstance(item, str):
                stripped = _strip_text(item)
                if not stripped.startswith(_JSON_START):
                    continue
                work += len(stripped)
                if work > budget:
                    raise _DecodeLimitExceeded("work_budget")
                _check_bracket_depth(stripped)
                try:
                    decoded = json.loads(stripped)
                except ValueError:
                    if _ENVELOPE_KEY_TEXT.search(stripped):
                        return True  # truncated/unterminated envelope text
                    continue  # not JSON: plain text, decoding stops here
                if decodes >= _MAX_ENVELOPE_DECODE_DEPTH:
                    raise _DecodeLimitExceeded("decode_layers")  # this was load #65+
                if isinstance(decoded, (dict, list, str)):
                    pushed += 1
                    if pushed > _MAX_ENVELOPE_SCAN_ITEMS:
                        raise _DecodeLimitExceeded("scan_items")
                    stack.append((decoded, decodes + 1))
    except RecursionError:
        raise _DecodeLimitExceeded("recursion") from None
    return False


def _looks_encrypted_text(text: str) -> bool:
    """Envelope check for ``refined_text``: over-limit text is dropped like an envelope."""

    try:
        return _contains_envelope(text)
    except _DecodeLimitExceeded as exc:
        _log_too_deep(exc.limit, "refined_text")
        return True


def _strip_encrypted(value: Any, decodes: int = 1) -> Any:
    """Drop envelopes and empties; ``decodes`` = JSON loads applied to reach ``value``."""

    if isinstance(value, dict):
        if _is_encrypted_mapping(value):
            return None
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if _contains_envelope(str(key), decodes):  # envelope in a key: drop entry (I3)
                continue
            sub = _strip_encrypted(item, decodes)
            if sub is None:
                continue
            if isinstance(sub, str) and not sub.strip():
                continue
            if isinstance(sub, (dict, list)) and not sub:
                continue
            cleaned[str(key)] = sub
        return cleaned
    if isinstance(value, list):
        items = []
        for item in value:
            sub = _strip_encrypted(item, decodes)
            if sub is None:
                continue
            if isinstance(sub, str) and not sub.strip():
                continue
            if isinstance(sub, (dict, list)) and not sub:
                continue
            items.append(sub)
        return items
    if isinstance(value, str) and _contains_envelope(value, decodes):
        return None
    return value


def _parse_audio_context(raw: Any) -> tuple[str, str, str]:
    """Return ``(cwd, project, summary)`` from plaintext JSON or text ``audio_context``.

    Encrypted envelopes and malformed JSON are ignored fail-closed. Content nested
    deeper than the scan limits (64 JSON decodes, typeless-ingest-v1 §4.2) or deep
    enough to raise ``RecursionError`` ignores the whole ``audio_context`` and logs
    ``AUDIO_CONTEXT_TOO_DEEP``; it never raises.
    """

    try:
        return _parse_audio_context_unbounded(raw)
    except _DecodeLimitExceeded as exc:
        _log_too_deep(exc.limit, "audio_context")
    except RecursionError:
        _log_too_deep("recursion", "audio_context")
    except _Unparsable as exc:
        _log_too_deep(exc.limit, "audio_context", AUDIO_CONTEXT_UNPARSABLE)
    return "", "", ""


class _Unparsable(Exception):
    """Internal: a JSON-looking top-level audio_context did not parse (I2)."""

    def __init__(self, limit: str) -> None:
        super().__init__(limit)
        self.limit = limit


def _parse_audio_context_unbounded(raw: Any) -> tuple[str, str, str]:

    text = _strip_text(_decode_text(raw))
    if not text or text.lower() == "null":
        return "", "", ""
    if len(text) > MAX_AUDIO_CONTEXT_INPUT_CHARS:
        if text.startswith(_JSON_START):
            raise _Unparsable("oversize")  # truncating JSON text cannot be parsed safely
        text = text[:MAX_AUDIO_CONTEXT_INPUT_CHARS]

    value, decodes = _unwrap_audio_context(text)
    if value is None:
        return "", "", ""
    if isinstance(value, dict):
        if _is_encrypted_mapping(value):
            return "", "", ""
        cleaned = _strip_encrypted(value, decodes)
        if not isinstance(cleaned, dict):
            return "", "", ""
        cwd = ""
        for key in _CWD_KEYS:
            val = cleaned.get(key)
            if isinstance(val, str) and val.strip():
                cwd = _truncate(val.strip(), MAX_FIELD_CHARS)
                break
        project = ""
        for key in _PROJECT_KEYS:
            val = cleaned.get(key)
            if isinstance(val, str) and val.strip():
                project = _truncate(val.strip(), MAX_FIELD_CHARS)
                break
        if not project and cwd and cwd.rstrip("/"):
            project = _truncate(PurePosixPath(cwd.rstrip("/")).name, MAX_FIELD_CHARS)
        if not cleaned:
            return cwd, project, ""
        summary = _collapse_ws(render(cleaned))
        return cwd, project, _truncate(summary, MAX_AUDIO_CONTEXT_SUMMARY_CHARS)
    if isinstance(value, list):
        cleaned_list = _strip_encrypted(value, decodes)
        if not isinstance(cleaned_list, list) or not cleaned_list:
            return "", "", ""
        summary = _collapse_ws(render(cleaned_list))
        return "", "", _truncate(summary, MAX_AUDIO_CONTEXT_SUMMARY_CHARS)
    if isinstance(value, str):
        if decodes and _contains_envelope(value, decodes):
            return "", "", ""
        return "", "", _truncate(_collapse_ws(value), MAX_AUDIO_CONTEXT_SUMMARY_CHARS)
    return "", "", ""


def _unwrap_audio_context(text: str) -> tuple[Any, int]:
    """Peel JSON-string layers off the whole ``audio_context`` (typeless-ingest-v1 §4.2).

    While the value is a string that (after whitespace/BOM) starts with ``"``, ``{``
    or ``[`` and parses, decode it again, each time after the bracket-depth precheck.
    Returns ``(value, decodes)``; ``value`` is None when the row must be dropped.
    The first load failing is ``_Unparsable``; a later layer failing keeps that layer
    as text unless it carries an envelope key (then dropped). More than
    ``_MAX_ENVELOPE_DECODE_DEPTH`` loads raises ``decode_layers``. Strings nested in
    field values are not unwrapped here (they render as-is, envelopes still checked).
    """

    value: Any = text
    decodes = 0
    while isinstance(value, str):
        current = _strip_text(value)
        if not current.startswith(_JSON_START):
            return current, decodes
        _check_bracket_depth(current)
        try:
            decoded = json.loads(current)
        except ValueError:
            if decodes == 0:
                kind = "malformed_string" if current.startswith('"') else "malformed_json"
                raise _Unparsable(kind) from None
            if _ENVELOPE_KEY_TEXT.search(current):
                return None, decodes
            return current, decodes
        if decodes >= _MAX_ENVELOPE_DECODE_DEPTH:
            raise _DecodeLimitExceeded("decode_layers")
        decodes += 1
        value = decoded
    return value, decodes


def _session_id_for_timestamp(timestamp: str) -> str:
    if timestamp and _DATE_PREFIX.match(timestamp):
        return f"typeless:{timestamp[:10]}"
    return "typeless:undated"


def _combine_text(refined_text: str, context_summary: str) -> str:
    body = _truncate(refined_text, MAX_TEXT_CHARS)
    if not context_summary:
        return body
    prefix = "\n[audio_context] "
    remaining = MAX_TEXT_CHARS - len(body) - len(prefix)
    if remaining <= 1:
        return body
    return f"{body}{prefix}{_truncate(context_summary, remaining)}"


def _table_columns(connection: sqlite3.Connection) -> set[str]:
    if TABLE_NAME not in sqlite_tables(connection):
        return set()
    rows = connection.execute(f"PRAGMA table_info(`{TABLE_NAME}`)").fetchall()
    return {str(row[1]) for row in rows}


def _has_rowid(connection: sqlite3.Connection) -> bool:
    try:
        connection.execute(f"SELECT rowid FROM `{TABLE_NAME}` LIMIT 0").fetchall()
    except sqlite3.Error:
        return False
    return True


def _bounded_column_expr(col: str) -> str:
    return (
        f"CASE WHEN typeof(`{col}`) = 'text' AND length(`{col}`) > {MAX_SQL_CELL_CHARS} "
        f"THEN substr(`{col}`, 1, {MAX_SQL_CELL_CHARS}) "
        f"WHEN typeof(`{col}`) = 'blob' AND length(`{col}`) > {MAX_SQL_CELL_CHARS} "
        f"THEN NULL ELSE `{col}` END AS `{col}`"
    )


def _select_rows(connection: sqlite3.Connection) -> tuple[bool, list[sqlite3.Row]]:
    columns = _table_columns(connection)
    if "refined_text" not in columns:
        return False, []
    has_rowid = _has_rowid(connection)
    selected: list[str] = ["rowid AS _rowid"] if has_rowid else ["NULL AS _rowid"]
    for col in _ALLOWLISTED_COLUMNS:
        if col not in columns:
            continue
        if col in {"refined_text", "audio_context"}:
            selected.append(_bounded_column_expr(col))
        else:
            selected.append(f"`{col}`")
    if has_rowid:
        order_by = "ORDER BY rowid ASC"
    else:
        order_cols = [f"`{c}` ASC" for c in ("created_at", "id") if c in columns]
        order_by = f"ORDER BY {', '.join(order_cols)}" if order_cols else ""
    sql = f"SELECT {', '.join(selected)} FROM `{TABLE_NAME}` {order_by}".strip()
    return has_rowid, connection.execute(sql).fetchall()


def _iter_active_entries(
    connection: sqlite3.Connection,
) -> Iterator[tuple[int, str, str, str, str, str, str, str]]:
    """Yield ``(offset, session_id, text, timestamp, cwd, project, model, digest_input)``."""

    has_rowid, rows = _select_rows(connection)
    if not rows:
        return
    fallback_index = 0
    for row in rows:
        keys = set(row.keys())
        if "deleted" in keys and _is_truthy(row["deleted"]):
            continue
        if "is_deleted" in keys and _is_truthy(row["is_deleted"]):
            continue
        if "deleted_at" in keys and row["deleted_at"] is not None:
            deleted_at = row["deleted_at"]
            if isinstance(deleted_at, (int, float)) and not isinstance(deleted_at, bool):
                if deleted_at != 0:
                    continue
            elif str(deleted_at).strip() not in {"", "0"}:
                continue
        status = _decode_text(row["status"]).strip().lower() if "status" in keys else ""
        if status in _DROPPED_STATUSES:
            continue

        raw_text = _decode_text(row["refined_text"]).strip() if "refined_text" in keys else ""
        if not raw_text or _looks_encrypted_text(raw_text):
            continue

        if has_rowid:
            raw_rowid = row["_rowid"]
            if not isinstance(raw_rowid, int) or isinstance(raw_rowid, bool) or raw_rowid < 0:
                continue
            offset = raw_rowid
        else:
            offset = fallback_index
            fallback_index += 1

        raw_created = row["created_at"] if "created_at" in keys else None
        timestamp = iso_timestamp(raw_created)
        session_id = _session_id_for_timestamp(timestamp)
        raw_ctx = row["audio_context"] if "audio_context" in keys else None
        cwd, project, ctx_summary = _parse_audio_context(raw_ctx)
        text = _combine_text(raw_text, ctx_summary)
        mode = _decode_text(row["mode"]).strip().lower() if "mode" in keys else ""
        model = "typeless:translation" if mode == "voice_translation" else ""

        updated = str(row["updated_at"]) if "updated_at" in keys and row["updated_at"] else ""
        row_id = str(row["id"]) if "id" in keys and row["id"] is not None else ""
        ctx_bytes = _decode_text(raw_ctx).encode("utf-8", errors="replace")
        ctx_hash = hashlib.sha256(ctx_bytes).hexdigest()[:16]
        text_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
        digest_input = json.dumps(
            [offset, row_id, timestamp, updated, text_hash, ctx_hash, status, mode],
            separators=(",", ":"),
        )
        yield offset, session_id, text, timestamp, cwd, project, model, digest_input


class TypelessReader:
    """Read-only SQLite reader for Typeless ``history_v2`` dictation stores."""

    agent = AGENT
    parser_version = PARSER_VERSION
    append_only = False
    default_roots: tuple[str, ...] = DEFAULT_ROOTS
    cloud_allowed = CLOUD_ALLOWED
    default_privacy = DEFAULT_PRIVACY

    def sessions(self, root: Path) -> Iterator[SessionLocator]:
        if not root.is_dir() or root.is_symlink():
            return
        for db_path in walk_files(root, _DB_SUFFIXES):
            if not inside(root, db_path):
                continue
            connection = open_sqlite_readonly(db_path)
            if connection is None:
                continue
            grouped: dict[str, list[str]] = {}
            try:
                for _offset, session_id, *_rest, digest_input in _iter_active_entries(connection):
                    grouped.setdefault(session_id, []).append(digest_input)
            except sqlite3.Error:
                continue
            finally:
                connection.close()

            rel = relative_key(root, db_path)
            for session_id in sorted(grouped):
                hasher = hashlib.sha256()
                for item in grouped[session_id]:
                    hasher.update(item.encode("utf-8"))
                    hasher.update(b"\n")
                yield SessionLocator(
                    agent=self.agent,
                    path=db_path,
                    key=f"{rel}#{session_id}",
                    session_id=session_id,
                    extra={"session_id": session_id},
                    fingerprint=hasher.hexdigest()[:24],
                )

    def read(self, locator: SessionLocator, *, after: int = -1) -> Iterator[ConversationRecord]:
        target_session = locator.session_id or str(locator.extra.get("session_id") or "")
        connection = open_sqlite_readonly(locator.path)
        if connection is None:
            return
        try:
            entries = list(_iter_active_entries(connection))
        except sqlite3.Error:
            return
        finally:
            connection.close()

        turns: dict[str, int] = {}
        for offset, session_id, text, timestamp, cwd, project, model, _digest in entries:
            if target_session and session_id != target_session:
                continue
            turn = turns.get(session_id, 0)
            turns[session_id] = turn + 1
            if offset <= after:
                continue
            yield ConversationRecord(
                agent=self.agent,
                session_id=session_id,
                offset=offset,
                turn=turn,
                role="user",
                text=text,
                timestamp=timestamp,
                tool_calls=(),
                cwd=cwd,
                project=project,
                model=model,
                origin="",
                parent_session="",
            )


def typeless_cloud_allowed(config: Mapping[str, Any] | None = None) -> bool:
    """Typeless never permits cloud model or network transmission, regardless of config."""

    _ = config
    return CLOUD_ALLOWED


def _resolve_privacy(privacy: str | None) -> str:
    if privacy is None or (isinstance(privacy, str) and not privacy.strip()):
        return DEFAULT_PRIVACY
    resolved = imported_value(privacy)
    return resolved if resolved is not None else DEFAULT_PRIVACY


def _candidate_title(body: str, explicit_title: str | None) -> str:
    raw = explicit_title if explicit_title is not None else body.split("\n[audio_context]", 1)[0]
    first_line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    stripped = first_line.lstrip("#").strip()
    cleaned = _collapse_ws(redact(stripped)) if stripped else ""
    return _truncate(cleaned, MAX_CANDIDATE_TITLE_CHARS) or "Typeless dictation"


def memory_candidate_payload(
    record: ConversationRecord,
    *,
    title: str | None = None,
    tags: Sequence[str] = (),
    privacy: str | None = None,
    cloud_enabled: bool = False,
) -> dict[str, Any] | None:
    """Build a local-only, ``local-private`` memory candidate payload from a Typeless record.

    Pure helper: performs zero disk, network, or model I/O even if
    ``cloud_enabled=True``. Never emits meta-rule candidates. Returns ``None``
    when the record is empty or triggers secret detection.
    """

    _ = cloud_enabled  # Explicitly ignored: Typeless never transmits to cloud backends.
    if record.agent != AGENT:
        raise ValueError(f"expected agent {AGENT!r}, got {record.agent!r}")
    if isinstance(record.offset, bool) or record.offset < 0:
        raise ValueError("record.offset must be a non-negative integer")

    raw_text = record.text.strip() if isinstance(record.text, str) else ""
    if not raw_text:
        return None
    if (
        has_secret(raw_text)
        or (record.cwd and has_secret(record.cwd))
        or (record.project and has_secret(record.project))
        or (title is not None and has_secret(title))
    ):
        return None

    resolved_privacy = _resolve_privacy(privacy)
    session_id = record.session_id.strip() if isinstance(record.session_id, str) else ""
    if not session_id or not _SESSION_SAFE.fullmatch(session_id) or ".." in session_id:
        session_id = "typeless:undated"

    redacted_body = _truncate(redact(raw_text).strip(), MAX_CANDIDATE_BODY_CHARS)
    if not redacted_body:
        return None
    resolved_title = _candidate_title(raw_text, title)
    external_ref = f"conversation:{AGENT}/{session_id}@{record.offset}"

    merged_tags: list[str] = ["source:typeless", f"privacy:{resolved_privacy}"]
    for tag in tags:
        if not isinstance(tag, str):
            continue
        item = _collapse_ws(redact(tag)).strip()
        if not item or item.lower().startswith("privacy:") or item in merged_tags:
            continue
        merged_tags.append(_truncate(item, 64))

    metadata: dict[str, ExtraValue] = {
        "type": "candidate",
        "candidate_kind": "memory",
        "authority": False,
        "privacy": resolved_privacy,
        "source": AGENT,
        "agent": AGENT,
        "session_id": session_id,
        "offset": record.offset,
        "timestamp": _truncate(record.timestamp.strip(), 64) if record.timestamp else "",
        "cloud_allowed": CLOUD_ALLOWED,
    }

    return {
        "schema": "memfw-memory-candidate/1",
        "candidate_kind": "memory",
        "type": "candidate",
        "authority": False,
        "privacy": resolved_privacy,
        "source": AGENT,
        "epistemic": "experience",
        "causal": "none",
        "external_ref": external_ref,
        "evidence": [external_ref],
        "title": resolved_title,
        "body": redacted_body,
        "tags": merged_tags,
        "metadata": metadata,
    }


def memory_candidates_from_records(
    records: Iterable[ConversationRecord],
    *,
    title: str | None = None,
    tags: Sequence[str] = (),
    privacy: str | None = None,
    cloud_enabled: bool = False,
) -> list[dict[str, Any]]:
    """Build local-only memory candidate payloads for a stream of Typeless records."""

    out: list[dict[str, Any]] = []
    for record in records:
        payload = memory_candidate_payload(
            record,
            title=title,
            tags=tags,
            privacy=privacy,
            cloud_enabled=cloud_enabled,
        )
        if payload is not None:
            out.append(payload)
    return out


def to_ingest_item(payload: Mapping[str, Any]) -> IngestItem:
    """Convert a memory candidate payload into a ``memfw.ports.types.IngestItem``."""

    if payload.get("candidate_kind") != "memory" or payload.get("type") != "candidate":
        raise ValueError("payload must be a memory candidate")
    raw_meta = payload.get("metadata")
    metadata: dict[str, ExtraValue] = {}
    if isinstance(raw_meta, Mapping):
        for key, value in raw_meta.items():
            if value is None or isinstance(value, (str, int, float, bool)):
                metadata[str(key)] = value
    return IngestItem(
        title=str(payload["title"]),
        body=str(payload["body"]),
        external_ref=str(payload.get("external_ref") or ""),
        metadata=metadata,
    )


READER = TypelessReader()

__all__ = [
    "AGENT",
    "ALLOWED_CANDIDATE_KINDS",
    "CLOUD_ALLOWED",
    "DEFAULT_PRIVACY",
    "DEFAULT_ROOTS",
    "MAX_AUDIO_CONTEXT_INPUT_CHARS",
    "MAX_AUDIO_CONTEXT_SUMMARY_CHARS",
    "MAX_CANDIDATE_BODY_CHARS",
    "MAX_CANDIDATE_TITLE_CHARS",
    "MAX_FIELD_CHARS",
    "MAX_TEXT_CHARS",
    "PARSER_VERSION",
    "READER",
    "TABLE_NAME",
    "TypelessReader",
    "memory_candidate_payload",
    "memory_candidates_from_records",
    "to_ingest_item",
    "typeless_cloud_allowed",
]
