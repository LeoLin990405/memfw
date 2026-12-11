"""0.8.2 integration, WG re-audit #4 m-1 (planner: Important): closed-state order.

With ``runtime.context.extended`` off, ``memory_context`` must answer exactly as
v0.8.1 (and v0.8.0): an invalid argument is reported before the caller identity
check. The case is a fleet-compat server with no pinned ``--app`` whose client
calls itself ``operator`` (a reserved name). The expected lines were recorded
byte for byte from v0.8.1 (``c2dfd5b3``) with this same fixture and requests.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.core.models import Layer
from memfw.core.repository import Repository

_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "operator", "version": "1.0"},
    },
}
_NOTIFY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _call(request_id: int, arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "memory_context", "arguments": arguments},
    }


#: (arguments, exact v0.8.1 response line)
CASES = [
    (
        {"v": 2, "slots": ["nope"]},
        '{"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": '
        '"unknown slot (known: core, handoff, topics)"}], "isError": true}}',
    ),
    (
        {"v": 2, "slots": ["core"], "if_version": "unavailable"},
        '{"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": '
        '"if_version must be a pack_version (64 lowercase hex characters)"}], '
        '"isError": true}}',
    ),
    (
        {"v": 3},
        '{"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": '
        '"unknown context version"}], "isError": true}}',
    ),
    (
        {"v": 2, "policy": "nope"},
        '{"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": '
        '"unknown policy"}], "isError": true}}',
    ),
    (
        # A valid request: the reserved name is still rejected, as in v0.8.1.
        {"v": 2, "slots": ["core"]},
        '{"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": '
        "\"'operator' is reserved; caller identity rejected\"}], \"isError\": true}}",
    ),
]


def _vault(tmp_path: Path) -> Path:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(
        "Synthetic anchor", "Fixture body.", memory_id="a-001", layer=Layer.ANCHOR,
        privacy="public",
    )
    return repository.root


@pytest.mark.parametrize(("arguments", "expected"), CASES, ids=lambda value: str(value)[:40])
def test_closed_state_reports_argument_errors_before_reserved_identity(
    tmp_path: Path, arguments: dict, expected: str,
) -> None:
    root = _vault(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "LANG": "en_US.UTF-8",
        "PYTHONHASHSEED": "0",
    }
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    stdin = "".join(json.dumps(item) + "\n" for item in (_INIT, _NOTIFY, _call(2, arguments)))
    completed = subprocess.run(
        [str(Path(sys.executable).with_name("memfw-mcp")), "--root", str(root), "--fleet-compat"],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    assert lines[-1] == expected
