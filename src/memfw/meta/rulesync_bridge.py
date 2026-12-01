"""B1 comparison bridge between W1 ``memfw.meta.renderer`` and ``rulesync`` v43.11.0.

This L3 module compiles ``memfw-meta-rule/1`` rules (our single source of truth)
into a ``rulesync`` workspace layout (``.rulesync/rules/*.md`` + ``rulesync.jsonc``)
strictly inside synthetic/temporary directories, probes for a local ``rulesync``
binary without ever downloading packages over the network, and compares W1 vs
``rulesync`` on coverage, content consistency, and maintenance cost.

External CLI boundary: ``rulesync`` is invoked solely as an external,
user-installed CLI tool (via ``shutil.which("rulesync")`` or an explicit
executable path, refusing ``npx``/package downloaders) and is NOT bundled or
redistributed with ``memfw``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, Literal

import yaml

from memfw.ports.meta_rule import (
    META_DOC_SCHEMA,
    META_EFFECT_NARROW,
    META_PRIVACY_VALUES,
    META_RENDERER_VERSION,
    META_RULE_SCHEMA,
    MetaRule,
    MetaRuleError,
    clean_identity_text,
)

from .lifecycle import (
    RecheckPredicate,
    compute_meta_version,
    evaluate_lifecycle,
)
from .renderer import (
    TRUSTED_NARROWING_NOTICE,
    TRUSTED_SNIPPET_AUTH,
    SnippetRenderResult,
    inject_meta_snippet,
    render_snippet,
)
from .rules import (
    MetaRuleTree,
    ParsedRuleFile,
    compute_rules_tree_id,
    detect_injection_patterns,
    detect_widening_phrases,
)

RULESYNC_SPEC_VERSION: Final = "43.11.0"
RULESYNC_CONFIG_SCHEMA_URL: Final = (
    "https://github.com/dyoshikawa/rulesync/releases/latest/download/config-schema.json"
)
DEFAULT_RULESYNC_BASE_DIRS: Final[tuple[str, ...]] = (".",)
DEFAULT_RULESYNC_FEATURES: Final[tuple[str, ...]] = ("rules",)
ROOT_RULE_FILENAME: Final = "memfw-meta-root.md"

#: Protected user-home subdirectories and instruction files that must never be touched.
PROTECTED_HOME_DIRS: Final[tuple[str, ...]] = (
    ".claude",
    ".codex",
    ".gemini",
    ".cursor",
    ".config",
    ".agents",
    ".agent",
    ".kimi",
    ".grok",
    ".opencode",
    ".qwen",
    ".deepseek",
    ".github",
    ".rulesync",
)
PROTECTED_HOME_FILES: Final[tuple[str, ...]] = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "QWEN.md",
    "rulesync.jsonc",
)
PROTECTED_REPO_TARGETS: Final[tuple[str, ...]] = (*PROTECTED_HOME_DIRS, *PROTECTED_HOME_FILES)

_SYSTEM_ROOT_GUARDS: Final[tuple[str, ...]] = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/Applications",
)
POTENTIAL_WORKSPACE_TARGETS: Final[tuple[str, ...]] = (
    "CLAUDE.md",
    "AGENTS.md",
    "GEMINI.md",
    "QWEN.md",
    "rulesync.jsonc",
    ".cursorrules",
    ".claude",
    ".claude/memories",
    ".claude/rules",
    ".codex",
    ".codex/memories",
    ".codex/rules",
    ".gemini",
    ".gemini/memories",
    ".gemini/rules",
    ".cursor",
    ".cursor/rules",
    ".github",
    ".github/copilot-instructions.md",
    ".github/instructions",
    ".agents",
    ".agents/rules",
    ".agent",
    ".agent/rules",
    ".opencode",
    ".opencode/memories",
    ".opencode/rules",
    ".qwen",
    ".qwen/memories",
    ".qwen/rules",
    ".kimi",
    ".kimi/rules",
    ".grok",
    ".grok/rules",
    ".deepseek",
    ".deepseek/rules",
    ".rulesync",
    ".rulesync/rules",
)
_DISALLOWED_CLI_BINARIES: Final[frozenset[str]] = frozenset(
    {"npx", "npm", "pnpm", "yarn", "bunx", "bun"}
)
_SLUG_RE: Final = re.compile(r"[^a-z0-9_.-]+")

RulesyncSupportKind = Literal["native", "agentsmd_fallback"]
RulesyncRunner = Callable[[Path, tuple[str, ...]], tuple[int, str, str]]


@dataclass(frozen=True, slots=True)
class AgentTargetSpec:
    """Target mapping and verification metadata for one AI coding agent."""

    agent_id: str
    display_name: str
    aliases: tuple[str, ...]
    rulesync_target: str
    rulesync_support: RulesyncSupportKind
    candidate_rulesync_targets: tuple[str, ...]
    upstream_verified: bool
    reads_agents_md: bool
    rulesync_output_paths: tuple[str, ...]
    rulesync_scan_globs: tuple[str, ...]
    w1_output_path: str
    w1_target_kind: str
    notes: str

    def all_names(self) -> tuple[str, ...]:
        return (self.agent_id, *self.aliases)

    def matches_rule(
        self,
        rule: MetaRule,
        capabilities: Collection[str] = (),
        requested_name: str = "",
    ) -> bool:
        """Check whether ``rule`` applies to this agent under any known alias."""

        kind, target = rule.scope_kind()
        if kind == "base":
            return True
        if kind == "capability":
            return target in {item.strip().lower() for item in capabilities}
        names = {item.lower() for item in self.all_names()}
        if requested_name.strip():
            names.add(requested_name.strip().lower())
        return target in names

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "display_name": self.display_name,
            "aliases": list(self.aliases),
            "rulesync_target": self.rulesync_target,
            "rulesync_support": self.rulesync_support,
            "candidate_rulesync_targets": list(self.candidate_rulesync_targets),
            "upstream_verified": self.upstream_verified,
            "reads_agents_md": self.reads_agents_md,
            "rulesync_output_paths": list(self.rulesync_output_paths),
            "w1_output_path": self.w1_output_path,
            "w1_target_kind": self.w1_target_kind,
            "notes": self.notes,
        }


KNOWN_AGENT_SPECS: Final[dict[str, AgentTargetSpec]] = {
    "claudecode": AgentTargetSpec(
        agent_id="claudecode",
        display_name="Claude Code",
        aliases=("claude", "claude-code"),
        rulesync_target="claudecode",
        rulesync_support="native",
        candidate_rulesync_targets=("claudecode",),
        upstream_verified=True,
        reads_agents_md=False,
        rulesync_output_paths=("CLAUDE.md", ".claude/memories/<rule-id>.md"),
        rulesync_scan_globs=("CLAUDE.md", ".claude/memories/*.md", ".claude/rules/*.md"),
        w1_output_path="CLAUDE.md",
        w1_target_kind="manual",
        notes=(
            "Claude Code does NOT read AGENTS.md; requires dedicated CLAUDE.md and "
            ".claude/memories/*.md."
        ),
    ),
    "codexcli": AgentTargetSpec(
        agent_id="codexcli",
        display_name="Codex CLI",
        aliases=("codex", "codex-cli"),
        rulesync_target="codexcli",
        rulesync_support="native",
        candidate_rulesync_targets=("codexcli",),
        upstream_verified=True,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md", ".codex/memories/<rule-id>.md"),
        rulesync_scan_globs=("AGENTS.md", ".codex/memories/*.md", ".codex/rules/*.md"),
        w1_output_path="AGENTS.md",
        w1_target_kind="hub",
        notes="Codex CLI reads AGENTS.md at workspace root plus optional .codex/memories/.",
    ),
    "cursor": AgentTargetSpec(
        agent_id="cursor",
        display_name="Cursor",
        aliases=("cursor-ide",),
        rulesync_target="cursor",
        rulesync_support="native",
        candidate_rulesync_targets=("cursor",),
        upstream_verified=True,
        reads_agents_md=True,
        rulesync_output_paths=(".cursor/rules/memfw-meta-root.mdc", ".cursor/rules/<rule-id>.mdc"),
        rulesync_scan_globs=(".cursor/rules/*.mdc", ".cursor/rules/*.md", ".cursorrules"),
        w1_output_path=".cursor/rules/memfw.mdc",
        w1_target_kind="manual",
        notes="Cursor uses .cursor/rules/*.mdc (with frontmatter/globs) and also reads AGENTS.md.",
    ),
    "copilot": AgentTargetSpec(
        agent_id="copilot",
        display_name="GitHub Copilot",
        aliases=("github-copilot",),
        rulesync_target="copilot",
        rulesync_support="native",
        candidate_rulesync_targets=("copilot",),
        upstream_verified=True,
        reads_agents_md=True,
        rulesync_output_paths=(
            ".github/copilot-instructions.md",
            ".github/instructions/<rule-id>.instructions.md",
        ),
        rulesync_scan_globs=(
            ".github/copilot-instructions.md",
            ".github/instructions/*.md",
        ),
        w1_output_path=".github/copilot-instructions.md",
        w1_target_kind="manual",
        notes="GitHub Copilot uses .github/copilot-instructions.md and .github/instructions/.",
    ),
    "geminicli": AgentTargetSpec(
        agent_id="geminicli",
        display_name="Gemini CLI",
        aliases=("gemini", "gemini-cli"),
        rulesync_target="geminicli",
        rulesync_support="native",
        candidate_rulesync_targets=("geminicli",),
        upstream_verified=True,
        reads_agents_md=False,
        rulesync_output_paths=("GEMINI.md", ".gemini/memories/<rule-id>.md"),
        rulesync_scan_globs=("GEMINI.md", ".gemini/memories/*.md", ".gemini/rules/*.md"),
        w1_output_path="GEMINI.md",
        w1_target_kind="cli",
        notes=(
            "Verified in dyoshikawa/rulesync upstream repo as official target 'geminicli' "
            "(GEMINI.md + .gemini/memories/); local CLI execution remains unverified while offline."
        ),
    ),
    "antigravity": AgentTargetSpec(
        agent_id="antigravity",
        display_name="Google Antigravity",
        aliases=("antigravity-ide", "antigravity-cli", "agy"),
        rulesync_target="antigravity",
        rulesync_support="native",
        candidate_rulesync_targets=("antigravity", "antigravity-ide", "antigravity-cli"),
        upstream_verified=True,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md", ".agents/rules/<rule-id>.md"),
        rulesync_scan_globs=(".agents/rules/*.md", ".agent/rules/*.md", "AGENTS.md"),
        w1_output_path=".agents/rules/memfw.md",
        w1_target_kind="manual",
        notes=(
            "Upstream rulesync supports antigravity (AGENTS.md + .agents/rules/*.md); exact "
            "v43.11.0 target id (antigravity vs antigravity-ide/cli) pending local CLI check."
        ),
    ),
    "opencode": AgentTargetSpec(
        agent_id="opencode",
        display_name="OpenCode",
        aliases=("open-code",),
        rulesync_target="opencode",
        rulesync_support="native",
        candidate_rulesync_targets=("opencode",),
        upstream_verified=True,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md", ".opencode/memories/<rule-id>.md"),
        rulesync_scan_globs=(".opencode/memories/*.md", ".opencode/rules/*.md", "AGENTS.md"),
        w1_output_path=".opencode/rules.md",
        w1_target_kind="cli",
        notes="Upstream native target 'opencode'; also compatible with AGENTS.md.",
    ),
    "qwencode": AgentTargetSpec(
        agent_id="qwencode",
        display_name="Qwen Code",
        aliases=("qwen", "qwen-code"),
        rulesync_target="qwencode",
        rulesync_support="native",
        candidate_rulesync_targets=("qwencode",),
        upstream_verified=True,
        reads_agents_md=True,
        rulesync_output_paths=("QWEN.md", ".qwen/memories/<rule-id>.md"),
        rulesync_scan_globs=("QWEN.md", ".qwen/memories/*.md", ".qwen/rules/*.md", "AGENTS.md"),
        w1_output_path="QWEN.md",
        w1_target_kind="cli",
        notes="Upstream native target 'qwencode' (QWEN.md + .qwen/memories/).",
    ),
    "kimi": AgentTargetSpec(
        agent_id="kimi",
        display_name="Kimi Code",
        aliases=("kimi-code", "kimi-cli"),
        rulesync_target="agentsmd",
        rulesync_support="agentsmd_fallback",
        candidate_rulesync_targets=("kimi-code", "kimi-code-plugin", "agentsmd"),
        upstream_verified=False,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md",),
        rulesync_scan_globs=(".kimi/*.md", ".kimi/rules/*.md", "AGENTS.md"),
        w1_output_path=".kimi/rules.md",
        w1_target_kind="cli",
        notes=(
            "Upstream rulesync includes kimi-code-plugin packaging; standalone rules target vs "
            "AGENTS.md fallback requires local verification on rulesync@43.11.0."
        ),
    ),
    "grok": AgentTargetSpec(
        agent_id="grok",
        display_name="Grok CLI",
        aliases=("grokcli", "grok-cli"),
        rulesync_target="agentsmd",
        rulesync_support="agentsmd_fallback",
        candidate_rulesync_targets=("grokcli", "grok", "agentsmd"),
        upstream_verified=False,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md",),
        rulesync_scan_globs=(".grok/*.md", ".grok/rules/*.md", "AGENTS.md"),
        w1_output_path=".grok/rules.md",
        w1_target_kind="cli",
        notes=(
            "Grok CLI target id (grokcli vs agentsmd fallback) requires local verification on "
            "rulesync@43.11.0; routed through AGENTS.md compatibility layer by default."
        ),
    ),
    "deepseek": AgentTargetSpec(
        agent_id="deepseek",
        display_name="DeepSeek Harness",
        aliases=("deepseek-harness",),
        rulesync_target="agentsmd",
        rulesync_support="agentsmd_fallback",
        candidate_rulesync_targets=("deepseek", "agentsmd"),
        upstream_verified=False,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md",),
        rulesync_scan_globs=(".deepseek/*.md", ".deepseek/rules/*.md", "AGENTS.md"),
        w1_output_path=".deepseek/rules.md",
        w1_target_kind="cli",
        notes=(
            "DeepSeek harness routes via AGENTS.md fallback unless rulesync@43.11.0 exposes a "
            "dedicated rules target."
        ),
    ),
}

DEFAULT_COMPARISON_AGENTS: Final[tuple[str, ...]] = (
    "claudecode",
    "codexcli",
    "geminicli",
    "cursor",
    "copilot",
    "antigravity",
    "opencode",
    "qwencode",
    "kimi",
    "grok",
    "deepseek",
)

_ALIAS_TO_SPEC_ID: Final[dict[str, str]] = {
    alias: spec.agent_id
    for spec in KNOWN_AGENT_SPECS.values()
    for alias in spec.all_names()
}


def resolve_agent_spec(agent: str) -> AgentTargetSpec:
    """Resolve an agent name or alias to its :class:`AgentTargetSpec`."""

    # §3.2-§3.4: non-string agent names are rejected like blank ones (no str() coercion).
    cleaned = clean_identity_text(agent, lower=True)
    if not cleaned:
        raise MetaRuleError("agent name must be a non-empty string", code="field")
    canonical = _ALIAS_TO_SPEC_ID.get(cleaned)
    if canonical is not None:
        return KNOWN_AGENT_SPECS[canonical]
    slug = _SLUG_RE.sub("-", cleaned).strip("-") or "custom-agent"
    return AgentTargetSpec(
        agent_id=cleaned,
        display_name=cleaned,
        aliases=(),
        rulesync_target="agentsmd",
        rulesync_support="agentsmd_fallback",
        candidate_rulesync_targets=(cleaned, "agentsmd"),
        upstream_verified=False,
        reads_agents_md=True,
        rulesync_output_paths=("AGENTS.md",),
        rulesync_scan_globs=(f".{slug}/*.md", f".{slug}/rules/*.md", "AGENTS.md"),
        w1_output_path=f".{slug}/rules.md",
        w1_target_kind="cli",
        notes="Custom/unknown agent routed via AGENTS.md standard for rulesync.",
    )


def resolve_rulesync_target(name: str) -> str:
    """Map an agent name or alias to its configured ``rulesync`` target identifier."""

    cleaned = clean_identity_text(name, lower=True)
    if not cleaned:
        raise MetaRuleError("target name must be a non-empty string", code="field")
    if cleaned in {"*", "agentsmd"}:
        return cleaned
    return resolve_agent_spec(cleaned).rulesync_target


def list_agent_coverage_matrix(
    agents: Sequence[str] = DEFAULT_COMPARISON_AGENTS,
) -> tuple[dict[str, Any], ...]:
    """Return structured coverage matrix rows for requested agents."""

    return tuple(resolve_agent_spec(agent).as_dict() for agent in agents)


def _expand_user_path(output_dir: str | Path) -> Path:
    if not isinstance(output_dir, (str, Path)):
        raise MetaRuleError("output_dir must be a string or Path", code="unsafe_path")
    text = str(output_dir).strip()
    if not text:
        raise MetaRuleError("output_dir must be non-empty", code="unsafe_path")
    if text == "~":
        return Path.home()
    if text.startswith("~/") or text.startswith("~\\"):
        return Path.home() / text[2:]
    if text.startswith("~"):
        expanded = os.path.expanduser(text)
        if expanded.startswith("~"):
            raise MetaRuleError(
                f"refusing unexpanded tilde path: {text!r}",
                code="unsafe_path",
            )
        return Path(expanded)
    return Path(text)


def _path_forms(path: str | Path) -> tuple[str, ...]:
    """Return normalized abspath and realpath forms (case-normalized for APFS/Windows safety)."""

    raw = os.fspath(path)
    plain = os.path.normcase(os.path.abspath(raw)).lower()
    real = os.path.normcase(os.path.realpath(raw)).lower()
    return (plain,) if real == plain else (plain, real)


def _is_same_or_under(candidate: str | Path, protected: str | Path) -> bool:
    cand_forms = _path_forms(candidate)
    prot_forms = _path_forms(protected)
    for cand in cand_forms:
        for prot in prot_forms:
            if cand == prot or cand.startswith(prot + os.sep):
                return True
    return False


def _assert_not_inside_git_or_memfw_repo(raw: Path) -> None:
    checked: set[Path] = set()
    for base in (Path(os.path.abspath(raw)), Path(os.path.realpath(raw))):
        for ancestor in (base, *base.parents):
            if ancestor in checked:
                continue
            checked.add(ancestor)
            try:
                has_git = (ancestor / ".git").exists()
                is_memfw_checkout = (ancestor / "pyproject.toml").is_file() and (
                    ancestor / "src" / "memfw"
                ).is_dir()
            except OSError:
                continue
            if has_git or is_memfw_checkout:
                raise MetaRuleError(
                    f"refusing to write inside git repository or memfw checkout: {ancestor.name}",
                    code="unsafe_path",
                )


def _assert_workspace_internal_paths_safe(workspace: Path) -> None:
    """Verify no internal symlinks or out-of-workspace targets exist before I/O or CLI run."""

    if not workspace.exists():
        return
    if workspace.is_symlink():
        raise MetaRuleError(
            "refusing symlink as synthetic rulesync workspace",
            code="unsafe_path",
        )
    for rel in POTENTIAL_WORKSPACE_TARGETS:
        cur = workspace
        for part in Path(rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise MetaRuleError(
                    f"refusing symlink path inside workspace: {rel}",
                    code="unsafe_path",
                )
            if cur.exists() and not _is_same_or_under(cur, workspace):
                raise MetaRuleError(
                    f"refusing workspace path escaping root: {rel}",
                    code="unsafe_path",
                )

    for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
        parent = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = parent / name
            if entry.is_symlink():
                rel_entry = entry.relative_to(workspace).as_posix()
                raise MetaRuleError(
                    f"refusing symlink entry inside workspace: {rel_entry}",
                    code="unsafe_path",
                )
            if not _is_same_or_under(entry, workspace):
                rel_entry = entry.relative_to(workspace).as_posix()
                raise MetaRuleError(
                    f"refusing entry escaping workspace root: {rel_entry}",
                    code="unsafe_path",
                )


def _assert_synthetic_output_dir(output_dir: str | Path) -> Path:
    """Guardrail rejecting real user-home agent files, protected configs, and repo/worktrees."""

    raw = _expand_user_path(output_dir)
    if raw.is_symlink():
        raise MetaRuleError(
            "refusing symlink as synthetic rulesync output directory",
            code="unsafe_path",
        )
    resolved = raw.resolve()
    if resolved.exists() and not resolved.is_dir():
        raise MetaRuleError(
            "synthetic output_dir must be a directory, not an existing file",
            code="unsafe_path",
        )
    if resolved == resolved.parent:
        raise MetaRuleError("refusing filesystem root as output_dir", code="unsafe_path")
    for sys_dir in _SYSTEM_ROOT_GUARDS:
        if _is_same_or_under(raw, sys_dir) or _is_same_or_under(resolved, sys_dir):
            raise MetaRuleError(
                f"refusing system directory as output_dir: {sys_dir}",
                code="unsafe_path",
            )

    home_candidates: list[Path] = []
    seen_home_forms: set[str] = set()

    def _add_home(candidate: Path) -> None:
        forms = _path_forms(candidate)
        if any(form in seen_home_forms for form in forms):
            return
        seen_home_forms.update(forms)
        home_candidates.append(candidate)

    _add_home(Path.home())
    _add_home(Path(os.path.abspath(os.path.expanduser("~"))))
    try:
        import pwd

        _add_home(Path(os.path.abspath(pwd.getpwuid(os.getuid()).pw_dir)))
    except (ImportError, AttributeError, KeyError, OSError):
        pass

    text = str(output_dir).strip()
    if text.startswith("~"):
        tilde_prefix = text.split("/", 1)[0].split("\\", 1)[0]
        expanded_home = os.path.expanduser(tilde_prefix)
        if not expanded_home.startswith("~"):
            _add_home(Path(os.path.abspath(expanded_home)))

    for home in home_candidates:
        for cand_form in _path_forms(resolved):
            if cand_form in _path_forms(home):
                raise MetaRuleError(
                    "refusing to write directly into user home directory",
                    code="unsafe_path",
                )
        for name in (*PROTECTED_HOME_DIRS, *PROTECTED_HOME_FILES):
            protected = home / name
            if _is_same_or_under(raw, protected) or _is_same_or_under(resolved, protected):
                raise MetaRuleError(
                    f"refusing to write into protected user-home agent path: {name}",
                    code="unsafe_path",
                )

    _assert_not_inside_git_or_memfw_repo(raw)
    return resolved


def _ensure_safe_file_path(root: Path, rel_path: str) -> Path:
    candidate_rel = Path(rel_path)
    if candidate_rel.is_absolute() or ".." in candidate_rel.parts:
        raise MetaRuleError(f"invalid relative output path: {rel_path!r}", code="unsafe_path")
    current = root
    for part in candidate_rel.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise MetaRuleError(f"refusing symlink directory in output: {part}", code="unsafe_path")
        current.mkdir(exist_ok=True)
    target = current / candidate_rel.parts[-1]
    if target.is_symlink():
        raise MetaRuleError(f"refusing symlink target file: {rel_path}", code="unsafe_path")
    return target


def _extract_rules_bodies_and_tree_id(
    source: MetaRuleTree | Sequence[MetaRule | ParsedRuleFile],
    *,
    tree_id: str = "",
) -> tuple[tuple[tuple[MetaRule, str], ...], str]:
    if isinstance(source, MetaRuleTree):
        items = tuple((entry.rule, entry.body) for entry in source.rules)
        resolved_tree = tree_id.strip() or source.tree_id
        return items, resolved_tree

    pairs: list[tuple[MetaRule, str]] = []
    digest_inputs: dict[str, bytes] = {}
    for idx, item in enumerate(source):
        if isinstance(item, ParsedRuleFile):
            pairs.append((item.rule, item.body))
            digest_inputs[item.path or f"rules/{item.rule.id}.md"] = item.sha256.encode("ascii")
        else:
            pairs.append((item, ""))
            digest_inputs[f"rules/{item.id}-{idx}.json"] = (
                f"{item.id}|{item.scope}|{item.section}|{item.priority}|{item.rule}".encode()
            )
    resolved_tree = tree_id.strip() or compute_rules_tree_id(digest_inputs)
    return tuple(pairs), resolved_tree


def _validate_unique_non_reserved_rule_ids(
    items: Sequence[tuple[MetaRule, str]],
) -> None:
    seen_ids_lower: set[str] = set()
    root_filename_lower = ROOT_RULE_FILENAME.lower()
    root_stem_lower = Path(ROOT_RULE_FILENAME).stem.lower()
    for rule, _ in items:
        rule_id_lower = rule.id.lower()
        if (
            f"{rule_id_lower}.md" == root_filename_lower
            or rule_id_lower == root_stem_lower
            or rule_id_lower == "__root__"
        ):
            raise MetaRuleError(
                f"rule id {rule.id!r} collides with reserved root filename {ROOT_RULE_FILENAME}",
                code="reserved_id",
            )
        if rule_id_lower in seen_ids_lower:
            raise MetaRuleError(f"duplicate rule id: {rule.id}", code="duplicate_id")
        seen_ids_lower.add(rule_id_lower)


def _safety_rejection_reason(rule: MetaRule, body: str = "") -> str | None:
    if rule.effect != META_EFFECT_NARROW:
        return f"disallowed_effect:{rule.effect}"
    if rule.privacy not in META_PRIVACY_VALUES:
        return f"disallowed_privacy:{rule.privacy}"
    fields: tuple[tuple[str, str], ...] = (
        ("rule", rule.rule),
        ("rationale", rule.rationale),
        ("body", body),
        ("until_fixed", rule.until_fixed or ""),
        ("evidence", " ".join(rule.evidence)),
    )
    for field_name, content in fields:
        if not content:
            continue
        widening = detect_widening_phrases(content)
        if widening:
            return f"widening_phrase:{field_name}"
        injections = detect_injection_patterns(content)
        if injections:
            return f"prompt_injection:{field_name}"
    return None


def _build_frontmatter_markdown(
    *,
    root: bool,
    targets: Sequence[str],
    description: str,
    globs: Sequence[str],
    body: str,
) -> str:
    clean_desc = " ".join(description.split())
    if len(clean_desc) > 160:
        clean_desc = clean_desc[:157].rstrip() + "..."
    frontmatter: dict[str, Any] = {
        "root": root,
        "targets": list(targets),
        "description": clean_desc,
        "globs": list(globs),
    }
    dumped = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).rstrip()
    return f"---\n{dumped}\n---\n\n{body.strip()}\n"


def _render_root_rule_markdown(
    base_priority_one_rules: Sequence[MetaRule],
    *,
    targets: Sequence[str],
    tree_id: str,
    meta_version: str,
) -> str:
    lines = [
        f"# {META_DOC_SCHEMA} (rulesync root)",
        "",
        f"- source_schema: `{META_RULE_SCHEMA}`",
        f"- tree_id: `{tree_id}`",
        f"- meta_version: `{meta_version[:12]}`",
        "",
        TRUSTED_NARROWING_NOTICE,
        TRUSTED_SNIPPET_AUTH,
        "",
        "## Resident Priority-1 Base Rules",
    ]
    if base_priority_one_rules:
        for rule in base_priority_one_rules:
            lines.append(f"- [{rule.id}] {rule.rule}")
    else:
        lines.append("- (no base priority-1 rules; see modular .rulesync/rules/*.md files)")
    return _build_frontmatter_markdown(
        root=True,
        targets=targets,
        description="memfw-meta-rule/1 trusted narrowing summary (source of truth)",
        globs=("**/*",),
        body="\n".join(lines),
    )


def _render_single_rule_markdown(rule: MetaRule, *, targets: Sequence[str], body: str) -> str:
    lines = [
        f"# {rule.id}",
        "",
        TRUSTED_NARROWING_NOTICE,
        "",
        f"Rule: {rule.rule}",
        "",
        "## Provenance & Scope",
        f"- id: `{rule.id}`",
        f"- scope: `{rule.scope}`",
        f"- section: `{rule.section}`",
        f"- priority: `{rule.priority}`",
        f"- effect: `{rule.effect}`",
        f"- privacy: `{rule.privacy}`",
        f"- epistemic: `{rule.epistemic}`",
        f"- causal: `{rule.causal}`",
        f"- evidence: {', '.join(rule.evidence)}",
        f"- rationale: {rule.rationale}",
    ]
    if rule.until_fixed:
        lines.append(f"- until_fixed: {rule.until_fixed}")
    if rule.expires:
        lines.append(f"- expires: {rule.expires}")
    if body.strip():
        lines.extend(["", "## Notes", body.strip()])
    return _build_frontmatter_markdown(
        root=False,
        targets=targets,
        description=f"[{META_RULE_SCHEMA} p{rule.priority}] {rule.section}: {rule.rule}",
        globs=("**/*",),
        body="\n".join(lines),
    )


@dataclass(frozen=True, slots=True)
class ExportedRuleFile:
    """Metadata for one exported ``.rulesync/rules/*.md`` artifact."""

    rule_id: str
    rel_path: str
    targets: tuple[str, ...]
    root: bool
    bytes_written: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rel_path": self.rel_path,
            "targets": list(self.targets),
            "root": self.root,
            "bytes_written": self.bytes_written,
        }


@dataclass(frozen=True, slots=True)
class RejectedRuleRecord:
    """A rule excluded during export due to safety or privacy gates."""

    rule_id: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {"rule_id": self.rule_id, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class RulesyncExportResult:
    """Deterministic result of compiling ``memfw-meta-rule/1`` into a ``rulesync`` workspace."""

    workspace_dir: str
    config_path: str
    rulesync_version_target: str
    tree_id: str
    meta_version: str
    configured_targets: tuple[str, ...]
    requested_agents: tuple[str, ...]
    fallback_mappings: dict[str, str]
    features: tuple[str, ...]
    base_dirs: tuple[str, ...]
    exported_rules: tuple[ExportedRuleFile, ...]
    active_rule_ids: tuple[str, ...]
    rejected_unsafe: tuple[RejectedRuleRecord, ...]
    demoted_lifecycle_ids: tuple[str, ...]
    root_rule_path: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace_dir": self.workspace_dir,
            "config_path": self.config_path,
            "rulesync_version_target": self.rulesync_version_target,
            "tree_id": self.tree_id,
            "meta_version": self.meta_version,
            "configured_targets": list(self.configured_targets),
            "requested_agents": list(self.requested_agents),
            "fallback_mappings": dict(self.fallback_mappings),
            "features": list(self.features),
            "base_dirs": list(self.base_dirs),
            "exported_rules": [item.as_dict() for item in self.exported_rules],
            "active_rule_ids": list(self.active_rule_ids),
            "rejected_unsafe": [item.as_dict() for item in self.rejected_unsafe],
            "demoted_lifecycle_ids": list(self.demoted_lifecycle_ids),
            "root_rule_path": self.root_rule_path,
        }


def _resolve_rule_targets(
    rule: MetaRule,
    *,
    requested_specs: Sequence[AgentTargetSpec],
    configured_targets: Sequence[str],
    capabilities: Collection[str],
    agent_capabilities: Mapping[str, Collection[str]] | None,
) -> tuple[str, ...]:
    kind, target = rule.scope_kind()
    if kind == "base":
        return ("*",)
    if kind == "agent":
        resolved = resolve_rulesync_target(target or "")
        return (resolved,) if resolved in configured_targets or "*" in configured_targets else ()
    # capability:<x>
    matched: list[str] = []
    if agent_capabilities:
        for spec in requested_specs:
            caps = agent_capabilities.get(spec.agent_id, capabilities)
            if target in {item.strip().lower() for item in caps}:
                if spec.rulesync_target not in matched:
                    matched.append(spec.rulesync_target)
        return tuple(matched)
    if target in {item.strip().lower() for item in capabilities}:
        return ("*",)
    return ()


def export_rulesync_workspace(
    source: MetaRuleTree | Sequence[MetaRule | ParsedRuleFile],
    output_dir: str | Path,
    *,
    targets: Sequence[str] | None = None,
    capabilities: Collection[str] = (),
    agent_capabilities: Mapping[str, Collection[str]] | None = None,
    base_dirs: Sequence[str] = DEFAULT_RULESYNC_BASE_DIRS,
    features: Sequence[str] = DEFAULT_RULESYNC_FEATURES,
    tree_id: str = "",
    renderer_version: str = META_RENDERER_VERSION,
    now: datetime | date | None = None,
    triggered_conditions: Collection[str] = (),
    recheck_predicate: RecheckPredicate | None = None,
    superseded_memories: Collection[str] = (),
    invalidated_evidence: Collection[str] = (),
    include_root_rule: bool = True,
    clean_rules_dir: bool = True,
    delete_stale: bool = False,
) -> RulesyncExportResult:
    """Compile ``memfw-meta-rule/1`` rules into ``.rulesync/rules/*.md`` and ``rulesync.jsonc``."""

    workspace = _assert_synthetic_output_dir(output_dir)
    _assert_workspace_internal_paths_safe(workspace)
    raw_items, resolved_tree_id = _extract_rules_bodies_and_tree_id(source, tree_id=tree_id)
    _validate_unique_non_reserved_rule_ids(raw_items)
    meta_version = compute_meta_version(
        resolved_tree_id, "rulesync", renderer_version=renderer_version
    )

    requested = tuple(targets) if targets is not None else DEFAULT_COMPARISON_AGENTS
    if not requested:
        raise MetaRuleError("targets must contain at least one target", code="field")

    requested_specs: list[AgentTargetSpec] = []
    configured_targets: list[str] = []
    fallback_mappings: dict[str, str] = {}
    for item in requested:
        clean_item = clean_identity_text(item, lower=True)
        if not clean_item:
            raise MetaRuleError("target entries must be non-empty strings", code="field")
        if clean_item in {"*", "agentsmd"}:
            if clean_item not in configured_targets:
                configured_targets.append(clean_item)
            continue
        spec = resolve_agent_spec(clean_item)
        requested_specs.append(spec)
        if spec.rulesync_target not in configured_targets:
            configured_targets.append(spec.rulesync_target)
        if spec.rulesync_support == "agentsmd_fallback":
            fallback_mappings[spec.agent_id] = spec.rulesync_target

    safe_rules: list[MetaRule] = []
    bodies_by_id: dict[str, str] = {}
    rejected_unsafe: list[RejectedRuleRecord] = []
    for rule, body in raw_items:
        reason = _safety_rejection_reason(rule, body)
        if reason is not None:
            rejected_unsafe.append(RejectedRuleRecord(rule_id=rule.id, reason=reason))
            continue
        safe_rules.append(rule)
        bodies_by_id[rule.id] = body

    evaluation = evaluate_lifecycle(
        safe_rules,
        now=now,
        triggered_conditions=triggered_conditions,
        recheck_predicate=recheck_predicate,
        superseded_memories=superseded_memories,
        invalidated_evidence=invalidated_evidence,
    )
    active_sorted = sorted(evaluation.active_rules, key=lambda r: (r.priority, r.section, r.id))

    rules_dir = workspace / ".rulesync" / "rules"
    if (workspace / ".rulesync").is_symlink() or rules_dir.is_symlink():
        raise MetaRuleError("refusing symlink .rulesync/rules directory", code="unsafe_path")
    rules_dir.mkdir(parents=True, exist_ok=True)
    if clean_rules_dir:
        for existing in rules_dir.glob("*.md"):
            if not existing.is_symlink() and existing.is_file():
                existing.unlink()

    exported: list[ExportedRuleFile] = []
    active_ids: list[str] = []
    for rule in active_sorted:
        rule_targets = _resolve_rule_targets(
            rule,
            requested_specs=requested_specs,
            configured_targets=configured_targets,
            capabilities=capabilities,
            agent_capabilities=agent_capabilities,
        )
        if not rule_targets:
            continue
        rel_path = f".rulesync/rules/{rule.id}.md"
        file_path = _ensure_safe_file_path(workspace, rel_path)
        rendered_md = _render_single_rule_markdown(
            rule,
            targets=rule_targets,
            body=bodies_by_id.get(rule.id, ""),
        )
        encoded = rendered_md.encode("utf-8")
        file_path.write_bytes(encoded)
        active_ids.append(rule.id)
        exported.append(
            ExportedRuleFile(
                rule_id=rule.id,
                rel_path=rel_path,
                targets=rule_targets,
                root=False,
                bytes_written=len(encoded),
            )
        )

    root_rel: str | None = None
    if include_root_rule:
        root_rel = f".rulesync/rules/{ROOT_RULE_FILENAME}"
        root_path = _ensure_safe_file_path(workspace, root_rel)
        base_p1 = [
            rule for rule in active_sorted if rule.priority == 1 and rule.scope_kind()[0] == "base"
        ]
        root_md = _render_root_rule_markdown(
            base_p1,
            targets=("*",),
            tree_id=resolved_tree_id,
            meta_version=meta_version,
        )
        root_bytes = root_md.encode("utf-8")
        root_path.write_bytes(root_bytes)
        exported.insert(
            0,
            ExportedRuleFile(
                rule_id="__root__",
                rel_path=root_rel,
                targets=("*",),
                root=True,
                bytes_written=len(root_bytes),
            ),
        )

    clean_features = tuple(str(item).strip() for item in features if str(item).strip())
    clean_base_dirs = tuple(str(item).strip() for item in base_dirs if str(item).strip())
    config_payload = {
        "$schema": RULESYNC_CONFIG_SCHEMA_URL,
        "targets": configured_targets,
        "features": list(clean_features or DEFAULT_RULESYNC_FEATURES),
        "baseDirs": list(clean_base_dirs or DEFAULT_RULESYNC_BASE_DIRS),
        "delete": bool(delete_stale),
        "verbose": False,
    }
    config_file = _ensure_safe_file_path(workspace, "rulesync.jsonc")
    config_file.write_text(
        json.dumps(config_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return RulesyncExportResult(
        workspace_dir=str(workspace),
        config_path=str(config_file),
        rulesync_version_target=RULESYNC_SPEC_VERSION,
        tree_id=resolved_tree_id,
        meta_version=meta_version,
        configured_targets=tuple(configured_targets),
        requested_agents=tuple(clean_identity_text(item, lower=True) for item in requested),
        fallback_mappings=fallback_mappings,
        features=clean_features or DEFAULT_RULESYNC_FEATURES,
        base_dirs=clean_base_dirs or DEFAULT_RULESYNC_BASE_DIRS,
        exported_rules=tuple(exported),
        active_rule_ids=tuple(active_ids),
        rejected_unsafe=tuple(rejected_unsafe),
        demoted_lifecycle_ids=evaluation.demoted_ids(),
        root_rule_path=str(workspace / root_rel) if root_rel else None,
    )


def resolve_rulesync_binary(rulesync_bin: str | Path | None = None) -> Path | None:
    """Locate an already-installed ``rulesync`` executable without network downloads."""

    if rulesync_bin is None:
        located = shutil.which("rulesync")
        if located is None:
            return None
        path = Path(located)
        if path.name.lower() in _DISALLOWED_CLI_BINARIES:
            return None
        return path

    raw_str = str(rulesync_bin).strip()
    if not raw_str:
        return None
    raw_path = _expand_user_path(raw_str)
    if raw_path.name.lower() in _DISALLOWED_CLI_BINARIES:
        raise MetaRuleError(
            f"refusing package-downloader command {raw_path.name!r}; offline binary only",
            code="unsafe_binary",
        )
    if os.sep in raw_str or (os.altsep and os.altsep in raw_str) or isinstance(rulesync_bin, Path):
        if raw_path.is_file() and os.access(raw_path, os.X_OK):
            return raw_path
        return None
    located = shutil.which(raw_str)
    return Path(located) if located is not None else None


@dataclass(frozen=True, slots=True)
class RulesyncRunResult:
    """Execution outcome of :func:`run_rulesync_generate`."""

    status: Literal["ok", "unavailable", "error", "skipped"]
    reason: str
    workspace_dir: str
    binary_path: str | None
    command: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    generated_files: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "workspace_dir": self.workspace_dir,
            "binary_path": self.binary_path,
            "command": list(self.command),
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "generated_files": list(self.generated_files),
        }


def _list_generated_files(workspace: Path) -> tuple[str, ...]:
    found: list[str] = []
    for path in sorted(workspace.rglob("*")):
        if path.is_symlink() or not path.is_file() or not _is_same_or_under(path, workspace):
            continue
        rel = path.relative_to(workspace).as_posix()
        if rel == "rulesync.jsonc" or rel.startswith(".rulesync/"):
            continue
        found.append(rel)
    return tuple(found)


def _offline_safe_env() -> dict[str, str]:
    env = dict(os.environ)
    env["CI"] = "1"
    env["NO_UPDATE_NOTIFIER"] = "1"
    env["npm_config_offline"] = "true"
    env["RULESYNC_DISABLE_TELEMETRY"] = "1"
    return env


def run_rulesync_generate(
    workspace_dir: str | Path,
    *,
    rulesync_bin: str | Path | None = None,
    targets: Sequence[str] | None = None,
    features: Sequence[str] = DEFAULT_RULESYNC_FEATURES,
    runner: RulesyncRunner | None = None,
    timeout_seconds: float = 30.0,
) -> RulesyncRunResult:
    """Run ``rulesync generate`` inside a synthetic workspace if installed locally."""

    workspace = _assert_synthetic_output_dir(workspace_dir)
    _assert_workspace_internal_paths_safe(workspace)
    if not (workspace / ".rulesync" / "rules").is_dir():
        raise MetaRuleError(
            "workspace_dir does not contain .rulesync/rules; export first",
            code="missing_export",
        )

    binary: Path | None = None
    if runner is None:
        binary = resolve_rulesync_binary(rulesync_bin)
        if binary is None:
            return RulesyncRunResult(
                status="unavailable",
                reason="rulesync_not_installed",
                workspace_dir=str(workspace),
                binary_path=None,
                command=(),
                returncode=None,
                stdout="",
                stderr="",
                generated_files=(),
            )

    cmd_parts: list[str] = [str(binary) if binary is not None else "rulesync-runner", "generate"]
    if targets:
        cmd_parts.extend(["--targets", ",".join(targets)])
    if features:
        cmd_parts.extend(["--features", ",".join(features)])
    command = tuple(cmd_parts)

    if runner is not None:
        returncode, stdout, stderr = runner(workspace, command)
    else:
        try:
            completed = subprocess.run(
                list(command),
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                env=_offline_safe_env(),
            )
        except subprocess.TimeoutExpired:
            return RulesyncRunResult(
                status="error",
                reason="timeout",
                workspace_dir=str(workspace),
                binary_path=str(binary) if binary is not None else None,
                command=command,
                returncode=None,
                stdout="",
                stderr=f"rulesync generate timed out after {timeout_seconds}s",
                generated_files=_list_generated_files(workspace),
            )
        except OSError as exc:
            err_tag = str(exc.errno) if exc.errno is not None else type(exc).__name__
            return RulesyncRunResult(
                status="error",
                reason=f"os_error:{err_tag}",
                workspace_dir=str(workspace),
                binary_path=str(binary) if binary is not None else None,
                command=command,
                returncode=None,
                stdout="",
                stderr="rulesync subprocess failed to execute",
                generated_files=_list_generated_files(workspace),
            )
        returncode, stdout, stderr = completed.returncode, completed.stdout, completed.stderr

    generated = _list_generated_files(workspace)
    if returncode == 0:
        return RulesyncRunResult(
            status="ok",
            reason="executed",
            workspace_dir=str(workspace),
            binary_path=str(binary) if binary is not None else None,
            command=command,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            generated_files=generated,
        )
    return RulesyncRunResult(
        status="error",
        reason=f"exit_{returncode}",
        workspace_dir=str(workspace),
        binary_path=str(binary) if binary is not None else None,
        command=command,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        generated_files=generated,
    )


@dataclass(frozen=True, slots=True)
class W1AgentArtifact:
    """Synthesized W1 ``render_snippet`` + ``inject_meta_snippet`` output for one agent."""

    agent_id: str
    requested_name: str
    output_path: str
    target_kind: str
    bytes_used: int
    bytes_budget: int
    total_file_bytes: int
    included_rule_ids: tuple[str, ...]
    omitted_rule_ids: tuple[str, ...]
    review_pending_ids: tuple[str, ...]
    has_narrowing_notice: bool
    text: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "requested_name": self.requested_name,
            "output_path": self.output_path,
            "target_kind": self.target_kind,
            "bytes_used": self.bytes_used,
            "bytes_budget": self.bytes_budget,
            "total_file_bytes": self.total_file_bytes,
            "included_rule_ids": list(self.included_rule_ids),
            "omitted_rule_ids": list(self.omitted_rule_ids),
            "review_pending_ids": list(self.review_pending_ids),
            "has_narrowing_notice": self.has_narrowing_notice,
        }


@dataclass(frozen=True, slots=True)
class RulesyncPreviewArtifact:
    """In-memory preview of expected ``rulesync`` mapping when CLI is unavailable."""

    agent_id: str
    rulesync_target: str
    support_kind: RulesyncSupportKind
    expected_output_paths: tuple[str, ...]
    expected_rule_ids: tuple[str, ...]
    is_preview: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "rulesync_target": self.rulesync_target,
            "support_kind": self.support_kind,
            "expected_output_paths": list(self.expected_output_paths),
            "expected_rule_ids": list(self.expected_rule_ids),
            "is_preview": self.is_preview,
        }


@dataclass(frozen=True, slots=True)
class AgentCoverageEntry:
    """Per-agent comparison between W1 coverage and ``rulesync`` target support."""

    agent_id: str
    w1_supported: bool
    w1_output_path: str
    rulesync_target: str
    rulesync_support_kind: RulesyncSupportKind
    reads_agents_md: bool
    rulesync_expected_paths: tuple[str, ...]
    upstream_verified: bool
    requires_cli_verification: bool
    scope_isolation_risk: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "w1_supported": self.w1_supported,
            "w1_output_path": self.w1_output_path,
            "rulesync_target": self.rulesync_target,
            "rulesync_support_kind": self.rulesync_support_kind,
            "reads_agents_md": self.reads_agents_md,
            "rulesync_expected_paths": list(self.rulesync_expected_paths),
            "upstream_verified": self.upstream_verified,
            "requires_cli_verification": self.requires_cli_verification,
            "scope_isolation_risk": self.scope_isolation_risk,
        }


@dataclass(frozen=True, slots=True)
class CoverageReport:
    """Structured coverage breakdown comparing W1 and ``rulesync``."""

    agents_requested: tuple[str, ...]
    w1_supported_agents: tuple[str, ...]
    w1_dedicated_file_agents: tuple[str, ...]
    rulesync_native_targets: tuple[str, ...]
    rulesync_agentsmd_fallback_targets: tuple[str, ...]
    geminicli_verification: dict[str, Any]
    claude_code_agents_md_note: str
    per_agent: tuple[AgentCoverageEntry, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "agents_requested": list(self.agents_requested),
            "w1_supported_agents": list(self.w1_supported_agents),
            "w1_dedicated_file_agents": list(self.w1_dedicated_file_agents),
            "rulesync_native_targets": list(self.rulesync_native_targets),
            "rulesync_agentsmd_fallback_targets": list(self.rulesync_agentsmd_fallback_targets),
            "geminicli_verification": dict(self.geminicli_verification),
            "claude_code_agents_md_note": self.claude_code_agents_md_note,
            "per_agent": [item.as_dict() for item in self.per_agent],
        }


@dataclass(frozen=True, slots=True)
class AgentContentConsistency:
    """Per-agent content consistency and UTF-8 byte comparison."""

    agent_id: str
    expected_all_rule_ids: tuple[str, ...]
    expected_resident_rule_ids: tuple[str, ...]
    w1_rule_ids: tuple[str, ...]
    w1_omitted_rule_ids: tuple[str, ...]
    w1_has_narrowing_notice: bool
    w1_utf8_bytes: int
    w1_matches_resident_source: bool
    rulesync_source_rule_ids: tuple[str, ...]
    rulesync_generated_files: tuple[str, ...]
    rulesync_generated_rule_ids: tuple[str, ...]
    rulesync_has_narrowing_notice: bool
    rulesync_utf8_bytes: int | None
    utf8_bytes_delta: int | None
    rulesync_matches_full_source: bool | None
    exact_rule_id_parity: bool | None
    resident_subset_parity: bool | None
    claude_vs_agents_md_ok: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "expected_all_rule_ids": list(self.expected_all_rule_ids),
            "expected_resident_rule_ids": list(self.expected_resident_rule_ids),
            "w1_rule_ids": list(self.w1_rule_ids),
            "w1_omitted_rule_ids": list(self.w1_omitted_rule_ids),
            "w1_has_narrowing_notice": self.w1_has_narrowing_notice,
            "w1_utf8_bytes": self.w1_utf8_bytes,
            "w1_matches_resident_source": self.w1_matches_resident_source,
            "rulesync_source_rule_ids": list(self.rulesync_source_rule_ids),
            "rulesync_generated_files": list(self.rulesync_generated_files),
            "rulesync_generated_rule_ids": list(self.rulesync_generated_rule_ids),
            "rulesync_has_narrowing_notice": self.rulesync_has_narrowing_notice,
            "rulesync_utf8_bytes": self.rulesync_utf8_bytes,
            "utf8_bytes_delta": self.utf8_bytes_delta,
            "rulesync_matches_full_source": self.rulesync_matches_full_source,
            "exact_rule_id_parity": self.exact_rule_id_parity,
            "resident_subset_parity": self.resident_subset_parity,
            "claude_vs_agents_md_ok": self.claude_vs_agents_md_ok,
        }


@dataclass(frozen=True, slots=True)
class ContentConsistencyReport:
    """Aggregated content consistency metrics across all compared agents."""

    source_tree_id: str
    expected_active_rule_ids: tuple[str, ...]
    rejected_unsafe_rule_ids: tuple[str, ...]
    demoted_lifecycle_rule_ids: tuple[str, ...]
    cli_output_checked: bool
    claude_md_vs_agents_md_correct: bool
    all_agents_preserve_narrowing_notice: bool
    all_agents_match_source_rule_ids: bool
    per_agent: tuple[AgentContentConsistency, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_tree_id": self.source_tree_id,
            "expected_active_rule_ids": list(self.expected_active_rule_ids),
            "rejected_unsafe_rule_ids": list(self.rejected_unsafe_rule_ids),
            "demoted_lifecycle_rule_ids": list(self.demoted_lifecycle_rule_ids),
            "cli_output_checked": self.cli_output_checked,
            "claude_md_vs_agents_md_correct": self.claude_md_vs_agents_md_correct,
            "all_agents_preserve_narrowing_notice": self.all_agents_preserve_narrowing_notice,
            "all_agents_match_source_rule_ids": self.all_agents_match_source_rule_ids,
            "per_agent": [item.as_dict() for item in self.per_agent],
        }


@dataclass(frozen=True, slots=True)
class MaintenanceCostEstimate:
    """Cost profile for onboarding one additional agent in W1 vs ``rulesync``."""

    approach: str
    files_to_modify: int
    estimated_loc_per_agent: int
    maintenance_owner: str
    steps: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "approach": self.approach,
            "files_to_modify": self.files_to_modify,
            "estimated_loc_per_agent": self.estimated_loc_per_agent,
            "maintenance_owner": self.maintenance_owner,
            "steps": list(self.steps),
        }


@dataclass(frozen=True, slots=True)
class NewAgentCostReport:
    """Side-by-side maintenance cost comparison for adding one new agent."""

    w1: MaintenanceCostEstimate
    rulesync: MaintenanceCostEstimate
    estimated_loc_reduction_pct: float
    caveat: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "w1": self.w1.as_dict(),
            "rulesync": self.rulesync.as_dict(),
            "estimated_loc_reduction_pct": self.estimated_loc_reduction_pct,
            "caveat": self.caveat,
        }


@dataclass(frozen=True, slots=True)
class DecisionSummary:
    """Machine-readable evaluation summary applying Leo's rulesync adoption criteria."""

    decision_rule: str
    comparison_mode: Literal["executed_cli", "offline_preview_only", "cli_error"]
    comparable: bool | None
    preview_comparable: bool
    recommended_primary: Literal[
        "rulesync",
        "rulesync_pending_cli_verification",
        "w1_fallback",
    ]
    w1_role: str
    freeze_w1_target_expansion: bool
    prerequisites: tuple[str, ...]
    fallback_triggers: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision_rule": self.decision_rule,
            "comparison_mode": self.comparison_mode,
            "comparable": self.comparable,
            "preview_comparable": self.preview_comparable,
            "recommended_primary": self.recommended_primary,
            "w1_role": self.w1_role,
            "freeze_w1_target_expansion": self.freeze_w1_target_expansion,
            "prerequisites": list(self.prerequisites),
            "fallback_triggers": list(self.fallback_triggers),
        }


@dataclass(frozen=True, slots=True)
class W1VsRulesyncComparison:
    """Complete B1 comparison report for W1 vs ``rulesync`` on a synthetic workspace."""

    synthetic_workspace: str
    w1_dir: str
    rulesync_dir: str
    rulesync_cli_status: Literal["ok", "unavailable", "error", "skipped"]
    rulesync_unavailable_reason: str | None
    export_result: RulesyncExportResult
    run_result: RulesyncRunResult
    w1_artifacts: dict[str, W1AgentArtifact]
    rulesync_preview: dict[str, RulesyncPreviewArtifact]
    coverage: CoverageReport
    content_consistency: ContentConsistencyReport
    new_agent_cost: NewAgentCostReport
    decision_summary: DecisionSummary

    def as_dict(self) -> dict[str, Any]:
        return {
            "synthetic_workspace": self.synthetic_workspace,
            "w1_dir": self.w1_dir,
            "rulesync_dir": self.rulesync_dir,
            "rulesync_cli_status": self.rulesync_cli_status,
            "rulesync_unavailable_reason": self.rulesync_unavailable_reason,
            "export_result": self.export_result.as_dict(),
            "run_result": self.run_result.as_dict(),
            "w1_artifacts": {k: v.as_dict() for k, v in self.w1_artifacts.items()},
            "rulesync_preview": {k: v.as_dict() for k, v in self.rulesync_preview.items()},
            "coverage": self.coverage.as_dict(),
            "content_consistency": self.content_consistency.as_dict(),
            "new_agent_cost": self.new_agent_cost.as_dict(),
            "decision_summary": self.decision_summary.as_dict(),
        }


def _has_narrowing_notice(text: str) -> bool:
    return (
        TRUSTED_NARROWING_NOTICE in text
        or TRUSTED_SNIPPET_AUTH in text
        or ("narrow-only" in text and META_DOC_SCHEMA in text)
    )


def _find_matching_rule_ids(text: str, candidate_ids: Iterable[str]) -> tuple[str, ...]:
    found: list[str] = []
    for rule_id in candidate_ids:
        pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(rule_id)}(?![A-Za-z0-9_-])")
        if pattern.search(text):
            found.append(rule_id)
    return tuple(found)


def _collect_agent_generated_files(
    rulesync_dir: Path,
    spec: AgentTargetSpec,
) -> tuple[str, ...]:
    matched: list[str] = []
    seen: set[str] = set()
    for pattern in spec.rulesync_scan_globs:
        for path in sorted(rulesync_dir.glob(pattern)):
            if (
                path.is_symlink()
                or not path.is_file()
                or not _is_same_or_under(path, rulesync_dir)
            ):
                continue
            rel = path.relative_to(rulesync_dir).as_posix()
            if rel not in seen:
                seen.add(rel)
                matched.append(rel)
    return tuple(matched)


def _build_new_agent_cost_report() -> NewAgentCostReport:
    w1_cost = MaintenanceCostEstimate(
        approach="w1_custom_renderer",
        files_to_modify=2,
        estimated_loc_per_agent=55,
        maintenance_owner="internal_memfw",
        steps=(
            "Define agent target_kind, byte budget, and output file path in memfw target map",
            "Write/adjust agent-specific formatting (YAML frontmatter, .mdc/.instructions.md) "
            "and idempotent injection rules",
            "Add synthetic target fixture and verification tests",
        ),
    )
    rulesync_cost = MaintenanceCostEstimate(
        approach="rulesync_config_target",
        files_to_modify=1,
        estimated_loc_per_agent=2,
        maintenance_owner="upstream_rulesync_mit_with_memfw_source",
        steps=(
            "Append target id (or 'agentsmd' for AGENTS.md-compatible agents) to rulesync.jsonc "
            "targets array",
        ),
    )
    reduction = round(
        (1.0 - (rulesync_cost.estimated_loc_per_agent / w1_cost.estimated_loc_per_agent)) * 100.0,
        1,
    )
    return NewAgentCostReport(
        w1=w1_cost,
        rulesync=rulesync_cost,
        estimated_loc_reduction_pct=reduction,
        caveat=(
            "Agents that neither read AGENTS.md nor have a verified native rulesync target still "
            "require W1 fallback or a dedicated rulesync upstream target."
        ),
    )


def compare_w1_vs_rulesync(
    source: MetaRuleTree | Sequence[MetaRule | ParsedRuleFile],
    synthetic_workspace: str | Path,
    *,
    agents: Sequence[str] = DEFAULT_COMPARISON_AGENTS,
    capabilities: Collection[str] = (),
    agent_capabilities: Mapping[str, Collection[str]] | None = None,
    rulesync_bin: str | Path | None = None,
    execute_rulesync: bool = True,
    runner: RulesyncRunner | None = None,
    now: datetime | date | None = None,
    triggered_conditions: Collection[str] = (),
    recheck_predicate: RecheckPredicate | None = None,
    superseded_memories: Collection[str] = (),
    invalidated_evidence: Collection[str] = (),
    existing_agent_files: Mapping[str, str] | None = None,
) -> W1VsRulesyncComparison:
    """Run W1 and ``rulesync`` side-by-side inside isolated synthetic directories and compare."""

    if not agents:
        raise MetaRuleError("agents must contain at least one agent", code="field")
    workspace = _assert_synthetic_output_dir(synthetic_workspace)
    w1_dir = _assert_synthetic_output_dir(workspace / "w1")
    rulesync_dir = _assert_synthetic_output_dir(workspace / "rulesync")
    _assert_workspace_internal_paths_safe(workspace)
    w1_dir.mkdir(parents=True, exist_ok=True)
    rulesync_dir.mkdir(parents=True, exist_ok=True)

    ordered_specs: list[tuple[str, AgentTargetSpec]] = []
    seen_agent_ids: set[str] = set()
    for raw_agent in agents:
        spec = resolve_agent_spec(raw_agent)  # rejects non-string / blank agents
        if spec.agent_id in seen_agent_ids:
            continue
        seen_agent_ids.add(spec.agent_id)
        ordered_specs.append((clean_identity_text(raw_agent, lower=True), spec))

    # Extract active rules via the same safety + lifecycle filters used by export.
    raw_items, resolved_tree_id = _extract_rules_bodies_and_tree_id(source)
    _validate_unique_non_reserved_rule_ids(raw_items)
    safe_rules = [
        rule for rule, body in raw_items if _safety_rejection_reason(rule, body) is None
    ]
    lifecycle = evaluate_lifecycle(
        safe_rules,
        now=now,
        triggered_conditions=triggered_conditions,
        recheck_predicate=recheck_predicate,
        superseded_memories=superseded_memories,
        invalidated_evidence=invalidated_evidence,
    )
    active_rules = tuple(
        sorted(lifecycle.active_rules, key=lambda r: (r.priority, r.section, r.id))
    )
    all_active_ids = tuple(rule.id for rule in active_rules)
    all_active_ids_set = set(all_active_ids)

    # 1. Run W1 into synthetic w1_dir
    w1_artifacts: dict[str, W1AgentArtifact] = {}
    for req_name, spec in ordered_specs:
        agent_caps = (
            agent_capabilities.get(spec.agent_id, capabilities)
            if agent_capabilities
            else capabilities
        )
        snippet: SnippetRenderResult = render_snippet(
            source,
            agent=req_name,
            capabilities=agent_caps,
            target_kind=spec.w1_target_kind,
            now=now,
            triggered_conditions=triggered_conditions,
            recheck_predicate=recheck_predicate,
            superseded_memories=superseded_memories,
            invalidated_evidence=invalidated_evidence,
        )
        seed = (
            existing_agent_files.get(spec.w1_output_path)
            if existing_agent_files is not None
            else None
        ) or f"# Synthetic {spec.display_name} Instructions\n"
        updated_text = inject_meta_snippet(seed, snippet)
        out_path = _ensure_safe_file_path(w1_dir, spec.w1_output_path)
        encoded = updated_text.encode("utf-8")
        out_path.write_bytes(encoded)
        w1_artifacts[spec.agent_id] = W1AgentArtifact(
            agent_id=spec.agent_id,
            requested_name=req_name,
            output_path=spec.w1_output_path,
            target_kind=spec.w1_target_kind,
            bytes_used=snippet.bytes_used,
            bytes_budget=snippet.bytes_budget,
            total_file_bytes=len(encoded),
            included_rule_ids=snippet.included_ids,
            omitted_rule_ids=snippet.omitted_ids,
            review_pending_ids=snippet.review_pending_ids,
            has_narrowing_notice=_has_narrowing_notice(updated_text),
            text=updated_text,
        )

    # 2. Export + optionally execute rulesync into synthetic rulesync_dir
    export_result = export_rulesync_workspace(
        source,
        rulesync_dir,
        targets=[spec.agent_id for _, spec in ordered_specs],
        capabilities=capabilities,
        agent_capabilities=agent_capabilities,
        tree_id=resolved_tree_id,
        now=now,
        triggered_conditions=triggered_conditions,
        recheck_predicate=recheck_predicate,
        superseded_memories=superseded_memories,
        invalidated_evidence=invalidated_evidence,
    )
    if execute_rulesync:
        run_result = run_rulesync_generate(
            rulesync_dir,
            rulesync_bin=rulesync_bin,
            targets=export_result.configured_targets,
            runner=runner,
        )
    else:
        run_result = RulesyncRunResult(
            status="skipped",
            reason="execution_disabled",
            workspace_dir=str(rulesync_dir),
            binary_path=None,
            command=(),
            returncode=None,
            stdout="",
            stderr="",
            generated_files=(),
        )

    # 3. Build coverage, preview, consistency, cost, and decision metrics
    coverage_entries: list[AgentCoverageEntry] = []
    preview_map: dict[str, RulesyncPreviewArtifact] = {}
    consistency_entries: list[AgentContentConsistency] = []

    native_targets: list[str] = []
    fallback_targets: list[str] = []
    w1_dedicated_agents: list[str] = []

    for req_name, spec in ordered_specs:
        agent_caps = (
            agent_capabilities.get(spec.agent_id, capabilities)
            if agent_capabilities
            else capabilities
        )
        expected_all = tuple(
            rule.id
            for rule in active_rules
            if spec.matches_rule(rule, agent_caps, requested_name=req_name)
        )
        expected_resident = tuple(
            rule.id
            for rule in active_rules
            if rule.priority == 1 and spec.matches_rule(rule, agent_caps, requested_name=req_name)
        )

        # Scope isolation check for AGENTS.md fallback agents with agent:<x>-scoped rules
        has_agent_scoped_rule = any(
            rule.scope_kind()[0] == "agent"
            and spec.matches_rule(rule, agent_caps, requested_name=req_name)
            for rule in active_rules
        )
        scope_risk: str | None = None
        if spec.rulesync_support == "agentsmd_fallback":
            fallback_targets.append(spec.agent_id)
            w1_dedicated_agents.append(spec.agent_id)
            if has_agent_scoped_rule:
                scope_risk = (
                    f"agent-scoped rule for {spec.agent_id} shares AGENTS.md with other "
                    "AGENTS.md readers under agentsmd fallback"
                )
        else:
            native_targets.append(spec.agent_id)

        requires_cli_ver = (not spec.upstream_verified) or (
            spec.agent_id in {"geminicli", "antigravity"}
        )
        coverage_entries.append(
            AgentCoverageEntry(
                agent_id=spec.agent_id,
                w1_supported=True,
                w1_output_path=spec.w1_output_path,
                rulesync_target=spec.rulesync_target,
                rulesync_support_kind=spec.rulesync_support,
                reads_agents_md=spec.reads_agents_md,
                rulesync_expected_paths=spec.rulesync_output_paths,
                upstream_verified=spec.upstream_verified,
                requires_cli_verification=requires_cli_ver,
                scope_isolation_risk=scope_risk,
            )
        )

        # Rulesync source files exported for this agent's target (including AGENTS.md bleed).
        effective_targets = {"*", spec.rulesync_target}
        if spec.reads_agents_md and "agentsmd" in export_result.configured_targets:
            effective_targets.add("agentsmd")
        source_ids_for_agent = tuple(
            item.rule_id
            for item in export_result.exported_rules
            if not item.root and any(target in effective_targets for target in item.targets)
        )
        preview_map[spec.agent_id] = RulesyncPreviewArtifact(
            agent_id=spec.agent_id,
            rulesync_target=spec.rulesync_target,
            support_kind=spec.rulesync_support,
            expected_output_paths=spec.rulesync_output_paths,
            expected_rule_ids=source_ids_for_agent,
            is_preview=True,
        )

        w1_art = w1_artifacts[spec.agent_id]
        w1_matches_resident = set(w1_art.included_rule_ids) == set(expected_resident)

        gen_bytes_opt: int | None = None
        if run_result.status == "ok":
            gen_files = _collect_agent_generated_files(rulesync_dir, spec)
            combined_chunks: list[str] = []
            gen_bytes = 0
            for rel in gen_files:
                raw = (rulesync_dir / rel).read_bytes()
                gen_bytes += len(raw)
                combined_chunks.append(raw.decode("utf-8", errors="replace"))
            gen_bytes_opt = gen_bytes
            combined_text = "\n".join(combined_chunks)
            gen_ids = _find_matching_rule_ids(combined_text, all_active_ids)
            gen_notice = _has_narrowing_notice(combined_text)
            matches_full = set(gen_ids) == set(expected_all)
            exact_parity = set(w1_art.included_rule_ids) == set(gen_ids)
            w1_safe_included = {
                rid for rid in w1_art.included_rule_ids if rid in all_active_ids_set
            }
            resident_parity = w1_safe_included <= set(gen_ids)
            bytes_delta = gen_bytes - w1_art.total_file_bytes
            if spec.agent_id == "claudecode":
                claude_isolation_ok = (
                    "CLAUDE.md" in gen_files
                    and "AGENTS.md" not in gen_files
                    and "CLAUDE.md" in w1_art.output_path
                )
            elif spec.reads_agents_md and spec.rulesync_target in {"codexcli", "agentsmd"}:
                claude_isolation_ok = "AGENTS.md" in gen_files
            else:
                claude_isolation_ok = bool(gen_files)
        else:
            gen_files = ()
            gen_ids = ()
            gen_notice = False
            bytes_delta = None
            matches_full = None
            exact_parity = None
            resident_parity = None
            if spec.agent_id == "claudecode":
                claude_isolation_ok = (
                    w1_art.output_path == "CLAUDE.md"
                    and "CLAUDE.md" in spec.rulesync_output_paths
                    and not spec.reads_agents_md
                )
            else:
                claude_isolation_ok = True

        consistency_entries.append(
            AgentContentConsistency(
                agent_id=spec.agent_id,
                expected_all_rule_ids=expected_all,
                expected_resident_rule_ids=expected_resident,
                w1_rule_ids=w1_art.included_rule_ids,
                w1_omitted_rule_ids=w1_art.omitted_rule_ids,
                w1_has_narrowing_notice=w1_art.has_narrowing_notice,
                w1_utf8_bytes=w1_art.total_file_bytes,
                w1_matches_resident_source=w1_matches_resident,
                rulesync_source_rule_ids=source_ids_for_agent,
                rulesync_generated_files=gen_files,
                rulesync_generated_rule_ids=gen_ids,
                rulesync_has_narrowing_notice=gen_notice,
                rulesync_utf8_bytes=gen_bytes_opt,
                utf8_bytes_delta=bytes_delta,
                rulesync_matches_full_source=matches_full,
                exact_rule_id_parity=exact_parity,
                resident_subset_parity=resident_parity,
                claude_vs_agents_md_ok=claude_isolation_ok,
            )
        )

    cli_checked = run_result.status == "ok"
    geminicli_executed = cli_checked and any(
        entry.agent_id == "geminicli" and entry.rulesync_generated_files
        for entry in consistency_entries
    )
    coverage = CoverageReport(
        agents_requested=tuple(spec.agent_id for _, spec in ordered_specs),
        w1_supported_agents=tuple(spec.agent_id for _, spec in ordered_specs),
        w1_dedicated_file_agents=tuple(w1_dedicated_agents),
        rulesync_native_targets=tuple(native_targets),
        rulesync_agentsmd_fallback_targets=tuple(fallback_targets),
        geminicli_verification={
            "target_id": "geminicli",
            "upstream_supported": True,
            "upstream_evidence": (
                "Verified in dyoshikawa/rulesync repository: 'geminicli' is an official target "
                "generating GEMINI.md and .gemini/memories/*.md."
            ),
            "executed_in_current_run": geminicli_executed,
            "local_real_cli_verified": False,
            "note": (
                "Offline environment has no installed rulesync package; live CLI run against "
                "rulesync@43.11.0 remains pending approval."
            ),
        },
        claude_code_agents_md_note=(
            "Claude Code does NOT read AGENTS.md; requires CLAUDE.md / .claude/memories/ via "
            "'claudecode' target."
        ),
        per_agent=tuple(coverage_entries),
    )

    claude_ok = all(item.claude_vs_agents_md_ok for item in consistency_entries)
    if cli_checked:
        all_notice = all(
            item.w1_has_narrowing_notice and item.rulesync_has_narrowing_notice
            for item in consistency_entries
        )
        all_match_ids = all(
            bool(item.rulesync_matches_full_source) and bool(item.resident_subset_parity)
            for item in consistency_entries
        )
    else:
        all_notice = all(item.w1_has_narrowing_notice for item in consistency_entries)
        all_match_ids = all(
            set(item.rulesync_source_rule_ids) == set(item.expected_all_rule_ids)
            for item in consistency_entries
        )

    content_consistency = ContentConsistencyReport(
        source_tree_id=resolved_tree_id,
        expected_active_rule_ids=all_active_ids,
        rejected_unsafe_rule_ids=tuple(item.rule_id for item in export_result.rejected_unsafe),
        demoted_lifecycle_rule_ids=export_result.demoted_lifecycle_ids,
        cli_output_checked=cli_checked,
        claude_md_vs_agents_md_correct=claude_ok,
        all_agents_preserve_narrowing_notice=all_notice,
        all_agents_match_source_rule_ids=all_match_ids,
        per_agent=tuple(consistency_entries),
    )

    new_agent_cost = _build_new_agent_cost_report()

    preview_comparable = (
        all(
            set(item.rulesync_source_rule_ids) == set(item.expected_all_rule_ids)
            for item in consistency_entries
        )
        and claude_ok
    )
    if run_result.status == "ok":
        executed_comparable = all_match_ids and all_notice and claude_ok
        decision_summary = DecisionSummary(
            decision_rule=(
                "Leo 2026-11-22: when comparable, prefer upstream rulesync; retain W1 "
                "renderer.py as control baseline and emergency fallback without expanding targets."
            ),
            comparison_mode="executed_cli",
            comparable=executed_comparable,
            preview_comparable=preview_comparable,
            recommended_primary="rulesync" if executed_comparable else "w1_fallback",
            w1_role=(
                "control_baseline_and_emergency_fallback"
                if executed_comparable
                else "active_fallback_due_to_rulesync_mismatch"
            ),
            freeze_w1_target_expansion=executed_comparable,
            prerequisites=(
                "Pending Leo approval to download/install rulesync@43.11.0 (Node >= 22.22, MIT) "
                "for live CLI execution without test shims.",
                "Verify locally on rulesync@43.11.0 whether kimi and grok resolve via dedicated "
                "rules targets or AGENTS.md fallback.",
                "Verify locally on rulesync@43.11.0 geminicli output (GEMINI.md and "
                ".gemini/memories/*.md) and antigravity target exact output paths.",
            ),
            fallback_triggers=(
                "rulesync misses or misrenders an actively used agent and upstream does not fix "
                "it promptly",
                "rulesync supply-chain or security regression",
                "loss of trusted narrowing notice or CLAUDE.md vs AGENTS.md isolation failure",
            ),
        )
    elif run_result.status == "error":
        decision_summary = DecisionSummary(
            decision_rule=(
                "Leo 2026-11-22: when comparable, prefer upstream rulesync; retain W1 "
                "renderer.py as control baseline and emergency fallback without expanding targets."
            ),
            comparison_mode="cli_error",
            comparable=False,
            preview_comparable=preview_comparable,
            recommended_primary="w1_fallback",
            w1_role="active_fallback_due_to_rulesync_cli_error",
            freeze_w1_target_expansion=False,
            prerequisites=(
                f"Investigate rulesync generate error ({run_result.reason}) before adoption.",
            ),
            fallback_triggers=(
                "rulesync generate returned non-zero exit status",
            ),
        )
    else:
        offline_primary: Literal["rulesync_pending_cli_verification", "w1_fallback"] = (
            "rulesync_pending_cli_verification" if preview_comparable else "w1_fallback"
        )
        offline_w1_role = (
            "control_baseline_and_emergency_fallback"
            if preview_comparable
            else "active_fallback_due_to_preview_mismatch"
        )
        decision_summary = DecisionSummary(
            decision_rule=(
                "Leo 2026-11-22: when comparable, prefer upstream rulesync; retain W1 "
                "renderer.py as control baseline and emergency fallback without expanding targets."
            ),
            comparison_mode="offline_preview_only",
            comparable=None,
            preview_comparable=preview_comparable,
            recommended_primary=offline_primary,
            w1_role=offline_w1_role,
            freeze_w1_target_expansion=preview_comparable,
            prerequisites=(
                "Pending Leo approval to download/install rulesync@43.11.0 (Node >= 22.22, MIT) "
                "for live CLI comparison.",
                "Verify locally on rulesync@43.11.0 whether kimi and grok use dedicated targets "
                "or AGENTS.md fallback.",
                "Verify locally on rulesync@43.11.0 geminicli (GEMINI.md / .gemini/memories/) "
                "and antigravity outputs.",
            ),
            fallback_triggers=(
                "rulesync misses or misrenders an actively used agent and upstream does not fix "
                "it promptly",
                "rulesync supply-chain or security regression",
                "loss of trusted narrowing notice or CLAUDE.md vs AGENTS.md isolation failure",
            ),
        )

    return W1VsRulesyncComparison(
        synthetic_workspace=str(workspace),
        w1_dir=str(w1_dir),
        rulesync_dir=str(rulesync_dir),
        rulesync_cli_status=run_result.status,
        rulesync_unavailable_reason=(
            run_result.reason if run_result.status == "unavailable" else None
        ),
        export_result=export_result,
        run_result=run_result,
        w1_artifacts=w1_artifacts,
        rulesync_preview=preview_map,
        coverage=coverage,
        content_consistency=content_consistency,
        new_agent_cost=new_agent_cost,
        decision_summary=decision_summary,
    )


__all__ = [
    "DEFAULT_COMPARISON_AGENTS",
    "DEFAULT_RULESYNC_BASE_DIRS",
    "DEFAULT_RULESYNC_FEATURES",
    "KNOWN_AGENT_SPECS",
    "POTENTIAL_WORKSPACE_TARGETS",
    "PROTECTED_HOME_DIRS",
    "PROTECTED_HOME_FILES",
    "PROTECTED_REPO_TARGETS",
    "ROOT_RULE_FILENAME",
    "RULESYNC_CONFIG_SCHEMA_URL",
    "RULESYNC_SPEC_VERSION",
    "AgentContentConsistency",
    "AgentCoverageEntry",
    "AgentTargetSpec",
    "ContentConsistencyReport",
    "CoverageReport",
    "DecisionSummary",
    "ExportedRuleFile",
    "MaintenanceCostEstimate",
    "NewAgentCostReport",
    "RejectedRuleRecord",
    "RulesyncExportResult",
    "RulesyncPreviewArtifact",
    "RulesyncRunResult",
    "RulesyncRunner",
    "RulesyncSupportKind",
    "W1AgentArtifact",
    "W1VsRulesyncComparison",
    "_assert_synthetic_output_dir",
    "compare_w1_vs_rulesync",
    "export_rulesync_workspace",
    "list_agent_coverage_matrix",
    "resolve_agent_spec",
    "resolve_rulesync_binary",
    "resolve_rulesync_target",
    "run_rulesync_generate",
]
