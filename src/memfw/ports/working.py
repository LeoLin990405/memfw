"""Session working graph port: contracts, limits, validation and ordering. Stdlib only.

The working graph is a disposable, local-only, per-(app, session_ref) scratchpad
stored outside the vault. It is never authoritative and never writes the vault.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Protocol, runtime_checkable

from .usage import APP_RULE, SESSION_REF_RULE

WORKING_GRAPH_PORT_VERSION: Final = 1

WORKING_GRAPH_SCHEMA: Final = "memfw.working.graph/v1"
WORKING_GRAPH_LABEL: Final = "[agent_written: not verified]"
WORKING_SLOT_NAME: Final = "working"
WORKING_SLOT_TIMEOUT_S: Final = 2.0
#: Shared budget for one working-graph read or update: directory lock and SQLite.
WORKING_IO_TIMEOUT_S: Final = 5.0

WORKING_DEFAULT_MAX_AGE_DAYS: Final = 30
WORKING_MIN_AGE_DAYS: Final = 1
WORKING_MAX_AGE_DAYS: Final = 365
WORKING_DEFAULT_MAX_ROWS: Final = 50_000
WORKING_MIN_MAX_ROWS: Final = 1_000

MAX_VISIBLE_NODES: Final = 200
MAX_TEXT_CHARS: Final = 500
MAX_SOURCES: Final = 5
MAX_PARENTS: Final = 20
MAX_OPS: Final = 50

CORE_NODE_TYPES: Final[tuple[str, ...]] = (
    "goal",
    "subgoal",
    "hypothesis",
    "finding",
    "dead_end",
    "answer",
)
CORE_NODE_TYPE_SET: Final[frozenset[str]] = frozenset(CORE_NODE_TYPES)
NODE_STATUSES: Final[tuple[str, ...]] = ("open", "done", "blocked")
NODE_STATUS_SET: Final[frozenset[str]] = frozenset(NODE_STATUSES)

NODE_ID_RULE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CUSTOM_TYPE_RULE: Final = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

WRITEBACK_KIND_MAP: Final[dict[str, str]] = {
    "answer": "decision",
    "dead_end": "experience",
    "finding": "fact",
}
_WRITEBACK_PRIORITY: Final[dict[str, int]] = {
    "answer": 0,
    "dead_end": 1,
    "finding": 2,
}


class WorkingGraphError(ValueError):
    """Base error for working graph operations (message is always client-safe)."""


class WorkingRequestError(WorkingGraphError):
    """Request-level validation error (no ops executed, no store created)."""


class WorkingStoreError(OSError):
    """Storage unavailable, corrupted, symlinked, or commit failed (always safe)."""

    def __init__(self, message: str = "store_unavailable") -> None:
        super().__init__(message)


class WorkingTimeoutError(WorkingGraphError):
    """The directory lock or the read passed the caller's remaining deadline.

    Not a :class:`WorkingStoreError`: closing turns this into a ``free`` pack
    and records ``working_timeout``. Tool entry points re-raise
    ``store_unavailable`` so clients still see the port's error string.
    """

    def __init__(self) -> None:
        super().__init__("store_unavailable")


def validate_app_identity(app: object) -> str:
    """Normalize and validate server-determined caller app; raises ``app_required``."""

    if type(app) is not str:
        raise WorkingRequestError("app_required")
    cleaned = app.strip().lower()
    if not cleaned or not APP_RULE.fullmatch(cleaned):
        raise WorkingRequestError("app_required")
    return cleaned


def validate_session_ref(value: object, *, missing_is_required: bool = True) -> str:
    """Validate ``session_ref`` against ``SESSION_REF_RULE``."""

    if value is None:
        code = "required" if missing_is_required else "invalid"
        raise WorkingRequestError(f"invalid_argument:session_ref:{code}")
    if type(value) is not str or not SESSION_REF_RULE.fullmatch(value):
        raise WorkingRequestError("invalid_argument:session_ref:invalid")
    return value


def validate_include_removed(value: object) -> bool:
    """Validate ``include_removed``: strict boolean only."""

    if type(value) is not bool:
        raise WorkingRequestError("invalid_argument:include_removed:not_boolean")
    return value


def validate_ops_container(ops: object) -> list[Any]:
    """Validate top-level ``ops`` list (1 to ``MAX_OPS`` items)."""

    if type(ops) is not list or not ops or len(ops) > MAX_OPS:
        raise WorkingRequestError("invalid_argument:ops:invalid")
    return ops


_UTC_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


def _timestamp_key(value: Any) -> int:
    if not isinstance(value, str) or not value:
        return 0
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        elapsed = dt.astimezone(UTC) - _UTC_EPOCH
    except (ValueError, OverflowError):
        return 0
    return (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def _context_priority(node: Mapping[str, Any]) -> int:
    node_type = node.get("type")
    status = node.get("status")
    if node_type == "goal":
        return 0
    if node_type == "answer":
        return 1
    if node_type == "subgoal" and status == "open":
        return 2
    if node_type == "dead_end":
        return 3
    if node_type == "finding":
        return 4
    return 5


def order_nodes_for_context(nodes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Order visible nodes for ``working`` slot and ``conversations_handoff``.

    Order: goal -> answer -> subgoal(open) -> dead_end -> finding -> rest;
    within the same tier: updated_at descending, then id ascending.
    """

    return [
        dict(node)
        for node in sorted(
            nodes,
            key=lambda n: (
                _context_priority(n),
                -_timestamp_key(n.get("updated_at")),
                str(n.get("id", "")),
            ),
        )
    ]


def order_nodes_for_writeback(nodes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Filter and order visible nodes for ``phase='closing'`` writeback suggestions.

    Order: answer -> dead_end -> finding; within the same type: updated_at descending,
    then id ascending. Other node types are excluded.
    """

    eligible = [node for node in nodes if str(node.get("type", "")) in _WRITEBACK_PRIORITY]
    return [
        dict(node)
        for node in sorted(
            eligible,
            key=lambda n: (
                _WRITEBACK_PRIORITY[str(n.get("type", ""))],
                -_timestamp_key(n.get("updated_at")),
                str(n.get("id", "")),
            ),
        )
    ]


@runtime_checkable
class WorkingGraphStore(Protocol):
    """Port for per-(app, session_ref) working graph persistence."""

    def update(
        self,
        *,
        app: str,
        session_ref: object,
        ops: object,
        deadline: float | None = None,
    ) -> dict[str, Any]: ...

    def read(
        self,
        *,
        app: str,
        session_ref: object,
        include_removed: object = False,
        deadline: float | None = None,
    ) -> dict[str, Any]: ...

    def read_for_context(
        self, *, app: str, session_ref: str, deadline: float | None = None
    ) -> list[dict[str, Any]]: ...


__all__ = [
    "CORE_NODE_TYPES",
    "CORE_NODE_TYPE_SET",
    "CUSTOM_TYPE_RULE",
    "MAX_OPS",
    "MAX_PARENTS",
    "MAX_SOURCES",
    "MAX_TEXT_CHARS",
    "MAX_VISIBLE_NODES",
    "NODE_ID_RULE",
    "NODE_STATUSES",
    "NODE_STATUS_SET",
    "WORKING_DEFAULT_MAX_AGE_DAYS",
    "WORKING_DEFAULT_MAX_ROWS",
    "WORKING_GRAPH_LABEL",
    "WORKING_GRAPH_PORT_VERSION",
    "WORKING_IO_TIMEOUT_S",
    "WORKING_GRAPH_SCHEMA",
    "WORKING_MAX_AGE_DAYS",
    "WORKING_MIN_AGE_DAYS",
    "WORKING_MIN_MAX_ROWS",
    "WORKING_SLOT_NAME",
    "WORKING_SLOT_TIMEOUT_S",
    "WRITEBACK_KIND_MAP",
    "WorkingGraphError",
    "WorkingGraphStore",
    "WorkingRequestError",
    "WorkingStoreError",
    "WorkingTimeoutError",
    "order_nodes_for_context",
    "order_nodes_for_writeback",
    "validate_app_identity",
    "validate_include_removed",
    "validate_ops_container",
    "validate_session_ref",
]
