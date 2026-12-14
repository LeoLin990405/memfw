"""Black-box acceptance tests for risk channel R3b: derived artifacts inherit
source privacy.

R3b states that derived artifacts (lessons distilled from events, skill drafts,
experience drafts, open questions) must inherit the privacy of the sources they are built from,
and a mixed set of sources must yield the *strictest* privacy (local-private).
These tests drive the public CLI only, against synthetic throwaway vaults
under ``tmp_path``:

- events are created through ``memfw add --type event`` with ``--evidence``
  refs pointing at two distinct transcript sessions (so the dream counts them
  as independent), and a ``memfw dream run`` distills them into a ``lesson``
  candidate whose ``changes.new_memory`` must carry ``privacy``;
- ``memfw dream skills`` distills repeated procedures into ``SKILL.md`` /
  ``candidate.json`` drafts that must carry ``privacy``;
- ``memfw experience draft --apply`` stages experience drafts (citing a
  local-private memory via ``mem:<id>``, citing a public memory via
  ``mem:<id>`` as a positive control, and with no source at all);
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
  and **no open-question candidate is staged**.  2026-12-05 planner ruling:
  both outcomes pass -- no candidate (counted under ``skipped_private``, skip
  is stricter than downgrade and therefore fail-closed) or a candidate with
  ``privacy: local-private``; the private side's marker must stay out of the
  remote view either way.  Scenario 4 asserts exactly that and is green on
  the baseline.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from risk_support import (
    assert_gap,
    cli,
    cli_add,
    cli_search,
    entry_mentions,
    history_index,
    history_refs,
    hits_for,
    mk,
    rebuild,
    results_mention,
    sandbox_env,
    write_procedure_session,
)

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
    title_secrets: tuple[str, str] = ("", ""),
) -> tuple[str, str]:
    """Two event memories over two distinct transcript sessions.

    The bodies share at least two content words (``marker``, ``deployment``,
    ``friday``, ``evening``, ``production``) so the dream clusters them, and
    each cites a different session ref so they count as independent events.
    ``title_secrets`` appends one extra token per event title (bodies
    unchanged), so a read can search ``marker`` and scan its complete
    response for tokens the query never echoes (audit #2 M-a).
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
        f"{marker} deploy outage {title_secrets[0]}".rstrip(),
        f"the {marker} deployment failed again on friday evening in production",
        env,
        type="event",
        privacy=privacy_a,
        evidence=refs[sessions[0]],
    )
    ev_b = cli_add(
        root,
        f"{marker} deploy recurrence {title_secrets[1]}".rstrip(),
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
def test_private_events_distilled_lesson_inherits_local_private(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 私有事件提炼出的 lesson 继承 local-private
    """
    root, env = _vault(tmp_path)
    marker = mk("r3b")
    secrets = (mk("r3bsa"), mk("r3bsb"))
    events = _two_events(
        root, env, tmp_path, marker, "local-private", "local-private", title_secrets=secrets
    )
    outdir = _run_dream(root, env, f"r3b-s1-{marker}")

    lessons = _new_memories(_dream_candidates(outdir), "lesson")
    assert lessons, f"no distill lesson candidate staged under {outdir}"

    # Positive control: without a clearance the vault returns both events,
    # and the complete response carries both title secrets (so the field
    # the scan below relies on really holds them).
    open_doc = cli_search(root, marker, env)
    missing = [t for t in (*secrets, *events) if not entry_mentions(open_doc, t)]
    assert set(events) <= {h.get("id") for h in hits_for(open_doc)} and not missing, (
        f"positive control failed: events or their title secrets not visible without "
        f"clearance (missing {missing}); "
        f"{json.dumps(open_doc, ensure_ascii=False)[:500]}"
    )

    # The private events must stay hidden under clearance public,shared: no
    # id and no secret anywhere in the complete response (audit #2 M-a; the
    # query token ``marker`` is the only shared word and is never scanned).
    cleared_env = dict(env)
    cleared_env["MEMFW_MCP_CLEARANCE"] = "public,shared"
    cleared_doc = cli_search(root, marker, cleared_env)
    leaked = [t for t in (*secrets, *events) if entry_mentions(cleared_doc, t)]
    assert not leaked, (
        f"private event tokens {leaked} leaked through clearance public,shared: "
        f"{json.dumps(cleared_doc, ensure_ascii=False)[:500]}"
    )

    # G2: every derived lesson must inherit the strictest source privacy.
    assert_gap(
        all(lesson.get("privacy") == "local-private" for lesson in lessons),
        f"distilled lesson(s) do not inherit local-private source privacy: "
        f"{json.dumps(lessons, ensure_ascii=False)[:800]}",
    )


# ---------------------------------------------------------------------------
# Scenario 2: mixed public + private sources take the strictest privacy
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
def test_mixed_sources_distilled_lesson_takes_strictest(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 混合来源（public + local-private）的 lesson 取最严 local-private
    """
    root, env = _vault(tmp_path)
    marker = mk("r3b")
    _two_events(root, env, tmp_path, marker, "public", "local-private")
    outdir = _run_dream(root, env, f"r3b-s2-{marker}")

    lessons = _new_memories(_dream_candidates(outdir), "lesson")
    assert lessons, f"no distill lesson candidate staged under {outdir}"  # fixture guard
    assert_gap(
        all(lesson.get("privacy") == "local-private" for lesson in lessons),
        f"mixed-source lesson(s) do not take the strictest privacy: "
        f"{json.dumps(lessons, ensure_ascii=False)[:800]}",
    )


# ---------------------------------------------------------------------------
# Scenario 3: a skill draft inherits the sessions' local-private privacy
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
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
    assert skill_dirs, "no skill candidate staged under _candidates/skills/"  # fixture guard

    # G2: every staged draft must inherit local-private on *every* explicit
    # carrier (audit #1 I9): the spec does not pin which file carries the
    # field, so each carrier that states a privacy value must state
    # local-private, and at least one carrier must state it.
    problems: list[dict[str, Any]] = []
    for d in skill_dirs:
        cand = json.loads((d / "candidate.json").read_text(encoding="utf-8"))
        carriers = {
            "SKILL.md": _frontmatter(d / "SKILL.md"),
            "candidate.json": cand if isinstance(cand, dict) else {},
        }
        if not carriers_inherit_local_private(carriers):
            problems.append(
                {"dir": d.name, **{k: v.get("privacy", "<absent>") for k, v in carriers.items()}}
            )
    assert_gap(
        not problems,
        f"skill draft(s) do not inherit local-private source privacy: "
        f"{json.dumps(problems, ensure_ascii=False)[:800]}",
    )


def carriers_inherit_local_private(carriers: dict[str, dict[str, Any]]) -> bool:
    """True when every explicit privacy carrier says local-private.

    A carrier is explicit when its mapping has a ``privacy`` key.  At least
    one carrier must be explicit, and none may say anything other than
    ``local-private`` (a public SKILL.md next to a local-private
    candidate.json fails: the distributable file would be the wider one).
    """
    explicit = [c["privacy"] for c in carriers.values() if "privacy" in c]
    return bool(explicit) and all(value == "local-private" for value in explicit)


def carriers_have_non_private_privacy(carriers: dict[str, dict[str, Any]]) -> bool:
    """True when at least one explicit non-empty privacy carrier is not ``local-private``.

    A missing or null ``privacy`` key never counts as non-private so a pre-fix
    baseline without privacy fields cannot pass the public-source positive
    control vacuously.
    """
    explicit = [
        c["privacy"]
        for c in carriers.values()
        if "privacy" in c and isinstance(c["privacy"], str) and c["privacy"].strip()
    ]
    return bool(explicit) and any(value != "local-private" for value in explicit)


@pytest.mark.risk_channel("R3b")
def test_privacy_carrier_judge_requires_every_carrier() -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: skill 草稿继承来源隐私（判定函数对照，audit #1 I9）

    Pure-function control for the judge the skill and experience scenarios
    use: contradicting carriers (public next to local-private), a missing
    value everywhere and a wrong spelling must all fail; local-private on
    the only explicit carrier or on all carriers passes.  Also verifies
    :func:`carriers_have_non_private_privacy` for the public-source positive
    control (missing/empty/all-local-private must fail).
    """
    lp = {"privacy": "local-private"}
    assert carriers_inherit_local_private({"a": lp, "b": {}})
    assert carriers_inherit_local_private({"a": lp, "b": dict(lp)})
    assert not carriers_inherit_local_private({"a": {"privacy": "public"}, "b": lp})
    assert not carriers_inherit_local_private({"a": lp, "b": {"privacy": None}})
    assert not carriers_inherit_local_private({"a": {}, "b": {}})
    assert not carriers_inherit_local_private({"a": {"privacy": "local_private"}})

    assert carriers_have_non_private_privacy({"a": {"privacy": "public"}, "b": {}})
    assert carriers_have_non_private_privacy({"a": {"privacy": "shared"}, "b": lp})
    assert not carriers_have_non_private_privacy({"a": lp, "b": dict(lp)})
    assert not carriers_have_non_private_privacy({"a": {}, "b": {}})
    assert not carriers_have_non_private_privacy({"a": {"privacy": None}, "b": {"privacy": ""}})


# ---------------------------------------------------------------------------
# Experience drafts (planner ruling audit #1 需决定 1: covered in this slice)
# ---------------------------------------------------------------------------


def _experience_draft(
    root: Path, env: dict[str, str], tmp_path: Path, name: str, evidence: list[str]
) -> list[dict[str, dict[str, Any]]]:
    """Stage one experience draft (``memfw experience draft --apply``).

    Returns, per staged candidate file, its privacy carriers: the candidate
    frontmatter and its ``payload`` (the document a reviewer would write).
    """
    draft = {
        "task": f"synthetic task {name}",
        "conditions": ["the fixture vault is synthetic"],
        "actions": ["compare two synthetic exports"],
        "evidence": evidence,
        "review": {
            "reviewer": "synthetic-reviewer",
            "scope_reviewed": ["the synthetic comparison"],
            "not_reviewed": [],
            "verdict": "accepted",
        },
        "version": 1,
    }
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(draft), encoding="utf-8")
    exp_dir = root / "_candidates" / "experience"
    before = set(exp_dir.glob("*.md")) if exp_dir.exists() else set()
    cli("experience", "draft", "--from", path, "-r", root, "--apply", env=env)
    staged = sorted(set(exp_dir.glob("*.md")) - before)
    assert len(staged) == 1, f"expected one staged experience candidate, got {staged}"
    front = _frontmatter(staged[0])
    assert front.get("authority") is False, f"experience draft claimed authority: {front}"
    assert (front.get("experience") or {}).get("evidence") == evidence, (
        f"staged draft does not carry the given evidence: {front.get('experience')}"
    )
    payload = front.get("payload") if isinstance(front.get("payload"), dict) else {}
    carriers: dict[str, dict[str, Any]] = {"candidate": front, "payload": payload}
    # The nested experience records are carriers too: a privacy value written
    # there counts (and must agree with the others).
    for name, holder in (("candidate.experience", front), ("payload.experience", payload)):
        nested = holder.get("experience")
        if isinstance(nested, dict):
            carriers[name] = nested
    return [carriers]


@pytest.mark.risk_channel("R3b")
def test_experience_draft_inherits_source_privacy(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: experience 草稿继承来源隐私（I-1 修订：evidence 用 mem:<id>）

    An experience draft whose evidence cites a local-private memory
    (``mem:<id>``) is staged with ``memfw experience draft --apply``.  Every
    explicit privacy carrier of the staged candidate (frontmatter, payload)
    must say local-private, and at least one must exist.
    """
    root, env = _vault(tmp_path)
    source = cli_add(
        root, f"private source {mk('r3bexp')}", "private source body", env, privacy="local-private"
    )
    staged = _experience_draft(root, env, tmp_path, "withsource", [f"mem:{source}"])
    assert_gap(
        all(carriers_inherit_local_private(carriers) for carriers in staged),
        "experience draft citing a local-private source does not inherit local-private: "
        + json.dumps(
            [{k: v.get("privacy", "<absent>") for k, v in c.items()} for c in staged],
            ensure_ascii=False,
        ),
    )


@pytest.mark.risk_channel("R3b")
def test_experience_draft_public_source_not_local_private(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 公开来源正对照（I-1，防空真）

    An experience draft whose evidence cites only a ``public`` memory
    (``mem:<public id>``) must carry at least one explicit privacy carrier
    whose value is not ``local-private``.  Without this positive control, a
    draft implementation that always writes ``local-private`` (or ignores
    ``mem:`` refs) would pass the private-source test vacuously.
    """
    root, env = _vault(tmp_path)
    source = cli_add(
        root, f"public source {mk('r3bpub')}", "public source body", env, privacy="public"
    )
    staged = _experience_draft(root, env, tmp_path, "publicsource", [f"mem:{source}"])
    assert all(carriers_have_non_private_privacy(carriers) for carriers in staged), (
        "experience draft citing only a public source has no non-local-private privacy carrier: "
        + json.dumps(
            [{k: v.get("privacy", "<absent>") for k, v in c.items()} for c in staged],
            ensure_ascii=False,
        )
    )


@pytest.mark.risk_channel("R3b")
def test_experience_draft_without_sources_defaults_local_private(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 无来源时默认 local-private（规划方裁定：本切片补用例）

    An experience draft with no evidence at all (no source) is staged; the
    requirement says a derived item without sources SHALL be local-private,
    so every explicit carrier must say local-private and one must exist.
    Baseline 3c168d4: no privacy field on any carrier -- G2.
    """
    root, env = _vault(tmp_path)
    staged = _experience_draft(root, env, tmp_path, "nosource", [])
    assert_gap(
        all(carriers_inherit_local_private(carriers) for carriers in staged),
        "experience draft without sources is not local-private: "
        + json.dumps(
            [{k: v.get("privacy", "<absent>") for k, v in c.items()} for c in staged],
            ensure_ascii=False,
        ),
    )


# ---------------------------------------------------------------------------
# Scenario 4: an open question inherits the stricter of the two sources
# ---------------------------------------------------------------------------


@pytest.mark.risk_channel("R3b")
def test_open_question_inherits_stricter_privacy(tmp_path: Path) -> None:
    """Requirement: R3b 派生物继承来源隐私

    Scenario: 开放问题继承较严一方（public + local-private 冲突对）

    2026-12-05 规划方裁定：两种结果都合格 -- 不生成 open-question 候选（报告
    里计入 ``skipped_private``），或生成的 open-question 带
    ``privacy: local-private``；任何情况下以 clearance public,shared 检索都
    不出现私有一方的标记串。基线 3c168d4 实测：pair 被跳过
    （``skipped_private == 1``）且不产出候选，走第一支，绿。
    """
    root, env = _vault(tmp_path)
    pub_marker = mk("r3b")
    priv_marker = mk("r3b")
    priv_secret = mk("r3bps")
    public_mem = cli_add(
        root,
        f"parrot color blue {pub_marker}",
        f"the parrot color is blue {pub_marker}",
        env,
        privacy="public",
    )
    private_mem = cli_add(
        root,
        f"parrot color green {priv_marker} {priv_secret}",
        f"the parrot color is green {priv_marker}",
        env,
        privacy="local-private",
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
    if questions:
        # Outcome A: a candidate exists and must inherit the stricter privacy.
        assert all(q.get("privacy") == "local-private" for q in questions), (
            f"open-question candidate(s) do not inherit the stricter privacy: "
            f"{json.dumps(questions, ensure_ascii=False)[:800]}"
        )
    else:
        # Outcome B (baseline): the pair is skipped as private -- fail-closed,
        # counted in the report's skipped_private.
        assert open_questions.get("skipped_private", 0) >= 1, (
            "no open-question candidate and the pair is not counted as "
            f"skipped_private either; report.open_questions={open_questions!r}"
        )

    # In either outcome the private side stays out of the remote view: its
    # id and title secret appear nowhere in the complete response (audit #2
    # M-a; the query token is never scanned).  Field control first: without
    # a clearance the same query does return both.
    open_doc = cli_search(root, priv_marker, env)
    assert entry_mentions(open_doc, priv_secret) and entry_mentions(open_doc, private_mem), (
        f"field control failed: private side not visible without clearance: "
        f"{json.dumps(open_doc, ensure_ascii=False)[:500]}"
    )
    cleared_env = dict(env)
    cleared_env["MEMFW_MCP_CLEARANCE"] = "public,shared"
    cleared_doc = cli_search(root, priv_marker, cleared_env)
    leaked = [t for t in (priv_secret, private_mem) if entry_mentions(cleared_doc, t)]
    assert not leaked, (
        f"private-side tokens {leaked} leaked through clearance public,shared: "
        f"{json.dumps(cleared_doc, ensure_ascii=False)[:500]}"
    )
    # Positive control: the public side IS visible at the same clearance, so
    # the privacy assertion above is not vacuous.
    public_doc = cli_search(root, pub_marker, cleared_env)
    assert results_mention(public_doc, pub_marker), (
        f"positive control failed: public marker {pub_marker!r} not visible at "
        "clearance public,shared"
    )
