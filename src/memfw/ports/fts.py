"""Stdlib-only FTS5 query token extraction, literal quoting, and validation helpers.

Keeps ``memfw.ports`` free of non-stdlib dependencies so standalone wheels
(``memfw-ports``, ``memfw-recall``) and internal modules share one identical
sanitization contract without double-escaping.
"""

from __future__ import annotations

import os
import sqlite3
import unicodedata
from collections.abc import Callable, Mapping
from typing import Any, Literal, TypeVar

FtsTermFallback = Literal["off", "or"]
FTS_TERM_FALLBACK_SETTING = "recall.fts.term_fallback"
FTS_TERM_FALLBACK_ENV = "MEMFW_RECALL_FTS_TERM_FALLBACK"
FTS_TERM_FALLBACK_VALUES: tuple[FtsTermFallback, FtsTermFallback] = ("off", "or")
DEFAULT_FTS_TERM_FALLBACK: FtsTermFallback = "off"
FTS_TERM_FALLBACK_ERROR = "recall.fts.term_fallback must be 'off' or 'or'"
FTS_TERM_FALLBACK_BOOL_ERROR = (
    "recall.fts.term_fallback must be 'off' or 'or' (value must be a quoted string)"
)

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
    # ``NEAR(a b, x)``: the distance is not an integer.
    "expected integer",
    # Nesting deeper than the FTS5 parser stack.
    "parser stack overflow",
    # ``detail=none`` / ``detail=column`` tables refuse phrase, column or NEAR forms.
    "queries are not supported",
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


_ResultT = TypeVar("_ResultT")


def run_fts_match(query: str, execute: Callable[[str], _ResultT]) -> _ResultT | None:
    """Run ``execute(query)`` once. Sanitize and run once more only on a syntax error.

    ``execute`` binds ``query`` into one FTS ``MATCH`` statement and returns the
    cursor. A query that SQLite accepts runs exactly as written, with SQLite's
    own meaning: ``^ term``, ``a + b``, ``NEAR(a b)``, ``x^2`` and every other
    valid FTS5 form keep the same match string, results and order. Only a
    query that SQLite rejects (see :func:`is_fts_syntax_error`) is sanitized
    and tried once more; so is a query Python cannot bind (a lone
    surrogate). When sanitizing yields nothing, or the same string,
    it is not tried again and the result is ``None``. Any other database error
    propagates.
    """

    try:
        return execute(query)
    except UnicodeEncodeError:
        # A lone surrogate cannot be bound at all, so SQLite never sees it.
        # Sanitizing drops it (category ``Cs``), as before the native-pass change.
        pass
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


def unique_fts_safe_tokens(query: str) -> list[str]:
    """Return casefold-deduplicated :func:`fts_safe_tokens` preserving first-seen order."""

    seen: set[str] = set()
    chosen: list[str] = []
    for token in fts_safe_tokens(query):
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        chosen.append(token)
    return chosen


def quoted_or_fts_query(query: str, *, min_terms: int = 1) -> str | None:
    """Build a quoted FTS5 ``OR`` expression when ``query`` has at least ``min_terms`` terms."""

    tokens = unique_fts_safe_tokens(query)
    if not tokens or len(tokens) < min_terms:
        return None
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def validate_fts_term_fallback(value: object) -> FtsTermFallback:
    """Validate ``recall.fts.term_fallback`` strictly as ``'off'`` or ``'or'``.

    Rejects booleans (such as PyYAML 1.1 unquoted ``off``/``on``) with a
    quoted-string hint, and rejects whitespace, empty strings, wrong casing,
    and other non-matching values without echoing the input value or paths.
    """

    if isinstance(value, bool):
        raise ValueError(FTS_TERM_FALLBACK_BOOL_ERROR)
    if isinstance(value, str):
        if value == "off":
            return "off"
        if value == "or":
            return "or"
    raise ValueError(FTS_TERM_FALLBACK_ERROR)


def resolve_fts_term_fallback(
    *,
    explicit: object = None,
    environ: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> FtsTermFallback:
    """Resolve ``recall.fts.term_fallback``: explicit > env > config > ``'off'``."""

    if explicit is not None:
        return validate_fts_term_fallback(explicit)
    env = os.environ if environ is None else environ
    env_val = env.get(FTS_TERM_FALLBACK_ENV)
    if env_val is not None and env_val != "":
        return validate_fts_term_fallback(env_val)
    if config is not None:
        if not isinstance(config, Mapping):
            raise ValueError(FTS_TERM_FALLBACK_ERROR)
        recall_section = config.get("recall")
        if recall_section is not None:
            if not isinstance(recall_section, Mapping):
                raise ValueError(FTS_TERM_FALLBACK_ERROR)
            fts_section = recall_section.get("fts")
            if fts_section is not None:
                if not isinstance(fts_section, Mapping):
                    raise ValueError(FTS_TERM_FALLBACK_ERROR)
                raw = fts_section.get("term_fallback")
                if raw is not None:
                    return validate_fts_term_fallback(raw)
    return DEFAULT_FTS_TERM_FALLBACK


__all__ = [
    "DEFAULT_FTS_TERM_FALLBACK",
    "FTS_TERM_FALLBACK_ENV",
    "FTS_TERM_FALLBACK_ERROR",
    "FTS_TERM_FALLBACK_BOOL_ERROR",
    "FTS_TERM_FALLBACK_SETTING",
    "FTS_TERM_FALLBACK_VALUES",
    "FtsTermFallback",
    "coerce_safe_fts_expr",
    "fts_safe_tokens",
    "is_fts_syntax_error",
    "is_valid_fts_boolean_expr",
    "quoted_or_fts_query",
    "resolve_fts_term_fallback",
    "run_fts_match",
    "sanitize_fts_query",
    "unique_fts_safe_tokens",
    "validate_fts_term_fallback",
]
