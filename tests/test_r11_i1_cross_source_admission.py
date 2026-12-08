"""0.8.1 step 11 item 1: admit builtin FTS before the internal page is cut.

Ineligible rows sit in one source at a time. The eligible row must survive
both the small page and the larger page, in English and in mixed Chinese.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from tests.test_cursor_081_shadowlog_hold import ONLY_IDS
from tests.test_wire_fleet_notes_gateway import _call_tool

QUERIES = ("Calibrator policy", "迁移 Calibrator")
MATCH = "Calibrator 迁移 policy."
OTHER = "An unrelated public fixture."
SINCE = "2026-01-01T00:00:00Z"
RECENT = datetime(2026, 2, 1, tzinfo=UTC)
STALE = datetime(2025, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _meta(repo: Repository, statuses: dict[str, str]) -> None:
    meta = repo.root / "status" / "memory-meta-index.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text(
        json.dumps(
            {
                "items": [
                    {"path": f"{identifier}.md", "okf_status": status}
                    for identifier, status in statuses.items()
                ]
            }
        ),
        encoding="utf-8",
    )


def _arm(repo: Repository, ids: list[str]) -> None:
    config = repo.read_config()
    config["runtime"] = {
        "recall": {
            "adapter_mode": "on",
            "adapters": [
                {
                    "factory": ONLY_IDS,
                    "weight": 0.5,
                    "options": {"name": "sample", "ids": ids},
                }
            ],
        }
    }
    repo.configure(config)


def _add(repo: Repository, memory_id: str, body: str) -> None:
    repo.add(
        "Synthetic record",
        body,
        memory_id=memory_id,
        privacy="public",
        tags=[f"fleet_path:{memory_id}.md"],
    )


def _ids_of(payload: dict[str, Any]) -> list[str]:
    return [str(row["id"]) for row in payload["results"]]


def _pages(
    gateway: Gateway,
    tool: str,
    query: str,
    extra: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    for limit in (2, 25):
        payload, is_error = _call_tool(
            gateway,
            tool,
            {"query": query, "limit": limit, **extra},
            capsys=capsys,
        )
        assert not is_error, payload
        if tool == "memory_search":
            assert payload["degraded"] is False, payload
        else:
            assert "memory" not in payload["degraded"], payload
        found[limit] = _ids_of(payload)
    return found


def _expect(pages: dict[int, list[str]], eligible: str, blocked: str) -> None:
    for limit, ids in pages.items():
        assert eligible in ids, (limit, ids)
        assert not any(item.startswith(blocked) for item in ids), (limit, ids)


@pytest.mark.parametrize("n", (19, 20))
@pytest.mark.parametrize("query", QUERIES, ids=("english", "mixed"))
@pytest.mark.parametrize("placement", ("fts", "adapter"))
def test_status_filter_keeps_the_eligible_hit_on_both_pages(
    n: int,
    query: str,
    placement: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    blocked = [f"blocked-{index:02d}" for index in range(1, n + 1)]
    eligible = "adapter-hit" if placement == "fts" else "lexical-hit"
    for identifier in blocked:
        _add(repo, identifier, MATCH if placement == "fts" else OTHER)
    _add(repo, eligible, OTHER if placement == "fts" else MATCH)
    _meta(
        repo,
        {eligible: "confirmed", **{identifier: "deprecated" for identifier in blocked}},
    )
    _arm(repo, [eligible] if placement == "fts" else blocked)
    MemoryIndex(repo.index_path).rebuild(repo)
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    pages = _pages(
        gateway,
        "memory_search",
        query,
        {"mode": "two_stage", "status": "confirmed"},
        capsys,
    )
    _expect(pages, eligible, "blocked-")


@pytest.mark.parametrize("n", (19, 20))
@pytest.mark.parametrize("query", QUERIES, ids=("english", "mixed"))
@pytest.mark.parametrize("placement", ("fts", "adapter"))
def test_since_filter_keeps_the_eligible_hit_on_both_recall_pages(
    n: int,
    query: str,
    placement: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vault"
    recent = Repository(root, clock=lambda: RECENT)
    stale = Repository(root, clock=lambda: STALE)
    recent.init()
    blocked = [f"blocked-{index:02d}" for index in range(1, n + 1)]
    eligible = "adapter-hit" if placement == "fts" else "lexical-hit"
    _add(recent, eligible, OTHER if placement == "fts" else MATCH)
    for identifier in blocked:
        _add(stale, identifier, MATCH if placement == "fts" else OTHER)
    _arm(recent, [eligible] if placement == "fts" else blocked)
    MemoryIndex(recent.index_path).rebuild(recent)
    gateway = Gateway(root, app="codex", clearance="public", fleet_compat=True)
    pages = _pages(gateway, "recall", query, {"since": SINCE}, capsys)
    _expect(pages, eligible, "blocked-")
