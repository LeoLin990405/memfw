"""D2 tests for read-only batched related projection reader."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.related import RelatedIndex


def _make_db(tmp_path: Path, name: str = "rel.sqlite") -> tuple[Repository, Path]:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("合成标题甲", "d2marker alpha", memory_id="m-pub", privacy="public")
    repo.add("合成标题乙", "d2marker beta", memory_id="m-sh", privacy="shared")
    repo.add("合成标题丙", "d2marker gamma", memory_id="m-priv", privacy="local-private")
    db = tmp_path / name
    RelatedIndex(db).rebuild_memory(repo)
    return repo, db


def test_iter_related_batches_old_schema_readonly_and_dir_preserved(tmp_path: Path) -> None:
    """Old schema without tenant/scope reads cleanly in mode=ro without mutating bytes."""
    from memfw.related import iter_related_batches

    _repo, db = _make_db(tmp_path)
    # Direct SQLite mutation: strip tenant/scope columns to simulate pre-0.8.2 schema.
    # Depends on related_items(source, id, title, path, hash, text).
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE related_items_old AS "
            "SELECT source, id, title, path, hash, text FROM related_items"
        )
        con.execute("DROP TABLE related_items")
        con.execute("ALTER TABLE related_items_old RENAME TO related_items")
        con.commit()

    before_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    before_files = sorted(p.name for p in db.parent.iterdir())
    batches = list(iter_related_batches(db, "memory", "m-pub", tenant=""))
    rows = [row for batch in batches for row in batch]
    assert [r["id"] for r in rows] == ["m-priv", "m-sh"]
    assert all("title" not in r and "path" not in r for r in rows)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_sha
    assert sorted(p.name for p in db.parent.iterdir()) == before_files


def test_iter_related_batches_readonly_permissions(tmp_path: Path) -> None:
    """0444 DB inside 0555 dir with old schema succeeds via mode=ro."""
    from memfw.related import iter_related_batches

    ro_dir = tmp_path / "ro_dir"
    ro_dir.mkdir()
    _repo, db = _make_db(tmp_path, name="ro_dir/rel.sqlite")
    # Depends on related_items(source, id, title, path, hash, text).
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE related_items_old AS "
            "SELECT source, id, title, path, hash, text FROM related_items"
        )
        con.execute("DROP TABLE related_items")
        con.execute("ALTER TABLE related_items_old RENAME TO related_items")
        con.commit()

    os.chmod(db, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    os.chmod(
        ro_dir,
        stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH,
    )
    try:
        rows = [row for batch in iter_related_batches(db, "memory", "m-pub") for row in batch]
        assert {r["id"] for r in rows} == {"m-sh", "m-priv"}
    finally:
        os.chmod(ro_dir, stat.S_IRWXU)
        os.chmod(db, stat.S_IRUSR | stat.S_IWUSR)


def test_iter_related_batches_uri_special_chars(tmp_path: Path) -> None:
    """Paths containing ?, #, % and spaces open cleanly under URI mode=ro."""
    from memfw.related import iter_related_batches

    special_dir = tmp_path / "sub?dir #1%20"
    special_dir.mkdir()
    _repo, db = _make_db(tmp_path, name="sub?dir #1%20/rel?a#b%c.sqlite")
    rows = [row for batch in iter_related_batches(db, "memory", "m-pub") for row in batch]
    assert {r["id"] for r in rows} == {"m-sh", "m-priv"}


def test_iter_related_batches_missing_db_and_errors(tmp_path: Path) -> None:
    """Missing DB yields nothing; non-SQLite or missing table raises RelatedProjectionError."""
    from memfw.related import RelatedProjectionError, iter_related_batches

    missing = tmp_path / "nope.sqlite"
    assert list(iter_related_batches(missing, "memory", "m-pub")) == []

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not sqlite bytes")
    with pytest.raises(RelatedProjectionError, match="^related_unavailable$"):
        list(iter_related_batches(corrupt, "memory", "m-pub"))

    empty_file = tmp_path / "empty.sqlite"
    empty_file.write_bytes(b"")
    with pytest.raises(RelatedProjectionError, match="^related_unavailable$"):
        list(iter_related_batches(empty_file, "memory", "m-pub"))

    _repo, db_src = _make_db(tmp_path, name="src.sqlite")
    db_no_edges = tmp_path / "no_edges.sqlite"
    db_no_edges.write_bytes(db_src.read_bytes())
    with sqlite3.connect(db_no_edges) as con:
        con.execute("DROP TABLE related_edges")
        con.commit()
    with pytest.raises(RelatedProjectionError, match="^related_unavailable$"):
        list(iter_related_batches(db_no_edges, "memory", "m-pub"))

    db_no_items = tmp_path / "no_items.sqlite"
    db_no_items.write_bytes(db_src.read_bytes())
    with sqlite3.connect(db_no_items) as con:
        con.execute("DROP TABLE related_items")
        con.commit()
    with pytest.raises(RelatedProjectionError, match="^related_unavailable$"):
        list(iter_related_batches(db_no_items, "memory", "m-pub"))


def test_iter_related_batches_deterministic_evidence_order(tmp_path: Path) -> None:
    """Outgoing precedes incoming; within direction sorted by method binary ascending."""
    from memfw.related import iter_related_batches

    _repo, db = _make_db(tmp_path)
    # Direct SQLite mutation: rebuild table without PRIMARY KEY so physical scan order
    # differs from sorted method order.
    # Depends on related_edges(src_source, src_id, dst_source, dst_id, method, score, evidence).
    with sqlite3.connect(db) as con:
        con.execute("DROP TABLE related_edges")
        con.execute(
            "CREATE TABLE related_edges ("
            "src_source TEXT NOT NULL, src_id TEXT NOT NULL, "
            "dst_source TEXT NOT NULL, dst_id TEXT NOT NULL, "
            "method TEXT NOT NULL, score REAL NOT NULL, evidence TEXT NOT NULL)"
        )
        for m in ("zeta", "alpha", "mid"):
            con.execute(
                "INSERT INTO related_edges VALUES ('memory','m-pub','memory','m-sh',?,1.0,?)",
                (m, json.dumps({"method": m})),
            )
        for m in ("omega", "beta"):
            con.execute(
                "INSERT INTO related_edges VALUES ('memory','m-sh','memory','m-pub',?,1.0,?)",
                (m, json.dumps({"method": m})),
            )
        con.commit()

    rows = [row for batch in iter_related_batches(db, "memory", "m-pub") for row in batch]
    assert len(rows) == 1
    ev = rows[0]["evidence"]
    assert [(e["direction"], e["method"]) for e in ev] == [
        ("outgoing", "alpha"),
        ("outgoing", "mid"),
        ("outgoing", "zeta"),
        ("incoming", "beta"),
        ("incoming", "omega"),
    ]
    assert rows[0]["methods"] == ["alpha", "mid", "zeta", "beta", "omega"]


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        ("UPDATE related_items SET title=? WHERE id='m-priv'", (b"\x00blob",)),
        ("UPDATE related_items SET path=? WHERE id='m-priv'", (b"\x00blob",)),
        ("UPDATE related_edges SET evidence='[1,2]' WHERE dst_id='m-sh'", ()),
        ("UPDATE related_edges SET evidence='{\"weight\": NaN}' WHERE dst_id='m-sh'", ()),
        ("UPDATE related_edges SET evidence='{\"weight\": Infinity}' WHERE dst_id='m-sh'", ()),
        ("UPDATE related_edges SET evidence='{\"weight\": 1e999}' WHERE dst_id='m-sh'", ()),
        ("UPDATE related_edges SET score=9e999 WHERE dst_id='m-sh'", ()),
        ("UPDATE related_edges SET score=-9e999 WHERE dst_id='m-sh'", ()),
    ],
)
def test_iter_related_batches_rejects_malformed_and_nonfinite_rows(
    tmp_path: Path, sql: str, params: tuple[Any, ...]
) -> None:
    """BLOB title/path, non-object evidence, and non-finite numbers raise RelatedProjectionError."""
    from memfw.related import RelatedProjectionError, iter_related_batches

    _repo, db = _make_db(tmp_path)
    # Direct SQLite mutation: depends on related_items(title, path, id) and
    # related_edges(evidence, score, dst_id).
    with sqlite3.connect(db) as con:
        con.execute(sql, params)
        con.commit()
    with pytest.raises(RelatedProjectionError, match="^related_unavailable$"):
        list(iter_related_batches(db, "memory", "m-pub"))


def test_iter_related_batches_batch_order_and_lazy_iteration(tmp_path: Path) -> None:
    """Batches yield in (-score, source, id) order; breaking early leaves later batches unread."""
    from memfw.related import iter_related_batches

    _repo, db = _make_db(tmp_path)
    # Direct SQLite mutation: insert 5 ranked neighbors; depends on related_items & related_edges.
    with sqlite3.connect(db) as con:
        con.execute("DELETE FROM related_edges")
        for i in range(5):
            nid = f"m-x{i}"
            con.execute(
                "INSERT INTO related_items VALUES ('memory', ?, ?, ?, 'h', 't', '', '')",
                (nid, f"T{i}", f"memories/{nid}.md"),
            )
            con.execute(
                "INSERT INTO related_edges VALUES "
                "('memory','m-pub','memory',?,'lexical',?,'{\"method\":\"lexical\"}')",
                (nid, float(10 - i)),
            )
        con.commit()

    it = iter_related_batches(db, "memory", "m-pub", batch_size=2)
    b1 = next(it)
    b2 = next(it)
    b3 = next(it)
    assert [r["id"] for r in b1] == ["m-x0", "m-x1"]
    assert [r["id"] for r in b2] == ["m-x2", "m-x3"]
    assert [r["id"] for r in b3] == ["m-x4"]


def test_iter_related_batches_checks_all_semantic_edges_before_yielding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q1: semantic mismatch beyond batch 1 fails closed before any batch yields."""
    from memfw.related import EmbedderMismatchError, iter_related_batches, related_query_embedder

    _repo, db = _make_db(tmp_path)
    fp_ok = "a" * 64
    fp_bad = "b" * 64

    class _Embedder:
        canonical_fingerprint = fp_ok

    # Direct SQLite mutation: lexical edge in batch 1, mismatched semantic edge in batch 2.
    # Depends on related_items & related_edges.
    with sqlite3.connect(db) as con:
        con.execute("DELETE FROM related_edges")
        con.execute(
            "INSERT INTO related_edges VALUES "
            "('memory','m-pub','memory','m-sh','lexical',5.0,'{\"method\":\"lexical\"}')"
        )
        con.execute(
            "INSERT INTO related_edges VALUES "
            "('memory','m-pub','memory','m-priv','semantic',0.1,?)",
            (json.dumps({"method": "semantic", "model": fp_bad}),),
        )
        con.commit()

    monkeypatch.setenv("MEMFW_CATALOG_EMBEDDER_RELATED", "1")
    with related_query_embedder(_Embedder()):
        with pytest.raises(EmbedderMismatchError, match="^embedder_mismatch$"):
            next(iter_related_batches(db, "memory", "m-pub", batch_size=1))
