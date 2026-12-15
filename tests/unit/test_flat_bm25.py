"""Unit tests for the flat BM25 baseline arm.

The bank is built in a tmp_path so the test stays offline, fast and free of
the public banks.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from eval.banks.load import load_bank
from eval.tool.arms import validate_arm
from eval.tool.flat_bm25 import (
    FLAT_ARM,
    FlatBM25Index,
    ScriptedClock,
    aggregate_metrics,
    main,
    require_flat_arm,
)
from eval.tool.runner import run_questions

REPO_ROOT = Path(__file__).resolve().parents[2]
ARMS_PATH = REPO_ROOT / "eval" / "tool" / "flat-arms.json"

VAULT: dict[str, tuple[str, str, str]] = {
    "alpha-new.md": (
        "mem:alpha-new",
        "current",
        "# Alpha Lantern\nAlpha Lantern glows at dusk.\n",
    ),
    "beta-new.md": (
        "mem:beta-new",
        "current",
        "# Beta Lantern\nBeta Lantern glows at noon.\n",
    ),
    "gamma-new.md": (
        "mem:gamma-new",
        "current",
        "# Gamma Beacon\nGamma Beacon glows at dawn.\n",
    ),
    "beta-old.md": (
        "mem:beta-old",
        "retired",
        "# Zinc Lantern\nZinc Lantern glows at midnight.\n",
    ),
}
NOTE_TEXT = "# Current\nCopper Compass spins at noon.\n"
CONVERSATION: dict[str, Any] = {
    "id": "conv:paper-lantern:sess-copper@0",
    "offset": 0,
    "speaker": "Test",
    "text": "Copper Compass spins at noon.",
}
QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "ordinary-0000",
        "category": "ordinary",
        "query": "Alpha Lantern glows",
        "intent": "lookup",
        "gt_memory": ["mem:alpha-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary", "unit-test"],
    },
    {
        "id": "ordinary-0001",
        "category": "ordinary",
        "query": "Lantern glows",
        "intent": "lookup",
        "gt_memory": ["mem:beta-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary", "unit-test"],
    },
    {
        "id": "ordinary-0002",
        "category": "ordinary",
        "query": "Copper Compass spins",
        "intent": "lookup",
        "gt_memory": [],
        "gt_notes": ["kh:catalog/copper.md#Current"],
        "gt_conversations": ["conv:paper-lantern:sess-copper@0"],
        "gt_old": [],
        "tags": ["ordinary", "unit-test"],
    },
    {
        "id": "stale-0000",
        "category": "stale",
        "query": "Copper Compass spins",
        "intent": "staleness",
        "gt_memory": ["mem:gamma-new"],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": ["mem:gamma-old"],
        "tags": ["stale", "unit-test"],
    },
]


def _write_bank(root: Path) -> Path:
    """Write one tiny eval-bank-v1 directory and return its root."""

    vault = root / "vault"
    vault.mkdir(parents=True)
    for name, (doc_id, status, body) in VAULT.items():
        (vault / name).write_text(
            f"---\nid: {doc_id}\nstatus: {status}\n---\n{body}",
            encoding="utf-8",
        )
    notes = root / "notes" / "catalog"
    notes.mkdir(parents=True)
    (notes / "copper.md").write_text(NOTE_TEXT, encoding="utf-8")
    conversations = root / "conversations"
    conversations.mkdir(parents=True)
    (conversations / "sess-copper.jsonl").write_text(
        json.dumps(CONVERSATION) + "\n",
        encoding="utf-8",
    )
    payload = "".join(json.dumps(question, sort_keys=True) + "\n" for question in QUESTIONS)
    (root / "questions.jsonl").write_text(payload, encoding="utf-8")
    (root / "aliases.json").write_text(json.dumps({"items": []}) + "\n", encoding="utf-8")
    manifest = {
        "bank_version": "unit-test-v1",
        "questions_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "schema": "eval-bank-v1",
        "seed": 1,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return root


@pytest.fixture
def bank_root(tmp_path: Path) -> Path:
    return _write_bank(tmp_path / "bank")


@pytest.fixture
def backend(bank_root: Path) -> FlatBM25Index:
    return FlatBM25Index(bank_root)


def test_backend_requires_bm25s(
    bank_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "bm25s", None)
    with pytest.raises(ValueError) as error:
        FlatBM25Index(bank_root)
    assert str(error.value) == "bm25s_unavailable"


def test_flat_cli_requires_bm25s_before_creating_output(
    bank_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "bm25s", None)
    out = tmp_path / "flat-results"
    rc = main(
        [
            "run",
            "--bank",
            str(bank_root),
            "--out",
            str(out),
            "--backend",
            "flat",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert captured.err == "bm25s_unavailable\n"
    assert not out.exists()


@pytest.mark.parametrize("k", ["1", "11"])
def test_flat_cli_rejects_non_ten_k_before_creating_output(
    bank_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    k: str,
) -> None:
    out = tmp_path / "flat-results"
    with pytest.raises(SystemExit) as error:
        main(
            [
                "run",
                "--bank",
                str(bank_root),
                "--out",
                str(out),
                "--backend",
                "flat",
                "--k",
                k,
            ]
        )
    captured = capsys.readouterr()
    assert error.value.code == 2
    assert captured.out == ""
    assert "--k" in captured.err
    assert not out.exists()
    assert [path.name for path in tmp_path.iterdir()] == ["bank"]


def test_flat_cli_writes_products_for_k_ten(
    bank_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "flat-results"
    rc = main(
        [
            "run",
            "--bank",
            str(bank_root),
            "--out",
            str(out),
            "--backend",
            "flat",
            "--split",
            "all",
            "--k",
            "10",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    assert sorted(path.name for path in out.iterdir()) == [
        "flat-metrics.json",
        "items.jsonl",
        "manifest.json",
        "summary.json",
    ]
    payload = json.loads(captured.out)
    assert payload["k"] == 10
    assert payload["n"] == 4


def test_flat_cli_refuses_stale_nonempty_output(
    bank_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "flat-results"
    out.mkdir()
    sentinel = out / "summary.json"
    sentinel.write_text("previous-run\n", encoding="utf-8")
    rc = main(["run", "--bank", str(bank_root), "--out", str(out), "--backend", "flat"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert captured.err == "output_not_empty\n"
    assert sentinel.read_text(encoding="utf-8") == "previous-run\n"


def _metrics(root: Path, backend: FlatBM25Index) -> dict[str, Any]:
    bank = load_bank(root)
    return aggregate_metrics(
        bank.questions,
        [dict(FLAT_ARM)],
        backend,
        split="all",
        k=10,
        bank_version=str(bank.manifest["bank_version"]),
    )


def test_flat_arm_passes_validate_arm() -> None:
    assert validate_arm(dict(FLAT_ARM)) == FLAT_ARM


def test_flat_arms_json_round_trips_to_the_flat_arm() -> None:
    parsed = json.loads(ARMS_PATH.read_text(encoding="utf-8"))
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0] == FLAT_ARM
    assert validate_arm(dict(parsed[0])) == FLAT_ARM


def test_backend_returns_exactly_one_bm25s_channel(backend: FlatBM25Index) -> None:
    question = {"query": "Alpha Lantern glows"}
    channels = backend.retrieve(question, dict(FLAT_ARM))
    assert [channel["name"] for channel in channels] == ["bm25s"]
    assert channels[0]["hits"][0]["id"] == "mem:alpha-new"
    assert channels[0]["hits"][0]["status"] == "current"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("memory", True, "flat_arm_memory"),
        ("qdrant", True, "flat_arm_qdrant"),
        ("multihop", True, "flat_arm_multihop"),
        ("rerank", True, "flat_arm_rerank"),
        ("weights", {"bm25s": 1}, "flat_arm_weights"),
        ("memory_floor", 3, "flat_arm_memory_floor"),
        ("fusion", "rrf", "flat_arm_fusion"),
        ("bm25s", False, "flat_arm_bm25s"),
    ],
)
def test_backend_refuses_a_non_flat_arm(
    backend: FlatBM25Index,
    field: str,
    value: Any,
    reason: str,
) -> None:
    arm = {**FLAT_ARM, field: value}
    with pytest.raises(ValueError) as error:
        backend.retrieve({"query": "Alpha Lantern glows"}, arm)
    assert str(error.value) == reason


def test_require_flat_arm_accepts_the_flat_arm() -> None:
    require_flat_arm(dict(FLAT_ARM))


def test_metrics_are_known_by_hand(bank_root: Path, backend: FlatBM25Index) -> None:
    metrics = _metrics(bank_root, backend)
    arm = metrics["arms"]["flat-bm25"]
    assert metrics["n"] == 4
    assert arm["overall"] == {"n": 4, "hit_at_10": 0.75, "mrr_at_10": 0.625}
    # The gold of ordinary-0001 sits at rank 2, so its reciprocal rank is 0.5.
    assert arm["by_category"]["ordinary"] == {
        "n": 3,
        "hit_at_10": 1.0,
        "mrr_at_10": pytest.approx(2.5 / 3),
    }
    # The gold of stale-0000 is not retrieved at all.
    assert arm["by_category"]["stale"] == {"n": 1, "hit_at_10": 0.0, "mrr_at_10": 0.0}
    assert arm["by_source"]["memory"] == {
        "n": 3,
        "hit_at_10": pytest.approx(2 / 3),
        "mrr_at_10": 0.5,
    }
    # The note and the conversation row tie on score, so the id order puts the
    # conversation first: the note is rank 2 and the conversation is rank 1.
    assert arm["by_source"]["notes"] == {"n": 1, "hit_at_10": 1.0, "mrr_at_10": 0.5}
    assert arm["by_source"]["conversations"] == {"n": 1, "hit_at_10": 1.0, "mrr_at_10": 1.0}


def test_no_admission_a_retired_document_is_still_returned(backend: FlatBM25Index) -> None:
    channels = backend.retrieve({"query": "Zinc Lantern glows"}, dict(FLAT_ARM))
    hits = channels[0]["hits"]
    assert hits[0]["id"] == "mem:beta-old"
    assert hits[0]["status"] == "retired"


def test_metric_json_is_byte_identical_across_runs(
    bank_root: Path,
    backend: FlatBM25Index,
) -> None:
    first = json.dumps(_metrics(bank_root, backend), sort_keys=True, indent=2)
    second = json.dumps(_metrics(bank_root, backend), sort_keys=True, indent=2)
    assert first == second


@pytest.mark.parametrize("k", ["1", "0", "20"])
def test_flat_cli_rejects_other_k_before_writing_output(
    bank_root: Path,
    tmp_path: Path,
    k: str,
) -> None:
    """Only k=10 is accepted, and the refusal happens before any artefact."""

    out = tmp_path / "flat-results"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "eval.tool.flat_bm25",
            "run",
            "--bank",
            str(bank_root),
            "--out",
            str(out),
            "--backend",
            "flat",
            "--k",
            k,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 2, result.stderr
    assert "--k" in result.stderr
    assert result.stdout == ""
    assert not out.exists()


def test_flat_cli_accepts_k_ten(bank_root: Path, tmp_path: Path) -> None:
    """The one supported cutoff still runs and still writes its artefacts."""

    out = tmp_path / "flat-results"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "eval.tool.flat_bm25",
            "run",
            "--bank",
            str(bank_root),
            "--out",
            str(out),
            "--backend",
            "flat",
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
    assert payload["k"] == 10
    assert sorted(path.name for path in out.iterdir()) == [
        "flat-metrics.json",
        "items.jsonl",
        "manifest.json",
        "summary.json",
    ]


def test_run_questions_writes_byte_identical_results(bank_root: Path, tmp_path: Path) -> None:
    bank = load_bank(bank_root)
    digests: list[dict[str, str]] = []
    for name in ("first", "second"):
        results = tmp_path / name
        summary = run_questions(
            bank.questions,
            [dict(FLAT_ARM)],
            FlatBM25Index(bank_root),
            split="all",
            k=10,
            results_dir=results,
            bank_version=str(bank.manifest["bank_version"]),
            questions_sha256=str(bank.manifest["questions_sha256"]),
            clock=ScriptedClock(),
        )
        assert summary["arms"]["flat-bm25"]["hit_at_10"] == pytest.approx(0.75)
        digests.append(
            {
                part: hashlib.sha256((results / part).read_bytes()).hexdigest()
                for part in ("items.jsonl", "manifest.json", "summary.json")
            }
        )
    assert digests[0] == digests[1]
