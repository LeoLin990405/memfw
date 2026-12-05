"""Programmatic handler tables keep their public tools/call precedence in Fleet mode."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from tests.test_r10_tool_dispatch import _request


def _custom_handlers() -> dict[str, Callable[[dict[str, Any]], Any]]:
    return {"notes_search": lambda args: {"application_query": args["query"]}}


class CustomGateway(Gateway):
    def handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        return _custom_handlers()


@pytest.mark.parametrize("custom", ["subclass", "instance"])
def test_fleet_dispatch_uses_the_application_handler_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom: str,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    if custom == "subclass":
        gateway = CustomGateway(repo.root, fleet_compat=True, app="codex")
    else:
        gateway = Gateway(repo.root, fleet_compat=True, app="codex")
        monkeypatch.setattr(gateway, "handlers", _custom_handlers)

    response = _request(gateway, "tools/call", name="notes_search", arguments={"query": "fixture"})
    result = response["result"]
    assert not result["isError"], result
    assert json.loads(result["content"][0]["text"]) == {"application_query": "fixture"}

    # A table is also allowed to omit an otherwise built-in tool.
    absent = _request(gateway, "tools/call", name="notes_explore", arguments={})
    assert absent["error"]["code"] == -32601


def test_startup_error_precedes_even_a_custom_notes_handler(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.config_path.write_bytes(b"\xff")
    gateway = CustomGateway(repo.root, app="codex")
    result = _request(
        gateway, "tools/call", name="notes_search", arguments={"query": "fixture"},
    )["result"]
    assert result["isError"]
    assert result["content"] == [{"type": "text", "text": "config_error"}]


def test_custom_table_keeps_fleet_recall_request_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    gateway = CustomGateway(repo.root, fleet_compat=True, app="codex")
    seen: list[float] = []

    def recall(args: dict[str, Any], *, started_mono: float) -> dict[str, str]:
        seen.append(started_mono)
        return {"query": str(args["query"])}

    monkeypatch.setattr(gateway._engine(), "_compat_recall", recall)
    # Give just the protocol seam a clock. Changing the process clock would also
    # change the worker budgets.
    from types import SimpleNamespace

    from memfw.mcp import protocol

    monkeypatch.setattr(protocol, "time", SimpleNamespace(monotonic=lambda: 17.5))
    response = _request(gateway, "tools/call", name="recall", arguments={"query": "fixture"})
    assert not response["result"]["isError"]
    assert seen == [17.5]
