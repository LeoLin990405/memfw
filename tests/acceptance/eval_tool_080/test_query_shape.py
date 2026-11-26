"""Acceptance tests for the eval tool 0.8.0 kernel-arm ``query_shape``.

Normative sources (the only ones used to write these tests):

* ``contracts/eval-tool-v1.md`` §2 (arm keys, ``query_shape`` values and
  ``invalid_query_shape`` rejection before any retrieval, ``manifest.json``
  recording), §3 (arm rotation), §5 (timing excluded from determinism checks),
  §7 (``manifest.json`` / ``summary.json`` / ``items.jsonl`` schemas and no
  question text leakage), §8 (CLI exit codes, stderr = reason code only).

Black box: only the public CLI (``python -m eval.tool run``), its contract
output files (``manifest.json``, ``summary.json``, ``items.jsonl``), and
observing the query string handed to ``memfw.recall.kernel.RecallKernel.search``
(named in ``eval-tool-v1.md`` §2) are used.  No internal ``eval.tool.*`` helpers
or constants are imported or asserted.  All banks are fabricated.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import _synthbank as sb
import pytest

# Suppresses the interpreter's compile-time SyntaxWarnings from the third
# party jieba package (Python 3.14 + PYTHONDONTWRITEBYTECODE).  Those lines
# are not written by the eval tool; without this they would make every
# "stderr is only a reason code" check about jieba instead of the tool.
QUIET = {"PYTHONWARNINGS": "ignore"}

# Question texts handed to the kernel in the "default arm" scenario.  The
# `?` and unbalanced-quote cases may make the memory channel unavailable on
# this base (FTS punctuation limitation); the tests only look at the string
# handed to the kernel, not at the hits.
RAW_TEXTS = [
    "copper kettle amber tea",
    "Copper KETTLE Amber tea",
    "copper   kettle  amber    tea",
    "铜壶 泡 琥珀茶",
    'the kettle "amber" tea',
    'the "kettle amber tea',
    "What does the copper kettle do now?",
]

CAPTURE_CLI_CODE = """\
import json
import runpy
import sys
from pathlib import Path

import memfw.recall.kernel as rk

seen = []
orig = rk.RecallKernel.search


def _wrapped(self, query, boundary, *a, **k):
    seen.append(query)
    return orig(self, query, boundary, *a, **k)


rk.RecallKernel.search = _wrapped
trace_path = Path(__TRACE_PATH__)
trace_path.write_text("[]", encoding="utf-8")
sys.argv = __ARGV__
try:
    runpy.run_module("eval.tool", run_name="__main__", alter_sys=True)
finally:
    trace_path.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
"""

LEGACY_BASES = {
    "mem-fill": {
        "memory": True,
        "bm25s": False,
        "qdrant": False,
        "multihop": False,
        "fusion": "fill",
    },
    "all-fill": {
        "memory": True,
        "bm25s": True,
        "qdrant": True,
        "multihop": False,
        "fusion": "fill",
    },
    "all-rrf-w": {
        "memory": True,
        "bm25s": True,
        "qdrant": True,
        "multihop": False,
        "fusion": "rrf",
        "weights": {"memory": 2, "bm25s": 1, "qdrant": 0.5},
    },
    "mh-fill": {
        "memory": True,
        "bm25s": True,
        "qdrant": False,
        "multihop": True,
        "fusion": "fill",
    },
}

INVALID_SHAPES = [
    ("empty", ""),
    ("blank", "  "),
    ("upper", "RAW"),
    ("lead-space", " raw"),
    ("trail-space", "raw "),
    ("null", None),
    ("int", 1),
    ("bool", True),
    ("false", False),
    ("list", ["raw"]),
    ("dict", {"shape": "raw"}),
    ("unknown", "quoted"),
    ("or-typo", "or"),
]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _arm(name: str, **kw: Any) -> dict[str, Any]:
    arm: dict[str, Any] = {
        "name": name,
        "memory": True,
        "bm25s": False,
        "qdrant": False,
        "multihop": False,
        "fusion": "fill",
        "rerank": False,
    }
    arm.update(kw)
    return arm


def _bank(root: Path) -> dict[str, Any]:
    """default_bank plus extra dev ``ordinary`` questions with varied text.

    ``ordinary-0001`` (a dev id) gets a punctuation-free text so that the
    spec scenario's question is also retrievable on this base.
    """
    b = sb.default_bank(root)
    questions = [dict(q) for q in b["questions"]]
    for q in questions:
        if q["id"] == "ordinary-0001":
            q["query"] = "copper kettle amber tea"
    extra_texts = [
        "Copper KETTLE Amber tea",
        "violet   harbor  ferry timetable",
        'granite owl "folded" maps',
        "saffron-loom river banners",
        "铜壶 泡 琥珀茶",
        "quartz meadow bicycle picnic now",
    ]
    extra_ids = sb.pick_ids("ordinary", len(extra_texts), "dev", start=200)
    memories = {"mem:tea-room-cjk": "铜壶 在 北 阳台 泡 琥珀茶 。"}
    for qid, text in zip(extra_ids, extra_texts, strict=True):
        questions.append(sb.question(qid, "ordinary", text, gt_memory=["mem:copper-kettle-now-1"]))
    sb.write_bank(root, questions, memories=memories, aliases=b["aliases"])
    b["questions"] = questions
    b["dev_ids"] = b["dev_ids"] + extra_ids
    return b


def _single_q_bank(root: Path, qid: str, text: str) -> dict[str, Any]:
    """Single dev-question fabricated bank for clean per-question observation."""
    assert sb.split_of(qid) == "dev"
    q = sb.question(qid, "ordinary", text, gt_memory=["mem:copper-kettle-now-1"])
    memories = {
        "mem:copper-kettle-now-1": "The copper kettle brews amber tea on the north balcony.",
        "mem:tea-room-cjk": "铜壶 在 北 阳台 泡 琥珀茶 。",
    }
    sb.write_bank(root, [q], memories=memories)
    return {"root": root, "questions": [q]}


def _prepare_cli_args(
    bank: Path, arms: list[dict[str, Any]], out: Path, split: str
) -> list[str]:
    out.parent.mkdir(parents=True, exist_ok=True)
    arms_path = sb.write_arms(out.parent / f"{out.name}-arms.json", arms)
    if out.exists():
        shutil.rmtree(out)
    return [
        "run",
        "--bank",
        str(bank),
        "--arms",
        str(arms_path),
        "--backend",
        "kernel",
        "--split",
        split,
        "--k",
        "10",
        "--out",
        str(out),
    ]


def _cli(
    tmp_path: Path,
    bank: Path,
    arms: list[dict[str, Any]],
    out: Path,
    *,
    split: str = "dev",
    tree: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    args = _prepare_cli_args(bank, arms, out, split)
    if tree is None:
        return sb.run_module("eval.tool", args, home=tmp_path, extra_env=QUIET)
    return sb.run_module_at(tree, "eval.tool", args, home=tmp_path, extra_env=QUIET)


def _cli_capture(
    tmp_path: Path,
    bank: Path,
    arms: list[dict[str, Any]],
    out: Path,
    *,
    split: str = "dev",
    tree: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    args = _prepare_cli_args(bank, arms, out, split)
    trace_path = out.parent / f"{out.name}-queries.json"
    code = CAPTURE_CLI_CODE.replace("__TRACE_PATH__", repr(str(trace_path))).replace(
        "__ARGV__", repr(["eval.tool", *args])
    )
    if tree is None:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(sb.REPO),
            env=sb.clean_env(tmp_path, QUIET),
            capture_output=True,
            text=True,
            timeout=300,
        )
    else:
        proc = sb.run_python_at(tree, code, home=tmp_path)
    seen = json.loads(trace_path.read_text(encoding="utf-8")) if trace_path.exists() else []
    return proc, seen


def _assert_manifest_and_summary_shapes(
    out: Path, expected: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert "query_shape" not in summary, f"summary must not contain query_shape: {summary!r}"
    m_arms = {a["name"]: a for a in manifest["arms"]}
    got_m = {name: m_arms[name].get("query_shape") for name in expected}
    assert got_m == expected, f"manifest query_shape mismatch: {manifest['arms']!r}"
    for name in expected:
        arm_summary = summary["arms"][name]
        assert "query_shape" not in arm_summary, (
            f"summary['arms'][{name!r}] must not contain query_shape: {arm_summary!r}"
        )
    return manifest, summary


def _no_question_text(blob: str, questions: list[dict[str, Any]]) -> list[str]:
    return [q["query"] for q in questions if q["query"] in blob]


@pytest.fixture(scope="module")
def prev_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return sb.export_ref(sb.PREVIOUS_TOOL, tmp_path_factory.mktemp("prev-tool"))


# --------------------------------------------------------------------------
# Scenario: default arm passes the question text
# --------------------------------------------------------------------------


def test_default_arm_passes_question_text_ordinary_0001(tmp_path: Path) -> None:
    """eval-tool-v1 §2 & §7: arm without ``query_shape`` runs ``ordinary-0001``
    via public CLI; the string handed to ``RecallKernel.search`` equals the
    question text, ``manifest.json`` records ``raw``, and ``summary.json``
    omits ``query_shape``."""
    text = "copper kettle amber tea"
    b = _single_q_bank(tmp_path / "bank", "ordinary-0001", text)
    out = tmp_path / "out"
    r, seen = _cli_capture(tmp_path, b["root"], [_arm("plain")], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert seen, "RecallKernel.search was never called for ordinary-0001"
    assert all(s == text for s in seen), f"question={text!r} kernel saw={seen!r}"
    _, summary = _assert_manifest_and_summary_shapes(out, {"plain": "raw"})
    assert json.loads(r.stdout) == summary, f"stdout is not summary.json: {r.stdout[:300]!r}"


@pytest.mark.parametrize("channels", ["memory", "all"])
@pytest.mark.parametrize("text", RAW_TEXTS, ids=lambda t: re.sub(r"\W+", "_", t)[:24] or "cjk")
def test_default_arm_hands_text_unchanged(tmp_path: Path, text: str, channels: str) -> None:
    """eval-tool-v1 §2: for every text form (mixed case, extra spaces, CJK,
    quote characters, ``?``) each string handed to ``RecallKernel.search``
    equals the question text with multihop off, and manifest records ``raw``."""
    b = _single_q_bank(tmp_path / "bank", "ordinary-0001", text)
    arm = _arm("plain") if channels == "memory" else _arm("plain", bm25s=True, qdrant=True)
    out = tmp_path / "out"
    r, seen = _cli_capture(tmp_path, b["root"], [arm], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert seen, f"RecallKernel.search never called for {text!r}"
    assert all(s == text for s in seen), f"question={text!r} kernel saw={seen!r}"
    _assert_manifest_and_summary_shapes(out, {"plain": "raw"})


def test_default_arm_multihop_on_still_hands_question_text(tmp_path: Path) -> None:
    """eval-tool-v1 §2: with multihop enabled and ``query_shape`` omitted, the
    question text itself still reaches ``RecallKernel.search`` unchanged and
    manifest records ``raw``."""
    b = _bank(tmp_path / "bank")
    alias_dev = [q for q in b["questions"] if q["id"] in b["dev_ids"] and q["category"] == "alias"]
    assert alias_dev
    out = tmp_path / "out"
    r, seen = _cli_capture(tmp_path, b["root"], [_arm("mh", multihop=True)], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    missing = [q["query"] for q in alias_dev if q["query"] not in seen]
    assert not missing, f"missing alias queries {missing!r} in kernel saw={seen!r}"
    _assert_manifest_and_summary_shapes(out, {"mh": "raw"})


# --------------------------------------------------------------------------
# Scenario: legacy shape is reproducible
# --------------------------------------------------------------------------


@pytest.mark.parametrize("base", list(LEGACY_BASES), ids=list(LEGACY_BASES))
def test_legacy_shape_kernel_query_matches_previous_tool(
    tmp_path: Path, prev_tree: Path, base: str
) -> None:
    """eval-tool-v1 §2: via CLI, the query strings handed to
    ``RecallKernel.search`` by ``quoted_and_tokens`` equal what the previous
    tool version handed the kernel (arm without ``query_shape``)."""
    b = _bank(tmp_path / "bank")
    old_arm = dict(_arm(base), **LEGACY_BASES[base])
    new_arm = dict(old_arm, query_shape="quoted_and_tokens")
    r_old, old_seen = _cli_capture(
        tmp_path, b["root"], [old_arm], tmp_path / "old", tree=prev_tree
    )
    r_new, new_seen = _cli_capture(tmp_path, b["root"], [new_arm], tmp_path / "new")
    assert r_old.returncode == 0, (
        f"previous tool rc={r_old.returncode} stderr={r_old.stderr[-400:]!r}"
    )
    assert r_new.returncode == 0, f"tip rc={r_new.returncode} stderr={r_new.stderr[-400:]!r}"
    assert old_seen == new_seen, (
        f"kernel query lists differ for {base}: old={old_seen[:6]!r} new={new_seen[:6]!r}"
    )
    quoted = re.compile(r'^"[^"]+"( "[^"]+")*$')
    assert old_seen and all(quoted.match(s) for s in old_seen), (
        f"previous-version kernel strings: {old_seen[:6]!r}"
    )
    dev_texts = {q["query"] for q in b["questions"] if q["id"] in b["dev_ids"]}
    assert any(s not in dev_texts for s in old_seen), (
        f"previous version never changed the text -- check is vacuous: {old_seen[:6]!r}"
    )
    _assert_manifest_and_summary_shapes(tmp_path / "new", {base: "quoted_and_tokens"})


def test_legacy_shape_cli_items_equal_previous_tool(tmp_path: Path, prev_tree: Path) -> None:
    """eval-tool-v1 §2, §7, §8: end-to-end through the CLI, ``items.jsonl`` of
    ``quoted_and_tokens`` arms equals the previous tool version byte-for-byte,
    and ``summary.json`` equals once timing is excluded (neither carries
    ``query_shape``)."""
    b = _bank(tmp_path / "bank")
    old_arms = [dict(_arm(n), **LEGACY_BASES[n]) for n in LEGACY_BASES]
    new_arms = [dict(a, query_shape="quoted_and_tokens") for a in old_arms]
    r_old = _cli(tmp_path, b["root"], old_arms, tmp_path / "old", tree=prev_tree)
    r_new = _cli(tmp_path, b["root"], new_arms, tmp_path / "new")
    assert r_old.returncode == 0, (
        f"previous tool rc={r_old.returncode} stderr={r_old.stderr[-400:]!r}"
    )
    assert r_new.returncode == 0, f"tip rc={r_new.returncode} stderr={r_new.stderr[-400:]!r}"
    old_items = (tmp_path / "old" / "items.jsonl").read_bytes()
    new_items = (tmp_path / "new" / "items.jsonl").read_bytes()
    assert old_items == new_items, (
        f"items differ:\nold={old_items[:600]!r}\nnew={new_items[:600]!r}"
    )
    _, s_new = _assert_manifest_and_summary_shapes(
        tmp_path / "new", {n: "quoted_and_tokens" for n in LEGACY_BASES}
    )
    s_old = sb.strip_timing(
        json.loads((tmp_path / "old" / "summary.json").read_text(encoding="utf-8"))
    )
    s_new_cmp = sb.strip_timing(s_new)
    s_new_cmp.pop("by_source", None)
    assert s_old == s_new_cmp, (
        f"summary differs:\nold={s_old!r}\nnew={s_new_cmp!r}"
    )


# --------------------------------------------------------------------------
# Scenario: shape is recorded in manifest only
# --------------------------------------------------------------------------


def test_manifest_records_query_shape_and_summary_omits_it(tmp_path: Path) -> None:
    """eval-tool-v1 §2, §7, §8: ``manifest.json`` records ``query_shape`` next
    to the other arm switches for every arm (missing -> ``raw``, explicit
    ``raw``, ``quoted_and_tokens``, ``or_tokens``); ``summary.json`` must NOT
    contain ``query_shape``; stdout equals ``summary.json``."""
    b = _bank(tmp_path / "bank")
    arms = [
        _arm("dflt", bm25s=True),
        _arm("rawx", bm25s=True, query_shape="raw"),
        _arm("legacy", bm25s=True, query_shape="quoted_and_tokens"),
        _arm("ors", bm25s=True, query_shape="or_tokens"),
    ]
    expected = {
        "dflt": "raw",
        "rawx": "raw",
        "legacy": "quoted_and_tokens",
        "ors": "or_tokens",
    }
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], arms, out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    manifest, summary = _assert_manifest_and_summary_shapes(out, expected)
    m_arms = {a["name"]: a for a in manifest["arms"]}
    for n in expected:
        missing = [
            k for k in ("memory", "bm25s", "qdrant", "multihop", "fusion") if k not in m_arms[n]
        ]
        assert not missing, f"manifest arm {n} lacks other settings {missing}: {m_arms[n]!r}"
    assert json.loads(r.stdout) == summary, f"stdout is not summary.json: {r.stdout[:300]!r}"


def test_explicit_raw_equals_missing_except_timing(tmp_path: Path) -> None:
    """eval-tool-v1 §2 & §5: explicit ``query_shape: raw`` and omitted
    ``query_shape`` produce identical ``manifest.json``, ``items.jsonl``, and
    ``summary.json`` (timing excluded)."""
    b = _bank(tmp_path / "bank")
    base = [_arm("one", bm25s=True, qdrant=True), _arm("two", fusion="rrf", multihop=True)]
    r1 = _cli(tmp_path, b["root"], base, tmp_path / "missing")
    explicit_arms = [dict(a, query_shape="raw") for a in base]
    r2 = _cli(tmp_path, b["root"], explicit_arms, tmp_path / "explicit")
    assert r1.returncode == 0 and r2.returncode == 0, (
        f"rc={r1.returncode}/{r2.returncode} {r1.stderr[-300:]!r} {r2.stderr[-300:]!r}"
    )
    m1, m2 = ((tmp_path / d / "manifest.json").read_bytes() for d in ("missing", "explicit"))
    assert m1 == m2, f"manifest differs:\n{m1[:800]!r}\n{m2[:800]!r}"
    i1, i2 = ((tmp_path / d / "items.jsonl").read_bytes() for d in ("missing", "explicit"))
    assert i1 == i2, f"items differ:\n{i1[:600]!r}\n{i2[:600]!r}"
    _, s1_raw = _assert_manifest_and_summary_shapes(
        tmp_path / "missing", {"one": "raw", "two": "raw"}
    )
    _, s2_raw = _assert_manifest_and_summary_shapes(
        tmp_path / "explicit", {"one": "raw", "two": "raw"}
    )
    s1, s2 = sb.strip_timing(s1_raw), sb.strip_timing(s2_raw)
    assert s1 == s2, f"summary differs:\n{s1!r}\n{s2!r}"


# --------------------------------------------------------------------------
# Rejection & edge cases
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", [v for _, v in INVALID_SHAPES], ids=[n for n, _ in INVALID_SHAPES]
)
def test_cli_rejects_invalid_query_shape(tmp_path: Path, value: Any) -> None:
    """eval-tool-v1 §2 & §8: invalid ``query_shape`` rejects via CLI with
    exit 2, stderr ``invalid_query_shape``, zero ``RecallKernel.search``
    calls (even when an earlier arm is valid), and no question text leaked."""
    b = _bank(tmp_path / "bank")
    r, seen = _cli_capture(
        tmp_path, b["root"], [_arm("good"), _arm("bad", query_shape=value)], tmp_path / "out"
    )
    assert r.returncode == 2, (
        f"rc={r.returncode} stderr={r.stderr[-400:]!r} stdout={r.stdout[:200]!r}"
    )
    assert r.stderr.strip() == "invalid_query_shape", f"stderr={r.stderr!r}"
    assert seen == [], f"RecallKernel.search must not be called on rejection; saw {seen!r}"
    leaked = _no_question_text(r.stderr + r.stdout, b["questions"])
    assert not leaked, f"question text leaked: {leaked!r}"


def test_mixed_arms_each_use_and_record_their_own_shape(tmp_path: Path) -> None:
    """eval-tool-v1 §2 & §7: ``raw``, ``quoted_and_tokens``, and ``or_tokens``
    arms in one CLI run hand ``RecallKernel.search`` the exact same query
    strings each hands alone, record their own shape in ``manifest.json``,
    and omit ``query_shape`` from ``summary.json``."""
    b = _bank(tmp_path / "bank")
    raw_arm = _arm("plain")
    q_arm = _arm("legacy", query_shape="quoted_and_tokens")
    or_arm = _arm("ors", query_shape="or_tokens")
    alone: dict[str, list[str]] = {}
    for arm in (raw_arm, q_arm, or_arm):
        r_single, seen_single = _cli_capture(
            tmp_path, b["root"], [arm], tmp_path / f"out-{arm['name']}"
        )
        assert r_single.returncode == 0, (
            f"{arm['name']} rc={r_single.returncode} stderr={r_single.stderr[-400:]!r}"
        )
        alone[arm["name"]] = seen_single
    mixed_out = tmp_path / "out-mixed"
    r_mix, seen_mixed = _cli_capture(tmp_path, b["root"], [raw_arm, q_arm, or_arm], mixed_out)
    assert r_mix.returncode == 0, f"mixed rc={r_mix.returncode} stderr={r_mix.stderr[-400:]!r}"
    expected_all = alone["plain"] + alone["legacy"] + alone["ors"]
    assert sorted(seen_mixed) == sorted(expected_all), (
        f"mixed kernel strings {sorted(seen_mixed)[:6]!r} != separate {sorted(expected_all)[:6]!r}"
    )
    texts = {q["query"] for q in b["questions"] if q["id"] in b["dev_ids"]}
    assert texts <= set(alone["plain"]), (
        f"raw arm did not hand every dev question: {sorted(texts - set(alone['plain']))!r}"
    )
    assert any(s not in texts for s in alone["legacy"]), (
        f"quoted arm handed only raw texts: {alone['legacy'][:6]!r}"
    )
    assert any(s not in texts for s in alone["ors"]), (
        f"or_tokens arm handed only raw texts: {alone['ors'][:6]!r}"
    )
    _assert_manifest_and_summary_shapes(
        mixed_out,
        {"plain": "raw", "legacy": "quoted_and_tokens", "ors": "or_tokens"},
    )


def test_mixed_run_outputs_contain_no_question_text(tmp_path: Path) -> None:
    """eval-tool-v1 §7: ``summary.json``, ``items.jsonl``, and ``manifest.json``
    carry no question text in a mixed ``raw`` + ``quoted_and_tokens`` +
    ``or_tokens`` run, and ``items.jsonl`` obeys the §7 key allowlist."""
    b = _bank(tmp_path / "bank")
    arms = [
        _arm("plain", bm25s=True),
        _arm("legacy", query_shape="quoted_and_tokens", multihop=True),
        _arm("ors", query_shape="or_tokens", multihop=True),
    ]
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], arms, out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    for name in ("summary.json", "items.jsonl", "manifest.json"):
        blob = (out / name).read_text(encoding="utf-8")
        leaked = _no_question_text(blob, b["questions"])
        assert not leaked, f"{name} contains question text: {leaked!r}"
    items = sb.read_jsonl(out / "items.jsonl")
    keys = {k for it in items for k in it}
    allowed = {"id", "arm", "hit_at_10", "memory", "notes", "conversations", "remember_correct"}
    assert keys <= allowed, f"items keys: {keys!r}"
    _assert_manifest_and_summary_shapes(
        out, {"plain": "raw", "legacy": "quoted_and_tokens", "ors": "or_tokens"}
    )


def test_empty_dev_split_behaves_the_same_for_every_shape(tmp_path: Path) -> None:
    """eval-tool-v1 §7 & §8: empty dev split behaves identically across omitted,
    ``raw``, ``quoted_and_tokens``, and ``or_tokens`` with no leaked text."""
    b = sb.default_bank(tmp_path / "src-bank")
    held = [q for q in b["questions"] if q["id"] in b["held_out_ids"]]
    bank = tmp_path / "bank"
    shutil.copytree(b["root"], bank)
    sb.write_bank(
        bank,
        held,
        aliases=[a for a in b["aliases"] if a["question_id"] in b["held_out_ids"]],
    )
    runs = {}
    cases = (
        ("missing", _arm("plain")),
        ("raw", _arm("plain", query_shape="raw")),
        ("quoted", _arm("plain", query_shape="quoted_and_tokens")),
        ("or", _arm("plain", query_shape="or_tokens")),
    )
    for label, arm in cases:
        r = _cli(tmp_path, bank, [arm], tmp_path / f"out-{label}")
        runs[label] = (r.returncode, r.stderr.strip())
        leaked = _no_question_text(r.stderr + r.stdout, held)
        assert not leaked, f"{label}: question text leaked: {leaked!r}"
    assert len(set(runs.values())) == 1, f"empty dev split differs by shape: {runs!r}"
    assert runs["missing"][0] in (0, 2), f"empty dev split: {runs!r}"


def test_or_tokens_is_accepted_and_recorded_in_manifest_only(tmp_path: Path) -> None:
    """eval-tool-v1 §2 & §7: ``or_tokens`` is accepted (exit 0), transforms
    multi-word queries into an OR query for ``RecallKernel.search``, records
    ``or_tokens`` in ``manifest.json``, and omits ``query_shape`` from
    ``summary.json``."""
    raw_query = "copper kettle amber tea"
    b = _single_q_bank(tmp_path / "bank", "ordinary-0001", raw_query)
    out = tmp_path / "out"
    r, seen = _cli_capture(tmp_path, b["root"], [_arm("ors", query_shape="or_tokens")], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert seen, "RecallKernel.search was never called for or_tokens"
    assert all(s != raw_query and "OR" in s for s in seen), (
        f"expected OR-shaped query for {raw_query!r}, kernel saw={seen!r}"
    )
    _assert_manifest_and_summary_shapes(out, {"ors": "or_tokens"})
