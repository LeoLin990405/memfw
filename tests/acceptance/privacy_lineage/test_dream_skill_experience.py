"""Skill / experience draft privacy inheritance (slice A acceptance).

Requirement: 派生物继承来源中最严的隐私
Scenario: skill 草稿
Scenario: experience 草稿
Scenario: experience 草稿全部公开来源
Scenario: experience 草稿无可追溯来源

Spec text covered here (openspec change 'fix-privacy-fail-closed-and-lineage',
'specs/dream/spec.md'):

    ### Requirement: 派生物继承来源中最严的隐私
    dream lesson、skill 草稿、experience 草稿在生成时 SHALL 带 'privacy' 字段，
    取值为其全部来源中最严的一个（来源隐私按统一规则判定）；没有可追溯来源时
    SHALL 为 'local-private'。会话没有隐私字段，因此 skill 草稿 SHALL 恒为
    'local-private'（不看 'legacy_privacy_default'）。观察点固定为：
    - lesson：lesson 候选的 'changes.new_memory.privacy'（本文件不覆盖，见
      'test_dream_lessons.py'）；
    - skill：'_candidates/skills/<id>/SKILL.md' frontmatter 的 'privacy' 键；
    - experience：候选文件 frontmatter 顶层的 'privacy'（不带 '--apply' 的预演
      JSON 也带该字段（位置：'document' 对象中与 'title'、'tags' 同层的
      'privacy'，规划方 2026-12-06 裁定 Q20））。

    #### Scenario: skill 草稿
    - WHEN 'memfw dream skills --now <固定时间>'
    - THEN SKILL.md frontmatter 的 'privacy' 为 'local-private'
    - AND vault 设 'legacy_privacy_default: public' 时结果相同（仍为
      'local-private'）

    #### Scenario: experience 草稿
    - GIVEN 一条 'privacy: local-private' 的记忆 'm-alpha'，evidence 含
      'mem:m-alpha'
    - THEN 候选文件 frontmatter 顶层 'privacy' 为 'local-private'

    #### Scenario: experience 草稿全部公开来源
    - GIVEN 两条 'privacy: public' 的记忆 'm-beta'、'm-gamma'，evidence 含
      'mem:m-beta'、'mem:m-gamma'
    - THEN 候选文件 frontmatter 顶层 'privacy' 为 'public'

    #### Scenario: experience 草稿无可追溯来源
    - GIVEN evidence 为空，或只含解析不到 vault 记忆的字符串
    - THEN 候选文件 frontmatter 顶层 'privacy' 为 'local-private'

This file covers the skill and experience scenarios only; the four lesson
scenarios live in 'test_dream_lessons.py'.

Everything here is black box: only the public 'memfw' CLI and the files those
commands write are touched.  No implementation file under 'src/' or 'packages/'
is read.  All data is synthetic and every process runs isolated through
'pl_support' (isolated HOME/XDG, no proxy variables).

Measured baseline facts this suite is built on (memfw at afb90a55):

* 'memfw dream skills' reads the *transcript index*, so a synthetic session is
  a synthetic transcript: a JSONL file under a 'history_sources' root, one
  file per session, with 'sessionId', 'timestamp' and Claude-Code style
  'message.content' blocks.  'memfw history index' builds the index.
* The public thresholds (docs/dream.md, "Skill candidates") are: a cluster
  needs '--min-sessions' (3, at least 2) *independent* sessions over at least
  two natural (UTC) days and a passing check in at least two of them; a step
  survives only when it appears in at least '--min-sessions' sessions and at
  least '--min-steps' (2) steps must survive.
* Independence: "same request text counts once; >= 2 agents or >= 2 days"
  (report field 'independence'), and the same request text inside six hours
  counts as one session.  The synthetic sessions are therefore spread over
  several hours and several days.
* A staged skill candidate is one directory:
  '_candidates/skills/<candidate_id>/' with 'SKILL.md' (frontmatter: 'name',
  'description'), 'evidence.json' and 'candidate.json'.
* 'memfw experience draft' is a *dry run* by default: it prints the validated
  document and writes nothing.  '--apply' is what stages the candidate file
  under '_candidates/experience/'.  The staged file's frontmatter carries
  'type', 'authority', 'epistemic', 'causal', 'title', 'created_at',
  'verdict', 'reviewer', 'experience' and 'payload' -- but no 'privacy'.
* The preview (no '--apply') prints one JSON object with the keys
  'authority', 'dry_run', 'staged' and 'document'; the 'document' mapping
  holds the draft's fields ('title', 'body', 'type', 'epistemic', 'causal',
  'experience', 'tags', 'source', 'provenance') -- and no 'privacy'.  The
  preview writes no file at all: '_candidates/' does not even exist
  afterwards.
* Neither the skill draft, nor the experience candidate, nor the experience
  preview JSON carries a 'privacy' field on the baseline, so every node in
  this file fails on the baseline at its privacy observation point (that is
  what the strict xfail said; r6 T6 2026-12-07: all XPASS(strict) on the
  development tip cd1839e2, so the marks are gone -- 已交付，去标).

Decisions this suite had to make (reported to the main session):

* A *session* carries no privacy field at all, so there is nothing to inherit
  from it: the spec fixes the skill draft at 'local-private' and explicitly
  says the vault's 'legacy_privacy_default' is NOT consulted (rulings glm-8
  and mm-G13).  The suite therefore expects 'local-private' everywhere and
  proves it by running the same construction with
  'legacy_privacy_default: public'.
* The experience draft JSON schema (docs/experience-points.md) has no "source
  memory" field; 'evidence' is the only list of pointers back to the review
  material, so the source memory is referenced as 'mem:<memory_id>' (the
  'kind:value' pointer shape the public docs use for evidence).
* "skill 草稿" is read as the staged 'SKILL.md' draft (the document
  docs/dream.md calls "SKILL.md drafts"); the sibling 'candidate.json'
  record is not the draft.
* The requirement body pins the experience observation point at the candidate
  file's top level frontmatter and adds that the preview JSON (no '--apply')
  carries the field as well (ruling mm-G5 repeats it).  Ruling Q20 (2026-12-06)
  pins where: inside the preview's 'document' object, at the same level as
  'title' and 'tags' -- always on the parsed JSON, never on a stdout
  substring, and no longer accepted at the top level of the payload.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pl_support
import pytest
import yaml

# ---------------------------------------------------------------------------
# Constants (all synthetic)
# ---------------------------------------------------------------------------

#: The fixed clock the spec demands ("固定 --now").
DREAM_NOW = "2026-01-20T00:00:00Z"

#: The privacy levels the spec demands.
EXPECTED_LOCAL_PRIVATE = "local-private"
EXPECTED_PUBLIC = "public"

#: The public thresholds (docs/dream.md, "Skill candidates").
MIN_SESSIONS = 3
MIN_DAYS = 2
MIN_PASSING_CHECKS = 2

#: The synthetic memories an experience draft can point at.
PRIVATE_SOURCE_ID = "m-alpha"
PUBLIC_SOURCE_IDS = ("m-beta", "m-gamma")

#: One synthetic session: (session id, January day, hour, passing check).
Session = tuple[str, int, int, bool]


# ---------------------------------------------------------------------------
# Synthetic transcripts
# ---------------------------------------------------------------------------


def _session_jsonl(session_id: str, day: int, hour: int, passing_check: bool) -> str:
    """One synthetic Claude-Code style session as JSONL.

    The session opens with a user request, runs two shell steps that repeat
    in every session ('uv run pytest' and 'git push') and reports their
    results.  A passing check ('tests pass') is written into the tool result
    of the sessions that are marked as successful.
    """
    lines: list[str] = []

    def add(uuid: str, minute: int, role: str, content: Any) -> None:
        stamp = f"2026-01-{day:02d}T{hour:02d}:{minute:02d}:00Z"
        lines.append(
            json.dumps(
                {
                    "sessionId": session_id,
                    "uuid": uuid,
                    "parentUuid": None,
                    "timestamp": stamp,
                    "type": role,
                    "message": {"role": role, "content": content},
                }
            )
        )

    add(
        "u1",
        0,
        "user",
        "Please run the project test suite and push the release branch",
    )
    add(
        "u2",
        5,
        "assistant",
        [
            {"type": "text", "text": "Running the tests first."},
            {
                "type": "tool_use",
                "id": "t1",
                "name": "Bash",
                "input": {
                    "command": "uv run pytest -q",
                    "description": "Run the test suite",
                },
            },
        ],
    )
    result = "12 passed in 3.2s"
    if passing_check:
        result += "\ntests pass"
    add(
        "u3",
        20,
        "user",
        [{"type": "tool_result", "tool_use_id": "t1", "content": result}],
    )
    add(
        "u4",
        60,
        "assistant",
        [
            {
                "type": "tool_use",
                "id": "t2",
                "name": "Bash",
                "input": {
                    "command": "git push origin main",
                    "description": "Push the release branch",
                },
            }
        ],
    )
    add(
        "u5",
        90,
        "user",
        [
            {
                "type": "tool_result",
                "tool_use_id": "t2",
                "content": "commit created\nTo main branch",
            }
        ],
    )
    return "\n".join(lines) + "\n"


def _set_legacy_default(vault: Path, level: str) -> str:
    """Set the vault's 'legacy_privacy_default' with the public command."""
    proc = pl_support.run_cli("privacy", "legacy-default", level, "-r", str(vault))
    assert proc.returncode == 0, (
        f"memfw privacy legacy-default {level} exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    shown = pl_support.run_cli("privacy", "legacy-default", "-r", str(vault))
    assert shown.returncode == 0, (
        f"memfw privacy legacy-default exited {shown.returncode}\n"
        f"stdout:\n{shown.stdout[-1500:]}\nstderr:\n{shown.stderr[-1500:]}"
    )
    current = json.loads(shown.stdout).get("legacy_privacy_default")
    assert current == level, (
        f"the fixture vault's legacy_privacy_default is {current!r}, "
        f"expected {level!r}\nstdout:\n{shown.stdout[-1500:]}"
    )
    return current


def _build_skill_vault(
    tmp_path: Path,
    sessions: tuple[Session, ...],
    *,
    legacy_default: str | None = None,
) -> Path:
    """A vault whose transcript index holds the synthetic sessions.

    'legacy_default' is written with the public 'memfw privacy legacy-default'
    command before the transcript source is added, so the vault configuration
    ends up with both settings.
    """
    vault = pl_support.init_vault(tmp_path / "vault")
    if legacy_default is not None:
        _set_legacy_default(vault, legacy_default)
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    for session_id, day, hour, passing_check in sessions:
        (transcripts / f"{session_id}.jsonl").write_text(
            _session_jsonl(session_id, day, hour, passing_check), encoding="utf-8"
        )
    config = vault / "vault.yaml"
    cfg = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    cfg["history_sources"] = [{"name": "synthetic", "path": str(transcripts)}]
    config.write_text(
        yaml.safe_dump(cfg, sort_keys=True, allow_unicode=True), encoding="utf-8"
    )
    indexed = pl_support.run_cli("history", "index", "-r", str(vault))
    assert indexed.returncode == 0, (
        f"memfw history index failed (rc={indexed.returncode})\n"
        f"stdout:\n{indexed.stdout[-2000:]}\nstderr:\n{indexed.stderr[-2000:]}"
    )
    return vault


def _sessions_with_passing_check(vault: Path) -> int:
    """How many indexed sessions report the synthetic passing check.

    The transcript search matches any query term, so the hits are filtered by
    the literal phrase in the snippet: a successful session holds the tool
    result '12 passed in 3.2s tests pass', an unsuccessful one only
    '12 passed in 3.2s'.
    """
    proc = pl_support.run_cli(
        "history",
        "search",
        "tests",
        "-r",
        str(vault),
        "--no-refresh",
        "--limit",
        "50",
    )
    if proc.returncode != 0:
        return -1
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return -1
    sessions = {
        row.get("session_id")
        for row in payload.get("results", [])
        if isinstance(row, dict)
        and row.get("session_id")
        and "tests pass" in (row.get("snippet") or "")
    }
    return len(sessions)


# ---------------------------------------------------------------------------
# Running the public commands
# ---------------------------------------------------------------------------


def _run_dream_skills(vault: Path):
    """'memfw dream skills' with the fixed clock and the documented minimum."""
    return pl_support.run_cli(
        "dream",
        "skills",
        "-r",
        str(vault),
        "--now",
        DREAM_NOW,
        "--min-sessions",
        str(MIN_SESSIONS),
    )


def _skill_drafts(vault: Path) -> list[Path]:
    """The staged skill drafts ('_candidates/skills/<id>/SKILL.md')."""
    root = vault / "_candidates" / "skills"
    if not root.exists():
        return []
    return sorted(root.glob("*/SKILL.md"))


def _experience_drafts(vault: Path) -> list[Path]:
    """The staged experience drafts ('_candidates/experience/*.md')."""
    root = vault / "_candidates" / "experience"
    if not root.exists():
        return []
    return sorted(root.glob("*.md"))


def _frontmatter_or_none(path: Path) -> dict[str, Any] | None:
    """The YAML frontmatter of a Markdown candidate, or None when there is none."""
    try:
        return pl_support.parse_frontmatter(path)
    except AssertionError:
        return None


def _json_object(path: Path) -> dict[str, Any] | None:
    """A JSON document the vault wrote ('evidence.json'), or None."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _describe(vault: Path, proc) -> str:
    """Everything a reviewer needs to see why an assertion failed."""
    parts = [
        f"command: memfw {' '.join(proc.args[1:])}",
        f"exit code: {proc.returncode}",
        f"stdout:\n{proc.stdout[-3000:]}",
        f"stderr:\n{proc.stderr[-2000:]}",
        "candidate files:",
    ]
    candidates = pl_support.candidate_files(vault)
    if not candidates:
        parts.append("  (none)")
    for candidate in candidates:
        if candidate.suffix == ".json":
            shown = _json_object(candidate)
        else:
            shown = _frontmatter_or_none(candidate)
        parts.append(f"  {candidate}")
        parts.append(
            f"    content: {json.dumps(shown, ensure_ascii=False, default=str)}"
        )
    return "\n".join(parts)


def _assert_skill_privacy(draft: Path, expected: str, vault: Path, proc) -> None:
    """Assert the staged SKILL.md frontmatter carries exactly 'expected'.

    The observation point is fixed by the spec: the 'privacy' key of
    '_candidates/skills/<id>/SKILL.md'.
    """
    front = pl_support.parse_frontmatter(draft)
    assert front.get("privacy") == expected, (
        f"skill draft {draft} must carry privacy: {expected}, got "
        f"{front.get('privacy')!r} (frontmatter: "
        f"{json.dumps(front, ensure_ascii=False)})\n{_describe(vault, proc)}"
    )


def _assert_experience_privacy(staged: Path, expected: str, vault: Path, proc) -> None:
    """Assert the staged experience candidate's top-level 'privacy'.

    The observation point is fixed by the spec: the 'privacy' key of the
    candidate file's *top level* frontmatter.
    """
    front = pl_support.parse_frontmatter(staged)
    assert "privacy" in front, (
        f"the experience candidate {staged} carries no top-level 'privacy' "
        f"(frontmatter: {json.dumps(front, ensure_ascii=False, default=str)})\n"
        f"{_describe(vault, proc)}"
    )
    assert front["privacy"] == expected, (
        f"experience draft {staged} must carry privacy: {expected}, "
        f"got {front['privacy']!r} (frontmatter: "
        f"{json.dumps(front, ensure_ascii=False, default=str)})\n"
        f"{_describe(vault, proc)}"
    )


# ---------------------------------------------------------------------------
# Scenario: skill 草稿
# ---------------------------------------------------------------------------


def test_skill_draft_inherits_local_private_privacy(tmp_path: Path) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: skill 草稿

    GIVEN 满足 skill 提炼条件的合成会话
    WHEN 'memfw dream skills --now <固定时间>'
    THEN '_candidates/skills/<id>/SKILL.md' frontmatter 的 'privacy' 为
    'local-private'
    AND vault 设 'legacy_privacy_default: public' 时结果相同（仍为
    'local-private'）

    A session carries no privacy field, so the skill draft is always
    'local-private' -- the vault's 'legacy_privacy_default' is not consulted.
    The fixture therefore sets that default to 'public' and still expects
    'local-private'.

    The synthetic construction sits on the documented minimum of all three
    dimensions at once: 3 independent sessions ('--min-sessions' 3), 2 natural
    UTC days (the documented "at least two natural (UTC) days") and a passing
    check in 2 of the 3 sessions (the documented "a passing check in at least
    two of them").
    """
    sessions: tuple[Session, ...] = (
        ("s-001", 5, 9, True),
        ("s-002", 5, 21, True),
        ("s-003", 6, 9, False),
    )
    vault = _build_skill_vault(tmp_path, sessions, legacy_default="public")
    proc = _run_dream_skills(vault)

    drafts = _skill_drafts(vault)
    assert drafts, (
        "no skill draft was staged: the synthetic sessions did not satisfy the "
        f"skill distillation conditions\n{_describe(vault, proc)}"
    )
    assert len(drafts) == 1, (
        f"expected exactly one staged skill draft, got {len(drafts)}\n"
        f"{_describe(vault, proc)}"
    )
    draft = drafts[0]
    evidence = _json_object(draft.parent / "evidence.json")
    assert isinstance(evidence, dict), (
        f"{draft.parent / 'evidence.json'} is not readable as JSON\n"
        f"{_describe(vault, proc)}"
    )
    assert evidence.get("independent_sessions") == MIN_SESSIONS, (
        f"expected {MIN_SESSIONS} independent sessions, got "
        f"{evidence.get('independent_sessions')!r}\n{_describe(vault, proc)}"
    )
    assert evidence.get("days") == MIN_DAYS, (
        f"expected the sessions to span {MIN_DAYS} UTC days, got "
        f"{evidence.get('days')!r}\n{_describe(vault, proc)}"
    )
    checks = [
        check for step in evidence.get("steps", []) for check in step.get("checks", [])
    ]
    assert "tests pass" in checks, (
        f"the synthetic sessions carry no passing check: {checks!r}\n"
        f"{_describe(vault, proc)}"
    )

    _assert_skill_privacy(draft, EXPECTED_LOCAL_PRIVATE, vault, proc)


def test_skill_draft_at_the_documented_session_count(tmp_path: Path) -> None:
    """A supplementary node: the session-count dimension on its own.

    Exactly '--min-sessions' (3) independent sessions, spread over 3 UTC days,
    every session successful.

    The spec scenario 'skill 草稿' is covered by
    'test_skill_draft_inherits_local_private_privacy'; this node isolates one
    dimension of the same construction, so it carries no spec key (neither a
    Requirement nor a Scenario line) on purpose.
    """
    sessions: tuple[Session, ...] = (
        ("s-001", 5, 9, True),
        ("s-002", 6, 9, True),
        ("s-003", 7, 9, True),
    )
    vault = _build_skill_vault(tmp_path, sessions)
    proc = _run_dream_skills(vault)

    drafts = _skill_drafts(vault)
    assert len(drafts) == 1, (
        f"expected exactly one staged skill draft, got {len(drafts)}\n"
        f"{_describe(vault, proc)}"
    )
    evidence = _json_object(drafts[0].parent / "evidence.json")
    assert isinstance(evidence, dict), (
        f"{drafts[0].parent / 'evidence.json'} is not readable as JSON\n"
        f"{_describe(vault, proc)}"
    )
    assert evidence.get("independent_sessions") == MIN_SESSIONS, (
        f"expected {MIN_SESSIONS} independent sessions, got "
        f"{evidence.get('independent_sessions')!r}\n{_describe(vault, proc)}"
    )

    _assert_skill_privacy(drafts[0], EXPECTED_LOCAL_PRIVATE, vault, proc)


def test_skill_draft_at_the_documented_day_count(tmp_path: Path) -> None:
    """A supplementary node: the day dimension on its own.

    4 independent sessions spread over exactly the documented minimum of 2
    natural (UTC) days (the two sessions of one day are more than six hours
    apart, so they stay independent sessions).

    The spec scenario 'skill 草稿' is covered by
    'test_skill_draft_inherits_local_private_privacy'; this node isolates one
    dimension of the same construction, so it carries no spec key (neither a
    Requirement nor a Scenario line) on purpose.
    """
    sessions: tuple[Session, ...] = (
        ("s-001", 5, 9, True),
        ("s-002", 5, 21, True),
        ("s-003", 6, 9, True),
        ("s-004", 6, 21, True),
    )
    vault = _build_skill_vault(tmp_path, sessions)
    proc = _run_dream_skills(vault)

    drafts = _skill_drafts(vault)
    assert len(drafts) == 1, (
        f"expected exactly one staged skill draft, got {len(drafts)}\n"
        f"{_describe(vault, proc)}"
    )
    evidence = _json_object(drafts[0].parent / "evidence.json")
    assert isinstance(evidence, dict), (
        f"{drafts[0].parent / 'evidence.json'} is not readable as JSON\n"
        f"{_describe(vault, proc)}"
    )
    assert evidence.get("days") == MIN_DAYS, (
        f"expected the sessions to span {MIN_DAYS} UTC days, got "
        f"{evidence.get('days')!r}\n{_describe(vault, proc)}"
    )
    assert evidence.get("independent_sessions") == 4, (
        f"expected 4 independent sessions, got "
        f"{evidence.get('independent_sessions')!r}\n{_describe(vault, proc)}"
    )

    _assert_skill_privacy(drafts[0], EXPECTED_LOCAL_PRIVATE, vault, proc)


def test_skill_draft_at_the_documented_success_count(tmp_path: Path) -> None:
    """A supplementary node: the success dimension on its own.

    4 independent sessions over 4 UTC days of which exactly the documented
    minimum of 2 report a passing check (the documented "a passing check in at
    least two of them", counted as the sessions whose steps carry a passing
    check).

    The spec scenario 'skill 草稿' is covered by
    'test_skill_draft_inherits_local_private_privacy'; this node isolates one
    dimension of the same construction, so it carries no spec key (neither a
    Requirement nor a Scenario line) on purpose.
    """
    sessions: tuple[Session, ...] = (
        ("s-001", 5, 9, True),
        ("s-002", 6, 9, False),
        ("s-003", 7, 9, True),
        ("s-004", 8, 9, False),
    )
    vault = _build_skill_vault(tmp_path, sessions)
    proc = _run_dream_skills(vault)

    drafts = _skill_drafts(vault)
    assert len(drafts) == 1, (
        f"expected exactly one staged skill draft, got {len(drafts)}\n"
        f"{_describe(vault, proc)}"
    )
    evidence = _json_object(drafts[0].parent / "evidence.json")
    assert isinstance(evidence, dict), (
        f"{drafts[0].parent / 'evidence.json'} is not readable as JSON\n"
        f"{_describe(vault, proc)}"
    )
    successful = _sessions_with_passing_check(vault)
    assert successful == MIN_PASSING_CHECKS, (
        f"expected exactly {MIN_PASSING_CHECKS} sessions with a passing check, "
        f"got {successful}\n{_describe(vault, proc)}"
    )

    _assert_skill_privacy(drafts[0], EXPECTED_LOCAL_PRIVATE, vault, proc)


# ---------------------------------------------------------------------------
# Scenario: experience 草稿
# ---------------------------------------------------------------------------


def _build_experience_vault(tmp_path: Path) -> Path:
    """A vault with the synthetic source memories of the experience scenarios."""
    vault = pl_support.init_vault(tmp_path / "vault")
    pl_support.write_memory(
        vault,
        PRIVATE_SOURCE_ID,
        "Synthetic local-private source memory for the experience draft.\n",
        privacy="local-private",
    )
    for mid in PUBLIC_SOURCE_IDS:
        pl_support.write_memory(
            vault,
            mid,
            f"Synthetic public source memory {mid} for the experience draft.\n",
            privacy="public",
        )
    pl_support.rebuild_index(vault)
    return vault


def _write_draft(path: Path, *, evidence: list[str] | None) -> Path:
    payload: dict[str, Any] = {
        "task": "Release the synthetic service after a passing test run",
        "conditions": ["The test suite passes"],
        "actions": ["Run the test suite", "Push the release branch"],
        "review": {
            "reviewer": "synthetic-reviewer",
            "scope_reviewed": ["The test run", "The release branch"],
            "not_reviewed": ["Production rollout"],
            "verdict": "accepted",
        },
        "version": 1,
    }
    if evidence is not None:
        payload["evidence"] = evidence
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _stage_experience(vault: Path, draft: Path):
    """'memfw experience draft --apply' and the staged candidate file."""
    proc = pl_support.run_cli(
        "experience", "draft", "--from", str(draft), "--root", str(vault), "--apply"
    )
    assert proc.returncode == 0, (
        f"memfw experience draft exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    drafts = _experience_drafts(vault)
    assert drafts, "no experience draft was staged\n" + _describe(vault, proc)
    assert len(drafts) == 1, (
        f"expected exactly one staged experience draft, got {len(drafts)}\n"
        f"{_describe(vault, proc)}"
    )
    return drafts[0], proc


def test_experience_draft_inherits_local_private_privacy(tmp_path: Path) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: experience 草稿

    GIVEN 合成 vault 中一条 'privacy: local-private' 的记忆 'm-alpha'，草稿
    输入 JSON 的 'evidence' 含 'mem:m-alpha'
    WHEN 'memfw experience draft --from <json> --root <vault> --apply'
    THEN 候选文件 frontmatter 顶层 'privacy' 为 'local-private'

    The source memory is referenced through the only pointer list the draft
    schema has, 'evidence' (docs/experience-points.md), as 'mem:<memory_id>'.
    """
    vault = _build_experience_vault(tmp_path)
    draft = _write_draft(tmp_path / "draft.json", evidence=[f"mem:{PRIVATE_SOURCE_ID}"])
    staged, proc = _stage_experience(vault, draft)
    _assert_experience_privacy(staged, EXPECTED_LOCAL_PRIVATE, vault, proc)


def test_experience_draft_from_public_sources_is_public(tmp_path: Path) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: experience 草稿全部公开来源

    GIVEN 合成 vault 中两条 'privacy: public' 的记忆 'm-beta'、'm-gamma'，草稿
    输入的 'evidence' 含 'mem:m-beta'、'mem:m-gamma'
    WHEN 'memfw experience draft --from <json> --root <vault> --apply'
    THEN 候选文件 frontmatter 顶层 'privacy' 为 'public'
    """
    vault = _build_experience_vault(tmp_path)
    draft = _write_draft(
        tmp_path / "draft-public.json",
        evidence=[f"mem:{mid}" for mid in PUBLIC_SOURCE_IDS],
    )
    staged, proc = _stage_experience(vault, draft)
    _assert_experience_privacy(staged, EXPECTED_PUBLIC, vault, proc)


@pytest.mark.parametrize(
    "evidence",
    [
        pytest.param([], id="empty-evidence"),
        pytest.param(["mem:m-missing"], id="unresolvable-memory"),
        pytest.param(["a plain explanation sentence"], id="plain-sentence"),
    ],
)
def test_experience_draft_without_traceable_source_is_local_private(
    tmp_path: Path,
    evidence: list[str],
) -> None:
    """Requirement: 派生物继承来源中最严的隐私
    Scenario: experience 草稿无可追溯来源

    GIVEN 草稿输入的 'evidence' 为空，或只含解析不到 vault 记忆的字符串
    WHEN 'memfw experience draft --from <json> --root <vault> --apply'
    THEN 候选文件 frontmatter 顶层 'privacy' 为 'local-private'

    No traceable source means the fail-closed default of the requirement.
    """
    vault = _build_experience_vault(tmp_path)
    draft = _write_draft(tmp_path / "draft-no-source.json", evidence=evidence)
    staged, proc = _stage_experience(vault, draft)
    _assert_experience_privacy(staged, EXPECTED_LOCAL_PRIVATE, vault, proc)


# ---------------------------------------------------------------------------
# The preview surface of 'memfw experience draft' (no '--apply')
# ---------------------------------------------------------------------------


def _preview_experience(vault: Path, draft: Path):
    """'memfw experience draft' *without* '--apply' (the preview surface)."""
    proc = pl_support.run_cli(
        "experience", "draft", "--from", str(draft), "--root", str(vault)
    )
    assert proc.returncode == 0, (
        f"memfw experience draft exited {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}"
    )
    return proc


def _parse_preview_json(proc) -> dict[str, Any]:
    """The JSON object the preview prints (parsed, never a stdout substring)."""
    text = proc.stdout.strip()
    payload: Any = None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                payload = json.JSONDecoder().raw_decode(text[index:])[0]
            except json.JSONDecodeError:
                continue
            break
    assert isinstance(payload, dict), (
        f"the preview printed no JSON object\nstdout:\n{proc.stdout[-3000:]}"
    )
    return payload


def _preview_privacy(payload: dict[str, Any]) -> tuple[Any, str]:
    """The privacy value of a preview payload and where it was found.

    Ruling Q20 (2026-12-06) pins the location: the 'privacy' key sits inside
    the 'document' object, at the same level as 'title' and 'tags'.  A
    top-level 'privacy' is not accepted any more, so the two siblings are
    asserted first -- without them "same level as title and tags" would be
    unverifiable.
    """
    document = payload.get("document")
    assert isinstance(document, dict), (
        f"the preview payload has no 'document' object: {sorted(payload)}"
    )
    if "privacy" not in document:
        return None, "no 'document.privacy' key (pinned by ruling Q20)"
    # The pinned location is "at the same level as 'title' and 'tags'", so the
    # two siblings are checked once the privacy key is there: a product that
    # drops a sibling is reported as a level problem, not as a missing privacy
    # field.
    for sibling in ("title", "tags"):
        assert sibling in document, (
            f"the preview's 'document' object has no {sibling!r} key, so "
            f"'document.privacy' cannot be a sibling of it: {sorted(document)}"
        )
    return document["privacy"], "document.privacy"


def test_experience_draft_preview_json_carries_privacy(tmp_path: Path) -> None:
    """The preview JSON of 'memfw experience draft' carries the privacy field.

    This node covers a requirement-text SHALL rather than a scenario: the
    requirement body of '派生物继承来源中最严的隐私' says the experience
    candidate's top level 'privacy' shows up in the preview JSON that
    'memfw experience draft' prints without '--apply' as well (ruling mm-G5
    repeats it), and ruling Q20 (2026-12-06) pins that value at
    'document.privacy', the sibling of 'document.title' and 'document.tags'.
    The three spec scenarios of the experience family are covered by the
    '--apply' nodes above, so this node deliberately carries no spec key on
    purpose.

    新行为：基线 afb90a55 的预演 JSON 里没有任何 privacy 键（'document' 里
    没有，顶层也没有），所以本节点在基线上以干净的 AssertionError 失败。
    """
    vault = _build_experience_vault(tmp_path)
    draft = _write_draft(
        tmp_path / "draft-preview.json", evidence=[f"mem:{PRIVATE_SOURCE_ID}"]
    )
    proc = _preview_experience(vault, draft)
    payload = _parse_preview_json(proc)

    # The preview stages nothing; that part already holds on the baseline.
    staged = pl_support.candidate_files(vault)
    assert not staged, (
        f"the preview wrote candidate files: {[str(p) for p in staged]}"
    )

    value, where = _preview_privacy(payload)
    assert value == EXPECTED_LOCAL_PRIVATE, (
        "the experience preview JSON carries no privacy value equal to "
        f"{EXPECTED_LOCAL_PRIVATE!r} (found {value!r} at {where})\n"
        f"stdout:\n{proc.stdout[-2000:]}"
    )


def test_experience_draft_preview_json_for_public_sources_is_public(
    tmp_path: Path,
) -> None:
    """The preview JSON carries 'public' when every source is public.

    The same requirement-text SHALL as in
    'test_experience_draft_preview_json_carries_privacy', with all-public
    sources: the strictest source decides, so the preview must say 'public'.
    Like its sibling it covers a requirement-text SHALL rather than a
    scenario and carries no spec key on purpose; the spec
    scenario 'experience 草稿全部公开来源' stays with the '--apply' node
    'test_experience_draft_from_public_sources_is_public'.
    """
    vault = _build_experience_vault(tmp_path)
    draft = _write_draft(
        tmp_path / "draft-preview-public.json",
        evidence=[f"mem:{mid}" for mid in PUBLIC_SOURCE_IDS],
    )
    proc = _preview_experience(vault, draft)
    payload = _parse_preview_json(proc)

    staged = pl_support.candidate_files(vault)
    assert not staged, (
        f"the preview wrote candidate files: {[str(p) for p in staged]}"
    )

    value, where = _preview_privacy(payload)
    assert value == EXPECTED_PUBLIC, (
        "the experience preview JSON carries no privacy value equal to "
        f"{EXPECTED_PUBLIC!r} (found {value!r} at {where})\n"
        f"stdout:\n{proc.stdout[-2000:]}"
    )


@pytest.mark.parametrize(
    "evidence",
    [
        pytest.param([], id="empty-evidence"),
        pytest.param(["mem:m-missing"], id="unresolvable-memory"),
        pytest.param(["a plain explanation sentence"], id="plain-sentence"),
    ],
)
def test_experience_draft_preview_json_without_traceable_source_is_local_private(
    tmp_path: Path,
    evidence: list[str],
) -> None:
    """The preview JSON says 'local-private' when no source can be traced.

    The preview counterpart of
    'test_experience_draft_without_traceable_source_is_local_private': the
    same three evidence shapes, read from the JSON 'memfw experience draft'
    prints without '--apply' (ruling Q20 pins the location at
    'document.privacy').  It covers the same requirement-text SHALL as its two
    siblings and carries no Requirement:/Scenario: key on purpose -- the spec
    scenario 'experience 草稿无可追溯来源' stays with the '--apply' node.
    """
    vault = _build_experience_vault(tmp_path)
    draft = _write_draft(tmp_path / "draft-preview-no-source.json", evidence=evidence)
    proc = _preview_experience(vault, draft)
    payload = _parse_preview_json(proc)

    staged = pl_support.candidate_files(vault)
    assert not staged, (
        f"the preview wrote candidate files: {[str(p) for p in staged]}"
    )

    value, where = _preview_privacy(payload)
    assert value == EXPECTED_LOCAL_PRIVATE, (
        "the experience preview JSON carries no privacy value equal to "
        f"{EXPECTED_LOCAL_PRIVATE!r} (found {value!r} at {where})\n"
        f"stdout:\n{proc.stdout[-2000:]}"
    )
