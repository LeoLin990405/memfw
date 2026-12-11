"""fix-cjk-short-term-scoring r5, same-source review #4 M3: a catalog symlink loop.

``catalog_admit.catalog_database_path`` resolves ``MEMFW_CATALOG_DB``. On
Python 3.11, ``Path.resolve()`` raises ``RuntimeError`` on a symlink loop
(3.13+ does not: the open fails later with ``sqlite3``/``OSError``). The
readers of the catalog's tombstones caught neither ``RuntimeError``, so on 3.11
``memory_search`` with catalog admission on raised instead of failing closed.
r5 adds ``RuntimeError`` to every ``active_tombstones`` caller's except tuple:
the search hides what the catalog would have to admit (no leak, no raise) and
the rebuild/projection loaders raise their own controlled error.

Synthetic vault; the loop is two symlinks in ``tmp_path``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from memfw_catalog.store import create_schema

from memfw import cjk_joint_admission, projection
from memfw import index as memfw_index
from memfw.core import catalog_admit, parse_cache
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.index.readonly import search_vault
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import cjk_scoring
from tests.test_fts_catalog_admission_regression_kimi import _repository, _write_memory

FILLER = "synthetic filler words describe nothing relevant at all here"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        cjk_scoring.CJK_SHORT_SCORING_ENV, cjk_scoring.MAX_SECTIONS_ENV, "MEMFW_MCP_CLEARANCE",
        "MEMFW_CATALOG_ADMIT_HYBRID", "MEMFW_CATALOG_ADMIT_FTS", "MEMFW_CATALOG_ADMIT_QMD",
        "MEMFW_CATALOG_DB",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(parse_cache, "RACY_WINDOW_NS", 0)
    cjk_joint_admission.CACHE.clear()
    yield
    cjk_joint_admission.CACHE.clear()


def _loop(tmp_path: Path) -> Path:
    first, second = tmp_path / "loop-a.sqlite3", tmp_path / "loop-b.sqlite3"
    first.symlink_to(second)
    second.symlink_to(first)
    return first


def _catalog(tmp_path: Path) -> Path:
    database = tmp_path / "catalog.sqlite3"
    connection = sqlite3.connect(database)
    create_schema(connection)
    connection.commit()
    connection.close()
    return database


def _vault(root: Path) -> Repository:
    repo = Repository(root / "v")
    repo.init()
    repo.add("A", f"scheduler scheduler {FILLER} 备份", memory_id="a", privacy="public")
    repo.add("B", f"pipeline {FILLER} 迁移 迁移", memory_id="b", privacy="public")
    repo.add("C", f"备份 迁移 scheduler {FILLER}", memory_id="c", privacy="public")
    return repo


def _hybrid(repo: Repository, scoring: str) -> list[str]:
    retriever = MemoryHybridRetriever(
        repo, cjk_short_scoring=scoring, record_access=False, autowarm=False,
    )
    result = retriever.search("备份迁移 scheduler", limit=10, mode="fts")
    return [row["id"] for row in result["results"]]


@pytest.mark.parametrize("scoring", ["off", "bm25"])
def test_hybrid_search_fails_closed_on_a_catalog_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoring: str
) -> None:
    """Review #4 M3 trigger: ``memory_search`` with hybrid admission on a looped catalog."""

    repo = _vault(tmp_path.resolve())
    assert sorted(_hybrid(repo, scoring)) == ["a", "b", "c"]  # builds the index, switch off
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(_catalog(tmp_path)))
    assert sorted(_hybrid(repo, scoring)) == ["a", "b", "c"]  # a readable empty catalog

    monkeypatch.setenv("MEMFW_CATALOG_DB", str(_loop(tmp_path)))
    cjk_joint_admission.CACHE.clear()
    assert _hybrid(repo, scoring) == []  # no raise, nothing admitted
    assert len(cjk_joint_admission.CACHE) == 0


def test_fts_search_fails_closed_on_a_catalog_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(tmp_path)
    _write_memory(repository, "lexical", "lexicalneedle body")
    MemoryIndex(repository.index_path).rebuild(repository)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(_loop(tmp_path)))
    blocked = search_vault(repository.root, "lexicalneedle", tenant="tenant-a")
    assert blocked["results"] == []
    assert blocked["degraded"] is True
    assert blocked["errors"] == ["catalog_admission_unavailable"]


def test_rebuild_and_projection_loaders_raise_their_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = str(_loop(tmp_path))
    monkeypatch.setenv("MEMFW_CATALOG_DB", loop)

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    with pytest.raises(RuntimeError, match="^catalog tombstones unreadable: "):
        MemoryHybridRetriever._load_rebuild_tombstones()

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    with pytest.raises(RuntimeError, match="^catalog tombstones unreadable: "):
        memfw_index._load_rebuild_tombstones()

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    with pytest.raises(projection.ProjectionError, match="catalog tombstones unreadable: "):
        projection._load_catalog_tombstones()


def test_the_resolver_still_raises_on_a_loop_where_python_does(tmp_path: Path) -> None:
    """The resolver itself is unchanged: the callers decide (fail closed)."""

    loop = _loop(tmp_path)
    try:
        resolved = catalog_admit.catalog_database_path(loop)
    except RuntimeError:  # Python 3.11/3.12
        return
    with pytest.raises((OSError, sqlite3.Error)):  # 3.13+: the open fails instead
        catalog_admit.active_tombstones(resolved)
