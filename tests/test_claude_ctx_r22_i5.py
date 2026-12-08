"""r22 I5: legacy MCP ``memory_used`` keeps the v0.8.0 pending-transaction check.

v0.8.0 ``memory_used`` read each id through ``Repository.get``, which refuses a
vault carrying ``.pending.json`` (an interrupted multi-file transaction), so
every id was silently omitted. The auth-metadata reader bypassed that check and
could meter an intermediate version. Planner ruling: reuse the original pending
check, keep the minimal field read and the unchanged ``{"ok": true}`` answer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for var in ("MEMFW_MCP_CLEARANCE", "MEMFW_TENANT", "MEMFW_ALLOWED_SOURCES", "MEMFW_APP"):
        monkeypatch.delenv(var, raising=False)


class _Sink:
    def __init__(self) -> None:
        self.signals: list[Any] = []

    def record(self, signal: Any) -> None:
        self.signals.append(signal)


def _vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Pub", "body", memory_id="m-pub", privacy="public", layer=Layer.ANCHOR)
    return repo


def test_i5_pending_transaction_silently_omits_ids(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    sink = _Sink()
    rt = build_runtime(repo.root, usage_sink=sink, record_access=False)

    # Positive control: a clean vault records the id.
    assert rt.memory_used(["m-pub"], "sess-i5", app="alpha") == {"ok": True}
    assert [s.memory_ids for s in sink.signals] == [("m-pub",)]

    repo.pending_path.write_text('{"operation": "update"}', encoding="utf-8")
    sink.signals.clear()
    assert rt.memory_used(["m-pub"], "sess-i5", app="alpha") == {"ok": True}
    assert sink.signals == []

    # Recovery is outside memory_used: once the marker is gone, ids count again.
    repo.pending_path.unlink()
    assert rt.memory_used(["m-pub"], "sess-i5", app="alpha") == {"ok": True}
    assert [s.memory_ids for s in sink.signals] == [("m-pub",)]


def test_i5_pending_check_matches_v080_repository_get(tmp_path: Path) -> None:
    """Same verdict as the v0.8.0 path: ``Repository.get`` refuses the pending vault."""

    repo = _vault(tmp_path)
    repo.pending_path.write_text("{}", encoding="utf-8")
    with pytest.raises(Exception, match="pending transaction"):
        Repository(repo.root).get("m-pub")
