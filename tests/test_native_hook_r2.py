"""Regressions for add-native-hooks round 2 (Q17, Q20, Q23–Q26, Q31).

These assertions describe the planner ruling, not the previous implementation.
They fail on ``a755873e`` and pass after the round-2 fix. Acceptance tests
live elsewhere and are not modified here.
"""

from __future__ import annotations

import json
import time
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.hook_context import build_context
from memfw.hook_runtime import _timeout, run
from memfw.hook_state import HookFailure
from memfw.runtime.runtime import Runtime

PUBLIC_SHARED = frozenset({"public", "shared"})


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    source = (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "adapters"
        / "memfw-adapter-agent-native"
        / "src"
    )
    monkeypatch.syspath_prepend(str(source))
    return import_module("memfw_adapter_agent_native.cli")


def _declaration(agent: str = "synthetic-agent") -> dict[str, Any]:
    return {
        "schema": "memfw-agent-capabilities/1",
        "agent": agent,
        "verified": False,
        "verify_note": "Synthetic example",
        "source": "Test fixture",
        "level": "L3",
        "capabilities": {
            "instruction_files": {"supported": "unknown", "files": []},
            "subagents": {"supported": False},
            "hooks": {
                "supported": True,
                "config_format": None,
                "events": {
                    "session_start": {
                        "name": "SessionStart",
                        "stdout_injects_context": True,
                    }
                },
            },
            "skills": {"supported": False, "dirs": [], "format": None},
        },
    }


def _write(directory: Path, agent: str, payload: dict[str, Any] | str) -> None:
    text = payload if isinstance(payload, str) else yaml.safe_dump(payload)
    (directory / f"{agent}.yaml").write_text(text, encoding="utf-8")


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure({"runtime": {"context": {"extended": True}}})
    return repo


def test_session_start_uses_the_default_context_then_byte_prefix(
    repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q17 / Q32: do not pass limit_tokens; keep the longest rendered prefix.

    Thirty short bodies start with 160 BEL characters. The token estimator
    counts those characters and a 1024-token budget drops the tail, but the
    renderer deletes BEL, so every short entry fits in 1024 bytes. A long
    body fits only when ``--max-bytes`` is forwarded as ``limit_tokens``.
    """

    captured: dict[str, Any] = {}
    original = Runtime.memory_context

    def spy(self: Runtime, *args: object, **kwargs: object) -> dict[str, Any]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Runtime, "memory_context", spy)
    for index in range(30):
        repository.add(
            f"Short {index:02d}",
            "\x07" * 160 + f"s-{index:02d}",
            memory_id=f"m-{index:02d}",
            layer=Layer.ANCHOR,
            privacy="shared",
        )
    repository.add(
        "Long",
        "ab合" * 2000 + "LONGMARKER",
        memory_id="m-long",
        layer=Layer.ANCHOR,
        privacy="shared",
    )

    small = build_context(
        root=repository.root,
        agent="test-agent",
        phase="start",
        clearance=PUBLIC_SHARED,
        session_ref=None,
        max_bytes=1024,
    )
    wide = build_context(
        root=repository.root,
        agent="test-agent",
        phase="start",
        clearance=PUBLIC_SHARED,
        session_ref=None,
        max_bytes=65536,
    )

    kwargs = captured["kwargs"]
    assert captured["args"] == ()
    assert "limit_tokens" not in kwargs
    assert "slot_budgets" not in kwargs
    assert kwargs["v"] == 2
    assert kwargs["phase"] == "start"
    assert kwargs["policy"] == "strict"
    assert kwargs["record_metering"] is False
    assert "s-29" in small
    assert "LONGMARKER" not in small
    assert len(small.encode("utf-8")) <= 1024
    assert "s-29" in wide
    assert "LONGMARKER" not in wide
    assert len(wide.encode("utf-8")) <= 65536


def test_ordinary_and_cjk_entries_follow_the_same_call(
    repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, object]] = []
    original = Runtime.memory_context

    def spy(self: Runtime, *args: object, **kwargs: object) -> dict[str, Any]:
        seen.append(dict(kwargs))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Runtime, "memory_context", spy)
    repository.add(
        "Ordinary",
        "plain synthetic body",
        memory_id="m-plain",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    repository.add(
        "Cjk",
        "合成短正文",
        memory_id="m-cjk",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    rendered = build_context(
        root=repository.root,
        agent="test-agent",
        phase="start",
        clearance=PUBLIC_SHARED,
        session_ref="synthetic-session",
        max_bytes=2048,
    )
    assert "limit_tokens" not in seen[-1]
    assert "slot_budgets" not in seen[-1]
    assert seen[-1]["session_ref"] == "synthetic-session"
    assert "plain synthetic body" in rendered
    assert "合成短正文" in rendered
    assert "memfw:truncated" not in rendered


@pytest.mark.parametrize("raw", [" 2 ", ".5", "1e0", "+2", "2.", "nan", "inf", "-1"])
def test_timeout_rejects_non_canonical_numbers(raw: str) -> None:
    with pytest.raises(HookFailure, match=r"^bad_args$"):
        _timeout({"timeout": raw})


@pytest.mark.parametrize("raw", ["0.2", "2", "2.0", "5", "5.0"])
def test_timeout_accepts_canonical_numbers(raw: str) -> None:
    assert _timeout({"timeout": raw}) == float(raw)


def test_bad_declarations_dir_exits_2_without_agent(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing"
    file_path = tmp_path / "not-a-directory"
    file_path.write_text("synthetic", encoding="utf-8")
    link = tmp_path / "linked"
    target = tmp_path / "real"
    target.mkdir()
    link.symlink_to(target, target_is_directory=True)
    hidden = tmp_path / "unreadable"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        cases = (missing, file_path, link, hidden)
        for path in cases:
            assert adapter.capabilities(["--extra-declarations-dir", str(path)]) == 2
            assert capsys.readouterr() == ("", "error: invalid_declarations_dir\n")
    finally:
        hidden.chmod(0o700)


@pytest.mark.parametrize(
    "agent",
    ["bad agent", "BadAgent", "operator", "any", "Operator"],
)
def test_invalid_agent_is_rejected_without_echoing_the_name(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    declaration = _declaration(agent)
    _write(tmp_path, agent, declaration)
    assert adapter.capabilities(["--extra-declarations-dir", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured == ("", "error: invalid_declaration\n")
    assert agent not in captured.err


def test_invalid_agent_field_is_not_echoed(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = _declaration("any")
    _write(tmp_path, "synthetic-agent", declaration)
    assert adapter.capabilities(["--extra-declarations-dir", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: invalid_declaration\n"
    assert "any" not in captured.err


def test_sibling_declaration_is_validated_before_agent_filter(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "synthetic-agent", _declaration())
    _write(tmp_path, "ignored-agent", "malformed: [")
    assert (
        adapter.capabilities(
            ["--agent", "synthetic-agent", "--json", "--extra-declarations-dir", str(tmp_path)]
        )
        == 1
    )
    assert capsys.readouterr() == ("", "error: invalid_declaration agent=ignored-agent\n")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("config_format", "not-a-template"),
        ("config_format", ""),
        ("format", "not-a-format"),
        ("format", ""),
    ],
)
def test_unknown_format_names_are_invalid_declarations(
    adapter: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
    value: str,
) -> None:
    declaration = _declaration()
    if field == "config_format":
        declaration["capabilities"]["hooks"]["config_format"] = value
    else:
        declaration["capabilities"]["skills"]["format"] = value
    _write(tmp_path, "synthetic-agent", declaration)
    assert adapter.capabilities(["--extra-declarations-dir", str(tmp_path)]) == 1
    assert capsys.readouterr() == ("", "error: invalid_declaration agent=synthetic-agent\n")


def test_registered_skill_format_and_template_stay_valid(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = _declaration()
    declaration["capabilities"]["hooks"]["config_format"] = "claude-code"
    declaration["capabilities"]["skills"]["format"] = "SKILL.md"
    _write(tmp_path, "synthetic-agent", declaration)
    code = adapter.capabilities(
        ["--agent", "synthetic-agent", "--json", "--extra-declarations-dir", str(tmp_path)]
    )
    assert code == 0
    report = capsys.readouterr()
    assert report.err == ""
    assert json.loads(report.out)[0]["agent"] == "synthetic-agent"


def test_record_stops_when_the_deadline_has_passed(tmp_path: Path) -> None:
    from memfw.hook_state import record_degraded

    state = tmp_path / "state"
    record_degraded(
        state,
        None,
        "session-start",
        "test-agent",
        "bad_args",
        1,
        deadline=time.monotonic() - 1,
    )
    assert not (state / "degraded.jsonl").exists()
    if state.exists():
        assert [path.name for path in state.rglob("*") if path.name.endswith(".tmp")] == []


def test_degraded_record_survives_past_the_old_100ms_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q31: a scheduling stall longer than 100ms must not drop the record.

    ``a755873e`` wraps the append in a 100ms ``ITIMER_REAL``. Sleeping inside
    the append trips that timer, the record is swallowed, and a temp file can
    be left behind. The fixed path keeps its own deadline and still appends.
    """

    import memfw.hook_runtime as hook_runtime

    state = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_HOOK_STATE_DIR", str(state))
    monkeypatch.delenv("MEMFW_ROOT", raising=False)
    real = hook_runtime.record_degraded

    def slow(*args: object, **kwargs: object) -> None:
        time.sleep(0.25)
        real(*args, **kwargs)

    monkeypatch.setattr(hook_runtime, "record_degraded", slow)
    started = time.monotonic()
    run(
        "session-start",
        ["--agent", "test-agent", "--clearance", "local-private", "--timeout", "2"],
        started,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 3.0
    rows = (state / "degraded.jsonl").read_bytes().splitlines()
    assert len(rows) == 1
    assert json.loads(rows[0])["reason"] == "bad_args"
    leftovers = [path.name for path in state.rglob("*") if path.name.endswith(".tmp")]
    assert leftovers == []


def test_ingest_timeout_still_fires_when_the_write_blocks_sigalrm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ingest stays inside the hard timeout while the queue file is written.

    Blocking SIGALRM keeps a degraded-record stall from dropping the line.
    The same mask wraps the ingest write. If ``--timeout`` expires during
    that write, the command must still degrade as ``timeout`` instead of
    returning success. The temporary name is removed before return.
    """

    import memfw.hook_state as hook_state

    state = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMFW_HOOK_STATE_DIR", str(state))
    monkeypatch.delenv("MEMFW_ROOT", raising=False)
    real_replace = hook_state.os.replace
    seen = 0

    def slow_replace(*args: object, **kwargs: object) -> None:
        nonlocal seen
        seen += 1
        # Only the queue write is stalled. The degraded-record write that
        # follows a timeout must stay inside the remaining allowance.
        if seen == 1:
            time.sleep(0.7)
        real_replace(*args, **kwargs)

    monkeypatch.setattr(hook_state.os, "replace", slow_replace)
    started = time.monotonic()
    run(
        "ingest-conversation",
        [
            "--agent",
            "test-agent",
            "--root",
            str(tmp_path / "vault"),
            "--session-ref",
            "synthetic-session-1",
            "--timeout",
            "0.3",
        ],
        started,
    )
    elapsed = time.monotonic() - started
    captured = capsys.readouterr()
    assert elapsed < 1.3
    assert captured.out == ""
    assert captured.err == "memfw-hook: degraded timeout\n"
    leftovers = [path.name for path in state.rglob("*") if path.name.endswith(".tmp")]
    assert leftovers == []
    assert seen == 2
    assert json.loads((state / "degraded.jsonl").read_text())["reason"] == "timeout"


