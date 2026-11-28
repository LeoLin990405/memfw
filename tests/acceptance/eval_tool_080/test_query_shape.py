"""Acceptance tests for the eval tool 0.8.0 kernel-arm ``query_shape``.

Normative sources (the only ones used to write these tests):

* ``contracts/eval-tool-v1.md`` §2 (arm keys, ``query_shape`` values and
  ``invalid_query_shape`` rejection before any retrieval, ``manifest.json``
  recording), §3 (arm rotation), §5 (timing excluded from determinism checks),
  §7 (``manifest.json`` / ``summary.json`` / ``items.jsonl`` schemas and no
  question text leakage), §8 (CLI exit codes, stderr = reason code only).

Black box: the tests use only the public CLI (``python -m eval.tool run``) and
its contract output files (``manifest.json``, ``summary.json``,
``items.jsonl``).  A1r2-I1 forbids loading source files and replacing internal
components, so the shape of the string handed to ``RecallKernel.search`` is
observed through its contract-defined retrieval effect on fabricated banks
instead of monkeypatching the kernel.  All banks are fabricated.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import _synthbank as sb
import pytest

# Suppresses the interpreter's compile-time SyntaxWarnings from the third
# party jieba package (Python 3.14 + PYTHONDONTWRITEBYTECODE).  Those lines
# are not written by the eval tool; without this they would make every
# "stderr is only a reason code" check about jieba instead of the tool.
QUIET = {"PYTHONWARNINGS": "ignore"}

# Question texts that must survive the CLI untouched in the "default arm"
# scenario.  The `?` and unbalanced-quote cases may make the memory channel
# unavailable on this base (FTS punctuation limitation); these cases assert
# acceptance, manifest recording and equality with explicit ``raw`` rather
# than specific hits.
RAW_TEXTS = [
    "copper kettle amber tea",
    "Copper KETTLE Amber tea",
    "copper   kettle  amber    tea",
    "铜壶 泡 琥珀茶",
    'the kettle "amber" tea',
    'the "kettle amber tea',
    "What does the copper kettle do now?",
]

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


def _memory_hits(out: Path) -> dict[str, float]:
    """Per-arm memory ``hit_at_10`` read from the public summary.json."""
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    return {
        name: arm["by_source"]["memory"]["hit_at_10"]
        for name, arm in summary["arms"].items()
    }


def _items_by_arm(out: Path) -> dict[str, list[dict[str, Any]]]:
    """items.jsonl rows grouped by arm (the §7 allowlist is checked elsewhere)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in sb.read_jsonl(out / "items.jsonl"):
        grouped.setdefault(row["arm"], []).append(row)
    return grouped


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
# Scenario: shape semantics observed through the public CLI
# --------------------------------------------------------------------------

# ``raw`` leaves the question text alone, so a kernel FTS ``OR`` operator is
# seen.  ``quoted_and_tokens`` quotes every token (including ``OR``) and joins
# them with implicit AND, so the literal token ``OR`` becomes required and the
# memory below (which has no ``OR`` term) misses.
OR_QUERY = "kettle OR amber"
OR_MEMORY = "kettle amber note"
# With two tokens and a memory that only contains the first, implicit-AND
# shapes miss and the tool-side ``or_tokens`` shape hits.
OR_TOKENS_QUERY = "alpha beta"
OR_TOKENS_MEMORY = "alpha only record"


def _single_text_bank(
    root: Path, text: str, memory_id: str, memory_text: str
) -> dict[str, Any]:
    qid = sb.pick_ids("ordinary", 1, "dev")[0]
    q = sb.question(qid, "ordinary", text, gt_memory=[memory_id])
    sb.write_bank(root, [q], memories={memory_id: memory_text})
    return {"root": root, "questions": [q]}


def _shape_pair_bank(root: Path) -> dict[str, Any]:
    """Two dev questions: one sees the raw OR operator, one needs tool-side OR."""
    ids = sb.pick_ids("ordinary", 2, "dev")
    q1 = sb.question(ids[0], "ordinary", OR_QUERY, gt_memory=["mem:or-operand"])
    q2 = sb.question(ids[1], "ordinary", OR_TOKENS_QUERY, gt_memory=["mem:alpha"])
    memories = {"mem:or-operand": OR_MEMORY, "mem:alpha": OR_TOKENS_MEMORY}
    sb.write_bank(root, [q1, q2], memories=memories)
    return {"root": root, "questions": [q1, q2]}


def test_default_arm_uses_raw_question_text(tmp_path: Path) -> None:
    """eval-tool-v1 §2 & §7: without ``query_shape`` the CLI hands the question
    text through unchanged (visible as the kernel honouring its ``OR``),
    records ``raw`` in manifest.json and omits ``query_shape`` from summary."""
    b = _single_text_bank(tmp_path / "bank", OR_QUERY, "mem:or-operand", OR_MEMORY)
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], [_arm("plain")], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert _memory_hits(out) == {"plain": 1.0}, (out / "summary.json").read_text()
    _, summary = _assert_manifest_and_summary_shapes(out, {"plain": "raw"})
    assert json.loads(r.stdout) == summary, f"stdout is not summary.json: {r.stdout[:300]!r}"


@pytest.mark.parametrize("channels", ["memory", "all"])
@pytest.mark.parametrize("text", RAW_TEXTS, ids=lambda t: re.sub(r"\W+", "_", t)[:24] or "cjk")
def test_default_arm_accepts_text_forms_and_matches_explicit_raw(
    tmp_path: Path, text: str, channels: str
) -> None:
    """eval-tool-v1 §2: every text form (mixed case, extra spaces, CJK, quote
    characters, ``?``) runs through the CLI; omitting ``query_shape`` equals
    explicit ``raw`` in items.jsonl and records ``raw`` in manifest.json."""
    b = _single_text_bank(
        tmp_path / "bank", text, "mem:copper-kettle-now-1",
        "The copper kettle brews amber tea on the north balcony.",
    )
    arm = _arm("plain") if channels == "memory" else _arm("plain", bm25s=True, qdrant=True)
    default_out = tmp_path / "default"
    r = _cli(tmp_path, b["root"], [arm], default_out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    explicit_out = tmp_path / "explicit"
    r2 = _cli(tmp_path, b["root"], [dict(arm, query_shape="raw")], explicit_out)
    assert r2.returncode == 0, f"rc={r2.returncode} stderr={r2.stderr[-400:]!r}"
    assert (default_out / "items.jsonl").read_bytes() == (
        explicit_out / "items.jsonl"
    ).read_bytes(), f"items differ for {text!r}"
    _assert_manifest_and_summary_shapes(default_out, {"plain": "raw"})


def test_default_arm_multihop_on_still_uses_raw_text(tmp_path: Path) -> None:
    """eval-tool-v1 §2: with multihop enabled and ``query_shape`` omitted the
    run is indistinguishable (items.jsonl) from explicit ``raw``, and manifest
    records ``raw``."""
    b = _bank(tmp_path / "bank")
    alias_dev = [q for q in b["questions"] if q["id"] in b["dev_ids"] and q["category"] == "alias"]
    assert alias_dev
    default_out = tmp_path / "default"
    r = _cli(tmp_path, b["root"], [_arm("mh", multihop=True)], default_out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    explicit_out = tmp_path / "explicit"
    r2 = _cli(
        tmp_path, b["root"], [_arm("mh", multihop=True, query_shape="raw")], explicit_out
    )
    assert r2.returncode == 0, f"rc={r2.returncode} stderr={r2.stderr[-400:]!r}"
    assert (default_out / "items.jsonl").read_bytes() == (
        explicit_out / "items.jsonl"
    ).read_bytes()
    _assert_manifest_and_summary_shapes(default_out, {"mh": "raw"})


# --------------------------------------------------------------------------
# Scenario: each shape's documented transformation is observable
# --------------------------------------------------------------------------


def test_raw_keeps_or_operator_while_quoted_and_tokens_quotes_it(tmp_path: Path) -> None:
    """eval-tool-v1 §2: ``raw`` hands the question through unchanged (kernel
    sees ``OR``); ``quoted_and_tokens`` quotes every token and uses implicit
    AND, so the literal ``OR`` term is required and the memory misses."""
    b = _single_text_bank(tmp_path / "bank", OR_QUERY, "mem:or-operand", OR_MEMORY)
    out = tmp_path / "out"
    arms = [_arm("raw"), _arm("quoted", query_shape="quoted_and_tokens")]
    r = _cli(tmp_path, b["root"], arms, out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert _memory_hits(out) == {"raw": 1.0, "quoted": 0.0}, (
        (out / "summary.json").read_text()
    )
    _assert_manifest_and_summary_shapes(
        out, {"raw": "raw", "quoted": "quoted_and_tokens"}
    )


def test_or_tokens_matches_when_only_one_token_is_present(tmp_path: Path) -> None:
    """eval-tool-v1 §2: ``or_tokens`` is the tool-side OR, so a two-token query
    hits a memory that contains only one token; both implicit-AND shapes miss."""
    b = _single_text_bank(tmp_path / "bank", OR_TOKENS_QUERY, "mem:alpha", OR_TOKENS_MEMORY)
    out = tmp_path / "out"
    arms = [
        _arm("raw"),
        _arm("quoted", query_shape="quoted_and_tokens"),
        _arm("ors", query_shape="or_tokens"),
    ]
    r = _cli(tmp_path, b["root"], arms, out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert _memory_hits(out) == {"raw": 0.0, "quoted": 0.0, "ors": 1.0}, (
        (out / "summary.json").read_text()
    )
    _assert_manifest_and_summary_shapes(
        out, {"raw": "raw", "quoted": "quoted_and_tokens", "ors": "or_tokens"}
    )


def test_quoted_and_tokens_alone_requires_the_literal_or_token(tmp_path: Path) -> None:
    """eval-tool-v1 §2: a single ``quoted_and_tokens`` arm quotes every token
    and joins with implicit AND, so the memory without the literal ``OR``
    token misses (while the paired raw run hits)."""
    b = _single_text_bank(tmp_path / "bank", OR_QUERY, "mem:or-operand", OR_MEMORY)
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], [_arm("quoted", query_shape="quoted_and_tokens")], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert _memory_hits(out) == {"quoted": 0.0}, (out / "summary.json").read_text()
    _assert_manifest_and_summary_shapes(out, {"quoted": "quoted_and_tokens"})


def test_or_tokens_alone_matches_a_single_token_memory(tmp_path: Path) -> None:
    """eval-tool-v1 §2: a single ``or_tokens`` arm is the tool-side OR, so a
    two-token query hits the memory that only contains the first token."""
    b = _single_text_bank(tmp_path / "bank", OR_TOKENS_QUERY, "mem:alpha", OR_TOKENS_MEMORY)
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], [_arm("ors", query_shape="or_tokens")], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert _memory_hits(out) == {"ors": 1.0}, (out / "summary.json").read_text()
    _assert_manifest_and_summary_shapes(out, {"ors": "or_tokens"})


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
    """eval-tool-v1 §2 & §8: invalid ``query_shape`` rejects via CLI with exit 2
    and stderr exactly ``invalid_query_shape`` even when an earlier arm is
    valid; the run produces no result artifacts and leaks no question text."""
    b = _bank(tmp_path / "bank")
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], [_arm("good"), _arm("bad", query_shape=value)], out)
    assert r.returncode == 2, (
        f"rc={r.returncode} stderr={r.stderr[-400:]!r} stdout={r.stdout[:200]!r}"
    )
    assert r.stderr.strip() == "invalid_query_shape", f"stderr={r.stderr!r}"
    assert r.stdout.strip() == "", f"rejection must not print a summary: {r.stdout[:200]!r}"
    produced = [name for name in ("manifest.json", "summary.json", "items.jsonl")
                if (out / name).exists()]
    assert produced == [], f"rejection produced result artifacts: {produced!r}"
    leaked = _no_question_text(r.stderr + r.stdout, b["questions"])
    assert not leaked, f"question text leaked: {leaked!r}"


def test_mixed_arms_each_use_and_record_their_own_shape(tmp_path: Path) -> None:
    """eval-tool-v1 §2, §3 & §7: one CLI run with ``raw``,
    ``quoted_and_tokens`` and ``or_tokens`` arms produces the hit pattern each
    shape implies -- raw honours the literal ``OR`` (1/2), quoted requires the
    literal ``OR`` term (0/2), or_tokens matches either token (2/2) -- and each
    arm's rows equal its single-arm run.  This ties every result to its own arm
    (the §3 rotation rule) rather than to a shared sorted query list."""
    b = _shape_pair_bank(tmp_path / "bank")
    raw_arm = _arm("plain")
    q_arm = _arm("legacy", query_shape="quoted_and_tokens")
    or_arm = _arm("ors", query_shape="or_tokens")
    arms = [raw_arm, q_arm, or_arm]
    alone: dict[str, list[dict[str, Any]]] = {}
    for one in arms:
        one_out = tmp_path / f"out-{one['name']}"
        r_one = _cli(tmp_path, b["root"], [one], one_out)
        assert r_one.returncode == 0, (
            f"{one['name']} rc={r_one.returncode} stderr={r_one.stderr[-400:]!r}"
        )
        alone[one["name"]] = sb.read_jsonl(one_out / "items.jsonl")
    mixed_out = tmp_path / "out-mixed"
    r_mix = _cli(tmp_path, b["root"], arms, mixed_out)
    assert r_mix.returncode == 0, f"mixed rc={r_mix.returncode} stderr={r_mix.stderr[-400:]!r}"
    assert _memory_hits(mixed_out) == {"plain": 0.5, "legacy": 0.0, "ors": 1.0}, (
        (mixed_out / "summary.json").read_text()
    )
    mixed_items = _items_by_arm(mixed_out)
    for one in arms:
        assert mixed_items[one["name"]] == alone[one["name"]], (
            f"{one['name']} rows changed in a mixed run"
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
    """eval-tool-v1 §2 & §7: ``or_tokens`` is accepted (exit 0), records
    ``or_tokens`` in ``manifest.json``, and omits ``query_shape`` from
    ``summary.json`` and ``items.jsonl``."""
    b = _shape_pair_bank(tmp_path / "bank")
    out = tmp_path / "out"
    r = _cli(tmp_path, b["root"], [_arm("ors", query_shape="or_tokens")], out)
    assert r.returncode == 0, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    _assert_manifest_and_summary_shapes(out, {"ors": "or_tokens"})
    assert "query_shape" not in (out / "items.jsonl").read_text(encoding="utf-8")
