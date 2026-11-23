"""QMD query rows expose step scores only when the payload actually has them."""

from __future__ import annotations

from memfw_adapter_qmd.query_scores import QMD_VERSION_PIN, step_scores


def test_present_scores_are_kept_and_missing_ones_are_named() -> None:
    assert QMD_VERSION_PIN == "2.5.3"
    full = step_scores(
        {"file": "made-up.md", "scores": {"bm25": 1.5, "vector": 0.2, "rrf": 0.01, "rerank": 0.8}}
    )
    assert full["absent"] == ()
    assert full["bm25"] == 1.5
    assert full["rerank"] == 0.8
    bare = step_scores({"file": "made-up.md", "score": 0.4})
    assert bare["bm25"] is None
    assert bare["vector"] is None
    assert bare["rrf"] is None
    assert bare["rerank"] is None
    assert bare["absent"] == ("bm25", "vector", "rrf", "rerank")
    assert "made-up" not in str(bare["absent"])
