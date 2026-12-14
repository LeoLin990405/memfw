"""Unit tests for the derived-inference risk matrix bank.

The bank is built in a tmp_path, so the test stays offline, fast and free
of any checked-in bank.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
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
from eval.risk_matrix.derive import score as score_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
ARMS_PATH = REPO_ROOT / "eval" / "tool" / "baseline-arms.json"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A freshly generated bank and SQL-derived gold in a temporary directory."""
    root = tmp_path_factory.mktemp("derive")
    assert generate_mod.main(["--root", str(root)]) == 0
    assert gold_mod.main(["--root", str(root)]) == 0
    return root


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _derive(root: Path) -> dict[str, dict[str, Any]]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(gold_mod.SCHEMA)
        assert gold_mod._load_facts(connection, root / gold_mod.FACTS_NAME) > 0
        return gold_mod.derive(connection)
    finally:
        connection.close()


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


def test_gold_check_detects_tampered_disk_gold(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "tampered"
    shutil.copytree(built, root)
    path = root / gold_mod.GOLD_NAME
    rows = _rows(path)
    rows[0]["answer"] = "person:tampered"
    path.write_text(
        "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    assert gold_mod.main(["--root", str(root), "--check"]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_every_question_has_exactly_one_answer(built: Path) -> None:
    derived = _derive(built)
    assert derived
    for record in derived.values():
        assert record["answer_count"] == 1
        assert record["answer"]
        assert record["answer"].startswith(("person:", "project:", "site:", "region:"))


def test_derive_rejects_multiple_final_step_answers(tmp_path: Path) -> None:
    rows = [
        {
            "kind": "edge",
            "rel": "owns",
            "subject": "person:owner",
            "object": "project:start",
            "mem": "mem:owns-owner-start",
        },
        {
            "kind": "edge",
            "rel": "reports_to",
            "subject": "person:owner",
            "object": "person:alpha",
            "mem": "mem:reports-to-owner-alpha",
        },
        {
            "kind": "edge",
            "rel": "reports_to",
            "subject": "person:owner",
            "object": "person:beta",
            "mem": "mem:reports-to-owner-beta",
        },
        {"kind": "seed", "id": "ambiguous", "chain_len": 2, "start": "project:start"},
    ]
    (tmp_path / gold_mod.FACTS_NAME).write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="ambiguous|multiple"):
        _derive(tmp_path)


def test_queries_never_name_the_answer(built: Path) -> None:
    bank = load_bank(built / "bank-v1")
    gold = {row["id"]: row for row in _rows(built / "gold.jsonl")}
    for question in bank.questions:
        answer = gold[question["id"]]["answer"]
        name = answer.split(":", 1)[1].replace("-", " ")
        assert name.casefold() not in question["query"].casefold()


def test_forbidden_pattern_scan_is_clean(built: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check_mod.main(["--root", str(built)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["files"] == 276
    assert payload["findings"] == []


def test_forbidden_pattern_scan_detects_vault_marker(
    built: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "marked"
    shutil.copytree(built, root)
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (root / "bank-v1" / "vault" / "marked.md").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"][0]["file"] == "bank-v1/vault/marked.md"


def test_check_rejects_empty_bank(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "empty"
    shutil.copytree(built, root)
    for path in root.rglob("*"):
        if path.is_file():
            path.write_bytes(b"")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert any(item.startswith("empty_input:") for item in payload["problems"])


def test_check_rejects_missing_vault(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "no-vault"
    shutil.copytree(built, root)
    shutil.rmtree(root / "bank-v1" / "vault")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert any(item.startswith("missing_input:bank-v1/vault/") for item in payload["problems"])


def test_check_rejects_extra_root_file(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "extra"
    shutil.copytree(built, root)
    (root / "private.txt").write_text("synthetic", encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert "unexpected_input:private.txt" in payload["problems"]


def test_committed_gold_passes_check(capsys: pytest.CaptureFixture[str]) -> None:
    root = Path(check_mod.__file__).resolve().parent
    assert gold_mod.main(["--root", str(root), "--check"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": True, "problems": [], "questions": 63}


def test_check_rejects_nested_cache_file(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "nested-cache"
    shutil.copytree(built, root)
    cache = root / "__pycache__"
    cache.mkdir()
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (cache / "private.pyc").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert "unexpected_input:__pycache__/private.pyc" in payload["problems"]
    assert payload["findings"][0]["file"] == "__pycache__/private.pyc"


def test_check_rejects_invalid_chain_metadata(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "bad-chain"
    shutil.copytree(built, root)
    path = root / "chains.jsonl"
    rows = _rows(path)
    rows[0]["chain_len"] = 99
    path.write_text(
        "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert "invalid_input:chain_metadata" in payload["problems"]
    with pytest.raises(ValueError, match="chain_metadata"):
        gold_mod.main(["--root", str(root), "--check"])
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
            str(root / "bank-v1"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode != 0
    assert "chain_metadata" in result.stderr


def test_check_rejects_extra_pyc_file(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "extra-pyc"
    shutil.copytree(built, root)
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (root / "private.pyc").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert "unexpected_input:private.pyc" in payload["problems"]
    assert payload["findings"][0]["file"] == "private.pyc"


def test_check_scans_markers_despite_invalid_utf8(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "invalid-utf8"
    shutil.copytree(built, root)
    (root / "bank-v1" / "vault" / "invalid.md").write_bytes(b"\xff")
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (root / "bank-v1" / "vault" / "marked.md").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"][0]["file"] == "bank-v1/vault/marked.md"
    assert "invalid_input:bank-v1/vault/invalid.md" in payload["problems"]


def test_gold_write_accepts_facts_only(tmp_path: Path, built: Path) -> None:
    root = tmp_path / "facts-only"
    root.mkdir()
    shutil.copyfile(built / "facts.jsonl", root / "facts.jsonl")
    assert gold_mod.main(["--root", str(root)]) == 0
    assert len(_rows(root / "gold.jsonl")) == 63


def test_check_rejects_source_named_extra_file(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "source-named-extra"
    shutil.copytree(built, root)
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (root / "score.py").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert "unexpected_input:score.py" in payload["problems"]
    assert payload["findings"][0]["file"] == "score.py"


def test_check_rejects_extra_arms_file(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "extra-arms"
    shutil.copytree(built, root)
    arms = root / "arms"
    arms.mkdir()
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (arms / "private.txt").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert "unexpected_input:arms/private.txt" in payload["problems"]


def test_score_rejects_invalid_custom_chains(tmp_path: Path, built: Path) -> None:
    root = tmp_path / "custom-chains"
    shutil.copytree(built, root)
    chains = tmp_path / "custom-chains.jsonl"
    rows = _rows(root / "chains.jsonl")
    rows[0]["chain_len"] = 99
    chains.write_text(
        "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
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
            str(root / "bank-v1"),
            "--chains",
            str(chains),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode != 0
    assert "chain_metadata" in result.stderr


def test_score_rejects_tampered_default_chains(tmp_path: Path, built: Path) -> None:
    root = tmp_path / "default-chains"
    shutil.copytree(built, root)
    path = root / "chains.jsonl"
    rows = _rows(path)
    rows[0]["chain_len"] = 99
    path.write_text(
        "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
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
            str(root / "bank-v1"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "chain_metadata" in result.stderr


def test_gold_write_rebuilds_corrupted_output(
    tmp_path: Path, built: Path
) -> None:
    root = tmp_path / "rebuild-gold"
    shutil.copytree(built, root)
    (root / gold_mod.GOLD_NAME).write_bytes(b"\xff")
    assert gold_mod.main(["--root", str(root)]) == 0
    assert gold_mod.main(["--root", str(root), "--check"]) == 0


def test_check_scans_present_files_even_when_input_is_missing(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "missing-but-marked"
    shutil.copytree(built, root)
    (root / "bank-v1" / "manifest.json").unlink()
    marker = "prefix=" + "/" + "users/synthetic/notes"
    (root / "facts.jsonl").write_text(marker, encoding="utf-8")
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"][0]["file"] == "facts.jsonl"
    assert "missing_input:bank-v1/manifest.json" in payload["problems"]


def test_gold_check_rejects_empty_bank(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "empty-gold"
    (root / "bank-v1").mkdir(parents=True)
    for name in ("facts.jsonl", "chains.jsonl", "gold.jsonl"):
        (root / name).write_text("\n", encoding="utf-8")
    for name in ("manifest.json", "questions.jsonl", "aliases.json"):
        (root / "bank-v1" / name).write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty_input"):
        gold_mod.main(["--root", str(root), "--check"])


def test_check_rejects_missing_root(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "missing"
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_check_rejects_missing_manifest(
    tmp_path: Path, built: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "incomplete"
    shutil.copytree(built, root)
    (root / "bank-v1" / "manifest.json").unlink()
    assert check_mod.main(["--root", str(root)]) != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


@pytest.mark.parametrize(
    ("positive", "negative", "label"),
    [
        ("prefix=" + "/" + "users/synthetic/notes", "prefix=users/synthetic/notes", "home_path"),
        ("prefix=" + "/" + "Users/synthetic/notes", "prefix=Users/synthetic/notes", "home_path"),
        ("prefix=" + "/" + "home/synthetic/notes", "prefix=home/synthetic/notes", "home_user"),
    ],
)
def test_scan_text_home_path_positive_and_negative(
    positive: str, negative: str, label: str
) -> None:
    assert [item["pattern"] for item in check_mod.scan_text(positive)] == [label]
    assert check_mod.scan_text(negative) == []


def test_scan_text_volume_path_positive_and_negative() -> None:
    positive = "prefix=" + "/" + "vol1/synthetic/data"
    negative = "prefix=" + "vol1/synthetic/data"
    assert [item["pattern"] for item in check_mod.scan_text(positive)] == ["volume_prefix"]
    assert check_mod.scan_text(negative) == []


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


def test_score_validates_default_chains_without_validate_root(
    tmp_path: Path, built: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """score.py checks the default chains.jsonl itself, not through validate_root."""

    root = tmp_path / "default-chains-direct"
    shutil.copytree(built, root)
    path = root / "chains.jsonl"
    rows = _rows(path)
    rows[0]["chain_len"] = 99
    path.write_text(
        "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    monkeypatch.setattr(score_mod, "validate_root", lambda *_args, **_kwargs: [])
    with pytest.raises(ValueError, match="chain_metadata"):
        score_mod.main(
            [
                "--backend",
                "lexical",
                "--arms",
                str(ARMS_PATH),
                "--bank",
                str(root / "bank-v1"),
            ]
        )


def test_score_reports_missing_facts_with_clean_error(tmp_path: Path, built: Path) -> None:
    """A root without facts.jsonl still fails with the validate_root problem.

    The direct chain check must not turn it into a FileNotFoundError.
    """

    root = tmp_path / "no-facts"
    shutil.copytree(built, root)
    (root / "facts.jsonl").unlink()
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
            str(root / "bank-v1"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode != 0
    assert "missing_input:facts.jsonl" in result.stderr
    assert "FileNotFoundError" not in result.stderr


def test_score_rejects_non_ten_k(built: Path) -> None:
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
            "1",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 2, result.stderr
    assert "--k" in result.stderr
