"""Stdlib-only write-gate port and outcome types (M9).

Allows ``L3`` candidate producers (``capture``, ``experience``, ``okf``,
``dream``) and ``memfw.ports.staging`` to enforce or shadow-log writes
through an injected hook from ``L4``/``L5`` without cross-importing
``memfw.meta``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol, runtime_checkable

WriteGateMode = Literal["off", "shadow", "enforce"]

WRITE_GATE_MODES: Final[frozenset[str]] = frozenset({"off", "shadow", "enforce"})
WRITE_GATE_ENV: Final[str] = "MEMFW_WRITE_GATE_MODE"


@dataclass(frozen=True, slots=True)
class WriteGateOutcome:
    """Normalized outcome returned by :class:`WriteGateHook`."""

    mode: WriteGateMode
    allowed: bool
    would_reject: bool = False
    would_quarantine: bool = False
    rejected: bool = False
    quarantined: bool = False
    rule: str = ""
    rules: tuple[str, ...] = ()
    quarantine_reasons: tuple[str, ...] = ()
    lint_flags: tuple[str, ...] = ()
    reason: str = ""
    staged_path: str | None = None
    idempotent_reuse: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "allowed": self.allowed,
            "would_reject": self.would_reject,
            "would_quarantine": self.would_quarantine,
            "rejected": self.rejected,
            "quarantined": self.quarantined,
            "rule": self.rule,
            "rules": list(self.rules),
            "quarantine_reasons": list(self.quarantine_reasons),
            "lint_flags": list(self.lint_flags),
            "reason": self.reason,
            "staged_path": self.staged_path,
            "idempotent_reuse": self.idempotent_reuse,
        }


class WriteGateRejectedError(ValueError):
    """Raised when an ``enforce`` write gate hook rejects a candidate write."""

    def __init__(
        self,
        message: str,
        *,
        rule: str = "",
        outcome: WriteGateOutcome | None = None,
    ) -> None:
        super().__init__(message)
        self.rule = rule
        self.outcome = outcome


@runtime_checkable
class WriteGateHook(Protocol):
    """Contract evaluated before candidate persistence across all 6 entry paths."""

    mode: WriteGateMode

    def check_write(
        self,
        vault: Path | str,
        *,
        entry_path: str,
        content: str,
        title: str | None = None,
        tags: Sequence[str] = (),
        related: Sequence[str] = (),
        privacy: str | None = None,
        tenant: str = "",
        proposal_id: str | None = None,
        memory_type: str | None = None,
        epistemic: str | None = None,
        causal: str = "none",
        evidence: Sequence[str] = (),
        kh_refs: Sequence[str] = (),
        source_session: str | None = None,
        source_path: str | None = None,
        links: Sequence[Mapping[str, Any]] = (),
        target_ids: Sequence[str] = (),
        operation: str | None = None,
        source: str | None = None,
        causal_record: Mapping[str, Any] | None = None,
        limitations: Sequence[str] = (),
        experience: Mapping[str, Any] | None = None,
        open_question: Mapping[str, Any] | None = None,
        valid_to: str | None = None,
        evidence_classes: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
        actor: str | None = None,
        human_decision: bool | None = None,
        previous_causal: str | None = None,
        provenance: str | None = None,
        source_app: str | None = None,
        test_mode: bool | None = None,
        stage_on_quarantine: bool = False,
    ) -> WriteGateOutcome: ...


__all__ = [
    "WRITE_GATE_ENV",
    "WRITE_GATE_MODES",
    "WriteGateHook",
    "WriteGateMode",
    "WriteGateOutcome",
    "WriteGateRejectedError",
]
