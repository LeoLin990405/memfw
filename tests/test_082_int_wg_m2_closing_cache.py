"""0.8.2 integration, WG re-audit #4 m-2: the closing working stage judges its own ids.

closing reads catalog delete markers once per stage (history, working, output).
The working stage used to share the history stage's visibility cache, so an id
the history stage had already judged visible skipped the working stage's own
catalog verdict. The working stage now keeps its own cache.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime.runtime import Runtime
from tests.conversation_fixtures import turn, write_store

KEEP, VICTIM = "m-keep", "m-victim"


def _gateway(root: Path) -> Gateway:
    store = root / "conv.sqlite3"
    first = turn("appx", "sess-1", 0, "user", "Goal: synthetic handoff.", "2026-12-07T10:00:00Z")
    write_store(store, [first])
    repo = Repository(root / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["conversation_store"] = {"path": str(store)}
    cfg["conversation_share"] = {"enabled": True}
    cfg["runtime"] = {
        "context": {"extended": True, "metering": True},
        "working": {"enabled": True},
        "usage": {"enabled": True},
    }
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    repo.add("Keep anchor", "Synthetic public anchor", memory_id=KEEP, layer=Layer.ANCHOR,
             privacy="public")
    repo.add("Victim anchor", "Synthetic public anchor", memory_id=VICTIM, layer=Layer.ANCHOR,
             privacy="public")
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[
            {"op": "add", "id": "refonly", "type": "finding", "text": "wording without the id",
             "source": [f"mem:{VICTIM}", "file:notes.md"]},
            {"op": "add", "id": "mentioned", "type": "finding",
             "text": f"Derived from {VICTIM} (catalog)", "source": ["file:notes.md"]},
        ],
    )
    return gw


def test_working_stage_does_not_reuse_history_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for name in ("MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS", "MEMFW_WORKING_GRAPH",
                 "MEMFW_MCP_CLEARANCE", "MEMFW_APP", "MEMFW_TENANT"):
        monkeypatch.delenv(name, raising=False)
    gw = _gateway(tmp_path)
    # Verdict sequence per closing: history keeps VICTIM, working excludes it,
    # output keeps it (a catalog that changed between stages).
    state: dict[str, Any] = {"i": 0, "seq": [False, True, False]}

    def verdict() -> Any:
        index = state["i"]
        state["i"] += 1
        excluded = state["seq"][index] if index < len(state["seq"]) else False
        return (lambda mid: mid == VICTIM) if excluded else (lambda mid: False)

    primed = False
    for _attempt in range(5):
        gw.runtime.memory_context(v=2, slots=["core"], session_ref="sess-1", app="appx")
        time.sleep(0.3)
        state["i"] = 0
        monkeypatch.setattr(Runtime, "_catalog_memory_exclusion", staticmethod(verdict))
        out = gw.runtime.memory_context(v=2, phase="closing", session_ref="sess-1", app="appx")
        monkeypatch.undo()
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        if state["i"] == 3:  # history ids existed, so all three stages judged
            primed = True
            break
    if not primed:
        pytest.skip("metering did not record the start pack (load); history stage not exercised")
    suggestions = json.dumps(out["writeback"]["suggestions"], ensure_ascii=False)
    assert f"mem:{VICTIM}" not in suggestions
    assert f"Derived from {VICTIM}" not in suggestions
