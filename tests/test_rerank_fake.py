"""Rerank reorders only. Fast tier and a failing model are not required."""

from __future__ import annotations

from memfw.retrieval.rerank import FakeReranker, NullReranker, OverlapReranker, rerank_for_tier

ROWS = (
    {"id": "a", "text": "alpha beta"},
    {"id": "b", "text": "beta"},
    {"id": "c", "text": "gamma"},
)


def test_fast_tier_keeps_order_even_with_a_reranker() -> None:
    ordered = rerank_for_tier("fast", "beta", ROWS, FakeReranker(["c", "b", "a"]))
    assert [row["id"] for row in ordered] == ["a", "b", "c"]


def test_fake_reranker_does_not_add_ids() -> None:
    ordered = FakeReranker(["c", "missing", "a"]).rerank("beta", ROWS)
    assert [row["id"] for row in ordered] == ["c", "a", "b"]


def test_null_and_overlap_keep_the_id_set() -> None:
    assert [row["id"] for row in NullReranker().rerank("beta", ROWS)] == ["a", "b", "c"]
    overlap = OverlapReranker().rerank("beta", ROWS)
    assert sorted(row["id"] for row in overlap) == ["a", "b", "c"]
    assert overlap[0]["id"] in {"a", "b"}
    again = rerank_for_tier("balanced", "beta", ROWS, OverlapReranker())
    assert [row["id"] for row in again] == [row["id"] for row in overlap]
