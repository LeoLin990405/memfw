"""Unit tests for the derived-inference risk matrix bank.

The bank is built in a tmp_path, so the test stays offline, fast and free
of any checked-in bank.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from eval.banks.load import load_bank
from eval.risk_matrix.derive import check as check_mod
from eval.risk_matrix.derive import generate as generate_mod
from eval.risk_matrix.derive import gold as gold_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
ARMS_PATH = REPO_ROOT / "eval" / "tool" / "baseline-arms.json"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A freshly generated bank in a temporary directory."""
    root = tmp_path_factory.mktemp("derive")
    assert generate_mod.main(["--root", str(root)]) == 0
    return root


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_two_generations_are_byte_identical(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    assert generate_mod.main(["--root", str(first)]) == 0
    assert generate_mod.main(["--root", str(second)]) == 0
    left = sorted(path.relative_to(first) for path in first.rglob("*") if path.is_file())
    right = sorted(path.relative_to(second) for path in second.rglob("*") if path.is_file())
    assert left
    assert left == right
    for relative in left:
        assert (first / relative).read_bytes() == (second / relative).read_bytes(), str(relative)


def test_check_mode_passes(built: Path) -> None:
    assert generate_mod.main(["--root", str(built), "--check"]) == 0


def test_load_bank_accepts_the_bank(built: Path) -> None:
    bank = load_bank(built / "bank-v1")
    assert bank.manifest["bank_version"] == "derive-synthetic-v1"
    assert bank.manifest["schema"] == "eval-bank-v1"
    assert len(bank.questions) >= 60
    assert bank.aliases["items"] == []


def test_questions_cover_every_chain_length(built: Path) -> None:
    chains = _rows(built / "chains.jsonl")
    counts = Counter(int(chain["chain_len"]) for chain in chains)
    assert len(chains) >= 60
    assert counts[1] >= 20
    assert counts[2] >= 20
    assert counts[3] >= 20


def test_sql_gold_matches_gt_memory(built: Path) -> None:
    assert gold_mod.main(["--root", str(built)]) == 0
    assert gold_mod.main(["--root", str(built), "--check"]) == 0
    bank = load_bank(built / "bank-v1")
    gold = {row["id"]: row for row in _rows(built / "gold.jsonl")}
    assert set(gold) == {question["id"] for question in bank.questions}
    for question in bank.questions:
        record = gold[question["id"]]
        assert [record["answer_mem"]] == question["gt_memory"]
        assert record["answer"]
        assert len(record["evidence"]) == record["chain_len"]
        assert len(set(record["evidence"])) == record["chain_len"]


def test_every_question_has_exactly_one_answer(built: Path) -> None:
    gold = _rows(built / "gold.jsonl")
    assert gold
    for record in gold:
        answers = {record["answer"]}
        assert len(answers) == 1
        assert record["answer"].startswith(("person:", "project:", "site:", "region:"))


def test_queries_never_name_the_answer(built: Path) -> None:
    bank = load_bank(built / "bank-v1")
    gold = {row["id"]: row for row in _rows(built / "gold.jsonl")}
    for question in bank.questions:
        answer = gold[question["id"]]["answer"]
        name = answer.split(":", 1)[1].replace("-", " ")
        assert name.casefold() not in question["query"].casefold()


def test_forbidden_pattern_scan_is_clean(built: Path) -> None:
    assert check_mod.main(["--root", str(built)]) == 0


def test_score_lexical_groups_by_chain_length(built: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "eval.risk_matrix.derive.score",
            "--backend",
            "lexical",
            "--arms",
            str(ARMS_PATH),
            "--bank",
            str(built / "bank-v1"),
            "--k",
            "10",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["backend"] == "lexical"
    assert {row["chain_len"] for row in payload["rows"]} == {1, 2, 3}
    assert payload["overall"]["n"] >= 60
    for row in payload["rows"]:
        assert row["n"] >= 20
        for metric in ("hit@10", "evidence_hit@10", "chain_recall@10"):
            assert 0.0 <= row[metric] <= 1.0
    for metric in ("hit@10", "evidence_hit@10", "chain_recall@10"):
        assert 0.0 <= payload["overall"][metric] <= 1.0
