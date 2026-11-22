"""Bounded conversation backfill tool; real application is always explicit."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .backends import ModelBackend, prompt_version_of
from .policy import SharePolicy
from .store import ConversationError, ConversationSource, SessionInfo, Turn, ts_key
from .worker import LOCK_NAME, Budgets, ConversationWorker, RunReport, WorkState, fingerprint

_SESSION_PAGE_SIZE = 500
_TURN_PAGE_SIZE = 500
_TIME_CHARS = "0123456789-:TZ.+ "
_JOB_COLUMNS = (
    "job_id, kind, app, session_id, fingerprint, chunk_start, chunk_end, status,"
    " attempts, error, created_at, updated_at, tried_run, prompt_version, session_ts"
)
_SUMMARY_COLUMNS = (
    "app, session_id, chunk_start, chunk_end, prompt_version, model, summary,"
    " intent, outcome, created_at, tokens_in, tokens_out, tags"
)
_RUN_COLUMNS = "run_id, started_at, finished_at, status, report"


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


def _parse_bound(value: str, name: str) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if len(text) > 40 or any(char not in _TIME_CHARS for char in text):
        raise ConversationError(f"{name} must be an ISO-8601 timestamp or date")
    return ts_key(text)


def _excluded_apps(policy: SharePolicy | None) -> tuple[str, ...]:
    if policy is None:
        return ()
    return tuple(
        sorted(
            set(policy.hidden())
            | {app for app, rule in policy.apps.items() if not rule.process}
        )
    )


def _selection(
    source: ConversationSource,
    options: BackfillOptions,
    *,
    policy: SharePolicy | None = None,
) -> list[SessionInfo]:
    since = _parse_bound(options.since, "since")
    until = _parse_bound(options.until, "until")
    exclude = _excluded_apps(policy)
    rows: list[SessionInfo] = []
    offset = 0
    while True:
        page = source.sessions(
            exclude=exclude,
            since=options.since or None,
            limit=_SESSION_PAGE_SIZE,
            offset=offset,
        )
        if not page:
            break
        rows.extend(page)
        if len(page) < _SESSION_PAGE_SIZE:
            break
        offset += len(page)
    selected: list[SessionInfo] = []
    for info in rows:
        if policy is not None and not policy.processable(info.app):
            continue
        if options.project and info.project != options.project:
            continue
        updated = ts_key(info.updated_at)
        if since is not None and (not updated or updated < since):
            continue
        if until is not None and (not updated or updated >= until):
            continue
        selected.append(info)
    return selected


def _estimate_counts(
    source: ConversationSource, sessions: Sequence[SessionInfo]
) -> tuple[int, int, int]:
    chars = turns = 0
    for info in sessions:
        turn_offset = 0
        while True:
            records = source.turns(
                info.app, info.session_id, start=turn_offset, limit=_TURN_PAGE_SIZE
            )
            if not records:
                break
            turns += len(records)
            chars += sum(len(turn.text) for turn in records)
            if len(records) < _TURN_PAGE_SIZE:
                break
            turn_offset += len(records)
    tokens = (chars + 3) // 4
    return turns, chars, tokens


def _estimate(
    source: ConversationSource, sessions: Sequence[SessionInfo], options: BackfillOptions
) -> dict[str, Any]:
    turns, chars, tokens = _estimate_counts(source, sessions)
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


def _selection_hash(
    sessions: list[SessionInfo], options: BackfillOptions, policy: SharePolicy | None = None
) -> str:
    excluded = list(_excluded_apps(policy))
    payload = [
        options.project,
        options.since,
        options.until,
        excluded,
        *[(info.app, info.session_id, fingerprint(info)) for info in sessions],
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _checkpoint(path: Path, selection_hash: str, *, today_utc: str) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("backfill checkpoint must not be a symlink")
    if not path.exists():
        return {
            "next_index": 0,
            "actual_tokens": 0,
            "estimated_tokens": 0,
            "estimated_usd": 0.0,
            "daily_date": today_utc,
            "daily_estimated_usd": 0.0,
        }
    data: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("backfill checkpoint must be a JSON object")
    if data.get("selection_hash") != selection_hash:
        raise ValueError("backfill selection changed; refusing to resume the old checkpoint")
    daily_date = str(data.get("daily_date") or "")
    daily_estimated_usd = (
        float(data.get("daily_estimated_usd", 0.0)) if daily_date == today_utc else 0.0
    )
    return {
        **data,
        "next_index": max(0, int(data.get("next_index", 0))),
        "actual_tokens": max(0, int(data.get("actual_tokens", 0))),
        "estimated_tokens": max(0, int(data.get("estimated_tokens", 0))),
        "estimated_usd": max(0.0, float(data.get("estimated_usd", 0.0))),
        "daily_date": today_utc,
        "daily_estimated_usd": max(0.0, daily_estimated_usd),
    }


def _write_checkpoint(path: Path, data: dict[str, Any]) -> None:
    if path.is_symlink():
        raise ValueError("backfill checkpoint must not be a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


class _BatchSource:
    """Restricts a ConversationSource view strictly to one backfill batch."""

    def __init__(self, inner: ConversationSource, batch: Sequence[SessionInfo]) -> None:
        self._inner = inner
        self._batch = list(batch)
        self._by_key = {(info.app, info.session_id): info for info in batch}

    def available(self) -> bool:
        return self._inner.available() if hasattr(self._inner, "available") else True

    def sessions(
        self,
        *,
        apps: Sequence[str] | None = None,
        exclude: Sequence[str] = (),
        since: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SessionInfo]:
        since_key = ts_key(since) if since else None
        excluded = set(exclude)
        allowed = set(apps) if apps is not None else None
        filtered = [
            info
            for info in self._batch
            if info.app not in excluded
            and (allowed is None or info.app in allowed)
            and (since_key is None or (ts_key(info.updated_at) or "") >= since_key)
        ]
        return filtered[max(0, offset) : max(0, offset) + max(0, limit)]

    def session(self, app: str, session_id: str) -> SessionInfo | None:
        if (app, session_id) not in self._by_key:
            return None
        return self._inner.session(app, session_id)

    def find_session(
        self, session_id: str, apps: Sequence[str] | None, exclude: Sequence[str] = ()
    ) -> list[SessionInfo]:
        excluded = set(exclude)
        allowed = set(apps) if apps is not None else None
        return [
            info
            for info in self._batch
            if info.session_id == session_id
            and info.app not in excluded
            and (allowed is None or info.app in allowed)
        ]

    def turns(self, app: str, session_id: str, *, start: int = 0, limit: int = 200) -> list[Turn]:
        if (app, session_id) not in self._by_key:
            return []
        return self._inner.turns(app, session_id, start=start, limit=limit)

    def search(
        self,
        query: str,
        *,
        apps: Sequence[str] | None = None,
        exclude: Sequence[str] = (),
        since: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[Turn]:
        return []


def _job_id(info: SessionInfo, version: str) -> str:
    mark = fingerprint(info)
    return hashlib.sha256(
        f"backfill:{info.app}:{info.session_id}:{mark}:{version}".encode()
    ).hexdigest()


def _run_batch(
    source: ConversationSource,
    state: WorkState,
    batch: list[SessionInfo],
    *,
    backend: ModelBackend,
    policy: SharePolicy,
    now_fn: Callable[[], datetime],
) -> tuple[RunReport, int, list[SessionInfo]]:
    version = prompt_version_of(backend)
    base_time = now_fn()
    batch_jobs = [(info, _job_id(info, version)) for info in batch]
    job_ids = [job_id for _info, job_id in batch_jobs]
    already_done_ids: set[str] = set()
    existing_jobs: list[tuple[Any, ...]] = []
    existing_summaries: list[tuple[Any, ...]] = []
    if state.path.exists():
        with state.open() as src:
            marks = ",".join("?" * len(job_ids))
            rows = src.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE job_id IN ({marks}) AND status = 'done'",
                job_ids,
            ).fetchall()
            existing_jobs = [tuple(row) for row in rows]
            already_done_ids = {str(row["job_id"]) for row in rows}
            session_filters = " OR ".join("(app = ? AND session_id = ?)" for _ in batch)
            session_params = [value for info in batch for value in (info.app, info.session_id)]
            summary_rows = src.execute(
                f"SELECT {_SUMMARY_COLUMNS} FROM summaries WHERE {session_filters}",
                session_params,
            ).fetchall()
            existing_summaries = [tuple(row) for row in summary_rows]

    with tempfile.TemporaryDirectory() as tmpdir:
        batch_state = WorkState(Path(tmpdir) / "batch-work.sqlite")
        with batch_state.open() as dst:
            if existing_jobs:
                dst.executemany(
                    f"INSERT OR IGNORE INTO jobs ({_JOB_COLUMNS})"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    existing_jobs,
                )
            if existing_summaries:
                dst.executemany(
                    f"INSERT OR IGNORE INTO summaries ({_SUMMARY_COLUMNS})"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    existing_summaries,
                )
            pending_rows = [
                (
                    job_id,
                    "session_summary",
                    info.app,
                    info.session_id,
                    fingerprint(info),
                    -1,
                    info.last_offset,
                    "pending",
                    0,
                    "",
                    (base_time + timedelta(microseconds=idx)).isoformat(),
                    (base_time + timedelta(microseconds=idx)).isoformat(),
                    "",
                    version,
                    ts_key(info.updated_at) or "",
                )
                for idx, (info, job_id) in enumerate(batch_jobs)
            ]
            dst.executemany(
                f"INSERT OR IGNORE INTO jobs ({_JOB_COLUMNS})"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                pending_rows,
            )

        report = ConversationWorker(
            _BatchSource(source, batch),
            batch_state,
            backend=backend,
            policy=policy,
            budgets=Budgets(
                max_sessions=len(batch), max_tokens=200_000, max_seconds=600, max_scan=0
            ),
            lock_path=state.path.with_name(LOCK_NAME),
            now=now_fn,
        ).run()

        if report.status == "locked":
            return report, 0, []

        ran_in_db = False
        statuses: dict[str, str] = {}
        final_jobs: list[tuple[Any, ...]] = []
        final_summaries: list[tuple[Any, ...]] = []
        final_runs: list[tuple[Any, ...]] = []
        with batch_state.open() as bconn:
            ran_in_db = (
                bool(report.run_id)
                and bconn.execute(
                    "SELECT 1 FROM runs WHERE run_id = ?", (report.run_id,)
                ).fetchone()
                is not None
            )
            job_rows = bconn.execute(f"SELECT {_JOB_COLUMNS} FROM jobs").fetchall()
            final_jobs = [tuple(row) for row in job_rows]
            statuses = {str(row["job_id"]): str(row["status"]) for row in job_rows}
            final_summaries = [
                tuple(row) for row in bconn.execute(f"SELECT {_SUMMARY_COLUMNS} FROM summaries")
            ]
            final_runs = [tuple(row) for row in bconn.execute(f"SELECT {_RUN_COLUMNS} FROM runs")]

        with state.open() as sconn:
            if final_jobs:
                sconn.executemany(
                    f"INSERT OR REPLACE INTO jobs ({_JOB_COLUMNS})"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    final_jobs,
                )
            if final_summaries:
                sconn.executemany(
                    f"INSERT OR REPLACE INTO summaries ({_SUMMARY_COLUMNS})"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    final_summaries,
                )
            if final_runs:
                sconn.executemany(
                    f"INSERT OR IGNORE INTO runs ({_RUN_COLUMNS}) VALUES (?,?,?,?,?)",
                    final_runs,
                )

    if ran_in_db:
        contiguous_done = 0
        for _info, job_id in batch_jobs:
            if statuses.get(job_id) == "done":
                contiguous_done += 1
            else:
                break
    elif report.stopped or report.status in ("locked", "degraded") or report.errors:
        contiguous_done = 0
    else:
        contiguous_done = min(len(batch), max(0, int(report.sessions_summarised)))

    newly_done = [
        info
        for info, job_id in batch_jobs[:contiguous_done]
        if job_id not in already_done_ids
    ]
    return report, contiguous_done, newly_done


def run_backfill(
    source: ConversationSource,
    state: WorkState | None = None,
    *,
    backend: ModelBackend | None = None,
    checkpoint_path: Path | None = None,
    options: BackfillOptions | None = None,
    policy: SharePolicy | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Estimate or explicitly process batches; dry-run has no side effects."""

    opts = options or BackfillOptions()
    if opts.batch_size < 1 or opts.max_batches < 1:
        raise ValueError("batch_size and max_batches must be positive")
    if opts.daily_usd < 0 or opts.price_per_million < 0:
        raise ValueError("daily_usd and price_per_million must be non-negative")
    if hasattr(source, "available") and not source.available():
        raise ConversationError("conversation store is unavailable")

    active_policy = policy if policy is not None else SharePolicy()
    sessions = _selection(source, opts, policy=active_policy)
    estimate = _estimate(source, sessions, opts)
    if opts.dry_run:
        return {"dry_run": True, **estimate}

    if state is None or backend is None or checkpoint_path is None:
        raise ValueError("state, backend, and checkpoint_path are required when dry_run=False")

    now_fn = now or (lambda: datetime.now(UTC))
    today_utc = now_fn().astimezone(UTC).date().isoformat()
    selection_hash = _selection_hash(sessions, opts, active_policy)
    checkpoint = _checkpoint(checkpoint_path, selection_hash, today_utc=today_utc)
    next_index = int(checkpoint["next_index"])
    actual_tokens = int(checkpoint["actual_tokens"])
    estimated_tokens = int(checkpoint["estimated_tokens"])
    estimated_usd = float(checkpoint["estimated_usd"])
    daily_estimated_usd = float(checkpoint["daily_estimated_usd"])

    def checkpoint_payload(status: str) -> dict[str, Any]:
        return {
            "selection_hash": selection_hash,
            "next_index": next_index,
            "session_count": len(sessions),
            "estimated_tokens": estimated_tokens,
            "estimated_usd": round(estimated_usd, 6),
            "daily_date": today_utc,
            "daily_estimated_usd": round(daily_estimated_usd, 8),
            "actual_tokens": actual_tokens,
            "status": status,
        }

    stopped = ""
    batches_run = 0
    for batch_start in range(next_index, len(sessions), opts.batch_size):
        if batches_run >= opts.max_batches:
            stopped = "max_batches"
            break
        batch = sessions[batch_start : batch_start + opts.batch_size]
        _turns, _chars, batch_tokens = _estimate_counts(source, batch)
        batch_usd = batch_tokens * opts.price_per_million / 1_000_000
        if daily_estimated_usd + batch_usd > opts.daily_usd:
            stopped = "daily_cap"
            break
        report, contiguous_done, newly_done = _run_batch(
            source,
            state,
            batch,
            backend=backend,
            policy=active_policy,
            now_fn=now_fn,
        )
        actual_tokens += int(report.tokens)
        if contiguous_done > 0:
            if newly_done:
                _nt, _nc, done_tokens = _estimate_counts(source, newly_done)
                done_usd = done_tokens * opts.price_per_million / 1_000_000
                estimated_tokens += done_tokens
                estimated_usd += done_usd
                daily_estimated_usd += done_usd
            next_index = batch_start + contiguous_done

        worker_stopped = (
            bool(report.stopped)
            or report.status in ("locked", "degraded")
            or contiguous_done < len(batch)
        )
        if worker_stopped:
            if report.stopped:
                stopped = report.stopped
            elif report.status in ("locked", "degraded"):
                stopped = report.status
            else:
                stopped = "worker_error"
            break
        batches_run += 1
        _write_checkpoint(checkpoint_path, checkpoint_payload("running"))

    if not stopped and next_index >= len(sessions):
        stopped = "done"
    elif not stopped:
        stopped = "max_batches"

    result = {
        "dry_run": False,
        **estimate,
        "next_index": next_index,
        "actual_tokens": actual_tokens,
        "batches_run": batches_run,
        "daily_date": today_utc,
        "daily_estimated_usd": round(daily_estimated_usd, 8),
        "stopped": stopped,
    }
    _write_checkpoint(checkpoint_path, checkpoint_payload(stopped))
    return result


__all__ = ["BackfillOptions", "run_backfill"]
