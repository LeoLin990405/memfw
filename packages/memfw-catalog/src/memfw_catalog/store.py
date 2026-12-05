"""SQLite persistence and canonical exports for the metadata catalogue."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import MISSING, fields
from pathlib import Path
from typing import Final

from memfw_catalog_contract import ObjectRecord

from .placement import placement_enabled, placement_summary

SCHEMA_VERSION: Final = 3

__all__ = [
    "SCHEMA_VERSION",
    "catalog_status",
    "create_schema",
    "export_bytes",
    "export_catalog",
    "export_hash",
]

_COUNTS_TABLES: Final = (
    "objects",
    "links",
    "legacy_ids",
    "projections",
    "tombstones",
)


def _migrate_single_ref_tombstones(connection: sqlite3.Connection) -> None:
    """Replace older ref/time keys without discarding recorded events."""
    columns = connection.execute("PRAGMA table_info(tombstones)").fetchall()
    primary_key = [
        row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5] > 0
    ]
    if primary_key not in (["ref"], ["ref", "time"]):
        return

    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("ALTER TABLE tombstones RENAME TO tombstones_single_ref")
        connection.execute(
            """
            CREATE TABLE tombstones (
                ref TEXT,
                reason TEXT,
                time TEXT,
                PRIMARY KEY (ref, time, reason)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO tombstones(ref, reason, time)
            SELECT ref, reason, time FROM tombstones_single_ref
            """
        )
        connection.execute("DROP TABLE tombstones_single_ref")
    except BaseException:
        connection.rollback()
        raise


def ensure_tombstone_hashes(connection: sqlite3.Connection) -> None:
    """Derived content-hash table. Does not change ``SCHEMA_VERSION``.

    Created only when a delete records a hash, so a catalog that has not seen
    a tombstone stays byte-identical to schema 3.
    """

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS tombstone_hashes (
            hash TEXT PRIMARY KEY,
            deleted_at TEXT NOT NULL,
            event_id TEXT NOT NULL
        )
        """
    )


def create_schema(connection: sqlite3.Connection) -> None:
    """Create or upgrade the catalogue schema on an open connection."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS objects (
            ref TEXT PRIMARY KEY,
            kind TEXT,
            tenant TEXT,
            privacy TEXT,
            content_hash TEXT,
            input_hash TEXT,
            source_path TEXT,
            source_mtime REAL,
            metadata TEXT
        );

        CREATE TABLE IF NOT EXISTS links (
            relation TEXT,
            src TEXT,
            dst TEXT,
            src_kind TEXT,
            dst_kind TEXT,
            origin TEXT,
            weight REAL,
            evidence TEXT,
            valid_from TEXT,
            valid_to TEXT,
            epistemic_max TEXT,
            PRIMARY KEY (relation, src, dst, origin)
        );

        CREATE TABLE IF NOT EXISTS legacy_ids (
            legacy_id TEXT PRIMARY KEY,
            ref TEXT
        );

        CREATE TABLE IF NOT EXISTS projections (
            name TEXT PRIMARY KEY,
            kind_set TEXT,
            generation INTEGER,
            built_at TEXT,
            authority_head TEXT,
            embedder_fingerprint TEXT,
            counts TEXT,
            status TEXT
        );

        CREATE TABLE IF NOT EXISTS tombstones (
            ref TEXT,
            reason TEXT,
            time TEXT,
            PRIMARY KEY (ref, time, reason)
        );

        CREATE INDEX IF NOT EXISTS idx_objects_kind ON objects(kind);
        CREATE INDEX IF NOT EXISTS idx_objects_tenant ON objects(tenant);
        CREATE INDEX IF NOT EXISTS idx_links_src ON links(src);
        CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst);
        CREATE INDEX IF NOT EXISTS idx_legacy_ids_ref ON legacy_ids(ref);
        """
    )
    _migrate_single_ref_tombstones(connection)
    connection.execute(
        """
        INSERT INTO meta(key, value) VALUES ('schema_version', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(SCHEMA_VERSION),),
    )
    connection.commit()


def _catalog_path(path: str | os.PathLike[str]) -> Path:
    catalog_path = Path(path).absolute()
    if catalog_path.is_symlink():
        raise ValueError(f"catalog database must not be a symlink: {catalog_path}")
    return catalog_path


def _open_readonly(path: str | os.PathLike[str]) -> sqlite3.Connection:
    catalog_path = _catalog_path(path)
    if not catalog_path.exists():
        raise FileNotFoundError(os.fspath(catalog_path))
    uri = f"{catalog_path.as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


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


def catalog_status(path: str | os.PathLike[str]) -> dict[str, object]:
    """Return catalogue version, generation, counts, and projection freshness."""
    catalog_path = _catalog_path(path)
    enabled = placement_enabled()
    if not catalog_path.exists():
        status = _empty_status()
        if enabled:
            status["placement"] = placement_summary(None)
        return status

    connection = _open_readonly(catalog_path)
    try:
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
        status = {
            "exists": True,
            "schema_version": int(raw_version) if raw_version is not None else None,
            "authority_head": _meta_value(connection, "authority_head"),
            "generation": int(row[0]),
            "counts": {table: _table_count(connection, table) for table in _COUNTS_TABLES},
            "projections": projections,
        }
        if enabled:
            status["placement"] = placement_summary(connection)
        return status
    finally:
        connection.close()


def _decode_json(raw: object) -> object:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("catalogue JSON columns must contain text")
    value: object = json.loads(raw)
    return value


def _row_dict(row: sqlite3.Row) -> dict[str, object]:
    return {key: row[key] for key in row.keys()}


def _object_record(row: sqlite3.Row) -> dict[str, object]:
    metadata = _decode_json(row["metadata"])
    if not isinstance(metadata, dict):
        raise ValueError("catalogue object metadata must be a JSON object")

    item: dict[str, object] = {"ref": row["ref"], "kind": row["kind"]}
    for field in fields(ObjectRecord):
        if field.name in item:
            continue
        if field.default is not MISSING:
            default = field.default
            item[field.name] = list(default) if isinstance(default, tuple) else default
        elif field.default_factory is not MISSING:
            item[field.name] = field.default_factory()
        else:
            raise ValueError(f"catalogue object is missing {field.name}")
    for name in tuple(item):
        if name in metadata:
            item[name] = metadata[name]
    item.update(
        ref=row["ref"],
        kind=row["kind"],
        content_hash=row["content_hash"],
        tenant=row["tenant"],
        privacy=row["privacy"],
    )
    # rev36 fields are additive only when real concept metadata exists. In
    # particular, their dataclass defaults must not change legacy export bytes.
    for name in ("pref_label", "alt_labels", "same_as", "merged_into"):
        value = item[name]
        if row["kind"] != "concept" or value is None or value == "" or value in ([], ()):
            item.pop(name)
    return item


def export_catalog(path: str | os.PathLike[str]) -> dict[str, object]:
    """Return a deterministic, metadata-only representation of a catalogue."""
    connection = _open_readonly(path)
    try:
        objects = [
            _object_record(row)
            for row in connection.execute(
                """
                SELECT ref, kind, tenant, privacy, content_hash, metadata
                FROM objects
                ORDER BY ref
                """
            )
        ]

        links: list[dict[str, object]] = []
        link_rows = connection.execute(
            """
            SELECT relation, src, dst, src_kind, dst_kind, origin, weight,
                   evidence, valid_from, valid_to, epistemic_max
            FROM links
            ORDER BY relation, src, dst, origin, evidence, valid_from, valid_to
            """
        )
        for row in link_rows:
            item = _row_dict(row)
            item["evidence"] = _decode_json(item["evidence"])
            links.append(item)

        legacy_ids = [
            _row_dict(row)
            for row in connection.execute(
                "SELECT legacy_id, ref FROM legacy_ids ORDER BY legacy_id, ref"
            )
        ]

        projections: list[dict[str, object]] = []
        projection_rows = connection.execute(
            """
            SELECT name, kind_set, authority_head, embedder_fingerprint, counts
            FROM projections
            ORDER BY name
            """
        )
        for row in projection_rows:
            item = _row_dict(row)
            item["kind_set"] = _decode_json(item["kind_set"])
            item["counts"] = _decode_json(item["counts"])
            projections.append(item)

        tombstones = [
            _row_dict(row)
            for row in connection.execute("SELECT ref, reason FROM tombstones ORDER BY ref, reason")
        ]

        return {
            "format": "memfw-catalog-export-v1",
            "authority_head": _meta_value(connection, "authority_head"),
            "objects": objects,
            "links": links,
            "legacy_ids": legacy_ids,
            "projections": projections,
            "tombstones": tombstones,
        }
    finally:
        connection.close()


def export_bytes(path: str | os.PathLike[str]) -> bytes:
    """Serialize the canonical catalogue export as compact UTF-8 JSON."""
    return (
        json.dumps(
            export_catalog(path),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def export_hash(path: str | os.PathLike[str]) -> str:
    """Return the SHA-256 digest of the canonical export bytes."""
    return hashlib.sha256(export_bytes(path)).hexdigest()
