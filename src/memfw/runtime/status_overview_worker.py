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
from ..conversations.worker import (
    WorkState,
    _overview_backend_id,
    _parse_ts,
    _status_run_report,
    state_path,
)
from ..core.errors import MemfwError
from ..core.status_sqlite import StatusDatabaseUnavailable


def collect_conversations(
    root: Path, *, runs: int = 20, now: datetime | None = None,
) -> dict[str, Any]:
    try:
        config, vault = read_config(root)
        expected = expect_backend(config)
        section = config.get("conversations") or {}
        spec = section.get("backend") or "extractive"
        if not isinstance(spec, str):
            raise ConversationError("conversations.backend must be a string")
        result = WorkState(state_path(config, vault=vault)).status(
            now=now,
            runs=runs,
            overview=True,
            expected_backend=expected,
            backend_spec=spec,
        )
    except StatusDatabaseUnavailable:
        return {"state": "degraded", "reasons": ["unreadable"]}
    except OSError:
        return {"state": "error", "reasons": ["unreadable"]}
    except (ConversationError, MemfwError, sqlite3.Error, TypeError, ValueError):
        return {"state": "error", "reasons": ["corrupt"]}

    if result["state"] == "absent":
        if expected is not None:
            return {**result, "state": "degraded", "reasons": ["backend_not_in_use"]}
        return {**result, "reasons": []}

    if result.pop("backend_not_in_use"):
        return {**result, "state": "degraded", "reasons": ["backend_not_in_use"]}
    return {**result, "state": "ok", "reasons": ["no_runs"] if result["last_run"] is None else []}


def collect_cost(root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Sum recorded backend usage by UTC run start date and the last seven days."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)
    today, week = _UsageTotal(), _UsageTotal()
    backends: dict[str, tuple[_UsageTotal, _UsageTotal]] = {}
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
                    usage = report.get("backend_usage")
                    if not isinstance(usage, dict):
                        continue
                    backend = _overview_backend_id(report.get("backend")) or "other"
                    if backend not in backends:
                        backends[backend] = _UsageTotal(), _UsageTotal()
                    backend_today, backend_week = backends[backend]
                    week.add(usage)
                    backend_week.add(usage)
                    if stamp >= midnight:
                        today.add(usage)
                        backend_today.add(usage)
    except StatusDatabaseUnavailable:
        return {"state": "degraded", "reasons": ["unreadable"]}
    except OSError:
        return {"state": "error", "reasons": ["unreadable"]}
    except (ConversationError, MemfwError, sqlite3.Error, TypeError, ValueError):
        return {"state": "error", "reasons": ["corrupt"]}

    week_totals = week.as_dict()
    recorded = any(value is not None for value in week_totals.values())
    return {
        "state": "ok" if recorded else "unknown",
        "reasons": [],
        "utc_day": today.as_dict(),
        "last_7_days": week_totals,
        "by_backend": {
            backend: {"today": totals[0].split(), "last_7d": totals[1].split()}
            for backend, totals in sorted(backends.items())
            if any(value is not None for value in totals[1].split().values())
        },
    }


class _UsageTotal:
    def __init__(self) -> None:
        self.tokens: dict[str, int] = {}
        self.cost_usd: Decimal | None = None

    def add(self, usage: dict[str, Any]) -> None:
        for key in ("tokens_in", "tokens_out"):
            tokens = usage.get(key)
            if type(tokens) is int and tokens >= 0:
                self.tokens[key] = self.tokens.get(key, 0) + tokens
        cost = usage.get("cost_usd")
        if type(cost) in (int, float):
            amount = Decimal(str(cost))
            if amount.is_finite() and amount >= 0:
                self.cost_usd = (self.cost_usd or Decimal(0)) + amount

    def split(self) -> dict[str, int | float | None]:
        cost = float(self.cost_usd) if self.cost_usd is not None else None
        if cost is not None and not math.isfinite(cost):
            cost = None
        return {
            "tokens_in": self.tokens.get("tokens_in"),
            "tokens_out": self.tokens.get("tokens_out"),
            "cost_usd": cost,
        }

    def as_dict(self) -> dict[str, int | float | None]:
        return {
            "tokens": sum(self.tokens.values()) if self.tokens else None,
            "cost_usd": self.split()["cost_usd"],
        }
