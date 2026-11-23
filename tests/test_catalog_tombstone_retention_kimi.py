"""Catalog rebuilds must retain and replay active tombstones."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.store import export_bytes, export_catalog


def _public_memory(root: Path, memory_id: str) -> None:
    path = root / "memories" / f"{memory_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"id: {memory_id}\n"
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


def _tombstones(database: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(database) as connection:
        return list(
            connection.execute("SELECT ref, reason, time FROM tombstones ORDER BY ref, reason")
        )


def test_public_live_object_active_tombstones_survive_rebuild(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _public_memory(root, "live")
    _public_memory(root, "retired")
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            ("mem:retired", "retired", "2026-01-01T00:00:00Z"),
        )
    _write_events(
        root,
        [{"kind": "delete", "memory_id": "live", "timestamp": "2026-01-02T00:00:00Z"}],
    )

    builder.build(database)
    expected = [
        ("mem:live", "deleted", "2026-01-02T00:00:00Z"),
        ("mem:retired", "retired", "2026-01-01T00:00:00Z"),
    ]
    assert _tombstones(database) == expected

    builder.build(database)
    assert _tombstones(database) == expected
    with sqlite3.connect(database) as connection:
        privacy = dict(connection.execute("SELECT ref, privacy FROM objects"))
    assert privacy == {"mem:live": "public", "mem:retired": "public"}
    assert export_catalog(database)["tombstones"] == [
        {"ref": "mem:live", "reason": "deleted"},
        {"ref": "mem:retired", "reason": "retired"},
    ]


def test_restore_event_clears_tombstone_for_live_object(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _public_memory(root, "live")
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    _write_events(
        root,
        [{"kind": "delete", "memory_id": "live", "timestamp": "2026-01-02T00:00:00Z"}],
    )
    builder.build(database)
    assert export_catalog(database)["tombstones"] == [
        {"ref": "mem:live", "reason": "deleted"}
    ]

    _write_events(
        root,
        [
            {"kind": "delete", "memory_id": "live", "timestamp": "2026-01-02T00:00:00Z"},
            {
                "kind": "memory_restore",
                "memory_id": "live",
                "timestamp": "2026-01-03T00:00:00Z",
            },
        ],
    )
    builder.build(database)
    assert _tombstones(database) == []

    fresh = tmp_path / "fresh.sqlite3"
    CatalogBuilder(root).build(fresh)
    assert export_bytes(fresh) == export_bytes(database)
