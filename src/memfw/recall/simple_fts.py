"""FTS5 Chinese segmentation through the ``simple`` extension, version 0.7.1.

Loading is injected in tests. When the extension is missing, the reason is
``simple_unavailable`` and the unicode61 table stores jieba tokens. A Chinese
query then tries a quoted AND and, if that is empty, a quoted OR. An empty
segmentation is not sent as the match string. An ASCII query still uses the
original text, so a missing extension does not drop those rows.
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any

from ._ports import (
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
    coerce_safe_fts_expr,
    forced,
    fts_safe_tokens,
    quoted_or_fts_query,
    resolve_fts_term_fallback,
    run_fts_match,
    validate_fts_term_fallback,
)

SIMPLE_VERSION = "0.7.1"
_TOKENIZE = ("unicode61", "simple")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


class SimpleUnavailable(Exception):
    """The extension did not load or did not return a query string."""


def prepare_query(query: str, segment: Callable[[str], str]) -> tuple[str, str]:
    """Return ``(query, reason)``. ``reason`` is empty only when segmentation ran."""

    try:
        segmented = segment(query)
    except Exception:
        return query, "simple_unavailable"
    if not isinstance(segmented, str) or not segmented.strip():
        return query, "simple_unavailable"
    return segmented, ""


def load_simple(connection: sqlite3.Connection, path: str) -> None:
    """Load ``path`` into ``connection``. Raises ``SimpleUnavailable`` on failure.

    ``path`` may be the library file (``libsimple.dylib``) or the same path
    without the suffix. SQLite appends ``.dylib`` itself. This does not call
    ``jieba_dict``; ``prepare_extension`` does that before any simple table.
    """

    if not path:
        raise SimpleUnavailable()
    try:
        connection.enable_load_extension(True)
        try:
            connection.load_extension(path)
        finally:
            connection.enable_load_extension(False)
    except (sqlite3.Error, AttributeError, OSError) as exc:
        raise SimpleUnavailable() from exc


def library_from_env(explicit: str = "") -> str:
    """``explicit`` or ``MEMFW_SIMPLE_PATH``. Never a path written into the source."""

    if explicit:
        return explicit
    return os.environ.get("MEMFW_SIMPLE_PATH", "")


def dict_beside(library: str) -> str:
    """The ``dict`` directory next to the library, or ``""`` when it is absent."""

    if not library:
        return ""
    candidate = os.path.join(os.path.dirname(os.path.abspath(library)), "dict")
    return candidate if os.path.isdir(candidate) else ""


def prepare_extension(connection: sqlite3.Connection, library: str) -> None:
    """Load ``library``. Does not call ``jieba_dict``; the default query stays ``simple_query``."""

    if not library:
        raise SimpleUnavailable()
    load_simple(connection, library)


def segment_with_library(query: str, path: str | None = None) -> str:
    """Tokenize ``query`` with ``simple_query``.

    Only ``path is None`` reads ``MEMFW_SIMPLE_PATH``. An empty string does not.
    ``jieba_query`` is not the default; a comparison test calls it itself.
    """

    library = library_from_env() if path is None else path
    if not library:
        raise SimpleUnavailable()
    connection = sqlite3.connect(":memory:")
    try:
        prepare_extension(connection, library)
        try:
            row = connection.execute("SELECT simple_query(?)", (query,)).fetchone()
        except sqlite3.Error as exc:
            raise SimpleUnavailable() from exc
    finally:
        connection.close()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        raise SimpleUnavailable()
    return row[0]


def create_memory_fts(
    connection: sqlite3.Connection,
    *,
    library_path: str = "",
    loader: Callable[[sqlite3.Connection], None] | None = None,
) -> str:
    """Create ``memfw_boundary_fts``.

    Return ``fallback_forced`` when the switch is on (the loader is not called),
    ``simple_unavailable`` when simple was not loaded, or ``""`` when it loaded.
    """

    tokenize = "unicode61"
    if forced("simple"):
        # The loader is not called. A later segment failure must not replace this.
        reason = "fallback_forced"
    else:
        reason = "simple_unavailable"
        try:
            if loader is not None:
                loader(connection)
                tokenize = "simple"
                reason = ""
            else:
                resolved = library_from_env(library_path)
                if resolved:
                    prepare_extension(connection, resolved)
                    tokenize = "simple"
                    reason = ""
        except Exception:
            tokenize = "unicode61"
            reason = "simple_unavailable"
    if tokenize not in _TOKENIZE:
        tokenize = "unicode61"
        if reason != "fallback_forced":
            reason = "simple_unavailable"
    connection.execute(
        "CREATE VIRTUAL TABLE memfw_boundary_fts USING fts5("
        f"memory_id UNINDEXED, body, tokenize = '{tokenize}')"
    )
    return reason


def extension_load_reason() -> str:
    """``enabled`` when this interpreter can toggle extension loading, else a reason.

    The string is never empty. A missing method and a SQLite error are both
    reasons, so a later load failure is not reported as a silent success.
    """

    connection = sqlite3.connect(":memory:")
    try:
        enable = getattr(connection, "enable_load_extension", None)
        if enable is None:
            return "attribute_missing"
        enable(True)
        enable(False)
    except (sqlite3.Error, AttributeError, OSError):
        return "sqlite_error"
    else:
        return "enabled"
    finally:
        connection.close()


def _has_cjk(text: str) -> bool:
    return _CJK.search(text) is not None


def _jieba_tokens(text: str) -> list[str]:
    """Precise-mode jieba tokens. Imported here so the recall wheel stays free of memfw."""

    import jieba

    jieba.setLogLevel(20)
    return [token.strip() for token in jieba.lcut(text, cut_all=False) if token.strip()]


def _fallback_terms(text: str) -> list[str]:
    """Quoted-term rules of a unicode61 index: length, casefold, at most 16."""

    seen: set[str] = set()
    chosen: list[str] = []
    for token in _jieba_tokens(text):
        key = token.casefold()
        if len(token) < 2 or key in seen:
            continue
        seen.add(key)
        chosen.append(token)
        if len(chosen) == 16:
            break
    return chosen


def _query_terms(query: str) -> list[str]:
    """Query-side ``_fallback_terms`` with the symbol-only cap exception.

    Spec fix-fts-phrase-060, Exception (read narrowly): only when more than 16
    candidate tokens (length >= 2, casefold dedup) exist are tokens without any
    letter, mark, number or ``_`` dropped before the cap. Otherwise the list is
    exactly the baseline ``_fallback_terms``. The index side is not changed.
    """

    seen: set[str] = set()
    candidates: list[str] = []
    for token in _jieba_tokens(query):
        key = token.casefold()
        if len(token) < 2 or key in seen:
            continue
        seen.add(key)
        candidates.append(token)
    if len(candidates) > 16:
        candidates = [token for token in candidates if fts_safe_tokens(token)]
    return candidates[:16]


def _stored_fallback_body(body: str) -> str:
    return " ".join(_fallback_terms(body))


def _exec_memory_fts(connection: sqlite3.Connection, match_expr: str, limit: int) -> list[str]:
    sql = (
        "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
        "ORDER BY rank LIMIT ?"
    )
    try:
        cursor = run_fts_match(match_expr, lambda expr: connection.execute(sql, (expr, limit)))
    except sqlite3.Error as exc:
        raise ProviderUnavailable("fts_query") from exc
    if cursor is None:
        return []
    return [str(row[0]) for row in cursor.fetchall() if row[0]]


def _quoted(terms: Sequence[str]) -> list[str]:
    return ['"' + term.replace('"', '""') + '"' for term in terms]


def _guarded_terms(query: str) -> list[str]:
    """Fallback terms without punctuation-only or control-character tokens."""

    seen: set[str] = set()
    chosen: list[str] = []
    for token in _jieba_tokens(query):
        key = token.casefold()
        if (
            len(token) < 2
            or key in seen
            or any(unicodedata.category(ch)[0] == "C" for ch in token)
            or not fts_safe_tokens(token)
        ):
            continue
        seen.add(key)
        chosen.append(token)
        if len(chosen) == 16:
            break
    return chosen


def _exec_terms(
    connection: sqlite3.Connection,
    primary: Sequence[str],
    guarded: Sequence[str],
    joiner: str,
    limit: int,
) -> list[str]:
    """Run ``joiner.join(primary)``; only if SQLite rejects it, run the guarded terms.

    ``run_fts_match`` decides what counts as a rejection and asks for one
    retry; the retry runs the guarded term list instead of the generic
    sanitized string, so the AND / OR shape is kept.
    """

    sql = (
        "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
        "ORDER BY rank LIMIT ?"
    )
    first = joiner.join(primary)
    retry = joiner.join(guarded)

    def execute(expr: str):
        if expr == first:
            return connection.execute(sql, (first, limit))
        if not retry:
            return connection.execute("SELECT NULL LIMIT 0")
        return connection.execute(sql, (retry, limit))

    try:
        cursor = run_fts_match(first, execute)
    except sqlite3.Error as exc:
        raise ProviderUnavailable("fts_query") from exc
    if cursor is None:
        return []
    return [str(row[0]) for row in cursor.fetchall() if row[0]]


def _and_then_or(connection: sqlite3.Connection, query: str, limit: int) -> list[str]:
    """Quoted AND first. An empty AND with more than one term falls through to OR.

    The term list is the baseline ``_fallback_terms`` (spec fix-fts-phrase-060:
    a query that ran before the punctuation fix runs exactly as before), apart
    from the symbol-only cap exception in ``_query_terms``. Only
    when SQLite rejects that expression is the guarded list used instead.
    """

    primary = _quoted(_query_terms(query))
    if not primary:
        return []
    guarded = _quoted(_guarded_terms(query))
    found = _exec_terms(connection, primary, guarded, " AND ", limit)
    if found or len(primary) == 1:
        return found
    return _exec_terms(connection, primary, guarded, " OR ", limit)


def search_memory_fts(connection: sqlite3.Connection, query: str, limit: int) -> list[str]:
    """Match ``query`` as written. A syntax error is sanitized once inside ``_exec``."""

    if not isinstance(query, str) or not query:
        return []
    return _exec_memory_fts(connection, query, limit)


class SimpleFtsProvider:
    """Vault-shaped FTS over a caller-owned connection. Name ``fts``."""

    name = "fts"
    lexical = True

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        library_path: str = "",
        loader: Callable[[sqlite3.Connection], None] | None = None,
        segment: Callable[[str], str] | None = None,
        term_fallback: str | None = None,
    ) -> None:
        self.term_fallback = resolve_fts_term_fallback(explicit=term_fallback)
        self._explicit_term_fallback = term_fallback is not None
        self.connection = connection
        # A test loader stands in for the extension and must not also read the env.
        resolved = "" if loader is not None else library_from_env(library_path)
        chosen: Callable[[str], str]
        if segment is None:

            def _segment(text: str) -> str:
                return segment_with_library(text, resolved)

            chosen = _segment
        else:
            chosen = segment
        self.segment = chosen
        self.tokenizer_reason = create_memory_fts(connection, library_path=resolved, loader=loader)
        self.tokenizer = "simple" if self.tokenizer_reason == "" else "unicode61"

    def with_term_fallback(self, mode: str) -> SimpleFtsProvider:
        """Return a clone with validated ``term_fallback`` without re-creating the table."""

        validated = validate_fts_term_fallback(mode)
        if validated == self.term_fallback and self._explicit_term_fallback:
            return self
        updated = SimpleFtsProvider.__new__(SimpleFtsProvider)
        updated.connection = self.connection
        updated.segment = self.segment
        updated.tokenizer_reason = self.tokenizer_reason
        updated.tokenizer = self.tokenizer
        updated.name = self.name
        updated.lexical = self.lexical
        updated.term_fallback = validated
        updated._explicit_term_fallback = True
        return updated

    def available(self) -> Availability:
        return Availability.ok()

    def index(self, memory_id: str, body: str) -> None:
        """Store one row. A unicode61 fallback stores space-joined ``_fallback_terms``."""

        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("memory_id")
        if not isinstance(body, str):
            raise ValueError("body")
        stored = _stored_fallback_body(body) if self.tokenizer == "unicode61" else body
        self.connection.execute(
            "INSERT INTO memfw_boundary_fts(memory_id, body) VALUES (?, ?)",
            (memory_id, stored),
        )

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: Any,
    ) -> Sequence[Candidate]:
        del budget, tenant, as_of
        if not isinstance(query, str) or not query.strip():
            return []
        if self.tokenizer_reason == "fallback_forced":
            prepared, reason = query, "fallback_forced"
        else:
            prepared, reason = prepare_query(query, self.segment)
            if reason:
                self.tokenizer_reason = reason
        cjk_fallback = (
            self.tokenizer == "unicode61"
            and reason in {"simple_unavailable", "fallback_forced"}
            and _has_cjk(query)
        )
        if cjk_fallback:
            ids = _and_then_or(self.connection, query, limit)
        elif self.tokenizer == "simple" and reason == "":
            # libsimple output that is already a structured expression is kept.
            # An echoing segmenter returns the user text, which then runs
            # exactly as written; ``run_fts_match`` sanitizes it only when
            # SQLite rejects it (spec fix-fts-phrase-060).
            if prepared != query:
                match_expr = coerce_safe_fts_expr(prepared, query)
            else:
                match_expr = query
            ids = (
                _exec_memory_fts(self.connection, match_expr, limit)
                if match_expr is not None
                else []
            )
        else:
            try:
                ids = search_memory_fts(self.connection, prepared, limit)
            except ProviderUnavailable:
                if reason and not _has_cjk(query):
                    ids = search_memory_fts(self.connection, query, limit)
                else:
                    raise
        if (
            not cjk_fallback
            and self.term_fallback == "or"
            and not ids
            and limit > 0
            and not _has_cjk(query)
        ):
            or_expr = quoted_or_fts_query(query, min_terms=2)
            if or_expr is not None:
                ids = _exec_memory_fts(self.connection, or_expr, limit)
        return [
            Candidate(
                ref=memory_id,
                ref_kind="memory_id",
                score=1.0 / (index + 1),
                provider=self.name,
                rank=index + 1,
            )
            for index, memory_id in enumerate(ids)
        ]
