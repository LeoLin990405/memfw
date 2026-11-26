"""Tombstone history migration and canonical export tests; synthetic data only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from memfw_catalog.store import SCHEMA_VERSION, create_schema, export_bytes, export_catalog

REF = "mem:synthetic-history"
FIRST_TIME = "2026-01-01T00:00:00Z"
SECOND_TIME = "2026-02-01T00:00:00Z"


def test_one_ref_has_events_at_two_times_and_export_omits_time(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        create_schema(connection)
        connection.executemany(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            [
                (REF, "deleted", FIRST_TIME),
                (REF, "forgotten", SECOND_TIME),
            ],
        )
        rows = connection.execute(
            "SELECT ref, reason, time FROM tombstones ORDER BY time"
        ).fetchall()

    assert rows == [
        (REF, "deleted", FIRST_TIME),
        (REF, "forgotten", SECOND_TIME),
    ]
    expected = [
        {"ref": REF, "reason": "deleted"},
        {"ref": REF, "reason": "forgotten"},
    ]
    assert export_catalog(database)["tombstones"] == expected
    document = json.loads(export_bytes(database))
    assert document["tombstones"] == expected
    assert all(set(entry) == {"ref", "reason"} for entry in document["tombstones"])


def test_legacy_ref_primary_key_is_migrated_without_losing_history(tmp_path: Path) -> None:
    database = tmp_path / "legacy-catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        connection.execute(
            """
            CREATE TABLE tombstones (
                ref TEXT PRIMARY KEY,
                reason TEXT,
                time TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO tombstones VALUES (?, ?, ?)",
            (REF, "deleted", FIRST_TIME),
        )

        create_schema(connection)
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (REF, "made-private", SECOND_TIME),
        )
        rows = connection.execute(
            "SELECT ref, reason, time FROM tombstones ORDER BY time"
        ).fetchall()
        version = connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        key_columns = {
            row[1]: row[5] for row in connection.execute("PRAGMA table_info(tombstones)")
        }

    assert rows == [
        (REF, "deleted", FIRST_TIME),
        (REF, "made-private", SECOND_TIME),
    ]
    assert version == (str(SCHEMA_VERSION),)
    assert key_columns["ref"] == 1
    assert key_columns["time"] == 2
    assert key_columns["reason"] == 3


def test_one_ref_allows_different_reasons_at_the_same_time(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        create_schema(connection)
        connection.executemany(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            [(REF, "deleted", FIRST_TIME), (REF, "forgotten", FIRST_TIME)],
        )
        rows = connection.execute(
            "SELECT ref, reason, time FROM tombstones ORDER BY reason"
        ).fetchall()

    assert rows == [(REF, "deleted", FIRST_TIME), (REF, "forgotten", FIRST_TIME)]
    assert export_catalog(database)["tombstones"] == [
        {"ref": REF, "reason": "deleted"},
        {"ref": REF, "reason": "forgotten"},
    ]


def test_ref_time_key_is_migrated_to_include_reason(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        connection.execute(
            "CREATE TABLE tombstones(ref TEXT, reason TEXT, time TEXT, PRIMARY KEY(ref, time))"
        )
        connection.execute(
            "INSERT INTO tombstones VALUES (?, ?, ?)", (REF, "deleted", FIRST_TIME)
        )

        create_schema(connection)
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (REF, "forgotten", FIRST_TIME),
        )
        rows = connection.execute(
            "SELECT ref, reason, time FROM tombstones ORDER BY reason"
        ).fetchall()
        key_columns = {
            row[1]: row[5] for row in connection.execute("PRAGMA table_info(tombstones)")
        }

    assert rows == [(REF, "deleted", FIRST_TIME), (REF, "forgotten", FIRST_TIME)]
    assert key_columns == {"ref": 1, "reason": 3, "time": 2}
