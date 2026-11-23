"""Layered eval tool: rotation, exact McNemar, segmented timing, no held-out leak."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.banks.split import split_of
from eval.tool.arms import rotate
from eval.tool.fuse import rrf_ids
from eval.tool.lexical import LexicalIndex
from eval.tool.runner import fit_arm_weights, run_questions
from eval.tool.stats import exact_mcnemar

BASELINE = {
    "name": "memory",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}
HOP = {**BASELINE, "name": "memory-hop", "multihop": True}


def test_exact_mcnemar_matches_the_binomial_sum() -> None:
    assert exact_mcnemar(0, 0) == 1.0
    assert exact_mcnemar(1, 0) == 1.0
    # C(6, 5) = 6. Points with C(6, k) <= 6 are k = 0, 1, 5, 6. Sum = 14. 14/64.
    assert exact_mcnemar(5, 1) == pytest.approx(14 / 64)
    assert exact_mcnemar(3, 3) == 1.0
    with pytest.raises(ValueError):
        exact_mcnemar(True, 0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        exact_mcnemar(-1, 0)


def test_rrf_rank_starts_at_one() -> None:
    assert rrf_ids([("memory", ["a", "b"])], {}, limit=2) == ["a", "b"]
    fused = rrf_ids([("memory", ["b"]), ("bm25s", ["b", "a"])], {}, limit=2)
    assert fused[0] == "b"


def test_rotation_changes_only_the_run_order() -> None:
    names = ["memory", "memory-hop", "memory-qdrant"]
    assert rotate(names, 0) == names
    assert rotate(names, 1) == ["memory-hop", "memory-qdrant", "memory"]
    assert rotate(names, 3) == names


def test_held_out_is_not_retrieved_and_fit_refuses_it_first() -> None:
    dev = _question(_id_in_bucket("dev"), "ordinary")
    held = _question(_id_in_bucket("held-out"), "ordinary")
    seen: list[str] = []

    class Guard(list):
        def __iter__(self):
            seen.append("iter")
            return super().__iter__()

    with pytest.raises(ValueError, match="^split$"):
        fit_arm_weights(Guard(), [BASELINE], split="held-out")
    assert seen == []

    backend = _Scripted({(dev["id"], "memory"): ["mem:dev"], (held["id"], "memory"): ["mem:held"]})
    summary = run_questions([dev, held], [BASELINE], backend, split="dev", k=10)
    assert backend.queried == [dev["id"]]
    assert summary["n"] == 1
    assert held["id"] not in json.dumps(summary)
    assert held["query"] not in json.dumps(summary)


def test_note_wins_do_not_count_as_memory_wins() -> None:
    question = _question(
        "ordinary-0000",
        "ordinary",
        memory=["mem:gold"],
        notes=["kh:catalog/n.md#Current"],
    )
    backend = _Scripted(
        {
            (question["id"], "memory"): ["mem:gold"],
            (question["id"], "memory-hop"): ["kh:catalog/n.md#Current", "mem:other"],
        }
    )
    summary = run_questions([question], [BASELINE, HOP], backend, split="all", k=10)
    pairs = {item["source"]: item for item in summary["pairs"]}
    assert pairs["overall"]["plus"] == 0
    assert pairs["overall"]["minus"] == 0
    assert pairs["memory"]["plus"] == 0
    assert pairs["memory"]["minus"] == 1
    assert pairs["notes"]["plus"] == 1
    assert pairs["notes"]["minus"] == 0


def test_timing_segments_and_qdrant_degradation() -> None:
    question = _question("ordinary-0001", "ordinary")
    arm = {**BASELINE, "name": "memory-qdrant", "qdrant": True}
    backend = _Scripted({(question["id"], "memory-qdrant"): ["mem:gold"]})
    summary = run_questions([question], [arm], backend, split="all", k=10)
    timing = summary["arms"]["memory-qdrant"]["timing_ms"]
    for name in ("encode", "retrieve", "fuse", "rerank", "total"):
        assert timing[name]["n"] == 1
        assert timing[name]["p50"] >= 0
    assert summary["arms"]["memory-qdrant"]["degraded"]["reasons"]["qdrant_unavailable"] == 1
    assert "mem:gold" not in json.dumps(summary)


def test_multihop_finds_the_alias_the_memory_arm_misses(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_mini_bank(root)
    index = LexicalIndex(root)
    question = {
        "id": "alias-0000",
        "category": "alias",
        "query": "How many filaments does the evening card use?",
        "intent": "alias",
        "gt_memory": ["mem:alias-0000-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["alias"],
    }
    summary = run_questions(
        [question],
        [BASELINE, HOP],
        index,
        split="all",
        k=10,
        results_dir=tmp_path / "out",
    )
    pairs = {item["source"]: item for item in summary["pairs"]}
    assert pairs["memory"]["plus"] == 1
    assert pairs["memory"]["minus"] == 0
    items = (tmp_path / "out" / "items.jsonl").read_text(encoding="utf-8")
    assert "alias-0000" in items
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "eval-tool-v1"
    assert manifest["memfw_version"]
    names = {row["name"] for row in manifest["adapters"]}
    assert "lexical-memory" in names
    assert "qdrant" in names


def _question(
    question_id: str,
    category: str,
    *,
    memory: list[str] | None = None,
    notes: list[str] | None = None,
) -> dict:
    intents = {"ordinary": "lookup", "alias": "alias", "stale": "staleness"}
    return {
        "id": question_id,
        "category": category,
        "query": f"UNIQUE-QUERY-{question_id}",
        "intent": intents[category],
        "gt_memory": memory or ["mem:gold"],
        "gt_notes": notes or [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": [category],
    }


def _id_in_bucket(bucket: str) -> str:
    for index in range(10000):
        question_id = f"ordinary-{index:04d}"
        if split_of(question_id) == bucket:
            return question_id
    raise AssertionError(bucket)


class _Scripted:
    def __init__(self, table: dict[tuple[str, str], list[str]]) -> None:
        self.table = table
        self.queried: list[str] = []

    def retrieve(self, question: dict, arm: dict) -> list[dict]:
        self.queried.append(question["id"])
        ids = self.table[(question["id"], arm["name"])]
        channels = [{"name": "memory", "hits": [{"id": item, "status": "current"} for item in ids]}]
        if arm.get("qdrant"):
            channels.append({"name": "qdrant", "hits": [], "reason": "qdrant_unavailable"})
        return channels


def _write_mini_bank(root: Path) -> None:
    vault = root / "vault"
    vault.mkdir(parents=True)
    (vault / "alias-0000-new.md").write_text(
        "---\n"
        "id: mem:alias-0000-new\n"
        "status: current\n"
        "---\n"
        "# Cinder Spiral\n"
        "Cinder Spiral keeps four coils.\n",
        encoding="utf-8",
    )
    (vault / "other.md").write_text(
        "---\nid: mem:other-new\nstatus: current\n---\n# Other\nOther uses 9 filaments.\n",
        encoding="utf-8",
    )
    (root / "aliases.json").write_text(
        json.dumps(
            {
                "schema": "eval-bank-aliases-v1",
                "items": [
                    {
                        "question_id": "alias-0000",
                        "alias": "evening card",
                        "canonical": "Cinder Spiral",
                        "memory_id": "mem:alias-0000-new",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    notes = root / "notes" / "catalog"
    notes.mkdir(parents=True)
    (root / "conversations").mkdir()
