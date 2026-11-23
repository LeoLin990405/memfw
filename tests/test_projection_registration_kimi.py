"""rev35 projection registration and health tests; synthetic catalog only."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from memfw_catalog.registration import projection_health, record_projection
from memfw_catalog.store import create_schema


def test_registration_and_health_are_accounted_and_read_only(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO objects(ref,kind,tenant,privacy,content_hash,input_hash,metadata) "
            "VALUES('mem:a','memory','','public',?,?,'{}')",
            ("a" * 64, "a" * 64),
        )
        connection.execute("INSERT INTO meta(key, value) VALUES ('authority_head', ?)", ("a" * 64,))
    generation = record_projection(
        database,
        name="synthetic",
        kind_set=("memory",),
        authority_head="a" * 64,
        embedder_fingerprint="b" * 64,
        counts={"admitted": 1, "skipped": {}},
    )
    assert generation == 1
    before = database.read_bytes()
    health = projection_health(database)
    assert health[0]["name"] == "synthetic"
    assert health[0]["counts"]["admitted"] == 1
    assert health[0]["fresh"] is True
    assert database.read_bytes() == before
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE meta SET value = ? WHERE key = 'authority_head'", ("c" * 64,))
    assert projection_health(database)[0]["fresh"] is False


def test_registration_mismatch_does_not_replace_previous(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        create_schema(connection)
    with pytest.raises(ValueError, match="projection_accounting_mismatch"):
        record_projection(
            database,
            name="bad",
            kind_set=("memory",),
            authority_head="a" * 64,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 1, "skipped": {}},
        )
    assert projection_health(database) == []


def test_registration_authority_mismatch_does_not_replace_previous(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO objects(ref,kind,tenant,privacy,content_hash,input_hash,metadata) "
            "VALUES('mem:a','memory','','public',?,?,'{}')",
            ("a" * 64, "a" * 64),
        )
        connection.execute("INSERT INTO meta(key, value) VALUES ('authority_head', ?)", ("a" * 64,))

    with pytest.raises(ValueError, match="projection_authority_mismatch"):
        record_projection(
            database,
            name="bad",
            kind_set=("memory",),
            authority_head="b" * 64,
            embedder_fingerprint="b" * 64,
            counts={"admitted": 1, "skipped": {}},
        )
    assert projection_health(database) == []
