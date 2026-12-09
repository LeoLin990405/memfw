"""Developer tests for the public native hook command boundary."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.hook_context import build_context

BIN = Path(sys.executable).with_name("memfw")
NOTICE = b"memfw: context unavailable (degraded); call memory_context if you need memory.\n"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    for key in (
        "MEMFW_TESTING",
        "MEMFW_TEST_HOOK_DELAY_MS",
        "MEMFW_TEST_HOOK_FAIL",
        "MEMFW_ROOT",
        "MEMFW_HOOK_STATE_DIR",
        "MEMFW_MCP_CLEARANCE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("MEMFW_HOOK_STATE_DIR", str(state))
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {"context": {"extended": True}}
    repo.configure(cfg)
    return vault, state


def _run(*args: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [BIN, "hook", *args],
        input=stdin,
        capture_output=True,
        check=False,
        timeout=7,
    )


def _error(result: subprocess.CompletedProcess[bytes], reason: str, out: bytes = NOTICE) -> None:
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        out,
        f"memfw-hook: degraded {reason}\n".encode(),
    )


@pytest.mark.parametrize(
    "case",
    [
        ("--unknown",),
        ("--agent",),
        ("--agent", ""),
        ("--agent", " "),
        ("--agent", "operator"),
        ("--agent", "bad/path"),
        ("--root", ""),
        ("--root", " "),
        ("--timeout", "0.1"),
        ("--timeout", "5.1"),
        ("--timeout", "abc"),
        ("--timeout", "nan"),
        ("--timeout", "inf"),
        ("--timeout", "-1"),
        ("--max-bytes", "1023"),
        ("--max-bytes", "65537"),
        ("--max-bytes", "abc"),
        ("--clearance", "public,local-private"),
        ("--clearance", "local-private"),
        ("--clearance", ""),
        ("--clearance", "secret"),
        ("--clearance", "public,"),
        ("--session-ref", "a", "--session-from-stdin", "session_id"),
    ],
)
def test_bad_args(isolated: tuple[Path, Path], case: tuple[str, ...]) -> None:
    vault, state = isolated
    supplied = [option for option in ("--agent", "--root") if option not in case]
    values = {"--agent": "test-agent", "--root": str(vault)}
    anchor = [argument for option in supplied for argument in (option, values[option])]
    _error(_run("session-start", *anchor, *case), "bad_args")
    row = json.loads((state / "degraded.jsonl").read_text())
    assert row["reason"] == "bad_args"


def test_failure_codes_and_safe_output(
    isolated: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, state = isolated
    args = ("--agent", "test-agent")
    missing = tmp_path / "secret-dir-7f3a"
    _error(_run("session-start", *args, "--root", str(missing)), "no_vault")
    missing.mkdir()
    _error(_run("session-start", *args, "--root", str(missing)), "no_vault")
    _error(
        _run("session-start", *args, "--root", str(missing), "--on-fail", "silent"), "no_vault", b""
    )
    _error(
        _run("session-start", *args, "--root", "https://example.invalid/vault"),
        "remote_not_allowed",
    )
    new_root = tmp_path / "unreadable"
    new_root.mkdir()
    (new_root / "vault.yaml").mkdir()
    _error(_run("session-start", *args, "--root", str(new_root)), "vault_unreadable")
    monkeypatch.setenv("MEMFW_ROOT", str(vault))
    monkeypatch.setenv("MEMFW_TESTING", "1")
    for phase, reason in (("assemble", "context_error"), ("render", "internal")):
        monkeypatch.setenv("MEMFW_TEST_HOOK_FAIL", phase)
        _error(_run("session-start", *args), reason)
    assert b"secret-dir-7f3a" not in (state / "degraded.jsonl").read_bytes()
    assert b"https:" not in (state / "degraded.jsonl").read_bytes()


@pytest.mark.parametrize("timeout", ["0.2", "5.0"])
def test_timeout_bounds_accepted(isolated: tuple[Path, Path], timeout: str) -> None:
    vault, state = isolated
    result = _run("session-start", "--root", str(vault), "--agent", "test", "--timeout", timeout)
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert result.stdout.splitlines()[-1] == b"<!-- memfw:end -->"
    assert not state.exists()


def test_delay_and_switch(
    isolated: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, state = isolated
    args = ("session-start", "--agent", "test-agent", "--root", str(vault))
    monkeypatch.setenv("MEMFW_TESTING", "true")
    monkeypatch.setenv("MEMFW_TEST_HOOK_DELAY_MS", "10000")
    assert _run(*args).stderr == b""
    monkeypatch.setenv("MEMFW_TESTING", "1")
    started = time.monotonic()
    _error(_run(*args, "--session-ref", "synthetic-session-1"), "timeout")
    assert time.monotonic() - started <= 3.0
    assert b"synthetic-session-1" not in (state / "degraded.jsonl").read_bytes()
    monkeypatch.setenv("MEMFW_TEST_HOOK_DELAY_MS", "1000")
    _error(_run(*args, "--timeout", "0.5"), "timeout")
    assert _run(*args, "--timeout", "3").stderr == b""


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        b'{"session_id": 5}',
        b'{"session_id": null}',
        b"{}",
        b'{"session_id": ""}',
        b'{"session_id": " "}',
        b'{"session_id": "synthetic"}' + b" " * (70 * 1024),
    ],
)
def test_invalid_stdin_is_optional(isolated: tuple[Path, Path], payload: bytes) -> None:
    vault, state = isolated
    run = _run(
        "closing",
        "--agent",
        "test-agent",
        "--root",
        str(vault),
        "--session-from-stdin",
        "session_id",
        stdin=payload,
    )
    assert run.returncode == 0 and not run.stderr
    assert run.stdout.count(b"evidence: (none)") == 3
    assert not state.exists()


@pytest.mark.parametrize("timeout", ["0.2", "2.0"])
def test_stalled_stdin_returns_without_eof(isolated: tuple[Path, Path], timeout: str) -> None:
    vault, _ = isolated
    command = [
        BIN,
        "hook",
        "closing",
        "--agent",
        "test-agent",
        "--root",
        str(vault),
        "--session-from-stdin",
        "session_id",
        "--timeout",
        timeout,
    ]
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        assert proc.stdin is not None
        proc.stdin.write(b'{"session_id":')
        proc.stdin.flush()
        try:
            assert proc.wait(timeout=1.8) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
        assert proc.stdout is not None and proc.stderr is not None
        assert proc.stderr.read() == b""
        assert b"evidence: (none)" in proc.stdout.read()


def test_queue_producer_uses_stdin_without_reading_a_vault(
    isolated: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    _, state = isolated
    args = ("ingest-conversation", "--agent", "test-agent", "--root", str(tmp_path / "unused"))
    _error(_run(*args), "bad_args", b"")
    assert not (state / "ingest-queue").exists()
    result = _run(
        *args, "--session-from-stdin", "session_id", stdin=b'{"session_id": "synthetic-session-2"}'
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    key = hashlib.sha256(b"test-agent\0synthetic-session-2").hexdigest()[:16]
    assert [p.name for p in (state / "ingest-queue").iterdir()] == [f"{key}.json"]


def test_state_inside_vault_is_never_created(
    isolated: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, _ = isolated
    state = vault / ".hooks"
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_HOOK_DELAY_MS", "60000")
    _error(
        _run(
            "session-start",
            "--agent",
            "test-agent",
            "--root",
            str(vault),
            "--state-dir",
            str(state),
            "--timeout",
            "0.5",
        ),
        "timeout",
    )
    assert not state.exists()


def test_tools_and_runtime_do_not_touch_settings(
    isolated: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, state = isolated
    home = Path(os.environ["HOME"])
    settings = [
        home / name
        for name in (
            ".claude/settings.json",
            ".codex/config.toml",
            ".gemini/settings.json",
        )
    ]
    for path in settings:
        path.parent.mkdir()
        path.write_text("synthetic-settings")
        path.chmod(0)

    def snapshot() -> dict[Path, tuple[int, int, int]]:
        return {
            p.relative_to(home): (p.stat().st_mode, p.stat().st_size, p.stat().st_mtime_ns)
            for p in home.rglob("*")
        }

    expected = snapshot()
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())
    for command in ("session-start", "closing"):
        rv = _run(command, "--agent", "claude-code", "--root", str(vault))
        assert rv.returncode == 0 and not rv.stderr
    # This optional distribution sits outside the main uv workspace. Give the
    # real CLI subprocess the same source path that conftest gives pytest.
    adapter_src = (
        Path(__file__).resolve().parents[1] / "packages/adapters/memfw-adapter-agent-native/src"
    )
    monkeypatch.setenv("PYTHONPATH", str(adapter_src), prepend=os.pathsep)
    assert _run("capabilities", "--json").returncode == 0
    for agent in ("claude-code", "codex", "gemini-cli"):
        for example in ("snippet", "merge"):
            rv = _run("print-config", "--agent", agent, "--example", example)
            assert rv.returncode == 0 and rv.stderr.startswith(b"note: unverified")
    help_result = _run("print-config", "--help")
    assert help_result.returncode == 0
    assert all(flag not in help_result.stdout for flag in (b"--write", b"--install", b"--apply"))
    assert snapshot() == expected
    assert set(tmp_path.iterdir()) == before
    assert not state.exists()


def test_start_output_and_clearance_on_public_cli(
    isolated: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault, state = isolated
    repo = Repository(vault)
    for identifier, value, privacy in (
        ("m-001", "synthetic-orchid", "shared"),
        ("m-002", "synthetic-basalt", "shared"),
        ("m-003", "synthetic-private-marker", "local-private"),
    ):
        repo.add(identifier, value, memory_id=identifier, layer=Layer.ANCHOR, privacy=privacy)

    args = ("session-start", "--root", str(vault), "--agent", "test-agent")
    first = _run(*args)
    assert first.returncode == 0 and first.stderr == b""
    assert first.stdout.startswith(b"<!-- memfw:context phase=start pack=")
    assert b"## core\n" in first.stdout
    assert b"- [m-001] synthetic-orchid" in first.stdout
    assert b"- [m-002] synthetic-basalt" in first.stdout
    assert b"synthetic-private-marker" not in first.stdout

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared,local-private")
    assert _run(*args, "--clearance", " Shared , public ").stdout == first.stdout
    public = _run(*args, "--clearance", "public")
    assert public.stderr == b"" and len(public.stdout.splitlines()) == 2
    assert not state.exists()


def test_context_assembly_never_connects(
    isolated: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted = []

    def tripwire(*args: object, **kwargs: object) -> None:
        attempted.append("connect")
        raise OSError("synthetic network tripwire")

    monkeypatch.setattr(socket.socket, "connect", tripwire)
    monkeypatch.setattr(socket.socket, "connect_ex", tripwire)
    for phase in ("start", "closing"):
        assert build_context(
            root=isolated[0],
            agent="test-agent",
            phase=phase,
            clearance=frozenset({"public", "shared"}),
            session_ref=None,
            max_bytes=8192,
        ).endswith("<!-- memfw:end -->\n")
    assert attempted == []


@pytest.mark.parametrize("command", ["capabilities", "print-config"])
def test_missing_adapter_is_tool_error(
    isolated: tuple[Path, Path],
    command: str,
) -> None:
    code = """
import sys
import importlib.abc
from memfw.entrypoint import main

class MissingAdapter(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "memfw_adapter_agent_native":
            raise ModuleNotFoundError("synthetic missing adapter")

sys.meta_path.insert(0, MissingAdapter())
main()
"""
    result = subprocess.run(
        [sys.executable, "-c", code, "hook", command, "--agent", "claude-code"],
        capture_output=True,
        check=False,
        timeout=5,
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        2,
        b"",
        b"error: adapter_missing\n",
    )


@pytest.mark.parametrize("key", ["", "  "])
def test_stdin_uses_the_exact_explicit_json_key(isolated: tuple[Path, Path], key: str) -> None:
    _, state = isolated
    result = _run(
        "ingest-conversation",
        "--agent",
        "test-agent",
        "--session-from-stdin",
        key,
        stdin=json.dumps({key: "synthetic-session-3"}).encode(),
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    (queued,) = (state / "ingest-queue").iterdir()
    assert json.loads(queued.read_text())["session_ref"] == "synthetic-session-3"


def test_stdout_backpressure_reports_timeout(isolated: tuple[Path, Path]) -> None:
    vault, state = isolated
    repo = Repository(vault)
    for index in range(5):
        repo.add(
            f"Fixture {index}",
            "synthetic transport payload " * 200,
            memory_id=f"m-{index:04}",
            layer=Layer.ANCHOR,
            privacy="shared",
        )
    args = [
        BIN,
        "hook",
        "session-start",
        "--agent",
        "test-agent",
        "--root",
        str(vault),
        "--max-bytes",
        "65536",
    ]
    receiver, sender = socket.socketpair()
    with receiver, sender:
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        # Fill the socket before the hook starts, so its first stdout write
        # blocks on every platform. A 4096-byte SO_SNDBUF alone does not:
        # Linux doubles it and still accepts this whole ~5.7 KB context in
        # one write, while macOS blocks after 4096 bytes. Chunks shrink to
        # one byte so no partial room is left for the hook to write into.
        sender.setblocking(False)
        prefilled = 0
        for chunk in (65536, 4096, 256, 1):
            with contextlib.suppress(BlockingIOError):
                while True:
                    prefilled += sender.send(b"\0" * chunk)
        sender.setblocking(True)
        assert prefilled > 0
        with subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=sender,
            stderr=subprocess.PIPE,
        ) as proc:
            sender.close()
            _, failure = proc.communicate(timeout=5)
        assert proc.returncode == 0
        assert failure == b"memfw-hook: degraded timeout\n"
    row = json.loads((state / "degraded.jsonl").read_text())
    assert row["reason"] == "timeout"


@pytest.mark.parametrize("agent_root", [".claude", ".CoDeX", ".gemini", ".agents"])
def test_state_path_cannot_be_inside_native_agent_root(
    isolated: tuple[Path, Path],
    agent_root: str,
) -> None:
    _, fallback = isolated
    native_path = Path.home() / agent_root / "skills"
    result = _run(
        "ingest-conversation",
        "--agent",
        "test-agent",
        "--session-ref",
        "synthetic-session",
        "--state-dir",
        str(native_path),
    )
    _error(result, "internal", b"")
    assert not native_path.parent.exists()
    assert not fallback.exists()


def test_closed_stdin_is_treated_as_no_session_ref(isolated: tuple[Path, Path]) -> None:
    """M1: a host that starts the hook with fd 0 closed leaves ``sys.stdin`` None."""

    vault, state = isolated
    run = subprocess.run(
        [
            "/bin/sh",
            "-c",
            'exec "$@" <&-',
            "sh",
            str(BIN),
            "hook",
            "closing",
            "--agent",
            "test-agent",
            "--root",
            str(vault),
            "--session-from-stdin",
            "session_id",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert (run.returncode, run.stderr) == (0, b"")
    assert run.stdout.count(b"evidence: (none)") == 3
    assert not state.exists()
