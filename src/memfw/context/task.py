"""The optional ``task`` context slot (ADR-engine-02): read-only ``memfw-task-view/1``.

Reads a task-ledger export JSON file; never writes it and never infers tasks
from memories, recall hits, or conversations. Privacy fails closed to
``local-private`` and is checked against the caller's clearance before any file
access. Error messages and logs never include file paths.
"""

from __future__ import annotations

import errno
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from memfw.ports.context import (
    DEFAULT_TASK_MAX_ITEMS,
    ITEM_LABEL_CHARS,
    ITEM_TEXT_CHARS,
    MAX_METERING_SLOT_IDS,
    ContextItem,
    ContextSlot,
    SlotRequest,
)
from memfw.ports.privacy import LEGACY_PRIVACY_FALLBACK, PRIVACY_LEVELS, REMOTE_CLEARANCE, admits

from .slots import (
    DEGRADED_ERROR,
    TASK_SLOT,
    SlotDegraded,
    SlotUnavailable,
    cut_items,
    truncate_attr_str,
)

TASK_VIEW_SCHEMA: Final[str] = "memfw-task-view/1"
TASK_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
TASK_STATUSES: Final[frozenset[str]] = frozenset({"open", "in_progress", "blocked", "done"})


def _parse_iso(value: object, *, require_tz: bool = False) -> datetime | None:
    if type(value) is not str or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        if require_tz:
            return None
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_task_view(raw_text: str) -> list[tuple[datetime, str, str, str, str, str, str | None]]:
    """Parse and validate a ``memfw-task-view/1`` payload."""

    try:
        data = json.loads(raw_text)
    except ValueError:
        raise SlotDegraded(DEGRADED_ERROR, "invalid task view") from None
    if not isinstance(data, dict) or data.get("schema") != TASK_VIEW_SCHEMA:
        raise SlotDegraded(DEGRADED_ERROR, "invalid task view schema")
    if _parse_iso(data.get("generated_at"), require_tz=True) is None:
        raise SlotDegraded(DEGRADED_ERROR, "invalid task view generated_at")
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        raise SlotDegraded(DEGRADED_ERROR, "invalid task view tasks")

    parsed_rows: list[tuple[datetime, str, str, str, str, str, str | None]] = []
    for entry in raw_tasks:
        if not isinstance(entry, dict):
            raise SlotDegraded(DEGRADED_ERROR, "invalid task entry")
        task_id = entry.get("id")
        title = entry.get("title")
        status = entry.get("status")
        next_step = entry.get("next_step")
        updated_at = entry.get("updated_at")
        branch: Any = entry.get("branch")
        if type(task_id) is not str or not TASK_ID_RE.fullmatch(task_id):
            raise SlotDegraded(DEGRADED_ERROR, "invalid task id")
        if type(title) is not str:
            raise SlotDegraded(DEGRADED_ERROR, "invalid task title")
        if type(status) is not str or status not in TASK_STATUSES:
            raise SlotDegraded(DEGRADED_ERROR, "invalid task status")
        if type(next_step) is not str:
            raise SlotDegraded(DEGRADED_ERROR, "invalid task next_step")
        updated_dt = _parse_iso(updated_at, require_tz=False)
        if updated_dt is None or type(updated_at) is not str:
            raise SlotDegraded(DEGRADED_ERROR, "invalid task updated_at")
        if branch is not None and type(branch) is not str:
            raise SlotDegraded(DEGRADED_ERROR, "invalid task branch")
        if status == "done":
            continue
        parsed_rows.append((updated_dt, task_id, title, status, next_step, updated_at, branch))
    return parsed_rows


def resolve_task_view_path(view_file: Path | str, base_dir: Path | None = None) -> Path:
    """Resolve ``view_file`` lazily; callers catch ``(RuntimeError, OSError, ValueError)``."""

    try:
        raw_str = os.fspath(view_file)
    except TypeError:
        raise ValueError("invalid task view path") from None
    if not isinstance(raw_str, str) or "\x00" in raw_str:
        raise ValueError("invalid task view path")
    raw = Path(raw_str).expanduser()
    if not raw.is_absolute() and base_dir is not None:
        return base_dir / raw
    return raw


@dataclass(frozen=True, slots=True)
class TaskSlotProvider:
    """The optional ``task`` slot provider (``ContextSlotProvider``)."""

    view_file: Path | str
    max_items: int = DEFAULT_TASK_MAX_ITEMS
    privacy: str = LEGACY_PRIVACY_FALLBACK
    clearance: frozenset[str] = REMOTE_CLEARANCE
    name: str = TASK_SLOT
    base_dir: Path | None = None
    max_items_cap: int | None = MAX_METERING_SLOT_IDS

    def build(self, request: SlotRequest) -> ContextSlot:
        privacy = (
            self.privacy.strip().lower()
            if type(self.privacy) is str and self.privacy.strip().lower() in PRIVACY_LEVELS
            else LEGACY_PRIVACY_FALLBACK
        )
        if not admits(self.clearance, privacy):
            return ContextSlot(name=self.name, entries=(), used_tokens_est=0)
        try:
            resolved = resolve_task_view_path(self.view_file, self.base_dir)
        except (RuntimeError, OSError, ValueError):
            raise SlotUnavailable("task view unavailable") from None
        try:
            if resolved.is_dir():
                raise SlotUnavailable("task view unavailable")
            raw_text = resolved.read_text(encoding="utf-8")
        except SlotUnavailable:
            raise
        except UnicodeDecodeError:
            raise SlotDegraded(DEGRADED_ERROR, "task view unreadable") from None
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError, ValueError):
            raise SlotUnavailable("task view unavailable") from None
        except OSError as exc:
            if exc.errno in {errno.ENAMETOOLONG, errno.ELOOP, errno.EINVAL}:
                raise SlotUnavailable("task view unavailable") from None
            raise SlotDegraded(DEGRADED_ERROR, "task view unreadable") from None

        rows = _parse_task_view(raw_text)
        # Sort newest first (updated_at descending), tie-break by id ascending.
        rows.sort(key=lambda row: row[1])
        rows.sort(key=lambda row: row[0], reverse=True)

        limit = (
            self.max_items
            if type(self.max_items) is int and self.max_items >= 1
            else DEFAULT_TASK_MAX_ITEMS
        )
        items: list[ContextItem] = []
        seen: set[str] = set()
        for _updated_dt, task_id, title, status, next_step, updated_at, branch in rows:
            item_id = f"task:{task_id}"
            if item_id in seen:
                continue
            seen.add(item_id)
            items.append(
                ContextItem.build(
                    "task",
                    item_id,
                    label=title[:ITEM_LABEL_CHARS],
                    text=next_step[:ITEM_TEXT_CHARS],
                    count=None,
                    refs=(),
                    attrs={
                        "status": truncate_attr_str(status),
                        "updated_at": truncate_attr_str(updated_at),
                        "branch": (
                            truncate_attr_str(branch) if isinstance(branch, str) else branch
                        ),
                    },
                )
            )
            if len(items) >= limit:
                break
        return cut_items(
            self.name, items, request.limit_tokens, max_items=self.max_items_cap
        )


__all__ = [
    "TASK_ID_RE",
    "TASK_STATUSES",
    "TASK_VIEW_SCHEMA",
    "TaskSlotProvider",
    "resolve_task_view_path",
]
