"""Turn a user query into a quoted FTS5 OR expression.

``query_terms`` is the one term builder for both index tokenizers. The
readonly read path keeps a stdlib copy of the trigram rules in
``memfw.index.readonly`` so the HTTP service runs without ``memfw``;
for a unicode61 index it calls ``query_terms`` itself, because the terms
must be segmented by the same jieba call that segmented the stored text.
``tests/test_fts_term_query.py`` checks the two paths agree.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

_TERM = re.compile(r"\w+", re.UNICODE)
MAX_TERMS = 16
#: CJK ideographs: the same ranges as ``memfw.index.readonly._CJK_CHAR``
#: (that stdlib copy stays as it is; ``tests`` check the two agree).
_CJK_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def has_cjk(text: str) -> bool:
    """Whether ``text`` contains a CJK ideograph (``readonly.has_cjk`` ranges)."""

    return _CJK_CHAR.search(text) is not None


def jieba_segmenter() -> Callable[[str], list[str]]:
    """Segmenter used to store and to query a unicode61 index."""

    try:
        import jieba
    except ImportError as exc:
        raise RuntimeError(
            "SQLite FTS5 trigram is unavailable and jieba is required for the unicode61 fallback; "
            "install the declared jieba dependency"
        ) from exc
    return lambda text: [token for token in jieba.lcut(text, cut_all=False) if token.strip()]


def query_terms(query: str, tokenizer: str = "trigram") -> list[str]:
    """Terms ``fts_query_from_terms`` would quote for an index of ``tokenizer``.

    A trigram index stores raw text, so terms are the ``\\w+`` regex tokens.
    A unicode61 index stores jieba segments, so the query is segmented the
    same way. Both then use the same length, casefold-dedupe and
    ``MAX_TERMS`` rules.
    """

    if tokenizer == "unicode61":
        return _choose(jieba_segmenter()(query))
    return _choose(_TERM.findall(query))


# Precomputed properties of the audited stock Jieba 0.42.1 dictionary. The
# shortcut is used only when the installed data matches it byte for byte.
_STOCK_DICTIONARY_SHA256 = "7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8"
_STOCK_DICTIONARY_TOTAL = 60_101_967
_STOCK_DICTIONARY_BYTES = 5_071_852
_STOCK_MAX_WORD_LENGTH = 16
_STOCK_MAX_QUERY_CHARS = 256


@lru_cache(maxsize=1)
def _stock_dictionary(
    path: Path, signature: tuple[int, int, int, int, int],
) -> bytes | None:
    if signature[2] != _STOCK_DICTIONARY_BYTES:
        return None
    raw = path.read_bytes()
    return raw if hashlib.sha256(raw).hexdigest() == _STOCK_DICTIONARY_SHA256 else None


@lru_cache(maxsize=32)
def _query_frequencies(raw: bytes, runs: tuple[str, ...]) -> dict[str, int]:
    # get_DAG tests contiguous prefixes and HMM tests contiguous buffers.
    # A prefix of an unselected word cannot reach an additional DAG edge or
    # change whether a complete buffer has positive frequency.
    wanted = {
        run[start:end].encode()
        for run in runs
        for start in range(len(run))
        for end in range(start + 1, min(len(run), start + _STOCK_MAX_WORD_LENGTH) + 1)
    }
    starts = b"|".join(re.escape(char.encode()) for char in sorted(set("".join(runs))))
    entries = re.compile(rb"\n(" + starts + rb")([^\n ]*) (\d+) ")
    frequencies: dict[str, int] = {}
    for match in entries.finditer(b"\n" + raw):
        word_bytes = match[1] + match[2]
        if word_bytes not in wanted:
            continue
        word = word_bytes.decode()
        frequencies[word] = int(match[3])
        for end in range(1, len(word)):
            frequencies.setdefault(word[:end], 0)
    return frequencies


def stock_trigram_cjk_terms(runs: tuple[str, ...]) -> list[list[str]] | None:
    """Use stock Jieba's own DAG/HMM over the dictionary entries a query can use."""

    if not runs or sum(map(len, runs)) > _STOCK_MAX_QUERY_CHARS:
        return None
    try:
        import jieba

        default = jieba.dt
        if (
            jieba.__version__ != "0.42.1"
            or jieba.DEFAULT_DICT is not None
            or jieba.DEFAULT_DICT_NAME != "dict.txt"
            or type(default) is not jieba.Tokenizer
            or jieba.Tokenizer.__module__ != "jieba"
            or jieba.Tokenizer.__qualname__ != "Tokenizer"
            or default.initialized
            or default.dictionary is not None
            or default.cache_file is not None
            or default.tmp_dir is not None
            or default.FREQ
            or default.total
            or default.user_word_tag_tab
            or getattr(jieba.lcut, "__self__", None) is not default
            or getattr(jieba.lcut, "__func__", None) is not jieba.Tokenizer.lcut
            or vars(default).keys() & {"lcut", "cut", "get_DAG", "calc", "get_dict_file"}
        ):
            return None
        path = Path(jieba.__file__).with_name(jieba.DEFAULT_DICT_NAME)
        info = path.stat()
        signature = (
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
        )
        dictionary = _stock_dictionary(path, signature)
        if dictionary is None:
            return None
        tokenizer = jieba.Tokenizer()
        tokenizer.FREQ = _query_frequencies(dictionary, runs)
        tokenizer.total = _STOCK_DICTIONARY_TOTAL
        tokenizer.initialized = True
        return [_choose([word for word in tokenizer.lcut(run) if word.strip()]) for run in runs]
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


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
    """Build the match string from regex tokens. No CJK word segmentation."""

    return fts_query_from_terms(_TERM.findall(query))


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
