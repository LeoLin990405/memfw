"""Regressions for microsecond ordering and the UTC logical clock limit."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from memfw.ports.working import order_nodes_for_context, order_nodes_for_writeback
from memfw.working.store import SqliteWorkingGraphStore, working_store_path


@pytest.fixture
def graph_at_clock_limit(tmp_path: Path) -> SqliteWorkingGraphStore:
    vault = tmp_path / "vault"
    vault.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    clock_limit = datetime.max.replace(tzinfo=UTC)
    moments = iter((clock_limit - timedelta(microseconds=1), clock_limit))
    store = SqliteWorkingGraphStore(
        working_store_path(vault, home=home),
        vault_root=vault,
        home=home,
        clock=lambda: next(moments, clock_limit),
    )
    for node_id in ("a", "z"):
        result = store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": node_id, "type": "finding", "text": node_id}],
        )
        assert result["results"] == [{"index": 0, "ok": True}]
    return store


@pytest.mark.parametrize("order", [order_nodes_for_context, order_nodes_for_writeback])
def test_working_order_preserves_far_future_microseconds(graph_at_clock_limit, order) -> None:
    nodes = graph_at_clock_limit.read(app="appx", session_ref="s1")["nodes"]
    assert [node["id"] for node in order(nodes)] == ["z", "a"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"op": "edit", "id": "z", "text": "changed"},
        {"op": "link", "id": "z", "parents": ["a"]},
        {"op": "remove", "id": "z"},
    ],
)
def test_working_rejects_only_the_op_that_cannot_advance_time(
    graph_at_clock_limit: SqliteWorkingGraphStore, mutation: dict[str, object]
) -> None:
    store = graph_at_clock_limit
    before = store.read(app="appx", session_ref="s1", include_removed=True)["nodes"]
    result = store.update(
        app="appx",
        session_ref="s1",
        ops=[mutation, {"op": "edit", "id": "a", "text": "changed"}],
    )
    assert result["results"] == [
        {"index": 0, "ok": False, "error": "timestamp_exhausted"},
        {"index": 1, "ok": True},
    ]
    earlier, latest = store.read(app="appx", session_ref="s1", include_removed=True)["nodes"]
    assert latest == before[1]
    assert earlier["text"] == "changed"
    assert earlier["created_at"] == before[0]["created_at"]
    assert earlier["updated_at"] == latest["updated_at"]
