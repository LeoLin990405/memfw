"""Acceptance tests for the eval tool 0.8.0 kernel-arm ``query_shape``.

Normative sources (the only ones used to write these tests):

* ``openspec-draft/changes/relax-fts-all-terms/specs/eval-tool/spec.md``
  -- Requirement: Kernel arm query shape (three scenarios).
* ``contracts/eval-tool-v1.md`` §2 (arm keys), §7 (manifest / summary /
  items), §8 (CLI exit codes, stderr = reason code only).
* ``contracts/eval-baseline-v1.md`` §2-§4 (kernel backend).
* ``openspec-draft/CONVENTIONS.md`` §6.1 (edge-case checklist).

Black box: only public functions, the CLI and the recall-kernel entry point
``memfw.recall.kernel.RecallKernel.search`` (wrapped to observe the string
the eval tool hands to the kernel) are used.  All banks are fabricated.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

import _synthbank as sb

# Suppresses the interpreter's compile-time SyntaxWarnings from the third
# party jieba package (Python 3.14 + PYTHONDONTWRITEBYTECODE).  Those lines
# are not written by the eval tool; without this they would make every
# "stderr is only a reason code" check about jieba instead of the tool.
QUIET = {"PYTHONWARNINGS": "ignore"}

REASON_CODE = re.compile(r"^[a-z][a-z0-9_]*$")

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


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _arm(name: str, **kw: Any) -> dict[str, Any]:
    arm: dict[str, Any] = {
        "name": name, "memory": True, "bm25s": False, "qdrant": False,
        "multihop": False, "fusion": "fill", "rerank": False,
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
    for qid, text in zip(extra_ids, extra_texts):
        questions.append(sb.question(qid, "ordinary", text, gt_memory=["mem:copper-kettle-now-1"]))
    sb.write_bank(root, questions, memories=memories, aliases=b["aliases"])
    b["questions"] = questions
    b["dev_ids"] = b["dev_ids"] + extra_ids
    return b


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    rk = sb.require("memfw.recall.kernel")
    seen: list[str] = []
    orig = rk.RecallKernel.search

    def wrapped(self, query, boundary, *a, **k):  # noqa: ANN001
        seen.append(query)
        return orig(self, query, boundary, *a, **k)

    monkeypatch.setattr(rk.RecallKernel, "search", wrapped)
    return seen


def _cli(tmp_path: Path, bank: Path, arms: list[dict[str, Any]], out: Path,
         *, split: str = "dev", tree: Path | None = None) -> Any:
    arms_path = sb.write_arms(out.parent / f"{out.name}-arms.json", arms)
    if out.exists():
        shutil.rmtree(out)
    args = ["run", "--bank", str(bank), "--arms", str(arms_path), "--backend", "kernel",
            "--split", split, "--k", "10", "--out", str(out)]
    if tree is None:
        return sb.run_module("eval.tool", args, home=tmp_path, extra_env=QUIET)
    return sb.run_module_at(tree, "eval.tool", args, home=tmp_path, extra_env=QUIET)


def _no_question_text(blob: str, questions: list[dict[str, Any]]) -> list[str]:
    return [q["query"] for q in questions if q["query"] in blob]


SNIPPET = r'''
import json
import memfw.recall.kernel as rk
seen = []
_orig = rk.RecallKernel.search
def _w(self, query, boundary, *a, **k):
    seen.append(query)
    return _orig(self, query, boundary, *a, **k)
rk.RecallKernel.search = _w
from eval.tool.kernel import KernelIndex
bank = BANK
arms = ARMS
ids = set(IDS)
qs = [json.loads(l) for l in open(bank + "/questions.jsonl", encoding="utf-8") if l.strip()]
ki = KernelIndex(bank)
out = {}
for arm in arms:
    for q in qs:
        if q["id"] not in ids:
            continue
        seen.clear()
        r = ki.retrieve(q, dict(arm))
        out[arm["name"] + "|" + q["id"]] = {"channels": r, "queries": list(seen)}
print("@@JSON@@" + json.dumps(out, sort_keys=True, ensure_ascii=False))
'''


def _retrieve_at(tree: Path, bank: Path, arms: list[dict[str, Any]], ids: list[str], home: Path) -> dict:
    code = (SNIPPET.replace("BANK", repr(str(bank)))
            .replace("ARMS", repr(arms))
            .replace("IDS", repr(list(ids))))
    r = sb.run_python_at(tree, code, home=home)
    line = [ln for ln in r.stdout.splitlines() if ln.startswith("@@JSON@@")]
    assert r.returncode == 0 and line, (
        f"retrieval snippet failed at {tree}: rc={r.returncode} stderr tail={r.stderr[-600:]!r}")
    return json.loads(line[-1][len("@@JSON@@"):])


@pytest.fixture(scope="module")
def prev_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return sb.export_ref(sb.PREVIOUS_TOOL, tmp_path_factory.mktemp("prev-tool"))


LEGACY_BASES = {
    "mem-fill": dict(memory=True, bm25s=False, qdrant=False, multihop=False, fusion="fill"),
    "all-fill": dict(memory=True, bm25s=True, qdrant=True, multihop=False, fusion="fill"),
    "all-rrf-w": dict(memory=True, bm25s=True, qdrant=True, multihop=False, fusion="rrf",
                      weights={"memory": 2, "bm25s": 1, "qdrant": 0.5}),
    "mh-fill": dict(memory=True, bm25s=True, qdrant=False, multihop=True, fusion="fill"),
}


# --------------------------------------------------------------------------
# Scenario: default arm passes the question text
# --------------------------------------------------------------------------

def test_default_arm_passes_question_text_ordinary_0001(tmp_path, monkeypatch):
    """spec.md Requirement: Kernel arm query shape / Scenario: default arm passes
    the question text -- arm without ``query_shape`` runs ``ordinary-0001``:
    the string handed to the kernel equals the question text and the run
    record (run_questions summary + manifest, eval-tool-v1 §7) shows raw."""
    kernel = sb.require("eval.tool.kernel")
    runner = sb.require("eval.tool.runner")
    monkeypatch.setenv("HOME", str(tmp_path))
    b = _bank(tmp_path / "bank")
    q = next(x for x in b["questions"] if x["id"] == "ordinary-0001")
    assert sb.split_of("ordinary-0001") == "dev"
    seen = _capture(monkeypatch)
    ki = kernel.KernelIndex(b["root"])
    summary = runner.run_questions([q], [_arm("plain")], ki, split="dev", k=10,
                                   results_dir=tmp_path / "out")
    assert seen, "the kernel was never called for ordinary-0001"
    assert all(s == q["query"] for s in seen), f"question={q['query']!r} kernel saw={seen!r}"
    arm_rec = summary["arms"]["plain"]
    assert arm_rec.get("query_shape") == "raw", f"summary arm record: {arm_rec!r}"
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    m_arms = {a["name"]: a for a in manifest["arms"]}
    assert m_arms["plain"].get("query_shape") == "raw", f"manifest arms: {manifest['arms']!r}"


@pytest.mark.parametrize("channels", ["memory", "all"])
@pytest.mark.parametrize("text", RAW_TEXTS, ids=lambda t: re.sub(r"\W+", "_", t)[:24] or "cjk")
def test_default_arm_hands_text_unchanged(tmp_path, monkeypatch, text, channels):
    """spec.md Scenario: default arm passes the question text -- for every
    text form (mixed case, extra inner spaces, CJK, quote characters, `?`)
    each string handed to ``RecallKernel.search`` equals the question text,
    multihop off.  Hits are not asserted (base FTS punctuation limitation)."""
    kernel = sb.require("eval.tool.kernel")
    monkeypatch.setenv("HOME", str(tmp_path))
    b = _bank(tmp_path / "bank")
    seen = _capture(monkeypatch)
    ki = kernel.KernelIndex(b["root"])
    arm = _arm("plain") if channels == "memory" else _arm("plain", bm25s=True, qdrant=True)
    q = sb.question("ordinary-0001", "ordinary", text, gt_memory=["mem:copper-kettle-now-1"])
    ki.retrieve(q, arm)
    assert seen, f"kernel never called for {text!r}"
    assert all(s == text for s in seen), f"question={text!r} kernel saw={seen!r}"
    assert kernel.query_shape_of(arm) == "raw", f"query_shape_of={kernel.query_shape_of(arm)!r}"


def test_default_arm_multihop_on_still_hands_question_text(tmp_path, monkeypatch):
    """spec.md Scenario: default arm passes the question text, with
    eval-baseline-v1 §2 multihop on: the question text itself still reaches
    the kernel unchanged (an extra canonical lookup is allowed by §2; its
    form is not specified, so it is not asserted)."""
    kernel = sb.require("eval.tool.kernel")
    monkeypatch.setenv("HOME", str(tmp_path))
    b = _bank(tmp_path / "bank")
    alias_q = next(x for x in b["questions"] if x["category"] == "alias")
    seen = _capture(monkeypatch)
    ki = kernel.KernelIndex(b["root"])
    ki.retrieve(alias_q, _arm("mh", multihop=True))
    assert alias_q["query"] in seen, f"question={alias_q['query']!r} kernel saw={seen!r}"


# --------------------------------------------------------------------------
# Scenario: legacy shape is reproducible
# --------------------------------------------------------------------------

@pytest.mark.parametrize("base", list(LEGACY_BASES), ids=list(LEGACY_BASES))
def test_legacy_shape_candidate_lists_equal_previous_tool(tmp_path, prev_tree, base):
    """spec.md Scenario: legacy shape is reproducible -- per-question
    candidate lists (``KernelIndex.retrieve`` channels, ids in order) of an
    arm with ``query_shape: quoted_and_tokens`` equal those of the previous
    tool version (arm without query_shape) on the same fabricated dev split."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    old_arm = dict(_arm(base), **LEGACY_BASES[base])
    new_arm = dict(old_arm, query_shape="quoted_and_tokens")
    old = _retrieve_at(prev_tree, b["root"], [old_arm], b["dev_ids"], tmp_path)
    new = _retrieve_at(sb.REPO, b["root"], [new_arm], b["dev_ids"], tmp_path)
    assert sorted(old) == sorted(new), f"question sets differ: old={sorted(old)} new={sorted(new)}"
    diffs = [(k, old[k]["channels"], new[k]["channels"]) for k in sorted(old)
             if old[k]["channels"] != new[k]["channels"]]
    assert not diffs, f"{len(diffs)} question(s) differ; first: {diffs[0]!r}"
    nonempty = sum(1 for k in old for c in old[k]["channels"] if c.get("hits"))
    assert nonempty > 0, f"no candidates at all -- comparison is vacuous: {old!r}"[:800]


@pytest.mark.parametrize("base", ["mem-fill", "mh-fill"])
def test_legacy_shape_kernel_query_matches_previous_tool(tmp_path, prev_tree, base):
    """spec.md Scenario: legacy shape is reproducible -- the string handed to
    the kernel by ``quoted_and_tokens`` ("every token quoted, joined by
    implicit AND") equals what the previous tool version handed the kernel
    for the same question, captured the same way (multihop off and on)."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    old_arm = dict(_arm(base), **LEGACY_BASES[base])
    new_arm = dict(old_arm, query_shape="quoted_and_tokens")
    old = _retrieve_at(prev_tree, b["root"], [old_arm], b["dev_ids"], tmp_path)
    new = _retrieve_at(sb.REPO, b["root"], [new_arm], b["dev_ids"], tmp_path)
    diffs = [(k, old[k]["queries"], new.get(k, {}).get("queries")) for k in sorted(old)
             if old[k]["queries"] != new.get(k, {}).get("queries")]
    assert not diffs, f"{len(diffs)} kernel query list(s) differ; first (id, old, new): {diffs[0]!r}"
    # Derived from the previous version (not a guessed tokenizer): its strings
    # are space-joined double-quoted tokens, and differ from the raw text.
    texts = {q["id"]: q["query"] for q in b["questions"]}
    quoted = re.compile(r'^"[^"]+"( "[^"]+")*$')
    all_old = [s for v in old.values() for s in v["queries"]]
    assert all_old and all(quoted.match(s) for s in all_old), f"previous-version kernel strings: {all_old!r}"
    changed = [k for k, v in old.items() if v["queries"] and v["queries"][0] != texts[k.split("|", 1)[1]]]
    assert changed, f"previous version never changed the text -- check is vacuous: {old!r}"[:800]


def test_legacy_shape_cli_items_equal_previous_tool(tmp_path, prev_tree):
    """spec.md Scenario: legacy shape is reproducible, end to end through the
    CLI (eval-tool-v1 §7/§8): items.jsonl of the quoted_and_tokens arms on the
    tip equals the previous version's (arms without query_shape) byte for
    byte; summary equal once timing and the new ``query_shape`` key are
    dropped."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    old_arms = [dict(_arm(n), **LEGACY_BASES[n]) for n in ("mem-fill", "all-rrf-w", "mh-fill")]
    new_arms = [dict(a, query_shape="quoted_and_tokens") for a in old_arms]
    r_old = _cli(tmp_path, b["root"], old_arms, tmp_path / "old", tree=prev_tree)
    r_new = _cli(tmp_path, b["root"], new_arms, tmp_path / "new")
    assert r_old.returncode == 0, f"previous tool rc={r_old.returncode} stderr={r_old.stderr[-400:]!r}"
    assert r_new.returncode == 0, f"tip rc={r_new.returncode} stderr={r_new.stderr[-400:]!r}"
    old_items = (tmp_path / "old" / "items.jsonl").read_bytes()
    new_items = (tmp_path / "new" / "items.jsonl").read_bytes()
    assert old_items == new_items, f"items differ:\nold={old_items[:600]!r}\nnew={new_items[:600]!r}"

    def drop_shape(s: dict) -> dict:
        s = sb.strip_timing(s)
        for rec in s.get("arms", {}).values():
            rec.pop("query_shape", None)
        return s

    s_old = drop_shape(json.loads((tmp_path / "old" / "summary.json").read_text(encoding="utf-8")))
    s_new = drop_shape(json.loads((tmp_path / "new" / "summary.json").read_text(encoding="utf-8")))
    assert s_old == s_new, f"summary differs:\nold={s_old!r}\nnew={s_new!r}"


# --------------------------------------------------------------------------
# Scenario: shape is recorded
# --------------------------------------------------------------------------

def test_summary_and_manifest_record_query_shape_for_every_kernel_arm(tmp_path):
    """spec.md Scenario: shape is recorded -- after a kernel run, summary
    ``arms[<name>]`` carries ``query_shape`` for every arm (missing -> raw,
    explicit raw, quoted_and_tokens), and manifest arms (eval-tool-v1 §7
    "各路开关") carry it next to the other switches; stdout equals
    summary.json (§8)."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    arms = [_arm("dflt", bm25s=True), _arm("rawx", bm25s=True, query_shape="raw"),
            _arm("legacy", bm25s=True, query_shape="quoted_and_tokens")]
    expected = {"dflt": "raw", "rawx": "raw", "legacy": "quoted_and_tokens"}
    r = _cli(tmp_path, b["root"], arms, tmp_path / "out")
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    summary = json.loads((tmp_path / "out" / "summary.json").read_text(encoding="utf-8"))
    got = {n: summary["arms"][n].get("query_shape") for n in expected}
    assert got == expected, f"summary query_shape per arm: {got!r}"
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    m_arms = {a["name"]: a for a in manifest["arms"]}
    got_m = {n: m_arms[n].get("query_shape") for n in expected}
    assert got_m == expected, f"manifest arms: {manifest['arms']!r}"
    for n in expected:
        missing = [k for k in ("memory", "bm25s", "qdrant", "multihop", "fusion") if k not in m_arms[n]]
        assert not missing, f"manifest arm {n} lacks other settings {missing}: {m_arms[n]!r}"
    assert json.loads(r.stdout) == summary, f"stdout is not summary.json: {r.stdout[:300]!r}"


def test_arm_settings_reports_query_shape(tmp_path, monkeypatch):
    """spec.md Scenario: shape is recorded -- the public
    ``KernelIndex.arm_settings`` / ``query_shape_of`` give raw for a missing
    key and the explicit value otherwise."""
    kernel = sb.require("eval.tool.kernel")
    monkeypatch.setenv("HOME", str(tmp_path))
    b = _bank(tmp_path / "bank")
    ki = kernel.KernelIndex(b["root"])
    for arm, want in [(_arm("a"), "raw"), (_arm("b", query_shape="raw"), "raw"),
                      (_arm("c", query_shape="quoted_and_tokens"), "quoted_and_tokens")]:
        settings = ki.arm_settings(arm)
        assert settings.get("query_shape") == want, f"arm={arm!r} arm_settings={settings!r}"
        assert kernel.query_shape_of(arm) == want, f"arm={arm!r} query_shape_of={kernel.query_shape_of(arm)!r}"


# --------------------------------------------------------------------------
# CONVENTIONS §6.1 edge cases
# --------------------------------------------------------------------------

def test_explicit_raw_equals_missing_except_timing(tmp_path):
    """CONVENTIONS §6.1 default-off identical; spec.md Requirement: Kernel arm
    query shape (raw is the default) -- an arm with explicit
    ``query_shape: raw`` and the same arm without the key give identical
    manifest, items.jsonl and summary (timing excluded, eval-tool-v1 §5)."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    base = [_arm("one", bm25s=True, qdrant=True), _arm("two", fusion="rrf", multihop=True)]
    r1 = _cli(tmp_path, b["root"], base, tmp_path / "missing")
    r2 = _cli(tmp_path, b["root"], [dict(a, query_shape="raw") for a in base], tmp_path / "explicit")
    assert r1.returncode == 0 and r2.returncode == 0, f"rc={r1.returncode}/{r2.returncode} {r1.stderr[-300:]!r} {r2.stderr[-300:]!r}"
    m1, m2 = ((tmp_path / d / "manifest.json").read_bytes() for d in ("missing", "explicit"))
    assert m1 == m2, f"manifest differs:\n{m1[:800]!r}\n{m2[:800]!r}"
    i1, i2 = ((tmp_path / d / "items.jsonl").read_bytes() for d in ("missing", "explicit"))
    assert i1 == i2, f"items differ:\n{i1[:600]!r}\n{i2[:600]!r}"
    s1, s2 = (sb.strip_timing(json.loads((tmp_path / d / "summary.json").read_text(encoding="utf-8")))
              for d in ("missing", "explicit"))
    assert s1 == s2, f"summary differs:\n{s1!r}\n{s2!r}"


INVALID = [("empty", ""), ("blank", "  "), ("upper", "RAW"), ("lead-space", " raw"),
           ("null", None), ("int", 1), ("bool", True), ("false", False), ("list", ["raw"]),
           ("dict", {"shape": "raw"}), ("unknown", "quoted")]


@pytest.mark.parametrize("value", [v for _, v in INVALID], ids=[n for n, _ in INVALID])
def test_validate_arm_rejects_invalid_query_shape(value):
    """CONVENTIONS §6.1 invalid params (null, "", whitespace, wrong case,
    non-string, unknown); spec.md Requirement: Kernel arm query shape (only
    raw / quoted_and_tokens named); eval-tool-v1 §2 rejection ->
    ``validate_arm`` raises ValueError."""
    arms = sb.require("eval.tool.arms")
    with pytest.raises(ValueError) as exc:
        arms.validate_arm(_arm("bad", query_shape=value))
    assert REASON_CODE.match(str(exc.value)), f"ValueError text is not a reason code: {str(exc.value)!r}"


@pytest.mark.parametrize("value", [None, "raw", "quoted_and_tokens"], ids=["missing", "raw", "quoted"])
def test_validate_arm_accepts_valid_query_shape(value):
    """CONVENTIONS §6.1 key missing / valid values; spec.md Requirement:
    Kernel arm query shape -- missing key, raw and quoted_and_tokens are
    accepted, and an explicit value survives validation."""
    arms = sb.require("eval.tool.arms")
    arm = _arm("ok") if value is None else _arm("ok", query_shape=value)
    out = arms.validate_arm(dict(arm))
    if value is not None:
        assert out.get("query_shape") == value, f"validate_arm output: {out!r}"
    assert set(sb.require_attr("eval.tool.arms", "QUERY_SHAPES")) >= {"raw", "quoted_and_tokens"}


CLI_INVALID = [("empty", ""), ("blank", "  "), ("upper", "RAW"), ("lead-space", " raw"),
               ("null", None), ("int", 1), ("bool", True), ("list", ["raw"]), ("unknown", "quoted")]


@pytest.mark.parametrize("value", [v for _, v in CLI_INVALID], ids=[n for n, _ in CLI_INVALID])
def test_cli_rejects_invalid_query_shape(tmp_path, value):
    """CONVENTIONS §6.1 invalid params via the CLI; eval-tool-v1 §8: exit 2,
    stderr only a reason code (no question text); stdout carries no question
    text either."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    r = _cli(tmp_path, b["root"], [_arm("good"), _arm("bad", query_shape=value)], tmp_path / "out")
    assert r.returncode == 2, f"rc={r.returncode} stderr={r.stderr[-400:]!r} stdout={r.stdout[:200]!r}"
    err = r.stderr.strip()
    assert REASON_CODE.match(err), f"stderr is not a single reason code: {r.stderr!r}"
    leaked = _no_question_text(r.stderr + r.stdout, b["questions"])
    assert not leaked, f"question text leaked: {leaked!r}"


def test_mixed_arms_each_use_and_record_their_own_shape(tmp_path, monkeypatch):
    """CONVENTIONS §6.1 switch combinations; spec.md Scenarios: default arm
    passes the question text / shape is recorded -- a raw arm and a
    quoted_and_tokens arm in one ``run_questions`` call hand the kernel
    exactly what each hands it alone, and each records its own shape."""
    kernel = sb.require("eval.tool.kernel")
    runner = sb.require("eval.tool.runner")
    monkeypatch.setenv("HOME", str(tmp_path))
    b = _bank(tmp_path / "bank")
    qs = [q for q in b["questions"] if q["id"] in b["dev_ids"] and "?" not in q["query"]]
    seen = _capture(monkeypatch)
    ki = kernel.KernelIndex(b["root"])
    raw_arm, q_arm = _arm("plain"), _arm("legacy", query_shape="quoted_and_tokens")
    alone: list[str] = []
    for arm in (raw_arm, q_arm):
        seen.clear()
        runner.run_questions(qs, [arm], ki, split="dev", k=10)
        alone += seen
    seen.clear()
    summary = runner.run_questions(qs, [raw_arm, q_arm], ki, split="dev", k=10,
                                   results_dir=tmp_path / "out")
    assert sorted(seen) == sorted(alone), f"mixed run kernel strings {sorted(seen)!r} != separate runs {sorted(alone)!r}"
    texts = {q["query"] for q in qs}
    assert texts <= set(seen), f"raw arm did not hand every question text: {sorted(texts - set(seen))!r}"
    assert any(s not in texts for s in seen), f"quoted arm handed only raw texts: {seen!r}"
    got = {n: summary["arms"][n].get("query_shape") for n in ("plain", "legacy")}
    assert got == {"plain": "raw", "legacy": "quoted_and_tokens"}, f"summary arms: {got!r}"
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    got_m = {a["name"]: a.get("query_shape") for a in manifest["arms"]}
    assert got_m == {"plain": "raw", "legacy": "quoted_and_tokens"}, f"manifest arms: {manifest['arms']!r}"


def test_mixed_run_outputs_contain_no_question_text(tmp_path):
    """eval-tool-v1 §7 / eval-baseline-v1 §3: summary, items and manifest
    carry no question text -- checked for a mixed raw + quoted_and_tokens +
    multihop run (the new shape does not leak the query)."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    arms = [_arm("plain", bm25s=True), _arm("legacy", query_shape="quoted_and_tokens", multihop=True)]
    r = _cli(tmp_path, b["root"], arms, tmp_path / "out")
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    for name in ("summary.json", "items.jsonl", "manifest.json"):
        blob = (tmp_path / "out" / name).read_text(encoding="utf-8")
        leaked = _no_question_text(blob, b["questions"])
        assert not leaked, f"{name} contains question text: {leaked!r}"
    items = sb.read_jsonl(tmp_path / "out" / "items.jsonl")
    keys = {k for it in items for k in it}
    assert keys <= {"id", "arm", "hit_at_10", "memory", "notes", "conversations", "remember_correct"}, f"items keys: {keys!r}"


def test_empty_dev_split_behaves_the_same_for_every_shape(tmp_path):
    """CONVENTIONS §6.1 empty input; eval-tool-v1 §7/§8 do not specify an empty
    dev split (spec gap).  Only asserted: the shape does not change the
    outcome (same exit code, same stderr), the exit code is 0 or 2, and no
    question text appears on stderr/stdout."""
    sb.require("eval.tool.kernel")
    b = sb.default_bank(tmp_path / "src-bank")
    held = [q for q in b["questions"] if q["id"] in b["held_out_ids"]]
    bank = tmp_path / "bank"
    shutil.copytree(b["root"], bank)
    sb.write_bank(bank, held, aliases=[a for a in b["aliases"]
                                                         if a["question_id"] in b["held_out_ids"]])
    runs = {}
    for label, arm in (("missing", _arm("plain")), ("raw", _arm("plain", query_shape="raw")),
                       ("quoted", _arm("plain", query_shape="quoted_and_tokens"))):
        r = _cli(tmp_path, bank, [arm], tmp_path / f"out-{label}")
        runs[label] = (r.returncode, r.stderr.strip())
        leaked = _no_question_text(r.stderr + r.stdout, held)
        assert not leaked, f"{label}: question text leaked: {leaked!r}"
    assert len(set(runs.values())) == 1, f"empty dev split differs by shape: {runs!r}"
    assert runs["missing"][0] in (0, 2), f"empty dev split: {runs!r}"


def test_or_tokens_is_accepted_and_recorded_or_cleanly_rejected(tmp_path):
    """Informational (spec gap): the tip lists an ``or_tokens`` shape that
    spec.md does not name.  Neither required nor forbidden: either the CLI
    accepts it and records it (summary + manifest), or it rejects it with
    exit 2 and a reason code on stderr (eval-tool-v1 §8)."""
    sb.require("eval.tool.kernel")
    b = _bank(tmp_path / "bank")
    r = _cli(tmp_path, b["root"], [_arm("ors", query_shape="or_tokens")], tmp_path / "out")
    if r.returncode == 2:
        assert REASON_CODE.match(r.stderr.strip()), f"stderr={r.stderr!r}"
        return
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    summary = json.loads((tmp_path / "out" / "summary.json").read_text(encoding="utf-8"))
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    assert summary["arms"]["ors"].get("query_shape") == "or_tokens", f"summary arm: {summary['arms']['ors']!r}"
    assert manifest["arms"][0].get("query_shape") == "or_tokens", f"manifest arms: {manifest['arms']!r}"
