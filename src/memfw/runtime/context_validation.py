"""Strict argument validation for ``memory_context`` extensions (ADR-engine-02).

All checks run before the vault is opened or read. Error messages always start
with ``invalid_argument:<param>:<reason>`` and never echo caller-supplied values
or unknown slot names.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from memfw.context import (
    CONTEXT_PHASES,
    CORE_SLOT,
    CURRENT_SLOT,
    DEFAULT_SLOTS,
    HANDOFF_SLOT,
    OPTIONAL_SLOT_SPECS,
    RECALL_SLOT,
    SLOT_NAMES,
    TOPICS_SLOT,
    WORKING_SLOT,
    OptionalSlotSpec,
    context_request,
    if_version_request,
    slots_request,
)
from memfw.ports.context import (
    MAX_QUERY_CHARS,
    MAX_SLOT_BUDGET_TOKENS,
    MIN_SLOT_BUDGET_TOKENS,
)
from memfw.ports.usage import SESSION_REF_RULE

#: Built-in slots allowed only in the ``start`` phase (never in ``query``).
_START_ONLY_BUILTIN_SLOTS = frozenset({CORE_SLOT, HANDOFF_SLOT, TOPICS_SLOT, CURRENT_SLOT})


@dataclass(frozen=True, slots=True)
class ValidatedContextRequest:
    """Checked arguments for one ``Runtime.memory_context`` invocation."""

    version: int
    policy_name: str
    slots: tuple[str, ...]
    if_version: str | None
    slot_budgets: dict[str, int] | None
    phase: str | None
    query: str | None
    session_ref: str | None


def _validate_phase(version: int, phase: object) -> str | None:
    if phase is None or phase == "":
        return None
    if version == 1:
        raise ValueError("invalid_argument:phase:v2_only")
    if type(phase) is not str:
        raise ValueError("invalid_argument:phase:not_string")
    if phase not in CONTEXT_PHASES:
        raise ValueError("invalid_argument:phase:unknown")
    return phase


def _validate_session_ref(session_ref: object) -> str | None:
    if session_ref is None:
        return None
    if type(session_ref) is not str or not SESSION_REF_RULE.fullmatch(session_ref):
        raise ValueError("invalid_argument:session_ref:invalid")
    return session_ref


def _validate_slot_budgets(
    version: int, slot_budgets: object, known_slots: Sequence[str]
) -> dict[str, int] | None:
    if slot_budgets is None:
        return None
    if version == 1:
        raise ValueError("invalid_argument:slot_budgets:v2_only")
    if not isinstance(slot_budgets, Mapping):
        raise ValueError("invalid_argument:slot_budgets:not_object")
    if not slot_budgets:
        raise ValueError("invalid_argument:slot_budgets:empty")
    known_set = set(known_slots)
    for key in slot_budgets:
        if type(key) is not str or key not in known_set:
            raise ValueError("invalid_argument:slot_budgets:unknown_slot")
    normalized: dict[str, int] = {}
    for slot_name in sorted(slot_budgets):
        value = slot_budgets[slot_name]
        if value is None:
            raise ValueError(f"invalid_argument:slot_budgets.{slot_name}:null")
        if isinstance(value, bool):
            raise ValueError(f"invalid_argument:slot_budgets.{slot_name}:bool")
        if type(value) is not int:
            raise ValueError(f"invalid_argument:slot_budgets.{slot_name}:not_integer")
        if value < MIN_SLOT_BUDGET_TOKENS:
            raise ValueError(f"invalid_argument:slot_budgets.{slot_name}:not_positive")
        if value > MAX_SLOT_BUDGET_TOKENS:
            raise ValueError(f"invalid_argument:slot_budgets.{slot_name}:too_large")
        normalized[slot_name] = value
    return {str(key): normalized[str(key)] for key in slot_budgets}


def _validate_required_query(query: object) -> str:
    if query is None:
        raise ValueError("invalid_argument:query:required")
    if type(query) is not str:
        raise ValueError("invalid_argument:query:not_string")
    if not query.strip():
        raise ValueError("invalid_argument:query:required")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("invalid_argument:query:too_long")
    return query.strip()


def _validate_forbidden_query(query: object) -> None:
    if query is None:
        return
    if type(query) is not str:
        raise ValueError("invalid_argument:query:not_string")
    if query != "":
        raise ValueError("invalid_argument:query:not_allowed")


def _slot_allowed_in_phase(
    slot_name: str,
    phase: str,
    optional_slot_specs: Mapping[str, OptionalSlotSpec],
) -> bool | None:
    """Return True/False if ``slot_name`` is known to phase rules, else ``None``."""

    if slot_name in optional_slot_specs:
        return phase in optional_slot_specs[slot_name].phases
    if slot_name in _START_ONLY_BUILTIN_SLOTS:
        return phase == "start"
    return None


def validate_context_call(
    *,
    v: object,
    policy: object,
    slots: object,
    if_version: object,
    slot_budgets: object,
    phase: object,
    query: object,
    session_ref: object,
    extended: bool,
    known_slots: Sequence[str],
    optional_slot_specs: Mapping[str, OptionalSlotSpec] = OPTIONAL_SLOT_SPECS,
) -> ValidatedContextRequest:
    """Validate one ``memory_context`` request before opening the vault."""

    version, policy_name = context_request(v, policy)

    if not extended:
        # Closed state: ignore the four new parameters completely, matching 0.8.0.
        if not isinstance(slots, list) or all(name in SLOT_NAMES for name in slots):
            names = slots_request(version, slots)
        else:
            names = slots_request(version, slots, known_slots)
        expected = if_version_request(version, if_version)
        return ValidatedContextRequest(
            version=version,
            policy_name=policy_name,
            slots=names,
            if_version=expected,
            slot_budgets=None,
            phase=None,
            query=None,
            session_ref=None,
        )

    phase_val = _validate_phase(version, phase)
    session_ref_val = _validate_session_ref(session_ref)

    if phase_val == "closing":
        if slots is not None:
            raise ValueError("invalid_argument:slots:phase_mismatch")
        _validate_forbidden_query(query)
        if slot_budgets is not None:
            raise ValueError("invalid_argument:slot_budgets:not_allowed")
        if if_version is not None and if_version != "":
            raise ValueError("invalid_argument:if_version:not_allowed")
        return ValidatedContextRequest(
            version=version,
            policy_name=policy_name,
            slots=(),
            if_version=None,
            slot_budgets=None,
            phase="closing",
            query=None,
            session_ref=session_ref_val,
        )

    budgets_val = _validate_slot_budgets(version, slot_budgets, known_slots)

    if phase_val == "query":
        if slots is not None:
            if (
                not isinstance(slots, list)
                or not slots
                or any(type(item) is not str for item in slots)
            ):
                raise ValueError("invalid_argument:slots:phase_mismatch")
            if len(set(slots)) != len(slots):
                raise ValueError("invalid_argument:slots:phase_mismatch")
            for item in slots:
                if item in optional_slot_specs and item not in known_slots:
                    continue
                allowed = _slot_allowed_in_phase(item, "query", optional_slot_specs)
                if allowed is False:
                    raise ValueError("invalid_argument:slots:phase_mismatch")
            if RECALL_SLOT in slots and RECALL_SLOT not in known_slots:
                raise ValueError("invalid_argument:phase:recall_disabled")
            names = slots_request(version, slots, known_slots)
            for name in names:
                if _slot_allowed_in_phase(name, "query", optional_slot_specs) is not True:
                    raise ValueError("invalid_argument:slots:phase_mismatch")
        else:
            if RECALL_SLOT not in known_slots:
                raise ValueError("invalid_argument:phase:recall_disabled")
            names = (RECALL_SLOT,)
        query_val: str | None = _validate_required_query(query)
    elif phase_val == "start":
        if slots is None:
            names = DEFAULT_SLOTS
        else:
            if isinstance(slots, list):
                for item in slots:
                    if isinstance(item, str) and not (
                        item in optional_slot_specs and item not in known_slots
                    ):
                        allowed = _slot_allowed_in_phase(item, "start", optional_slot_specs)
                        if allowed is False:
                            raise ValueError("invalid_argument:slots:phase_mismatch")
            names = slots_request(version, slots, known_slots)
            for name in names:
                allowed = _slot_allowed_in_phase(name, "start", optional_slot_specs)
                if allowed is False:
                    raise ValueError("invalid_argument:slots:phase_mismatch")
        _validate_forbidden_query(query)
        query_val = None
    else:
        if not isinstance(slots, list) or all(name in SLOT_NAMES for name in slots):
            names = slots_request(version, slots)
        else:
            names = slots_request(version, slots, known_slots)
        if version == 2 and RECALL_SLOT in names:
            query_val = _validate_required_query(query)
        else:
            _validate_forbidden_query(query)
            query_val = None

    if WORKING_SLOT in names and session_ref_val is None:
        raise ValueError("invalid_argument:session_ref:required")

    expected = if_version_request(version, if_version)
    return ValidatedContextRequest(
        version=version,
        policy_name=policy_name,
        slots=names,
        if_version=expected,
        slot_budgets=budgets_val,
        phase=phase_val,
        query=query_val,
        session_ref=session_ref_val,
    )


__all__ = ["ValidatedContextRequest", "validate_context_call"]
