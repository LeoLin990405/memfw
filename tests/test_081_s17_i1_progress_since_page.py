"""0.8.1 step 17 I1: since filters local progress events before the middle page."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway


def _recall(root: Path, since: str, limit: int) -> dict[str, Any]:
    gateway = Gateway(root, app="codex", clearance="public", fleet_compat=True)
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "recall", "arguments": {
            "query": "Spectrograph", "intent": "progress", "limit": limit, "since": since,
        }},
    })
    result = responses.pop()["result"]
    assert not result.get("isError"), result
    return dict(json.loads(result["content"][0]["text"]))


def test_since_filters_progress_events_before_the_middle_page(tmp_path: Path) -> None:
    """22 stronger old events must not hide one weaker event inside the since window.

    limit=2 builds a 20-row middle page and limit=25 builds a 50-row page.
    Both pages are taken after the same request's since filter, so each returns
    only the new event.
    """

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "off"}}
    repo.configure(config)
    old = datetime(2024, 6, 1, tzinfo=UTC)
    new = datetime(2026, 6, 1, tzinfo=UTC)
    for index in range(22):
        writer = Repository(vault, clock=lambda when=old: when)
        identifier = f"old-{index:02d}"
        writer.add(
            "Spectrograph Spectrograph Spectrograph", "Spectrograph log",
            tags=[f"fleet_path:feedback-change-event-{identifier}.md"],
            memory_id=identifier, privacy="public",
        )
    writer = Repository(vault, clock=lambda when=new: when)
    writer.add(
        "Weekly note", "A long unrelated note mentions Spectrograph once near its end.",
        tags=["fleet_path:feedback-change-event-new-weak.md"],
        memory_id="new-weak", privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    cutoff = "2026-01-01T00:00:00Z"
    for limit in (2, 25):
        page = _recall(repo.root, cutoff, limit)
        assert page.get("degraded") in (None, {}, False, [])
        assert {row["id"] for row in page.get("events") or []} == {"new-weak"}, limit
