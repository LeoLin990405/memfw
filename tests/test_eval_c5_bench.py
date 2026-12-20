"""Tests for Stream 4: C5-Bench 5-Dimensional Context Quality Evaluator."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

from eval.c5_bench import (
    C5_DIMENSIONS,
    C5Case,
    build_builtin_c5_suite,
    evaluate_c5_suite,
    score_c5_case,
)


def test_builtin_c5_suite_passes_all_five_dimensions() -> None:
    report = evaluate_c5_suite(build_builtin_c5_suite())
    assert report.case_count == 1
    assert report.passed_count == 1
    assert report.composite == 1.0
    for dim in C5_DIMENSIONS:
        assert report.averages[dim] == 1.0


def test_c5_discriminates_each_degraded_dimension_orthogonally() -> None:
    healthy = build_builtin_c5_suite()[0]

    # 1. Degraded Complete: drop required fact
    missing_fact_pack = copy.deepcopy(healthy.pack)
    missing_fact_pack["items"] = [
        it for it in missing_fact_pack["items"] if it["id"] != "mem-auth"
    ]
    s_complete = score_c5_case(
        C5Case(
            case_id="degraded_complete",
            pack=missing_fact_pack,
            required_facts=healthy.required_facts,
            known_citation_refs=healthy.known_citation_refs,
        )
    )
    assert s_complete.complete == 0.5
    assert s_complete.passed is False
    assert any("complete:missing_fact" in f for f in s_complete.failures)

    # 2. Degraded Current: strip stale/newer_source annotations from stale item
    unannotated_stale_pack = copy.deepcopy(healthy.pack)
    for it in unannotated_stale_pack["items"]:
        if it["id"] == "mem-refund-v1":
            it.pop("newer_source", None)
            it.pop("stale", None)
    s_current = score_c5_case(
        C5Case(
            case_id="degraded_current",
            pack=unannotated_stale_pack,
            required_facts=healthy.required_facts,
            expected_current_ids=healthy.expected_current_ids,
            stale_ids=healthy.stale_ids,
            known_citation_refs=healthy.known_citation_refs,
        )
    )
    assert s_current.current < 1.0
    assert any("current:unannotated_stale:mem-refund-v1" in f for f in s_current.failures)

    # 3. Degraded Cited: corrupt citation_ref
    bad_cite_pack = copy.deepcopy(healthy.pack)
    bad_cite_pack["items"][0]["citation_ref"] = "broken-ref"
    s_cited = score_c5_case(
        C5Case(
            case_id="degraded_cited",
            pack=bad_cite_pack,
            known_citation_refs=healthy.known_citation_refs,
        )
    )
    assert s_cited.cited < 1.0
    assert any("cited:invalid_citation" in f for f in s_cited.failures)

    # 4. Degraded Compact: exceed budget_tokens and duplicate an item
    bloated_pack = copy.deepcopy(healthy.pack)
    bloated_pack["total_tokens_est"] = bloated_pack["budget_tokens"] * 2
    bloated_pack["items"].append(copy.deepcopy(bloated_pack["items"][0]))
    s_compact = score_c5_case(C5Case(case_id="degraded_compact", pack=bloated_pack))
    assert s_compact.compact == 0.0
    assert any("compact:over_budget" in f for f in s_compact.failures)
    assert any("compact:duplicate_items" in f for f in s_compact.failures)

    # 5. Degraded Consistent: peer agent holds contradictory active claim on same topic
    contradicting_peer = copy.deepcopy(healthy.pack)
    contradicting_peer["items"] = [
        {
            "cite": "c1",
            "id": "mem-support-faq",
            "title": "Support FAQ",
            "source_kind": "notes",
            "version": 1,
            "detail_tier": "full",
            "text": "Refund window is 14 days.",
            "tokens_est": 8,
            "citation_ref": "notes/support.md:mem-support-faq@v1",
        }
    ]
    s_consistent = score_c5_case(
        C5Case(
            case_id="degraded_consistent",
            pack=healthy.pack,
            peer_packs=(contradicting_peer,),
            topic_by_id=healthy.topic_by_id,
            claim_value_by_id=healthy.claim_value_by_id,
            conflict_flagged_ids=frozenset(),  # Unflagged silent contradiction!
        )
    )
    assert s_consistent.consistent < 1.0
    assert any("consistent:contradiction:refund.window" in f for f in s_consistent.failures)


def test_c5_bench_cli_json_output() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "eval.c5_bench", "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema"] == "memfw-c5-bench/1"
    assert payload["passed_count"] == payload["case_count"]
    assert payload["composite"] == 1.0
