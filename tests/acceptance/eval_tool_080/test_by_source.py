"""Acceptance tests: eval tool 0.8.0 -- 按来源评测 (by-source report).

Independent acceptance suite written strictly from the contracts:

* ``source-split-report-v1.md`` §2 (category matrix), §4.3 (status rules),
  §5.2 (summary["by_source"] fields, sample threshold, zero-leakage), and
  §6 (eval/tool/sources.py landing & CLI output, hit_at_10_loose == strict
  without gt_alternatives);
* ``eval-tool-v1.md`` §2 / §6 / §7 / §8 (arm config, degradation, no held-out
  leakage, CLI ``python -m eval.tool run``, stdout == summary.json).

The only library calls are the public interfaces explicitly named by the
contracts (``eval-tool-v1.md`` §2 A1r2-I1): ``source-split-report-v1.md`` §6
names ``eval/tool/sources.py`` and its five exports
(``EVAL_SOURCE_CATEGORIES``, ``eval_source_category``,
``gold_source_category``, ``extract_gold_by_source``, ``scope_breakdown``);
§2/§4.1 name ``memfw.retrieval.health.source_category`` /
``source_breakdown_from_scope`` for the required cross-module consistency
check.  No source file is loaded by path and no internal component is replaced.
All end-to-end aggregation, sample-threshold, loose==strict (without
``gt_alternatives``), degradation, and zero-leakage scenarios run exclusively
through the public CLI and inspect ``summary.json`` / ``stdout``.
"""

from __future__ import annotations

import ast
import json
import math
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import _synthbank as sb
import pytest

CATS = ("memory", "notes", "conversations")
FIELDS_52 = (
    "n_gold",
    "status",
    "hit_at_10_strict",
    "hit_at_10_loose",
    "recall_at_5",
    "recall_at_10",
    "mrr",
    "hit_count_total",
    "candidate_count_total",
    "source_statuses",
)
FIELDS_6 = FIELDS_52 + ("availability",)
SHORT = "样本不足"
AVAIL_STATUSES = {"not_requested", "unavailable", "degraded", "ok"}
BACKENDS = ["lexical", "kernel"]


def src():
    return sb.require("eval.tool.sources")


# ==========================================================================
# §2 category matrix & §6 eval_source_category / EVAL_SOURCE_CATEGORIES
# ==========================================================================

EXACT = {
    "conversations": ["conversations", "conversation", "conv", "sessions", "session"],
    "notes": ["notes", "note", "qmd-notes", "qmd_notes"],
    "memory": [
        "fts", "hybrid", "vector", "dense", "bm25", "bm25s", "qdrant", "qmd",
        "memory", "memories", "vault", "pageindex", "graphrag", "lightrag",
    ],
}
PREFIX = {
    "conversations": [
        "conversations-", "conversations_", "conversation-", "conversation_",
        "conv-", "conv_",
    ],
    "notes": ["notes-", "notes_", "note-", "note_"],
    "memory": ["memory-", "memory_", "memories-", "memories_", "fts-", "fts_"],
}
SUFFIX = {
    "notes": ["-notes", "_notes"],
    "memory": ["-memory", "_memory"],
}
EXACT_CASES = [(n, c) for c, ns in EXACT.items() for n in ns]
PREFIX_CASES = [(p + "zeta", c) for c, ps in PREFIX.items() for p in ps]
SUFFIX_CASES = [("zeta" + s, c) for c, ss in SUFFIX.items() for s in ss]
ORDER_CASES = [
    ("qmd-notes", "notes"),
    ("notes-fts", "notes"),
    ("hybrid_notes", "notes"),
    ("memory-notes", "notes"),
    ("fts_notes", "notes"),
    ("notes-memory", "notes"),
    ("conv-notes", "conversations"),
    ("conversation_memory", "conversations"),
    ("conv_fts", "conversations"),
    ("note_memory", "notes"),
]
NORMALISE_CASES = [
    ("  NOTES ", "notes"),
    ("Conv-X", "conversations"),
    ("\tFTS\n", "memory"),
    ("QMD-Notes", "notes"),
    ("Memory_Lake", "memory"),
    (" Sessions", "conversations"),
    ("Zeta-MEMORY", "memory"),
    ("BM25S", "memory"),
]
OTHER_CASES = [
    "weird", "", "   ", "session-x", "sessions_x", "notesx", "xnotes", "memoryx",
    "fts.x", "conv.x", "notes.fts", "-", "_", "anchor",
]
ALL_STRING_CASES = (
    [n for n, _ in EXACT_CASES + PREFIX_CASES + SUFFIX_CASES + ORDER_CASES + NORMALISE_CASES]
    + OTHER_CASES
    + [n.upper() for n, _ in EXACT_CASES]
    + [" " + n + " " for n, _ in PREFIX_CASES]
)


@pytest.mark.parametrize("name,cat", EXACT_CASES, ids=[n for n, _ in EXACT_CASES])
def test_category_exact_names(name, cat):
    """source-split-report-v1.md §2 精确匹配集合 (§6 eval_source_category)."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", PREFIX_CASES, ids=[n for n, _ in PREFIX_CASES])
def test_category_each_prefix(name, cat):
    """source-split-report-v1.md §2 前缀匹配 -- each prefix separately."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", SUFFIX_CASES, ids=[n for n, _ in SUFFIX_CASES])
def test_category_each_suffix(name, cat):
    """source-split-report-v1.md §2 后缀匹配 -- each suffix separately."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", ORDER_CASES, ids=[n for n, _ in ORDER_CASES])
def test_category_order_conversations_notes_memory(name, cat):
    """source-split-report-v1.md §2 说明: 判断顺序 conversations → notes → memory → other."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize(
    "name,cat", NORMALISE_CASES, ids=[repr(n) for n, _ in NORMALISE_CASES]
)
def test_category_case_and_whitespace_normalised(name, cat):
    """source-split-report-v1.md §2: 统一小写、去前后空白."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name", OTHER_CASES, ids=[repr(n) for n in OTHER_CASES])
def test_category_unknown_names_are_other(name):
    """source-split-report-v1.md §2: 未落入三类的任意非空/异常名字均映射为 other."""
    got = src().eval_source_category(name)
    assert got == "other", f"eval_source_category({name!r}) = {got!r}, want 'other'"


@pytest.mark.parametrize(
    "value",
    [None, 3, True, 1.5, b"notes", ["notes"], {"source": "notes"}],
    ids=["None", "int", "bool", "float", "bytes", "list", "dict"],
)
def test_category_non_string_is_other(value):
    """source-split-report-v1.md §2: 异常名字 → other (non-string input)."""
    got = src().eval_source_category(value)
    assert got == "other", f"eval_source_category({value!r}) = {got!r}, want 'other'"


def test_category_matrix_matches_product_source_category():
    """source-split-report-v1.md §2 末条 + §6: eval_source_category 与
    memfw.retrieval.health.source_category 判定矩阵完全一致 (跨模块一致性校验)."""
    s = src()
    health = sb.require("memfw.retrieval.health")
    assert hasattr(health, "source_category"), (
        "memfw.retrieval.health.source_category missing on this ref"
    )
    diffs = {
        n: (s.eval_source_category(n), health.source_category(n))
        for n in ALL_STRING_CASES
        if s.eval_source_category(n) != health.source_category(n)
    }
    assert not diffs, f"eval vs product category differ: {diffs}"
    assert tuple(health.SOURCE_CATEGORIES) == tuple(s.EVAL_SOURCE_CATEGORIES) == CATS, (
        health.SOURCE_CATEGORIES,
        s.EVAL_SOURCE_CATEGORIES,
    )


def test_contract_eval_source_categories():
    """source-split-report-v1.md §6: EVAL_SOURCE_CATEGORIES 仅含三核心大类."""
    s = src()
    assert tuple(s.EVAL_SOURCE_CATEGORIES) == CATS, s.EVAL_SOURCE_CATEGORIES


def test_sources_module_imports_no_memfw_and_no_other_eval_module():
    """source-split-report-v1.md §6: eval/tool/sources.py 只用标准库, 不导入
    memfw 或其他 eval 模块.

    A1r2-I1 forbids loading the source file by path, and importing
    ``eval.tool.sources`` executes ``eval/tool/__init__.py`` (which does pull
    in the rest of the tool on some refs), so this checks the module's own
    import declarations with ``ast``.  Only import statements are inspected,
    never implementation logic.
    """
    path = sb.REPO / "eval" / "tool" / "sources.py"
    if not path.is_file():
        pytest.fail(f"{path} does not exist on this ref")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                pytest.fail(f"sources.py uses a relative import at line {node.lineno}")
            imported.add(node.module or "")
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in ("import_module", "__import__") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    imported.add(arg.value)
    bad = sorted(
        m for m in imported if m.split(".")[0] in ("memfw", "eval") or m.startswith(".")
    )
    assert not bad, f"sources.py declares non-stdlib imports: {bad!r}"


# ==========================================================================
# §5.2 + §6 gold_source_category / extract_gold_by_source
# ==========================================================================

GOLD_CASES = [
    ("memory:alpha", "memory"),
    ("note:catalog/beta.md#B", "notes"),
    ("session:s-1@0", "conversations"),
    ("anchor:a-9", "conversations"),
    ("mem:gamma", "memory"),
    ("kh:catalog/delta.md#D", "notes"),
    ("conv:paper-lantern:sess-1@0", "conversations"),
]
GOLD_OTHER = [
    "zz:1", "memo:x", "notes:x", "sess:x", "anchors:x", "memory", "mem", "kh",
    "conv", "", "   ", None, 7, True, ["mem:x"],
]


@pytest.mark.parametrize("gid,cat", GOLD_CASES, ids=[g.split(":")[0] for g, _ in GOLD_CASES])
def test_gold_source_category_each_prefix(gid, cat):
    """source-split-report-v1.md §5.2 + §6: memory/note/session/anchor + mem/kh/conv."""
    got = src().gold_source_category(gid)
    assert got == cat, f"gold_source_category({gid!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("gid", GOLD_OTHER, ids=[repr(g) for g in GOLD_OTHER])
def test_gold_source_category_rest_is_other(gid):
    """source-split-report-v1.md §5.2: 其余为 other."""
    got = src().gold_source_category(gid)
    assert got == "other", f"gold_source_category({gid!r}) = {got!r}, want 'other'"


def test_extract_gold_by_source_bank_format():
    """source-split-report-v1.md §5.2: 题库格式 gt_memory / gt_notes / gt_conversations."""
    q = sb.question(
        "ordinary-0001",
        "ordinary",
        "zebra lantern",
        gt_memory=["mem:a", "mem:b"],
        gt_notes=["kh:catalog/n.md#N"],
        gt_conversations=["conv:paper-lantern:s-1@0"],
    )
    got = src().extract_gold_by_source(q)
    assert got == {
        "memory": ["mem:a", "mem:b"],
        "notes": ["kh:catalog/n.md#N"],
        "conversations": ["conv:paper-lantern:s-1@0"],
    }, got


def test_extract_gold_by_source_runner_format_and_other():
    """source-split-report-v1.md §5.2: 兼容 runner 格式 gold_ids; unknown prefix -> other."""
    got = src().extract_gold_by_source(
        {"gold_ids": ["memory:a", "note:b", "session:c", "anchor:d", "zz:e"]}
    )
    assert got.get("memory") == ["memory:a"] and got.get("notes") == ["note:b"], got
    assert got.get("conversations") == ["session:c", "anchor:d"], got
    assert got.get("other") == ["zz:e"], got


def test_extract_gold_by_source_groups_by_prefix_not_field():
    """source-split-report-v1.md §5.2: id 前缀决定归类, 而非字段名."""
    got = src().extract_gold_by_source(
        {"gt_memory": ["kh:catalog/x.md#X"], "gt_notes": [], "gt_conversations": []}
    )
    assert got.get("notes") == ["kh:catalog/x.md#X"] and got.get("memory") == [], got


def test_extract_gold_by_source_empty_question():
    """source-split-report-v1.md §5.2: no gold → three empty lists, no 'other'."""
    for q in ({}, {"gt_memory": [], "gt_notes": [], "gt_conversations": []}):
        got = src().extract_gold_by_source(q)
        assert got == {"memory": [], "notes": [], "conversations": []}, (q, got)


# ==========================================================================
# §6 scope_breakdown (== source_breakdown_from_scope) & §4.3 status rules
# ==========================================================================

def _row(source="fts", status="ok", reason="", candidate_count=1, hit_count=1, **extra):
    row = {
        "source": source,
        "status": status,
        "reason": reason,
        "candidate_count": candidate_count,
        "elapsed_ms": 1,
    }
    if hit_count is not ...:
        row["hit_count"] = hit_count
    row.update(extra)
    return row


SCOPES = {
    "empty": [],
    "all_ok": [
        _row("fts", candidate_count=3, hit_count=2),
        _row("qmd", candidate_count=2, hit_count=1),
    ],
    "mixed": [_row("fts"), _row("qmd", "timeout", "timeout", 0, 0)],
    "fallback": [_row("notes", reason="fallback_forced", candidate_count=4, hit_count=1)],
    "unavailable": [_row("session", "skipped", "x", 0, 0), _row("conv", "error", "y", 0, 0)],
    "other": [_row("zzz"), _row("fts"), _row("fts", candidate_count=2)],
    "no_hit_count": [_row("vault", hit_count=...)],
    "attr_rows": [
        SimpleNamespace(
            source="vault", status="ok", reason="", candidate_count=5, elapsed_ms=1, hit_count=3
        ),
        SimpleNamespace(
            source="note-x", status="busy", reason="", candidate_count=0, elapsed_ms=1, hit_count=0
        ),
    ],
}


@pytest.mark.parametrize("key", list(SCOPES))
def test_scope_breakdown_equals_product_source_breakdown_from_scope(key):
    """source-split-report-v1.md §6: scope_breakdown 与 source_breakdown_from_scope 一致."""
    health = sb.require("memfw.retrieval.health")
    assert hasattr(health, "source_breakdown_from_scope"), "product function missing on this ref"
    ours = src().scope_breakdown(SCOPES[key])
    theirs = health.source_breakdown_from_scope(SCOPES[key])
    assert ours == theirs, (
        f"eval={json.dumps(ours, sort_keys=True)}\n"
        f"product={json.dumps(theirs, sort_keys=True)}"
    )


def test_scope_breakdown_status_rules():
    """source-split-report-v1.md §4.3: not_requested / unavailable / degraded / ok."""
    s = src()
    got = s.scope_breakdown([
        _row("fts", candidate_count=3, hit_count=2),
        _row("qmd", "timeout", "timeout", 0, 0),
        _row("notes", reason="fallback_forced", candidate_count=4, hit_count=1),
        _row("session", "skipped", "x", 0, 0),
        _row("conv", "error", "", 0, 0),
    ])
    assert {c: got[c]["status"] for c in CATS} == {
        "memory": "degraded",
        "notes": "degraded",
        "conversations": "unavailable",
    }, got
    assert s.scope_breakdown([])["memory"]["status"] == "not_requested"
    ok = s.scope_breakdown([_row("fts"), _row("vault", candidate_count=2, hit_count=0)])
    assert ok["memory"]["status"] == "ok" and ok["notes"]["status"] == "not_requested", ok


def test_scope_breakdown_entry_fields_and_attr_support():
    """source-split-report-v1.md §4.3: 字段、顺序去重、缺失 hit_count 默认 0、属性行兼容."""
    got = src().scope_breakdown([
        _row("fts", candidate_count=3, hit_count=2),
        _row("qmd", "timeout", "t", 0, 0),
        _row("fts", candidate_count=2, hit_count=1),
        _row("vault", reason="fallback_forced", candidate_count=1, hit_count=1),
    ])
    mem = got["memory"]
    assert mem["sources"] == ["fts", "qmd", "vault"], mem
    assert mem["ok_sources"] == ["fts", "vault"], mem
    assert mem["degraded_sources"] == ["qmd", "vault"], mem
    assert mem["candidate_count"] == 6 and mem["hit_count"] == 4, mem
    expected_keys = {
        "status", "sources", "ok_sources", "degraded_sources", "candidate_count", "hit_count",
    }
    assert set(mem) == expected_keys, mem

    missing_hc = src().scope_breakdown([_row("vault", candidate_count=4, hit_count=...)])
    assert missing_hc["memory"]["hit_count"] == 0 and missing_hc["memory"]["candidate_count"] == 4

    attr_out = src().scope_breakdown(SCOPES["attr_rows"])
    assert attr_out["memory"]["status"] == "ok" and attr_out["memory"]["hit_count"] == 3
    notes = attr_out["notes"]
    assert notes["status"] == "unavailable" and notes["sources"] == ["note-x"]


def test_scope_breakdown_other_key_only_when_present():
    """source-split-report-v1.md §4.3: 始终三键; 仅当至少一行归入 other 时才出现 other."""
    s = src()
    plain = s.scope_breakdown([_row("fts"), _row("notes"), _row("session")])
    assert list(plain) == list(CATS), list(plain)
    with_other = s.scope_breakdown([_row("fts"), _row("mystery-provider")])
    assert set(with_other) == set(CATS) | {"other"}, list(with_other)
    assert with_other["other"]["sources"] == ["mystery-provider"], with_other["other"]


BAD_COUNTS = [-1, True, False, 1.0, 2.5, "1", [1]]


@pytest.mark.parametrize("field", ["hit_count", "candidate_count"])
@pytest.mark.parametrize("bad", BAD_COUNTS, ids=[repr(b) for b in BAD_COUNTS])
def test_scope_breakdown_bad_counts_raise(field, bad):
    """source-split-report-v1.md §6: 非非负整数 hit_count/candidate_count 抛 ValueError('scope')."""
    row = _row()
    row[field] = bad
    with pytest.raises(ValueError) as exc_info:
        src().scope_breakdown([row])
    assert str(exc_info.value) == "scope", f"{field}={bad!r}: {str(exc_info.value)!r}"


@pytest.mark.parametrize("field", ["hit_count", "candidate_count"])
def test_scope_breakdown_none_count_raises(field):
    """source-split-report-v1.md §6 + §5.1: dict 显式传 None 非非负整数 → ValueError('scope')."""
    row = _row()
    row[field] = None
    with pytest.raises(ValueError) as exc_info:
        src().scope_breakdown([row])
    assert str(exc_info.value) == "scope", str(exc_info.value)


@pytest.mark.parametrize("field", ["hit_count", "candidate_count"])
@pytest.mark.parametrize("bad", [-1, True, False, 1.5, "2"], ids=["neg", "t", "f", "float", "str"])
def test_scope_breakdown_attr_bad_counts_raise(field, bad):
    """source-split-report-v1.md §6 + §5.1: 属性形态 scope 非法计数抛 ValueError('scope')."""
    row = SimpleNamespace(**_row())
    setattr(row, field, bad)
    with pytest.raises(ValueError) as exc_info:
        src().scope_breakdown([row])
    assert str(exc_info.value) == "scope", f"{field}={bad!r}: {str(exc_info.value)!r}"


# ==========================================================================
# Public CLI helpers & assertions (eval-tool-v1 §8 + source-split-report-v1 §5.2/§6)
# ==========================================================================

ARMS3 = [
    {
        "name": "mem",
        "memory": True,
        "bm25s": False,
        "qdrant": False,
        "multihop": False,
        "fusion": "fill",
        "rerank": False,
    },
    {
        "name": "bm",
        "memory": False,
        "bm25s": True,
        "qdrant": False,
        "multihop": False,
        "fusion": "fill",
        "rerank": False,
    },
    {
        "name": "qd",
        "memory": False,
        "bm25s": False,
        "qdrant": True,
        "multihop": False,
        "fusion": "fill",
        "rerank": False,
    },
]
ARM_NAMES = [a["name"] for a in ARMS3]
CTRL_MEM = {
    "mem:zebra-one": "zebra lantern alpha",
    "mem:zebra-two": "zebra lantern beta",
    "mem:zebra-three": "zebra lantern gamma",
}
CTRL_CONV = {
    "conv:paper-lantern:sess-1@0": "zebra lantern delta",
    "conv:paper-lantern:sess-2@0": "zebra lantern epsilon",
}
CTRL_NOTE = "kh:catalog/zebra.md#Zebra Guide"
QUERY = "zebra lantern"


def _arm(
    name: str,
    *,
    memory: bool = True,
    bm25s: bool = False,
    qdrant: bool = False,
    fusion: str = "fill",
) -> dict[str, object]:
    return {
        "name": name,
        "memory": memory,
        "bm25s": bm25s,
        "qdrant": qdrant,
        "multihop": False,
        "fusion": fusion,
        "rerank": False,
    }


def _assert_zero_leak(
    summary: dict[str, object],
    stdout: str,
    *,
    forbidden: list[str],
    check_by_source_only: bool = False,
) -> None:
    blobs = {"by_source": json.dumps(summary["by_source"], ensure_ascii=False)}
    if not check_by_source_only:
        blobs["summary.json"] = json.dumps(summary, ensure_ascii=False)
        blobs["stdout"] = stdout
    leaks = {name: [f for f in forbidden if f in text] for name, text in blobs.items()}
    leaks = {k: v for k, v in leaks.items() if v}
    assert not leaks, leaks
    qid_like = re.findall(r"\b[a-z]+-[0-9]{4}\b", blobs["by_source"])
    assert not qid_like, qid_like


def _assert_entry_shape(entry: dict[str, object], *, expected_questions: int) -> None:
    assert set(entry) == set(FIELDS_6), sorted(entry)
    assert type(entry["n_gold"]) is int and entry["n_gold"] >= 0, entry
    assert entry["status"] in (SHORT, "ok"), entry
    assert entry["status"] == (SHORT if entry["n_gold"] < 20 else "ok"), entry
    for metric in (
        "hit_at_10_strict",
        "hit_at_10_loose",
        "recall_at_5",
        "recall_at_10",
        "mrr",
    ):
        val = entry[metric]
        if entry["n_gold"] == 0:
            assert val is None or (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
            ), (metric, val)
        else:
            assert (
                isinstance(val, float) and math.isfinite(val) and 0.0 <= val <= 1.0
            ), (metric, val)
    assert type(entry["hit_count_total"]) is int and entry["hit_count_total"] >= 0, entry
    assert type(entry["candidate_count_total"]) is int and entry["candidate_count_total"] >= 0
    assert isinstance(entry["source_statuses"], dict), entry
    assert isinstance(entry["availability"], dict), entry
    assert set(entry["availability"]) <= AVAIL_STATUSES, entry["availability"]
    assert sum(entry["availability"].values()) == expected_questions, entry["availability"]


def _run_cli(
    base: Path,
    bank_root: Path,
    arms: list[dict[str, object]],
    *,
    split: str = "dev",
    backend: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    base.mkdir(parents=True, exist_ok=True)
    arms_path = sb.write_arms(base / "arms.json", arms)
    out = base / "out"
    cmd = ["run", "--bank", str(bank_root), "--arms", str(arms_path), "--split", split]
    if backend is not None:
        cmd.extend(["--backend", backend])
    cmd.extend(["--out", str(out)])
    proc = sb.run_module("eval.tool", cmd, home=base)
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr[-400:]}"
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert json.loads(proc.stdout) == summary, "stdout differs from summary.json"
    assert isinstance(summary.get("by_source"), dict), sorted(summary)
    return proc, summary


def ctrl_bank(root: Path, n: int, *, with_notes: bool = True) -> dict[str, object]:
    """n dev questions, all with memory gold; first 3 also note gold, first 2 conv gold."""
    ids = sb.pick_ids("ordinary", n, "dev")
    qs = []
    for i, qid in enumerate(ids):
        qs.append(
            sb.question(
                qid,
                "ordinary",
                QUERY,
                gt_memory=["mem:zebra-one"],
                gt_notes=[CTRL_NOTE] if (with_notes and i < 3) else [],
                gt_conversations=["conv:paper-lantern:sess-1@0"] if i < 2 else [],
            )
        )
    sb.write_bank(
        root,
        qs,
        memories=CTRL_MEM,
        notes={CTRL_NOTE: ("Zebra Guide", "zebra lantern zeta")},
        conversations=CTRL_CONV,
    )
    return {"root": Path(root), "ids": ids, "questions": qs}


class Run:
    def __init__(
        self,
        proc: subprocess.CompletedProcess[str],
        out: Path,
        bank: dict[str, object],
    ) -> None:
        self.proc, self.out, self.bank = proc, out, bank
        assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr[-400:]}"
        self.summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.by = self.summary.get("by_source")
        assert isinstance(self.by, dict), f"summary has no by_source: keys={sorted(self.summary)}"


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    cache = {}

    def get(kind: str, backend: str) -> Run:
        key = (kind, backend)
        if key not in cache:
            base = tmp_path_factory.mktemp(f"bs-{kind}-{backend}")
            n = {"b5": 5, "b20": 20, "nonotes": 5}[kind]
            bank = ctrl_bank(base / "bank", n, with_notes=(kind != "nonotes"))
            arms = sb.write_arms(base / "arms.json", ARMS3)
            out = base / "out"
            proc = sb.run_module(
                "eval.tool",
                [
                    "run",
                    "--bank",
                    str(bank["root"]),
                    "--arms",
                    str(arms),
                    "--backend",
                    backend,
                    "--out",
                    str(out),
                ],
                home=base,
            )
            cache[key] = Run(proc, out, bank)
        return cache[key]

    return get


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_by_source_nesting_and_fields(runs, backend):
    """source-split-report-v1.md §6: summary['by_source'][类别][臂名], 三类齐全, 字段完整."""
    r = runs("b5", backend)
    assert set(r.by) == set(CATS), f"categories: {sorted(r.by)}"
    for cat in CATS:
        assert set(r.by[cat]) == set(ARM_NAMES), f"{cat}: arms {sorted(r.by[cat])}"
        for arm in ARM_NAMES:
            _assert_entry_shape(r.by[cat][arm], expected_questions=5)


def test_cli_contract_command_without_backend_flag(tmp_path):
    """eval-tool-v1.md §8 + source-split-report-v1.md §6: 默认公开 CLI 命令运行."""
    bank = ctrl_bank(tmp_path / "bank", 4)
    proc, summary = _run_cli(tmp_path, bank["root"], [_arm("mem")])
    by = summary["by_source"]
    assert set(by) == set(CATS), sorted(by)
    for cat in CATS:
        assert set(by[cat]) == {"mem"}, sorted(by[cat])
        _assert_entry_shape(by[cat]["mem"], expected_questions=4)
    _assert_zero_leak(
        summary,
        proc.stdout,
        forbidden=[QUERY, str(bank["root"]), str(tmp_path)] + bank["ids"],
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_n_gold_and_sample_status(runs, backend):
    """source-split-report-v1.md §5.2: n_gold 与 < 20 样本不足."""
    r = runs("b5", backend)
    for arm in ARM_NAMES:
        got = {cat: (r.by[cat][arm]["n_gold"], r.by[cat][arm]["status"]) for cat in CATS}
        expected = {"memory": (5, SHORT), "notes": (3, SHORT), "conversations": (2, SHORT)}
        assert got == expected, f"{arm}: {got}"


def test_cli_status_ok_at_twenty_memory_gold(runs):
    """source-split-report-v1.md §5.2: n_gold >= 20 → 'ok'."""
    r = runs("b20", "lexical")
    for arm in ARM_NAMES:
        mem = r.by["memory"][arm]
        assert (mem["n_gold"], mem["status"]) == (20, "ok"), f"{arm}: {mem}"
        notes = r.by["notes"][arm]
        assert (notes["n_gold"], notes["status"]) == (3, SHORT), notes


def test_cli_sample_min_exact_boundary_and_held_out_isolation(tmp_path):
    """source-split-report-v1.md §5.2 + eval-tool-v1.md §7:
    n_gold == 19 → 样本不足, 20 → ok, 21 → ok; held-out 题不得计入 dev n_gold."""
    dev_ids = sb.pick_ids("ordinary", 21, "dev")
    ho_ids = sb.pick_ids("ordinary", 5, "held-out")
    qs = []
    for i, qid in enumerate(dev_ids):
        qs.append(
            sb.question(
                qid,
                "ordinary",
                QUERY,
                gt_memory=["mem:zebra-one"],
                gt_notes=[CTRL_NOTE] if i < 20 else [],
                gt_conversations=["conv:paper-lantern:sess-1@0"] if i < 19 else [],
            )
        )
    for qid in ho_ids:
        qs.append(
            sb.question(
                qid,
                "ordinary",
                QUERY,
                gt_memory=["mem:zebra-one"],
                gt_notes=[CTRL_NOTE],
                gt_conversations=["conv:paper-lantern:sess-1@0"],
            )
        )
    bank_root = sb.write_bank(
        tmp_path / "bank21",
        qs,
        memories=CTRL_MEM,
        notes={CTRL_NOTE: ("Zebra Guide", "zebra lantern zeta")},
        conversations=CTRL_CONV,
    )
    proc, summary = _run_cli(tmp_path / "run21", bank_root, [_arm("mem")], split="dev")
    by = summary["by_source"]
    assert set(by) == set(CATS), sorted(by)
    assert (by["memory"]["mem"]["n_gold"], by["memory"]["mem"]["status"]) == (21, "ok")
    assert (by["notes"]["mem"]["n_gold"], by["notes"]["mem"]["status"]) == (20, "ok")
    assert (
        by["conversations"]["mem"]["n_gold"],
        by["conversations"]["mem"]["status"],
    ) == (19, SHORT)
    for cat in CATS:
        _assert_entry_shape(by[cat]["mem"], expected_questions=21)
    _assert_zero_leak(
        summary,
        proc.stdout,
        forbidden=[QUERY, str(bank_root), str(tmp_path)] + dev_ids + ho_ids,
    )

    # Confirm memory itself switches at 19 -> 样本不足
    dev19_ids = sb.pick_ids("ordinary", 19, "dev")
    qs19 = [sb.question(qid, "ordinary", QUERY, gt_memory=["mem:zebra-one"]) for qid in dev19_ids]
    bank19 = sb.write_bank(tmp_path / "bank19", qs19, memories=CTRL_MEM)
    _, sum19 = _run_cli(tmp_path / "run19", bank19, [_arm("mem")], split="dev")
    assert (
        sum19["by_source"]["memory"]["mem"]["n_gold"],
        sum19["by_source"]["memory"]["mem"]["status"],
    ) == (19, SHORT)


def test_cli_n_gold_skips_questions_without_category_gold(tmp_path):
    """source-split-report-v1.md §5.2 + eval-tool-v1.md §4:
    该类无金标的题不进入该类 n_gold 分母或指标分子, 但仍计入 availability."""
    dev_ids = sb.pick_ids("ordinary", 7, "dev")
    qs = [
        sb.question(dev_ids[0], "ordinary", "amber compass", gt_memory=["mem:match-a"]),
        sb.question(dev_ids[1], "ordinary", "amber compass", gt_memory=["mem:match-a"]),
        sb.question(dev_ids[2], "ordinary", "amber compass", gt_memory=["mem:match-a"]),
        sb.question(dev_ids[3], "ordinary", "amber compass", gt_memory=["mem:miss-b"]),
        sb.question(
            dev_ids[4], "ordinary", "silver lantern", gt_conversations=["conv:paper-lantern:s1@0"]
        ),
        sb.question(
            dev_ids[5], "ordinary", "silver lantern", gt_conversations=["conv:paper-lantern:s1@0"]
        ),
        sb.question(
            dev_ids[6], "ordinary", "silver lantern", gt_conversations=["conv:paper-lantern:s1@0"]
        ),
    ]
    bank_root = sb.write_bank(
        tmp_path / "bank",
        qs,
        memories={"mem:match-a": "amber compass bright", "mem:miss-b": "quartz orchid unrelated"},
        conversations={"conv:paper-lantern:s1@0": "silver lantern glow"},
    )
    proc, summary = _run_cli(tmp_path, bank_root, [_arm("mem")], split="dev")
    by = summary["by_source"]
    mem = by["memory"]["mem"]
    conv = by["conversations"]["mem"]
    notes = by["notes"]["mem"]

    _assert_entry_shape(mem, expected_questions=7)
    _assert_entry_shape(conv, expected_questions=7)
    _assert_entry_shape(notes, expected_questions=7)
    assert mem["n_gold"] == 4 and mem["status"] == SHORT, mem
    assert mem["hit_at_10_strict"] == pytest.approx(0.75), mem
    assert mem["hit_at_10_loose"] == pytest.approx(0.75), mem
    assert mem["recall_at_5"] == pytest.approx(0.75), mem
    assert mem["recall_at_10"] == pytest.approx(0.75), mem
    assert mem["mrr"] == pytest.approx(0.75), mem

    assert conv["n_gold"] == 3 and conv["hit_at_10_strict"] == 1.0, conv
    assert conv["hit_at_10_loose"] == 1.0 and conv["mrr"] == 1.0, conv
    assert conv["recall_at_5"] == 1.0 and conv["recall_at_10"] == 1.0, conv
    assert notes["n_gold"] == 0 and notes["status"] == SHORT, notes
    _assert_zero_leak(
        summary,
        proc.stdout,
        forbidden=["amber compass", "silver lantern", str(bank_root)] + dev_ids,
    )


def test_cli_zero_gold_per_category_via_cli(tmp_path):
    """source-split-report-v1.md §5.2 / §6: 任一大类或仅单一来源有金标时, 其余大类 n_gold=0."""
    dev_ids = sb.pick_ids("ordinary", 2, "dev")
    qs_conv = [
        sb.question(qid, "ordinary", QUERY, gt_conversations=["conv:paper-lantern:sess-1@0"])
        for qid in dev_ids
    ]
    bank_conv = sb.write_bank(tmp_path / "bank_conv", qs_conv, conversations=CTRL_CONV)
    proc_conv, sum_conv = _run_cli(tmp_path / "run_conv", bank_conv, [_arm("mem")], split="dev")
    by_conv = sum_conv["by_source"]
    assert set(by_conv) == set(CATS), sorted(by_conv)
    for cat in ("memory", "notes"):
        e = by_conv[cat]["mem"]
        _assert_entry_shape(e, expected_questions=2)
        assert (e["n_gold"], e["status"]) == (0, SHORT), (cat, e)
        assert e["availability"] == {"ok": 2}, (cat, e)
    _assert_zero_leak(
        sum_conv,
        proc_conv.stdout,
        forbidden=[QUERY, "sess-1", str(bank_conv)] + dev_ids,
    )

    qs_note = [sb.question(qid, "ordinary", QUERY, gt_notes=[CTRL_NOTE]) for qid in dev_ids]
    bank_note = sb.write_bank(
        tmp_path / "bank_note",
        qs_note,
        notes={CTRL_NOTE: ("Zebra Guide", "zebra lantern zeta")},
    )
    proc_note, sum_note = _run_cli(tmp_path / "run_note", bank_note, [_arm("mem")], split="dev")
    by_note = sum_note["by_source"]
    for cat in ("memory", "conversations"):
        e = by_note[cat]["mem"]
        _assert_entry_shape(e, expected_questions=2)
        assert (e["n_gold"], e["status"]) == (0, SHORT), (cat, e)
    _assert_zero_leak(
        sum_note,
        proc_note.stdout,
        forbidden=[QUERY, "zebra.md", str(bank_note)] + dev_ids,
    )


def test_cli_cross_category_primary_gold_no_masking(tmp_path):
    """source-split-report-v1.md §1 / §5.2: conversations 命中不得掩盖 memory 漏检."""
    dev_ids = sb.pick_ids("ordinary", 2, "dev")
    qs = [
        sb.question(
            qid,
            "ordinary",
            "jade lantern",
            gt_memory=["mem:unmatched-gold"],
            gt_conversations=["conv:paper-lantern:sess-jade@0"],
        )
        for qid in dev_ids
    ]
    bank_root = sb.write_bank(
        tmp_path / "bank",
        qs,
        memories={"mem:unmatched-gold": "quartz prism silent"},
        conversations={"conv:paper-lantern:sess-jade@0": "jade lantern beacon"},
    )
    proc, summary = _run_cli(tmp_path, bank_root, [_arm("mem")], split="dev")
    by = summary["by_source"]
    mem = by["memory"]["mem"]
    conv = by["conversations"]["mem"]
    assert (mem["n_gold"], mem["hit_at_10_strict"], mem["hit_at_10_loose"]) == (2, 0.0, 0.0)
    assert (mem["recall_at_5"], mem["recall_at_10"], mem["mrr"]) == (0.0, 0.0, 0.0)
    assert (conv["n_gold"], conv["hit_at_10_strict"], conv["hit_at_10_loose"]) == (2, 1.0, 1.0)
    assert (conv["recall_at_5"], conv["recall_at_10"], conv["mrr"]) == (1.0, 1.0, 1.0)
    _assert_zero_leak(
        summary,
        proc.stdout,
        forbidden=["jade lantern", "unmatched-gold", "sess-jade", str(bank_root)] + dev_ids,
    )


def test_cli_degraded_availability_and_multichannel_rrf_counts(tmp_path):
    """source-split-report-v1.md §4.3 / §5.2 / §6:
    ok + qdrant unavailable → degraded; 多通道融合 candidate 累加而 hit 去重."""
    dev_ids = sb.pick_ids("ordinary", 3, "dev")
    qs = [
        sb.question(
            qid,
            "ordinary",
            QUERY,
            gt_memory=["mem:zebra-one"],
            gt_conversations=["conv:paper-lantern:sess-1@0"],
        )
        for qid in dev_ids
    ]
    bank_root = sb.write_bank(
        tmp_path / "bank",
        qs,
        memories={
            "mem:zebra-one": "zebra lantern alpha",
            "mem:zebra-two": "zebra lantern beta",
        },
        conversations={"conv:paper-lantern:sess-1@0": "zebra lantern delta"},
    )
    arms = [
        _arm("mem-qd", memory=True, bm25s=False, qdrant=True, fusion="fill"),
        _arm("mem-bm", memory=True, bm25s=True, qdrant=False, fusion="rrf"),
    ]
    proc, summary = _run_cli(tmp_path, bank_root, arms, split="dev")
    by = summary["by_source"]
    assert set(by) == set(CATS), sorted(by)

    for cat in CATS:
        mq = by[cat]["mem-qd"]
        _assert_entry_shape(mq, expected_questions=3)
        assert mq["hit_at_10_loose"] == mq["hit_at_10_strict"], (cat, mq)
        assert mq["availability"] == {"degraded": 3}, (cat, mq)
        assert mq["source_statuses"] == {"memory": {"ok": 3}, "qdrant": {"unavailable": 3}}, (
            cat,
            mq,
        )

        mb = by[cat]["mem-bm"]
        _assert_entry_shape(mb, expected_questions=3)
        assert mb["hit_at_10_loose"] == mb["hit_at_10_strict"], (cat, mb)
        assert mb["availability"] == {"ok": 3}, (cat, mb)
        assert mb["source_statuses"] == {"memory": {"ok": 3}, "bm25s": {"ok": 3}}, (cat, mb)

    assert by["memory"]["mem-qd"]["hit_count_total"] == 6
    assert by["conversations"]["mem-qd"]["hit_count_total"] == 3
    assert by["memory"]["mem-bm"]["candidate_count_total"] == 12
    assert by["memory"]["mem-bm"]["hit_count_total"] == 6
    assert by["conversations"]["mem-bm"]["candidate_count_total"] == 6
    assert by["conversations"]["mem-bm"]["hit_count_total"] == 3
    _assert_zero_leak(
        summary,
        proc.stdout,
        forbidden=[QUERY, "zebra-one", str(bank_root)] + dev_ids,
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_loose_equals_strict_without_alternatives(runs, backend):
    """source-split-report-v1.md §6: 无 gt_alternatives 时 hit_at_10_loose 与 strict 相同."""
    r = runs("b5", backend)
    diffs = {
        (cat, arm): (r.by[cat][arm]["hit_at_10_strict"], r.by[cat][arm]["hit_at_10_loose"])
        for cat in CATS
        for arm in ARM_NAMES
        if r.by[cat][arm]["hit_at_10_strict"] != r.by[cat][arm]["hit_at_10_loose"]
    }
    assert not diffs, diffs


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_memory_channel_counts_and_hit_by_prefix(runs, backend):
    """source-split-report-v1.md §6: memory 通道对三类合成行, 候选与命中按 id 前缀归类."""
    r = runs("b5", backend)
    got = {
        cat: (
            r.by[cat]["mem"]["hit_count_total"],
            r.by[cat]["mem"]["candidate_count_total"],
            r.by[cat]["mem"]["source_statuses"],
            r.by[cat]["mem"]["availability"],
        )
        for cat in CATS
    }
    assert got["memory"] == (15, 15, {"memory": {"ok": 5}}, {"ok": 5}), got
    assert got["conversations"] == (10, 10, {"memory": {"ok": 5}}, {"ok": 5}), got
    assert got["notes"][2:] == ({"memory": {"ok": 5}}, {"ok": 5}), got
    assert r.by["memory"]["mem"]["hit_at_10_strict"] == 1.0, r.by["memory"]["mem"]
    assert r.by["conversations"]["mem"]["hit_at_10_strict"] == 1.0, r.by["conversations"]["mem"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_bm25s_channel_synthesised_for_all_three(runs, backend):
    """source-split-report-v1.md §6: bm25s 通道对三类各合成一行."""
    r = runs("b5", backend)
    for cat in CATS:
        assert r.by[cat]["bm"]["source_statuses"] == {"bm25s": {"ok": 5}}, (cat, r.by[cat]["bm"])
    assert (
        r.by["memory"]["bm"]["candidate_count_total"],
        r.by["conversations"]["bm"]["candidate_count_total"],
    ) == (15, 10), (r.by["memory"]["bm"], r.by["conversations"]["bm"])


def test_cli_qdrant_without_client_is_unavailable(runs):
    """source-split-report-v1.md §6 + eval-tool-v1 §6: qdrant_unavailable 且无命中 → unavailable."""
    r = runs("b5", "lexical")
    for cat in CATS:
        e = r.by[cat]["qd"]
        assert e["source_statuses"] == {"qdrant": {"unavailable": 5}}, (cat, e)
        assert e["availability"] == {"unavailable": 5}, (cat, e)
        assert e["hit_count_total"] == 0 and e["candidate_count_total"] == 0, (cat, e)


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_no_other_key_when_absent(runs, backend):
    """source-split-report-v1.md §6: 金标和 scope 都没有 other 时不出 other."""
    r = runs("b5", backend)
    assert "other" not in r.by, sorted(r.by)


def test_cli_bank_without_note_gold(runs):
    """source-split-report-v1.md §6: dev 里没有笔记金标 → notes 仍在, n_gold 0, 样本不足."""
    r = runs("nonotes", "lexical")
    assert set(r.by) == set(CATS), sorted(r.by)
    for arm in ARM_NAMES:
        e = r.by["notes"][arm]
        _assert_entry_shape(e, expected_questions=5)
        assert (e["n_gold"], e["status"]) == (0, SHORT), f"{arm}: {e}"


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_zero_leakage(runs, backend):
    """source-split-report-v1.md §5.2 + eval-tool-v1.md §7: summary.json / stdout 零泄漏."""
    r = runs("b5", backend)
    forbidden = (
        [
            "zebra", QUERY, str(r.bank["root"]), str(r.out), str(sb.REPO),
            "/private/", "/Users/", "/tmp/", "mem:", "kh:", "conv:", "catalog/",
        ]
        + r.bank["ids"]
        + list(CTRL_MEM)
        + list(CTRL_CONV)
        + [CTRL_NOTE]
    )
    _assert_zero_leak(r.summary, r.proc.stdout, forbidden=forbidden)


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_stdout_is_summary(runs, backend):
    """eval-tool-v1.md §8: 标准输出是 summary.json 的同一份内容 (by_source included)."""
    r = runs("b5", backend)
    assert json.loads(r.proc.stdout) == r.summary, "stdout differs from summary.json"


# ==========================================================================
# default unchanged vs the previous tool version
# ==========================================================================

@pytest.fixture(scope="module")
def prev_tree(tmp_path_factory):
    return sb.export_ref(sb.PREVIOUS_TOOL, tmp_path_factory.mktemp("prev-tool") / "tree")


@pytest.fixture(scope="module")
def this_tree(tmp_path_factory):
    # Same kind of tree as prev_tree (git archive, no .git), so the manifest's git_branch /
    # git_commit provenance is produced under identical conditions for both versions.
    return sb.export_ref("HEAD", tmp_path_factory.mktemp("this-tool") / "tree")


@pytest.mark.parametrize("backend", BACKENDS)
def test_default_output_unchanged_except_new_by_source(tmp_path, prev_tree, this_tree, backend):
    """source-split-report-v1.md §6 + eval-tool-v1.md §5/§7:
    every pre-existing summary key, manifest.json and items.jsonl equal the previous tool."""
    bank = sb.default_bank(tmp_path / "bank")
    wide = _arm("wide", memory=True, bm25s=True, qdrant=True, fusion="rrf") | {"multihop": True}
    arms = sb.write_arms(tmp_path / "arms.json", [_arm("base"), wide])

    def args(out: Path) -> list[str]:
        return [
            "run",
            "--bank",
            str(bank["root"]),
            "--arms",
            str(arms),
            "--backend",
            backend,
            "--out",
            str(out),
        ]

    new = sb.run_module_at(this_tree, "eval.tool", args(tmp_path / "new"), home=tmp_path)
    old = sb.run_module_at(prev_tree, "eval.tool", args(tmp_path / "old"), home=tmp_path)
    assert new.returncode == 0, new.stderr[-400:]
    assert old.returncode == 0, old.stderr[-400:]
    nf, of = sb.file_bytes(tmp_path / "new"), sb.file_bytes(tmp_path / "old")
    assert sorted(nf) == sorted(of), (sorted(nf), sorted(of))
    # eval-tool-v1.md §2 (Leo 2026-11-27): query_shape is one of the recorded arm
    # switches and defaults to "raw".  PREVIOUS_TOOL predates the field, so the
    # only permitted manifest difference is that one additive key; pin its value
    # and require every other pre-existing key to stay byte-for-byte equivalent.
    nman, oman = json.loads(nf["manifest.json"]), json.loads(of["manifest.json"])
    for new_arm, old_arm in zip(nman["arms"], oman["arms"], strict=True):
        assert new_arm["name"] == old_arm["name"], (new_arm, old_arm)
        assert set(old_arm) - set(new_arm) == set(), (new_arm, old_arm)
        assert set(new_arm) - set(old_arm) <= {"query_shape"}, (new_arm, old_arm)
        if "query_shape" in new_arm:
            assert new_arm.pop("query_shape") == "raw", new_arm
    assert nman == oman, (nman, oman)
    assert nf["items.jsonl"] == of["items.jsonl"], "items.jsonl differs"
    ns, os_ = json.loads(nf["summary.json"]), json.loads(of["summary.json"])
    assert "by_source" not in os_, "previous tool already had top-level by_source?"
    assert set(ns) - set(os_) == {"by_source"}, (sorted(ns), sorted(os_))
    ns.pop("by_source")
    assert sb.strip_timing(ns) == sb.strip_timing(os_), (
        json.dumps(sb.strip_timing(ns), sort_keys=True)[:600],
        json.dumps(sb.strip_timing(os_), sort_keys=True)[:600],
    )
    for arm in ("base", "wide"):
        assert ns["arms"][arm]["by_source"] == os_["arms"][arm]["by_source"], (
            ns["arms"][arm]["by_source"],
            os_["arms"][arm]["by_source"],
        )
