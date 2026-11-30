"""Black-box acceptance *gaps* for the stale/conflict scoring (grok-E1).

This file does not restate the rev-25 suite.  The rev-25 suite lives on the
branch ``minimax/eval-acceptance`` in ``tests/acceptance/eval/`` and already
pins the three scoring rules, the 30% held-out split and most of the report
shape.  Everything below is a behaviour rev-25 does **not** pin, or a
behaviour rev-25 pins on a *different* public entry point.  The dedup table is
at the bottom of this module docstring.

Contracts (read-only, authoritative):

* ``contracts/stale-conflict-scoring-v1.md`` -- sections 3, 4, 7 and 9.
* ``contracts/eval-bank-v1.md`` -- sections 2, 3 and 4.
* ``contracts/eval-tool-v1.md`` -- section 7.
* ``contracts/eval-judge-v1.md`` -- section 5.

Black box: only the public entry points are used --
``eval.scoring.score.score_bank`` / ``fit_thresholds``,
``eval.banks.load.load_bank``, ``eval.banks.schema.validate_question``,
``eval.tool.runner.fit_arm_weights``, ``eval.judge.calibrate.fit_prompt`` and
the ``python -m eval.scoring`` command.  No implementation file under
``eval/``, ``src/`` or ``packages/`` is read to decide what is asserted; the
only introspection used was ``dir()`` and ``inspect.signature``.

Synthetic data only: every bank, question, prediction and note is built in
``tmp_path``.  No shipped question bank is read.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# the shared fixtures of this directory (a test tool, not product code)
# ---------------------------------------------------------------------------


def _load_sibling_conftest() -> Any:
    """Load ``tests/acceptance/v08/conftest.py`` by path.

    pytest's module name for a ``conftest.py`` depends on the import mode, so
    the file is loaded explicitly and only ``require_module`` is taken from it.
    """
    path = Path(__file__).with_name("conftest.py")
    spec = importlib.util.spec_from_file_location("_acceptance_v08_conftest", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # The module has to be in ``sys.modules`` before it runs: the conftest
    # declares dataclasses, and ``dataclasses`` looks the defining module up
    # there while it builds them.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CONFTEST = _load_sibling_conftest()
require_module = _CONFTEST.require_module

# ---------------------------------------------------------------------------
# constants copied from the contracts
# ---------------------------------------------------------------------------

#: eval-bank-v1 section 4: the split salt and the strict threshold.
SPLIT_SALT = "eval-bank-v1:"
SPLIT_THRESHOLD = 0x4CCCCCCC

#: eval-bank-v1 section 3: the five categories and their intents.
INTENT_BY_CATEGORY = {
    "alias": "alias",
    "stale": "staleness",
    "conflict": "conflict",
    "superseded": "supersede",
    "ordinary": "lookup",
}
CATEGORIES = ("alias", "stale", "conflict", "superseded", "ordinary")

#: stale-conflict-scoring-v1 section 2 rule 3: the non-current marker set.
NON_CURRENT_STATUSES = ("stale", "superseded", "conflict", "retired", "disputed")

#: The five fields every source path reports (stale-conflict-scoring-v1
#: section 4, lines 66-76).
SOURCE_FIELDS = frozenset({"n", "hit_at_1", "hit_at_5", "hit_at_10", "wilson95_hit_at_10"})

#: The eight keys ``score_bank`` returns (stale-conflict-scoring-v1 section 7,
#: lines 136-147).
REPORT_KEYS = frozenset(
    {
        "schema",
        "bank_version",
        "split",
        "k",
        "n",
        "hit_at",
        "by_source",
        "remember",
    }
)

#: A question id whose sha256 prefix is exactly the threshold value
#: ``0x4CCCCCCC`` (eval-bank-v1 section 4: "the threshold itself counts as
#: dev").  The property is re-verified by
#: :func:`test_the_threshold_value_itself_is_counted_as_dev`, so the constant
#: cannot rot.
THRESHOLD_ID = "aayrv-3816"

#: A question id whose sha256 prefix is exactly one below the threshold.
BELOW_THRESHOLD_ID = "bpkcu-2104"


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


def reference_split(question_id: str) -> str:
    """eval-bank-v1 section 4, re-implemented from the contract text alone."""
    digest = hashlib.sha256((SPLIT_SALT + question_id).encode("utf-8")).hexdigest()
    return "held-out" if int(digest[:8], 16) < SPLIT_THRESHOLD else "dev"


def ids_for_split(split: str, count: int) -> list[str]:
    """Question ids that eval-bank-v1 section 4 puts into ``split``."""
    found: list[str] = []
    index = 0
    while len(found) < count:
        index += 1
        qid = f"syn-{index:04d}"
        if reference_split(qid) == split:
            found.append(qid)
    return found


def make_question(
    question_id: str,
    *,
    category: str = "ordinary",
    query: str = "which record holds the current answer",
    gt_memory: tuple[str, ...] = (),
    gt_notes: tuple[str, ...] = (),
    gt_conversations: tuple[str, ...] = (),
    gt_old: tuple[str, ...] = (),
    tags: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """One question with exactly the keys eval-bank-v1 section 3 requires.

    The key set is checked here so a broken builder fails loudly instead of
    silently producing a bank the loader would reject for the wrong reason.
    """
    question = {
        "id": question_id,
        "category": category,
        "query": query,
        "intent": INTENT_BY_CATEGORY[category],
        "gt_memory": list(gt_memory),
        "gt_notes": list(gt_notes),
        "gt_conversations": list(gt_conversations),
        "gt_old": list(gt_old),
        "tags": list(tags if tags is not None else (category,)),
    }
    assert set(question) == {
        "id",
        "category",
        "query",
        "intent",
        "gt_memory",
        "gt_notes",
        "gt_conversations",
        "gt_old",
        "tags",
    }, "the builder must produce exactly the contract's nine keys"
    return question


def make_hits(*specs: tuple[str, str | None]) -> list[dict[str, Any]]:
    """A prediction ``hits`` list.

    ``status=None`` omits the key entirely: the contract says an omitted
    status counts as ``current`` (stale-conflict-scoring-v1 section 2 rule 2).
    """
    rows: list[dict[str, Any]] = []
    for item_id, status in specs:
        row: dict[str, Any] = {"id": item_id}
        if status is not None:
            row["status"] = status
        rows.append(row)
    return rows


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_bank(
    root: Path,
    questions: list[dict[str, Any]],
    *,
    bank_version: str = "synthetic-v1",
    aliases: list[dict[str, Any]] | None = None,
) -> Path:
    """Materialise a minimal but contract-shaped ``eval-bank-v1`` directory.

    eval-bank-v1 section 2: ``manifest.json`` next to a UTF-8, LF-only JSONL
    ``questions.jsonl``.  Section 5: the corpus the gold ids point at.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    questions_path = root / "questions.jsonl"
    with questions_path.open("w", encoding="utf-8", newline="\n") as handle:
        for question in questions:
            handle.write(json.dumps(question, ensure_ascii=False, sort_keys=True))
            handle.write("\n")

    manifest = {
        "schema": "eval-bank-v1",
        "bank_version": bank_version,
        "seed": 20261123,
        "questions_sha256": _sha256_file(questions_path),
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (root / "aliases.json").write_text(
        json.dumps({"items": list(aliases or [])}, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )

    memory_ids: set[str] = set()
    note_ids: set[str] = set()
    conversation_ids: set[str] = set()
    for question in questions:
        memory_ids.update(question["gt_memory"])
        note_ids.update(question["gt_notes"])
        conversation_ids.update(question["gt_conversations"])
        memory_ids.update(i for i in question["gt_old"] if i.startswith("mem:"))
        note_ids.update(i for i in question["gt_old"] if i.startswith("kh:"))
        conversation_ids.update(i for i in question["gt_old"] if i.startswith("conv:"))

    vault = root / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    for memory_id in sorted(memory_ids):
        slug = memory_id.split(":", 1)[1]
        (vault / f"{slug}.md").write_text(
            f"---\nid: {memory_id}\n---\n# synthetic entry {slug}\n", encoding="utf-8"
        )

    notes = root / "notes" / "catalog"
    notes.mkdir(parents=True, exist_ok=True)
    for note_id in sorted(note_ids):
        relative, _, heading = note_id.split(":", 1)[1].partition("#")
        name = relative.split("/", 1)[1] if "/" in relative else relative
        (notes / f"{name}").write_text(f"# {heading}\n\nsynthetic body\n", encoding="utf-8")

    conversations = root / "conversations"
    conversations.mkdir(parents=True, exist_ok=True)
    by_session: dict[str, list[str]] = {}
    for conversation_id in sorted(conversation_ids):
        _, tail = conversation_id.split(":", 1)
        _, _, rest = tail.partition(":")
        session = rest.split("@", 1)[0]
        by_session.setdefault(session, []).append(conversation_id)
    for session, ids in by_session.items():
        with (conversations / f"{session}.jsonl").open(
            "w", encoding="utf-8", newline="\n"
        ) as handle:
            for conversation_id in ids:
                handle.write(
                    json.dumps({"id": conversation_id, "text": "synthetic utterance"}) + "\n"
                )
    return root


def build_public_shaped_bank(
    root: Path,
    *,
    per_category: int,
    held_out_per_category: int,
) -> Path:
    """A bank that *looks* like ``public-synthetic-v1`` but not exactly.

    eval-bank-v1 section 4: "30% is a counting property of that one bank, the
    split rule itself is only the threshold".  So a bank may announce
    ``public-synthetic-v1`` and carry a different count -- whether the loader
    tolerates that is what the two loader tests ask.
    """
    questions: list[dict[str, Any]] = []
    aliases: list[dict[str, Any]] = []
    pool = [f"syn-{index:04d}" for index in range(1, 4001)]
    cursor = 0
    for category in CATEGORIES:
        held = 0
        dev = 0
        while held < held_out_per_category or dev < per_category - held_out_per_category:
            question_id = pool[cursor]
            cursor += 1
            is_held_out = reference_split(question_id) == "held-out"
            if is_held_out and held < held_out_per_category:
                held += 1
            elif not is_held_out and dev < per_category - held_out_per_category:
                dev += 1
            else:
                continue
            slug = f"alpha-{question_id[-4:]}"
            old = (
                (f"mem:old-{question_id[-4:]}",)
                if category in ("stale", "conflict", "superseded")
                else ()
            )
            questions.append(
                make_question(
                    question_id,
                    category=category,
                    query="which record holds the current answer",
                    gt_memory=(f"mem:{slug}",),
                    gt_old=old,
                )
            )
            if category == "alias":
                aliases.append(
                    {
                        "question_id": question_id,
                        "alias": "the current one",
                        "canonical": slug,
                        "memory_id": f"mem:{slug}",
                    }
                )
    return write_bank(root, questions, bank_version="public-synthetic-v1", aliases=aliases)


class ExplodingQuestions:
    """A question container that fails loudly the moment it is read.

    eval-bank-v1 section 4: a fitting function "must not traverse the held-out
    questions before it raises"; stale-conflict-scoring-v1 section 8: "the
    implementation must check ``split`` first and then read the questions".
    """

    def __iter__(self) -> Any:
        raise AssertionError("the questions were read before the split check")

    def __getitem__(self, index: Any) -> Any:
        raise AssertionError("the questions were read before the split check")

    def __len__(self) -> int:
        raise AssertionError("the questions were read before the split check")


class ExplodingArms(ExplodingQuestions):
    """The same idea for the second argument of ``fit_arm_weights``."""

    def __iter__(self) -> Any:
        raise AssertionError("the arms were read before the split check")

    def __getitem__(self, index: Any) -> Any:
        raise AssertionError("the arms were read before the split check")


# ---------------------------------------------------------------------------
# module fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def scoring() -> Any:
    """``eval.scoring.score`` -- arrives with E1.

    On a ref without it the test *fails* with a readable reason: "the feature
    does not exist here" is a result, not a reason to stay silent.
    """
    return require_module(
        "eval.scoring.score",
        why="打分契约 stale-conflict-scoring-v1 §5/§7/§8 需要 eval.scoring.score",
    )


@pytest.fixture(scope="module")
def bank_loader() -> Any:
    """``eval.banks.load`` -- arrives with E1."""
    return require_module("eval.banks.load", why="题库契约 eval-bank-v1 §2/§4 需要 eval.banks.load")


@pytest.fixture(scope="module")
def tool_runner() -> Any:
    """``eval.tool.runner`` -- arrives with E2, so an E1-only ref may skip it."""
    try:
        return importlib.import_module("eval.tool.runner")
    except ModuleNotFoundError:
        pytest.skip("eval.tool.runner 属于 E2；本 ref 还没有，不是 E1 的缺陷")


@pytest.fixture(scope="module")
def judge_calibrate() -> Any:
    """``eval.judge.calibrate`` -- arrives with E3, so an E1-only ref may skip."""
    try:
        return importlib.import_module("eval.judge.calibrate")
    except ModuleNotFoundError:
        pytest.skip("eval.judge.calibrate 属于 E3；本 ref 还没有，不是 E1 的缺陷")


# ---------------------------------------------------------------------------
# A. the report names the split it was asked for
# ---------------------------------------------------------------------------


def test_score_bank_echoes_the_requested_split_name(scoring: Any) -> None:
    """stale-conflict-scoring-v1 section 7 (lines 139-149).

    ``split`` is one of ``dev`` / ``held-out`` / ``all`` and the report has to
    say which one it is.  rev-25 only pinned the echo for ``all``; ``dev`` and
    ``held-out`` are new here.
    """
    questions = [
        make_question(question_id, gt_memory=("mem:alpha",))
        for question_id in ids_for_split("dev", 1) + ids_for_split("held-out", 1)
    ]
    predictions = {question["id"]: make_hits(("mem:alpha", "current")) for question in questions}

    for split in ("dev", "held-out", "all"):
        report = scoring.score_bank(questions, predictions, split=split, k=10)
        assert report["split"] == split, (
            f"the report claims {report['split']!r} but was asked for {split!r}"
        )


def test_dev_and_held_out_are_two_separate_numbers(scoring: Any) -> None:
    """stale-conflict-scoring-v1 section 3 (line 54) and section 7 (line 141).

    The two splits must be reported separately, never merged into one figure.
    Here the dev half hits every question and the held-out half hits nothing,
    so a merged report would show 0.5 for both.
    """
    dev_ids = ids_for_split("dev", 3)
    held_ids = ids_for_split("held-out", 3)
    questions = [
        make_question(question_id, gt_memory=("mem:alpha",)) for question_id in dev_ids + held_ids
    ]
    predictions = {question_id: make_hits(("mem:alpha", "current")) for question_id in dev_ids}

    dev_report = scoring.score_bank(questions, predictions, split="dev", k=10)
    held_report = scoring.score_bank(questions, predictions, split="held-out", k=10)

    assert dev_report["n"] == 3
    assert held_report["n"] == 3
    assert dev_report["hit_at"]["10"] == 1.0, "the dev half must score its own questions"
    assert held_report["hit_at"]["10"] == 0.0, "the held-out half must not inherit the dev hits"
    assert dev_report["hit_at"]["10"] != held_report["hit_at"]["10"], (
        "the two splits carry the same number, so they cannot be told apart"
    )


def test_the_dev_and_held_out_denominators_add_up_to_the_whole_bank(
    scoring: Any,
) -> None:
    """stale-conflict-scoring-v1 section 3 (line 54).

    "The denominator is the number of questions whose gold is non-empty and
    which fall into the selected split."  So the two splits partition the
    bank: their denominators add up to the whole bank.
    """
    dev_ids = ids_for_split("dev", 4)
    held_ids = ids_for_split("held-out", 4)
    questions = [
        make_question(question_id, gt_memory=("mem:alpha",)) for question_id in dev_ids + held_ids
    ]
    predictions = {question["id"]: make_hits(("mem:alpha", "current")) for question in questions}

    dev_n = scoring.score_bank(questions, predictions, split="dev", k=10)["n"]
    held_n = scoring.score_bank(questions, predictions, split="held-out", k=10)["n"]
    all_n = scoring.score_bank(questions, predictions, split="all", k=10)["n"]

    assert dev_n == len(dev_ids)
    assert held_n == len(held_ids)
    assert all_n == len(questions)
    assert dev_n + held_n == all_n


def test_a_held_out_prediction_cannot_change_the_dev_report(scoring: Any) -> None:
    """eval-bank-v1 section 4 (line 98) and stale-conflict-scoring-v1 section 7.

    A held-out question is reported on its own, but its prediction must not
    leak into the dev figures -- neither the denominator nor a ratio.
    """
    dev_ids = ids_for_split("dev", 2)
    held_ids = ids_for_split("held-out", 2)
    questions = [
        make_question(question_id, gt_memory=("mem:alpha",)) for question_id in dev_ids + held_ids
    ]
    dev_predictions = {question_id: make_hits(("mem:alpha", "current")) for question_id in dev_ids}
    with_held_out = dict(dev_predictions)
    with_held_out.update(
        {question_id: make_hits(("mem:alpha", "current")) for question_id in held_ids}
    )

    without = scoring.score_bank(questions, dev_predictions, split="dev", k=10)
    with_extra = scoring.score_bank(questions, with_held_out, split="dev", k=10)

    assert without["n"] == with_extra["n"] == len(dev_ids)
    assert without["hit_at"] == with_extra["hit_at"]
    assert without["by_source"] == with_extra["by_source"]
    assert without["remember"] == with_extra["remember"]


# ---------------------------------------------------------------------------
# B. the split is a pure function of the question id
# ---------------------------------------------------------------------------


def test_the_reported_split_matches_an_independent_implementation(
    scoring: Any,
) -> None:
    """eval-bank-v1 section 4 (lines 85-94).

    The split is a pure function of the id: ``held-out`` iff the first eight
    hex digits of ``sha256("eval-bank-v1:" + id)`` are strictly below
    ``0x4CCCCCCC``.  Every one of 300 ids is classified through the report
    and compared with an implementation written from the contract text alone.
    """
    mismatches: list[str] = []
    for index in range(1, 301):
        question_id = f"syn-{index:04d}"
        question = make_question(question_id, gt_memory=("mem:alpha",))
        in_dev = scoring.score_bank([question], {}, split="dev", k=10)["n"] == 1
        in_held = scoring.score_bank([question], {}, split="held-out", k=10)["n"] == 1
        expected = reference_split(question_id)
        if (in_dev and expected != "dev") or (in_held and expected != "held-out"):
            mismatches.append(question_id)
        if in_dev == in_held:
            mismatches.append(question_id)
    assert not mismatches, (
        "the reported split disagrees with the eval-bank-v1 section 4 formula "
        f"for: {mismatches[:5]} (and {len(mismatches) - 5} more)"
    )


def test_the_threshold_value_itself_is_counted_as_dev(scoring: Any) -> None:
    """eval-bank-v1 section 4 (line 94): "the threshold itself counts as dev".

    The condition is a strict ``<``, so an id whose digest prefix is exactly
    the threshold value lands in *dev*.  The property is checked through the
    report, not through a split helper.
    """
    digest = hashlib.sha256((SPLIT_SALT + THRESHOLD_ID).encode("utf-8")).hexdigest()
    assert int(digest[:8], 16) == SPLIT_THRESHOLD, (
        f"the pinned id {THRESHOLD_ID!r} no longer hashes to the threshold (prefix {digest[:8]!r})"
    )

    question = make_question(THRESHOLD_ID, gt_memory=("mem:alpha",))
    assert scoring.score_bank([question], {}, split="dev", k=10)["n"] == 1
    assert scoring.score_bank([question], {}, split="held-out", k=10)["n"] == 0


def test_the_id_one_step_below_the_threshold_is_counted_as_held_out(
    scoring: Any,
) -> None:
    """eval-bank-v1 section 4 (lines 90-94): the comparison is strict.

    One step below the threshold the bucket flips to held-out.
    """
    digest = hashlib.sha256((SPLIT_SALT + BELOW_THRESHOLD_ID).encode("utf-8")).hexdigest()
    assert int(digest[:8], 16) == SPLIT_THRESHOLD - 1

    question = make_question(BELOW_THRESHOLD_ID, gt_memory=("mem:alpha",))
    assert scoring.score_bank([question], {}, split="held-out", k=10)["n"] == 1
    assert scoring.score_bank([question], {}, split="dev", k=10)["n"] == 0


# ---------------------------------------------------------------------------
# C. the fitting entry points stop before they read anything
# ---------------------------------------------------------------------------


def test_fit_arm_weights_rejects_all_before_reading_the_questions(
    tool_runner: Any,
) -> None:
    """eval-bank-v1 section 4 (line 98) and eval-tool-v1 section 7.

    ``all`` is a reporting split, not a fitting one.  The question container
    explodes on every read, so an ``AssertionError`` instead of a
    ``ValueError`` proves the questions were read first.

    rev-25 pinned ``held-out`` this way; ``all`` was only checked against a
    normal question list.
    """
    with pytest.raises(ValueError):
        tool_runner.fit_arm_weights(ExplodingQuestions(), [], split="all")


def test_fit_arm_weights_rejects_before_reading_the_arms(tool_runner: Any) -> None:
    """eval-bank-v1 section 4 (line 98) and eval-tool-v1 section 7.

    The same rule holds for the second argument: the split is checked before
    the arms are looked at.
    """
    questions = [make_question("syn-0001", gt_memory=("mem:alpha",))]
    with pytest.raises(ValueError):
        tool_runner.fit_arm_weights(questions, ExplodingArms(), split="held-out")


def test_fit_prompt_rejects_all_before_reading_the_labels(
    judge_calibrate: Any,
) -> None:
    """eval-bank-v1 section 4 (line 98) and eval-judge-v1 section 5.

    ``all`` is refused by the prompt fitting entry point too, and the refusal
    happens before the labels are read.
    """
    with pytest.raises(ValueError):
        judge_calibrate.fit_prompt(ExplodingQuestions(), split="all")


# ---------------------------------------------------------------------------
# D. the loader and the 30% rule (the enforcement is not in the contract)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=False,
    reason=(
        "eval-bank-v1 §4/§5 只说 public-synthetic-v1 这一版题库「每类恰好 30 题、"
        "其中恰好 9 题 held-out」，没有规定装载器必须强制这个计数；这是实现里的"
        "行为，契约没写，所以不把它当成必须满足的要求。"
    ),
)
def test_the_loader_rejects_a_public_synthetic_bank_that_is_not_thirty_per_category(
    bank_loader: Any, tmp_path: Path
) -> None:
    """eval-bank-v1 section 4 (line 96): 30 questions per category.

    The contract states the count as a property of the shipped bank, not as a
    rule the loader enforces, so this test is written as a non-strict xfail:
    if the loader does enforce it, the test reports an xpass and nobody has
    to chase it; if it stops enforcing it, the xfail stays visible.
    """
    root = build_public_shaped_bank(tmp_path / "bank", per_category=29, held_out_per_category=9)
    with pytest.raises(ValueError):
        bank_loader.load_bank(root)


@pytest.mark.xfail(
    strict=False,
    reason=(
        "同上：eval-bank-v1 §4 只把 9/30 说成 public-synthetic-v1 的计数性质，"
        "没有钉住装载器必须因为 held-out 数不对而拒绝，所以不断言错误码，"
        "也不当成必须满足的契约要求。"
    ),
)
def test_the_loader_rejects_a_public_synthetic_bank_without_nine_held_out(
    bank_loader: Any, tmp_path: Path
) -> None:
    """eval-bank-v1 section 4 (line 96): exactly 9 held-out questions per class.

    30 questions per category, but only 8 of them fall into the held-out
    bucket.  The contract does not require the loader to refuse this, so the
    test is a non-strict xfail.
    """
    root = build_public_shaped_bank(tmp_path / "bank", per_category=30, held_out_per_category=8)
    with pytest.raises(ValueError):
        bank_loader.load_bank(root)


# ---------------------------------------------------------------------------
# E. the split is not a question field (eval-bank-v1 section 3, rule 6)
# ---------------------------------------------------------------------------


def test_the_loader_rejects_a_bank_whose_question_carries_a_split_field(
    bank_loader: Any, tmp_path: Path
) -> None:
    """eval-bank-v1 section 3 rule 6 (line 75) and line 79.

    "Whoever writes ``split`` into a question, the validator rejects it, reason
    code ``split_field_forbidden``."  rev-25 pins this on ``validate_question``;
    here the *loader* has to refuse the bank as well, and the failure message
    may only carry the reason code -- never the question text, the gold ids or
    a path (line 79).
    """
    secret_query = "which record holds the quokka answer"
    secret_gold = "mem:quokka-ledger"
    question = make_question("syn-0001", query=secret_query, gt_memory=(secret_gold,))
    question["split"] = "dev"

    root = write_bank(tmp_path / "bank", [question])
    with pytest.raises(ValueError) as excinfo:
        bank_loader.load_bank(root)

    message = str(excinfo.value)
    assert "split_field_forbidden" in message, (
        f"the failure does not carry the reason code: {message!r}"
    )
    assert secret_query not in message, "the question text leaked into the failure"
    assert secret_gold not in message, "the gold id leaked into the failure"
    assert str(tmp_path) not in message, "a file system path leaked into the failure"


# ---------------------------------------------------------------------------
# F. the per-source report (stale-conflict-scoring-v1 section 4)
# ---------------------------------------------------------------------------


def test_each_source_path_reports_exactly_the_five_contract_fields(
    scoring: Any,
) -> None:
    """stale-conflict-scoring-v1 section 4 (lines 66-76).

    A path with questions reports ``n``, ``hit_at_1``, ``hit_at_5``,
    ``hit_at_10`` and ``wilson95_hit_at_10`` -- and nothing else.  rev-25 only
    checked that those keys are *present*; the exact key set is pinned here.
    """
    question = make_question(
        "syn-0001",
        gt_memory=("mem:alpha",),
        gt_notes=("kh:catalog/lead.md#Lead",),
        gt_conversations=("conv:paper-lantern:s1@0",),
    )
    predictions = {
        "syn-0001": make_hits(
            ("mem:alpha", "current"),
            ("kh:catalog/lead.md#Lead", "current"),
            ("conv:paper-lantern:s1@0", "current"),
        )
    }
    report = scoring.score_bank([question], predictions, split="all", k=10)

    assert set(report["by_source"]) == {"memory", "notes", "conversations"}
    for source, entry in report["by_source"].items():
        assert set(entry) == set(SOURCE_FIELDS), (
            f"the {source} path reports {sorted(entry)} instead of {sorted(SOURCE_FIELDS)}"
        )
        assert entry["n"] == 1
        assert entry["hit_at_5"] == 1.0
        assert entry["hit_at_10"] == 1.0
        lower, upper = entry["wilson95_hit_at_10"]
        assert 0.0 <= lower <= upper <= 1.0

    # The window is global (section 4, line 62): only the memory gold sits at
    # global position 1, the note gold at position 2 and the conversation gold
    # at position 3, so only the memory path may report a hit at 1.
    assert report["by_source"]["memory"]["hit_at_1"] == 1.0
    assert report["by_source"]["notes"]["hit_at_1"] == 0.0
    assert report["by_source"]["conversations"]["hit_at_1"] == 0.0


def test_a_path_whose_questions_are_all_held_out_reports_only_n(
    scoring: Any,
) -> None:
    """stale-conflict-scoring-v1 section 4 (line 76).

    "When ``n = 0`` that path reports only ``n`` -- no ratio, no interval."
    Here the notes gold sits on a held-out question, so the notes path drops
    out of the dev report entirely while the same path still reports five
    fields for the ``all`` report.
    """
    dev_id = ids_for_split("dev", 1)[0]
    held_id = ids_for_split("held-out", 1)[0]
    questions = [
        make_question(dev_id, gt_memory=("mem:alpha",)),
        make_question(held_id, gt_notes=("kh:catalog/lead.md#Lead",)),
    ]
    predictions = {question["id"]: make_hits(("mem:alpha", "current")) for question in questions}

    dev_report = scoring.score_bank(questions, predictions, split="dev", k=10)
    all_report = scoring.score_bank(questions, predictions, split="all", k=10)

    assert dev_report["by_source"]["notes"] == {"n": 0}
    assert all_report["by_source"]["notes"]["n"] == 1
    assert set(all_report["by_source"]["notes"]) == set(SOURCE_FIELDS)


def test_the_source_window_follows_the_global_window(scoring: Any) -> None:
    """stale-conflict-scoring-v1 section 4 (line 62).

    "The source hit@k takes the global top k *first* and then looks at the
    source -- not 'pick this source's hits and then take the top k'."

    The memory gold sits at global position 3.  A per-source-then-cut
    implementation would report ``hit_at_1 == 1.0`` for the memory path (it is
    that path's own first hit); the contract's global cut reports ``0.0`` and
    only counts it from ``hit_at_5`` on.  rev-25's case (a single memory hit at
    position 11) cannot tell the two implementations apart.
    """
    question = make_question(
        "syn-0001",
        gt_memory=("mem:target",),
        gt_notes=("kh:catalog/lead.md#Lead",),
    )
    hits = make_hits(
        ("kh:catalog/other.md#Other", "current"),  # global position 1
        ("mem:filler-a", "current"),  # global position 2
        ("mem:target", "current"),  # global position 3 -- the memory gold
        ("kh:catalog/lead.md#Lead", "current"),  # global position 4 -- the note gold
        ("mem:filler-b", "current"),  # global position 5
    )
    report = scoring.score_bank([question], {"syn-0001": hits}, split="all", k=10)

    assert report["hit_at"]["1"] == 0.0, "the global first hit is not a gold"
    assert report["hit_at"]["5"] == 1.0
    memory = report["by_source"]["memory"]
    assert memory["n"] == 1
    assert memory["hit_at_1"] == 0.0, (
        "the memory path counted a hit outside the global top 1 -- the window "
        "was taken per source instead of globally"
    )
    assert memory["hit_at_5"] == 1.0
    assert memory["hit_at_10"] == 1.0
    assert report["by_source"]["notes"]["hit_at_1"] == 0.0
    assert report["by_source"]["notes"]["hit_at_5"] == 1.0


def test_a_path_denominator_counts_questions_with_gold_even_without_a_hit(
    scoring: Any,
) -> None:
    """stale-conflict-scoring-v1 section 3 (line 54) and section 4 (line 60).

    The denominator of a path is the number of questions whose gold for that
    path is non-empty -- not the number of hits.  The second question has a
    memory gold but no prediction at all; it stays in the memory denominator
    and counts as a miss.
    """
    first = make_question("syn-0001", gt_memory=("mem:alpha",))
    second = make_question("syn-0002", gt_memory=("mem:beta",))
    predictions = {"syn-0001": make_hits(("mem:alpha", "current"))}

    report = scoring.score_bank([first, second], predictions, split="all", k=10)

    assert report["n"] == 2
    assert report["by_source"]["memory"]["n"] == 2, (
        "the question without a prediction was dropped from the memory denominator"
    )
    assert report["by_source"]["memory"]["hit_at_10"] == 0.5
    assert report["by_source"]["notes"] == {"n": 0}


def test_an_unknown_prefix_hit_changes_no_path(scoring: Any) -> None:
    """stale-conflict-scoring-v1 section 4 (line 64).

    "``mem:`` -> memory, ``kh:`` or ``note:`` -> notes, ``conv:`` ->
    conversations; the rest is ignored and credits no path at all."

    The report of a run whose only hit carries an unknown prefix must be
    identical to the report of a run without any prediction: no path may gain
    a hit, a denominator or a ratio from it.
    """
    question = make_question("syn-0001", gt_memory=("mem:alpha",))

    with_unknown = scoring.score_bank(
        [question],
        {"syn-0001": make_hits(("xyz:alpha", "current"))},
        split="all",
        k=10,
    )
    without_any = scoring.score_bank([question], {}, split="all", k=10)

    assert with_unknown["by_source"] == without_any["by_source"], (
        "an unknown prefix changed a source path"
    )
    assert with_unknown["hit_at"] == without_any["hit_at"]
    assert with_unknown["n"] == without_any["n"]
    for source, entry in with_unknown["by_source"].items():
        if "hit_at_10" in entry:
            assert entry["hit_at_10"] == 0.0, f"the unknown prefix credited the {source} path"


# ---------------------------------------------------------------------------
# G. the command (stale-conflict-scoring-v1 sections 7 and 9)
# ---------------------------------------------------------------------------


def _tested_repo_root() -> Path:
    """The checkout (or ``run_at_ref.sh`` worktree) that holds this suite."""
    return Path(__file__).resolve().parents[3]


def _child_pythonpath() -> str:
    """Put the ref under test on the child interpreter's path.

    ``pyproject.toml`` has ``pythonpath = ["."]``, so a plain ``pytest`` run
    from the repository root imports ``eval`` in the *parent*; but it does not
    export ``PYTHONPATH``.  The scoring command runs from ``tmp_path``, where
    ``python -m eval.scoring`` cannot see the repository, so the child env has
    to carry the root (and the source trees) itself.  This only changes the
    child's environment -- never the process-wide one, and never the
    implementation.
    """
    tree = _tested_repo_root()
    paths = [str(tree), str(tree / "src")]
    paths += [str(p) for p in sorted((tree / "packages").glob("*/src"))]
    paths += [str(p) for p in sorted((tree / "packages" / "adapters").glob("*/src"))]
    inherited = os.environ.get("PYTHONPATH")
    if inherited:
        paths.append(inherited)
    return os.pathsep.join(paths)


def run_scoring_cli(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run ``python -m eval.scoring`` the way a user would.

    The child gets the ref under test on ``PYTHONPATH`` (see
    :func:`_child_pythonpath`); its working directory stays ``cwd`` so the
    test also proves the command works from outside the repository.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = _child_pythonpath()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "eval.scoring", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def build_cli_bank(tmp_path: Path) -> tuple[Path, list[dict[str, Any]], dict[str, Any]]:
    """A tiny bank plus the predictions that go with it."""
    secret_query = "which record holds the quokka answer"
    secret_gold = "mem:quokka-ledger"
    hit_only = "mem:quokka-needle"
    questions = [
        make_question("syn-0001", query=secret_query, gt_memory=(secret_gold,)),
        make_question("syn-0002", query=secret_query, gt_memory=(secret_gold,)),
    ]
    root = write_bank(tmp_path / "bank", questions)
    predictions = {
        "syn-0001": make_hits((secret_gold, "current"), (hit_only, "current")),
    }
    predictions_path = tmp_path / "predictions.jsonl"
    with predictions_path.open("w", encoding="utf-8", newline="\n") as handle:
        for question_id, hits in predictions.items():
            handle.write(json.dumps({"id": question_id, "hits": hits}, ensure_ascii=False) + "\n")
    return root, questions, predictions


def test_the_scoring_command_prints_exactly_one_json_object(tmp_path: Path) -> None:
    """stale-conflict-scoring-v1 section 9 (line 170).

    "When the exit code is 0, the standard output is one whole JSON object and
    no other text."
    """
    root, _questions, _predictions = build_cli_bank(tmp_path)
    completed = run_scoring_cli(
        [
            "--bank",
            str(root),
            "--predictions",
            str(tmp_path / "predictions.jsonl"),
            "--split",
            "all",
            "--k",
            "10",
        ],
        cwd=tmp_path,
    )

    assert completed.returncode == 0, completed.stderr
    stdout = completed.stdout.strip()
    assert stdout.startswith("{") and stdout.endswith("}"), (
        f"the standard output is not a single JSON object: {stdout[:200]!r}"
    )
    report = json.loads(stdout)
    assert isinstance(report, dict)
    assert set(report) == set(REPORT_KEYS)


def test_the_scoring_command_prints_the_same_report_as_score_bank(
    scoring: Any, tmp_path: Path
) -> None:
    """stale-conflict-scoring-v1 section 7 (line 134) and section 9 (line 170).

    The command prints the report of the same bank, so the printed JSON has to
    be exactly what ``score_bank`` returns for the same inputs -- not a
    second, slightly different summary.
    """
    root, questions, predictions = build_cli_bank(tmp_path)
    completed = run_scoring_cli(
        [
            "--bank",
            str(root),
            "--predictions",
            str(tmp_path / "predictions.jsonl"),
            "--split",
            "all",
            "--k",
            "10",
        ],
        cwd=tmp_path,
    )
    assert completed.returncode == 0, completed.stderr

    direct = scoring.score_bank(
        questions, predictions, split="all", k=10, bank_version="synthetic-v1"
    )
    assert json.loads(completed.stdout) == direct


def test_the_scoring_command_rejects_an_invalid_split_with_a_reason_code_only(
    tmp_path: Path,
) -> None:
    """stale-conflict-scoring-v1 section 9 (line 170).

    "When the bank directory does not exist, the predictions cannot be read or
    the arguments are invalid, the exit code is non-zero and the standard
    error only carries the reason code, never the question text."

    The last two assertions ("one line", "shorter than 200 characters") are
    **operational thresholds of this suite, not contract text**: the contract
    only says that the standard error carries the reason code.  They are
    pinned here because a reason code is a short code, but a reworded error
    message would be reported as a failure of this suite rather than of the
    contract.
    """
    root, _questions, _predictions = build_cli_bank(tmp_path)
    completed = run_scoring_cli(
        [
            "--bank",
            str(root),
            "--predictions",
            str(tmp_path / "predictions.jsonl"),
            "--split",
            "not-a-split",
            "--k",
            "10",
        ],
        cwd=tmp_path,
    )

    assert completed.returncode != 0, "an invalid argument must not exit 0"
    assert completed.stdout.strip() == "", "a failure must not print a report"
    stderr = completed.stderr.strip()
    assert stderr, "a failure must explain itself"
    assert "split" in stderr, f"the reason code does not name the offending argument: {stderr!r}"
    assert "Traceback" not in stderr
    assert str(tmp_path) not in stderr, "a file system path leaked into stderr"
    # The two thresholds below are operational, not contract text: the
    # contract (line 170) only says that stderr carries the reason code.
    assert len(stderr.splitlines()) == 1, "stderr must carry one reason code"
    assert len(stderr) < 200, f"the reason code is unreasonably long: {stderr!r}"


def test_the_scoring_command_prints_no_questions_gold_or_hit_ids(
    tmp_path: Path,
) -> None:
    """stale-conflict-scoring-v1 section 7 (line 134).

    "The return value of ``score_bank`` and the JSON it prints contain only the
    version number, the split name, ``k``, the counts, the ratios and the
    intervals.  They must not contain the question text, the gold text, the hit
    ids, the list of question ids or file system paths."

    rev-25 pinned this on the *returned* value and on ``eval.tool``; here it is
    the printed JSON of the scoring command.
    """
    root, _questions, _predictions = build_cli_bank(tmp_path)
    completed = run_scoring_cli(
        [
            "--bank",
            str(root),
            "--predictions",
            str(tmp_path / "predictions.jsonl"),
            "--split",
            "all",
            "--k",
            "10",
        ],
        cwd=tmp_path,
    )
    assert completed.returncode == 0, completed.stderr

    blob = completed.stdout
    assert "which record holds the quokka answer" not in blob, "the question leaked"
    assert "mem:quokka-ledger" not in blob, "a gold id leaked"
    assert "mem:quokka-needle" not in blob, "a hit id leaked"
    assert "syn-0001" not in blob, "a question id leaked"
    assert "syn-0002" not in blob, "a question id leaked"
    assert str(tmp_path) not in blob, "a file system path leaked"
    assert "mem:" not in blob, "an id prefix leaked"
    assert "kh:" not in blob, "an id prefix leaked"
    assert "conv:" not in blob, "an id prefix leaked"


# ---------------------------------------------------------------------------
# dedup table -- what rev-25 already pins (branch minimax/eval-acceptance,
# tests/acceptance/eval/test_scoring_rules.py and test_holdout_isolation.py)
# ---------------------------------------------------------------------------
#
# rev-25 already pins, and this file therefore does NOT repeat:
#
#   * hit@k: empty gold is "not applicable", hit is 1/0 and not a ratio, the
#     k-th hit is in and the (k+1)-th is out, the window is taken after
#     de-duplication, k < 1 and a boolean k are refused;
#   * the four remember judgements, all five non-current markers, an omitted
#     status, an empty status, a repeated id keeping its first rank and
#     status, the old id outside the window;
#   * the shape of the report, the echo of ``bank_version``, the fixed
#     ``hit_at`` keys, the remember block, "ordinary questions do not enter
#     the remember denominators", "a missing prediction stays in the
#     denominator", "extra prediction ids are ignored";
#   * every source prefix (``mem:`` / ``kh:`` / ``note:`` / ``conv:``) and an
#     unknown prefix giving no path any credit;
#   * ``n = 0`` reports only ``n`` (for a path without gold);
#   * the source path fields being *present* (not the exact key set);
#   * the ten-notes-first case: a memory gold at global position 11 gives
#     ``by_source.memory.hit_at_10 == 0`` while the overall hit@10 is 1;
#   * the returned report leaking no question, gold, hit id, question id or
#     path;
#   * ``split_of`` matching an independent implementation over 300 ids, the
#     threshold value counting as dev, one step below the threshold counting
#     as held-out, and the split not normalising case or whitespace;
#   * ``fit_thresholds`` refusing ``held-out``/``all`` before reading the
#     questions or the predictions, ``fit_arm_weights`` and ``fit_prompt``
#     refusing ``held-out`` before reading, and all three accepting ``dev``;
#   * the manifest keys and digest, the questions file format, a tampered
#     digest, the shipped public bank holding 30 questions and 9 held-out per
#     category, and its generator check;
#   * ``validate_question`` refusing a ``split`` field with the reason code
#     ``split_field_forbidden``, and the failure message leaking neither the
#     question text nor the gold ids.
#
# What this file adds on top of that:
#
#   1. the report echoes ``dev`` / ``held-out`` as well as ``all``;
#   2. the two splits carry *different* numbers, so they cannot be one merged
#      figure;
#   3. the dev and held-out denominators add up to the whole bank;
#   4. a held-out prediction cannot change the dev report;
#   5. the split of the *report* (not of a helper) matches an independent
#      implementation for 300 ids, and the threshold boundary ids are
#      classified by the report;
#   6. ``fit_arm_weights`` refuses ``all`` before reading, and refuses before
#      reading the arms; ``fit_prompt`` refuses ``all`` before reading;
#   7. the loader refuses a ``public-synthetic-v1`` bank that is not 30/9
#      (xfail, the contract does not require it) and refuses a bank whose
#      question carries a ``split`` field;
#   8. each source path reports *exactly* the five fields, a path that drops
#      out of the split reports only ``n``, the source window follows the
#      global window, a path denominator counts questions with gold even
#      without a hit, and an unknown prefix changes no path at all;
#   9. the command prints exactly one JSON object, prints the very report
#      ``score_bank`` returns, refuses an invalid split with a reason code
#      only, and prints no question, gold, hit id, question id or path.
