"""0.8.1 step 13 I4: Fleet recall applies since to local progress events."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway


def _recall(root: Path, since: str | None) -> dict[str, Any]:
    gateway = Gateway(root, app="codex", clearance="public", fleet_compat=True)
    responses: list[dict[str, Any]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    arguments: dict[str, Any] = {"query": "Spectrograph", "intent": "progress", "limit": 10}
    if since is not None:
        arguments["since"] = since
    gateway.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "recall", "arguments": arguments},
    })
    result = responses.pop()["result"]
    assert not result.get("isError"), result
    return dict(json.loads(result["content"][0]["text"]))


def test_local_progress_events_honor_since(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "off"}}
    repo.configure(config)
    for name, moment in (
        ("old", datetime(2025, 2, 1, tzinfo=UTC)),
        ("new", datetime(2026, 2, 1, tzinfo=UTC)),
    ):
        writer = Repository(vault, clock=lambda when=moment: when)
        for kind in ("memory", "event"):
            identifier = f"{kind}-{name}"
            tags = [f"fleet_path:feedback-change-event-{identifier}.md"] if kind == "event" else []
            writer.add(
                f"Calibration {kind}", "Spectrograph", tags=tags,
                memory_id=identifier, privacy="public",
            )
    MemoryIndex(repo.index_path).rebuild(repo)
    expected = {
        None: ({"memory-old", "memory-new"}, {"event-old", "event-new"}),
        "2026-01-01T00:00:00Z": ({"memory-new"}, {"event-new"}),
        "2027-01-01T00:00:00Z": (set(), set()),
    }
    for since, (memories, events) in expected.items():
        page = _recall(repo.root, since)
        assert page.get("degraded") in (None, {}, False, [])
        got_memories = {
            row["id"] for row in page["results"] if row.get("source") == "memory"
        }
        got_events = {row["id"] for row in page.get("events") or []}
        assert got_memories == memories, (since, got_memories)
        assert got_events == events, (since, got_events, page.get("events"))


def test_since_is_applied_before_the_five_event_cut(tmp_path: Path) -> None:
    """Older events must not fill the candidate page and hide a later match."""

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "off"}}
    repo.configure(config)
    old = datetime(2024, 6, 1, tzinfo=UTC)
    new = datetime(2026, 6, 1, tzinfo=UTC)
    for index in range(6):
        writer = Repository(vault, clock=lambda when=old: when)
        identifier = f"event-a{index:02d}"
        writer.add(
            "Spectrograph Spectrograph Spectrograph",
            "Spectrograph calibration log",
            tags=[f"fleet_path:feedback-change-event-{identifier}.md"],
            memory_id=identifier, privacy="public",
        )
    writer = Repository(vault, clock=lambda when=new: when)
    writer.add(
        "Weekly note",
        "A long unrelated note that mentions Spectrograph once at the end.",
        tags=["fleet_path:feedback-change-event-event-z.md"],
        memory_id="event-z", privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    page = _recall(repo.root, "2026-01-01T00:00:00Z")
    assert page.get("degraded") in (None, {}, False, [])
    assert {row["id"] for row in page.get("events") or []} == {"event-z"}
