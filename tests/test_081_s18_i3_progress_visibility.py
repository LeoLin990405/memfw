"""0.8.1 step 18 I3: invisible events must not fill a progress page.

A public caller asks for progress since a cutoff, with limit=2. That builds a
20-row middle page after the since prefilter. Stronger local-private events
inside the same window must not take those rows ahead of a weaker public event.
"""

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


def test_private_events_do_not_fill_the_public_progress_page(tmp_path: Path) -> None:
    """24 stronger local-private events must leave a slot for one weaker public event.

    limit=2 keeps 20 rows before projection. All 25 events are inside the since
    window, so a since-only prefilter returns no public event. limit=25 keeps 50
    rows and can already see the public event; it stays in the same test so the
    page size is the variable that matters.
    """

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "off"}}
    repo.configure(config)
    when = datetime(2026, 6, 1, tzinfo=UTC)
    for index in range(24):
        writer = Repository(vault, clock=lambda moment=when: moment)
        identifier = f"priv-{index:02d}"
        writer.add(
            "Spectrograph Spectrograph Spectrograph", "Spectrograph log",
            tags=[f"fleet_path:feedback-change-event-{identifier}.md"],
            memory_id=identifier, privacy="local-private",
        )
    writer = Repository(vault, clock=lambda moment=when: moment)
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
