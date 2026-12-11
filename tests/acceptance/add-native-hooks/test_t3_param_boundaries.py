"""T3 -- parameter boundaries of the ``memfw hook`` options (cross-cutting).

tasks.md T3 and CONVENTIONS §6.1: for every identity / routing field, test
"absent", "empty string", "blank" and -- where the value arrives as JSON --
"null" and "non-string".  Here: ``--agent``, ``--root``, ``--clearance``,
``--session-ref`` and stdin ``session_id`` (``--session-from-stdin``), plus the
value boundaries of ``--on-fail`` / ``--state-dir`` / ``--timeout`` /
``--max-bytes`` and the ``MEMFW_ROOT`` environment variable.

These tests link to no scenario on purpose: the spec states most of these
outcomes in its general conventions and some not at all.  Every expectation
quotes the sentence it rests on; where the spec is silent, the comment
``规范缺口`` names the reading that was chosen (the report lists them all).

The synthetic vaults of this module are empty (no memory): the boundary tests
only look at accept / degrade, never at rendered content, which keeps the
matrix cheap on a loaded machine.  All data is invented.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

#: The two runtime commands that print something on success.
CONTEXT_COMMANDS = ("session-start", "closing")


def _empty_cwd(harness: Any) -> Path:
    """An empty working directory for a child process.

    ``--root ""`` must never meet a vault there, whatever the product makes of
    an empty path.  It is the harness's own ``cwd`` directory (``exist_ok``):
    since the rev9 hardening ``memfw add`` runs there too when the test builds
    a vault first, and the directory stays empty.
    """
    cwd = harness.cwd()
    assert not list(cwd.iterdir()), f"test bug: the working directory is not empty: {cwd}"
    return cwd


def _assert_succeeded_output(harness: Any, command: str, proc: S.Proc) -> None:
    """A runtime command that did not degrade printed what the spec says it prints."""
    S.assert_succeeded(proc)
    if command == "ingest-conversation":
        assert proc.stdout == "", f"ingest-conversation must print nothing:\n{proc.explain()}"
        requests = S.read_ingest_requests(harness.state_dir)
        assert len(requests) == 1, (
            f"ingest-conversation should have queued exactly one request, got: {sorted(requests)}\n"
            f"{proc.explain()}"
        )
        return
    lines = proc.stdout.splitlines()
    assert lines, f"{command} printed nothing:\n{proc.explain()}"
    opening = S.CONTEXT_OPEN if command == "session-start" else S.WRITEBACK_OPEN
    assert lines[0].startswith(opening), (
        f"{command}: first line must start with {opening!r}, got {lines[0][:120]!r}\n"
        f"{proc.explain()}"
    )
    assert lines[-1] == S.CONTEXT_CLOSE, (
        f"{command}: last line must be {S.CONTEXT_CLOSE!r}, got {lines[-1][:120]!r}\n"
        f"{proc.explain()}"
    )


def _assert_queue_absent(harness: Any) -> None:
    assert not (harness.state_dir / S.INGEST_DIR).exists(), (
        f"a degraded ingest-conversation must not create the queue: {harness.state_dir}"
    )


# -- --agent ---------------------------------------------------------------------------
# 「--agent <name>：调用方 app 名，规则同服务端 app 名（复用同一个校验函数）；...；
# 缺失或不合规按 bad_args 降级」
# 规范缺口：哪些值「不合规」spec 没有列出（只说同服务端 app 名，测试者不知道规则细节）。
# 下面只取明显不合规的：空串、纯空白、带空格、保留名 operator、201 个字符、含斜杠、
# 以 - 开头（形状见公开契约 mcp-fleet-compat-v1 §3.2 / §3.3）。
AGENT_BAD_VALUES = (
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("bad agent", id="space"),
    pytest.param("operator", id="operator"),
    pytest.param("a" * 201, id="201-chars"),
    pytest.param("with/slash", id="slash"),
    pytest.param("-leading-dash", id="leading-dash"),
)


@pytest.mark.parametrize("agent", (*AGENT_BAD_VALUES, pytest.param(S.MARK_AGENT, id="control")))
@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
def test_agent_option_boundaries(harness: Any, command: str, agent: str | None) -> None:
    vault = harness.empty_vault()
    args: tuple[object, ...] = ("--root", vault)
    if agent is not None:
        args += ("--agent", agent)
    if command == "ingest-conversation":
        # a valid session ref, so that a bad_args can only come from --agent
        args += ("--session-ref", S.MARK_SESSION)
    proc = harness.hook(command, *args)
    if agent == S.MARK_AGENT:
        _assert_succeeded_output(harness, command, proc)
    else:
        S.assert_degraded(proc, "bad_args", command=command)


# -- --root ----------------------------------------------------------------------------
# 「--root <vault>：本机 vault 根目录；...；都没有按 no_vault 降级」；
# 「--root 指向不存在的目录」「--root 指向没有 vault.yaml 的目录」是 no_vault（spec 明写）
# 规划方裁定 Q18（2026-12-06）：命令行上显式给了空串或纯空白 → bad_args（多半是模板里的
# <vault> 被替换成了空串）；环境变量 MEMFW_ROOT="" 视同没设 → no_vault（见 MEMFW_ROOT_CASES）。
# 规范缺口（仍是读法）：vault.yaml 存在但打不开 / 不是文件，按原因词 vault_unreadable 读。
ROOT_CASES = (
    pytest.param("", "bad_args", id="empty"),
    pytest.param("   ", "bad_args", id="blank"),
    pytest.param("missing-dir", "no_vault", id="nonexistent"),
    pytest.param("bare-dir", "no_vault", id="no-vault-yaml"),
    pytest.param("vault-yaml-is-dir", "vault_unreadable", id="vault-yaml-is-directory"),
    pytest.param("unreadable-vault", "vault_unreadable", id="vault-yaml-unreadable"),
)


def _root_for(harness: Any, kind: str) -> Path | str:
    """The synthetic ``--root`` value of a boundary case (``""`` / ``"   "`` verbatim)."""
    if kind in ("", "   "):
        return kind
    root = harness.tmp_path / kind
    if kind == "bare-dir":
        root.mkdir()
    elif kind == "vault-yaml-is-dir":
        root.mkdir()
        (root / "vault.yaml").mkdir()
    elif kind == "unreadable-vault":
        # a real vault whose vault.yaml cannot be opened: the permission is the only problem
        vault = harness.vault(name=kind)
        (vault / "vault.yaml").chmod(0)
        S.assert_inaccessible(vault / "vault.yaml")  # the premise, not a false red under root
        return vault
    return root


@pytest.mark.parametrize(("kind", "reason"), ROOT_CASES)
@pytest.mark.parametrize("command", CONTEXT_COMMANDS)
def test_root_option_boundaries(harness: Any, command: str, kind: str, reason: str) -> None:
    root = _root_for(harness, kind)
    proc = harness.hook(command, "--root", root, "--agent", S.MARK_AGENT, cwd=_empty_cwd(harness))
    S.assert_degraded(proc, reason, command=command)


# -- --clearance -----------------------------------------------------------------------
# 「--clearance 只能给 public、shared 的非空子集（逗号分隔，去空白、小写后比较）；
# 含 local-private、unknown 或其他值时按 bad_args 降级」
# 规范缺口：空串 / 纯空白 / 带空项（"public,"、"public,,shared"）按 bad_args 读：
# 去空白后是空集，或含「其他值」（空串）。
CLEARANCE_CASES = (
    pytest.param(" PUBLIC ", True, id="public-upper-spaces"),
    pytest.param(" Shared ", True, id="shared-capitalised"),
    pytest.param("PUBLIC", True, id="public-upper"),
    pytest.param("SHARED,PUBLIC", True, id="both-upper"),
    pytest.param(" Shared , public ", True, id="spec-spaces"),
    pytest.param("public,shared", True, id="both"),
    pytest.param("", False, id="empty"),
    pytest.param("   ", False, id="blank"),
    pytest.param("public,", False, id="trailing-comma"),
    pytest.param("public,,shared", False, id="double-comma"),
    pytest.param("PUBLIC,", False, id="upper-trailing-comma"),
    pytest.param("unknown", False, id="unknown"),
    pytest.param("fleet", False, id="fleet"),
    pytest.param("public,unknown", False, id="public-unknown"),
)


@pytest.mark.parametrize(("value", "accepted"), CLEARANCE_CASES)
def test_clearance_option_boundaries(harness: Any, value: str, accepted: bool) -> None:
    vault = harness.empty_vault()
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", S.MARK_AGENT, "--clearance", value
    )
    if accepted:
        _assert_succeeded_output(harness, "session-start", proc)
    else:
        S.assert_degraded(proc, "bad_args", command="session-start")


@pytest.mark.parametrize(("value", "expect_entries"), [("SHARED", True), ("PUBLIC", False)])
def test_clearance_case_is_normalised_before_use(
    harness: Any, value: str, expect_entries: bool
) -> None:
    """「去空白、小写后比较」: an upper-case value is applied as its lower-case form."""
    vault = harness.vault(C.orchid_and_basalt())
    reference = harness.hook("session-start", "--root", vault, "--agent", S.MARK_AGENT)
    S.assert_succeeded(reference)
    assert S.MARK_ORCHID in reference.stdout and S.MARK_BASALT in reference.stdout, (
        f"test bug: the default clearance must show both shared memories:\n{reference.explain()}"
    )
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", S.MARK_AGENT, "--clearance", value
    )
    _assert_succeeded_output(harness, "session-start", proc)
    shown = [mark for mark in (S.MARK_ORCHID, S.MARK_BASALT) if mark in proc.stdout]
    assert bool(shown) == expect_entries, (
        f"--clearance {value!r} must act as {value.lower()!r}: shared memories shown: {shown}"
    )
    if expect_entries:
        assert proc.stdout == reference.stdout, (
            "--clearance SHARED must print the same pack as the default public,shared "
            "(both memories are shared)"
        )


# -- --session-ref ---------------------------------------------------------------------
# 「取到的值不符合 SESSION_REF_RULE、... 时，本次按「没有 session_ref」继续，不算失败，
# stderr 仍为空」；ingest-conversation：「会话标识按「会话标识」需求取得
# （这里取不到就按 bad_args 降级）」
SESSION_REF_RULE_BREAKERS = (
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("has space", id="space"),
    pytest.param("with/slash", id="slash"),
    pytest.param("a" * 201, id="201-chars"),
)


@pytest.mark.parametrize("value", SESSION_REF_RULE_BREAKERS)
@pytest.mark.parametrize("command", CONTEXT_COMMANDS)
def test_session_ref_rule_breaker_is_not_a_failure(harness: Any, command: str, value: str) -> None:
    vault = harness.empty_vault()
    # the same command without any session reference (its output has the spec's shape,
    # so the equality below is not two empty streams)
    reference = harness.hook(command, "--root", vault, "--agent", S.MARK_AGENT, stdin="")
    _assert_succeeded_output(harness, command, reference)
    proc = harness.hook(
        command, "--root", vault, "--agent", S.MARK_AGENT, "--session-ref", value, stdin=""
    )
    _assert_succeeded_output(harness, command, proc)
    # 规范缺口：「按没有 session_ref 继续」是否要求输出和不带 --session-ref 时逐字节相同，
    # spec 没写；按字面读法（本次调用没有 session_ref）断言相同。
    assert proc.stdout == reference.stdout, (
        f"{command} with --session-ref {value!r} must print what it prints without a session "
        f"reference;\nwith:    {proc.stdout[:600]!r}\nwithout: {reference.stdout[:600]!r}"
    )


@pytest.mark.parametrize(
    "value", (*SESSION_REF_RULE_BREAKERS, pytest.param(S.MARK_SESSION, id="control"))
)
def test_session_ref_rule_breaker_for_ingest(harness: Any, value: str) -> None:
    proc = harness.hook("ingest-conversation", "--agent", S.MARK_AGENT, "--session-ref", value)
    if value == S.MARK_SESSION:
        _assert_succeeded_output(harness, "ingest-conversation", proc)
        return
    S.assert_degraded(proc, "bad_args", command="ingest-conversation")
    _assert_queue_absent(harness)


# -- stdin session_id (--session-from-stdin) -------------------------------------------
# 「stdin 不是终端时，最多读 64 KiB、最多等 0.2 秒...，按 JSON 对象解析，取键 <key> 的
# 字符串值；取到的值不符合 SESSION_REF_RULE、stdin 不是 JSON 对象、键不存在、值不是字符串、
# 读超时或超长时，本次按「没有 session_ref」继续，不算失败，stderr 仍为空」
STDIN_WITHOUT_SESSION = (
    pytest.param("", False, id="empty"),
    pytest.param("   \n", False, id="blank"),
    pytest.param('\ufeff{"session_id": "synthetic-session-1"}', False, id="bom"),
    pytest.param("not json", False, id="not-json"),
    pytest.param("[]", False, id="array"),
    pytest.param('"text"', False, id="string"),
    pytest.param("5", False, id="number"),
    pytest.param("null", False, id="null"),
    pytest.param("{}", False, id="key-missing"),
    pytest.param('{"session_id": null}', False, id="null-value"),
    pytest.param('{"session_id": ""}', False, id="empty-value"),
    pytest.param('{"session_id": "   "}', False, id="blank-value"),
    pytest.param('{"session_id": 5}', False, id="number-value"),
    pytest.param('{"session_id": ["synthetic-session-1"]}', False, id="array-value"),
    pytest.param('{"session_id": {"id": "synthetic-session-1"}}', False, id="object-value"),
    pytest.param('{"session_id": "has space"}', False, id="rule-breaker-value"),
    # 对照：合法值成功（输出可以和不带会话标识时不同，这里只断言成功）
    pytest.param('{"session_id": "synthetic-session-1"}', True, id="control"),
)


@pytest.mark.parametrize(("text", "has_session"), STDIN_WITHOUT_SESSION)
@pytest.mark.parametrize("command", CONTEXT_COMMANDS)
def test_session_id_from_stdin_boundaries(
    harness: Any, command: str, text: str, has_session: bool
) -> None:
    vault = harness.empty_vault()
    proc = harness.hook(
        command,
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--session-from-stdin",
        "session_id",
        stdin=text,
    )
    _assert_succeeded_output(harness, command, proc)
    if has_session:
        return
    # the same command without any session reference (shape checked, see above)
    reference = harness.hook(command, "--root", vault, "--agent", S.MARK_AGENT, stdin="")
    _assert_succeeded_output(harness, command, reference)
    # 规范缺口：同 --session-ref：输出和不带会话标识的调用逐字节相同（字面读法）。
    assert proc.stdout == reference.stdout, (
        f"{command} with stdin {text[:60]!r} must print what it prints without a session "
        f"reference;\nwith:    {proc.stdout[:600]!r}\nwithout: {reference.stdout[:600]!r}"
    )


@pytest.mark.parametrize(
    ("text", "accepted"),
    [
        pytest.param("", False, id="empty"),
        pytest.param("{}", False, id="key-missing"),
        pytest.param('{"session_id": 5}', False, id="number-value"),
        pytest.param('{"session_id": "synthetic-session-1"}', True, id="control"),
    ],
)
def test_session_id_from_stdin_for_ingest(harness: Any, text: str, accepted: bool) -> None:
    proc = harness.hook(
        "ingest-conversation",
        "--agent",
        S.MARK_AGENT,
        "--session-from-stdin",
        "session_id",
        stdin=text,
    )
    if accepted:
        _assert_succeeded_output(harness, "ingest-conversation", proc)
        return
    # 这里取不到就按 bad_args 降级
    S.assert_degraded(proc, "bad_args", command="ingest-conversation")
    _assert_queue_absent(harness)


# -- --on-fail / --state-dir ------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        pytest.param("notice", None, id="notice"),
        pytest.param("silent", None, id="silent"),
        pytest.param("loud", "bad_args", id="loud"),
        pytest.param("", "bad_args", id="empty"),
    ],
)
def test_on_fail_values(harness: Any, value: str, reason: str | None) -> None:
    """「--on-fail notice|silent」: both values are valid; other values read as bad_args (gap)."""
    vault = harness.empty_vault()
    proc = harness.hook(
        "session-start", "--root", vault, "--agent", S.MARK_AGENT, "--on-fail", value
    )
    if reason is not None:
        # 规范缺口：--on-fail 的其他值（loud、空串）spec 没写，按 bad_args 读
        S.assert_degraded(proc, reason, command="session-start")
        return
    # a valid value does not make the command fail ...
    _assert_succeeded_output(harness, "session-start", proc)
    # ... and on the degraded path it picks what is printed
    missing = harness.tmp_path / "no-such-vault"
    degraded = harness.hook(
        "session-start", "--root", missing, "--agent", S.MARK_AGENT, "--on-fail", value
    )
    S.assert_degraded(degraded, "no_vault", command="session-start", on_fail=value)


# 规范缺口：选项后面没有值。spec 没有逐个列这种情况；按「一律静默降级」的「运行时命令遇到任何
# 失败（参数、…）」读，是 bad_args（和「不认识的选项也不阻塞」同一个原因词）。
# rev9 对抗审查 C1：「硬超时 / 超时值越界」里的缺值那一组原先在缺值时根本没把 --timeout 传进去。
VALUE_OPTIONS = (
    "--root",
    "--agent",
    "--timeout",
    "--max-bytes",
    "--clearance",
    "--session-ref",
    "--session-from-stdin",
    "--on-fail",
    "--state-dir",
)


@pytest.mark.parametrize("option", VALUE_OPTIONS)
@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
def test_option_without_value_is_bad_args(harness: Any, command: str, option: str) -> None:
    """From 「一律静默降级」: every option of the runtime commands needs a value.

    Links to no scenario (the spec names no "option without a value" case).  The
    command line is one that would succeed if the dangling option were ignored.
    """
    args: tuple[object, ...] = ("--root", harness.empty_vault(), "--agent", S.MARK_AGENT)
    if command == "ingest-conversation":
        args += ("--session-ref", S.MARK_SESSION)
    proc = harness.hook(command, *args, option)
    # the option was really passed, and nothing follows it
    assert proc.cmd[-1] == option, f"test bug: the dangling option was not passed: {proc.cmd!r}"
    S.assert_degraded(proc, "bad_args", command=command)
    S.assert_within(proc, 3.0, f"{command} with a dangling {option}")
    if command == "ingest-conversation":
        _assert_queue_absent(harness)


# 规划方裁定 Q19（2026-12-06）：命令行上显式给了空串或纯空白的 --state-dir → bad_args，
# 哪里都不写记录；环境变量 MEMFW_HOOK_STATE_DIR="" 视同没设，继续往下回退到
# $XDG_STATE_HOME/memfw/hooks。
@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "blank"])
def test_empty_state_dir_option_is_bad_args(harness: Any, value: str) -> None:
    cwd = _empty_cwd(harness)
    env_state = harness.tmp_path / "env-state"
    missing = harness.tmp_path / "no-such-vault"
    proc = harness.hook(
        "session-start",
        "--root",
        missing,
        "--agent",
        S.MARK_AGENT,
        "--state-dir",
        value,
        env={"MEMFW_HOOK_STATE_DIR": str(env_state)},
        cwd=cwd,
    )
    # Q19：显式空值 = bad_args（不是 no_vault：参数错误先于 vault 检查）
    S.assert_degraded(proc, "bad_args", command="session-start")
    # Q19：「哪里都不写记录」-- 不写到 MEMFW_HOOK_STATE_DIR、XDG 默认目录或工作目录
    assert not env_state.exists(), (
        f"--state-dir {value!r} must write no record, not even under MEMFW_HOOK_STATE_DIR: "
        f"{sorted(p.name for p in env_state.iterdir())}"
    )
    assert not harness.state_dir.exists(), (
        f"--state-dir {value!r} must write no record, not even in the XDG default: "
        f"{harness.state_dir}"
    )
    left = sorted(path.name for path in cwd.iterdir())
    assert not left, f"--state-dir {value!r} must not write into the working directory: {left}"


# 规划方裁定 Q19：MEMFW_HOOK_STATE_DIR="" 视同没设，记录落在 $XDG_STATE_HOME/memfw/hooks。
# r4：规划方第 4 轮澄清——纯空白与空串同样视同没设（见下面 test_blank_state_dir_env_*）。
@pytest.mark.parametrize("value", [""], ids=["empty"])
def test_empty_state_dir_env_falls_back_to_xdg(harness: Any, value: str) -> None:
    cwd = _empty_cwd(harness)
    missing = harness.tmp_path / "no-such-vault"
    proc = harness.hook(
        "session-start",
        "--root",
        missing,
        "--agent",
        S.MARK_AGENT,
        env={"MEMFW_HOOK_STATE_DIR": value},
        cwd=cwd,
    )
    S.assert_degraded(proc, "no_vault", command="session-start")
    rows = S.read_degraded(harness.state_dir)
    assert len(rows) == 1 and rows[0].get("reason") == "no_vault", (
        f"MEMFW_HOOK_STATE_DIR={value!r} must fall back to $XDG_STATE_HOME/memfw/hooks: "
        f"rows={rows}"
    )
    left = sorted(path.name for path in cwd.iterdir())
    assert not left, (
        f"MEMFW_HOOK_STATE_DIR={value!r} must not resolve to the working directory: {left}"
    )


# -- --timeout / --max-bytes 的类型边界 ------------------------------------------------
# 「--max-bytes <n> ... 默认 8192，可设 1024–65536，越界或非整数按 bad_args 降级」；
# 「--timeout 不是数字、不在范围内、是 nan 或 inf：按 bad_args 降级」
# 规划方裁定 Q20（2026-12-06）：数值选项只认 ASCII，两端不允许空白，不允许正负号、指数、下划线：
#   --timeout：^[0-9]+(\.[0-9]+)?$，再判 0.2–5.0；--max-bytes：^[0-9]+$，再判 1024–65536。
# 所以 " 2 "、".5"、"1e0"、"+2" 都是 bad_args（后三个是 Q20 新加的用例）。
NUMERIC_CASES = (
    pytest.param("--timeout", "2", None, id="timeout-integer-string"),
    pytest.param("--timeout", "2.5", None, id="timeout-float-string"),
    pytest.param("--timeout", " 2 ", "bad_args", id="timeout-blank-padded"),
    pytest.param("--timeout", ".5", "bad_args", id="timeout-leading-dot"),
    pytest.param("--timeout", "1e0", "bad_args", id="timeout-exponent"),
    pytest.param("--timeout", "+2", "bad_args", id="timeout-plus-sign"),
    pytest.param("--timeout", "2.", "bad_args", id="timeout-trailing-dot"),
    pytest.param("--timeout", "0_5", "bad_args", id="timeout-underscore"),
    pytest.param("--timeout", "\uff12", "bad_args", id="timeout-fullwidth-digit"),
    pytest.param("--max-bytes", "+2048", "bad_args", id="max-bytes-plus-sign"),
    pytest.param("--max-bytes", "2_048", "bad_args", id="max-bytes-underscore"),
    pytest.param("--max-bytes", "2048", None, id="max-bytes-in-range"),
    pytest.param("--max-bytes", "2048.0", "bad_args", id="max-bytes-float"),
    pytest.param("--max-bytes", "2e3", "bad_args", id="max-bytes-exponent"),
    pytest.param("--max-bytes", " 2048 ", "bad_args", id="max-bytes-blank-padded"),
    pytest.param("--max-bytes", "\uff10", "bad_args", id="max-bytes-fullwidth-zero"),
    pytest.param(
        "--max-bytes", "\uff12\uff10\uff14\uff18", "bad_args", id="max-bytes-fullwidth-digits"
    ),
    pytest.param("--max-bytes", "0", "bad_args", id="max-bytes-zero"),
    pytest.param("--max-bytes", "-5", "bad_args", id="max-bytes-negative"),
)


@pytest.mark.parametrize(("option", "value", "reason"), NUMERIC_CASES)
def test_timeout_and_max_bytes_type_boundaries(
    harness: Any, option: str, value: str, reason: str | None
) -> None:
    vault = harness.empty_vault()
    proc = harness.hook("session-start", "--root", vault, "--agent", S.MARK_AGENT, option, value)
    if reason is None:
        _assert_succeeded_output(harness, "session-start", proc)
    else:
        S.assert_degraded(proc, reason, command="session-start")


# -- MEMFW_ROOT ------------------------------------------------------------------------
# 「--root <vault>：...；不给时读环境变量 MEMFW_ROOT；都没有按 no_vault 降级」；
# 「vault 配置为远程后端（或 --root 是 URL）时，按 remote_not_allowed 降级」
# 规范缺口：--root 和 MEMFW_ROOT 同时给且不同时，--root 优先；MEMFW_ROOT 为空串 / 纯空白
# 按「等于没给」读，是 no_vault（空串这半由规划方裁定 Q18 确认）；
# MEMFW_ROOT 是 URL，按「--root 是 URL」的同一条读，是 remote_not_allowed。
MEMFW_ROOT_CASES = (
    # 「都没有按 no_vault 降级」: neither --root nor MEMFW_ROOT (clean_env inherits neither)
    pytest.param(None, None, "no_vault", id="neither"),
    pytest.param("vault", None, None, id="env-only"),
    pytest.param("missing", "vault", None, id="root-wins-over-missing-env"),
    pytest.param("vault", "missing", "no_vault", id="missing-root-wins-over-env"),
    pytest.param("", None, "no_vault", id="empty"),
    pytest.param("   ", None, "no_vault", id="blank"),
    pytest.param("https://example.invalid/vault", None, "remote_not_allowed", id="url"),
)


def _root_value(harness: Any, kind: str) -> str:
    """``vault`` / ``missing`` become synthetic paths; anything else is the literal value."""
    if kind == "vault":
        return str(harness.empty_vault())
    if kind == "missing":
        return str(harness.tmp_path / "no-such-vault")
    return kind


@pytest.mark.parametrize(("env_kind", "root_kind", "reason"), MEMFW_ROOT_CASES)
@pytest.mark.parametrize("command", CONTEXT_COMMANDS)
def test_memfw_root_env_boundaries(
    harness: Any, command: str, env_kind: str, root_kind: str | None, reason: str | None
) -> None:
    env_value = None if env_kind is None else _root_value(harness, env_kind)
    root_args: tuple[object, ...] = ()
    if root_kind is not None:
        root_args = ("--root", _root_value(harness, root_kind))
    proc = harness.hook(
        command,
        "--agent",
        S.MARK_AGENT,
        *root_args,
        env={"MEMFW_ROOT": env_value},
        cwd=_empty_cwd(harness),
    )
    if reason is None:
        _assert_succeeded_output(harness, command, proc)
    else:
        S.assert_degraded(proc, reason, command=command)


# 规划方第 4 轮澄清（spec 末尾，依据 T6 r3 N2）：「MEMFW_HOOK_STATE_DIR 纯空白：与空串同样视同
# 没设，继续往下回退；SHALL NOT 以空白名在当前目录建目录。」三条运行时命令都看。
BLANK_ENV_VALUES = ["   ", "\t \n"]
BLANK_ENV_IDS = ["spaces", "tab-space-newline"]


@pytest.mark.parametrize("value", BLANK_ENV_VALUES, ids=BLANK_ENV_IDS)
@pytest.mark.parametrize("command", ["session-start", "closing"])
def test_blank_state_dir_env_falls_back_to_xdg(harness: Any, command: str, value: str) -> None:
    cwd = _empty_cwd(harness)
    missing = harness.tmp_path / "no-such-vault"
    proc = harness.hook(
        command,
        "--root",
        missing,
        "--agent",
        S.MARK_AGENT,
        env={"MEMFW_HOOK_STATE_DIR": value},
        cwd=cwd,
    )
    S.assert_degraded(proc, "no_vault", command=command)
    left = sorted(path.name for path in cwd.iterdir())
    assert not left, f"MEMFW_HOOK_STATE_DIR={value!r} must not create anything in cwd: {left!r}"
    rows = S.read_degraded(harness.state_dir)
    assert [row.get("reason") for row in rows] == ["no_vault"], (
        f"MEMFW_HOOK_STATE_DIR={value!r} must fall back to $XDG_STATE_HOME/memfw/hooks: "
        f"rows={rows}"
    )


@pytest.mark.parametrize("value", BLANK_ENV_VALUES, ids=BLANK_ENV_IDS)
def test_blank_state_dir_env_queues_under_xdg(harness: Any, value: str) -> None:
    cwd = _empty_cwd(harness)
    vault = harness.empty_vault()
    proc = harness.hook(
        "ingest-conversation",
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--session-ref",
        S.MARK_SESSION,
        env={"MEMFW_HOOK_STATE_DIR": value},
        cwd=cwd,
    )
    S.assert_succeeded(proc)
    left = sorted(path.name for path in cwd.iterdir())
    assert not left, f"MEMFW_HOOK_STATE_DIR={value!r} must not create anything in cwd: {left!r}"
    requests = S.read_ingest_requests(harness.state_dir)
    assert len(requests) == 1, (
        f"MEMFW_HOOK_STATE_DIR={value!r} must queue under $XDG_STATE_HOME/memfw/hooks: "
        f"{requests!r}"
    )
