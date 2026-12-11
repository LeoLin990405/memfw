"""0.8.1 step 12 item 2: explicit null options is bad_options before the factory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime.recall_adapters import RecallConfigError, parse_entries
from tests.recall_adapter_stub import CALLS

STUB = "tests.recall_adapter_stub:factory"


def _section(options: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"factory": STUB}
    if options is not ...:
        entry["options"] = options
    return {"runtime": {"recall": {"adapter_mode": "on", "adapters": [entry]}}}


def _request(gateway: Gateway, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    return responses.pop()


def _tool_text(gateway: Gateway, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    outer = _request(gateway, name, arguments)
    assert "error" not in outer, outer
    result = outer["result"]
    return bool(result.get("isError")), str(result["content"][0]["text"])


def test_explicit_null_options_is_bad_options() -> None:
    with pytest.raises(RecallConfigError) as caught:
        parse_entries(_section(None))
    assert caught.value.code == "bad_options"
    assert caught.value.public_code == "config_error"
    assert "null" not in str(caught.value)


@pytest.mark.parametrize("options", [..., {}])
def test_omitted_or_empty_options_still_parse(options: Any) -> None:
    entries = parse_entries(_section(options))
    assert entries[0].options == {}


def test_explicit_null_options_does_not_call_factory(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    repo.configure({**normal, **_section(None)})
    written = (repo.root / "vault.yaml").read_text(encoding="utf-8")
    assert "options: null" in written
    before = len(CALLS)
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    native = Gateway(repo.root, app="codex", clearance="public", fleet_compat=False)
    for gateway in (fleet, native):
        is_error, text = _tool_text(
            gateway,
            "memory_search",
            {"query": "Calibration", "mode": "two_stage", "limit": 2},
        )
        assert is_error and text == "config_error"
        assert "bad_options" not in text and "Traceback" not in text
    is_error, text = _tool_text(fleet, "recall", {"query": "Calibration", "limit": 2})
    assert not is_error, text
    payload = json.loads(text)
    assert payload.get("degraded", {}).get("memory") == "config_error"
    runner = CliRunner()
    cli = runner.invoke(
        app, ["search", "Calibration", "--mode", "two_stage", "--json", "--root", str(repo.root)],
    )
    assert cli.exit_code == 2
    assert "config_error" in cli.stderr
    assert "bad_options" not in cli.stderr and "Traceback" not in cli.stderr
    assert len(CALLS) == before

    repo.configure({**normal, **_section({})})
    is_error, text = _tool_text(
        fleet, "memory_search", {"query": "Calibration", "mode": "two_stage", "limit": 2},
    )
    assert not is_error, text
    payload = json.loads(text)
    assert any(row.get("id") == "fixture" for row in payload["results"])
    assert len(CALLS) > before
