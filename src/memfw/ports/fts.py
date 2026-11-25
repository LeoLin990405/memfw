"""Stdlib-only FTS5 query token extraction, literal quoting, and validation helpers.

Keeps ``memfw.ports`` free of non-stdlib dependencies so standalone wheels
(``memfw-ports``, ``memfw-recall``) and internal modules share one identical
sanitization contract without double-escaping.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata

_MAX_EXPR_DEPTH = 32
_EXPR_WS = frozenset({" ", "\t", "\r", "\n"})
_POST_LEAF_BOUNDARY = _EXPR_WS | frozenset({")"})
_OP_BOUNDARY = _EXPR_WS | frozenset({"(", '"'})


def _is_searchable_char(ch: str) -> bool:
    return ch == "_" or unicodedata.category(ch)[0] in {"L", "M", "N"}


def fts_safe_tokens(query: str) -> list[str]:
    """Return indexable literal tokens from ``query``, stripping FTS5 syntax chars.

    Keeps letters (``L*``), combining marks (``M*``), digits/numbers (``N*``),
    and ``_``; every punctuation (``P*``), symbol (``S*``), separator (``Z*``),
    and control/format character (``C*``, including NUL) becomes whitespace so
    tokens stay separate rather than merging across punctuation boundaries.
    """

    if not isinstance(query, str) or not query:
        return []
    cleaned = "".join(ch if _is_searchable_char(ch) else " " for ch in query)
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
    """Scan ``"..."[*]`` rejecting empty/punct-only literals and control/surrogate chars."""

    n = len(expr)
    idx = start + 1
    has_searchable = False
    while idx < n:
        ch = expr[idx]
        if ch == '"':
            if idx + 1 < n and expr[idx + 1] == '"':
                idx += 2
                continue
            if not has_searchable:
                return None
            end = idx + 1
            if end < n and expr[end] == "*":
                end += 1
            return end
        if unicodedata.category(ch)[0] == "C":
            return None
        if _is_searchable_char(ch):
            has_searchable = True
        idx += 1
    return None


def _scan_pinyin_prefix_chain(expr: str, start: int) -> int | None:
    """Scan ``libsimple`` lowercase ASCII/pinyin ``+``-chain ending in ``*``."""

    n = len(expr)
    idx = start
    seg_len = 0
    while idx < n:
        ch = expr[idx]
        if "a" <= ch <= "z":
            seg_len += 1
            idx += 1
            continue
        if ch == "+":
            if seg_len == 0:
                return None
            seg_len = 0
            idx += 1
            continue
        if ch == "*":
            return idx + 1 if seg_len > 0 else None
        return None
    return None


def _match_binary_op(expr: str, start: int) -> int | None:
    n = len(expr)
    for op in ("AND", "OR"):
        end = start + len(op)
        if expr.startswith(op, start) and (end == n or expr[end] in _OP_BOUNDARY):
            return end
    return None


def is_valid_fts_boolean_expr(expr: str) -> bool:
    """Return True only for structured tokenizer output (quoted or pinyin-prefix, parens, AND/OR).

    Accepts quoted literals (``"算"``, ``"123"*``) and lowercase ``libsimple``
    ``+``-joined prefix chains (``t+i+d+u*``, ``a*``), balanced parentheses,
    and uppercase binary ``AND`` / ``OR``. Rejects bare unquoted words (``river``,
    ``NOT``, ``NEAR``), column filters (``col:`` / ``{col}:``), wildcards without
    a valid chain/literal, ``^``, ``+``, ``-``, empty groups ``()``, dangling
    operators, invalid paren juxtaposition (``("a")("b")``, ``("a") "b"``), and
    control/surrogate characters.
    """

    if not isinstance(expr, str) or not expr:
        return False
    n = len(expr)
    idx = 0
    depth = 0
    state = "START"  # START | OP | ATOM | GROUP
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
            if depth <= 0 or state not in {"ATOM", "GROUP"}:
                return False
            depth -= 1
            state = "GROUP"
            idx += 1
            continue
        if ch == '"' or ("a" <= ch <= "z"):
            if state not in {"START", "OP", "ATOM"}:
                return False
            next_idx = (
                _scan_quoted_literal(expr, idx)
                if ch == '"'
                else _scan_pinyin_prefix_chain(expr, idx)
            )
            if next_idx is None:
                return False
            if next_idx < n and expr[next_idx] not in _POST_LEAF_BOUNDARY:
                # Permit immediately adjacent binary operator such as "a"AND"b".
                if _match_binary_op(expr, next_idx) is None:
                    return False
            state = "ATOM"
            idx = next_idx
            continue
        op_end = _match_binary_op(expr, idx)
        if op_end is not None:
            if state not in {"ATOM", "GROUP"}:
                return False
            state = "OP"
            idx = op_end
            continue
        return False
    return depth == 0 and state in {"ATOM", "GROUP"}


_QUERY_REJECTED = (
    "syntax error",
    "unterminated string",
    "no such column",
    "unknown special query",
)


def is_fts_syntax_error(exc: BaseException) -> bool:
    """True when FTS5 rejected the query text.

    SQLite does not always say ``syntax error``. A missing column, an open
    quote, and an unknown special query are the same kind of rejection: the
    expression did not run. Disk and lock errors are not.
    """

    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return any(piece in text for piece in _QUERY_REJECTED)


_NEAR_WITHOUT_DISTANCE = re.compile(r"NEAR\s*\([^,)]*\)")
# ``^`` that opens a term: at the start, after whitespace, ``(`` or a column
# ``:``, and directly before a word character or a quote (``^north``,
# ``body:^north``, ``^"north star"``).
_INITIAL_TOKEN_CARET = re.compile(r'(?<![^\s(:])\^(?=[\w"])')


def _kept_sanitized(query: str) -> bool:
    """Forms the punctuation fix neutralizes even though SQLite would run them.

    ``NEAR(a b)`` without a distance, the ``+`` phrase operator, and a ``^``
    that does not open a term (``x^2``, ``alpha ^ beta``, ``^_^``) stay
    sanitized so existing injection checks keep their results and everyday
    text keeps matching its words. A quoted phrase, ``AND`` / ``OR`` /
    ``NOT``, a prefix, a column filter, ``NEAR(a b, n)``, and the
    initial-token operator ``^term`` do not match this and are tried as
    written.
    """

    if _NEAR_WITHOUT_DISTANCE.search(query):
        return True
    if "+" in query:
        return True
    carets = query.count("^")
    return carets > 0 and carets != len(_INITIAL_TOKEN_CARET.findall(query))


def run_fts_match(query: str, execute):
    """Run ``execute(query)`` once. Sanitize and run once more only on a syntax error.

    ``execute`` binds ``query`` into one FTS ``MATCH`` statement and returns the
    cursor. A query that SQLite accepts is not rewritten, except the legacy
    injection forms in ``_kept_sanitized``. When sanitizing yields nothing, or
    the same string, the syntax error is not tried again and the result is
    ``None``. Any other database error propagates.
    """

    if _kept_sanitized(query):
        safe = sanitize_fts_query(query)
        if safe is None:
            return None
        return execute(safe)
    try:
        return execute(query)
    except sqlite3.OperationalError as exc:
        if not is_fts_syntax_error(exc):
            raise
        safe = sanitize_fts_query(query)
        if safe is None or safe == query:
            return None
        return execute(safe)


def coerce_safe_fts_expr(expr: str, fallback_query: str) -> str | None:
    """Keep valid structured tokenizer expressions; otherwise sanitize ``fallback_query``."""

    if is_valid_fts_boolean_expr(expr):
        return expr
    return sanitize_fts_query(fallback_query)


__all__ = [
    "coerce_safe_fts_expr",
    "fts_safe_tokens",
    "is_fts_syntax_error",
    "is_valid_fts_boolean_expr",
    "run_fts_match",
    "sanitize_fts_query",
]
