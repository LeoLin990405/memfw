"""T1 -- ingest-conversation: it only enqueues a request and never blocks.

Requirement ``ingest-conversation 只排队、不阻塞`` of ``specs/agent-hooks/spec.md``
-- scenarios ``写一个请求``, ``重复请求去重``, ``队列满`` and ``没有会话标识``.

Every test needs ``memfw hook ingest-conversation``, which the v0.8.0 baseline
does not have (typer answers ``No such command 'hook'`` and exits 2), so every
test asserts the product behaviour first
(exit code, stderr and the always-empty stdout through ``S.assert_succeeded`` /
``S.assert_degraded``) and reads the queue only afterwards; on the baseline
the red is the readable ``runtime command must exit 0 ... returncode: 2``
assertion, never a missing-file error.

The command is run exactly as the scenarios word it -- ``--agent test-agent``
plus the session options, no ``--root`` -- because it SHALL NOT read the vault.
A vault fingerprint is taken anyway, to show that nothing under it was written.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

AGENT = S.MARK_AGENT
#: The session of the scenarios "写一个请求" and "重复请求去重".
SESSION = "synthetic-session-2"
#: A fixed synthetic instant for the requests the tests write themselves.
PREFILL_REQUESTED_AT = "2026-01-01T00:00:00Z"

#: The session sources of the scenario "写一个请求": the ``--session-ref`` of its
#: WHEN, and the same session through stdin (会话标识按「会话标识」需求取得).
SESSION_SOURCES = [
    pytest.param(("--session-ref", SESSION), "", id="session-ref"),
    pytest.param(
        ("--session-from-stdin", "session_id"),
        '{"session_id": "synthetic-session-2"}\n',
        id="session-from-stdin",
    ),
]

#: The ways of not getting a session reference: the scenario's WHEN (neither
#: option), then ``--session-ref`` values that do not follow ``SESSION_REF_RULE``
#: and a stdin value that is not a string -- for this command 取不到就按 bad_args 降级.
NO_SESSION_CASES = [
    pytest.param((), "", id="no-session-option"),
    pytest.param(("--session-ref", ""), "", id="session-ref-empty"),
    pytest.param(("--session-ref", "   "), "", id="session-ref-blank"),
    pytest.param(("--session-ref", "synthetic session"), "", id="session-ref-with-space"),
    pytest.param(
        ("--session-from-stdin", "session_id"),
        '{"session_id": 5}\n',
        id="stdin-value-not-a-string",
    ),
]


def _ingest(harness: Any, *args: object, stdin: str = "", **options: Any) -> S.Proc:
    """Run ``memfw hook ingest-conversation --agent test-agent <args>``."""
    return harness.hook("ingest-conversation", "--agent", AGENT, *args, stdin=stdin, **options)


def _queue_entries(state_dir: Path) -> dict[str, bytes]:
    """``name -> bytes`` of everything in the ingest queue; ``{}`` when it is absent.

    Every directory entry is listed, so a leftover temporary file of a
    non-atomic write shows up as an extra name.
    """
    queue = state_dir / S.INGEST_DIR
    if not queue.exists():
        return {}
    return {
        path.name: path.read_bytes() if path.is_file() else f"<{path.name}: not a file>".encode()
        for path in queue.iterdir()
    }


def _decode(name: str, raw: bytes, *, context: str) -> dict[str, Any]:
    """The request ``raw`` decoded; not a JSON object is an assertion failure."""
    try:
        request = json.loads(raw)
    except ValueError as exc:
        raise AssertionError(f"{name} is not JSON: {raw!r}\n{context}") from exc
    assert isinstance(request, dict), f"{name} is not a JSON object: {raw!r}\n{context}"
    return request


def _assert_request_values(request: dict[str, Any], *, session_ref: str, context: str) -> None:
    """The keys are exactly the spec's four and the fixed values match."""
    extra = sorted(set(request) - set(S.INGEST_KEYS))
    missing = sorted(set(S.INGEST_KEYS) - set(request))
    assert not extra and not missing, (
        f"request keys are not exactly {sorted(S.INGEST_KEYS)}: "
        f"extra={extra} missing={missing}; request={request!r}\n{context}"
    )
    assert request["schema"] == S.INGEST_SCHEMA, f"schema: {request!r}\n{context}"
    assert request["app"] == AGENT, f"app: {request!r}\n{context}"
    assert request["session_ref"] == session_ref, f"session_ref: {request!r}\n{context}"
    assert S.is_iso8601_with_zone(request["requested_at"]), (
        f"requested_at is not an ISO-8601 instant with a zone: {request!r}\n{context}"
    )


def _instant(value: object) -> datetime:
    """``value`` (checked by ``_assert_request_values`` first) as an aware datetime."""
    return datetime.fromisoformat(str(value))


def _prefill_queue(harness: Any, count: int) -> tuple[Path, dict[str, str]]:
    """Put ``count`` requests of different sessions into an empty queue.

    Written directly, the way the spec prescribes: file name
    ``sha256("<agent>\\0<session_ref>")[:16].json``, the four keys, a fixed
    ``requested_at``; directory ``0700``, files ``0600``.  Returns the queue
    directory and ``session_ref -> file name``.
    """
    queue = harness.state_dir / S.INGEST_DIR
    queue.mkdir(parents=True, mode=0o700)
    queue.chmod(0o700)
    names: dict[str, str] = {}
    for index in range(1, count + 1):
        session_ref = f"synthetic-session-{index:04d}"
        name = S.ingest_request_name(AGENT, session_ref)
        payload = {
            "schema": S.INGEST_SCHEMA,
            "app": AGENT,
            "session_ref": session_ref,
            "requested_at": PREFILL_REQUESTED_AT,
        }
        descriptor = os.open(queue / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload))
        names[session_ref] = name
    return queue, names


# ---------------------------------------------------------------------------
# ingest-conversation 只排队、不阻塞 (4 scenarios)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("session_args", "stdin_text"), SESSION_SOURCES)
def test_writes_one_request(
    harness: Any, session_args: tuple[str, ...], stdin_text: str
) -> None:
    """
    Requirement: ingest-conversation 只排队、不阻塞
    Scenario: 写一个请求
    """
    vault = harness.vault(C.orchid_and_basalt())
    before = S.fingerprint(vault)
    pythonpath, log = harness.tripwire()
    # WHEN 以 --agent test-agent --session-ref synthetic-session-2 运行
    proc = _ingest(
        harness,
        *session_args,
        stdin=stdin_text,
        env=harness.env(**S.tripwire_env(log)),
        pythonpath=pythonpath,
    )
    # THEN 退出码 0，stdout、stderr 都为空
    S.assert_succeeded(proc)
    assert proc.stdout == "", f"stdout must stay empty:\n{proc.explain()}"
    entries = _queue_entries(harness.state_dir)
    expected = S.ingest_request_name(AGENT, SESSION)
    # ingest-queue/ 里恰好一个文件
    assert sorted(entries) == [expected], (
        f"queue entries {sorted(entries)} are not exactly [{expected!r}]\n{proc.explain()}"
    )
    # 内容的键恰好是上面四个，值对得上
    request = _decode(expected, entries[expected], context=proc.explain())
    _assert_request_values(request, session_ref=SESSION, context=proc.explain())
    # 目录 0700、文件 0600；<state-dir> 的安全规则同「degraded 记录」（目录不存在时以
    # 0700 创建）
    queue = harness.state_dir / S.INGEST_DIR
    assert S.file_mode(queue) == "0700", f"ingest-queue mode is {S.file_mode(queue)}"
    assert S.file_mode(queue / expected) == "0600", (
        f"request file mode is {S.file_mode(queue / expected)}"
    )
    assert S.file_mode(harness.state_dir) == "0700", (
        f"<state-dir> mode is {S.file_mode(harness.state_dir)}"
    )
    # 没有新进程留下；也不发起任何网络连接
    records = S.tripwire_records(log)
    S.assert_no_spawn(records)
    S.assert_no_network(records)
    # SHALL NOT 读对话文件或 vault -- 读取无法黑盒证明，至少证明没有写
    S.assert_fingerprint_unchanged(before, S.fingerprint(vault), "vault")
    # 成功的调用不写任何记录
    rows = harness.degraded_rows()
    assert rows == [], f"a successful ingest-conversation wrote degraded records: {rows!r}"


def test_duplicate_request_is_deduplicated(harness: Any) -> None:
    """
    Requirement: ingest-conversation 只排队、不阻塞
    Scenario: 重复请求去重
    """
    first = _ingest(harness, "--session-ref", SESSION)
    S.assert_succeeded(first)
    assert first.stdout == "", f"stdout must stay empty:\n{first.explain()}"
    expected = S.ingest_request_name(AGENT, SESSION)
    first_entries = _queue_entries(harness.state_dir)
    assert sorted(first_entries) == [expected], (
        f"queue entries {sorted(first_entries)} are not exactly [{expected!r}]\n{first.explain()}"
    )
    first_request = _decode(expected, first_entries[expected], context=first.explain())
    _assert_request_values(first_request, session_ref=SESSION, context=first.explain())

    # WHEN 同样的参数再运行一次
    second = _ingest(harness, "--session-ref", SESSION)
    S.assert_succeeded(second)
    assert second.stdout == "", f"stdout must stay empty:\n{second.explain()}"
    second_entries = _queue_entries(harness.state_dir)
    # THEN ingest-queue/ 里仍是一个文件
    assert sorted(second_entries) == [expected], (
        f"queue entries {sorted(second_entries)} are not exactly [{expected!r}]\n{second.explain()}"
    )
    second_request = _decode(expected, second_entries[expected], context=second.explain())
    _assert_request_values(second_request, session_ref=SESSION, context=second.explain())
    # THEN requested_at 不早于上一次（只更新 requested_at）
    first_at, second_at = first_request["requested_at"], second_request["requested_at"]
    assert _instant(second_at) >= _instant(first_at), (
        f"requested_at {second_at!r} is earlier than the first run's {first_at!r}\n"
        f"{second.explain()}"
    )
    assert harness.degraded_rows() == [], harness.degraded_rows()


def test_queue_full(harness: Any) -> None:
    """
    Requirement: ingest-conversation 只排队、不阻塞
    Scenario: 队列满
    """
    # GIVEN ingest-queue/ 里已有 200 个不同会话的请求
    queue, names = _prefill_queue(harness, S.INGEST_CAP)
    before = _queue_entries(harness.state_dir)
    assert sorted(before) == sorted(names.values()), f"prefill: {sorted(before)!r}"

    # WHEN 为第 201 个会话运行
    new_session = "synthetic-session-0201"
    assert new_session not in names
    proc = _ingest(harness, "--session-ref", new_session)
    # THEN 退出码 0，stderr 恰好一行 memfw-hook: degraded queue_full
    S.assert_degraded(proc, "queue_full", command="ingest-conversation")
    # THEN 文件数仍是 200（不写文件）
    after = _queue_entries(harness.state_dir)
    touched = set(after) | set(before)
    differing = sorted(name for name in touched if after.get(name) != before.get(name))
    assert after == before, (
        f"the rejected request changed the queue: {len(after)} entries, "
        f"differing names {differing!r}\n{proc.explain()}"
    )
    rows = harness.degraded_rows()
    assert len(rows) == 1, f"exactly one degraded record expected: {rows!r}"
    S.assert_degraded_row(
        rows[0], command="ingest-conversation", reason="queue_full", agent=AGENT
    )

    # THEN 对已在队列里的会话再运行一次则成功
    existing = "synthetic-session-0007"
    proc = _ingest(harness, "--session-ref", existing)
    S.assert_succeeded(proc)
    assert proc.stdout == "", f"stdout must stay empty:\n{proc.explain()}"
    after = _queue_entries(harness.state_dir)
    assert sorted(after) == sorted(before), (
        f"queue entries after the repeat: {len(after)}, expected {len(before)}\n{proc.explain()}"
    )
    # 只更新 requested_at：其余 199 个文件逐字节不变
    changed = sorted(name for name in after if after[name] != before[name])
    assert changed == [names[existing]], (
        f"files changed by the repeat: {changed!r}, expected only {names[existing]!r}\n"
        f"{proc.explain()}"
    )
    request = _decode(names[existing], after[names[existing]], context=proc.explain())
    _assert_request_values(request, session_ref=existing, context=proc.explain())
    # 且那个文件的 requested_at 更新为不早于原来
    assert _instant(request["requested_at"]) >= _instant(PREFILL_REQUESTED_AT), (
        f"requested_at {request['requested_at']!r} is earlier than the prefilled "
        f"{PREFILL_REQUESTED_AT!r}\n{proc.explain()}"
    )
    assert len(harness.degraded_rows()) == 1, harness.degraded_rows()

    # 补充边界：队列里只有 199 个时，新会话成功、变成 200
    (queue / names[existing]).unlink()
    assert len(_queue_entries(harness.state_dir)) == S.INGEST_CAP - 1
    proc = _ingest(harness, "--session-ref", new_session)
    S.assert_succeeded(proc)
    assert proc.stdout == "", f"stdout must stay empty:\n{proc.explain()}"
    after = _queue_entries(harness.state_dir)
    new_name = S.ingest_request_name(AGENT, new_session)
    assert len(after) == S.INGEST_CAP, f"queue entries: {len(after)}, expected {S.INGEST_CAP}"
    assert new_name in after, f"{new_name!r} missing from the queue: {sorted(after)!r}"
    request = _decode(new_name, after[new_name], context=proc.explain())
    _assert_request_values(request, session_ref=new_session, context=proc.explain())


@pytest.mark.parametrize(("session_args", "stdin_text"), NO_SESSION_CASES)
def test_no_session_identifier(
    harness: Any, session_args: tuple[str, ...], stdin_text: str
) -> None:
    """
    Requirement: ingest-conversation 只排队、不阻塞
    Scenario: 没有会话标识
    """
    # WHEN 不给 --session-ref 也不给 --session-from-stdin
    proc = _ingest(harness, *session_args, stdin=stdin_text)
    # THEN 按 bad_args 降级
    S.assert_degraded(proc, "bad_args", command="ingest-conversation")
    # THEN ingest-queue/ 不存在
    queue = harness.state_dir / S.INGEST_DIR
    assert not queue.exists(), (
        f"ingest-queue/ exists after a run without a session reference: "
        f"{sorted(_queue_entries(harness.state_dir))!r}\n{proc.explain()}"
    )
    rows = harness.degraded_rows()
    assert len(rows) == 1, f"exactly one degraded record expected: {rows!r}"
    S.assert_degraded_row(
        rows[0], command="ingest-conversation", reason="bad_args", agent=AGENT
    )


# 规划方裁定 Q21（2026-12-06）：ingest 不需要 vault。--root / MEMFW_ROOT 可选，只用于两件事：
# 值是 URL → remote_not_allowed；用来判断 <state-dir> 是否落在 vault 里。不存在的路径不算失败。
@pytest.mark.parametrize("source", ["option", "env"])
def test_root_that_does_not_exist_is_not_a_failure(harness: Any, source: str) -> None:
    """
    Requirement: ingest-conversation 只排队、不阻塞
    Scenario: 写一个请求
    """
    missing = harness.tmp_path / "no-such-vault-anywhere"
    assert not missing.exists(), f"test bug: {missing} exists"
    root_args: tuple[object, ...] = ("--root", missing) if source == "option" else ()
    env = {"MEMFW_ROOT": str(missing)} if source == "env" else {}
    proc = harness.hook(
        "ingest-conversation",
        "--agent",
        AGENT,
        "--session-ref",
        SESSION,
        *root_args,
        env=harness.env(**env),
    )
    # Q21：不存在的 --root / MEMFW_ROOT 不算失败 →「写一个请求」的 THEN
    S.assert_succeeded(proc)
    assert proc.stdout == "", f"ingest-conversation must print nothing:\n{proc.explain()}"
    requests = S.read_ingest_requests(harness.state_dir)
    assert list(requests) == [S.ingest_request_name(AGENT, SESSION)], (
        f"expected exactly the one request of ({AGENT}, {SESSION}): {sorted(requests)}\n"
        f"{proc.explain()}"
    )
    assert not missing.exists(), f"ingest-conversation created the --root path {missing}"
