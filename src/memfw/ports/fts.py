"""Stdlib-only FTS5 query token extraction, literal quoting, and validation helpers.

Keeps ``memfw.ports`` free of non-stdlib dependencies so standalone wheels
(``memfw-ports``, ``memfw-recall``) and internal modules share one identical
sanitization contract without double-escaping.
"""

from __future__ import annotations

import unicodedata

_MAX_EXPR_DEPTH = 32
_EXPR_WS = frozenset({" ", "\t", "\r", "\n"})
_POST_QUOTE_BOUNDARY = _EXPR_WS | frozenset({")", '"'})
_OP_BOUNDARY = _EXPR_WS | frozenset({"(", '"'})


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


def _scan_quoted_literal(expr: str, start: int) -> int | None:
    n = len(expr)
    idx = start + 1
    inner_nonempty = False
    while idx < n:
        ch = expr[idx]
        if ch == '"':
            if idx + 1 < n and expr[idx + 1] == '"':
                inner_nonempty = True
                idx += 2
                continue
            return idx + 1 if inner_nonempty else None
        if unicodedata.category(ch)[0] == "C":
            return None
        inner_nonempty = True
        idx += 1
    return None


def _match_binary_op(expr: str, start: int) -> int | None:
    n = len(expr)
    for op in ("AND", "OR"):
        end = start + len(op)
        if expr.startswith(op, start) and (end == n or expr[end] in _OP_BOUNDARY):
            return end
    return None


def is_valid_fts_boolean_expr(expr: str) -> bool:
    """Return True only for structured tokenizer output using quoted literals, parens, AND/OR.

    Enforces SQLite FTS5 juxtaposition rules: adjacent double-quoted string
    literals are valid implicit AND, while parenthesized groups require ``AND`` or
    ``OR`` between adjacent operands. Rejects bare words, ``NOT``, ``NEAR``,
    column filters (``col:`` / ``{col}:``), ``*``, ``^``, ``+``, ``-``, empty
    groups ``()``, dangling operators, and control characters.
    """

    if not isinstance(expr, str) or not expr:
        return False
    n = len(expr)
    idx = 0
    depth = 0
    state = "START"  # START | OP | QUOTED | GROUP
    while idx < n:
        ch = expr[idx]
        if ch in _EXPR_WS:
            idx += 1
            continue
        if ch == "(":
            if state not in {"START", "OP"} or depth >= _MAX_EXPR_DEPTH:
                return False
            depth += 1
            state = "START"
            idx += 1
            continue
        if ch == ")":
            if depth <= 0 or state not in {"QUOTED", "GROUP"}:
                return False
            depth -= 1
            state = "GROUP"
            idx += 1
            continue
        if ch == '"':
            if state not in {"START", "OP", "QUOTED"}:
                return False
            next_idx = _scan_quoted_literal(expr, idx)
            if next_idx is None:
                return False
            if next_idx < n and expr[next_idx] not in _POST_QUOTE_BOUNDARY:
                # Permit immediately adjacent binary operator such as "a"AND"b".
                if _match_binary_op(expr, next_idx) is None:
                    return False
            state = "QUOTED"
            idx = next_idx
            continue
        op_end = _match_binary_op(expr, idx)
        if op_end is not None:
            if state not in {"QUOTED", "GROUP"}:
                return False
            state = "OP"
            idx = op_end
            continue
        return False
    return depth == 0 and state in {"QUOTED", "GROUP"}


def coerce_safe_fts_expr(expr: str, fallback_query: str) -> str | None:
    """Keep valid structured tokenizer expressions; otherwise sanitize ``fallback_query``."""

    if is_valid_fts_boolean_expr(expr):
        return expr
    return sanitize_fts_query(fallback_query)


__all__ = [
    "coerce_safe_fts_expr",
    "fts_safe_tokens",
    "is_valid_fts_boolean_expr",
    "sanitize_fts_query",
]
