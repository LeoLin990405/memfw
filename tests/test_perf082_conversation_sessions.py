"""improve-memory-retrieval-perf (0.8.2), conversations: summary table, list timeout, recall cutoff.

Developer tests (the acceptance suite is written by a separate tester). Synthetic
stores only: fake agents, ``/synthetic`` paths, generated words; ``HOME`` is a
temp dir. Timestamps mix UTC-Z with ragged fractions and ``+08:00`` offsets, so
the stored text order and the ``memfw_ts_key`` order differ.
"""

from __future__ import annotations

import json
import random
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import memfw.conversations.adapter as adapter
from memfw.cli import app as cli_app
from memfw.conversations.adapter import SqliteStoreSource, StoreDeadline
from memfw.conversations.share import LIST_TIMEOUT, _page, list_timeout_ms
from memfw.conversations.store import ConversationError
from memfw.history import conversation_sessions
from memfw.history.conversations import ConversationStore, OptOut
from memfw.history.sources.base import StoreRoot
from memfw.history.sources.claude import READER as CLAUDE
from tests.conversation_fixtures import make_vault


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


RUNNER = CliRunner()
AGENTS = [f"agent{i:02d}" for i in range(6)]
WORDS = "sqlite wal index cache recall session vault latency timeout rerank golden".split()


def _ts(rng: random.Random, base: int) -> str:
    day, rest = divmod(base, 86400)
    hour, rest = divmod(rest, 3600)
    minute, second = divmod(rest, 60)
    month, mday = 1 + day // 28 % 11, 1 + day % 28
    if rng.random() < 0.15:
        return f"2026-{month:02d}-{mday:02d}T{(hour + 8) % 24:02d}:{minute:02d}:{second:02d}+08:00"
    frac = rng.choice(["", f".{rng.randint(0, 9)}", f".{rng.randint(0, 999999):06d}"])
    return f"2026-{month:02d}-{mday:02d}T{hour:02d}:{minute:02d}:{second:02d}{frac}Z"


def _synthetic_store(db: Path, turns: int, seed: int = 3) -> Path:
    """A store through the store module's own DDL, filled with synthetic rows."""

    rng = random.Random(seed)
    store = ConversationStore(db)
    rows: list[tuple[Any, ...]] = []
    session = 0
    while len(rows) < turns:
        agent = rng.choice(AGENTS)
        sid = f"syn-{session:05d}"
        session += 1
        base = rng.randint(0, 300 * 86400)
        for offset in range(min(turns - len(rows), rng.randint(1, 40))):
            text = " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 12)))
            ts = "" if rng.random() < 0.01 else _ts(rng, base + offset * rng.randint(1, 600))
            rows.append(
                (
                    agent,
                    sid,
                    offset,
                    offset // 2,
                    "user" if offset % 2 == 0 else "assistant",
                    ts,
                    text,
                    "[]",
                    f"/synthetic/{agent}/{rng.randint(0, 2)}",
                    f"proj{rng.randint(0, 3)}",
                    "m",
                    rng.choice(["interactive", "worker"]),
                    0,
                    "1",
                    f"{agent}/{sid}",
                    f"d{offset}",
                    "",
                )
            )
    with closing(store._connect()) as connection:
        connection.executemany(
            "INSERT INTO conversation_turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows
        )
        connection.commit()
    return db


def _rebuild(db: Path) -> dict[str, int]:
    with closing(sqlite3.connect(db, isolation_level=None)) as connection:
        return conversation_sessions.rebuild(connection)


def _schema(db: Path) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(db)) as connection:
        return sorted(
            (str(row[0]), str(row[1] or ""))
            for row in connection.execute("SELECT name, sql FROM sqlite_master")
        )


def _meta(db: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db)) as connection:
        return {
            str(k): str(v)
            for k, v in connection.execute(
                "SELECT key, value FROM conversation_meta WHERE key LIKE 'sessions_%'"
            )
        }


def _grouped(db: Path, **kwargs: Any) -> list[Any]:
    """The baseline answer: force the grouping query even when a summary exists."""

    source = SqliteStoreSource(db)
    original = conversation_sessions.usable
    try:
        conversation_sessions.usable = lambda connection: False
        return source.sessions(**kwargs)
    finally:
        conversation_sessions.usable = original


COMBOS: list[dict[str, Any]] = []
_rng = random.Random(9)
for _ in range(60):
    combo: dict[str, Any] = {
        "limit": _rng.choice([1, 3, 7, 20, 50, 200]),
        "offset": _rng.choice([0, 0, 2, 11, 40]),
    }
    pick = _rng.random()
    if pick < 0.3:
        combo["apps"] = sorted(_rng.sample(AGENTS, _rng.randint(1, 3)))
    elif pick < 0.45:
        combo["exclude"] = sorted(_rng.sample(AGENTS, 2))
    if _rng.random() < 0.5:
        combo["since"] = _rng.choice(
            ["2026-03-01", "2026-06-15T12:00:00Z", "2026-07-30T23:59:59.5+08:00", "2026-10-20"]
        )
    COMBOS.append(combo)


def test_summary_answers_exactly_like_grouping_on_sixty_combos(tmp_path: Path) -> None:
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 4000)
    before = [_grouped(db, **combo) for combo in COMBOS]
    assert _rebuild(db)["sessions"] > 100
    with closing(sqlite3.connect(db)) as connection:
        assert conversation_sessions.state(connection) == "ok"
    source = SqliteStoreSource(db)
    after = [source.sessions(**combo) for combo in COMBOS]
    assert after == before
    assert any(len(page) > 1 for page in after)


def test_no_rebuild_means_no_new_schema_and_same_rows(tmp_path: Path) -> None:
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 600)
    schema = _schema(db)
    source = SqliteStoreSource(db)
    rows = source.sessions(limit=50)
    assert rows == _grouped(db, limit=50)
    assert _schema(db) == schema
    assert "conversation_sessions" not in {name for name, _ in schema}


def _claude_line(session: str, uuid: str, ts: str, text: str) -> str:
    return (
        json.dumps(
            {
                "sessionId": session,
                "uuid": uuid,
                "cwd": "/synthetic/demo",
                "timestamp": ts,
                "message": {"role": "user", "content": text},
            }
        )
        + "\n"
    )


class _Projects:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "projects"
        (self.root / "demo").mkdir(parents=True)
        self.db = tmp_path / "data" / "conversations.sqlite"
        self.count = 0

    def append(self, session: str, ts: str, text: str = "synthetic words") -> None:
        self.count += 1
        with (self.root / "demo" / f"{session}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(_claude_line(session, f"u{self.count}", ts, f"{text} {self.count}"))

    def ingest(self, optout: OptOut | None = None) -> dict[str, Any]:
        store = ConversationStore(self.db, optout=optout)
        return store.ingest(CLAUDE, [StoreRoot(self.root)]).as_dict()


def test_ingest_never_creates_the_summary(tmp_path: Path) -> None:
    projects = _Projects(tmp_path)
    for index in range(10):
        projects.append("s1", f"2026-02-01T10:{index:02d}:00Z")
    projects.ingest()
    assert "conversation_sessions" not in {name for name, _ in _schema(projects.db)}
    assert _meta(projects.db) == {}


def test_ingest_keeps_the_summary_current(tmp_path: Path) -> None:
    projects = _Projects(tmp_path)
    for index in range(4):
        projects.append("s1", f"2026-02-01T10:0{index}:00.5Z")
    projects.append("s2", "2026-02-02T09:00:00+08:00")
    projects.ingest()
    _rebuild(projects.db)
    assert SqliteStoreSource(projects.db).sessions(limit=50) == _grouped(projects.db, limit=50)

    for index in range(4):
        projects.append("s1", f"2026-02-01T11:0{index}:00Z")
    projects.append("s1", "2026-03-01T00:00:00.123456Z")  # later than everything
    projects.append("s3", "2026-02-15T08:00:00Z")
    projects.ingest()
    meta = _meta(projects.db)
    assert meta["sessions_write_gen"] == meta["sessions_synced_gen"]
    with closing(sqlite3.connect(projects.db)) as connection:
        assert conversation_sessions.state(connection) == "ok"
    listed = SqliteStoreSource(projects.db).sessions(limit=50)
    assert listed == _grouped(projects.db, limit=50)
    assert [item.session_id for item in listed][0] == "s1"
    assert {item.session_id for item in listed} == {"s1", "s2", "s3"}

    projects.ingest(OptOut(agents=frozenset({"claude"})))
    assert SqliteStoreSource(projects.db).sessions(limit=50) == []
    meta = _meta(projects.db)
    assert meta["sessions_write_gen"] == meta["sessions_synced_gen"]
    with closing(sqlite3.connect(projects.db)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM conversation_sessions").fetchone()[0] == 0


def test_stale_summary_falls_back_and_status_says_stale(tmp_path: Path) -> None:
    vault = make_vault(tmp_path / "vault")
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 800)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(
            "UPDATE conversation_meta SET value = '-1' WHERE key = 'sessions_synced_gen'"
        )
        # A wrong summary row: it must not be served while the table is stale.
        connection.execute("UPDATE conversation_sessions SET turns = 999999")
        connection.commit()
    assert SqliteStoreSource(db).sessions(limit=50) == _grouped(db, limit=50)
    result = RUNNER.invoke(
        cli_app,
        ["conversations", "sessions", "status", "--root", str(vault), "--store", str(db)],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["state"] == "stale"


def test_writer_without_sync_marks_stale_until_next_sync(tmp_path: Path) -> None:
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 500)
    _rebuild(db)
    with closing(sqlite3.connect(db)) as connection:  # an older writer: no sync
        connection.execute(
            "INSERT INTO conversation_turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "agent00",
                "syn-new",
                0,
                0,
                "user",
                "2026-12-01T00:00:00Z",
                "late",
                "[]",
                "/synthetic",
                "p",
                "m",
                "interactive",
                0,
                "1",
                "x",
                "d",
                "",
            ),
        )
        connection.commit()
        assert conversation_sessions.state(connection) == "stale"
    assert SqliteStoreSource(db).sessions(limit=5) == _grouped(db, limit=5)
    assert SqliteStoreSource(db).sessions(limit=1)[0].session_id == "syn-new"
    with closing(sqlite3.connect(db)) as connection:
        conversation_sessions.sync(connection)
        connection.commit()
        assert conversation_sessions.state(connection) == "ok"
    assert SqliteStoreSource(db).sessions(limit=50) == _grouped(db, limit=50)


def test_drop_restores_the_never_built_schema(tmp_path: Path) -> None:
    vault = make_vault(tmp_path / "vault")
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 300)
    schema = _schema(db)
    args = ["conversations", "sessions"]
    tail = ["--root", str(vault), "--store", str(db)]
    built = RUNNER.invoke(cli_app, [*args, "rebuild", *tail])
    assert built.exit_code == 0, built.output
    assert json.loads(built.output)["state"] == "ok"
    dropped = RUNNER.invoke(cli_app, [*args, "drop", *tail])
    assert dropped.exit_code == 0, dropped.output
    assert json.loads(dropped.output)["state"] == "absent"
    assert _schema(db) == schema
    assert _meta(db) == {}


def test_page_single_fetch_matches_batched_scan() -> None:
    rng = random.Random(4)
    for _ in range(400):
        total = rng.randint(0, 400)
        hidden = {index for index in range(total) if rng.random() < rng.random()}
        items = list(range(total))
        limit = rng.randint(1, 30)
        offset = rng.choice([0, 0, rng.randint(0, max(0, total))])
        calls: list[int] = []

        def fetch(
            count: int,
            position: int,
            items: list[int] = items,
            calls: list[int] = calls,
        ) -> list[int]:
            calls.append(count)
            return items[position : position + count]

        def keep(item: int, hidden: set[int] = hidden) -> bool:
            return item not in hidden

        batched = _page(fetch, keep, limit, offset)
        calls.clear()
        single = _page(fetch, keep, limit, offset, single_fetch=True)
        assert single == batched
        assert len(calls) == 1


def _share_vault(tmp_path: Path, db: Path, extra: dict[str, Any] | None = None) -> Path:
    config: dict[str, Any] = {
        "conversation_share": {"enabled": True},
        "conversation_store": {"path": str(db)},
    }
    config.update(extra or {})
    return make_vault(tmp_path / "vault", config)


def test_list_sessions_fetches_once_when_hidden_apps_fill_the_front(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.conversations.service import open_share

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 3000)
    vault = _share_vault(
        tmp_path,
        db,
        {
            "conversation_share": {
                "enabled": True,
                "apps": {"agent00": {"readable": False}},
            },
        },
    )
    calls: list[int] = []
    original = SqliteStoreSource.sessions

    def counted(self: SqliteStoreSource, **kwargs: Any) -> Any:
        calls.append(int(kwargs.get("limit", 0)))
        return original(self, **kwargs)

    monkeypatch.setattr(SqliteStoreSource, "sessions", counted)
    share = open_share(vault, "agent01")
    payload = share.list_sessions(limit=3)
    assert len(calls) <= 2
    assert all(item["app"] != "agent00" for item in payload["sessions"])
    calls.clear()
    # Nothing is archived: the keep filter drops every row, so the batched scan
    # used to fetch (and group the whole table) once per growing batch.
    assert share.list_sessions(limit=3, archived_only=True)["sessions"] == []
    assert len(calls) == 1


def test_list_timeout_config_values() -> None:
    assert list_timeout_ms({}) == 20_000
    assert list_timeout_ms({"runtime": {"conversations": {"list_timeout_ms": 1000}}}) == 1000
    assert list_timeout_ms({"runtime": {"conversations": {"list_timeout_ms": 999}}}) == 20_000
    assert list_timeout_ms({"runtime": {"conversations": {"list_timeout_ms": True}}}) == 20_000
    assert list_timeout_ms({"runtime": {"conversations": {"list_timeout_ms": 120_001}}}) == 20_000


def test_list_timeout_returns_fixed_code_and_releases_the_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.mcp.server import Gateway

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 3000)
    vault = _share_vault(tmp_path, db, {"runtime": {"conversations": {"list_timeout_ms": 1000}}})
    gateway = Gateway(vault, app="agent01", fleet_compat=True)
    handlers = gateway.handlers()
    real = time.monotonic
    reads: list[float] = []

    def jumping() -> float:
        # The first read sets the deadline; every later read is an hour on.
        reads.append(real())
        return reads[-1] + (3600.0 if len(reads) > 1 else 0.0)

    monkeypatch.setattr(adapter, "clock", jumping)
    with pytest.raises(ConversationError) as caught:
        handlers["conversation_list"]({"limit": 3})
    assert str(caught.value) == LIST_TIMEOUT
    with closing(sqlite3.connect(db, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")  # no reader still holds the file
        writer.rollback()
    monkeypatch.setattr(adapter, "clock", real)
    assert isinstance(handlers["memory_status"]({}), dict)
    assert handlers["conversation_list"]({"limit": 3})["sessions"]


def test_deadline_interrupts_a_running_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 4000)

    original = getattr(adapter, "ts_key")  # noqa: B009 - re-exported, patched below

    def slow_key(value: Any) -> Any:
        time.sleep(0.002)
        return original(value)

    monkeypatch.setattr(adapter, "ts_key", slow_key)
    source = SqliteStoreSource(db)
    source.deadline = adapter.clock() + 0.1
    started = time.monotonic()
    with pytest.raises(StoreDeadline):
        source.search("sqlite", limit=10)
    assert time.monotonic() - started < 2.0


def test_recall_abandoned_conversation_leg_stops_and_frees_its_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.mcp.server import Gateway

    db = _synthetic_store(tmp_path / "store" / "c.sqlite", 6000)
    vault = _share_vault(
        tmp_path,
        db,
        {
            "runtime": {"recall": {"provider_timeout_seconds": 0.2, "total_timeout_seconds": 1}},
        },
    )
    original = getattr(adapter, "ts_key")  # noqa: B009 - re-exported, patched below

    def slow_key(value: Any) -> Any:
        time.sleep(0.002)  # 6,000 rows: about 12 s without an interrupt
        return original(value)

    monkeypatch.setattr(adapter, "ts_key", slow_key)
    handler = Gateway(vault, app="agent01", fleet_compat=True).handlers()["recall"]

    def live() -> int:
        return sum(
            1
            for thread in threading.enumerate()
            if thread.name == "memfw-notes-gateway" and thread.is_alive()
        )

    before = live()
    for _ in range(3):
        result = handler({"query": "sqlite", "intent": "any", "limit": 5})
        assert (result.get("degraded") or {}).get("conversations") == (
            "source_timeout:conversations"
        )
    deadline = time.monotonic() + 1.0
    while live() > before and time.monotonic() < deadline:
        time.sleep(0.02)
    assert live() <= before


def test_copy_of_store_lists_identically_with_and_without_summary(tmp_path: Path) -> None:
    db = _synthetic_store(tmp_path / "store" / "a.sqlite", 2500, seed=8)
    copy = tmp_path / "store" / "b.sqlite"
    shutil.copy(db, copy)
    _rebuild(copy)
    plain, summary = SqliteStoreSource(db), SqliteStoreSource(copy)
    for combo in COMBOS:
        assert summary.sessions(**combo) == plain.sessions(**combo)
