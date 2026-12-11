"""Read catalog status with stdlib only, also shipped in the core wheel."""

from __future__ import annotations

import json
import sqlite3
from typing import Final

_COUNTS_TABLES: Final = (
    "objects",
    "links",
    "legacy_ids",
    "projections",
    "tombstones",
)


def _meta_value(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def _table_count(connection: sqlite3.Connection, table: str) -> int:
    # Table names come only from the fixed _COUNTS_TABLES tuple.
    row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


def _empty_status() -> dict[str, object]:
    return {
        "exists": False,
        "schema_version": None,
        "authority_head": None,
        "generation": 0,
        "counts": {table: 0 for table in _COUNTS_TABLES},
        "projections": [],
    }


def read_catalog_status(connection: sqlite3.Connection) -> dict[str, object]:
    """Read the catalogue status from a caller-managed connection using sqlite3.Row."""
    raw_version = _meta_value(connection, "schema_version")
    row = connection.execute("SELECT COALESCE(MAX(generation), 0) FROM projections").fetchone()
    assert row is not None
    projections: list[dict[str, object]] = []
    projection_rows = connection.execute(
        """
        SELECT name, generation, built_at, authority_head,
               embedder_fingerprint, counts, status
        FROM projections
        ORDER BY name
        """
    )
    for projection_row in projection_rows:
        item = _row_dict(projection_row)
        item["counts"] = _decode_json(item["counts"])
        projections.append(item)
    return {
        "exists": True,
        "schema_version": int(raw_version) if raw_version is not None else None,
        "authority_head": _meta_value(connection, "authority_head"),
        "generation": int(row[0]),
        "counts": {table: _table_count(connection, table) for table in _COUNTS_TABLES},
        "projections": projections,
    }


def _decode_json(raw: object) -> object:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("catalogue JSON columns must contain text")
    value: object = json.loads(raw)
    return value


def _row_dict(row: sqlite3.Row) -> dict[str, object]:
    return {key: row[key] for key in row.keys()}
