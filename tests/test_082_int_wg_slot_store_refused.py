"""0.8.2 integration audit int082a I-1: a refused working store degrades only the working slot.

Since 0.8.1 the data-dir checks refuse a bad location while the store path
resolves (``store_unavailable``). The working slot used to open the store while
the slot was being built, so the refusal failed the whole ``memory_context``
request. Spec (add-session-working-graph context-pack spec:65): the working slot
SHALL come back empty with ``degraded`` ``unavailable`` and the other slots of the
same request SHALL return as usual.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway

APP, REF = "appx", "sess-store-1"


def _rpc(gw: Gateway, name: str, args: dict[str, Any]) -> Any:
    out: list[Any] = []
    gw.respond = out.append
    gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": args}})
    msg = out[-1]
    assert "error" not in msg, msg
    result = msg["result"]
    text = "\n".join(c.get("text", "") for c in result.get("content") or [])
    assert not result.get("isError"), text
    return json.loads(text)


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repository, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for name in ("MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS", "MEMFW_WORKING_GRAPH",
                 "MEMFW_MCP_CLEARANCE", "MEMFW_APP", "MEMFW_TENANT", "MEMFW_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)
    repo = Repository(tmp_path / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {"context": {"extended": True}, "working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    repo.add("Synthetic anchor", "Synthetic public anchor", memory_id="m-anchor",
             layer=Layer.ANCHOR, privacy="public")
    gw = Gateway(repo.root, app=APP)
    _rpc(gw, "working_update", {"session_ref": REF, "ops": [
        {"op": "add", "id": "n1", "type": "finding", "text": "synthetic node",
         "source": ["file:notes.md"]}]})
    working = home / ".local" / "share" / "memfw" / "working"
    assert working.is_dir()
    return repo, working


def _refuse_working_symlink(tmp_path: Path, repo: Repository, working: Path,
                            monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.move(str(working), str(elsewhere / "working"))
    working.symlink_to(elsewhere / "working")


def _refuse_working_is_file(tmp_path: Path, repo: Repository, working: Path,
                            monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.rmtree(working)
    working.write_text("not a dir", encoding="utf-8")


def _refuse_cache_dir_in_vault(tmp_path: Path, repo: Repository, working: Path,
                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMFW_CACHE_DIR", str(repo.root / "cache"))


@pytest.mark.parametrize(
    "refuse",
    [_refuse_working_symlink, _refuse_working_is_file, _refuse_cache_dir_in_vault],
    ids=["working_dir_symlink", "working_not_a_dir", "cache_dir_inside_vault"],
)
def test_refused_store_degrades_only_working_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refuse: Any,
) -> None:
    repo, working = _setup(tmp_path, monkeypatch)
    refuse(tmp_path, repo, working, monkeypatch)
    gw = Gateway(repo.root, app=APP)
    pack = _rpc(gw, "memory_context", {
        "v": 2, "phase": "start", "session_ref": REF, "slots": ["core", "working"]})
    slots = {slot["name"]: slot for slot in pack["slots"]}
    assert slots["working"].get("degraded") == "unavailable"
    assert not slots["working"].get("entries")
    assert "degraded" not in slots["core"]
    assert any("m-anchor" in json.dumps(e) for e in slots["core"].get("entries") or [])
    # The refusal never creates anything inside the vault.
    assert not (repo.root / "cache").exists()
    assert not (repo.root / ".local").exists()
    assert os.environ["HOME"] not in json.dumps(pack)
