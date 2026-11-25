"""Writeback loop: unasserted directory catalog, asserted writeback, and meta-feedback."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import yaml
from yaml.nodes import Node

from memfw.core.epistemic import CAUSAL_VALUES, EPISTEMIC_VALUES, evidence_source_class
from memfw.ports.meta_rule import (
    META_PRIVACY_VALUES,
    MetaRule,
    MetaRuleError,
    clean_identity_text,
    evidence_prefix_kind,
    is_path_like_app,
)
from memfw.ports.refs import note_ref, parse_memory_ref, parse_note_ref
from memfw.ports.types import MEMORY_ID_RE

from .rules import ParsedRuleFile

CATALOG_SCHEMA: Final = "memfw-directory-catalog/1"
WRITEBACK_CANDIDATE_SCHEMA: Final = "memfw-writeback-candidate/1"
META_FEEDBACK_SCHEMA: Final = "memfw-meta-feedback/1"

DEFAULT_WRITEBACK_MAX_PER_SESSION: Final = 3
MAX_WRITEBACK_BODY_CHARS: Final = 1500
MAX_FEEDBACK_DETAIL_CHARS: Final = 1000


class _SingleLine(str):
    pass


class _SafeCandidateDumper(yaml.SafeDumper):
    pass


def _represent_single_line(dumper: yaml.SafeDumper, data: _SingleLine) -> Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style='"')


_SafeCandidateDumper.add_representer(_SingleLine, _represent_single_line)


def _single_line_yaml(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _single_line_yaml(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_single_line_yaml(item) for item in value]
    if isinstance(value, str):
        return _SingleLine(value)
    return value


def _render_candidate_markdown(frontmatter: Mapping[str, Any], *, title: str, body: str) -> str:
    dumped = yaml.dump(
        _single_line_yaml(dict(frontmatter)),
        Dumper=_SafeCandidateDumper,
        allow_unicode=True,
        sort_keys=False,
    ).rstrip()
    clean_body = body.strip()
    if not clean_body.startswith("# "):
        clean_body = f"# {title}\n\n{clean_body}" if clean_body else f"# {title}"
    return f"---\n{dumped}\n---\n\n{clean_body}\n"


def _canonical_kh(raw: str) -> str:
    parsed = parse_note_ref(raw.strip()) if isinstance(raw, str) else None
    if parsed is None:
        raise MetaRuleError(f"invalid kh: note reference: {raw!r}", code="invalid_kh_ref")
    return note_ref(*parsed)


@dataclass(frozen=True, slots=True)
class AppVisibilityRule:
    """Mirrors ``conversation_share.apps.<app>`` without importing ``memfw.conversations``."""

    readable: bool = True
    can_read: bool | tuple[str, ...] = True


@dataclass(frozen=True, slots=True)
class CatalogVisibilityPolicy:
    """Fail-closed visibility filter matching ``conversation_share`` semantics."""

    enabled: bool = False
    default: AppVisibilityRule = AppVisibilityRule()
    apps: Mapping[str, AppVisibilityRule] = None  # type: ignore[assignment]
    optout: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.apps is None:
            object.__setattr__(self, "apps", {})

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> CatalogVisibilityPolicy:
        if not config:
            return cls(enabled=False)
        share = config.get("conversation_share")
        if share is None:
            share = {}
        if not isinstance(share, Mapping):
            raise MetaRuleError("conversation_share must be a mapping", code="field")
        enabled = share.get("enabled", False)
        if not isinstance(enabled, bool):
            raise MetaRuleError("conversation_share.enabled must be boolean", code="field")
        default_rule = _parse_app_rule(share.get("default"), AppVisibilityRule())
        raw_apps = share.get("apps") or {}
        if not isinstance(raw_apps, Mapping):
            raise MetaRuleError("conversation_share.apps must be a mapping", code="field")
        apps = {
            str(name).strip().lower(): _parse_app_rule(rule_raw, default_rule)
            for name, rule_raw in raw_apps.items()
        }
        optout_section = config.get("conversation_optout") or {}
        optout_raw = (
            optout_section.get("agents") if isinstance(optout_section, Mapping) else ()
        ) or ()
        optout = frozenset(str(item).strip().lower() for item in optout_raw if str(item).strip())
        return cls(enabled=enabled, default=default_rule, apps=apps, optout=optout)

    def _rule_for(self, app: str) -> AppVisibilityRule:
        return self.apps.get(app.strip().lower(), self.default)

    def source_readable(self, source_app: str) -> bool:
        clean = source_app.strip().lower()
        if not clean or clean in self.optout:
            return False
        return self._rule_for(clean).readable

    def can_viewer_read_app(self, viewer_app: str, source_app: str) -> bool:
        viewer = viewer_app.strip().lower()
        source = source_app.strip().lower()
        if not viewer or not source:
            return False
        if viewer in self.optout or not self.source_readable(source):
            return False
        if viewer == source:
            return True
        if not self.enabled:
            return False
        can_read = self._rule_for(viewer).can_read
        if can_read is False:
            return False
        if can_read is True:
            return True
        return source in can_read


def _parse_app_rule(raw: Any, base: AppVisibilityRule) -> AppVisibilityRule:
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        raise MetaRuleError("app visibility rule must be a mapping", code="field")
    readable = raw.get("readable", base.readable)
    can_read_raw = raw.get("can_read", base.can_read)
    if not isinstance(readable, bool):
        raise MetaRuleError("readable must be boolean", code="field")
    can_read: bool | tuple[str, ...]
    if isinstance(can_read_raw, bool):
        can_read = can_read_raw
    elif isinstance(can_read_raw, list | tuple):
        can_read = tuple(
            sorted({str(item).strip().lower() for item in can_read_raw if str(item).strip()})
        )
    else:
        raise MetaRuleError("can_read must be bool or list", code="field")
    return AppVisibilityRule(readable=readable, can_read=can_read)


@dataclass(frozen=True, slots=True)
class CatalogSearchEvent:
    """One search/usage observation tying a ``kh:`` note segment to query keywords."""

    kh_ref: str
    query_terms: tuple[str, ...]
    source_app: str
    session_ref: str = ""
    #: Defaults to ``local-private``: never leaked cross-app unless explicitly shared/public.
    privacy: str = "local-private"

    def __post_init__(self) -> None:
        object.__setattr__(self, "kh_ref", _canonical_kh(self.kh_ref))
        clean_terms = tuple(
            " ".join(str(term).split())
            for term in self.query_terms
            if isinstance(term, str) and term.strip()
        )
        object.__setattr__(self, "query_terms", clean_terms)
        # §4.1 fail-closed: non-string source_app is rejected like a blank one.
        clean_app = clean_identity_text(self.source_app, lower=True)
        if not clean_app:
            raise MetaRuleError(
                "source_app required on CatalogSearchEvent (non-empty string)", code="field"
            )
        object.__setattr__(self, "source_app", clean_app)
        object.__setattr__(self, "session_ref", str(self.session_ref or "").strip())
        priv = str(self.privacy or "local-private").strip().lower()
        if priv not in ("public", "shared", "local-private"):
            priv = "local-private"
        object.__setattr__(self, "privacy", priv)


@dataclass(frozen=True, slots=True)
class CatalogCitation:
    """A ``cites`` or rule/session reference to a ``kh:`` note segment."""

    kh_ref: str
    source_kind: Literal["memory", "meta_rule", "session"]
    source_id: str
    source_app: str = ""
    privacy: str = "shared"

    def __post_init__(self) -> None:
        object.__setattr__(self, "kh_ref", _canonical_kh(self.kh_ref))
        if self.source_kind not in ("memory", "meta_rule", "session"):
            raise MetaRuleError(f"invalid citation source_kind: {self.source_kind!r}", code="field")
        clean_id = str(self.source_id or "").strip()
        if not clean_id:
            raise MetaRuleError("source_id required on CatalogCitation", code="field")
        object.__setattr__(self, "source_id", clean_id)
        # Non-string source_app degrades to "" (never visible cross-app / as own app).
        object.__setattr__(self, "source_app", clean_identity_text(self.source_app, lower=True))
        priv = str(self.privacy or "local-private").strip().lower()
        if priv not in ("public", "shared", "local-private"):
            priv = "local-private"
        object.__setattr__(self, "privacy", priv)


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One unasserted directory catalog entry for a ``kh:`` note segment."""

    kh_ref: str
    search_terms: tuple[tuple[str, int], ...]
    used_by_memories: tuple[str, ...]
    used_by_rules: tuple[str, ...]
    used_by_sessions: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "kh_ref": self.kh_ref,
            "search_terms": [{"term": term, "count": count} for term, count in self.search_terms],
            "used_by": {
                "memories": list(self.used_by_memories),
                "rules": list(self.used_by_rules),
                "sessions": list(self.used_by_sessions),
            },
        }


@dataclass(frozen=True, slots=True)
class DirectoryCatalog:
    """Rebuildable, unasserted directory projection (no review required)."""

    viewer_app: str
    entries: tuple[CatalogEntry, ...]
    catalog_version: str
    schema: str = CATALOG_SCHEMA
    authority: bool = False

    def entry(self, kh_ref: str) -> CatalogEntry | None:
        canonical = _canonical_kh(kh_ref)
        for item in self.entries:
            if item.kh_ref == canonical:
                return item
        return None

    def suggest_terms(self, kh_ref: str) -> tuple[str, ...]:
        found = self.entry(kh_ref)
        if found is None:
            return ()
        return tuple(term for term, _ in found.search_terms)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "authority": self.authority,
            "viewer_app": self.viewer_app,
            "catalog_version": self.catalog_version,
            "entries": [item.as_dict() for item in self.entries],
        }


def citations_from_rules(
    rules: Sequence[MetaRule | ParsedRuleFile],
) -> tuple[CatalogCitation, ...]:
    """Extract ``CatalogCitation`` records from meta rules referencing ``kh:`` pointers."""

    out: list[CatalogCitation] = []
    for item in rules:
        rule = item.rule if isinstance(item, ParsedRuleFile) else item
        for kh_ptr in rule.note_refs():
            out.append(
                CatalogCitation(
                    kh_ref=kh_ptr,
                    source_kind="meta_rule",
                    source_id=rule.id,
                    privacy=rule.privacy,
                )
            )
    return tuple(out)


def _event_visible(
    event: CatalogSearchEvent,
    *,
    viewer_app: str,
    policy: CatalogVisibilityPolicy,
    include_own_local_private: bool,
    clearance: Collection[str] | None,
) -> bool:
    viewer = viewer_app.strip().lower()
    if not policy.can_viewer_read_app(viewer, event.source_app):
        return False
    if event.privacy == "local-private":
        if viewer != event.source_app or not include_own_local_private:
            return False
    if clearance is not None and event.privacy not in clearance:
        return False
    return True


def build_directory_catalog(
    events: Sequence[CatalogSearchEvent] = (),
    citations: Sequence[CatalogCitation] = (),
    *,
    viewer_app: str,
    share_config: Mapping[str, Any] | None = None,
    include_own_local_private: bool = False,
    clearance: Collection[str] | None = None,
) -> DirectoryCatalog:
    """Build a filtered, deterministic, unasserted ``kh:`` directory catalog."""

    clean_viewer = clean_identity_text(viewer_app, lower=True)
    if not clean_viewer:
        raise MetaRuleError("viewer_app is required (non-empty string)", code="field")
    policy = CatalogVisibilityPolicy.from_config(share_config)
    allowed_levels = {lvl.strip().lower() for lvl in clearance} if clearance is not None else None

    terms_by_kh: dict[str, Counter[str]] = defaultdict(Counter)
    memories_by_kh: dict[str, set[str]] = defaultdict(set)
    rules_by_kh: dict[str, set[str]] = defaultdict(set)
    sessions_by_kh: dict[str, set[str]] = defaultdict(set)

    for event in events:
        if not _event_visible(
            event,
            viewer_app=clean_viewer,
            policy=policy,
            include_own_local_private=include_own_local_private,
            clearance=allowed_levels,
        ):
            continue
        terms_by_kh[event.kh_ref].update(event.query_terms)
        if event.session_ref:
            sessions_by_kh[event.kh_ref].add(event.session_ref)

    for citation in citations:
        if allowed_levels is not None and citation.privacy not in allowed_levels:
            continue
        if citation.privacy == "local-private":
            if not (
                include_own_local_private
                and citation.source_app
                and citation.source_app == clean_viewer
            ):
                continue
        if citation.source_kind == "memory":
            parsed_mem = parse_memory_ref(citation.source_id)
            mem_label = (
                f"mem:{parsed_mem[0]}" if parsed_mem is not None else f"mem:{citation.source_id}"
            )
            if citation.source_id.startswith("mem:"):
                mem_label = citation.source_id
            memories_by_kh[citation.kh_ref].add(mem_label)
        elif citation.source_kind == "meta_rule":
            rule_label = (
                citation.source_id
                if citation.source_id.startswith("meta:")
                else f"meta:{citation.source_id}"
            )
            rules_by_kh[citation.kh_ref].add(rule_label)
        else:
            if not citation.source_app or not policy.can_viewer_read_app(
                clean_viewer, citation.source_app
            ):
                continue
            sessions_by_kh[citation.kh_ref].add(citation.source_id)

    all_refs = sorted(
        set(terms_by_kh) | set(memories_by_kh) | set(rules_by_kh) | set(sessions_by_kh)
    )
    entries: list[CatalogEntry] = []
    for ref in all_refs:
        ranked_terms = tuple(
            sorted(terms_by_kh[ref].items(), key=lambda pair: (-pair[1], pair[0]))
        )
        entries.append(
            CatalogEntry(
                kh_ref=ref,
                search_terms=ranked_terms,
                used_by_memories=tuple(sorted(memories_by_kh[ref])),
                used_by_rules=tuple(sorted(rules_by_kh[ref])),
                used_by_sessions=tuple(sorted(sessions_by_kh[ref])),
            )
        )
    digest_bytes = json.dumps(
        [item.as_dict() for item in entries],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    return DirectoryCatalog(
        viewer_app=clean_viewer,
        entries=tuple(entries),
        catalog_version=hashlib.sha256(digest_bytes).hexdigest(),
    )


@dataclass(frozen=True, slots=True)
class WritebackCandidateRequest:
    """Input to the asserted knowledge-base writeback candidate builder (§6.2)."""

    title: str
    body: str
    evidence: Sequence[str]
    source_app: str
    source_session: str
    epistemic: str = "inference"
    causal: str = "none"
    privacy: str = "shared"
    used_in_answer: bool = False
    dedup_checked: bool = False
    reusable: bool = False
    single_fact: bool = True
    tags: Sequence[str] = ()
    related: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class WritebackCandidatePayload:
    """Staged-ready candidate payload (never authoritative, never directly mutates vault)."""

    candidate_id: str
    frontmatter: dict[str, Any]
    markdown: str
    kh_refs: tuple[str, ...]
    schema: str = WRITEBACK_CANDIDATE_SCHEMA
    candidate_type: str = "remember"
    authority: bool = False


@dataclass(frozen=True, slots=True)
class WritebackBuildResult:
    """Outcome of :func:`build_writeback_candidate`."""

    accepted: bool
    reason: str
    candidate: WritebackCandidatePayload | None = None


class WritebackSessionTracker:
    """In-memory per-session writeback counter enforcing session caps."""

    def __init__(self, *, max_per_session: int = DEFAULT_WRITEBACK_MAX_PER_SESSION) -> None:
        if type(max_per_session) is not int or max_per_session < 0:
            raise MetaRuleError("max_per_session must be a non-negative integer", code="field")
        self.max_per_session = max_per_session
        self._counts: dict[str, int] = {}

    def count(self, source_session: str) -> int:
        return self._counts.get(source_session, 0)

    def remaining(self, source_session: str) -> int:
        return max(0, self.max_per_session - self.count(source_session))

    def record(self, source_session: str) -> int:
        updated = self.count(source_session) + 1
        self._counts[source_session] = updated
        return updated


def build_writeback_candidate(
    request: WritebackCandidateRequest,
    *,
    tracker: WritebackSessionTracker | None = None,
    max_per_session: int = DEFAULT_WRITEBACK_MAX_PER_SESSION,
    existing_titles: Collection[str] = (),
    existing_kh_refs: Collection[str] = (),
) -> WritebackBuildResult:
    """Validate §6.2 conditions and build an asserted writeback memory candidate."""

    if not request.used_in_answer:
        return WritebackBuildResult(accepted=False, reason="not_used_in_answer")
    if not request.dedup_checked:
        return WritebackBuildResult(accepted=False, reason="dedup_not_checked")
    if not request.reusable:
        return WritebackBuildResult(accepted=False, reason="not_reusable")
    if not request.single_fact:
        return WritebackBuildResult(accepted=False, reason="multiple_facts")

    privacy = str(request.privacy or "").strip().lower()
    if privacy not in META_PRIVACY_VALUES:
        return WritebackBuildResult(accepted=False, reason="disallowed_privacy")

    # §4.2 + CONVENTIONS §6.1: non-string identity is rejected like null/blank.
    source_app = clean_identity_text(request.source_app, lower=True)
    source_session = clean_identity_text(request.source_session)
    if not source_app or not source_session:
        return WritebackBuildResult(accepted=False, reason="missing_source_identity")
    # memory-write-v1 §3.1: source_app with "/", "\\", ".." or NUL is rejected for any
    # memory candidate (contract preamble: every candidate path stages under _candidates/).
    if is_path_like_app(source_app):
        return WritebackBuildResult(accepted=False, reason="invalid_source_app")

    title = " ".join(str(request.title or "").split())
    if not title:
        return WritebackBuildResult(accepted=False, reason="missing_title")
    body = str(request.body or "").strip()
    if not body:
        return WritebackBuildResult(accepted=False, reason="body_empty")
    if len(body) > MAX_WRITEBACK_BODY_CHARS:
        return WritebackBuildResult(accepted=False, reason="body_too_long")

    norm_titles = {
        " ".join(str(item).split()).lower() for item in existing_titles if str(item).strip()
    }
    if title.lower() in norm_titles:
        return WritebackBuildResult(accepted=False, reason="duplicate")

    kh_refs: list[str] = []
    cleaned_evidence: list[str] = []
    for raw_ptr in request.evidence:
        if not isinstance(raw_ptr, str) or not evidence_prefix_kind(raw_ptr):
            return WritebackBuildResult(accepted=False, reason="invalid_evidence_prefix")
        ptr = raw_ptr.strip()
        cleaned_evidence.append(ptr)
        if ptr.lower().startswith("kh:"):
            parsed = parse_note_ref(ptr)
            if parsed is None:
                return WritebackBuildResult(accepted=False, reason="invalid_kh_ref")
            canonical = note_ref(*parsed)
            if canonical not in kh_refs:
                kh_refs.append(canonical)
    if not kh_refs:
        return WritebackBuildResult(accepted=False, reason="missing_kh_evidence")

    norm_existing_kh = {
        note_ref(*parsed)
        for item in existing_kh_refs
        if isinstance(item, str) and (parsed := parse_note_ref(item.strip())) is not None
    }
    if any(ref in norm_existing_kh for ref in kh_refs):
        return WritebackBuildResult(accepted=False, reason="duplicate")

    epistemic = str(request.epistemic or "").strip().lower()
    causal = str(request.causal or "").strip().lower()
    if epistemic not in EPISTEMIC_VALUES:
        return WritebackBuildResult(accepted=False, reason="invalid_epistemic")
    if causal not in CAUSAL_VALUES:
        return WritebackBuildResult(accepted=False, reason="invalid_causal")
    if causal == "verified":
        return WritebackBuildResult(accepted=False, reason="causal_verified_forbidden")

    classes = [evidence_source_class(ptr) for ptr in cleaned_evidence]
    has_raw = "raw" in classes
    if not has_raw:
        if epistemic == "fact":
            return WritebackBuildResult(accepted=False, reason="fact_requires_raw_evidence")
        if causal == "hypothesis":
            return WritebackBuildResult(accepted=False, reason="hypothesis_requires_raw_evidence")

    effective_tracker = tracker if tracker is not None else WritebackSessionTracker(
        max_per_session=max_per_session
    )
    if effective_tracker.count(source_session) >= effective_tracker.max_per_session:
        return WritebackBuildResult(accepted=False, reason="session_cap_exceeded")

    effective_tracker.record(source_session)
    digest_input = json.dumps(
        {
            "title": title,
            "body": body,
            "kh_refs": kh_refs,
            "source_app": source_app,
            "source_session": source_session,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    candidate_id = "wb-" + hashlib.sha256(digest_input).hexdigest()[:16]
    frontmatter: dict[str, Any] = {
        "schema": WRITEBACK_CANDIDATE_SCHEMA,
        "candidate_id": candidate_id,
        "type": "candidate",
        "lifecycle": "active",
        "authority": False,
        "title": title,
        "privacy": privacy,
        "epistemic": epistemic,
        "causal": causal,
        "evidence": cleaned_evidence,
        "kh_refs": kh_refs,
        "tags": [str(tag).strip() for tag in request.tags if str(tag).strip()],
        "related": [str(rel).strip() for rel in request.related if str(rel).strip()],
        "source_app": source_app,
        "source_session": source_session,
    }
    markdown = _render_candidate_markdown(frontmatter, title=title, body=body)
    payload = WritebackCandidatePayload(
        candidate_id=candidate_id,
        frontmatter=frontmatter,
        markdown=markdown,
        kh_refs=tuple(kh_refs),
    )
    return WritebackBuildResult(accepted=True, reason="accepted", candidate=payload)


@dataclass(frozen=True, slots=True)
class MetaFeedbackCandidate:
    """Candidate payload generated when a rule is rejected or fails in practice.

    Agents NEVER mutate ``meta/rules/<id>.md`` directly; they emit a
    ``meta-feedback`` memory candidate for human review.
    """

    candidate_id: str
    rule_id: str
    rejection_reason: str
    source_app: str
    source_session: str
    evidence: tuple[str, ...]
    privacy: str
    frontmatter: dict[str, Any]
    markdown: str
    schema: str = META_FEEDBACK_SCHEMA
    candidate_type: str = "meta-feedback"
    authority: bool = False
    mutates_rule: bool = False
    target_rule_path: None = None


def build_meta_feedback_candidate(
    rule_id: str,
    rejection_reason: str,
    *,
    source_app: str,
    source_session: str,
    evidence: Sequence[str] = (),
    detail: str = "",
    privacy: str = "shared",
) -> MetaFeedbackCandidate:
    """Generate a non-authoritative ``meta-feedback`` candidate for a rejected/disputed rule."""

    clean_rule_id = str(rule_id or "").strip()
    if not MEMORY_ID_RE.fullmatch(clean_rule_id):
        raise MetaRuleError("rule_id must match memory id pattern", code="field")
    clean_reason = " ".join(str(rejection_reason or "").split())
    if not clean_reason:
        raise MetaRuleError("rejection_reason must be non-empty", code="field")
    # §4.3 + CONVENTIONS §6.1: non-string identity is rejected like null/blank.
    clean_app = clean_identity_text(source_app, lower=True)
    clean_session = clean_identity_text(source_session)
    if not clean_app or not clean_session:
        raise MetaRuleError(
            "source_app and source_session are required (non-empty strings)", code="field"
        )
    clean_privacy = str(privacy or "").strip().lower()
    if clean_privacy not in META_PRIVACY_VALUES:
        raise MetaRuleError(
            f"meta-feedback privacy must be one of: {', '.join(META_PRIVACY_VALUES)}",
            code="privacy",
        )
    cleaned_evidence: list[str] = []
    for ptr in evidence:
        if not isinstance(ptr, str) or not evidence_prefix_kind(ptr):
            raise MetaRuleError(f"invalid feedback evidence pointer: {ptr!r}", code="evidence")
        cleaned_evidence.append(ptr.strip())
    clean_detail = str(detail or "").strip()
    if len(clean_detail) > MAX_FEEDBACK_DETAIL_CHARS:
        clean_detail = clean_detail[: MAX_FEEDBACK_DETAIL_CHARS - 1].rstrip() + "…"

    digest_input = json.dumps(
        {
            "rule_id": clean_rule_id,
            "reason": clean_reason,
            "app": clean_app,
            "session": clean_session,
            "evidence": cleaned_evidence,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    candidate_id = "mfb-" + hashlib.sha256(digest_input).hexdigest()[:16]
    title = f"meta-feedback: {clean_rule_id} ({clean_reason[:64]})"
    body_lines = [
        f"Rule `{clean_rule_id}` feedback: {clean_reason}",
    ]
    if clean_detail:
        body_lines.append("")
        body_lines.append(clean_detail)
    body = "\n".join(body_lines)
    frontmatter: dict[str, Any] = {
        "schema": META_FEEDBACK_SCHEMA,
        "candidate_id": candidate_id,
        "type": "candidate",
        "candidate_type": "meta-feedback",
        "lifecycle": "active",
        "authority": False,
        "mutates_rule": False,
        "rule_id": clean_rule_id,
        "rejection_reason": clean_reason,
        "privacy": clean_privacy,
        "epistemic": "inference",
        "causal": "none",
        "evidence": cleaned_evidence,
        "source_app": clean_app,
        "source_session": clean_session,
    }
    markdown = _render_candidate_markdown(frontmatter, title=title, body=body)
    return MetaFeedbackCandidate(
        candidate_id=candidate_id,
        rule_id=clean_rule_id,
        rejection_reason=clean_reason,
        source_app=clean_app,
        source_session=clean_session,
        evidence=tuple(cleaned_evidence),
        privacy=clean_privacy,
        frontmatter=frontmatter,
        markdown=markdown,
    )


@dataclass(frozen=True, slots=True)
class RuleRevisionProposalStub:
    """Read-only human review stub aggregated from repeated ``meta-feedback`` candidates."""

    rule_id: str
    feedback_count: int
    reasons: tuple[str, ...]
    evidence: tuple[str, ...]
    authority: bool = False
    action: str = "human_review_required"


def aggregate_meta_feedback(
    feedback_items: Sequence[MetaFeedbackCandidate],
    *,
    min_feedback: int = 2,
) -> tuple[RuleRevisionProposalStub, ...]:
    """Summarize repeated ``meta-feedback`` per ``rule_id`` without modifying any rules."""

    by_rule: dict[str, list[MetaFeedbackCandidate]] = defaultdict(list)
    for item in feedback_items:
        by_rule[item.rule_id].append(item)
    stubs: list[RuleRevisionProposalStub] = []
    for rule_id in sorted(by_rule):
        items = by_rule[rule_id]
        if len(items) < max(1, min_feedback):
            continue
        reasons = tuple(dict.fromkeys(entry.rejection_reason for entry in items))
        evidence = tuple(dict.fromkeys(ptr for entry in items for ptr in entry.evidence))
        stubs.append(
            RuleRevisionProposalStub(
                rule_id=rule_id,
                feedback_count=len(items),
                reasons=reasons,
                evidence=evidence,
            )
        )
    return tuple(stubs)


__all__ = [
    "CATALOG_SCHEMA",
    "DEFAULT_WRITEBACK_MAX_PER_SESSION",
    "MAX_FEEDBACK_DETAIL_CHARS",
    "MAX_WRITEBACK_BODY_CHARS",
    "META_FEEDBACK_SCHEMA",
    "WRITEBACK_CANDIDATE_SCHEMA",
    "AppVisibilityRule",
    "CatalogCitation",
    "CatalogEntry",
    "CatalogSearchEvent",
    "CatalogVisibilityPolicy",
    "DirectoryCatalog",
    "MetaFeedbackCandidate",
    "RuleRevisionProposalStub",
    "WritebackBuildResult",
    "WritebackCandidatePayload",
    "WritebackCandidateRequest",
    "WritebackSessionTracker",
    "aggregate_meta_feedback",
    "build_directory_catalog",
    "build_meta_feedback_candidate",
    "build_writeback_candidate",
    "citations_from_rules",
]
