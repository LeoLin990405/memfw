"""Dream v0: bounded, rule-only retrospection, MinHash+LSH dedup and conflict candidates."""

from __future__ import annotations

import fcntl
import json
import math
import os
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from memfw.dream.dedup_lsh import (
    LSH_THRESHOLD,
    MINHASH_NUM_PERM,
    SHINGLE_CHAR_N,
    dedup_lsh_candidates,
)
from memfw.dream.model import Candidate
from memfw.dream.stage import _DIR_FLAGS, DREAM_DIR, DreamExistsError, _child_dir, stage

_EXPERIENCE_BUDGET_INTERVAL = 64


@contextmanager
def dream_lock(root: Path, name: str = "v0.lock") -> Iterator[bool]:
    """Acquire a non-blocking dream lock under ``_candidates/dream/<name>``.

    Never follows symlinks and never shares or blocks ``cycle`` / worker locks.
    """

    Path(root).mkdir(parents=True, exist_ok=True)
    opened: list[int] = []
    lock_fd: int | None = None
    try:
        root_fd = os.open(Path(root), _DIR_FLAGS & ~getattr(os, "O_NOFOLLOW", 0))
        opened.append(root_fd)
        candidates_fd = _child_dir(root_fd, DREAM_DIR.parts[0], create=True)
        opened.append(candidates_fd)
        dream_fd = _child_dir(candidates_fd, DREAM_DIR.parts[1], create=True)
        opened.append(dream_fd)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        lock_fd = os.open(name, flags, 0o600, dir_fd=dream_fd)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        for descriptor in reversed(opened):
            os.close(descriptor)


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


def _non_negative_ms(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return max(0.0, value)


def retrieval_experience(
    rows: Iterable[Mapping[str, Any]],
    *,
    generated_at: str,
    started: float | None = None,
    max_seconds: float | None = None,
    monotonic: Callable[[], float] | None = None,
    budget_state: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate counts only; no query text or paths enter the experience records."""

    totals: Counter[str] = Counter()
    hits: dict[str, Counter[str]] = defaultdict(Counter)
    elapsed: dict[str, defaultdict[str, float]] = defaultdict(lambda: defaultdict(float))
    seen_by_kind: dict[str, Counter[str]] = defaultdict(Counter)
    timeouts: dict[str, Counter[str]] = defaultdict(Counter)
    for index, row in enumerate(rows):
        if (
            max_seconds is not None
            and started is not None
            and monotonic is not None
            and index > 0
            and index % _EXPERIENCE_BUDGET_INTERVAL == 0
            and monotonic() - started >= max_seconds
        ):
            if budget_state is not None:
                budget_state["time_exceeded"] = True
            break
        raw_kind = row.get("query_kind")
        kind = str(raw_kind if isinstance(raw_kind, str) and raw_kind else "unknown")[:64]
        raw_source = row.get("found_source")
        source = str(raw_source if isinstance(raw_source, str) else "")[:64]
        status = row.get("status")
        totals[kind] += 1
        if source:
            seen_by_kind[kind][source] += 1
            if status not in {"timeout", "error"}:
                hits[kind][source] += 1
                ms = _non_negative_ms(row.get("elapsed_ms"))
                if ms is not None:
                    elapsed[kind][source] += ms
        if status == "timeout":
            timeout_source = source or "unknown"
            if not source:
                seen_by_kind[kind][timeout_source] += 1
            timeouts[timeout_source][kind] += 1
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
                "rate": round(counts[kind] / max(1, seen_by_kind[kind][source]), 4),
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


def okf_conflict_candidates(
    rows: Iterable[Mapping[str, Any]],
    *,
    started: float | None = None,
    max_seconds: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[list[Candidate], bool]:
    """Detect deterministic ``stable`` vs ``deprecated`` OKF status conflicts per topic."""

    documents = [row for row in rows if row.get("id") and row.get("text")]
    candidates: list[Candidate] = []
    time_exceeded = False
    for left_index, left in enumerate(documents):
        if max_seconds is not None and started is not None and monotonic() - started >= max_seconds:
            time_exceeded = True
            break
        topic = left.get("topic")
        if not topic:
            continue
        for right in documents[left_index + 1 :]:
            if (
                max_seconds is not None
                and started is not None
                and monotonic() - started >= max_seconds
            ):
                time_exceeded = True
                break
            if topic != right.get("topic"):
                continue
            statuses = {left.get("okf_status"), right.get("okf_status")}
            if "stable" in statuses and "deprecated" in statuses:
                candidates.append(
                    Candidate(
                        operation="curate",
                        action="mark-disputed",
                        memory_ids=[str(left["id"]), str(right["id"])],
                        reason="okf-status-conflict",
                        oid=str(topic),
                        changes={"statuses": sorted(str(status) for status in statuses)},
                    )
                )
        if time_exceeded:
            break
    return candidates, time_exceeded


def memory_candidates(
    rows: Iterable[Mapping[str, Any]],
    *,
    threshold: float = LSH_THRESHOLD,
    num_perm: int = MINHASH_NUM_PERM,
    shingle_n: int = SHINGLE_CHAR_N,
) -> list[Candidate]:
    """Build proposal-only MinHash+LSH dedup and OKF conflict candidates."""

    documents = [row for row in rows if row.get("id") and row.get("text")]
    dedup_candidates, _report = dedup_lsh_candidates(
        documents,
        threshold=threshold,
        num_perm=num_perm,
        shingle_n=shingle_n,
    )
    conflict_candidates, _exceeded = okf_conflict_candidates(documents)
    return dedup_candidates + conflict_candidates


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
    dedup_threshold: float = LSH_THRESHOLD,
    dedup_num_perm: int = MINHASH_NUM_PERM,
    dedup_shingle_n: int = SHINGLE_CHAR_N,
) -> dict[str, Any]:
    """Run manually with a dream-specific lock; never write authoritative memories."""

    started = monotonic()
    with dream_lock(root, "v0.lock") as held:
        if not held:
            return {"status": "locked", "candidates": [], "staged": None}
        exp_budget: dict[str, bool] = {"time_exceeded": False}
        experience = retrieval_experience(
            _rows(retrieval_log),
            generated_at=created_at,
            started=started,
            max_seconds=max_seconds,
            monotonic=monotonic,
            budget_state=exp_budget,
        )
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
        time_exceeded = bool(exp_budget["time_exceeded"])
        documents: list[dict[str, Any]] = []
        if not time_exceeded:
            for row in _rows(memories):
                if monotonic() - started >= max_seconds:
                    time_exceeded = True
                    break
                if row.get("id") and row.get("text"):
                    documents.append(row)
        dedup_candidates, dedup_report = dedup_lsh_candidates(
            documents,
            threshold=dedup_threshold,
            num_perm=dedup_num_perm,
            shingle_n=dedup_shingle_n,
            started=started,
            max_seconds=max_seconds,
            monotonic=monotonic,
        )
        time_exceeded = bool(time_exceeded or dedup_report["time_exceeded"])
        candidates.extend(dedup_candidates)
        if not time_exceeded:
            conflict_candidates, conflict_exceeded = okf_conflict_candidates(
                documents,
                started=started,
                max_seconds=max_seconds,
                monotonic=monotonic,
            )
            time_exceeded = time_exceeded or conflict_exceeded
            candidates.extend(conflict_candidates)
        report = {
            "kind": "dream-v0",
            "authority": False,
            "experience_count": len(experience),
            "candidate_count": len(candidates),
            "time_exceeded": time_exceeded,
            "dedup": dedup_report,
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


__all__ = [
    "dream_lock",
    "memory_candidates",
    "okf_conflict_candidates",
    "retrieval_experience",
    "run_dream_v0",
]
