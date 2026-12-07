"""0.8.1 step 12 item 1: import-time failures become not_importable / config_error."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime.recall_adapters import RecallAdapterError, import_factory

SECRET = "r12-secret-module-text"


def _body(kind: str) -> str:
    if kind == "runtime":
        return f"raise RuntimeError({SECRET!r})\n"
    if kind == "syntax":
        return f"{SECRET} = (\n"
    if kind == "oserror":
        return f"raise OSError({SECRET!r})\n"
    if kind == "getattr":
        return (
            "def __getattr__(name):\n"
            f"    raise RuntimeError({SECRET!r})\n"
        )
    raise AssertionError(kind)


def _install(directory: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> str:
    name = f"r12_i1_{kind}"
    (directory / f"{name}.py").write_text(_body(kind), encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop(name, None)
    return name


def _config(factory: str) -> dict[str, Any]:
    return {
        "runtime": {
            "recall": {
                "adapter_mode": "on",
                "adapters": [{"factory": factory}],
            }
        }
    }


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


@pytest.mark.parametrize("kind", ["runtime", "syntax", "oserror", "getattr"])
def test_import_factory_converts_init_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    name = _install(tmp_path, monkeypatch, kind)
    with pytest.raises(RecallAdapterError) as caught:
        import_factory(f"{name}:factory")
    assert caught.value.code == "not_importable"
    text = str(caught.value)
    assert SECRET not in text
    assert name not in text
    assert "Traceback" not in text
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("raise KeyboardInterrupt\n", KeyboardInterrupt),
        ("raise SystemExit(4)\n", SystemExit),
    ],
)
def test_import_factory_propagates_interpreter_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    statement: str,
    expected: type[BaseException],
) -> None:
    name = "r12_i1_interrupt"
    (tmp_path / f"{name}.py").write_text(statement, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(name, None)
    with pytest.raises(expected):
        import_factory(f"{name}:factory")


@pytest.mark.parametrize("kind", ["runtime", "syntax", "oserror"])
def test_public_entries_hide_import_time_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    name = _install(tmp_path, monkeypatch, kind)
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    normal = repo.read_config()
    repo.configure({**normal, **_config(f"{name}:factory")})
    fleet = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    native = Gateway(repo.root, app="codex", clearance="public", fleet_compat=False)
    runner = CliRunner()
    leaked = (SECRET, name, "not_importable", "Traceback", "recall adapter:")
    for gateway in (fleet, native):
        is_error, text = _tool_text(
            gateway,
            "memory_search",
            {"query": "Calibration", "mode": "two_stage", "limit": 2},
        )
        assert is_error and text == "config_error"
        assert not any(token in text for token in leaked)
    is_error, text = _tool_text(fleet, "recall", {"query": "Calibration", "limit": 2})
    assert not is_error, text
    payload = json.loads(text)
    # A missing module degrades only that item. Memory rows stay, and the
    # module name / raw code stay off the envelope.
    assert any(row.get("id") == "fixture" for row in payload["results"])
    assert payload.get("degraded", {}).get("memory") != "config_error"
    assert "adapter_0" in payload.get("degraded", {})
    assert not any(token in text for token in leaked)
    for command in (
        ["search", "Calibration", "--mode", "two_stage", "--json", "--root", str(repo.root)],
        ["recall", "Calibration", "--json", "--root", str(repo.root)],
    ):
        cli = runner.invoke(app, command)
        assert cli.exit_code == 2, (kind, command[0], cli.exit_code, cli.stderr, cli.stdout)
        combined = cli.stderr + cli.stdout
        assert "config_error" in cli.stderr
        assert not any(token in combined for token in leaked)

    repo.configure(normal)
    is_error, text = _tool_text(
        fleet, "memory_search", {"query": "Calibration", "mode": "two_stage", "limit": 2},
    )
    assert not is_error, text
    payload = json.loads(text)
    assert any(row.get("id") == "fixture" for row in payload["results"])
