"""fix-cjk-short-term-scoring r4: the admission cache watches the catalog it opens.

Review #3, Important 1: ``cjk_joint_admission.generation`` signed the raw
``MEMFW_CATALOG_DB`` string while ``catalog_admit.active_tombstones`` opened
``Path(value).expanduser().resolve()``. With ``~/...`` the cache never saw a
tombstone change: a cached search counted a tombstoned memory in the joint
statistics (visible order changed) or dropped a memory whose tombstone was
removed. With a symlinked WAL catalog it watched ``<link>-wal``, a file that
never exists. Both now go through ``catalog_admit.catalog_database_path``.

Every regression compares the cached search with the same search on an empty
cache (the uncached answer) and with the expected visible ids. Synthetic vault.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from memfw_catalog.store import create_schema

from memfw import cjk_joint_admission
from memfw.core import catalog_admit, parse_cache
from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import cjk_scoring

FILLER = "synthetic filler words describe nothing relevant at all here"
QUERY = "备份迁移 scheduler"
TOMBSTONED = [f"p{number}" for number in range(15)] + ["a"]


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        cjk_scoring.CJK_SHORT_SCORING_ENV, cjk_scoring.MAX_SECTIONS_ENV, "MEMFW_MCP_CLEARANCE",
        "MEMFW_CATALOG_ADMIT_HYBRID", "MEMFW_CATALOG_DB",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(parse_cache, "RACY_WINDOW_NS", 0)
    cjk_joint_admission.CACHE.clear()
    yield
    cjk_joint_admission.CACHE.clear()


def _vault(root: Path) -> Repository:
    repo = Repository(root / "v")
    repo.init()
    repo.add("A", f"scheduler scheduler scheduler {FILLER} 备份", memory_id="a", privacy="public")
    repo.add("B", f"pipeline {FILLER} 迁移 迁移", memory_id="b", privacy="public")
    repo.add("C", f"备份 迁移 {FILLER} {FILLER}", memory_id="c", privacy="shared")
    repo.add("D", f"计划 备份 备份 scheduler {FILLER}", memory_id="d", privacy="public")
    repo.add("E", f"迁移 计划 {FILLER} {FILLER} {FILLER} pipeline", memory_id="e",
             privacy="shared")
    for number in range(15):
        repo.add(f"P{number}", f"scheduler 备份 {FILLER}", memory_id=f"p{number}",
                 privacy="public")
    config = repo.read_config()
    config["search"] = {"fts": {"cjk_short_scoring": "bm25"}}
    repo.configure(config)
    return repo


def _search(repo: Repository) -> list[tuple[str, float]]:
    retriever = MemoryHybridRetriever(
        repo, cjk_short_scoring="bm25", record_access=False, autowarm=False,
    )
    result = retriever.search(QUERY, limit=10, mode="fts")
    return [(row["id"], row["score"]) for row in result["results"]]


def _uncached(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float]]:
    with monkeypatch.context() as patch:
        patch.setattr(cjk_joint_admission, "CACHE", cjk_joint_admission.AdmittedIdCache())
        return _search(repo)


def _set_tombstones(connection: sqlite3.Connection, present: bool) -> None:
    for memory_id in TOMBSTONED:
        if present:
            connection.execute(
                "INSERT INTO tombstones (ref, reason, time) VALUES (?, ?, ?)",
                (f"mem:{memory_id}", "r4-regression", "2026-12-01T00:00:00+00:00"),
            )
        else:
            connection.execute("DELETE FROM tombstones WHERE ref = ?", (f"mem:{memory_id}",))
    connection.commit()


def _configured_value(spelling: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                      ) -> tuple[str, Path]:
    """(the ``MEMFW_CATALOG_DB`` value, the real database file) for one spelling."""

    if spelling == "tilde":
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        return "~/catalog.sqlite3", home / "catalog.sqlite3"
    if spelling == "relative":
        work = tmp_path / "work"
        (work / "sub").mkdir(parents=True)
        monkeypatch.chdir(work / "sub")
        return "../catalog.sqlite3", work / "catalog.sqlite3"
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link.sqlite3"
    link.symlink_to(real / "catalog.sqlite3")
    return str(link), real / "catalog.sqlite3"


@pytest.mark.parametrize("journal", ["delete", "wal"])
@pytest.mark.parametrize("direction", ["add", "remove"])
@pytest.mark.parametrize("spelling", ["tilde", "relative", "symlink"])
def test_tombstone_change_invalidates_for_every_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    spelling: str, direction: str, journal: str,
) -> None:
    repo = _vault(tmp_path.resolve())
    _search(repo)  # the index is built before the catalog is switched on
    value, database = _configured_value(spelling, tmp_path.resolve(), monkeypatch)
    # A live catalog writer keeps its connection open (WAL is not folded back).
    writer = sqlite3.connect(database)
    try:
        writer.execute(f"PRAGMA journal_mode={journal}")
        create_schema(writer)
        writer.commit()
        _set_tombstones(writer, present=direction == "remove")
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
        monkeypatch.setenv("MEMFW_CATALOG_DB", value)
        assert Path(value).expanduser().resolve() == database.resolve()

        primed = _search(repo)
        assert _search(repo) == primed
        assert cjk_joint_admission.CACHE.hits >= 1  # the cache is in use

        _set_tombstones(writer, present=direction == "add")
        hits_before = cjk_joint_admission.CACHE.hits
        cached = _search(repo)
        uncached = _uncached(repo, monkeypatch)
        assert cached == uncached
        assert cjk_joint_admission.CACHE.hits == hits_before  # invalidated
        visible = {memory_id for memory_id, _ in cached}
        if direction == "add":
            assert visible.isdisjoint(TOMBSTONED)
        else:
            assert "a" in visible and visible & {f"p{n}" for n in range(15)}
        # The new generation is stored and then served from the cache.
        assert _search(repo) == uncached
        assert cjk_joint_admission.CACHE.hits == hits_before + 1
    finally:
        writer.close()


def test_relative_value_follows_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _vault(tmp_path.resolve())
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        connection = sqlite3.connect(tmp_path / name / "catalog.sqlite3")
        create_schema(connection)
        connection.commit()
        connection.close()
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", "catalog.sqlite3")
    monkeypatch.chdir(tmp_path / "one")
    first = cjk_joint_admission.generation(repo)
    monkeypatch.chdir(tmp_path / "two")
    second = cjk_joint_admission.generation(repo)
    assert first is not None and second is not None
    assert first.digest != second.digest


def test_retargeted_symlink_changes_the_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _vault(tmp_path.resolve())
    for name in ("one", "two"):
        connection = sqlite3.connect(tmp_path / f"{name}.sqlite3")
        create_schema(connection)
        connection.commit()
        connection.close()
    link = tmp_path / "catalog.sqlite3"
    link.symlink_to(tmp_path / "one.sqlite3")
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(link))
    first = cjk_joint_admission.generation(repo)
    link.unlink()
    link.symlink_to(tmp_path / "two.sqlite3")
    second = cjk_joint_admission.generation(repo)
    assert first is not None and second is not None
    assert first.digest != second.digest


@pytest.mark.parametrize("value", ["~/absent.sqlite3", "absent.sqlite3", "/nonexistent/x.db"])
def test_unsigned_catalog_is_never_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str,
) -> None:
    """Switch on and the catalog cannot be signed: compute, never store (fail closed)."""

    repo = _vault(tmp_path.resolve())
    _search(repo)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", value)
    current = cjk_joint_admission.generation(repo)
    assert current is not None and current.settled is False
    cjk_joint_admission.CACHE.clear()
    first = _search(repo)
    second = _search(repo)
    assert first == second
    assert cjk_joint_admission.CACHE.hits == 0 and len(cjk_joint_admission.CACHE) == 0


def test_missing_wal_alone_keeps_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback-journal catalog has no ``-wal`` file; that is not a failure."""

    repo = _vault(tmp_path.resolve())
    database = tmp_path / "catalog.sqlite3"
    connection = sqlite3.connect(database)
    create_schema(connection)
    connection.commit()
    connection.close()
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    current = cjk_joint_admission.generation(repo)
    assert current is not None and current.settled is True


def test_one_resolver_for_admission_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generation signs exactly the path ``active_tombstones`` opens."""

    seen: list[str] = []
    real = catalog_admit.catalog_database_path

    def spy(database: Any) -> Path:
        seen.append(os.fspath(database))
        return real(database)

    monkeypatch.setattr(catalog_admit, "catalog_database_path", spy)
    repo = _vault(tmp_path.resolve())
    database = tmp_path / "catalog.sqlite3"
    connection = sqlite3.connect(database)
    create_schema(connection)
    connection.commit()
    connection.close()
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    cjk_joint_admission.generation(repo)
    catalog_admit.active_tombstones(str(database))
    assert seen == [str(database), str(database)]
