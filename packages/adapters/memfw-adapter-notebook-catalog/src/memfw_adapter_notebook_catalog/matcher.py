"""Deterministic Latin and CJK lexical matching over a notebook catalog snapshot.

Reuses ``memfw.ports.reference.recall.tokenize`` (NFKC + casefold) with CJK
bigrams, boundary-preserving segmentation, single-character CJK/Latin support,
and query-side question-framing stopword stripping. Pure in-memory; zero
network calls and zero external dependencies.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from ._ports import ports_tokenize
from .snapshot import NotebookRecord

_SEGMENT_RE = re.compile(r"\w+", re.UNICODE)
_EMPTY_TERMS: frozenset[str] = frozenset()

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


def _tokenize_segments(text: str) -> tuple[list[str], list[str]]:
    """Split normalized text on non-word boundaries, then delegate to ``ports_tokenize``.

    Preserves whitespace and punctuation boundaries between CJK runs so adjacent
    runs separated by punctuation (e.g. ``图、表``) are never concatenated.
    """

    normalized = unicodedata.normalize("NFKC", text).casefold()
    latin_tokens: list[str] = []
    cjk_runs: list[str] = []

    for segment in _SEGMENT_RE.findall(normalized):
        cjk_buf: list[str] = []
        for tok in ports_tokenize(segment):
            if _is_cjk_char(tok):
                cjk_buf.append(tok)
                continue
            if cjk_buf:
                cjk_runs.append("".join(cjk_buf))
                cjk_buf.clear()
            for part in tok.split("_"):
                if part and part.isalnum():
                    latin_tokens.append(part)
        if cjk_buf:
            cjk_runs.append("".join(cjk_buf))

    return latin_tokens, cjk_runs


def _strip_cjk_framing(run: str) -> list[str]:
    """Strip Chinese question-framing phrases and particles from one CJK run.

    Pure framing runs return ``[]`` so mixed queries stay clean (and pure-framing
    queries fall back to unstripped terms in ``extract_terms``). Short runs
    (length <= 3) and runs whose stripped remnants are all length-1 are kept
    intact so compound words like ``资料库`` or ``笔记法`` are never degraded.
    """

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
    if not segments:
        return []
    if len(run) <= 3:
        return [run]
    long_segments = [seg for seg in segments if len(seg) >= 2]
    if long_segments:
        return long_segments
    return [run]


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


def _build_terms(latin: Sequence[str], runs: Sequence[str]) -> frozenset[str]:
    terms: set[str] = set()
    for tok in latin:
        terms.update(_expand_latin_token(tok))
    terms.update(_cjk_terms_from_runs(runs))
    return frozenset(terms)


def _index_text(text: str) -> tuple[frozenset[str], frozenset[str]]:
    latin_tokens, cjk_runs = _tokenize_segments(text)
    terms = _build_terms(latin_tokens, cjk_runs)
    cjk_chars = frozenset(ch for run in cjk_runs for ch in run)
    return terms, cjk_chars


def extract_terms(text: str, *, strip_query_framing: bool = False) -> frozenset[str]:
    """Extract normalized Latin and CJK index/query terms via ``ports_tokenize``."""

    latin_tokens, cjk_runs = _tokenize_segments(text)
    if not latin_tokens and not cjk_runs:
        return _EMPTY_TERMS

    if not strip_query_framing:
        return _build_terms(latin_tokens, cjk_runs)

    kept_latin = [tok for tok in latin_tokens if tok not in _LATIN_STOPWORDS]
    kept_cjk_runs: list[str] = []
    for run in cjk_runs:
        kept_cjk_runs.extend(_strip_cjk_framing(run))

    stripped = _build_terms(kept_latin, kept_cjk_runs)
    if stripped:
        return stripped
    return _build_terms(latin_tokens, cjk_runs)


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
    cjk_chars: frozenset[str]


@dataclass(frozen=True, slots=True)
class _IndexedNotebook:
    notebook: NotebookRecord
    title_terms: frozenset[str]
    title_cjk_chars: frozenset[str]
    sources: tuple[_IndexedSource, ...]


class CatalogIndex:
    """Pre-tokenized in-memory index over one loaded catalog snapshot."""

    def __init__(self, notebooks: Sequence[NotebookRecord]) -> None:
        indexed: list[_IndexedNotebook] = []
        df: Counter[str] = Counter()
        cjk_char_df: Counter[str] = Counter()

        for nb in notebooks:
            title_terms, title_cjk_chars = _index_text(nb.display_name)
            doc_terms: set[str] = set(title_terms)
            doc_cjk_chars: set[str] = set(title_cjk_chars)
            src_entries: list[_IndexedSource] = []
            for idx, src in enumerate(nb.sources):
                src_terms, src_cjk_chars = _index_text(src.display_name)
                doc_terms.update(src_terms)
                doc_cjk_chars.update(src_cjk_chars)
                src_entries.append(
                    _IndexedSource(
                        index=idx,
                        label=src.display_name or src.name,
                        terms=src_terms,
                        cjk_chars=src_cjk_chars,
                    )
                )
            for term in doc_terms:
                df[term] += 1
            for ch in doc_cjk_chars:
                cjk_char_df[ch] += 1
            indexed.append(
                _IndexedNotebook(
                    notebook=nb,
                    title_terms=title_terms,
                    title_cjk_chars=title_cjk_chars,
                    sources=tuple(src_entries),
                )
            )

        total = len(indexed)
        self._entries: tuple[_IndexedNotebook, ...] = tuple(indexed)
        self._idf: dict[str, float] = {
            term: math.log((total + 1.0) / (count + 1.0)) + 1.0 for term, count in df.items()
        }
        self._cjk_char_idf: dict[str, float] = {
            ch: math.log((total + 1.0) / (count + 1.0)) + 1.0 for ch, count in cjk_char_df.items()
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

        q_single_cjk = frozenset(t for t in q_terms if _is_cjk_char(t))
        q_regular = q_terms - q_single_cjk if q_single_cjk else q_terms

        idf = self._idf
        cjk_char_idf = self._cjk_char_idf
        matches: list[MatchedNotebook] = []

        for entry in self._entries:
            title_reg_hits = q_regular & entry.title_terms if q_regular else _EMPTY_TERMS
            title_cjk_hits = q_single_cjk & entry.title_cjk_chars if q_single_cjk else _EMPTY_TERMS
            all_reg_hits: set[str] = set(title_reg_hits)
            all_cjk_hits: set[str] = set(title_cjk_hits)
            src_matches: list[tuple[float, int, str]] = []
            best_src_w = 0.0

            for src in entry.sources:
                src_reg_hits = q_regular & src.terms if q_regular else _EMPTY_TERMS
                src_cjk_hits = q_single_cjk & src.cjk_chars if q_single_cjk else _EMPTY_TERMS
                if not src_reg_hits and not src_cjk_hits:
                    continue
                src_w = sum(idf[t] for t in src_reg_hits) + sum(
                    cjk_char_idf[c] for c in src_cjk_hits
                )
                if src_w > best_src_w:
                    best_src_w = src_w
                src_matches.append((src_w, src.index, src.label))
                all_reg_hits.update(src_reg_hits)
                all_cjk_hits.update(src_cjk_hits)

            if not all_reg_hits and not all_cjk_hits:
                continue

            title_w = sum(idf[t] for t in title_reg_hits) + sum(
                cjk_char_idf[c] for c in title_cjk_hits
            )
            cov_w = sum(idf[t] for t in all_reg_hits) + sum(cjk_char_idf[c] for c in all_cjk_hits)
            multi_bonus = 0.05 * min(len(src_matches), 5)
            score = round(2.0 * title_w + 1.0 * best_src_w + 0.5 * cov_w + multi_bonus, 6)

            src_matches.sort(key=lambda item: (-item[0], item[1]))
            matched_sources = tuple(item[2] for item in src_matches)
            matches.append(
                MatchedNotebook(
                    notebook=entry.notebook,
                    matched_sources=matched_sources,
                    score=score,
                    title_matched=bool(title_reg_hits or title_cjk_hits),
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
