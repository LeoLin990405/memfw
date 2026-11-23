"""Backfill-v1 estimation, batching, resume and caps (synthetic store only)."""

from __future__ import annotations

import json
from pathlib import Path

from test_conversations_v3_contract_kimi import LumenReader

from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import ExtractiveBackend
from memfw.conversations.backfill import BackfillOptions, run_backfill
from memfw.conversations.worker import WorkState
from memfw.history.conversations import ConversationStore
from memfw.history.sources.base import StoreRoot


def make_store(root: Path, count: int = 3) -> Path:
    reader = LumenReader()
    source_root = root / ".lumen" / "sessions"
    source_root.mkdir(parents=True)
    for index in range(count):
        records = [
            {
                "seq": 37,
                "turn": 1,
                "role": "user",
                "text": f"合成回填问题 {index}",
                "ts": "2026-11-20T08:00:00Z",
            },
            {
                "seq": 83,
                "turn": 2,
                "role": "assistant",
                "text": "合成回答",
                "ts": "2026-11-20T08:01:00Z",
            },
        ]
        (source_root / f"session-{index}.jsonl").write_text(
            json.dumps({"id": f"session-{index}"})
            + "\n"
            + "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
            encoding="utf-8",
        )
    store = root / "conversations.sqlite"
    ConversationStore(store).ingest(reader, [StoreRoot(source_root)])
    return store


def options(**changes) -> BackfillOptions:
    values = {"batch_size": 1, "max_batches": 1, "dry_run": True}
    values.update(changes)
    return BackfillOptions(**values)


def test_dry_run_estimates_without_side_effects(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    checkpoint = tmp_path / "checkpoint.json"
    state_path = tmp_path / "worker.sqlite"
    result = run_backfill(
        SqliteStoreSource(store),
        WorkState(state_path),
        backend=ExtractiveBackend(),
        checkpoint_path=checkpoint,
        options=options(),
    )
    assert result["session_count"] == 3
    assert result["turn_count"] == 6
    assert result["estimated_tokens"] > 0
    assert result["batches"] == 3
    assert not checkpoint.exists()
    assert not state_path.exists()


def test_apply_batches_and_resume_to_done(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    checkpoint = tmp_path / "checkpoint.json"
    state = WorkState(tmp_path / "worker.sqlite")
    results = []
    for _ in range(3):
        results.append(
            run_backfill(
                SqliteStoreSource(store),
                state,
                backend=ExtractiveBackend(),
                checkpoint_path=checkpoint,
                options=options(dry_run=False),
            )
        )
    assert [result["next_index"] for result in results] == [1, 2, 3]
    assert results[-1]["stopped"] == "done"
    with state.open() as connection:
        done = connection.execute(
            "select count(*) from jobs where kind='session_summary' and status='done'"
        ).fetchone()[0]
    assert done == 3
    assert json.loads(checkpoint.read_text())["status"] == "done"


def test_daily_cap_stops_before_next_batch(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    result = run_backfill(
        SqliteStoreSource(store),
        WorkState(tmp_path / "worker.sqlite"),
        backend=ExtractiveBackend(),
        checkpoint_path=tmp_path / "checkpoint.json",
        options=options(dry_run=False, daily_usd=0.000001, price_per_million=1000),
    )
    assert result["stopped"] == "daily_cap"
    assert result["batches_run"] == 0
    assert result["next_index"] == 0


def test_project_and_time_filters_apply_before_estimation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    matching = run_backfill(
        SqliteStoreSource(store),
        WorkState(tmp_path / "worker.sqlite"),
        backend=ExtractiveBackend(),
        checkpoint_path=tmp_path / "checkpoint.json",
        options=options(project="lumen-project", since="2026-11-20", until="2026-11-21"),
    )
    assert matching["session_count"] == 3
    missing = run_backfill(
        SqliteStoreSource(store),
        WorkState(tmp_path / "worker.sqlite"),
        backend=ExtractiveBackend(),
        checkpoint_path=tmp_path / "checkpoint.json",
        options=options(project="other-project"),
    )
    assert missing["session_count"] == 0
