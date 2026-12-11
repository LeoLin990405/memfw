"""T1 -- hard timeout and always-silent degradation of the runtime commands.

Requirement ``硬超时`` (scenarios 慢组装被截断, 可配置的超时, 超时值越界, 边界值合法)
and Requirement ``一律静默降级`` (scenarios 逐个原因词, silent 模式, 不认识的选项也不阻塞,
错误输出不泄漏) of ``specs/agent-hooks/spec.md``.

Every test drives the public ``memfw hook ...`` commands of a synthetic vault and
asserts only what the spec fixes: exit code, stderr, stdout, wall-clock time.
The behaviour is not on the baseline (``memfw hook`` does not exist there: typer
exits 2 with ``No such command 'hook'``), so on that baseline each test of the
new behaviour fails at its first product assertion -- exit code, then stderr,
then stdout -- before any file is read (a strict xfail until rev9 removed the
markers on the delivery).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

#: What argparse and typer print when they reject a command line.
USAGE_MARKERS = ("usage:", "Usage:", "--help")

#: ``--timeout`` given without any value at all (a sentinel, not a string).
NO_VALUE = object()

#: An app name that cannot comply with any app-name rule: it contains a space.
INVALID_AGENT = "two words"

#: Commands that assemble a context before rendering (the delay hook acts on them).
ASSEMBLING_COMMANDS = ("session-start", "closing")


def hook_env(
    *, testing: str | None = "1", delay_ms: str | None = None, fail: str | None = None
) -> dict[str, str | None]:
    """The test-hook variables of the spec as a child-environment fragment.

    ``testing`` defaults to the one value that switches the hooks on (``1``);
    ``None`` removes ``MEMFW_TESTING`` from the child's environment, any other
    string is passed as given (the negative control uses ``0``, ``true``, ``01``).
    """
    env: dict[str, str | None] = {S.TESTING_ENV: testing}
    if delay_ms is not None:
        env[S.HOOK_DELAY_ENV] = delay_ms
    if fail is not None:
        env[S.HOOK_FAIL_ENV] = fail
    return env


def fine_args(vault: Path, *more: object) -> list[object]:
    """``--root <vault> --agent test-agent`` plus ``more``: a call without any defect."""
    return ["--root", vault, "--agent", S.MARK_AGENT, *more]


def assert_context_stdout(proc: S.Proc, opening: str) -> None:
    """stdout starts with ``opening`` and ends with the end marker (after rc 0)."""
    lines = proc.stdout.splitlines()
    assert lines, f"stdout is empty:\n{proc.explain()}"
    assert lines[0].startswith(opening), (
        f"stdout must start with {opening!r}, got {lines[0][:200]!r}:\n{proc.explain()}"
    )
    assert lines[-1] == S.CONTEXT_CLOSE, (
        f"stdout must end with {S.CONTEXT_CLOSE!r}, got {lines[-1][:200]!r}:\n{proc.explain()}"
    )


def assert_no_usage_text(proc: S.Proc) -> None:
    """Neither stream carries the usage text of argparse / typer."""
    text = proc.stdout + proc.stderr
    leaked = [marker for marker in USAGE_MARKERS if marker in text]
    assert not leaked, f"usage text reached the output {leaked}:\n{proc.explain()}"


# ---------------------------------------------------------------------------
# Requirement: 硬超时
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ASSEMBLING_COMMANDS)
def test_slow_assembly_is_cut_off(harness: Any, command: str) -> None:
    """
    Requirement: 硬超时
    Scenario: 慢组装被截断
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN MEMFW_TESTING=1、MEMFW_TEST_HOOK_DELAY_MS=10000
    # WHEN 运行 session-start，不给 --timeout
    # closing is the other runtime command that assembles (it calls memory_context
    # and renders); ingest-conversation has no assembly stage -- the delay hook
    # says 组装开始前先停 -- so it is not parametrised here (its time bound is
    # covered by the ingest scenarios, which never wait).
    proc = h.hook(command, *fine_args(vault), env=h.env(**hook_env(delay_ms="10000")))
    # THEN 退出码 0；stdout 只有固定提示行；stderr 恰好一行 `memfw-hook: degraded timeout`
    S.assert_degraded(proc, "timeout", command=command)
    # THEN 墙钟时间不超过 3.0 秒 (默认 2.0 秒 + 1.0 秒余量)
    S.assert_within(proc, 3.0, f"{command} with a 10 s assembly and the default timeout")


@pytest.mark.parametrize(
    ("timeout", "degrades", "bound_s"),
    [("0.5", True, 1.5), ("3", False, 4.0)],
    ids=["timeout-0.5-degrades", "timeout-3-succeeds"],
)
def test_configurable_timeout(harness: Any, timeout: str, degrades: bool, bound_s: float) -> None:
    """
    Requirement: 硬超时
    Scenario: 可配置的超时
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN MEMFW_TESTING=1、MEMFW_TEST_HOOK_DELAY_MS=1000
    # WHEN 分别以 --timeout 0.5 和 --timeout 3 运行 session-start
    proc = h.hook(
        "session-start",
        *fine_args(vault, "--timeout", timeout),
        env=h.env(**hook_env(delay_ms="1000")),
    )
    if degrades:
        # THEN 第一次按 timeout 降级
        S.assert_degraded(proc, "timeout", command="session-start")
    else:
        # THEN 第二次正常输出上下文，stderr 为空
        S.assert_succeeded(proc)
    # 墙钟不超过超时值加 1.0 秒
    S.assert_within(proc, bound_s, f"session-start with --timeout {timeout}")
    if not degrades:
        assert_context_stdout(proc, S.CONTEXT_OPEN)


@pytest.mark.parametrize(
    "value",
    ["0.1", "5.1", "abc", "nan", "inf", "-1", "", "  ", "1e400", "0x2", "2,5", NO_VALUE],
    ids=[
        "0.1",
        "5.1",
        "abc",
        "nan",
        "inf",
        "-1",
        "empty",
        "blank",
        "1e400",
        "0x2",
        "2,5",
        "no-value",
    ],
)
def test_timeout_value_out_of_range(harness: Any, value: object) -> None:
    """
    Requirement: 硬超时
    Scenario: 超时值越界
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # WHEN --timeout 依次为 0.1、5.1、abc、nan、inf、-1 (and more non-numbers /
    # illegal spellings of the same kind; ``1e400`` overflows to inf, ``NO_VALUE``
    # is ``--timeout`` followed by nothing).
    # 规范缺口：``""``、``"  "``、``"0x2"``、``"2,5"`` 这四种 spec 没有列，按「不是数字」读，
    # 都是 bad_args。缺值（``--timeout`` 后面什么都没有）按「一律静默降级」的「参数」失败读，
    # 也是 bad_args。
    # rev9（对抗审查 C1）：这一组原来写成 ``()``，缺值时根本没把 ``--timeout`` 传进去，跑的是
    # 一条完全正常的命令；产品对真正的缺值给的就是 bad_args，这里曾因此被误归成 spec 不清楚。
    timeout_args: tuple[object, ...] = ("--timeout",) if value is NO_VALUE else ("--timeout", value)
    proc = h.hook("session-start", *fine_args(vault, *timeout_args))
    assert "--timeout" in proc.cmd, f"test bug: the option was not passed: {proc.cmd!r}"
    # THEN 每次都退出码 0，stderr 恰好一行 `memfw-hook: degraded bad_args`
    # (SHALL NOT 夹到范围内继续)
    S.assert_degraded(proc, "bad_args", command="session-start")
    # THEN 墙钟时间都不超过 3.0 秒
    S.assert_within(proc, 3.0, f"session-start with --timeout {value!r}")
    # a missing value must not make argparse print its usage either
    assert_no_usage_text(proc)


@pytest.mark.parametrize(
    "seconds",
    [
        # 0.2 s is a real budget for a whole session-start: on a heavily loaded host
        # (load1 ~39, 0.8.2 release audit) one run took 0.76 s and degraded with
        # `timeout`; alone it passed 3/3 on both Pythons.  The assertion is unchanged.
        pytest.param("0.2", id="0.2", marks=pytest.mark.load_sensitive),
        "5.0",
        "2",
        "2.0",
    ],
)
def test_boundary_values_are_valid(harness: Any, seconds: str) -> None:
    """
    Requirement: 硬超时
    Scenario: 边界值合法
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # WHEN --timeout 依次为 0.2 和 5.0，没有设延迟 (``2`` and ``2.0`` are the
    # default written as an integer and as a decimal).
    proc = h.hook("session-start", *fine_args(vault, "--timeout", seconds))
    # THEN 两次都正常输出上下文
    S.assert_succeeded(proc)
    assert_context_stdout(proc, S.CONTEXT_OPEN)


# ---------------------------------------------------------------------------
# Requirement: 一律静默降级
# ---------------------------------------------------------------------------


def _reason_word_case(h: Any, vault: Path | None, case: str) -> tuple[list[object], dict[str, str]]:
    """The arguments and environment that construct one failure of the scenario."""
    if case == "agent-missing":  # --agent 缺失 (a valid --root, so the agent is the only defect)
        assert vault is not None, "test bug: this case needs the synthetic vault"
        return ["--root", vault], {}
    if case == "root-missing":  # --root 指向不存在的目录
        return ["--root", h.tmp_path / "no-such-vault-dir", "--agent", S.MARK_AGENT], {}
    if case == "root-without-vault-yaml":  # --root 指向没有 vault.yaml 的目录
        empty = h.tmp_path / "empty-dir"
        empty.mkdir()
        return ["--root", empty, "--agent", S.MARK_AGENT], {}
    assert vault is not None, "test bug: this case needs the synthetic vault"
    if case == "fail-assemble":  # MEMFW_TEST_HOOK_FAIL=assemble（带 MEMFW_TESTING=1）
        return fine_args(vault), {S.TESTING_ENV: "1", S.HOOK_FAIL_ENV: "assemble"}
    if case == "fail-render":  # MEMFW_TEST_HOOK_FAIL=render
        # 规范缺口：这一项没写「带 MEMFW_TESTING=1」；按通用约定钩子只在
        # MEMFW_TESTING=1 时生效，不设就不会降级，所以这里同样设了。
        return fine_args(vault), {S.TESTING_ENV: "1", S.HOOK_FAIL_ENV: "render"}
    raise AssertionError(f"test bug: unknown case {case!r}")


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("agent-missing", "bad_args"),
        ("root-missing", "no_vault"),
        ("root-without-vault-yaml", "no_vault"),
        ("fail-assemble", "context_error"),
        ("fail-render", "internal"),
    ],
    ids=[
        "agent-missing",
        "root-missing",
        "root-without-vault-yaml",
        "fail-assemble",
        "fail-render",
    ],
)
def test_each_reason_word(harness: Any, case: str, reason: str) -> None:
    """
    Requirement: 一律静默降级
    Scenario: 逐个原因词
    """
    h = harness
    needs_vault = case in {"agent-missing", "fail-assemble", "fail-render"}
    vault = h.vault(C.orchid_and_basalt()) if needs_vault else None
    # WHEN 依次构造：--agent 缺失；--root 指向不存在的目录；--root 指向没有 vault.yaml 的
    # 目录；MEMFW_TEST_HOOK_FAIL=assemble（带 MEMFW_TESTING=1）；MEMFW_TEST_HOOK_FAIL=render
    args, env = _reason_word_case(h, vault, case)
    proc = h.hook("session-start", *args, env=h.env(**env))
    # THEN 原因词依次是 bad_args、no_vault、no_vault、context_error、internal；
    # 每次退出码 0，stdout 恰好是 session-start 的固定提示行
    S.assert_degraded(proc, reason, command="session-start")


@pytest.mark.parametrize("which", ["assemble", "render", "delay"])
@pytest.mark.parametrize("testing", [None, "0", "true", "01"], ids=["unset", "0", "true", "01"])
def test_each_reason_word_test_hooks_need_testing_one(
    harness: Any, which: str, testing: str | None
) -> None:
    """
    Requirement: 一律静默降级
    Scenario: 逐个原因词

    Negative control of the test hooks: a failure or delay hook without
    ``MEMFW_TESTING=1`` must not act, so the command outputs context normally.
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # 通用约定：测试钩子只在同时设了 MEMFW_TESTING=1 时生效，
    # MEMFW_TESTING 只认恰好为 1。
    env = (
        hook_env(testing=testing, delay_ms="10000")
        if which == "delay"
        else hook_env(testing=testing, fail=which)
    )
    proc = h.hook("session-start", *fine_args(vault), env=h.env(**env))
    # 钩子不生效：命令正常输出
    S.assert_succeeded(proc)
    assert_context_stdout(proc, S.CONTEXT_OPEN)


@pytest.mark.parametrize("command", ["session-start", "closing"])
def test_silent_mode(harness: Any, command: str) -> None:
    """
    Requirement: 一律静默降级
    Scenario: silent 模式
    """
    h = harness
    missing_root = h.tmp_path / "no-such-vault-dir"
    assert not missing_root.exists(), "test bug: the missing --root path exists"
    # WHEN 以 --on-fail silent 和不存在的 --root 运行 session-start
    proc = h.hook(command, "--on-fail", "silent", "--root", missing_root, "--agent", S.MARK_AGENT)
    # THEN 退出码 0；stdout 为空；stderr 恰好一行 `memfw-hook: degraded no_vault`
    S.assert_degraded(proc, "no_vault", command=command, on_fail="silent")


@pytest.mark.parametrize("otherwise_valid", [False, True], ids=["bare", "with-root-and-agent"])
def test_unknown_option_does_not_block(harness: Any, otherwise_valid: bool) -> None:
    """
    Requirement: 一律静默降级
    Scenario: 不认识的选项也不阻塞
    """
    h = harness
    args: list[object] = []
    if otherwise_valid:
        args = fine_args(h.vault(C.orchid_and_basalt()))
    # WHEN 运行 `memfw hook session-start --no-such-flag` (bare, as written; and
    # once with everything else valid, so the unknown option is the only defect)
    proc = h.hook("session-start", *args, "--no-such-flag")
    # THEN 退出码 0；stderr 恰好一行 `memfw-hook: degraded bad_args`
    S.assert_degraded(proc, "bad_args", command="session-start")
    # THEN 没有 argparse 的用法文本 (the exact-match above already implies it)
    assert_no_usage_text(proc)


@pytest.mark.parametrize(
    ("case", "reason"),
    [("root", "no_vault"), ("state-dir", "timeout"), ("agent", "bad_args")],
)
def test_error_output_does_not_leak(harness: Any, case: str, reason: str) -> None:
    """
    Requirement: 一律静默降级
    Scenario: 错误输出不泄漏
    """
    h = harness
    marker = S.MARK_SECRET_DIR
    args: list[object]
    env: dict[str, str | None] = {}
    if case == "root":
        # GIVEN --root 是一个含合成标记 `secret-dir-7f3a` 的不存在路径
        args = ["--root", h.tmp_path / marker / "no-such-vault", "--agent", S.MARK_AGENT]
    elif case == "state-dir":
        args = fine_args(
            h.vault(C.orchid_and_basalt()), "--state-dir", h.tmp_path / f"state-{marker}"
        )
        env = hook_env(delay_ms="10000")
    else:
        args = ["--root", h.vault(C.orchid_and_basalt()), "--agent", f"{INVALID_AGENT} {marker}"]
    proc = h.hook("session-start", *args, env=h.env(**env))
    S.assert_degraded(proc, reason, command="session-start")
    # THEN stdout 和 stderr 都不含 `secret-dir-7f3a`，也不含 `Traceback`
    # (SHALL NOT 带路径、主机名、堆栈、记忆正文或异常原文)
    text = proc.stdout + proc.stderr
    assert marker not in text, f"the synthetic marker leaked:\n{proc.explain()}"
    assert "Traceback" not in text, f"a stack trace reached the output:\n{proc.explain()}"
    assert str(h.tmp_path) not in text, f"a path leaked:\n{proc.explain()}"
