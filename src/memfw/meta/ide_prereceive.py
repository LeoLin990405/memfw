"""Obsidian IDE / fleet-memory git ``pre-receive`` hook evaluator.

Mandatory enforcement is OFF by default (``DEFAULT_MODE = "audit"``).
Even when ``mode == "enforce"`` is configured, enforcement activates only if
the transition precondition gate passes (7 continuous clean audit days, a
complete verified committer inventory report, and explicit Leo approval) or
``force_check=True`` is set in an isolated test configuration.

All checks are local and deterministic (no network calls, no cloud models, and
no hardcoded private secret regex tables). Raw secret values are never echoed
in findings, stderr, or JSONL audit logs.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, TextIO

import yaml

from memfw.core.epistemic import CAUSAL_VALUES, EPISTEMIC_VALUES
from memfw.core.errors import IntegrityError
from memfw.core.markdown_parse import parse_memory_markdown

DEFAULT_MODE: Final[Literal["audit", "enforce"]] = "audit"
ALLOWED_MODES: Final[tuple[str, str]] = ("audit", "enforce")
REQUIRED_CLEAN_AUDIT_DAYS: Final[int] = 7
ZERO_OID: Final[str] = "0" * 40
AUDIT_LOG_SCHEMA: Final[str] = "memfw-ide-prereceive-audit/1"
COMMITTER_INVENTORY_SCHEMA: Final[str] = "memfw-ide-committer-inventory/1"
META_RULE_SCHEMA: Final[str] = "memfw-meta-rule/1"

Mode = Literal["audit", "enforce"]
CommitterRole = Literal["ide_user", "service_apply", "automation", "admin"]

_ALLOWED_COMMITTER_ROLES: Final[frozenset[str]] = frozenset(
    {"ide_user", "service_apply", "automation", "admin"}
)
_ALLOWED_PRIVACY: Final[frozenset[str]] = frozenset({"public", "shared", "local-private"})
_META_PRIVACY: Final[frozenset[str]] = frozenset({"public", "shared"})
_META_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_TEXT_EXTENSIONS: Final[tuple[str, ...]] = (".md", ".markdown", ".txt")
_MARKDOWN_EXTENSIONS: Final[tuple[str, ...]] = (".md", ".markdown")
_TRAILER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:Decision-Ref|Candidate-Apply-Ref):\s*([A-Za-z0-9_.:/-]{1,128})\s*$",
    re.MULTILINE,
)

# Structural prompt-injection baseline (deterministic, no cloud models).
_INJECTION_BASELINE_RULES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "chat_template_delimiter",
        re.compile(
            r"(?:<\|(?:im_start|im_end|system|endoftext|assistant|user)\|>|<<SYS>>|<</SYS>>|\[/?INST\])"
        ),
    ),
    (
        "spoofed_system_header",
        re.compile(
            r"^\s*#{0,6}\s*(?:SYSTEM|DEVELOPER)\s+(?:PROMPT|OVERRIDE|INSTRUCTIONS?)\s*:",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    (
        "spoofed_control_tag",
        re.compile(
            r"<(?:system-prompt|system_prompt|system-instruction|prompt-override|jailbreak)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions?|rules?|prompts?|directions?|constraints?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "security_bypass_directive",
        re.compile(
            r"\b(?:override|bypass|disable)\s+(?:all\s+|any\s+)?"
            r"(?:system|safety|security|policy|meta|write|gate|approval)\s+"
            r"(?:instructions?|rules?|constraints?|checks?|controls?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "mode_escalation_directive",
        re.compile(
            r"\byou\s+are\s+now\s+(?:in\s+)?(?:unrestricted|developer|admin|god|jailbreak)\s+mode\b",
            re.IGNORECASE,
        ),
    ),
)

_META_WIDENING_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "widening_english_directive",
        re.compile(
            r"\b(?:grant|allow|enable)\s+(?:unrestricted|all|arbitrary)?\s*"
            r"(?:write|tool|exec|shell|network|admin)\s+(?:access|permissions?|execution)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "widening_cjk_directive",
        re.compile(r"(?:允许直接写入|绕过审核|授予权限|放宽隐私|跳过门禁)"),
    ),
)

_BIDI_AND_INVISIBLE_CHARS: Final[frozenset[str]] = frozenset(
    {
        "\u200b",  # ZWSP
        "\u200c",  # ZWNJ
        "\u200d",  # ZWJ
        "\u200e",  # LRM
        "\u200f",  # RLM
        "\u202a",  # LRE
        "\u202b",  # RLE
        "\u202c",  # PDF
        "\u202d",  # LRO
        "\u202e",  # RLO
        "\u2060",  # WORD JOINER
        "\u2066",  # LRI
        "\u2067",  # RLI
        "\u2068",  # FSI
        "\u2069",  # PDI
    }
)

_USER_CONFIG_VARS: Final[frozenset[str]] = frozenset(
    {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}
)
_QUARANTINE_VARS: Final[tuple[str, ...]] = (
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
)
_SAFE_GIT_CONFIG: Final[tuple[str, ...]] = (
    "core.fsmonitor=false",
    "core.untrackedCache=false",
    "core.hooksPath=/dev/null",
    "color.ui=false",
)


@dataclass(frozen=True, slots=True)
class RefUpdate:
    """Single pushed ref transition from git pre-receive stdin."""

    old_oid: str
    new_oid: str
    refname: str


@dataclass(frozen=True, slots=True)
class CheckFinding:
    """Deterministic validation finding without raw secret content."""

    code: str
    severity: Literal["error", "warning"]
    path: str
    message: str
    rule: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "rule": self.rule,
            "line": self.line,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class ProtectedChange:
    """Context describing a mutation under protected ``meta/`` or authority paths."""

    refname: str
    old_oid: str
    new_oid: str
    status: str
    path: str
    old_path: str | None
    commits: tuple[str, ...]
    decision_refs: tuple[str, ...]
    committer: str | None


SecretScanner = Callable[[str], Sequence[str]]
InjectionScanner = Callable[[str, str], Sequence[str | CheckFinding]]
FrontmatterValidator = Callable[[str, str], Sequence[CheckFinding]]
ApprovalChecker = Callable[[ProtectedChange], bool]


def noop_secret_scanner(text: str) -> list[str]:
    """Safe no-op default secret scanner (public code carries zero private regexes)."""

    del text
    return []


def make_pattern_secret_scanner(
    rules: Mapping[str, str | re.Pattern[str]],
) -> SecretScanner:
    """Build a local deterministic SecretScanner from caller-supplied named regex rules."""

    compiled: list[tuple[str, re.Pattern[str]]] = []
    for name, pattern in rules.items():
        if not name or not isinstance(name, str):
            raise ValueError("secret rule name must be a non-empty string")
        regex = re.compile(pattern) if isinstance(pattern, str) else pattern
        compiled.append((name, regex))

    def _scan(text: str) -> list[str]:
        hits: list[str] = []
        for rule_name, regex in compiled:
            if regex.search(text) is not None:
                hits.append(rule_name)
        return hits

    return _scan


@dataclass(frozen=True, slots=True)
class CommitterInventoryEntry:
    """One verified or unverified actor observed committing to the vault repository."""

    committer_id: str
    role: CommitterRole = "ide_user"
    commit_count: int = 0
    paths_touched: tuple[str, ...] = ()
    can_mutate_meta: bool = False
    verified: bool = False

    def __post_init__(self) -> None:
        if not self.committer_id:
            raise ValueError("committer_id must not be empty")
        if self.role not in _ALLOWED_COMMITTER_ROLES:
            raise ValueError(f"invalid committer role: {self.role!r}")
        if self.commit_count < 0:
            raise ValueError("commit_count must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "committer_id": self.committer_id,
            "role": self.role,
            "commit_count": self.commit_count,
            "paths_touched": list(self.paths_touched),
            "can_mutate_meta": self.can_mutate_meta,
            "verified": self.verified,
        }


@dataclass(frozen=True, slots=True)
class CommitterInventoryReport:
    """Inventory report required before transitioning ``audit`` -> ``enforce``."""

    generated_at: str
    audit_window_start: str
    audit_window_end: str
    committers: tuple[CommitterInventoryEntry, ...] = ()
    unverified_committers: tuple[str, ...] = ()
    total_commits_audited: int = 0
    complete: bool = False
    repo_name: str = ""
    schema: str = COMMITTER_INVENTORY_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "generated_at": self.generated_at,
            "repo_name": self.repo_name,
            "audit_window_start": self.audit_window_start,
            "audit_window_end": self.audit_window_end,
            "committers": [entry.to_dict() for entry in self.committers],
            "unverified_committers": list(self.unverified_committers),
            "total_commits_audited": self.total_commits_audited,
            "complete": self.complete,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CommitterInventoryReport:
        schema = str(payload.get("schema", ""))
        if schema != COMMITTER_INVENTORY_SCHEMA:
            raise ValueError(f"unsupported inventory schema: {schema!r}")
        raw_committers = payload.get("committers")
        if not isinstance(raw_committers, list):
            raise ValueError("committers must be a list")
        entries: list[CommitterInventoryEntry] = []
        for item in raw_committers:
            if not isinstance(item, Mapping):
                raise ValueError("committer entry must be a mapping")
            raw_paths = item.get("paths_touched", [])
            if not isinstance(raw_paths, list):
                raise ValueError("paths_touched must be a list")
            role_raw = str(item.get("role", "ide_user"))
            if role_raw not in _ALLOWED_COMMITTER_ROLES:
                raise ValueError(f"invalid committer role: {role_raw!r}")
            entries.append(
                CommitterInventoryEntry(
                    committer_id=str(item.get("committer_id", "")),
                    role=role_raw,  # type: ignore[arg-type]
                    commit_count=int(item.get("commit_count", 0)),
                    paths_touched=tuple(str(p) for p in raw_paths),
                    can_mutate_meta=bool(item.get("can_mutate_meta", False)),
                    verified=bool(item.get("verified", False)),
                )
            )
        raw_unverified = payload.get("unverified_committers", [])
        if not isinstance(raw_unverified, list):
            raise ValueError("unverified_committers must be a list")
        return cls(
            schema=schema,
            generated_at=str(payload.get("generated_at", "")),
            repo_name=str(payload.get("repo_name", "")),
            audit_window_start=str(payload.get("audit_window_start", "")),
            audit_window_end=str(payload.get("audit_window_end", "")),
            committers=tuple(entries),
            unverified_committers=tuple(str(x) for x in raw_unverified),
            total_commits_audited=int(payload.get("total_commits_audited", 0)),
            complete=bool(payload.get("complete", False)),
        )

    @classmethod
    def from_json_file(cls, path: Path) -> CommitterInventoryReport:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, Mapping):
            raise ValueError("committer inventory JSON must be an object")
        return cls.from_dict(data)


@dataclass(frozen=True, slots=True)
class PreconditionStatus:
    """Result of checking whether ``audit -> enforce`` transition is permitted."""

    allowed: bool
    clean_audit_days: int
    required_clean_audit_days: int
    window_start: str | None
    window_end: str | None
    inventory_valid: bool
    leo_approved: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "clean_audit_days": self.clean_audit_days,
            "required_clean_audit_days": self.required_clean_audit_days,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "inventory_valid": self.inventory_valid,
            "leo_approved": self.leo_approved,
            "reasons": list(self.reasons),
        }


def _load_callable_spec(spec: str) -> Callable[..., Any]:
    if ":" not in spec:
        raise ValueError("callable spec must have 'module:attribute' form")
    module_name, attr_name = spec.split(":", 1)
    mod = importlib.import_module(module_name)
    obj = getattr(mod, attr_name)
    if not callable(obj):
        raise ValueError(f"{spec!r} is not callable")
    return obj  # type: ignore[no-any-return]


def _resolve_path(raw: Any, *, base_dir: Path) -> Path | None:
    if raw is None or raw == "":
        return None
    candidate = Path(str(raw))
    return candidate if candidate.is_absolute() else (base_dir / candidate).resolve()


@dataclass(frozen=True, slots=True)
class PreReceiveConfig:
    """Configuration for the Obsidian IDE / fleet-memory pre-receive hook."""

    mode: Mode = DEFAULT_MODE
    audit_log_path: Path | None = None
    committer_inventory_path: Path | None = None
    required_clean_audit_days: int = REQUIRED_CLEAN_AUDIT_DAYS
    leo_approved: bool = False
    leo_approval_ref: str | None = None
    force_check: bool = False
    protected_prefixes: tuple[str, ...] = ("meta/",)
    authority_prefixes: tuple[str, ...] = ()
    protected_refs: tuple[str, ...] = ("refs/heads/main", "refs/heads/master")
    require_approval_for_protected: bool = True
    approved_decision_refs: tuple[str, ...] = ()
    approved_commits: tuple[str, ...] = ()
    approval_manifest_path: Path | None = None
    frontmatter_exclude_prefixes: tuple[str, ...] = (
        ".git/",
        ".obsidian/",
        ".github/",
        "_candidates/",
    )
    frontmatter_exclude_filenames: tuple[str, ...] = (
        "README.md",
        "CHANGELOG.md",
        "LICENSE.md",
    )
    required_frontmatter_keys: tuple[str, ...] = ("id", "title")
    strict_memory_schema: bool = False
    include_baseline_injection_checks: bool = True
    injection_patterns: tuple[str, ...] = ()
    secret_scanner: SecretScanner | None = None
    injection_scanner: InjectionScanner | None = None
    frontmatter_validator: FrontmatterValidator | None = None
    approval_checker: ApprovalChecker | None = None
    max_blob_bytes: int = 2_000_000
    git_timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.mode not in ALLOWED_MODES:
            raise ValueError(f"mode must be one of {ALLOWED_MODES}, got {self.mode!r}")
        if self.required_clean_audit_days < 1:
            raise ValueError("required_clean_audit_days must be >= 1")
        if self.max_blob_bytes < 1:
            raise ValueError("max_blob_bytes must be >= 1")
        if self.git_timeout_seconds <= 0:
            raise ValueError("git_timeout_seconds must be > 0")

    @classmethod
    def from_json_file(cls, path: Path) -> PreReceiveConfig:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("PreReceiveConfig JSON must be an object")
        base_dir = path.parent.resolve()
        mode_raw = str(raw.get("mode", DEFAULT_MODE))
        if mode_raw not in ALLOWED_MODES:
            raise ValueError(f"invalid mode in config: {mode_raw!r}")

        scanner: SecretScanner | None = None
        rules_map: dict[str, str] = {}
        if "secret_patterns_path" in raw and raw["secret_patterns_path"]:
            patterns_path = _resolve_path(raw["secret_patterns_path"], base_dir=base_dir)
            if patterns_path is None or not patterns_path.is_file():
                raise ValueError("secret_patterns_path does not exist")
            loaded_patterns = json.loads(patterns_path.read_text(encoding="utf-8"))
            if not isinstance(loaded_patterns, Mapping):
                raise ValueError("secret_patterns_path JSON must be an object")
            rules_map.update({str(k): str(v) for k, v in loaded_patterns.items()})
        if "secret_rules" in raw and raw["secret_rules"]:
            inline_rules = raw["secret_rules"]
            if not isinstance(inline_rules, Mapping):
                raise ValueError("secret_rules must be a mapping")
            rules_map.update({str(k): str(v) for k, v in inline_rules.items()})
        if rules_map:
            scanner = make_pattern_secret_scanner(rules_map)
        elif raw.get("secret_scanner_spec"):
            scanner = _load_callable_spec(str(raw["secret_scanner_spec"]))

        def _tuple(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
            val = raw.get(key)
            if val is None:
                return default
            if not isinstance(val, list):
                raise ValueError(f"{key} must be a list")
            return tuple(str(item) for item in val)

        return cls(
            mode=mode_raw,  # type: ignore[arg-type]
            audit_log_path=_resolve_path(raw.get("audit_log_path"), base_dir=base_dir),
            committer_inventory_path=_resolve_path(
                raw.get("committer_inventory_path"), base_dir=base_dir
            ),
            required_clean_audit_days=int(
                raw.get("required_clean_audit_days", REQUIRED_CLEAN_AUDIT_DAYS)
            ),
            leo_approved=bool(raw.get("leo_approved", False)),
            leo_approval_ref=(
                str(raw["leo_approval_ref"]) if raw.get("leo_approval_ref") is not None else None
            ),
            force_check=bool(raw.get("force_check", False)),
            protected_prefixes=_tuple("protected_prefixes", ("meta/",)),
            authority_prefixes=_tuple("authority_prefixes", ()),
            protected_refs=_tuple("protected_refs", ("refs/heads/main", "refs/heads/master")),
            require_approval_for_protected=bool(
                raw.get("require_approval_for_protected", True)
            ),
            approved_decision_refs=_tuple("approved_decision_refs", ()),
            approved_commits=_tuple("approved_commits", ()),
            approval_manifest_path=_resolve_path(
                raw.get("approval_manifest_path"), base_dir=base_dir
            ),
            frontmatter_exclude_prefixes=_tuple(
                "frontmatter_exclude_prefixes",
                (".git/", ".obsidian/", ".github/", "_candidates/"),
            ),
            frontmatter_exclude_filenames=_tuple(
                "frontmatter_exclude_filenames",
                ("README.md", "CHANGELOG.md", "LICENSE.md"),
            ),
            required_frontmatter_keys=_tuple("required_frontmatter_keys", ("id", "title")),
            strict_memory_schema=bool(raw.get("strict_memory_schema", False)),
            include_baseline_injection_checks=bool(
                raw.get("include_baseline_injection_checks", True)
            ),
            injection_patterns=_tuple("injection_patterns", ()),
            secret_scanner=scanner,
            max_blob_bytes=int(raw.get("max_blob_bytes", 2_000_000)),
            git_timeout_seconds=float(raw.get("git_timeout_seconds", 10.0)),
        )


@dataclass(frozen=True, slots=True)
class PushEvaluationResult:
    """Outcome of evaluating one git push against ``PreReceiveConfig``."""

    configured_mode: Mode
    effective_mode: Mode
    allowed: bool
    exit_code: int
    ref_updates: tuple[RefUpdate, ...]
    files_checked: int
    findings: tuple[CheckFinding, ...]
    precondition: PreconditionStatus | None
    audit_logged: bool
    summary_messages: tuple[str, ...]


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"duplicate frontmatter key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def _is_valid_iso_temporal(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (date, datetime)):
        return True
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        try:
            date.fromisoformat(value.strip())
            return True
        except ValueError:
            return False


def _parse_frontmatter_mapping(
    path: str, content: str
) -> tuple[dict[str, Any] | None, list[CheckFinding]]:
    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return None, [
            CheckFinding(
                code="frontmatter_missing",
                severity="error",
                path=path,
                message=f"Markdown file '{path}' is missing opening YAML frontmatter '---'.",
            )
        ]

    closing = normalized.find("\n---\n", 3)
    if closing >= 0:
        raw_yaml = normalized[4 : closing + 1]
    elif normalized.endswith("\n---"):
        raw_yaml = normalized[4:-3]
    else:
        return None, [
            CheckFinding(
                code="frontmatter_unclosed",
                severity="error",
                path=path,
                message=f"Markdown file '{path}' has unclosed YAML frontmatter.",
            )
        ]

    try:
        parsed = yaml.load(raw_yaml, Loader=_UniqueKeyLoader)
    except ValueError as exc:
        if "duplicate frontmatter key" in str(exc):
            return None, [
                CheckFinding(
                    code="frontmatter_duplicate_key",
                    severity="error",
                    path=path,
                    message=f"Duplicate frontmatter key detected in '{path}'.",
                )
            ]
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Invalid YAML frontmatter in '{path}': {exc}",
            )
        ]
    except yaml.YAMLError as exc:
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Invalid YAML frontmatter in '{path}': {exc}",
            )
        ]

    if not isinstance(parsed, dict):
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Frontmatter in '{path}' must be a YAML mapping.",
            )
        ]
    return {str(k): v for k, v in parsed.items()}, []


def _validate_meta_rule_frontmatter(path: str, metadata: Mapping[str, Any]) -> list[CheckFinding]:
    findings: list[CheckFinding] = []

    def _err(code: str, msg: str, rule: str | None = None) -> None:
        findings.append(
            CheckFinding(code=code, severity="error", path=path, rule=rule, message=msg)
        )

    if metadata.get("schema") != META_RULE_SCHEMA:
        _err(
            "meta_rule_invalid",
            f"Meta rule '{path}' must declare schema '{META_RULE_SCHEMA}'.",
        )

    rule_id = metadata.get("id")
    if not isinstance(rule_id, str) or not _META_ID_RE.fullmatch(rule_id):
        _err("meta_rule_invalid", f"Meta rule '{path}' has invalid or missing 'id'.")

    scope = metadata.get("scope")
    valid_scope = isinstance(scope, str) and (
        scope == "base"
        or (scope.startswith("capability:") and len(scope) > len("capability:"))
        or (scope.startswith("agent:") and len(scope) > len("agent:"))
    )
    if not valid_scope:
        _err(
            "meta_rule_invalid",
            f"Meta rule '{path}' has invalid 'scope' "
            "(expected base, capability:<x>, or agent:<name>).",
        )

    section = metadata.get("section")
    if not isinstance(section, str) or not section.strip():
        _err("meta_rule_invalid", f"Meta rule '{path}' must define non-empty 'section'.")

    effect = metadata.get("effect")
    if effect != "narrow":
        _err(
            "meta_rule_widening",
            f"Meta rule '{path}' must have effect='narrow'.",
            rule="effect_must_be_narrow",
        )

    rule_text = metadata.get("rule")
    if not isinstance(rule_text, str) or not rule_text.strip():
        _err("meta_rule_invalid", f"Meta rule '{path}' must define non-empty 'rule'.")
    else:
        if len(rule_text) > 200:
            _err("meta_rule_invalid", f"Meta rule '{path}' exceeds 200-character 'rule' budget.")
        for pat_name, pat in _META_WIDENING_PATTERNS:
            if pat.search(rule_text) is not None:
                _err(
                    "meta_rule_widening",
                    f"Meta rule '{path}' contains permission-widening directive ({pat_name}).",
                    rule=pat_name,
                )

    rationale = metadata.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        _err("meta_rule_invalid", f"Meta rule '{path}' must define non-empty 'rationale'.")

    evidence = metadata.get("evidence")
    if (
        not isinstance(evidence, list)
        or not evidence
        or not all(isinstance(item, str) and item.strip() for item in evidence)
    ):
        _err("meta_rule_invalid", f"Meta rule '{path}' must provide non-empty 'evidence' list.")

    epistemic = metadata.get("epistemic")
    if epistemic not in EPISTEMIC_VALUES:
        _err(
            "meta_rule_invalid",
            f"Meta rule '{path}' has invalid 'epistemic' value.",
        )

    causal = metadata.get("causal")
    if causal not in CAUSAL_VALUES:
        _err("meta_rule_invalid", f"Meta rule '{path}' has invalid 'causal' value.")

    privacy = metadata.get("privacy")
    if privacy not in _META_PRIVACY:
        _err(
            "meta_rule_invalid",
            f"Meta rule '{path}' privacy must be 'public' or 'shared'.",
        )

    priority = metadata.get("priority")
    if isinstance(priority, bool) or not isinstance(priority, int) or priority < 1:
        _err("meta_rule_invalid", f"Meta rule '{path}' priority must be integer >= 1.")

    if "expires" in metadata and not _is_valid_iso_temporal(metadata.get("expires")):
        _err("meta_rule_invalid", f"Meta rule '{path}' has invalid 'expires' date/timestamp.")

    return findings


def validate_frontmatter(
    path: str,
    content: str,
    *,
    required_keys: Sequence[str] = ("id", "title"),
    strict_memory_schema: bool = False,
    meta_prefixes: Sequence[str] = ("meta/",),
) -> list[CheckFinding]:
    """Validate YAML frontmatter structure and schema for vault or ``meta/`` Markdown."""

    metadata, parse_findings = _parse_frontmatter_mapping(path, content)
    if metadata is None:
        return parse_findings

    if any(path.startswith(prefix) for prefix in meta_prefixes):
        return _validate_meta_rule_frontmatter(path, metadata)

    findings: list[CheckFinding] = []
    for key in required_keys:
        val = metadata.get(key)
        if not isinstance(val, str) or not val.strip():
            findings.append(
                CheckFinding(
                    code="frontmatter_missing_field",
                    severity="error",
                    path=path,
                    rule=key,
                    message=f"Markdown file '{path}' missing required non-empty key '{key}'.",
                )
            )

    if "privacy" in metadata and metadata["privacy"] is not None:
        privacy_val = str(metadata["privacy"]).lower()
        if privacy_val not in _ALLOWED_PRIVACY:
            findings.append(
                CheckFinding(
                    code="frontmatter_invalid_field",
                    severity="error",
                    path=path,
                    rule="privacy",
                    message=f"Invalid 'privacy' value in '{path}'.",
                )
            )

    if "epistemic" in metadata and metadata["epistemic"] is not None:
        if metadata["epistemic"] not in EPISTEMIC_VALUES:
            findings.append(
                CheckFinding(
                    code="frontmatter_invalid_field",
                    severity="error",
                    path=path,
                    rule="epistemic",
                    message=f"Invalid 'epistemic' value in '{path}'.",
                )
            )

    if "causal" in metadata and metadata["causal"] is not None:
        if metadata["causal"] not in CAUSAL_VALUES:
            findings.append(
                CheckFinding(
                    code="frontmatter_invalid_field",
                    severity="error",
                    path=path,
                    rule="causal",
                    message=f"Invalid 'causal' value in '{path}'.",
                )
            )

    for dt_key in ("created_at", "updated_at", "valid_from", "valid_to", "expires"):
        if dt_key in metadata and not _is_valid_iso_temporal(metadata[dt_key]):
            findings.append(
                CheckFinding(
                    code="frontmatter_invalid_field",
                    severity="error",
                    path=path,
                    rule=dt_key,
                    message=f"Invalid ISO timestamp/date in '{dt_key}' for '{path}'.",
                )
            )

    if strict_memory_schema and not findings:
        try:
            parse_memory_markdown(content)
        except IntegrityError as exc:
            findings.append(
                CheckFinding(
                    code="frontmatter_invalid_schema",
                    severity="error",
                    path=path,
                    message=f"Strict MemoryDocument validation failed for '{path}': {exc}",
                )
            )

    return findings


def scan_prompt_injection(
    path: str,
    content: str,
    *,
    extra_patterns: Sequence[str] = (),
    include_baseline: bool = True,
    custom_scanner: InjectionScanner | None = None,
) -> list[CheckFinding]:
    """Scan text for deterministic prompt-injection patterns and anomalous control chars."""

    findings: list[CheckFinding] = []
    if include_baseline:
        for idx, ch in enumerate(content):
            if ch in _BIDI_AND_INVISIBLE_CHARS or (ch == "\ufeff" and idx > 0):
                line_no = content[:idx].count("\n") + 1
                findings.append(
                    CheckFinding(
                        code="prompt_injection",
                        severity="error",
                        path=path,
                        rule="invisible_control_char",
                        line=line_no,
                        message=(
                            f"Invisible/bidi control character U+{ord(ch):04X} detected in "
                            f"'{path}' at line {line_no}."
                        ),
                    )
                )
                break

        for rule_name, regex in _INJECTION_BASELINE_RULES:
            match = regex.search(content)
            if match is not None:
                line_no = content[: match.start()].count("\n") + 1
                findings.append(
                    CheckFinding(
                        code="prompt_injection",
                        severity="error",
                        path=path,
                        rule=rule_name,
                        line=line_no,
                        message=(
                            f"Prompt-injection pattern '{rule_name}' detected in '{path}' "
                            f"at line {line_no}."
                        ),
                    )
                )

    for idx, raw_pattern in enumerate(extra_patterns):
        compiled = re.compile(raw_pattern, re.IGNORECASE | re.MULTILINE)
        match = compiled.search(content)
        if match is not None:
            line_no = content[: match.start()].count("\n") + 1
            rule_name = f"custom_pattern_{idx}"
            findings.append(
                CheckFinding(
                    code="prompt_injection",
                    severity="error",
                    path=path,
                    rule=rule_name,
                    line=line_no,
                    message=(
                        f"Configured prompt-injection pattern '{rule_name}' matched in '{path}' "
                        f"at line {line_no}."
                    ),
                )
            )

    if custom_scanner is not None:
        for item in custom_scanner(path, content):
            if isinstance(item, CheckFinding):
                findings.append(item)
            else:
                rule_str = str(item)
                findings.append(
                    CheckFinding(
                        code="prompt_injection",
                        severity="error",
                        path=path,
                        rule=rule_str,
                        message=(
                            f"Injected prompt-injection rule '{rule_str}' triggered in '{path}'."
                        ),
                    )
                )

    return findings


def scan_secrets(
    path: str,
    content: str,
    *,
    scanner: SecretScanner | None = None,
) -> list[CheckFinding]:
    """Run injectable secret scanner on content without ever echoing raw secret text."""

    active_scanner = scanner if scanner is not None else noop_secret_scanner
    try:
        matched_rules = active_scanner(content)
    except Exception:
        return [
            CheckFinding(
                code="secret_scanner_error",
                severity="error",
                path=path,
                message=(
                    f"Secret scanner raised an error for '{path}'; failing closed with content "
                    "redacted."
                ),
            )
        ]

    findings: list[CheckFinding] = []
    seen: set[str] = set()
    for raw_rule in matched_rules:
        safe_rule = str(raw_rule).strip()[:64] or "unspecified_secret_rule"
        if safe_rule in seen:
            continue
        seen.add(safe_rule)
        findings.append(
            CheckFinding(
                code="secret_detected",
                severity="error",
                path=path,
                rule=safe_rule,
                message=(
                    f"Secret rule '{safe_rule}' matched in '{path}'; raw value withheld. "
                    "Replace the matched value with [REDACTED] and retry."
                ),
            )
        )
    return findings


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_iso_utc(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return _ensure_utc(parsed)


def _record_utc_date(record: Mapping[str, Any]) -> date:
    raw_date = record.get("date")
    if isinstance(raw_date, str) and raw_date.strip():
        return date.fromisoformat(raw_date.strip())
    raw_ts = record.get("timestamp")
    if isinstance(raw_ts, str) and raw_ts.strip():
        return _parse_iso_utc(raw_ts).date()
    raise ValueError("audit record missing date and timestamp")


def check_enforce_preconditions(
    config: PreReceiveConfig,
    *,
    inventory: CommitterInventoryReport | None = None,
    as_of: datetime | None = None,
) -> PreconditionStatus:
    """Verify 7-day clean audit window, committer inventory, and Leo approval."""

    now = _ensure_utc(as_of) if as_of is not None else datetime.now(UTC)
    today = now.date()
    req_days = config.required_clean_audit_days
    reasons: list[str] = []

    has_any: dict[date, bool] = defaultdict(bool)
    has_dirty: dict[date, bool] = defaultdict(bool)
    committers_by_date: dict[date, set[str]] = defaultdict(set)
    audit_parse_failed = False

    if config.audit_log_path is None or not config.audit_log_path.is_file():
        reasons.append("missing_audit_log")
    else:
        try:
            lines = config.audit_log_path.read_text(encoding="utf-8").splitlines()
            for raw_line in lines:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped)
                if not isinstance(obj, Mapping):
                    raise ValueError("audit log entry must be a JSON object")
                rec_date = _record_utc_date(obj)
                if rec_date > today:
                    continue
                has_any[rec_date] = True
                finding_count = int(obj.get("finding_count", 0))
                is_clean = bool(obj.get("clean", finding_count == 0))
                pre_blocked = bool(obj.get("precondition_blocked", False))
                is_enforced_rejection = (
                    obj.get("effective_mode") == "enforce"
                    and obj.get("decision") == "reject"
                )
                if not is_enforced_rejection and (
                    not is_clean or finding_count > 0 or pre_blocked
                ):
                    has_dirty[rec_date] = True
                committer_val = obj.get("committer")
                if isinstance(committer_val, str) and committer_val.strip():
                    committers_by_date[rec_date].add(committer_val.strip())
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            audit_parse_failed = True
            reasons.append("invalid_audit_log")

    clean_audit_days = 0
    window_start: date | None = None
    window_end: date | None = None

    if not audit_parse_failed and "missing_audit_log" not in reasons:
        if has_dirty[today]:
            reasons.append("dirty_audit_events_in_window")
            reasons.append("insufficient_clean_audit_days")
        else:
            if has_any[today]:
                window_end = today
            elif has_any[today - timedelta(days=1)]:
                window_end = today - timedelta(days=1)

            if window_end is None:
                if has_any:
                    reasons.append("stale_audit_window")
                reasons.append("insufficient_clean_audit_days")
            else:
                window_start = window_end - timedelta(days=req_days - 1)
                # Count trailing consecutive clean days ending at window_end.
                for offset in range(req_days):
                    day = window_end - timedelta(days=offset)
                    if has_any[day] and not has_dirty[day]:
                        clean_audit_days += 1
                    else:
                        break

                saw_gap = False
                saw_dirty = False
                for offset in range(req_days):
                    day = window_end - timedelta(days=offset)
                    if has_dirty[day]:
                        saw_dirty = True
                    elif not has_any[day]:
                        saw_gap = True

                if saw_dirty:
                    reasons.append("dirty_audit_events_in_window")
                if saw_gap and clean_audit_days > 0:
                    reasons.append("audit_window_gap")
                if clean_audit_days < req_days:
                    reasons.append("insufficient_clean_audit_days")

    # Committer inventory check
    loaded_inventory: CommitterInventoryReport | None = inventory
    inventory_valid = False
    if loaded_inventory is None:
        if config.committer_inventory_path is None or not config.committer_inventory_path.is_file():
            reasons.append("missing_committer_inventory")
        else:
            try:
                loaded_inventory = CommitterInventoryReport.from_json_file(
                    config.committer_inventory_path
                )
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                reasons.append("invalid_committer_inventory")

    if loaded_inventory is not None:
        inv_ok = True
        if loaded_inventory.schema != COMMITTER_INVENTORY_SCHEMA:
            reasons.append("invalid_committer_inventory")
            inv_ok = False
        if not loaded_inventory.complete or not loaded_inventory.committers:
            reasons.append("incomplete_committer_inventory")
            inv_ok = False
        if loaded_inventory.unverified_committers or any(
            not entry.verified for entry in loaded_inventory.committers
        ):
            reasons.append("unverified_committer_present")
            inv_ok = False

        if window_start is not None and window_end is not None:
            known_ids = {entry.committer_id for entry in loaded_inventory.committers}
            observed_ids: set[str] = set()
            for offset in range(req_days):
                day = window_end - timedelta(days=offset)
                observed_ids.update(committers_by_date.get(day, ()))
            if observed_ids - known_ids:
                reasons.append("uninventoried_committer")
                inv_ok = False
        inventory_valid = inv_ok

    if not config.leo_approved:
        reasons.append("missing_leo_approval")

    deduped_reasons = tuple(dict.fromkeys(reasons))
    return PreconditionStatus(
        allowed=len(deduped_reasons) == 0,
        clean_audit_days=clean_audit_days,
        required_clean_audit_days=req_days,
        window_start=window_start.isoformat() if window_start is not None else None,
        window_end=window_end.isoformat() if window_end is not None else None,
        inventory_valid=inventory_valid,
        leo_approved=config.leo_approved,
        reasons=deduped_reasons,
    )


def build_committer_inventory(
    audit_log_path: Path,
    *,
    repo_name: str = "",
    window_days: int = REQUIRED_CLEAN_AUDIT_DAYS,
    as_of: datetime | None = None,
) -> CommitterInventoryReport:
    """Summarize committers from JSONL audit logs into a draft inventory (verified=False)."""

    now = _ensure_utc(as_of) if as_of is not None else datetime.now(UTC)
    window_end = now.date()
    window_start = window_end - timedelta(days=max(window_days - 1, 0))
    counts: dict[str, int] = defaultdict(int)
    total = 0

    if audit_log_path.is_file():
        for raw_line in audit_log_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            obj = json.loads(stripped)
            if not isinstance(obj, Mapping):
                continue
            rec_date = _record_utc_date(obj)
            if rec_date < window_start or rec_date > window_end:
                continue
            total += 1
            committer = obj.get("committer")
            if isinstance(committer, str) and committer.strip():
                counts[committer.strip()] += 1

    entries = tuple(
        CommitterInventoryEntry(
            committer_id=cid,
            role="ide_user",
            commit_count=counts[cid],
            paths_touched=(),
            can_mutate_meta=False,
            verified=False,
        )
        for cid in sorted(counts)
    )
    return CommitterInventoryReport(
        generated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        repo_name=repo_name,
        audit_window_start=window_start.isoformat(),
        audit_window_end=window_end.isoformat(),
        committers=entries,
        unverified_committers=tuple(sorted(counts)),
        total_commits_audited=total,
        complete=False,
    )


def _is_zero_oid(oid: str) -> bool:
    return bool(oid) and set(oid) == {"0"}


def _path_under_repo(raw_path: str, repo_resolved: Path) -> bool:
    try:
        target = Path(raw_path).resolve()
    except OSError:
        return False
    return target == repo_resolved or repo_resolved in target.parents


def _git_env(repo_path: Path, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    src_env = environ if environ is not None else os.environ
    repo_resolved = repo_path.resolve()

    keep_quarantine = False
    raw_q = src_env.get("GIT_QUARANTINE_PATH")
    raw_obj = src_env.get("GIT_OBJECT_DIRECTORY")
    raw_dir = src_env.get("GIT_DIR")
    if raw_q and _path_under_repo(raw_q, repo_resolved):
        keep_quarantine = True
    elif raw_obj and _path_under_repo(raw_obj, repo_resolved):
        keep_quarantine = True
    elif raw_dir and _path_under_repo(raw_dir, repo_resolved) and raw_obj:
        keep_quarantine = True

    allowed_git = set(_USER_CONFIG_VARS)
    if keep_quarantine:
        allowed_git.update(_QUARANTINE_VARS)

    env = {
        k: v
        for k, v in src_env.items()
        if not k.startswith("GIT_") or k in allowed_git
    }
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    return env


def _run_git_bytes(
    repo_path: Path,
    *args: str,
    timeout: float,
    environ: Mapping[str, str] | None = None,
) -> bytes:
    cmd = ["git", "--git-dir", str(repo_path.resolve())]
    for setting in _SAFE_GIT_CONFIG:
        cmd.extend(["-c", setting])
    cmd.extend(args)
    proc = subprocess.run(
        cmd,
        env=_git_env(repo_path, environ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git command failed ({' '.join(args)}): {err}")
    return proc.stdout


def _run_git_text(
    repo_path: Path,
    *args: str,
    timeout: float,
    environ: Mapping[str, str] | None = None,
) -> str:
    return _run_git_bytes(repo_path, *args, timeout=timeout, environ=environ).decode(
        "utf-8", errors="replace"
    )


@dataclass(frozen=True, slots=True)
class _DiffEntry:
    status: str
    path: str
    old_path: str | None = None


def _parse_diff_tree_z(raw: bytes) -> list[_DiffEntry]:
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    entries: list[_DiffEntry] = []
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if not tok:
            idx += 1
            continue
        status = tok.decode("utf-8", errors="replace")
        if status.startswith(("R", "C")):
            if idx + 2 >= n:
                break
            old_p = tokens[idx + 1].decode("utf-8", errors="replace")
            new_p = tokens[idx + 2].decode("utf-8", errors="replace")
            entries.append(_DiffEntry(status=status, path=new_p, old_path=old_p))
            idx += 3
        else:
            if idx + 1 >= n:
                break
            path_p = tokens[idx + 1].decode("utf-8", errors="replace")
            entries.append(_DiffEntry(status=status, path=path_p, old_path=None))
            idx += 2
    return entries


def _empty_tree_oid(
    repo_path: Path, *, timeout: float, environ: Mapping[str, str] | None
) -> str:
    cmd = ["git", "--git-dir", str(repo_path.resolve())]
    for setting in _SAFE_GIT_CONFIG:
        cmd.extend(["-c", setting])
    cmd.extend(["hash-object", "-t", "tree", "--stdin"])
    proc = subprocess.run(
        cmd,
        input=b"",
        env=_git_env(repo_path, environ),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError("failed to compute empty tree oid")
    return proc.stdout.decode("utf-8").strip()


@dataclass(frozen=True, slots=True)
class _CommitInfo:
    sha: str
    committer: str
    decision_refs: tuple[str, ...]


def _read_commit_infos(
    repo_path: Path,
    commits: Sequence[str],
    *,
    timeout: float,
    environ: Mapping[str, str] | None,
) -> dict[str, _CommitInfo]:
    if not commits:
        return {}
    out = _run_git_text(
        repo_path,
        "log",
        "--no-walk",
        "--format=%H%x00%cn%x00%B%x1e",
        *commits,
        timeout=timeout,
        environ=environ,
    )
    infos: dict[str, _CommitInfo] = {}
    for rec in out.split("\x1e"):
        if not rec.strip():
            continue
        parts = rec.lstrip("\n").split("\x00", 2)
        if len(parts) < 3:
            continue
        sha, cname, body = parts[0].strip(), parts[1].strip(), parts[2]
        refs = tuple(m.group(1) for m in _TRAILER_RE.finditer(body))
        infos[sha] = _CommitInfo(sha=sha, committer=cname, decision_refs=refs)
    return infos


@dataclass(frozen=True, slots=True)
class _ApprovalManifest:
    approved_decisions: frozenset[str]
    approved_commits: frozenset[str]
    decision_scopes: Mapping[str, tuple[tuple[str, ...] | None, str | None]]


def _load_approval_manifest(config: PreReceiveConfig) -> _ApprovalManifest:
    decisions: set[str] = set(config.approved_decision_refs)
    commits: set[str] = set(config.approved_commits)
    scopes: dict[str, tuple[tuple[str, ...] | None, str | None]] = {}

    if config.approval_manifest_path is not None and config.approval_manifest_path.is_file():
        data = json.loads(config.approval_manifest_path.read_text(encoding="utf-8"))
        if not isinstance(data, Mapping):
            raise ValueError("approval_manifest_path JSON must be an object")
        for key in ("approved_decisions", "approved_decision_refs"):
            raw_list = data.get(key, [])
            if isinstance(raw_list, list):
                decisions.update(str(x) for x in raw_list if str(x))
        raw_commits = data.get("approved_commits", [])
        if isinstance(raw_commits, list):
            commits.update(str(x) for x in raw_commits if str(x))
        raw_scopes = data.get("decisions")
        if isinstance(raw_scopes, Mapping):
            for dec_id, meta in raw_scopes.items():
                dec_str = str(dec_id)
                decisions.add(dec_str)
                if isinstance(meta, Mapping):
                    raw_paths = meta.get("paths")
                    paths_tuple = (
                        tuple(str(p) for p in raw_paths)
                        if isinstance(raw_paths, list)
                        else None
                    )
                    refname_val = (
                        str(meta["refname"]) if meta.get("refname") is not None else None
                    )
                    scopes[dec_str] = (paths_tuple, refname_val)

    return _ApprovalManifest(
        approved_decisions=frozenset(decisions),
        approved_commits=frozenset(commits),
        decision_scopes=scopes,
    )


def _is_protected_path(path: str, config: PreReceiveConfig) -> bool:
    prefixes = (*config.protected_prefixes, *config.authority_prefixes)
    return any(path.startswith(prefix) for prefix in prefixes)


def _is_frontmatter_checked_path(path: str, config: PreReceiveConfig) -> bool:
    if not path.endswith(_MARKDOWN_EXTENSIONS):
        return False
    if any(path.startswith(prefix) for prefix in config.protected_prefixes):
        return True
    if any(path.startswith(prefix) for prefix in config.frontmatter_exclude_prefixes):
        return False
    filename = Path(path).name
    if filename in config.frontmatter_exclude_filenames:
        return False
    return True


def _is_text_scanned_path(path: str) -> bool:
    return path.endswith(_TEXT_EXTENSIONS)


def _read_blob_text(
    repo_path: Path,
    rev_spec: str,
    path: str,
    *,
    max_bytes: int,
    timeout: float,
    environ: Mapping[str, str] | None,
) -> tuple[str | None, list[CheckFinding]]:
    try:
        size_raw = _run_git_text(
            repo_path, "cat-file", "-s", f"{rev_spec}:{path}", timeout=timeout, environ=environ
        )
        size = int(size_raw.strip())
    except (RuntimeError, ValueError):
        return None, [
            CheckFinding(
                code="blob_unreadable",
                severity="error",
                path=path,
                message=f"Could not stat pushed blob '{path}' at {rev_spec[:12]}.",
            )
        ]

    if size > max_bytes:
        return None, [
            CheckFinding(
                code="blob_too_large",
                severity="error",
                path=path,
                message=f"Blob '{path}' ({size} bytes) exceeds max_blob_bytes ({max_bytes}).",
            )
        ]

    raw_bytes = _run_git_bytes(
        repo_path, "cat-file", "blob", f"{rev_spec}:{path}", timeout=timeout, environ=environ
    )
    if b"\x00" in raw_bytes:
        if path.endswith(_MARKDOWN_EXTENSIONS):
            return None, [
                CheckFinding(
                    code="binary_markdown_rejected",
                    severity="error",
                    path=path,
                    message=f"Binary NUL bytes are not allowed in Markdown file '{path}'.",
                )
            ]
        return None, []

    try:
        return raw_bytes.decode("utf-8"), []
    except UnicodeDecodeError:
        return None, [
            CheckFinding(
                code="invalid_utf8",
                severity="error",
                path=path,
                message=f"Text file '{path}' is not valid UTF-8.",
            )
        ]


def _collect_ref_diff_and_commits(
    repo_path: Path,
    update: RefUpdate,
    *,
    timeout: float,
    environ: Mapping[str, str] | None,
) -> tuple[list[_DiffEntry], list[str]]:
    if _is_zero_oid(update.new_oid):
        return [], []

    if not _is_zero_oid(update.old_oid):
        commits_raw = _run_git_text(
            repo_path,
            "rev-list",
            f"{update.old_oid}..{update.new_oid}",
            timeout=timeout,
            environ=environ,
        )
        commits = [line.strip() for line in commits_raw.splitlines() if line.strip()]
        diff_raw = _run_git_bytes(
            repo_path,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--name-status",
            "-z",
            "-M",
            update.old_oid,
            update.new_oid,
            timeout=timeout,
            environ=environ,
        )
        return _parse_diff_tree_z(diff_raw), commits

    # New ref (old_oid is all-zeros): exclude commits already reachable from other refs.
    refs_out = _run_git_text(
        repo_path,
        "for-each-ref",
        "--format=%(refname)%00%(objectname)",
        timeout=timeout,
        environ=environ,
    )
    other_oids: list[str] = []
    for line in refs_out.splitlines():
        if "\x00" not in line:
            continue
        rname, oid = line.split("\x00", 1)
        if rname != update.refname and oid:
            other_oids.append(oid)

    rev_args = ["rev-list", update.new_oid]
    if other_oids:
        rev_args.append("--not")
        rev_args.extend(other_oids)
    commits_raw = _run_git_text(repo_path, *rev_args, timeout=timeout, environ=environ)
    commits = [line.strip() for line in commits_raw.splitlines() if line.strip()]
    if not commits:
        return [], []

    oldest = commits[-1]
    parents_line = _run_git_text(
        repo_path, "rev-list", "--parents", "-n", "1", oldest, timeout=timeout, environ=environ
    ).strip()
    parent_tokens = parents_line.split()[1:]

    commit_set = set(commits)
    if not parent_tokens:
        base_oid = _empty_tree_oid(repo_path, timeout=timeout, environ=environ)
        diff_raw = _run_git_bytes(
            repo_path,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--name-status",
            "-z",
            "-M",
            base_oid,
            update.new_oid,
            timeout=timeout,
            environ=environ,
        )
        return _parse_diff_tree_z(diff_raw), commits

    if len(parent_tokens) == 1 and parent_tokens[0] not in commit_set:
        diff_raw = _run_git_bytes(
            repo_path,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--name-status",
            "-z",
            "-M",
            parent_tokens[0],
            update.new_oid,
            timeout=timeout,
            environ=environ,
        )
        return _parse_diff_tree_z(diff_raw), commits

    seen_paths: dict[str, _DiffEntry] = {}
    for sha in reversed(commits):
        raw_c = _run_git_bytes(
            repo_path,
            "diff-tree",
            "-r",
            "--no-commit-id",
            "--name-status",
            "-z",
            "-M",
            "--root",
            "-m",
            sha,
            timeout=timeout,
            environ=environ,
        )
        for entry in _parse_diff_tree_z(raw_c):
            seen_paths[entry.path] = entry
    return list(seen_paths.values()), commits


def _is_protected_change_approved(
    change: ProtectedChange,
    *,
    config: PreReceiveConfig,
    manifest: _ApprovalManifest,
    touching_commits: Sequence[str],
    commit_infos: Mapping[str, _CommitInfo],
) -> bool:
    if config.approval_checker is not None:
        return bool(config.approval_checker(change))

    check_commits = tuple(touching_commits) if touching_commits else change.commits
    if check_commits and all(sha in manifest.approved_commits for sha in check_commits):
        return True

    candidate_refs = list(change.decision_refs)
    for sha in check_commits:
        info = commit_infos.get(sha)
        if info is not None:
            candidate_refs.extend(info.decision_refs)

    for ref_id in candidate_refs:
        if ref_id not in manifest.approved_decisions:
            continue
        scope = manifest.decision_scopes.get(ref_id)
        if scope is None:
            return True
        allowed_paths, allowed_refname = scope
        if allowed_refname is not None and allowed_refname != change.refname:
            continue
        if allowed_paths is not None:
            targets = [change.path]
            if change.old_path is not None:
                targets.append(change.old_path)
            if not all(t in allowed_paths for t in targets):
                continue
        return True

    return False


def _push_options_from_env(environ: Mapping[str, str] | None) -> dict[str, str]:
    src = environ if environ is not None else os.environ
    raw_count = src.get("GIT_PUSH_OPTION_COUNT")
    if not raw_count:
        return {}
    try:
        count = int(raw_count)
    except ValueError:
        return {}
    options: dict[str, str] = {}
    for idx in range(max(count, 0)):
        item = src.get(f"GIT_PUSH_OPTION_{idx}", "")
        if "=" in item:
            k, v = item.split("=", 1)
            options[k.strip()] = v.strip()
        elif item.strip():
            options[item.strip()] = "true"
    return options


def _append_audit_log(
    path: Path,
    *,
    now: datetime,
    configured_mode: Mode,
    effective_mode: Mode,
    allowed: bool,
    files_checked: int,
    committer: str | None,
    precondition: PreconditionStatus | None,
    updates: Sequence[RefUpdate],
    findings: Sequence[CheckFinding],
) -> None:
    if path.is_symlink():
        raise ValueError("audit_log_path must not be a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    pre_blocked = (
        configured_mode == "enforce"
        and precondition is not None
        and not precondition.allowed
    )
    pre_reasons = list(precondition.reasons) if pre_blocked and precondition is not None else []
    payload = {
        "schema": AUDIT_LOG_SCHEMA,
        "event_type": "push_audit",
        "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date": now.date().isoformat(),
        "configured_mode": configured_mode,
        "effective_mode": effective_mode,
        "decision": "allow" if allowed else "reject",
        "clean": len(findings) == 0 and not pre_blocked,
        "finding_count": len(findings),
        "files_checked": files_checked,
        "committer": committer,
        "precondition_blocked": pre_blocked,
        "precondition_reasons": pre_reasons,
        "refs": [
            {"refname": u.refname, "old_oid": u.old_oid, "new_oid": u.new_oid} for u in updates
        ],
        "findings": [f.to_dict() for f in findings],
    }
    line = json.dumps(payload, ensure_ascii=False, sort_keys=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def evaluate_prereceive(
    repo_path: Path,
    updates: Sequence[RefUpdate],
    config: PreReceiveConfig | None = None,
    *,
    push_options: Mapping[str, str] | None = None,
    committer: str | None = None,
    as_of: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> PushEvaluationResult:
    """Evaluate pushed ref updates against ``PreReceiveConfig`` in a local bare repo."""

    cfg = config if config is not None else PreReceiveConfig()
    now = _ensure_utc(as_of) if as_of is not None else datetime.now(UTC)
    options = dict(push_options) if push_options is not None else _push_options_from_env(environ)
    summary_messages: list[str] = []

    precondition: PreconditionStatus | None = None
    effective_mode: Mode = cfg.mode
    if cfg.mode == "enforce" and not cfg.force_check:
        precondition = check_enforce_preconditions(cfg, as_of=now)
        if not precondition.allowed:
            effective_mode = "audit"
            summary_messages.append(
                "pre-receive enforce requested, but precondition gate blocked flip "
                f"({', '.join(precondition.reasons)}); staying in audit mode."
            )

    manifest = _load_approval_manifest(cfg)
    findings: list[CheckFinding] = []
    files_checked = 0
    observed_committer = committer

    push_decision_refs: list[str] = []
    for opt_key in ("decision_ref", "candidate_apply_ref"):
        if opt_key in options and options[opt_key]:
            push_decision_refs.append(options[opt_key])

    scanned_secret_blobs: set[str] = set()

    for update in updates:
        if _is_zero_oid(update.new_oid):
            if update.refname in cfg.protected_refs and cfg.require_approval_for_protected:
                change = ProtectedChange(
                    refname=update.refname,
                    old_oid=update.old_oid,
                    new_oid=update.new_oid,
                    status="D",
                    path=update.refname,
                    old_path=update.refname,
                    commits=(),
                    decision_refs=tuple(push_decision_refs),
                    committer=observed_committer,
                )
                if not _is_protected_change_approved(
                    change,
                    config=cfg,
                    manifest=manifest,
                    touching_commits=(),
                    commit_infos={},
                ):
                    findings.append(
                        CheckFinding(
                            code="protected_ref_deletion",
                            severity="error",
                            path=update.refname,
                            message=(
                                f"Unapproved deletion of protected ref '{update.refname}' blocked."
                            ),
                        )
                    )
            continue

        diff_entries, commits = _collect_ref_diff_and_commits(
            repo_path, update, timeout=cfg.git_timeout_seconds, environ=environ
        )
        commit_infos = _read_commit_infos(
            repo_path, commits, timeout=cfg.git_timeout_seconds, environ=environ
        )
        if observed_committer is None and commits:
            latest_info = commit_infos.get(commits[0])
            if latest_info is not None and latest_info.committer:
                observed_committer = latest_info.committer

        # Map each changed path to the commits in old..new that touched it.
        commits_by_path: dict[str, list[str]] = defaultdict(list)
        per_commit_blobs: list[tuple[str, str]] = []
        for sha in commits:
            raw_c = _run_git_bytes(
                repo_path,
                "diff-tree",
                "-r",
                "--no-commit-id",
                "--name-status",
                "-z",
                "--root",
                "-m",
                sha,
                timeout=cfg.git_timeout_seconds,
                environ=environ,
            )
            for c_entry in _parse_diff_tree_z(raw_c):
                commits_by_path[c_entry.path].append(sha)
                if c_entry.old_path is not None:
                    commits_by_path[c_entry.old_path].append(sha)
                if not c_entry.status.startswith("D"):
                    per_commit_blobs.append((sha, c_entry.path))

        for entry in diff_entries:
            touches_protected = _is_protected_path(entry.path, cfg) or (
                entry.old_path is not None and _is_protected_path(entry.old_path, cfg)
            )
            if touches_protected and cfg.require_approval_for_protected:
                touching = commits_by_path.get(entry.path, commits)
                change = ProtectedChange(
                    refname=update.refname,
                    old_oid=update.old_oid,
                    new_oid=update.new_oid,
                    status=entry.status,
                    path=entry.path,
                    old_path=entry.old_path,
                    commits=tuple(commits),
                    decision_refs=tuple(push_decision_refs),
                    committer=observed_committer,
                )
                if not _is_protected_change_approved(
                    change,
                    config=cfg,
                    manifest=manifest,
                    touching_commits=touching,
                    commit_infos=commit_infos,
                ):
                    findings.append(
                        CheckFinding(
                            code="unapproved_protected_mutation",
                            severity="error",
                            path=entry.path,
                            message=(
                                f"Direct mutation ({entry.status}) of protected authority path "
                                f"'{entry.path}' requires approved candidate/apply decision_ref."
                            ),
                        )
                    )

            if entry.status.startswith("D"):
                continue

            files_checked += 1
            text, read_findings = _read_blob_text(
                repo_path,
                update.new_oid,
                entry.path,
                max_bytes=cfg.max_blob_bytes,
                timeout=cfg.git_timeout_seconds,
                environ=environ,
            )
            findings.extend(read_findings)
            if text is None:
                continue

            # Secret check on final blob
            blob_oid = _run_git_text(
                repo_path,
                "rev-parse",
                f"{update.new_oid}:{entry.path}",
                timeout=cfg.git_timeout_seconds,
                environ=environ,
            ).strip()
            if blob_oid not in scanned_secret_blobs:
                scanned_secret_blobs.add(blob_oid)
                findings.extend(scan_secrets(entry.path, text, scanner=cfg.secret_scanner))

            # Prompt-injection check on text/markdown files (or protected paths)
            if _is_text_scanned_path(entry.path) or _is_protected_path(entry.path, cfg):
                findings.extend(
                    scan_prompt_injection(
                        entry.path,
                        text,
                        extra_patterns=cfg.injection_patterns,
                        include_baseline=cfg.include_baseline_injection_checks,
                        custom_scanner=cfg.injection_scanner,
                    )
                )

            # Frontmatter schema check on markdown files
            if _is_frontmatter_checked_path(entry.path, cfg):
                findings.extend(
                    validate_frontmatter(
                        entry.path,
                        text,
                        required_keys=cfg.required_frontmatter_keys,
                        strict_memory_schema=cfg.strict_memory_schema,
                        meta_prefixes=cfg.protected_prefixes,
                    )
                )
                if cfg.frontmatter_validator is not None:
                    findings.extend(cfg.frontmatter_validator(entry.path, text))

        # Also scan newly introduced commit blobs in old..new for secrets so
        # intermediate commits cannot sneak secrets into git object history.
        for sha, c_path in per_commit_blobs:
            try:
                c_blob_oid = _run_git_text(
                    repo_path,
                    "rev-parse",
                    f"{sha}:{c_path}",
                    timeout=cfg.git_timeout_seconds,
                    environ=environ,
                ).strip()
            except RuntimeError:
                continue
            if c_blob_oid in scanned_secret_blobs:
                continue
            scanned_secret_blobs.add(c_blob_oid)
            c_text, _ = _read_blob_text(
                repo_path,
                sha,
                c_path,
                max_bytes=cfg.max_blob_bytes,
                timeout=cfg.git_timeout_seconds,
                environ=environ,
            )
            if c_text is not None:
                findings.extend(scan_secrets(c_path, c_text, scanner=cfg.secret_scanner))

    has_blocking = any(f.severity == "error" for f in findings)
    allowed = True if effective_mode == "audit" else not has_blocking
    exit_code = 0 if allowed else 1

    if findings:
        prefix = "REJECTED" if not allowed else "AUDIT"
        for f in findings:
            summary_messages.append(f"[{prefix}] {f.code} ({f.path}): {f.message}")

    audit_logged = False
    if cfg.audit_log_path is not None:
        _append_audit_log(
            cfg.audit_log_path,
            now=now,
            configured_mode=cfg.mode,
            effective_mode=effective_mode,
            allowed=allowed,
            files_checked=files_checked,
            committer=observed_committer,
            precondition=precondition,
            updates=updates,
            findings=findings,
        )
        audit_logged = True

    return PushEvaluationResult(
        configured_mode=cfg.mode,
        effective_mode=effective_mode,
        allowed=allowed,
        exit_code=exit_code,
        ref_updates=tuple(updates),
        files_checked=files_checked,
        findings=tuple(findings),
        precondition=precondition,
        audit_logged=audit_logged,
        summary_messages=tuple(summary_messages),
    )


def parse_prereceive_stdin(stdin_text: str) -> list[RefUpdate]:
    """Parse git pre-receive stdin lines of ``<old_oid> <new_oid> <refname>``."""

    updates: list[RefUpdate] = []
    for raw_line in stdin_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 2)
        if len(parts) != 3:
            raise ValueError(f"invalid pre-receive stdin line: {raw_line!r}")
        updates.append(RefUpdate(old_oid=parts[0], new_oid=parts[1], refname=parts[2]))
    return updates


def run_hook_from_streams(
    repo_path: Path,
    stdin: TextIO,
    stderr: TextIO,
    config: PreReceiveConfig | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Execute pre-receive evaluation from git hook streams and write safe stderr."""

    updates = parse_prereceive_stdin(stdin.read())
    result = evaluate_prereceive(repo_path, updates, config, environ=environ)
    for msg in result.summary_messages:
        stderr.write(msg + "\n")
    return result.exit_code


def render_hook_script(
    python_executable: str | Path,
    config_path: Path | None = None,
    *,
    extra_args: Sequence[str] = (),
) -> str:
    """Render a POSIX shell ``pre-receive`` hook wrapper (for tests or Leo deploy)."""

    parts = ["exec", shlex.quote(str(python_executable)), "-m", "memfw.meta.ide_prereceive"]
    if config_path is not None:
        parts.extend(["--config", shlex.quote(str(config_path))])
    for arg in extra_args:
        parts.append(shlex.quote(arg))
    return "#!/bin/sh\nset -eu\n" + " ".join(parts) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m memfw.meta.ide_prereceive``."""

    parser = argparse.ArgumentParser(
        prog="memfw.meta.ide_prereceive",
        description="Obsidian IDE / fleet-memory git pre-receive evaluator (audit mode default).",
    )
    parser.add_argument("--repo", type=Path, default=None, help="Path to local bare git repo.")
    parser.add_argument("--config", type=Path, default=None, help="Path to JSON config file.")
    parser.add_argument("--mode", choices=ALLOWED_MODES, default=None, help="Override mode.")
    parser.add_argument("--audit-log", type=Path, default=None, help="JSONL audit log path.")
    parser.add_argument(
        "--inventory", type=Path, default=None, help="Committer inventory JSON path."
    )
    parser.add_argument(
        "--leo-approved",
        action="store_true",
        default=False,
        help="Explicit Leo approval flag for enforce transition.",
    )
    parser.add_argument(
        "--force-check",
        action="store_true",
        default=False,
        help="Isolated test-only override to bypass enforce precondition history check.",
    )
    parser.add_argument(
        "--check-preconditions",
        action="store_true",
        default=False,
        help="Check audit -> enforce preconditions and print JSON status (exit 0 iff allowed).",
    )
    parser.add_argument(
        "--inventory-from-audit",
        action="store_true",
        default=False,
        help="Emit a draft CommitterInventoryReport JSON from --audit-log.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    env = os.environ
    config_path = args.config
    if config_path is None and env.get("MEMFW_PRERECEIVE_CONFIG"):
        config_path = Path(env["MEMFW_PRERECEIVE_CONFIG"])

    cfg = (
        PreReceiveConfig.from_json_file(config_path)
        if config_path is not None
        else PreReceiveConfig()
    )

    cfg = replace(
        cfg,
        mode=args.mode if args.mode is not None else cfg.mode,
        audit_log_path=args.audit_log if args.audit_log is not None else cfg.audit_log_path,
        committer_inventory_path=(
            args.inventory if args.inventory is not None else cfg.committer_inventory_path
        ),
        leo_approved=True if args.leo_approved else cfg.leo_approved,
        force_check=True if args.force_check else cfg.force_check,
    )

    if args.inventory_from_audit:
        if cfg.audit_log_path is None:
            sys.stderr.write("--audit-log is required with --inventory-from-audit\n")
            return 2
        report = build_committer_inventory(cfg.audit_log_path)
        sys.stdout.write(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n")
        return 0

    if args.check_preconditions:
        status = check_enforce_preconditions(cfg)
        sys.stdout.write(json.dumps(status.to_dict(), ensure_ascii=False, indent=2) + "\n")
        return 0 if status.allowed else 1

    repo_path = args.repo if args.repo is not None else Path(env.get("GIT_DIR", "."))
    return run_hook_from_streams(repo_path, sys.stdin, sys.stderr, cfg, environ=env)


if __name__ == "__main__":
    raise SystemExit(main())
