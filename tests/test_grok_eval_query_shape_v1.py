"""Kernel arm query shape (relax-fts-all-terms, eval-tool spec).

The kernel arm hands the question text to the recall kernel unchanged unless
the arm sets ``query_shape: quoted_and_tokens``. The shape is written to the
manifest and the summary. Only the public bank is read.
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
from eval.tool.lexical import LexicalIndex
from eval.tool.runner import run_questions
from memfw.recall.boundary import RecallBoundary
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy

PUBLIC = Path(__file__).resolve().parents[1] / "eval" / "banks" / "public-v1"
TOOL = Path(__file__).resolve().parents[1] / "eval" / "tool"
_TOKEN = re.compile(r"[A-Za-z0-9]+")

ARM = {
    "name": "kernel",
    "memory": True,
    "bm25s": True,
    "qdrant": True,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}
LEGACY = {**ARM, "name": "kernel-legacy", "query_shape": "quoted_and_tokens"}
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


def _old_match_query(query: str) -> str:
    """The previous tool's query string, written out here on purpose."""

    tokens = _TOKEN.findall(query)
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)


@pytest.fixture(scope="module")
def bank() -> Any:
    return load_bank(PUBLIC)


@pytest.fixture(scope="module")
def index() -> KernelIndex:
    return KernelIndex(PUBLIC)


def _question(bank: Any, question_id: str) -> dict[str, Any]:
    return next(dict(row) for row in bank.questions if row["id"] == question_id)


def _record_queries(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    original = RecallKernel.search

    def spy(self: RecallKernel, query: str, boundary: RecallBoundary) -> Any:
        seen.append((boundary.sources[0], query))
        return original(self, query, boundary)

    monkeypatch.setattr(kernel_module.RecallKernel, "search", spy)
    return seen


# --- arm configuration -----------------------------------------------------


def test_validate_arm_keeps_a_known_query_shape() -> None:
    assert validate_arm(dict(LEGACY))["query_shape"] == "quoted_and_tokens"
    assert validate_arm({**ARM, "query_shape": "raw"})["query_shape"] == "raw"


def test_validate_arm_without_query_shape_is_unchanged() -> None:
    assert "query_shape" not in validate_arm(dict(ARM))


@pytest.mark.parametrize("value", ["", "RAW", "quoted", 1, True, None, ["raw"]])
def test_validate_arm_refuses_an_unknown_query_shape(value: object) -> None:
    with pytest.raises(ValueError, match="^invalid_query_shape$"):
        validate_arm({**ARM, "query_shape": value})


def test_validate_arm_refuses_a_query_shape_on_a_fleet_arm() -> None:
    with pytest.raises(ValueError, match="^invalid_arm$"):
        validate_arm({**FLEET, "query_shape": "raw"})


def test_a_backend_without_a_kernel_refuses_a_query_shape(tmp_path: Path, bank: Any) -> None:
    question = _question(bank, "ordinary-0001")
    arm = {**ARM, "bm25s": False, "qdrant": False, "query_shape": "raw"}
    with pytest.raises(ValueError, match="^query_shape_backend$"):
        run_questions([question], [arm], LexicalIndex(PUBLIC), split="all", k=10)


# --- Scenario: default arm passes the question text ------------------------


def test_default_arm_hands_the_question_text_to_the_kernel(
    monkeypatch: pytest.MonkeyPatch, bank: Any, index: KernelIndex
) -> None:
    """Requirement: Kernel arm query shape. Scenario: default arm passes the question text."""

    question = _question(bank, "ordinary-0001")
    seen = _record_queries(monkeypatch)
    index.retrieve(question, validate_arm(dict(ARM)))
    assert sorted(name for name, _ in seen) == ["bm25s", "fts", "qdrant"]
    assert all(query == question["query"] for _, query in seen)


def test_default_arm_records_query_shape_raw(tmp_path: Path, bank: Any, index: KernelIndex) -> None:
    """Requirement: Kernel arm query shape. Scenario: default arm passes the question text."""

    question = _question(bank, "ordinary-0001")
    out = tmp_path / "out"
    summary = run_questions([question], [ARM], index, split="all", k=10, results_dir=out)
    assert "query_shape" not in summary["arms"]["kernel"]  # A219-7: manifest only
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert [arm["query_shape"] for arm in manifest["arms"]] == ["raw"]
    written = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert "query_shape" not in written["arms"]["kernel"]


def test_multihop_canonical_lookups_also_get_the_raw_text(
    monkeypatch: pytest.MonkeyPatch, bank: Any, index: KernelIndex
) -> None:
    question = _question(bank, "alias-0000")
    seen = _record_queries(monkeypatch)
    arm = validate_arm({**ARM, "bm25s": False, "qdrant": False, "multihop": True})
    index.retrieve(question, arm)
    canonical = {item["canonical"] for item in index.aliases}
    assert seen[0] == ("fts", question["query"])
    assert len(seen) > 1
    assert all(query in canonical for _, query in seen[1:])


def test_raw_shape_with_a_blank_query_returns_no_hits(index: KernelIndex) -> None:
    arm = validate_arm(dict(ARM))
    channels = index.retrieve({"id": "blank", "query": "   "}, arm)
    assert [channel["hits"] for channel in channels] == [[], [], []]


def test_an_unavailable_provider_is_reported_not_silently_empty(
    monkeypatch: pytest.MonkeyPatch, bank: Any
) -> None:
    from memfw.ports.types import ProviderUnavailable

    local = KernelIndex(PUBLIC)

    def broken(*_args: object, **_kwargs: object) -> list[object]:
        raise ProviderUnavailable("fts_query")

    monkeypatch.setattr(local.fts_provider, "search", broken)
    question = _question(bank, "ordinary-0001")
    summary = run_questions(
        [question],
        [{**ARM, "bm25s": False, "qdrant": False}],
        local,
        split="all",
        k=10,
    )
    report = summary["arms"]["kernel"]
    assert report["hit_at_10"] == 0
    assert report["degraded"]["reasons"] == {"memory_unavailable": 1}


# --- Scenario: legacy shape is reproducible --------------------------------


def test_legacy_shape_hands_the_old_quoted_tokens(
    monkeypatch: pytest.MonkeyPatch, bank: Any, index: KernelIndex
) -> None:
    """Requirement: Kernel arm query shape. Scenario: legacy shape is reproducible."""

    question = _question(bank, "ordinary-0001")
    seen = _record_queries(monkeypatch)
    index.retrieve(question, validate_arm(dict(LEGACY)))
    expected = _old_match_query(question["query"])
    assert expected and expected != question["query"]
    assert sorted(name for name, _ in seen) == ["bm25s", "fts", "qdrant"]
    assert all(query == expected for _, query in seen)


def _public_kernel_arms() -> list[dict[str, Any]]:
    arms: list[dict[str, Any]] = []
    names: set[str] = set()
    for config in ("baseline-arms.json", "ablation-arms.json", "fleet-arms.json"):
        for arm in json.loads((TOOL / config).read_text(encoding="utf-8")):
            if arm.get("fleet") or arm["name"] in names:
                continue
            names.add(arm["name"])
            arms.append(validate_arm({**arm, "query_shape": "quoted_and_tokens"}))
    return arms


def test_legacy_shape_sends_the_old_string_on_the_whole_dev_split(
    monkeypatch: pytest.MonkeyPatch, bank: Any, index: KernelIndex
) -> None:
    """Requirement: Kernel arm query shape. Scenario: legacy shape is reproducible.

    Every kernel call on the public dev split, for every public kernel arm,
    gets exactly the string the previous tool built. The rest of the path is
    unchanged, so the candidate lists are the previous lists.
    """

    canonical = {item["canonical"] for item in index.aliases}
    seen = _record_queries(monkeypatch)
    dev = [dict(row) for row in bank.questions if split_of(str(row["id"])) == "dev"]
    assert len(dev) == 105
    allowed_extra = {_old_match_query(text) for text in canonical}
    for question in dev:
        expected = _old_match_query(question["query"])
        for arm in _public_kernel_arms():
            seen.clear()
            index.retrieve(question, arm)
            assert seen, arm["name"]
            for _, query in seen:
                assert query == expected or query in allowed_extra


def test_legacy_memory_candidates_match_a_direct_old_style_kernel_call(
    bank: Any, index: KernelIndex
) -> None:
    """Requirement: Kernel arm query shape. Scenario: legacy shape is reproducible."""

    policy = FilterPolicy.compat_fts(tenant="", include_history=True)
    arm = validate_arm({**LEGACY, "bm25s": False, "qdrant": False})
    dev = [dict(row) for row in bank.questions if split_of(str(row["id"])) == "dev"]
    for question in dev:
        text = _old_match_query(question["query"])
        kernel = RecallKernel(
            [index.fts_provider], resolvers={"memory_id": kernel_module._MapResolver(index._metas)}
        )
        outcome = kernel.search(
            text,
            RecallBoundary(tier="fast", sources=("fts",), limit=20, filters=policy),
        )
        expected = (
            [] if outcome.partial else [index.by_row[hit.memory_id]["id"] for hit in outcome.hits]
        )
        channels = index.retrieve(question, arm)
        assert [hit["id"] for hit in channels[0]["hits"]] == expected, question["id"]


# --- Scenario: shape is recorded --------------------------------------------


def test_summary_omits_query_shape_for_every_kernel_arm(bank: Any, index: KernelIndex) -> None:
    """Requirement: Kernel arm query shape. Scenario: shape is recorded."""

    question = _question(bank, "ordinary-0001")
    summary = run_questions([question], [ARM, LEGACY], index, split="all", k=10)
    # A219-7: summary.json stays numbers only; the shape is in manifest.json.
    assert "query_shape" not in summary["arms"]["kernel"]
    assert "query_shape" not in summary["arms"]["kernel-legacy"]


def test_fleet_pair_records_query_shape_on_the_kernel_arm_only(tmp_path: Path, bank: Any) -> None:
    """Requirement: Kernel arm query shape. Scenario: shape is recorded."""

    stub = tmp_path / "fleet_stub.py"
    stub.write_text(
        "import json, sys\nprint(json.dumps({'ok': True, 'results': []}))\n",
        encoding="utf-8",
    )
    question = _question(bank, "ordinary-0001")
    out = tmp_path / "out"
    kernel_arm = {**ARM, "bm25s": False, "qdrant": False}
    summary = run_questions(
        [question],
        [FLEET, kernel_arm],
        FleetPair(PUBLIC, ["python3", str(stub)], live=False),
        split="all",
        k=10,
        results_dir=out,
    )
    assert "query_shape" not in summary["arms"]["kernel"]  # A219-7: manifest only
    assert "query_shape" not in summary["arms"]["fleet-recall"]
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    shapes = {arm["name"]: arm.get("query_shape") for arm in manifest["arms"]}
    assert shapes == {"fleet-recall": None, "kernel": "raw"}


def test_lexical_backend_summary_is_unchanged(bank: Any) -> None:
    question = _question(bank, "ordinary-0001")
    arm = {**ARM, "bm25s": False, "qdrant": False}
    summary = run_questions([question], [arm], LexicalIndex(PUBLIC), split="all", k=10)
    assert "query_shape" not in summary["arms"]["kernel"]


def test_cli_kernel_run_writes_query_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Requirement: Kernel arm query shape. Scenario: shape is recorded."""

    arms = tmp_path / "arms.json"
    arms.write_text(
        json.dumps(
            [{**ARM, "bm25s": False, "qdrant": False}, {**LEGACY, "bm25s": False, "qdrant": False}]
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    code = tool_main(
        [
            "run",
            "--bank",
            str(PUBLIC),
            "--arms",
            str(arms),
            "--backend",
            "kernel",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert "query_shape" not in printed["arms"]["kernel"]  # A219-7: manifest only
    assert "query_shape" not in printed["arms"]["kernel-legacy"]
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert [arm["query_shape"] for arm in manifest["arms"]] == ["raw", "quoted_and_tokens"]


# --- or_tokens (tool-side, outside the spec) --------------------------------
# Added for the 0.6.0 evaluation: the product FTS there is all-terms AND with
# no OR fallback for ASCII questions, so ``raw`` and ``quoted_and_tokens``
# both score 0 on the public dev split. ``or_tokens`` must be chosen
# explicitly; the spec default stays ``raw``.

OR_ARM = {**ARM, "name": "kernel-or", "query_shape": "or_tokens"}


def _old_or_query(query: str) -> str:
    tokens = _TOKEN.findall(query)
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def test_validate_arm_accepts_or_tokens() -> None:
    assert validate_arm(dict(OR_ARM))["query_shape"] == "or_tokens"


def test_or_tokens_hands_fts_the_quoted_tokens_joined_with_or(
    monkeypatch: pytest.MonkeyPatch, bank: Any, index: KernelIndex
) -> None:
    question = _question(bank, "ordinary-0001")
    seen = _record_queries(monkeypatch)
    index.retrieve(question, validate_arm(dict(OR_ARM)))
    by_source = dict(seen)
    assert by_source["fts"] == _old_or_query(question["query"])
    assert " OR " in by_source["fts"]
    # bm25s and qdrant have no boolean operators: an ``OR`` word would be a
    # query term there, so they get the same token string as before.
    assert by_source["bm25s"] == _old_match_query(question["query"])
    assert by_source["qdrant"] == _old_match_query(question["query"])


def test_or_tokens_with_one_token_has_no_operator(
    monkeypatch: pytest.MonkeyPatch, index: KernelIndex
) -> None:
    seen = _record_queries(monkeypatch)
    arm = validate_arm({**OR_ARM, "bm25s": False, "qdrant": False})
    index.retrieve({"id": "one", "query": "Moss?"}, arm)
    assert seen == [("fts", '"Moss"')]


def test_or_tokens_without_ascii_tokens_returns_no_hits(index: KernelIndex) -> None:
    channels = index.retrieve({"id": "none", "query": " ?! "}, validate_arm(dict(OR_ARM)))
    assert [channel["hits"] for channel in channels] == [[], [], []]
    assert all("reason" not in channel for channel in channels)


def test_or_tokens_finds_the_gold_memory_the_and_shape_misses(
    bank: Any, index: KernelIndex
) -> None:
    question = _question(bank, "ordinary-0001")
    single = {"bm25s": False, "qdrant": False}
    legacy = index.retrieve(question, validate_arm({**LEGACY, **single}))
    relaxed = index.retrieve(question, validate_arm({**OR_ARM, **single}))
    assert legacy[0]["hits"] == []
    assert question["gt_memory"][0] in [hit["id"] for hit in relaxed[0]["hits"][:10]]


def test_or_tokens_is_recorded_in_summary_and_manifest(
    tmp_path: Path, bank: Any, index: KernelIndex
) -> None:
    question = _question(bank, "ordinary-0001")
    out = tmp_path / "out"
    summary = run_questions(
        [question], [ARM, LEGACY, OR_ARM], index, split="all", k=10, results_dir=out
    )
    assert "query_shape" not in summary["arms"]["kernel-or"]  # A219-7: manifest only
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    shapes = [arm["query_shape"] for arm in manifest["arms"]]
    assert shapes == ["raw", "quoted_and_tokens", "or_tokens"]


def test_or_tokens_is_refused_on_a_fleet_arm() -> None:
    with pytest.raises(ValueError, match="^invalid_arm$"):
        validate_arm({**FLEET, "query_shape": "or_tokens"})
