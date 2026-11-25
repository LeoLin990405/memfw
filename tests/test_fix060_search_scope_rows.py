"""F3 fix 1: ``memfw recall`` reports one scope row per channel (searchable-memory-v1 §3).

Contract §3: "Each channel reports its own scope ``hit_count``. The events
channel is one extra scope row, source ``events``, and that row's
``hit_count`` counts only the events round. ... The events row is absent when
events are off (the default)."

Everything is synthetic: a throwaway vault under ``tmp_path`` and a throwaway
HOME. No real vault, note tree or conversation store is read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app

TERM = "quokkaplume"
TAG_PREFIX = "fleet_path:feedback-change-event-"
NOW_ISO = "2026-11-24T12:00:00.000000Z"
MEMORY_IDS = {"m-a", "m-b", "m-c"}
EVENT_IDS = {"e-a", "e-b"}
NEAR_MISS_IDS = {"n-title", "n-mid"}
PRIVATE_EVENT_ID = "e-secret"
TERMINAL_ENV = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}

VAULT_YAML = """schema_version: 1
content_format: markdown-frontmatter
default_layer: current
default_tier: hot
permissions: propose_then_confirm
history_keep: 2
archive_keep_history: 1
log_keep_recent: 100
budget_level: 10MB
budget_mode: body
budget_scope: hot
anchor_always_hot: true
keyness_enabled: false
keyness_window: 20
keyness_top_k: 5
knowledge_protection_boost: 1.0
auto_enforce_on_write: false
"""


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("MEMFW_RECORD_ACCESS", "0")
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "MEMFW_APP",
        "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_EMBEDDING_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def _write(
    vault: Path,
    memory_id: str,
    title: str,
    body: str,
    tags: list[str] | None = None,
    privacy: str = "public",
) -> None:
    lines = [
        "---",
        f"id: {memory_id}",
        f"title: {title}",
        f"created_at: '{NOW_ISO}'",
        f"updated_at: '{NOW_ISO}'",
        "layer: current",
        "tier: hot",
        "source: manual",
        "provenance: human-authored",
        "anchor: null",
    ]
    if tags:
        lines.append("tags:")
        lines.extend(f"- {tag}" for tag in tags)
    else:
        lines.append("tags: []")
    lines += [
        "version: 1",
        "summary: ''",
        "is_stub: false",
        "archive_ref: null",
        "archived_hash: null",
        "strength: 0.5",
        "reference_count: 0",
        "last_access_interval_days: null",
        "manually_marked: false",
        "group_key: null",
        f"recorded_at: '{NOW_ISO}'",
        f"privacy: {privacy}",
        "---",
        "",
        body,
    ]
    path = vault / "memories" / f"{memory_id}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "synthetic-vault"
    (root / "memories").mkdir(parents=True)
    (root / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")
    _write(root, "m-a", "Plain one", f"{TERM} first plain note")
    _write(root, "m-b", "Plain two", f"{TERM} second plain note")
    _write(root, "m-c", "Plain three", f"{TERM} third plain note")
    _write(root, "e-a", "Event one", f"{TERM} first event", [f"{TAG_PREFIX}x-1"])
    _write(root, "e-b", "Event two", f"{TERM} second event", [f"{TAG_PREFIX}x-2"])
    _write(root, "n-title", "Fleet change event lookalike", f"{TERM} title only", [])
    _write(root, "n-mid", "Mid tag", f"{TERM} mid tag", [f"note:{TAG_PREFIX}x"])
    _write(
        root,
        PRIVATE_EVENT_ID,
        "Secret event",
        f"{TERM} secret event",
        [f"{TAG_PREFIX}x-3", "sensitivity:private"],
        privacy="local-private",
    )
    return root


def _recall(vault: Path, *flags: str) -> dict[str, Any]:
    runner = CliRunner(env=TERMINAL_ENV)
    outcome = runner.invoke(app, ["recall", TERM, "--root", str(vault), "--json", *flags])
    assert outcome.exit_code == 0, outcome.output
    return json.loads(outcome.stdout)


def _ids(rows: Any) -> set[str]:
    return {str(row["id"]) for row in rows or []}


def _events_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in payload["scopes"] if row["source"] == "events"]


def _provider_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in payload["scopes"] if row["source"] != "events"]


def test_scope_all_has_one_events_row_counting_only_the_events_round(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict", "--scope", "all")

    assert _ids(payload["results"]) == MEMORY_IDS | NEAR_MISS_IDS
    assert _ids(payload["events"]) == EVENT_IDS
    events_rows = _events_rows(payload)
    assert len(events_rows) == 1
    assert events_rows[0]["status"] == "ok"
    assert events_rows[0]["hit_count"] == len(payload["events"]) == 2


def test_scope_all_provider_rows_count_only_the_memory_round(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict", "--scope", "all")

    rows = _provider_rows(payload)
    assert rows, payload["scopes"]
    assert {row["source"] for row in rows} == set(payload["recall"]["providers"])
    for row in rows:
        credited = sum(1 for hit in payload["results"] if row["source"] in hit["providers"])
        assert row["hit_count"] == credited
    fts = next(row for row in rows if row["source"] == "fts")
    # Only the five memories; the two events of the other round are not added here.
    assert fts["hit_count"] == len(payload["results"]) == 5


def test_every_scope_row_has_the_kernel_fields(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict", "--scope", "all")

    for row in payload["scopes"]:
        assert set(row) >= {"source", "status", "reason", "candidate_count", "hit_count"}
        assert isinstance(row["hit_count"], int) and row["hit_count"] >= 0
        assert isinstance(row["candidate_count"], int) and row["candidate_count"] >= 0


def test_default_scope_has_no_events_row(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict")

    assert "scopes" in payload
    assert _events_rows(payload) == []
    assert payload["scopes"]


def test_intent_progress_opens_the_events_row(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict", "--intent", "progress")

    events_rows = _events_rows(payload)
    assert len(events_rows) == 1
    assert events_rows[0]["hit_count"] == len(payload["events"]) == 2


def test_intent_fact_keeps_the_events_row_absent(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict", "--intent", "fact")

    assert payload["events"] == []
    assert _events_rows(payload) == []


def test_scope_events_counts_hits_on_the_events_row_only(vault: Path) -> None:
    payload = _recall(vault, "--policy", "strict", "--scope", "events")

    assert _ids(payload["results"]) == EVENT_IDS
    events_rows = _events_rows(payload)
    assert len(events_rows) == 1
    assert events_rows[0]["hit_count"] == len(payload["results"]) == 2
    assert all(row["hit_count"] == 0 for row in _provider_rows(payload))


def test_scope_rows_are_stable_between_two_calls(vault: Path) -> None:
    first = _recall(vault, "--policy", "strict", "--scope", "all")
    second = _recall(vault, "--policy", "strict", "--scope", "all")

    assert first["scopes"] == second["scopes"]


def test_default_policy_recall_also_reports_scope_rows(vault: Path) -> None:
    payload = _recall(vault, "--scope", "all")

    events_rows = _events_rows(payload)
    assert len(events_rows) == 1
    assert events_rows[0]["hit_count"] == len(payload["events"])
