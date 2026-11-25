"""Eval-tool source split (contract source-split-report-v1, eval side).

All data here is made up. Three sources are mixed in one scripted backend so a
whole-source outage can hide behind a good aggregate score.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from eval.tool.runner import run_questions
from eval.tool.sources import (
    EVAL_SOURCE_CATEGORIES,
    eval_source_category,
    extract_gold_by_source,
    gold_source_category,
    question_split,
    scope_breakdown,
)

ROOT = Path(__file__).resolve().parents[1]

ARM = {
    "name": "mixed",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}

ENTRY_KEYS = {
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
    "availability",
}


def _question(index: int, *, conv: bool = True) -> dict:
    qid = f"ordinary-{index:04d}"
    return {
        "id": qid,
        "category": "ordinary",
        "query": f"SECRET-QUERY-{qid}",
        "intent": "lookup",
        "gt_memory": [f"mem:gold-{index}"],
        "gt_notes": [f"kh:catalog/gold-{index}.md#Current"],
        "gt_conversations": [f"conv:paper:sess-{index}@0"] if conv else [],
        "gt_old": [],
        "tags": ["ordinary"],
    }


class _Mixed:
    """memory and notes answer; conversations times out with no hits."""

    def __init__(self, *, conversations: str = "timeout", scope: bool = False) -> None:
        self.conversations = conversations
        self.scope = scope

    def retrieve(self, question: dict, arm: dict) -> list[dict]:
        index = int(question["id"].split("-")[1])
        memory = {
            "name": "fts",
            "hits": [
                {"id": f"mem:gold-{index}", "status": "current"},
                {"id": f"kh:catalog/gold-{index}.md#Current", "status": "current"},
            ],
        }
        notes = {
            "name": "notes",
            "hits": [{"id": f"kh:catalog/gold-{index}.md#Current", "status": "current"}],
        }
        channels = [memory, notes]
        if self.conversations == "absent":
            return channels
        conv: dict = {"name": "conversations", "hits": []}
        if self.scope:
            conv["scope"] = [
                {
                    "source": "conversations",
                    "status": self.conversations,
                    "reason": self.conversations,
                    "candidate_count": 0,
                    "elapsed_ms": 30000,
                }
            ]
        else:
            conv["reason"] = "conversations_timeout"
        channels.append(conv)
        return channels


def test_whole_source_outage_is_visible_in_by_source() -> None:
    questions = [_question(index) for index in range(3)]
    summary = run_questions(questions, [ARM], _Mixed(), split="all", k=10)
    # The aggregate stays perfect: memory and notes gold are found.
    assert summary["arms"]["mixed"]["hit_at_10"] == 1.0
    by_source = summary["by_source"]
    assert set(by_source) == {"memory", "notes", "conversations"}
    conv = by_source["conversations"]["mixed"]
    assert set(conv) == ENTRY_KEYS
    assert conv["availability"] == {"unavailable": 3}
    assert conv["source_statuses"] == {"conversations": {"unavailable": 3}}
    assert conv["n_gold"] == 3
    assert conv["status"] == "样本不足"
    assert conv["hit_at_10_strict"] == 0.0
    assert conv["recall_at_10"] == 0.0
    assert conv["mrr"] == 0.0
    assert conv["hit_count_total"] == 0
    assert conv["candidate_count_total"] == 0
    memory = by_source["memory"]["mixed"]
    assert memory["availability"] == {"ok": 3}
    assert memory["hit_at_10_strict"] == 1.0
    assert memory["mrr"] == 1.0
    # fts is a memory provider; its two candidates per question count there.
    assert memory["candidate_count_total"] == 6
    notes = by_source["notes"]["mixed"]
    assert notes["availability"] == {"ok": 3}
    assert notes["mrr"] == 0.5
    # Kept hits are classed by id: one mem and one kh per question.
    assert memory["hit_count_total"] == 3
    assert notes["hit_count_total"] == 3


def test_kernel_shaped_scope_rows_drive_status() -> None:
    questions = [_question(index) for index in range(2)]
    summary = run_questions(questions, [ARM], _Mixed(scope=True), split="all", k=10)
    conv = summary["by_source"]["conversations"]["mixed"]
    assert conv["availability"] == {"unavailable": 2}
    assert conv["source_statuses"] == {"conversations": {"timeout": 2}}


def test_unrequested_source_is_not_requested() -> None:
    questions = [_question(index, conv=False) for index in range(2)]
    summary = run_questions(questions, [ARM], _Mixed(conversations="absent"), split="all", k=10)
    conv = summary["by_source"]["conversations"]["mixed"]
    assert conv["availability"] == {"not_requested": 2}
    assert conv["n_gold"] == 0
    assert conv["hit_at_10_strict"] is None
    assert conv["mrr"] is None


def test_partial_outage_is_degraded() -> None:
    rows = [
        {"source": "fts", "status": "ok", "reason": "", "candidate_count": 4, "elapsed_ms": 1},
        {"source": "qmd", "status": "timeout", "reason": "timeout", "candidate_count": 0},
    ]
    split = scope_breakdown(rows)
    assert split["memory"]["status"] == "degraded"
    assert split["memory"]["ok_sources"] == ["fts"]
    assert split["memory"]["degraded_sources"] == ["qmd"]
    assert split["memory"]["candidate_count"] == 4
    assert split["notes"]["status"] == "not_requested"
    assert "other" not in split


def test_summary_has_no_ids_queries_or_paths() -> None:
    questions = [_question(index) for index in range(2)]
    summary = run_questions(questions, [ARM], _Mixed(), split="all", k=10)
    text = json.dumps(summary["by_source"], ensure_ascii=False)
    for question in questions:
        assert question["id"] not in text
        assert question["query"] not in text
    for marker in ("mem:", "kh:", "conv:", "catalog/", "/"):
        assert marker not in text


def test_note_alternative_does_not_cover_a_memory_miss() -> None:
    question = _question(0, conv=False)
    question["gt_notes"] = []
    question["gt_alternatives"] = ["kh:catalog/alt.md#Current", "mem:alt-0"]

    class Backend:
        def retrieve(self, q: dict, arm: dict) -> list[dict]:
            return [{"name": "fts", "hits": [{"id": "kh:catalog/alt.md#Current"}]}]

    summary = run_questions([question], [ARM], Backend(), split="all", k=10)
    memory = summary["by_source"]["memory"]["mixed"]
    assert memory["hit_at_10_strict"] == 0.0
    assert memory["hit_at_10_loose"] == 0.0

    class Same:
        def retrieve(self, q: dict, arm: dict) -> list[dict]:
            return [{"name": "fts", "hits": [{"id": "mem:alt-0"}]}]

    summary = run_questions([question], [ARM], Same(), split="all", k=10)
    memory = summary["by_source"]["memory"]["mixed"]
    assert memory["hit_at_10_strict"] == 0.0
    assert memory["hit_at_10_loose"] == 1.0


def test_other_appears_only_when_present() -> None:
    question = _question(0, conv=False)

    class Odd:
        def retrieve(self, q: dict, arm: dict) -> list[dict]:
            return [{"name": "weird-store", "hits": [{"id": "mem:gold-0"}]}]

    summary = run_questions([question], [ARM], Odd(), split="all", k=10)
    assert set(summary["by_source"]) == {"memory", "notes", "conversations", "other"}
    assert summary["by_source"]["other"]["mixed"]["source_statuses"] == {"weird-store": {"ok": 1}}


def test_twenty_gold_questions_reach_ok_status() -> None:
    questions = [_question(index) for index in range(20)]
    summary = run_questions(questions, [ARM], _Mixed(), split="all", k=10)
    assert summary["by_source"]["memory"]["mixed"]["status"] == "ok"


def test_bad_scope_hit_count_is_rejected() -> None:
    with pytest.raises(ValueError, match="^scope$"):
        scope_breakdown([{"source": "fts", "status": "ok", "hit_count": True}])
    with pytest.raises(ValueError, match="^scope$"):
        scope_breakdown([{"source": "fts", "status": "ok", "candidate_count": -1}])


def test_gold_category_and_extraction() -> None:
    assert EVAL_SOURCE_CATEGORIES == ("memory", "notes", "conversations")
    assert gold_source_category("memory:x") == "memory"
    assert gold_source_category("mem:x") == "memory"
    assert gold_source_category("note:x") == "notes"
    assert gold_source_category("kh:catalog/x.md#Current") == "notes"
    assert gold_source_category("session:x") == "conversations"
    assert gold_source_category("anchor:x") == "conversations"
    assert gold_source_category("conv:a:b@0") == "conversations"
    assert gold_source_category("weird") == "other"
    grouped = extract_gold_by_source(_question(3))
    assert grouped == {
        "memory": ["mem:gold-3"],
        "notes": ["kh:catalog/gold-3.md#Current"],
        "conversations": ["conv:paper:sess-3@0"],
    }
    assert extract_gold_by_source({"gold_ids": ["memory:a", "note:b", "x"]}) == {
        "memory": ["memory:a"],
        "notes": ["note:b"],
        "conversations": [],
        "other": ["x"],
    }


NAMES = [
    "conversations",
    "Conversation",
    " conv ",
    "sessions",
    "session",
    "conv-x",
    "conversation_y",
    "notes",
    "note",
    "qmd-notes",
    "qmd_notes",
    "notes-fts",
    "note_z",
    "hybrid_notes",
    "a-notes",
    "fts",
    "hybrid",
    "vector",
    "dense",
    "bm25",
    "bm25s",
    "qdrant",
    "qmd",
    "memory",
    "memories",
    "vault",
    "pageindex",
    "graphrag",
    "lightrag",
    "memory-x",
    "memories_y",
    "fts-a",
    "fts_b",
    "x-memory",
    "y_memory",
    "",
    "   ",
    "weird",
    "notesx",
    "convx",
    "sessionsx",
    "MEMORY",
]


def test_category_matrix_matches_the_kernel() -> None:
    health = pytest.importorskip("memfw.retrieval.health")
    for name in NAMES:
        assert eval_source_category(name) == health.source_category(name), name


def test_scope_breakdown_matches_the_kernel() -> None:
    health = pytest.importorskip("memfw.retrieval.health")
    cases = [
        [],
        [{"source": "fts", "status": "ok", "reason": "", "candidate_count": 3, "hit_count": 2}],
        [
            {"source": "fts", "status": "ok", "reason": "fallback_forced", "candidate_count": 1},
            {"source": "notes", "status": "timeout", "reason": "timeout", "candidate_count": 0},
            {
                "source": "conversations",
                "status": "ok",
                "reason": "",
                "candidate_count": 5,
                "hit_count": 1,
            },
        ],
        [
            {"source": "qmd", "status": "unavailable", "reason": "x", "candidate_count": 0},
            {"source": "bm25s", "status": "error", "reason": "y", "candidate_count": 0},
            {"source": "weird", "status": "ok", "reason": "", "candidate_count": 2},
        ],
    ]
    for rows in cases:
        assert scope_breakdown(rows) == health.source_breakdown_from_scope(rows), rows


def test_question_split_counts_kept_hits_by_id() -> None:
    question = _question(1)
    channels = _Mixed().retrieve(question, ARM)
    fused = [
        {"id": "mem:gold-1", "status": "current"},
        {"id": "kh:catalog/gold-1.md#Current", "status": "current"},
    ]
    split = question_split(question, channels, fused)
    assert split["memory"]["kept"] == 1
    assert split["notes"]["kept"] == 1
    assert split["conversations"]["kept"] == 0
    assert split["conversations"]["status"] == "unavailable"


def test_fleet_health_by_source_is_copied(tmp_path: Path) -> None:
    from eval.tool.fleet import FleetPair

    bank = tmp_path / "bank"
    (bank / "vault").mkdir(parents=True)
    (bank / "vault" / "a.md").write_text(
        "---\nid: mem:a\nstatus: current\n---\nAlpha.\n", encoding="utf-8"
    )
    script = tmp_path / "cli.py"
    payload = {
        "ok": True,
        "results": [{"eval_id": "mem:a"}],
        "retrieval_health": {
            "mode": "degraded",
            "reasons": ["provider_timeout"],
            "by_source": {
                "memory": {
                    "status": "ok",
                    "sources": ["fts"],
                    "ok_sources": ["fts"],
                    "degraded_sources": [],
                    "candidate_count": 7,
                    "hit_count": 1,
                },
                "notes": {
                    "status": "unavailable",
                    "sources": ["qmd-notes"],
                    "ok_sources": [],
                    "degraded_sources": ["qmd-notes"],
                    "candidate_count": 0,
                    "hit_count": 0,
                },
                "conversations": {
                    "status": "not_requested",
                    "sources": [],
                    "ok_sources": [],
                    "degraded_sources": [],
                    "candidate_count": 0,
                    "hit_count": 0,
                },
            },
        },
    }
    script.write_text(
        "import json,sys\nprint(json.dumps(" + repr(payload) + "))\n", encoding="utf-8"
    )
    pair = FleetPair(bank, [sys.executable, str(script)])
    channels = pair.retrieve({"id": "ordinary-0000", "query": "Alpha"}, {"fleet": "recall"})
    assert channels[0]["by_source"]["notes"]["status"] == "unavailable"
    question = {**_question(0, conv=False), "gt_memory": ["mem:a"]}
    split = question_split(question, channels, [{"id": "mem:a", "status": "current"}])
    assert split["notes"]["status"] == "unavailable"
    assert split["memory"]["status"] == "ok"
    assert split["memory"]["candidates"] == 7
    assert split["conversations"]["status"] == "not_requested"


def test_sources_module_does_not_import_memfw() -> None:
    tree = ast.parse((ROOT / "eval" / "tool" / "sources.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(not alias.name.startswith("memfw") for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("memfw")
    # Load the file alone: the eval.tool package itself pulls in the kernel arm.
    code = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('srcsplit', sys.argv[1]); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "print(any(m == 'memfw' or m.startswith('memfw.') or m.startswith('eval') "
        "for m in sys.modules))"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code, str(ROOT / "eval" / "tool" / "sources.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "False"


BANK_ARM = {**ARM, "name": "bank", "qdrant": True}


def _bank_question(index: int) -> dict:
    return _question(index)


class _Bank:
    """Eval-bank channels: each one searches all three sources at once."""

    def __init__(self, *, qdrant: str = "ok", memory_reason: str = "") -> None:
        self.qdrant = qdrant
        self.memory_reason = memory_reason

    def retrieve(self, question: dict, arm: dict) -> list[dict]:
        index = int(question["id"].split("-")[1])
        memory: dict = {
            "name": "memory",
            "hits": [
                {"id": f"mem:gold-{index}"},
                {"id": f"kh:catalog/gold-{index}.md#Current"},
                {"id": f"conv:paper:sess-{index}@0"},
                {"id": "mem:other"},
            ],
        }
        if self.memory_reason:
            memory["reasons"] = [self.memory_reason]
        qdrant: dict = {"name": "qdrant", "hits": [{"id": f"kh:catalog/gold-{index}.md#Current"}]}
        if self.qdrant != "ok":
            qdrant = {"name": "qdrant", "hits": [], "reason": "qdrant_unavailable"}
        return [memory, qdrant]


def test_bank_channels_cover_all_three_sources() -> None:
    questions = [_bank_question(index) for index in range(2)]
    summary = run_questions(questions, [BANK_ARM], _Bank(), split="all", k=10)
    by_source = summary["by_source"]
    for category in ("memory", "notes", "conversations"):
        entry = by_source[category]["bank"]
        assert entry["availability"] == {"ok": 2}, category
        assert entry["hit_count_total"] <= entry["candidate_count_total"], category
    assert by_source["memory"]["bank"]["candidate_count_total"] == 4
    assert by_source["notes"]["bank"]["candidate_count_total"] == 4
    assert by_source["conversations"]["bank"]["candidate_count_total"] == 2
    assert by_source["notes"]["bank"]["source_statuses"] == {
        "memory": {"ok": 2},
        "qdrant": {"ok": 2},
    }


def test_one_bank_channel_down_degrades_every_source() -> None:
    questions = [_bank_question(index) for index in range(3)]
    summary = run_questions(questions, [BANK_ARM], _Bank(qdrant="down"), split="all", k=10)
    for category in ("memory", "notes", "conversations"):
        entry = summary["by_source"][category]["bank"]
        assert entry["availability"] == {"degraded": 3}, category
        assert entry["source_statuses"]["qdrant"] == {"unavailable": 3}


def test_reason_with_hits_is_degraded_not_ok() -> None:
    questions = [_bank_question(index) for index in range(2)]
    backend = _Bank(memory_reason="fleet_fallback")
    summary = run_questions(questions, [ARM], backend, split="all", k=10)
    entry = summary["by_source"]["notes"]["mixed"]
    assert entry["availability"] == {"degraded": 2}
    assert entry["source_statuses"]["memory"] == {"ok": 2}


def test_failed_bank_channel_marks_every_source_unavailable() -> None:
    class Down:
        def retrieve(self, q: dict, arm: dict) -> list[dict]:
            return [{"name": "memory", "hits": [], "reasons": ["fleet_unavailable"]}]

    summary = run_questions([_question(0)], [ARM], Down(), split="all", k=10)
    for category in ("memory", "notes", "conversations"):
        assert summary["by_source"][category]["mixed"]["availability"] == {"unavailable": 1}


def test_real_kernel_bank_reports_every_source(tmp_path: Path) -> None:
    from eval.tool.kernel import KernelIndex

    bank = tmp_path / "bank"
    (bank / "vault").mkdir(parents=True)
    (bank / "notes" / "catalog").mkdir(parents=True)
    (bank / "conversations").mkdir(parents=True)
    (bank / "vault" / "a.md").write_text(
        "---\nid: mem:amber-lamp\nstatus: current\n---\nThe amber lamp has seven wicks.\n",
        encoding="utf-8",
    )
    (bank / "notes" / "catalog" / "amber.md").write_text(
        "# Current\nThe amber lamp sits on the north shelf.\n", encoding="utf-8"
    )
    (bank / "conversations" / "c.jsonl").write_text(
        json.dumps({"id": "conv:paper:sess-amber@0", "text": "we moved the amber lamp"}) + "\n",
        encoding="utf-8",
    )
    question = {
        **_question(0),
        "query": "amber lamp",
        "gt_memory": ["mem:amber-lamp"],
        "gt_notes": ["kh:catalog/amber.md#Current"],
        "gt_conversations": ["conv:paper:sess-amber@0"],
    }
    arm = {**ARM, "name": "kernel", "bm25s": True, "fusion": "rrf"}
    summary = run_questions([question], [arm], KernelIndex(bank), split="all", k=10)
    for category in ("memory", "notes", "conversations"):
        entry = summary["by_source"][category]["kernel"]
        assert entry["availability"] == {"ok": 1}, category
        assert entry["candidate_count_total"] >= entry["hit_count_total"] >= 1, category
        assert entry["hit_at_10_strict"] == 1.0, category


def test_unsafe_provider_names_are_replaced() -> None:
    rows = [
        {"source": "ordinary-0001", "status": "ok"},
        {"source": "secret-plan.md", "status": "ok"},
        {"source": "a/b", "status": "ok"},
        {"source": "fts", "status": "Bad Status!"},
    ]

    class Leaky:
        def retrieve(self, q: dict, arm: dict) -> list[dict]:
            return [{"name": "x", "hits": [{"id": "mem:gold-0"}], "scope": rows}]

    summary = run_questions([_question(0)], [ARM], Leaky(), split="all", k=10)
    text = json.dumps(summary["by_source"])
    for unsafe in ("ordinary-0001", "secret-plan", "a/b", "Bad Status"):
        assert unsafe not in text
    assert summary["by_source"]["other"]["mixed"]["source_statuses"] == {"invalid": {"ok": 3}}
    assert summary["by_source"]["memory"]["mixed"]["source_statuses"] == {"fts": {"invalid": 1}}


def test_malformed_alternatives_are_ignored() -> None:
    question = {**_question(0), "gt_alternatives": 5}
    summary = run_questions([question], [ARM], _Mixed(), split="all", k=10)
    assert summary["by_source"]["memory"]["mixed"]["hit_at_10_loose"] == 1.0
    question = {**_question(0), "gt_alternatives": "mem:gold-0"}
    summary = run_questions([question], [ARM], _Mixed(), split="all", k=10)
    assert summary["by_source"]["memory"]["mixed"]["n_gold"] == 1


def test_fleet_malformed_by_source_is_flagged(tmp_path: Path) -> None:
    from eval.tool.fleet import FleetPair

    bank = tmp_path / "bank"
    (bank / "vault").mkdir(parents=True)
    (bank / "vault" / "a.md").write_text(
        "---\nid: mem:a\nstatus: current\n---\nAlpha.\n", encoding="utf-8"
    )
    script = tmp_path / "cli.py"
    payload = {
        "ok": True,
        "results": [{"eval_id": "mem:a"}],
        "retrieval_health": {"mode": "full", "by_source": {"memory": {"status": "great"}}},
    }
    script.write_text("import json\nprint(json.dumps(" + repr(payload) + "))\n", encoding="utf-8")
    pair = FleetPair(bank, [sys.executable, str(script)])
    channels = pair.retrieve({"id": "ordinary-0000", "query": "Alpha"}, {"fleet": "recall"})
    assert "by_source" not in channels[0]
    assert channels[0]["reasons"] == ["fleet_by_source_invalid"]
