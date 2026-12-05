"""Black-box acceptance tests for risk channel R3b: derived artifacts inherit
source privacy.

R3b states that derived artifacts (lessons distilled from events, skill drafts,
open questions) must inherit the privacy of the sources they are built from,
and a mixed set of sources must yield the *strictest* privacy (local-private).
These tests drive the public CLI only, against synthetic throwaway vaults
under ``tmp_path``:

- events are created through ``memfw add --type event`` with ``--evidence``
  refs pointing at two distinct transcript sessions (so the dream counts them
  as independent), and a ``memfw dream run`` distills them into a ``lesson``
  candidate whose ``changes.new_memory`` must carry ``privacy``;
- ``memfw dream skills`` distills repeated procedures into ``SKILL.md`` /
  ``candidate.json`` drafts that must carry ``privacy``;
- a public + local-private conflicting pair under one ``about`` oid must yield
  an ``open-question`` candidate whose ``changes.new_memory`` carries the
  stricter privacy.

Baseline (3c168d4) facts measured for this channel:

- ``changes.new_memory`` of a distill candidate has ``type``/``title``/
  ``body``/``status``/``evidence`` but **no ``privacy`` field** (known gap G2);
- ``SKILL.md`` frontmatter carries only ``name``/``description`` and
  ``candidate.json`` has no ``privacy`` key (known gap G2);
- the conflicting pair produces a ``supersede`` candidate but the
  open-question is reported as ``report.open_questions.skipped_private == 1``
  and **no open-question candidate is staged** -- this is not marked as a
  known gap in the spec, so scenario 4 stays a plain red test.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from risk_support import (
    cli,
    cli_add,
    cli_search,
    history_index,
    history_refs,
    hits_for,
    mk,
    rebuild,
    results_mention,
    sandbox_env,
    write_procedure_session,
)

_GAP_G2 = "known gap G2; closed by fix-privacy-fail-closed-and-lineage"


# ---------------------------------------------------------------------------
# Fixture helpers (synthetic vaults under tmp_path only)
# ---------------------------------------------------------------------------


def _vault(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Initialize a throwaway vault and return (root, sandboxed env)."""
    root = tmp_path / "vault"
    env = sandbox_env(tmp_path)
    cli("init", str(root), env=env)
    return root, env


def _two_events(
    root: Path,
    env: dict[str, str],
    tmp_path: Path,
    marker: str,
    privacy_a: str,
    privacy_b: str,
) -> tuple[str, str]:
    """Two event memories over two distinct transcript sessions.

    The bodies share at least two content words (``marker``, ``deployment``,
    ``friday``, ``evening``, ``production``) so the dream clusters them, and
    each cites a different session ref so they count as independent events.
    """
    src = tmp_path / "transcripts"
    src.mkdir(exist_ok=True)
    write_procedure_session(src, "r3b-sess-a", 1, f"investigate the {marker} incident report")
    write_procedure_session(src, "r3b-sess-b", 2, "write up the postmortem summary")
    history_index(root, env, src)
    refs = history_refs(root, env, "pytest")
    assert len(refs) >= 2, f"expected two session refs for 'pytest', got {refs}"
    sessions = sorted(refs)
    ev_a = cli_add(
        root,
        f"{marker} deploy outage",
        f"the {marker} deployment failed again on friday evening in production",
        env,
        type="event",
        privacy=privacy_a,
        evidence=refs[sessions[0]],
    )
    ev_b = cli_add(
        root,
        f"{marker} deploy recurrence",
        f"another {marker} deployment failure happened on friday evening in production",
        env,
        type="event",
        privacy=privacy_b,
        evidence=refs[sessions[1]],
    )
    return ev_a, ev_b


def _run_dream(root: Path, env: dict[str, str], dream_id: str) -> Path:
    """Stage one dream and return its candidate directory."""
    cli(
        "dream",
        "run",
        "-r",
        root,
        "--now",
        "2026-01-04T00:00:00Z",
        "--min-events",
        "2",
        "--dream-id",
        dream_id,
        "--tenant",
        "",
        env=env,
    )
    return root / "_candidates" / "dream" / dream_id


def _frontmatter(path: Path) -> dict[str, Any]:
    """Parse the YAML frontmatter of a staged candidate file."""
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} has no YAML frontmatter"
    end = text.index("\n---", 4)
    return yaml.safe_load(text[4:end]) or {}


def _dream_candidates(outdir: Path) -> list[dict[str, Any]]:
    """Every candidate dict staged by a dream (one file per concept)."""
    found: list[dict[str, Any]] = []
    for path in sorted(outdir.glob("*.md")):
        doc = _frontmatter(path)
        found.extend(doc.get("candidates", []) or [])
    return found


def _new_memories(candidates: list[dict[str, Any]], mtype: str) -> list[dict[str, Any]]:
    """``changes.new_memory`` of every candidate of the given ``type``."""
    out: list[dict[str, Any]] = []
    for cand in candidates:
        new_memory = (cand.get("changes") or {}).get("new_memory")
        if isinstance(new_memory, dict) and new_memory.get("type") == mtype:
            out.append(new_memory)
    return out


# ---------------------------------------------------------------------------
# Scenario 1: a lesson distilled from private events inherits local-private
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
@pytest.mark.xfail(strict=True, reason=_GAP_G2)
def test_private_events_distilled_lesson_inherits_local_private(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 私有事件提炼出的 lesson 继承 local-private
    """
    root, env = _vault(tmp_path)
    marker = mk("r3b")
    _two_events(root, env, tmp_path, marker, "local-private", "local-private")
    outdir = _run_dream(root, env, f"r3b-s1-{marker}")

    lessons = _new_memories(_dream_candidates(outdir), "lesson")
    assert lessons, f"no distill lesson candidate staged under {outdir}"

    # Positive control: without a clearance the vault does hold the events.
    open_doc = cli_search(root, marker, env)
    assert len(hits_for(open_doc)) >= 2 and results_mention(open_doc, marker), (
        f"positive control failed: marker {marker!r} not visible without clearance; "
        f"vault search returned {json.dumps(open_doc.get('results', []), ensure_ascii=False)[:500]}"
    )

    # The private events must stay hidden under clearance public,shared.
    cleared_env = dict(env)
    cleared_env["MEMFW_MCP_CLEARANCE"] = "public,shared"
    cleared_doc = cli_search(root, marker, cleared_env)
    assert not results_mention(cleared_doc, marker), (
        f"private event marker {marker!r} leaked through clearance public,shared: "
        f"{json.dumps(cleared_doc.get('results', []), ensure_ascii=False)[:500]}"
    )

    # G2: every derived lesson must inherit the strictest source privacy.
    assert lessons and all(lesson.get("privacy") == "local-private" for lesson in lessons), (
        f"distilled lesson(s) do not inherit local-private source privacy: "
        f"{json.dumps(lessons, ensure_ascii=False)[:800]}"
    )


# ---------------------------------------------------------------------------
# Scenario 2: mixed public + private sources take the strictest privacy
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
@pytest.mark.xfail(strict=True, reason=_GAP_G2)
def test_mixed_sources_distilled_lesson_takes_strictest(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 混合来源（public + local-private）的 lesson 取最严 local-private
    """
    root, env = _vault(tmp_path)
    marker = mk("r3b")
    _two_events(root, env, tmp_path, marker, "public", "local-private")
    outdir = _run_dream(root, env, f"r3b-s2-{marker}")

    lessons = _new_memories(_dream_candidates(outdir), "lesson")
    assert lessons, f"no distill lesson candidate staged under {outdir}"
    assert all(lesson.get("privacy") == "local-private" for lesson in lessons), (
        f"mixed-source lesson(s) do not take the strictest privacy: "
        f"{json.dumps(lessons, ensure_ascii=False)[:800]}"
    )


# ---------------------------------------------------------------------------
# Scenario 3: a skill draft inherits the sessions' local-private privacy
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
@pytest.mark.xfail(strict=True, reason=_GAP_G2)
def test_skill_draft_inherits_local_private(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: skill 草稿继承来源隐私 local-private
    """
    root, env = _vault(tmp_path)
    src = tmp_path / "transcripts"
    src.mkdir(exist_ok=True)
    for day, session in ((1, "r3b-p-a"), (2, "r3b-p-b"), (3, "r3b-p-c")):
        write_procedure_session(src, session, day, "run the test suite for the widget module")
    history_index(root, env, src)
    cli(
        "dream",
        "skills",
        "-r",
        root,
        "--now",
        "2026-01-04T00:00:00Z",
        "--min-sessions",
        "2",
        "--boilerplate-min-sessions",
        "0",
        env=env,
    )

    skill_dirs = sorted(
        p
        for p in (root / "_candidates" / "skills").glob("*")
        if (p / "SKILL.md").exists() and (p / "candidate.json").exists()
    )
    assert skill_dirs, "no skill candidate staged under _candidates/skills/"

    frontmatter_privacy = _frontmatter(skill_dirs[0] / "SKILL.md").get("privacy")
    assert frontmatter_privacy == "local-private", (
        "skill draft (SKILL.md) does not inherit local-private source privacy: "
        f"SKILL.md frontmatter privacy={frontmatter_privacy!r}"
    )


# ---------------------------------------------------------------------------
# Scenario 4: an open question inherits the stricter of the two sources
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
def test_open_question_inherits_stricter_privacy(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 开放问题继承较严一方（public + local-private 冲突对）

    Baseline measured on 3c168d4: the pair is skipped as private
    (``report.open_questions.skipped_private == 1``) and no open-question
    candidate is staged at all, so this test stays red on baseline.  The spec
    does not list this scenario as a known gap (it expects the candidate to
    exist with the stricter privacy); the mismatch between spec and measured
    baseline is reported to the planner, not papered over with xfail.
    """
    root, env = _vault(tmp_path)
    public_mem = cli_add(root, "parrot color", "the parrot color is blue", env, privacy="public")
    private_mem = cli_add(
        root, "parrot color again", "the parrot color is green", env, privacy="local-private"
    )
    for mid in (public_mem, private_mem):
        path = root / "memories" / f"{mid}.md"
        text = path.read_text(encoding="utf-8")
        assert "anchor: null" in text, f"expected 'anchor: null' in {path}"
        path.write_text(
            text.replace("anchor: null", "anchor: null\nabout: parrot-oid", 1), encoding="utf-8"
        )
    rebuild(root, env)

    outdir = _run_dream(root, env, f"r3b-s4-{mk('r3b')}")
    report = json.loads((outdir / "report.json").read_text(encoding="utf-8"))
    open_questions = report.get("open_questions")
    assert open_questions is not None and open_questions.get("conflicts", 0) >= 1, (
        f"fixture failed to produce a conflicting pair; report.open_questions={open_questions!r}"
    )

    questions = _new_memories(_dream_candidates(outdir), "open-question")
    assert questions, (
        "no open-question candidate staged: baseline skips the pair as private "
        f"(report.open_questions={open_questions!r}); the spec expects the open "
        "question to inherit the stricter privacy instead"
    )
    assert questions[0].get("privacy") == "local-private"
