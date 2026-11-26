"""Unified deterministic memory write gate and server-side frontmatter renderer (W0).

All six candidate entry paths (``remember``, ``propose``, ``import``, ``candidates``,
``dream``, ``conversation-links``) enter through this module before anything is
written to ``_candidates/``.

Design invariants:
- Pure and deterministic: no network I/O, no cloud models, no filesystem writes.
- Frontmatter is always server-rendered from structured inputs; ``---`` blocks
  inside ``content`` are neutralized as body text and never parsed as YAML.
- Zero private secret regex tables are embedded here: callers inject a
  ``secret_scanner`` (defaulting to a safe no-op; ``FakeSecretScanner`` is
  provided for tests with caller-chosen synthetic canary strings).
- Epistemic over-assertion rejection delegates solely to the injected
  ``epistemic_validator`` (defaulting to :func:`memfw.core.epistemic.validate_epistemic_write`)
  without adding stricter custom epistemic rejection rules.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

import yaml
from yaml.nodes import Node

from memfw.core.epistemic import EvidenceClass, validate_epistemic_write
from memfw.core.errors import IntegrityError
from memfw.ports.privacy import privacy_value

EntryPath = Literal[
    "remember",
    "propose",
    "import",
    "candidates",
    "dream",
    "conversation-links",
]
QuotaMode = Literal["quarantine", "reject"]
SecretScanner = Callable[[str], Sequence[str]]
EpistemicValidator = Callable[..., None]

ENTRY_PATHS: Final[tuple[EntryPath, ...]] = (
    "remember",
    "propose",
    "import",
    "candidates",
    "dream",
    "conversation-links",
)
LINT_VERSION: Final[str] = "memory-write-v1"
DEFAULT_VALIDATOR_VERSION: Final[str] = "epistemic-gate/1"
MAX_CONTENT_BYTES: Final[int] = 64 * 1024
DEFAULT_LONG_CONTENT_CHARS: Final[int] = 1500
DEFAULT_SESSION_LIMIT: Final[int] = 3
DEFAULT_DAILY_APP_LIMIT: Final[int] = 20
QUARANTINE_TTL_DAYS: Final[int] = 30

LINT_FLAGS: Final[tuple[str, ...]] = (
    "missing_title",
    "missing_fields",
    "too_long",
    "transient_pattern",
    "multi_fact",
    "host_or_path_canary",
    "duplicate_title",
    "duplicate_kh_ref",
    "fact_without_raw_evidence",
    "unrecognized_evidence_prefix",
    "eval_marker_warning",
    "transcript_recap_pattern",
    "frontmatter_delimiter_escaped",
)

_PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HEADING_RE = re.compile(r"^#{1,2}[ \t]+\S")
_FRONTMATTER_DELIMITER_RE = re.compile(
    r"^(?P<indent>[ \t]*)(---)(?=[ \t]*(?:$|#|\s))", re.MULTILINE
)
_TRANSIENT_RE = re.compile(
    r"(?:\b(?:TODO|FIXME|WIP|in progress|next step|temporarily|for now|"
    r"waiting on|currently debugging)\b|进行中|待办|临时|暂时|下一步)",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
_LOCAL_HOST_RE = re.compile(r"\b[a-z0-9][a-z0-9-]*\.(?:local|lan|internal|home\.arpa)\b", re.I)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HOME_PATH_RE = re.compile(
    r"(?:^|[\s'\"(=:])(?:/Users/|/home/|/root/|~/|[A-Za-z]:\\Users\\)"
)
_EVAL_MARKER_RE = re.compile(r"(?:\b(?:KS|KM|KX)\d{1,4}\b|\beval-\d+\b)")
_RECAP_RE = re.compile(
    r"(?:\bin this session we\b|\bin the conversation above\b|\buser asked\b|\bassistant replied\b"
    r"|本次会话|刚才我们)",
    re.IGNORECASE,
)
_BULLET_LINE_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.)[ \t]+\S", re.MULTILINE)
_SUBHEADING_RE = re.compile(r"^[ \t]*#{2,4}[ \t]+\S", re.MULTILINE)
_KNOWN_OTHER_PREFIXES = ("kh:", "mem:", "conv:")

_RESERVED_EXTRA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "actor",
        "approved",
        "authority",
        "candidate_id",
        "causal",
        "causal_record",
        "content_hash",
        "created_at",
        "decision_ref",
        "entry_path",
        "epistemic",
        "evidence",
        "experience",
        "expires_at",
        "human_decision",
        "kh_refs",
        "lifecycle",
        "limitations",
        "links",
        "lint_flags",
        "lint_version",
        "memory_type",
        "metadata",
        "name",
        "open_question",
        "operation",
        "previous_causal",
        "privacy",
        "proposal_id",
        "provenance",
        "quarantine_reason",
        "quarantine_reasons",
        "quarantined",
        "recorded_at",
        "related",
        "source",
        "source_app",
        "source_path",
        "source_session",
        "status",
        "tags",
        "target_ids",
        "tenant",
        "test_mode",
        "title",
        "type",
        "valid_to",
        "validator_version",
    }
)


class WriteValidationError(ValueError):
    """Raised when a write request violates structural or path-safety constraints."""


# memory-write-v1 §2.2 (Leo 2026-11-25, 070-N36): key names an agent may not
# declare through ``extra``; the server or downstream readers own them.
# Keys are normalised like the ``_RESERVED_EXTRA_KEYS`` check above
# (str() -> strip() -> casefold()) before whole-name / prefix comparison.
# Zero-width / other Unicode look-alike variants are not folded (not required).
_CONTRACT_RESERVED_EXTRA_NAMES: Final[frozenset[str]] = frozenset(
    {
        "privacy",
        "privacy_class",
        "sensitivity",
        "sensitivity_class",
        "authority",
        "actor",
        "human_decision",
        "status",
        "lifecycle",
        "entry_path",
        "created_at",
        "recorded_at",
    }
)
_CONTRACT_RESERVED_EXTRA_PREFIXES: Final[tuple[str, ...]] = ("source_", "lint_", "quarantine")


def _reject_reserved_extra_keys(extra: Any) -> None:
    """Reject ``extra`` that is not a mapping or carries a contract-reserved key."""

    if extra is None:
        return
    if not isinstance(extra, Mapping):
        raise WriteValidationError("extra must be a mapping")
    for key in extra:
        folded = str(key).strip().casefold()
        if folded in _CONTRACT_RESERVED_EXTRA_NAMES or folded.startswith(
            _CONTRACT_RESERVED_EXTRA_PREFIXES
        ):
            raise WriteValidationError(
                f"extra key {str(key)!r} is reserved for server-managed fields"
            )


class _SingleLine(str):
    """String tagged for single-line double-quoted YAML scalar rendering."""


class _CandidateYamlDumper(yaml.SafeDumper):
    """YAML dumper ensuring every scalar string stays on one escaped line."""


def _represent_single_line(dumper: yaml.SafeDumper, data: _SingleLine) -> Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style='"')


_CandidateYamlDumper.add_representer(_SingleLine, _represent_single_line)


def _single_line_yaml_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _single_line_yaml_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_single_line_yaml_value(item) for item in value]
    if isinstance(value, str):
        return _SingleLine(value)
    return value


def noop_secret_scanner(_text: str) -> list[str]:
    """Default public no-op scanner (zero private secret rules embedded)."""

    return []


class FakeSecretScanner:
    """Test double matching caller-supplied synthetic canary literals or regexes."""

    def __init__(self, rules: Mapping[str, str | re.Pattern[str]] | None = None) -> None:
        if rules is None:
            rules = {"synthetic_canary": "SYNTHETIC_CANARY_SECRET"}
        self._rules: tuple[tuple[str, str | re.Pattern[str]], ...] = tuple(rules.items())

    def scan(self, text: str) -> list[str]:
        matched: list[str] = []
        for rule_name, pattern in self._rules:
            if isinstance(pattern, re.Pattern):
                if pattern.search(text):
                    matched.append(rule_name)
            elif pattern and pattern in text:
                matched.append(rule_name)
        return matched

    def __call__(self, text: str) -> list[str]:
        return self.scan(text)


@dataclass(frozen=True, slots=True)
class SourceContext:
    """Server-side provenance context for source stamping and isolation."""

    source_app: str = "unknown"
    source_session: str = ""
    source_path: str = ""
    test_mode: bool = False
    actor: str = "agent"
    human_decision: bool = False
    previous_causal: str | None = None
    provenance: str | None = None
    validator_version: str = DEFAULT_VALIDATOR_VERSION
    lint_version: str = LINT_VERSION

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        client_name: str | None = None,
        source_session: str = "",
        source_path: str = "",
        actor: str = "agent",
        human_decision: bool = False,
        previous_causal: str | None = None,
        provenance: str | None = None,
        validator_version: str = DEFAULT_VALIDATOR_VERSION,
        lint_version: str = LINT_VERSION,
    ) -> SourceContext:
        env = os.environ if environ is None else environ
        raw_app = env.get("FLEET_MEMORY_APP") or env.get("MEMFW_APP") or client_name or "unknown"
        test_flag = str(env.get("FLEET_MEMORY_TEST_MODE") or "").strip().lower()
        return cls(
            source_app=normalize_source_app(raw_app),
            source_session=source_session,
            source_path=source_path,
            test_mode=test_flag in {"1", "true", "yes"},
            actor=actor,
            human_decision=human_decision,
            previous_causal=previous_causal,
            provenance=provenance,
            validator_version=validator_version,
            lint_version=lint_version,
        )


@dataclass(frozen=True, slots=True)
class QuotaConfig:
    """Quota thresholds and overflow behavior."""

    session_limit: int = DEFAULT_SESSION_LIMIT
    daily_app_limit: int = DEFAULT_DAILY_APP_LIMIT
    hard_quota_limit: int | None = None
    quota_mode: QuotaMode = "quarantine"
    long_content_chars: int = DEFAULT_LONG_CONTENT_CHARS

    def __post_init__(self) -> None:
        if self.session_limit < 0 or self.daily_app_limit < 0:
            raise WriteValidationError("quota limits must be non-negative")
        if self.hard_quota_limit is not None and self.hard_quota_limit < 0:
            raise WriteValidationError("hard_quota_limit must be non-negative")
        if self.quota_mode not in ("quarantine", "reject"):
            raise WriteValidationError("quota_mode must be 'quarantine' or 'reject'")
        if self.long_content_chars < 1:
            raise WriteValidationError("long_content_chars must be positive")


@dataclass(frozen=True, slots=True)
class QuotaUsage:
    """Observed candidate counts for one session and UTC day/app."""

    session_count: int = 0
    daily_app_count: int = 0


@dataclass(frozen=True, slots=True)
class WriteRequest:
    """Unified structured write request across all 6 memory entry paths."""

    entry_path: EntryPath
    content: str
    title: str | None = None
    memory_type: str | None = None
    epistemic: str | None = None
    causal: str = "none"
    causal_record: Mapping[str, Any] | None = None
    limitations: tuple[str, ...] = ()
    experience: Mapping[str, Any] | None = None
    open_question: Mapping[str, Any] | None = None
    evidence: tuple[str, ...] = ()
    privacy: str | None = None
    tags: tuple[str, ...] = ()
    related: tuple[str, ...] = ()
    kh_refs: tuple[str, ...] = ()
    links: tuple[Mapping[str, Any], ...] = ()
    tenant: str = ""
    valid_to: str | None = None
    proposal_id: str | None = None
    target_ids: tuple[str, ...] = ()
    operation: str | None = None
    source: str | None = None
    provenance: str | None = None
    previous_causal: str | None = None
    evidence_classes: Mapping[str, EvidenceClass] | None = None
    actor: str | None = None
    human_decision: bool | None = None
    source_app: str | None = None
    source_session: str | None = None
    source_path: str | None = None
    test_mode: bool | None = None
    created_at: datetime | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Deterministic write-gate evaluation output."""

    accepted: bool
    rejected: bool
    quarantined: bool
    entry_path: EntryPath
    reason: str
    rule: str
    hint: str
    quarantine_reasons: tuple[str, ...]
    lint_flags: tuple[str, ...]
    title: str
    rendered_body: str
    frontmatter: dict[str, Any]
    rendered_markdown: str
    content_hash: str
    source_app: str
    source_session: str
    source_path: str
    lint_version: str
    validator_version: str
    created_at: str
    expires_at: str | None = None
    rules: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "accepted": self.accepted,
            "rejected": self.rejected,
            "quarantined": self.quarantined,
            "entry_path": self.entry_path,
            "reason": self.reason,
            "rule": self.rule,
            "rules": list(self.rules),
            "hint": self.hint,
            "quarantine_reasons": list(self.quarantine_reasons),
            "lint_flags": list(self.lint_flags),
            "source_app": self.source_app,
            "source_session": self.source_session,
            "source_path": self.source_path,
            "lint_version": self.lint_version,
            "validator_version": self.validator_version,
            "created_at": self.created_at,
        }
        if self.expires_at is not None:
            payload["expires_at"] = self.expires_at
        if not self.rejected:
            payload["title"] = self.title
            payload["content_hash"] = self.content_hash
        return payload


def normalize_source_app(raw: str | None) -> str:
    """Normalize ``source_app`` safely; reject path-traversal tokens."""

    if raw is None:
        return "unknown"
    if not isinstance(raw, str):
        raise WriteValidationError("source_app must be a string")
    if "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw:
        raise WriteValidationError("source_app contains unsafe path characters")
    cleaned = " ".join(raw.split())
    return cleaned or "unknown"


def is_eval_app(source_app: str) -> bool:
    """True when ``source_app`` carries an ``eval-`` prefix (case-insensitive)."""

    return source_app.strip().lower().startswith("eval-")


def _normalize_timestamp(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        raise WriteValidationError("created_at must include a timezone")
    return value.astimezone(UTC)


def _str_tuple(value: Any, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise WriteValidationError(f"{field_name} must be a sequence of strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise WriteValidationError(f"{field_name} items must be strings")
        stripped = item.strip()
        if stripped:
            items.append(stripped)
    return tuple(items)


def _optional_str_field(value: Any, *, field_name: str) -> str | None:
    """memory-write-v1 §2.2: ``str | None`` fields reject every other type (no coercion)."""

    if value is None or isinstance(value, str):
        return value
    raise WriteValidationError(f"{field_name} must be a string or null")


def _validate_request_field_types(request: WriteRequest) -> None:
    """Type-check identity/routing fields that later code calls string methods on."""

    if not isinstance(request.tenant, str):
        raise WriteValidationError("tenant must be a string")
    for name in ("proposal_id", "source_session", "source_path"):
        _optional_str_field(getattr(request, name), field_name=name)


def coerce_write_request(raw: WriteRequest | Mapping[str, Any]) -> WriteRequest:
    """Convert a mapping or ``WriteRequest`` into a validated ``WriteRequest``."""

    if isinstance(raw, WriteRequest):
        _validate_request_field_types(raw)
        _reject_reserved_extra_keys(raw.extra)
        return raw
    if not isinstance(raw, Mapping):
        raise WriteValidationError("write request must be a WriteRequest or mapping")
    entry_path = raw.get("entry_path")
    if entry_path not in ENTRY_PATHS:
        raise WriteValidationError(
            f"entry_path must be one of: {', '.join(ENTRY_PATHS)}"
        )
    content = raw.get("content")
    if not isinstance(content, str):
        raise WriteValidationError("content must be a string")
    raw_links = raw.get("links") or ()
    if isinstance(raw_links, (str, bytes)) or not isinstance(raw_links, Sequence):
        raise WriteValidationError("links must be a sequence of mappings")
    links_list: list[Mapping[str, Any]] = []
    for link in raw_links:
        if not isinstance(link, Mapping):
            raise WriteValidationError("links items must be mappings")
        links_list.append(dict(link))
    raw_extra = raw.get("extra")
    if raw_extra is not None and not isinstance(raw_extra, Mapping):
        raise WriteValidationError("extra must be a mapping")
    _reject_reserved_extra_keys(raw_extra)
    # memory-write-v1 §2.2 types ``tenant: str = ""``: only a missing key takes
    # the default; an explicit null is a non-string and is rejected, matching
    # the WriteRequest object entry (_validate_request_field_types).
    raw_tenant = raw.get("tenant", "")
    if not isinstance(raw_tenant, str):
        raise WriteValidationError("tenant must be a string")
    return WriteRequest(
        entry_path=entry_path,
        content=content,
        title=raw.get("title"),
        memory_type=raw.get("memory_type"),
        epistemic=raw.get("epistemic"),
        causal=str(raw.get("causal") or "none"),
        causal_record=raw.get("causal_record"),
        limitations=_str_tuple(raw.get("limitations"), field_name="limitations"),
        experience=raw.get("experience"),
        open_question=raw.get("open_question"),
        evidence=_str_tuple(raw.get("evidence"), field_name="evidence"),
        privacy=raw.get("privacy"),
        tags=_str_tuple(raw.get("tags"), field_name="tags"),
        related=_str_tuple(raw.get("related"), field_name="related"),
        kh_refs=_str_tuple(raw.get("kh_refs"), field_name="kh_refs"),
        links=tuple(links_list),
        tenant=raw_tenant,
        valid_to=raw.get("valid_to"),
        proposal_id=_optional_str_field(raw.get("proposal_id"), field_name="proposal_id"),
        target_ids=_str_tuple(raw.get("target_ids"), field_name="target_ids"),
        operation=raw.get("operation"),
        source=raw.get("source"),
        provenance=raw.get("provenance"),
        previous_causal=raw.get("previous_causal"),
        evidence_classes=raw.get("evidence_classes"),
        actor=raw.get("actor"),
        human_decision=raw.get("human_decision"),
        source_app=raw.get("source_app"),
        source_session=_optional_str_field(raw.get("source_session"), field_name="source_session"),
        source_path=_optional_str_field(raw.get("source_path"), field_name="source_path"),
        test_mode=raw.get("test_mode"),
        created_at=raw.get("created_at"),
        extra=dict(raw_extra or {}),
    )


def _synthesize_title(content: str, entry_path: EntryPath) -> str:
    for line in content.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if not stripped or stripped in ("---", "..."):
            continue
        cleaned = re.sub(r"^[#>*\-\d.\s]+", "", stripped)
        collapsed = " ".join(cleaned.split())
        if collapsed:
            return collapsed[:60].strip()
    return f"{entry_path} candidate"


def escape_body_frontmatter(text: str) -> tuple[str, bool]:
    """Escape bare YAML ``---`` delimiter lines inside body text."""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    escaped, count = _FRONTMATTER_DELIMITER_RE.subn(r"\g<indent>\\---", normalized)
    return escaped, count > 0


def render_candidate_body(title: str, content: str) -> tuple[str, bool]:
    """Render candidate Markdown body with a level-1 heading and neutralized ``---`` lines."""

    escaped, was_escaped = escape_body_frontmatter(content.strip())
    if _HEADING_RE.match(escaped):
        body = escaped
    else:
        body = f"# {title}\n\n{escaped}"
    return body.rstrip("\n"), was_escaped


def body_content_hash(body: str) -> str:
    """Compute canonical ``sha256:...`` digest of the rendered candidate body."""

    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def render_candidate_markdown(frontmatter: Mapping[str, Any], body: str) -> str:
    """Render YAML frontmatter and body into safe candidate Markdown."""

    rendered = yaml.dump(
        _single_line_yaml_value(dict(frontmatter)),
        Dumper=_CandidateYamlDumper,
        allow_unicode=True,
        sort_keys=False,
        width=10**9,
    )
    if "---\n" in rendered:
        raise WriteValidationError("rendered frontmatter contains unsafe delimiter")
    clean_body = body.rstrip("\n")
    return f"---\n{rendered}---\n\n{clean_body}\n"


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        if value:
            yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and key:
                yield key
                if isinstance(item, (bytes, bytearray)):
                    val_text = bytes(item).decode("utf-8", errors="replace")
                    if val_text:
                        yield f"{key}: {val_text}"
                        yield f"{key}={val_text}"
                elif isinstance(item, (str, int, float, bool)):
                    val_text = str(item)
                    if val_text:
                        yield f"{key}: {val_text}"
                        yield f"{key}={val_text}"
            yield from _iter_strings(item)
    elif isinstance(value, (bytes, bytearray)):
        decoded = bytes(value).decode("utf-8", errors="replace")
        if decoded:
            yield decoded
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            yield from _iter_strings(item)


def _sanitize_rule_name(raw: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "_", str(raw or "").strip()).strip("_")
    return cleaned or "secret_rule"


def _scan_secrets(
    scanner: SecretScanner,
    *,
    raw_title: str | None,
    request: WriteRequest,
    source_session: str = "",
    source_path: str = "",
) -> tuple[str, ...]:
    candidates: list[str] = []
    if isinstance(raw_title, str) and raw_title:
        candidates.append(raw_title)
    candidates.append(request.content)
    for field_val in (
        request.tenant,
        request.memory_type,
        request.source,
        request.operation,
        request.valid_to,
        request.proposal_id,
        source_session,
        source_path,
    ):
        if isinstance(field_val, str) and field_val:
            candidates.append(field_val)
    candidates.extend(request.limitations)
    candidates.extend(request.target_ids)
    candidates.extend(request.evidence)
    candidates.extend(request.tags)
    candidates.extend(request.kh_refs)
    candidates.extend(request.related)
    candidates.extend(_iter_strings(request.links))
    candidates.extend(_iter_strings(request.causal_record))
    candidates.extend(_iter_strings(request.experience))
    candidates.extend(_iter_strings(request.open_question))
    candidates.extend(_iter_strings(request.extra))

    matched: list[str] = []
    seen: set[str] = set()
    for text in candidates:
        if not text:
            continue
        for rule in scanner(text):
            rule_name = _sanitize_rule_name(rule)
            if rule_name not in seen:
                seen.add(rule_name)
                matched.append(rule_name)
    return tuple(matched)


def _has_host_or_path_canary(text: str) -> bool:
    for match in _IPV4_RE.finditer(text):
        octets = [int(group) for group in match.groups()]
        if all(0 <= octet <= 255 for octet in octets):
            return True
    if _LOCAL_HOST_RE.search(text):
        return True
    if _EMAIL_RE.search(text):
        return True
    if _HOME_PATH_RE.search(text):
        return True
    return False


def _is_multi_fact(text: str) -> bool:
    if len(_BULLET_LINE_RE.findall(text)) >= 3:
        return True
    if len(_SUBHEADING_RE.findall(text)) >= 2:
        return True
    paragraphs = [chunk.strip() for chunk in re.split(r"\n\s*\n", text) if chunk.strip()]
    return len(paragraphs) >= 4


_KH_INLINE_RE = re.compile(r"\bkh:[^\s\"'<>`)\]]+")


def extract_kh_refs_from_text(text: str) -> set[str]:
    """Extract normalized ``kh:`` references from free-form text."""

    refs: set[str] = set()
    for match in _KH_INLINE_RE.findall(text):
        cleaned = match.strip().rstrip(".,;:!?")
        if cleaned and len(cleaned) > 3:
            refs.add(cleaned)
    return refs


def _collect_kh_refs(request: WriteRequest) -> set[str]:
    refs: set[str] = set()
    for item in request.kh_refs:
        norm = item.strip()
        if norm.lower().startswith("kh:"):
            refs.add(norm)
    for item in request.evidence:
        norm = item.strip()
        if norm.lower().startswith("kh:"):
            refs.add(norm)
    for link in request.links:
        target = str(link.get("to") or "").strip()
        if target.lower().startswith("kh:"):
            refs.add(target)
    refs.update(extract_kh_refs_from_text(request.content))
    return refs


def _compute_lint_flags(
    request: WriteRequest,
    *,
    title: str,
    missing_title: bool,
    was_escaped: bool,
    long_content_chars: int,
    existing_titles: set[str],
    existing_kh_refs: set[str],
) -> tuple[str, ...]:
    flags: list[str] = []
    stripped_content = request.content.strip()

    if missing_title:
        flags.append("missing_title")
    if request.privacy is None or request.epistemic is None:
        flags.append("missing_fields")
    if len(stripped_content) > long_content_chars:
        flags.append("too_long")
    if _TRANSIENT_RE.search(stripped_content):
        flags.append("transient_pattern")
    if _is_multi_fact(stripped_content):
        flags.append("multi_fact")
    if _has_host_or_path_canary(f"{title}\n{stripped_content}"):
        flags.append("host_or_path_canary")
    normalized_title = " ".join(title.lower().split())
    if normalized_title and normalized_title in existing_titles:
        flags.append("duplicate_title")
    kh_refs = _collect_kh_refs(request)
    if kh_refs and (kh_refs & existing_kh_refs):
        flags.append("duplicate_kh_ref")

    if request.epistemic == "fact":
        from memfw.core.epistemic import evidence_source_class

        if not any(evidence_source_class(item) == "raw" for item in request.evidence):
            flags.append("fact_without_raw_evidence")
    if request.evidence:
        from memfw.core.epistemic import evidence_source_class

        for item in request.evidence:
            if evidence_source_class(item) == "other" and not item.strip().lower().startswith(
                _KNOWN_OTHER_PREFIXES
            ):
                flags.append("unrecognized_evidence_prefix")
                break
    if _EVAL_MARKER_RE.search(f"{title}\n{stripped_content}"):
        flags.append("eval_marker_warning")
    if _RECAP_RE.search(stripped_content):
        flags.append("transcript_recap_pattern")
    if was_escaped:
        flags.append("frontmatter_delimiter_escaped")

    return tuple(flags)


def _validate_session_and_path(source_session: str, source_path: str) -> None:
    if "\x00" in source_session:
        raise WriteValidationError("source_session contains NUL byte")
    if "\x00" in source_path:
        raise WriteValidationError("source_path contains NUL byte")


def _build_rejected_decision(
    *,
    entry_path: EntryPath,
    reason: str,
    rule: str,
    rules: tuple[str, ...] = (),
    hint: str,
    source_app: str,
    source_session: str,
    source_path: str,
    lint_version: str,
    validator_version: str,
    created_at_iso: str,
) -> GateDecision:
    return GateDecision(
        accepted=False,
        rejected=True,
        quarantined=False,
        entry_path=entry_path,
        reason=reason,
        rule=rule,
        hint=hint,
        quarantine_reasons=(),
        lint_flags=(),
        title="",
        rendered_body="",
        frontmatter={},
        rendered_markdown="",
        content_hash="",
        source_app=source_app,
        source_session=source_session,
        source_path=source_path,
        lint_version=lint_version,
        validator_version=validator_version,
        created_at=created_at_iso,
        expires_at=None,
        rules=rules,
    )


class WriteGate:
    """Configurable deterministic write gate shared by all 6 entry paths."""

    def __init__(
        self,
        *,
        secret_scanner: SecretScanner | None = None,
        epistemic_validator: EpistemicValidator | None = None,
        quota: QuotaConfig | None = None,
        lint_version: str = LINT_VERSION,
        validator_version: str = DEFAULT_VALIDATOR_VERSION,
    ) -> None:
        self.secret_scanner: SecretScanner = secret_scanner or noop_secret_scanner
        self.epistemic_validator: EpistemicValidator = (
            epistemic_validator or validate_epistemic_write
        )
        self.quota: QuotaConfig = quota or QuotaConfig()
        self.lint_version = lint_version
        self.validator_version = validator_version

    def evaluate(
        self,
        raw_request: WriteRequest | Mapping[str, Any],
        *,
        context: SourceContext | None = None,
        usage: QuotaUsage | None = None,
        existing_titles: Sequence[str] = (),
        existing_kh_refs: Sequence[str] = (),
        now: datetime | None = None,
    ) -> GateDecision:
        request = coerce_write_request(raw_request)
        if request.entry_path not in ENTRY_PATHS:
            raise WriteValidationError(
                f"entry_path must be one of: {', '.join(ENTRY_PATHS)}"
            )
        if not request.content.strip():
            raise WriteValidationError("content required")
        if len(request.content.encode("utf-8")) > MAX_CONTENT_BYTES:
            raise WriteValidationError(f"content exceeds {MAX_CONTENT_BYTES} bytes")
        if request.proposal_id is not None and not _PROPOSAL_ID_RE.fullmatch(request.proposal_id):
            raise WriteValidationError("proposal_id must be 1-128 safe identifier characters")
        for key in request.extra:
            if str(key).strip().casefold() in _RESERVED_EXTRA_KEYS:
                raise WriteValidationError(
                    f"extra key {key!r} would replace a server-managed frontmatter field"
                )

        ctx = context or SourceContext()
        effective_privacy = privacy_value(request.privacy)
        resolved_privacy = effective_privacy if effective_privacy is not None else "local-private"
        # Server-only identity/authority fields: never accept overrides from request.
        source_app = normalize_source_app(ctx.source_app)
        created_dt = _normalize_timestamp(request.created_at or now)
        created_iso = created_dt.isoformat()
        compact_ts = created_dt.strftime("%Y%m%dT%H%M%SZ")

        raw_session = (
            request.source_session
            if request.source_session is not None and request.source_session.strip()
            else ctx.source_session
        )
        source_session = raw_session.strip() if isinstance(raw_session, str) else ""
        if not source_session:
            source_session = f"local:{os.getpid()}:{compact_ts}"

        raw_path = (
            request.source_path
            if request.source_path is not None and request.source_path.strip()
            else ctx.source_path
        )
        source_path = raw_path.strip() if isinstance(raw_path, str) else ""
        if not source_path:
            source_path = f"entry:{request.entry_path}"

        _validate_session_and_path(source_session, source_path)

        lint_version = ctx.lint_version or self.lint_version
        validator_version = ctx.validator_version or self.validator_version
        actor = (ctx.actor or "agent").strip() or "agent"
        human_decision = bool(ctx.human_decision)
        previous_causal = ctx.previous_causal
        ctx_provenance = ctx.provenance
        test_mode = bool(ctx.test_mode or request.test_mode)

        override_fields = tuple(
            name
            for name, val in (
                ("actor", request.actor),
                ("human_decision", request.human_decision),
                ("previous_causal", request.previous_causal),
                ("provenance", request.provenance),
                ("source_app", request.source_app),
            )
            if val is not None
        )
        if override_fields:
            return _build_rejected_decision(
                entry_path=request.entry_path,
                reason="request_identity_override",
                rule="request_identity_override",
                rules=("request_identity_override",),
                hint=(
                    "Client requests may not supply server-only provenance/identity fields "
                    f"({', '.join(override_fields)}); retry without identity overrides."
                ),
                source_app=source_app,
                source_session=source_session,
                source_path=source_path,
                lint_version=lint_version,
                validator_version=validator_version,
                created_at_iso=created_iso,
            )

        # 1. Hard Reject: Secrets (never echo matched secret text!)
        matched_rules = _scan_secrets(
            self.secret_scanner,
            raw_title=request.title,
            request=request,
            source_session=source_session,
            source_path=source_path,
        )
        if matched_rules:
            primary_rule = matched_rules[0]
            hint = (
                f"Secret pattern matched (rule: {primary_rule}). "
                "Replace the matched value with [REDACTED] and retry; "
                "if it truly needs to be saved, mention it in your final reply to the user."
            )
            return _build_rejected_decision(
                entry_path=request.entry_path,
                reason="secret",
                rule=primary_rule,
                rules=matched_rules,
                hint=hint,
                source_app=source_app,
                source_session=source_session,
                source_path=source_path,
                lint_version=lint_version,
                validator_version=validator_version,
                created_at_iso=created_iso,
            )

        # Render title & body after secret scan, before epistemic validation.
        missing_title = request.title is None or not str(request.title).strip()
        if missing_title:
            title = _synthesize_title(request.content, request.entry_path)
        else:
            title = " ".join(str(request.title).split())
        rendered_body, was_escaped = render_candidate_body(title, request.content)

        effective_source = request.source or request.entry_path
        if ctx_provenance:
            effective_provenance = ctx_provenance
        elif actor == "human":
            effective_provenance = "human-authored"
        elif request.entry_path == "dream":
            effective_provenance = "dream"
        else:
            effective_provenance = "agent"

        # 2. Hard Reject: Epistemic gate ONLY (no custom stricter rules)
        gate_values: dict[str, Any] = {
            "id": request.proposal_id or "pending-candidate",
            "type": request.memory_type,
            "tenant": request.tenant,
            "epistemic": request.epistemic,
            "causal": request.causal,
            "causal_record": dict(request.causal_record)
            if request.causal_record is not None
            else None,
            "limitations": list(request.limitations),
            "experience": dict(request.experience) if request.experience is not None else None,
            "open_question": dict(request.open_question)
            if request.open_question is not None
            else None,
            "evidence": list(request.evidence),
            "source": effective_source,
            "provenance": effective_provenance,
            "body": rendered_body,
            "valid_to": request.valid_to,
        }
        try:
            self.epistemic_validator(
                gate_values,
                actor=actor,
                human_decision=human_decision,
                previous_causal=previous_causal,
                evidence_classes=request.evidence_classes,
            )
            for link in request.links:
                if any(
                    key in link
                    for key in ("epistemic", "causal", "causal_record", "limitations", "evidence")
                ):
                    link_values = {
                        "type": None,
                        "epistemic": link.get("epistemic"),
                        "causal": str(link.get("causal") or "none"),
                        "causal_record": link.get("causal_record"),
                        "limitations": list(link.get("limitations") or ()),
                        "evidence": list(link.get("evidence") or ()),
                        "source": effective_source,
                        "provenance": effective_provenance,
                        "body": rendered_body,
                    }
                    self.epistemic_validator(
                        link_values,
                        actor=actor,
                        human_decision=human_decision,
                        evidence_classes=request.evidence_classes,
                    )
        except (IntegrityError, ValueError) as exc:
            return _build_rejected_decision(
                entry_path=request.entry_path,
                reason="epistemic",
                rule="epistemic_gate",
                hint=str(exc) or "epistemic validation failed",
                source_app=source_app,
                source_session=source_session,
                source_path=source_path,
                lint_version=lint_version,
                validator_version=validator_version,
                created_at_iso=created_iso,
            )

        # 3. Quota Check (hard_quota_limit or configured quota_mode)
        current_usage = usage or QuotaUsage()
        hard_limit = self.quota.hard_quota_limit
        if hard_limit is not None and (
            current_usage.session_count >= hard_limit
            or current_usage.daily_app_count >= hard_limit
        ):
            return _build_rejected_decision(
                entry_path=request.entry_path,
                reason="hard_quota_limit",
                rule="hard_quota_limit",
                hint=(
                    f"Hard quota limit ({hard_limit}) exceeded for "
                    f"source_app={source_app} / source_session={source_session}."
                ),
                source_app=source_app,
                source_session=source_session,
                source_path=source_path,
                lint_version=lint_version,
                validator_version=validator_version,
                created_at_iso=created_iso,
            )

        session_exceeded = current_usage.session_count >= self.quota.session_limit
        daily_exceeded = current_usage.daily_app_count >= self.quota.daily_app_limit
        if (session_exceeded or daily_exceeded) and self.quota.quota_mode == "reject":
            return _build_rejected_decision(
                entry_path=request.entry_path,
                reason="hard_quota_limit",
                rule="hard_quota_limit",
                hint=(
                    f"Quota exceeded in reject mode for "
                    f"source_app={source_app} / source_session={source_session}."
                ),
                source_app=source_app,
                source_session=source_session,
                source_path=source_path,
                lint_version=lint_version,
                validator_version=validator_version,
                created_at_iso=created_iso,
            )

        # 4. Quarantine triggers (isolation, non-error)
        quarantine_reasons: list[str] = []
        if test_mode:
            quarantine_reasons.append("test_mode")
        if is_eval_app(source_app):
            quarantine_reasons.append("eval_app")
        if source_app.lower() == "unknown":
            quarantine_reasons.append("unknown_source_app")
        if session_exceeded:
            quarantine_reasons.append("quota_exceeded_session")
        if daily_exceeded:
            quarantine_reasons.append("quota_exceeded_daily")

        quarantined = bool(quarantine_reasons)
        primary_q_reason = quarantine_reasons[0] if quarantined else ""
        expires_at = (
            (created_dt + timedelta(days=QUARANTINE_TTL_DAYS)).isoformat()
            if quarantined
            else None
        )

        # 5. Non-blocking lint_flags
        norm_titles = {" ".join(str(item).lower().split()) for item in existing_titles if item}
        norm_kh = {str(item).strip() for item in existing_kh_refs if item}
        lint_flags = _compute_lint_flags(
            request,
            title=title,
            missing_title=missing_title,
            was_escaped=was_escaped,
            long_content_chars=self.quota.long_content_chars,
            existing_titles=norm_titles,
            existing_kh_refs=norm_kh,
        )

        content_hash = body_content_hash(rendered_body)
        proposal_id = request.proposal_id or f"{request.entry_path}-{os.urandom(8).hex()}"
        lifecycle = "quarantined" if quarantined else "active"
        status = "quarantined" if quarantined else "pending"

        frontmatter: dict[str, Any] = {
            "name": title,
            "title": title,
            "type": "candidate",
            "lifecycle": lifecycle,
            "status": status,
            "entry_path": request.entry_path,
            "proposal_id": proposal_id,
            "source": effective_source,
            "provenance": effective_provenance,
            "source_app": source_app,
            "source_session": source_session,
            "source_path": source_path,
            "lint_version": lint_version,
            "validator_version": validator_version,
            "created_at": created_iso,
            "content_hash": content_hash,
            "authority": False,
            "quarantined": quarantined,
            "privacy": resolved_privacy,
            "tenant": request.tenant,
            "tags": list(request.tags),
            "related": list(request.related),
            "evidence": list(request.evidence),
            "kh_refs": list(request.kh_refs),
            "lint_flags": list(lint_flags),
        }
        if quarantined:
            frontmatter["quarantine_reason"] = primary_q_reason
            frontmatter["quarantine_reasons"] = list(quarantine_reasons)
            frontmatter["expires_at"] = expires_at
        if request.memory_type is not None:
            frontmatter["memory_type"] = request.memory_type
        if request.epistemic is not None:
            frontmatter["epistemic"] = request.epistemic
        if request.causal != "none":
            frontmatter["causal"] = request.causal
        if request.causal_record is not None:
            frontmatter["causal_record"] = dict(request.causal_record)
        if request.limitations:
            frontmatter["limitations"] = list(request.limitations)
        if request.experience is not None:
            frontmatter["experience"] = dict(request.experience)
        if request.open_question is not None:
            frontmatter["open_question"] = dict(request.open_question)
        if request.links:
            frontmatter["links"] = [dict(item) for item in request.links]
        if request.valid_to is not None:
            frontmatter["valid_to"] = request.valid_to
        if request.target_ids:
            frontmatter["target_ids"] = list(request.target_ids)
        if request.operation is not None:
            frontmatter["operation"] = request.operation
        for key, value in request.extra.items():
            frontmatter[str(key)] = value

        rendered_markdown = render_candidate_markdown(frontmatter, rendered_body)

        return GateDecision(
            accepted=True,
            rejected=False,
            quarantined=quarantined,
            entry_path=request.entry_path,
            reason=primary_q_reason,
            rule="",
            hint="",
            quarantine_reasons=tuple(quarantine_reasons),
            lint_flags=lint_flags,
            title=title,
            rendered_body=rendered_body,
            frontmatter=frontmatter,
            rendered_markdown=rendered_markdown,
            content_hash=content_hash,
            source_app=source_app,
            source_session=source_session,
            source_path=source_path,
            lint_version=lint_version,
            validator_version=validator_version,
            created_at=created_iso,
            expires_at=expires_at,
            rules=(),
        )


def evaluate_write(
    raw_request: WriteRequest | Mapping[str, Any],
    *,
    context: SourceContext | None = None,
    quota: QuotaConfig | None = None,
    usage: QuotaUsage | None = None,
    secret_scanner: SecretScanner | None = None,
    epistemic_validator: EpistemicValidator | None = None,
    existing_titles: Sequence[str] = (),
    existing_kh_refs: Sequence[str] = (),
    now: datetime | None = None,
) -> GateDecision:
    """Evaluate one write request through :class:`WriteGate` without touching disk."""

    gate = WriteGate(
        secret_scanner=secret_scanner,
        epistemic_validator=epistemic_validator,
        quota=quota,
    )
    return gate.evaluate(
        raw_request,
        context=context,
        usage=usage,
        existing_titles=existing_titles,
        existing_kh_refs=existing_kh_refs,
        now=now,
    )


__all__ = [
    "DEFAULT_DAILY_APP_LIMIT",
    "DEFAULT_LONG_CONTENT_CHARS",
    "DEFAULT_SESSION_LIMIT",
    "DEFAULT_VALIDATOR_VERSION",
    "ENTRY_PATHS",
    "LINT_FLAGS",
    "LINT_VERSION",
    "MAX_CONTENT_BYTES",
    "QUARANTINE_TTL_DAYS",
    "EntryPath",
    "EpistemicValidator",
    "FakeSecretScanner",
    "GateDecision",
    "QuotaConfig",
    "QuotaMode",
    "QuotaUsage",
    "SecretScanner",
    "SourceContext",
    "WriteGate",
    "WriteRequest",
    "WriteValidationError",
    "body_content_hash",
    "coerce_write_request",
    "escape_body_frontmatter",
    "evaluate_write",
    "is_eval_app",
    "noop_secret_scanner",
    "normalize_source_app",
    "render_candidate_body",
    "render_candidate_markdown",
]
