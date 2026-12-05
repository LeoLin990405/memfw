"""Opt-in graph and card lanes use their parent search's configuration."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import memfw.runtime.search as search_flow
from memfw.runtime import build_runtime
from tests.test_knowledge_links_kimi import (
    PUBLIC,
    _cited_vault,
    _search_with_stub,
    _two_stage_payload,
)


@pytest.mark.parametrize("lane", ["links", "cards"])
def test_knowledge_lane_finishes_with_accepted_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lane: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEMFW_KNOWLEDGE_" + lane.upper(), "1")
    repo = _cited_vault(tmp_path)
    repo.create_knowledge_card("fixture", "insight", "synthetic", ["m-public"])
    runtime = build_runtime(repo.root, clearance=PUBLIC, allowed_sources=("manual",))
    monkeypatch.setattr(search_flow, "_search_two_stage", lambda *a, **k: _two_stage_payload())
    baseline = _search_with_stub(runtime, repo)
    if lane == "links":
        assert baseline["notes"][0]["cited_by"] == ["m-document", "m-public"]
    else:
        assert [card["card_id"] for card in baseline["cards"]] == ["fixture"]

    def main_results(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["vault_yaml"].generation
        repo.config_path.write_bytes(b"\xff")
        return _two_stage_payload()

    monkeypatch.setattr(search_flow, "_search_two_stage", main_results)
    assert _search_with_stub(runtime, repo) == baseline
