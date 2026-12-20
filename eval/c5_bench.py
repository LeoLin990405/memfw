"""C5-Bench: Zero-Network 5-Dimensional Context Quality Evaluator.

Measures compiled context packs on five orthogonal Mirabase-inspired dimensions:

- ``complete``: required ground-truth facts present in the pack.
- ``current``: authoritative current items present and zero unannotated stale items.
- ``cited``: every item carries a valid citation handle (``cN``) and verifiable source ref.
- ``compact``: stays within ``budget_tokens`` with zero duplicate-item bloat.
- ``consistent``: zero silent contradictions within the pack or across peer agent packs.

Run directly via ``python -m eval.c5_bench [--json]``.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from memfw.context.compiler import CompilableItem, CompiledContextPack, compile_graded_context
from memfw.curation.provenance_sync import (
    detect_multi_source_conflicts,
    make_derived_record,
    reconcile_source_update,
)

C5_DIMENSIONS: Final[tuple[str, ...]] = (
    "complete",
    "current",
    "cited",
    "compact",
    "consistent",
)

_CITE_RE = re.compile(r"^c[1-9]\d*$")
_DEFAULT_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_./#-]+@v\d+$")


@dataclass(frozen=True, slots=True)
class C5Case:
    """One deterministic C5 evaluation case."""

    case_id: str
    pack: dict[str, Any]
    required_facts: tuple[str, ...] = ()
    expected_current_ids: tuple[str, ...] = ()
    stale_ids: tuple[str, ...] = ()
    known_citation_refs: frozenset[str] | None = None
    peer_packs: tuple[dict[str, Any], ...] = ()
    topic_by_id: dict[str, str] = field(default_factory=dict)
    claim_value_by_id: dict[str, str] = field(default_factory=dict)
    conflict_flagged_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class C5CaseScore:
    """Per-case 5-dimensional score breakdown."""

    case_id: str
    complete: float
    current: float
    cited: float
    compact: float
    consistent: float
    composite: float
    passed: bool
    failures: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "dimensions": {
                "complete": self.complete,
                "current": self.current,
                "cited": self.cited,
                "compact": self.compact,
                "consistent": self.consistent,
            },
            "composite": self.composite,
            "passed": self.passed,
            "failures": list(self.failures),
        }


@dataclass(frozen=True, slots=True)
class C5SuiteReport:
    """Aggregate report across a sequence of :class:`C5Case` instances."""

    case_count: int
    passed_count: int
    averages: dict[str, float]
    composite: float
    cases: tuple[C5CaseScore, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": "memfw-c5-bench/1",
            "case_count": self.case_count,
            "passed_count": self.passed_count,
            "averages": dict(self.averages),
            "composite": self.composite,
            "cases": [case.as_dict() for case in self.cases],
        }


def _pack_items(pack: dict[str, Any]) -> list[dict[str, Any]]:
    raw = pack.get("items")
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict)]


def _score_complete(case: C5Case, items: list[dict[str, Any]], failures: list[str]) -> float:
    if not case.required_facts:
        return 1.0
    corpus = "\n".join(
        f"{row.get('title', '')}\n{row.get('text', '')}" for row in items
    ).lower()
    hits = 0
    for fact in case.required_facts:
        if fact.lower() in corpus:
            hits += 1
        else:
            failures.append(f"complete:missing_fact:{fact}")
    return round(hits / len(case.required_facts), 4)


def _score_current(case: C5Case, items: list[dict[str, Any]], failures: list[str]) -> float:
    by_id = {str(row.get("id") or ""): row for row in items}
    checks = 0
    passed = 0

    for current_id in case.expected_current_ids:
        checks += 1
        row = by_id.get(current_id)
        if row is not None and not row.get("stale") and not row.get("newer_source"):
            passed += 1
        else:
            failures.append(f"current:missing_or_marked_stale:{current_id}")

    stale_set = set(case.stale_ids)
    for row in items:
        item_id = str(row.get("id") or "")
        if item_id in stale_set:
            checks += 1
            annotated = bool(row.get("newer_source")) or bool(row.get("stale"))
            if annotated:
                passed += 1
            else:
                failures.append(f"current:unannotated_stale:{item_id}")

    if checks == 0:
        return 1.0
    return round(passed / checks, 4)


def _score_cited(case: C5Case, items: list[dict[str, Any]], failures: list[str]) -> float:
    if not items:
        return 1.0
    valid = 0
    for row in items:
        item_id = str(row.get("id") or "")
        cite = str(row.get("cite") or "")
        ref = str(row.get("citation_ref") or "")
        cite_ok = bool(_CITE_RE.fullmatch(cite))
        if case.known_citation_refs is not None:
            ref_ok = ref in case.known_citation_refs
        else:
            ref_ok = bool(_DEFAULT_REF_RE.fullmatch(ref))
        if cite_ok and ref_ok:
            valid += 1
        else:
            failures.append(f"cited:invalid_citation:{item_id}")
    return round(valid / len(items), 4)


def _score_compact(case: C5Case, items: list[dict[str, Any]], failures: list[str]) -> float:
    budget = max(1, int(case.pack.get("budget_tokens") or 1))
    total = int(case.pack.get("total_tokens_est") or 0)
    score = 1.0
    if total > budget:
        overrun_ratio = (total - budget) / budget
        score -= min(1.0, overrun_ratio)
        failures.append(f"compact:over_budget:{total}>{budget}")

    ids = [str(row.get("id") or "") for row in items if row.get("id")]
    duplicates = len(ids) - len(set(ids))
    if duplicates > 0 and ids:
        score -= duplicates / len(ids)
        failures.append(f"compact:duplicate_items:{duplicates}")

    return round(max(0.0, score), 4)


def _active_claims_by_topic(
    items: list[dict[str, Any]],
    topic_by_id: dict[str, str],
    claim_value_by_id: dict[str, str],
    conflict_flagged_ids: frozenset[str],
) -> dict[str, set[str]]:
    """Collect active, unannotated claim values per topic."""

    claims: dict[str, set[str]] = {}
    for row in items:
        item_id = str(row.get("id") or "")
        if row.get("stale") or row.get("newer_source") or item_id in conflict_flagged_ids:
            continue
        topic = topic_by_id.get(item_id)
        if not topic:
            continue
        value = claim_value_by_id.get(item_id) or str(row.get("text") or "").strip()
        claims.setdefault(topic, set()).add(value.strip().lower())
    return claims


def _score_consistent(case: C5Case, items: list[dict[str, Any]], failures: list[str]) -> float:
    all_packs = [items, *(_pack_items(peer) for peer in case.peer_packs)]
    merged_claims: dict[str, set[str]] = {}
    for pack_items in all_packs:
        pack_claims = _active_claims_by_topic(
            pack_items,
            case.topic_by_id,
            case.claim_value_by_id,
            case.conflict_flagged_ids,
        )
        for topic, values in pack_claims.items():
            merged_claims.setdefault(topic, set()).update(values)

    if not merged_claims:
        return 1.0

    consistent_topics = 0
    for topic, values in sorted(merged_claims.items()):
        if len(values) <= 1:
            consistent_topics += 1
        else:
            failures.append(f"consistent:contradiction:{topic}")
    return round(consistent_topics / len(merged_claims), 4)


def score_c5_case(
    case: C5Case,
    *,
    composite_threshold: float = 0.85,
    dimension_floor: float = 0.70,
) -> C5CaseScore:
    """Evaluate a single :class:`C5Case` across all 5 C5 dimensions."""

    items = _pack_items(case.pack)
    failures: list[str] = []

    complete = _score_complete(case, items, failures)
    current = _score_current(case, items, failures)
    cited = _score_cited(case, items, failures)
    compact = _score_compact(case, items, failures)
    consistent = _score_consistent(case, items, failures)

    dims = (complete, current, cited, compact, consistent)
    composite = round(sum(dims) / len(dims), 4)
    passed = composite >= composite_threshold and all(val >= dimension_floor for val in dims)
    return C5CaseScore(
        case_id=case.case_id,
        complete=complete,
        current=current,
        cited=cited,
        compact=compact,
        consistent=consistent,
        composite=composite,
        passed=passed,
        failures=tuple(failures),
    )


def evaluate_c5_suite(
    cases: Sequence[C5Case],
    *,
    composite_threshold: float = 0.85,
    dimension_floor: float = 0.70,
) -> C5SuiteReport:
    """Score a sequence of :class:`C5Case` cases and aggregate per-dimension means."""

    scored = tuple(
        score_c5_case(
            case,
            composite_threshold=composite_threshold,
            dimension_floor=dimension_floor,
        )
        for case in cases
    )
    if not scored:
        zeros = {dim: 0.0 for dim in C5_DIMENSIONS}
        return C5SuiteReport(0, 0, zeros, 0.0, ())

    averages = {
        dim: round(sum(getattr(item, dim) for item in scored) / len(scored), 4)
        for dim in C5_DIMENSIONS
    }
    composite = round(sum(averages.values()) / len(C5_DIMENSIONS), 4)
    passed_count = sum(1 for item in scored if item.passed)
    return C5SuiteReport(
        case_count=len(scored),
        passed_count=passed_count,
        averages=averages,
        composite=composite,
        cases=scored,
    )


def _pack_to_dict(pack: CompiledContextPack) -> dict[str, Any]:
    return pack.as_dict()


def build_builtin_c5_suite() -> tuple[C5Case, ...]:
    """Deterministic end-to-end C5 benchmark exercising Streams 2 & 3."""

    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    rec_auth = make_derived_record(
        "mem-auth",
        source_path="docs/policy.md",
        source_version=1,
        quote="Access tokens expire after 15 minutes with refresh rotation.",
        claim_key="auth.ttl",
        claim_value="15m",
    )
    rec_refund_old = make_derived_record(
        "mem-refund-v1",
        source_path="docs/policy.md",
        source_version=1,
        quote="Refunds are unconditional within 30 days.",
        claim_key="refund.window",
        claim_value="30d",
    )
    reconciled = reconcile_source_update(
        [rec_auth, rec_refund_old],
        source_path="docs/policy.md",
        old_version=1,
        new_version=2,
        new_text=(
            "Access tokens expire after 15 minutes with refresh rotation.\n\n"
            "Refunds require unused items within 7 days.\n"
        ),
        now=t0,
        grace_window=timedelta(hours=6),
    )
    rec_refund_new = make_derived_record(
        "mem-refund-v2",
        source_path="docs/policy.md",
        source_version=2,
        quote="Refunds require unused items within 7 days.",
        claim_key="refund.window",
        claim_value="7d",
    )
    rec_support_conflict = make_derived_record(
        "mem-support-faq",
        source_path="notes/support.md",
        source_version=1,
        quote="Support FAQ still mentions 14 days for enterprise.",
        claim_key="refund.window",
        claim_value="14d",
    )
    all_records, _conflicts = detect_multi_source_conflicts(
        [*reconciled.records, rec_refund_new, rec_support_conflict], now=t0
    )
    conflict_flagged = frozenset(r.id for r in all_records if r.conflict_sources)
    by_id = {r.id: r for r in all_records}

    healthy_items = [
        CompilableItem(
            id="mem-auth",
            title="Auth Token TTL",
            text=by_id["mem-auth"].quote,
            source_kind="anchor",
            version=by_id["mem-auth"].source_version,
            relevance=0.95,
            topic_key="auth.ttl",
            citation_ref="docs/policy.md:mem-auth@v2",
        ),
        CompilableItem(
            id="mem-refund-v2",
            title="Refund Policy v2",
            text=by_id["mem-refund-v2"].quote,
            source_kind="memory",
            version=2,
            relevance=0.92,
            topic_key="refund.window",
            updated_at="2026-12-20T12:00:00Z",
            citation_ref="docs/policy.md:mem-refund-v2@v2",
        ),
        CompilableItem(
            id="mem-refund-v1",
            title="Refund Policy v1 (grace window)",
            text=by_id["mem-refund-v1"].quote,
            source_kind="notes",
            version=1,
            relevance=0.70,
            topic_key="refund.window",
            updated_at="2026-01-01T00:00:00Z",
            stale=True,
            citation_ref="docs/policy.md:mem-refund-v1@v1",
        ),
    ]
    healthy_pack = _pack_to_dict(
        compile_graded_context(
            healthy_items,
            budget_tokens=400,
            query="refund unused 7 days 15 minutes",
            graded_detail=True,
            cache_friendly_order=True,
        )
    )
    peer_pack = _pack_to_dict(
        compile_graded_context(
            healthy_items[:2],
            budget_tokens=400,
            query="refund policy",
            graded_detail=True,
            cache_friendly_order=True,
        )
    )
    known_refs = frozenset(
        {
            "docs/policy.md:mem-auth@v2",
            "docs/policy.md:mem-refund-v2@v2",
            "docs/policy.md:mem-refund-v1@v1",
        }
    )
    topic_map = {
        "mem-auth": "auth.ttl",
        "mem-refund-v2": "refund.window",
        "mem-refund-v1": "refund.window",
        "mem-support-faq": "refund.window",
    }
    claim_map = {
        "mem-auth": "15m",
        "mem-refund-v2": "7d",
        "mem-refund-v1": "30d",
        "mem-support-faq": "14d",
    }

    return (
        C5Case(
            case_id="healthy_graded_zero_gap",
            pack=healthy_pack,
            required_facts=("15 minutes", "7 days"),
            expected_current_ids=("mem-auth", "mem-refund-v2"),
            stale_ids=("mem-refund-v1",),
            known_citation_refs=known_refs,
            peer_packs=(peer_pack,),
            topic_by_id=topic_map,
            claim_value_by_id=claim_map,
            conflict_flagged_ids=conflict_flagged,
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="c5-bench",
        description="Run the deterministic C5-Bench 5-dimensional context quality evaluator.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout.",
    )
    args = parser.parse_args(argv)
    report = evaluate_c5_suite(build_builtin_c5_suite())
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            f"C5-Bench: {report.passed_count}/{report.case_count} passed | "
            f"composite={report.composite:.4f} | "
            + " ".join(f"{dim}={report.averages[dim]:.4f}" for dim in C5_DIMENSIONS)
        )
    return 0 if report.passed_count == report.case_count else 1


if __name__ == "__main__":
    raise SystemExit(main())
