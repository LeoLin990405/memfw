"""Dream-v0 rules, bounds and candidate-only behavior (synthetic data)."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from memfw.dream.cli import app
from memfw.dream.v0 import memory_candidates, retrieval_experience, run_dream_v0


def test_retrieval_experience_is_aggregate_only() -> None:
    rows = [
        {"query_kind": "debug", "found_source": "memory", "status": "ok", "elapsed_ms": 700},
        {"query_kind": "debug", "found_source": "memory", "status": "ok", "elapsed_ms": 900},
        {"query_kind": "debug", "found_source": "notes", "status": "timeout", "elapsed_ms": 5000},
        {"query_kind": "debug", "found_source": "notes", "status": "timeout", "elapsed_ms": 4000},
        {"query_kind": "debug", "found_source": "notes", "status": "ok", "elapsed_ms": 1000},
    ]
    result = retrieval_experience(rows, generated_at="2026-11-22T00:00:00Z")
    assert result[0]["preferred_sources"][0] == {
        "source": "memory",
        "hits": 2,
        "hit_rate": 0.4,
        "avg_elapsed_ms": 800.0,
    }
    assert result[0]["timeouts"]["notes"] == {"count": 2, "rate": 0.6667}
    assert "query" not in result[0]


def test_dedup_and_conflict_are_candidates_without_original_text() -> None:
    rows = [
        {
            "id": "mem-a",
            "topic": "lumen",
            "okf_status": "stable",
            "text": "相位 裕度 实验 已经 完成",
        },
        {
            "id": "mem-b",
            "topic": "lumen",
            "okf_status": "stable",
            "text": "相位 裕度 实验 已经 完成 了",
        },
        {"id": "mem-c", "topic": "lumen", "okf_status": "deprecated", "text": "完全不同的内容"},
    ]
    candidates = memory_candidates(rows)
    assert any(candidate.action == "merge" for candidate in candidates)
    assert any(candidate.action == "mark-disputed" for candidate in candidates)
    serialized = json.dumps([candidate.as_dict() for candidate in candidates], ensure_ascii=False)
    assert "相位" not in serialized
    assert "完全不同" not in serialized


def test_dream_v0_dry_run_has_time_budget_and_writes_nothing(tmp_path: Path) -> None:
    logs = tmp_path / "logs.jsonl"
    logs.write_text('{"query_kind":"debug","found_source":"memory","status":"ok","elapsed_ms":5}\n')
    memories = tmp_path / "memories.json"
    memories.write_text(json.dumps([{"id": "mem-a", "text": "合成内容", "topic": "lumen"}]))
    clock_values = iter(range(10))
    result = run_dream_v0(
        tmp_path,
        retrieval_log=logs,
        memories=memories,
        max_seconds=1,
        dry_run=True,
        monotonic=lambda: next(clock_values),
    )
    assert result["report"]["time_exceeded"] is True
    assert result["staged"] is None
    assert not (tmp_path / "_candidates" / "dream" / "dream-v0").exists()


def test_cli_is_manual_and_dry_run_by_option(tmp_path: Path) -> None:
    logs = tmp_path / "logs.jsonl"
    logs.write_text('{"query_kind":"debug","found_source":"memory","status":"ok","elapsed_ms":5}\n')
    memories = tmp_path / "memories.json"
    memories.write_text("[]")
    result = CliRunner().invoke(
        app,
        [
            "v0",
            "--root",
            str(tmp_path),
            "--retrieval-log",
            str(logs),
            "--memories",
            str(memories),
            "--dry-run",
            "--now",
            "2026-11-22T00:00:00Z",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "ok"
    assert payload["report"]["experience_count"] == 1
