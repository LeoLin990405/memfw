"""rev35 catalog-aware residue checks; synthetic vault and manifests only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from memfw_catalog.store import create_schema
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.curation.residue import projection_residue


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Its own HOME (audit g3-r5 M-2).

    ``forget residue`` of a forgotten memory reads the per-user data directory
    for stores under other vault keys. In-process, without its own HOME, that
    was the HOME the run started with: on a machine whose real
    ``~/.local/share/memfw`` has projection directories, ``real_home_guard``
    refused the read and the check came back ``unverified``.
    """

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    return home


def test_residue_covers_catalog_bm25s_qdrant_and_qmd(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "synthetic body", memory_id="mem-a")
    repository.delete("mem-a")
    catalog = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(catalog) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO objects(ref,kind,tenant,privacy,content_hash,input_hash,metadata) "
            "VALUES('mem:mem-a','memory','','public',?,?,'{}')",
            ("a" * 64, "a" * 64),
        )
        connection.execute(
            "INSERT INTO links(relation,src,dst,src_kind,dst_kind,origin,weight,evidence) "
            "VALUES('related','mem:mem-a','mem:mem-a','memory','memory','derived',1.0,'[]')"
        )
    bm25s = tmp_path / "bm25s.json"
    bm25s.write_text(json.dumps({"ids": ["mem-a"]}))
    qdrant = tmp_path / "qdrant.json"
    qdrant.write_text(json.dumps({"points": [{"payload": {"memory_id": "mem-a"}}]}))
    qmd = tmp_path / "qmd.json"
    qmd.write_text(json.dumps({"documents": [{"id": "mem-a"}]}))
    report = projection_residue(
        repository.root,
        "mem-a",
        catalog_db=catalog,
        bm25s_manifest=bm25s,
        qdrant_manifest=qdrant,
        qmd_manifest=qmd,
    )
    assert report["state"] == "deleted"
    assert set(report["residue"]) >= {"catalog", "bm25s", "qdrant", "qmd"}

    cli = CliRunner().invoke(
        app,
        [
            "forget",
            "residue",
            "mem-a",
            "--root",
            str(repository.root),
            "--catalog-db",
            str(catalog),
            "--bm25s-manifest",
            str(bm25s),
            "--qdrant-manifest",
            str(qdrant),
            "--qmd-manifest",
            str(qmd),
        ],
    )
    assert cli.exit_code == 1, cli.stdout
    assert set(json.loads(cli.stdout)["residue"]) >= {"catalog", "bm25s", "qdrant", "qmd"}


def test_catalog_tombstone_makes_residue_clean(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "synthetic body", memory_id="mem-a")
    repository.delete("mem-a")
    catalog = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(catalog) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
            ("mem:mem-a", "deleted", "2026-01-01T00:00:00Z"),
        )
    report = projection_residue(repository.root, "mem-a", catalog_db=catalog)
    assert report["clean"] is True


def test_catalog_tombstone_does_not_hide_object_residue(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "synthetic body", memory_id="mem-a")
    repository.delete("mem-a")
    catalog = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(catalog) as connection:
        create_schema(connection)
        connection.execute(
            "INSERT INTO objects(ref,kind,tenant,privacy,content_hash,input_hash,metadata) "
            "VALUES('mem:mem-a','memory','','public',?,?,'{}')",
            ("a" * 64, "a" * 64),
        )
        connection.execute(
            "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
            ("mem:mem-a", "deleted", "2026-01-01T00:00:00Z"),
        )

    report = projection_residue(repository.root, "mem-a", catalog_db=catalog)

    assert report["clean"] is False
    assert "catalog" in report["residue"]
