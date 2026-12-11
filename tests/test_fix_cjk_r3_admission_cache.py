"""fix-cjk-short-term-scoring r3: joint admission through parse_cache, admitted ids per generation.

Developer regressions for review #2 (Important: latency on the real path;
Minor 1: the cap counts only visible sections; Minor 3: retrieval_health).
Every vault here is synthetic.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from memfw import cjk_joint_admission
from memfw.core import parse_cache
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import cjk_scoring
from memfw.retrieval import health
from tests.test_wire_fleet_notes_gateway import _call_tool

FILLER = "synthetic filler words describe nothing relevant at all here"
QUERY = "备份迁移 scheduler"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        cjk_scoring.CJK_SHORT_SCORING_ENV, cjk_scoring.MAX_SECTIONS_ENV, "MEMFW_MCP_CLEARANCE",
        "MEMFW_CATALOG_ADMIT_HYBRID", "MEMFW_CATALOG_DB",
    ):
        monkeypatch.delenv(name, raising=False)
    cjk_joint_admission.CACHE.clear()


@pytest.fixture
def settled_now(monkeypatch: pytest.MonkeyPatch) -> None:
    """Files written by the test count as settled (no racy window)."""

    monkeypatch.setattr(parse_cache, "RACY_WINDOW_NS", 0)


def _vault(root: Path, *, private: int = 0) -> Repository:
    repo = Repository(root.resolve() / "v")
    repo.init()
    repo.add("A", f"scheduler scheduler scheduler {FILLER} 备份", memory_id="a", privacy="public")
    repo.add("B", f"pipeline {FILLER} 迁移 迁移", memory_id="b", privacy="public")
    repo.add("D", f"计划 备份 备份 scheduler {FILLER}", memory_id="d", privacy="shared")
    for number in range(private):
        repo.add(f"P{number}", f"scheduler 备份 {FILLER}", memory_id=f"p{number}",
                 privacy="local-private")
    return repo


def _not_private(document: Any) -> bool:
    return document.privacy != "local-private"


def _retriever(repo: Repository, **kwargs: Any) -> MemoryHybridRetriever:
    return MemoryHybridRetriever(
        repo, cjk_short_scoring="bm25", record_access=False, autowarm=False, **kwargs,
    )


def _ranked(result: dict[str, Any]) -> list[tuple[str, float]]:
    return [(row["id"], row["score"]) for row in result["results"]]


# --- admitted ids cached per generation ----------------------------------------


def test_second_search_reuses_admitted_ids(tmp_path: Path, settled_now: None) -> None:
    repo = _vault(tmp_path, private=3)
    retriever = _retriever(repo)
    first = retriever.search(QUERY, limit=10)
    assert cjk_joint_admission.CACHE.misses == 1 and cjk_joint_admission.CACHE.hits == 0
    calls: list[str] = []
    real_get = repo.get

    def counting_get(memory_id: str) -> Any:
        calls.append(memory_id)
        return real_get(memory_id)

    repo.get = counting_get  # type: ignore[method-assign]
    second = _retriever(repo).search(QUERY, limit=10)
    assert cjk_joint_admission.CACHE.hits == 1
    assert _ranked(first) == _ranked(second)
    # The admission read no memory file; only the returned hits were read.
    assert set(calls) <= {row["id"] for row in second["results"]}


def test_cache_holds_ids_only_and_is_bounded() -> None:
    cache = cjk_joint_admission.AdmittedIdCache(max_entries=2)
    assert cache.max_entries == 2
    assert cjk_joint_admission.MAX_ENTRIES == 32


def test_cache_bound_and_values(tmp_path: Path, settled_now: None) -> None:
    repo = _vault(tmp_path)
    cache = cjk_joint_admission.AdmittedIdCache(max_entries=2)
    for key in ("k1", "k2", "k3"):
        cache.admitted_ids(repo, _not_private, key=key)
    assert len(cache) == 2
    for value in cache.values():
        assert isinstance(value, frozenset)
        assert all(isinstance(item, str) for item in value)
    assert cache.values()[-1] == frozenset({"a", "b", "d"})


@pytest.mark.parametrize("change", ["edit", "add", "delete", "replace"])
def test_any_memory_file_change_invalidates(
    tmp_path: Path, settled_now: None, change: str,
) -> None:
    repo = _vault(tmp_path)
    cache = cjk_joint_admission.AdmittedIdCache()
    assert cache.admitted_ids(repo, _not_private, key="k") == {"a", "b", "d"}
    path = repo.memories_dir / "b.md"
    if change == "edit":
        path.write_text(path.read_text(encoding="utf-8").replace(
            "privacy: public", "privacy: local-private"), encoding="utf-8")
        want = {"a", "d"}
    elif change == "add":
        repo.add("E", f"备份 {FILLER}", memory_id="e", privacy="public")
        want = {"a", "b", "d", "e"}
    elif change == "delete":
        path.unlink()
        want = {"a", "d"}
    else:
        text = path.read_text(encoding="utf-8").replace("privacy: public", "privacy: shared")
        staged = repo.memories_dir / "b.tmp"
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, path)
        want = {"a", "b", "d"}
    assert cache.admitted_ids(repo, _not_private, key="k") == want
    assert cache.misses == 2 and cache.hits == 0


def test_catalog_change_invalidates(
    tmp_path: Path, settled_now: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _vault(tmp_path)
    database = tmp_path / "catalog.sqlite3"
    database.write_bytes(b"one")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    before = cjk_joint_admission.generation(repo)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    switched = cjk_joint_admission.generation(repo)
    database.write_bytes(b"two!")
    written = cjk_joint_admission.generation(repo)
    Path(str(database) + "-wal").write_bytes(b"wal")
    wal = cjk_joint_admission.generation(repo)
    digests = [g.digest for g in (before, switched, written, wal) if g is not None]
    assert len(set(digests)) == 4


def test_generation_is_stable_without_change(tmp_path: Path) -> None:
    repo = _vault(tmp_path)
    first = cjk_joint_admission.generation(repo)
    second = cjk_joint_admission.generation(repo)
    assert first is not None and second is not None
    assert first.digest == second.digest
    assert first.memory_ids == ["a", "b", "d"]


def test_recent_files_are_not_stored(tmp_path: Path) -> None:
    # Default racy window: files written just now are computed, never stored.
    repo = _vault(tmp_path)
    cache = cjk_joint_admission.AdmittedIdCache()
    assert cache.admitted_ids(repo, _not_private, key="k") == {"a", "b", "d"}
    assert len(cache) == 0


def test_no_key_means_no_cache(tmp_path: Path, settled_now: None) -> None:
    repo = _vault(tmp_path)
    cache = cjk_joint_admission.AdmittedIdCache()
    cache.admitted_ids(repo, _not_private, key=None)
    cache.admitted_ids(repo, _not_private, key=None)
    assert len(cache) == 0 and cache.misses == 2


def test_admit_without_key_is_not_cached(tmp_path: Path, settled_now: None) -> None:
    repo = _vault(tmp_path)
    _retriever(repo, admit=_not_private).search(QUERY, limit=10)
    _retriever(repo, admit=_not_private).search(QUERY, limit=10)
    assert len(cjk_joint_admission.CACHE) == 0


def test_parameters_are_part_of_the_key(tmp_path: Path, settled_now: None) -> None:
    repo = _vault(tmp_path, private=2)
    wide = _retriever(repo, admit=lambda _doc: True, admit_key="all")
    narrow = _retriever(repo, admit=_not_private, admit_key="no-private")
    wide.search(QUERY, limit=10)
    narrow_result = narrow.search(QUERY, limit=10)
    assert len(cjk_joint_admission.CACHE) == 2
    stored = sorted(cjk_joint_admission.CACHE.values(), key=len)
    assert stored == [frozenset({"a", "b", "d"}), frozenset({"a", "b", "d", "p0", "p1"})]
    assert {row["id"] for row in narrow_result["results"]} <= {"a", "b", "d"}
    _retriever(repo, admit=_not_private, admit_key="no-private").search(
        QUERY, limit=10, tenant="other",
    )
    assert len(cjk_joint_admission.CACHE) == 3


def test_pending_transaction_admits_nothing_and_is_not_cached(
    tmp_path: Path, settled_now: None,
) -> None:
    repo = _vault(tmp_path)
    cache = cjk_joint_admission.AdmittedIdCache()
    repo.pending_path.parent.mkdir(parents=True, exist_ok=True)
    repo.pending_path.write_text("{}", encoding="utf-8")
    assert cache.admitted_ids(repo, _not_private, key="k") == frozenset()
    assert len(cache) == 0


def test_admission_reads_through_parse_cache(tmp_path: Path, settled_now: None) -> None:
    repo = _vault(tmp_path, private=2)
    cache = parse_cache.configure(repo.root, True)
    assert cache is not None
    try:
        _retriever(repo).search(QUERY, limit=10)
        assert cache.misses >= 5
        cjk_joint_admission.CACHE.clear()
        hits = cache.hits
        _retriever(repo).search(QUERY, limit=10)
        assert cache.hits >= hits + 5
    finally:
        parse_cache.configure(repo.root, False)


def test_mcp_clearance_path_caches_by_clearance(
    tmp_path: Path, settled_now: None, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _vault(tmp_path, private=2)
    config = repo.read_config()
    config["search"] = {"fts": {"cjk_short_scoring": "bm25"}}
    repo.configure(config)
    pages = []
    for clearance in ("public,shared", "public,shared", "public"):
        gateway = Gateway(repo.root, clearance=clearance, fleet_compat=False)
        page, is_error = _call_tool(gateway, "memory_search", {"query": QUERY, "limit": 10},
                                    capsys=capsys)
        assert not is_error, page
        pages.append(page)
    assert json.dumps(pages[0], sort_keys=True) == json.dumps(pages[1], sort_keys=True)
    assert cjk_joint_admission.CACHE.hits >= 1
    stored = sorted(cjk_joint_admission.CACHE.values(), key=len)
    assert stored == [frozenset({"a", "b"}), frozenset({"a", "b", "d"})]


# --- Minor 1: the cap counts visible sections only -----------------------------


@pytest.mark.parametrize("fleet", [False, True])
def test_hidden_memory_never_pushes_the_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fleet: bool,
) -> None:
    # Review #2 probe ``cap.py`` A: cap 3, three visible one-section memories,
    # then one local-private memory with no query term.
    def page(with_private: bool) -> dict[str, Any]:
        repo = _vault(tmp_path / f"{fleet}-{with_private}")
        if with_private:
            repo.add("P", f"unrelated {FILLER}", memory_id="p", privacy="local-private")
        config = repo.read_config()
        config["search"] = {"fts": {"cjk_short_scoring": "bm25",
                                    "cjk_short_scoring_max_sections": 3}}
        repo.configure(config)
        gateway = Gateway(repo.root, clearance="public,shared", fleet_compat=fleet)
        result, is_error = _call_tool(gateway, "memory_search",
                                      {"query": QUERY, "limit": 10}, capsys=capsys)
        assert not is_error, result
        return result

    alone, mixed = page(False), page(True)
    assert [r["id"] for r in alone["results"]] == [r["id"] for r in mixed["results"]]
    assert alone.get("errors", []) == mixed.get("errors", [])
    assert "cjk_short_scoring_skipped:size" not in mixed.get("errors", [])


def test_visible_sections_over_the_cap_still_skip(tmp_path: Path) -> None:
    repo = _vault(tmp_path, private=2)
    result = _retriever(repo, admit=_not_private, cjk_short_scoring_max_sections=2).search(
        QUERY, limit=10,
    )
    assert "cjk_short_scoring_skipped:size" in result["errors"]
    fits = _retriever(repo, admit=_not_private, cjk_short_scoring_max_sections=3).search(
        QUERY, limit=10,
    )
    assert fits["errors"] == []


# --- Minor 3: retrieval_health -------------------------------------------------


@pytest.mark.parametrize("skip", ["size", "admission"])
def test_health_never_counts_a_skip_as_source_error(skip: str) -> None:
    # A designed skip returned the original (correct) order: no reason, so the
    # health equals the one without it; the skip stays countable in ``errors``.
    base = {"mode": "fts", "degraded": False, "results": [{"id": "a"}]}
    plain = health.from_memory_search({**base, "errors": []}, requested_mode="fts")
    payload = {**base, "errors": [f"cjk_short_scoring_skipped:{skip}"]}
    out = health.from_memory_search(payload, requested_mode="fts")
    assert out == plain
    assert not any(reason.startswith("source_error") for reason in out["reasons"])
    assert out["mode"] == "full" and out["confidence"] == "high"


def test_health_skip_does_not_hide_semantic_empty() -> None:
    base = {"mode": "hybrid", "degraded": True, "results": [{"id": "a"}],
            "model_versions": {"embedding": "x"}}
    plain = health.from_memory_search({**base, "errors": []}, requested_mode="hybrid")
    skipped = health.from_memory_search(
        {**base, "errors": ["cjk_short_scoring_skipped:size"]}, requested_mode="hybrid",
    )
    assert skipped == plain
    assert "semantic_empty" in skipped["reasons"]


def test_reason_table_is_unchanged_by_the_skip() -> None:
    # qdrant-recall-v1 fixes the reason table; the skip adds no code.
    assert not any("cjk" in code for code in health.REASON_CODES)
    with pytest.raises(ValueError):
        health.check_reason("cjk_short_scoring_skipped:size")


# --- error text ------------------------------------------------------------------


@pytest.mark.parametrize("config", [{"search": "x"}, {"search": [1]}, {"search": {"fts": "x"}}])
def test_non_mapping_error_names_the_shape(config: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="search and search.fts must be mappings"):
        cjk_scoring.config_cjk_short_scoring(config)
    with pytest.raises(ValueError, match="search and search.fts must be mappings"):
        cjk_scoring.config_max_sections(config)
