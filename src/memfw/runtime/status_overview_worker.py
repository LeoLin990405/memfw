"""Read conversation worker health and recorded usage for the status overview."""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..conversations.backends import expect_backend
from ..conversations.service import read_config
from ..conversations.store import ConversationError
from ..conversations.worker import WorkState, _parse_ts, _status_run_report, state_path
from ..core.errors import MemfwError
from ..core.status_sqlite import StatusDatabaseUnavailable


def collect_conversations(root: Path) -> dict[str, Any]:
    try:
        config, vault = read_config(root)
        expected = expect_backend(config)
        section = config.get("conversations") or {}
        spec = section.get("backend") or "extractive"
        if not isinstance(spec, str):
            raise ConversationError("conversations.backend must be a string")
        result = WorkState(state_path(config, vault=vault)).status(
            overview=True,
            expected_backend=expected,
            backend_spec=spec,
        )
    except StatusDatabaseUnavailable:
        return {"state": "degraded", "reasons": ["source_unavailable"]}
    except (ConversationError, MemfwError, OSError, sqlite3.Error, TypeError, ValueError):
        return {"state": "error", "reasons": ["collection_failed"]}

    if result["state"] == "absent":
        result["reasons"] = []
        return result

    reasons = []
    if result.pop("backend_not_in_use"):
        reasons.append("backend_not_in_use")
    if result["recent_runs"]["degraded_or_refused"]:
        reasons.append("worker_degraded")
    if result.get("worker_starved"):
        reasons.append("worker_starved")
    return {**result, "state": "degraded" if reasons else "ok", "reasons": reasons}


def collect_cost(root: Path) -> dict[str, Any]:
    """Sum observed usage by UTC run start date and the last seven days.

    The worker persists ``RunReport.tokens`` as a combined token count. It can
    include estimates when backend usage was unavailable. Only an explicit
    ``cost_usd`` in a run report counts as a comparable monetary amount.
    """
    now = datetime.now(UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)
    today, week = _UsageTotal(), _UsageTotal()
    try:
        config, vault = read_config(root)
        work = WorkState(state_path(config, vault=vault))
        with work.open_readonly(overview=True) as connection:
            if connection is not None:
                for row in connection.execute(
                    "SELECT started_at, report FROM runs"
                    " WHERE julianday(started_at) >= julianday(?)",
                    (week_start.isoformat(),),
                ):
                    stamp = _parse_ts(row["started_at"])
                    if stamp is None or not week_start <= stamp <= now:
                        continue
                    report = _status_run_report(row["report"], strict=True)
                    week.add(report)
                    if stamp >= midnight:
                        today.add(report)
    except StatusDatabaseUnavailable:
        return {"state": "degraded", "reasons": ["source_unavailable"]}
    except (ConversationError, MemfwError, OSError, sqlite3.Error, TypeError, ValueError):
        return {"state": "error", "reasons": ["collection_failed"]}

    week_totals = week.as_dict()
    recorded = any(value is not None for value in week_totals.values())
    return {
        "state": "ok" if recorded else "unknown",
        "reasons": [] if recorded else ["usage_unrecorded"],
        "utc_day": today.as_dict(),
        "last_7_days": week_totals,
    }


class _UsageTotal:
    def __init__(self) -> None:
        self.tokens: int | None = None
        self.cost_usd: Decimal | None = None

    def add(self, report: dict[str, Any]) -> None:
        tokens = report.get("tokens")
        if type(tokens) is int and tokens >= 0:
            self.tokens = (self.tokens or 0) + tokens
        cost = report.get("cost_usd")
        if type(cost) in (int, float):
            amount = Decimal(str(cost))
            if amount.is_finite() and amount >= 0:
                self.cost_usd = (self.cost_usd or Decimal(0)) + amount

    def as_dict(self) -> dict[str, int | float | None]:
        cost = float(self.cost_usd) if self.cost_usd is not None else None
        if cost is not None and not math.isfinite(cost):
            cost = None
        return {"tokens": self.tokens, "cost_usd": cost}
