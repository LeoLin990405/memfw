"""T1 -- runtime commands are read-only, carry no credentials, leave settings alone.

Requirement ``只读、不带凭证、不改设置`` of ``specs/agent-hooks/spec.md``:

* ``test_vault_fingerprint_unchanged``        -- Scenario ``vault 指纹不变``
* ``test_agent_settings_untouched``           -- Scenario ``不碰 agent 设置``
* ``test_no_network``                         -- Scenario ``不出网`` (happy path and
  degraded paths)
* ``test_remote_backend``                     -- Scenario ``远程后端`` (URL roots, all
  three runtime commands)
* ``test_remote_backend_host_without_scheme`` -- the same scenario for a host name
  without a scheme (``no_vault`` for session-start / closing; ingest-conversation
  does not look at the path, see the note above the test)

Not covered here: the requirement's half "vault 配置为远程后端".  The spec names
no configuration key for a remote backend, so no synthetic vault can be built
for it through public entry points; this is reported as a spec gap.

Every child process runs in the harness's clean environment: no credential, no
proxy and no agent token of the runner's session is inherited, which is the
"不带凭证" premise of all tests below.  All data is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

#: Where the usage store lives (public doc): ``~/.local/share/memfw/usage/<key>.sqlite3``.
USAGE_STORE_REL = (".local", "share", "memfw", "usage")

#: The one stderr line of a tool command for an unverified agent.
UNVERIFIED_NOTE = f"note: unverified capabilities ({S.VERIFY_NOTE_FRAGMENT})"

#: ``--root`` values that are URLs by their scheme.
URL_ROOTS = (
    "https://example.invalid/vault",
    "http://example.invalid/vault",
    "ftp://example.invalid/v",
)

#: The situations ``test_no_network`` runs through the network tripwire.
SITUATIONS = ("ok", "timeout", "no-vault", "extended-off")
SITUATION_REASON = {
    "timeout": "timeout",
    "no-vault": "no_vault",
    "extended-off": "context_unavailable",
}

NETWORK_CASES = [pytest.param(command, "ok", id=f"{command}-ok") for command in S.RUNTIME_COMMANDS]
NETWORK_CASES += [
    pytest.param(command, situation, id=f"{command}-{situation}")
    for situation in SITUATIONS[1:]
    for command in S.RUNTIME_COMMANDS[:2]
]


def _usage_files(home: Path) -> list[str] | None:
    """File names in the isolated HOME's usage store; ``None`` when the store does not exist."""
    store = home.joinpath(*USAGE_STORE_REL)
    if not store.exists():
        return None
    return sorted(path.relative_to(store).as_posix() for path in store.rglob("*"))


def _assert_expected_output(harness: Any, command: str, proc: S.Proc) -> None:
    """A runtime command that did not degrade printed what the spec says it prints."""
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


def test_vault_fingerprint_unchanged(harness: Any) -> None:
    """
    Requirement: 只读、不带凭证、不改设置
    Scenario: vault 指纹不变
    """
    # GIVEN extended: true、metering: true、runtime.usage.enabled: true 的合成 vault
    vault = harness.vault(C.orchid_and_basalt(), metering=True, usage=True)
    # 记下 vault 下全部文件的指纹（路径、大小、mtime、sha256）
    before = S.fingerprint(vault)
    assert {
        "vault.yaml",
        "events.jsonl",
        ".memfw.lock",
        "memories/m-0001.md",
        "memories/m-0002.md",
    } <= set(before), f"test bug: the synthetic vault is incomplete: {sorted(before)}"
    # The usage store is outside the vault, under HOME
    # (~/.local/share/memfw/usage/<key>.sqlite3), so "usage store 里没有新行" is checked as
    # "nothing under HOME changed".
    home_before = S.fingerprint(harness.home)
    usage_before = _usage_files(harness.home)
    state_before = S.fingerprint(harness.xdg_state)

    # WHEN 依次运行 session-start、closing 各 3 次
    for round_no in range(1, 4):
        started = harness.hook("session-start", "--root", vault, "--agent", S.MARK_AGENT)
        S.assert_succeeded(started)
        assert started.stdout.startswith(S.CONTEXT_OPEN), (
            f"round {round_no}: session-start did not print the context pack:\n{started.explain()}"
        )
        closed = harness.hook("closing", "--root", vault, "--agent", S.MARK_AGENT)
        S.assert_succeeded(closed)
        assert closed.stdout.startswith(S.WRITEBACK_OPEN), (
            f"round {round_no}: closing did not print the writeback list:\n{closed.explain()}"
        )

    # THEN vault 下的文件集合和指纹都不变
    S.assert_fingerprint_unchanged(before, S.fingerprint(vault), "vault")

    # ...；usage store 里没有新行
    home_diff = S.fingerprint_diff(home_before, S.fingerprint(harness.home))
    assert not (home_diff["added"] or home_diff["modified"]), (
        "the usage store (or anything else under HOME) changed while the runtime commands ran; "
        f"usage store files before: {usage_before}, after: {_usage_files(harness.home)}; "
        f"HOME diff: {json.dumps(home_diff, ensure_ascii=False)}"
    )

    # 成功的调用不写任何记录：XDG_STATE_HOME（<state-dir> 所在）没有新文件
    S.assert_fingerprint_unchanged(state_before, S.fingerprint(harness.xdg_state), "XDG_STATE_HOME")
    assert not harness.state_dir.exists(), (
        f"a successful call created the hook state directory: {harness.state_dir}"
    )


@pytest.mark.skipif(
    S.agent_native_adapter_missing(), reason=S.AGENT_NATIVE_MISSING_REASON
)  # 0.8.2 integration (audit int082a): print-config/capabilities need the adapter wheel
def test_agent_settings_untouched(harness: Any) -> None:
    """
    Requirement: 只读、不带凭证、不改设置
    Scenario: 不碰 agent 设置
    """
    vault = harness.vault(C.orchid_and_basalt())
    # GIVEN 隔离的 HOME 下放了合成的 .claude/settings.json、.codex/config.toml、
    # .gemini/settings.json，记下指纹并把它们的权限设成 0000
    # （另加 .codex/hooks.json：适配器包 README 说 Codex 的钩子片段放进它，也是 agent 设置文件）
    before = harness.fake_agent_settings()
    assert sorted(before) == [
        ".claude/settings.json",
        ".codex/config.toml",
        ".codex/hooks.json",
        ".gemini/settings.json",
    ], f"test bug: unexpected synthetic settings: {sorted(before)}"
    for rel, fingerprint in before.items():
        entry = fingerprint["."]
        assert entry["mode"] == "0000" and entry["sha256"] is None, (
            f"test bug: {rel} must be unreadable (0000): {entry}"
        )
    home_before = S.fingerprint(harness.home)
    outputs: list[str] = []

    # WHEN 运行 session-start、closing、print-config、capabilities
    for command in ("session-start", "closing"):
        proc = harness.hook(command, "--root", vault, "--agent", S.MARK_AGENT)
        # THEN 全部按各自正常路径完成（运行时命令不因此降级）
        S.assert_succeeded(proc)
        _assert_expected_output(harness, command, proc)
    for agent in S.SAMPLE_AGENTS:
        shown = harness.hook("print-config", "--agent", agent)
        # 工具命令走各自正常路径：print-config 退出码 0，stderr 是 note: unverified 那一行
        assert shown.returncode == 0, (
            f"print-config --agent {agent} must exit 0:\n{shown.explain()}"
        )
        assert shown.stderr == UNVERIFIED_NOTE + "\n", (
            f"print-config --agent {agent}: stderr must be exactly one line "
            f"{UNVERIFIED_NOTE!r}:\n{shown.explain()}"
        )
        assert shown.stdout, f"print-config --agent {agent} printed nothing:\n{shown.explain()}"
        outputs.append(shown.stdout)
        caps = harness.hook("capabilities", "--agent", agent)
        assert caps.returncode == 0, (
            f"capabilities --agent {agent} must exit 0:\n{caps.explain()}"
        )
        assert caps.stdout, f"capabilities --agent {agent} printed nothing:\n{caps.explain()}"
        outputs.append(caps.stdout)

    # THEN 这三个文件的指纹不变（另加 .codex/hooks.json，适配器包 README 说 Codex 的钩子片段放进它）
    for rel, fingerprint in before.items():
        S.assert_fingerprint_unchanged(fingerprint, S.fingerprint(harness.home / rel), rel)

    # ...；HOME 下没有新文件（<state-dir> 在 harness 里落在 XDG_STATE_HOME 下、不在 HOME 里，
    # 所以 HOME 下必须一个新文件都没有）
    diff = S.fingerprint_diff(home_before, S.fingerprint(harness.home))
    assert diff == {"added": [], "removed": [], "modified": []}, (
        f"HOME changed while the commands ran: {json.dumps(diff, ensure_ascii=False)}"
    )

    # 负对照：合成设置文件里的内容没有漏进工具命令的输出（SHALL NOT 读任何 agent 的设置文件）
    markers = ("synthetic-model", "synthetic-theme", "selectedAuthType")
    leaked = [marker for marker in markers if any(marker in text for text in outputs)]
    assert not leaked, f"content of the synthetic agent settings showed up in the output: {leaked}"


@pytest.mark.parametrize(("command", "situation"), NETWORK_CASES)
def test_no_network(harness: Any, command: str, situation: str) -> None:
    """
    Requirement: 只读、不带凭证、不改设置
    Scenario: 不出网
    """
    root: Path
    if situation == "no-vault":
        root = harness.tmp_path / "no-such-vault"
    else:
        root = harness.vault(C.orchid_and_basalt(), extended=situation != "extended-off")
    # GIVEN 进程内的网络绊线（任何 socket connect 都记录并失败）
    pythonpath, log = harness.tripwire()
    env = S.tripwire_env(log)
    if situation == "timeout":
        # 延迟钩子：组装要 10 秒，默认 --timeout 2.0 秒先到，按 timeout 降级
        env.update({S.TESTING_ENV: "1", S.HOOK_DELAY_ENV: "10000"})

    # tasks.md T4「命令结束后没有遗留子进程」：命令前后的进程表（命令行里带本测试
    # 临时目录的进程）必须一样
    processes_before = S.process_table(str(harness.tmp_path))
    tmp_before = S.fingerprint(harness.tmp)
    # WHEN 运行 session-start 和 closing（这里把 ingest-conversation 和三条降级路径
    # 也过一遍绊线）
    proc = harness.hook(
        command,
        "--root",
        root,
        "--agent",
        S.MARK_AGENT,
        "--session-ref",
        S.MARK_SESSION,
        env=env,
        pythonpath=pythonpath,
    )
    if situation == "ok":
        S.assert_succeeded(proc)
        _assert_expected_output(harness, command, proc)
    else:
        S.assert_degraded(proc, SITUATION_REASON[situation], command=command)

    # THEN 绊线没有记录
    records = S.tripwire_records(log)
    S.assert_no_network(records)
    S.assert_no_leftover_process(
        processes_before,
        S.process_table(str(harness.tmp_path)),
        f"{command} ({situation})",
    )
    # 「hook 命令写文件的范围只有 <state-dir> 下的 …」：子进程的私有 TMPDIR 前后不变
    # （rev9 对抗审查：原来子进程继承运行器的 TMPDIR，临时文件落在谁也不看的地方）
    # (the directory's own mtime is part of the fingerprint: a temp file created and removed
    # shows as a modified ".", as would Python's own tempfile probe -- the spec grants no
    # temp file outside <state-dir>)
    S.assert_fingerprint_unchanged(tmp_before, S.fingerprint(harness.tmp), "TMPDIR")
    # 规划方裁定 Q27（2026-12-06）：三条运行时命令 SHALL NOT 启动任何子进程（「只读、不带凭证、
    # 不改设置」需求加一条）——成功和每条降级路径都查（rev9 只查成功的 ingest-conversation）
    S.assert_no_spawn(records)


@pytest.mark.parametrize("root", URL_ROOTS)
@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
def test_remote_backend(harness: Any, command: str, root: str) -> None:
    """
    Requirement: 只读、不带凭证、不改设置
    Scenario: 远程后端
    """
    pythonpath, log = harness.tripwire()
    # GIVEN --root https://example.invalid/vault（这里再并上 http / ftp 两种 scheme，
    # 以及 closing 和 ingest-conversation 两个运行时命令）
    # 规范缺口：ingest-conversation 不读 vault（「SHALL NOT 读对话文件或 vault」），spec 没单独写
    # 它对 URL 形式的 --root 怎么办；这里按需求正文对「运行时命令」的统称写 remote_not_allowed。
    proc = harness.hook(
        command,
        "--root",
        root,
        "--agent",
        S.MARK_AGENT,
        "--session-ref",
        S.MARK_SESSION,
        env=S.tripwire_env(log),
        pythonpath=pythonpath,
    )
    # THEN 退出码 0，stderr 恰好一行 memfw-hook: degraded remote_not_allowed
    S.assert_degraded(proc, "remote_not_allowed", command=command)
    # ...；绊线没有记录
    S.assert_no_network(S.tripwire_records(log))


# 规范缺口：spec 只写了「--root 是 URL」按 remote_not_allowed 降级，没写不带 scheme 的
# 主机名（example.invalid/vault）算 URL 还是路径。这里按「不是 URL，是一个相对路径」的读法写：
# 该路径不存在，所以 session-start / closing 是 no_vault。若裁决为 remote_not_allowed，只改下面
# 这一个期望词。
# rev9 更正：ingest-conversation 原来也按 no_vault 断言，那是测试的过度推断，和 spec 自己的场景
# 冲突——「写一个请求」不给任何 --root 就要求退出 0、stderr 为空、队列里恰好一个文件，而且该需求
# 明写 ingest SHALL NOT 读对话文件或 vault，所以它不看 --root 指向的路径存不存在。
@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
def test_remote_backend_host_without_scheme(harness: Any, command: str) -> None:
    """
    Requirement: 只读、不带凭证、不改设置
    Scenario: 远程后端
    """
    pythonpath, log = harness.tripwire()
    cwd = harness.cwd()
    proc = harness.hook(
        command,
        "--root",
        "example.invalid/vault",
        "--agent",
        S.MARK_AGENT,
        "--session-ref",
        S.MARK_SESSION,
        env=S.tripwire_env(log),
        pythonpath=pythonpath,
        cwd=cwd,
    )
    if command == "ingest-conversation":
        # 规范缺口：spec 没单独写 ingest 对「不是 URL、但不存在」的 --root 怎么办；这里按
        # 「写一个请求」和「SHALL NOT 读对话文件或 vault」读：它不看这个路径。
        # 「写一个请求」：退出码 0，stdout、stderr 都为空；ingest-queue/ 里恰好一个文件
        S.assert_succeeded(proc)
        assert proc.stdout == "", f"ingest-conversation must print nothing:\n{proc.explain()}"
        requests = S.read_ingest_requests(harness.state_dir)
        assert len(requests) == 1, (
            f"ingest-conversation should have queued exactly one request, got: {sorted(requests)}\n"
            f"{proc.explain()}"
        )
    else:
        S.assert_degraded(proc, "no_vault", command=command)
    S.assert_no_network(S.tripwire_records(log))
