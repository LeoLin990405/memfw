"""Deterministic Latin and CJK lexical matching over a notebook catalog snapshot.

Reuses ``memfw.ports.reference.recall.tokenize`` (NFKC + casefold) with CJK
bigrams and query-side question-framing stopword stripping. Pure in-memory;
zero network calls and zero external dependencies.
"""

from __future__ import annotations

import math
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from ._ports import ports_tokenize
from .snapshot import NotebookRecord

_CJK_MULTI_FRAMING: tuple[str, ...] = (
    "我之前",
    "有没有",
    "收集过",
    "整理过",
    "找一下",
    "笔记本",
    "看过",
    "查过",
    "存过",
    "放过",
    "关于",
    "之前",
    "收集",
    "整理",
    "资料",
    "笔记",
    "哪个",
    "哪里",
    "哪些",
    "什么",
    "里面",
    "相关",
    "请问",
    "帮我",
    "一下",
)
_CJK_PARTICLES: tuple[str, ...] = ("我", "的", "了", "吗", "呢")
_CJK_BOUNDARY_STOP: frozenset[str] = frozenset({"在", "有", "里", "中"})
_LATIN_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "of",
        "in",
        "on",
        "to",
        "for",
        "is",
        "are",
        "was",
        "were",
        "about",
        "have",
        "has",
        "did",
        "do",
        "does",
        "my",
        "i",
        "me",
        "with",
        "any",
        "some",
        "from",
        "at",
        "by",
        "this",
        "that",
        "what",
        "where",
        "which",
        "notes",
        "note",
        "notebook",
        "notebooks",
        "collected",
        "saved",
    }
)


def _is_cjk_char(ch: str) -> bool:
    """True when ``ch`` is a single fullwidth/wide alphabetic CJK character."""

    return len(ch) == 1 and unicodedata.east_asian_width(ch) in {"W", "F"} and ch.isalpha()


def _strip_cjk_framing(run: str) -> list[str]:
    """Strip Chinese question-framing phrases and particles from one CJK run."""

    text = run
    for phrase in _CJK_MULTI_FRAMING:
        if phrase in text:
            text = text.replace(phrase, " ")
    for ch in _CJK_PARTICLES:
        if ch in text:
            text = text.replace(ch, " ")
    segments: list[str] = []
    for seg in text.split():
        if len(seg) == 1 and seg in _CJK_BOUNDARY_STOP:
            continue
        while len(seg) >= 3 and seg[0] in _CJK_BOUNDARY_STOP:
            seg = seg[1:]
        while len(seg) >= 3 and seg[-1] in _CJK_BOUNDARY_STOP:
            seg = seg[:-1]
        if seg:
            segments.append(seg)
    return segments


def _cjk_terms_from_runs(runs: Sequence[str]) -> set[str]:
    """Emit adjacent bigrams for runs of length >= 2, or unigrams for length 1."""

    terms: set[str] = set()
    for run in runs:
        if len(run) >= 2:
            for idx in range(len(run) - 1):
                terms.add(run[idx : idx + 2])
        elif len(run) == 1:
            terms.add(run)
    return terms


def _expand_latin_token(token: str) -> tuple[str, ...]:
    """Keep exact token plus a conservative trailing-'s' singular stem."""

    if (
        len(token) >= 5
        and token.endswith("s")
        and not token.endswith("ss")
        and token.isascii()
        and token.isalpha()
    ):
        return (token, token[:-1])
    return (token,)


def _build_terms(
    latin: Sequence[str],
    single_latin: Sequence[str],
    runs: Sequence[str],
) -> frozenset[str]:
    terms: set[str] = set()
    for tok in latin:
        terms.update(_expand_latin_token(tok))
    terms.update(_cjk_terms_from_runs(runs))
    if not terms and single_latin:
        terms.update(single_latin)
    return frozenset(terms)


def extract_terms(text: str, *, strip_query_framing: bool = False) -> frozenset[str]:
    """Extract normalized Latin and CJK index/query terms via ``ports_tokenize``."""

    raw_tokens = ports_tokenize(text)
    if not raw_tokens:
        return frozenset()

    latin_tokens: list[str] = []
    single_latin_tokens: list[str] = []
    cjk_runs: list[str] = []
    cjk_buf: list[str] = []

    for tok in raw_tokens:
        if _is_cjk_char(tok):
            cjk_buf.append(tok)
            continue
        if cjk_buf:
            cjk_runs.append("".join(cjk_buf))
            cjk_buf.clear()
        for part in tok.split("_"):
            if not part:
                continue
            if len(part) >= 2 or part.isdigit():
                latin_tokens.append(part)
            elif part.isalnum():
                single_latin_tokens.append(part)

    if cjk_buf:
        cjk_runs.append("".join(cjk_buf))

    if not strip_query_framing:
        return _build_terms(latin_tokens, single_latin_tokens, cjk_runs)

    kept_latin = [tok for tok in latin_tokens if tok not in _LATIN_STOPWORDS]
    kept_single_latin = [tok for tok in single_latin_tokens if tok not in _LATIN_STOPWORDS]
    kept_cjk_runs: list[str] = []
    for run in cjk_runs:
        kept_cjk_runs.extend(_strip_cjk_framing(run))

    stripped = _build_terms(kept_latin, kept_single_latin, kept_cjk_runs)
    if stripped:
        return stripped
    return _build_terms(latin_tokens, single_latin_tokens, cjk_runs)


@dataclass(frozen=True, slots=True)
class MatchedNotebook:
    """One ranked catalog match."""

    notebook: NotebookRecord
    matched_sources: tuple[str, ...]
    score: float
    title_matched: bool


@dataclass(frozen=True, slots=True)
class _IndexedSource:
    index: int
    label: str
    terms: frozenset[str]


@dataclass(frozen=True, slots=True)
class _IndexedNotebook:
    notebook: NotebookRecord
    title_terms: frozenset[str]
    sources: tuple[_IndexedSource, ...]


class CatalogIndex:
    """Pre-tokenized in-memory index over one loaded catalog snapshot."""

    def __init__(self, notebooks: Sequence[NotebookRecord]) -> None:
        indexed: list[_IndexedNotebook] = []
        df: Counter[str] = Counter()

        for nb in notebooks:
            title_terms = extract_terms(nb.display_name, strip_query_framing=False)
            doc_terms: set[str] = set(title_terms)
            src_entries: list[_IndexedSource] = []
            for idx, src in enumerate(nb.sources):
                src_terms = extract_terms(src.display_name, strip_query_framing=False)
                doc_terms.update(src_terms)
                src_entries.append(
                    _IndexedSource(
                        index=idx,
                        label=src.display_name or src.name,
                        terms=src_terms,
                    )
                )
            for term in doc_terms:
                df[term] += 1
            indexed.append(
                _IndexedNotebook(
                    notebook=nb,
                    title_terms=title_terms,
                    sources=tuple(src_entries),
                )
            )

        total = len(indexed)
        self._entries: tuple[_IndexedNotebook, ...] = tuple(indexed)
        self._idf: dict[str, float] = {
            term: math.log((total + 1.0) / (count + 1.0)) + 1.0 for term, count in df.items()
        }

    def __len__(self) -> int:
        return len(self._entries)

    def search(self, query: str, *, limit: int) -> list[MatchedNotebook]:
        """Rank matching notebooks for ``query``, capping output at ``limit``."""

        if limit <= 0 or not self._entries:
            return []
        q_terms = extract_terms(query, strip_query_framing=True)
        if not q_terms:
            return []

        idf = self._idf
        matches: list[MatchedNotebook] = []

        for entry in self._entries:
            title_hits = q_terms & entry.title_terms
            src_matches: list[tuple[float, int, str]] = []
            all_hits: set[str] = set(title_hits)
            best_src_w = 0.0

            for src in entry.sources:
                src_hits = q_terms & src.terms
                if not src_hits:
                    continue
                src_w = sum(idf[t] for t in src_hits)
                if src_w > best_src_w:
                    best_src_w = src_w
                src_matches.append((src_w, src.index, src.label))
                all_hits.update(src_hits)

            if not all_hits:
                continue

            title_w = sum(idf[t] for t in title_hits)
            cov_w = sum(idf[t] for t in all_hits)
            multi_bonus = 0.05 * min(len(src_matches), 5)
            score = round(2.0 * title_w + 1.0 * best_src_w + 0.5 * cov_w + multi_bonus, 6)

            src_matches.sort(key=lambda item: (-item[0], item[1]))
            matched_sources = tuple(item[2] for item in src_matches)
            matches.append(
                MatchedNotebook(
                    notebook=entry.notebook,
                    matched_sources=matched_sources,
                    score=score,
                    title_matched=bool(title_hits),
                )
            )

        matches.sort(
            key=lambda m: (
                -m.score,
                -int(m.title_matched),
                m.notebook.display_name.casefold(),
                m.notebook.name,
            )
        )
        return matches[:limit]


__all__ = ["CatalogIndex", "MatchedNotebook", "extract_terms"]
