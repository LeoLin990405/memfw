"""Multihop admission precedes candidate statistics and route selection."""

from pathlib import Path
from typing import Any

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.retrieval.multihop import search_multihop


def _vault(tmp_path: Path, rows: dict[str, str]) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    for identifier, body in rows.items():
        repository.add("记录", body, memory_id=identifier, privacy="public")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _signature(payload: dict[str, Any]) -> list[tuple[str, float]]:
    return [(row["id"], row["score"]) for row in payload["results"]]


def test_admission_removes_rows_before_short_cjk_ranking(tmp_path: Path) -> None:
    repository = _vault(tmp_path, {"a-primary": "备份", "b-primary": "迁移"})
    query = "备份 迁移"
    expected = [("a-primary", 0.0), ("b-primary", 0.0)]
    assert _signature(search_multihop(repository, query)) == expected

    for number in range(3):
        repository.add("记录", "备份", memory_id=f"hidden-{number}", privacy="local-private")
    MemoryIndex(repository.index_path).rebuild(repository)

    unfiltered = _signature(search_multihop(repository, query))
    assert [item for item in unfiltered if item[0].endswith("-primary")] == expected[::-1]
    admitted = search_multihop(
        repository, query, candidate_admit=lambda identifier: identifier.endswith("-primary"),
    )
    assert _signature(admitted) == expected


def test_admission_removes_rows_before_expansion_frequencies(tmp_path: Path) -> None:
    repository = _vault(tmp_path, {"anchor": "备 bridge", "follow": "bridge runbook"})
    query = "备"
    expected = [("anchor", 0.0), ("follow", 0.0)]
    clean = search_multihop(repository, query)
    assert clean["degraded"] is False
    assert _signature(clean) == expected
    assert clean["results"][1]["why"] == "expansion"

    for number in range(3):
        repository.add("记录", "bridge", memory_id=f"hidden-{number}", privacy="local-private")
    MemoryIndex(repository.index_path).rebuild(repository)

    unfiltered = search_multihop(repository, query)
    assert unfiltered["degraded"] is True
    assert _signature(unfiltered) == [("anchor", 0.0)]
    admitted = search_multihop(
        repository, query, candidate_admit=lambda identifier: identifier in {"anchor", "follow"},
    )
    assert admitted["degraded"] is False
    assert _signature(admitted) == expected
    assert admitted["results"][1]["why"] == "expansion"


def test_admission_precedes_bare_identifier_fallback(tmp_path: Path) -> None:
    repository = _vault(tmp_path, {"visible": "marker", "marker": "unrelated"})
    default = search_multihop(repository, "marker")
    assert default["route"] == "direct"
    assert _signature(default) == [("marker", 0.0)]

    def admit(identifier: str) -> bool:
        return identifier == "visible"

    filtered = search_multihop(repository, "marker", candidate_admit=admit)
    assert filtered["route"] == "lexical"
    assert _signature(filtered) == [("visible", 0.0)]
    located = search_multihop(repository, "memories/marker.md", candidate_admit=admit)
    assert located["route"] == "direct"
    assert _signature(located) == []
