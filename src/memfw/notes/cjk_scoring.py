"""CJK short-term joint scoring for a trigram notes index (``fix-cjk-short-term-scoring``).

A trigram FTS5 index cannot ``MATCH`` a term shorter than three characters,
so ``NotesIndex._fts_search`` matches those terms (most often two-character
Chinese words from jieba: ``备份``, ``迁移``) by substring and appends them
after the BM25 hits, unscored, in ``s.id`` order. With the setting
``search.fts.cjk_short_scoring: "bm25"`` and a query whose short terms
include a CJK one, every query term instead enters one BM25 score.

The setting:

* ``vault.yaml`` ``search.fts.cjk_short_scoring``: the quoted string
  ``"off"`` (the default) or ``"bm25"``; anything else is a configuration
  error, never read as either value.
* ``MEMFW_SEARCH_CJK_SHORT_SCORING`` overrides ``vault.yaml`` (same values;
  an invalid value fails at startup).
* ``search.fts.cjk_short_scoring_max_sections`` (environment
  ``MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS``): an integer from 1 to
  50,000, default 10,000. A search whose filtered scope holds more sections
  than this keeps the original order and reports
  ``cjk_short_scoring_skipped:size``.

The score (k1=1.2, b=0.75, the constants of ``BM25Scorer`` and
``readonly._rank_short_rows``), over the sections the current filters admit
and, for ``MemoryHybridRetriever``, only those of memories the call can
return (``NotesIndex.cjk_joint_admit`` or the caller's ``path_admit``):

* ``N``: admitted sections; ``avgdl``: their mean ``length(T)`` where
  ``T = heading || ' ' || content || ' ' || title``;
* ``df(t)``: candidate sections containing ``t``; ``tf(t)``: non-overlapping
  occurrences of ``t`` (ASCII-case-insensitive, like ``short_terms_clause``)
  in the fields joined by a newline, which no query term contains, so a
  term never matches across two fields;
* ``idf(t) = ln(1 + (N - df + 0.5) / (df + 0.5))``;
  ``score = sum idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))``.
"""

from __future__ import annotations

import math
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

CjkShortScoring = Literal["off", "bm25"]
CJK_SHORT_SCORING_SETTING = "search.fts.cjk_short_scoring"
CJK_SHORT_SCORING_ENV = "MEMFW_SEARCH_CJK_SHORT_SCORING"
CJK_SHORT_SCORING_VALUES: tuple[CjkShortScoring, CjkShortScoring] = ("off", "bm25")
DEFAULT_CJK_SHORT_SCORING: CjkShortScoring = "off"
CJK_SHORT_SCORING_ERROR = "search.fts.cjk_short_scoring must be 'off' or 'bm25'"
CJK_SHORT_SCORING_BOOL_ERROR = (
    "search.fts.cjk_short_scoring must be 'off' or 'bm25' (value must be a quoted string)"
)
#: A ``search`` or ``search.fts`` (or the whole ``vault.yaml``) that is not a
#: mapping, where the setting applies: the shape is wrong, not the value.
CJK_SHORT_SCORING_SECTION_ERROR = (
    "vault.yaml search and search.fts must be mappings "
    "(search.fts.cjk_short_scoring, search.fts.cjk_short_scoring_max_sections)"
)
#: ``errors`` code when the joint scoring failed and the unscored order was returned.
CJK_SHORT_SCORING_FAILED = "cjk_short_scoring_failed"
#: ``errors`` code prefix when the joint scoring was not attempted and the
#: original order was returned: ``:size`` (more sections than the cap) or
#: ``:admission`` (the caller's admission could not be evaluated).
CJK_SHORT_SCORING_SKIPPED = "cjk_short_scoring_skipped"
SKIPPED_SIZE = "size"
SKIPPED_ADMISSION = "admission"

MAX_SECTIONS_SETTING = "search.fts.cjk_short_scoring_max_sections"
MAX_SECTIONS_ENV = "MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS"
DEFAULT_MAX_SECTIONS = 10_000
MAX_SECTIONS_CEILING = 50_000
MAX_SECTIONS_ERROR = (
    "search.fts.cjk_short_scoring_max_sections must be an integer from 1 to 50000"
)

BM25_K1 = 1.2
BM25_B = 0.75

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def validate_cjk_short_scoring(value: object) -> CjkShortScoring:
    """``value`` as ``'off'`` or ``'bm25'``; anything else raises ``ValueError``.

    A boolean (PyYAML reads an unquoted ``off`` as ``False``) gets the
    quoted-string hint. The message never echoes the value.
    """

    if isinstance(value, bool):
        raise ValueError(CJK_SHORT_SCORING_BOOL_ERROR)
    if isinstance(value, str):
        if value == "off":
            return "off"
        if value == "bm25":
            return "bm25"
    raise ValueError(CJK_SHORT_SCORING_ERROR)


def env_cjk_short_scoring(environ: Mapping[str, str] | None = None) -> CjkShortScoring | None:
    """``MEMFW_SEARCH_CJK_SHORT_SCORING`` validated, or ``None`` when unset or empty."""

    env = os.environ if environ is None else environ
    raw = env.get(CJK_SHORT_SCORING_ENV)
    if raw is None or raw == "":
        return None
    return validate_cjk_short_scoring(raw)


def _fts_section(
    config: Mapping[str, Any] | None, *, strict: bool,
) -> Mapping[str, Any] | None:
    """``vault.yaml`` ``search.fts`` as a mapping, or ``None`` when absent.

    ``search`` or ``search.fts`` that is not a mapping raises ``ValueError``
    when ``strict`` (the path that applies the setting); otherwise it is
    ignored, as 0.8.1 ignored a top-level ``search`` it did not know.
    """

    if config is None:
        return None
    if not isinstance(config, Mapping):
        if strict:
            raise ValueError(CJK_SHORT_SCORING_SECTION_ERROR)
        return None
    search = config.get("search")
    if search is None:
        return None
    if not isinstance(search, Mapping):
        if strict:
            raise ValueError(CJK_SHORT_SCORING_SECTION_ERROR)
        return None
    fts = search.get("fts")
    if fts is None:
        return None
    if not isinstance(fts, Mapping):
        if strict:
            raise ValueError(CJK_SHORT_SCORING_SECTION_ERROR)
        return None
    return fts


def config_cjk_short_scoring(
    config: Mapping[str, Any] | None, *, strict: bool = True,
) -> CjkShortScoring | None:
    """``search.fts.cjk_short_scoring`` of a parsed ``vault.yaml``, or ``None`` when absent.

    A value other than ``"off"``/``"bm25"`` raises ``ValueError``. A
    ``search`` or ``search.fts`` that is not a mapping raises only when
    ``strict`` (see :func:`_fts_section`).
    """

    fts = _fts_section(config, strict=strict)
    if fts is None or "cjk_short_scoring" not in fts:
        return None
    return validate_cjk_short_scoring(fts["cjk_short_scoring"])


def validate_max_sections(value: object) -> int:
    """``value`` as an integer cap from 1 to 50,000; anything else raises ``ValueError``.

    A boolean, a float or a string in ``vault.yaml`` is refused; the
    environment variable's decimal string is parsed by :func:`env_max_sections`.
    The message never echoes the value.
    """

    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(MAX_SECTIONS_ERROR)
    if not 1 <= value <= MAX_SECTIONS_CEILING:
        raise ValueError(MAX_SECTIONS_ERROR)
    return value


def env_max_sections(environ: Mapping[str, str] | None = None) -> int | None:
    """``MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS`` validated; ``None`` when unset or empty."""

    env = os.environ if environ is None else environ
    raw = env.get(MAX_SECTIONS_ENV)
    if raw is None or raw == "":
        return None
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(MAX_SECTIONS_ERROR)
    return validate_max_sections(int(raw))


def config_max_sections(
    config: Mapping[str, Any] | None, *, strict: bool = True,
) -> int | None:
    """``search.fts.cjk_short_scoring_max_sections`` of a parsed ``vault.yaml``, or ``None``."""

    fts = _fts_section(config, strict=strict)
    if fts is None or "cjk_short_scoring_max_sections" not in fts:
        return None
    return validate_max_sections(fts["cjk_short_scoring_max_sections"])


def ascii_lower(text: str) -> str:
    """Lowercase ASCII letters only, as SQLite's ``lower()`` does."""

    return text.translate(_ASCII_LOWER)


def joint_terms(long_terms: Sequence[str], short_terms: Sequence[str]) -> list[str]:
    """``long + short`` deduplicated by casefold, first occurrence kept."""

    seen: set[str] = set()
    output: list[str] = []
    for term in (*long_terms, *short_terms):
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        output.append(term)
    return output


def bm25_rank(
    rows: Sequence[tuple[int, str, int]],
    terms: Sequence[str],
    *,
    total: int,
    average_length: float,
    limit: int,
) -> list[tuple[int, float]]:
    """``[(section_id, -score)]`` for candidate ``rows`` ``(id, text, dl)``.

    ``text`` is the section's heading, content and title, ASCII-lowercased and
    joined by ``\\n`` (a query term never contains a newline, so no term
    matches across two fields); ``dl`` is ``length(T)``. Ordered by
    ``(-score, section_id)`` and cut to ``limit``; ``total`` and
    ``average_length`` are ``N`` and ``avgdl`` over the admitted sections.
    """

    needles = [ascii_lower(term) for term in terms if term and "\n" not in term]
    counted: list[tuple[int, int, list[int]]] = []
    document_frequency = [0] * len(needles)
    for section_id, text, length in rows:
        frequencies = [text.count(needle) for needle in needles]
        for position, frequency in enumerate(frequencies):
            if frequency:
                document_frequency[position] += 1
        counted.append((section_id, length, frequencies))
    idf = [math.log(1.0 + (total - df + 0.5) / (df + 0.5)) for df in document_frequency]
    average = average_length if average_length > 0 else 1.0
    k1_plus_1 = BM25_K1 + 1.0
    scored: list[tuple[float, int]] = []
    for section_id, length, frequencies in counted:
        norm = BM25_K1 * (1.0 - BM25_B + BM25_B * length / average)
        score = 0.0
        for weight, frequency in zip(idf, frequencies, strict=True):
            if frequency:
                score += weight * frequency * k1_plus_1 / (frequency + norm)
        scored.append((-score, section_id))
    scored.sort()
    return [(section_id, negative) for negative, section_id in scored[: max(0, limit)]]


def joint_search(
    connection: sqlite3.Connection,
    *,
    long_terms: Sequence[str],
    short_terms: Sequence[str],
    where_suffix: str,
    where_parameters: Sequence[object],
    limit: int,
    run_match: Callable[[str, Callable[[str], sqlite3.Cursor]], sqlite3.Cursor | None],
    short_clause: Callable[[list[str], list[str]], tuple[str, list[str]]],
) -> list[tuple[int, float]]:
    """Joint BM25 over the same candidates the unscored path would return.

    Candidates, read in section-id order, are the long-term FTS matches (``sections_fts MATCH``, the
    same quoted ``OR`` expression and ``run_match`` sanitizing as the
    original path) united with the short-term substring matches, both under
    ``where_suffix``. Statistics use only the sections ``where_suffix``
    admits. A database error propagates; the caller falls back.
    """

    # SQLite's lower() folds ASCII only, like ``short_terms_clause``.
    fields = (
        "s.id, lower(s.heading) || char(10) || lower(s.content) || char(10) || lower(n.title), "
        "length(s.heading) + length(s.content) + length(n.title) + 2"
    )
    clause, parameters = short_clause(["s.heading", "s.content", "n.title"], list(short_terms))
    base = f"SELECT {fields} FROM sections s JOIN notes n ON n.id=s.note_id WHERE "
    # Candidates in section-id order, not SQLite's scan order: ``bm25_rank``
    # then sees the same rows in the same order on every SQLite build and plan.
    order = " ORDER BY s.id"
    cursor: sqlite3.Cursor | None
    if long_terms:
        # One pass: long-term FTS matches OR short-term substring matches.
        expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in long_terms)
        sql = (
            base + "(s.id IN (SELECT rowid FROM sections_fts WHERE sections_fts MATCH ?) OR "
            + clause + ")" + where_suffix + order
        )
        cursor = run_match(expression, lambda expr: connection.execute(
            sql, (expr, *parameters, *where_parameters),
        ))
        if cursor is None:
            # The FTS expression sanitized to nothing: the short terms alone,
            # as the original path then has no long-term hits either.
            cursor = connection.execute(
                base + clause + where_suffix + order, (*parameters, *where_parameters),
            )
    else:
        cursor = connection.execute(
            base + clause + where_suffix + order, (*parameters, *where_parameters),
        )
    found = {
        int(section_id): (int(section_id), str(text or ""), int(length or 0))
        for section_id, text, length in cursor.fetchall()
    }
    if not found:
        return []
    stats = connection.execute(
        "SELECT count(*), avg(length(s.heading) + length(s.content) + length(n.title) + 2) "
        "FROM sections s JOIN notes n ON n.id=s.note_id WHERE 1" + where_suffix,
        tuple(where_parameters),
    ).fetchone()
    total = int(stats[0] or 0)
    average_length = float(stats[1] or 0.0)
    return bm25_rank(
        list(found.values()),
        joint_terms(long_terms, short_terms),
        total=total,
        average_length=average_length,
        limit=limit,
    )


__all__ = [
    "CJK_SHORT_SCORING_BOOL_ERROR",
    "CJK_SHORT_SCORING_ENV",
    "CJK_SHORT_SCORING_ERROR",
    "CJK_SHORT_SCORING_FAILED",
    "CJK_SHORT_SCORING_SECTION_ERROR",
    "CJK_SHORT_SCORING_SETTING",
    "CJK_SHORT_SCORING_SKIPPED",
    "CJK_SHORT_SCORING_VALUES",
    "DEFAULT_CJK_SHORT_SCORING",
    "DEFAULT_MAX_SECTIONS",
    "MAX_SECTIONS_CEILING",
    "MAX_SECTIONS_ENV",
    "MAX_SECTIONS_ERROR",
    "MAX_SECTIONS_SETTING",
    "SKIPPED_ADMISSION",
    "SKIPPED_SIZE",
    "CjkShortScoring",
    "ascii_lower",
    "bm25_rank",
    "config_cjk_short_scoring",
    "config_max_sections",
    "env_cjk_short_scoring",
    "env_max_sections",
    "joint_search",
    "joint_terms",
    "validate_cjk_short_scoring",
    "validate_max_sections",
]
