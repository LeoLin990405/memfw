"""fix060r3 G2: each ``two_stage`` scope row counts only its own channel's hits.

searchable-memory-v1 §3: "Each channel reports its own scope ``hit_count``
... Memory, notes and conversation rows count only their own channel,
whether or not events are open." Note sections come back in
``payload["notes"]``, apart from the memory rows in ``payload["results"]``;
the notes provider's scope row must count those sections, and a memory
provider's row must not count them.

Synthetic data only: a throw-away vault with one memory, a notes folder with
one public and one local-private section, and the ``tests.recall_adapter_stub``
refs provider named ``kh-stub`` that answers three ``kh:`` refs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.notes import NotesIndex
from memfw.runtime import build_runtime

STUB = "kh-stub"
EVERY = frozenset({"public", "shared", "local-private"})


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _notes(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "notes"
    (root / "ops").mkdir(parents=True)
    (root / "ops" / "restore.md").write_text(
        "---\nprivacy: public\n---\n# Restore drills\nRun the restore drill monthly.\n",
        encoding="utf-8",
    )
    (root / "ops" / "secret.md").write_text(
        "---\nprivacy: local-private\n---\n# Keys\nThe vault keys live offline.\n",
        encoding="utf-8",
    )
    db = tmp_path / "notes.sqlite3"
    NotesIndex(db).index(root)
    return root, db


def _vault(
    tmp_path: Path, notes: dict[str, Any] | None, extra: tuple[dict[str, Any], ...] = ()
) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Restore drill", "restore drill memory", memory_id="m-restore")
    MemoryIndex(repository.index_path).rebuild(repository)
    recall: dict[str, Any] = {
        "adapters": [
            {
                "factory": "tests.recall_adapter_stub:refs_factory",
                "options": {
                    "name": STUB,
                    "refs": [
                        "kh:ops/restore.md#Restore%20drills",
                        "kh:ops/secret.md#Keys",
                        "kh:ops/missing.md",
                    ],
                },
            },
            *extra,
        ]
    }
    if notes is not None:
        recall["notes"] = notes
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "runtime:\n  recall: " + json.dumps(recall) + "\n",
        encoding="utf-8",
    )
    return repository


def _configured(tmp_path: Path, **extra: Any) -> Repository:
    root, db = _notes(tmp_path)
    return _vault(tmp_path, {"root": str(root), "index": str(db), **extra})


def _rows(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = {str(row["source"]): row for row in payload["scopes"]}
    assert len(rows) == len(payload["scopes"]), "one scope row per channel"
    return rows


def _own(payload: dict[str, Any], name: str, *keys: str) -> int:
    """Rows of the listed payload sections that name ``name`` as a provider."""

    return sum(
        1 for key in keys for row in payload.get(key) or () if name in (row.get("providers") or ())
    )


def test_notes_row_counts_the_returned_note_sections(tmp_path: Path) -> None:
    payload = build_runtime(_configured(tmp_path).root).search(
        "restore drill", limit=10, mode="two_stage"
    )
    assert [row["path"] for row in payload["notes"]] == ["ops/restore.md"]
    row = _rows(payload)[STUB]
    assert (row["source"], row["status"], row["hit_count"]) == (STUB, "ok", 1)


def test_every_row_counts_only_its_own_channel(tmp_path: Path) -> None:
    payload = build_runtime(_configured(tmp_path).root).search(
        "restore drill", limit=10, mode="two_stage"
    )
    rows = _rows(payload)
    assert {row["id"] for row in payload["results"]} == {"m-restore"}
    for name, row in rows.items():
        if row["status"] != "ok":
            assert row["hit_count"] == 0
            continue
        assert row["hit_count"] == _own(payload, name, "results", "notes"), name
    # The stub answers notes only, the memory providers memories only.
    assert rows[STUB]["hit_count"] == _own(payload, STUB, "notes")
    assert _own(payload, STUB, "results") == 0
    memory_rows = [name for name in rows if name != STUB]
    assert memory_rows, "the memory providers report a row too"
    for name in memory_rows:
        assert _own(payload, name, "notes") == 0
        assert rows[name]["hit_count"] == _own(payload, name, "results")
    assert sum(rows[name]["hit_count"] for name in memory_rows) >= 1


def test_withheld_sections_are_not_counted_and_a_clearance_counts_them(
    tmp_path: Path,
) -> None:
    repository = _configured(tmp_path)
    default = build_runtime(repository.root).search("restore drill", limit=10, mode="two_stage")
    assert "offline" not in json.dumps(default)
    assert _rows(default)[STUB]["hit_count"] == len(default["notes"]) == 1
    every = build_runtime(repository.root, clearance=EVERY).search(
        "restore drill", limit=10, mode="two_stage"
    )
    assert {row["path"] for row in every["notes"]} == {"ops/restore.md", "ops/secret.md"}
    assert _rows(every)[STUB]["hit_count"] == 2


def test_no_notes_index_and_another_tenant_count_zero(tmp_path: Path) -> None:
    bare = build_runtime(_vault(tmp_path / "bare", None).root).search(
        "restore drill", limit=10, mode="two_stage"
    )
    assert "notes" not in bare
    assert _rows(bare)[STUB]["hit_count"] == 0
    repository = _configured(tmp_path / "tenant", tenant="alpha")
    other = build_runtime(repository.root).search("restore drill", limit=10, mode="two_stage")
    assert "notes" not in other
    assert _rows(other)[STUB]["hit_count"] == 0
    alpha = build_runtime(repository.root, tenant="alpha").search(
        "restore drill", limit=10, mode="two_stage"
    )
    assert _rows(alpha)[STUB]["hit_count"] == len(alpha["notes"]) == 1


@pytest.mark.parametrize(
    ("scope", "intent"), [("all", None), ("memories", "progress"), ("events", None)]
)
def test_notes_row_keeps_its_count_when_events_are_open(
    tmp_path: Path, scope: str, intent: str | None
) -> None:
    kwargs: dict[str, Any] = {"scope": scope}
    if intent is not None:
        kwargs["intent"] = intent
    payload = build_runtime(_configured(tmp_path).root).search(
        "restore drill", limit=10, mode="two_stage", **kwargs
    )
    rows = _rows(payload)
    assert "events" in rows, "events are open: one extra events row"
    assert rows["events"]["hit_count"] == (
        len(payload["results"]) if scope == "events" else len(payload.get("events") or [])
    )
    assert rows[STUB]["hit_count"] == _own(payload, STUB, "notes")
    assert rows[STUB]["hit_count"] == len(payload.get("notes") or [])
    if scope != "events":
        assert rows[STUB]["hit_count"] == 1
        for name, row in rows.items():
            if name not in (STUB, "events") and row["status"] == "ok":
                assert row["hit_count"] == _own(payload, name, "results"), name
    else:
        # The only round is the events round: its rows sit on the events row.
        for name, row in rows.items():
            if name not in (STUB, "events"):
                assert row["hit_count"] == 0, name


def test_a_provider_that_is_down_counts_zero_and_leaves_the_notes_count(tmp_path: Path) -> None:
    root, db = _notes(tmp_path)
    down = {"factory": "tests.recall_adapter_stub:down_factory", "options": {}}
    repository = _vault(tmp_path, {"root": str(root), "index": str(db)}, (down,))
    payload = build_runtime(repository.root).search("restore drill", limit=10, mode="two_stage")
    rows = _rows(payload)
    failed = [row for row in rows.values() if row["status"] != "ok"]
    assert failed, "the down provider reports a non-ok row"
    assert all(row["hit_count"] == 0 for row in failed)
    assert rows[STUB]["status"] == "ok"
    assert rows[STUB]["hit_count"] == len(payload["notes"]) == 1
