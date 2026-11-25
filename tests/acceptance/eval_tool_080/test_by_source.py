"""Acceptance tests: eval tool 0.8.0 -- 按来源评测 (by-source report).

Written by an independent tester from the contracts only:

* ``source-split-report-v1.md`` §6 (eval-tool landing), with §2 (category
  matrix), §4.3 (status rules) and §5.2 (fields) that §6 refers to;
* ``eval-tool-v1.md`` §4 / §7 / §8 (summary has no query / id / hit id;
  stdout is the summary);
* ``CONVENTIONS.md`` §6.1 (edge cases).

No implementation code was read.  Every bank is fabricated under tmp_path
and built so that the test controls which ids a query can match (every
document contains the two query words, the bank has fewer than k=10
documents), so no assertion depends on ranking quality.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import _synthbank as sb

CATS = ("memory", "notes", "conversations")
FIELDS_52 = (
    "n_gold", "status", "hit_at_10_strict", "hit_at_10_loose", "recall_at_5",
    "recall_at_10", "mrr", "hit_count_total", "candidate_count_total", "source_statuses",
)
FIELDS_6 = FIELDS_52 + ("availability",)
SHORT = "样本不足"


def src():
    return sb.require("eval.tool.sources")


# ==========================================================================
# §2 category matrix
# ==========================================================================

EXACT = {
    "conversations": ["conversations", "conversation", "conv", "sessions", "session"],
    "notes": ["notes", "note", "qmd-notes", "qmd_notes"],
    "memory": ["fts", "hybrid", "vector", "dense", "bm25", "bm25s", "qdrant", "qmd", "memory",
               "memories", "vault", "pageindex", "graphrag", "lightrag"],
}
PREFIX = {
    "conversations": ["conversations-", "conversations_", "conversation-", "conversation_", "conv-", "conv_"],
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
    ("qmd-notes", "notes"), ("notes-fts", "notes"), ("hybrid_notes", "notes"),
    ("memory-notes", "notes"), ("fts_notes", "notes"), ("notes-memory", "notes"),
    ("conv-notes", "conversations"), ("conversation_memory", "conversations"),
    ("conv_fts", "conversations"), ("note_memory", "notes"),
]
NORMALISE_CASES = [
    ("  NOTES ", "notes"), ("Conv-X", "conversations"), ("\tFTS\n", "memory"),
    ("QMD-Notes", "notes"), ("Memory_Lake", "memory"), (" Sessions", "conversations"),
    ("Zeta-MEMORY", "memory"), ("BM25S", "memory"),
]
OTHER_CASES = [
    "weird", "", "   ", "session-x", "sessions_x", "notesx", "xnotes", "memoryx",
    "fts.x", "conv.x", "notes.fts", "-", "_", "anchor",
]
ALL_STRING_CASES = (
    [n for n, _ in EXACT_CASES + PREFIX_CASES + SUFFIX_CASES + ORDER_CASES + NORMALISE_CASES]
    + OTHER_CASES
    + [n.upper() for n, _ in EXACT_CASES] + [" " + n + " " for n, _ in PREFIX_CASES]
)


@pytest.mark.parametrize("name,cat", EXACT_CASES, ids=[n for n, _ in EXACT_CASES])
def test_category_exact_names(name, cat):
    """source-split-report-v1.md §2 精确匹配集合 (§6 eval_source_category) -- every exact name."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", PREFIX_CASES, ids=[n for n, _ in PREFIX_CASES])
def test_category_each_prefix(name, cat):
    """source-split-report-v1.md §2 前缀匹配 -- each prefix separately (CONVENTIONS §6.1)."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", SUFFIX_CASES, ids=[n for n, _ in SUFFIX_CASES])
def test_category_each_suffix(name, cat):
    """source-split-report-v1.md §2 后缀匹配 -- each suffix separately (CONVENTIONS §6.1)."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", ORDER_CASES, ids=[n for n, _ in ORDER_CASES])
def test_category_order_conversations_notes_memory(name, cat):
    """source-split-report-v1.md §2 说明: 判断顺序 conversations → notes → memory → other."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name,cat", NORMALISE_CASES, ids=[repr(n) for n, _ in NORMALISE_CASES])
def test_category_case_and_whitespace_normalised(name, cat):
    """source-split-report-v1.md §2: 统一小写、去前后空白."""
    got = src().eval_source_category(name)
    assert got == cat, f"eval_source_category({name!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("name", OTHER_CASES, ids=[repr(n) for n in OTHER_CASES])
def test_category_unknown_names_are_other(name):
    """source-split-report-v1.md §2: 未落入三类的任意非空/异常名字均映射为 other (incl. empty / whitespace)."""
    got = src().eval_source_category(name)
    assert got == "other", f"eval_source_category({name!r}) = {got!r}, want 'other'"


@pytest.mark.parametrize("value", [None, 3, True, 1.5, b"notes", ["notes"], {"source": "notes"}],
                         ids=["None", "int", "bool", "float", "bytes", "list", "dict"])
def test_category_non_string_is_other(value):
    """source-split-report-v1.md §2: 异常名字 → other (non-string input; pure function, no exception)."""
    got = src().eval_source_category(value)
    assert got == "other", f"eval_source_category({value!r}) = {got!r}, want 'other'"


def test_category_matrix_matches_product_source_category():
    """source-split-report-v1.md §2 末条 + §6 第一条: eval_source_category 与
    memfw.retrieval.health.source_category 判定矩阵完全一致 (跨模块一致性在测试里校验)."""
    s = src()
    health = sb.require("memfw.retrieval.health")
    assert hasattr(health, "source_category"), "memfw.retrieval.health.source_category missing on this ref"
    diffs = {n: (s.eval_source_category(n), health.source_category(n))
             for n in ALL_STRING_CASES
             if s.eval_source_category(n) != health.source_category(n)}
    assert not diffs, f"eval vs product category differ: {diffs}"
    assert tuple(health.SOURCE_CATEGORIES) == tuple(s.EVAL_SOURCE_CATEGORIES) == CATS, (
        health.SOURCE_CATEGORIES, s.EVAL_SOURCE_CATEGORIES)


def test_public_constants():
    """source-split-report-v1.md §6 第一条 / §5.2 / §4.3: EVAL_SOURCE_CATEGORIES, AVAILABILITY, SAMPLE_MIN(=20)."""
    s = src()
    assert tuple(s.EVAL_SOURCE_CATEGORIES) == CATS, s.EVAL_SOURCE_CATEGORIES
    assert set(s.AVAILABILITY) == {"not_requested", "unavailable", "degraded", "ok"}, s.AVAILABILITY
    assert s.SAMPLE_MIN == 20, s.SAMPLE_MIN


def test_sources_module_imports_no_memfw_and_no_other_eval_module(tmp_path):
    """source-split-report-v1.md §6 第一条: eval/tool/sources.py 只用标准库, 不导入 memfw, 不导入其他 eval 模块.
    Loaded standalone from its file (bypassing the eval.tool package __init__)."""
    path = sb.REPO / "eval" / "tool" / "sources.py"
    if not path.is_file():
        pytest.fail(f"{path} does not exist on this ref")
    code = (
        "import importlib.util, sys\n"
        f"p = {str(path)!r}\n"
        "before = set(sys.modules)\n"
        "spec = importlib.util.spec_from_file_location('_standalone_sources', p)\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "new = sorted(x for x in set(sys.modules) - before if x.split('.')[0] in ('memfw', 'eval'))\n"
        "print(repr(new))\n"
    )
    env = sb.clean_env(tmp_path)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run([sys.executable, "-I", "-c", code], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"standalone import failed: {proc.stderr[-400:]}"
    assert proc.stdout.strip() == "[]", f"sources.py pulled in: {proc.stdout.strip()}"


# ==========================================================================
# §5.2 + §6 gold_source_category / extract_gold_by_source
# ==========================================================================

GOLD_CASES = [
    ("memory:alpha", "memory"), ("note:catalog/beta.md#B", "notes"),
    ("session:s-1@0", "conversations"), ("anchor:a-9", "conversations"),
    ("mem:gamma", "memory"), ("kh:catalog/delta.md#D", "notes"),
    ("conv:paper-lantern:sess-1@0", "conversations"),
]
GOLD_OTHER = ["zz:1", "memo:x", "notes:x", "sess:x", "anchors:x", "memory", "mem", "kh", "conv",
              "", "   ", None, 7, True, ["mem:x"]]


@pytest.mark.parametrize("gid,cat", GOLD_CASES, ids=[g.split(":")[0] for g, _ in GOLD_CASES])
def test_gold_source_category_each_prefix(gid, cat):
    """source-split-report-v1.md §5.2 (memory:/note:/session:/anchor:) + §6 第二条 (mem:/kh:/conv:) -- each prefix."""
    got = src().gold_source_category(gid)
    assert got == cat, f"gold_source_category({gid!r}) = {got!r}, want {cat!r}"


@pytest.mark.parametrize("gid", GOLD_OTHER, ids=[repr(g) for g in GOLD_OTHER])
def test_gold_source_category_rest_is_other(gid):
    """source-split-report-v1.md §5.2: 其余为 other (unknown prefix, bare word, empty, whitespace, None, non-string)."""
    got = src().gold_source_category(gid)
    assert got == "other", f"gold_source_category({gid!r}) = {got!r}, want 'other'"


def test_extract_gold_by_source_bank_format():
    """source-split-report-v1.md §5.2 extract_gold_by_source: 题库格式 gt_memory / gt_notes / gt_conversations."""
    q = sb.question("ordinary-0001", "ordinary", "zebra lantern",
                    gt_memory=["mem:a", "mem:b"], gt_notes=["kh:catalog/n.md#N"],
                    gt_conversations=["conv:paper-lantern:s-1@0"])
    got = src().extract_gold_by_source(q)
    assert got == {"memory": ["mem:a", "mem:b"], "notes": ["kh:catalog/n.md#N"],
                   "conversations": ["conv:paper-lantern:s-1@0"]}, got


def test_extract_gold_by_source_runner_format_and_other():
    """source-split-report-v1.md §5.2: 兼容 runner 格式 gold_ids; unknown prefix lands in 'other'."""
    got = src().extract_gold_by_source({"gold_ids": ["memory:a", "note:b", "session:c", "anchor:d", "zz:e"]})
    assert got.get("memory") == ["memory:a"] and got.get("notes") == ["note:b"], got
    assert got.get("conversations") == ["session:c", "anchor:d"], got
    assert got.get("other") == ["zz:e"], got


def test_extract_gold_by_source_groups_by_prefix_not_field():
    """source-split-report-v1.md §5.2: 经 extract_gold_ids 后按类别分组 -- the id prefix decides, not the field."""
    got = src().extract_gold_by_source({"gt_memory": ["kh:catalog/x.md#X"], "gt_notes": [], "gt_conversations": []})
    assert got.get("notes") == ["kh:catalog/x.md#X"] and got.get("memory") == [], got


def test_extract_gold_by_source_empty_question():
    """source-split-report-v1.md §5.2 + CONVENTIONS §6.1 empty input: no gold → three empty lists, no 'other'."""
    for q in ({}, {"gt_memory": [], "gt_notes": [], "gt_conversations": []}):
        got = src().extract_gold_by_source(q)
        assert got == {"memory": [], "notes": [], "conversations": []}, (q, got)


# ==========================================================================
# §6 scope_breakdown (== source_breakdown_from_scope) and §4.3 status rules
# ==========================================================================

def _row(source="fts", status="ok", reason="", candidate_count=1, hit_count=1, **extra):
    r = {"source": source, "status": status, "reason": reason, "candidate_count": candidate_count,
         "elapsed_ms": 1}
    if hit_count is not ...:
        r["hit_count"] = hit_count
    r.update(extra)
    return r


SCOPES = {
    "empty": [],
    "all_ok": [_row("fts", candidate_count=3, hit_count=2), _row("qmd", candidate_count=2, hit_count=1)],
    "mixed": [_row("fts"), _row("qmd", "timeout", "timeout", 0, 0)],
    "fallback": [_row("notes", reason="fallback_forced", candidate_count=4, hit_count=1)],
    "unavailable": [_row("session", "skipped", "x", 0, 0), _row("conv", "error", "y", 0, 0)],
    "other": [_row("zzz"), _row("fts"), _row("fts", candidate_count=2)],
    "no_hit_count": [_row("vault", hit_count=...)],
    "attr_rows": [SimpleNamespace(source="vault", status="ok", reason="", candidate_count=5,
                                  elapsed_ms=1, hit_count=3),
                  SimpleNamespace(source="note-x", status="busy", reason="", candidate_count=0,
                                  elapsed_ms=1, hit_count=0)],
}


@pytest.mark.parametrize("key", list(SCOPES))
def test_scope_breakdown_equals_product_source_breakdown_from_scope(key):
    """source-split-report-v1.md §6 第一条: scope_breakdown(scope) 与 source_breakdown_from_scope(scope) 不传 hits 时结果相同."""
    health = sb.require("memfw.retrieval.health")
    assert hasattr(health, "source_breakdown_from_scope"), "product function missing on this ref"
    ours = src().scope_breakdown(SCOPES[key])
    theirs = health.source_breakdown_from_scope(SCOPES[key])
    assert ours == theirs, f"eval={json.dumps(ours, sort_keys=True)}\nproduct={json.dumps(theirs, sort_keys=True)}"


def test_scope_breakdown_status_rules():
    """source-split-report-v1.md §4.3 规则 1: not_requested / unavailable / degraded (mix) / degraded (fallback_forced) / ok."""
    s = src()
    got = s.scope_breakdown([
        _row("fts", candidate_count=3, hit_count=2), _row("qmd", "timeout", "timeout", 0, 0),     # memory: mix
        _row("notes", reason="fallback_forced", candidate_count=4, hit_count=1),                   # notes: fallback
        _row("session", "skipped", "x", 0, 0), _row("conv", "error", "", 0, 0),                    # conv: all bad
    ])
    assert {c: got[c]["status"] for c in CATS} == {
        "memory": "degraded", "notes": "degraded", "conversations": "unavailable"}, got
    assert s.scope_breakdown([])["memory"]["status"] == "not_requested"
    ok = s.scope_breakdown([_row("fts"), _row("vault", candidate_count=2, hit_count=0)])
    assert ok["memory"]["status"] == "ok" and ok["notes"]["status"] == "not_requested", ok


def test_scope_breakdown_entry_fields():
    """source-split-report-v1.md §4.3 字段: sources (出现顺序去重), ok_sources, degraded_sources
    (status!=ok 或 fallback_forced), candidate_count 之和, hit_count 回退累加."""
    got = src().scope_breakdown([
        _row("fts", candidate_count=3, hit_count=2), _row("qmd", "timeout", "t", 0, 0),
        _row("fts", candidate_count=2, hit_count=1), _row("vault", reason="fallback_forced", candidate_count=1, hit_count=1),
    ])
    m = got["memory"]
    assert m["sources"] == ["fts", "qmd", "vault"], m
    assert m["ok_sources"] == ["fts", "vault"], m
    assert m["degraded_sources"] == ["qmd", "vault"], m
    assert m["candidate_count"] == 6 and m["hit_count"] == 4, m
    assert set(m) == {"status", "sources", "ok_sources", "degraded_sources", "candidate_count", "hit_count"}, m


def test_scope_breakdown_other_key_only_when_present():
    """source-split-report-v1.md §4.3: 始终三键; 仅当至少一行归入 other 时才出现 other."""
    s = src()
    plain = s.scope_breakdown([_row("fts"), _row("notes"), _row("session")])
    assert list(plain) == list(CATS), list(plain)
    withother = s.scope_breakdown([_row("fts"), _row("mystery-provider")])
    assert set(withother) == set(CATS) | {"other"}, list(withother)
    assert withother["other"]["sources"] == ["mystery-provider"], withother["other"]


BAD_COUNTS = [-1, True, False, 1.0, 2.5, "1", [1]]


@pytest.mark.parametrize("field", ["hit_count", "candidate_count"])
@pytest.mark.parametrize("bad", BAD_COUNTS, ids=[repr(b) for b in BAD_COUNTS])
def test_scope_breakdown_bad_counts_raise(field, bad):
    """source-split-report-v1.md §6 第四条: hit_count / candidate_count 不是非负整数时抛 ValueError("scope")."""
    row = _row()
    row[field] = bad
    with pytest.raises(ValueError) as ei:
        src().scope_breakdown([row])
    assert str(ei.value) == "scope", f"{field}={bad!r}: message {str(ei.value)!r}"


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="缺陷：source-split-report-v1.md §6 第四条 + §5.1 —— 映射里显式携带 hit_count/candidate_count=None "
                          "不是非负整数，应抛 ValueError(\"scope\")；实测按 0 静默接受")
@pytest.mark.parametrize("field", ["hit_count", "candidate_count"])
def test_scope_breakdown_none_count_raises(field):
    """source-split-report-v1.md §6 第四条 / §5.1: explicit key with value None is not a non-negative int → ValueError("scope")."""
    row = _row()
    row[field] = None
    try:
        out = src().scope_breakdown([row])
    except ValueError as exc:
        assert str(exc) == "scope", str(exc)
        return
    raise AssertionError(f"{field}=None accepted: {json.dumps(out['memory'])}")


@pytest.mark.parametrize("field", ["hit_count", "candidate_count"])
@pytest.mark.parametrize("bad", [-1, True, 1.5, "2"], ids=["neg", "bool", "float", "str"])
def test_question_split_scope_bad_counts_raise(field, bad):
    """source-split-report-v1.md §6 第四条: 通道带 scope 行时同样拒收 (ValueError("scope")) -- via question_split."""
    row = _row()
    row[field] = bad
    q = {"id": "ordinary-0001", "gt_memory": ["mem:a"]}
    with pytest.raises(ValueError) as ei:
        src().question_split(q, [{"name": "memory", "hits": [], "scope": [row]}], [])
    assert str(ei.value) == "scope", str(ei.value)


# ==========================================================================
# §6 question_split: synthesised rows, availability, provider / status filters
# ==========================================================================

Q3 = {"id": "ordinary-0001", "gt_memory": ["mem:a"], "gt_notes": ["kh:catalog/n.md#N"],
      "gt_conversations": ["conv:paper-lantern:s-1@0"]}


def _split(channels, fused=(), q=Q3):
    return src().question_split(q, list(channels), [{"id": i} for i in fused])


@pytest.mark.parametrize("channel", ["memory", "bm25s", "qdrant"])
def test_tool_channels_synthesise_all_three_with_candidates_by_prefix(channel):
    """source-split-report-v1.md §6 第三条: memory / bm25s / qdrant 各对三类合成一行, 候选数按 id 前缀分到各类."""
    hits = ["mem:a", "kh:catalog/n.md#N", "kh:catalog/m.md#M", "conv:paper-lantern:s-1@0", "mem:b", "mem:c"]
    got = _split([{"name": channel, "hits": [{"id": h} for h in hits]}], fused=["mem:a"])
    seen = {c: (got[c]["status"], got[c]["providers"], got[c]["candidates"]) for c in CATS}
    assert seen == {
        "memory": ("ok", {channel: {"ok": 1}}, 3),
        "notes": ("ok", {channel: {"ok": 1}}, 2),
        "conversations": ("ok", {channel: {"ok": 1}}, 1),
    }, seen
    assert "other" not in got, list(got)


def test_other_channel_name_synthesises_single_row():
    """source-split-report-v1.md §6 第三条: 其他通道名按第 2 节归类, 只合成一行."""
    got = _split([{"name": "notes-fts", "hits": [{"id": "mem:a"}, {"id": "kh:catalog/n.md#N"}]}])
    seen = {c: got[c]["status"] for c in CATS}
    assert seen == {"memory": "not_requested", "notes": "ok", "conversations": "not_requested"}, got
    assert got["notes"]["providers"] == {"notes-fts": {"ok": 1}}, got["notes"]


def test_channel_with_reason_and_no_hits_is_unavailable():
    """source-split-report-v1.md §6 第三条: 带降级原因且无命中记 unavailable."""
    got = _split([{"name": "qdrant", "hits": [], "reason": "qdrant_unavailable"}])
    seen = {c: (got[c]["status"], got[c]["providers"]) for c in CATS}
    assert all(v == ("unavailable", {"qdrant": {"unavailable": 1}}) for v in seen.values()), seen


def test_channel_with_reason_but_hits_stays_ok_provider():
    """source-split-report-v1.md §6 第三条: 带原因但有命中仍记 ok (provider 状态), 列入 degraded_sources (不是 unavailable)."""
    got = _split([{"name": "bm25s", "hits": [{"id": "mem:a"}], "reason": "bm25s_unavailable"}])
    assert got["memory"]["providers"] == {"bm25s": {"ok": 1}}, got["memory"]
    assert got["memory"]["status"] in ("degraded", "ok") and got["memory"]["status"] != "unavailable", got["memory"]


def test_channel_scope_rows_follow_43():
    """source-split-report-v1.md §6 第四条: 通道带 scope 行时按 §4.3 判定 (per-question availability)."""
    def status(scope):
        return {c: v["status"] for c, v in _split([{"name": "memory", "hits": [], "scope": scope}]).items()}
    assert status([_row("fts")])["memory"] == "ok"
    assert status([_row("fts"), _row("qmd", "timeout", "t", 0, 0)])["memory"] == "degraded"
    assert status([_row("fts", reason="fallback_forced")])["memory"] == "degraded"
    assert status([_row("fts", "error", "", 0, 0)])["memory"] == "unavailable"
    st = status([_row("notes")])
    assert st == {"memory": "not_requested", "notes": "ok", "conversations": "not_requested"}, st


VALID_NAMES = ["x", "Good_Name-1", "a" * 32, "abc-12345", "ABC-0001", "fts", "Z9"]
INVALID_NAMES = ["ordinary-0001", "abc-1234", "1bad", "a" * 33, "has space", "/tmp/x", "a.b",
                 "_lead", "-lead", "name:x", "naïve"]


@pytest.mark.parametrize("name", VALID_NAMES)
def test_provider_name_kept_when_wellformed(name):
    """source-split-report-v1.md §6 第五条: provider 名形如 ^[A-Za-z][A-Za-z0-9_-]{0,31}$ 且不像题号时保留."""
    got = _split([{"name": "memory", "hits": [], "scope": [_row(name)]}])
    provs = {k: v for c in got for k, v in got[c]["providers"].items()}
    assert name in provs and "invalid" not in provs, f"name={name!r} providers={provs}"


@pytest.mark.parametrize("name", INVALID_NAMES)
def test_provider_name_invalid_when_malformed_or_question_id(name):
    """source-split-report-v1.md §6 第五条: 不合正则或像题号 ^[a-z]+-[0-9]{4}$ 的名字记 invalid (scope rows and channel names)."""
    for channels in ([{"name": "memory", "hits": [], "scope": [_row(name)]}],
                     [{"name": name, "hits": [{"id": "mem:a"}]}]):
        got = _split(channels)
        provs = {k: v for c in got for k, v in got[c]["providers"].items()}
        assert name not in provs and "invalid" in provs, f"name={name!r} providers={provs}"


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="缺陷：source-split-report-v1.md §6 第五条 —— 不合正则的通道名应记 invalid；"
                          "实测空串记成 'unnamed'，None 记成 'None'")
@pytest.mark.parametrize("name", ["", None], ids=["empty", "None"])
def test_provider_channel_name_empty_or_none_is_invalid(name):
    """source-split-report-v1.md §6 第五条: channel name "" / None does not match the regex → invalid."""
    got = _split([{"name": name, "hits": [{"id": "mem:a"}]}])
    provs = {k: v for c in got for k, v in got[c]["providers"].items()}
    assert provs and set(provs) == {"invalid"}, f"name={name!r} providers={provs}"


@pytest.mark.parametrize("status", ["OK", " ok ", "Timeout", "ordinary-0001", "/tmp/x", "ok!"])
def test_status_word_invalid_when_malformed(status):
    """source-split-report-v1.md §6 第五条: 状态词不合规也记 invalid (and never leaks the raw word)."""
    got = _split([{"name": "memory", "hits": [], "scope": [_row("fts", status, "", 0, 0)]}])
    assert got["memory"]["providers"] == {"fts": {"invalid": 1}}, f"status={status!r} → {got['memory']}"


@pytest.mark.parametrize("status", ["ok", "skipped", "timeout", "unavailable", "error", "invalid", "busy"])
def test_status_word_kept_when_known(status):
    """source-split-report-v1.md §6 第五条 + §3 第 4 条 (状态词表): known status words are counted as-is."""
    hc = 1 if status == "ok" else 0
    got = _split([{"name": "memory", "hits": [], "scope": [_row("fts", status, "", 0, hc)]}])
    assert got["memory"]["providers"] == {"fts": {status: 1}}, got["memory"]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="规范不清：source-split-report-v1.md §6 第五条「状态词不合规记 invalid」未列出合规词表；"
                          "按 §3 状态集合判断，'bogus' 应记 invalid，实测原样计数；空串实测记成 'error'")
@pytest.mark.parametrize("status", ["bogus", ""], ids=["bogus", "empty"])
def test_status_word_outside_vocabulary_is_invalid(status):
    """source-split-report-v1.md §6 第五条: a status word outside the §3 vocabulary is recorded as invalid."""
    got = _split([{"name": "memory", "hits": [], "scope": [_row("fts", status, "", 0, 0)]}])
    assert got["memory"]["providers"] == {"fts": {"invalid": 1}}, f"status={status!r} → {got['memory']}"


def test_same_source_alternatives_only():
    """source-split-report-v1.md §5.2 同源 alternatives 防串扰 + §6 末条: loose 只加同类 gt_alternatives."""
    q = {"id": "ordinary-0001", "gt_memory": ["mem:a"], "gt_notes": ["kh:catalog/n.md#N"],
         "gt_alternatives": ["kh:catalog/alt.md#A", "mem:alt"]}
    via_note_alt = _split([], fused=["kh:catalog/alt.md#A"], q=q)
    assert (via_note_alt["memory"]["hit_strict"], via_note_alt["memory"]["hit_loose"]) == (0.0, 0.0), via_note_alt["memory"]
    assert (via_note_alt["notes"]["hit_strict"], via_note_alt["notes"]["hit_loose"]) == (0.0, 1.0), via_note_alt["notes"]
    via_mem_alt = _split([], fused=["mem:alt"], q=q)
    assert (via_mem_alt["memory"]["hit_strict"], via_mem_alt["memory"]["hit_loose"]) == (0.0, 1.0), via_mem_alt["memory"]
    assert via_mem_alt["notes"]["hit_loose"] == 0.0, via_mem_alt["notes"]


# ==========================================================================
# §6 fleet by_source: normalize_health_by_source
# ==========================================================================

def _three(**over):
    d = {c: {"status": "ok", "candidate_count": 1, "hit_count": 1} for c in CATS}
    for c, v in over.items():
        d[c] = v
    return d


def test_fleet_by_source_keeps_only_three_fields():
    """source-split-report-v1.md §6 第四条: fleet 臂 retrieval_health["by_source"] 只取 status / candidate_count / hit_count."""
    health = sb.require("memfw.retrieval.health")
    raw = health.source_breakdown_from_scope([_row("fts", candidate_count=3, hit_count=2),
                                              _row("mystery", "timeout", "", 0, 0)])
    got = src().normalize_health_by_source(raw)
    assert got == {
        "memory": {"status": "ok", "candidate_count": 3, "hit_count": 2},
        "notes": {"status": "not_requested", "candidate_count": 0, "hit_count": 0},
        "conversations": {"status": "not_requested", "candidate_count": 0, "hit_count": 0},
        "other": {"status": "unavailable", "candidate_count": 0, "hit_count": 0},
    }, got


MALFORMED = {
    "none": None,
    "string": "ok",
    "list": [1, 2],
    "empty": {},
    "missing_notes": {c: {"status": "ok", "candidate_count": 0, "hit_count": 0} for c in ("memory", "conversations")},
    "entry_not_mapping": _three(memory="ok"),
    "bad_status": _three(memory={"status": "bogus", "candidate_count": 0, "hit_count": 0}),
    "missing_status": _three(memory={"candidate_count": 0, "hit_count": 0}),
    "neg_hits": _three(memory={"status": "ok", "candidate_count": 0, "hit_count": -1}),
    "bool_hits": _three(memory={"status": "ok", "candidate_count": 0, "hit_count": True}),
    "str_cands": _three(memory={"status": "ok", "candidate_count": "1", "hit_count": 0}),
    "float_cands": _three(memory={"status": "ok", "candidate_count": 1.0, "hit_count": 0}),
    "unknown_category": {**_three(), "weird": {"status": "ok", "candidate_count": 0, "hit_count": 0}},
}


@pytest.mark.parametrize("key", list(MALFORMED))
def test_fleet_by_source_malformed_is_discarded(key):
    """source-split-report-v1.md §6 第四条: 格式不对就丢弃 (normalize_health_by_source → None; the caller then
    records fleet_by_source_invalid -- see report: the fleet arm protocol is outside this tester's reading list)."""
    got = src().normalize_health_by_source(MALFORMED[key])
    assert got is None, f"{key}: {MALFORMED[key]!r} → {got!r}"


# ==========================================================================
# summarize (pure) -- empty input, SAMPLE_MIN boundary, other key
# ==========================================================================

def _rows(n, *, gold_memory=True, fused=("mem:a",), channel="memory"):
    s = src()
    out = []
    for i in range(n):
        q = {"id": f"ordinary-{i + 1:04d}", "gt_memory": ["mem:a"] if gold_memory else [],
             "gt_notes": [], "gt_conversations": []}
        split = s.question_split(q, [{"name": channel, "hits": [{"id": f} for f in fused]}],
                                 [{"id": f} for f in fused])
        out.append({"source_split": split})
    return out


def test_summarize_no_arms():
    """source-split-report-v1.md §6 第三条 + CONVENTIONS §6.1 空输入: no arms → three categories, no arm entries."""
    got = src().summarize([], {})
    assert got == {"memory": {}, "notes": {}, "conversations": {}}, got


def test_summarize_arm_without_rows():
    """source-split-report-v1.md §5.2 / §6 + CONVENTIONS §6.1 空输入: arm with no rows → n_gold 0, 样本不足, all fields."""
    got = src().summarize(["solo"], {"solo": []})
    assert set(got) == set(CATS), list(got)
    for c in CATS:
        e = got[c]["solo"]
        assert set(e) == set(FIELDS_6), sorted(e)
        assert e["n_gold"] == 0 and e["status"] == SHORT, e
        assert e["hit_count_total"] == 0 and e["candidate_count_total"] == 0, e
        assert e["source_statuses"] == {} and e["availability"] == {}, e


@pytest.mark.parametrize("n,status", [(19, SHORT), (20, "ok"), (21, "ok")])
def test_summarize_sample_min_boundary(n, status):
    """source-split-report-v1.md §5.2 status: < 20 为 样本不足, >= 20 为 ok."""
    got = src().summarize(["a"], {"a": _rows(n)})
    e = got["memory"]["a"]
    assert (e["n_gold"], e["status"]) == (n, status), e
    assert got["notes"]["a"]["n_gold"] == 0 and got["notes"]["a"]["status"] == SHORT, got["notes"]["a"]


def test_summarize_n_gold_skips_questions_without_category_gold():
    """source-split-report-v1.md §5.2 n_gold: 在该类至少有 1 条金标准的题目数; eval-tool-v1.md §4 无金标题不进分母."""
    rows = _rows(4) + _rows(3, gold_memory=False, fused=())
    got = src().summarize(["a"], {"a": rows})["memory"]["a"]
    assert got["n_gold"] == 4 and got["hit_at_10_strict"] == 1.0, got
    assert got["availability"] == {"ok": 7}, got


def test_summarize_other_key_only_when_present():
    """source-split-report-v1.md §6 第三条: 类别键始终三类, 出现 other 才加."""
    s = src()
    plain = s.summarize(["a"], {"a": _rows(2)})
    assert set(plain) == set(CATS), list(plain)
    q = {"id": "ordinary-0001", "gt_memory": ["mem:a"]}
    weird = s.question_split(q, [{"name": "mystery", "hits": [{"id": "mem:a"}]}], [{"id": "mem:a"}])
    withother = s.summarize(["a"], {"a": [{"source_split": weird}]})
    assert set(withother) == set(CATS) | {"other"}, list(withother)
    assert set(withother["other"]["a"]) == set(FIELDS_6), sorted(withother["other"]["a"])


# ==========================================================================
# CLI: summary["by_source"] on controlled fabricated banks
# ==========================================================================

ARMS3 = [
    {"name": "mem", "memory": True, "bm25s": False, "qdrant": False, "multihop": False, "fusion": "fill", "rerank": False},
    {"name": "bm", "memory": False, "bm25s": True, "qdrant": False, "multihop": False, "fusion": "fill", "rerank": False},
    {"name": "qd", "memory": False, "bm25s": False, "qdrant": True, "multihop": False, "fusion": "fill", "rerank": False},
]
ARM_NAMES = [a["name"] for a in ARMS3]
CTRL_MEM = {"mem:zebra-one": "zebra lantern alpha", "mem:zebra-two": "zebra lantern beta",
            "mem:zebra-three": "zebra lantern gamma"}
CTRL_CONV = {"conv:paper-lantern:sess-1@0": "zebra lantern delta",
             "conv:paper-lantern:sess-2@0": "zebra lantern epsilon"}
CTRL_NOTE = "kh:catalog/zebra.md#Zebra Guide"
QUERY = "zebra lantern"


def ctrl_bank(root, n, *, with_notes=True):
    """n dev questions (all ordinary), all with memory gold mem:zebra-one; the first 3 also have a note
    gold, the first 2 a conversation gold.  Every document contains both query words; 6 docs < k=10."""
    ids = sb.pick_ids("ordinary", n, "dev")
    qs = []
    for i, qid in enumerate(ids):
        qs.append(sb.question(
            qid, "ordinary", QUERY, gt_memory=["mem:zebra-one"],
            gt_notes=[CTRL_NOTE] if (with_notes and i < 3) else [],
            gt_conversations=["conv:paper-lantern:sess-1@0"] if i < 2 else []))
    sb.write_bank(root, qs, memories=CTRL_MEM, notes={CTRL_NOTE: ("Zebra Guide", "zebra lantern zeta")},
                  conversations=CTRL_CONV)
    return {"root": Path(root), "ids": ids, "questions": qs}


class Run:
    def __init__(self, proc, out, bank):
        self.proc, self.out, self.bank = proc, out, bank
        assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr[-400:]}"
        self.summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.by = self.summary.get("by_source")
        assert isinstance(self.by, dict), f"summary has no by_source: keys={sorted(self.summary)}"


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    cache = {}

    def get(kind, backend):
        key = (kind, backend)
        if key not in cache:
            base = tmp_path_factory.mktemp(f"bs-{kind}-{backend}")
            n = {"b5": 5, "b20": 20, "nonotes": 5}[kind]
            bank = ctrl_bank(base / "bank", n, with_notes=(kind != "nonotes"))
            arms = sb.write_arms(base / "arms.json", ARMS3)
            out = base / "out"
            proc = sb.run_module("eval.tool", ["run", "--bank", str(bank["root"]), "--arms", str(arms),
                                               "--backend", backend, "--out", str(out)], home=base)
            cache[key] = Run(proc, out, bank)
        return cache[key]
    return get


BACKENDS = ["lexical", "kernel"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_by_source_nesting_and_fields(runs, backend):
    """source-split-report-v1.md §6 第三条: summary["by_source"][类别][臂名], 三类齐全, 每项含 §5.2 全部字段 + availability."""
    r = runs("b5", backend)
    assert set(r.by) == set(CATS), f"categories: {sorted(r.by)}"
    for c in CATS:
        assert set(r.by[c]) == set(ARM_NAMES), f"{c}: arms {sorted(r.by[c])}"
        for a in ARM_NAMES:
            e = r.by[c][a]
            assert set(e) == set(FIELDS_6), f"{c}/{a}: {sorted(e)}"
            assert set(e["availability"]) <= {"not_requested", "unavailable", "degraded", "ok"}, e["availability"]
            assert sum(e["availability"].values()) == 5, f"{c}/{a} availability {e['availability']}"


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_n_gold_and_sample_status(runs, backend):
    """source-split-report-v1.md §5.2 n_gold + status (< 20 样本不足)."""
    r = runs("b5", backend)
    for a in ARM_NAMES:
        got = {c: (r.by[c][a]["n_gold"], r.by[c][a]["status"]) for c in CATS}
        assert got == {"memory": (5, SHORT), "notes": (3, SHORT), "conversations": (2, SHORT)}, f"{a}: {got}"


def test_cli_status_ok_at_twenty_memory_gold(runs):
    """source-split-report-v1.md §5.2 status: n_gold >= 20 → "ok" (20 memory-gold dev questions)."""
    r = runs("b20", "lexical")
    for a in ARM_NAMES:
        e = r.by["memory"][a]
        assert (e["n_gold"], e["status"]) == (20, "ok"), f"{a}: {e}"
        assert (r.by["notes"][a]["n_gold"], r.by["notes"][a]["status"]) == (3, SHORT), r.by["notes"][a]


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_loose_equals_strict_without_alternatives(runs, backend):
    """source-split-report-v1.md §6 末条: 题库没有 gt_alternatives 时 hit_at_10_loose 与 strict 相同."""
    r = runs("b5", backend)
    diffs = {(c, a): (r.by[c][a]["hit_at_10_strict"], r.by[c][a]["hit_at_10_loose"])
             for c in CATS for a in ARM_NAMES
             if r.by[c][a]["hit_at_10_strict"] != r.by[c][a]["hit_at_10_loose"]}
    assert not diffs, diffs


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_memory_channel_counts_and_hit_by_prefix(runs, backend):
    """source-split-report-v1.md §6 第三条 + 末条: memory 通道对三类各合成一行, 候选按 id 前缀分类;
    hit_count_total 按命中 id 前缀归类 (5 题 × 3 mem / 2 conv / 0 kh)."""
    r = runs("b5", backend)
    got = {c: (r.by[c]["mem"]["hit_count_total"], r.by[c]["mem"]["candidate_count_total"],
               r.by[c]["mem"]["source_statuses"], r.by[c]["mem"]["availability"]) for c in CATS}
    assert got["memory"] == (15, 15, {"memory": {"ok": 5}}, {"ok": 5}), got
    assert got["conversations"] == (10, 10, {"memory": {"ok": 5}}, {"ok": 5}), got
    assert got["notes"][2:] == ({"memory": {"ok": 5}}, {"ok": 5}), got
    assert r.by["memory"]["mem"]["hit_at_10_strict"] == 1.0, r.by["memory"]["mem"]
    assert r.by["conversations"]["mem"]["hit_at_10_strict"] == 1.0, r.by["conversations"]["mem"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_bm25s_channel_synthesised_for_all_three(runs, backend):
    """source-split-report-v1.md §6 第三条: bm25s 通道对三类各合成一行."""
    r = runs("b5", backend)
    for c in CATS:
        assert r.by[c]["bm"]["source_statuses"] == {"bm25s": {"ok": 5}}, (c, r.by[c]["bm"])
    assert (r.by["memory"]["bm"]["candidate_count_total"], r.by["conversations"]["bm"]["candidate_count_total"]) == (15, 10), (
        r.by["memory"]["bm"], r.by["conversations"]["bm"])


def test_cli_qdrant_without_client_is_unavailable(runs):
    """source-split-report-v1.md §6 第三条: 带降级原因 (qdrant_unavailable, eval-tool-v1 §6) 且无命中 → unavailable, 三类都有."""
    r = runs("b5", "lexical")
    for c in CATS:
        e = r.by[c]["qd"]
        assert e["source_statuses"] == {"qdrant": {"unavailable": 5}}, (c, e)
        assert e["availability"] == {"unavailable": 5}, (c, e)
        assert e["hit_count_total"] == 0 and e["candidate_count_total"] == 0, (c, e)


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_no_other_key_when_absent(runs, backend):
    """source-split-report-v1.md §6 第三条: 金标和 scope 都没有 other 时不出 other."""
    r = runs("b5", backend)
    assert "other" not in r.by, sorted(r.by)


def test_cli_bank_without_note_gold(runs):
    """CONVENTIONS §6.1 空输入 + source-split-report-v1.md §6: dev 里没有笔记金标 → notes 仍在, n_gold 0, 样本不足."""
    r = runs("nonotes", "lexical")
    assert set(r.by) == set(CATS), sorted(r.by)
    for a in ARM_NAMES:
        e = r.by["notes"][a]
        assert (e["n_gold"], e["status"]) == (0, SHORT), f"{a}: {e}"
        assert set(e) == set(FIELDS_6), sorted(e)
        for m in ("hit_at_10_strict", "hit_at_10_loose", "recall_at_5", "recall_at_10", "mrr"):
            assert e[m] in (None, 0.0), f"{a}.{m} = {e[m]!r} with n_gold 0"


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_zero_leakage(runs, backend):
    """source-split-report-v1.md §5.2 零泄漏 + eval-tool-v1.md §7: summary.json / stdout 无问句、题号、金标/命中 id、路径."""
    r = runs("b5", backend)
    blobs = {"summary.json": (r.out / "summary.json").read_text(encoding="utf-8"), "stdout": r.proc.stdout}
    forbidden = (["zebra", QUERY, str(r.bank["root"]), str(r.out), str(sb.REPO), "/private/", "/Users/", "/tmp/",
                  "mem:", "kh:", "conv:", "catalog/"]
                 + r.bank["ids"] + list(CTRL_MEM) + list(CTRL_CONV) + [CTRL_NOTE])
    leaks = {name: [f for f in forbidden if f in text] for name, text in blobs.items()}
    leaks = {k: v for k, v in leaks.items() if v}
    assert not leaks, leaks
    qid_like = re.findall(r"\b[a-z]+-[0-9]{4}\b", json.dumps(r.by, ensure_ascii=False))
    assert not qid_like, qid_like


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
    """source-split-report-v1.md §6 (只新增 summary["by_source"]) + eval-tool-v1.md §5/§7: on the same bank,
    every pre-existing summary key (incl. arms[*].by_source), manifest.json and items.jsonl equal the
    previous tool version (timing stripped).  Both versions run from a git-archive export (no .git),
    because the manifest records git_branch / git_commit of the running tree."""
    bank = sb.default_bank(tmp_path / "bank")
    arms = sb.write_arms(tmp_path / "arms.json", [
        {"name": "base", "memory": True, "bm25s": False, "qdrant": False, "multihop": False, "fusion": "fill", "rerank": False},
        {"name": "wide", "memory": True, "bm25s": True, "qdrant": True, "multihop": True, "fusion": "rrf", "rerank": False},
    ])
    args = lambda out: ["run", "--bank", str(bank["root"]), "--arms", str(arms), "--backend", backend, "--out", str(out)]
    new = sb.run_module_at(this_tree, "eval.tool", args(tmp_path / "new"), home=tmp_path)
    old = sb.run_module_at(prev_tree, "eval.tool", args(tmp_path / "old"), home=tmp_path)
    assert new.returncode == 0, new.stderr[-400:]
    assert old.returncode == 0, old.stderr[-400:]
    nf, of = sb.file_bytes(tmp_path / "new"), sb.file_bytes(tmp_path / "old")
    assert sorted(nf) == sorted(of), (sorted(nf), sorted(of))
    assert nf["manifest.json"] == of["manifest.json"], (nf["manifest.json"][:300], of["manifest.json"][:300])
    assert nf["items.jsonl"] == of["items.jsonl"], "items.jsonl differs"
    ns, os_ = json.loads(nf["summary.json"]), json.loads(of["summary.json"])
    assert "by_source" not in os_, "previous tool already had top-level by_source?"
    assert set(ns) - set(os_) == {"by_source"}, (sorted(ns), sorted(os_))
    ns.pop("by_source")
    assert sb.strip_timing(ns) == sb.strip_timing(os_), (
        json.dumps(sb.strip_timing(ns), sort_keys=True)[:600], json.dumps(sb.strip_timing(os_), sort_keys=True)[:600])
    for a in ("base", "wide"):
        assert ns["arms"][a]["by_source"] == os_["arms"][a]["by_source"], (ns["arms"][a]["by_source"], os_["arms"][a]["by_source"])
