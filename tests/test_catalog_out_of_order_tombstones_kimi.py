"""Out-of-order lifecycle events retain history and choose active markers by time."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.store import export_bytes, export_catalog

from memfw.core.catalog_admit import active_tombstones

REF = "mem:live"
FIRST_TIME = "2026-01-01T00:00:00Z"
SECOND_TIME = "2026-02-01T00:00:00Z"
THIRD_TIME = "2026-03-01T00:00:00Z"


def _vault(root: Path, events: list[dict[str, str]]) -> None:
    root.mkdir()
    memory = root / "memories" / "live.md"
    memory.parent.mkdir()
    memory.write_text(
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
    (root / "events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )


def _event(kind: str, timestamp: str) -> dict[str, str]:
    return {"kind": kind, "memory_id": "live", "timestamp": timestamp}


def _build(root: Path, database: Path) -> CatalogBuilder:
    builder = CatalogBuilder(root)
    builder.build(database)
    return builder


def _rows(database: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(database) as connection:
        return list(
            connection.execute(
                "SELECT ref, reason, time FROM tombstones ORDER BY ref, time, reason"
            )
        )


def _active_time(database: Path) -> str:
    return active_tombstones(database)[REF].time.isoformat()


def test_out_of_order_delete_retains_full_history_and_newest_active(tmp_path: Path) -> None:
    ordered_root = tmp_path / "ordered"
    shuffled_root = tmp_path / "shuffled"
    ordered_events = [_event("delete", FIRST_TIME), _event("delete", SECOND_TIME)]
    shuffled_events = list(reversed(ordered_events))
    _vault(ordered_root, ordered_events)
    _vault(shuffled_root, shuffled_events)
    ordered_database = tmp_path / "ordered.sqlite3"
    shuffled_database = tmp_path / "shuffled.sqlite3"

    _build(ordered_root, ordered_database)
    builder = _build(shuffled_root, shuffled_database)

    expected = [(REF, "deleted", FIRST_TIME), (REF, "deleted", SECOND_TIME)]
    assert _rows(ordered_database) == expected
    assert _rows(shuffled_database) == expected
    assert _active_time(shuffled_database) == "2026-02-01T00:00:00+00:00"
    expected_export = [{"ref": REF, "reason": "deleted"}] * 2
    assert export_catalog(ordered_database)["tombstones"] == expected_export
    assert export_catalog(shuffled_database)["tombstones"] == expected_export

    exported = export_bytes(shuffled_database)
    builder.build(shuffled_database)
    assert _rows(shuffled_database) == expected
    assert export_bytes(shuffled_database) == exported


@pytest.mark.parametrize("kind", ["create", "update", "external_edit"])
def test_older_non_restore_events_do_not_clear_newer_tombstone(
    tmp_path: Path, kind: str
) -> None:
    root = tmp_path / "vault"
    database = tmp_path / "catalog.sqlite3"
    _vault(root, [_event("delete", SECOND_TIME), _event(kind, FIRST_TIME)])

    _build(root, database)

    assert _rows(database) == [(REF, "deleted", SECOND_TIME)]
    assert _active_time(database) == "2026-02-01T00:00:00+00:00"


def test_restore_clears_only_older_history_regardless_of_input_order(tmp_path: Path) -> None:
    ordered_root = tmp_path / "ordered"
    shuffled_root = tmp_path / "shuffled"
    ordered_events = [
        _event("delete", FIRST_TIME),
        _event("memory_restore", SECOND_TIME),
        _event("delete", THIRD_TIME),
    ]
    _vault(ordered_root, ordered_events)
    _vault(shuffled_root, list(reversed(ordered_events)))
    ordered_database = tmp_path / "ordered.sqlite3"
    shuffled_database = tmp_path / "shuffled.sqlite3"

    _build(ordered_root, ordered_database)
    _build(shuffled_root, shuffled_database)

    expected = [(REF, "deleted", THIRD_TIME)]
    assert _rows(ordered_database) == expected
    assert _rows(shuffled_database) == expected
    assert _active_time(shuffled_database) == "2026-03-01T00:00:00+00:00"

    (shuffled_root / "events.jsonl").write_text(
        json.dumps(_event("memory_restore", THIRD_TIME)) + "\n",
        encoding="utf-8",
    )
    CatalogBuilder(shuffled_root).build(shuffled_database)
    assert _rows(shuffled_database) == []
    assert active_tombstones(shuffled_database) == {}
