"""Data contract ``memfw-meta-rule/1`` for metacognition rules. Stdlib + ports only.

A metacognition rule describes *how* an agent should use memory and the
knowledge base (routing, query phrasing, retrieval health interpretation,
failure modes, write hygiene, writeback standards). Rules are stored outside
the memory vault (``meta/rules/<id>.md``), are **data, not authority**, and
may only **narrow** retrieval, routing, or judgment behavior: ``effect`` is
fixed to ``"narrow"`` and ``privacy`` is restricted to ``"public"`` or
``"shared"``.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Final

from .refs import parse_memory_ref, parse_note_ref
from .types import CAUSAL_VALUES, EPISTEMIC_VALUES, MEMORY_ID_RE

META_RULE_SCHEMA: Final = "memfw-meta-rule/1"
META_DOC_SCHEMA: Final = "memfw-meta-doc/1"
META_RENDERER_VERSION: Final = "1"

META_EFFECT_NARROW: Final = "narrow"
META_EFFECTS: Final[tuple[str, ...]] = (META_EFFECT_NARROW,)
META_PRIVACY_VALUES: Final[tuple[str, ...]] = ("public", "shared")

MAX_RULE_CHARS: Final = 200
MAX_RATIONALE_CHARS: Final = 2000
MIN_PRIORITY: Final = 1
MAX_PRIORITY: Final = 10
DEFAULT_PRIORITY: Final = 1

#: Per-target UTF-8 byte budgets for trusted instruction snippets.
HUB_BYTES_BUDGET: Final = 400
MANUAL_BYTES_BUDGET: Final = 600
CLI_BYTES_BUDGET: Final = 600

#: Token limits for the full ``meta_get`` reference view.
DEFAULT_META_GET_TOKENS: Final = 1200
MAX_META_GET_TOKENS: Final = 2000

#: Canonical section order of a rendered metacognition document (§3.1).
META_DOC_SECTIONS: Final[tuple[str, ...]] = (
    "header",
    "identity",
    "routing",
    "query_form",
    "retrieval_health",
    "failure_modes",
    "ontology",
    "epistemic",
    "write_spec",
    "writeback",
    "open_questions",
    "provenance",
)

#: Sections a ``memfw-meta-rule/1`` entry may target (structural sections excluded).
RULE_SECTIONS: Final[tuple[str, ...]] = (
    "routing",
    "query_form",
    "retrieval_health",
    "failure_modes",
    "ontology",
    "epistemic",
    "write_spec",
    "writeback",
)

#: Existing kernel evidence prefixes (mirroring ``memfw.core.epistemic``) plus
#: existing vault/conversation reference prefixes (``mem:``, ``kh:``, ``conv:``).
#: New bespoke prefixes such as ``eval:`` are deliberately NOT admitted.
RAW_EVIDENCE_PREFIXES: Final[tuple[str, ...]] = (
    "data:",
    "dataset:",
    "design:",
    "experiment:",
    "result:",
    "test:",
    "code:",
    "file:",
    "sha256:",
    "pr:",
    "commit:",
    "issue:",
    "repo:",
)
LINK_EVIDENCE_PREFIXES: Final[tuple[str, ...]] = ("http://", "https://")
OBSERVATION_EVIDENCE_PREFIXES: Final[tuple[str, ...]] = ("att:",)
CHAT_EVIDENCE_PREFIXES: Final[tuple[str, ...]] = (
    "chat:",
    "conversation:",
    "session:",
    "transcript:",
    "message:",
    "turn:",
)
GENERATED_EVIDENCE_PREFIXES: Final[tuple[str, ...]] = (
    "llm:",
    "reflection:",
    "reasoning:",
    "explanation:",
    "dream:",
    "distil:",
    "summary:",
)
VAULT_REF_PREFIXES: Final[tuple[str, ...]] = ("mem:", "kh:", "conv:")

ALL_EVIDENCE_PREFIXES: Final[tuple[str, ...]] = (
    *RAW_EVIDENCE_PREFIXES,
    *LINK_EVIDENCE_PREFIXES,
    *OBSERVATION_EVIDENCE_PREFIXES,
    *CHAT_EVIDENCE_PREFIXES,
    *GENERATED_EVIDENCE_PREFIXES,
    *VAULT_REF_PREFIXES,
)

REQUIRED_RULE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "id",
        "scope",
        "section",
        "effect",
        "rule",
        "rationale",
        "evidence",
        "epistemic",
        "causal",
        "privacy",
        "priority",
    }
)
OPTIONAL_RULE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "causal_record",
        "limitations",
        "recheck_when",
        "invalidated_when",
        "until_fixed",
        "expires",
    }
)
ALL_RULE_FIELDS: Final[frozenset[str]] = REQUIRED_RULE_FIELDS | OPTIONAL_RULE_FIELDS

_SCOPE_TOKEN_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_CONTROL_CHAR_RE: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_YAML_FENCE_RE: Final = re.compile(r"(?:^|\n)---(?:\n|$)")


class MetaRuleError(ValueError):
    """Invalid ``memfw-meta-rule/1`` payload or invariant violation."""

    def __init__(self, message: str, *, code: str = "field") -> None:
        super().__init__(message)
        self.code = code


def _check_safe_text(text: str, *, field: str) -> str:
    if _CONTROL_CHAR_RE.search(text):
        raise MetaRuleError(f"{field} must not contain control characters", code="unsafe_text")
    if _YAML_FENCE_RE.search(text):
        raise MetaRuleError(f"{field} must not contain YAML frontmatter fences", code="unsafe_text")
    return text


def clean_identity_text(value: object, *, lower: bool = False) -> str:
    """Strip an identity field (``agent`` / ``source_app`` / ``source_session``).

    Only real ``str`` values are accepted; any other type (``None``, ``int``,
    ``list``, ``bytes``, ``bool``...) normalises to ``""`` so callers reject it
    exactly like a missing / blank value instead of ``str()``-coercing it.
    """

    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    return cleaned.lower() if lower else cleaned


def is_path_like_app(value: str) -> bool:
    """memory-write-v1 §3.1: ``source_app`` containing ``/``, ``\\``, ``..`` or NUL is invalid."""

    return "/" in value or "\\" in value or ".." in value or "\x00" in value


def parse_scope(scope: object) -> tuple[str, str | None]:
    """Parse ``base | capability:<x> | agent:<name>`` into ``(kind, target)``."""

    if not isinstance(scope, str):
        raise MetaRuleError("scope must be a string", code="scope")
    cleaned = scope.strip()
    if cleaned == "base":
        return ("base", None)
    for kind in ("capability", "agent"):
        prefix = kind + ":"
        if cleaned.startswith(prefix):
            target = cleaned[len(prefix) :]
            if not _SCOPE_TOKEN_RE.fullmatch(target):
                raise MetaRuleError(
                    f"scope {kind} target must match {_SCOPE_TOKEN_RE.pattern}", code="scope"
                )
            return (kind, target)
    raise MetaRuleError(
        "scope must be 'base', 'capability:<x>', or 'agent:<name>'", code="scope"
    )


def evidence_prefix_kind(pointer: object) -> str:
    """Return prefix class (``raw|link|observation|chat|generated|vault_ref``) or ``""``."""

    if not isinstance(pointer, str):
        return ""
    stripped = pointer.strip()
    lowered = stripped.lower()
    if not stripped or _CONTROL_CHAR_RE.search(stripped):
        return ""
    checks: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("observation", OBSERVATION_EVIDENCE_PREFIXES),
        ("chat", CHAT_EVIDENCE_PREFIXES),
        ("generated", GENERATED_EVIDENCE_PREFIXES),
        ("link", LINK_EVIDENCE_PREFIXES),
        ("raw", RAW_EVIDENCE_PREFIXES),
        ("vault_ref", VAULT_REF_PREFIXES),
    )
    for label, prefixes in checks:
        for prefix in prefixes:
            if lowered.startswith(prefix):
                rest = stripped[len(prefix) :].strip()
                if not rest:
                    return ""
                if prefix == "mem:" and parse_memory_ref("mem:" + rest) is None:
                    return ""
                if prefix == "kh:" and parse_note_ref("kh:" + rest) is None:
                    return ""
                return label
    return ""


def normalize_expires(value: object) -> str | None:
    """Validate and normalize ``expires`` (``YYYY-MM-DD`` or ISO datetime) to string or ``None``."""

    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise MetaRuleError("expires datetime must include a timezone", code="expires")
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                return date.fromisoformat(text).isoformat()
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise MetaRuleError("expires must be an ISO date or datetime", code="expires") from exc
        if parsed.tzinfo is None:
            raise MetaRuleError("expires datetime must include a timezone", code="expires")
        return text
    raise MetaRuleError("expires must be an ISO date/datetime or null", code="expires")


def _normalize_string_tuple(value: object, *, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise MetaRuleError(f"{field} must be a list of strings", code="field")
    items: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw.strip():
            raise MetaRuleError(f"{field} entries must be non-empty strings", code="field")
        text = _check_safe_text(raw.strip(), field=field)
        items.append(text)
    return tuple(items)


def _freeze_mapping(value: object) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise MetaRuleError("causal_record must be a mapping or null", code="field")
    frozen: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise MetaRuleError("causal_record keys must be non-empty strings", code="field")
        frozen[key] = copy.deepcopy(item)
    return MappingProxyType(frozen)


@dataclass(frozen=True, slots=True)
class MetaRule:
    """Validated ``memfw-meta-rule/1`` entry."""

    id: str
    scope: str
    section: str
    effect: str
    rule: str
    rationale: str
    evidence: tuple[str, ...]
    epistemic: str
    causal: str
    privacy: str
    priority: int = DEFAULT_PRIORITY
    schema: str = META_RULE_SCHEMA
    causal_record: Mapping[str, Any] | None = None
    limitations: tuple[str, ...] = ()
    recheck_when: tuple[str, ...] = ()
    invalidated_when: tuple[str, ...] = ()
    until_fixed: str | None = None
    expires: str | None = None

    def __post_init__(self) -> None:
        if self.schema != META_RULE_SCHEMA:
            raise MetaRuleError(f"schema must be {META_RULE_SCHEMA!r}", code="schema")
        if type(self.id) is not str or not MEMORY_ID_RE.fullmatch(self.id):
            raise MetaRuleError("id must match memory id pattern", code="field")
        kind, target = parse_scope(self.scope)
        canonical_scope = "base" if kind == "base" else f"{kind}:{target}"
        object.__setattr__(self, "scope", canonical_scope)
        if type(self.section) is not str or self.section not in RULE_SECTIONS:
            raise MetaRuleError(
                f"section must be one of: {', '.join(RULE_SECTIONS)}", code="section"
            )
        if self.effect != META_EFFECT_NARROW:
            raise MetaRuleError(
                f"effect must be {META_EFFECT_NARROW!r}; widening rules are forbidden",
                code="effect",
            )
        if type(self.rule) is not str or not self.rule.strip():
            raise MetaRuleError("rule must be a non-empty string", code="field")
        rule_text = _check_safe_text(self.rule.strip(), field="rule")
        if len(rule_text) > MAX_RULE_CHARS:
            raise MetaRuleError(
                f"rule exceeds {MAX_RULE_CHARS} chars ({len(rule_text)})", code="rule_length"
            )
        object.__setattr__(self, "rule", rule_text)
        if type(self.rationale) is not str or not self.rationale.strip():
            raise MetaRuleError("rationale must be a non-empty string", code="field")
        rationale_text = _check_safe_text(self.rationale.strip(), field="rationale")
        if len(rationale_text) > MAX_RATIONALE_CHARS:
            raise MetaRuleError(
                f"rationale exceeds {MAX_RATIONALE_CHARS} chars", code="field"
            )
        object.__setattr__(self, "rationale", rationale_text)
        evidence_seq = self.evidence
        if isinstance(evidence_seq, str) or not isinstance(evidence_seq, Sequence):
            raise MetaRuleError("evidence must be a non-empty list of pointers", code="evidence")
        cleaned_evidence: list[str] = []
        for item in evidence_seq:
            if not isinstance(item, str) or not evidence_prefix_kind(item):
                raise MetaRuleError(
                    f"evidence pointer must use an existing kernel/vault prefix: {item!r}",
                    code="evidence",
                )
            cleaned_evidence.append(_check_safe_text(item.strip(), field="evidence"))
        if not cleaned_evidence:
            raise MetaRuleError("evidence must contain at least one pointer", code="evidence")
        object.__setattr__(self, "evidence", tuple(cleaned_evidence))
        if type(self.epistemic) is not str or self.epistemic not in EPISTEMIC_VALUES:
            raise MetaRuleError(
                f"epistemic must be one of: {', '.join(EPISTEMIC_VALUES)}", code="epistemic"
            )
        if type(self.causal) is not str or self.causal not in CAUSAL_VALUES:
            raise MetaRuleError(
                f"causal must be one of: {', '.join(CAUSAL_VALUES)}", code="causal"
            )
        if type(self.privacy) is not str or self.privacy not in META_PRIVACY_VALUES:
            raise MetaRuleError(
                f"privacy must be one of: {', '.join(META_PRIVACY_VALUES)}", code="privacy"
            )
        if type(self.priority) is not int or not (MIN_PRIORITY <= self.priority <= MAX_PRIORITY):
            raise MetaRuleError(
                f"priority must be an integer between {MIN_PRIORITY} and {MAX_PRIORITY}",
                code="priority",
            )
        object.__setattr__(self, "causal_record", _freeze_mapping(self.causal_record))
        object.__setattr__(
            self, "limitations", _normalize_string_tuple(self.limitations, field="limitations")
        )
        object.__setattr__(
            self, "recheck_when", _normalize_string_tuple(self.recheck_when, field="recheck_when")
        )
        object.__setattr__(
            self,
            "invalidated_when",
            _normalize_string_tuple(self.invalidated_when, field="invalidated_when"),
        )
        if self.until_fixed is not None:
            if type(self.until_fixed) is not str or not self.until_fixed.strip():
                raise MetaRuleError("until_fixed must be a non-empty string or null", code="field")
            object.__setattr__(
                self, "until_fixed", _check_safe_text(self.until_fixed.strip(), field="until_fixed")
            )
        object.__setattr__(self, "expires", normalize_expires(self.expires))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> MetaRule:
        """Strictly build a :class:`MetaRule` from a frontmatter mapping."""

        if not isinstance(raw, Mapping):
            raise MetaRuleError("rule document must be a mapping", code="field")
        keys = {str(key) for key in raw}
        unknown = sorted(keys - ALL_RULE_FIELDS)
        if unknown:
            raise MetaRuleError(
                f"unknown meta-rule field(s): {', '.join(unknown)}", code="field"
            )
        missing = sorted(REQUIRED_RULE_FIELDS - keys)
        if missing:
            raise MetaRuleError(
                f"missing required meta-rule field(s): {', '.join(missing)}", code="field"
            )
        return cls(
            schema=raw["schema"],
            id=raw["id"],
            scope=raw["scope"],
            section=raw["section"],
            effect=raw["effect"],
            rule=raw["rule"],
            rationale=raw["rationale"],
            evidence=raw["evidence"],
            epistemic=raw["epistemic"],
            causal=raw["causal"],
            privacy=raw["privacy"],
            priority=raw["priority"],
            causal_record=raw.get("causal_record"),
            limitations=raw.get("limitations") or (),
            recheck_when=raw.get("recheck_when") or (),
            invalidated_when=raw.get("invalidated_when") or (),
            until_fixed=raw.get("until_fixed"),
            expires=raw.get("expires"),
        )

    def scope_kind(self) -> tuple[str, str | None]:
        return parse_scope(self.scope)

    def matches_agent(self, agent: str, capabilities: Collection[str] = ()) -> bool:
        """Whether this rule applies to ``agent`` with ``capabilities``."""

        kind, target = self.scope_kind()
        if kind == "base":
            return True
        if kind == "agent":
            return target == clean_identity_text(agent, lower=True)
        # Fail closed: non-string capability items never unlock a capability rule.
        return target in {
            item.strip().lower() for item in (capabilities or ()) if isinstance(item, str)
        }

    def has_raw_evidence(self) -> bool:
        return any(evidence_prefix_kind(ptr) == "raw" for ptr in self.evidence)

    def memory_refs(self) -> tuple[str, ...]:
        """Memory ids referenced via ``mem:<id>`` in ``evidence``."""

        ids: list[str] = []
        for pointer in self.evidence:
            parsed = parse_memory_ref(pointer)
            if parsed is not None and parsed[0] not in ids:
                ids.append(parsed[0])
        return tuple(ids)

    def note_refs(self) -> tuple[str, ...]:
        """Canonical ``kh:`` pointers referenced in ``evidence``."""

        refs: list[str] = []
        for pointer in self.evidence:
            if pointer.startswith("kh:") and parse_note_ref(pointer) is not None:
                if pointer not in refs:
                    refs.append(pointer)
        return tuple(refs)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "id": self.id,
            "scope": self.scope,
            "section": self.section,
            "effect": self.effect,
            "rule": self.rule,
            "rationale": self.rationale,
            "evidence": list(self.evidence),
            "epistemic": self.epistemic,
            "causal": self.causal,
            "causal_record": dict(self.causal_record) if self.causal_record is not None else None,
            "limitations": list(self.limitations),
            "recheck_when": list(self.recheck_when),
            "invalidated_when": list(self.invalidated_when),
            "until_fixed": self.until_fixed,
            "expires": self.expires,
            "privacy": self.privacy,
            "priority": self.priority,
        }


__all__ = [
    "ALL_EVIDENCE_PREFIXES",
    "ALL_RULE_FIELDS",
    "CHAT_EVIDENCE_PREFIXES",
    "CLI_BYTES_BUDGET",
    "DEFAULT_META_GET_TOKENS",
    "DEFAULT_PRIORITY",
    "GENERATED_EVIDENCE_PREFIXES",
    "HUB_BYTES_BUDGET",
    "LINK_EVIDENCE_PREFIXES",
    "MANUAL_BYTES_BUDGET",
    "MAX_META_GET_TOKENS",
    "MAX_PRIORITY",
    "MAX_RATIONALE_CHARS",
    "MAX_RULE_CHARS",
    "META_DOC_SCHEMA",
    "META_DOC_SECTIONS",
    "META_EFFECTS",
    "META_EFFECT_NARROW",
    "META_PRIVACY_VALUES",
    "META_RENDERER_VERSION",
    "META_RULE_SCHEMA",
    "MIN_PRIORITY",
    "OBSERVATION_EVIDENCE_PREFIXES",
    "OPTIONAL_RULE_FIELDS",
    "RAW_EVIDENCE_PREFIXES",
    "REQUIRED_RULE_FIELDS",
    "RULE_SECTIONS",
    "VAULT_REF_PREFIXES",
    "MetaRule",
    "MetaRuleError",
    "clean_identity_text",
    "evidence_prefix_kind",
    "is_path_like_app",
    "normalize_expires",
    "parse_scope",
]
