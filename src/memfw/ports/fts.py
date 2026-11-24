"""Stdlib-only FTS5 query token extraction and literal quoting helpers.

Keeps ``memfw.ports`` free of non-stdlib dependencies so standalone wheels
(``memfw-ports``, ``memfw-recall``) and internal modules share one identical
sanitization contract without double-escaping.
"""

from __future__ import annotations

import unicodedata


def fts_safe_tokens(query: str) -> list[str]:
    """Return indexable literal tokens from ``query``, stripping FTS5 syntax chars.

    Keeps letters (``L*``), combining marks (``M*``), digits/numbers (``N*``),
    and ``_``; every punctuation (``P*``), symbol (``S*``), separator (``Z*``),
    and control/format character (``C*``, including NUL) becomes whitespace so
    tokens stay separate rather than merging across punctuation boundaries.
    """

    if not isinstance(query, str) or not query:
        return []
    cleaned = "".join(
        ch if (ch == "_" or unicodedata.category(ch)[0] in {"L", "M", "N"}) else " "
        for ch in query
    )
    return cleaned.split()


def sanitize_fts_query(query: str) -> str | None:
    """Convert raw user text into a safe SQLite FTS5 implicit-AND expression.

    Each token from :func:`fts_safe_tokens` is wrapped in double quotes with
    internal quotes doubled (``""``), neutralizing all FTS5 operators and syntax
    (``?``, ``*``, ``:``, ``col:``, ``{col}:``, ``()``, ``^``, ``-``, ``+``,
    ``AND``, ``OR``, ``NOT``, ``NEAR(...)``) without altering implicit-AND token
    combination. Returns ``None`` when ``query`` yields no searchable tokens.
    """

    tokens = fts_safe_tokens(query)
    if not tokens:
        return None
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)


__all__ = ["fts_safe_tokens", "sanitize_fts_query"]
