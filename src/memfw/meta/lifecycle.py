"""Lifecycle for ``memfw-meta-rule/1``: versioning, demotion, and open-question triggers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final, Literal

from memfw.core.epistemic import (
    MAX_OPEN_QUESTION_CONFLICTS,
    MAX_OPEN_QUESTION_TEXT,
    OPEN_QUESTION_TYPE,
    OpenQuestion,
)
from memfw.ports.meta_rule import (
    META_RENDERER_VERSION,
    MetaRule,
    MetaRuleError,
    clean_identity_text,
)

from .rules import ParsedRuleFile

OPEN_QUESTION_TRIGGER_SCHEMA: Final = "memfw-meta-open-question-trigger/1"
RecheckPredicate = Callable[[MetaRule, str], bool]


def compute_meta_version(
    tree_id: str,
    agent: str,
    renderer_version: str = META_RENDERER_VERSION,
) -> str:
    """Compute ``meta_version = sha256(tree_id + agent + renderer_version)`` deterministically."""

    clean_tree = str(tree_id or "").strip()
    # §2.3/§3.4: a non-string agent is rejected like null/blank, never str()-coerced.
    clean_agent = clean_identity_text(agent, lower=True)
    clean_renderer = str(renderer_version or "").strip()
    if not clean_tree or not clean_agent or not clean_renderer:
        raise MetaRuleError(
            "tree_id, agent, and renderer_version must be non-empty", code="field"
        )
    payload = json.dumps(
        {
            "agent": clean_agent,
            "renderer_version": clean_renderer,
            "tree_id": clean_tree,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _normalize_moment(now: datetime | date | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return datetime(now.year, now.month, now.day, tzinfo=UTC)


def is_rule_expired(rule: MetaRule, *, now: datetime | date | None = None) -> bool:
    """True when ``rule.expires`` is set and ``now >= expires`` (exclusive upper bound)."""

    if rule.expires is None:
        return False
    moment = _normalize_moment(now)
    if len(rule.expires) == 10 and rule.expires[4] == "-" and rule.expires[7] == "-":
        return moment.date() >= date.fromisoformat(rule.expires)
    exp_dt = datetime.fromisoformat(rule.expires)
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=UTC)
    return moment >= exp_dt


def _bound_text(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class OpenQuestionTrigger:
    """Structured candidate trigger emitted when a meta rule is demoted to review-pending."""

    rule_id: str
    reasons: tuple[str, ...]
    triggered_at: str
    open_question: dict[str, Any]
    evidence: tuple[str, ...]
    schema: str = OPEN_QUESTION_TRIGGER_SCHEMA
    candidate_type: str = OPEN_QUESTION_TYPE
    authority: bool = False

    def __post_init__(self) -> None:
        if self.authority:
            raise MetaRuleError("open-question triggers are never authoritative", code="field")
        OpenQuestion.model_validate(self.open_question)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "candidate_type": self.candidate_type,
            "authority": self.authority,
            "rule_id": self.rule_id,
            "reasons": list(self.reasons),
            "triggered_at": self.triggered_at,
            "open_question": dict(self.open_question),
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class DemotedRule:
    """A meta rule demoted to review-pending due to expiry or trigger conditions."""

    rule: MetaRule
    reasons: tuple[str, ...]
    status: Literal["review_pending"] = "review_pending"


@dataclass(frozen=True, slots=True)
class LifecycleEvaluation:
    """Result of evaluating lifecycle states across a rule set."""

    active_rules: tuple[MetaRule, ...]
    review_pending_rules: tuple[DemotedRule, ...]
    open_question_triggers: tuple[OpenQuestionTrigger, ...]

    def demoted_ids(self) -> tuple[str, ...]:
        return tuple(item.rule.id for item in self.review_pending_rules)


def build_open_question_trigger(
    rule: MetaRule,
    reasons: Sequence[str],
    *,
    triggered_at: datetime,
) -> OpenQuestionTrigger:
    """Build a kernel-compatible ``open-question`` candidate payload for a demoted rule."""

    reason_tuple = tuple(str(item).strip() for item in reasons if str(item).strip())
    if not reason_tuple:
        raise MetaRuleError("demotion trigger requires at least one reason", code="field")
    question = _bound_text(
        f"元认知规则 {rule.id} 已进入待复核（{'; '.join(reason_tuple)}）：当前规则是否仍然成立？",
        MAX_OPEN_QUESTION_TEXT,
    )
    missing = _bound_text(
        f"需针对 {', '.join(reason_tuple)} 补充最新评测/证据以决定保留、修订或作废 {rule.id}",
        MAX_OPEN_QUESTION_TEXT,
    )
    conflicts = list(rule.memory_refs()[:MAX_OPEN_QUESTION_CONFLICTS])
    payload = {
        "question": question,
        "conflicts": conflicts,
        "missing": missing,
        "resolved_by": None,
    }
    return OpenQuestionTrigger(
        rule_id=rule.id,
        reasons=reason_tuple,
        triggered_at=triggered_at.isoformat(),
        open_question=payload,
        evidence=rule.evidence,
    )


def evaluate_lifecycle(
    rules: Sequence[MetaRule | ParsedRuleFile],
    *,
    now: datetime | date | None = None,
    triggered_conditions: Collection[str] = (),
    recheck_predicate: RecheckPredicate | None = None,
    superseded_memories: Collection[str] = (),
    invalidated_evidence: Collection[str] = (),
) -> LifecycleEvaluation:
    """Classify rules into active vs review-pending and emit open-question triggers."""

    moment = _normalize_moment(now)
    normalized_triggers = {item.strip().lower() for item in triggered_conditions if item.strip()}
    superseded_set = {item.strip() for item in superseded_memories if item.strip()}
    invalid_ev = {item.strip() for item in invalidated_evidence if item.strip()}

    active: list[MetaRule] = []
    demoted: list[DemotedRule] = []
    triggers: list[OpenQuestionTrigger] = []

    for item in rules:
        rule = item.rule if isinstance(item, ParsedRuleFile) else item
        reasons: list[str] = []
        if is_rule_expired(rule, now=moment):
            reasons.append(f"expired:{rule.expires}")
        for cond in rule.recheck_when:
            matched = cond.strip().lower() in normalized_triggers
            if not matched and recheck_predicate is not None:
                matched = bool(recheck_predicate(rule, cond))
            if matched:
                reasons.append(f"recheck_when:{cond}")
        for cond in rule.invalidated_when:
            matched = cond.strip().lower() in normalized_triggers
            if not matched and recheck_predicate is not None:
                matched = bool(recheck_predicate(rule, cond))
            if matched:
                reasons.append(f"invalidated_when:{cond}")
        for mem_id in rule.memory_refs():
            if mem_id in superseded_set:
                reasons.append(f"superseded_memory:mem:{mem_id}")
        for ptr in rule.evidence:
            if ptr in invalid_ev:
                reasons.append(f"invalidated_evidence:{ptr}")

        if reasons:
            dedup_reasons = tuple(dict.fromkeys(reasons))
            demoted.append(DemotedRule(rule=rule, reasons=dedup_reasons))
            triggers.append(build_open_question_trigger(rule, dedup_reasons, triggered_at=moment))
        else:
            active.append(rule)

    return LifecycleEvaluation(
        active_rules=tuple(active),
        review_pending_rules=tuple(demoted),
        open_question_triggers=tuple(triggers),
    )


__all__ = [
    "OPEN_QUESTION_TRIGGER_SCHEMA",
    "DemotedRule",
    "LifecycleEvaluation",
    "OpenQuestionTrigger",
    "RecheckPredicate",
    "build_open_question_trigger",
    "compute_meta_version",
    "evaluate_lifecycle",
    "is_rule_expired",
]
