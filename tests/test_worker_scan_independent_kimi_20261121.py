"""Independent black-box acceptance tests for conversation-worker scan budgets.

Written from rev17 requirements using only public signatures, docstrings, CLI
help, and the public WorkState SQLite connection. All sessions are synthetic;
the backend is local extractive and no online data or network is used.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import ExtractiveBackend
from memfw.conversations.policy import SharePolicy
from memfw.conversations.store import SessionInfo
from memfw.conversations.worker import (
    Budgets,
    ConversationWorker,
    RunReport,
    WorkState,
    fingerprint,
)
from memfw.history.conversations import ConversationStore
from memfw.history.sources.base import (
    ConversationRecord,
    SessionLocator,
    StoreRoot,
)

NOW = datetime(2026, 11, 21, 23, 0, tzinfo=UTC)
OLD_TIME = "2026-11-20T08:00:00Z"
APP = "kimi"


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class SyntheticReader:
    """Public Reader protocol over in-memory synthetic records."""

    agent = APP

    def __init__(self, records: dict[str, list[ConversationRecord]]) -> None:
        self.records = records

    def sessions(self, root: Path):
        for key in sorted(self.records):
            first = self.records[key][0]
            yield SessionLocator(
                agent=APP,
                path=root / key,
                key=key,
                session_id=first.session_id,
                fingerprint=f"{len(self.records[key])}:{self.records[key][-1].timestamp}",
            )

    def read(self, locator: SessionLocator, *, after: int = -1):
        for record in self.records[locator.key]:
            if record.offset > after:
                yield record


class TimedSource:
    """Charge a deterministic fake cost for every session yielded by a scan."""

    def __init__(self, base: SqliteStoreSource, clock: FakeClock, scan_cost: float) -> None:
        self.base = base
        self.clock = clock
        self.scan_cost = scan_cost

    def sessions(self, **kwargs):
        infos = self.base.sessions(**kwargs)
        for _info in infos:
            self.clock.advance(self.scan_cost)
        return infos

    def __getattr__(self, name: str):
        return getattr(self.base, name)


def records_for(session_id: str, timestamp: str, *, extra_turn: bool = False):
    records = [
        ConversationRecord(
            agent=APP,
            session_id=session_id,
            offset=37,
            turn=1,
            role="user",
            text=f"合成任务 {session_id}：请总结 phase margin 实验的结论和 blocker。",
            timestamp=timestamp,
            cwd="/synthetic/memfw",
            project="scan-acceptance",
        )
    ]
    if extra_turn:
        records.append(
            ConversationRecord(
                agent=APP,
                session_id=session_id,
                offset=83,
                turn=2,
                role="assistant",
                text=f"补充 {session_id}：增加反馈电阻后，实验已经复核完成。",
                timestamp=timestamp,
                cwd="/synthetic/memfw",
                project="scan-acceptance",
            )
        )
    return records


def ingest_records(store_path: Path, records: dict[str, list[ConversationRecord]]) -> None:
    root = store_path.parent / "reader-root"
    root.mkdir(exist_ok=True)
    ConversationStore(store_path).ingest(SyntheticReader(records), [StoreRoot(root)], now=NOW)


def make_store(store_path: Path, count: int, *, prefix: str = "session") -> None:
    base = datetime(2026, 11, 10 if count > 1000 else 18, 8, 0, tzinfo=UTC)
    records = {}
    for index in range(count):
        timestamp = (base + timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        records[f"{prefix}-{index:05d}.jsonl"] = records_for(f"{prefix}-{index:05d}", timestamp)
    ingest_records(store_path, records)


def all_infos(source: SqliteStoreSource, expected: int) -> list[SessionInfo]:
    infos = source.sessions(limit=expected + 10, offset=0)
    assert len(infos) == expected
    return infos


def job_row(info: SessionInfo, status: str, index: int) -> tuple:
    return (
        f"synthetic-{status}-{index}",
        "session_summary",
        info.app,
        info.session_id,
        fingerprint(info),
        0,
        0,
        status,
        0,
        "",
        OLD_TIME,
        OLD_TIME,
        "",
        "conv-v1",
        info.updated_at,
    )


def seed_jobs(state: WorkState, infos: list[SessionInfo], status: str) -> None:
    rows = [job_row(info, status, index) for index, info in enumerate(infos)]
    with state.open() as connection:
        connection.executemany("insert into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        connection.executemany(
            "insert into session_state values(?,?,?,?)",
            [(info.app, info.session_id, fingerprint(info), OLD_TIME) for info in infos],
        )


def worker_for(
    source: SqliteStoreSource | TimedSource,
    state_path: Path,
    clock: FakeClock,
    budgets: Budgets,
) -> ConversationWorker:
    return ConversationWorker(
        source,
        WorkState(state_path),
        backend=ExtractiveBackend(),
        policy=SharePolicy(enabled=True),
        budgets=budgets,
        lock_path=state_path.with_suffix(".lock"),
        now=lambda: NOW,
        monotonic=clock,
    )


def done_count(report: RunReport) -> int:
    return report.jobs.get("session_summary:done", 0)


def database_done_count(state_path: Path, *, only_prefix: str | None = None) -> int:
    with WorkState(state_path).open() as connection:
        if only_prefix is None:
            return connection.execute(
                "select count(*) from jobs where kind='session_summary' and status='done'"
            ).fetchone()[0]
        return connection.execute(
            "select count(*) from jobs where kind='session_summary' and status='done'"
            " and session_id like ?",
            (f"{only_prefix}%",),
        ).fetchone()[0]


# W1 — queued work must run before a large scan -----------------------------


def test_w1_8000_done_sessions_and_50_pending_jobs_still_process_work(tmp_path: Path) -> None:
    store_path = tmp_path / "conversations.sqlite"
    state_path = tmp_path / "worker.sqlite"
    make_store(store_path, 8050)
    source = SqliteStoreSource(store_path)
    infos = all_infos(source, 8050)
    # Select old/new tasks by stable ids, not by the store's update ordering.
    old_infos = sorted(infos, key=lambda info: info.session_id)[:8000]
    old_ids = {info.session_id for info in old_infos}
    pending_infos = [info for info in infos if info.session_id not in old_ids]
    seed_jobs(WorkState(state_path), old_infos, "done")
    seed_jobs(WorkState(state_path), pending_infos, "pending")
    assert len(pending_infos) == 50

    clock = FakeClock()
    timed = TimedSource(source, clock, scan_cost=0.01)  # full scan: 80.5 fake seconds
    report = worker_for(
        timed,
        state_path,
        clock,
        Budgets(max_sessions=50, max_tokens=1_000_000, max_seconds=8.0, max_scan=10_000),
    ).run()

    assert done_count(report) >= 1
    assert database_done_count(state_path) > 8000
    assert any(name.endswith(":done") for name in report.jobs)


# W2 — bounded scans leave time and resume by cursor ------------------------


def test_w2_scan_leaves_worker_time_and_cursor_eventually_wraps(tmp_path: Path) -> None:
    store_path = tmp_path / "conversations.sqlite"
    state_path = tmp_path / "worker.sqlite"
    make_store(store_path, 45)
    source = SqliteStoreSource(store_path)
    infos = sorted(all_infos(source, 45), key=lambda info: info.session_id)
    seed_jobs(WorkState(state_path), infos[:43], "done")
    seed_jobs(WorkState(state_path), infos[43:], "pending")
    clock = FakeClock()
    timed = TimedSource(source, clock, scan_cost=0.1)  # full scan: 4.5 > 4.0 seconds
    reports = []
    for _ in range(24):
        report = worker_for(
            timed,
            state_path,
            clock,
            Budgets(max_sessions=2, max_tokens=100_000, max_seconds=4.0, max_scan=45),
        ).run()
        reports.append(report)
        assert report.stopped != "max_seconds"
        assert report.sessions_scanned * 0.1 < 4.0  # some time remains for queued work
        if report.scan_wrapped:
            break
    assert done_count(reports[0]) >= 1
    assert reports[-1].scan_wrapped
    assert any(report.scan_cursor_end != report.scan_cursor_start for report in reports)
    assert sum(report.sessions_scanned for report in reports) >= 45


# W3 — after a complete pass, only changed sessions are scanned -------------


def test_w3_second_pass_scans_only_three_changed_sessions(tmp_path: Path) -> None:
    store_path = tmp_path / "conversations.sqlite"
    state_path = tmp_path / "worker.sqlite"
    make_store(store_path, 120)
    source = SqliteStoreSource(store_path)
    clock = FakeClock()
    first = worker_for(
        source,
        state_path,
        clock,
        Budgets(max_sessions=120, max_tokens=1_000_000, max_seconds=1000, max_scan=1000),
    ).run()
    assert first.sessions_scanned == 120

    records = {}
    changed_ids = {f"session-{index:05d}" for index in (7, 61, 113)}
    for index in range(120):
        session_id = f"session-{index:05d}"
        timestamp = "2026-11-21T20:00:00Z" if session_id in changed_ids else OLD_TIME
        # Preserve unique old timestamps for unchanged sessions.
        if session_id not in changed_ids:
            timestamp = (
                (datetime(2026, 11, 18, 8, 0, tzinfo=UTC) + timedelta(minutes=index))
                .isoformat()
                .replace("+00:00", "Z")
            )
        records[f"{session_id}.jsonl"] = records_for(
            session_id, timestamp, extra_turn=session_id in changed_ids
        )
    ingest_records(store_path, records)

    second = worker_for(
        source,
        state_path,
        clock,
        Budgets(max_sessions=20, max_tokens=200_000, max_seconds=1000, max_scan=1000),
    ).run()
    assert second.sessions_scanned <= 100
    assert second.sessions_queued >= 3
    with WorkState(state_path).open() as connection:
        done_changed = connection.execute(
            "select count(distinct session_id) from jobs where status='done'"
            " and session_id in (?,?,?)",
            tuple(sorted(changed_ids)),
        ).fetchone()[0]
    assert done_changed == 3


# W4 — randomized updates and budgets eventually cover every session --------


def test_w4_randomized_scan_budgets_never_starve_changed_sessions(tmp_path: Path) -> None:
    rng = random.Random(20261121)
    store_path = tmp_path / "conversations.sqlite"
    state_path = tmp_path / "worker.sqlite"
    ids = [f"random-{index:03d}" for index in range(30)]
    rng.shuffle(ids)
    records = {}
    for position, session_id in enumerate(ids):
        timestamp = (
            (datetime(2026, 11, 17, 8, 0, tzinfo=UTC) + timedelta(minutes=position))
            .isoformat()
            .replace("+00:00", "Z")
        )
        records[f"{session_id}.jsonl"] = records_for(session_id, timestamp)
    ingest_records(store_path, records)
    source = SqliteStoreSource(store_path)
    clock = FakeClock()
    timed = TimedSource(source, clock, scan_cost=0.03)

    for _ in range(100):
        worker_for(
            timed,
            state_path,
            clock,
            Budgets(
                max_sessions=rng.randint(1, 5),
                max_tokens=100_000,
                max_seconds=rng.uniform(0.4, 1.5),
                max_scan=rng.randint(1, 7),
            ),
        ).run()
        with WorkState(state_path).open() as connection:
            covered = {
                row[0]
                for row in connection.execute(
                    "select distinct session_id from jobs where session_id like 'random-%'"
                )
            }
        if covered == set(ids):
            break
    assert covered == set(ids)


# W5 — starvation alert requires both zero output and pending work ----------


def seed_starved_runs(state_path: Path, *, pending: bool) -> None:
    state = WorkState(state_path)
    with state.open() as connection:
        for index in range(8):
            started = (NOW - timedelta(minutes=15 * (8 - index))).isoformat()
            connection.execute(
                "insert into runs values(?,?,?,?,?)",
                (
                    f"starved-{index}",
                    started,
                    started,
                    "ok",
                    json.dumps({"jobs": {"session_summary:done": 0}, "stopped": "max_seconds"}),
                ),
            )
        if pending:
            connection.execute(
                "insert into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "pending-starved",
                    "session_summary",
                    APP,
                    "pending-starved",
                    "synthetic-fingerprint",
                    0,
                    0,
                    "pending",
                    0,
                    "",
                    OLD_TIME,
                    OLD_TIME,
                    "",
                    "conv-v1",
                    OLD_TIME,
                ),
            )


def run_status(root: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("DEEPSEEK_API_KEY", None)
    return subprocess.run(
        [
            str(Path(sys.executable).with_name("memfw")),
            "conversations",
            "status",
            "--root",
            str(root),
            "--runs",
            "8",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.parametrize("pending", [True, False], ids=["pending", "backlog-empty"])
def test_w5_worker_starved_only_when_zero_done_and_pending(tmp_path: Path, pending: bool) -> None:
    state_path = tmp_path / "worker.sqlite"
    seed_starved_runs(state_path, pending=pending)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "vault.yaml").write_text(
        yaml.safe_dump({"conversation_worker": {"state_path": str(state_path)}}),
        encoding="utf-8",
    )
    completed = run_status(vault)
    output = completed.stdout + completed.stderr
    if pending:
        assert completed.returncode != 0
        assert "worker_starved" in output
    else:
        assert completed.returncode == 0, output
        assert "worker_starved" not in output


# W6 — max_scan is a hard per-run ceiling -----------------------------------


def test_w6_max_scan_limits_sessions_scanned(tmp_path: Path) -> None:
    store_path = tmp_path / "conversations.sqlite"
    state_path = tmp_path / "worker.sqlite"
    make_store(store_path, 20)
    source = SqliteStoreSource(store_path)
    report = worker_for(
        source,
        state_path,
        FakeClock(),
        Budgets(max_sessions=20, max_tokens=100_000, max_seconds=1000, max_scan=5),
    ).run()
    assert report.sessions_scanned <= 5


# W7 — small-store behavior remains unchanged --------------------------------


def test_w7_small_store_processes_normally(tmp_path: Path) -> None:
    store_path = tmp_path / "conversations.sqlite"
    state_path = tmp_path / "worker.sqlite"
    make_store(store_path, 3)
    source = SqliteStoreSource(store_path)
    report = worker_for(
        source,
        state_path,
        FakeClock(),
        Budgets(max_sessions=3, max_tokens=100_000, max_seconds=1000, max_scan=100),
    ).run()
    assert report.status == "ok"
    assert report.sessions_scanned == 3
    assert done_count(report) == 3
    assert report.stopped == ""
    assert database_done_count(state_path) == 3
