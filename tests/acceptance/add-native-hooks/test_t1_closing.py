"""T1 -- closing: the writeback advisory list and the session reference.

Two requirements of ``specs/agent-hooks/spec.md``:

* ``closing 输出回写建议清单`` -- scenarios ``free 生成器的三条建议`` and
  ``不认识的键被忽略``, plus the escaping rule from the body of the requirement;
* ``会话标识`` -- scenarios ``从 stdin 取会话``, ``stdin 不合格不算失败`` and
  ``两个来源都给``.

Every test needs ``memfw hook closing``, which the v0.8.0 baseline does not
have (typer answers ``No such command 'hook'`` and exits 2), so each test
asserts the product behaviour first (exit
code and stderr through ``S.assert_succeeded`` / ``S.assert_degraded``) and
parses stdout only afterwards: on the baseline the red is the readable
``runtime command must exit 0 ... returncode: 2`` assertion, never a parse
error.  The closing double is checked only after the run that used it
succeeded (on the baseline it cannot install, which is expected).
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

AGENT = S.MARK_AGENT
#: The session of the citing scenarios (spec: ``synthetic-session-1``).
SESSION = S.MARK_SESSION
#: The memory the citing scenarios report through ``memory_used`` (spec: ``m-0001``).
CITED_ID = "m-0001"

WRITEBACK_OPEN_FREE = f"{S.WRITEBACK_OPEN}free -->"
#: ``kind`` and ``tool`` of the three suggestions, in the order the spec fixes.
FREE_SUGGESTIONS = (
    ("fact", "memory_remember"),
    ("experience", "memory_remember"),
    ("decision", "memory_remember"),
)
EVIDENCE_NONE = "  evidence: (none)"
EVIDENCE_CITED = f"  evidence: mem:{CITED_ID}"
#: Keys of the closing response other than the rendered fields (spec: 只渲染
#: ``memfw-writeback/1`` 的这几个字段 ... 其他键忽略).  None of them may be
#: *rendered as a field* (a line whose text starts with the key name); the words
#: themselves may occur inside a hint, which is free text.
UNRENDERED_KEYS = ("cited_ids", "cited_basis", "advisory", "schema")

#: The closing double's hint-rewrite switch (``anh_doubles.HINT_ENV``, spelled out here
#: because the test process does not import the double) and what it is given.
HINT_ENV = "ANH_CLOSING_DOUBLE_HINT"
HINT_MARKER = "synthetic-hint-marker"
BEL, ESC, TAB, CR = "\x07", "\x1b", "\t", "\r"
#: One line of hint text (no newline: how a multi-line hint is rendered is not in the
#: spec) carrying everything the escaping rule of session-start names (spec lines 49 and
#: 84): both markers of the rendered format and four control characters other than newline.
HINT_TEXT = (
    f"{HINT_MARKER} end <!-- memfw:end --> open "
    f"<!-- memfw:writeback advisory=true generator=x --> bel{BEL} esc{ESC} tab{TAB} cr{CR} tail"
)
#: What ``HINT_TEXT`` must look like once rendered: both markers escaped and the four
#: control characters deleted -- not replaced by anything.
ESCAPED_HINT = (
    f"{HINT_MARKER} end &lt;!-- memfw:end --&gt; open "
    "&lt;!-- memfw:writeback advisory=true generator=x --&gt; bel esc tab cr tail"
)
#: The two markers of ``HINT_TEXT`` in their escaped form.
ESCAPED_END = "&lt;!-- memfw:end --&gt;"
ESCAPED_OPEN = "&lt;!-- memfw:writeback advisory=true generator=x --&gt;"
#: The opening marker of the rendered list as the body of the requirement names it.
WRITEBACK_MARKER = "<!-- memfw:writeback"

_OPEN_LINE = re.compile(r"^" + re.escape(S.WRITEBACK_OPEN) + r"(\S+) -->$")
_HEAD_LINE = re.compile(r"^- kind=(\S+) tool=(\S+)$")
_FIELD_LINE = re.compile(r"^  (hint|text|evidence):(?: (.*))?$")

#: stdin that parses as JSON but is longer than the 64 KiB the command may read.
TOO_LARGE_STDIN = json.dumps({"session_id": SESSION, "pad": "a" * 70000})

#: The "stdin 不合格不算失败" cases: the five of the scenario first (in its order),
#: then the ones the requirement body names -- the value does not follow
#: ``SESSION_REF_RULE``, the key is missing, the selected key is missing, and
#: stdin is empty (not a JSON object either).
STDIN_CASES = [
    pytest.param("session_id", "not json", id="not-json"),
    pytest.param("session_id", "[]", id="not-an-object"),
    pytest.param("session_id", '{"session_id": 5}', id="value-not-a-string"),
    pytest.param("session_id", "{}", id="key-missing"),
    pytest.param("session_id", TOO_LARGE_STDIN, id="over-64-kib"),
    pytest.param("session_id", '{"session_id": null}', id="value-null"),
    pytest.param("session_id", '{"session_id": ""}', id="value-empty"),
    pytest.param("session_id", '{"session_id": "   "}', id="value-blank"),
    pytest.param("session_id", '{"session_id": "synthetic session"}', id="value-with-space"),
    pytest.param("session_id", '{"session_id": " synthetic-session-1 "}', id="value-padded"),
    pytest.param("session_id", '{"session_id": "synthetic/session"}', id="value-with-slash"),
    pytest.param("session_id", json.dumps({"session_id": "s" * 201}), id="value-201-chars"),
    pytest.param("session_id", '{"other_key": "synthetic-session-1"}', id="other-key-has-value"),
    pytest.param("other_key", '{"session_id": "synthetic-session-1"}', id="selected-key-missing"),
    pytest.param("session_id", "", id="empty-stdin"),
]


@dataclass
class Suggestion:
    """One rendered suggestion: its head and its ``  <field>: <value>`` lines in order."""

    kind: str
    tool: str
    fields: list[tuple[str, str]] = field(default_factory=list)

    def value(self, name: str) -> str | None:
        """The text after ``  <name>: ``; ``None`` when that line is absent."""
        return next((text for field_name, text in self.fields if field_name == name), None)


def parse_writeback(stdout: str, *, context: str) -> tuple[str, list[Suggestion], list[str]]:
    """Split a rendered writeback list into ``(generator, suggestions, lines)``.

    Only the line shapes of the spec's format are accepted; any other line is
    an assertion failure that quotes the line and its position.
    """
    lines = stdout.splitlines()
    assert lines, f"stdout is empty:\n{context}"
    opened = _OPEN_LINE.match(lines[0])
    assert opened is not None, (
        f"line 1 is not the opening line `{S.WRITEBACK_OPEN}<generator> -->`: {lines[0]!r}\n"
        f"stdout:\n{stdout!r}\n{context}"
    )
    assert lines[-1] == S.CONTEXT_CLOSE, (
        f"the last line is not `{S.CONTEXT_CLOSE}`: {lines[-1]!r}\nstdout:\n{stdout!r}\n{context}"
    )
    suggestions: list[Suggestion] = []
    for number, line in enumerate(lines[1:-1], 2):
        head = _HEAD_LINE.match(line)
        if head is not None:
            suggestions.append(Suggestion(head.group(1), head.group(2)))
            continue
        field_line = _FIELD_LINE.match(line)
        assert field_line is not None and suggestions, (
            f"line {number} is neither a suggestion head `- kind=<kind> tool=<tool>` nor a "
            f"field line `  <hint|text|evidence>: <value>`: {line!r}\n"
            f"stdout:\n{stdout!r}\n{context}"
        )
        suggestions[-1].fields.append((field_line.group(1), field_line.group(2) or ""))
    return opened.group(1), suggestions, lines


def assert_free_shape(stdout: str, *, context: str, evidence_line: str) -> list[Suggestion]:
    """The rendering the closing scenarios fix for the ``free`` generator.

    ``evidence_line`` is what the ``evidence`` line of every suggestion must
    be: ``  evidence: (none)`` without a session reference, ``  evidence:
    mem:m-0001`` with one.
    """
    generator, suggestions, lines = parse_writeback(stdout, context=context)
    # THEN stdout 第一行是 `<!-- memfw:writeback advisory=true generator=free -->`
    assert lines[0] == WRITEBACK_OPEN_FREE, (
        f"first line is not `{WRITEBACK_OPEN_FREE}`: {lines[0]!r} (generator={generator!r})\n"
        f"stdout:\n{stdout!r}\n{context}"
    )
    # 随后三条建议依次是 `- kind=fact tool=memory_remember`、
    # `- kind=experience tool=memory_remember`、`- kind=decision tool=memory_remember`
    heads = [(suggestion.kind, suggestion.tool) for suggestion in suggestions]
    assert heads == list(FREE_SUGGESTIONS), (
        f"suggestions (kind, tool) in order: {heads}\nstdout:\n{stdout!r}\n{context}"
    )
    for index, suggestion in enumerate(suggestions, 1):
        where = f"suggestion {index} ({suggestion.kind}): fields {suggestion.fields!r}"
        # 每条都有 `hint:` 行
        hint = suggestion.value("hint")
        assert hint is not None and hint.strip() != "", (
            f"no hint line with text: {where}\n{context}"
        )
        # 没有 `text:` 行
        assert suggestion.value("text") is None, f"unexpected text line: {where}\n{context}"
        # `evidence: (none)` / 每条建议的 `evidence` 行是 `  evidence: mem:m-0001`
        rendered = f"  evidence: {suggestion.value('evidence')}"
        assert rendered == evidence_line, (
            f"evidence line: {where}\nexpected {evidence_line!r}, got {rendered!r}\n{context}"
        )
    # 一行开始 + 三条建议各三行（头、hint、evidence）+ 一行结束。
    # 规范缺口：格式块里每个字段占一行，所以 hint 必须是单行、不能含换行；spec 没有明写。
    assert len(lines) == 11, f"line count is {len(lines)}, not 11: {lines!r}\n{context}"
    # 只渲染这几个字段：`kind`、`tool`、`hint`、`text`、`evidence`，以及
    # `writeback.generator`；其他键忽略（渲染成字段行才算泄漏，hint 正文里出现这些词不算）
    rendered_keys = [
        (number, word)
        for number, line in enumerate(lines[1:], 2)
        for word in UNRENDERED_KEYS
        if line.lstrip().startswith(word)
    ]
    assert not rendered_keys, (
        f"keys other than the rendered fields are rendered (line, key): {rendered_keys}\n{context}"
    )
    return suggestions


def _cited_vault(harness: Any) -> Path:
    """A metering vault whose session ``synthetic-session-1`` cited ``m-0001``.

    The GIVEN of the scenario "从 stdin 取会话": ``memory_context`` with
    ``phase: "start"`` and ``memory_used`` are called through the MCP server
    with the same ``session_ref`` the hook will receive.  The server stays up
    (it is closed at teardown) while the hook runs.
    """
    vault = harness.vault(C.orchid_and_basalt(), metering=True, usage=True)
    server = harness.server(vault)
    start = {"v": 2, "phase": "start", "session_ref": SESSION}
    S.assert_tool_ok(server.call("memory_context", start))
    S.assert_tool_ok(server.call("memory_used", {"ids": [CITED_ID], "session_ref": SESSION}))
    return vault


def _field_of(response: Any, key: str) -> list[Any]:
    """``key`` on every suggestion of a closing response; the type name of anything else."""
    return [
        suggestion.get(key) if isinstance(suggestion, dict) else f"<{type(suggestion).__name__}>"
        for suggestion in response["writeback"].get("suggestions", [])
    ]


def _closing_response_with_double(
    harness: Any, vault: Path, pythonpath: list[Path], **switches: str
) -> Any:
    """The closing response as the public MCP entry answers it with the double installed.

    ``memory_context(v=2, phase="closing")`` over the stdio server returns the
    closing response; ``switches`` are further environment variables for the
    server process (the double's hint rewrite, for example).
    """
    report = harness.tmp_path / "mcp-closing-double.json"
    env = harness.env(**S.closing_double_env(report), **switches)
    server = harness.server(vault, pythonpath=pythonpath, env=env)
    answer = server.call("memory_context", {"v": 2, "phase": "closing"})
    response = answer.payload
    assert (
        not answer.is_error
        and isinstance(response, dict)
        and isinstance(response.get("writeback"), dict)
    ), (
        "memory_context(v=2, phase=closing) with the double installed did not answer a "
        f"writeback object: {str(answer)[:500]}"
    )
    return response


def _stdout_lines(stdout: str) -> list[str]:
    r"""The ``\n``-separated lines of ``stdout``; a final newline closes the last line.

    Only ``\n`` separates lines: the spec deletes every other control character, so
    a ``str.splitlines`` split would hide the very characters that must not be
    there.  规范缺口: whether the last line ends with a newline is not said; one
    final newline closes the last line and does not open an empty one.
    """
    parts = stdout.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


# ---------------------------------------------------------------------------
# closing 输出回写建议清单 (2 scenarios, and the escaping rule from the body of the
# requirement)
# ---------------------------------------------------------------------------


def test_three_suggestions_of_the_free_generator(harness: Any) -> None:
    """
    Requirement: closing 输出回写建议清单
    Scenario: free 生成器的三条建议
    """
    # GIVEN extended: true，计量关闭
    vault = harness.vault(C.orchid_and_basalt())
    before = S.fingerprint(vault)
    # The name of the candidate directory is not in the spec; the fingerprint
    # below is the normative check.  This one names the directory explicitly:
    # the run must not bring it into existence.
    candidates = vault / "_candidates"
    had_candidates = candidates.exists()
    # WHEN 运行 memfw hook closing --root <vault> --agent test-agent
    proc = harness.hook("closing", "--root", vault, "--agent", AGENT, stdin="")
    # THEN 退出码 0；stderr 为空
    S.assert_succeeded(proc)
    assert_free_shape(proc.stdout, context=proc.explain(), evidence_line=EVIDENCE_NONE)
    # 命令只打印，SHALL NOT 调 remember、memory_remember 或任何写入口
    S.assert_fingerprint_unchanged(before, S.fingerprint(vault), "vault")
    assert had_candidates or not candidates.exists(), (
        f"closing created a candidate directory: {candidates.name}"
    )
    # 成功的调用不写任何记录
    rows = harness.degraded_rows()
    assert rows == [], f"a successful closing wrote degraded records: {rows!r}"


def test_unknown_keys_are_ignored(harness: Any) -> None:
    """
    Requirement: closing 输出回写建议清单
    Scenario: 不认识的键被忽略
    """
    vault = harness.vault(C.orchid_and_basalt())
    pythonpath, report = harness.closing_double()
    # 基准：同一个 sitecustomize.py、同一个 PYTHONPATH，只是替身的开关没打开
    # （两次运行只差替身这一个变量）
    plain = harness.hook(
        "closing", "--root", vault, "--agent", AGENT, stdin="", pythonpath=pythonpath
    )
    # GIVEN 用测试替身让 closing 响应的每条建议多一个键 `node_id: "n-1"`
    tagged = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        stdin="",
        env=harness.env(**S.closing_double_env(report)),
        pythonpath=pythonpath,
    )
    # THEN 退出码 0，stderr 为空（两次都是）
    S.assert_succeeded(plain)
    S.assert_succeeded(tagged)
    double = S.closing_double_report(report)
    # 前提（非空查）：手里这份是进程退出时重写的那一份。替身安装时先写一次报告（计数全为
    # 0），退出时经 atexit 重写并标 `exit_report`；只有安装时那一份，说明产品不是正常退出
    # （例如硬超时用 os._exit），这时「计数为 0」说明不了产品有没有经手建议。
    assert double.get("exit_report") is True, (
        "the closing double's report is the one written at install time, not the one "
        "rewritten when the process exited (its atexit handler did not run): its zero "
        f"counts say nothing about whether the suggestions went through it: {dict(double)!r}"
    )
    # 前提（非空查）：替身真的经手了建议，并且给每一条都加上了那个键
    S.assert_double_exercised(double)
    assert double.get("errors") == [], (
        "the closing double ran into errors while delegating to the real generator: "
        f"{double.get('errors')!r}"
    )
    # 前提（非空查）：场景的 GIVEN 是「closing 响应的某条建议多一个键」，而替身是在生成器的
    # 返回值上加键（外层之前）。把同一个替身装进 MCP 服务进程——公开入口
    # `memory_context(v=2, phase="closing")` 返回的就是 closing 响应——确认这个键真的到了
    # 响应层、没有被外层剥掉；否则下面「输出不变」证明不了渲染器忽略了不认识的键。
    response = _closing_response_with_double(harness, vault, pythonpath)
    carried = _field_of(response, "node_id")
    assert carried == ["n-1"] * len(FREE_SUGGESTIONS), (
        "the double's key `node_id` does not reach the closing response (the outer layer dropped "
        f"it, or the double is not installed in the MCP server process): suggestions carry "
        f"{carried!r}; the key the hook command has to ignore was never there"
    )
    # THEN 输出格式与没有这两个键时完全相同
    assert tagged.stdout == plain.stdout, (
        "stdout with the extra suggestion key `node_id` differs from stdout without it:\n"
        f"with the double:    {tagged.stdout!r}\n"
        f"without the double: {plain.stdout!r}\n"
        f"{tagged.explain()}"
    )
    suggestions = assert_free_shape(
        tagged.stdout, context=tagged.explain(), evidence_line=EVIDENCE_NONE
    )
    assert "node_id" not in tagged.stdout, (
        f"the unknown suggestion key `node_id` was rendered:\n{tagged.explain()}"
    )
    # 前提（非空查）：替身加了键的那几条就是渲染出来的这几条（条数、kind、tool、顺序都
    # 一致）。只看计数对不上号：生成器交回的外层字典也会被替身当成一条建议加键。
    rendered = [{"kind": suggestion.kind, "tool": suggestion.tool} for suggestion in suggestions]
    assert double.get("tagged_suggestions") == rendered, (
        f"the dicts the closing double tagged {double.get('tagged_suggestions')!r} are not "
        f"the suggestions that were rendered {rendered!r}"
    )
    # 规范缺口：`writeback.extra: 1` 这一半替身注入不进去（外层结构由 closing 统一生成，
    # 不是生成器给的）。改为断言真实响应里本来就有的其他键（`schema`、`advisory`、
    # `cited_ids`、`cited_basis`）没有被渲染进输出 —— 已包含在 assert_free_shape 的
    # UNRENDERED_KEYS 检查里；第一行里的 `advisory=true` 是 spec 规定的开头。


def test_hint_text_is_escaped_like_session_start(harness: Any) -> None:
    r"""
    From the body of the ``closing 输出回写建议清单`` requirement: 「正文转义规则同
    session-start」 (spec line 84; the rule is spec line 49 -- ``<!--`` becomes
    ``&lt;!--``, ``-->`` becomes ``--&gt;``, every control character other than
    ``\n`` is deleted, so exactly one line opens the list and exactly one is the
    end marker).  The rule has no scenario of its own.

    ``free`` 生成器的 hint 是固定的英文单行文本，所以另外两条 closing 测试碰不到这条
    规则；这里让替身把每条建议的 hint 换成一段同时带两个标记和四个控制字符的单行文本
    （多行 hint 怎么渲染 spec 没写，不测）。
    """
    vault = harness.vault(C.orchid_and_basalt())
    pythonpath, report = harness.closing_double()
    # WHEN 运行 closing，替身把每条建议的 hint 换成 HINT_TEXT
    escaped = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        stdin="",
        env=harness.env(**S.closing_double_env(report), **{HINT_ENV: HINT_TEXT}),
        pythonpath=pythonpath,
    )
    # THEN 退出码 0，stderr 为空
    S.assert_succeeded(escaped)
    double = S.closing_double_report(report)
    # 前提（非空查）：手里是退出时重写的那份报告；替身经手了三条建议，并且真的改写了 hint
    assert double.get("exit_report") is True, (
        "the closing double's report is the one written at install time, not the one "
        f"rewritten when the process exited (its atexit handler did not run): {dict(double)!r}"
    )
    S.assert_double_exercised(double)
    assert double.get("hint_mode") is True, (
        f"the double was not in hint-rewrite mode ({HINT_ENV} did not reach it): {dict(double)!r}"
    )
    assert double.get("hint_rewritten_count") == len(FREE_SUGGESTIONS), (
        f"hints rewritten by the double: {double.get('hint_rewritten_count')!r}, "
        f"suggestions tagged: {double.get('tagged_count')!r}"
    )
    rendered_pairs = [{"kind": kind, "tool": tool} for kind, tool in FREE_SUGGESTIONS]
    assert double.get("tagged_suggestions") == rendered_pairs, (
        f"the dicts the closing double tagged {double.get('tagged_suggestions')!r} are not "
        f"the three suggestions {rendered_pairs!r}"
    )
    # 前提（非空查）：响应里的 hint 真的是这段文本——和「不认识的键被忽略」一样走公开入口
    # 确认；所以下面看到的是产品对「带标记和控制字符的 hint」的渲染，不是原文的照搬
    response = _closing_response_with_double(harness, vault, pythonpath, **{HINT_ENV: HINT_TEXT})
    hints = _field_of(response, "hint")
    assert hints == [HINT_TEXT] * len(FREE_SUGGESTIONS), (
        f"the double's hint does not reach the closing response, or arrives changed: "
        f"{hints!r}; expected {HINT_TEXT!r} on every suggestion"
    )
    # THEN 正文转义规则同 session-start
    stdout = escaped.stdout
    lines = _stdout_lines(stdout)
    context = f"stdout: {stdout!r}\n{escaped.explain()}"
    # 输出以 `\n` 分行、以换行收尾（规范缺口：最后一行是否带换行没写，按带换行读）
    assert stdout.endswith("\n"), f"stdout does not end with a newline: {stdout!r}"
    # 「`\n` 以外的控制字符删掉」：整个 stdout 里没有换行以外的控制字符
    leftovers = sorted(
        {
            f"U+{ord(char):04X}"
            for char in stdout
            if char != "\n" and unicodedata.category(char) == "Cc"
        }
    )
    assert not leftovers, f"control characters other than newline survived in stdout: {leftovers}"
    for control in (BEL, ESC, TAB, CR):
        assert control not in stdout, f"{control!r} survived in stdout: {stdout!r}"
    # 「整个输出里恰好有一行以 `<!-- memfw:writeback` 开头」，就是第一行
    opening = [number for number, line in enumerate(lines) if line.startswith(WRITEBACK_MARKER)]
    assert opening == [0], f"lines starting with {WRITEBACK_MARKER!r}: {opening!r}; {context}"
    # 「恰好有一行 `<!-- memfw:end -->`」，就是最后一行；子串层面也只有这一处
    closing_lines = [number for number, line in enumerate(lines) if line == S.CONTEXT_CLOSE]
    assert closing_lines == [len(lines) - 1], (
        f"lines equal to {S.CONTEXT_CLOSE!r}: {closing_lines!r}; {context}"
    )
    assert stdout.count(S.CONTEXT_CLOSE) == 1, (
        f"{S.CONTEXT_CLOSE!r} occurs {stdout.count(S.CONTEXT_CLOSE)} times; {context}"
    )
    # 每条建议的 kind / tool 头行和 evidence 行照旧（三条、顺序不变、没有 text 行）
    suggestions = assert_free_shape(stdout, context=context, evidence_line=EVIDENCE_NONE)
    for index, suggestion in enumerate(suggestions, 1):
        hint = suggestion.value("hint")
        where = f"suggestion {index} ({suggestion.kind}): hint line {hint!r}; {context}"
        # hint 里的标记以 `&lt;!--` / `--&gt;` 形式出现
        assert hint is not None and ESCAPED_END in hint, f"the end marker is not escaped: {where}"
        assert hint is not None and ESCAPED_OPEN in hint, f"the open marker is not escaped: {where}"
        # 原始的 `<!--` / `-->` 不出现
        assert hint is not None and "<!--" not in hint, f"a raw '<!--' survived: {where}"
        assert hint is not None and "-->" not in hint, f"a raw '-->' survived: {where}"
        # 恰好是转义后的文本：控制字符是删掉而不是换成别的，标记文本本身还在
        assert hint == ESCAPED_HINT, (
            f"the hint is not HINT_TEXT with the rule applied; expected {ESCAPED_HINT!r}; {where}"
        )


#: 规划方裁定 Q30（2026-12-06）：hint / text 的第一行跟在 ``hint: `` / ``text: `` 后面，
#: 后续每行前加四个空格（比字段行多两个），与 session-start 的续行规则同构；转义、删控制字符
#: 同 session-start；值去掉空白后为空时不输出那一行。替身用的环境变量（anh_doubles.TEXT_ENV）。
TEXT_ENV = "ANH_CLOSING_DOUBLE_TEXT"
MULTILINE_HINT = (
    "first synthetic hint line\nsecond <!-- memfw:end --> line\x07\r\nthird line -->"
)
MULTILINE_HINT_RENDERED = [
    "  hint: first synthetic hint line",
    "    second &lt;!-- memfw:end --&gt; line",
    "    third line --&gt;",
]
MULTILINE_TEXT = "synthetic text head\n<!-- memfw:writeback advisory=true generator=x -->\ntail\x1b"
MULTILINE_TEXT_RENDERED = [
    "  text: synthetic text head",
    "    &lt;!-- memfw:writeback advisory=true generator=x --&gt;",
    "    tail",
]


@pytest.mark.parametrize(
    ("text", "text_lines"),
    [
        pytest.param(MULTILINE_TEXT, MULTILINE_TEXT_RENDERED, id="multiline-text"),
        pytest.param("   \n  ", [], id="blank-text-has-no-line"),
        # r4，第 4 轮澄清：先删控制字符再判空，空则不输出 text: 行
        pytest.param("\x07\x08", [], id="control-only-text-has-no-line"),
        pytest.param(" \x07 ", [], id="space-bell-space-text-has-no-line"),
        pytest.param("\u200b", [], id="zero-width-text-has-no-line"),
    ],
)
def test_multiline_hint_and_text_rendering(
    harness: Any, text: str, text_lines: list[str]
) -> None:
    """规划方裁定 Q30: multi-line ``hint`` / ``text`` -- first line after the field name,
    every further line indented by four spaces, the escaping of session-start applied, and
    no ``text:`` line for a value that is blank after stripping.

    Requirement: closing 输出回写建议清单
    Scenario: free 生成器的三条建议
    """
    vault = harness.vault(C.orchid_and_basalt())
    pythonpath, report = harness.closing_double()
    switches = {HINT_ENV: MULTILINE_HINT, TEXT_ENV: text}
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        stdin="",
        env=harness.env(**S.closing_double_env(report), **switches),
        pythonpath=pythonpath,
    )
    S.assert_succeeded(proc)
    double = S.closing_double_report(report)
    # 前提（非空查）：替身在退出时写了报告，三条建议的 hint 和 text 都被它改写
    assert double.get("exit_report") is True, f"install-time report only: {dict(double)!r}"
    assert double.get("hint_rewritten_count") == len(FREE_SUGGESTIONS), dict(double)
    assert double.get("text_rewritten_count") == len(FREE_SUGGESTIONS), dict(double)
    # 前提：经公开入口确认响应里的 hint / text 就是这两段原文
    response = _closing_response_with_double(harness, vault, pythonpath, **switches)
    assert _field_of(response, "hint") == [MULTILINE_HINT] * len(FREE_SUGGESTIONS), (
        f"the double's hint does not reach the closing response: {_field_of(response, 'hint')!r}"
    )
    assert _field_of(response, "text") == [text] * len(FREE_SUGGESTIONS), (
        f"the double's text does not reach the closing response: {_field_of(response, 'text')!r}"
    )
    expected = [WRITEBACK_OPEN_FREE]
    for kind, tool in FREE_SUGGESTIONS:
        expected += [
            f"- kind={kind} tool={tool}",
            *MULTILINE_HINT_RENDERED,
            *text_lines,
            EVIDENCE_NONE,
        ]
    expected.append(S.CONTEXT_CLOSE)
    lines = _stdout_lines(proc.stdout)
    assert lines == expected, (
        "multi-line hint / text are not rendered as 规划方裁定 Q30 says (first line after the "
        "field, four-space continuation lines, escaping of session-start, blank value = no "
        f"line).\nexpected: {expected!r}\ngot:      {lines!r}\n{proc.explain()}"
    )


@pytest.mark.parametrize(
    "hint",
    [
        pytest.param("\x07\x08", id="control-only-hint"),
        pytest.param(" \x07 ", id="space-bell-space-hint"),
        pytest.param("\u200b", id="zero-width-hint"),
    ],
)
def test_control_only_hint_has_no_line(harness: Any, hint: str) -> None:
    """规划方第 4 轮澄清（依据 T6 r3 N3）：hint/text 先删控制字符再判空，空则不输出那一行。

    Requirement: closing 输出回写建议清单
    Scenario: free 生成器的三条建议
    """
    vault = harness.vault(C.orchid_and_basalt())
    pythonpath, report = harness.closing_double()
    switches = {HINT_ENV: hint, TEXT_ENV: MULTILINE_TEXT}
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        stdin="",
        env=harness.env(**S.closing_double_env(report), **switches),
        pythonpath=pythonpath,
    )
    S.assert_succeeded(proc)
    double = S.closing_double_report(report)
    assert double.get("exit_report") is True, f"install-time report only: {dict(double)!r}"
    assert double.get("hint_rewritten_count") == len(FREE_SUGGESTIONS), dict(double)
    response = _closing_response_with_double(harness, vault, pythonpath, **switches)
    assert _field_of(response, "hint") == [hint] * len(FREE_SUGGESTIONS), (
        f"the double's hint does not reach the closing response: {_field_of(response, 'hint')!r}"
    )
    expected = [WRITEBACK_OPEN_FREE]
    for kind, tool in FREE_SUGGESTIONS:
        expected += [f"- kind={kind} tool={tool}", *MULTILINE_TEXT_RENDERED, EVIDENCE_NONE]
    expected.append(S.CONTEXT_CLOSE)
    lines = _stdout_lines(proc.stdout)
    assert lines == expected, (
        "a hint that is empty once control characters are removed must emit no `hint:` line."
        f"\nexpected: {expected!r}\ngot:      {lines!r}\n{proc.explain()}"
    )


#: A long single-line hint for the byte-limit case: mixed ASCII and CJK, so that a cut
#: inside a character or inside a suggestion would show (about 1.1 KB per suggestion).
LONG_HINT = "synthetic-long-hint " + "合成建议正文" * 60


def _suggestion_groups(stdout: str) -> list[list[str]]:
    """The lines of every suggestion of a closing output, in order; marker lines excluded."""
    groups: list[list[str]] = []
    for line in _stdout_lines(stdout)[1:]:
        if line.startswith("<!-- memfw:"):
            break
        if line.startswith("- kind="):
            groups.append([line])
        else:
            assert groups, f"a field line before the first suggestion: {line!r}"
            groups[-1].append(line)
    return groups


def test_over_limit_truncates_whole_suggestions(harness: Any) -> None:
    """
    Requirement: 隐私与字节上限
    Scenario: 超上限按条截断
    """
    # 「超出时从末尾整条删掉条目或建议 …；SHALL NOT 截断半个条目或半个 UTF-8 字符」：
    # 「或建议」这半边只有让建议足够长才碰得到，`free` 的 hint 很短，所以用替身改写 hint
    # （rev9 对抗审查：此前 closing 没有任何 --max-bytes 的测试）。
    vault = harness.vault(C.orchid_and_basalt())
    pythonpath, _ = harness.closing_double()
    switches = {HINT_ENV: LONG_HINT}

    def run(limit: str) -> S.Proc:
        report = harness.tmp_path / f"double-{limit}.json"
        proc = harness.hook(
            "closing",
            "--root",
            vault,
            "--agent",
            AGENT,
            "--max-bytes",
            limit,
            stdin="",
            env=harness.env(**S.closing_double_env(report), **switches),
            pythonpath=pythonpath,
        )
        S.assert_succeeded(proc)
        double = S.closing_double_report(report)
        assert double.get("exit_report") is True, f"install-time report only: {dict(double)!r}"
        assert double.get("hint_rewritten_count") == len(FREE_SUGGESTIONS), (
            f"the double did not rewrite every hint: {dict(double)!r}"
        )
        return proc

    # 前提：响应里的 hint 真的是这段长文本（公开入口确认），三条建议都放得下时没有标记行
    response = _closing_response_with_double(harness, vault, pythonpath, **switches)
    assert _field_of(response, "hint") == [LONG_HINT] * len(FREE_SUGGESTIONS), (
        f"the long hint does not reach the closing response: {_field_of(response, 'hint')!r}"
    )
    reference = run("65536")
    assert "<!-- memfw:truncated" not in reference.stdout, reference.explain()
    full = _suggestion_groups(reference.stdout)
    assert [group[0] for group in full] == [
        f"- kind={kind} tool={tool}" for kind, tool in FREE_SUGGESTIONS
    ], f"the reference does not carry the three suggestions: {full!r}"
    per_suggestion = [sum(S.utf8_len(line) + 1 for line in group) for group in full]
    assert per_suggestion[0] > 1024 - 200, (
        f"test bug: one suggestion ({per_suggestion[0]} bytes) should not fit the smallest limit"
    )

    for limit in ("1024", "2048"):
        # WHEN 以 --max-bytes 运行 closing
        proc = run(limit)
        lines = _stdout_lines(proc.stdout)
        # THEN 不超过上限；开始行和结束行照旧；结束行之前恰好一行 truncated
        assert S.utf8_len(proc.stdout) <= int(limit), (
            f"stdout is {S.utf8_len(proc.stdout)} bytes, --max-bytes {limit}\n{proc.explain()}"
        )
        assert lines[0] == WRITEBACK_OPEN_FREE, f"first line: {lines[0]!r}"
        assert lines[-1] == S.CONTEXT_CLOSE, f"last line: {lines[-1]!r}"
        truncated = S.TRUNCATED_LINE.fullmatch(lines[-2])
        assert truncated, f"second to last line is not a truncated line: {lines[-2]!r}"
        assert [line for line in lines if line.startswith("<!-- memfw:truncated")] == [lines[-2]]
        # THEN 保留下来的每条建议都是完整的（和参照输出逐行相同），是参照顺序的一段前缀
        kept = _suggestion_groups(proc.stdout)
        assert kept == full[: len(kept)], (
            f"the kept suggestions are not whole suggestions in the reference order: "
            f"{[group[0] for group in kept]!r}"
        )
        # THEN items=<删掉的条数>
        assert int(truncated.group(1)) == len(full) - len(kept), (
            f"items={truncated.group(1)} but {len(full) - len(kept)} suggestions are missing"
        )
        # 「直到 … 都放得下」读作不多删（规范缺口（解读），同 session-start 的截断测试）：
        # 再放回一条就放不下
        if len(kept) < len(full):
            with_one_more = [
                *lines[:-2],
                *full[len(kept)],
                f"<!-- memfw:truncated items={len(full) - len(kept) - 1} -->",
                S.CONTEXT_CLOSE,
            ]
            size = sum(S.utf8_len(line) + 1 for line in with_one_more) - 1
            assert size > int(limit), (
                f"one more suggestion would have fitted under --max-bytes {limit}: {size} bytes"
            )


# ---------------------------------------------------------------------------
# 会话标识 (3 scenarios)
# ---------------------------------------------------------------------------


def test_session_taken_from_stdin(harness: Any) -> None:
    """
    Requirement: 会话标识
    Scenario: 从 stdin 取会话
    """
    # GIVEN 计量打开的合成 vault；同一 session_ref 先经 MCP 调过 phase: "start"
    # 并用 memory_used 上报了 m-0001
    vault = _cited_vault(harness)
    # WHEN 以 --session-from-stdin session_id 运行 closing，
    # stdin 为 {"session_id": "synthetic-session-1"}
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--session-from-stdin",
        "session_id",
        stdin='{"session_id": "synthetic-session-1"}\n',
    )
    S.assert_succeeded(proc)
    # THEN 每条建议的 evidence 行是 `  evidence: mem:m-0001`
    assert_free_shape(proc.stdout, context=proc.explain(), evidence_line=EVIDENCE_CITED)


@pytest.mark.parametrize(("stdin_key", "stdin_text"), STDIN_CASES)
def test_invalid_stdin_is_not_a_failure(harness: Any, stdin_key: str, stdin_text: str) -> None:
    """
    Requirement: 会话标识
    Scenario: stdin 不合格不算失败
    """
    # fixture self-check: the over-64-kib sample really is over the 64 KiB read limit
    assert len(TOO_LARGE_STDIN.encode("utf-8")) > S.STDIN_MAX_BYTES
    # 同样的计量 vault 和 MCP 准备：合法的 stdin 本来会给出 `mem:m-0001`，所以这里的
    # `(none)` 只能来自「按没有 session_ref 继续」
    vault = _cited_vault(harness)
    # WHEN 以 --session-from-stdin <key> 运行 closing，stdin 依次为 ...
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--session-from-stdin",
        stdin_key,
        stdin=stdin_text,
    )
    # THEN 每次 closing 都正常输出，evidence: (none)，stderr 为空
    S.assert_succeeded(proc)
    what = f"--session-from-stdin {stdin_key}, stdin {stdin_text[:48]!r} ({len(stdin_text)} chars)"
    assert_free_shape(
        proc.stdout, context=f"{what}\n{proc.explain()}", evidence_line=EVIDENCE_NONE
    )


def test_stdin_held_open_is_not_waited_for(harness: Any) -> None:
    """
    Requirement: 会话标识
    Scenario: stdin 不合格不算失败

    「stdin 不是终端时，最多读 64 KiB、最多等 0.2 秒」: an agent framework
    may hand over a stdin pipe it never closes.  ``stdin_open=True`` keeps the
    pipe open and empty; the command must go on after its wait, treat the
    session reference as absent (``读超时 ... 按「没有 session_ref」继续，不算失败``)
    and not sit out its hard timeout.
    """
    vault = harness.vault(C.orchid_and_basalt())
    # the same command with a closed, empty stdin: the output of a call without a session reference
    reference = harness.hook("closing", "--root", vault, "--agent", AGENT, stdin="")
    S.assert_succeeded(reference)
    assert_free_shape(reference.stdout, context=reference.explain(), evidence_line=EVIDENCE_NONE)
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--session-from-stdin",
        "session_id",
        stdin_open=True,
        timeout=30.0,
    )
    # 不算失败：退出码 0、stderr 为空、正常的建议清单
    S.assert_succeeded(proc)
    assert_free_shape(proc.stdout, context=proc.explain(), evidence_line=EVIDENCE_NONE)
    # 没有 session_ref：输出和不带会话标识的调用逐字节相同（规范缺口：按字面读法）
    assert proc.stdout == reference.stdout, (
        f"stdin held open: output differs from the call without a session reference\n"
        f"held open: {proc.stdout!r}\nclosed:   {reference.stdout!r}"
    )
    # 最多等 0.2 秒，而不是等到硬超时：等到硬超时会按 timeout 降级（上面已经排除），
    # 所以这里的墙钟上限就是 spec 给硬超时留的「超时值 + 1.0 秒」= 3.0 秒。
    # 规范缺口：0.2 秒的等待本身从外部量不出来（进程启动在本机就要 0.7–1.5 秒）。
    S.assert_within(proc, 3.0, "closing with a stdin pipe that is held open")


def test_both_sources_given(harness: Any) -> None:
    """
    Requirement: 会话标识
    Scenario: 两个来源都给
    """
    vault = harness.vault(C.orchid_and_basalt())
    # WHEN 同时给 --session-ref a 和 --session-from-stdin session_id
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--session-ref",
        "a",
        "--session-from-stdin",
        "session_id",
        stdin='{"session_id": "synthetic-session-1"}\n',
    )
    # THEN 按 bad_args 降级
    S.assert_degraded(proc, "bad_args", command="closing")
    # 按「degraded 记录」需求记一行
    rows = harness.degraded_rows()
    assert len(rows) == 1, f"exactly one degraded record expected: {rows!r}"
    S.assert_degraded_row(rows[0], command="closing", reason="bad_args", agent=AGENT)
