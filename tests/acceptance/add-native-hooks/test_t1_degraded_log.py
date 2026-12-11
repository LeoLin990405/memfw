"""T1 -- the degraded record of the runtime commands.

Requirement ``degraded 记录`` (scenarios 记一行只含元数据, 记录上限, 状态目录在 vault 里,
状态目录不可写, 成功不写记录) of ``specs/agent-hooks/spec.md``, plus the resolution
order of ``<state-dir>`` that the 通用约定 fixes (linked to 记一行只含元数据).

Every test first runs a ``memfw hook`` command and asserts its product behaviour
(exit code, stderr, stdout) with ``S.assert_degraded`` / ``S.assert_succeeded``;
only then is ``degraded.jsonl`` read.  On the baseline the command does not exist
(typer exits 2 with ``No such command 'hook'``), so on that baseline every
test of the new behaviour is a clean red at that first assertion (a strict
xfail until rev9 removed the markers on the delivery, see ``anh_fixtures``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

#: ``--state-dir`` is not given: this environment variable is read next (通用约定).
STATE_DIR_ENV = "MEMFW_HOOK_STATE_DIR"

#: The hook state directory under ``HOME`` when ``XDG_STATE_HOME`` is unset
#: (通用约定: ``~/.local/state/memfw/hooks`` -- note the dot of ``.local``).
HOME_STATE_REL = (".local", "state", "memfw", "hooks")

#: A session ref that makes ``ingest-conversation`` succeed were it not degraded.
INGEST_SESSION_REF = "synthetic-session-2"

#: An app name that cannot comply with any app-name rule: it contains a space.
INVALID_AGENT = "two words"

#: The five failures of the 逐个原因词 scenario and their reason words.
REASON_WORD_CASES = (
    ("agent-missing", "bad_args"),
    ("root-missing", "no_vault"),
    ("root-without-vault-yaml", "no_vault"),
    ("fail-assemble", "context_error"),
    ("fail-render", "internal"),
)

def fine_args(vault: Path, *more: object) -> list[object]:
    """``--root <vault> --agent test-agent`` plus ``more``: a call without any defect."""
    return ["--root", vault, "--agent", S.MARK_AGENT, *more]


def slow() -> dict[str, str]:
    """A slow assembly: the 10 s delay hook, switched on by ``MEMFW_TESTING=1``."""
    return {S.TESTING_ENV: "1", S.HOOK_DELAY_ENV: "10000"}


def bad_args_call(h: Any, vault: Path, *more: object) -> S.Proc:
    """A session-start whose only defect is an unknown option (``bad_args``)."""
    return h.hook("session-start", *fine_args(vault, "--no-such-flag", *more))


def reason_word_call(h: Any, case: str) -> S.Proc:
    """A session-start that fails the way the 逐个原因词 scenario constructs."""
    if case == "agent-missing":  # --agent 缺失 (a valid --root: the agent is the only defect)
        return h.hook("session-start", "--root", h.vault(C.orchid_and_basalt()))
    if case == "root-missing":  # --root 指向不存在的目录
        missing = h.tmp_path / "no-such-vault-dir"
        return h.hook("session-start", "--root", missing, "--agent", S.MARK_AGENT)
    if case == "root-without-vault-yaml":  # --root 指向没有 vault.yaml 的目录
        empty = h.tmp_path / "empty-dir"
        empty.mkdir()
        return h.hook("session-start", "--root", empty, "--agent", S.MARK_AGENT)
    # MEMFW_TEST_HOOK_FAIL=assemble / render（带 MEMFW_TESTING=1）
    env = {S.TESTING_ENV: "1", S.HOOK_FAIL_ENV: case.removeprefix("fail-")}
    return h.hook("session-start", *fine_args(h.vault(C.orchid_and_basalt())), env=h.env(**env))


def synthetic_row(index: int) -> dict[str, Any]:
    """A legal ``memfw-hook-degraded/1`` record, told apart by ``elapsed_ms``."""
    return {
        "schema": S.DEGRADED_SCHEMA,
        "at": "2026-01-01T00:00:00+00:00",
        "command": "session-start",
        "agent": S.MARK_AGENT,
        "reason": "bad_args",
        "elapsed_ms": index,
    }


def _prefill_queue(h: Any, count: int) -> None:
    """Put ``count`` requests of other sessions into an empty ingest queue.

    Written directly the way the spec prescribes (file name
    ``sha256("<agent>\\0<session_ref>")[:16].json``, the four keys); a full
    queue makes the next new session degrade with ``queue_full``.
    """
    queue = h.state_dir / S.INGEST_DIR
    h.state_dir.mkdir(parents=True, mode=0o700)
    queue.mkdir(mode=0o700)
    for directory in (h.state_dir.parent, h.state_dir, queue):
        directory.chmod(0o700)
    for index in range(1, count + 1):
        session_ref = f"synthetic-prefill-{index:04d}"
        payload = {
            "schema": S.INGEST_SCHEMA,
            "app": S.MARK_AGENT,
            "session_ref": session_ref,
            "requested_at": "2026-01-01T00:00:00Z",
        }
        name = S.ingest_request_name(S.MARK_AGENT, session_ref)
        descriptor = os.open(queue / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload))


def file_bytes(root: Path) -> dict[str, str]:
    """``relative path -> sha256`` of every file below ``root``; ``{}`` when absent."""
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): S.sha256_file(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def holds_a_record(path: Path) -> bool:
    """The file holds at least one ``memfw-hook-degraded/1`` line."""
    try:
        data = path.read_bytes()
    except OSError:  # not readable: not a file the test can clear
        return True
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("schema") == S.DEGRADED_SCHEMA:
            return True
    return False


#: 规划方裁定 Q22（2026-12-06）：锁文件写死为 ``<state-dir>/degraded.lock``（入队与降级记录共用），
#: 权限 ``0600``，内容为空或不超过 64 字节，不含路径、session_ref、正文或 clearance；可以长期保留。
#: 只有 ingest 和降级路径可以创建它；session-start / closing 成功时不创建任何文件。
LOCK_FILE = "degraded.lock"
LOCK_MAX_BYTES = 64
LOCK_FORBIDDEN = (b"/", b"{", b"}", b"\n", b"\r", b"\t")
#: Q22：写文件的范围只有 degraded.jsonl、degraded.lock、ingest-queue/（外加命令执行期间的同目录
#: 临时文件，命令退出后不得残留）。
ALLOWED_TOP_LEVEL = frozenset({S.DEGRADED_FILE, LOCK_FILE, S.INGEST_DIR})


def is_record_lock(state_dir: Path, rel: str) -> bool:
    """``rel`` is the lock file 规划方裁定 Q22 names, and it holds nothing it may not hold.

    Exactly ``degraded.lock`` directly under ``<state-dir>``: a regular file, mode ``0600``,
    at most ``LOCK_MAX_BYTES`` bytes, no path separator, brace, line break or control
    character in it, and no record line.  Any other name is not the lock file (rev9 let
    anything lock-shaped pass; Q22 replaced the shape by the name).
    """
    if rel != LOCK_FILE:
        return False
    path = state_dir / rel
    if path.is_symlink() or not path.is_file():
        return False
    try:
        if path.lstat().st_size > LOCK_MAX_BYTES:
            return False
        data = path.read_bytes()
    except OSError:  # not readable: not a file the test can clear
        return False
    if S.file_mode(path) != "0600":
        return False
    if any(token in data for token in LOCK_FORBIDDEN) or any(byte < 32 for byte in data):
        return False
    return not holds_a_record(path)


def leftover_tmp_files(state_dir: Path) -> list[str]:
    """Every ``*.tmp`` below ``state_dir``, dot-files included (规划方裁定 Q22 / Q31).

    ``os.walk`` instead of ``glob("*.tmp")``: a glob that skips names starting with a dot
    misses ``.degraded.lock.<hex>.tmp``, the shape rev9 saw left behind.
    """
    if not state_dir.exists():
        return []
    found = []
    for directory, _dirs, files in os.walk(state_dir):
        for name in files:
            if name.endswith(".tmp"):
                found.append((Path(directory) / name).relative_to(state_dir).as_posix())
    return sorted(found)


def assert_state_dir_contents(state_dir: Path, what: str) -> None:
    """规划方裁定 Q22: ``<state-dir>`` holds only the names the ruling lists, nothing else.

    No ``*.tmp`` (dot-files included) survives the command; a ``degraded.lock`` that exists
    is the lock file of Q22 (mode, size, content).
    """
    assert not leftover_tmp_files(state_dir), (
        f"{what}: temporary files survived the command under <state-dir>: "
        f"{leftover_tmp_files(state_dir)}"
    )
    if not state_dir.exists():
        return
    names = sorted(path.name for path in state_dir.iterdir())
    stray = [name for name in names if name not in ALLOWED_TOP_LEVEL]
    assert not stray, (
        f"{what}: <state-dir> holds names outside degraded.jsonl / degraded.lock / ingest-queue/ "
        f"(规划方裁定 Q22): {stray} (all: {names})"
    )
    if LOCK_FILE in names:
        lock = state_dir / LOCK_FILE
        assert is_record_lock(state_dir, LOCK_FILE), (
            f"{what}: degraded.lock is not what Q22 allows (0600, at most {LOCK_MAX_BYTES} bytes, "
            f"no path / JSON / line break): mode {S.file_mode(lock)}, "
            f"{lock.lstat().st_size} bytes, {lock.read_bytes()[:80]!r}"
        )


def assert_record_file_modes(state_dir: Path) -> None:
    """目录权限 0700，文件 0600."""
    assert S.file_mode(state_dir) == "0700", (
        f"state dir mode is {S.file_mode(state_dir)}, not 0700: {state_dir}"
    )
    assert S.file_mode(S.degraded_path(state_dir)) == "0600", (
        f"record file mode is {S.file_mode(S.degraded_path(state_dir))}, not 0600"
    )


def assert_one_row(rows: list[dict[str, Any]], where: Path) -> dict[str, Any]:
    """The record file holds exactly one row; returns it."""
    assert len(rows) == 1, f"expected exactly one record in {where}, got {len(rows)}: {rows!r}"
    return rows[0]


# ---------------------------------------------------------------------------
# Requirement: degraded 记录
# ---------------------------------------------------------------------------


#: How each runtime command is degraded for the "记一行只含元数据" scenario: the
#: two commands that assemble a context through the delay hook (``timeout``),
#: ingest-conversation through a full queue (it has no assembly stage, so the
#: delay hook cannot be its GIVEN; ``queue_full`` is its own reason word).
RECORD_CASES = [
    ("session-start", "timeout", "delay"),
    ("closing", "timeout", "delay"),
    ("ingest-conversation", "queue_full", "queue-full"),
]


@pytest.mark.parametrize(("command", "reason", "how"), RECORD_CASES)
def test_record_one_line_of_metadata_only(
    harness: Any, command: str, reason: str, how: str
) -> None:
    """
    Requirement: degraded 记录
    Scenario: 记一行只含元数据
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # a fresh harness: the state directory does not exist, so "恰好多一行" counts from zero
    assert not h.state_dir.exists(), f"test bug: {h.state_dir} exists before any hook ran"
    # GIVEN 一次 timeout 降级（用延迟钩子构造），--session-ref synthetic-session-1
    # (closing and ingest-conversation record their own command name; the latter
    # is degraded by a full queue instead -- see RECORD_CASES -- and is run
    # without --root, as its own scenarios word it: it SHALL NOT read the vault.)
    args: list[object] = ["--agent", S.MARK_AGENT, "--session-ref", S.MARK_SESSION]
    env: dict[str, str | None] = {}
    if how == "queue-full":
        _prefill_queue(h, S.INGEST_CAP)
    else:
        args = fine_args(vault, "--session-ref", S.MARK_SESSION)
        env = slow()
    proc = h.hook(command, *args, env=h.env(**env))
    S.assert_degraded(proc, reason, command=command)
    # THEN <state-dir>/degraded.jsonl 恰好多一行
    row = assert_one_row(h.degraded_rows(), h.state_dir)
    # THEN 键集合恰好是上面六个；reason 为 timeout
    assert set(row) == set(S.DEGRADED_KEYS), (
        f"record keys differ from the spec: extra={sorted(set(row) - set(S.DEGRADED_KEYS))} "
        f"missing={sorted(set(S.DEGRADED_KEYS) - set(row))} row={row!r}"
    )
    assert row["reason"] == reason, row
    # agent 是 --agent 给的名字; at / elapsed_ms have the fixed shapes
    S.assert_degraded_row(row, command=command, reason=reason, agent=S.MARK_AGENT)
    # THEN 文件内容不含 synthetic-session-1 和 <vault> 的路径
    # (只有这六个键，SHALL NOT 记路径、session_ref、正文、clearance)
    raw = S.degraded_path(h.state_dir).read_bytes()
    for label, needle in (
        ("session ref", S.MARK_SESSION),
        ("vault path", str(vault)),
        ("state-dir path", str(h.state_dir)),
        ("harness temp dir", str(h.tmp_path)),
    ):
        assert needle.encode("utf-8") not in raw, f"the record file contains the {label}: {raw!r}"
    # THEN 目录权限 0700，文件 0600
    assert_record_file_modes(h.state_dir)


@pytest.mark.parametrize("agent", [None, INVALID_AGENT], ids=["agent-missing", "agent-invalid"])
def test_record_one_line_of_metadata_only_agent_is_null(harness: Any, agent: str | None) -> None:
    """
    Requirement: degraded 记录
    Scenario: 记一行只含元数据

    ``agent`` is ``<合规的 app 名或 null>``: a ``bad_args`` degrade without a
    compliant ``--agent`` records ``null``.
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    args = ["--root", vault] if agent is None else ["--root", vault, "--agent", agent]
    proc = h.hook("session-start", *args)
    S.assert_degraded(proc, "bad_args", command="session-start")
    row = assert_one_row(h.degraded_rows(), h.state_dir)
    S.assert_degraded_row(row, command="session-start", reason="bad_args", agent=None)
    assert_record_file_modes(h.state_dir)


@pytest.mark.parametrize(
    ("case", "reason"), REASON_WORD_CASES, ids=[case for case, _ in REASON_WORD_CASES]
)
def test_record_one_line_of_metadata_only_every_reason_word(
    harness: Any, case: str, reason: str
) -> None:
    """
    Requirement: degraded 记录
    Scenario: 记一行只含元数据

    每次降级 appends one line whose ``reason`` is the stderr's reason word --
    checked for the five failures of the 逐个原因词 scenario.
    """
    h = harness
    proc = reason_word_call(h, case)
    S.assert_degraded(proc, reason, command="session-start")
    row = assert_one_row(h.degraded_rows(), h.state_dir)
    agent = None if case == "agent-missing" else S.MARK_AGENT
    S.assert_degraded_row(row, command="session-start", reason=reason, agent=agent)


@pytest.mark.parametrize(
    "case", ["flag-beats-env", "env-beats-xdg", "xdg-default", "home-default"]
)
def test_record_one_line_of_metadata_only_state_dir_resolution(harness: Any, case: str) -> None:
    """
    Requirement: degraded 记录
    Scenario: 记一行只含元数据

    Where the record lands (通用约定): ``--state-dir``, else
    ``MEMFW_HOOK_STATE_DIR``, else ``$XDG_STATE_HOME/memfw/hooks``, else
    ``~/.local/state/memfw/hooks`` when ``XDG_STATE_HOME`` is unset.
    """
    h = harness
    flag_state = h.tmp_path / "flag-state"
    env_state = h.tmp_path / "env-state"
    xdg_default = h.state_dir
    home_default = h.home.joinpath(*HOME_STATE_REL)
    everywhere = [flag_state, env_state, xdg_default, home_default]
    args: list[object] = []
    env: dict[str, str | None] = {}
    if case == "flag-beats-env":
        expected = flag_state
        args = ["--state-dir", flag_state]
        env = {STATE_DIR_ENV: str(env_state)}
    elif case == "env-beats-xdg":
        expected = env_state
        env = {STATE_DIR_ENV: str(env_state)}
    elif case == "xdg-default":
        expected = xdg_default
    else:
        expected = home_default
        env = {"XDG_STATE_HOME": None}
    # a failure that is not an argument error (an argument parser might reject
    # the whole command line before it resolves --state-dir): --root is missing
    proc = h.hook(
        "session-start",
        "--root",
        h.tmp_path / "no-such-vault-dir",
        "--agent",
        S.MARK_AGENT,
        *args,
        env=h.env(**env),
    )
    S.assert_degraded(proc, "no_vault", command="session-start")
    row = assert_one_row(S.read_degraded(expected), expected)
    S.assert_degraded_row(row, command="session-start", reason="no_vault", agent=S.MARK_AGENT)
    # degraded.jsonl 出现在期望的目录、别处没有
    for other in everywhere:
        if other != expected:
            assert not S.degraded_path(other).exists(), f"a record file was written to {other}"
    assert_record_file_modes(expected)


@pytest.mark.parametrize(
    ("existing", "kept_from"), [(1000, 1), (999, 0)], ids=["already-1000", "at-999"]
)
def test_record_cap(harness: Any, existing: int, kept_from: int) -> None:
    """
    Requirement: degraded 记录
    Scenario: 记录上限
    """
    h = harness
    state_dir = h.state_dir
    state_dir.mkdir(parents=True)
    state_dir.chmod(0o700)
    path = S.degraded_path(state_dir)
    # GIVEN degraded.jsonl 已有 1000 行 (and once 999: the boundary just below the cap)
    old = [synthetic_row(index) for index in range(existing)]
    path.write_text("".join(json.dumps(row) + "\n" for row in old), encoding="utf-8")
    path.chmod(0o600)
    vault = h.vault(C.orchid_and_basalt())
    # WHEN 再降级一次
    proc = bad_args_call(h, vault)
    S.assert_degraded(proc, "bad_args", command="session-start")
    # THEN 文件仍是 1000 行
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == S.DEGRADED_KEEP, f"the file has {len(lines)} lines, not 1000"
    rows = h.degraded_rows()
    assert len(rows) == S.DEGRADED_KEEP, f"the file decodes to {len(rows)} rows, not 1000"
    # THEN 第一行是原来的第二行 (from 999 lines: the original first row stays)
    assert rows[0] == old[kept_from], f"first row is {rows[0]!r}, expected {old[kept_from]!r}"
    assert rows[:-1] == old[kept_from:], "the kept rows are not the newest old rows, in order"
    # THEN 最后一行是新记录
    S.assert_degraded_row(rows[-1], command="session-start", reason="bad_args", agent=S.MARK_AGENT)


@pytest.mark.parametrize(
    "kind",
    ["inside-vault", "deeper-inside-vault", "symlink-to-outside-dir", "symlink-into-vault"],
)
def test_state_dir_inside_vault(harness: Any, kind: str) -> None:
    """
    Requirement: degraded 记录
    Scenario: 状态目录在 vault 里
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    outside = h.tmp_path / "outside-state"
    link = h.tmp_path / "linked-state"
    # ``untouched``: the real directory the state dir names or resolves to; it
    # must hold neither a record nor anything else afterwards.
    if kind == "inside-vault":
        state_dir, untouched = vault / ".hooks", vault
    elif kind == "deeper-inside-vault":
        state_dir, untouched = vault / "a" / "b" / "c" / "hooks-state", vault
    elif kind == "symlink-to-outside-dir":
        # ``<state-dir>`` 是符号链接: a link to a real directory outside the vault
        outside.mkdir()
        link.symlink_to(outside, target_is_directory=True)
        state_dir, untouched = link, outside
    else:
        # 解析后落在 <vault> 里面: a link whose target is a directory of the vault
        link.symlink_to(vault / "memories", target_is_directory=True)
        state_dir, untouched = link, vault / "memories"
    before = S.fingerprint(vault)
    untouched_before = S.fingerprint(untouched)
    # WHEN 以 --state-dir <vault>/.hooks 和慢组装运行 session-start
    proc = h.hook("session-start", *fine_args(vault, "--state-dir", state_dir), env=h.env(**slow()))
    # THEN 按 timeout 降级
    S.assert_degraded(proc, "timeout", command="session-start")
    # 不写记录: no record file (and no lock file) where the state dir points
    assert not S.degraded_path(untouched).exists(), (
        f"the rejected state dir got a record: {untouched}"
    )
    S.assert_fingerprint_unchanged(untouched_before, S.fingerprint(untouched), str(untouched))
    # THEN <vault>/.hooks 不存在 (the in-vault directory was not created at all)
    if not kind.startswith("symlink-"):
        assert not state_dir.exists(), f"the rejected state dir was created: {state_dir}"
    # THEN vault 指纹不变
    S.assert_fingerprint_unchanged(before, S.fingerprint(vault), "vault")
    # 不写记录: nothing falls back into the default state dir either
    assert h.degraded_rows() == [], h.degraded_rows()


@pytest.mark.parametrize("kind", ["mode-0500", "occupied-by-a-file", "parent-mode-0500"])
def test_state_dir_not_writable(harness: Any, kind: str) -> None:
    """
    Requirement: degraded 记录
    Scenario: 状态目录不可写
    """
    h = harness
    base = h.tmp_path / "state-cases"
    base.mkdir()
    if kind == "occupied-by-a-file":
        # the state dir path is taken by a regular file
        state_dir = base / "hooks"
        state_dir.write_text("not a directory\n", encoding="utf-8")
    elif kind == "parent-mode-0500":
        # the state dir does not exist and its parent cannot be written
        state_dir = base / "parent" / "hooks"
        state_dir.parent.mkdir()
        state_dir.parent.chmod(0o500)
        S.assert_inaccessible(state_dir.parent, write=True)  # the premise, not a false red
    else:
        # GIVEN <state-dir> 权限 0500
        state_dir = base / "hooks"
        state_dir.mkdir()
        state_dir.chmod(0o500)
        S.assert_inaccessible(state_dir, write=True)  # the premise, not a false red under root
    before = S.fingerprint(base)
    vault = h.vault(C.orchid_and_basalt())
    try:
        proc = bad_args_call(h, vault, "--state-dir", state_dir)
        # THEN 降级照常（退出码 0、stderr 恰好一行原因词）-- the failing write of
        # the record adds no second stderr line
        S.assert_degraded(proc, "bad_args", command="session-start")
        # 不写记录: no record anywhere -- neither where --state-dir points nor in
        # the default state dir (no fallback), as in test_state_dir_inside_vault
        assert h.degraded_rows() == [], h.degraded_rows()
        # THEN 没有新文件
        S.assert_fingerprint_unchanged(before, S.fingerprint(base), "state dir")
        if kind == "parent-mode-0500":
            assert not state_dir.exists(), "the state dir was created below a 0500 parent"
        elif kind == "occupied-by-a-file":
            assert state_dir.read_text(encoding="utf-8") == "not a directory\n"
        else:
            assert list(state_dir.iterdir()) == [], "the 0500 state dir got files"
    finally:
        # keep the temporary tree removable
        if kind == "parent-mode-0500":
            state_dir.parent.chmod(0o700)
        elif kind == "mode-0500":
            state_dir.chmod(0o700)


@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
@pytest.mark.parametrize("prior_degrade", [False, True], ids=["fresh-state-dir", "after-a-degrade"])
def test_success_writes_no_record(harness: Any, command: str, prior_degrade: bool) -> None:
    """
    Requirement: degraded 记录
    Scenario: 成功不写记录
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    before: dict[str, str] = {}
    if prior_degrade:
        # one degrade leaves one record; its bytes must survive the successful call
        first = bad_args_call(h, vault)
        S.assert_degraded(first, "bad_args", command="session-start")
        before = file_bytes(h.state_dir)
        assert S.DEGRADED_FILE in before, f"the degrade left no record: {sorted(before)}"
    else:
        assert not h.state_dir.exists(), f"test bug: {h.state_dir} exists before any hook ran"
    # WHEN 一次成功的 session-start (and closing, ingest-conversation)
    extra = ("--session-ref", INGEST_SESSION_REF) if command == "ingest-conversation" else ()
    proc = h.hook(command, *fine_args(vault, *extra))
    S.assert_succeeded(proc)
    if command == "ingest-conversation":
        assert proc.stdout == "", f"ingest-conversation stdout must be empty:\n{proc.explain()}"
    else:
        lines = proc.stdout.splitlines()
        assert lines, f"stdout is empty:\n{proc.explain()}"
        assert lines[-1] == S.CONTEXT_CLOSE, proc.explain()
    # THEN <state-dir> 不存在，或其中文件的字节都不变
    after = file_bytes(h.state_dir)
    for rel, digest in sorted(before.items()):
        assert rel in after, f"the successful call removed {rel}: before={sorted(before)}"
        assert after[rel] == digest, f"the successful call changed the bytes of {rel}"
    written = sorted(set(after) - set(before))
    # 规划方裁定 Q22：session-start / closing 成功时 SHALL NOT 创建任何文件；只有 ingest（入队）和
    # 降级路径可以创建 degraded.lock；成功的 ingest 另外只写 ingest-queue/ 下的请求文件。
    if command == "ingest-conversation":
        stray = [
            rel
            for rel in written
            if not rel.startswith(f"{S.INGEST_DIR}/") and not is_record_lock(h.state_dir, rel)
        ]
    else:
        stray = written
    assert not stray, f"the successful {command} wrote {stray} (规划方裁定 Q22)"
    assert S.DEGRADED_FILE not in written, written
    assert_state_dir_contents(h.state_dir, f"after a successful {command}")
    if command != "ingest-conversation" and not prior_degrade:
        assert not h.state_dir.exists(), f"the successful call created {h.state_dir}"


@pytest.mark.parametrize("command", S.RUNTIME_COMMANDS)
def test_degrade_leaves_only_the_named_files(harness: Any, command: str) -> None:
    """规划方裁定 Q22 / Q31: after a degraded run ``<state-dir>`` holds the record, at most the
    lock file ``degraded.lock`` (0600, at most 64 bytes, no path / JSON / line break), and no
    ``*.tmp`` -- dot-files included.  Five degrades in a row, so that a temporary file left
    behind by any one of them shows.

    Requirement: degraded 记录
    Scenario: 记一行只含元数据
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    extra = ("--session-ref", INGEST_SESSION_REF) if command == "ingest-conversation" else ()
    for attempt in range(5):
        proc = h.hook(command, *fine_args(vault, *extra), "--no-such-flag")
        S.assert_degraded(proc, "bad_args", command=command)
        assert_state_dir_contents(h.state_dir, f"after degrade {attempt + 1} of {command}")
    rows = h.degraded_rows()
    assert len(rows) == 5 and all(row.get("reason") == "bad_args" for row in rows), rows
    assert sorted(p.name for p in h.state_dir.iterdir()) in (
        sorted([S.DEGRADED_FILE]),
        sorted([LOCK_FILE, S.DEGRADED_FILE]),
    ), sorted(p.name for p in h.state_dir.iterdir())
    assert_record_file_modes(h.state_dir)
