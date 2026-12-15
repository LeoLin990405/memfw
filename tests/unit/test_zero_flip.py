"""Unit tests for the ``zero_flip`` gate (add-risk-test-matrix, spec eval-tool).

Requirement: zero_flip 门槛

Every question bank, backend and arm here is synthetic: the public synthetic
bank under ``eval/banks/public-v1`` and made-up question ids. Outputs go to
``tmp_path``.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

from eval.banks.load import load_bank
from eval.banks.split import split_of
from eval.tool.arms import validate_arm
from eval.tool.lexical import LexicalIndex
from eval.tool.runner import run_questions
from eval.tool.stats import exact_mcnemar

_REPO = Path(__file__).resolve().parents[2]
_BANK = _REPO / "eval" / "banks" / "public-v1"
_ABLATION = _REPO / "eval" / "tool" / "ablation-arms.json"
_ARM = {
    "name": "lex",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "rerank": False,
}


def _tuning() -> Any:
    from eval.tool import tuning

    return tuning


# --------------------------------------------------------------------------- helpers


class _Breaks:
    """Wraps a backend; one question id gets empty channels (a sure miss)."""

    def __init__(self, inner: Any, broken: str) -> None:
        self.inner = inner
        self.broken = broken

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        channels = list(self.inner.retrieve(question, arm))
        if str(question["id"]) == self.broken:
            return [{**channel, "hits": []} for channel in channels]
        return channels


def _run(tmp: Path, backend: Any) -> Path:
    bank = load_bank(_BANK)
    run_questions(
        bank.questions,
        [_ARM],
        backend,
        split="dev",
        k=10,
        results_dir=tmp,
        bank_version=str(bank.manifest["bank_version"]),
        questions_sha256=str(bank.manifest["questions_sha256"]),
    )
    return tmp


def _items(root: Path) -> list[dict[str, Any]]:
    text = (root / "items.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = _tuning().main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return int(code), out.getvalue(), err.getvalue()


def _row(qid: str, hit: int | None, remember: int | None = None) -> dict[str, Any]:
    return {"id": qid, "arm": "a", "hit_at_10": hit, "remember_correct": remember}


# --------------------------------------------------------------------------- scenario 1


def test_same_commit_twice_passes(tmp_path: Path) -> None:
    """Scenario: 同一提交两次运行."""

    first = _run(tmp_path / "a", LexicalIndex(_BANK))
    second = _run(tmp_path / "b", LexicalIndex(_BANK))
    assert (first / "items.jsonl").read_bytes() == (second / "items.jsonl").read_bytes()
    result = _tuning().zero_flip(_items(first), _items(second))
    assert result["pass"] is True
    assert result["flips"] == []
    assert result["baseline_correct"] > 0  # the gate had something to protect
    code, out, err = _cli(["zero-flip", "--baseline", str(first), "--candidate", str(second)])
    assert (code, err) == (0, "")
    assert json.loads(out) == result


# --------------------------------------------------------------------------- scenario 2


def test_one_correct_question_broken_fails_with_its_id(tmp_path: Path) -> None:
    """Scenario: 一道基线答对的题被改错."""

    base = _run(tmp_path / "base", LexicalIndex(_BANK))
    correct = [row["id"] for row in _items(base) if row["hit_at_10"] == 1]
    assert correct, "the synthetic bank must have at least one hit for the lexical arm"
    victim = correct[len(correct) // 2]
    cand = _run(tmp_path / "cand", _Breaks(LexicalIndex(_BANK), victim))
    changed = [
        left["id"] for left, right in zip(_items(base), _items(cand), strict=True) if left != right
    ]
    assert changed == [victim]  # the stand-in arm differs on exactly one question
    result = _tuning().zero_flip(_items(base), _items(cand))
    assert result["pass"] is False
    assert result["flips"] == [victim]
    assert result["by_metric"]["hit_at_10"] == [victim]
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(cand)])
    assert (code, err) == (1, "")
    assert json.loads(out)["flips"] == [victim]


def test_baseline_wrong_questions_do_not_count() -> None:
    base = [_row("q1", 0), _row("q2", 1), _row("q3", None)]
    cand = [_row("q1", 0), _row("q2", 1), _row("q3", 0)]
    result = _tuning().zero_flip(base, cand)
    assert result["pass"] is True
    assert result["baseline_correct"] == 1
    assert result["n"] == 3


def test_lost_judgement_counts_as_a_flip() -> None:
    """A baseline-correct question the candidate no longer judges fails closed."""

    base = [_row("q1", 1), _row("q2", 0, 1)]
    cand = [_row("q1", None), _row("q2", 0, None)]
    result = _tuning().zero_flip(base, cand)
    assert result["flips"] == ["q1", "q2"]
    assert result["by_metric"] == {"hit_at_10": ["q1"], "remember_correct": ["q2"]}


def test_flips_are_sorted_and_unique() -> None:
    base = [_row("q9", 1, 1), _row("q1", 1, None)]
    cand = [_row("q1", 0, None), _row("q9", 0, 0)]
    result = _tuning().zero_flip(base, cand)
    assert result["flips"] == ["q1", "q9"]


@pytest.mark.parametrize(
    ("base", "cand", "code"),
    [
        ([_row("q1", 1)], [_row("q2", 1)], "id_mismatch"),
        ([_row("q1", 1)], [], "id_mismatch"),
        ([_row("q1", 1), _row("q1", 1)], [_row("q1", 1)], "duplicate_id"),
        ([_row("q1", 1)], [_row("q1", 1), _row("q1", 1)], "duplicate_id"),
        ([_row("q1", True)], [_row("q1", 1)], "metric_value"),  # type: ignore[arg-type]
        ([_row("q1", 2)], [_row("q1", 1)], "metric_value"),
        ([{"id": "q1"}], [_row("q1", 1)], "metric_value"),
        ([{"id": 7, "hit_at_10": 1, "remember_correct": None}], [_row("q1", 1)], "question_id"),
        ([{"id": "", "hit_at_10": 1, "remember_correct": None}], [_row("q1", 1)], "question_id"),
        (["not a row"], [_row("q1", 1)], "question_id"),
    ],
)
def test_bad_inputs_are_refused(base: Any, cand: Any, code: str) -> None:
    with pytest.raises(ValueError) as caught:
        _tuning().zero_flip(base, cand)
    assert str(caught.value) == code


def test_empty_inputs_are_refused() -> None:
    """No question is no evidence; the gate does not pass on nothing."""

    with pytest.raises(ValueError) as caught:
        _tuning().zero_flip([], [])
    assert str(caught.value) == "items_empty"


def test_pairs_by_id_not_by_position() -> None:
    base = [_row("q1", 1), _row("q2", 0)]
    cand = [_row("q2", 0), _row("q1", 1)]
    result = _tuning().zero_flip(base, cand)
    assert result["pass"] is True
    assert result["flips"] == []


def test_remember_only_flip_and_protected_count() -> None:
    base = [_row("q1", 0, 1), _row("q2", 1, None), _row("q3", 0, 0)]
    cand = [_row("q3", 1, 1), _row("q2", 1, None), _row("q1", 0, 0)]
    result = _tuning().zero_flip(base, cand)
    assert result["baseline_correct"] == 2  # q1 (remember) and q2 (hit)
    assert result["by_metric"] == {"hit_at_10": [], "remember_correct": ["q1"]}
    assert result["flips"] == ["q1"]


@pytest.mark.parametrize("metrics", [[], ["hit_at_10", "hit_at_10"], ["memory"]])
def test_metrics_must_be_known_and_non_empty(metrics: list[str]) -> None:
    with pytest.raises(ValueError) as caught:
        _tuning().zero_flip([_row("q1", 1)], [_row("q1", 0)], metrics=metrics)
    assert str(caught.value) == "metrics"


def test_accept_rows_carry_remember_correct() -> None:
    """accept() maps its per-question bits: overall -> hit_at_10, remember kept."""

    rows = [{"id": "q1"}, {"id": "q2"}]
    base = [{"overall": 1, "remember_correct": 1}, {"overall": 1, "remember_correct": None}]
    tuned = [{"overall": 1, "remember_correct": 0}, {"overall": 0, "remember_correct": None}]
    result = _tuning()._zero_flip_bits(rows, base, tuned)
    assert result["by_metric"] == {"hit_at_10": ["q2"], "remember_correct": ["q1"]}


# --------------------------------------------------------------------------- scenario 3


def _ids(split: str, count: int, prefix: str, start: int = 0) -> list[str]:
    found: list[str] = []
    number = start
    while len(found) < count:
        item = f"{prefix}-{number:04d}"
        if split_of(item) == split:
            found.append(item)
        number += 1
    return found


def _question(qid: str, memory: list[str] | None = None, notes: list[str] | None = None) -> dict:
    return {
        "id": qid,
        "category": "ordinary",
        "intent": "lookup",
        "query": f"Synthetic zero flip question {qid[-4:]}?",
        "gt_memory": list(memory or []),
        "gt_notes": list(notes or []),
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }


def _hits(ids: list[str]) -> list[dict[str, str]]:
    return [{"id": item, "status": "current"} for item in ids]


class _Table:
    def __init__(self, table: dict[str, list[dict[str, Any]]]) -> None:
        self.table = table

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        return json.loads(json.dumps(self.table[str(question["id"])]))


def _notes_rows(ids: list[str], table: dict, questions: list) -> None:
    """Gold note at qdrant rank 1: fill buries it past k, rrf finds it."""

    for qid in ids:
        gold = f"kh:catalog/{qid}-gold.md#Current"
        questions.append(_question(qid, notes=[gold]))
        table[qid] = [
            {"name": "memory", "hits": _hits([f"mem:{qid}-junk-{i}" for i in range(10)])},
            {"name": "bm25s", "hits": _hits([f"kh:catalog/{qid}-j{i}.md#C" for i in range(10)])},
            {"name": "qdrant", "hits": _hits([gold])},
        ]


def _memory_rows(ids: list[str], table: dict, questions: list) -> None:
    """Gold memory at memory rank 5: fill finds it, rrf drowns it."""

    for qid in ids:
        gold = f"mem:{qid}-gold"
        memory = [f"mem:{qid}-junk-{i}" for i in range(4)] + [gold]
        memory += [f"mem:{qid}-junk-{i}" for i in range(4, 9)]
        questions.append(_question(qid, memory=[gold]))
        table[qid] = [
            {"name": "memory", "hits": _hits(memory)},
            {"name": "bm25s", "hits": _hits([f"kh:catalog/{qid}-j{i}.md#C" for i in range(10)])},
            {"name": "qdrant", "hits": _hits([f"kh:catalog/{qid}-o{i}.md#C" for i in range(10)])},
        ]


def _five_wins_one_loss() -> tuple[dict[str, Any], list[dict[str, Any]], _Table, str]:
    arms = json.loads(_ABLATION.read_text(encoding="utf-8"))
    base_arm = validate_arm(next(arm for arm in arms if arm["name"] == "l4-all"))
    fit_questions: list[dict[str, Any]] = []
    fit_table: dict[str, list[dict[str, Any]]] = {}
    _notes_rows(_ids("dev", 6, "ordinary"), fit_table, fit_questions)
    rec = _tuning().fit_fusion(
        fit_questions,
        _Table(fit_table),
        base_arm,
        split="dev",
        bank_version="synthetic-v1",
        questions_sha256="b" * 64,
    )
    assert rec["changed"] is True
    held: list[dict[str, Any]] = []
    table: dict[str, list[dict[str, Any]]] = {}
    _notes_rows(_ids("held-out", 5, "ordinary"), table, held)
    loser = _ids("held-out", 1, "ordinary", start=5000)[0]
    _memory_rows([loser], table, held)
    return rec, held, _Table(table), loser


def test_more_wins_than_losses_still_fails() -> None:
    """Scenario: 赢的多输的少仍判失败."""

    rec, held, backend, loser = _five_wins_one_loss()
    report = _tuning().accept(held, backend, rec, split="held-out", zero_flip=True)
    overall = next(
        pair
        for pair in report["pairs"]
        if (pair["metric"], pair["source"]) == ("hit_at_10", "overall")
    )
    assert (overall["plus"], overall["minus"]) == (5, 1)
    assert report["verdict"]["zero_flip"] is False
    assert report["zero_flip"]["flips"] == [loser]
    # no_regression keeps its old rule: minus > plus and Holm p < 0.05. 1 < 5 here.
    assert report["verdict"]["no_regression"] is True
    assert exact_mcnemar(5, 1) > 0.05
    plain = _tuning().accept(held, backend, rec, split="held-out")
    assert plain["verdict"]["no_regression"] is True


# --------------------------------------------------------------------------- scenario 4


def test_default_accept_output_has_no_zero_flip_trace() -> None:
    """Scenario: 不选 zero_flip 时输出不变 (in-process part; byte diff is in the report)."""

    rec, held, backend, _loser = _five_wins_one_loss()
    plain = _tuning().accept(held, backend, rec, split="held-out")
    gated = _tuning().accept(held, backend, rec, split="held-out", zero_flip=True)
    assert "zero_flip" not in plain
    assert set(plain["verdict"]) == {"no_regression", "improved", "any_minus_gt_plus"}
    trimmed = dict(gated)
    trimmed.pop("zero_flip")
    trimmed["verdict"] = {k: v for k, v in gated["verdict"].items() if k != "zero_flip"}
    assert json.dumps(trimmed, sort_keys=True) == json.dumps(plain, sort_keys=True)


# sha256 of json.dumps(accept(...), sort_keys=True) on _five_wins_one_loss(),
# computed with the baseline eval/tool/tuning.py of 3c168d4 (before zero_flip).
# The recommendation fingerprint covers memfw_version, which was 0.8.1 then, so
# the test pins it: the golden compares tuning.py, not the installed version.
_BASELINE_ACCEPT_SHA256 = "0417de60f309de08522565fa063ef72dad92a9d328f5a4931c4544a19211d899"
_BASELINE_MEMFW_VERSION = "0.8.1"


def test_default_accept_matches_baseline_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario: 不选 zero_flip 时输出不变 (golden from the baseline module)."""

    import hashlib

    monkeypatch.setattr(_tuning(), "_memfw_version", lambda: _BASELINE_MEMFW_VERSION)
    rec, held, backend, _loser = _five_wins_one_loss()
    plain = _tuning().accept(held, backend, rec, split="held-out")
    text = json.dumps(plain, sort_keys=True)
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == _BASELINE_ACCEPT_SHA256


def test_tune_cli_has_no_new_option() -> None:
    """The fit/accept command line is untouched; zero_flip is opt-in elsewhere."""

    from eval.tool import tune

    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        tune.main(["accept", "--help"])
    assert "zero" not in out.getvalue()


# --------------------------------------------------------------------------- CLI


def _write_items(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_cli_accepts_items_file_and_arm_choice(tmp_path: Path) -> None:
    rows = [
        {"id": "q1", "arm": "a", "hit_at_10": 1, "remember_correct": None},
        {"id": "q1", "arm": "b", "hit_at_10": 0, "remember_correct": None},
    ]
    items = _write_items(tmp_path / "items.jsonl", rows)
    code, out, err = _cli(["zero-flip", "--baseline", str(items), "--candidate", str(items)])
    assert (code, out, err) == (2, "", "arm_required\n")
    code, out, err = _cli(
        [
            "zero-flip",
            "--baseline",
            str(items),
            "--baseline-arm",
            "a",
            "--candidate",
            str(items),
            "--candidate-arm",
            "b",
        ]
    )
    assert (code, out, err) == (2, "", "bank_unverified\n")
    code, out, _ = _cli(
        [
            "zero-flip",
            "--baseline",
            str(items),
            "--baseline-arm",
            "a",
            "--candidate",
            str(items),
            "--candidate-arm",
            "b",
            "--allow-unverified-bank",
        ]
    )
    assert code == 1
    assert json.loads(out)["flips"] == ["q1"]
    code, out, err = _cli(
        [
            "zero-flip",
            "--baseline",
            str(items),
            "--baseline-arm",
            "zz",
            "--candidate",
            str(items),
            "--allow-unverified-bank",
        ]
    )
    assert (code, out, err) == (2, "", "arm_missing\n")


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("{not json\n", "items_invalid_json"),
        ("[1, 2]\n", "question_id"),
        (
            '{"id": "q1", "arm": "a", "hit_at_10": 1, "hit_at_10": 0, "remember_correct": null}\n',
            "items_invalid_json",
        ),
        ('{"id": "q1", "arm": null, "hit_at_10": 1, "remember_correct": null}\n', "arm_invalid"),
        ("[" * 200000 + "]" * 200000 + "\n", "internal_error"),
        (
            '{"id": "q1", "arm": "a", "hit_at_10": NaN, "remember_correct": null}\n',
            "items_invalid_json",
        ),
    ],
)
def test_cli_bad_files(tmp_path: Path, content: str, code: str) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text(content, encoding="utf-8")
    good = _write_items(tmp_path / "g" / "items.jsonl", [_row("q1", 1)])
    out_code, out, err = _cli(
        ["zero-flip", "--baseline", str(bad), "--candidate", str(good), "--allow-unverified-bank"]
    )
    assert (out_code, out, err) == (2, "", f"{code}\n")


def test_cli_missing_file_reports_class_only(tmp_path: Path) -> None:
    code, out, err = _cli(
        ["zero-flip", "--baseline", str(tmp_path / "nope"), "--candidate", str(tmp_path / "nope")]
    )
    assert (code, out) == (2, "")
    assert err == "items_missing\n"
    assert str(tmp_path) not in err


def _fake_run(root: Path, rows: list[dict[str, Any]], *, bank: str = "b1", k: int = 10) -> Path:
    _write_items(root / "items.jsonl", rows)
    (root / "manifest.json").write_text(
        json.dumps({"bank_version": bank, "questions_sha256": "f" * 64}), encoding="utf-8"
    )
    arms: dict[str, int] = {}
    for row in rows:
        arms[row["arm"]] = arms.get(row["arm"], 0) + 1
    n = max(arms.values(), default=0)
    summary = {"k": k, "split": "dev", "n": n, "arms": {a: {"n": c} for a, c in arms.items()}}
    (root / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return root


@pytest.mark.parametrize(("bank", "k"), [("b2", 10), ("b1", 1)])
def test_cli_refuses_runs_from_another_bank_or_k(tmp_path: Path, bank: str, k: int) -> None:
    base = _fake_run(tmp_path / "a", [_row("q1", 1)])
    cand = _fake_run(tmp_path / "b", [_row("q1", 1)], bank=bank, k=k)
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(cand)])
    assert (code, out, err) == (2, "", "bank_mismatch\n")


def test_cli_verified_runs_and_bad_manifest(tmp_path: Path) -> None:
    base = _fake_run(tmp_path / "a", [_row("q1", 1), _row("q2", 0, 1)])
    cand = _fake_run(tmp_path / "b", [_row("q2", 0, 0), _row("q1", 1)])
    code, out, _err = _cli(
        ["zero-flip", "--baseline", str(base / "items.jsonl"), "--candidate", str(cand)]
    )
    assert code == 1
    assert json.loads(out)["by_metric"]["remember_correct"] == ["q2"]
    (cand / "summary.json").write_text("{}", encoding="utf-8")
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(cand)])
    assert (code, out, err) == (2, "", "run_meta_invalid\n")


@pytest.mark.parametrize("content", ["", "\n  \n"])
def test_cli_empty_on_both_sides_is_refused(tmp_path: Path, content: str) -> None:
    empty = tmp_path / "empty.jsonl"
    empty.write_text(content, encoding="utf-8")
    code, out, err = _cli(
        [
            "zero-flip",
            "--baseline",
            str(empty),
            "--candidate",
            str(empty),
            "--allow-unverified-bank",
        ]
    )
    assert (code, out, err) == (2, "", "items_empty\n")


def test_cli_renamed_file_cannot_borrow_a_run_identity(tmp_path: Path) -> None:
    base = _fake_run(tmp_path / "a", [_row("q1", 1)])
    other = _write_items(base / "other.jsonl", [_row("q1", 1)])
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(other)])
    assert (code, out, err) == (2, "", "bank_unverified\n")


def test_cli_null_bank_identity_is_invalid(tmp_path: Path) -> None:
    base = _fake_run(tmp_path / "a", [_row("q1", 1)])
    cand = _fake_run(tmp_path / "b", [_row("q1", 1)])
    for root in (base, cand):
        (root / "manifest.json").write_text(
            json.dumps({"bank_version": None, "questions_sha256": "f" * 64}), encoding="utf-8"
        )
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(cand)])
    assert (code, out, err) == (2, "", "run_meta_invalid\n")


# --------------------------------------------------------------------------- I3 completeness


_ARM_B = {**_ARM, "name": "lex-b"}


def _two_arm_run(tmp: Path) -> Path:
    bank = load_bank(_BANK)
    run_questions(
        bank.questions,
        [_ARM, _ARM_B],
        LexicalIndex(_BANK),
        split="dev",
        k=10,
        results_dir=tmp,
        bank_version=str(bank.manifest["bank_version"]),
        questions_sha256=str(bank.manifest["questions_sha256"]),
    )
    return tmp


def _copy_run(src: Path, dst: Path, keep: Any = None) -> Path:
    """Copy a run directory; ``keep(row)`` filters items.jsonl lines, the
    manifest and summary are copied unchanged (the audit's truncation)."""

    dst.mkdir(parents=True)
    for name in ("manifest.json", "summary.json"):
        (dst / name).write_bytes((src / name).read_bytes())
    lines = (src / "items.jsonl").read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line.strip() and (keep is None or keep(json.loads(line)))]
    (dst / "items.jsonl").write_text("".join(line + "\n" for line in kept), encoding="utf-8")
    return dst


def _gate(base: Path, cand: Path, *extra: str) -> tuple[int, str, str]:
    return _cli(
        [
            "zero-flip",
            "--baseline",
            str(base),
            "--baseline-arm",
            "lex",
            "--candidate",
            str(cand),
            "--candidate-arm",
            "lex",
            *extra,
        ]
    )


@pytest.fixture(scope="module")
def two_arm_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _two_arm_run(tmp_path_factory.mktemp("zf2") / "run")


def test_complete_two_arm_run_is_accepted(two_arm_run: Path, tmp_path: Path) -> None:
    """Positive control for I3: the complete artifact passes the check."""

    summary = json.loads((two_arm_run / "summary.json").read_text(encoding="utf-8"))
    rows = _items(two_arm_run)
    assert summary["n"] > 1 and len(rows) == 2 * summary["n"]
    copy = _copy_run(two_arm_run, tmp_path / "copy")
    code, out, err = _gate(two_arm_run, copy)
    assert (code, err) == (0, "")
    assert json.loads(out)["n"] == summary["n"]


def test_truncated_two_arm_run_is_refused(two_arm_run: Path, tmp_path: Path) -> None:
    """I3: keep only one question's rows (both arms), manifest and summary
    untouched. Before the check this passed with n=1; now it is exit 2."""

    keep_id = _items(two_arm_run)[0]["id"]
    cut = _copy_run(two_arm_run, tmp_path / "cut", lambda row: row["id"] == keep_id)
    assert len(_items(cut)) == 2
    for base, cand in ((cut, cut), (two_arm_run, cut), (cut, two_arm_run)):
        code, out, err = _gate(base, cand)
        assert (code, out, err) == (2, "", "items_incomplete\n")
    # also when the other side is a bare file and unverified banks are allowed
    bare = _write_items(tmp_path / "bare.jsonl", [r for r in _items(cut) if r["arm"] == "lex"])
    code, out, err = _gate(bare, cut, "--allow-unverified-bank")
    assert (code, out, err) == (2, "", "items_incomplete\n")


@pytest.mark.parametrize(
    "case",
    ["drop_other_arm_question", "drop_whole_other_arm", "duplicate_row"],
)
def test_partial_arm_damage_is_refused(two_arm_run: Path, tmp_path: Path, case: str) -> None:
    rows = _items(two_arm_run)
    victim = rows[-1]["id"]
    if case == "drop_other_arm_question":
        cut = _copy_run(
            two_arm_run, tmp_path / "c", lambda r: not (r["arm"] == "lex-b" and r["id"] == victim)
        )
    elif case == "drop_whole_other_arm":
        cut = _copy_run(two_arm_run, tmp_path / "c", lambda r: r["arm"] == "lex")
    else:
        cut = _copy_run(two_arm_run, tmp_path / "c")
        extra = json.dumps({**rows[0], "arm": "lex-b"}, sort_keys=True)
        with (cut / "items.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(extra + "\n")
    code, out, err = _gate(two_arm_run, cut)
    assert (code, out, err) == (2, "", "items_incomplete\n")


@pytest.mark.parametrize(
    "summary",
    [
        {"k": 10, "split": "dev", "arms": {"a": {"n": 1}}},
        {"k": 10, "split": "dev", "n": True, "arms": {"a": {"n": 1}}},
        {"k": 10, "split": "dev", "n": 1, "arms": {}},
        {"k": 10, "split": "dev", "n": 1, "arms": {"a": 1}},
        {"k": 10, "split": "dev", "n": 1, "arms": {"a": {"n": "1"}}},
    ],
)
def test_summary_without_counts_is_invalid(tmp_path: Path, summary: dict[str, Any]) -> None:
    base = _fake_run(tmp_path / "a", [_row("q1", 1)])
    cand = _fake_run(tmp_path / "b", [_row("q1", 1)])
    (cand / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(cand)])
    assert (code, out, err) == (2, "", "run_meta_invalid\n")


def test_summary_arm_count_mismatch_is_incomplete(tmp_path: Path) -> None:
    base = _fake_run(tmp_path / "a", [_row("q1", 1), _row("q2", 1)])
    cand = _fake_run(tmp_path / "b", [_row("q1", 1), _row("q2", 1)])
    summary = json.loads((cand / "summary.json").read_text(encoding="utf-8"))
    summary["arms"]["a"]["n"] = 3
    (cand / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    code, out, err = _cli(["zero-flip", "--baseline", str(base), "--candidate", str(cand)])
    assert (code, out, err) == (2, "", "items_incomplete\n")


def test_other_spellings_of_a_run_items_file_are_still_checked(
    two_arm_run: Path, tmp_path: Path
) -> None:
    """A symlink to a run's items.jsonl, or ITEMS.jsonl on a case-insensitive
    file system, is that run's file: it gets the completeness check."""

    keep_id = _items(two_arm_run)[0]["id"]
    cut = _copy_run(two_arm_run, tmp_path / "cut", lambda row: row["id"] == keep_id)
    link = tmp_path / "elsewhere.jsonl"
    link.symlink_to(cut / "items.jsonl")
    spellings = [link]
    upper = cut / "ITEMS.jsonl"
    if upper.exists():  # case-insensitive file system (macOS default)
        spellings.append(upper)
    for path in spellings:
        code, out, err = _gate(path, path, "--allow-unverified-bank")
        assert (code, out, err) == (2, "", "items_incomplete\n"), path.name
