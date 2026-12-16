"""Slice A r8 regressions for Fleet recall (I4) and Fleet stale-index summary (I6)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.privacy import REMOTE_CLEARANCE
from memfw.runtime.runtime import build_runtime


def test_r8_i4_fleet_recall_respects_unified_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I4: Fleet recall fast-path must bind unified switch like Fleet memory_search."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.configure({"mcp": {"fleet_compat": True}})

    variants = {
        "m-null": "privacy: null",
        "m-empty": 'privacy: ""',
        "m-blank": 'privacy: "   "',
        "m-num": "privacy: 123",
        "m-list": 'privacy: ["x"]',
        "m-bool": "privacy: true",
        "m-map": "privacy:\n  a: 1",
    }
    for mid, line in variants.items():
        repo.add(f"Title {mid}", f"SYNTH_I4_FLEET_TOKEN {mid}", memory_id=mid, privacy="public")
        path = repo.memories_dir / f"{mid}.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace("privacy: public", line, 1),
            encoding="utf-8",
        )

    rt = build_runtime(vault)
    rt.ensure_index(repo)

    gw = Gateway(vault, clearance=frozenset({"public", "shared", "local-private"}))
    search_fn = gw._tool_handler("memory_search", started_mono=0.0)
    recall_fn = gw._tool_handler("recall", started_mono=0.0)
    assert search_fn is not None and recall_fn is not None

    search_ids = {
        row["id"] for row in search_fn({"query": "SYNTH_I4_FLEET_TOKEN", "mode": "fts"})["results"]
    }
    recall_ids = {row["id"] for row in recall_fn({"query": "SYNTH_I4_FLEET_TOKEN"})["results"]}
    assert search_ids == set(variants.keys())
    assert recall_ids == search_ids

    # Invalid switch must raise config_error on Fleet recall too.
    repo.config_path.write_text(
        'mcp:\n  fleet_compat: true\nprivacy:\n  missing_default_unified: "false"\n',
        encoding="utf-8",
    )
    gw_bad = Gateway(vault, clearance=REMOTE_CLEARANCE)
    recall_bad = gw_bad._tool_handler("recall", started_mono=0.0)
    assert recall_bad is not None
    with pytest.raises(ValueError, match=r"^config_error$"):
        recall_bad({"query": "SYNTH_I4_FLEET_TOKEN"})


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_r8_i6_fleet_memory_search_stale_index_uses_live_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """I6: Fleet memory_search must not leak stale private summary or hit on old body only."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.configure({"mcp": {"fleet_compat": True}})

    alpha = "SYNTH_I6_PRIVATE_ALPHA_991"
    beta = "SYNTH_I6_PUBLIC_BETA_992"
    repo.add(
        "Stale Title",
        f"secret words {alpha} context onlyoldword",
        memory_id="st1",
        privacy="local-private",
    )
    # Rebuild index so index.sqlite3 carries body A while file later becomes body B.
    MemoryIndex(repo.index_path).rebuild(repo)
    repo.update("st1", privacy="public", body=f"redacted words {beta} livebody")

    gw = Gateway(vault, clearance=REMOTE_CLEARANCE)
    search_fn = gw._tool_handler("memory_search", started_mono=0.0)
    assert search_fn is not None

    # 1. Query matching only old body A must NOT return st1, and alpha must not appear.
    for old_q in (alpha, "secret", "onlyoldword"):
        res_old = search_fn({"query": old_q, "mode": mode})
        ids_old = [row["id"] for row in res_old["results"]]
        assert "st1" not in ids_old, (mode, old_q, res_old["results"])
        assert alpha not in json.dumps(res_old["results"])

    # 2. Query matching live body B returns st1 with live summary, no alpha.
    res_new = search_fn({"query": beta, "mode": mode})
    rows_new = [row for row in res_new["results"] if row["id"] == "st1"]
    assert len(rows_new) == 1, (mode, res_new)
    serialized = json.dumps(rows_new[0])
    assert alpha not in serialized
    assert "onlyoldword" not in serialized
    if "summary" in rows_new[0] and rows_new[0]["summary"] is not None:
        assert beta in rows_new[0]["summary"]
