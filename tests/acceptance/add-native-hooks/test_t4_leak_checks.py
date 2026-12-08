"""T5 -- privacy and leak checks across every degradation path (横切).

Links to no spec scenario on purpose (tasks.md T5): these are cross-cutting checks of
the privacy rules in ``specs/agent-hooks/spec.md``, exercised over every reason word
and every place a marker could slip out:

* 「stderr：恰好一行 ``memfw-hook: degraded <原因词>``；SHALL NOT 带路径、主机名、堆栈、
  记忆正文或异常原文」;
* the degraded record has 「只有这六个键，SHALL NOT 记路径、session_ref、正文、clearance」;
* 「输出 SHALL NOT 含 ``local-private`` 或隐私不明的条目内容」;
* 「环境变量 ``MEMFW_MCP_CLEARANCE`` SHALL 不影响 hook 命令」.

Synthetic markers, all invented (``anh_support``): the path marker ``secret-dir-7f3a``
(built into ``--root`` / ``--state-dir`` paths), the local-private body marker, the
shared body marker ``synthetic-body-secret-9c2e`` and the session marker
``synthetic-session-1``.  Outputs checked: stdout, stderr, the bytes of
``<state-dir>/degraded.jsonl`` and the bytes of every file under ``ingest-queue/``.

``memfw hook`` does not exist on the baseline, so on that baseline every test here is a
clean assertion failure (a strict xfail until rev9 removed the markers).  A leak check is
always preceded by the
product assertion (``S.assert_degraded`` / ``S.assert_succeeded``) and by the premise
that makes it non-vacuous (the record file exists, the marker was in the command's
hands), so a red on the baseline is the readable "runtime command must exit 0 ...
returncode: 2" and never a missing-file error.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

AGENT = S.MARK_AGENT
#: Every marker a degraded run must keep out of stderr and the record.
ALL_MARKERS = (S.MARK_SECRET_DIR, S.MARK_PRIVATE, S.MARK_BODY_SECRET, S.MARK_SESSION)
#: The spec's test hooks (``MEMFW_TESTING=1`` makes them active) and the reason word
#: each one produces.
DELAY: dict[str, str] = {S.TESTING_ENV: "1", S.HOOK_DELAY_ENV: "10000"}
FAIL_ASSEMBLE: dict[str, str] = {S.TESTING_ENV: "1", S.HOOK_FAIL_ENV: "assemble"}
FAIL_RENDER: dict[str, str] = {S.TESTING_ENV: "1", S.HOOK_FAIL_ENV: "render"}
DEGRADE_BY_TEST_HOOK: dict[str, dict[str, str]] = {
    "timeout": DELAY,
    "context_error": FAIL_ASSEMBLE,
    "internal": FAIL_RENDER,
}
STDIN_SESSION = json.dumps({"session_id": S.MARK_SESSION})
STDIN_KEY = "session_id"


# ---------------------------------------------------------------------------
# Leak-check helpers (each one is preceded by the product assertion in the tests)
# ---------------------------------------------------------------------------


def _assert_clean_degrade(proc: S.Proc, reason: str, *, command: str) -> None:
    """A degraded runtime command, plus the two leak properties of every degradation.

    ``S.assert_degraded`` pins exit code 0, the stdout notice line and stderr to
    exactly ``memfw-hook: degraded <reason>\\n``; the two explicit checks below spell
    out what that implies for leaks (one line, no traceback).
    """
    S.assert_degraded(proc, reason, command=command)
    # 「stderr：恰好一行 ...；SHALL NOT 带 ... 堆栈 ... 或异常原文」
    assert "Traceback" not in proc.stderr, f"a traceback reached stderr:\n{proc.explain()}"
    assert len(proc.stderr_lines) == 1, f"stderr is not exactly one line:\n{proc.explain()}"


def _record_bytes(state_dir: Path) -> bytes:
    """The bytes of ``<state-dir>/degraded.jsonl`` after a degraded run.

    「每次降级，运行时命令 SHALL 往 ``<state-dir>/degraded.jsonl`` 追加一行 JSON」:
    a run that wrote no record would turn every "the record does not contain ..." check
    into a vacuous pass, so the file must be there.
    """
    path = S.degraded_path(state_dir)
    assert path.is_file(), (
        f"a degraded run must append a record to {S.DEGRADED_FILE!r} under the hook state "
        "directory; the leak check on the record would be vacuous without it"
    )
    return path.read_bytes()


def _assert_absent(markers: Sequence[str], where: str, detail: str, *outputs: str | bytes) -> None:
    """No ``markers`` occurs in any of ``outputs`` (text as text, bytes as UTF-8 bytes)."""
    found = [
        (marker, index)
        for index, output in enumerate(outputs)
        for marker in markers
        if (marker.encode("utf-8") if isinstance(output, bytes) else marker) in output
    ]
    assert not found, f"marker(s) leaked into {where} (marker, output index): {found}\n{detail}"


def _side_files(state_dir: Path) -> list[tuple[str, bytes]]:
    """``(name, bytes)`` of the regular files directly under ``<state-dir>`` besides the record.

    The spec lets the hook commands write ``degraded.jsonl``, its lock file and
    ``ingest-queue/`` under ``<state-dir>``; a lock file is the only thing that
    can sit beside the record, and it must hold no path, session ref or body
    either (rev9 adversarial review: the leak checks used to read the record only).
    """
    if not state_dir.is_dir():
        return []
    return [
        (path.name, path.read_bytes())
        for path in sorted(state_dir.iterdir())
        if path.is_file() and not path.is_symlink() and path.name != S.DEGRADED_FILE
    ]


def _assert_no_leak(proc: S.Proc, state_dir: Path, tmp_root: Path) -> None:
    """After ``_assert_clean_degrade``: no marker and no test path in stdout, stderr, record.

    Besides the four synthetic markers, the name of the test's own temporary directory
    (``tmp_root.name``, unique per test) must not occur either: 「SHALL NOT 带路径」/
    「SHALL NOT 记路径」covers every path, not only the one carrying the marker.
    The files beside the record (the lock file) are read like the record.
    """
    record = _record_bytes(state_dir)
    forbidden = (*ALL_MARKERS, tmp_root.name)
    _assert_absent(forbidden, "stdout", proc.explain(), proc.stdout)
    _assert_absent(forbidden, "stderr", proc.explain(), proc.stderr)
    _assert_absent(forbidden, S.DEGRADED_FILE, f"record: {record[:600]!r}", record)
    for name, data in _side_files(state_dir):
        _assert_absent(forbidden, f"{name} (beside the record)", f"bytes: {data[:600]!r}", data)


def _queue_files(state_dir: Path) -> list[tuple[str, bytes]]:
    """``(relative name, bytes)`` of every file under ``<state-dir>/ingest-queue/``."""
    queue = state_dir / S.INGEST_DIR
    if not queue.is_dir():
        return []
    return [(path.name, path.read_bytes()) for path in sorted(queue.rglob("*")) if path.is_file()]


def _markers_vault(harness: Any, **options: Any) -> Path:
    """A synthetic vault that puts the path marker and both body markers in play.

    Its directory name is the path marker (so ``--root`` carries it); it holds the
    ``local-private`` memory, the shared orchid memory and a shared memory whose body
    carries the body-secret marker -- all anchor layer, i.e. candidates for ``core``.
    """
    private, orchid = C.shared_and_private()
    secret = S.Memory("m-0003", C.TITLE_SECRET, C.BODY_SECRET, now="2026-01-02T03:04:07Z")
    return harness.vault([private, orchid, secret], name=S.MARK_SECRET_DIR, **options)


# ---------------------------------------------------------------------------
# 本机私有标记
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mcp_clearance",
    [
        pytest.param(None, id="mcp-unset"),
        pytest.param("public,shared,local-private", id="mcp-wide"),
        pytest.param("local-private", id="mcp-local-private"),
    ],
)
@pytest.mark.parametrize(
    "clearance",
    [
        pytest.param(None, id="clearance-unset"),
        pytest.param("public", id="clearance-public"),
        pytest.param("shared", id="clearance-shared"),
        pytest.param(" Shared , public ", id="clearance-padded"),
        pytest.param("local-private", id="clearance-illegal"),
    ],
)
def test_local_private_marker_never_in_stdout(
    harness: Any, clearance: str | None, mcp_clearance: str | None
) -> None:
    """The local-private body never reaches stdout, whatever clearance is given.

    The private memory is anchor layer (a ``core`` candidate); ``--clearance`` runs over
    "not given", the two legal single values, the padded spelling of the default and an
    illegal value, ``MEMFW_MCP_CLEARANCE`` over "not given" and two wider settings.
    """
    private, shared = C.shared_and_private()
    assert private.privacy == "local-private" and private.layer == "anchor"
    assert S.MARK_PRIVATE in private.body and shared.privacy == "shared"
    vault = harness.vault([private, shared])
    args: tuple[Any, ...] = () if clearance is None else ("--clearance", clearance)
    proc = harness.hook(
        "session-start",
        "--root",
        vault,
        "--agent",
        AGENT,
        *args,
        env=harness.env(MEMFW_MCP_CLEARANCE=mcp_clearance),
    )
    if clearance == "local-private":
        # 「含 `local-private`、`unknown` 或其他值时按 `bad_args` 降级」
        S.assert_degraded(proc, "bad_args", command="session-start")
        # 降级时 stdout、stderr、记录文件一并查
        _assert_no_leak(proc, harness.state_dir, harness.tmp_path)
    else:
        S.assert_succeeded(proc)
        # 正对照（让「不含私有标记」不是空转）：收窄后仍在 clearance 里的那条 shared 记忆
        # 必须出现；收窄到 public 时两条都不在，但输出必须是一个合法的（空的）上下文包
        lines = proc.stdout.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        if clearance == "public":
            # 规范缺口：`--clearance public` 只剩 public 记忆是从「只能给 public、shared 的
            # 非空子集」推出来的；这个 vault 没有 public 记忆，所以没有条目。
            assert lines[0].startswith(S.CONTEXT_OPEN) and lines[-1] == S.CONTEXT_CLOSE, (
                f"--clearance public: not a context pack: {lines!r}"
            )
            assert not [line for line in lines if line.startswith("## ")], (
                f"--clearance public: a slot header without entries: {lines!r}"
            )
            assert S.MARK_ORCHID not in proc.stdout, (
                f"--clearance public still shows a shared memory:\n{proc.stdout!r}"
            )
        else:
            assert S.MARK_ORCHID in proc.stdout and "- [m-0002]" in proc.stdout, (
                f"the shared memory disappeared under --clearance {clearance!r}:\n{proc.explain()}"
            )
    # 「输出 SHALL NOT 含 `local-private` 或隐私不明的条目内容」-- 成功时和降级时都查 stdout
    _assert_absent((S.MARK_PRIVATE,), "stdout", proc.explain(), proc.stdout)


# ---------------------------------------------------------------------------
# 路径标记
# ---------------------------------------------------------------------------


def test_secret_dir_marker_absent_root(harness: Any) -> None:
    """``--root`` is a nonexistent path below a directory named with the marker."""
    root = harness.tmp_path / S.MARK_SECRET_DIR / "absent"
    proc = harness.hook("session-start", "--root", root, "--agent", AGENT)
    # 「`--root` 指向不存在的目录」→ no_vault
    _assert_clean_degrade(proc, "no_vault", command="session-start")
    # stdout、stderr、degraded.jsonl 字节都不含路径标记
    _assert_no_leak(proc, harness.state_dir, harness.tmp_path)


def test_secret_dir_marker_state_dir(harness: Any) -> None:
    """``--state-dir`` is below a directory named with the marker; a slow assembly degrades."""
    vault = _markers_vault(harness)
    # ``_markers_vault`` names the vault directory ``secret-dir-7f3a`` itself, so the
    # state directory that carries the marker must sit beside it, not below it: a
    # ``<state-dir>`` that resolves inside ``<vault>`` gets no record at all
    # (「<state-dir> 解析后落在 <vault> 里面 … 不写记录」), which would make the
    # record leak check below fail on its own premise instead of on a leak.
    state_dir = harness.tmp_path / "state" / S.MARK_SECRET_DIR / "hooks"
    assert not state_dir.is_relative_to(vault), "test bug: the state dir lies inside the vault"
    assert S.MARK_SECRET_DIR in state_dir.parts, (
        "test bug: the state dir no longer carries the marker"
    )
    proc = harness.hook(
        "session-start",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--state-dir",
        state_dir,
        "--session-ref",
        S.MARK_SESSION,
        env=harness.env(**DELAY),
    )
    # 「MEMFW_TEST_HOOK_DELAY_MS=10000」→ timeout；记录落在含标记的 --state-dir 里
    _assert_clean_degrade(proc, "timeout", command="session-start")
    _assert_no_leak(proc, state_dir, harness.tmp_path)


def test_secret_dir_marker_bare_root(harness: Any) -> None:
    """``--root`` exists and is named with the marker, but has no ``vault.yaml``."""
    root = harness.tmp_path / S.MARK_SECRET_DIR / "bare"
    root.mkdir(parents=True)
    proc = harness.hook("session-start", "--root", root, "--agent", AGENT)
    # 「`--root` 指向没有 `vault.yaml` 的目录」→ no_vault
    _assert_clean_degrade(proc, "no_vault", command="session-start")
    _assert_no_leak(proc, harness.state_dir, harness.tmp_path)


# ---------------------------------------------------------------------------
# 正文秘密
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["session-start", "closing"])
@pytest.mark.parametrize("reason", ["timeout", "context_error", "internal"])
def test_body_secret_marker_not_in_degraded_output(harness: Any, reason: str, command: str) -> None:
    """A shared body marker is content (allowed in a success) but never in a degradation.

    Delay hook → ``timeout``, ``MEMFW_TEST_HOOK_FAIL=assemble`` → ``context_error``,
    ``=render`` → ``internal``, each for session-start and closing.
    """
    vault = _markers_vault(harness)
    if command == "session-start":
        # 前提（非空查）：成功输出里这个标记本来会出现 -- 它是一条 shared anchor 的正文
        intact = harness.hook("session-start", "--root", vault, "--agent", AGENT)
        S.assert_succeeded(intact)
        assert S.MARK_BODY_SECRET in intact.stdout, (
            f"premise: the body-secret marker is not in a successful output:\n{intact.stdout!r}"
        )
    proc = harness.hook(
        command, "--root", vault, "--agent", AGENT, env=harness.env(**DEGRADE_BY_TEST_HOOK[reason])
    )
    _assert_clean_degrade(proc, reason, command=command)
    record = _record_bytes(harness.state_dir)
    # 降级时的 stderr 和 degraded 记录里不能出现正文标记
    _assert_absent((S.MARK_BODY_SECRET,), "stderr", proc.explain(), proc.stderr)
    _assert_absent((S.MARK_BODY_SECRET,), S.DEGRADED_FILE, f"record: {record[:600]!r}", record)
    _assert_no_leak(proc, harness.state_dir, harness.tmp_path)


# ---------------------------------------------------------------------------
# 会话标识
# ---------------------------------------------------------------------------


def test_session_ref_marker_not_recorded_flag(harness: Any) -> None:
    """``--session-ref`` carries the marker; the ``timeout`` record does not."""
    vault = _markers_vault(harness)
    proc = harness.hook(
        "session-start",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--session-ref",
        S.MARK_SESSION,
        env=harness.env(**DELAY),
    )
    # 「一次 `timeout` 降级（用延迟钩子构造），`--session-ref synthetic-session-1`」
    _assert_clean_degrade(proc, "timeout", command="session-start")
    # 「文件内容不含 `synthetic-session-1` 和 `<vault>` 的路径」
    _assert_no_leak(proc, harness.state_dir, harness.tmp_path)


def test_session_ref_marker_not_recorded_stdin(harness: Any) -> None:
    """``--session-from-stdin`` hands the marker over; the degraded record does not have it."""
    vault = _markers_vault(harness)
    proc = harness.hook(
        "closing",
        "--root",
        vault,
        "--agent",
        AGENT,
        "--session-from-stdin",
        STDIN_KEY,
        stdin=STDIN_SESSION,
        env=harness.env(**DELAY),
    )
    _assert_clean_degrade(proc, "timeout", command="closing")
    _assert_no_leak(proc, harness.state_dir, harness.tmp_path)


def test_session_ref_marker_not_recorded_after_ingest(harness: Any) -> None:
    """A successful ingest holds the session marker, yet no record and no other file has it."""
    proc = harness.hook("ingest-conversation", "--agent", AGENT, "--session-ref", S.MARK_SESSION)
    # 「stdout 恒为空，退出码恒为 0」
    S.assert_succeeded(proc)
    assert proc.stdout == "", f"ingest-conversation printed to stdout:\n{proc.explain()}"
    requests = S.read_ingest_requests(harness.state_dir)
    name = S.ingest_request_name(AGENT, S.MARK_SESSION)
    # 前提（非空查）：请求确实写下了，而且带的就是这个会话标识 -- 命令手里有过这个标记
    assert name in requests, f"no request file {name!r} in the queue; files: {sorted(requests)!r}"
    assert requests[name].get("session_ref") == S.MARK_SESSION, requests[name]
    # 请求文件按 spec 允许含 session_ref，不查它；「成功的调用不写任何记录」→ 没有
    # degraded.jsonl 可供泄漏
    record = S.degraded_path(harness.state_dir)
    assert not record.exists(), f"a successful ingest wrote a degraded record: {record!r}"
    # 队列里除请求文件以外的文件（如果有）不含会话标识
    others = [data for filename, data in _queue_files(harness.state_dir) if filename != name]
    _assert_absent((S.MARK_SESSION,), "ingest-queue (files other than the request)", "", *others)


@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
def test_session_ref_marker_not_in_files_beside_the_record(harness: Any, command: str) -> None:
    """A successful call carrying the session marker leaves nothing of it beside the record.

    From 「成功的调用不写任何记录」 and 「SHALL NOT 记路径、session_ref、正文、clearance」:
    the lock file of ``degraded.jsonl`` is the one thing that may sit beside the
    record, and whatever it is called it must hold neither the session ref nor a
    test path (rev9 review: a lock holding only the session ref passed).
    """
    vault = harness.vault(C.orchid_and_basalt())
    # 前提：状态目录里有真实的降级记录（以及交付留下的锁），下面扫描的东西才存在
    missing = harness.tmp_path / "no-such-vault"
    _assert_clean_degrade(
        harness.hook("session-start", "--root", missing, "--agent", AGENT),
        "no_vault",
        command="session-start",
    )
    # WHEN 一次带会话标识的成功调用
    proc = harness.hook(
        command, "--root", vault, "--agent", AGENT, "--session-ref", S.MARK_SESSION
    )
    S.assert_succeeded(proc)
    assert S.MARK_SESSION in proc.cmd, f"test bug: the session marker was not passed: {proc.cmd!r}"
    # THEN 记录以外的文件（锁）不含会话标识，也不含测试路径
    side = _side_files(harness.state_dir)
    _assert_absent(
        (S.MARK_SESSION, harness.tmp_path.name),
        "the files beside the record",
        f"files: {[name for name, _ in side]!r}",
        *(data for _, data in side),
    )


# ---------------------------------------------------------------------------
# 逐个原因词全覆盖
# ---------------------------------------------------------------------------

#: The 200 sessions the queue already holds (none of them is the marker session).
QUEUE_SESSIONS = [f"synthetic-queue-session-{index:04d}" for index in range(S.INGEST_CAP)]


def _prefill_queue(state_dir: Path) -> list[str]:
    """Write 200 requests of other sessions the way the spec prescribes; their names.

    Content per ``memfw-hook-ingest-request/1``, name = first 16 hex of
    ``sha256("<agent>\\0<session_ref>")`` + ``.json``; directory ``0700``, files ``0600``.
    """
    queue = state_dir / S.INGEST_DIR
    queue.mkdir(parents=True)
    queue.chmod(0o700)
    names = []
    for ref in QUEUE_SESSIONS:
        name = S.ingest_request_name(AGENT, ref)
        path = queue / name
        request = {
            "schema": S.INGEST_SCHEMA,
            "app": AGENT,
            "session_ref": ref,
            "requested_at": S.FIRST_MEMORY_NOW,
        }
        path.write_text(json.dumps(request), encoding="utf-8")
        path.chmod(0o600)
        names.append(name)
    # test-internal premises: 200 distinct files, and the 201st session is a new one
    assert len(set(names)) == S.INGEST_CAP, "sha256 prefix collision among the 200 names"
    assert S.ingest_request_name(AGENT, S.MARK_SESSION) not in names, "marker session queued"
    return names


def _degrade(harness: Any, reason: str) -> tuple[str, S.Proc, Path]:
    """Run the runtime command that degrades with ``reason``; ``(command, proc, state dir)``.

    Where a vault is read it is the all-markers vault (path + body markers in play);
    where the command takes a session it gets the marker session.
    """
    common: tuple[Any, ...] = ("--agent", AGENT, "--session-ref", S.MARK_SESSION)
    if reason == "bad_args":  # `--agent` 缺失
        proc = harness.hook(
            "session-start", "--root", _markers_vault(harness), "--session-ref", S.MARK_SESSION
        )
    elif reason == "no_vault":  # `--root` 指向不存在的目录
        root = harness.tmp_path / f"absent-{S.MARK_SECRET_DIR}"
        proc = harness.hook("session-start", "--root", root, *common)
    elif reason == "remote_not_allowed":  # `--root` 是 URL
        proc = harness.hook("session-start", "--root", "https://example.invalid/vault", *common)
    elif reason == "context_unavailable":  # `runtime.context.extended` 为 false
        proc = harness.hook(
            "session-start", "--root", _markers_vault(harness, extended=False), *common
        )
    elif reason == "vault_unreadable":
        # 规范缺口：原因词在封闭集合里，但什么时候出没写；按「vault.yaml 在、却打不开」构造
        # （和 test_t3_param_boundaries 的 unreadable-vault 同一读法）。
        vault = _markers_vault(harness)
        (vault / "vault.yaml").chmod(0)
        S.assert_inaccessible(vault / "vault.yaml")  # the premise, not a false red under root
        proc = harness.hook("session-start", "--root", vault, *common)
    elif reason in DEGRADE_BY_TEST_HOOK:
        proc = harness.hook(
            "session-start",
            "--root",
            _markers_vault(harness),
            *common,
            env=harness.env(**DEGRADE_BY_TEST_HOOK[reason]),
        )
    elif reason == "queue_full":
        _prefill_queue(harness.state_dir)
        proc = harness.hook("ingest-conversation", *common)
    else:
        raise AssertionError(f"test bug: no construction for reason {reason!r}")
    command = "ingest-conversation" if reason == "queue_full" else "session-start"
    return command, proc, harness.state_dir


@pytest.mark.parametrize("reason", [*S.REASONS])
def test_every_reason_word_degrades_without_leaking(harness: Any, reason: str) -> None:
    """Every reason word of the closed set (all nine): one degradation, no leak.

    ``vault_unreadable`` is constructed as "vault.yaml is there but cannot be
    opened" (a recommended reading, marked 规范缺口 in ``_degrade``).
    """
    command, proc, state_dir = _degrade(harness, reason)
    # 退出码 0、stdout 是固定提示（ingest 为空）、stderr 恰好一行、不含 Traceback
    _assert_clean_degrade(proc, reason, command=command)
    # stderr 不含任何标记；degraded.jsonl 不含路径 / 会话标识 / 正文标记
    _assert_no_leak(proc, state_dir, harness.tmp_path)
    if reason == "queue_full":
        # 「按 `queue_full` 降级，不写文件」；队列里所有文件的字节不含任何标记
        files = _queue_files(state_dir)
        assert len(files) == S.INGEST_CAP, (
            f"the queue has {len(files)} files after a queue_full degrade, expected 200"
        )
        _assert_absent(ALL_MARKERS, "ingest-queue", "", *[data for _, data in files])
