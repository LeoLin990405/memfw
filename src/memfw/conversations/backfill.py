"""Bounded conversation backfill tool; real application is always explicit."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adapter import SqliteStoreSource
from .backends import ModelBackend, prompt_version_of
from .policy import SharePolicy
from .store import SessionInfo, ts_key
from .worker import Budgets, ConversationWorker, WorkState, fingerprint


@dataclass(frozen=True)
class BackfillOptions:
    batch_size: int = 50
    max_batches: int = 1
    project: str = ""
    since: str = ""
    until: str = ""
    daily_usd: float = 1.0
    price_per_million: float = 0.45
    dry_run: bool = True


def _selection(source: SqliteStoreSource, options: BackfillOptions) -> list[SessionInfo]:
    rows = source.sessions(limit=100_000, offset=0)
    since = ts_key(options.since) if options.since else None
    until = ts_key(options.until) if options.until else None
    return [
        info
        for info in rows
        if (not options.project or info.project == options.project)
        and (since is None or (ts_key(info.updated_at) or "") >= since)
        and (until is None or (ts_key(info.updated_at) or "") < until)
    ]


def _estimate(
    source: SqliteStoreSource, sessions: list[SessionInfo], options: BackfillOptions
) -> dict[str, Any]:
    chars = turns = 0
    for info in sessions:
        records = source.turns(info.app, info.session_id, start=0, limit=100_000)
        turns += len(records)
        chars += sum(len(turn.text) for turn in records)
    tokens = (chars + 3) // 4
    usd = tokens * options.price_per_million / 1_000_000
    batches = (len(sessions) + options.batch_size - 1) // options.batch_size
    return {
        "session_count": len(sessions),
        "turn_count": turns,
        "char_count": chars,
        "estimated_tokens": tokens,
        "estimated_usd": round(usd, 6),
        "batches": batches,
        "daily_cap": options.daily_usd,
        "stopped": "daily_cap" if usd > options.daily_usd else "",
    }


def _selection_hash(sessions: list[SessionInfo], options: BackfillOptions) -> str:
    payload = [
        options.project,
        options.since,
        options.until,
        *[(info.app, info.session_id, fingerprint(info)) for info in sessions],
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _checkpoint(path: Path, selection_hash: str) -> dict[str, Any]:
    if not path.exists():
        return {"next_index": 0, "actual_tokens": 0, "estimated_usd": 0.0}
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("backfill checkpoint must be a JSON object")
    if data.get("selection_hash") != selection_hash:
        raise ValueError("backfill selection changed; refusing to resume the old checkpoint")
    return data


def _write_checkpoint(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def run_backfill(
    source: SqliteStoreSource,
    state: WorkState,
    *,
    backend: ModelBackend,
    checkpoint_path: Path,
    options: BackfillOptions,
) -> dict[str, Any]:
    """Estimate or explicitly process batches; dry-run has no side effects."""

    if options.batch_size < 1 or options.max_batches < 1:
        raise ValueError("batch_size and max_batches must be positive")
    sessions = _selection(source, options)
    estimate = _estimate(source, sessions, options)
    if options.dry_run:
        return {"dry_run": True, **estimate}
    selection_hash = _selection_hash(sessions, options)
    checkpoint = _checkpoint(checkpoint_path, selection_hash)
    next_index = max(0, int(checkpoint.get("next_index", 0)))
    actual_tokens = int(checkpoint.get("actual_tokens", 0))
    estimated_usd = float(checkpoint.get("estimated_usd", 0.0))
    stopped = ""
    batches_run = 0
    for batch_start in range(next_index, len(sessions), options.batch_size):
        if batches_run >= options.max_batches:
            stopped = "max_batches"
            break
        batch = sessions[batch_start : batch_start + options.batch_size]
        batch_estimate = _estimate(source, batch, options)
        if estimated_usd + batch_estimate["estimated_usd"] > options.daily_usd:
            stopped = "daily_cap"
            break
        with state.open() as connection:
            rows = []
            for info in batch:
                mark = fingerprint(info)
                job_id = hashlib.sha256(
                    f"backfill:{info.app}:{info.session_id}:{mark}".encode()
                ).hexdigest()
                rows.append(
                    (
                        job_id,
                        "session_summary",
                        info.app,
                        info.session_id,
                        mark,
                        0,
                        0,
                        "pending",
                        0,
                        "",
                        "",
                        "",
                        "",
                        prompt_version_of(backend),
                        info.updated_at,
                    )
                )
            connection.executemany(
                "INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows
            )
        report = ConversationWorker(
            source,
            state,
            backend=backend,
            policy=SharePolicy(enabled=True),
            budgets=Budgets(
                max_sessions=len(batch), max_tokens=200_000, max_seconds=600, max_scan=0
            ),
        ).run()
        actual_tokens += int(report.tokens)
        estimated_usd += batch_estimate["estimated_usd"]
        next_index = batch_start + len(batch)
        batches_run += 1
        _write_checkpoint(
            checkpoint_path,
            {
                "selection_hash": selection_hash,
                "next_index": next_index,
                "session_count": len(sessions),
                "actual_tokens": actual_tokens,
                "estimated_usd": round(estimated_usd, 6),
                "status": "running",
            },
        )
    if next_index >= len(sessions):
        stopped = "done"
    elif not stopped:
        stopped = "max_batches"
    result = {
        "dry_run": False,
        **estimate,
        "next_index": next_index,
        "actual_tokens": actual_tokens,
        "batches_run": batches_run,
        "stopped": stopped,
    }
    _write_checkpoint(
        checkpoint_path,
        {
            "selection_hash": selection_hash,
            "next_index": next_index,
            "session_count": len(sessions),
            "actual_tokens": actual_tokens,
            "estimated_usd": round(estimated_usd, 6),
            "status": stopped,
        },
    )
    return result


__all__ = ["BackfillOptions", "run_backfill"]
