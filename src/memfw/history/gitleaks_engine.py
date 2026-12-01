"""Pure-Python gitleaks v8.30.1 rule engine (L1-projection, zero external binary calls).

Loads the normalized gitleaks v8.30.1 rule set from ``gitleaks_v8_30_1.json``,
deterministically translates Go RE2 expressions into Python ``re`` patterns
preserving capture group numbering, and evaluates keywords, regex matches,
``secretGroup`` extraction, Shannon entropy thresholds, path filters, and both
global and rule-level allowlists.

Findings never retain raw secret strings.
"""

from __future__ import annotations

import functools
import importlib.resources
import json
import math
import re
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

GITLEAKS_RULESET_PATH: Path = Path(__file__).with_name("gitleaks_v8_30_1.json")
DEFAULT_SCAN_TIMEOUT_SECONDS: Final[float] = 10.0


class GitleaksTimeoutError(TimeoutError):
    """Raised (fail-closed, zero secret echo) when a gitleaks scan exceeds its time budget."""


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise GitleaksTimeoutError("gitleaks scan exceeded timeout budget")


_NESTED_LAZY_WORD_PREFIX_RE = re.compile(
    r"^\[\\w\.-\]\{0,(\d+)\}\?\(\?([ims]+):\[\\w\.-\]\{0,(\d+)\}\?"
)

_POSIX_CLASSES: dict[str, str] = {
    "alnum": "0-9A-Za-z",
    "alpha": "A-Za-z",
    "ascii": r"\x00-\x7f",
    "blank": r"\t ",
    "cntrl": r"\x00-\x1f\x7f",
    "digit": "0-9",
    "graph": r"\x21-\x7e",
    "lower": "a-z",
    "print": r"\x20-\x7e",
    "punct": r"""!"#$%&'()*+,\-./:;<=>?@\[\\\]^_\x60{|}~""",
    "space": r"\t\n\x0b\x0c\r ",
    "upper": "A-Z",
    "word": "0-9A-Za-z_",
    "xdigit": "0-9A-Fa-f",
}

_INLINE_FLAG_DIR_RE = re.compile(r"\(\?([imsU-]+)\)")
_INLINE_FLAG_SCOPED_RE = re.compile(r"\(\?([imsU-]+):")
_SUPPORTED_PY_FLAGS = ("i", "m", "s")
_CURL_LAZY_PREFIX = r"\bcurl\b(?:.*?|.*?(?:[\r\n]{1,2}.*?){1,5})"
_CURL_GREEDY_PREFIX = r"\bcurl\b(?:.*|.*(?:[\r\n]{1,2}.*){1,5})"
_CURL_DISJOINT_LAZY_PREFIX = r"\bcurl\b(?:[^\n]*?|[^\n]*?(?:\n\n?[^\n]*?){1,5})"
_CURL_DISJOINT_GREEDY_PREFIX = r"\bcurl\b(?:[^\n]*|[^\n]*(?:\n\n?[^\n]*){1,5})"
_CURL_MAX_CR_IN_WINDOW = 12
_CURL_WORD_RE = re.compile(r"\bcurl\b", re.ASCII)
_CURL_HEADER_START_RE = re.compile(
    r"[ \t\n\r](?:-H|--header)(?:=|[ \t]{0,5})[\"']"
    r"(?i:authorization:|x-|api-?(?:key|token):|(?:key|token):)",
    re.ASCII,
)
_CURL_USER_START_RE = re.compile(
    r"[ \t\n\r](?:-u|--user)(?:=|[ \t]{0,5})(?=[\"']|[\w$@.-]+:)",
    re.ASCII,
)


def _apply_flag_spec(flags: Mapping[str, bool], flag_spec: str) -> dict[str, bool]:
    updated = dict(flags)
    enable = True
    for ch in flag_spec:
        if ch == "-":
            enable = False
        elif ch in _SUPPORTED_PY_FLAGS:
            updated[ch] = enable
    return updated


def _flag_diff_prefix(inherited: Mapping[str, bool], current: Mapping[str, bool]) -> str:
    on = "".join(flag for flag in _SUPPORTED_PY_FLAGS if current[flag] and not inherited[flag])
    off = "".join(flag for flag in _SUPPORTED_PY_FLAGS if inherited[flag] and not current[flag])
    if not on and not off:
        return ""
    return f"(?{on}{'-' + off if off else ''}:"


def translate_re2_to_python(pattern: str) -> str:
    """Translate a Go RE2 regex into a warning-free Python ``re`` pattern.

    Preserves capturing group indices for ``secretGroup``, converts POSIX
    character classes (such as ``[[:alnum:]]``), translates ``\\z`` and
    non-multiline ``$``/``^`` anchors to ``\\Z``/``\\A``, and converts
    mid-expression standalone inline flags (such as ``(?i)``) into scoped
    ``(?i:...)`` wrappers.
    """

    # Each frame: [inherited_flags, current_flags, wrapper_open]
    base_flags = {"i": False, "m": False, "s": False}
    stack: list[tuple[dict[str, bool], dict[str, bool], bool]] = [
        (dict(base_flags), dict(base_flags), False)
    ]
    out: list[str] = []
    i = 0
    length = len(pattern)
    in_class = False
    just_opened_class = False
    class_start = False

    def cur_flags() -> dict[str, bool]:
        return stack[-1][1]

    def close_wrap() -> None:
        inherited, current, wrap_open = stack[-1]
        if wrap_open:
            out.append(")")
            stack[-1] = (inherited, current, False)

    def open_wrap_if_needed() -> None:
        inherited, current, _wrap_open = stack[-1]
        prefix = _flag_diff_prefix(inherited, current)
        if prefix:
            out.append(prefix)
            stack[-1] = (inherited, current, True)

    while i < length:
        ch = pattern[i]
        if in_class:
            if ch == "\\" and i + 1 < length:
                out.append(pattern[i : i + 2])
                i += 2
                just_opened_class = False
                class_start = False
                continue
            if ch == "[" and i + 1 < length and pattern[i + 1] == ":":
                end_posix = pattern.find(":]", i + 2)
                if end_posix != -1:
                    posix_name = pattern[i + 2 : end_posix]
                    replacement = _POSIX_CLASSES.get(posix_name)
                    if replacement is not None:
                        out.append(replacement)
                        i = end_posix + 2
                        just_opened_class = False
                        class_start = False
                        continue
            if ch == "^" and just_opened_class:
                out.append("^")
                i += 1
                just_opened_class = False
                continue
            if ch == "]" and not class_start:
                out.append("]")
                in_class = False
                just_opened_class = False
                i += 1
                continue
            out.append(ch)
            just_opened_class = False
            class_start = False
            i += 1
            continue

        if ch == "\\":
            if i + 1 < length:
                nxt = pattern[i + 1]
                out.append(r"\Z" if nxt == "z" else pattern[i : i + 2])
                i += 2
            else:
                out.append(ch)
                i += 1
            continue

        if ch == "[":
            out.append("[")
            in_class = True
            just_opened_class = True
            class_start = True
            i += 1
            continue

        if ch == "^":
            out.append("^" if cur_flags()["m"] else r"\A")
            i += 1
            continue

        if ch == "$":
            out.append("$" if cur_flags()["m"] else r"\Z")
            i += 1
            continue

        if ch == "|":
            close_wrap()
            out.append("|")
            open_wrap_if_needed()
            i += 1
            continue

        if ch == ")":
            close_wrap()
            out.append(")")
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue

        if ch == "(":
            if i + 1 < length and pattern[i + 1] == "?":
                dir_match = _INLINE_FLAG_DIR_RE.match(pattern, i)
                if dir_match is not None:
                    flag_spec = dir_match.group(1)
                    new_flags = _apply_flag_spec(cur_flags(), flag_spec)
                    if len(stack) == 1 and not out and "-" not in flag_spec:
                        py_spec = "".join(c for c in flag_spec if c in _SUPPORTED_PY_FLAGS)
                        if py_spec:
                            out.append(f"(?{py_spec})")
                        stack[0] = (dict(new_flags), dict(new_flags), False)
                    elif new_flags != cur_flags():
                        close_wrap()
                        inherited, _old, _open = stack[-1]
                        stack[-1] = (inherited, new_flags, False)
                        open_wrap_if_needed()
                    i = dir_match.end()
                    continue

                scoped_match = _INLINE_FLAG_SCOPED_RE.match(pattern, i)
                if scoped_match is not None:
                    flag_spec = scoped_match.group(1)
                    head, _, tail = flag_spec.partition("-")
                    on = "".join(c for c in head if c in _SUPPORTED_PY_FLAGS)
                    off = "".join(c for c in tail if c in _SUPPORTED_PY_FLAGS)
                    new_flags = _apply_flag_spec(cur_flags(), flag_spec)
                    if on or off:
                        out.append(f"(?{on}{'-' + off if off else ''}:")
                    else:
                        out.append("(?:")
                    stack.append((dict(new_flags), dict(new_flags), False))
                    i = scoped_match.end()
                    continue

                if pattern.startswith("(?:", i):
                    out.append("(?:")
                    inherited = dict(cur_flags())
                    stack.append((inherited, dict(inherited), False))
                    i += 3
                    continue

                if pattern.startswith("(?P<", i):
                    gt = pattern.find(">", i + 4)
                    if gt != -1:
                        out.append(pattern[i : gt + 1])
                        inherited = dict(cur_flags())
                        stack.append((inherited, dict(inherited), False))
                        i = gt + 1
                        continue

            out.append("(")
            inherited = dict(cur_flags())
            stack.append((inherited, dict(inherited), False))
            i += 1
            continue

        out.append(ch)
        i += 1

    close_wrap()
    return "".join(out)


def compile_re2(pattern: str) -> re.Pattern[str]:
    """Compile a Go RE2 regex with ASCII character classes (``re.ASCII``)."""

    return re.compile(translate_re2_to_python(pattern), re.ASCII)


def shannon_entropy(data: str) -> float:
    """Compute Shannon entropy ``-sum(p_i * log2(p_i))`` matching gitleaks Go."""

    if not data:
        return 0.0
    length = len(data)
    counts = Counter(data)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


@dataclass(frozen=True, slots=True)
class GitleaksFinding:
    """Metadata-only finding from the gitleaks engine (never retains secret text)."""

    rule_id: str
    description: str
    start: int
    end: int
    secret_start: int
    secret_end: int
    entropy: float
    start_line: int = 1


def _compile_stopword_trie(stopwords: tuple[str, ...]) -> re.Pattern[str] | None:
    """Compile a prefix-minimal trie regex for fast ``any(sw in text ...)`` checks."""

    if len(stopwords) < 8 or any(not sw or len(sw) > 200 for sw in stopwords):
        return None

    terminal = object()
    root: dict[str, Any] = {}
    for word in sorted(set(stopwords)):
        node = root
        skip = False
        for idx, ch in enumerate(word):
            nxt = node.get(ch)
            if nxt is terminal:
                skip = True
                break
            if idx == len(word) - 1:
                node[ch] = terminal
                skip = True
                break
            if nxt is None:
                nxt = {}
                node[ch] = nxt
            node = nxt
        if skip:
            continue

    def _serialize(node: dict[str, Any]) -> str:
        word_leaves: list[str] = []
        branches: list[str] = []
        for ch in sorted(node):
            sub = node[ch]
            if sub is terminal:
                if ch.isascii() and (ch.isalnum() or ch == "_"):
                    word_leaves.append(ch)
                else:
                    branches.append(re.escape(ch))
            else:
                branches.append(re.escape(ch) + _serialize(sub))
        if len(word_leaves) >= 2:
            branches.insert(0, "[" + "".join(word_leaves) + "]")
        elif len(word_leaves) == 1:
            branches.insert(0, word_leaves[0])
        if len(branches) == 1:
            return branches[0]
        return "(?:" + "|".join(branches) + ")"

    if not root:
        return None
    return re.compile(_serialize(root), re.ASCII)


@dataclass(frozen=True, slots=True)
class CompiledAllowlist:
    """Compiled allowlist rule for global or per-rule filtering."""

    description: str
    paths: tuple[re.Pattern[str], ...]
    regexes: tuple[re.Pattern[str], ...]
    stopwords: tuple[str, ...]
    regex_target: Literal["secret", "match", "line"]
    condition: Literal["OR", "AND"]
    stopword_regex: re.Pattern[str] | None = None

    def __post_init__(self) -> None:
        if self.stopword_regex is None and len(self.stopwords) >= 8:
            object.__setattr__(self, "stopword_regex", _compile_stopword_trie(self.stopwords))

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CompiledAllowlist:
        raw_target = str(raw.get("regexTarget") or "secret").strip().lower()
        if raw_target not in {"secret", "match", "line"}:
            raise ValueError(f"unsupported allowlist regexTarget: {raw_target!r}")
        regex_target: Literal["secret", "match", "line"] = raw_target  # type: ignore[assignment]

        raw_condition = str(raw.get("condition") or "OR").strip().upper()
        if raw_condition not in {"OR", "AND"}:
            raise ValueError(f"unsupported allowlist condition: {raw_condition!r}")
        condition: Literal["OR", "AND"] = raw_condition  # type: ignore[assignment]

        stopwords = tuple(str(sw).lower() for sw in raw.get("stopwords", ()) if str(sw))
        return cls(
            description=str(raw.get("description") or ""),
            paths=tuple(compile_re2(str(p)) for p in raw.get("paths", ())),
            regexes=tuple(compile_re2(str(rx)) for rx in raw.get("regexes", ())),
            stopwords=stopwords,
            regex_target=regex_target,
            condition=condition,
            stopword_regex=_compile_stopword_trie(stopwords),
        )

    @property
    def is_empty(self) -> bool:
        return not (self.paths or self.regexes or self.stopwords)

    def matches_path_only(self, norm_path: str | None) -> bool:
        if norm_path is None or not self.paths:
            return False
        if self.condition == "AND" and (self.regexes or self.stopwords):
            return False
        return any(pattern.search(norm_path) is not None for pattern in self.paths)

    def _matches_paths(self, norm_path: str | None) -> bool:
        return norm_path is not None and any(
            pattern.search(norm_path) is not None for pattern in self.paths
        )

    def _matches_stopwords(self, secret_lower: str) -> bool:
        if self.stopword_regex is not None:
            return self.stopword_regex.search(secret_lower) is not None
        return any(sw in secret_lower for sw in self.stopwords)

    def _matches_regexes(
        self,
        *,
        secret: str,
        matched: str,
        line: str,
        text: str | None,
        line_span: tuple[int, int] | None,
        line_regex_cache: dict[tuple[int, int, int], bool] | None,
    ) -> bool:
        if self.regex_target == "match":
            return any(pattern.search(matched) is not None for pattern in self.regexes)
        if self.regex_target == "line":
            if text is not None and line_span is not None:
                if line_regex_cache is not None:
                    cache_key = (id(self), line_span[0], line_span[1])
                    cached = line_regex_cache.get(cache_key)
                    if cached is not None:
                        return cached
                target = text[line_span[0] : line_span[1]]
                hit = any(pattern.search(target) is not None for pattern in self.regexes)
                if line_regex_cache is not None:
                    line_regex_cache[(id(self), line_span[0], line_span[1])] = hit
                return hit
            return any(pattern.search(line) is not None for pattern in self.regexes)
        return any(pattern.search(secret) is not None for pattern in self.regexes)

    def matches_finding(
        self,
        *,
        secret: str,
        secret_lower: str,
        matched: str,
        line: str = "",
        norm_path: str | None,
        text: str | None = None,
        line_span: tuple[int, int] | None = None,
        line_regex_cache: dict[tuple[int, int, int], bool] | None = None,
    ) -> bool:
        if self.is_empty:
            return False

        is_and = self.condition == "AND"
        has_check = False

        if self.paths:
            has_check = True
            path_hit = self._matches_paths(norm_path)
            if is_and and not path_hit:
                return False
            if not is_and and path_hit:
                return True

        if self.stopwords:
            has_check = True
            stopword_hit = self._matches_stopwords(secret_lower)
            if is_and and not stopword_hit:
                return False
            if not is_and and stopword_hit:
                return True

        if self.regexes:
            has_check = True
            regex_hit = self._matches_regexes(
                secret=secret,
                matched=matched,
                line=line,
                text=text,
                line_span=line_span,
                line_regex_cache=line_regex_cache,
            )
            if is_and and not regex_hit:
                return False
            if not is_and and regex_hit:
                return True

        return is_and and has_check


class _NewlineBreakIndex:
    """Prefix-sum index over maximal ``\\n`` runs for O(log k) bridge break queries."""

    __slots__ = ("_prefix", "_run_ends", "_run_starts")

    def __init__(self, text: str) -> None:
        run_starts: list[int] = []
        run_ends: list[int] = []
        prefix: list[int] = [0]
        pos = text.find("\n")
        text_len = len(text)
        while pos != -1:
            end = pos + 1
            while end < text_len and text[end] == "\n":
                end += 1
            run_starts.append(pos)
            run_ends.append(end)
            prefix.append(prefix[-1] + ((end - pos + 1) // 2))
            pos = text.find("\n", end)
        self._run_starts = run_starts
        self._run_ends = run_ends
        self._prefix = prefix

    def count(self, start: int, end: int) -> int:
        if not self._run_starts or start >= end:
            return 0
        idx_a = bisect_left(self._run_starts, start)
        head_breaks = 0
        if idx_a > 0 and self._run_ends[idx_a - 1] > start:
            prev_end = self._run_ends[idx_a - 1]
            if prev_end >= end:
                return (end - start + 1) // 2
            head_breaks = (prev_end - start + 1) // 2
        idx_b = bisect_left(self._run_starts, end)
        if idx_b <= idx_a:
            return head_breaks
        last = idx_b - 1
        if self._run_ends[last] > end:
            partial = (end - self._run_starts[last] + 1) // 2
            return head_breaks + (self._prefix[last] - self._prefix[idx_a]) + partial
        return head_breaks + (self._prefix[idx_b] - self._prefix[idx_a])


def _cr_offsets(text: str, start: int) -> list[int]:
    offsets: list[int] = []
    pos = text.find("\r", start)
    while pos != -1:
        offsets.append(pos)
        pos = text.find("\r", pos + 1)
    return offsets


def _iter_curl_prefiltered_matches(
    text: str,
    full_regex: re.Pattern[str],
    flag_regex: re.Pattern[str],
    tail_regex: re.Pattern[str],
    disjoint_regex: re.Pattern[str],
    *,
    deadline: float | None = None,
) -> Iterator[re.Match[str]]:
    curl_starts = [match.start() for match in _CURL_WORD_RE.finditer(text)]
    if not curl_starts:
        return

    # Scan short flag-header prefixes in linear time, then validate each candidate with
    # tail_regex.match so neither nested multi-line quoted flags are skipped nor malformed
    # prefixes (e.g. `-H "Authorization: no"`) reach the {1,5} bridge regex.
    tail_starts: list[int] = []
    cum_max_ends: list[int] = []
    cur_max_end = 0
    for pm in flag_regex.finditer(text, curl_starts[0] + 4):
        _check_deadline(deadline)
        t_match = tail_regex.match(text, pm.start())
        if t_match is not None:
            tail_starts.append(t_match.start())
            if t_match.end() > cur_max_end:
                cur_max_end = t_match.end()
            cum_max_ends.append(cur_max_end)

    if not tail_starts:
        return

    breaks = _NewlineBreakIndex(text)
    cr_offsets = _cr_offsets(text, curl_starts[0] + 4) if "\r" in text else []
    prev_end = 0
    prev_last_ti = 0
    ci = 0
    text_len = len(text)
    num_curls = len(curl_starts)
    num_tails = len(tail_starts)

    while ci < num_curls:
        _check_deadline(deadline)
        c_start = curl_starts[ci]
        if c_start < prev_end:
            ci = bisect_left(curl_starts, prev_end, lo=ci + 1)
            continue

        ti = bisect_left(tail_starts, c_start + 4)
        if ti >= num_tails:
            break
        if breaks.count(c_start + 4, tail_starts[ti]) > 5:
            ci += 1
            continue

        last_ti = max(ti, prev_last_ti)
        while last_ti + 1 < num_tails and breaks.count(c_start + 4, tail_starts[last_ti + 1]) <= 5:
            last_ti += 1
        prev_last_ti = last_ti

        win_end = cum_max_ends[last_ti]
        endpos = win_end if win_end == text_len else min(text_len, win_end + 1)
        if cr_offsets:
            cr_count = bisect_left(cr_offsets, endpos) - bisect_left(cr_offsets, c_start + 4)
        else:
            cr_count = 0
        rx = full_regex if cr_count <= _CURL_MAX_CR_IN_WINDOW else disjoint_regex

        match = rx.match(text, c_start, endpos)
        if match is not None:
            yield match
            prev_end = match.end()
            ci = bisect_left(curl_starts, prev_end, lo=ci + 1)
            continue

        next_nl = text.find("\n", c_start + 4)
        next_cr = text.find("\r", c_start + 4)
        if next_nl == -1:
            next_brk = next_cr
        elif next_cr == -1:
            next_brk = next_nl
        else:
            next_brk = min(next_nl, next_cr)
        if next_brk == -1:
            break
        ci = bisect_left(curl_starts, next_brk + 1, lo=ci + 1)


def _iter_keyword_windowed_matches(
    text: str,
    lower_text: str,
    regex: re.Pattern[str],
    keywords: tuple[str, ...],
    *,
    pre_window: int,
    post_window: int,
    deadline: float | None = None,
) -> Iterator[re.Match[str]]:
    text_len = len(text)
    if text_len == 0 or not keywords:
        return
    raw_spans: list[tuple[int, int]] = []
    for kw in keywords:
        kw_len = len(kw)
        pos = lower_text.find(kw)
        while pos != -1:
            _check_deadline(deadline)
            raw_spans.append(
                (max(0, pos - pre_window), min(text_len, pos + kw_len + post_window))
            )
            pos = lower_text.find(kw, pos + max(1, kw_len))
    if not raw_spans:
        return
    raw_spans.sort()
    merged: list[tuple[int, int]] = []
    cur_start, cur_end = raw_spans[0]
    for start, end in raw_spans[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            merged.append((cur_start, cur_end))
            cur_start, cur_end = start, end
    merged.append((cur_start, cur_end))

    chunk_size = 32_768
    overlap = min(chunk_size // 2, pre_window + post_window + 64)
    stride = max(1, chunk_size - overlap)
    last_yielded_end = -1
    for win_start, win_end in merged:
        sub_start = win_start
        while sub_start < win_end:
            sub_end = min(win_end, sub_start + chunk_size)
            _check_deadline(deadline)
            for match in regex.finditer(text, sub_start, sub_end):
                _check_deadline(deadline)
                if match.end() == sub_end and sub_end < text_len:
                    # Re-validate on unbounded tail so artificial sub_end cannot trigger `$`/`\Z`.
                    full_match = regex.match(text, match.start())
                    if full_match is None:
                        continue
                    match = full_match
                if match.start() < last_yielded_end:
                    continue
                last_yielded_end = match.end()
                yield match
            if sub_end >= win_end:
                break
            sub_start += stride


@dataclass(frozen=True, slots=True)
class CompiledRule:
    """One compiled gitleaks detection rule."""

    rule_id: str
    description: str
    regex: re.Pattern[str] | None
    path: re.Pattern[str] | None
    secret_group: int | None
    entropy: float | None
    keywords: tuple[str, ...]
    allowlists: tuple[CompiledAllowlist, ...]
    curl_flag_regex: re.Pattern[str] | None = None
    curl_tail_regex: re.Pattern[str] | None = None
    curl_disjoint_regex: re.Pattern[str] | None = None
    keyword_window_pre: int | None = None
    keyword_window_post: int | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CompiledRule:
        raw_regex = raw.get("regex")
        raw_path = raw.get("path")
        raw_sg = raw.get("secretGroup")
        raw_entropy = raw.get("entropy")
        keywords = tuple(str(kw).lower() for kw in raw.get("keywords", ()) if str(kw))
        allowlists = tuple(CompiledAllowlist.from_dict(al) for al in raw.get("allowlists", ()))
        curl_flag_regex: re.Pattern[str] | None = None
        curl_tail_regex: re.Pattern[str] | None = None
        curl_disjoint_regex: re.Pattern[str] | None = None
        keyword_window_pre: int | None = None
        keyword_window_post: int | None = None
        compiled_raw_str: str | None = str(raw_regex) if raw_regex else None
        if compiled_raw_str is not None:
            nested_match = _NESTED_LAZY_WORD_PREFIX_RE.match(compiled_raw_str)
            if nested_match is not None:
                total_bound = int(nested_match.group(1)) + int(nested_match.group(3))
                flags = nested_match.group(2)
                compiled_raw_str = (
                    f"(?{flags}:[\\w.-]{{0,{total_bound}}}?"
                    + compiled_raw_str[nested_match.end() :]
                )
                if keywords:
                    keyword_window_pre = total_bound + 32
                    keyword_window_post = 256
            if compiled_raw_str.startswith(_CURL_LAZY_PREFIX):
                curl_flag_regex = _CURL_HEADER_START_RE
                curl_tail_regex = compile_re2(compiled_raw_str[len(_CURL_LAZY_PREFIX) :])
                curl_disjoint_regex = compile_re2(
                    _CURL_DISJOINT_LAZY_PREFIX + compiled_raw_str[len(_CURL_LAZY_PREFIX) :]
                )
            elif compiled_raw_str.startswith(_CURL_GREEDY_PREFIX):
                curl_flag_regex = _CURL_USER_START_RE
                curl_tail_regex = compile_re2(compiled_raw_str[len(_CURL_GREEDY_PREFIX) :])
                curl_disjoint_regex = compile_re2(
                    _CURL_DISJOINT_GREEDY_PREFIX + compiled_raw_str[len(_CURL_GREEDY_PREFIX) :]
                )
        return cls(
            rule_id=str(raw["id"]),
            description=str(raw.get("description") or ""),
            regex=compile_re2(compiled_raw_str) if compiled_raw_str else None,
            path=compile_re2(str(raw_path)) if raw_path else None,
            secret_group=int(raw_sg) if raw_sg is not None else None,
            entropy=float(raw_entropy) if raw_entropy is not None else None,
            keywords=keywords,
            allowlists=allowlists,
            curl_flag_regex=curl_flag_regex,
            curl_tail_regex=curl_tail_regex,
            curl_disjoint_regex=curl_disjoint_regex,
            keyword_window_pre=keyword_window_pre,
            keyword_window_post=keyword_window_post,
        )

    def iter_matches(
        self,
        text: str,
        *,
        lower_text: str | None = None,
        deadline: float | None = None,
    ) -> Iterator[re.Match[str]]:
        assert self.regex is not None
        if (
            self.curl_flag_regex is not None
            and self.curl_tail_regex is not None
            and self.curl_disjoint_regex is not None
        ):
            return _iter_curl_prefiltered_matches(
                text,
                self.regex,
                self.curl_flag_regex,
                self.curl_tail_regex,
                self.curl_disjoint_regex,
                deadline=deadline,
            )
        if (
            self.keyword_window_pre is not None
            and self.keyword_window_post is not None
            and self.keywords
            and lower_text is not None
        ):
            return _iter_keyword_windowed_matches(
                text,
                lower_text,
                self.regex,
                self.keywords,
                pre_window=self.keyword_window_pre,
                post_window=self.keyword_window_post,
                deadline=deadline,
            )
        return self.regex.finditer(text)


def _extract_secret_span(match: re.Match[str], secret_group: int | None) -> tuple[int, int]:
    if secret_group is not None and secret_group > 0:
        if secret_group <= match.re.groups and match.group(secret_group) is not None:
            return match.span(secret_group)
        return match.span(0)
    if match.re.groups == 0:
        return match.span(0)
    for idx in range(1, match.re.groups + 1):
        if match.group(idx) is not None:
            return match.span(idx)
    return match.span(0)


def _line_span_and_start_line(
    text_len: int,
    nl_offsets: list[int],
    start: int,
    end: int,
) -> tuple[tuple[int, int], int]:
    idx = bisect_left(nl_offsets, start)
    start_line = idx + 1
    line_start = 0 if idx == 0 else nl_offsets[idx - 1] + 1
    search_from = max(start, end - 1)
    end_idx = idx if search_from == start else bisect_left(nl_offsets, search_from, lo=idx)
    line_end = text_len if end_idx == len(nl_offsets) else nl_offsets[end_idx]
    return (line_start, line_end), start_line


def _newline_offsets(text: str) -> list[int]:
    offsets: list[int] = []
    pos = text.find("\n")
    while pos != -1:
        offsets.append(pos)
        pos = text.find("\n", pos + 1)
    return offsets


class _LineSuppressionIndex:
    """Exact substring-containment index for generic-api-key suppression on a line."""

    __slots__ = ("_exact", "_gram4", "_index_built", "_memo", "_rare_other", "_short")

    def __init__(self, items: list[tuple[GitleaksFinding, str]]) -> None:
        self._exact: set[str] = {secret for _, secret in items if secret}
        self._memo: dict[str, bool] = {}
        self._index_built = False
        self._short: tuple[str, ...] = ()
        self._gram4: dict[str, list[str]] = {}
        self._rare_other: dict[str, list[str]] = {}

    def _build_indexes(self) -> None:
        short: list[str] = []
        long_items: list[str] = []
        gram4: dict[str, list[str]] = defaultdict(list)
        for other in self._exact:
            if len(other) < 4:
                short.append(other)
                continue
            long_items.append(other)
            seen_q: set[str] = set()
            for idx in range(len(other) - 3):
                qgram = other[idx : idx + 4]
                if qgram not in seen_q:
                    seen_q.add(qgram)
                    gram4[qgram].append(other)
        rare_other: dict[str, list[str]] = defaultdict(list)
        for other in long_items:
            best_q = min(
                (other[idx : idx + 4] for idx in range(len(other) - 3)),
                key=lambda qgram: len(gram4[qgram]),
            )
            rare_other[best_q].append(other)
        self._short = tuple(short)
        self._gram4 = dict(gram4)
        self._rare_other = dict(rare_other)
        self._index_built = True

    def _matches_substring(self, secret: str) -> bool:
        if len(self._exact) <= 64:
            return any(secret in other or other in secret for other in self._exact)
        if not self._index_built:
            self._build_indexes()
        if self._short and any(other in secret for other in self._short):
            return True
        secret_len = len(secret)
        if secret_len < 4:
            return any(secret in other for other in self._exact)

        # Direction B: secret in other (query rarest 4-gram of secret).
        gram4 = self._gram4
        best_bucket: list[str] | None = None
        best_len = 1 << 60
        for idx in range(secret_len - 3):
            bucket = gram4.get(secret[idx : idx + 4])
            if not bucket:
                best_bucket = None
                break
            blen = len(bucket)
            if blen < best_len:
                best_len = blen
                best_bucket = bucket
                if blen == 1:
                    break
        if best_bucket is not None and any(secret in other for other in best_bucket):
            return True

        # Direction A: other in secret (each long other lives under its single rarest 4-gram).
        rare_other = self._rare_other
        if rare_other:
            checked_q: set[str] = set()
            for idx in range(secret_len - 3):
                qgram = secret[idx : idx + 4]
                if qgram in checked_q:
                    continue
                checked_q.add(qgram)
                bucket_a = rare_other.get(qgram)
                if bucket_a and any(other in secret for other in bucket_a):
                    return True
        return False

    def suppresses(self, finding: GitleaksFinding, secret: str) -> bool:
        del finding
        if not secret or not self._exact:
            return False
        if secret in self._exact:
            return True
        cached = self._memo.get(secret)
        if cached is not None:
            return cached
        matched = self._matches_substring(secret)
        self._memo[secret] = matched
        return matched


class GitleaksEngine:
    """Deterministic pure-Python gitleaks rule engine."""

    def __init__(
        self,
        *,
        source_version: str,
        license_name: str,
        source_toml_sha256: str,
        global_allowlist: CompiledAllowlist,
        rules: tuple[CompiledRule, ...],
    ) -> None:
        self.source_version = source_version
        self.license = license_name
        self.source_toml_sha256 = source_toml_sha256
        self.global_allowlist = global_allowlist
        self.rules = rules

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> GitleaksEngine:
        raw_allowlist = payload.get("allowlist") or {}
        global_allowlist = CompiledAllowlist.from_dict(raw_allowlist)
        rules = tuple(CompiledRule.from_dict(item) for item in payload.get("rules", ()))
        return cls(
            source_version=str(payload.get("source_version") or ""),
            license_name=str(payload.get("license") or ""),
            source_toml_sha256=str(payload.get("source_toml_sha256") or ""),
            global_allowlist=global_allowlist,
            rules=rules,
        )

    @classmethod
    def from_json_file(cls, path: Path = GITLEAKS_RULESET_PATH) -> GitleaksEngine:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("gitleaks ruleset JSON must be an object")
        return cls.from_dict(payload)

    def scan_text(
        self,
        text: str,
        *,
        path: str | None = None,
        timeout_seconds: float | None = DEFAULT_SCAN_TIMEOUT_SECONDS,
    ) -> list[GitleaksFinding]:
        """Scan ``text`` (and optional file ``path``) and return metadata-only findings.

        Fails closed with :class:`GitleaksTimeoutError` if ``timeout_seconds`` expires.
        Never pass untrusted attachment filenames as ``path`` when scanning conversation text
        (path allowlists like ``*.png`` or ``node_modules/`` intentionally skip scanning).
        """

        if timeout_seconds is not None:
            if timeout_seconds <= 0:
                raise GitleaksTimeoutError("gitleaks scan exceeded timeout budget")
            deadline: float | None = time.monotonic() + timeout_seconds
        else:
            deadline = None

        norm_path = path.replace("\\", "/") if path is not None else None
        if self.global_allowlist.matches_path_only(norm_path):
            _check_deadline(deadline)
            return []

        lower_text = text.lower()
        text_len = len(text)
        nl_offsets: list[int] | None = None
        line_regex_cache: dict[tuple[int, int, int], bool] = {}
        global_needs_line = self.global_allowlist.regex_target == "line" and bool(
            self.global_allowlist.regexes
        )
        candidates: list[tuple[GitleaksFinding, str]] = []

        for rule in self.rules:
            _check_deadline(deadline)
            if rule.path is not None:
                if norm_path is None or rule.path.search(norm_path) is None:
                    continue
            if rule.regex is None:
                if any(al.matches_path_only(norm_path) for al in rule.allowlists):
                    continue
                candidates.append(
                    (
                        GitleaksFinding(
                            rule_id=rule.rule_id,
                            description=rule.description,
                            start=0,
                            end=0,
                            secret_start=0,
                            secret_end=0,
                            entropy=0.0,
                            start_line=1,
                        ),
                        "",
                    )
                )
                continue

            if rule.keywords and not any(kw in lower_text for kw in rule.keywords):
                continue

            needs_line = global_needs_line or any(
                al.regex_target == "line" and bool(al.regexes) for al in rule.allowlists
            )
            for match in rule.iter_matches(text, lower_text=lower_text, deadline=deadline):
                _check_deadline(deadline)
                secret_start, secret_end = _extract_secret_span(match, rule.secret_group)
                secret = text[secret_start:secret_end]
                entropy = shannon_entropy(secret)
                if rule.entropy is not None and rule.entropy > 0.0:
                    if not (entropy > rule.entropy):
                        continue

                matched = text[match.start() : match.end()]
                secret_lower = secret.lower()
                line_span: tuple[int, int] | None = None
                start_line: int | None = None
                if needs_line:
                    if nl_offsets is None:
                        nl_offsets = _newline_offsets(text)
                    line_span, start_line = _line_span_and_start_line(
                        text_len, nl_offsets, match.start(), match.end()
                    )

                if self.global_allowlist.matches_finding(
                    secret=secret,
                    secret_lower=secret_lower,
                    matched=matched,
                    norm_path=norm_path,
                    text=text,
                    line_span=line_span,
                    line_regex_cache=line_regex_cache,
                ):
                    continue

                if any(
                    al.matches_finding(
                        secret=secret,
                        secret_lower=secret_lower,
                        matched=matched,
                        norm_path=norm_path,
                        text=text,
                        line_span=line_span,
                        line_regex_cache=line_regex_cache,
                    )
                    for al in rule.allowlists
                ):
                    continue

                if start_line is None:
                    if nl_offsets is None:
                        nl_offsets = _newline_offsets(text)
                    start_line = bisect_left(nl_offsets, match.start()) + 1
                candidates.append(
                    (
                        GitleaksFinding(
                            rule_id=rule.rule_id,
                            description=rule.description,
                            start=match.start(),
                            end=match.end(),
                            secret_start=secret_start,
                            secret_end=secret_end,
                            entropy=entropy,
                            start_line=start_line,
                        ),
                        secret,
                    )
                )

        _check_deadline(deadline)
        if not candidates:
            return []

        # Match gitleaks detect.go suppression: generic-api-key on the same start line as a
        # specific rule whose secret overlaps by containment is suppressed in favor of the
        # specific rule.
        has_generic = any(
            finding.rule_id == "generic-api-key" and secret for finding, secret in candidates
        )
        if not has_generic:
            findings = [finding for finding, _ in candidates]
        else:
            non_generic_by_line: dict[int, list[tuple[GitleaksFinding, str]]] = defaultdict(list)
            for finding, secret in candidates:
                if finding.rule_id != "generic-api-key" and secret:
                    non_generic_by_line[finding.start_line].append((finding, secret))
            suppression_by_line: dict[int, _LineSuppressionIndex] = {}
            findings = []
            for finding, secret in candidates:
                _check_deadline(deadline)
                if finding.rule_id == "generic-api-key" and secret:
                    line_items = non_generic_by_line.get(finding.start_line)
                    if line_items:
                        index = suppression_by_line.get(finding.start_line)
                        if index is None:
                            index = _LineSuppressionIndex(line_items)
                            suppression_by_line[finding.start_line] = index
                        if index.suppresses(finding, secret):
                            continue
                findings.append(finding)

        findings.sort(key=lambda item: (item.start, item.end, item.rule_id))
        return findings

    def scan_rule_ids(
        self,
        text: str,
        *,
        path: str | None = None,
        timeout_seconds: float | None = DEFAULT_SCAN_TIMEOUT_SECONDS,
    ) -> list[str]:
        """Return unique matching rule IDs in deterministic first-seen order."""

        seen: set[str] = set()
        rule_ids: list[str] = []
        for finding in self.scan_text(text, path=path, timeout_seconds=timeout_seconds):
            if finding.rule_id not in seen:
                seen.add(finding.rule_id)
                rule_ids.append(finding.rule_id)
        return rule_ids


@functools.lru_cache(maxsize=1)
def load_default_engine() -> GitleaksEngine:
    """Load and cache the default gitleaks v8.30.1 engine."""

    if GITLEAKS_RULESET_PATH.is_file():
        return GitleaksEngine.from_json_file(GITLEAKS_RULESET_PATH)
    if __package__:
        raw = (
            importlib.resources.files(__package__)
            .joinpath(GITLEAKS_RULESET_PATH.name)
            .read_text(encoding="utf-8")
        )
        payload = json.loads(raw)
        if not isinstance(payload, Mapping):
            raise ValueError("gitleaks ruleset JSON must be an object")
        return GitleaksEngine.from_dict(payload)
    return GitleaksEngine.from_json_file(GITLEAKS_RULESET_PATH)


def scan_text(
    text: str,
    *,
    path: str | None = None,
    timeout_seconds: float | None = DEFAULT_SCAN_TIMEOUT_SECONDS,
) -> list[GitleaksFinding]:
    """Scan ``text`` using the default gitleaks v8.30.1 engine."""

    return load_default_engine().scan_text(text, path=path, timeout_seconds=timeout_seconds)


def scan_rule_ids(
    text: str,
    *,
    path: str | None = None,
    timeout_seconds: float | None = DEFAULT_SCAN_TIMEOUT_SECONDS,
) -> list[str]:
    """Return unique gitleaks rule IDs matching ``text``."""

    return load_default_engine().scan_rule_ids(text, path=path, timeout_seconds=timeout_seconds)
