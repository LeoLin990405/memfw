"""0.8.3-a fix round 1, M-b (g5f audit F-2): recall's withheld bucket obeys the switch.

A Fleet ``recall`` hit whose live file Fleet's strict parse refuses (here a
YAML anchor in the frontmatter; the native index accepts it) is withheld. With
``privacy.missing_default_unified`` on (default) slice A counts it as
``privacy`` when the clearance does not admit the recovered level. With the
switch written ``false`` the v0.8.2 reading must come back: the hit is counted
as ``other``, the way Fleet ``memory_search`` already gates the same branch on
the switch.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.privacy import REMOTE_CLEARANCE
from memfw.runtime.runtime import build_runtime

TOKEN = "SYNTH_FIX1_MB_ANCHOR_TOKEN"
_LOCAL_FULL = frozenset({"public", "shared", "local-private"})


def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str | None) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add("Anchor row", f"synthetic body {TOKEN}", memory_id="m-anchor", privacy="public")
    path = repo.memories_dir / "m-anchor.md"
    text = path.read_text(encoding="utf-8")
    assert text.count("\nsource: manual\n") == 1
    # A YAML anchor: the native parser reads it, Fleet's strict row parse refuses it.
    path.write_text(text.replace("\nsource: manual\n", "\nsource: &src manual\n"), encoding="utf-8")
    build_runtime(vault).ensure_index(repo)
    config = "mcp:\n  fleet_compat: true\n"
    if switch is not None:
        config += f"privacy:\n  missing_default_unified: {switch}\n"
    repo.config_path.write_text(config, encoding="utf-8")
    return vault


def _recall_withheld(vault: Path, clearance: frozenset[str]) -> dict[str, Any]:
    gateway = Gateway(vault, clearance=clearance)
    recall = gateway._tool_handler("recall", started_mono=time.monotonic())
    assert recall is not None
    result = recall({"query": TOKEN, "limit": 20})
    assert "m-anchor" not in {row.get("id") for row in result["results"]}
    return dict(result["output_meta"]["withheld"])


@pytest.mark.parametrize("literal", ["false", "no", "off"])
def test_switch_off_counts_a_strictly_refused_hit_as_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    vault = _vault(tmp_path, monkeypatch, literal)

    withheld = _recall_withheld(vault, REMOTE_CLEARANCE)

    assert withheld == {"privacy": 0, "tenant": 0, "retired": 0, "other": 1}


@pytest.mark.parametrize("switch", [None, "true"])
def test_switch_on_keeps_the_privacy_bucket_for_an_unadmitted_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str | None
) -> None:
    """Guard: the slice A reading stays with the switch on (missing key or true)."""

    vault = _vault(tmp_path, monkeypatch, switch)

    assert _recall_withheld(vault, REMOTE_CLEARANCE) == {
        "privacy": 1,
        "tenant": 0,
        "retired": 0,
        "other": 0,
    }
    assert _recall_withheld(vault, _LOCAL_FULL) == {
        "privacy": 0,
        "tenant": 0,
        "retired": 0,
        "other": 1,
    }
