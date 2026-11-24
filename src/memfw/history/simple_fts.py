"""SQLite FTS5 ``simple`` (v0.7.1) and CJK query segmentation helpers.

When ``MEMFW_SIMPLE_PATH`` points to a loadable SQLite ``simple`` extension
(and ``MEMFW_USE_SIMPLE`` is not explicitly disabled), ``load_simple`` enables
``sqlite3`` extension loading transiently and delegates tokenization to
``simple_query(?)`` / FTS5 ``tokenize = 'simple'``.

When ``libsimple`` is unavailable (offline/CI fallback), CJK natural-language
queries are segmented with ``jieba`` while preserving non-CJK technical
identifiers intact, high-noise Chinese stopwords and single-character CJK
particles are filtered (with safe fallback if nothing remains), and queries run
with ``AND -> OR-ranked`` (all-terms-first, coverage-descending fallback).
Pure non-CJK queries keep strict whitespace-split ``AND`` matching.
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

from memfw.fallback import forced
from memfw.ports.fts import fts_safe_tokens, sanitize_fts_query

SIMPLE_VERSION: Final[str] = "0.7.1"
ENV_SIMPLE_PATH: Final[str] = "MEMFW_SIMPLE_PATH"
ENV_USE_SIMPLE: Final[str] = "MEMFW_USE_SIMPLE"
MAX_QUERY_TERMS: Final[int] = 8
CONVERSATION_FTS_SUFFIX: Final[str] = ".simple-fts"
SIMPLE_INMEM_LIMIT: Final[int] = 20_000
FTS5_TOKENIZER: str = "simple"

_DISABLE_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})
_CJK_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CHUNK_PART = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[^\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"
)
_FTS_OP_RE = re.compile(r"\b(?:AND|OR|NOT|NEAR)\b")
_FTS_SPLIT_AND_RE = re.compile(r"\s+\bAND\b\s+")
_FTS_SPLIT_OR_RE = re.compile(r"\s+\bOR\b\s+")
_EDGE_PUNCT = " \t\r\n，。！？、；：“”'\"（）【】《》「」『』·—….,!?;:()[]{}"

#: High-noise Chinese interrogatives, particles, pronouns, and conversational
#: framing words that do not carry topic identity in transcript queries.
CJK_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "上次",
        "那次",
        "这次",
        "之前",
        "以前",
        "刚才",
        "当时",
        "对话",
        "会话",
        "聊天",
        "讨论",
        "提到",
        "说过",
        "聊过",
        "问过",
        "请问",
        "帮我",
        "一下",
        "什么",
        "为什么",
        "为何",
        "怎么",
        "怎样",
        "怎么样",
        "如何",
        "时候",
        "什么时候",
        "哪",
        "哪个",
        "哪些",
        "哪里",
        "哪儿",
        "哪次",
        "多少",
        "几",
        "谁",
        "吗",
        "呢",
        "吧",
        "啊",
        "呀",
        "嘛",
        "么",
        "是否",
        "是不是",
        "能不能",
        "可不可以",
        "有没有",
        "到底",
        "我",
        "我们",
        "你",
        "你们",
        "他",
        "她",
        "它",
        "咱们",
        "自己",
        "这",
        "那",
        "这个",
        "那个",
        "这些",
        "那些",
        "这里",
        "那里",
        "的",
        "地",
        "得",
        "了",
        "着",
        "过",
        "是",
        "在",
        "有",
        "没有",
        "没",
        "不",
        "不是",
        "和",
        "与",
        "及",
        "以及",
        "跟",
        "或",
        "或者",
        "还是",
        "但是",
        "但",
        "而",
        "而且",
        "并且",
        "因为",
        "所以",
        "如果",
        "就",
        "也",
        "都",
        "还",
        "很",
        "太",
        "更",
        "最",
        "比较",
        "非常",
        "把",
        "被",
        "让",
        "给",
        "向",
        "往",
        "从",
        "到",
        "对",
        "对于",
        "关于",
        "按照",
        "根据",
        "通过",
        "使用",
        "进行",
        "可以",
        "能",
        "会",
        "要",
        "想",
        "需要",
        "应该",
        "已经",
        "正在",
        "将",
        "并",
        "只",
        "又",
        "再",
        "才",
    }
)


class SimpleUnavailable(Exception):
    """The SQLite ``simple`` extension did not load or returned no query string."""


@dataclass(frozen=True)
class ConversationQueryPlan:
    """Resolved query segmentation and matching strategy."""

    raw: str
    terms: tuple[str, ...]
    has_cjk: bool
    match_mode: str
    tokenizer: str
    tokenizer_reason: str
    simple_fts_query: str = ""


def simple_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``MEMFW_USE_SIMPLE`` permits attempting ``simple`` loading."""

    env = os.environ if environ is None else environ
    raw = str(env.get(ENV_USE_SIMPLE, "") or "").strip().lower()
    return raw not in _DISABLE_VALUES


def simple_library_path(
    path: str | None = None, environ: Mapping[str, str] | None = None
) -> str:
    """Resolve the configured ``libsimple`` shared library path, if enabled."""

    if path is not None:
        return str(path).strip()
    if not simple_enabled(environ):
        return ""
    env = os.environ if environ is None else environ
    return str(env.get(ENV_SIMPLE_PATH, "") or "").strip()


def load_simple(connection: sqlite3.Connection, path: str) -> None:
    """Load the ``simple`` SQLite extension at ``path`` into ``connection``."""

    if not path:
        raise SimpleUnavailable("MEMFW_SIMPLE_PATH is empty")
    try:
        connection.enable_load_extension(True)
        try:
            connection.load_extension(path)
        finally:
            with contextlib.suppress(sqlite3.Error, AttributeError):
                connection.enable_load_extension(False)
    except (sqlite3.Error, AttributeError, OSError) as exc:
        raise SimpleUnavailable("simple extension failed to load") from exc


def try_enable_simple(
    connection: sqlite3.Connection,
    *,
    path: str | None = None,
    loader: Callable[[sqlite3.Connection], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Attempt to load ``simple`` onto ``connection``. Return ``(loaded, reason)``."""

    if forced("simple"):
        return False, "fallback_forced"
    if loader is not None:
        if path is None and not simple_enabled(environ):
            return False, "simple_unavailable"
        try:
            loader(connection)
        except Exception:
            return False, "simple_unavailable"
        return True, ""
    library = simple_library_path(path, environ)
    if not library:
        return False, "simple_unavailable"
    try:
        load_simple(connection, library)
    except SimpleUnavailable:
        return False, "simple_unavailable"
    return True, ""


def simple_fts_supported(connection: sqlite3.Connection) -> bool:
    """Whether ``connection`` supports both FTS5 ``tokenize='simple'`` and ``simple_query``."""

    try:
        connection.execute(
            "CREATE VIRTUAL TABLE temp._memfw_simple_probe USING fts5"
            f"(body, tokenize = '{FTS5_TOKENIZER}')"
        )
        connection.execute("DROP TABLE temp._memfw_simple_probe")
        row = connection.execute("SELECT simple_query(?)", ("测试",)).fetchone()
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            connection.execute("DROP TABLE IF EXISTS temp._memfw_simple_probe")
        return False
    return row is not None and isinstance(row[0], str) and bool(row[0].strip())


def segment_with_library(
    query: str,
    path: str | None = None,
    *,
    loader: Callable[[sqlite3.Connection], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Tokenize ``query`` with ``simple_query(?)`` using the ``simple`` extension."""

    connection = sqlite3.connect(":memory:")
    try:
        loaded, _ = try_enable_simple(connection, path=path, loader=loader, environ=environ)
        if not loaded:
            raise SimpleUnavailable("simple extension is unavailable")
        try:
            row = connection.execute("SELECT simple_query(?)", (query,)).fetchone()
        except sqlite3.Error as exc:
            raise SimpleUnavailable("simple_query call failed") from exc
    finally:
        connection.close()
    if row is None or not isinstance(row[0], str) or not row[0].strip():
        raise SimpleUnavailable("simple_query returned empty output")
    return str(row[0])


def prepare_query(
    query: str, segment: Callable[[str], str] | None = None
) -> tuple[str, str]:
    """Return ``(query, reason)``; ``reason`` is ``''`` only when segmentation ran."""

    if forced("simple"):
        return query, "fallback_forced"
    fn = segment_with_library if segment is None else segment
    try:
        segmented = fn(query)
    except Exception:
        return query, "simple_unavailable"
    if not isinstance(segmented, str) or not segmented.strip():
        return query, "simple_unavailable"
    return segmented, ""


def has_cjk(text: str) -> bool:
    """Whether ``text`` contains any CJK Unified Ideograph character."""

    return bool(_CJK_CHAR.search(text))


def _is_punct_only(token: str) -> bool:
    return not token or all(unicodedata.category(ch)[0] in {"P", "S", "Z", "C"} for ch in token)


def _jieba_cut(text: str) -> list[str]:
    import jieba

    return [str(tok) for tok in jieba.lcut(text, cut_all=False) if str(tok).strip()]


def _looks_like_simple_fts_expr(query: str) -> bool:
    return has_cjk(query) and ("(" in query or '"' in query) and bool(_FTS_OP_RE.search(query))


def _tokens_from_simple_expr(query: str) -> list[str]:
    tokens: list[str] = []
    for and_group in _FTS_SPLIT_AND_RE.split(query):
        alternatives = [
            alt.strip(" ()\"'")
            for alt in _FTS_SPLIT_OR_RE.split(and_group)
            if alt.strip(" ()\"'")
        ]
        cjk_alts = [alt for alt in alternatives if has_cjk(alt)]
        chosen = cjk_alts if cjk_alts else alternatives
        for item in chosen:
            if item in {"AND", "OR", "NOT", "NEAR"}:
                continue
            tokens.extend(_raw_segment_text(item))
    return tokens


def _raw_segment_text(text: str) -> list[str]:
    raw_tokens: list[str] = []
    for chunk in text.split():
        if not has_cjk(chunk):
            cleaned = chunk.strip(_EDGE_PUNCT)
            if cleaned and not _is_punct_only(cleaned):
                raw_tokens.append(cleaned)
            continue
        for part in _CHUNK_PART.findall(chunk):
            if has_cjk(part):
                raw_tokens.extend(_jieba_cut(part))
            else:
                cleaned = part.strip(_EDGE_PUNCT)
                if cleaned and not _is_punct_only(cleaned):
                    raw_tokens.append(cleaned)
    return raw_tokens


def extract_cjk_terms(
    query: str,
    *,
    max_terms: int = MAX_QUERY_TERMS,
    presegmented: str | None = None,
) -> list[str]:
    """Segment a CJK-bearing query into deduplicated content terms without stopwords."""

    source = presegmented if presegmented is not None else query
    if _looks_like_simple_fts_expr(source):
        raw_tokens = _tokens_from_simple_expr(source)
    else:
        raw_tokens = _raw_segment_text(source)
    non_punct = [tok for tok in raw_tokens if not _is_punct_only(tok)]
    if not non_punct:
        return []
    filtered = [
        tok
        for tok in non_punct
        if tok not in CJK_STOPWORDS and not (len(tok) == 1 and has_cjk(tok))
    ]
    if not filtered:
        filtered = [tok for tok in non_punct if tok not in CJK_STOPWORDS]
    if not filtered:
        filtered = non_punct
    seen: set[str] = set()
    chosen: list[str] = []
    for token in filtered:
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        chosen.append(token)
        if len(chosen) >= max_terms:
            break
    return chosen


def plan_conversation_query(
    query: str,
    *,
    max_terms: int = MAX_QUERY_TERMS,
    path: str | None = None,
    loader: Callable[[sqlite3.Connection], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> ConversationQueryPlan:
    """Build the query plan used by conversation search and ``ConversationRecallProvider``."""

    cleaned = str(query or "").strip()[:500]
    if not cleaned:
        return ConversationQueryPlan(
            raw="",
            terms=(),
            has_cjk=False,
            match_mode="and",
            tokenizer="literal",
            tokenizer_reason="",
        )
    if not has_cjk(cleaned):
        literal_terms = tuple(term for term in cleaned.split() if term)[:max_terms]
        return ConversationQueryPlan(
            raw=cleaned,
            terms=literal_terms,
            has_cjk=False,
            match_mode="and",
            tokenizer="literal",
            tokenizer_reason="",
        )
    if forced("simple"):
        terms = tuple(extract_cjk_terms(cleaned, max_terms=max_terms))
        return ConversationQueryPlan(
            raw=cleaned,
            terms=terms,
            has_cjk=True,
            match_mode="and_or_ranked",
            tokenizer="jieba",
            tokenizer_reason="fallback_forced",
            simple_fts_query="",
        )
    reason = "simple_unavailable"
    tokenizer = "jieba"
    simple_expr = ""
    terms = tuple(extract_cjk_terms(cleaned, max_terms=max_terms))
    if _looks_like_simple_fts_expr(cleaned):
        if loader is not None or simple_library_path(path, environ):
            try:
                # Verify simple loads before marking simple as active.
                probe_text = " ".join(terms) or cleaned
                segment_with_library(probe_text, path, loader=loader, environ=environ)
                tokenizer = "simple"
                reason = ""
                simple_expr = cleaned
            except SimpleUnavailable:
                pass
    else:
        try:
            simple_expr = segment_with_library(cleaned, path, loader=loader, environ=environ)
            tokenizer = "simple"
            reason = ""
        except SimpleUnavailable:
            pass
    return ConversationQueryPlan(
        raw=cleaned,
        terms=terms,
        has_cjk=True,
        match_mode="and_or_ranked",
        tokenizer=tokenizer,
        tokenizer_reason=reason,
        simple_fts_query=simple_expr,
    )


def conversation_query_terms(
    query: str,
    *,
    max_terms: int = MAX_QUERY_TERMS,
    path: str | None = None,
    loader: Callable[[sqlite3.Connection], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Return the normalized search terms for ``query`` (CJK-aware with stopword filtering)."""

    return list(
        plan_conversation_query(
            query, max_terms=max_terms, path=path, loader=loader, environ=environ
        ).terms
    )


# -- optional simple FTS5 sidecar & search -------------------------------------


def simple_fts_path(store_db: Path) -> Path:
    """Path to the optional disposable ``simple`` FTS5 sidecar next to ``store_db``."""

    return Path(f"{store_db}{CONVERSATION_FTS_SUFFIX}")


def delete_simple_fts(store_db: Path) -> None:
    """Remove the disposable ``simple`` FTS5 sidecar (and any SQLite journal/WAL)."""

    base = simple_fts_path(store_db)
    for candidate in (base, Path(f"{base}-wal"), Path(f"{base}-shm"), Path(f"{base}-journal")):
        with contextlib.suppress(OSError):
            candidate.unlink(missing_ok=True)


def _store_fts_stamp(store_conn: sqlite3.Connection) -> tuple[int, int]:
    row = store_conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM conversation_turns"
        " WHERE withheld = 0 AND text != ''"
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row[0] or 0), int(row[1] or 0)


def sync_simple_fts(
    store_db: Path,
    store_conn: sqlite3.Connection,
    *,
    simple_path: str | None = None,
    simple_loader: Callable[[sqlite3.Connection], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Build or refresh ``<store>.simple-fts`` when SQLite ``simple`` FTS5 is active.

    Returns ``False`` without writing anything when ``libsimple`` is unavailable.
    """

    if forced("simple"):
        return False
    probe = sqlite3.connect(":memory:")
    try:
        loaded, _ = try_enable_simple(
            probe, path=simple_path, loader=simple_loader, environ=environ
        )
        if not loaded or not simple_fts_supported(probe):
            return False
    finally:
        probe.close()

    fts_db = simple_fts_path(store_db)
    if fts_db.is_symlink():
        return False
    turn_count, max_rowid = _store_fts_stamp(store_conn)
    if not fts_db.exists():
        os.close(os.open(fts_db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    os.chmod(fts_db, 0o600)
    with contextlib.closing(sqlite3.connect(fts_db, timeout=30)) as fts_conn, fts_conn:
        loaded, _ = try_enable_simple(
            fts_conn, path=simple_path, loader=simple_loader, environ=environ
        )
        if not loaded or not simple_fts_supported(fts_conn):
            return False
        fts_conn.execute(
            "CREATE TABLE IF NOT EXISTS fts_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        fts_conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS conversation_turns_fts"
            f" USING fts5(text, tokenize = '{FTS5_TOKENIZER}')"
        )
        fts_conn.execute("DELETE FROM conversation_turns_fts")
        rows = store_conn.execute(
            "SELECT rowid, text FROM conversation_turns WHERE withheld = 0 AND text != ''"
        )
        fts_conn.executemany(
            "INSERT INTO conversation_turns_fts(rowid, text) VALUES (?, ?)", rows
        )
        fts_conn.executemany(
            "INSERT OR REPLACE INTO fts_meta(key, value) VALUES (?, ?)",
            [("turn_count", str(turn_count)), ("max_rowid", str(max_rowid))],
        )
    return True


def _sidecar_in_sync(
    fts_conn: sqlite3.Connection, store_conn: sqlite3.Connection
) -> bool:
    rows = dict(
        fts_conn.execute(
            "SELECT key, value FROM fts_meta WHERE key IN ('turn_count', 'max_rowid')"
        ).fetchall()
    )
    if "turn_count" not in rows or "max_rowid" not in rows:
        return False
    expected_count, expected_max = _store_fts_stamp(store_conn)
    return (
        int(rows["turn_count"]) == expected_count
        and int(rows["max_rowid"]) == expected_max
    )


def _simple_term_exprs(
    fts_conn: sqlite3.Connection, terms: Sequence[str]
) -> list[str]:
    exprs: list[str] = []
    for term in terms:
        tokens = fts_safe_tokens(term)
        if not tokens:
            continue
        clean = " ".join(tokens)
        row = fts_conn.execute("SELECT simple_query(?)", (clean,)).fetchone()
        if row is not None and isinstance(row[0], str) and row[0].strip():
            expr = str(row[0]).strip()
            if (
                len(clean) >= 2
                and all(_CJK_CHAR.fullmatch(ch) is not None for ch in clean)
                and expr == " AND ".join(f'"{ch}"' for ch in clean)
            ):
                expr = f'"{clean}"'
            elif (
                '"' not in expr
                and "(" not in expr
                and ")" not in expr
                and " AND " not in expr
                and " OR " not in expr
            ):
                safe = sanitize_fts_query(expr)
                if safe is None:
                    continue
                expr = safe
            exprs.append(expr)
    return exprs


def _fts_match_scores(
    fts_conn: sqlite3.Connection, expr: str, *, prebuilt: bool = False
) -> dict[int, float]:
    match_expr: str | None = expr if prebuilt else sanitize_fts_query(expr)
    if match_expr is None:
        return {}
    rows = fts_conn.execute(
        "SELECT rowid, bm25(conversation_turns_fts) FROM conversation_turns_fts"
        " WHERE conversation_turns_fts MATCH ?",
        (match_expr,),
    ).fetchall()
    return {int(row[0]): float(row[1]) for row in rows}


def _fetch_scoped_rows(
    store_conn: sqlite3.Connection,
    rowids: Sequence[int],
    where_scope: str,
    scope_params: Sequence[Any],
    since_clause: str | None,
    since_value: str | None,
) -> dict[int, sqlite3.Row]:
    if not rowids:
        return {}
    clauses = [where_scope, "withheld = 0", "text != ''"]
    params: list[Any] = [*scope_params]
    if since_clause and since_value is not None:
        clauses.append(since_clause)
        params.append(since_value)
    found: dict[int, sqlite3.Row] = {}
    batch_size = 500
    for start in range(0, len(rowids), batch_size):
        chunk = list(rowids[start : start + batch_size])
        marks = ",".join("?" * len(chunk))
        rows = store_conn.execute(
            "SELECT rowid AS _rowid, agent, session_id, offset, turn, role, ts,"
            " text, tool_calls, withheld"
            f" FROM conversation_turns WHERE rowid IN ({marks}) AND {' AND '.join(clauses)}",
            [*chunk, *params],
        ).fetchall()
        for row in rows:
            found[int(row["_rowid"])] = row
    return found


def search_with_simple_fts(
    store_db: Path,
    store_conn: sqlite3.Connection,
    plan: ConversationQueryPlan,
    *,
    where_scope: str,
    scope_params: Sequence[Any],
    since_clause: str | None,
    since_value: str | None,
    ts_key_fn: Callable[[str | None], str | None],
    limit: int,
    offset: int,
    simple_path: str | None = None,
    simple_loader: Callable[[sqlite3.Connection], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[sqlite3.Row] | None:
    """Run ``AND -> OR-ranked`` search using SQLite ``simple`` FTS5 when loadable.

    Returns ``None`` if ``libsimple`` (or FTS5 ``tokenize='simple'``) cannot be
    loaded so callers fall back transparently to ``jieba`` + ``LIKE``.
    """

    if forced("simple"):
        return None
    if not plan.terms:
        return []
    fts_conn: sqlite3.Connection | None = None
    try:
        sidecar = simple_fts_path(store_db)
        if sidecar.is_file() and not sidecar.is_symlink():
            uri = f"file:{quote(str(sidecar))}?mode=ro"
            candidate = sqlite3.connect(uri, uri=True, timeout=1)
            loaded, _ = try_enable_simple(
                candidate, path=simple_path, loader=simple_loader, environ=environ
            )
            if loaded and simple_fts_supported(candidate) and _sidecar_in_sync(
                candidate, store_conn
            ):
                fts_conn = candidate
            else:
                candidate.close()

        if fts_conn is None:
            candidate = sqlite3.connect(":memory:")
            loaded, _ = try_enable_simple(
                candidate, path=simple_path, loader=simple_loader, environ=environ
            )
            if not loaded or not simple_fts_supported(candidate):
                candidate.close()
                return None
            clauses = [where_scope, "withheld = 0", "text != ''"]
            params: list[Any] = [*scope_params]
            if since_clause and since_value is not None:
                clauses.append(since_clause)
                params.append(since_value)
            total_row = store_conn.execute(
                f"SELECT COUNT(*) FROM conversation_turns WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
            if total_row is None or int(total_row[0]) > SIMPLE_INMEM_LIMIT:
                candidate.close()
                return None
            candidate.execute(
                "CREATE VIRTUAL TABLE conversation_turns_fts"
                f" USING fts5(text, tokenize = '{FTS5_TOKENIZER}')"
            )
            rows = store_conn.execute(
                f"SELECT rowid, text FROM conversation_turns WHERE {' AND '.join(clauses)}",
                params,
            )
            candidate.executemany(
                "INSERT INTO conversation_turns_fts(rowid, text) VALUES (?, ?)", rows
            )
            fts_conn = candidate

        exprs = _simple_term_exprs(fts_conn, plan.terms)
        if not exprs:
            return []
        and_expr = " AND ".join(f"({expr})" for expr in exprs)
        try:
            and_scores = _fts_match_scores(fts_conn, and_expr, prebuilt=True)
        except sqlite3.Error:
            and_scores = {}

        scoped_and = _fetch_scoped_rows(
            store_conn,
            list(and_scores),
            where_scope,
            scope_params,
            since_clause,
            since_value,
        )
        if scoped_and:
            ordered = _order_scored_rows(
                scoped_and,
                {rid: (1, and_scores[rid]) for rid in scoped_and},
                ts_key_fn,
            )
            return ordered[offset : offset + limit]

        if len(exprs) <= 1:
            return []

        coverage: dict[int, int] = {}
        for expr in exprs:
            try:
                hits = _fts_match_scores(fts_conn, expr, prebuilt=True)
            except sqlite3.Error:
                continue
            for rid in hits:
                coverage[rid] = coverage.get(rid, 0) + 1
        if not coverage:
            return []
        or_expr = " OR ".join(f"({expr})" for expr in exprs)
        try:
            or_scores = _fts_match_scores(fts_conn, or_expr, prebuilt=True)
        except sqlite3.Error:
            or_scores = {rid: 0.0 for rid in coverage}
        scoped_or = _fetch_scoped_rows(
            store_conn,
            list(coverage),
            where_scope,
            scope_params,
            since_clause,
            since_value,
        )
        if not scoped_or:
            return []
        ordered = _order_scored_rows(
            scoped_or,
            {rid: (coverage[rid], or_scores.get(rid, 0.0)) for rid in scoped_or},
            ts_key_fn,
        )
        return ordered[offset : offset + limit]
    finally:
        if fts_conn is not None:
            fts_conn.close()


def _order_scored_rows(
    rows: Mapping[int, sqlite3.Row],
    scores: Mapping[int, tuple[int, float]],
    ts_key_fn: Callable[[str | None], str | None],
) -> list[sqlite3.Row]:
    # Sort descending by coverage and timestamp (negating code points isn't needed
    # with two stable sorts: tie-breakers first, then primary keys).
    items = list(rows.items())
    items.sort(
        key=lambda pair: (
            str(pair[1]["agent"]),
            str(pair[1]["session_id"]),
            int(pair[1]["offset"]),
        )
    )
    items.sort(key=lambda pair: ts_key_fn(str(pair[1]["ts"] or "")) or "", reverse=True)
    items.sort(key=lambda pair: scores[pair[0]][1])
    items.sort(key=lambda pair: scores[pair[0]][0], reverse=True)
    return [row for _rid, row in items]


__all__ = [
    "CJK_STOPWORDS",
    "CONVERSATION_FTS_SUFFIX",
    "ENV_SIMPLE_PATH",
    "ENV_USE_SIMPLE",
    "MAX_QUERY_TERMS",
    "SIMPLE_VERSION",
    "ConversationQueryPlan",
    "SimpleUnavailable",
    "conversation_query_terms",
    "delete_simple_fts",
    "extract_cjk_terms",
    "has_cjk",
    "load_simple",
    "plan_conversation_query",
    "prepare_query",
    "search_with_simple_fts",
    "segment_with_library",
    "simple_enabled",
    "simple_fts_path",
    "simple_fts_supported",
    "simple_library_path",
    "sync_simple_fts",
    "try_enable_simple",
]
