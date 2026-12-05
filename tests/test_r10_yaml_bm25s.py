"""A warmed standalone BM25S search identifies an unreadable request configuration."""

from pathlib import Path

import pytest
from memfw_adapter_bm25s import factory

from memfw.core.repository import Repository
from memfw.ports import ProviderUnavailable, RecallBudget
from memfw.recall import Coordinator, FilterPolicy


def test_warmed_bm25s_maps_read_error_before_returning_cached_hits(tmp_path: Path) -> None:
    pytest.importorskip("bm25s")
    pytest.importorskip("jieba")
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Fixture", memory_id="fixture", privacy="public")
    provider = factory({"vault": str(repo.root), "data_dir": str(tmp_path / "index")})

    def query() -> list[str]:
        return [row.ref for row in provider.search(
            "Calibration", limit=5, budget=RecallBudget(), tenant="", as_of=None,
        )]

    assert query() == ["fixture"]
    repo.config_path.write_bytes(b"\xff")
    with pytest.raises(ProviderUnavailable, match="^config_error$") as caught:
        query()
    assert caught.value.code == "config_error"
    report = Coordinator([provider], resolvers={}).search("Calibration", policy=FilterPolicy())
    metrics = report.metrics.as_dict()["providers"][0]
    assert (metrics["status"], metrics["reason"]) == ("unavailable", "config_error")
