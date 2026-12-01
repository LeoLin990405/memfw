"""Hardening tests for conversation-backfill-v1 checkpoints, budgets, isolation, and CLI."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.conversations import backfill as backfill_module
from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import ExtractiveBackend, ModelReply, RefusedBackend
from memfw.conversations.backfill import BackfillOptions, run_backfill
from memfw.conversations.policy import SharePolicy
from memfw.conversations.store import SessionInfo, Turn
from memfw.conversations.worker import LOCK_NAME, RunReport, WorkState, run_lock
from memfw.ports.models import BackendBudgetExhausted
from tests.conversation_fixtures import isolated_home, make_vault, set_config, turn, write_store

_ = isolated_home  # fixture imported for autouse home isolation


class _CountingBackend:
    name = "counting-fake"
    local = True

    def __init__(self, *, fail_after: int | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_after = fail_after

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise BackendBudgetExhausted("budget spent")
        first_user = str(data.get("first_user") or "")
        self.calls.append((task, first_user))
        body = {
            "summary": f"summary for {first_user or 'session'}",
            "intent": "backfill test",
            "outcome": "success",
        }
        return ModelReply(json.dumps(body, ensure_ascii=False), tokens_in=12, tokens_out=8)


def _rows_for_sessions(
    specs: Sequence[tuple[str, str, str, str, str]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for agent, session_id, project, ts, text in specs:
        row0 = turn(agent, session_id, 0, "user", text, ts)
        row0["project"] = project
        row1 = turn(agent, session_id, 1, "assistant", f"reply {session_id}", ts)
        row1["project"] = project
        rows.extend([row0, row1])
    return rows


def test_checkpoint_persists_estimated_tokens_and_selection_hash_refuses_drift(
    tmp_path: Path,
) -> None:
    store = write_store(
        tmp_path / "data" / "conversations.sqlite",
        _rows_for_sessions(
            [
                ("claude", "s-1", "alpha", "2026-11-20T10:00:00Z", "alpha task one"),
                ("claude", "s-2", "beta", "2026-11-20T11:00:00Z", "beta task two"),
            ]
        ),
    )
    checkpoint = tmp_path / "checkpoint.json"
    state = WorkState(tmp_path / "data" / "work.sqlite")
    fixed_now = lambda: datetime(2026, 11, 22, 8, 0, tzinfo=UTC)  # noqa: E731

    result = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=ExtractiveBackend(),
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=1, max_batches=1, project="alpha", dry_run=False),
        now=fixed_now,
    )
    assert result["stopped"] == "done"
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert set(saved) >= {
        "selection_hash",
        "next_index",
        "session_count",
        "estimated_tokens",
        "estimated_usd",
        "daily_date",
        "daily_estimated_usd",
        "actual_tokens",
        "status",
    }
    assert saved["estimated_tokens"] > 0
    assert saved["next_index"] == 1
    assert saved["session_count"] == 1
    assert saved["daily_date"] == "2026-11-22"

    with pytest.raises(ValueError, match="selection changed"):
        run_backfill(
            SqliteStoreSource(store),
            state,
            backend=ExtractiveBackend(),
            checkpoint_path=checkpoint,
            options=BackfillOptions(batch_size=1, max_batches=1, project="beta", dry_run=False),
            now=fixed_now,
        )


def test_max_batches_gt_one_resumes_without_rerunning_finished_batches(tmp_path: Path) -> None:
    specs = [
        ("claude", f"s-{idx}", "proj", f"2026-11-20T0{idx}:00:00Z", f"prompt session {idx}")
        for idx in range(5)
    ]
    store = write_store(tmp_path / "data" / "conversations.sqlite", _rows_for_sessions(specs))
    checkpoint = tmp_path / "checkpoint.json"
    state = WorkState(tmp_path / "data" / "work.sqlite")
    backend = _CountingBackend()

    run1 = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=backend,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=1, max_batches=2, dry_run=False),
    )
    assert run1["batches_run"] == 2
    assert run1["next_index"] == 2
    assert run1["stopped"] == "max_batches"
    assert len(backend.calls) == 2

    run2 = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=backend,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=1, max_batches=2, dry_run=False),
    )
    assert run2["batches_run"] == 2
    assert run2["next_index"] == 4
    assert run2["stopped"] == "max_batches"
    assert len(backend.calls) == 4

    run3 = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=backend,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=1, max_batches=2, dry_run=False),
    )
    assert run3["batches_run"] == 1
    assert run3["next_index"] == 5
    assert run3["stopped"] == "done"
    assert len(backend.calls) == 5

    # Repeating after done does not re-run finished batches.
    run4 = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=backend,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=1, max_batches=2, dry_run=False),
    )
    assert run4["batches_run"] == 0
    assert run4["next_index"] == 5
    assert run4["stopped"] == "done"
    assert len(backend.calls) == 5


def test_early_worker_stop_never_advances_next_index_past_unfinished_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    specs = [
        ("claude", "s-2", "proj", "2026-11-20T03:00:00Z", "session two"),
        ("claude", "s-1", "proj", "2026-11-20T02:00:00Z", "session one"),
        ("claude", "s-0", "proj", "2026-11-20T01:00:00Z", "session zero"),
    ]
    store = write_store(tmp_path / "data" / "conversations.sqlite", _rows_for_sessions(specs))
    checkpoint = tmp_path / "checkpoint.json"
    state = WorkState(tmp_path / "data" / "work.sqlite")

    # Case 1: RefusedBackend stops immediately before completing any session.
    degraded = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=RefusedBackend("bad:spec", "no_key"),
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=2, max_batches=2, dry_run=False),
    )
    assert degraded["next_index"] == 0
    assert degraded["batches_run"] == 0
    assert degraded["stopped"] == "backend_refused"
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["next_index"] == 0

    # Case 2: Worker lock held stops immediately without advancing next_index.
    with run_lock(state.path.with_name(LOCK_NAME)) as held:
        assert held
        locked = run_backfill(
            SqliteStoreSource(store),
            state,
            backend=ExtractiveBackend(),
            checkpoint_path=checkpoint,
            options=BackfillOptions(batch_size=2, max_batches=1, dry_run=False),
        )
    assert locked["next_index"] == 0
    assert locked["batches_run"] == 0
    assert locked["stopped"] == "locked"

    # Case 3: Backend hits BackendBudgetExhausted on the first job of the batch.
    zero_budget = _CountingBackend(fail_after=0)
    stopped_first = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=zero_budget,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=2, max_batches=1, dry_run=False),
    )
    assert stopped_first["next_index"] == 0
    assert stopped_first["batches_run"] == 0
    assert stopped_first["stopped"] == "backend_budget"

    # Case 4: Batch size 2 finishes 1st session then stops on 2nd -> next_index advances by 1 only.
    partial_backend = _CountingBackend(fail_after=1)
    partial = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=partial_backend,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=2, max_batches=2, dry_run=False),
    )
    assert partial["next_index"] == 1
    assert partial["batches_run"] == 0
    assert partial["stopped"] == "backend_budget"
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert saved["next_index"] == 1
    assert saved["status"] == "backend_budget"

    # Resuming completes the remaining two sessions without re-running session 0.
    full_backend = _CountingBackend()
    resumed = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=full_backend,
        checkpoint_path=checkpoint,
        options=BackfillOptions(batch_size=2, max_batches=2, dry_run=False),
    )
    assert resumed["next_index"] == 3
    assert resumed["stopped"] == "done"
    assert len(full_backend.calls) == 2

    # Case 5: Fake worker returning stopped="max_tokens" leaves next_index unchanged.
    ckpt2 = tmp_path / "checkpoint2.json"

    class _EarlyStopWorker:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run(self) -> RunReport:
            return RunReport(stopped="max_tokens", tokens=50)

    monkeypatch.setattr(backfill_module, "ConversationWorker", _EarlyStopWorker)
    fake_res = run_backfill(
        SqliteStoreSource(store),
        WorkState(tmp_path / "data" / "work2.sqlite"),
        backend=ExtractiveBackend(),
        checkpoint_path=ckpt2,
        options=BackfillOptions(batch_size=2, max_batches=1, dry_run=False),
    )
    assert fake_res["next_index"] == 0
    assert fake_res["stopped"] == "max_tokens"


def test_batch_isolation_filters_before_reading_turns_and_paginates_without_cap(
    tmp_path: Path,
) -> None:
    # Part A: Verify unrelated pending jobs in state are untouched when running a filtered batch.
    store = write_store(
        tmp_path / "data" / "conversations.sqlite",
        _rows_for_sessions(
            [
                ("claude", "s-target", "target-proj", "2026-11-20T10:00:00Z", "target text"),
                ("codex", "s-other", "other-proj", "2026-11-20T11:00:00Z", "other text"),
            ]
        ),
    )
    state = WorkState(tmp_path / "data" / "work.sqlite")
    with state.open() as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, kind, app, session_id, fingerprint, chunk_start,"
            " chunk_end, status, attempts, error, created_at, updated_at, tried_run,"
            " prompt_version, session_ts)"
            " VALUES ('unrelated-pending', 'session_summary', 'codex', 's-other', 'fp',"
            " -1, 1, 'pending', 0, '', '', '', '', 'conv-v1', '')"
        )
    res = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=ExtractiveBackend(),
        checkpoint_path=tmp_path / "ckpt.json",
        options=BackfillOptions(
            batch_size=1, max_batches=1, project="target-proj", dry_run=False
        ),
    )
    assert res["session_count"] == 1
    assert res["stopped"] == "done"
    with state.open() as conn:
        unrelated_status = conn.execute(
            "SELECT status FROM jobs WHERE job_id = 'unrelated-pending'"
        ).fetchone()[0]
        target_done = conn.execute(
            "SELECT count(*) FROM jobs WHERE session_id = 's-target' AND status = 'done'"
        ).fetchone()[0]
    assert unrelated_status == "pending"
    assert target_done == 1

    # Part B: Verify multi-page pagination (>500 sessions & >500 turns) and filter-before-turns.
    class _PaginatedSpySource:
        def __init__(self) -> None:
            self.turns_requested_for: list[str] = []
            self.session_limits: list[int] = []
            self.turn_limits: list[int] = []
            self._sessions = [
                SessionInfo(
                    app="claude",
                    session_id=f"s-{idx:04d}",
                    turns=550 if idx == 0 else 1,
                    first_offset=0,
                    last_offset=549 if idx == 0 else 0,
                    updated_at="2026-11-20T10:00:00Z" if idx < 520 else "2026-11-10T10:00:00Z",
                    project="keep" if idx < 510 else "skip",
                )
                for idx in range(530)
            ]

        def available(self) -> bool:
            return True

        def sessions(
            self,
            *,
            apps: Sequence[str] | None = None,
            exclude: Sequence[str] = (),
            since: str | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> list[SessionInfo]:
            self.session_limits.append(limit)
            return self._sessions[offset : offset + limit]

        def session(self, app: str, session_id: str) -> SessionInfo | None:
            return next(
                (
                    item
                    for item in self._sessions
                    if item.app == app and item.session_id == session_id
                ),
                None,
            )

        def find_session(
            self, session_id: str, apps: Sequence[str] | None, exclude: Sequence[str] = ()
        ) -> list[SessionInfo]:
            return [item for item in self._sessions if item.session_id == session_id]

        def turns(
            self, app: str, session_id: str, *, start: int = 0, limit: int = 200
        ) -> list[Turn]:
            self.turns_requested_for.append(session_id)
            self.turn_limits.append(limit)
            total = 550 if session_id == "s-0000" else 1
            return [
                Turn(
                    app=app,
                    session_id=session_id,
                    offset=offset,
                    turn=offset,
                    role="user",
                    ts="2026-11-20T10:00:00Z",
                    text="abcd",
                )
                for offset in range(start, min(total, start + limit))
            ]

        def search(self, query: str, **kwargs: Any) -> list[Turn]:
            return []

    spy = _PaginatedSpySource()
    est = run_backfill(
        spy,
        options=BackfillOptions(
            project="keep", since="2026-11-15", until="2026-11-21", dry_run=True
        ),
    )
    assert est["session_count"] == 510
    assert est["turn_count"] == 550 + 509
    assert all(limit < 10_000 for limit in spy.session_limits)
    assert all(limit < 10_000 for limit in spy.turn_limits)
    assert all(int(sid.split("-")[1]) < 510 for sid in spy.turns_requested_for)


def test_utc_daily_cap_stops_and_resets_on_next_utc_day(tmp_path: Path) -> None:
    # Each session has 40 chars -> 10 tokens. At price=10_000/1M -> $0.10 per session.
    specs = [
        ("claude", f"s-{idx}", "proj", f"2026-11-20T0{idx}:00:00Z", "x" * 20)
        for idx in range(3)
    ]
    # Note: reply adds len("reply s-X") = 9 chars + 20 = 29 chars -> 8 tokens = $0.08/session.
    # Let's adjust text to exact 31 chars (+9 = 40 chars = 10 tokens -> $0.10/session).
    specs = [
        ("claude", f"s-{idx}", "proj", f"2026-11-20T0{idx}:00:00Z", "x" * 31)
        for idx in range(3)
    ]
    store = write_store(tmp_path / "data" / "conversations.sqlite", _rows_for_sessions(specs))
    checkpoint = tmp_path / "checkpoint.json"
    state = WorkState(tmp_path / "data" / "work.sqlite")

    day1_clock = lambda: datetime(2026, 11, 22, 23, 50, tzinfo=UTC)  # noqa: E731
    res_day1 = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=ExtractiveBackend(),
        checkpoint_path=checkpoint,
        options=BackfillOptions(
            batch_size=1,
            max_batches=5,
            daily_usd=0.25,
            price_per_million=10_000.0,
            dry_run=False,
        ),
        now=day1_clock,
    )
    # 2 sessions ($0.20) run; 3rd ($0.30 > $0.25) hits daily_cap.
    assert res_day1["batches_run"] == 2
    assert res_day1["next_index"] == 2
    assert res_day1["stopped"] == "daily_cap"
    assert res_day1["daily_date"] == "2026-11-22"
    assert res_day1["daily_estimated_usd"] == pytest.approx(0.20)
    # Full-corpus total estimate is $0.30, while checkpoint cumulative is $0.20.
    assert res_day1["estimated_usd"] == pytest.approx(0.30)
    ckpt1 = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert ckpt1["estimated_usd"] == pytest.approx(0.20)
    assert ckpt1["daily_estimated_usd"] == pytest.approx(0.20)
    assert ckpt1["estimated_tokens"] == 20

    # Same UTC day later: still blocked at daily_cap.
    same_day = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=ExtractiveBackend(),
        checkpoint_path=checkpoint,
        options=BackfillOptions(
            batch_size=1,
            max_batches=5,
            daily_usd=0.25,
            price_per_million=10_000.0,
            dry_run=False,
        ),
        now=lambda: datetime(2026, 11, 22, 23, 59, tzinfo=UTC),
    )
    assert same_day["batches_run"] == 0
    assert same_day["next_index"] == 2
    assert same_day["stopped"] == "daily_cap"

    # Next UTC day: daily spend resets to 0.0 and finishes session 2.
    next_day = run_backfill(
        SqliteStoreSource(store),
        state,
        backend=ExtractiveBackend(),
        checkpoint_path=checkpoint,
        options=BackfillOptions(
            batch_size=1,
            max_batches=5,
            daily_usd=0.25,
            price_per_million=10_000.0,
            dry_run=False,
        ),
        now=lambda: datetime(2026, 11, 23, 0, 1, tzinfo=UTC),
    )
    assert next_day["batches_run"] == 1
    assert next_day["next_index"] == 3
    assert next_day["stopped"] == "done"
    assert next_day["daily_date"] == "2026-11-23"
    assert next_day["daily_estimated_usd"] == pytest.approx(0.10)
    ckpt2 = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert ckpt2["estimated_usd"] == pytest.approx(0.30)
    assert ckpt2["daily_estimated_usd"] == pytest.approx(0.10)
    assert ckpt2["estimated_tokens"] == 30


def test_configured_share_policy_and_cli_dry_run_never_loads_backend_or_writes_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = make_vault(tmp_path / "vault")
    store_path = tmp_path / "data" / "conversations.sqlite"
    state_path = tmp_path / "data" / "work.sqlite"
    checkpoint_path = tmp_path / "backfill-checkpoint.json"
    set_config(
        vault,
        {
            "conversation_store": {"path": str(store_path)},
            "conversation_worker": {"state_path": str(state_path)},
            "conversation_share": {
                "enabled": False,
                "apps": {
                    "cursor": {"readable": False},
                    "stepfun": {"process": False},
                },
            },
            "conversation_optout": {"agents": ["private-app"]},
        },
    )
    write_store(
        store_path,
        _rows_for_sessions(
            [
                ("claude", "s-ok", "demo", "2026-11-20T10:00:00Z", "ALLOWED_SECRET_MARKER_TEXT"),
                ("cursor", "s-hidden", "demo", "2026-11-20T10:01:00Z", "cursor hidden"),
                ("stepfun", "s-noprocess", "demo", "2026-11-20T10:02:00Z", "stepfun ignored"),
                ("private-app", "s-optout", "demo", "2026-11-20T10:03:00Z", "opted out"),
            ]
        ),
    )

    from memfw.conversations import cli as conv_cli

    def _forbid_loader(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("gated_loader must not be invoked in dry-run mode")

    monkeypatch.setattr(conv_cli, "gated_loader", _forbid_loader)
    runner = CliRunner()
    dry = runner.invoke(
        cli_app,
        [
            "conversations",
            "backfill",
            "--root",
            str(vault),
            "--checkpoint",
            str(checkpoint_path),
            "--backend",
            "nonexistent:factory",
        ],
    )
    assert dry.exit_code == 0, dry.output
    assert "ALLOWED_SECRET_MARKER_TEXT" not in dry.output
    payload = json.loads(dry.output)
    assert payload["dry_run"] is True
    assert payload["session_count"] == 1
    assert not state_path.exists()
    assert not checkpoint_path.exists()

    # Now run with --apply using real extractive backend; policy must still exclude the 3 apps.
    monkeypatch.undo()
    applied = runner.invoke(
        cli_app,
        [
            "conversations",
            "backfill",
            "--root",
            str(vault),
            "--checkpoint",
            str(checkpoint_path),
            "--apply",
        ],
    )
    assert applied.exit_code == 0, applied.output
    applied_payload = json.loads(applied.output)
    assert applied_payload["dry_run"] is False
    assert applied_payload["session_count"] == 1
    assert applied_payload["stopped"] == "done"
    with sqlite3.connect(state_path) as conn:
        apps = [row[0] for row in conn.execute("SELECT app FROM jobs").fetchall()]
    assert apps == ["claude"]
    assert SharePolicy.from_config({"conversation_optout": {"agents": ["private-app"]}}).optout == {
        "private-app"
    }
