"""Dream v0: bounded, rule-only retrospection, dedup and conflict candidates."""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from memfw.conversations.worker import run_lock
from memfw.dream.model import Candidate
from memfw.dream.stage import DreamExistsError, stage


def _rows(path: Path) -> Iterable[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        value = json.loads(text)
        if not isinstance(value, list):
            raise ValueError("memory input must be a JSON list or JSONL")
        for row in value:
            if isinstance(row, dict):
                yield row
        return
    for line in text.splitlines():
        if line.strip():
            value = json.loads(line)
            if isinstance(value, dict):
                yield value


def retrieval_experience(
    rows: Iterable[Mapping[str, Any]], *, generated_at: str
) -> list[dict[str, Any]]:
    """Aggregate counts only; no query text or paths enter the experience records."""

    totals: Counter[str] = Counter()
    hits: dict[str, Counter[str]] = defaultdict(Counter)
    elapsed: dict[str, Counter[str]] = defaultdict(Counter)
    seen: Counter[str] = Counter()
    timeouts: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        kind = str(row.get("query_kind") or "unknown")[:64]
        source = str(row.get("found_source") or "")[:64]
        totals[kind] += 1
        if source:
            seen[source] += 1
            if row.get("status") not in {"timeout", "error"}:
                hits[kind][source] += 1
                try:
                    elapsed[kind][source] += max(0, int(row.get("elapsed_ms") or 0))
                except (TypeError, ValueError):
                    pass
        if row.get("status") == "timeout":
            timeouts[source or "unknown"][kind] += 1
    out = []
    for kind in sorted(totals):
        preferred = [
            {
                "source": source,
                "hits": count,
                "hit_rate": round(count / totals[kind], 4),
                "avg_elapsed_ms": round(elapsed[kind][source] / count, 1),
            }
            for source, count in sorted(hits[kind].items(), key=lambda item: (-item[1], item[0]))
        ]
        timeout_counts = {
            source: {
                "count": counts[kind],
                "rate": round(counts[kind] / max(1, seen[source]), 4),
            }
            for source, counts in sorted(timeouts.items())
            if counts[kind]
        }
        out.append(
            {
                "version": "retrieval-experience-v1",
                "query_kind": kind,
                "sample_count": totals[kind],
                "preferred_sources": preferred,
                "timeouts": timeout_counts,
                "generated_at": generated_at,
            }
        )
    return out


def _features(text: str) -> set[str]:
    ascii_words = set(re.findall(r"[a-z0-9_]+", text.casefold()))
    compact = "".join(re.findall(r"[一-鿿]", text))
    bigrams = {compact[index : index + 2] for index in range(max(0, len(compact) - 1))}
    return ascii_words | bigrams


def memory_candidates(rows: Iterable[Mapping[str, Any]]) -> list[Candidate]:
    documents = [row for row in rows if row.get("id") and row.get("text")]
    candidates: list[Candidate] = []
    for left_index, left in enumerate(documents):
        left_features = _features(str(left["text"]))
        for right in documents[left_index + 1 :]:
            right_features = _features(str(right["text"]))
            union = left_features | right_features
            similarity = len(left_features & right_features) / len(union) if union else 0.0
            if similarity >= 0.8:
                candidates.append(
                    Candidate(
                        operation="curate",
                        action="merge",
                        memory_ids=[str(left["id"]), str(right["id"])],
                        reason="near-duplicate-memory",
                        oid=str(left.get("topic") or ""),
                        changes={"similarity": round(similarity, 4), "merge_into": left["id"]},
                    )
                )
            statuses = {left.get("okf_status"), right.get("okf_status")}
            if (
                left.get("topic")
                and left.get("topic") == right.get("topic")
                and "stable" in statuses
                and "deprecated" in statuses
            ):
                candidates.append(
                    Candidate(
                        operation="curate",
                        action="mark-disputed",
                        memory_ids=[str(left["id"]), str(right["id"])],
                        reason="okf-status-conflict",
                        oid=str(left["topic"]),
                        changes={"statuses": sorted(str(status) for status in statuses)},
                    )
                )
    return candidates


def run_dream_v0(
    root: Path,
    *,
    retrieval_log: Path,
    memories: Path,
    dream_id: str = "dream-v0",
    max_seconds: float = 30.0,
    dry_run: bool = False,
    created_at: str = "2026-11-22T00:00:00Z",
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run manually with a dream-specific lock; never write authoritative memories."""

    started = monotonic()
    lock_path = root / "_candidates" / "dream" / "v0.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with run_lock(lock_path) as held:
        if not held:
            return {"status": "locked", "candidates": [], "staged": None}
        experience = retrieval_experience(_rows(retrieval_log), generated_at=created_at)
        candidates = [
            Candidate(
                operation="distill",
                action="distill",
                memory_ids=[],
                reason="retrieval-experience-v1",
                oid=str(row["query_kind"]),
                changes={"experience": row},
            )
            for row in experience
        ]
        time_exceeded = False
        for row in _rows(memories):
            if monotonic() - started >= max_seconds:
                time_exceeded = True
                break
            candidates.extend(memory_candidates([row]))
        # Pairwise pass is separate so a single memory row is never compared with itself.
        documents = list(_rows(memories))
        for index, left in enumerate(documents):
            if monotonic() - started >= max_seconds:
                time_exceeded = True
                break
            for right in documents[index + 1 :]:
                candidates.extend(memory_candidates([left, right]))
        report = {
            "kind": "dream-v0",
            "authority": False,
            "experience_count": len(experience),
            "candidate_count": len(candidates),
            "time_exceeded": time_exceeded,
        }
        staged = None
        if not dry_run:
            try:
                staged = str(stage(root, dream_id, candidates, report, created_at=created_at))
            except DreamExistsError:
                staged = "already_staged"
        return {
            "status": "ok",
            "dry_run": dry_run,
            "candidates": [candidate.as_dict() for candidate in candidates],
            "report": report,
            "staged": staged,
        }


__all__ = ["memory_candidates", "retrieval_experience", "run_dream_v0"]
