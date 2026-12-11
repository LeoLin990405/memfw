"""Black-box regressions for working-graph round 9.

Handoff attachments must use the same clearance rules as closing. These
tests are written against ``ef02476f`` first: the attachment cases fail
there because the readers return store nodes unfiltered. The timeout case
fails there because the abandoned working-slot thread still logs a warning.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.context import assemble_pack
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.context import SlotRequest
from memfw.ports.working import WorkingTimeoutError
from tests.conversation_fixtures import turn, write_store

_PRIVATE_ID = "private-anchor"
_PUBLIC_ID = "public-anchor"
_GHOST_ID = "m-ghost"
runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"})


def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    store = tmp_path / "conversations.sqlite3"
    write_store(
        store,
        [
            turn(
                "appx",
                "sess-1",
                0,
                "user",
                "Goal: prepare a synthetic handoff.",
                "2026-12-07T10:00:00Z",
            )
        ],
    )
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    config["conversation_store"] = {"path": str(store)}
    config["conversation_share"] = {"enabled": True}
    config["runtime"] = {"context": {"extended": True}, "working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    repo.add(
        "Public anchor",
        "Synthetic public anchor",
        memory_id=_PUBLIC_ID,
        layer=Layer.ANCHOR,
        privacy="public",
    )
    repo.add(
        "Private anchor",
        "Synthetic private anchor",
        memory_id=_PRIVATE_ID,
        layer=Layer.ANCHOR,
        privacy="local-private",
    )
    return repo


def _seed(gateway: Gateway) -> None:
    gateway.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[
            {
                "op": "add",
                "id": "pub",
                "type": "finding",
                "text": "ordinary finding",
                "source": [f"mem:{_PUBLIC_ID}", "file:notes.md"],
            },
            {
                "op": "add",
                "id": "refonly",
                "type": "finding",
                "text": "wording without the private id",
                "source": [f"mem:{_PRIVATE_ID}", "file:notes.md"],
            },
            {
                "op": "add",
                "id": "mentioned",
                "type": "finding",
                "text": f"Derived from {_PRIVATE_ID} (private)",
                "source": ["file:notes.md"],
            },
            {
                "op": "add",
                "id": "ghost",
                "type": "finding",
                "text": "draft citation only",
                "source": [f"mem:{_GHOST_ID}"],
            },
        ],
    )


def _call(gateway: Gateway, arguments: dict[str, Any]) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gateway.respond = replies.append  # type: ignore[method-assign]
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "conversations_handoff", "arguments": arguments},
        }
    )
    result = replies[0]["result"]
    assert result.get("isError") is not True, result
    return json.loads(result["content"][0]["text"])


def _assert_filtered(pack: dict[str, Any]) -> None:
    rendered = json.dumps(pack, ensure_ascii=False)
    assert _PRIVATE_ID not in rendered
    nodes = pack["working_graph"]["nodes"]
    by_id = {node["id"]: node for node in nodes}
    assert set(by_id) == {"pub", "refonly", "ghost"}
    assert f"mem:{_PUBLIC_ID}" in by_id["pub"]["source"]
    assert "file:notes.md" in by_id["pub"]["source"]
    assert f"mem:{_PRIVATE_ID}" not in by_id["refonly"]["source"]
    assert by_id["refonly"]["source"] == ["file:notes.md"]
    assert by_id["ghost"]["source"] == [f"mem:{_GHOST_ID}"]


def test_handoff_mcp_hides_the_same_ids_as_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset clearance is the remote set. The attachment must not leak past it."""

    repo = _vault(tmp_path, monkeypatch)
    gateway = Gateway(repo.root, app="appx")
    assert gateway.runtime.clearance is None
    _seed(gateway)
    pack = _call(
        gateway,
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    _assert_filtered(pack)


def test_handoff_cli_hides_the_same_ids_as_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path, monkeypatch)
    gateway = Gateway(repo.root, app="appx")
    _seed(gateway)
    result = runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--format",
            "json",
            "--session-ref",
            "sess-1",
        ],
    )
    assert result.exit_code == 0, result.output
    _assert_filtered(json.loads(result.stdout))


def test_abandoned_working_slot_timeout_logs_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The line after the slot has already timed out is diagnostic, not a warning."""

    class Late:
        name = "working"

        def build(self, request: SlotRequest) -> Any:
            time.sleep(0.25)
            raise WorkingTimeoutError()

    request = SlotRequest(
        limit_tokens=100,
        policy="compat_fts",
        now=datetime(2026, 12, 7, tzinfo=UTC),
    )
    with caplog.at_level(logging.DEBUG, logger="memfw.context.slots"):
        pack = assemble_pack(
            [Late()],
            request,
            timeouts={"working": 0.05},
            default_timeout=0.05,
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
            "WorkingTimeoutError" in record.getMessage() for record in caplog.records
        ):
            time.sleep(0.02)
    assert pack.slot("working").degraded == "timeout"
    timeout_lines = [
        record
        for record in caplog.records
        if record.getMessage() == "context slot working degraded: timeout"
    ]
    assert timeout_lines
    assert all(record.levelno >= logging.WARNING for record in timeout_lines)
    late = [
        record
        for record in caplog.records
        if record.getMessage() == "context slot working degraded: error (WorkingTimeoutError)"
    ]
    assert late
    assert all(record.levelno == logging.DEBUG for record in late)


def test_working_timeout_before_the_slot_deadline_stays_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Immediate:
        name = "working"

        def build(self, request: SlotRequest) -> Any:
            raise WorkingTimeoutError()

    request = SlotRequest(
        limit_tokens=100,
        policy="compat_fts",
        now=datetime(2026, 12, 7, tzinfo=UTC),
    )
    with caplog.at_level(logging.DEBUG, logger="memfw.context.slots"):
        pack = assemble_pack(
            [Immediate()],
            request,
            timeouts={"working": 2.0},
            default_timeout=2.0,
        )
    assert pack.slot("working").degraded == "error"
    late = [record for record in caplog.records if "WorkingTimeoutError" in record.getMessage()]
    assert late
    assert all(record.levelno >= logging.WARNING for record in late)
