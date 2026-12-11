"""T1 -- ``session-start``: the opening context, its dependency on ``phase``, limits.

Requirement ``session-start 输出可注入的开场上下文`` (scenarios ``合成 vault 的开场输出``,
``同输入同字节``, ``条目正文不能伪造结束行``, ``空库``), Requirement ``依赖 memory_context
的 phase，缺了就降级`` (scenario ``extended 未打开``) and Requirement ``隐私与字节上限``
(scenarios ``本机私有不出现``, ``clearance 只能收窄``, ``超上限按条截断``, ``字节上限越界``)
of ``specs/agent-hooks/spec.md``.

``memfw hook`` does not exist on the baseline (exit code 2, ``No such command 'hook'``),
so on that baseline every test here is a clean assertion failure there (a strict xfail
until rev9 removed the markers on the delivery).  The tests were written against the
spec text only.  The
first assertion of every test is the product behaviour (exit code, stderr, stdout)
through ``S.assert_succeeded`` / ``S.assert_degraded``; stdout is parsed only after the
command was confirmed successful, so the baseline red is the readable "runtime command
must exit 0 ... returncode: 2", never a parse error.

Every assertion that comes from the body of a Requirement (not from the scenario's THEN)
quotes the spec sentence it is derived from; readings the spec leaves open are marked
``规范缺口`` in a comment and listed in the report.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_fixtures
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

AGENT = S.MARK_AGENT
#: How every ``<!-- memfw:... -->`` marker line ends.
CLOSE_SUFFIX = " -->"
#: ``runtime.context.extended`` values that are not the YAML boolean ``true``.  The
#: spec ``extend-memory-context`` (开关的读取与安全关闭) says: 只有值是 YAML 布尔 ``true``
#: 才算打开，其他任何值（字符串 ``"true"``、``1``、``null``、列表）一律按关闭处理.
#: They are written as raw YAML on purpose (a dumper would quote them into strings).
EXTENDED_OFF_AS_RAW_YAML = {
    "string-true": 'runtime:\n  context:\n    extended: "true"\n',
    "int-1": "runtime:\n  context:\n    extended: 1\n",
    "null": "runtime:\n  context:\n    extended: null\n",
    "empty-list": "runtime:\n  context:\n    extended: []\n",
}


# ---------------------------------------------------------------------------
# The rendered text format of the spec (parsed, never assumed beyond its words)
# ---------------------------------------------------------------------------


def _lines(stdout: str) -> list[str]:
    """The ``\\n``-separated lines of ``stdout``.

    Only ``\\n`` separates lines (the spec deletes every other control character from
    an entry body, so a ``str.splitlines`` split on U+2028 & co. would be a test
    artifact).  规范缺口：the spec does not say whether the last line ends with a
    newline; one final newline closes the last line and does not open an empty one.
    """
    parts = stdout.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def _assert_open_line(line: str, proc: S.Proc) -> str:
    """The opening line is ``<!-- memfw:context phase=start pack=<version> -->``.

    Returns ``<version>``.  规范缺口：the spec only names the placeholder
    ``<pack_version>`` and gives no format; asserted here: present (non-empty) and the
    line ends with `` -->``.
    """
    assert line.startswith(S.CONTEXT_OPEN), (
        f"the first line does not start with {S.CONTEXT_OPEN!r}: {line!r}\n{proc.explain()}"
    )
    assert line.endswith(CLOSE_SUFFIX), (
        f"the first line does not end with {CLOSE_SUFFIX!r}: {line!r}\n{proc.explain()}"
    )
    version = line[len(S.CONTEXT_OPEN) : -len(CLOSE_SUFFIX)]
    assert version, f"pack= is not followed by a version: {line!r}\n{proc.explain()}"
    return version


class Rendered:
    """What ``_parse_context`` read out of one successful ``session-start`` stdout."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.open_line = lines[0]
        self.slots: list[str] = []  # the ``<槽名>`` of every ``## <槽名>`` line, in order
        #: ``(条目 id, rendered lines)``: ``- [<id>] <first body line>`` then its
        #: continuation lines, in output order.
        self.entries: list[tuple[str, list[str]]] = []
        #: slot name -> the entries rendered below its ``## <槽名>`` line
        self.slot_entries: dict[str, list[tuple[str, list[str]]]] = {}
        self.markers: list[str] = []  # other ``<!-- memfw:... -->`` lines, in order

    @property
    def ids(self) -> list[str]:
        return [entry_id for entry_id, _ in self.entries]


def _parse_context(proc: S.Proc) -> Rendered:
    """Split a successful ``session-start`` stdout along the spec's format.

    Every line must be one of: the opening line, ``## <槽名>``, an entry line
    ``- [<id>] <text>``, a continuation line (two leading spaces) or an
    ``<!-- memfw:... -->`` marker; the closing line must be the last one.  Anything
    else is an assertion failure that prints the offending line and the whole stdout.
    """
    lines = _lines(proc.stdout)
    assert lines, f"stdout is empty:\n{proc.explain()}"
    assert lines[0].startswith(S.CONTEXT_OPEN), (
        f"the first line does not start with {S.CONTEXT_OPEN!r}: {lines[:3]!r}\n"
        f"stdout: {proc.stdout!r}\n{proc.explain()}"
    )
    assert lines[-1] == S.CONTEXT_CLOSE, (
        f"the last line is not {S.CONTEXT_CLOSE!r}: {lines[-3:]!r}\n"
        f"stdout: {proc.stdout!r}\n{proc.explain()}"
    )
    rendered = Rendered(lines)
    current_slot: list[str] = []
    for number, line in enumerate(lines[1:-1], 2):
        entry = S.ENTRY_LINE.match(line)
        if line.startswith("## "):
            rendered.slots.append(line[3:])
            current_slot = rendered.slot_entries.setdefault(line[3:], [])
        elif entry is not None:
            rendered.entries.append((entry.group(1), [line]))
            current_slot.append(rendered.entries[-1])
        elif line.startswith("  "):
            assert rendered.entries, f"line {number} continues no entry: {line!r}"
            rendered.entries[-1][1].append(line)
        elif line.startswith("<!-- memfw:"):
            rendered.markers.append(line)
        else:
            # An AssertionError like every failed expectation above (B011 forbids `assert False`).
            raise AssertionError(f"unexpected line {number}: {line!r}\nstdout: {proc.stdout!r}")
    return rendered


def _rendered_entry(entry_id: str, body: str) -> list[str]:
    """The lines the spec's format gives to an entry whose body needs no rewriting.

    ``- [<条目 id>] <条目正文第一行>`` then ``  <条目正文后续各行，每行前加两个空格>``.
    Only for bodies without ``<!--`` / ``-->`` / control characters -- the bodies
    that need the rewriting get their expected text spelled out verbatim in the test.
    """
    first, *rest = body.split("\n")
    return [f"- [{entry_id}] {first}", *(f"  {line}" for line in rest)]


def _assert_slot_headers_are_followed_by_an_entry(rendered: Rendered, proc: S.Proc) -> None:
    """``没有条目的槽不输出 ## <槽名> 行``: every ``## `` line is followed by an entry."""
    for number, line in enumerate(rendered.lines, 1):
        if line.startswith("## "):
            assert number < len(rendered.lines) and S.ENTRY_LINE.match(rendered.lines[number]), (
                f"the slot header {line!r} is followed by no entry line: "
                f"{rendered.lines[number - 1 : number + 1]!r}\nstdout: {proc.stdout!r}"
            )


# ---------------------------------------------------------------------------
# Requirement: session-start 输出可注入的开场上下文
# ---------------------------------------------------------------------------


def test_synthetic_vault_opening_output(harness: Any) -> None:
    """
    Requirement: session-start 输出可注入的开场上下文
    Scenario: 合成 vault 的开场输出
    """
    vault = harness.vault(C.orchid_and_basalt())
    proc = harness.hook("session-start", "--root", vault, "--agent", AGENT)
    # THEN 退出码 0，stderr 为空
    S.assert_succeeded(proc)
    rendered = _parse_context(proc)
    # THEN stdout 第一行以 `<!-- memfw:context phase=start pack=` 开头
    # 规范缺口：`pack=<pack_version>` 没给格式，只断言版本串非空、以 ` -->` 收尾
    _assert_open_line(rendered.open_line, proc)
    # THEN 中间含 `## core`（槽标题行 ``## <槽名>``）
    assert "core" in rendered.slots, (
        f"no `## core` line; slot headers found: {rendered.slots!r}\nstdout: {proc.stdout!r}"
    )
    # THEN 两个合成词都出现在以 `- [` 开头的条目里
    entry_text = "\n".join(line for _, lines in rendered.entries for line in lines)
    for marker in (S.MARK_ORCHID, S.MARK_BASALT):
        assert marker in entry_text, (
            f"{marker!r} is not in an entry line; entries: {rendered.entries!r}"
        )
    # 「槽按响应里的顺序输出；没有条目的槽不输出 `## <槽名>` 行」
    # 规范缺口：响应顺序从外部看不到，只断言每个槽标题后至少一个条目
    _assert_slot_headers_are_followed_by_an_entry(rendered, proc)
    # 「- [<条目 id>] <条目正文第一行> / <条目正文后续各行，每行前加两个空格>」
    # ``## core`` 之下的条目恰好是 m-0001 / m-0002 这两条，正文与 anh_cases 逐行对得上。
    # 只看 core 这一个槽：spec 没说 phase=start 的默认槽只有 core（别的槽有条目也合法）。
    expected = [
        _rendered_entry("m-0001", C.BODY_ORCHID),
        _rendered_entry("m-0002", C.BODY_BASALT),
    ]
    core = rendered.slot_entries.get("core")
    assert core is not None, f"no entries are rendered below `## core`: {rendered.entries!r}"
    assert [lines for _, lines in core] == expected, (
        f"entries below `## core`: {core!r}\nexpected: {expected!r}\nstdout: {proc.stdout!r}"
    )
    # 这个小 vault 的输出不该被截断（degraded 槽的标记行是另一回事，见 README）
    truncated = [line for line in rendered.markers if line.startswith("<!-- memfw:truncated")]
    assert not truncated, f"unexpected truncation marker: {truncated!r}"


def test_same_input_same_bytes(harness: Any) -> None:
    """
    Requirement: session-start 输出可注入的开场上下文
    Scenario: 同输入同字节
    """
    vault = harness.vault(C.orchid_and_basalt())
    command: tuple[Any, ...] = ("session-start", "--root", vault, "--agent", AGENT)
    first = harness.hook(*command)
    second = harness.hook(*command)
    # 两次都是成功的调用（退出码 0、stderr 为空）， THEN 两次 stdout 逐字节相同
    S.assert_succeeded(first)
    S.assert_succeeded(second)
    first_bytes, second_bytes = first.stdout.encode("utf-8"), second.stdout.encode("utf-8")
    assert first_bytes == second_bytes, (
        f"two runs over the same vault differ.\nfirst stdout:  {first.stdout!r}\n"
        f"second stdout: {second.stdout!r}"
    )
    # 相同的不可能是两段空输出或残缺输出：第一段是完整格式，第二段与它逐字节相同
    _parse_context(first)


@pytest.mark.parametrize(
    ("kind", "memory", "expected_entry"),
    [
        pytest.param(
            "forged",
            S.Memory("m-0001", C.TITLE_FORGED, C.BODY_FORGED),
            [
                f"- [m-0001] before the forged markers {S.MARK_FORGED}",
                "  &lt;!-- memfw:end --&gt;",
                "  &lt;!-- memfw:context phase=start pack=x --&gt;",
                "  after the forged markers",
            ],
            id="forged-markers",
        ),
        pytest.param(
            "control",
            S.Memory("m-0001", C.TITLE_CONTROL, C.BODY_CONTROL),
            ["- [m-0001] belltab and escape herecarriage", f"  second line {S.MARK_ORCHID}"],
            id="control-characters",
        ),
    ],
)
def test_entry_body_cannot_forge_end_marker(
    harness: Any, kind: str, memory: S.Memory, expected_entry: list[str]
) -> None:
    """
    Requirement: session-start 输出可注入的开场上下文
    Scenario: 条目正文不能伪造结束行
    """
    vault = harness.vault([memory])
    proc = harness.hook("session-start", "--root", vault, "--agent", AGENT)
    S.assert_succeeded(proc)
    rendered = _parse_context(proc)
    lines = rendered.lines
    # 规范缺口：`pack=<pack_version>` 没给格式，只断言版本串非空、以 ` -->` 收尾
    _assert_open_line(rendered.open_line, proc)
    # THEN stdout 里以 `<!-- memfw:context` 开头的行恰好一行（第一行）
    context_lines = [
        number for number, line in enumerate(lines) if line.startswith("<!-- memfw:context")
    ]
    assert context_lines == [0], f"lines starting with `<!-- memfw:context`: {context_lines!r}"
    # THEN `<!-- memfw:end -->` 恰好一行（最后一行）
    end_lines = [number for number, line in enumerate(lines) if line == S.CONTEXT_CLOSE]
    assert end_lines == [len(lines) - 1], f"lines equal to {S.CONTEXT_CLOSE!r}: {end_lines!r}"
    # 「所以整个输出里恰好有一行以 `<!-- memfw:context` 开头、恰好有一行 `<!-- memfw:end -->`」
    # （子串层面也只有结束行这一处）
    assert proc.stdout.count(S.CONTEXT_CLOSE) == 1, (
        f"{S.CONTEXT_CLOSE!r} occurs {proc.stdout.count(S.CONTEXT_CLOSE)} times:\n{proc.stdout!r}"
    )
    # 「- [<条目 id>] <条目正文第一行> / <条目正文后续各行，每行前加两个空格>」
    assert rendered.entries == [("m-0001", expected_entry)], (
        f"rendered entries: {rendered.entries!r}\nexpected: {expected_entry!r}"
    )
    # (a degraded slot would add its own marker line; that is not what this scenario is about)
    truncated = [line for line in rendered.markers if line.startswith("<!-- memfw:truncated")]
    assert not truncated, f"unexpected truncation marker: {truncated!r}"
    if kind == "forged":
        # THEN 那条记忆的正文以 `&lt;!--` 形式出现
        # 「条目正文里的 `<!--` 一律改写成 `&lt;!--`、`-->` 改写成 `--&gt;`」
        assert "&lt;!-- memfw:end --&gt;" in proc.stdout, proc.stdout
        assert "&lt;!-- memfw:context phase=start pack=x --&gt;" in proc.stdout, proc.stdout
        assert S.MARK_FORGED in proc.stdout, f"the forged-entry marker is gone:\n{proc.stdout!r}"
    else:
        # 「条目正文里 `\n` 以外的控制字符删掉」：BEL / ESC / CR（以及制表符）都不在了，换行保留
        for control in ("\x07", "\x1b", "\r", "\t"):
            assert control not in proc.stdout, f"{control!r} survived in stdout: {proc.stdout!r}"
        leftovers = [
            char
            for _, entry_lines in rendered.entries
            for line in entry_lines
            for char in line
            if unicodedata.category(char) == "Cc"
        ]
        assert not leftovers, f"control characters left in the entry: {leftovers!r}"
        # 换行保留：正文里的 `\n` 仍是条目的分界（上面已断言条目恰好这两行）
        assert S.MARK_ORCHID in proc.stdout, proc.stdout


def test_empty_vault(harness: Any) -> None:
    """
    Requirement: session-start 输出可注入的开场上下文
    Scenario: 空库
    """
    vault = harness.empty_vault()
    proc = harness.hook("session-start", "--root", vault, "--agent", AGENT)
    # THEN 退出码 0，stderr 为空
    S.assert_succeeded(proc)
    # THEN stdout 恰好两行：开始行和 `<!-- memfw:end -->`
    # 「一个条目都没有时，只输出开始行和结束行」
    # 规范缺口：没说最后一行有没有换行符；按「\n 分隔、末尾换行不另算一行」读
    lines = _lines(proc.stdout)
    assert len(lines) == 2, f"stdout must be exactly two lines, got {len(lines)}: {lines!r}"
    _assert_open_line(lines[0], proc)
    assert lines[1] == S.CONTEXT_CLOSE, f"second line: {lines[1]!r}"


# ---------------------------------------------------------------------------
# Requirement: 依赖 memory_context 的 phase，缺了就降级
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "switch",
    ["bool-false", *EXTENDED_OFF_AS_RAW_YAML.values()],
    ids=["bool-false", *EXTENDED_OFF_AS_RAW_YAML],
)
def test_extended_switched_off(harness: Any, switch: str) -> None:
    """
    Requirement: 依赖 memory_context 的 phase，缺了就降级
    Scenario: extended 未打开
    """
    if switch == "bool-false":
        vault = harness.vault(C.orchid_and_basalt(), extended=False)
    else:
        # 规范缺口：本规格只写了「`runtime.context.extended` 为 `false`」；非布尔值按关闭处理
        # 取自 extend-memory-context 规格「开关的读取与安全关闭」，所以同样期望 context_unavailable
        vault = harness.vault(C.orchid_and_basalt(), yaml_extra=switch)
    # WHEN 分别运行 session-start 和 closing
    for command in ("session-start", "closing"):
        proc = harness.hook(command, "--root", vault, "--agent", AGENT)
        # THEN 两次都退出码 0；stdout 是对应的固定提示行；stderr 恰好一行
        # `memfw-hook: degraded context_unavailable`
        S.assert_degraded(proc, "context_unavailable", command=command)


# ---------------------------------------------------------------------------
# Requirement: 隐私与字节上限
# ---------------------------------------------------------------------------


def test_local_private_does_not_appear(harness: Any) -> None:
    """
    Requirement: 隐私与字节上限
    Scenario: 本机私有不出现
    """
    private, shared = C.shared_and_private()
    assert private.privacy == "local-private" and S.MARK_PRIVATE in private.body
    assert shared.privacy == "shared" and S.MARK_ORCHID in shared.body
    vault = harness.vault([private, shared])
    common: tuple[Any, ...] = ("session-start", "--root", vault, "--agent", AGENT)
    # WHEN 分别在不设和设 `MEMFW_MCP_CLEARANCE=public,shared,local-private` 的环境里运行
    unset = harness.hook(*common, env=harness.env(MEMFW_MCP_CLEARANCE=None))
    wide = harness.hook(*common, env=harness.env(MEMFW_MCP_CLEARANCE="public,shared,local-private"))
    S.assert_succeeded(unset)
    S.assert_succeeded(wide)
    for label, proc in (("MEMFW_MCP_CLEARANCE unset", unset), ("MEMFW_MCP_CLEARANCE set", wide)):
        # THEN 两次 stdout 都不含 `synthetic-private-marker`
        # 「输出 SHALL NOT 含 `local-private` 或隐私不明的条目内容」：私有条目整个不出现
        leaked = f"{label}: private body in stdout:\n{proc.stdout!r}"
        assert S.MARK_PRIVATE not in proc.stdout, leaked
        assert "second body line of the private memory" not in proc.stdout, leaked
        # THEN 都含那条 `shared` 记忆
        rendered = _parse_context(proc)
        assert rendered.entries == [("m-0002", _rendered_entry("m-0002", C.BODY_ORCHID))], (
            f"{label}: entries: {rendered.entries!r}\nstdout: {proc.stdout!r}"
        )
    # 「环境变量 `MEMFW_MCP_CLEARANCE` SHALL 不影响 hook 命令」：两次输出逐字节相同
    assert unset.stdout.encode("utf-8") == wide.stdout.encode("utf-8"), (
        f"MEMFW_MCP_CLEARANCE changed the output.\nunset: {unset.stdout!r}\nset:   {wide.stdout!r}"
    )


@pytest.mark.parametrize(
    ("clearance", "expect"),
    [
        pytest.param("public", "public-only", id="public"),
        pytest.param(" Shared , public ", "full", id="shared-public-padded"),
        pytest.param("public,local-private", "bad_args", id="public-local-private"),
        pytest.param("local-private", "bad_args", id="local-private"),
        # 规范缺口：spec 写的是 `""`，按「空字符串参数」读
        pytest.param("", "bad_args", id="empty"),
        pytest.param("secret", "bad_args", id="secret"),
    ],
)
def test_clearance_can_only_narrow(harness: Any, clearance: str, expect: str) -> None:
    """
    Requirement: 隐私与字节上限
    Scenario: clearance 只能收窄
    """
    public = S.Memory(
        "m-0003",
        C.TITLE_PLAIN + " public",
        C.BODY_PLAIN,
        privacy="public",
        now="2026-01-02T03:04:07Z",
    )
    vault = harness.vault([*C.orchid_and_basalt(), public])
    common: tuple[Any, ...] = ("--root", vault, "--agent", AGENT)
    proc = harness.hook("session-start", *common, "--clearance", clearance)
    if expect == "bad_args":
        # THEN 后四次退出码 0，stderr 恰好一行 `memfw-hook: degraded bad_args`
        S.assert_degraded(proc, "bad_args", command="session-start")
        return
    # THEN 前两次正常输出（退出码 0、stderr 为空、第一行是开始行）
    S.assert_succeeded(proc)
    rendered = _parse_context(proc)
    _assert_open_line(rendered.open_line, proc)
    if expect == "public-only":
        # 规范缺口：「收窄到 public 后只剩 public 记忆、shared 记忆不出现」是从「只能给 public、
        # shared 的非空子集」推出来的，spec 没有明写过滤效果。
        # 「`--clearance` 只能给 `public`、`shared` 的非空子集」：收窄到 public 后只有 public 记忆
        assert rendered.ids == ["m-0003"], (
            f"entry ids with --clearance public: {rendered.ids!r}\nstdout: {proc.stdout!r}"
        )
        assert S.MARK_ORCHID not in proc.stdout and S.MARK_BASALT not in proc.stdout, (
            f"shared memories survived --clearance public:\n{proc.stdout!r}"
        )
    else:
        # ` Shared , public `：「逗号分隔，去空白、小写后比较」= 默认的 `public,shared`
        # → 三条都在，且和不带 --clearance 的输出逐字节相同
        assert sorted(rendered.ids) == ["m-0001", "m-0002", "m-0003"], (
            f"entry ids with --clearance {clearance!r}: {rendered.ids!r}\nstdout: {proc.stdout!r}"
        )
        reference = harness.hook("session-start", *common)
        S.assert_succeeded(reference)
        assert proc.stdout.encode("utf-8") == reference.stdout.encode("utf-8"), (
            f"--clearance {clearance!r} differs from the default clearance.\n"
            f"with:    {proc.stdout!r}\nwithout: {reference.stdout!r}"
        )


def test_over_limit_truncates_whole_entries(harness: Any) -> None:
    """
    Requirement: 隐私与字节上限
    Scenario: 超上限按条截断
    """
    memories = C.thirty_mixed_bodies()
    bodies = {memory.id: memory.body for memory in memories}
    assert len(bodies) == 30, sorted(bodies)
    vault = harness.vault(memories)
    # 规划方裁定 Q17/Q32（2026-12-06）：条目集合是同参数 MCP memory_context(v=2, phase="start",
    # policy="strict") 的响应条目（同 clearance），按 UTF-8 字节取最长前缀；不再拿 hook 自己在
    # --max-bytes 65536 下的输出当参照（Q17：hook 不传 limit_tokens，大上限不能比标准调用多给）。
    slots = mcp_start_entries(harness, vault)
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", AGENT, "--max-bytes", "2048", *LOAD_TIMEOUT
    )
    S.assert_succeeded(proc)
    # THEN stdout 不超过 2048 字节且是合法 UTF-8
    # (stdout was decoded strictly as UTF-8 by the runner: a half character would
    # have been an AssertionError before this line, so the bytes are valid UTF-8)
    assert S.utf8_len(proc.stdout) <= 2048, f"stdout is {S.utf8_len(proc.stdout)} bytes"
    rendered = _parse_context(proc)
    lines = rendered.lines
    # THEN 最后两行是 `<!-- memfw:truncated items=<n> -->`（n ≥ 1）和 `<!-- memfw:end -->`
    assert lines[-1] == S.CONTEXT_CLOSE, f"last line: {lines[-1]!r}"
    truncated = S.TRUNCATED_LINE.fullmatch(lines[-2])
    assert truncated, f"second to last line is not a truncated line: {lines[-2]!r}"
    removed = int(truncated.group(1))
    assert removed >= 1, f"items={removed}, expected at least one removed entry"
    assert rendered.markers == [lines[-2]], f"unexpected marker lines: {rendered.markers!r}"
    # THEN 保留下来的每个条目都是完整的
    _assert_entries_whole(rendered, bodies, proc)
    # Q32：保留的条目恰好是 MCP 响应条目序列的最长前缀，n = 响应条目数 - 保留条数
    assert_longest_prefix(proc, slots, 2048)


# ---------------------------------------------------------------------------
# 隐私与字节上限 -- the same scenario with many short memories and one long one:
# whatever the limit cuts away, every entry it keeps is whole
# ---------------------------------------------------------------------------

#: How many short anchor memories precede the long one (``_short_then_long``).
SHORT_COUNT = 30
#: The long memory's body: 6000 characters of mixed ASCII and CJK (10000 bytes), more
#: than any limit of ``OVER_LIMIT_CASES`` can hold, so that one is always cut away.
LONG_BODY = "ab合" * 2000
#: ``--max-bytes`` values: the minimum, one that holds every short entry of both kinds
#: but not the long one, and two wider ones that still cannot hold the long one.
OVER_LIMIT_CASES = ("1024", "1200", "2048", "4096")


def _short_then_long(kind: str) -> list[S.Memory]:
    """``SHORT_COUNT`` short shared anchor memories, then one long shared anchor memory.

    ``kind="mixed-text"``: every short body mixes ASCII and CJK.  ``kind=
    "control-characters"``: every short body starts with 160 BEL characters.  The public
    ``memory_context`` counts those characters (``core.used_tokens_est`` is the number of
    characters divided by four) while the hook deletes them when it renders (「条目正文里
    ``\\n`` 以外的控制字符删掉」), so such an entry is heavy in tokens and light in bytes:
    with a small ``--max-bytes`` the response the hook renders already lacks entries
    whose rendering would have fitted (observed on the delivery ``a755873e``).  Whether
    the response lacks entries or not, nothing it keeps may be rendered in part.
    """
    if kind == "plain-ascii":
        bodies = [f"s-{index:02d} plain synthetic short body" for index in range(SHORT_COUNT)]
    elif kind == "mixed-text":
        bodies = [f"s-{index:02d} 合成短正文" for index in range(SHORT_COUNT)]
    elif kind == "control-characters":
        bodies = ["\x07" * 160 + f"s-{index:02d}" for index in range(SHORT_COUNT)]
    else:
        raise AssertionError(f"test bug: no short bodies for kind {kind!r}")
    memories = [
        S.Memory(
            f"m-{index:04d}",
            f"Synthetic {kind} anchor {index:02d}",
            body,
            now=f"2026-01-02T03:{index // 60:02d}:{index % 60:02d}Z",
        )
        for index, body in enumerate(bodies)
    ]
    memories.append(
        S.Memory(
            f"m-{SHORT_COUNT:04d}",
            f"Synthetic long {kind} anchor",
            LONG_BODY,
            now="2026-01-03T00:00:00Z",
        )
    )
    return memories


SHORT_THEN_LONG: dict[str, list[S.Memory]] = {
    kind: _short_then_long(kind) for kind in ("plain-ascii", "mixed-text", "control-characters")
}


@pytest.fixture(scope="module")
def short_then_long_vaults(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """One synthetic vault per ``kind`` of ``SHORT_THEN_LONG``, built once per module.

    ``session-start`` only reads a vault, so every parametrisation can run against the
    same files while each node keeps its own ``harness`` (isolated ``HOME`` /
    ``XDG_STATE_HOME``); a vault costs ``SHORT_COUNT + 1`` runs of ``memfw add``.
    """
    root = tmp_path_factory.mktemp("anh-short-long")
    template = anh_fixtures.template_vault(tmp_path_factory)
    return {
        kind: S.make_vault(
            root,
            f"vault-{kind}",
            template=template,
            memories=memories,
            yaml_extra=S.context_block(),
            home=root / "home",
            extra_env={"TMPDIR": str(S.scratch_dir(root, "tmp"))},
        )
        for kind, memories in SHORT_THEN_LONG.items()
    }


def _rendered_text(body: str) -> str:
    """The body as the spec's format shows it: 「条目正文里的 ``<!--`` 一律改写成 ``&lt;!--``、
    ``-->`` 改写成 ``--&gt;`` … 条目正文里 ``\\n`` 以外的控制字符删掉」."""
    kept = "".join(ch for ch in body if ch == "\n" or unicodedata.category(ch) != "Cc")
    return kept.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def _restored_body(entry_lines: list[str]) -> str:
    """The body read back out of the rendered lines of one entry.

    The format of ``_rendered_entry`` undone: the text after ``- [<id>] ``, then every
    continuation line without its two leading spaces.  Exact for bodies that contain no
    literal ``&lt;!--`` / ``--&gt;`` (none of the suite's does).
    """
    first = entry_lines[0]
    body = "\n".join([first[first.index("] ") + 2 :], *(line[2:] for line in entry_lines[1:])])
    return body.replace("&lt;!--", "<!--").replace("--&gt;", "-->")


def _assert_entries_whole(rendered: Rendered, bodies: dict[str, str], proc: S.Proc) -> None:
    """「SHALL NOT 截断半个条目」 / 「保留下来的每个条目都是完整的」.

    Every rendered entry must be, line for line, the spec's rendering of the body as it
    was written.  The message of a failure says whether what was rendered is a strict
    prefix of the body, i.e. a half entry.
    """
    for entry_id, lines in rendered.entries:
        expected_text = _rendered_text(bodies[entry_id])
        restored = _restored_body(lines)
        expected = _rendered_entry(entry_id, expected_text)
        assert lines == expected, (
            f"entry {entry_id} is not rendered whole: {len(restored)} characters were rendered, "
            f"the body has {len(expected_text)}; the rendered text is a strict prefix of the "
            f"body: {expected_text.startswith(restored)}\n"
            f"rendered (first 120 characters of each line): {[line[:120] for line in lines]!r}\n"
            f"expected (first 120 characters of each line): {[line[:120] for line in expected]!r}\n"
            f"{proc.explain()}"
        )


#: The truncation tests do not test the hard timeout; they give the largest legal
#: ``--timeout`` (「可用 --timeout 设为 0.2–5.0 秒」) so that a loaded machine (r2: load 80-130)
#: does not turn them into ``timeout`` degradations that hide the truncation result.
LOAD_TIMEOUT = ("--timeout", "5.0")
#: The clearance of the reference MCP call: the hook's default clearance (「运行时命令的
#: clearance SHALL 默认是 public,shared」), given to ``memfw-mcp`` as its server clearance.
MCP_REFERENCE_CLEARANCE = "public,shared"
#: The reference call of 规划方裁定 Q17/Q32: the parameters the spec lists for the hook
#: (``v=2``, ``phase``, ``policy: "strict"``), no ``limit_tokens``, no ``slot_budgets``.
MCP_REFERENCE_ARGUMENTS = {"v": 2, "phase": "start", "policy": "strict"}


def mcp_start_entries(harness: Any, vault: Path) -> list[tuple[str, list[tuple[str, str]]]]:
    """``[(slot name, [(entry id, entry text), ...]), ...]`` of the reference MCP call.

    规划方裁定 Q32: the expected entries come from the public MCP ``memory_context(v=2,
    phase="start", policy="strict")`` on the same synthetic vault with the same clearance,
    in slot order and in order within a slot, without the entries the response lists in
    ``truncated_ids``.  A degraded slot is a broken premise (the vaults here have none).
    """
    server = harness.server(vault, env={"MEMFW_MCP_CLEARANCE": MCP_REFERENCE_CLEARANCE})
    payload = S.assert_tool_ok(server.call("memory_context", dict(MCP_REFERENCE_ARGUMENTS)))
    assert isinstance(payload, dict) and isinstance(payload.get("slots"), list), (
        f"test premise: the reference memory_context reply has no slots list: {payload!r}"
    )
    slots: list[tuple[str, list[tuple[str, str]]]] = []
    for slot in payload["slots"]:
        assert not slot.get("degraded"), f"test premise: the reference slot is degraded: {slot!r}"
        dropped = set(slot.get("truncated_ids") or [])
        entries = [
            (entry["id"], entry["text"]) for entry in slot["entries"] if entry["id"] not in dropped
        ]
        slots.append((slot["name"], entries))
    return slots


def expected_context_lines(
    open_line: str, slots: list[tuple[str, list[tuple[str, str]]]], kept: int
) -> list[str]:
    """The spec's rendering of the first ``kept`` reference entries (规划方裁定 Q32).

    Slot headers only above slots that keep an entry; ``<!-- memfw:truncated items=<n> -->``
    before the end line only when entries were removed (「没有发生截断时不输出截断行」).
    """
    total = sum(len(entries) for _, entries in slots)
    lines = [open_line]
    left = kept
    for name, entries in slots:
        taken = entries[:left]
        left -= len(taken)
        if taken:
            lines.append(f"## {name}")
            for entry_id, text in taken:
                lines.extend(_rendered_entry(entry_id, _rendered_text(text)))
    if kept < total:
        lines.append(f"<!-- memfw:truncated items={total - kept} -->")
    lines.append(S.CONTEXT_CLOSE)
    return lines


def _byte_size(lines: list[str], *, trailing_newline: bool) -> int:
    """UTF-8 bytes of ``lines`` joined by ``\n`` (plus one final ``\n`` when the output has it)."""
    return sum(S.utf8_len(line) + 1 for line in lines) - (0 if trailing_newline else 1)


def assert_longest_prefix(
    proc: S.Proc, slots: list[tuple[str, list[tuple[str, str]]]], limit: int
) -> None:
    """规划方裁定 Q32: the kept entries are the longest prefix of the reference entries
    that fits ``limit`` together with the truncated line and the end line; one more entry
    would not fit; ``n`` is the number of reference entries minus the kept ones.

    Compared line for line against the rendering of that prefix; the trailing newline
    convention is the one the output itself uses (规范缺口, unchanged since rev9).
    """
    lines = _parse_context(proc).lines
    trailing = proc.stdout.endswith("\n")
    # 字节模型自检：行与行之间恰好一个 `\n`，下面的字节数才有意义
    assert S.utf8_len(proc.stdout) == _byte_size(lines, trailing_newline=trailing), (
        f"stdout is {S.utf8_len(proc.stdout)} bytes, the lines model says "
        f"{_byte_size(lines, trailing_newline=trailing)}"
    )
    total = sum(len(entries) for _, entries in slots)
    kept = 0
    while kept < total and _byte_size(
        expected_context_lines(lines[0], slots, kept + 1), trailing_newline=trailing
    ) <= limit:
        kept += 1
    expected = expected_context_lines(lines[0], slots, kept)
    reference_ids = [entry_id for _, entries in slots for entry_id, _ in entries]
    got_ids = _parse_context(proc).ids
    assert lines == expected, (
        f"--max-bytes {limit}: the output is not the longest prefix of the reference MCP "
        f"memory_context(v=2, phase=start, policy=strict) entries that fits (规划方裁定 Q32).\n"
        f"reference entries: {total} ({reference_ids[:4]!r}…); expected to keep {kept} "
        f"({_byte_size(expected, trailing_newline=trailing)} bytes), the output keeps "
        f"{len(got_ids)} ({got_ids[-3:]!r}) in {S.utf8_len(proc.stdout)} bytes\n"
        f"expected last lines: {[line[:80] for line in expected[-3:]]!r}\n"
        f"output last lines:   {[line[:80] for line in lines[-3:]]!r}\n"
        f"{proc.explain()}"
    )


@pytest.mark.parametrize("limit", OVER_LIMIT_CASES)
@pytest.mark.parametrize("kind", sorted(SHORT_THEN_LONG))
def test_over_limit_kept_entries_are_whole(
    harness: Any, short_then_long_vaults: dict[str, Path], kind: str, limit: str
) -> None:
    """Every kept entry is whole, and the kept ones are a prefix of the reference order.

    This test does not ask whether entries that would have fitted were deleted;
    its sibling ``test_over_limit_keeps_every_entry_that_fits`` does.

    Requirement: 隐私与字节上限
    Scenario: 超上限按条截断
    """
    vault = short_then_long_vaults[kind]
    bodies = {memory.id: memory.body for memory in SHORT_THEN_LONG[kind]}
    # 规划方裁定 Q32：参照是同参数 MCP 调用的响应条目（不再是 hook 在 65536 下的输出）
    slots = mcp_start_entries(harness, vault)
    reference_ids = [entry_id for _, entries in slots for entry_id, _ in entries]
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", AGENT, "--max-bytes", limit, *LOAD_TIMEOUT
    )
    S.assert_succeeded(proc)
    rendered = _parse_context(proc)
    # THEN 保留下来的每个条目都是完整的（先查：半条目是最严重的失败）
    _assert_entries_whole(rendered, bodies, proc)
    # THEN stdout 不超过 <上限> 字节且是合法 UTF-8
    assert S.utf8_len(proc.stdout) <= int(limit), (
        f"stdout is {S.utf8_len(proc.stdout)} bytes, --max-bytes {limit}"
    )
    # 保留下来的是参照顺序的一段前缀（「从末尾整条删掉条目」）
    kept = rendered.ids
    assert kept == reference_ids[: len(kept)], (
        f"kept ids {kept[-3:]!r} are not a prefix of the reference order {reference_ids[:3]!r}…"
    )
    lines = rendered.lines
    if len(kept) < len(reference_ids):
        # 有删除：最后两行是 truncated 行和结束行，items=<n> 等于缺失的条数
        truncated = S.TRUNCATED_LINE.fullmatch(lines[-2])
        assert truncated, f"second to last line is not a truncated line: {lines[-2]!r}"
        assert int(truncated.group(1)) == len(reference_ids) - len(kept), (
            f"items={truncated.group(1)} but {len(reference_ids) - len(kept)} reference "
            f"entries are missing"
        )
        assert rendered.markers == [lines[-2]], f"unexpected marker lines: {rendered.markers!r}"
    else:
        # Q32：「没有发生截断时不输出截断行」
        assert not rendered.markers, f"nothing was removed, yet: {rendered.markers!r}"


#: The limits of the longest-prefix test: those of ``OVER_LIMIT_CASES`` plus the maximum,
#: where 规划方裁定 Q17 says the hook gives exactly the reference entries (a hook that
#: passes ``--max-bytes`` on as ``limit_tokens`` gives more there).
LONGEST_PREFIX_CASES = (*OVER_LIMIT_CASES, "65536")


@pytest.mark.parametrize("limit", LONGEST_PREFIX_CASES)
@pytest.mark.parametrize("kind", sorted(SHORT_THEN_LONG))
def test_over_limit_keeps_every_entry_that_fits(
    harness: Any, short_then_long_vaults: dict[str, Path], kind: str, limit: str
) -> None:
    """
    Requirement: 隐私与字节上限
    Scenario: 超上限按条截断
    """
    # 规划方裁定 Q17 / Q32（2026-12-06）：hook 不传 limit_tokens / slot_budgets，条目集合与同参数的
    # MCP memory_context 调用相同；保留的是响应条目序列的最长前缀（连同 truncated 行和结束行放得下，
    # 再多一条就放不下），n = 响应条目数 - 保留条数。普通 / 中文 / 控制字符三组数据都测。
    # rev9：交付 a755873e 把 --max-bytes 的数值当 limit_tokens 传，控制字符数据在小上限下多删、
    # 大上限下比标准调用多给。
    vault = short_then_long_vaults[kind]
    slots = mcp_start_entries(harness, vault)
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", AGENT, "--max-bytes", limit, *LOAD_TIMEOUT
    )
    S.assert_succeeded(proc)
    assert S.utf8_len(proc.stdout) <= int(limit), (
        f"stdout is {S.utf8_len(proc.stdout)} bytes, --max-bytes {limit}"
    )
    assert_longest_prefix(proc, slots, int(limit))


@pytest.mark.parametrize(
    ("limit", "accepted"),
    [
        pytest.param("1023", False, id="below-minimum"),
        pytest.param("65537", False, id="above-maximum"),
        pytest.param("abc", False, id="not-a-number"),
        pytest.param("1024", True, id="minimum"),
        pytest.param("65536", True, id="maximum"),
    ],
)
def test_byte_limit_out_of_range(harness: Any, limit: str, accepted: bool) -> None:
    """
    Requirement: 隐私与字节上限
    Scenario: 字节上限越界
    """
    vault = harness.vault(C.orchid_and_basalt())
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", AGENT, "--max-bytes", limit, *LOAD_TIMEOUT
    )
    if not accepted:
        # THEN 每次都按 `bad_args` 降级
        S.assert_degraded(proc, "bad_args", command="session-start")
        return
    # 「默认 8192，可设 1024–65536」：两端合法 → 正常输出上下文
    S.assert_succeeded(proc)
    rendered = _parse_context(proc)
    _assert_open_line(rendered.open_line, proc)
    assert rendered.ids == ["m-0001", "m-0002"], f"entry ids: {rendered.ids!r}"
    assert not rendered.markers, f"the small vault was truncated at --max-bytes {limit}"
    assert S.utf8_len(proc.stdout) <= int(limit), (
        f"stdout is {S.utf8_len(proc.stdout)} bytes, --max-bytes {limit}"
    )
