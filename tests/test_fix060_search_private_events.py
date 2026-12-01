"""F3 fix 2: the default event search withholds private change events.

searchable-memory-v1 §5 ("Exclusion is applied after [privacy] rules, never
instead of them") and §6 row 2 ("2 events (private one withheld per existing
rules)"). ``memfw recall --policy strict --scope events`` already withholds the
private event; every other entry point that returns change events (default
``memfw search``, ``--scope all``, ``--include-change-events``,
``--intent progress``, ``memfw recall`` with the default policy, the MCP
``memory_search`` route) must withhold it the same way. Ordinary memories keep
the compatibility behaviour: only change events change.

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
PRIVATE_EVENT_IDS = {PRIVATE_EVENT_ID, "e-tagged"}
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
        "e-tagged",
        "Tag-only private event",
        f"{TERM} tag only private event",
        [f"{TAG_PREFIX}x-4", "sensitivity:private"],
    )
    _write(
        root,
        "m-private",
        "Private plain",
        f"{TERM} private plain memory",
        [],
        privacy="local-private",
    )
    _write(
        root,
        PRIVATE_EVENT_ID,
        "Secret event",
        f"{TERM} secret event",
        [f"{TAG_PREFIX}x-3", "sensitivity:private"],
        privacy="local-private",
    )
    return root


def _run(vault: Path, command: str, *flags: str) -> dict[str, Any]:
    runner = CliRunner(env=TERMINAL_ENV)
    outcome = runner.invoke(app, [command, TERM, "--root", str(vault), "--json", *flags])
    assert outcome.exit_code == 0, outcome.output
    return json.loads(outcome.stdout)


def _ids(rows: Any) -> set[str]:
    return {str(row["id"]) for row in rows or []}


def test_default_search_scope_events_withholds_private_events(vault: Path) -> None:
    payload = _run(vault, "search", "--scope", "events")

    assert _ids(payload["results"]) == EVENT_IDS
    assert all(row["kind"] == "change-event" for row in payload["results"])


def test_default_search_matches_strict_recall_on_events(vault: Path) -> None:
    default = _run(vault, "search", "--scope", "events")
    strict = _run(vault, "recall", "--policy", "strict", "--scope", "events")

    assert _ids(default["results"]) == _ids(strict["results"]) == EVENT_IDS
    assert int(strict["recall_metrics"]["dropped"].get("privacy", 0)) >= 2


def test_default_search_scope_all_withholds_private_events(vault: Path) -> None:
    payload = _run(vault, "search", "--scope", "all")

    assert _ids(payload["events"]) == EVENT_IDS
    # Ordinary memories keep the compatibility behaviour (private memory still listed).
    assert _ids(payload["results"]) == MEMORY_IDS | NEAR_MISS_IDS | {"m-private"}


def test_include_change_events_withholds_private_events_only(vault: Path) -> None:
    payload = _run(vault, "search", "--include-change-events")

    ids = _ids(payload["results"])
    assert not ids & PRIVATE_EVENT_IDS
    assert EVENT_IDS <= ids
    assert "m-private" in ids


def test_default_search_progress_events_withhold_private_events(vault: Path) -> None:
    payload = _run(vault, "search", "--intent", "progress")

    assert _ids(payload["events"]) == EVENT_IDS


def test_default_policy_recall_withholds_private_events(vault: Path) -> None:
    events_only = _run(vault, "recall", "--scope", "events")
    split = _run(vault, "recall", "--scope", "all")

    assert _ids(events_only["results"]) == EVENT_IDS
    assert _ids(split["events"]) == EVENT_IDS


@pytest.mark.parametrize("mode", ["multihop", "hybrid", "vector"])
def test_other_modes_scope_events_withhold_private_events(vault: Path, mode: str) -> None:
    payload = _run(vault, "search", "--mode", mode, "--scope", "events")

    assert not _ids(payload["results"]) & PRIVATE_EVENT_IDS


def test_mcp_memory_search_without_clearance_withholds_private_events(vault: Path) -> None:
    from memfw.runtime import build_runtime

    runtime = build_runtime(vault, record_access=False)
    payload = runtime.search(TERM, 10, mode="fts", search_scope="events")

    assert _ids(payload["results"]) == EVENT_IDS


def test_withholding_does_not_touch_the_vault_files(vault: Path) -> None:
    before = {p.name: p.read_bytes() for p in (vault / "memories").glob("*.md")}
    _run(vault, "search", "--scope", "all")
    _run(vault, "recall", "--scope", "events")
    after = {p.name: p.read_bytes() for p in (vault / "memories").glob("*.md")}

    assert before == after


def _meta_index(vault: Path, items: list[dict[str, Any]] | None) -> None:
    path = vault / "status" / "memory-meta-index.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "{not json" if items is None else json.dumps({"items": items})
    path.write_text(text, encoding="utf-8")


def test_meta_index_privacy_withholds_an_event_like_strict(vault: Path) -> None:
    _meta_index(
        vault,
        [
            {"path": "feedback-change-event-x-1", "privacy": "local-private"},
            {"path": "feedback-change-event-x-2", "privacy": "public"},
        ],
    )
    default = _run(vault, "search", "--scope", "events")
    strict = _run(vault, "recall", "--policy", "strict", "--scope", "events")

    assert _ids(default["results"]) == _ids(strict["results"]) == {"e-b"}


def test_unreadable_meta_index_fails_closed_for_events_only(vault: Path) -> None:
    _meta_index(vault, None)
    events = _run(vault, "search", "--scope", "events")
    memories = _run(vault, "search")

    assert _ids(events["results"]) == set()
    assert _ids(memories["results"]) == MEMORY_IDS | NEAR_MISS_IDS | {"m-private"}
