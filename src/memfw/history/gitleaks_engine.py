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
import json
import math
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

GITLEAKS_RULESET_PATH: Path = Path(__file__).with_name("gitleaks_v8_30_1.json")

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
_CURL_WORD_RE = re.compile(r"\bcurl\b", re.ASCII)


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


@dataclass(frozen=True, slots=True)
class CompiledAllowlist:
    """Compiled allowlist rule for global or per-rule filtering."""

    description: str
    paths: tuple[re.Pattern[str], ...]
    regexes: tuple[re.Pattern[str], ...]
    stopwords: tuple[str, ...]
    regex_target: Literal["secret", "match", "line"]
    condition: Literal["OR", "AND"]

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

        return cls(
            description=str(raw.get("description") or ""),
            paths=tuple(compile_re2(str(p)) for p in raw.get("paths", ())),
            regexes=tuple(compile_re2(str(rx)) for rx in raw.get("regexes", ())),
            stopwords=tuple(str(sw).lower() for sw in raw.get("stopwords", ()) if str(sw)),
            regex_target=regex_target,
            condition=condition,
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

    def matches_finding(
        self,
        *,
        secret: str,
        secret_lower: str,
        matched: str,
        line: str,
        norm_path: str | None,
    ) -> bool:
        if self.is_empty:
            return False

        checks: list[bool] = []
        if self.paths:
            path_hit = norm_path is not None and any(
                pattern.search(norm_path) is not None for pattern in self.paths
            )
            checks.append(path_hit)
        if self.regexes:
            if self.regex_target == "match":
                target = matched
            elif self.regex_target == "line":
                target = line
            else:
                target = secret
            regex_hit = any(pattern.search(target) is not None for pattern in self.regexes)
            checks.append(regex_hit)
        if self.stopwords:
            stopword_hit = any(sw in secret_lower for sw in self.stopwords)
            checks.append(stopword_hit)

        if not checks:
            return False
        return all(checks) if self.condition == "AND" else any(checks)


class _CurlCombinedMatch:
    """Linear-time match wrapper combining ``\\bcurl\\b`` start with tail captures."""

    __slots__ = ("_start", "_tail")

    def __init__(self, start: int, tail: re.Match[str]) -> None:
        self._start = start
        self._tail = tail

    @property
    def re(self) -> re.Pattern[str]:
        return self._tail.re

    def start(self, group: int = 0, /) -> int:
        return self._start if group == 0 else self._tail.start(group)

    def end(self, group: int = 0, /) -> int:
        return self._tail.end() if group == 0 else self._tail.end(group)

    def span(self, group: int = 0, /) -> tuple[int, int]:
        return (self._start, self._tail.end()) if group == 0 else self._tail.span(group)

    def group(self, group: int = 0, /) -> str | None:
        if group == 0:
            return self._tail.string[self._start : self._tail.end()]
        return self._tail.group(group)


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


def _iter_curl_windowed_matches(
    text: str, tail_regex: re.Pattern[str], *, greedy: bool
) -> Iterator[_CurlCombinedMatch]:
    curl_starts = [match.start() for match in _CURL_WORD_RE.finditer(text)]
    if not curl_starts:
        return

    breaks = _NewlineBreakIndex(text)
    text_len = len(text)
    num_curls = len(curl_starts)
    curl_idx = 0
    prev_end = 0

    def next_reachable_curl(t_start: int) -> int | None:
        nonlocal curl_idx
        while curl_idx < num_curls and curl_starts[curl_idx] < prev_end:
            curl_idx += 1
        while curl_idx < num_curls:
            c_start = curl_starts[curl_idx]
            if c_start + 4 > t_start:
                return None
            if breaks.count(c_start + 4, t_start) <= 5:
                return c_start
            # t_start only increases, so a curl >5 breaks behind can never reach any later match.
            curl_idx += 1
        return None

    if not greedy:
        pos = curl_starts[0] + 4
        while pos < text_len and curl_idx < num_curls:
            if pos < curl_starts[curl_idx] + 4:
                pos = curl_starts[curl_idx] + 4
                if pos >= text_len:
                    break
            t_match = tail_regex.search(text, pos)
            if t_match is None:
                break
            next_pos = t_match.end()
            if next_pos > t_match.start() and text[next_pos - 1] in " \t\n\r":
                next_pos -= 1
            pos = max(pos + 1, next_pos)

            if t_match.start() < prev_end:
                continue
            c_start = next_reachable_curl(t_match.start())
            if c_start is None:
                continue
            yield _CurlCombinedMatch(c_start, t_match)
            prev_end = t_match.end()
        return

    tail_matches: list[re.Match[str]] = []
    pos = curl_starts[0] + 4
    while pos < text_len:
        t_match = tail_regex.search(text, pos)
        if t_match is None:
            break
        tail_matches.append(t_match)
        next_pos = t_match.end()
        if next_pos > t_match.start() and text[next_pos - 1] in " \t\n\r":
            next_pos -= 1
        pos = max(pos + 1, next_pos)

    if not tail_matches:
        return

    tail_starts = [m.start() for m in tail_matches]
    idx = 0
    total = len(tail_matches)
    while idx < total and curl_idx < num_curls:
        t_match = tail_matches[idx]
        if t_match.start() < prev_end:
            idx += 1
            continue
        c_start = next_reachable_curl(t_match.start())
        if c_start is None:
            if curl_idx < num_curls:
                jump = bisect_left(tail_starts, curl_starts[curl_idx] + 4, idx + 1)
                idx = jump
                continue
            break
        best_j = idx
        while best_j + 1 < total and breaks.count(
            c_start + 4, tail_matches[best_j + 1].start()
        ) <= 5:
            best_j += 1
        chosen = tail_matches[best_j]
        yield _CurlCombinedMatch(c_start, chosen)
        prev_end = chosen.end()
        idx = best_j + 1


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
    curl_tail_regex: re.Pattern[str] | None = None
    curl_greedy: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CompiledRule:
        raw_regex = raw.get("regex")
        raw_path = raw.get("path")
        raw_sg = raw.get("secretGroup")
        raw_entropy = raw.get("entropy")
        keywords = tuple(str(kw).lower() for kw in raw.get("keywords", ()) if str(kw))
        allowlists = tuple(CompiledAllowlist.from_dict(al) for al in raw.get("allowlists", ()))
        curl_tail_regex: re.Pattern[str] | None = None
        curl_greedy = False
        if raw_regex:
            raw_str = str(raw_regex)
            if raw_str.startswith(_CURL_LAZY_PREFIX):
                curl_tail_regex = compile_re2(raw_str[len(_CURL_LAZY_PREFIX) :])
            elif raw_str.startswith(_CURL_GREEDY_PREFIX):
                curl_tail_regex = compile_re2(raw_str[len(_CURL_GREEDY_PREFIX) :])
                curl_greedy = True
        return cls(
            rule_id=str(raw["id"]),
            description=str(raw.get("description") or ""),
            regex=compile_re2(str(raw_regex)) if raw_regex else None,
            path=compile_re2(str(raw_path)) if raw_path else None,
            secret_group=int(raw_sg) if raw_sg is not None else None,
            entropy=float(raw_entropy) if raw_entropy is not None else None,
            keywords=keywords,
            allowlists=allowlists,
            curl_tail_regex=curl_tail_regex,
            curl_greedy=curl_greedy,
        )

    def iter_matches(self, text: str) -> Iterator[re.Match[str] | _CurlCombinedMatch]:
        if self.curl_tail_regex is not None:
            return _iter_curl_windowed_matches(
                text, self.curl_tail_regex, greedy=self.curl_greedy
            )
        assert self.regex is not None
        return self.regex.finditer(text)


def _extract_secret_span(
    match: re.Match[str] | _CurlCombinedMatch, secret_group: int | None
) -> tuple[int, int]:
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


def _extract_line(text: str, start: int, end: int) -> str:
    line_start = text.rfind("\n", 0, start) + 1
    search_from = max(start, end - 1)
    line_end = text.find("\n", search_from)
    if line_end == -1:
        line_end = len(text)
    return text[line_start:line_end]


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

    def scan_text(self, text: str, *, path: str | None = None) -> list[GitleaksFinding]:
        """Scan ``text`` (and optional file ``path``) and return metadata-only findings."""

        norm_path = path.replace("\\", "/") if path is not None else None
        if self.global_allowlist.matches_path_only(norm_path):
            return []

        lower_text = text.lower()
        candidates: list[tuple[GitleaksFinding, str]] = []

        for rule in self.rules:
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

            for match in rule.iter_matches(text):
                secret_start, secret_end = _extract_secret_span(match, rule.secret_group)
                secret = text[secret_start:secret_end]
                entropy = shannon_entropy(secret)
                if rule.entropy is not None and rule.entropy > 0.0:
                    if not (entropy > rule.entropy):
                        continue

                matched = text[match.start() : match.end()]
                secret_lower = secret.lower()
                needs_line = (
                    self.global_allowlist.regex_target == "line"
                    or any(al.regex_target == "line" for al in rule.allowlists)
                )
                line_text = _extract_line(text, match.start(), match.end()) if needs_line else ""

                if self.global_allowlist.matches_finding(
                    secret=secret,
                    secret_lower=secret_lower,
                    matched=matched,
                    line=line_text,
                    norm_path=norm_path,
                ):
                    continue

                if any(
                    al.matches_finding(
                        secret=secret,
                        secret_lower=secret_lower,
                        matched=matched,
                        line=line_text,
                        norm_path=norm_path,
                    )
                    for al in rule.allowlists
                ):
                    continue

                start_line = text.count("\n", 0, match.start()) + 1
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

        if not candidates:
            return []

        # Match gitleaks detect.go suppression: generic-api-key on the same start line as a
        # specific rule whose secret overlaps by containment is suppressed in favor of the
        # specific rule.
        non_generic = [item for item in candidates if item[0].rule_id != "generic-api-key"]
        findings: list[GitleaksFinding] = []
        for finding, secret in candidates:
            if finding.rule_id == "generic-api-key" and secret:
                suppressed = any(
                    other_finding.start_line == finding.start_line
                    and other_secret
                    and (secret in other_secret or other_secret in secret)
                    for other_finding, other_secret in non_generic
                )
                if suppressed:
                    continue
            findings.append(finding)

        findings.sort(key=lambda item: (item.start, item.end, item.rule_id))
        return findings

    def scan_rule_ids(self, text: str, *, path: str | None = None) -> list[str]:
        """Return unique matching rule IDs in deterministic first-seen order."""

        seen: set[str] = set()
        rule_ids: list[str] = []
        for finding in self.scan_text(text, path=path):
            if finding.rule_id not in seen:
                seen.add(finding.rule_id)
                rule_ids.append(finding.rule_id)
        return rule_ids


@functools.lru_cache(maxsize=1)
def load_default_engine() -> GitleaksEngine:
    """Load and cache the default gitleaks v8.30.1 engine."""

    return GitleaksEngine.from_json_file(GITLEAKS_RULESET_PATH)


def scan_text(text: str, *, path: str | None = None) -> list[GitleaksFinding]:
    """Scan ``text`` using the default gitleaks v8.30.1 engine."""

    return load_default_engine().scan_text(text, path=path)


def scan_rule_ids(text: str, *, path: str | None = None) -> list[str]:
    """Return unique gitleaks rule IDs matching ``text``."""

    return load_default_engine().scan_rule_ids(text, path=path)
