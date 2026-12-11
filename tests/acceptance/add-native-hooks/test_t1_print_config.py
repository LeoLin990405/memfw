"""T1 -- ``memfw hook print-config`` only prints a suggested hook configuration.

Requirement ``print-config 只打印建议的钩子配置`` of ``specs/agent-hooks/spec.md``:

* ``test_claude_code_snippet``               -- Scenario ``Claude Code 片段`` (plus the
  ``--root`` / ``--memfw-bin`` / framework ``timeout`` sentences of the text)
* ``test_merge_example_with_existing_hooks`` -- Scenario ``和现有钩子共存的合并示例``
* ``test_examples_for_each_agent``           -- both examples for every agent (``codex``
  and ``gemini-cli`` included; the requirement text applies to every agent)
* ``test_writes_no_files``                   -- Scenario ``不写任何文件``
* ``test_help_offers_no_write_option``       -- the same scenario, the ``--help`` sentence
* ``test_root_with_spaces``                  -- Scenario ``root 里有空格``
* ``test_unknown_agent``                     -- Scenario ``未知 agent`` (plus usage errors)

``print-config`` may read nothing but the adapter package's own declarations
and templates, so no test here builds a vault: every ``--root`` is a synthetic
path that does not exist.  Agents, paths and hook commands are invented.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

# 0.8.2 integration (audit int082a): print-config needs the separate agent-native
# adapter wheel. Usage errors caught before the adapter loads still run without it.
NEEDS_ADAPTER = pytest.mark.skipif(
    S.agent_native_adapter_missing(), reason=S.AGENT_NATIVE_MISSING_REASON
)

#: The one stderr line of ``print-config`` for a ``verified: false`` agent.
UNVERIFIED_NOTE = f"note: unverified capabilities ({S.VERIFY_NOTE_FRAGMENT})"

#: A made-up ``--memfw-bin`` value (no file is needed: print-config only prints).
MEMFW_BIN = "/synthetic/bin/memfw"

EXAMPLES = ("snippet", "merge")

# 规范缺口：spec 只给了带空格的 root；带单引号、双引号、`$` 的三种是同类边界
# （「按 shell 规则加引号写进去」必须对 shell 特殊字符也成立）。spec 的例子是 /tmp 下的字面路径，
# 其余四个取测试自己的临时目录（引号和 `$` 的覆盖面不变，不在临时目录以外点名任何真实路径）。
SPEC_SPACE_ROOT = "/tmp/synthetic vault"
SPACE_ROOT_IDS = ("space", "single-quote", "double-quote", "dollar", "mixed")


def _space_roots(harness: Any) -> dict[str, str]:
    """``id -> root`` of the ``root 里有空格`` cases."""
    base = harness.tmp_path / "synthetic"
    return {
        "space": SPEC_SPACE_ROOT,
        "single-quote": str(base / "'vault'"),
        "double-quote": str(base / '"vault"'),
        "dollar": str(base / "$vault"),
        "mixed": str(base / "'$v \"x"),
    }


# -- helpers of this module (the shared modules are not touched) ----------------------


def _json_stdout(proc: S.Proc) -> dict[str, Any]:
    """The stdout of ``print-config`` as a JSON object (not valid JSON is an assertion)."""
    try:
        document = json.loads(proc.stdout)
    except ValueError as exc:
        raise AssertionError(
            f"print-config stdout is not valid JSON ({exc}); first bytes: {proc.stdout[:600]!r}"
        ) from None
    assert isinstance(document, dict), (
        f"print-config stdout must be a JSON object, got {type(document).__name__}: "
        f"{proc.stdout[:600]!r}"
    )
    return document


def _words(command: str, proc: S.Proc) -> list[str]:
    """``command`` split by ``/bin/sh`` itself (quotes, escapes, expansions)."""
    try:
        return S.shell_words(command)
    except AssertionError as exc:
        raise AssertionError(
            f"hook command is not a valid shell string: {command!r}\n{proc.explain()}"
        ) from exc


def _option_value(command: str, option: str, proc: S.Proc) -> str | None:
    """The value of ``option`` in ``command`` as the shell hands it over.

    Parsed by ``/bin/sh`` (``set --``), not by ``shlex``: ``shlex`` ignores
    ``$``-expansion, so a ``--root`` printed inside double quotes would look
    right to it although a real shell expands it.
    """
    try:
        return S.shell_value(command, option)
    except AssertionError as exc:
        raise AssertionError(
            f"hook command is not a valid shell string: {command!r}\n{proc.explain()}"
        ) from exc


def _hook_subcommand(command: str, proc: S.Proc) -> str | None:
    """The runtime command ``command`` runs when it is ``<memfw bin> hook <command> ...``."""
    words = _words(command, proc)
    if len(words) >= 3 and words[1] == "hook" and words[2] in S.RUNTIME_COMMANDS:
        return words[2]
    return None


def _assert_memfw_command(command: str, agent: str, proc: S.Proc) -> str:
    """``command`` is a memfw hook command carrying ``--agent <agent>``; returns its sub-command."""
    words = _words(command, proc)
    assert len(words) >= 3 and words[1] == "hook" and words[2] in S.RUNTIME_COMMANDS, (
        f"not a memfw hook command (expected '<memfw bin> hook <command> ...'): {command!r}\n"
        f"{proc.explain()}"
    )
    value = _option_value(command, "--agent", proc)
    assert value == agent, (
        f"every command must carry --agent {agent!r}; parsed --agent value: {value!r} "
        f"in {command!r}"
    )
    return words[2]


def _section(hooks: Any, event: str, proc: S.Proc) -> list[Any]:
    """The hook list under ``hooks[event]`` (a missing key is an assertion failure)."""
    assert isinstance(hooks, dict), f"'hooks' must be an object: {hooks!r}\n{proc.explain()}"
    assert event in hooks, (
        f"the printed config has no {event!r} key; keys: {sorted(hooks)}\n"
        f"stdout: {proc.stdout[:800]!r}"
    )
    section = hooks[event]
    assert isinstance(section, list), f"hooks.{event} must be a list: {section!r}"
    return section


def _memfw_commands(node: Any, proc: S.Proc) -> dict[str, list[str]]:
    """``runtime command -> hook commands under ``node`` that run it``."""
    found: dict[str, list[str]] = {}
    for command in S.parse_hook_config_commands(node):
        sub = _hook_subcommand(command, proc)
        if sub is not None:
            found.setdefault(sub, []).append(command)
    return found


#: Framework timeout fields by unit: the key names the hook frameworks use,
#: with the factor that turns them into seconds.
TIMEOUT_KEYS_SECONDS = {
    "timeout": 1.0,
    "timeout_s": 1.0,
    "timeout_sec": 1.0,
    "timeout_secs": 1.0,
    "timeout_seconds": 1.0,
    "timeout_ms": 0.001,
    "timeout_millis": 0.001,
    "timeout_milliseconds": 0.001,
}


def _numeric_timeouts(node: Any) -> list[tuple[str, float]]:
    """``(key, seconds)`` of every numeric timeout field anywhere below ``node``.

    Only keys whose unit is clear from the name are read (see ``TIMEOUT_KEYS_SECONDS``);
    a ``timeout_minutes`` or an unlabelled number under another name is not
    guessed.
    """
    found: list[tuple[str, float]] = []

    def walk(current: Any) -> None:
        if isinstance(current, dict):
            for key, value in current.items():
                if (
                    key in TIMEOUT_KEYS_SECONDS
                    and isinstance(value, (int, float))
                    and not isinstance(value, bool)
                ):
                    found.append((key, float(value) * TIMEOUT_KEYS_SECONDS[key]))
                else:
                    walk(value)
        elif isinstance(current, list):
            for item in current:
                walk(item)

    walk(node)
    return found


def _assert_framework_timeout_above_memfw_timeout(document: Any, proc: S.Proc) -> None:
    """钩子框架自己的超时字段（如果模板有）SHALL 大于 memfw 的 ``--timeout``.

    Every numeric ``timeout`` of the printed document (the hook framework's own
    field) must exceed every memfw ``--timeout`` of its commands -- the default
    2.0 s where the command does not carry the option.
    """
    framework = _numeric_timeouts(document)
    if not framework:
        return
    # 规范缺口：模板里超时字段叫什么、放在哪里没写进 spec；只认名字里带单位的键
    # （见 TIMEOUT_KEYS_SECONDS）。
    memfw_timeouts: list[float] = []
    for command in S.parse_hook_config_commands(document):
        if _hook_subcommand(command, proc) is None:
            continue
        raw = _option_value(command, "--timeout", proc)
        if raw is None:
            memfw_timeouts.append(S.DEFAULT_TIMEOUT_S)
            continue
        try:
            memfw_timeouts.append(float(raw))
        except ValueError:
            raise AssertionError(
                f"--timeout value in a printed command is not a number: {raw!r} in {command!r}"
            ) from None
    assert memfw_timeouts, f"a framework timeout but no memfw command: {document!r}"
    assert min(seconds for _, seconds in framework) > max(memfw_timeouts), (
        f"the hook framework's timeout {framework} must be greater than memfw's --timeout "
        f"{memfw_timeouts}; commands: {S.parse_hook_config_commands(document)}"
    )


def _assert_printed_config_shape(proc: S.Proc) -> dict[str, Any]:
    """Exit 0, the ``note: unverified`` line on stderr, valid JSON, top-level ``hooks`` only."""
    assert proc.returncode == 0, f"print-config must exit 0:\n{proc.explain()}"
    assert proc.stderr == UNVERIFIED_NOTE + "\n", (
        f"stderr must be exactly one line {UNVERIFIED_NOTE!r}:\n{proc.explain()}"
    )
    document = _json_stdout(proc)
    assert set(document) == {"hooks"}, (
        f"top-level keys must be exactly ['hooks']: {sorted(document)}"
    )
    return document


# -- Scenario: Claude Code 片段 ---------------------------------------------------------


@pytest.mark.parametrize("variant", ("default", "root", "memfw-bin"))
@NEEDS_ADAPTER
def test_claude_code_snippet(harness: Any, variant: str) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: Claude Code 片段
    """
    args: list[object] = ["--agent", "claude-code"]
    root = harness.tmp_path / "synthetic-vault"
    if variant == "root":
        args += ["--root", root]
    elif variant == "memfw-bin":
        args += ["--memfw-bin", MEMFW_BIN]

    # WHEN 运行 memfw hook print-config --agent claude-code
    proc = harness.hook("print-config", *args)
    # THEN 退出码 0；stderr 恰好一行以 note: unverified 开头（整行见 UNVERIFIED_NOTE）；
    # stdout 是合法 JSON，顶层只有 hooks
    document = _assert_printed_config_shape(proc)
    hooks = document["hooks"]
    assert isinstance(hooks, dict), f"'hooks' must be an object: {hooks!r}"

    # ...；hooks.SessionStart 里的命令以 memfw hook session-start 开头，
    # 含 --agent claude-code 和 <vault>
    start = S.parse_hook_config_commands(_section(hooks, "SessionStart", proc))
    assert start, f"hooks.SessionStart carries no command: {hooks['SessionStart']!r}"
    expected_bin = MEMFW_BIN if variant == "memfw-bin" else "memfw"
    # 命令里的 --root 默认写占位 <vault>；给了 --root 就按 shell 规则加引号写进去
    expected_root = str(root) if variant == "root" else "<vault>"
    for command in start:
        # 「--memfw-bin 默认 memfw」: what the shell hands over is the executable
        # ``expected_bin``; spec says nothing about how the printed text quotes it
        # (rev9: the delivery prints ``'/synthetic/bin/memfw'`` in shell quotes, which
        # is correct -- a raw ``startswith`` on the printed text was an over-assertion).
        words = _words(command, proc)
        assert words[:3] == [expected_bin, "hook", "session-start"], (
            f"the command must parse (shell rules) to {expected_bin!r} hook session-start, "
            f"got {words[:3]!r}: {command!r}\n{proc.explain()}"
        )
        if variant == "default":
            # ... 里的命令以 `memfw hook session-start` 开头：for the default executable the
            # spec's wording is literal (rev9 adversarial review: keep it for this variant)
            assert command.startswith("memfw hook session-start"), (
                f"the printed command must start with 'memfw hook session-start': {command!r}"
            )
        assert _assert_memfw_command(command, "claude-code", proc) == "session-start"
        root_value = _option_value(command, "--root", proc)
        assert root_value == expected_root, (
            f"--root must parse back to {expected_root!r}, got {root_value!r} in {command!r}"
        )
        if variant == "default":
            assert "<vault>" in command, f"the placeholder <vault> is missing in: {command!r}"

    # ...；没有 PreCompact 键（样例里它是 unknown）
    assert "PreCompact" not in hooks, (
        f"hooks.PreCompact must be absent (unknown event): {sorted(hooks)}"
    )
    # session_end 只在 --include-unverified 时出现
    assert "SessionEnd" not in hooks, (
        f"hooks.SessionEnd must be absent without --include-unverified: {sorted(hooks)}"
    )
    # The snippet carries nothing but memfw's hooks
    # (UserPromptSubmit -> codegraph is the merge example's).
    for command in S.parse_hook_config_commands(document):
        _assert_memfw_command(command, "claude-code", proc)

    # 钩子框架自己的超时字段（如果模板有）SHALL 大于 memfw 的 --timeout
    _assert_framework_timeout_above_memfw_timeout(document, proc)


# -- Scenario: 和现有钩子共存的合并示例 --------------------------------------------------


@pytest.mark.parametrize("unverified", (True, False), ids=("with-flag", "without-flag"))
@NEEDS_ADAPTER
def test_merge_example_with_existing_hooks(harness: Any, unverified: bool) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: 和现有钩子共存的合并示例
    """
    args: list[object] = ["--agent", "claude-code", "--example", "merge"]
    if unverified:
        args.append("--include-unverified")

    # WHEN 运行 memfw hook print-config --agent claude-code --example merge
    # --include-unverified（另一组不带 --include-unverified）
    proc = harness.hook("print-config", *args)
    assert proc.returncode == 0, f"print-config must exit 0:\n{proc.explain()}"
    assert proc.stderr == UNVERIFIED_NOTE + "\n", (
        f"stderr must be exactly one line {UNVERIFIED_NOTE!r}:\n{proc.explain()}"
    )
    # THEN stdout 是合法 JSON
    document = _json_stdout(proc)
    assert isinstance(document.get("hooks"), dict), (
        f"'hooks' must be an object: {document.get('hooks')!r}\nstdout: {proc.stdout[:800]!r}"
    )
    hooks = document["hooks"]

    # ...；hooks.UserPromptSubmit 恰好一项，命令是 codegraph prompt-hook（合并后原样保留）
    existing = _section(hooks, "UserPromptSubmit", proc)
    assert len(existing) == 1, f"hooks.UserPromptSubmit must have exactly one item: {existing!r}"
    assert S.parse_hook_config_commands(existing) == ["codegraph prompt-hook"], (
        "hooks.UserPromptSubmit commands must be exactly ['codegraph prompt-hook']: "
        f"{S.parse_hook_config_commands(existing)!r}"
    )

    if unverified:
        # ...；hooks.SessionStart 含 memfw 的 session-start 命令；
        # hooks.PreCompact 含 memfw 的 closing 命令；
        # hooks.SessionEnd 含 memfw 的 ingest-conversation 命令
        for event, sub in (
            ("SessionStart", "session-start"),
            ("PreCompact", "closing"),
            ("SessionEnd", "ingest-conversation"),
        ):
            found = _memfw_commands(_section(hooks, event, proc), proc)
            assert found.get(sub), f"hooks.{event} has no memfw {sub} command; found: {found}"
    else:
        # session_end 只在 --include-unverified 时出现；PreCompact 是 unknown 的事件，同样只在
        # --include-unverified 时出现（只包含 stdout_injects_context: true 的事件）
        assert "SessionEnd" not in hooks, f"hooks.SessionEnd must be absent: {sorted(hooks)}"
        assert "PreCompact" not in hooks, f"hooks.PreCompact must be absent: {sorted(hooks)}"
        assert _memfw_commands(_section(hooks, "SessionStart", proc), proc).get("session-start"), (
            "hooks.SessionStart has no memfw session-start command"
        )

    # 每条命令都带 --agent <name>
    for command in S.parse_hook_config_commands(document):
        if _hook_subcommand(command, proc) is not None:
            _assert_memfw_command(command, "claude-code", proc)
    _assert_framework_timeout_above_memfw_timeout(document, proc)


# 规范缺口：spec 只对 claude-code 的片段写了「stdout 是合法 JSON，顶层只有 hooks」；
# codex / gemini-cli 的输出格式没有写（proposal 说别家的格式「在能力表里登记为待核对」）。
# 所以 claude-code 按 JSON 形状断言；另两家只断言 spec 对每家都成立的文本层内容：
# 退出码 0、stderr 是 note 行、命令里有 memfw hook session-start、--agent <name> 和 <vault>。
@pytest.mark.parametrize("example", EXAMPLES)
@pytest.mark.parametrize("agent", S.SAMPLE_AGENTS)
@NEEDS_ADAPTER
def test_examples_for_each_agent(harness: Any, agent: str, example: str) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: 和现有钩子共存的合并示例
    """
    proc = harness.hook("print-config", "--agent", agent, "--example", example)
    if agent != "claude-code":
        assert proc.returncode == 0, f"print-config must exit 0:\n{proc.explain()}"
        assert proc.stderr == UNVERIFIED_NOTE + "\n", (
            f"stderr must be exactly one line {UNVERIFIED_NOTE!r}:\n{proc.explain()}"
        )
        # session_start 事件配 memfw hook session-start；每条命令都带 --agent <name>；
        # 命令里的 --root 默认写占位 <vault>
        for needle in ("hook session-start", f"--agent {agent}", "<vault>"):
            assert needle in proc.stdout, (
                f"the {example} example for {agent} lacks {needle!r}:\n{proc.explain()}"
            )
        return
    document = _assert_printed_config_shape(proc)
    commands = [
        command
        for command in S.parse_hook_config_commands(document)
        if _hook_subcommand(command, proc) is not None
    ]
    assert commands, (
        f"the {example} example for {agent} carries no memfw hook command: "
        f"{S.parse_hook_config_commands(document)!r}\n{proc.explain()}"
    )
    for command in commands:
        # 每条命令都带 --agent <name>；命令里的 --root 默认写占位 <vault>
        _assert_memfw_command(command, agent, proc)
        root_value = _option_value(command, "--root", proc)
        assert root_value == "<vault>", (
            f"--root must be the placeholder <vault>, got {root_value!r}"
        )
    _assert_framework_timeout_above_memfw_timeout(document, proc)


# -- Scenario: 不写任何文件 ------------------------------------------------------------


@pytest.mark.parametrize("example", EXAMPLES)
@pytest.mark.parametrize("agent", S.SAMPLE_AGENTS)
@NEEDS_ADAPTER
def test_writes_no_files(harness: Any, agent: str, example: str) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: 不写任何文件
    """
    # GIVEN 隔离的 HOME、XDG_STATE_HOME，当前目录是空的临时目录（合成的 agent 设置给 HOME
    # 一点内容，它们也必须不变）
    settings = harness.fake_agent_settings()
    cwd = harness.cwd()
    assert not list(cwd.iterdir()), "the working directory must start empty"
    roots = {
        "HOME": harness.home,
        "XDG_STATE_HOME": harness.xdg_state,
        "cwd": cwd,
        "TMPDIR": harness.tmp,
    }
    before = {label: S.fingerprint(path) for label, path in roots.items()}

    # WHEN 对三家各运行一次 print-config（两种 --example）
    proc = harness.hook("print-config", "--agent", agent, "--example", example, cwd=cwd)
    assert proc.returncode == 0, f"print-config must exit 0:\n{proc.explain()}"
    assert proc.stderr == UNVERIFIED_NOTE + "\n", (
        f"stderr must be exactly one line {UNVERIFIED_NOTE!r}:\n{proc.explain()}"
    )
    assert proc.stdout, f"print-config printed nothing:\n{proc.explain()}"

    # THEN 这几处都没有新文件
    for label, path in roots.items():
        S.assert_fingerprint_unchanged(before[label], S.fingerprint(path), label)
    for rel, fingerprint in settings.items():
        S.assert_fingerprint_unchanged(fingerprint, S.fingerprint(harness.home / rel), rel)
    assert not harness.state_dir.exists(), (
        f"print-config created the hook state directory: {harness.state_dir}"
    )


@NEEDS_ADAPTER
def test_help_offers_no_write_option(harness: Any) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: 不写任何文件
    """
    proc = harness.hook("print-config", "--help")
    assert proc.returncode == 0, f"print-config --help must exit 0:\n{proc.explain()}"
    assert proc.stdout, f"print-config --help printed nothing:\n{proc.explain()}"
    # ...；命令选项里没有任何「写入」「安装」类选项
    # （--help 文本里不出现 --write、--install、--apply）
    for option in ("--write", "--install", "--apply"):
        assert option not in proc.stdout, (
            f"print-config --help mentions the write / install option {option!r}:\n{proc.stdout}"
        )
    # 正对照：spec 列出的选项都在帮助里（否则上面的「不出现」可以是空帮助文本）
    for option in ("--agent", "--root", "--memfw-bin", "--example", "--include-unverified"):
        assert option in proc.stdout, (
            f"print-config --help does not list {option!r}:\n{proc.stdout}"
        )


# -- Scenario: root 里有空格 -----------------------------------------------------------


# The scenario names no agent; its JSON wording is the Claude Code one (the only
# output format the spec fixes), so the shell-quoting check runs for claude-code.
@pytest.mark.parametrize("case_id", SPACE_ROOT_IDS)
@NEEDS_ADAPTER
def test_root_with_spaces(harness: Any, case_id: str) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: root 里有空格
    """
    root = _space_roots(harness)[case_id]
    # print-config「SHALL NOT 读或写任何文件」：--root 指向的路径跑前跑后都不存在
    # （spec 例子里的 /tmp 字面路径，或测试临时目录下的那一个）。
    named = Path(SPEC_SPACE_ROOT if case_id == "space" else harness.tmp_path / "synthetic")
    assert not named.exists(), f"environment: {named} exists before the test"
    # WHEN 以 --root "/tmp/synthetic vault" 运行（再并上单引号 / 双引号 / $ / 混合的 root）
    proc = harness.hook("print-config", "--agent", "claude-code", "--root", root)
    assert not named.exists(), (
        f"print-config created {named}, a --root it may only print:\n{proc.explain()}"
    )
    assert proc.returncode == 0, f"print-config must exit 0:\n{proc.explain()}"
    assert proc.stderr == UNVERIFIED_NOTE + "\n", (
        f"stderr must be exactly one line {UNVERIFIED_NOTE!r}:\n{proc.explain()}"
    )
    document = _json_stdout(proc)
    commands = [
        command
        for command in S.parse_hook_config_commands(document)
        if _hook_subcommand(command, proc) is not None
    ]
    assert commands, f"no memfw hook command was printed:\n{proc.explain()}"

    # THEN 生成的命令串按 shell 规则解析后，--root 的值正好是 /tmp/synthetic vault
    for command in commands:
        value = _option_value(command, "--root", proc)
        assert value == root, (
            f"--root parsed back as {value!r}, expected {root!r}; command: {command!r}"
        )


# -- Scenario: 未知 agent --------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "stderr_line"),
    [
        pytest.param(
            ("--agent", "no-such-agent"), "error: unknown_agent", id="unknown-agent",
            marks=NEEDS_ADAPTER,
        ),
        # 用法错误 2，stderr 一行 error: <原因词>（原因词 spec 没写，只断言行形状）
        pytest.param((), None, id="missing-agent"),
        pytest.param(
            ("--agent", "claude-code", "--example", "no-such-example"), None, id="unknown-example"
        ),
    ],
)
def test_unknown_agent(harness: Any, args: tuple[str, ...], stderr_line: str | None) -> None:
    """
    Requirement: print-config 只打印建议的钩子配置
    Scenario: 未知 agent
    """
    # WHEN --agent no-such-agent（另加两种用法错误：缺 --agent、--example 不存在）
    proc = harness.hook("print-config", *args)
    # THEN 退出码 2
    assert proc.returncode == 2, f"print-config must exit 2:\n{proc.explain()}"
    # ...；stdout 为空
    assert proc.stdout == "", f"stdout must be empty:\n{proc.explain()}"
    lines = proc.stderr.splitlines()
    assert len(lines) == 1 and lines[0].startswith("error: "), (
        f"stderr must be exactly one line 'error: <原因词>' (no usage text):\n{proc.explain()}"
    )
    # ...；stderr 一行 error: unknown_agent
    if stderr_line is not None:
        expected = stderr_line + "\n"
        assert proc.stderr == expected, f"stderr must be exactly {expected!r}:\n{proc.explain()}"
