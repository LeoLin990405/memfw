"""0.8.3-a fix round 1, M-c (g6f audit M-3): deeply nested evidence is related_unavailable.

An ``evidence`` cell holding very deeply nested JSON makes the decoder raise
``RecursionError`` (py3.14: "Stack overflow ... while decoding a JSON array";
py3.11: "maximum recursion depth exceeded ..."). The CLI already failed closed
with ``related_unavailable``; native and Fleet MCP ``memory_related`` returned
the raw Python error text instead. All three entry points must answer exactly
``related_unavailable``.

Two capture points do this and each has its own test: the projection reader
(``related.iter_related_batches``) wraps the decoder's ``RecursionError`` in
``RelatedProjectionError``, and ``memories.related_memories`` maps a
``RecursionError`` that escapes the reader to ``related_unavailable``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.related import RelatedIndex, RelatedProjectionError, iter_related_batches
from memfw.runtime import memories

REMOTE = "public,shared"
_DEPTH = 200_000
_ENV_KEYS = (
    "MEMFW_MCP_CLEARANCE",
    "MEMFW_TENANT",
    "MEMFW_ALLOWED_SOURCES",
    "MEMFW_APP",
    "MEMFW_MCP_FLEET_COMPAT",
    "MEMFW_EMBEDDING_URL",
    "MEMFW_USAGE_SIGNAL",
    "MEMFW_RECORD_ACCESS",
    "MEMFW_CATALOG_EMBEDDER_RELATED",
)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _deep_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("合成标题甲", "deepmarker alpha", memory_id="m-pub", privacy="public")
    repo.add("合成标题乙", "deepmarker beta", memory_id="m-sh", privacy="shared")
    database = repo.root / ".memfw-related.sqlite"
    RelatedIndex(database).rebuild_memory(repo)
    deep = '{"a": ' + "[" * _DEPTH + "]" * _DEPTH + "}"
    # Direct SQLite mutation: depends on related_edges(evidence, dst_id).
    with sqlite3.connect(database) as connection:
        changed = connection.execute(
            "UPDATE related_edges SET evidence = ? WHERE dst_id = 'm-sh'", (deep,)
        ).rowcount
        connection.commit()
    assert changed >= 1, "fixture: no related edge to m-sh"
    return repo


def _mcp_related(
    root: Path, memory_id: str, *, fleet: bool, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    gateway = Gateway(root, fleet_compat=fleet)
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
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "memory_related",
                "arguments": {"memory_id": memory_id, "limit": 10},
            },
        }
    )
    lines = capsys.readouterr().out.strip().splitlines()
    return json.loads(lines[-1])["result"]


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet"])
def test_mcp_memory_related_maps_deep_evidence_to_related_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fleet: bool,
) -> None:
    repo = _deep_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    result = _mcp_related(repo.root, "m-pub", fleet=fleet, capsys=capsys)

    assert result["isError"] is True
    assert result["content"] == [{"type": "text", "text": "related_unavailable"}]


def test_cli_memory_related_deep_evidence_stays_related_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the CLI already failed closed; it must keep doing so."""

    repo = _deep_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    result = CliRunner().invoke(
        app,
        [
            "memory-related",
            "m-pub",
            "--related-db",
            str(repo.root / ".memfw-related.sqlite"),
            "--root",
            str(repo.root),
        ],
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: related_unavailable\n"


def test_projection_reader_wraps_the_decoder_recursion_error(tmp_path: Path) -> None:
    """Pins the ``related.py`` capture point on its own (no MCP mapping behind it)."""

    repo = _deep_vault(tmp_path)

    with pytest.raises(RelatedProjectionError, match="^related_unavailable$"):
        for _batch in iter_related_batches(repo.root / ".memfw-related.sqlite", "memory", "m-pub"):
            pass


@pytest.mark.parametrize("fleet", [False, True], ids=["native", "fleet"])
def test_mcp_memory_related_maps_a_recursion_error_escaping_the_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fleet: bool,
) -> None:
    """Pins the ``memories.py`` capture point: the reader lets RecursionError through.

    That is the reader's state before this fix; ``related_memories`` must still
    answer ``related_unavailable``, not the Python message.
    """

    repo = _deep_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)

    def escaping_reader(*_args: Any, **_kwargs: Any) -> Any:
        raise RecursionError("synthetic: maximum recursion depth exceeded while decoding")

    monkeypatch.setattr(memories, "iter_related_batches", escaping_reader)

    result = _mcp_related(repo.root, "m-pub", fleet=fleet, capsys=capsys)

    assert result["isError"] is True
    assert result["content"] == [{"type": "text", "text": "related_unavailable"}]
