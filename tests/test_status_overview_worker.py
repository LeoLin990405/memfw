from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from memfw.conversations import backends
from memfw.conversations.worker import RunReport, WorkState

CANARY = "-".join(("sk", "0123456789THISISAPRIVATEHOST.example"))


@pytest.fixture
def vault(tmp_path: Path) -> tuple[Path, WorkState]:
    root = tmp_path / "vault"
    root.mkdir()
    work = WorkState(tmp_path / "state" / f"{CANARY}.sqlite")
    (root / "vault.yaml").write_text(
        yaml.safe_dump({"conversation_worker": {"state_path": str(work.path)}}),
        encoding="utf-8",
    )
    return root, work


def _run(connection: sqlite3.Connection, run_id: str, stamp: datetime, report: dict) -> None:
    connection.execute(
        "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
        (
            run_id,
            stamp.isoformat(),
            stamp.isoformat(),
            report.get("status", "ok"),
            json.dumps(report),
        ),
    )


def _files(path: Path) -> dict[Path, tuple[bytes, int]]:
    return {
        file: (file.read_bytes(), file.stat().st_mtime_ns)
        for file in path.rglob("*")
        if file.is_file()
    }


def test_missing_and_corrupt_worker_state(vault: tuple[Path, WorkState]) -> None:
    from memfw.runtime.status_overview_worker import collect_conversations, collect_cost

    root, work = vault
    assert collect_conversations(root)["state"] == "absent"
    assert collect_cost(root)["state"] == "unknown"
    assert not work.path.parent.exists()
    work.path.parent.mkdir()
    work.path.write_text(CANARY, encoding="utf-8")
    for collect in (collect_conversations, collect_cost):
        assert collect(root) == {"state": "error", "reasons": ["corrupt"]}


def test_reports_output_rates_and_preserves_only_typed_metadata(
    vault: tuple[Path, WorkState],
) -> None:
    from memfw.runtime.status_overview_worker import collect_conversations

    root, work = vault
    stamp = datetime.now(UTC) - timedelta(minutes=1)
    with work.open() as connection:
        for index in range(21):
            payload = RunReport().as_dict()
            if index == 0:
                payload.update(
                    status="degraded",
                    errors={
                        "truncated": 3,
                        "bad_shape": True,
                        "bad_enum": -4,
                        f"backend_{CANARY}": 2,
                    },
                    jobs={"chunk_summary:done": 46, "session_summary:done": 51},
                    stopped="backend_refused",
                    backend=CANARY,
                )
            elif index == 20:
                payload["errors"] = {"not_json": 200}
            _run(
                connection,
                CANARY if index == 0 else str(index),
                stamp - timedelta(minutes=index),
                payload,
            )
        for index, version in enumerate(("conv-v1", "conv-v2", CANARY)):
            connection.execute(
                "INSERT INTO summaries (app, session_id, chunk_start, chunk_end, prompt_version,"
                " model, summary, created_at) VALUES (?, ?, 0, 0, ?, ?, ?, ?)",
                (CANARY, str(index), version, CANARY, CANARY, stamp.isoformat()),
            )
        for index, (kind, error) in enumerate(
            (("chunk_summary", "backend_refused"), (CANARY, CANARY))
        ):
            connection.execute(
                "INSERT INTO jobs (job_id, kind, app, session_id, fingerprint, chunk_start,"
                " chunk_end, status, error, created_at, updated_at)"
                " VALUES (?, ?, '', '', '', 0, 0, 'failed', ?, '', '')",
                (str(index), kind, error),
            )
        connection.execute(
            "INSERT INTO episodes VALUES ('e', '', '', '', '', '', 0, 0, '', ?, '', '')", (CANARY,)
        )

    before = _files(root.parent)
    result = collect_conversations(root)
    assert result["state"] == "ok"
    assert result["reasons"] == []
    assert result["last_run"] == {
        "started_at": stamp.isoformat(),
        "finished_at": stamp.isoformat(),
        "status": "degraded",
    }
    assert result["summaries_24h"] == {"conv-v1": 1, "conv-v2": 1}
    assert result["recent_runs"]["reasons"] == {"truncated": 3, "backend_refused": 1, "other": 2}
    assert result["issue_rates"]["truncated"] == {"count": 3, "share": 0.03}
    assert result["issue_rates"]["not_json"] == {"count": 0, "share": 0.0}
    assert result["bad_output_share"] == 0.03
    assert result["failed_jobs"] == {"chunk_summary": {"backend_refused": 1}, "other": {"other": 1}}
    assert result["jobs"] == {"chunk_summary:failed": 1, "other:failed": 1}
    assert result["episodes"] == {"other": 1}
    shorter = collect_conversations(root, runs=1)
    assert shorter["recent_runs"]["n"] == 1
    assert shorter["issue_rates"]["truncated"] == {"count": 3, "share": 0.03}
    longer = collect_conversations(root, runs=21)
    assert longer["issue_rates"]["not_json"]["count"] == 200
    assert CANARY not in json.dumps(result)
    assert _files(root.parent) == before


def test_cost_windows_use_only_recorded_typed_usage(vault: tuple[Path, WorkState]) -> None:
    from memfw.runtime.status_overview_worker import collect_cost

    root, work = vault
    now = datetime.now(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with work.open() as connection:
        for index, (stamp, report) in enumerate(
            (
                (today, RunReport(tokens=27).as_dict()),
                (today - timedelta(days=1), {"tokens": 19, "cost_usd": 0.2}),
                (today - timedelta(days=2), {
                    "backend_usage": {"tokens_in": 1, "tokens_out": 4, "cost_usd": 0.1},
                }),
                (today, {"tokens": True, "cost_usd": CANARY}),
                (today, {"tokens": -1, "cost_usd": -0.5}),
                (today, {
                    "backend_usage": {"tokens_in": 0, "tokens_out": 0, "cost_usd": float("inf")},
                }),
                (today - timedelta(days=8), {"tokens": 300, "cost_usd": 99}),
                (now + timedelta(days=1), {"tokens": 400, "cost_usd": 99}),
            )
        ):
            _run(connection, str(index), stamp, report)
    before = _files(root.parent)
    assert collect_cost(root) == {
        "state": "ok",
        "reasons": [],
        "utc_day": {"tokens": 0, "cost_usd": None},
        "last_7_days": {"tokens": 5, "cost_usd": 0.1},
        "by_backend": {
            "other": {
                "today": {"tokens_in": 0, "tokens_out": 0, "cost_usd": None},
                "last_7d": {"tokens_in": 1, "tokens_out": 4, "cost_usd": 0.1},
            },
        },
    }
    assert _files(root.parent) == before


def test_overview_never_loads_a_backend_factory(
    vault: tuple[Path, WorkState],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime.status_overview_worker import collect_conversations

    root, work = vault
    with work.open():
        pass
    config = root / "vault.yaml"
    current = yaml.safe_load(config.read_text(encoding="utf-8"))
    current["conversations"] = {"backend": f"{CANARY}:factory", "expect_backend": CANARY}
    config.write_text(yaml.safe_dump(current), encoding="utf-8")

    def unexpected_factory(*args: object, **kwargs: object) -> None:
        pytest.fail("status attempted to load a backend factory")

    monkeypatch.setattr(backends, "load_backend", unexpected_factory)
    result = collect_conversations(root)
    assert result["state"] == "degraded"
    assert result["reasons"] == ["backend_not_in_use"]
    assert result["issue_rates"]["truncated"] == {"count": 0, "share": 0.0}
    assert CANARY not in json.dumps(result)

    stamp = datetime.now(UTC) - timedelta(minutes=1)
    with work.open() as connection:
        _run(connection, "run-000000000000", stamp, RunReport(backend=CANARY).as_dict())
        connection.execute(
            "INSERT INTO summaries (app, session_id, chunk_start, chunk_end, prompt_version,"
            " model, summary, created_at) VALUES ('app', 'session', 0, 0, 'conv-v2', ?, '', ?)",
            (CANARY, stamp.isoformat()),
        )
    assert collect_conversations(root)["state"] == "ok"

    current["conversations"] = {"backend": "new:factory", "expect_backend": "new:factory"}
    config.write_text(yaml.safe_dump(current), encoding="utf-8")
    assert collect_conversations(root)["reasons"] == ["backend_not_in_use"]


def test_wal_mode_leaves_files_unchanged(vault: tuple[Path, WorkState]) -> None:
    from memfw.runtime.status_overview_worker import collect_conversations, collect_cost

    root, work = vault
    with work.open():
        pass
    with closing(sqlite3.connect(work.path)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = _files(root.parent)
    assert collect_conversations(root)["reasons"] == ["no_runs"]
    assert collect_cost(root)["state"] == "unknown"
    assert _files(root.parent) == before
    with closing(sqlite3.connect(work.path)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        _run(connection, "uncheckpointed", datetime.now(UTC), RunReport(tokens=7).as_dict())
        connection.commit()
        before = _files(root.parent)
        for collect in (collect_conversations, collect_cost):
            assert collect(root) == {"state": "degraded", "reasons": ["unreadable"]}
        assert _files(root.parent) == before
    assert collect_cost(root) == {
        "state": "unknown",
        "reasons": [],
        "utc_day": {"tokens": None, "cost_usd": None},
        "last_7_days": {"tokens": None, "cost_usd": None},
        "by_backend": {},
    }


GOOGLE_KEY = "AIza" + "SyA0123456789abcdefghijklmnopqrstu"


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (GOOGLE_KEY, "other"),
        (f"gemini:{GOOGLE_KEY}", "other"),
        (f"gemini/{GOOGLE_KEY}", "other"),
        ("ollama:host-a:11434", "<host>"),
        ("host-a:11434", "<host>"),
        ("ollama:host-a:80", "<host>"),
        ("127.1", "<host>"),
        ("ollama:127.1", "<host>"),
        ("ollama:127.0.1:11434", "<host>"),
        ("deepseek:deepseek-flash", "deepseek:deepseek-flash"),
        ("extractive", "extractive"),
        ("memfw_adapter_deepseek:factory", "memfw_adapter_deepseek:factory"),
        ("qwen:2.5", "qwen:2.5"),
        ("gemma:2", "gemma:2"),
        ("llama3:8b", "llama3:8b"),
        ("Aizawa-model", "Aizawa-model"),
    ],
)
def test_backend_ids_hide_keys_ports_and_loopback_shorthand(raw: str, shown: str) -> None:
    from memfw.conversations.worker import _overview_backend_id

    assert _overview_backend_id(raw) == shown


def test_cost_by_backend_hides_a_host_port_backend(vault: tuple[Path, WorkState]) -> None:
    from memfw.runtime.status_overview_worker import collect_cost

    root, work = vault
    report = RunReport(backend="ollama:host-a:11434").as_dict()
    report["backend_usage"] = {"tokens_in": 1, "tokens_out": 2, "cost_usd": 0.0}
    with work.open() as connection:
        _run(connection, "run-000000000001", datetime.now(UTC) - timedelta(minutes=1), report)
    result = collect_cost(root)
    assert list(result["by_backend"]) == ["<host>"]
    assert "host-a" not in json.dumps(result)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("yi:34", "yi:34"),
        ("llama3:70", "llama3:70"),
        ("openai:gpt-4o:2024", "openai:gpt-4o:2024"),
        ("ollama:host-a:11434", "<host>"),
        ("host-a:8080", "<host>"),
        ("gemini-AIzaSyA0123456789abcdef", "other"),
    ],
)
def test_backend_ids_keep_model_tags_and_hide_embedded_keys(value: str, expected: str) -> None:
    """Pre-review: numeric model tags are not ports; a key after '-' is still hidden."""
    from memfw.conversations.worker import _overview_backend_id

    assert _overview_backend_id(value) == expected
