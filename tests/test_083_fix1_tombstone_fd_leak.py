"""0.8.3-a fix round 1 audit M-1: reading a non-regular sidecar never leaks a descriptor.

M-a made the tombstone sidecar read open the path with ``O_NONBLOCK`` and wrap
it with ``os.fdopen``. On macOS ``os.open`` succeeds on a directory and
``os.fdopen`` then raises ``IsADirectoryError`` without closing the descriptor,
so a long-running MCP process lost one descriptor per ``memory_remember``.
Every branch (directory, FIFO, regular file) must close what it opened.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from memfw.core.content_tombstone import (
    SIDECAR_DIR,
    SIDECAR_NAME,
    TombstoneUnreadable,
    load_hashes,
)
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway

pytestmark = pytest.mark.skipif(
    not os.path.isdir("/dev/fd"), reason="needs /dev/fd to count open descriptors"
)

_CALLS = 20


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    for key in ("MEMFW_MCP_CLEARANCE", "MEMFW_TENANT", "MEMFW_APP", "MEMFW_MCP_FLEET_COMPAT"):
        monkeypatch.delenv(key, raising=False)


def _open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def _vault_with_sidecar(tmp_path: Path, kind: str) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "Synthetic fd body alpha.", memory_id="live1", privacy="public")
    directory = repository.root / SIDECAR_DIR
    directory.mkdir(exist_ok=True)
    sidecar = directory / SIDECAR_NAME
    if kind == "directory":
        sidecar.mkdir()
    elif kind == "fifo":
        os.mkfifo(sidecar)
    else:
        raise AssertionError(kind)
    return repository


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_repeated_sidecar_reads_do_not_leak_descriptors(tmp_path: Path, kind: str) -> None:
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("needs POSIX FIFOs")
    repository = _vault_with_sidecar(tmp_path, kind)
    with pytest.raises(TombstoneUnreadable):
        load_hashes(repository.root)  # warm-up: lazy imports and caches

    before = _open_descriptors()
    for _ in range(_CALLS):
        with pytest.raises(TombstoneUnreadable):
            load_hashes(repository.root)
    after = _open_descriptors()

    assert after <= before, f"{after - before} descriptors leaked over {_CALLS} reads"


def _remember(gateway: Gateway, capsys: pytest.CaptureFixture[str], call_id: int) -> dict[str, Any]:
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": {
                "name": "memory_remember",
                "arguments": {
                    "content": "Synthetic fd remember body gamma about an unused cache key.",
                    "title": "Synthetic",
                },
            },
        }
    )
    lines = capsys.readouterr().out.strip().splitlines()
    return json.loads(lines[-1])["result"]


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet"])
def test_mcp_memory_remember_with_directory_sidecar_does_not_leak_descriptors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fleet: bool
) -> None:
    repository = _vault_with_sidecar(tmp_path, "directory")
    gateway = Gateway(repository.root, fleet_compat=fleet)
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
    )
    warm = _remember(gateway, capsys, 2)
    assert warm["isError"] is True
    assert warm["content"] == [{"type": "text", "text": "tombstone_unreadable"}]

    before = _open_descriptors()
    started = time.monotonic()
    for call_id in range(3, 3 + _CALLS):
        result = _remember(gateway, capsys, call_id)
        assert result["content"] == [{"type": "text", "text": "tombstone_unreadable"}]
    after = _open_descriptors()

    assert time.monotonic() - started < 60
    assert after <= before, f"{after - before} descriptors leaked over {_CALLS} calls"
