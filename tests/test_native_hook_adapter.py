"""Unit tests for capability validation and print-only configuration rendering."""

from __future__ import annotations

import json
import shlex
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    # Like the other adapter suites, run against source without requiring an
    # editable install of the optional distribution in the core environment.
    source = (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "adapters"
        / "memfw-adapter-agent-native"
        / "src"
    )
    monkeypatch.syspath_prepend(str(source))
    return import_module("memfw_adapter_agent_native.cli")


def _fixture_declaration() -> dict[str, Any]:
    return {
        "schema": "memfw-agent-capabilities/1",
        "agent": "synthetic-agent",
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


def _handler(config: dict[str, Any], event: str) -> dict[str, Any]:
    handler = config["hooks"][event][0]["hooks"][0]
    assert isinstance(handler, dict)
    return handler


def test_capability_reports_use_same_validated_declarations(
    adapter: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert adapter.capabilities(["--json"]) == 0
    report = capsys.readouterr()
    declarations = json.loads(report.out)
    assert report.err == ""
    assert [item["agent"] for item in declarations] == ["claude-code", "codex", "gemini-cli"]
    for item in declarations:
        assert item["schema"] == "memfw-agent-capabilities/1"
        assert item["verified"] is False
        assert "本机版本待 L0 核对" in item["verify_note"]
        assert item["level"] == "L3"

    assert adapter.capabilities(["--agent", "codex"]) == 0
    report = capsys.readouterr()
    assert report.err == ""
    assert list(yaml.safe_load_all(report.out)) == declarations[1:2]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("level", "level_mismatch"),
        ("verify_note", "missing_verify_note"),
        ("unknown_key", "unknown_field"),
        ("unsupported_bool", "invalid_declaration"),
        ("duplicate_key", "invalid_declaration"),
        ("explicit_bad_bool", "invalid_declaration"),
    ],
)
def test_fixture_errors_use_fixed_messages(
    adapter: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: str,
    reason: str,
) -> None:
    declaration = _fixture_declaration()
    if change == "level":
        event = declaration["capabilities"]["hooks"]["events"]["session_start"]
        event["stdout_injects_context"] = "unknown"
    elif change == "verify_note":
        declaration["verify_note"] = " \t "
    elif change == "unknown_key":
        declaration["capabilities"]["memory"] = "synthetic-sensitive-marker"

    raw = yaml.safe_dump(declaration)
    if change == "unsupported_bool":
        raw = raw.replace("stdout_injects_context: true", "stdout_injects_context: yes")
    elif change == "duplicate_key":
        raw += "level: L3\n"
    elif change == "explicit_bad_bool":
        raw = raw.replace("verified: false", "verified: !!bool invalid")
    (tmp_path / "synthetic-agent.yaml").write_text(raw, encoding="utf-8")

    assert adapter.capabilities(["--extra-declarations-dir", str(tmp_path)]) == 1
    assert capsys.readouterr() == ("", f"error: {reason} agent=synthetic-agent\n")


def test_filtered_fixture_is_read_but_cannot_supply_a_config(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = _fixture_declaration()
    (tmp_path / "synthetic-agent.yml").write_text(yaml.safe_dump(declaration), encoding="utf-8")
    (tmp_path / "ignored-agent.yml").write_text("malformed: [", encoding="utf-8")
    assert (
        adapter.capabilities(
            ["--agent", "synthetic-agent", "--json", "--extra-declarations-dir", str(tmp_path)]
        )
        == 1
    )
    report = capsys.readouterr()
    assert report.out == ""
    assert report.err == "error: invalid_declaration agent=ignored-agent\n"

    assert adapter.print_config(["--agent", "synthetic-agent"]) == 2
    assert capsys.readouterr() == ("", "error: unknown_agent\n")


def test_duplicate_builtin_and_nonregular_fixtures_are_rejected(
    adapter: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "claude-code.yaml").touch()
    (tmp_path / "synthetic-agent.yaml").symlink_to(tmp_path / "claude-code.yaml")
    (tmp_path / "synthetic-directory.yml").mkdir()

    assert adapter.capabilities(["--extra-declarations-dir", str(tmp_path)]) == 1
    assert capsys.readouterr() == (
        "",
        "error: duplicate_agent agent=claude-code\n"
        "error: invalid_declaration agent=synthetic-agent\n"
        "error: invalid_declaration agent=synthetic-directory\n",
    )


@pytest.mark.parametrize(
    ("agent", "timeout_factor"), [("claude-code", 1), ("codex", 1), ("gemini-cli", 1000)]
)
def test_snippet_uses_per_framework_timeout_and_quotes_paths(
    adapter: ModuleType, capsys: pytest.CaptureFixture[str], agent: str, timeout_factor: int
) -> None:
    root = "/tmp/synthetic vault ' \" $HOME ;"
    memfw = "/tmp/synthetic bin/memfw"
    assert adapter.print_config(["--agent", agent, "--root", root, "--memfw-bin", memfw]) == 0
    report = capsys.readouterr()
    assert report.err == "note: unverified capabilities (本机版本待 L0 核对)\n"
    config = json.loads(report.out)
    assert list(config) == ["hooks"]
    assert list(config["hooks"]) == ["SessionStart"]
    handler = _handler(config, "SessionStart")
    argv = shlex.split(handler["command"])
    assert argv[:3] == [memfw, "hook", "session-start"]
    assert argv[argv.index("--agent") + 1] == agent
    assert argv[argv.index("--root") + 1] == root
    assert handler["timeout"] > timeout_factor * float(argv[argv.index("--timeout") + 1])


def test_merge_keeps_existing_handler_and_renders_only_named_events(
    adapter: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        adapter.print_config(
            ["--agent", "claude-code", "--example", "merge", "--include-unverified"]
        )
        == 0
    )
    config = json.loads(capsys.readouterr().out)
    assert config["hooks"]["UserPromptSubmit"] == [
        {"hooks": [{"type": "command", "command": "codegraph prompt-hook"}]}
    ]
    for event, subcommand in [
        ("SessionStart", "session-start"),
        ("PreCompact", "closing"),
        ("SessionEnd", "ingest-conversation"),
    ]:
        argv = shlex.split(_handler(config, event)["command"])
        assert argv[:3] == ["memfw", "hook", subcommand]
        assert argv[argv.index("--root") + 1] == "<vault>"
        assert argv[argv.index("--session-from-stdin") + 1] == "session_id"

    assert adapter.print_config(["--agent", "gemini-cli", "--include-unverified"]) == 0
    hooks = json.loads(capsys.readouterr().out)["hooks"]
    assert list(hooks) == ["SessionStart", "SessionEnd"]


def test_print_config_refuses_a_valid_declaration_without_hooks(
    adapter: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = _fixture_declaration()
    declaration["level"] = "L1"
    declaration["capabilities"]["hooks"]["supported"] = False
    monkeypatch.setattr(adapter, "bundled_declaration", lambda agent: declaration)
    assert adapter.print_config(["--agent", "synthetic-agent"]) == 1
    assert capsys.readouterr() == ("", "error: no_hooks\n")


@pytest.mark.parametrize(
    ("name", "argv", "reason"),
    [
        ("capabilities", ["--agent", "no-such-agent"], "unknown_agent"),
        ("capabilities", ["--json", "--private-canary"], "bad_args"),
        ("capabilities", ["--extra-declarations-dir", ""], "bad_args"),
        ("print_config", ["--agent", "no-such-agent"], "unknown_agent"),
        ("print_config", ["--agent", "codex", "--example", "private-canary"], "bad_args"),
        ("print_config", ["--agent", "codex", "--root", ""], "bad_args"),
    ],
)
def test_tool_usage_errors_do_not_echo_input(
    adapter: ModuleType,
    capsys: pytest.CaptureFixture[str],
    name: str,
    argv: list[str],
    reason: str,
) -> None:
    assert getattr(adapter, name)(argv) == 2
    assert capsys.readouterr() == ("", f"error: {reason}\n")
