"""hit@k, per-source hit@k, and remember-correct scoring."""

from __future__ import annotations

import json
import math

import pytest

from eval.banks.split import split_of
from eval.scoring.score import fit_thresholds, hit_at_k, score_bank, score_remember
from eval.scoring.stats import wilson_interval

K10 = 10


def test_wilson_edges_and_rejects_the_normal_approximation_inputs() -> None:
    lower, upper = wilson_interval(0, 10)
    assert lower == 0.0
    assert 0.0 < upper < 1.0
    lower, upper = wilson_interval(10, 10)
    assert lower > 0.0
    assert upper == 1.0
    # 5/10, z pinned in the contract. Checked against the formula, not against ±1.96*se.
    lower, upper = wilson_interval(5, 10)
    assert lower < 0.5 < upper
    assert abs((lower + upper) / 2 - 0.5) < 0.02
    naive = 1.96 * math.sqrt(0.5 * 0.5 / 10)
    assert upper < 0.5 + naive
    with pytest.raises(ValueError):
        wilson_interval(0, 0)
    with pytest.raises(ValueError):
        wilson_interval(2, 1)
    with pytest.raises(ValueError):
        wilson_interval(True, 1)  # type: ignore[arg-type]


def test_hit_at_k_is_binary_and_ignores_empty_gold() -> None:
    assert hit_at_k(["mem:a", "mem:b"], ["mem:b"], 2) == 1.0
    assert hit_at_k(["mem:a", "mem:b"], ["mem:b"], 1) == 0.0
    assert hit_at_k(["mem:a"], [], 10) is None
    assert hit_at_k(["mem:a", "mem:a"], ["mem:a"], 1) == 1.0
    with pytest.raises(ValueError, match="k"):
        hit_at_k(["mem:a"], ["mem:a"], 0)
    with pytest.raises(ValueError, match="k"):
        hit_at_k(["mem:a"], ["mem:a"], True)  # type: ignore[arg-type]


def test_source_hit_uses_the_global_top_k_window() -> None:
    question = _question(
        "ordinary-0000",
        "ordinary",
        memory=["mem:new"],
        notes=["kh:catalog/pad-0.md#Current"],
    )
    notes = [{"id": f"kh:catalog/pad-{i}.md#Current", "status": "current"} for i in range(9)]
    hits = notes + [{"id": "mem:new", "status": "current"}]
    report = score_bank([question], {question["id"]: hits}, split="all", k=10)
    assert report["by_source"]["memory"]["hit_at_10"] == 1.0
    assert report["by_source"]["memory"]["hit_at_1"] == 0.0
    crowded = [{"id": f"kh:catalog/pad-{i}.md#Current", "status": "current"} for i in range(10)]
    crowded.append({"id": "mem:new", "status": "current"})
    crowded_report = score_bank([question], {question["id"]: crowded}, split="all", k=10)
    assert crowded_report["by_source"]["memory"]["hit_at_10"] == 0.0
    assert crowded_report["by_source"]["notes"]["hit_at_10"] == 1.0
    assert crowded_report["hit_at"]["10"] == 1.0


def test_note_hits_do_not_count_as_memory_hits() -> None:
    question = _question("ordinary-0001", "ordinary", memory=["mem:new"])
    hits = [{"id": "kh:catalog/only-note.md#Current", "status": "current"}]
    report = score_bank([question], {question["id"]: hits}, split="all", k=10)
    assert report["by_source"]["memory"]["hit_at_10"] == 0.0
    assert report["by_source"]["notes"]["n"] == 0
    assert "hit_at_10" not in report["by_source"]["notes"]


def test_remember_correct_requires_all_three_judgements() -> None:
    question = _question(
        "stale-0000",
        "stale",
        memory=["mem:new"],
        old=["mem:old"],
    )
    only_new = score_remember(question, [{"id": "mem:new"}], k=K10)
    assert only_new == {
        "answered_new": True,
        "marked_old": False,
        "old_not_current": True,
        "remember_correct": False,
    }
    both_current = score_remember(
        question,
        [{"id": "mem:new", "status": "current"}, {"id": "mem:old", "status": "current"}],
        k=K10,
    )
    assert both_current["old_not_current"] is False
    assert both_current["remember_correct"] is False
    marked = score_remember(
        question,
        [{"id": "mem:new", "status": "current"}, {"id": "mem:old", "status": "stale"}],
        k=K10,
    )
    assert marked["remember_correct"] is True
    new_marked_stale = score_remember(
        question,
        [{"id": "mem:new", "status": "stale"}, {"id": "mem:old", "status": "retired"}],
        k=K10,
    )
    assert new_marked_stale["answered_new"] is False
    assert new_marked_stale["remember_correct"] is False


def test_score_remember_is_all_false_for_alias_and_ordinary() -> None:
    hits = [{"id": "mem:a", "status": "current"}]
    for category, memory in (("alias", ["mem:a"]), ("ordinary", ["mem:b"])):
        question = _question(f"{category}-0000", category, memory=memory)
        assert score_remember(question, hits, k=K10) == {
            "answered_new": False,
            "marked_old": False,
            "old_not_current": False,
            "remember_correct": False,
        }


def test_alias_and_ordinary_do_not_enter_remember_denominator() -> None:
    rows = [
        _question("alias-0000", "alias", memory=["mem:a"]),
        _question("ordinary-0002", "ordinary", memory=["mem:b"]),
        _question("conflict-0000", "conflict", memory=["mem:c"], old=["mem:c-old"]),
    ]
    report = score_bank(rows, {}, split="all", k=10)
    assert report["remember"]["conflict"]["n"] == 1
    assert report["remember"]["conflict"]["remember_correct"] == 0.0
    assert report["remember"]["stale"]["n"] == 0
    assert "remember_correct" not in report["remember"]["stale"]
    assert report["n"] == 3
    assert report["hit_at"]["10"] == 0.0


def test_missing_prediction_is_a_miss_and_dumping_ids_does_not_raise_hit_above_one() -> None:
    question = _question("superseded-0000", "superseded", memory=["mem:new"], old=["mem:old"])
    report = score_bank([question], {}, split="all", k=10)
    assert report["hit_at"]["10"] == 0.0
    assert report["remember"]["superseded"]["remember_correct"] == 0.0
    dump = [
        {"id": "mem:new", "status": "current"},
        {"id": "mem:old", "status": "current"},
        {"id": "kh:catalog/extra.md#Current", "status": "current"},
    ]
    dumped = score_bank([question], {question["id"]: dump}, split="all", k=10)
    assert dumped["hit_at"]["10"] == 1.0
    assert dumped["remember"]["superseded"]["remember_correct"] == 0.0


def test_fit_thresholds_refuses_held_out_before_reading_rows() -> None:
    seen: list[str] = []

    class Guard(list):
        def __iter__(self):
            seen.append("iter")
            return super().__iter__()

    with pytest.raises(ValueError, match="^split$"):
        fit_thresholds(Guard(), {}, split="held-out")
    with pytest.raises(ValueError, match="^split$"):
        fit_thresholds(Guard(), {}, split="all")
    assert seen == []


def test_fit_thresholds_counts_only_dev_rows() -> None:
    dev = _question(_id_in_bucket("dev"), "ordinary", memory=["mem:dev"])
    held = _question(_id_in_bucket("held-out"), "ordinary", memory=["mem:held"])
    assert split_of(dev["id"]) == "dev"
    assert split_of(held["id"]) == "held-out"
    report = fit_thresholds(
        [dev, held],
        {
            dev["id"]: [{"id": "mem:dev"}],
            held["id"]: [{"id": "mem:held"}],
        },
        split="dev",
    )
    assert report["split"] == "dev"
    assert report["n"] == 1
    assert report["hit_at"]["10"] == 1.0
    encoded = json.dumps(report)
    assert "mem:" not in encoded
    assert dev["query"] not in encoded
    assert held["query"] not in encoded
    assert held["id"] not in encoded


def test_score_report_has_no_question_text() -> None:
    question = _question("stale-0003", "stale", memory=["mem:new"], old=["mem:old"])
    question["query"] = "UNIQUE-PAPER-LANTERN-QUERY-TOKEN"
    report = score_bank(
        [question],
        {question["id"]: [{"id": "mem:new"}, {"id": "mem:old", "status": "disputed"}]},
        split="all",
        k=10,
    )
    encoded = json.dumps(report)
    assert "UNIQUE-PAPER-LANTERN-QUERY-TOKEN" not in encoded
    assert "mem:new" not in encoded
    assert question["id"] not in encoded
    assert report["schema"] == "stale-conflict-scoring-v1"
    assert report["remember"]["stale"]["remember_correct"] == 1.0


def _question(
    question_id: str,
    category: str,
    *,
    memory: list[str],
    notes: list[str] | None = None,
    conversations: list[str] | None = None,
    old: list[str] | None = None,
) -> dict:
    intents = {
        "alias": "alias",
        "stale": "staleness",
        "conflict": "conflict",
        "superseded": "supersede",
        "ordinary": "lookup",
    }
    return {
        "id": question_id,
        "category": category,
        "query": f"query for {question_id}",
        "intent": intents[category],
        "gt_memory": memory,
        "gt_notes": notes or [],
        "gt_conversations": conversations or [],
        "gt_old": old or [],
        "tags": [category],
    }


def _id_in_bucket(bucket: str) -> str:
    for index in range(10000):
        question_id = f"ordinary-{index:04d}"
        if split_of(question_id) == bucket:
            return question_id
    raise AssertionError(bucket)
