"""Fleet mode and the configured notes gateway share a bounded startup snapshot."""

from __future__ import annotations

import errno
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway, main

_FACTORY_MARKER = "SYNTHETIC_FACTORY_SETTING"
_CONFIG = b"""mcp:
  fleet_compat: true
  app_aliases:
    synthetic-client: synthetic-app
  notes_gateway:
    factory: snapshot_factory:create
    options:
      marker: SYNTHETIC_FACTORY_SETTING
runtime:
  recall:
    total_timeout_seconds: 0.25
"""
_QUERY = {"name": "notes_search", "arguments": {"query": "calibration", "source": "qmd"}}
_RECALL = {"name": "recall", "arguments": {"query": "calibration"}}


def _vault_config(tmp_path: Path) -> Path:
    repo = Repository(tmp_path / "vault")
    repo.init()
    (tmp_path / "snapshot_factory.py").write_text(
        """
class Gateway:
    def __init__(self):
        self.calls = []

    def search(self, query, limit):
        self.calls.append("search")
        return [{
            "path": "synthetic.md",
            "title": "Calibration",
            "score": 0.8,
            "snippet": "Calibration",
            "privacy": "public",
        }]

    def read(self, path):
        self.calls.append("read")
        return ""


def create(options):
    return Gateway()
""",
        encoding="utf-8",
    )
    return repo.config_path


def _stdio(
    config: Path, *, selection: str = "yaml", call: dict[str, Any] = _QUERY,
    clearance: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    area = config.parent.parent
    home = area / "home"
    home.mkdir(exist_ok=True)
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": os.pathsep.join(
            (str(area), str(Path(__file__).resolve().parents[1] / "src"))
        ),
    }
    argv = [str(Path(sys.executable).with_name("memfw-mcp")), "--root", str(config.parent)]
    if selection == "on":
        argv.append("--fleet-compat")
    elif selection == "off":
        env["MEMFW_MCP_FLEET_COMPAT"] = "0"
    if clearance is not None:
        env["MEMFW_MCP_CLEARANCE"] = clearance
    requests = [
        {"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "synthetic-client"}}},
        {"id": 1, "method": "tools/call", "params": call},
        {"id": 2, "method": "tools/list"},
    ]
    return subprocess.run(
        argv,
        input="".join(
            json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests
        ).encode("utf-8"),
        env=env,
        capture_output=True,
        timeout=10,
        check=False,
    )


def _stdio_search(
    config: Path, *, selection: str = "yaml", call: dict[str, Any] = _QUERY,
) -> dict[str, Any]:
    result = _stdio(config, selection=selection, call=call)
    assert result.returncode == 0
    warning = b"memfw MCP config_error\n" if selection == "unknown" else b""
    assert result.stderr == warning + b"memfw MCP server ready\n"
    assert _FACTORY_MARKER.encode("utf-8") not in result.stdout
    assert b"config_too_large" not in result.stdout
    assert b"config_unreadable" not in result.stdout
    responses = {row["id"]: row for row in map(json.loads, result.stdout.splitlines())}
    assert responses[0]["result"]["serverInfo"]["version"] == "0.8.2"
    listed = {tool["name"] for tool in responses[2]["result"]["tools"]}
    assert "memory_search" in listed
    assert ("notes_search" in listed) is (selection in {"on", "yaml"})
    return responses[1]


@pytest.mark.parametrize("size", [262_145, 1_048_576, 1_048_577])
def test_fleet_stdio_notes_vault_yaml_size(tmp_path: Path, size: int) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(_CONFIG + b"#" + b"x" * (size - len(_CONFIG) - 2) + b"\n")
    oversized = size > 1_048_576
    result = _stdio_search(config, selection="on" if oversized else "yaml")["result"]
    payload = json.loads(result["content"][0]["text"])
    assert result["isError"] is oversized
    if oversized:
        assert payload["ok"] is False
        assert payload["reason_code"] == "config_error"
        state = Gateway(config.parent, fleet_compat=True)._notes_gateway_state
        assert state is not None
        assert state.status == "config_error"
        assert state.error_code == "config_too_large"
    else:
        assert payload["ok"] is True
        assert [row["path"] for row in payload["results"]] == ["synthetic.md"]


@pytest.mark.parametrize("kind", ["fifo", "symlink", "invalid-utf8"])
def test_fleet_stdio_notes_unreadable_vault_yaml(tmp_path: Path, kind: str) -> None:
    config = _vault_config(tmp_path)
    config.unlink()
    if kind == "fifo":
        os.mkfifo(config)
    elif kind == "symlink":
        target = tmp_path / "target.yaml"
        target.write_bytes(_CONFIG)
        config.symlink_to(target)
    else:
        config.write_bytes(_CONFIG + b"\xff")

    result = _stdio_search(config, selection="on")["result"]
    payload = json.loads(result["content"][0]["text"])
    assert result["isError"] is True
    assert payload["ok"] is False
    assert payload["reason_code"] == "config_error"
    state = Gateway(config.parent, fleet_compat=True)._notes_gateway_state
    assert state is not None
    assert state.status == "config_error"
    assert state.error_code == "config_unreadable"


@pytest.mark.parametrize("kind", ["oversized", "fifo"])
@pytest.mark.parametrize("selection", ["unknown", "off"])
def test_fleet_stdio_startup_config_error_keeps_fleet_disabled(
    tmp_path: Path, kind: str, selection: str,
) -> None:
    config = _vault_config(tmp_path)
    if kind == "fifo":
        config.unlink()
        os.mkfifo(config)
    else:
        config.write_bytes(_CONFIG + b"#" + b"x" * (1_048_576 - len(_CONFIG)))
    response = _stdio_search(config, selection=selection)
    if selection == "off":
        assert response["error"] == {"code": -32601, "message": "unknown tool: notes_search"}
    else:
        result = response["result"]
        assert result["isError"] is True
        assert result["content"] == [{"type": "text", "text": "config_error"}]


@pytest.mark.parametrize("size", [1_048_576, 1_048_577])
def test_fleet_stdio_startup_config_error_precedes_clearance_alias(
    tmp_path: Path, size: int,
) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(_CONFIG + b"#" + b"x" * (size - len(_CONFIG) - 1))
    result = _stdio(config, clearance="fleet")

    assert result.returncode == 0
    oversized = size > 1_048_576
    warning = b"memfw MCP config_error\n" if oversized else b""
    assert result.stderr == warning + b"memfw MCP server ready\n"
    responses = {row["id"]: row["result"] for row in map(json.loads, result.stdout.splitlines())}
    if oversized:
        assert responses[1] == {
            "isError": True, "content": [{"type": "text", "text": "config_error"}],
        }
    else:
        assert responses[1]["isError"] is False
    assert ("notes_search" in {row["name"] for row in responses[2]["tools"]}) is not oversized


@pytest.mark.parametrize(
    ("raw", "selection"),
    [(b"mcp:\n  fleet_compat: true\n", "yaml"), (b"schema_version: 1\n", "on")],
)
def test_fleet_stdio_unconfigured_notes_uses_existing_envelope(
    tmp_path: Path, raw: bytes, selection: str,
) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(raw)
    result = _stdio_search(config, selection=selection)["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["reason_code"] == "not_supported"


@pytest.mark.parametrize(
    ("raw", "selection"),
    [
        (b"mcp: null\n", "on"),
        (b"mcp: invalid\n", "on"),
    ],
)
def test_fleet_stdio_invalid_mcp_config_errors(
    tmp_path: Path, raw: bytes, selection: str,
) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(raw)
    result = _stdio_search(config, selection=selection)["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["reason_code"] == "config_error"


@pytest.mark.parametrize("tool", ["notes_search", "notes_explore"])
def test_fleet_stdio_whole_null_notes_gateway_matches_omission(tmp_path: Path, tool: str) -> None:
    config = _vault_config(tmp_path)
    call = {**_QUERY, "name": tool}
    omitted = b"mcp:\n  fleet_compat: true\n"
    config.write_bytes(omitted)
    baseline = _stdio(config, call=call)
    assert baseline.returncode == 0
    response = json.loads(baseline.stdout.splitlines()[1])["result"]
    assert response["isError"] is True
    assert json.loads(response["content"][0]["text"])["reason_code"] == "not_supported"

    config.write_bytes(omitted + b"  notes_gateway: null\n")
    explicit_null = _stdio(config, call=call)
    assert explicit_null.returncode == baseline.returncode
    assert explicit_null.stderr == baseline.stderr
    assert explicit_null.stdout == baseline.stdout


@pytest.mark.parametrize("tool", ["notes_search", "notes_explore"])
def test_fleet_stdio_null_notes_gateway_timeout_errors(tmp_path: Path, tool: str) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(_CONFIG.replace(b"runtime:\n", b"    timeout_seconds: null\nruntime:\n"))
    result = _stdio_search(config, call={**_QUERY, "name": tool})["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["reason_code"] == "config_error"


@pytest.mark.parametrize("kind", ["oversized", "malformed", "fifo"])
def test_fleet_stdio_recall_rejects_bad_vault_config(tmp_path: Path, kind: str) -> None:
    config = _vault_config(tmp_path)
    if kind == "fifo":
        config.unlink()
        os.mkfifo(config)
    elif kind == "oversized":
        config.write_bytes(_CONFIG + b"#" + b"x" * (1_048_576 - len(_CONFIG)))
    else:
        config.write_bytes(_CONFIG + b"malformed: [not closed\n")

    result = _stdio_search(config, selection="on", call=_RECALL)["result"]
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["results"] == []
    assert payload["degraded"]["memory"] == "config_error"
    assert payload["degraded"]["notes"] == "config_error"


def test_stdio_does_not_reopen_rejected_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(_CONFIG + b"#" + b"x" * (1_048_576 - len(_CONFIG)))
    assert config.stat().st_size == 1_048_577
    real_open = os.open
    opens = 0

    def count_open(path: Any, *args: Any, **kwargs: Any) -> int:
        nonlocal opens
        if Path(path).name == config.name:
            opens += 1
        return real_open(path, *args, **kwargs)

    def reject_unbounded_read(_repo: Repository) -> None:
        pytest.fail("rejected vault.yaml was reopened by an unbounded repository read")

    monkeypatch.setattr(os, "open", count_open)
    monkeypatch.setattr(Repository, "read_config", reject_unbounded_read)
    requests = [
        {"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "synthetic-client"}}},
        {"id": 1, "method": "tools/list"},
        {"id": 2, "method": "tools/call", "params": _QUERY},
        {"id": 3, "method": "tools/call", "params": _RECALL},
    ]
    stdin = "".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests)
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    assert main(["--root", str(config.parent), "--fleet-compat"]) == 0
    assert opens == 1
    rows = map(json.loads, capsys.readouterr().out.splitlines())
    responses = {row["id"]: row["result"] for row in rows}
    assert "serverInfo" in responses[0]
    assert "notes_search" in {tool["name"] for tool in responses[1]["tools"]}
    assert responses[2]["isError"] is True
    assert json.loads(responses[2]["content"][0]["text"])["reason_code"] == "config_error"
    assert responses[3]["isError"] is False
    degraded = json.loads(responses[3]["content"][0]["text"])["degraded"]
    assert degraded["memory"] == degraded["notes"] == "config_error"


@pytest.mark.parametrize("kind", ["oversized", "malformed"])
def test_fleet_recall_rejects_invalid_generation_and_recovers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    config = _vault_config(tmp_path)
    valid = b"mcp: {fleet_compat: true}\nruntime: {recall: {total_timeout_seconds: 1.5}}\n"
    config.write_bytes(valid)
    repo = Repository(config.parent)
    repo.add("Calibration", "Calibration guide", memory_id="synthetic-01", privacy="public")
    gateway = Gateway(config.parent, app="codex")
    initial = gateway.runtime.fleet_recall_cached_wiring()
    assert initial is not None and initial.total_timeout_seconds == 1.5

    def recall() -> dict[str, Any]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": _RECALL})
        response = json.loads(capsys.readouterr().out)["result"]
        assert response["isError"] is False
        return json.loads(response["content"][0]["text"])

    if kind == "oversized":
        config.write_bytes(valid + b"#" + b"x" * (1_048_576 - len(valid)))
    else:
        config.write_bytes(valid + b"malformed: [not closed\n")

    rejected = recall()
    assert rejected["results"] == []
    assert rejected["degraded"]["memory"] == "config_error"
    assert gateway.runtime.fleet_recall_cached_wiring() is initial

    config.write_bytes(valid.replace(b"1.5", b"1.75"))
    recovered = recall()
    assert recovered["degraded"] == {}
    assert [row["id"] for row in recovered["results"]] == ["synthetic-01"]
    updated = gateway.runtime.fleet_recall_cached_wiring()
    assert updated is not None and updated.total_timeout_seconds == 1.75


@pytest.mark.parametrize(
    "kind", ["oversized", "symlink", "open-denied", "read-io-error", "timeout-boolean"],
)
def test_fleet_notes_and_recall_reject_the_same_generation_and_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    config = _vault_config(tmp_path)
    valid = _CONFIG.replace(b"runtime:\n", b"    timeout_seconds: 1\nruntime:\n")
    config.write_bytes(valid)
    monkeypatch.syspath_prepend(str(tmp_path))
    repo = Repository(config.parent)
    repo.add("Calibration", "Calibration guide", memory_id="synthetic-01", privacy="public")
    gateway = Gateway(config.parent, app="codex")
    gateway.runtime.ensure_index(repo)

    def call(params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        response = json.loads(capsys.readouterr().out)["result"]
        return response["isError"], json.loads(response["content"][0]["text"])

    def check_valid_requests() -> None:
        assert not call(_QUERY)[0]
        assert not call({**_QUERY, "name": "notes_explore"})[0]
        failed, recall = call(_RECALL)
        assert not failed
        assert recall["degraded"] == {}
        assert {row["source"] for row in recall["results"]} == {"memory", "notes"}

    check_valid_requests()
    calls = gateway._notes_gateway.calls.copy()
    assert "search" in calls and "read" in calls
    real_open = os.open
    real_read = os.read
    if kind == "oversized":
        config.write_bytes(valid + b"#" + b"x" * (1_048_576 - len(valid)))
    elif kind == "symlink":
        original = config.with_suffix(".old")
        config.replace(original)
        config.symlink_to(original)
    elif kind == "open-denied":
        def deny_config_read(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if Path(path) == config and flags & os.O_ACCMODE == os.O_RDONLY:
                raise PermissionError("synthetic configuration read denial")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", deny_config_read)
    elif kind == "read-io-error":
        expected = config.stat()

        def fail_config_reads(fd: int, size: int) -> bytes:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                raise OSError(errno.EIO, "synthetic configuration storage failure")
            return real_read(fd, size)

        monkeypatch.setattr(os, "read", fail_config_reads)
    else:
        config.write_bytes(valid.replace(b"timeout_seconds: 1", b"timeout_seconds: true"))

    rejected_notes = [call({**_QUERY, "name": name}) for name in ("notes_search", "notes_explore")]
    failed, rejected_recall = call(_RECALL)
    assert all(error and body["reason_code"] == "config_error" for error, body in rejected_notes)
    assert not failed
    if kind == "timeout-boolean":
        assert [row["id"] for row in rejected_recall["results"]] == ["synthetic-01"]
        assert rejected_recall["degraded"] == {"notes": "config_error"}
    else:
        assert rejected_recall["results"] == []
        assert rejected_recall["degraded"] == {"memory": "config_error", "notes": "config_error"}
    assert gateway._notes_gateway.calls == calls

    if kind == "open-denied":
        monkeypatch.setattr(os, "open", real_open)
    elif kind == "read-io-error":
        monkeypatch.setattr(os, "read", real_read)
    else:
        restored = config.with_suffix(".restored")
        restored.write_bytes(valid)
        restored.replace(config)
    check_valid_requests()
    gateway.close_notes_gateway()


def test_recall_conversations_uses_the_accepted_vault_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Calibration guide", memory_id="synthetic-01", privacy="public")
    db = tmp_path / "synthetic-conversations.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TABLE conversation_turns (agent TEXT, session_id TEXT, offset INTEGER, "
            "turn INTEGER, role TEXT, ts TEXT, text TEXT, tool_calls TEXT, cwd TEXT, "
            "project TEXT, origin TEXT, withheld INTEGER)"
        )
        connection.execute(
            "INSERT INTO conversation_turns VALUES "
            "('fixture', 'synthetic-session', 0, 0, 'user', '2026-01-01T00:00:00Z', "
            "'Synthetic calibration record', '[]', '', '', '', 0)"
        )
    config = repo.config_path
    valid = (
        f"mcp: {{fleet_compat: true}}\nconversation_store: {{path: {json.dumps(str(db))}}}\n"
        "conversation_share: {enabled: true}\n"
    ).encode()
    config.write_bytes(valid)
    gateway = Gateway(repo.root, app="codex")
    gateway.runtime.ensure_index(repo)

    def recall() -> dict[str, Any]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": _RECALL})
        response = json.loads(capsys.readouterr().out)["result"]
        assert response["isError"] is False
        return json.loads(response["content"][0]["text"])

    def check_hits() -> None:
        result = recall()
        assert result["degraded"] == {}
        assert {row["source"] for row in result["results"]} == {"memory", "conversations"}

    check_hits()
    config.write_bytes(valid + b"# Refresh the request snapshot.\n")
    oversized = config.with_suffix(".oversized")
    oversized.write_bytes(b"#" * 1_048_577)
    open_file = os.open
    reads = 0

    def track_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal reads
        if isinstance(path, (str, os.PathLike)) and Path(path) == config:
            reads += 1
            if reads == 2:
                oversized.replace(config)
        return open_file(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", track_open)
    check_hits()
    assert reads == 1
    oversized.replace(config)
    rejected = recall()
    assert rejected["results"] == []
    assert rejected["degraded"] == {"memory": "config_error", "notes": "config_error"}
    gateway.close_notes_gateway()


@pytest.mark.parametrize("warm_adapters", [False, True], ids=["cold", "warm"])
def test_fleet_recall_uses_accepted_adapter_generation_during_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    warm_adapters: bool,
) -> None:
    config = _vault_config(tmp_path)
    valid = (
        _CONFIG.replace(b"total_timeout_seconds: 0.25", b"total_timeout_seconds: 2.0")
        + b"    adapters:\n      - factory: tests.recall_adapter_stub:factory\n"
    )
    config.write_bytes(valid)
    monkeypatch.syspath_prepend(str(tmp_path))
    repo = Repository(config.parent)
    repo.add("Calibration", "Calibration guide", memory_id="synthetic-01", privacy="public")
    gateway = Gateway(repo.root, app="codex")
    gateway.runtime.ensure_index(repo)

    def check_hits() -> None:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": _RECALL})
        response = json.loads(capsys.readouterr().out)["result"]
        assert response["isError"] is False
        result = json.loads(response["content"][0]["text"])
        assert result["degraded"] == {}
        assert {row["source"] for row in result["results"]} == {"memory", "notes"}

    if warm_adapters:
        check_hits()
    replacement = config.with_suffix(".next")
    replacement.write_bytes(valid + b"# Config generation changes during recall.\n")
    read_config = gateway.runtime.fleet_recall_config

    def refresh(*args: Any, **kwargs: Any) -> Any:
        accepted = read_config(*args, **kwargs)
        if replacement.exists():
            replacement.replace(config)
        return accepted

    monkeypatch.setattr(gateway.runtime, "fleet_recall_config", refresh)
    try:
        check_hits()
        check_hits()
    finally:
        gateway.close_notes_gateway()


@pytest.mark.parametrize("start_invalid", [False, True])
def test_fleet_notes_disable_with_null_or_omission_in_a_live_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    start_invalid: bool,
) -> None:
    config = _vault_config(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    config.write_bytes(_CONFIG)
    repo = Repository(config.parent)
    repo.add("Calibration", "Calibration guide", memory_id="synthetic-01", privacy="public")
    if start_invalid:
        config.write_bytes(_CONFIG + b"#" + b"x" * (1_048_576 - len(_CONFIG)))
    gateway = Gateway(config.parent, app="codex", fleet_compat=True)

    def call(params: dict[str, Any]) -> dict[str, Any]:
        gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        return json.loads(capsys.readouterr().out)["result"]

    initial = call(_QUERY)
    assert initial["isError"] is start_invalid
    expected = "config_error" if start_invalid else None
    assert json.loads(initial["content"][0]["text"]).get("reason_code") == expected
    old_gateway = gateway._notes_gateway
    calls = old_gateway.calls.copy() if old_gateway is not None else []

    replies = []
    for stanza in (b"", b"  notes_gateway: null\n"):
        config.write_bytes(b"mcp:\n  fleet_compat: true\n" + stanza)
        notes = [call({**_QUERY, "name": name}) for name in ("notes_search", "notes_explore")]
        assert all(row["isError"] for row in notes)
        assert all(
            json.loads(row["content"][0]["text"])["reason_code"] == "not_supported" for row in notes
        )
        replies.append(notes)
        recall = json.loads(call(_RECALL)["content"][0]["text"])
        assert recall["degraded"] == {}
        assert [row["id"] for row in recall["results"]] == ["synthetic-01"]
    assert replies[0] == replies[1]
    if old_gateway is not None:
        assert old_gateway.calls == calls
    gateway.close_notes_gateway()


@pytest.mark.parametrize("kind", ["oversized", "fifo"])
def test_native_stdio_search_returns_fixed_config_read_error(tmp_path: Path, kind: str) -> None:
    config = _vault_config(tmp_path)
    if kind == "fifo":
        config.unlink()
        os.mkfifo(config)
    else:
        config.write_bytes(_CONFIG + b"#" + b"x" * (1_048_576 - len(_CONFIG)))
    call = {"name": "memory_search", "arguments": {"query": "calibration", "mode": "fts"}}

    result = _stdio_search(config, selection="off", call=call)["result"]
    assert result == {"isError": True, "content": [{"type": "text", "text": "config_error"}]}


@pytest.mark.parametrize("replace", [False, True])
def test_stdio_startup_uses_one_config_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    replace: bool,
) -> None:
    config = _vault_config(tmp_path)
    config.write_bytes(_CONFIG)
    replacement = config.with_suffix(".new")
    replacement.write_text(
        "mcp:\n  fleet_compat: false\nruntime:\n  recall:\n    total_timeout_seconds: 0.75\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("MEMFW_APP", "FLEET_MEMORY_APP", "MEMFW_MCP_FLEET_COMPAT"):
        monkeypatch.delenv(name, raising=False)
    request = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"clientInfo": {"name": "synthetic-client"}},
    }) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(request))
    real_open = os.open
    real_io_open = io.open
    opens = 0

    def open_and_replace(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> int:
        nonlocal opens
        fd = real_open(path, *args, **kwargs)
        if Path(path).name == config.name:
            opens += 1
            if opens == 1 and replace:
                replacement.replace(config)
        return fd

    def count_io_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        if not isinstance(path, int) and Path(path).name == config.name:
            opens += 1
        return real_io_open(path, *args, **kwargs)

    import memfw.mcp.server as server

    real_gateway = server.Gateway
    gateways = []

    def capture_gateway(*args: Any, **kwargs: Any) -> Gateway:
        gateway = real_gateway(*args, **kwargs)
        gateways.append(gateway)
        return gateway

    monkeypatch.setattr(os, "open", open_and_replace)
    monkeypatch.setattr(io, "open", count_io_open)
    monkeypatch.setattr(server, "Gateway", capture_gateway)
    assert main(["--root", str(config.parent)]) == 0
    assert "serverInfo" in json.loads(capsys.readouterr().out)["result"]
    [gateway] = gateways
    assert gateway.fleet_compat_enabled()
    assert gateway.effective_caller_app() == "synthetic-app"
    state = gateway._notes_gateway_state
    assert state is not None and state.status == "ready"
    assert opens == 1
    wiring = gateway.runtime.fleet_recall_cached_wiring()
    if replace:
        assert wiring is None
        refreshed = gateway.runtime.fleet_recall_wiring(Repository(config.parent))
        assert refreshed.total_timeout_seconds == 0.75
    else:
        assert wiring is not None
        assert wiring.total_timeout_seconds == 0.25
