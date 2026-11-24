"""Judge interface and calibration. No cloud calls."""

from __future__ import annotations

import json

import pytest

from eval.banks.split import split_of
from eval.judge.calibrate import calibrate, fit_prompt
from eval.judge.client import network_disabled
from eval.judge.kappa import cohen_kappa
from eval.judge.schema import apply_model_judgement

RATE = {"usd_per_million_input": 0.2, "usd_per_million_output": 1.1}


def test_kappa_matches_the_hand_count() -> None:
    # a=2, b=1, c=0, d=2. p_o=0.8, p_e=0.48, kappa=0.32/0.52 = 8/13.
    human = [1, 1, 1, 0, 0]
    judge = [1, 1, 0, 0, 0]
    assert cohen_kappa(human, judge) == pytest.approx(8 / 13)
    assert cohen_kappa([1, 1, 1], [1, 1, 1]) == 1.0
    assert cohen_kappa([], []) is None
    with pytest.raises(ValueError):
        cohen_kappa([True], [False])  # type: ignore[list-item]


def test_model_cannot_set_remember_correct_alone() -> None:
    corrected = apply_model_judgement(
        {
            "answered_new": True,
            "marked_old": False,
            "old_not_current": True,
            "remember_correct": True,
            "reason_code": "old_absent",
        }
    )
    assert corrected["remember_correct"] is False
    assert corrected["overridden"] is True


def test_cost_is_printed_before_the_judge_and_hides_the_query() -> None:
    seen: list[str] = []
    label = _label(_dev_id(), "stale", True, True, True)

    def judge(packet: dict) -> dict:
        seen.append("judge")
        assert packet["query"] == "UNIQUE-JUDGE-QUERY"
        return {
            "answered_new": True,
            "marked_old": True,
            "old_not_current": True,
            "remember_correct": True,
            "reason_code": "remember_correct",
        }

    def emit(line: str) -> None:
        seen.append(line)

    report = calibrate(
        [label],
        [_packet(label["id"], "stale")],
        judge,
        rate_card=RATE,
        split="dev",
        emit=emit,
    )
    assert seen[0].startswith("estimate ")
    assert "UNIQUE-JUDGE-QUERY" not in seen[0]
    assert "usd=" in seen[0]
    assert seen[1] == "judge"
    assert report["kappa"] == 1.0
    assert label["id"] not in json.dumps(report["disagreements"])


def test_held_out_labels_do_not_enter_kappa_and_fit_stops_first() -> None:
    dev = _label(_dev_id(), "stale", True, False, True)
    held = _label(_held_id(), "conflict", False, False, False)
    assert split_of(dev["id"]) == "dev"
    assert split_of(held["id"]) == "held-out"
    walked: list[str] = []

    class Guard(list):
        def __iter__(self):
            walked.append("iter")
            return super().__iter__()

    with pytest.raises(ValueError, match="^split$"):
        fit_prompt(Guard(), split="held-out")
    assert walked == []

    def judge(packet: dict) -> dict:
        walked.append(packet["id"])
        return {
            "answered_new": False,
            "marked_old": False,
            "old_not_current": True,
            "remember_correct": False,
            "reason_code": "new_missing",
        }

    report = calibrate(
        [dev, held],
        [_packet(dev["id"], "stale"), _packet(held["id"], "conflict")],
        judge,
        rate_card=RATE,
        split="dev",
        emit=lambda _line: None,
    )
    assert walked == [dev["id"]]
    assert report["n"] == 1
    assert held["id"] not in json.dumps(report)


def test_large_disagreements_are_ids_only() -> None:
    first = _label(_dev_id(0), "stale", True, True, True)
    second = _label(_dev_id(1), "conflict", True, True, True)

    def judge(packet: dict) -> dict:
        if packet["id"] == first["id"]:
            return {
                "answered_new": False,
                "marked_old": False,
                "old_not_current": True,
                "remember_correct": False,
                "reason_code": "new_missing",
            }
        return {
            "answered_new": True,
            "marked_old": True,
            "old_not_current": True,
            "remember_correct": True,
            "reason_code": "remember_correct",
        }

    report = calibrate(
        [first, second],
        [_packet(first["id"], "stale"), _packet(second["id"], "conflict")],
        judge,
        rate_card=RATE,
        split="dev",
        emit=lambda _line: None,
    )
    assert [row["id"] for row in report["disagreements"]] == [first["id"]]
    assert "query" not in report["disagreements"][0]
    assert report["by_category"]["stale"] == 0.0
    assert report["by_category"]["conflict"] == 1.0


def test_prompt_states_omitted_status_and_iff() -> None:
    from eval.judge.calibrate import load_prompt

    text = load_prompt()
    assert text.startswith("prompt-version: minimax-judge-v1\n")
    assert "A hit with no status field is treated as status=current." in text
    assert "remember_correct is true if and only if all three are true." in text


def test_default_transport_does_not_connect() -> None:
    with pytest.raises(ValueError, match="^network_disabled$"):
        network_disabled("https://example.invalid", b"{}")


def _packet(question_id: str, category: str) -> dict:
    return {
        "id": question_id,
        "category": category,
        "query": "UNIQUE-JUDGE-QUERY",
        "gold": {
            "gt_memory": ["mem:new"],
            "gt_notes": [],
            "gt_conversations": [],
            "gt_old": ["mem:old"],
        },
        "hits": [{"id": "mem:new", "status": "current"}],
        "k": 10,
    }


def _label(question_id: str, category: str, new: bool, marked: bool, old_ok: bool) -> dict:
    return {
        "id": question_id,
        "category": category,
        "answered_new": new,
        "marked_old": marked,
        "old_not_current": old_ok,
        "remember_correct": new and marked and old_ok,
    }


def _dev_id(slot: int = 0) -> str:
    return _id_in_bucket("dev", slot)


def _held_id() -> str:
    return _id_in_bucket("held-out", 0)


def _id_in_bucket(bucket: str, slot: int) -> str:
    found = 0
    for index in range(10000):
        question_id = f"stale-{index:04d}"
        if split_of(question_id) == bucket:
            if found == slot:
                return question_id
            found += 1
    raise AssertionError(bucket)
