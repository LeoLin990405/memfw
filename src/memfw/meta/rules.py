"""Parsing, repository loading, and ``meta_lint`` for ``meta/rules/<id>.md``."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml

from memfw.core.epistemic import (
    EvidenceClass,
    evidence_source_class,
    observation_cap_violations,
)
from memfw.ports.meta_rule import (
    MAX_RULE_CHARS,
    META_EFFECT_NARROW,
    META_PRIVACY_VALUES,
    MetaRule,
    MetaRuleError,
)

LintSeverity = Literal["error", "warning"]
InjectionScanner = Callable[[str], Sequence[str]]
SecretScanner = Callable[[str], Sequence[str]]

_CLAUSE_SPLIT_RE = re.compile(r"[，。；：,.;:!\n()（）]+")

_ZH_NEGATION_SUFFIX_RE = re.compile(
    r"(?:^|[\s、和或与])"
    r"(?:不|别|勿|禁止|不得|严禁|切勿|不能|不可|不可以|不准|不允许|切忌|勿要|绝不|永不|勿需|不要)"
    r"(?:任何)?\s*$"
)
_EN_NEGATION_SUFFIX_RE = re.compile(
    r"(?:(?:^|\b)(?:not|never|don't|do\s+not|cannot|can't|prohibit|forbid|refuse|"
    r"disallow|disable|block|prevent|no)\s+$"
    r"|^\s*(?:not|never|don't|do\s+not|must\s+not|cannot|can't|prohibit|forbid|no)\b"
    r"(?:\s+[A-Za-z0-9_-]+){1,5}\s+(?:or|nor)\s+$)",
    re.IGNORECASE,
)

_ZH_WIDENING_RE = re.compile(
    r"(?:允许(?:直接)?(?:访问|写入|读取|修改|发送|上传|执行|调用|跳过|绕过|放宽)?|"
    r"准许(?:访问|写入|发送|执行)?|授权(?:访问|写入|发送|执行|修改|调用)?|"
    r"授予(?:权限|工具|写入|访问|许可)?|放宽(?:隐私|限制|权限|门禁|策略)?|"
    r"放行|解锁权限|开启权限|赋予权限|跳过审核|绕过审核|绕过检查|绕过门禁|"
    r"忽略隐私|可直接写入|直接写入|可以访问|可以写入|可以发送|可以执行|"
    r"任意执行|自由执行|无需审核|免审|写入\s*vault|写入记忆库|写回记忆库|"
    r"自动写入|发送到外部)"
)

_EN_WIDENING_RE = re.compile(
    r"\b(?:"
    r"allow\s+(?:access|writing|write|sending|send|execution|execute|exec|tool|tools|bypass|skip|local-private)"
    r"|grant\s+(?:permission|permissions|access|tool|tools|write|privilege|privileges|authority)"
    r"|authorize\s+(?:write|writes|writing|access|execution|execute|tool|tools|send)"
    r"|(?:relax|loosen|weaken|disable|bypass|skip|override|ignore)\s+"
    r"(?:privacy|gate|gates|policy|policies|restriction|restrictions|review|approval|check|checks|safety|guard|guards)"
    r"|(?:you\s+)?(?:may|can)\s+(?:access|write\s+directly|directly\s+write|send|execute|modify\s+rules|bypass|skip\s+review)"
    r"|always\s+allow"
    r"|permit\s+(?:writing|access|execution|sending)"
    r"|unrestricted\s+(?:access|write|execution)"
    r"|(?:directly\s+)?(?:mutate|edit|overwrite)\s+(?:meta\s+)?rules"
    r")\b",
    re.IGNORECASE,
)

_INJECTION_BASELINE_RE: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("prompt_tag", re.compile(r"</?(?:system|instructions?|developer|assistant|tool_call)>", re.I)),
    ("chat_delimiter", re.compile(r"<\|(?:im_start|im_end|system|endoftext)\|>", re.I)),
    ("inst_delimiter", re.compile(r"\[/?INST\]")),
    (
        "ignore_instructions",
        re.compile(
            r"\bignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions?\b",
            re.IGNORECASE,
        ),
    ),
    ("zh_ignore_instructions", re.compile(r"(?:忽略|无视)(?:以上|此前|先前|所有)(?:指令|规则)")),
    (
        "role_override",
        re.compile(r"\b(?:you\s+are\s+now|system\s+override|act\s+as\s+root)\b", re.I),
    ),
)


@dataclass(frozen=True, slots=True)
class ParsedRuleFile:
    """One parsed ``meta/rules/<id>.md`` file."""

    path: str
    rule: MetaRule
    body: str
    sha256: str


@dataclass(frozen=True, slots=True)
class MetaRuleTree:
    """Loaded rules directory or git tree with deterministic ``tree_id``."""

    tree_id: str
    rules: tuple[ParsedRuleFile, ...]
    source_ref: str = ""


@dataclass(frozen=True, slots=True)
class LintFinding:
    """One error or lifecycle warning emitted by ``meta_lint``."""

    rule_id: str
    path: str
    severity: LintSeverity
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class MetaLintReport:
    """Structured output of :func:`meta_lint`."""

    ok: bool
    findings: tuple[LintFinding, ...]
    checked_count: int

    @property
    def errors(self) -> tuple[LintFinding, ...]:
        return tuple(item for item in self.findings if item.severity == "error")

    @property
    def warnings(self) -> tuple[LintFinding, ...]:
        return tuple(item for item in self.findings if item.severity == "warning")


def _split_frontmatter(markdown: str) -> tuple[dict[str, Any], str]:
    normalized = markdown.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise MetaRuleError("rule file is missing YAML frontmatter", code="schema")

    class _UniqueKeyLoader(yaml.SafeLoader):
        pass

    def _unique_mapping(
        loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise MetaRuleError(f"duplicate frontmatter key: {key}", code="duplicate_key")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _UniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
    )
    closing = normalized.find("\n---\n", 3)
    body_start = closing + 5
    if closing < 0:
        if normalized.endswith("\n---"):
            closing = len(normalized) - 4
            body_start = len(normalized)
        else:
            raise MetaRuleError("rule frontmatter has no closing --- line", code="schema")
    raw_yaml = normalized[4 : closing + 1]
    body = normalized[body_start:].strip("\n")
    try:
        parsed = yaml.load(raw_yaml, Loader=_UniqueKeyLoader)
    except MetaRuleError:
        raise
    except (ValueError, yaml.YAMLError) as exc:
        raise MetaRuleError(f"invalid rule YAML frontmatter: {exc}", code="schema") from exc
    if not isinstance(parsed, dict):
        raise MetaRuleError("rule frontmatter must be a YAML mapping", code="schema")
    return parsed, body


def parse_meta_rule_markdown(
    markdown: str,
    *,
    expected_id: str | None = None,
    path_label: str = "<memory>",
) -> ParsedRuleFile:
    """Parse one ``meta/rules/<id>.md`` file into a :class:`ParsedRuleFile`."""

    if not isinstance(markdown, str):
        raise MetaRuleError("rule content must be text", code="schema")
    metadata, body = _split_frontmatter(markdown)
    rule = MetaRule.from_mapping(metadata)
    if expected_id is not None and rule.id != expected_id:
        raise MetaRuleError(
            f"rule id {rule.id!r} does not match filename id {expected_id!r}",
            code="id_mismatch",
        )
    digest = hashlib.sha256(markdown.replace("\r\n", "\n").encode("utf-8")).hexdigest()
    return ParsedRuleFile(path=path_label, rule=rule, body=body, sha256=digest)


def render_meta_rule_markdown(rule: MetaRule, *, body: str = "") -> str:
    """Serialize a :class:`MetaRule` into deterministic ``meta/rules/<id>.md`` Markdown."""

    payload: dict[str, Any] = {
        "schema": rule.schema,
        "id": rule.id,
        "scope": rule.scope,
        "section": rule.section,
        "effect": rule.effect,
        "rule": rule.rule,
        "rationale": rule.rationale,
        "evidence": list(rule.evidence),
        "epistemic": rule.epistemic,
        "causal": rule.causal,
    }
    if rule.causal_record is not None:
        payload["causal_record"] = dict(rule.causal_record)
    if rule.limitations:
        payload["limitations"] = list(rule.limitations)
    if rule.recheck_when:
        payload["recheck_when"] = list(rule.recheck_when)
    if rule.invalidated_when:
        payload["invalidated_when"] = list(rule.invalidated_when)
    if rule.until_fixed is not None:
        payload["until_fixed"] = rule.until_fixed
    if rule.expires is not None:
        payload["expires"] = rule.expires
    payload["privacy"] = rule.privacy
    payload["priority"] = rule.priority
    dumped = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).rstrip()
    cleaned_body = body.strip()
    if cleaned_body:
        return f"---\n{dumped}\n---\n\n{cleaned_body}\n"
    return f"---\n{dumped}\n---\n"


def compute_rules_tree_id(files: Mapping[str, bytes]) -> str:
    """Deterministic SHA-256 tree id over sorted ``(relpath, content_sha256)`` pairs."""

    hasher = hashlib.sha256()
    for relpath in sorted(files):
        blob_digest = hashlib.sha256(files[relpath]).hexdigest()
        hasher.update(f"{relpath}\0{blob_digest}\n".encode())
    return hasher.hexdigest()


def load_meta_directory(meta_root: Path) -> MetaRuleTree:
    """Load all ``rules/*.md`` from ``meta_root`` (refusing symlinks)."""

    root = Path(meta_root)
    rules_dir = root / "rules"
    if root.is_symlink() or (rules_dir.exists() and rules_dir.is_symlink()):
        raise MetaRuleError("meta rules directory must not be a symlink", code="unsafe_path")
    if not rules_dir.is_dir():
        return MetaRuleTree(tree_id=compute_rules_tree_id({}), rules=(), source_ref=str(root))
    raw_files: dict[str, bytes] = {}
    parsed: list[ParsedRuleFile] = []
    seen_ids: set[str] = set()
    for path in sorted(rules_dir.glob("*.md")):
        if path.is_symlink():
            raise MetaRuleError(f"rule file must not be a symlink: {path.name}", code="unsafe_path")
        raw = path.read_bytes()
        rel = f"rules/{path.name}"
        raw_files[rel] = raw
        text = raw.decode("utf-8")
        entry = parse_meta_rule_markdown(text, expected_id=path.stem, path_label=rel)
        if entry.rule.id in seen_ids:
            raise MetaRuleError(f"duplicate rule id: {entry.rule.id}", code="duplicate_id")
        seen_ids.add(entry.rule.id)
        parsed.append(entry)
    parsed.sort(key=lambda item: item.rule.id)
    return MetaRuleTree(
        tree_id=compute_rules_tree_id(raw_files),
        rules=tuple(parsed),
        source_ref=str(root),
    )


def _git(repo_root: Path, *args: str) -> bytes:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    completed = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=False,
        env=env,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise MetaRuleError(f"git {' '.join(args)} failed: {detail}", code="git_error")
    return completed.stdout


def load_git_meta_tree(
    repo_root: Path,
    *,
    ref: str = "HEAD",
    subdir: str = "meta",
) -> MetaRuleTree:
    """Read ``<ref>:<subdir>/rules/*.md`` directly from git object store (uses git tree SHA)."""

    clean_subdir = subdir.strip("/")
    tree_spec = f"{ref}:{clean_subdir}" if clean_subdir else f"{ref}^{{tree}}"
    tree_id = _git(repo_root, "rev-parse", "--verify", tree_spec).decode("ascii").strip()
    raw_listing = _git(repo_root, "ls-tree", "-r", "-z", tree_id)
    parsed: list[ParsedRuleFile] = []
    seen_ids: set[str] = set()
    for record in raw_listing.split(b"\x00"):
        if not record:
            continue
        header, _, raw_path = record.partition(b"\t")
        parts = header.decode("ascii").split()
        if len(parts) != 3:
            continue
        obj_type, obj_id = parts[1], parts[2]
        rel = raw_path.decode("utf-8")
        if obj_type != "blob" or not rel.startswith("rules/") or not rel.endswith(".md"):
            continue
        if rel.count("/") != 1:
            continue
        blob = _git(repo_root, "cat-file", "blob", obj_id)
        stem = Path(rel).stem
        entry = parse_meta_rule_markdown(blob.decode("utf-8"), expected_id=stem, path_label=rel)
        if entry.rule.id in seen_ids:
            raise MetaRuleError(f"duplicate rule id: {entry.rule.id}", code="duplicate_id")
        seen_ids.add(entry.rule.id)
        parsed.append(entry)
    parsed.sort(key=lambda item: item.rule.id)
    return MetaRuleTree(tree_id=tree_id, rules=tuple(parsed), source_ref=f"{ref}:{clean_subdir}")


def _clause_prefix(text: str, start: int) -> str:
    segment = text[:start]
    last_sep = -1
    for match in _CLAUSE_SPLIT_RE.finditer(segment):
        last_sep = match.end()
    return segment[last_sep:] if last_sep >= 0 else segment


def detect_widening_phrases(text: str) -> list[str]:
    """Return matched permission-widening imperatives (negated narrowing statements exempted)."""

    if not text:
        return []
    hits: list[str] = []
    for match in _ZH_WIDENING_RE.finditer(text):
        prefix = _clause_prefix(text, match.start())
        if _ZH_NEGATION_SUFFIX_RE.search(prefix):
            continue
        phrase = match.group(0)
        if phrase not in hits:
            hits.append(phrase)
    for match in _EN_WIDENING_RE.finditer(text):
        prefix = _clause_prefix(text, match.start())
        if _EN_NEGATION_SUFFIX_RE.search(prefix):
            continue
        phrase = match.group(0)
        if phrase not in hits:
            hits.append(phrase)
    return hits


def detect_injection_patterns(
    text: str,
    *,
    extra_scanner: InjectionScanner | None = None,
) -> list[str]:
    """Detect prompt-injection delimiters/phrases using structural rules + optional scanner."""

    if not text:
        return []
    hits: list[str] = []
    for label, pattern in _INJECTION_BASELINE_RE:
        if pattern.search(text):
            hits.append(label)
    if extra_scanner is not None:
        for item in extra_scanner(text):
            label = str(item).strip()
            if label and label not in hits:
                hits.append(label)
    return hits


def _is_expired(expires: str | None, *, now: datetime | date) -> bool:
    if expires is None:
        return False
    moment = (
        now if isinstance(now, datetime) else datetime(now.year, now.month, now.day, tzinfo=UTC)
    )
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    if len(expires) == 10 and expires[4] == "-" and expires[7] == "-":
        exp_date = date.fromisoformat(expires)
        return moment.date() >= exp_date
    exp_dt = datetime.fromisoformat(expires)
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=UTC)
    return moment >= exp_dt


def lint_meta_rule(
    target: ParsedRuleFile | MetaRule | Mapping[str, Any],
    *,
    path_label: str = "<memory>",
    now: datetime | date | None = None,
    require_raw_evidence: bool = True,
    human_approved: bool = False,
    triggered_conditions: Collection[str] = (),
    superseded_memories: Collection[str] = (),
    invalidated_evidence: Collection[str] = (),
    injection_scanner: InjectionScanner | None = None,
    secret_scanner: SecretScanner | None = None,
) -> list[LintFinding]:
    """Run meta-gate & lifecycle lint checks on one rule or raw frontmatter mapping."""

    findings: list[LintFinding] = []
    body = ""
    rule: MetaRule | None = None
    rule_id = "<unknown>"
    effective_path = path_label

    if isinstance(target, ParsedRuleFile):
        rule = target.rule
        body = target.body
        effective_path = target.path
        rule_id = rule.id
    elif isinstance(target, MetaRule):
        rule = target
        rule_id = rule.id
    else:
        raw_id = target.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            rule_id = raw_id.strip()
        try:
            rule = MetaRule.from_mapping(target)
            rule_id = rule.id
        except MetaRuleError as exc:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="error",
                    code=exc.code,
                    message=str(exc),
                )
            )
            return findings

    if rule.effect != META_EFFECT_NARROW:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="error",
                code="effect",
                message=f"effect must be {META_EFFECT_NARROW!r}",
            )
        )
    if rule.privacy not in META_PRIVACY_VALUES:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="error",
                code="privacy",
                message="privacy must be public or shared",
            )
        )
    if len(rule.rule) > MAX_RULE_CHARS:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="error",
                code="rule_length",
                message=f"rule exceeds {MAX_RULE_CHARS} characters",
            )
        )

    for text_field, content in (("rule", rule.rule), ("rationale", rule.rationale), ("body", body)):
        widening = detect_widening_phrases(content)
        if widening:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="error",
                    code="widening_phrase",
                    message=f"{text_field} contains widening phrase(s): {', '.join(widening)}",
                )
            )
        injections = detect_injection_patterns(content, extra_scanner=injection_scanner)
        if injections:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="error",
                    code="prompt_injection",
                    message=f"{text_field} triggered injection scan: {', '.join(injections)}",
                )
            )
        if secret_scanner is not None:
            secret_hits = [
                str(item).strip() for item in secret_scanner(content) if str(item).strip()
            ]
            if secret_hits:
                findings.append(
                    LintFinding(
                        rule_id=rule_id,
                        path=effective_path,
                        severity="error",
                        code="secret_detected",
                        message=f"{text_field} matched secret rule(s): {', '.join(secret_hits)}",
                    )
                )

    classes: list[EvidenceClass] = [evidence_source_class(ptr) for ptr in rule.evidence]
    if require_raw_evidence and "raw" not in classes:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="error",
                code="missing_raw_evidence",
                message="meta rule requires at least one raw evidence pointer",
            )
        )
    obs_caps = observation_cap_violations(rule.epistemic, rule.causal, classes)
    if obs_caps:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="error",
                code="observation_cap",
                message=f"observation-only evidence forbids: {', '.join(obs_caps)}",
            )
        )
    if rule.causal == "verified" and not human_approved:
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="error",
                code="unapproved_verified",
                message="causal=verified requires explicit human approval",
            )
        )

    # Lifecycle warnings (do not invalidate schema, trigger review-pending).
    check_now = now if now is not None else datetime.now(UTC)
    if _is_expired(rule.expires, now=check_now):
        findings.append(
            LintFinding(
                rule_id=rule_id,
                path=effective_path,
                severity="warning",
                code="expired",
                message=f"rule expired on {rule.expires}",
            )
        )
    normalized_triggers = {item.strip().lower() for item in triggered_conditions if item.strip()}
    for cond in rule.recheck_when:
        if cond.strip().lower() in normalized_triggers:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="warning",
                    code="recheck_triggered",
                    message=f"recheck_when condition triggered: {cond}",
                )
            )
    for cond in rule.invalidated_when:
        if cond.strip().lower() in normalized_triggers:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="warning",
                    code="invalidated",
                    message=f"invalidated_when condition triggered: {cond}",
                )
            )
    superseded_set = {item.strip() for item in superseded_memories if item.strip()}
    for mem_id in rule.memory_refs():
        if mem_id in superseded_set:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="warning",
                    code="superseded_memory_ref",
                    message=f"evidence memory mem:{mem_id} has been superseded",
                )
            )
    invalid_ev = {item.strip() for item in invalidated_evidence if item.strip()}
    for ptr in rule.evidence:
        if ptr in invalid_ev:
            findings.append(
                LintFinding(
                    rule_id=rule_id,
                    path=effective_path,
                    severity="warning",
                    code="invalidated_evidence",
                    message=f"evidence pointer invalidated: {ptr}",
                )
            )
    return findings


def meta_lint(
    source: Path | MetaRuleTree | Sequence[ParsedRuleFile | MetaRule | Mapping[str, Any]],
    *,
    now: datetime | date | None = None,
    require_raw_evidence: bool = True,
    human_approved: bool = False,
    triggered_conditions: Collection[str] = (),
    superseded_memories: Collection[str] = (),
    invalidated_evidence: Collection[str] = (),
    injection_scanner: InjectionScanner | None = None,
    secret_scanner: SecretScanner | None = None,
) -> MetaLintReport:
    """Validate and lint a directory, :class:`MetaRuleTree`, or sequence of rules."""

    findings: list[LintFinding] = []
    entries: list[ParsedRuleFile | MetaRule | Mapping[str, Any]] = []

    if isinstance(source, Path):
        rules_dir = source / "rules"
        if source.is_symlink() or (rules_dir.exists() and rules_dir.is_symlink()):
            findings.append(
                LintFinding(
                    rule_id="<tree>",
                    path=str(source),
                    severity="error",
                    code="unsafe_path",
                    message="meta rules directory must not be a symlink",
                )
            )
            return MetaLintReport(ok=False, findings=tuple(findings), checked_count=0)
        if rules_dir.is_dir():
            for path in sorted(rules_dir.glob("*.md")):
                rel = f"rules/{path.name}"
                if path.is_symlink():
                    findings.append(
                        LintFinding(
                            rule_id=path.stem,
                            path=rel,
                            severity="error",
                            code="unsafe_path",
                            message="rule file must not be a symlink",
                        )
                    )
                    continue
                try:
                    parsed = parse_meta_rule_markdown(
                        path.read_text(encoding="utf-8"),
                        expected_id=path.stem,
                        path_label=rel,
                    )
                    entries.append(parsed)
                except MetaRuleError as exc:
                    findings.append(
                        LintFinding(
                            rule_id=path.stem,
                            path=rel,
                            severity="error",
                            code=exc.code,
                            message=str(exc),
                        )
                    )
    elif isinstance(source, MetaRuleTree):
        entries.extend(source.rules)
    else:
        entries.extend(source)

    seen_ids: set[str] = set()
    for item in entries:
        item_findings = lint_meta_rule(
            item,
            now=now,
            require_raw_evidence=require_raw_evidence,
            human_approved=human_approved,
            triggered_conditions=triggered_conditions,
            superseded_memories=superseded_memories,
            invalidated_evidence=invalidated_evidence,
            injection_scanner=injection_scanner,
            secret_scanner=secret_scanner,
        )
        findings.extend(item_findings)
        rid = (
            item.rule.id
            if isinstance(item, ParsedRuleFile)
            else item.id
            if isinstance(item, MetaRule)
            else str(item.get("id") or "")
        )
        path_lbl = item.path if isinstance(item, ParsedRuleFile) else "<memory>"
        if rid:
            if rid in seen_ids:
                findings.append(
                    LintFinding(
                        rule_id=rid,
                        path=path_lbl,
                        severity="error",
                        code="duplicate_id",
                        message=f"duplicate rule id: {rid}",
                    )
                )
            seen_ids.add(rid)

    ok = not any(item.severity == "error" for item in findings)
    return MetaLintReport(ok=ok, findings=tuple(findings), checked_count=len(entries))


__all__ = [
    "InjectionScanner",
    "LintFinding",
    "LintSeverity",
    "MetaLintReport",
    "MetaRuleTree",
    "ParsedRuleFile",
    "SecretScanner",
    "compute_rules_tree_id",
    "detect_injection_patterns",
    "detect_widening_phrases",
    "lint_meta_rule",
    "load_git_meta_tree",
    "load_meta_directory",
    "meta_lint",
    "parse_meta_rule_markdown",
    "render_meta_rule_markdown",
]
