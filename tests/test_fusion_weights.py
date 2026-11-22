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


def test_fit_calls_ranx_when_dev_judgments_are_present() -> None:
    pytest.importorskip("ranx")
    fitted = fit_weights(
        {
            "qrels": {"q1": {"d1": 1}, "q2": {"d2": 1}},
            "runs": {
                "bm25s": {"q1": {"d1": 2.0, "d2": 0.1}, "q2": {"d1": 0.2, "d2": 1.5}},
                "dense": {"q1": {"d1": 0.4, "d2": 1.2}, "q2": {"d1": 1.1, "d2": 0.3}},
            },
        },
        split="dev",
    )
    assert fitted["reason"] == "ranx"
    assert set(fitted["weights"]) == {"bm25s", "dense"}
    assert all(isinstance(value, float) for value in fitted["weights"].values())
    assert weights_for("fast", ("bm25s", "dense")) == {"bm25s": 1.0, "dense": 1.0}
