"""Default fusion weights leave the current RRF order unchanged."""

from __future__ import annotations

import pytest

from memfw.recall.fusion import rrf_fuse
from memfw.retrieval.fusion_weights import fit_weights, weights_for


def test_default_weights_match_unweighted_order() -> None:
    lists = [("fts", ["a", "b", "c"]), ("qmd", ["b", "c", "d"]), ("bm25", ["c", "a"])]
    names = [name for name, _ids in lists]
    plain = [hit.memory_id for hit in rrf_fuse(lists)]
    weighted = [
        hit.memory_id for hit in rrf_fuse(lists, weights=weights_for("fast", names))
    ]
    assert weighted == plain
    balanced = weights_for("balanced", names)
    accurate = weights_for("accurate", names)
    assert balanced == accurate == {name: 1.0 for name in names}


def test_fit_refuses_non_dev_and_keeps_defaults_without_ranx() -> None:
    with pytest.raises(ValueError):
        fit_weights({}, split="held-out")
    fitted = fit_weights({}, split="dev")
    assert fitted["weights"] == {"fts": 1.0, "conversations": 1.0}
    assert fitted["reason"] in {"ranx_unavailable", "ranx_unused"}
    assert fitted["split"] == "dev"
