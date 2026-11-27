"""Kernel baseline on an eval-bank directory. Retrieval goes through RecallKernel."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from eval.banks.split import split_of
from eval.tool.kernel import KernelIndex
from eval.tool.runner import run_questions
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


def test_kernel_indexes_the_boundary_fts_table(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_alias_bank(root)
    index = KernelIndex(root)
    names = {row[0] for row in index.connection.execute("SELECT name FROM sqlite_master")}
    assert "memfw_boundary_fts" in names
    assert type(index.fts_provider).__name__ == "SimpleFtsProvider"


def test_multihop_finds_the_alias_the_fts_arm_misses(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_alias_bank(root)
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
        KernelIndex(root),
        split="all",
        k=10,
        results_dir=tmp_path / "out",
    )
    pairs = {(item["metric"], item["source"]): item for item in summary["pairs"]}
    memory = pairs[("hit_at_10", "memory")]
    assert memory["plus"] == 1
    assert memory["minus"] == 0
    assert memory["p_exact"] == exact_mcnemar(1, 0)
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "eval-baseline-v1"
    assert len(manifest["git_commit"]) == 40
    versions = {row["name"]: row for row in manifest["adapters"]}
    assert versions["fts"]["projection_version"]
    assert versions["qdrant"]["embed_fingerprint"] == "hashed-bow-v1"
    blob = json.dumps(manifest) + json.dumps(summary)
    assert "evening card" not in blob
    assert "mem:alias-0000-new" not in blob


def test_fake_qdrant_does_not_open_a_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("socket")

    monkeypatch.setattr(socket, "socket", refuse)
    root = tmp_path / "bank"
    _write_alias_bank(root)
    index = KernelIndex(root)
    arm = {**BASELINE, "name": "memory-qdrant", "qdrant": True}
    question = {
        "id": "ordinary-0000",
        "category": "ordinary",
        "query": "filaments",
        "intent": "lookup",
        "gt_memory": ["mem:other-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }
    summary = run_questions([question], [arm], index, split="all", k=10)
    reasons = summary["arms"]["memory-qdrant"]["degraded"]["reasons"]
    assert "qdrant_unavailable" not in reasons
    assert summary["arms"]["memory-qdrant"]["hit_at_10"] == 1


def test_missing_bm25s_is_a_reason_and_fts_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse() -> object:
        raise ImportError("bm25s")

    monkeypatch.setattr("eval.tool.kernel._load_bm25s", refuse)
    root = tmp_path / "bank"
    _write_alias_bank(root)
    arm = {**BASELINE, "name": "memory-bm25s", "bm25s": True, "fusion": "rrf"}
    question = {
        "id": "ordinary-0001",
        "category": "ordinary",
        "query": "filaments",
        "intent": "lookup",
        "gt_memory": ["mem:other-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }
    summary = run_questions([question], [arm], KernelIndex(root), split="all", k=10)
    assert summary["arms"]["memory-bm25s"]["degraded"]["reasons"]["bm25s_unavailable"] == 1
    assert summary["arms"]["memory-bm25s"]["hit_at_10"] == 1


def test_old_and_new_can_both_count_as_remember_correct(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_stale_bank(root)
    question = {
        "id": "stale-0000",
        "category": "stale",
        "query": "Glass Court",
        "intent": "staleness",
        "gt_memory": ["mem:stale-0000-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": ["mem:stale-0000-old"],
        "tags": ["stale"],
    }
    summary = run_questions([question], [BASELINE], KernelIndex(root), split="all", k=10)
    remember = summary["arms"]["memory"]["remember_correct"]
    assert remember["n"] == 1
    assert remember["rate"] == 1
    assert remember["by_category"]["stale"]["n"] == 1
    assert remember["by_category"]["stale"]["rate"] == 1


def test_a_note_hit_is_not_a_memory_hit(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_alias_bank(root)
    question = {
        "id": "ordinary-0002",
        "category": "ordinary",
        "query": "lanternwick",
        "intent": "lookup",
        "gt_memory": ["mem:other-new"],
        "gt_notes": ["kh:catalog/n.md#Current"],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }
    summary = run_questions([question], [BASELINE], KernelIndex(root), split="all", k=10)
    arm = summary["arms"]["memory"]
    assert arm["by_source"]["notes"]["hit_at_10"] == 1
    assert arm["by_source"]["memory"]["hit_at_10"] == 0


def test_dev_does_not_retrieve_held_out_and_timing_has_p90(tmp_path: Path) -> None:
    root = tmp_path / "bank"
    _write_alias_bank(root)
    dev = _id_in_bucket("dev")
    held = _id_in_bucket("held-out")
    index = KernelIndex(root)
    seen: list[str] = []
    original = index.retrieve

    def wrapped(question: dict, arm: dict) -> list[dict]:
        seen.append(question["id"])
        return original(question, arm)

    index.retrieve = wrapped  # type: ignore[method-assign]
    ticks = iter(
        [
            0.0,
            0.0,
            0.0,
            0.010,
            0.010,
            0.010,
            0.0,
            0.0,
            0.0,
            0.030,
            0.030,
            0.030,
        ]
    )

    def clock() -> float:
        return next(ticks)

    summary = run_questions(
        [
            _plain(dev, "dev token"),
            _plain(held, "held token"),
        ],
        [BASELINE],
        index,
        split="dev",
        k=10,
        clock=clock,
    )
    assert seen == [dev]
    timing = summary["arms"]["memory"]["timing_ms"]["total"]
    assert timing["p50"] == 10
    assert timing["p90"] == 10
    assert "held token" not in json.dumps(summary)


def test_p90_uses_nearest_rank_on_two_totals() -> None:
    from eval.tool.runner import run_questions as run

    class Scripted:
        def retrieve(self, question: dict, arm: dict) -> list[dict]:
            del question, arm
            return [{"name": "memory", "hits": [{"id": "mem:gold", "status": "current"}]}]

    ticks = iter([0.0, 0.0, 0.0, 0.010, 0.010, 0.010, 0.0, 0.0, 0.0, 0.030, 0.030, 0.030])
    summary = run(
        [_plain("ordinary-0000", "one"), _plain("ordinary-0001", "two")],
        [BASELINE],
        Scripted(),
        split="all",
        k=10,
        clock=lambda: next(ticks),
    )
    timing = summary["arms"]["memory"]["timing_ms"]["total"]
    assert timing["n"] == 2
    assert timing["p50"] == 10
    assert timing["p90"] == 30


def _plain(question_id: str, query: str) -> dict:
    return {
        "id": question_id,
        "category": "ordinary",
        "query": query,
        "intent": "lookup",
        "gt_memory": ["mem:other-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }


def _id_in_bucket(bucket: str) -> str:
    for index in range(10000):
        question_id = f"ordinary-{index:04d}"
        if split_of(question_id) == bucket:
            return question_id
    raise AssertionError(bucket)


def _write_alias_bank(root: Path) -> None:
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
                "items": [
                    {
                        "alias": "evening card",
                        "canonical": "Cinder Spiral",
                        "memory_id": "mem:alias-0000-new",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    notes = root / "notes" / "catalog"
    notes.mkdir(parents=True)
    (notes / "n.md").write_text("# Current\nlanternwick filament.\n", encoding="utf-8")
    (root / "conversations").mkdir()


def _write_stale_bank(root: Path) -> None:
    vault = root / "vault"
    vault.mkdir(parents=True)
    (vault / "new.md").write_text(
        "---\nid: mem:stale-0000-new\nstatus: current\n---\nGlass Court opens at dusk.\n",
        encoding="utf-8",
    )
    (vault / "old.md").write_text(
        "---\nid: mem:stale-0000-old\nstatus: retired\n---\nGlass Court opens at dawn.\n",
        encoding="utf-8",
    )
    (root / "aliases.json").write_text('{"items": []}\n', encoding="utf-8")
