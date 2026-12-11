"""Second-phase status fields from a synthetic vault and worker state."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.conversations.backends import ExtractiveBackend
from memfw.conversations.worker import WorkState
from memfw.core.models import Event, EventKind
from memfw.core.repository import Repository
from memfw.meta import SourceContext, list_batch_candidates, stage_write
from memfw.notes.index import NotesIndex
from tests._status_budget import ROOMY_BUDGET

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolated_user_dirs(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the worker state default (``~/.local/share/memfw``) off the real home.

    Without it the conversations and cost segments open the operator's real
    worker database, which ``tests/real_home_guard.py`` (0.8.1) refuses. The
    home sits outside ``tmp_path``, which some tests use as the vault itself.
    """

    home = tmp_path_factory.mktemp("isolated-home")
    monkeypatch.setenv("HOME", str(home))
    for key in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault", clock=lambda: NOW)
    repo.init()
    return repo


def _overview(repository: Repository, *options: str) -> dict[str, Any]:
    result = CliRunner().invoke(app, [
        "--now", NOW.isoformat(), "status", "--full", "--json", *ROOMY_BUDGET,
        "--root", str(repository.root), *options,
    ])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["generated_at"] == NOW.isoformat()
    return payload["segments"]


def test_memory_event_window_and_unresolved_conflicts(
    repository: Repository, monkeypatch: pytest.MonkeyPatch,
) -> None:
    left = repository.add("Left", "Synthetic claim one.")
    right = repository.add("Right", "Synthetic claim two.")
    repository.update(left.id, title="Revised left")
    question = {"question": "Which claim is current?", "conflicts": [left.id, right.id]}
    repository.add("Open", "", memory_type="open-question", open_question=question)
    resolved = repository.add("Resolved", "", memory_type="open-question", open_question=question)
    repository.resolve_open_question(resolved.id, right.id)

    initial, *events = repository.events()
    synthetic = [
        initial.model_copy(update={"timestamp": NOW - timedelta(days=7)}),
        initial.model_copy(update={"timestamp": NOW - timedelta(days=7, microseconds=1)}),
        initial.model_copy(update={"timestamp": NOW + timedelta(microseconds=1)}),
        *events,
    ]
    for days_ago, lifecycle in ((2, "retired"), (1, "retired"), (0, "active"), (0, "retired")):
        synthetic.append(Event(
            event_id=f"sample-{len(synthetic)}", kind=EventKind.UPDATE, memory_id=left.id,
            timestamp=NOW - timedelta(days=days_ago), actor="human", event_hash="a" * 64,
            details={"lifecycle": lifecycle},
        ))
    monkeypatch.setattr(Repository, "events", lambda _repo: synthetic)
    data = _overview(repository)["memories"]["data"]
    assert data["changed_7d"] == {"added": 4, "updated": 6, "retired": 2}
    assert data["conflicts_open"] == 1


def test_retirement_count_survives_log_compaction(repository: Repository) -> None:
    document = repository.add("Example", "Synthetic memory.")
    repository._append_event(
        EventKind.UPDATE, document.id, actor="human", details={"lifecycle": "retired"},
    )
    repository.add("Other", "Keeps the retirement outside the live log tail.")
    before = _overview(repository)["memories"]["data"]["changed_7d"]
    assert before == {"added": 2, "updated": 1, "retired": 1}
    repository.compact_log(keep_recent=1)
    assert _overview(repository)["memories"]["data"]["changed_7d"] == before


def test_notes_index_fields_use_vault_database_and_count_unembedded_sections(
    repository: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    (cwd / ".memfw-notes.sqlite").write_text("unrelated synthetic file", encoding="utf-8")
    monkeypatch.chdir(cwd)
    root = tmp_path / "notes"
    root.mkdir()
    (root / "notes.md").write_text("# Title\n\nExample note.\n", encoding="utf-8")
    path = repository.root / ".memfw-notes.sqlite"
    NotesIndex(path).index(root)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE section_vectors(section_id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO section_vectors VALUES (999)")
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    data = _overview(repository)["notes"]["data"]
    assert data["index"] == {
        "notes": 1,
        "sections": data["sections"],
        "last_indexed_at": NOW.isoformat(),
        "pending_embeddings": data["sections"],
    }
    assert data["sections"] >= 1
    assert data["vectors"] == 1


def test_candidates_match_default_review_list_and_floor_age(repository: Repository) -> None:
    for name, age in (("pending", 10.75), ("expired", 31), ("new", 1)):
        staged = stage_write(
            repository.root,
            {"entry_path": "remember", "title": name, "content": f"# {name}\n\nSynthetic note."},
            context=SourceContext(source_app="claude"),
            now=NOW - timedelta(days=age),
        )
        assert staged.staged
        if name == "pending":
            candidate = repository.root / staged.staged_path
            candidate.write_text(
                candidate.read_text(encoding="utf-8").replace("+00:00", ""),
                encoding="utf-8",
            )
    records = list_batch_candidates(repository.root, now=NOW)
    assert len(records) == 2
    data = _overview(repository)["candidates"]["data"]
    assert data["pending_count"] == len(records)
    assert data["oldest_age_days"] == 10


def _work(repository: Repository) -> WorkState:
    path = repository.root.parent / "worker.sqlite"
    with repository.config_path.open("a", encoding="utf-8") as config:
        config.write(f"\nconversation_worker:\n  state_path: {path}\n")
    return WorkState(path)


def _run(connection: sqlite3.Connection, run_id: str, stamp: datetime, **report: Any) -> None:
    finish = stamp + timedelta(minutes=1)
    connection.execute(
        "INSERT INTO runs (run_id, started_at, finished_at, status, report) VALUES (?, ?, ?, ?, ?)",
        (
            run_id, stamp.isoformat(), finish.isoformat(), report.get("status", "ok"),
            json.dumps(report),
        ),
    )


def test_backend_health_uses_report_window_and_all_historical_failed_jobs(
    repository: Repository,
) -> None:
    work = _work(repository)
    recent = NOW - timedelta(minutes=2)
    with work.open() as connection:
        _run(connection, "r3", recent, backend="extractive", jobs={"session_summary:done": 3})
        _run(connection, "r2", recent - timedelta(hours=1), backend="deepseek:deepseek-flash",
             jobs={"chunk_summary:done": 7}, errors={"truncated": 3, "backend_budget": 1})
        _run(connection, "r1", recent - timedelta(days=10), backend="deepseek:deepseek-flash",
             jobs={"session_summary:done": 99})
        connection.executemany(
            "INSERT INTO jobs (job_id, kind, app, session_id, fingerprint, chunk_start, chunk_end,"
            " status, created_at, updated_at, tried_run)"
            " VALUES (?, 'chunk_summary', '', '', '', 0, 0, ?, '', '', ?)",
            [("a", "failed", "r1"), ("b", "pending", ""), ("c", "running", "r3")],
        )
    data = _overview(repository, "--runs", "2")["conversations"]["data"]
    assert data["backends"] == [
        {
            "id": "deepseek:deepseek-flash", "queue": {"pending": 0, "running": 0, "failed": 1},
            "runs": {"n": 1, "done": 7, "issues": 3, "success_rate": 0.7},
            "last_run": {
                "finished_at": (recent - timedelta(minutes=59)).isoformat(), "state": "ok",
            },
        },
        {
            "id": "extractive", "queue": {"pending": 1, "running": 1, "failed": 0},
            "runs": {"n": 1, "done": 3, "issues": 0, "success_rate": 1.0},
            "last_run": {"finished_at": (recent + timedelta(minutes=1)).isoformat(), "state": "ok"},
        },
    ]
    assert data["bad_output_share"] == 0.2308
    assert data["summary_failed"] == 1


def test_cost_backend_totals_are_utc_and_ids_are_redacted(repository: Repository) -> None:
    work = _work(repository)
    utc_midnight = NOW.replace(hour=0)
    first = {"tokens_in": 0, "tokens_out": 23, "cost_usd": 0.1}
    second = {"tokens_in": 100, "tokens_out": 4, "cost_usd": 0.2}
    hosts = (
        "synthetic-private-id.example.test",
        "synthetic-trailing-dot.example.test.",
        "192.0.2.33:9443",
        "[2001:db8::33]:9443",
        "deepseek:2001:db8::5",
        "deepseek:[2001:db8::5]:9443",
        "deepseek:synthetic-node.xn--p1ai",
    )
    path = "/synthetic/private/status-backend"
    key = "_".join(("ghp", "A7" * 18))
    with work.open() as connection:
        _run(connection, "r1", utc_midnight.astimezone(timezone(timedelta(hours=-3))),
             backend="deepseek:deepseek-flash", backend_usage=first)
        _run(connection, "r2", utc_midnight - timedelta(seconds=1),
             backend="deepseek:deepseek-flash", backend_usage=second)
        _run(connection, "r3", NOW - timedelta(days=7, seconds=1),
             backend="not-in-window", backend_usage=second)
        for index, host in enumerate(hosts):
            _run(
                connection, f"host-{index}", NOW - timedelta(hours=1), backend=host,
                backend_usage=second,
            )
        _run(connection, "r5", NOW - timedelta(hours=1), backend=path, backend_usage=second)
        _run(connection, "r6", NOW - timedelta(hours=1), backend=key, backend_usage=second)
        _run(connection, "r7", NOW - timedelta(hours=1), backend="legacy", tokens=7, cost_usd=1)
    segments = _overview(repository, "--runs", "1")
    data = segments["cost"]["data"]
    assert segments["cost"]["state"] == "ok"
    assert data["by_backend"]["deepseek:deepseek-flash"] == {
        "today": first,
        "last_7d": {"tokens_in": 100, "tokens_out": 27, "cost_usd": 0.3},
    }
    assert set(data["by_backend"]) == {"deepseek:deepseek-flash", "<root>", "<host>", "other"}
    for secret in (*hosts, path, key):
        assert secret not in json.dumps(segments)


def test_expected_backend_without_state_database_is_degraded(repository: Repository) -> None:
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8")
        + '\nconversations:\n  expect_backend: "deepseek:deepseek-flash"\n',
        encoding="utf-8",
    )
    runner = CliRunner()
    root_args = ["--root", str(repository.root)]
    old = runner.invoke(app, ["conversations", "status", *root_args])
    assert old.exit_code == 1
    assert json.loads(old.stdout)["degraded"] == "backend_not_in_use"
    result = runner.invoke(app, ["status", *root_args, "--full", "--json", *ROOMY_BUDGET])
    assert result.exit_code == 1
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["segments"]["conversations"]["reasons"] == ["backend_not_in_use"]
    assert payload["overall"] == {
        "state": "degraded", "reasons": ["conversations:backend_not_in_use"],
    }


def test_worker_records_factory_for_read_only_expect_backend(
    repository: Repository, monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _work(repository)
    backend = ModuleType("status_test_backend")

    class TestBackend(ExtractiveBackend):
        name = "synthetic-model"

    backend.factory = TestBackend
    monkeypatch.setitem(sys.modules, backend.__name__, backend)
    spec = "status_test_backend:factory"
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8")
        + f"\nconversations:\n  backend: {spec}\n  expect_backend: {spec}\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    root_args = ["--root", str(repository.root)]
    result = runner.invoke(app, [
        "conversations", "worker", *root_args, "--no-ingest",
        "--store", str(repository.root.parent / "unused-store.sqlite"),
    ])
    assert result.exit_code == 0, result.output
    assert "backend_spec" not in json.loads(result.stdout)
    with work.open() as connection:
        report = json.loads(connection.execute("SELECT report FROM runs").fetchone()[0])
        assert report["backend_spec"] == spec
        connection.execute(
            "INSERT INTO summaries (app, session_id, chunk_start, chunk_end, prompt_version,"
            " model, summary, created_at)"
            " VALUES ('sample', 'session', 0, 0, 'conv-v1', 'synthetic-model', '', ?)",
            (datetime.now(UTC).isoformat(),),
        )

    def forbidden() -> None:
        pytest.fail("overview constructed a backend factory")

    backend.factory = forbidden
    result = runner.invoke(app, ["status", *root_args, "--full", "--json", *ROOMY_BUDGET])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["segments"]["conversations"]["reasons"] == []
    assert spec not in result.stdout
