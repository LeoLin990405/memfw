"""The ``runtime:`` section of ``vault.yaml`` and the ``memory_used`` signal (C5, C6).

Two switches, both off the default path (no section, no variable: exactly
the behaviour before them):

``runtime.usage.enabled`` (``MEMFW_USAGE_SIGNAL``), default ``false``
    Registers the ``memory_used`` MCP tool and wires
    ``memfw.usage.SqliteUsageSink``. Off, the tool is not listed (``tools/list``
    is byte-identical) and the Runtime's sink is ``NullUsageSink``.

``runtime.search.record_access`` (``MEMFW_RECORD_ACCESS``), default ``true``
    Whether ``memory_search`` ``hybrid``/``vector`` and ``two_stage`` append a
    ``memory_access`` event per returned hit and warm a cold or stub hit, as
    they always have. ``false`` is the session-safe setting: no search mode
    writes the vault (see ``docs/ports-and-recall.md`` section 4.5).

U6 adds a third, ``runtime.context.current`` (no variable; ``build_runtime``
``context_current`` overrides it), default ``false``: the ``current`` context
slot (``memfw.context.current``) is accepted by ``memory_context``, listed in
its ``slots`` enum and served as ``memfw://context/current``. Off,
``tools/list``, ``resources/list`` and every pack are byte-identical and the
slot is unknown. ``runtime.context.current_ttl_days`` (an integer, 0 to
``MAX_CURRENT_TTL_DAYS``, default ``DEFAULT_CURRENT_TTL_DAYS``) is the lifetime
of a ``current`` memory without ``valid_to``, counted from its ``created_at``
(mechanical writes refresh ``updated_at``, never ``created_at``); any other
value fails closed to 0 (only memories with an explicit ``valid_to`` count).

A set variable wins over ``vault.yaml`` (``1``/``true``/``yes``/``on`` or
``0``/``false``/``no``/``off``; any other value refuses to start). The
section is read on first use and then kept for the Runtime's life (restart
the server to pick up a change), but only once it was read: while the vault
is missing or ``vault.yaml`` is unreadable, every use reads again and gets the
closed answer (usage off, access not recorded). A value that is not a boolean
also fails closed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memfw.context import DEFAULT_CURRENT_TTL_DAYS, MAX_CURRENT_TTL_DAYS
from memfw.core.errors import MemfwError
from memfw.core.repository import Repository
from memfw.ports.context import DEFAULT_TASK_MAX_ITEMS
from memfw.ports.privacy import LEGACY_PRIVACY_FALLBACK, PRIVACY_LEVELS
from memfw.ports.usage import APP_RULE, MAX_USAGE_IDS, MEMORY_ID_RULE, SESSION_REF_RULE, UsageSignal
from memfw.ports.working import (
    WORKING_DEFAULT_MAX_AGE_DAYS,
    WORKING_DEFAULT_MAX_ROWS,
    WORKING_MAX_AGE_DAYS,
    WORKING_MIN_AGE_DAYS,
    WORKING_MIN_MAX_ROWS,
)

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def env_switch(environ: Mapping[str, str], name: str) -> bool | None:
    """``name`` as a boolean, or ``None`` when unset or empty; anything else raises."""

    raw = environ.get(name, "").strip().lower()
    if not raw:
        return None
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be one of 1, true, yes, on, 0, false, no, off")


@dataclass(frozen=True, slots=True)
class TaskSlotConfig:
    """Validated ``runtime.context.task`` configuration (ADR-engine-02)."""

    view_file: str
    max_items: int = DEFAULT_TASK_MAX_ITEMS
    privacy: str = LEGACY_PRIVACY_FALLBACK


@dataclass(frozen=True, slots=True)
class RuntimeOptions:
    """The resolved switches (see the module docstring)."""

    usage_enabled: bool = False
    record_access: bool = True
    #: U6: the ``current`` context slot exists (``runtime.context.current``).
    context_current: bool = False
    #: U6: lifetime in days of a ``current`` memory without ``valid_to``.
    current_ttl_days: int = DEFAULT_CURRENT_TTL_DAYS
    #: L3b: session working graph enabled (``runtime.working.enabled``).
    working_enabled: bool = False
    #: L3b: working graph retention age in days (1..365, default 30).
    working_max_age_days: int = WORKING_DEFAULT_MAX_AGE_DAYS
    #: L3b: working graph total node row limit (>= 1000, default 50000).
    working_max_rows: int = WORKING_DEFAULT_MAX_ROWS
    #: ADR-engine-02: recognize ``slot_budgets``, ``phase``, ``query``, ``session_ref``.
    context_extended: bool = False
    #: ADR-engine-02: optional ``task`` slot configuration, or None when absent/invalid.
    context_task: TaskSlotConfig | None = None
    #: ADR-engine-02: optional ``recall`` slot active (requires ``context_extended``).
    context_recall: bool = False
    #: ADR-engine-02: v=2 assembly metering active (requires ``usage_enabled``).
    context_metering: bool = False
    #: Raw YAML boolean ``runtime.context.metering is True`` (before combining with usage_enabled).
    context_metering_flag: bool = False


def _switch(section: Any, group: str, key: str, default: bool, closed: bool) -> bool:
    if not isinstance(section, Mapping):
        return default if section is None else closed
    part = section.get(group)
    if part is None:
        return default
    if not isinstance(part, Mapping):
        return closed
    value = part.get(key, default)
    return value if type(value) is bool else closed


def _task_config(section: Any) -> TaskSlotConfig | None:
    """Parse ``runtime.context.task``; invalid or incomplete fails closed to ``None``."""

    if not isinstance(section, Mapping):
        return None
    context = section.get("context")
    if not isinstance(context, Mapping):
        return None
    raw = context.get("task")
    if not isinstance(raw, Mapping):
        return None
    view_file = raw.get("view_file")
    if type(view_file) is not str or not view_file.strip() or "\x00" in view_file:
        return None
    raw_max = raw.get("max_items", DEFAULT_TASK_MAX_ITEMS)
    max_items = (
        raw_max if type(raw_max) is int and raw_max >= 1 else DEFAULT_TASK_MAX_ITEMS
    )
    raw_privacy = raw.get("privacy")
    if type(raw_privacy) is str and raw_privacy.strip().lower() in PRIVACY_LEVELS:
        privacy = raw_privacy.strip().lower()
    else:
        privacy = LEGACY_PRIVACY_FALLBACK
    return TaskSlotConfig(view_file=view_file.strip(), max_items=max_items, privacy=privacy)


def _ttl_days(section: Any) -> int:
    """``runtime.context.current_ttl_days``: the default when absent, 0 when invalid."""

    if not isinstance(section, Mapping) or not isinstance(section.get("context"), Mapping):
        return DEFAULT_CURRENT_TTL_DAYS
    value = section["context"].get("current_ttl_days", DEFAULT_CURRENT_TTL_DAYS)
    if type(value) is not int or not 0 <= value <= MAX_CURRENT_TTL_DAYS:
        return 0
    return value


def _working_max_age_days(section: Any) -> int:
    if not isinstance(section, Mapping) or not isinstance(section.get("working"), Mapping):
        return WORKING_DEFAULT_MAX_AGE_DAYS
    value = section["working"].get("max_age_days", WORKING_DEFAULT_MAX_AGE_DAYS)
    if type(value) is not int or not WORKING_MIN_AGE_DAYS <= value <= WORKING_MAX_AGE_DAYS:
        return WORKING_DEFAULT_MAX_AGE_DAYS
    return value


def _working_max_rows(section: Any) -> int:
    if not isinstance(section, Mapping) or not isinstance(section.get("working"), Mapping):
        return WORKING_DEFAULT_MAX_ROWS
    value = section["working"].get("max_rows", WORKING_DEFAULT_MAX_ROWS)
    if type(value) is not int or value < WORKING_MIN_MAX_ROWS:
        return WORKING_DEFAULT_MAX_ROWS
    return value


def options_from_config(config: Mapping[str, Any]) -> RuntimeOptions:
    """``RuntimeOptions`` from a ``vault.yaml`` mapping (no ``runtime:``: the defaults)."""

    section = config.get("runtime")
    usage_enabled = _switch(section, "usage", "enabled", False, False)
    context_extended = _switch(section, "context", "extended", False, False)
    raw_recall = _switch(section, "context", "recall", False, False)
    raw_metering = _switch(section, "context", "metering", False, False)
    return RuntimeOptions(
        usage_enabled=usage_enabled,
        record_access=_switch(section, "search", "record_access", True, False),
        context_current=_switch(section, "context", "current", False, False),
        current_ttl_days=_ttl_days(section),
        working_enabled=_switch(section, "working", "enabled", False, False),
        working_max_age_days=_working_max_age_days(section),
        working_max_rows=_working_max_rows(section),
        context_extended=context_extended,
        context_task=_task_config(section),
        context_recall=bool(context_extended and raw_recall),
        context_metering=bool(usage_enabled and raw_metering),
        context_metering_flag=raw_metering,
    )


#: What a missing vault or an unreadable ``vault.yaml`` gives: closed on every switch.
CLOSED = RuntimeOptions(usage_enabled=False, record_access=False)


def read_options(repository: Repository | None) -> tuple[RuntimeOptions, bool]:
    """The vault's options and whether they may be cached.

    No vault, or a ``vault.yaml`` that cannot be read or validated, gives
    ``CLOSED`` (usage off, access not recorded) and ``False``: the caller
    reads again next time instead of keeping a guess.
    """

    if repository is None:
        return CLOSED, False
    try:
        config = repository.read_config()
    except (MemfwError, OSError, ValueError):
        return CLOSED, False
    return options_from_config(config), True


def read_options_from_root(root: Path) -> tuple[RuntimeOptions, bool]:
    """Read ``vault.yaml`` options from ``root`` without calling ``open_repository``."""

    if not root.is_dir() or not (root / "vault.yaml").is_file():
        return CLOSED, False
    return read_options(Repository(root))


def checked_used_request(ids: object, session_ref: object) -> tuple[tuple[str, ...], str]:
    """``memory_used`` arguments: well-formed distinct ids (malformed ones dropped), the ref.

    Raises ``ValueError`` on the shape only (never on whether an id exists):
    ``ids`` must be a list of 1 to ``MAX_USAGE_IDS`` strings and
    ``session_ref`` a token matching ``SESSION_REF_RULE``.
    """

    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError("ids must be a list of memory ids")
    if not ids:
        raise ValueError("ids required")
    if len(ids) > MAX_USAGE_IDS:
        raise ValueError(f"at most {MAX_USAGE_IDS} ids")
    if not isinstance(session_ref, str) or not SESSION_REF_RULE.fullmatch(session_ref):
        raise ValueError(
            "session_ref must be 1-200 characters: letters, digits and _ . : @ + = - (no spaces)"
        )
    wanted = tuple(dict.fromkeys(item for item in ids if MEMORY_ID_RULE.fullmatch(item)))
    return wanted, session_ref


def signal_app(app: str) -> str:
    """The calling app as a signal records it: lower case, or ``""`` when unnamed or odd."""

    name = (app or "").strip().lower()
    return name if APP_RULE.fullmatch(name) else ""


def readable_ids(repository: Repository, wanted: tuple[str, ...], visible: Any) -> tuple[str, ...]:
    """The ids of ``wanted`` that exist and ``visible`` keeps; the rest silently dropped.

    Read-only: ``Repository.get`` parses the file and warms nothing.
    """

    kept: list[str] = []
    for memory_id in wanted:
        try:
            document = repository.get(memory_id)
        except (MemfwError, OSError, ValueError):
            continue
        if visible(document):
            kept.append(memory_id)
    return tuple(kept)


__all__ = [
    "CLOSED",
    "RuntimeOptions",
    "TaskSlotConfig",
    "UsageSignal",
    "checked_used_request",
    "env_switch",
    "options_from_config",
    "read_options",
    "read_options_from_root",
    "readable_ids",
    "signal_app",
]
