"""Ablation arms, memory floor, and dev-only selection.

These tests call the shipped runner and the fusion function it calls.
They do not reimplement RRF or McNemar.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.tool.ablation import LAYER_ORDER, choose_combination, layer_pairs
from eval.tool.fuse import fuse_hits
from eval.tool.runner import run_questions
from eval.tool.stats import exact_mcnemar

_ARMS = Path(__file__).resolve().parents[1] / "eval" / "tool" / "ablation-arms.json"


class _Raising(dict):
    def __getitem__(self, key: str) -> Any:
        raise AssertionError("held-out selection read a row")


def _dev_ids(count: int) -> list[str]:
    found: list[str] = []
    number = 0
    while len(found) < count:
        item = f"ordinary-{number:04d}"
        if split_of(item) == "dev":
            found.append(item)
        number += 1
    return found


def _question(question_id: str, gold: str) -> dict[str, Any]:
    return {
        "id": question_id,
        "category": "ordinary",
        "intent": "lookup",
        "query": "How many filaments does the sample use?",
        "gt_memory": [gold],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }


def _bank(tmp_path: Path, questions: list[dict[str, Any]]) -> Any:
    raw = "\n".join(json.dumps(row, sort_keys=True) for row in questions).encode() + b"\n"
    import hashlib

    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "questions.jsonl").write_bytes(raw)
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "bank_version": "synthetic-v1",
                "questions_sha256": hashlib.sha256(raw).hexdigest(),
                "schema": "eval-bank-v1",
                "seed": 1,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "aliases.json").write_text(json.dumps({"items": []}), encoding="utf-8")
    return load_bank(tmp_path)


class _Backend:
    """Hits depend on which channels the arm turned on. No scoring of its own."""

    def result_schema(self) -> str:
        return "eval-baseline-v1"

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        gold = question["gt_memory"][0]
        channels: list[dict[str, Any]] = []
        if arm["memory"]:
            channels.append(
                {"name": "memory", "hits": [{"id": "mem:memory-0001-new", "status": "current"}]}
            )
        if arm["bm25s"]:
            channels.append({"name": "bm25s", "hits": [{"id": gold, "status": "current"}]})
        if arm["qdrant"]:
            channels.append(
                {"name": "qdrant", "hits": [{"id": "mem:qdrant-0001-new", "status": "current"}]}
            )
        return channels


def test_held_out_selection_does_not_read_rows() -> None:
    try:
        choose_combination(_Raising(), split="held-out")
    except ValueError as exc:
        assert str(exc) == "split"
    else:
        raise AssertionError("held-out was accepted")


def test_memory_floor_keeps_memory_slots_then_other_channels() -> None:
    memory = [{"id": f"mem:m-{index}", "status": "current"} for index in range(10)]
    other = [{"id": "mem:adapter-0001-new", "status": "current"}]
    kept = fuse_hits(
        [{"name": "memory", "hits": memory}, {"name": "bm25s", "hits": other}],
        {"fusion": "fill", "weights": {}, "memory_floor": 7},
        10,
    )
    assert [hit["id"] for hit in kept[:7]] == [f"mem:m-{index}" for index in range(7)]
    assert kept[7]["id"] == "mem:adapter-0001-new"
    untouched = fuse_hits(
        [{"name": "memory", "hits": memory}, {"name": "bm25s", "hits": other}],
        {"fusion": "fill", "weights": {}},
        10,
    )
    assert [hit["id"] for hit in untouched] == [f"mem:m-{index}" for index in range(10)]


def test_layer_pairs_use_the_shipped_mcnemar_and_dev_only_choice() -> None:
    bits = {
        "l0-memory": [0, 0],
        "l1-bm25s": [1, 0],
        "l2-qdrant": [1, 0],
        "l3-multihop": [1, 1],
        "l4-all": [1, 1],
    }
    pairs = layer_pairs(bits, split="dev")
    assert [(row["baseline"], row["candidate"], row["plus"], row["minus"]) for row in pairs] == [
        ("l0-memory", "l1-bm25s", 1, 0),
        ("l1-bm25s", "l2-qdrant", 0, 0),
        ("l2-qdrant", "l3-multihop", 1, 0),
        ("l3-multihop", "l4-all", 0, 0),
    ]
    assert pairs[0]["p_exact"] == exact_mcnemar(1, 0)
    assert choose_combination(bits, split="dev") == "l3-multihop"


def test_runner_on_a_loaded_bank_names_the_dev_combination(tmp_path: Path) -> None:
    first, second = _dev_ids(2)
    bank = _bank(
        tmp_path / "bank",
        [
            _question(first, "mem:from-bm25s-0001-new"),
            _question(second, "mem:memory-0001-new"),
        ],
    )
    arms = json.loads(_ARMS.read_text(encoding="utf-8"))
    assert set(LAYER_ORDER) <= {arm["name"] for arm in arms}
    summary = run_questions(
        bank.questions,
        arms,
        _Backend(),
        split="dev",
        k=10,
        results_dir=tmp_path / "out",
        bank_version=str(bank.manifest["bank_version"]),
        questions_sha256=str(bank.manifest["questions_sha256"]),
    )
    assert summary["split"] == "dev"
    assert summary["ablation"]["chosen"] == "l1-bm25s"
    assert [row["plus"] - row["minus"] for row in summary["ablation"]["layers"]][0] > 0
    text = (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
    assert first not in text
    assert second not in text
    held = run_questions(
        bank.questions,
        arms,
        _Backend(),
        split="held-out",
        k=10,
    )
    assert "ablation" not in held
