"""Catalog tombstone history must merge lifecycle events by event time."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.store import export_bytes, export_catalog

from memfw.core.catalog_admit import active_tombstones

REF = "mem:live"
FIRST_TIME = "2026-01-01T00:00:00Z"
SECOND_TIME = "2026-02-01T00:00:00Z"
THIRD_TIME = "2026-03-01T00:00:00Z"


def _public_memory(root: Path) -> None:
    path = root / "memories" / "live.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "id: live\n"
        "title: Synthetic memory\n"
        "type: memory\n"
        "tenant: tenant-a\n"
        "privacy: public\n"
        "status: confirmed\n"
        "lifecycle: active\n"
        "---\n\n"
        "Synthetic body\n",
        encoding="utf-8",
    )


def _write_events(root: Path, events: list[dict[str, str]]) -> None:
    (root / "events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )


def _event(kind: str, timestamp: str) -> dict[str, str]:
    return {"kind": kind, "memory_id": "live", "timestamp": timestamp}


def _insert_tombstone(database: Path, reason: str, timestamp: str) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (REF, reason, timestamp),
        )


def _rows(database: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(database) as connection:
        return list(
            connection.execute(
                "SELECT ref, reason, time FROM tombstones ORDER BY ref, time, reason"
            )
        )


def test_historical_create_preserves_newer_external_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _public_memory(root)
    _write_events(root, [_event("create", FIRST_TIME)])
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    _insert_tombstone(database, "forgotten", SECOND_TIME)

    builder.build(database)

    assert _rows(database) == [(REF, "forgotten", SECOND_TIME)]
    marker = active_tombstones(database)[REF]
    assert marker.reason == "forgotten"
    assert marker.time.isoformat() == "2026-02-01T00:00:00+00:00"
    assert export_catalog(database)["tombstones"] == [
        {"ref": REF, "reason": "forgotten"}
    ]

    exported = export_bytes(database)
    builder.build(database)
    assert _rows(database) == [(REF, "forgotten", SECOND_TIME)]
    assert export_bytes(database) == exported


def test_newest_old_row_inserted_first_does_not_hide_older_history(
    tmp_path: Path,
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _public_memory(root)
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    _insert_tombstone(database, "forgotten", SECOND_TIME)
    _insert_tombstone(database, "deleted", FIRST_TIME)

    builder.build(database)

    expected = [
        (REF, "deleted", FIRST_TIME),
        (REF, "forgotten", SECOND_TIME),
    ]
    assert _rows(database) == expected
    marker = active_tombstones(database)[REF]
    assert marker.reason == "forgotten"
    assert marker.time.isoformat() == "2026-02-01T00:00:00+00:00"
    assert export_catalog(database)["tombstones"] == [
        {"ref": REF, "reason": "deleted"},
        {"ref": REF, "reason": "forgotten"},
    ]

    exported = export_bytes(database)
    builder.build(database)
    assert _rows(database) == expected
    assert export_bytes(database) == exported


def test_newer_restore_clears_all_history_and_older_delete_stays_inactive(
    tmp_path: Path,
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _public_memory(root)
    _write_events(root, [_event("delete", FIRST_TIME)])
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    _insert_tombstone(database, "forgotten", SECOND_TIME)
    _write_events(
        root,
        [
            _event("delete", FIRST_TIME),
            _event("memory_restore", THIRD_TIME),
            _event("delete", FIRST_TIME),
        ],
    )

    builder.build(database)

    assert _rows(database) == []
    assert active_tombstones(database) == {}
    assert export_catalog(database)["tombstones"] == []

    fresh = tmp_path / "fresh.sqlite3"
    CatalogBuilder(root).build(fresh)
    assert export_bytes(database) == export_bytes(fresh)
