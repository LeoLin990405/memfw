"""r22 I6: extension fields of generator suggestions are checked for invisible ids.

The spec lets a generator add keys such as ``node_id``, and forbids invisible
ids anywhere in the response. ``verify_writeback_outer`` filtered ``evidence``
and checked ``text``/``hint`` but passed every other key through, nested values
included. Planner ruling: check the pass-through structured fields (nested
too); a suggestion that cannot be confirmed safe is dropped whole.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.context.writeback import WRITEBACK_GENERATORS, WritebackContext
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for var in ("MEMFW_MCP_CLEARANCE", "MEMFW_TENANT", "MEMFW_ALLOWED_SOURCES", "MEMFW_APP"):
        monkeypatch.delenv(var, raising=False)


SUGGESTIONS: list[dict[str, Any]] = [
    # 0: safe extension fields -> kept unchanged (positive control).
    {
        "kind": "fact",
        "evidence": ["mem:m-pub"],
        "tool": "memory_remember",
        "node_id": "m-pub",
        "meta": {"refs": ["mem:m-pub", "kh:synthetic/ref-a.md#Steps"], "score": 0.5},
    },
    # 1: top-level extension field naming an invisible memory.
    {"kind": "fact", "evidence": ["mem:m-pub"], "tool": "memory_remember", "node_id": "m-priv"},
    # 2: nested dict/list naming an invisible memory with the mem: prefix.
    {
        "kind": "fact",
        "evidence": [],
        "tool": "memory_remember",
        "meta": {"graph": [{"edge": ["x", "mem:m-priv"]}]},
    },
    # 3: nested dict KEY naming an invisible memory.
    {"kind": "fact", "evidence": [], "tool": "memory_remember", "meta": {"m-priv": 1}},
    # 4: an invisible task item inside an extension field.
    {"kind": "fact", "evidence": [], "tool": "memory_remember", "links": ["task:t-hidden"]},
    # 5: a value that cannot be confirmed safe (not plain JSON data) -> fail closed.
    {"kind": "fact", "evidence": [], "tool": "memory_remember", "blob": b"m-priv"},
]


class _ExtGenerator:
    def applicable(self, ctx: WritebackContext) -> bool:
        return ctx.session_ref == "sess-i6"

    def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
        del ctx
        return [dict(item) for item in SUGGESTIONS]


def _vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {
        "record_access": False,
        "context": {"extended": True, "task": {"privacy": "local-private"}},
    }
    repo.configure(cfg)
    repo.add("Pub", "body", memory_id="m-pub", privacy="public", layer=Layer.ANCHOR)
    repo.add("Priv", "body", memory_id="m-priv", privacy="local-private", layer=Layer.ANCHOR)
    return repo


def test_i6_extension_fields_with_invisible_ids_drop_the_suggestion(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
        writeback_generators={"ext": _ExtGenerator(), **WRITEBACK_GENERATORS},
    )
    now = datetime.now(UTC) - timedelta(minutes=1)
    closing = rt.memory_context(v=2, phase="closing", session_ref="sess-i6", app="alpha", now=now)
    wb = closing["writeback"]
    assert wb["generator"] == "ext"
    assert wb["suggestions"] == [SUGGESTIONS[0]]
    dumped = json.dumps(closing, ensure_ascii=False)
    assert "m-priv" not in dumped
    assert "t-hidden" not in dumped
