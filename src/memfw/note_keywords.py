"""Reduce a note query to at most five extractive keywords.

Space-separated words that are already a short list are kept as written.
A sentence is segmented, then adjacent pieces are joined only when the
join is still a contiguous piece of the original text. Invisible
characters are not used as word breaks: the sentence is searched as
given. Without jieba, a sentence that needs segmentation is left whole
and ``segmenter`` is ``missing``.
"""

from __future__ import annotations

import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

MAX_KEYWORDS = 5

_BYPASS = re.compile(r"[\u200b\u200c\u200d\ufeff\u00ad\u3000]")
_SENTENCE = re.compile(r"[。．？?！!，,、；;：:]")
_PROTECTED = re.compile(
    r"《[^》]+》|[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*"
)
_STOPS = frozenset(
    {
        "那门",
        "那篇",
        "这个",
        "这些",
        "哪些",
        "哪个",
        "怎么",
        "什么",
        "为什么",
        "到底",
        "可以",
        "还是",
        "以及",
        "因为",
        "所以",
        "但是",
        "如果",
        "一下",
        "时候",
        "里面",
        "的",
        "了",
        "是",
        "在",
        "和",
        "与",
        "或",
        "及",
        "对",
        "把",
        "被",
        "这",
        "那",
        "里",
        "中",
        "上",
        "下",
        "吗",
        "呢",
        "吧",
        "啊",
        "请",
        "请问",
        "关于",
        "有没有",
        "是否",
        "能",
        "我",
        "想",
        "哪里",
        "如何",
        "还有",
        "当时",
        "现在",
        "之前",
        "记过",
        "整理",
        "对比",
        "过",
        "在哪",
        "哪里了",
    }
)


@dataclass(frozen=True, slots=True)
class PreparedQuery:
    """``search_text`` is what a backend receives. ``keywords`` are its words."""

    search_text: str
    keywords: tuple[str, ...]
    rewritten: bool
    segmenter: str = ""


def prepare_note_query(query: str) -> PreparedQuery:
    """Return one search string, its words, and whether the string changed."""

    if _BYPASS.search(query):
        whole = query.strip() or query
        return PreparedQuery(query, (whole,), False, "")
    ready = _already_keywords(query)
    if ready is not None:
        return PreparedQuery(query.strip(), ready, False, "")
    try:
        parts = _pieces(query)
    except ImportError:
        whole = query.strip() or query
        return PreparedQuery(query, (whole,), False, "missing")
    keywords = _cap(_merge(parts, query), query)
    if not keywords:
        whole = query.strip() or query
        return PreparedQuery(query, (whole,), False, "")
    search_text = " ".join(keywords)
    rewritten = search_text != query.strip()
    return PreparedQuery(search_text, tuple(keywords), rewritten, "")


def _already_keywords(query: str) -> tuple[str, ...] | None:
    text = query.strip()
    if not text or _SENTENCE.search(text):
        return None
    parts = text.split()
    if not 1 <= len(parts) <= MAX_KEYWORDS:
        return None
    if len(parts) == 1 and _cjk_count(parts[0]) >= 2:
        return None
    return tuple(parts)


def _pieces(text: str) -> list[str]:
    found: list[str] = []
    cursor = 0
    for match in _PROTECTED.finditer(text):
        if match.start() > cursor:
            found.extend(_cut(text[cursor : match.start()]))
        found.append(match.group())
        cursor = match.end()
    if cursor < len(text):
        found.extend(_cut(text[cursor:]))
    return found


def _cut(text: str) -> list[str]:
    if not text.strip():
        return []
    import jieba

    jieba.setLogLevel(20)
    return [token for token in jieba.lcut(text, cut_all=False) if token.strip()]


def _merge(parts: list[str], original: str) -> list[str]:
    compact = "".join(original.split())
    merged: list[str] = []
    buf = ""

    def flush() -> None:
        nonlocal buf
        if buf and not _drop_single(buf) and buf not in _STOPS:
            merged.append(buf)
        buf = ""

    for part in parts:
        if _is_break(part):
            flush()
            continue
        if _is_protected(part):
            flush()
            inner = part[1:-1] if part.startswith("《") and part.endswith("》") else part
            if inner and inner not in _STOPS:
                merged.append(inner)
            continue
        if not buf:
            buf = part
            continue
        if (buf + part) in compact:
            buf += part
        else:
            flush()
            buf = part
    flush()
    return merged


def _cap(words: list[str], original: str) -> list[str]:
    if len(words) <= MAX_KEYWORDS:
        return words
    books = set(re.findall(r"《([^》]+)》", original))
    ranked = sorted(
        range(len(words)),
        key=lambda index: (_score(words[index], books), -index),
        reverse=True,
    )
    chosen = sorted(ranked[:MAX_KEYWORDS])
    return [words[index] for index in chosen]


def _score(word: str, books: set[str]) -> tuple[int, int]:
    """Keep names and 4-character compounds ahead of a long glued run."""

    if word.isascii():
        base = 6
    elif word in books:
        base = 5
    else:
        base = 4 - max(0, len(word) - 4)
    if word[-1:] in "时在上里的过中":
        base -= 4
    return (base, len(word))


def _drop_single(token: str) -> bool:
    return len(token) == 1 and _cjk_count(token) == 1


def _is_break(token: str) -> bool:
    if not token or token.isspace() or token in _STOPS:
        return True
    return all(unicodedata.category(char).startswith("P") or char.isspace() for char in token)


def _is_protected(token: str) -> bool:
    return token.startswith("《") or bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]*", token))


def _cjk_count(text: str) -> int:
    return sum(1 for char in text if "\u4e00" <= char <= "\u9fff")


_log = logging.getLogger(__name__)
ENV = "MEMFW_NOTE_KEYWORDS"
_MODES = frozenset({"off", "shadow", "on"})
_REASONS = frozenset(
    {
        "note_keywords_shadow",
        "note_keywords_on",
        "note_keywords_missing",
        "note_keywords_shadow_error",
    }
)


@dataclass(frozen=True, slots=True)
class NoteQueryPlan:
    """What one note search should send. ``shadow_text`` is empty when no second search runs."""

    mode: str
    search_text: str
    shadow_text: str
    reason: str


def note_keyword_mode() -> str:
    """``off`` unless the environment names ``shadow`` or ``on``."""

    raw = os.environ.get(ENV, "off").strip().lower()
    return raw if raw in _MODES else "off"


def plan_note_query(query: str) -> NoteQueryPlan:
    """Plan one note query. ``off`` does not call :func:`prepare_note_query`."""

    selected = note_keyword_mode()
    if selected == "off":
        return NoteQueryPlan("off", query, "", "")
    prepared = prepare_note_query(query)
    if prepared.segmenter == "missing":
        return NoteQueryPlan(selected, query, "", "note_keywords_missing")
    if not prepared.rewritten:
        return NoteQueryPlan(selected, query, "", "")
    if selected == "shadow":
        return NoteQueryPlan("shadow", query, prepared.search_text, "note_keywords_shadow")
    return NoteQueryPlan("on", prepared.search_text, "", "note_keywords_on")


def record_note_keywords(
    reason: str,
    *,
    primary_hits: int | None = None,
    shadow_hits: int | None = None,
    elapsed_ms: int | None = None,
) -> None:
    """Log a fixed code. This function has no query parameter."""

    if reason not in _REASONS:
        return
    if primary_hits is None:
        _log.info("%s", reason)
        return
    _log.info(
        "%s primary_hits=%s shadow_hits=%s elapsed_ms=%s",
        reason,
        primary_hits,
        shadow_hits,
        elapsed_ms,
    )


class NoteKeywordProvider:
    """Run the plan around an inner provider. Used for ``qmd-notes`` only."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.name = getattr(inner, "name", "")

    def available(self) -> Any:
        return self._inner.available()

    def search(self, query: str, **kwargs: Any) -> Any:
        import time
        from dataclasses import replace

        plan = plan_note_query(query)
        sent = plan.search_text if plan.mode == "on" else query
        started = time.perf_counter()
        primary = self._inner.search(sent, **kwargs)
        if not plan.shadow_text:
            if plan.reason:
                record_note_keywords(plan.reason)
            return primary
        # The coordinator waits one budget for this whole call. A second
        # search only runs with the time still inside that budget, so a slow
        # first search cannot be discarded as a timeout.
        budget = kwargs.get("budget")
        limit_s = getattr(budget, "timeout_seconds", None)
        remaining = None if limit_s is None else float(limit_s) - (time.perf_counter() - started)
        if remaining is not None and remaining <= 0.05:
            record_note_keywords("note_keywords_shadow_error")
            return primary
        shadow_kwargs = dict(kwargs)
        if remaining is not None and budget is not None:
            shadow_kwargs["budget"] = replace(budget, timeout_seconds=remaining - 0.05)
        shadow_started = time.perf_counter()
        try:
            shadow = self._inner.search(plan.shadow_text, **shadow_kwargs)
        except Exception:
            record_note_keywords("note_keywords_shadow_error")
        else:
            record_note_keywords(
                "note_keywords_shadow",
                primary_hits=len(primary),
                shadow_hits=len(shadow),
                elapsed_ms=int((time.perf_counter() - shadow_started) * 1000),
            )
        return primary
