"""fix080 query_shape: the 2026-11-25 rulings A219-7, A219-8 and A219-9.

- The run record is ``manifest.json``. ``summary.json`` stays numbers only
  (``eval-tool-v1`` section 7), so ``query_shape`` is not written there.
- The observation point is the query argument of ``RecallKernel.search``.
- Values are ``raw`` (default), ``quoted_and_tokens`` and ``or_tokens``. Any
  other value exits 2 with ``invalid_query_shape`` on standard error before
  any question is searched.

Only the public bank is read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

import eval.tool.kernel as kernel_module
from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.tool.__main__ import main as tool_main
from eval.tool.arms import validate_arm
from eval.tool.fleet import FleetPair
from eval.tool.kernel import KernelIndex
from eval.tool.runner import run_questions
from memfw.recall.boundary import RecallBoundary
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "eval" / "banks" / "public-v1"
_TOKEN = re.compile(r"[A-Za-z0-9]+")

KERNEL = {
    "name": "kernel",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}
FLEET = {
    "name": "fleet-recall",
    "fleet": "recall",
    "memory": False,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}
BAD_VALUES: list[object] = ["", "RAW", "or", "quoted", 0, False, None, ["raw"], {"x": 1}]


@pytest.fixture(scope="module")
def bank() -> Any:
    return load_bank(PUBLIC)


def _question(bank: Any, question_id: str) -> dict[str, Any]:
    return next(dict(row) for row in bank.questions if row["id"] == question_id)


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    original = RecallKernel.search

    def spy(self: RecallKernel, query: str, boundary: RecallBoundary) -> Any:
        seen.append(query)
        return original(self, query, boundary)

    monkeypatch.setattr(kernel_module.RecallKernel, "search", spy)
    return seen


def _cli(tmp_path: Path, arms: list[dict[str, Any]], *extra: str) -> tuple[int, Path]:
    path = tmp_path / "arms.json"
    path.write_text(json.dumps(arms), encoding="utf-8")
    out = tmp_path / "out"
    code = tool_main(["run", "--bank", str(PUBLIC), "--arms", str(path), "--out", str(out), *extra])
    return code, out


# --- A219-7: run record is manifest.json; summary.json stays numbers only ---


def test_summary_json_has_no_query_shape(tmp_path: Path, bank: Any) -> None:
    """Requirement: Kernel arm query shape. Scenario: shape is recorded.

    ``eval-tool-v1`` section 7: summary has only counts, rates, +N/-M, p
    values and timing, so the setting lives in the manifest only.
    """

    question = _question(bank, "ordinary-0001")
    arms = [
        KERNEL,
        {**KERNEL, "name": "kernel-legacy", "query_shape": "quoted_and_tokens"},
        {**KERNEL, "name": "kernel-or", "query_shape": "or_tokens"},
    ]
    out = tmp_path / "out"
    summary = run_questions(
        [question], arms, KernelIndex(PUBLIC), split="all", k=10, results_dir=out
    )
    written = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    for report in (summary, written):
        for name in ("kernel", "kernel-legacy", "kernel-or"):
            assert "query_shape" not in report["arms"][name]
        assert "query_shape" not in json.dumps(report)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert [arm["query_shape"] for arm in manifest["arms"]] == [
        "raw",
        "quoted_and_tokens",
        "or_tokens",
    ]


def test_cli_stdout_summary_has_no_query_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Requirement: Kernel arm query shape. Scenario: shape is recorded."""

    code, out = _cli(tmp_path, [KERNEL], "--backend", "kernel")
    assert code == 0
    printed = capsys.readouterr().out
    assert "query_shape" not in printed
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["arms"][0]["query_shape"] == "raw"


def test_fleet_pair_summary_has_no_query_shape(tmp_path: Path, bank: Any) -> None:
    stub = tmp_path / "fleet_stub.py"
    stub.write_text("import json\nprint(json.dumps({'ok': True, 'results': []}))\n", "utf-8")
    out = tmp_path / "out"
    summary = run_questions(
        [_question(bank, "ordinary-0001")],
        [FLEET, KERNEL],
        FleetPair(PUBLIC, ["python3", str(stub)], live=False),
        split="all",
        k=10,
        results_dir=out,
    )
    assert "query_shape" not in json.dumps(summary)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert {arm["name"]: arm.get("query_shape") for arm in manifest["arms"]} == {
        "fleet-recall": None,
        "kernel": "raw",
    }


def test_default_arm_hands_ordinary_0001_unchanged_to_recall_kernel_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bank: Any
) -> None:
    """Requirement: Kernel arm query shape. Scenario: default arm passes the question text.

    Observation point (A219-7): the query argument of ``RecallKernel.search``.
    """

    question = _question(bank, "ordinary-0001")
    seen = _spy(monkeypatch)
    out = tmp_path / "out"
    run_questions([question], [KERNEL], KernelIndex(PUBLIC), split="all", k=10, results_dir=out)
    assert seen == [question["query"]]
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["arms"][0]["query_shape"] == "raw"


# --- A219-8: legacy scenario compares strings and candidate lists ----------


def test_legacy_shape_strings_and_candidates_on_the_dev_split(
    monkeypatch: pytest.MonkeyPatch, bank: Any
) -> None:
    """Requirement: Kernel arm query shape. Scenario: legacy shape is reproducible.

    A219-8: on the public dev split the previous tool's candidate lists are
    all empty, so the candidate comparison alone does not discriminate. The
    string handed to ``RecallKernel.search`` is compared as well.
    """

    index = KernelIndex(PUBLIC)
    policy = FilterPolicy.compat_fts(tenant="", include_history=True)
    resolver = kernel_module._MapResolver(index._metas)
    dev = [dict(row) for row in bank.questions if split_of(str(row["id"])) == "dev"]
    assert len(dev) == 105
    old = {
        row["id"]: " ".join(
            '"' + token.replace('"', '""') + '"' for token in _TOKEN.findall(row["query"])
        )
        for row in dev
    }
    expected: dict[str, list[str]] = {}
    for question in dev:
        reference = RecallKernel([index.fts_provider], resolvers={"memory_id": resolver}).search(
            old[question["id"]],
            RecallBoundary(tier="fast", sources=("fts",), limit=20, filters=policy),
        )
        expected[question["id"]] = (
            [] if reference.partial else [index.by_row[h.memory_id]["id"] for h in reference.hits]
        )
    seen = _spy(monkeypatch)
    arm = validate_arm({**KERNEL, "query_shape": "quoted_and_tokens"})
    for question in dev:
        seen.clear()
        channels = index.retrieve(question, arm)
        assert seen == [old[question["id"]]], question["id"]
        assert [hit["id"] for hit in channels[0]["hits"]] == expected[question["id"]]


# --- A219-9: values and invalid_query_shape --------------------------------


@pytest.mark.parametrize("shape", ["raw", "quoted_and_tokens", "or_tokens"])
def test_the_three_values_are_accepted_and_recorded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], shape: str
) -> None:
    code, out = _cli(tmp_path, [{**KERNEL, "query_shape": shape}], "--backend", "kernel")
    capsys.readouterr()
    assert code == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["arms"][0]["query_shape"] == shape


@pytest.mark.parametrize("value", BAD_VALUES)
def test_cli_invalid_value_exits_2_with_the_reason_code_before_any_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    value: object,
) -> None:
    """A219-9: exit 2, ``invalid_query_shape`` on stderr, no question searched."""

    seen = _spy(monkeypatch)
    arms = [KERNEL, {**KERNEL, "name": "kernel-bad", "query_shape": value}]
    code, out = _cli(tmp_path, arms, "--backend", "kernel")
    captured = capsys.readouterr()
    assert code == 2
    assert captured.err == "invalid_query_shape\n"
    assert captured.out == ""
    assert seen == []
    assert not (out / "manifest.json").exists()


@pytest.mark.parametrize("value", BAD_VALUES)
def test_an_invalid_value_on_a_fleet_arm_is_invalid_query_shape(value: object) -> None:
    """A219-9: any value outside the three is ``invalid_query_shape``, on any arm."""

    with pytest.raises(ValueError, match="^invalid_query_shape$"):
        validate_arm({**FLEET, "query_shape": value})


def test_fleet_backend_refuses_before_the_fleet_cli_or_the_kernel_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "called"
    stub = tmp_path / "fleet_stub.py"
    stub.write_text(
        "import json, pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('x')\n"
        "print(json.dumps({'ok': True, 'results': []}))\n",
        "utf-8",
    )
    seen = _spy(monkeypatch)
    arms = [FLEET, {**KERNEL, "query_shape": "AND"}]
    code, _ = _cli(
        tmp_path, arms, "--backend", "fleet", "--fleet-arg", "python3", "--fleet-arg", str(stub)
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.err == "invalid_query_shape\n"
    assert seen == []
    assert not marker.exists()


def test_a_valid_value_on_a_fleet_arm_is_still_invalid_arm() -> None:
    """A fleet CLI arm has no kernel query, so naming a shape there is refused."""

    with pytest.raises(ValueError, match="^invalid_arm$"):
        validate_arm({**FLEET, "query_shape": "raw"})
