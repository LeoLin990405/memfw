"""Turn a user query into a quoted FTS5 OR expression.

``query_terms`` is the one term builder for both index tokenizers. The
readonly read path keeps a stdlib copy of the trigram rules in
``memfw.index.readonly`` so the HTTP service runs without ``memfw``;
for a unicode61 index it calls ``query_terms`` itself, because the terms
must be segmented by the same jieba call that segmented the stored text.
``tests/test_fts_term_query.py`` checks the two paths agree.
"""

from __future__ import annotations

import re
from collections.abc import Callable

_TERM = re.compile(r"\w+", re.UNICODE)
_CJK_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_SPLIT = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)")
MAX_TERMS = 16


def has_cjk(text: str) -> bool:
    """Whether ``text`` contains any CJK Unified Ideograph character."""

    return _CJK_CHAR.search(text) is not None


def jieba_segmenter() -> Callable[[str], list[str]]:
    """Segmenter used to store and to query a unicode61 index (and CJK runs on trigram)."""

    try:
        import jieba
    except ImportError as exc:
        raise RuntimeError(
            "jieba is required for CJK query segmentation and the unicode61 fallback; "
            "install the declared jieba dependency"
        ) from exc
    return lambda text: [token for token in jieba.lcut(text, cut_all=False) if token.strip()]


def query_terms(query: str, tokenizer: str = "trigram") -> list[str]:
    """Terms ``fts_query_from_terms`` would quote for an index of ``tokenizer``.

    A unicode61 index stores jieba segments, so the whole query is segmented
    the same way. A trigram index keeps the ``\\w+`` regex rules on non-CJK
    runs and segments each CJK run with ``jieba_segmenter()`` so a Chinese
    clause is not passed to FTS5 as a single unsegmented term. Queries without
    CJK never load jieba and produce the exact same terms as before. Both then
    use the same length, casefold-dedupe and ``MAX_TERMS`` rules.
    """

    if tokenizer == "unicode61":
        return _choose(jieba_segmenter()(query))
    if not has_cjk(query):
        return _choose(_TERM.findall(query))
    segment = jieba_segmenter()
    tokens: list[str] = []
    for piece in _CJK_SPLIT.split(query):
        if not piece:
            continue
        if _CJK_CHAR.search(piece):
            tokens.extend(segment(piece))
        else:
            tokens.extend(_TERM.findall(piece))
    return _choose(tokens)


def fts_match(query: str, tokenizer: str = "trigram") -> str | None:
    """Quoted OR match for ``query`` against an index of ``tokenizer``."""

    return fts_query_from_terms(query_terms(query, tokenizer))


def fts_query_from_terms(terms: list[str]) -> str | None:
    """Quote terms and join them with OR.

    Tokens shorter than two characters are dropped. Comparison is casefolded,
    and the first spelling is kept. At most ``MAX_TERMS`` terms are used.
    ``None`` means the caller should return an empty result. ``AND``, ``NEAR``,
    ``*`` and quotes never reach FTS as syntax.
    """

    seen: set[str] = set()
    chosen: list[str] = []
    for token in terms:
        key = token.casefold()
        if len(token) < 2 or key in seen:
            continue
        seen.add(key)
        chosen.append(token)
        if len(chosen) == MAX_TERMS:
            break
    if not chosen:
        return None
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in chosen)


def _choose(tokens: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for token in tokens:
        key = token.casefold()
        if len(token) < 2 or key in seen:
            continue
        seen.add(key)
        out.append(token)
        if len(out) == MAX_TERMS:
            break
    return out


def fts_terms(query: str) -> list[str]:
    """Return the regex tokens ``fts_query`` would quote, in order."""

    return query_terms(query, "trigram")


def fts_query(query: str) -> str | None:
    """Build the match string for a trigram index."""

    return fts_query_from_terms(query_terms(query, "trigram"))


def split_short_terms(terms: list[str], tokenizer: str = "trigram") -> tuple[list[str], list[str]]:
    """Split ``terms`` into (FTS-matchable, short) for an index of ``tokenizer``.

    A trigram index cannot match a term shorter than three code points, so
    two-character terms (``AI``, ``数据``) go to the short list and the caller
    matches them with ``short_terms_clause`` instead. A unicode61 index stores
    jieba segments, so every term stays FTS-matchable. A lowercase English
    stopword (``is``, ``of``) is dropped from the short list.
    """

    if tokenizer != "trigram":
        return list(terms), []
    long_terms = [term for term in terms if len(term) >= 3]
    short_terms = [term for term in terms if len(term) < 3 and _useful_short_term(term)]
    return long_terms, short_terms


def short_terms_clause(columns: list[str], terms: list[str]) -> tuple[str, list[str]]:
    """SQL ``(instr(...) > 0 OR ...)`` matching any of ``terms`` in any of ``columns``.

    Matching is ASCII-case-insensitive like the default trigram tokenizer.
    ``columns`` are trusted SQL identifiers chosen by the caller, never user
    input. An empty ``terms`` list returns ``("0", [])``.
    """

    parts: list[str] = []
    params: list[str] = []
    for term in terms:
        for column in columns:
            parts.append(f"instr(lower({column}), lower(?)) > 0")
            params.append(term)
    if not parts:
        return "0", []
    return "(" + " OR ".join(parts) + ")", params


#: Common English two-letter words. A lowercase one is skipped as a short
#: term: as a substring it matches most rows and only adds noise.
SHORT_STOPWORDS = frozenset(
    {
        "am",
        "an",
        "as",
        "at",
        "be",
        "by",
        "do",
        "he",
        "if",
        "in",
        "is",
        "it",
        "me",
        "my",
        "no",
        "of",
        "on",
        "or",
        "so",
        "to",
        "up",
        "us",
        "we",
    }
)


def _useful_short_term(term: str) -> bool:
    """Keep CJK and other non-ASCII terms, acronyms (``AI``, ``Q3``) and any
    ASCII term that is not a lowercase English stopword."""

    if not term.isascii():
        return True
    if term.isupper() or any(character.isdigit() for character in term):
        return True
    return term.casefold() not in SHORT_STOPWORDS
