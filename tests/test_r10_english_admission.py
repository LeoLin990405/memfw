"""Fleet semantic search admits adapter hits within its provider budget in every language."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from tests.test_cursor_081_shadowlog_hold import ONLY_IDS
from tests.test_wire_fleet_notes_gateway import _call_tool


@pytest.mark.parametrize(
    "query", ["Calibrator policy", "迁移 Calibrator"], ids=["english", "mixed"]
)
def test_two_stage_status_filter_precedes_page_limit(
    query: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path.resolve() / "vault")
    repo.init()
    deprecated = [f"deprecated-{index:02d}" for index in range(50)]
    for identifier in [*deprecated, "adapter-hit", "lexical-hit"]:
        body = "Calibrator 迁移 policy" if identifier == "lexical-hit" else "Standalone fixture"
        repo.add(
            "Synthetic record",
            body,
            memory_id=identifier,
            privacy="public",
            tags=[f"fleet_path:{identifier}.md"],
        )
    meta = repo.root / "status" / "memory-meta-index.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(
        json.dumps(
            {
                "items": [
                    {"path": f"{identifier}.md", "okf_status": status}
                    for status, ids in (
                        ("deprecated", deprecated),
                        ("confirmed", ["adapter-hit", "lexical-hit"]),
                    )
                    for identifier in ids
                ]
            }
        ),
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    config = repo.read_config()
    gateway = Gateway(repo.root, app="codex", fleet_compat=True, clearance="public")

    pages = {}
    for count in (19, 20, 48, 49, 50):
        config["runtime"] = {
            "recall": {
                "adapter_mode": "on",
                "adapters": [
                    {
                        "factory": ONLY_IDS,
                        "weight": 10.0,
                        "options": {"name": "sample", "ids": [*deprecated[:count], "adapter-hit"]},
                    }
                ],
            }
        }
        repo.configure(config)
        payload, error = _call_tool(
            gateway,
            "memory_search",
            {
                "query": query,
                "mode": "two_stage",
                "status": "confirmed",
                "limit": 2,
            },
            capsys=capsys,
        )
        assert not error and not payload["degraded"], payload
        pages[count] = [(row["id"], row.get("providers")) for row in payload["results"]]

    lexical = ("lexical-hit", ["fts"])
    combined = [("adapter-hit", ["sample"]), lexical]
    assert pages == {19: combined, 20: combined, 48: combined, 49: combined, 50: [lexical]}
