"""Slice A round 6 regressions for I7, I12, M2, M3, and M4."""

from __future__ import annotations

from pathlib import Path

import yaml

from memfw.core.repository import Repository
from memfw.dream.model import Candidate
from memfw.dream.skills.distill import Procedure, VerifiedStep
from memfw.dream.skills.private import PrivateTerms
from memfw.dream.skills.run import SkillOptions, build
from memfw.dream.stage import _mark_tombstoned_candidates, stage
from memfw.experience.candidate import stage_candidate
from memfw.experience.cli import _lineage_privacy
from memfw.experience.model import ExperienceDraftInput, build_draft
from memfw.meta.wiring import MetaWriteGateHook
from memfw.meta.write_gate import QuotaConfig, SourceContext, WriteGate
from memfw.runtime.memories import stage_remember


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _hook(root: Path) -> MetaWriteGateHook:
    return MetaWriteGateHook(
        root,
        mode="enforce",
        context=SourceContext(source_app="claude", source_session="sliceA-r6", test_mode=True),
        gate=WriteGate(quota=QuotaConfig(session_limit=0)),
    )


def _frontmatter(path: Path) -> dict[object, object]:
    text = path.read_text(encoding="utf-8")
    header = text.split("---\n", 2)[1]
    loaded = yaml.safe_load(header)
    assert isinstance(loaded, dict)
    return loaded


def _review() -> dict[str, object]:
    return {"reviewer": "synthetic-reviewer", "verdict": "accepted"}


def _draft(root: Path, evidence: list[str]) -> object:
    return build_draft(
        ExperienceDraftInput.model_validate(
            {
                "task": "synthetic task",
                "conditions": ["a synthetic vault"],
                "actions": ["record the outcome"],
                "evidence": evidence,
                "review": _review(),
            }
        ),
        privacy=_lineage_privacy(root, evidence),
    )


def test_i7_bare_id_is_not_a_source(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add("Public source", "public body", memory_id="pub1", privacy="public")
    repository.add("Private source", "private body", memory_id="priv1", privacy="local-private")
    root = repository.root
    assert _lineage_privacy(root, ["pub1"]) == "local-private"
    assert _lineage_privacy(root, ["mem:pub1"]) == "public"
    assert _lineage_privacy(root, ["mem:pub1", "mem:priv1"]) == "local-private"


def test_m2_fixed_privacy_survives_a_colliding_lexicon() -> None:
    step = VerifiedStep(
        key="s1", signature="cmd:pytest", sessions=2, refs=["r1"], position=0.0
    )
    procedure = Procedure(
        episodes=[],
        steps=[step],
        dropped=[],
        keywords=["release"],
        sessions=[{"source": "claude", "session_id": "s1"}],
        agents={"claude": 1},
        independent=2,
        days=["2026-01-01"],
        outcomes={"success": 1},
    )
    candidate = build(
        procedure,
        SkillOptions(),
        None,
        "2026-03-01T00:00:00Z",
        PrivateTerms(["privacy", "local"]),
        inherit_privacy=True,
    )
    assert candidate is not None
    assert "privacy: local-private" in candidate.skill_md
    assert candidate.record["privacy"] == "local-private"


def test_m3_quarantine_keeps_inherited_privacy(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add("Public source", "public body", memory_id="pub1", privacy="public")
    repository.add("Private source", "private body", memory_id="priv1", privacy="local-private")
    public = _draft(repository.root, ["mem:pub1"])
    mixed = _draft(repository.root, ["mem:pub1", "mem:priv1"])
    public_path = repository.root / stage_candidate(
        repository.root, public, write_gate_hook=_hook(repository.root)
    )
    mixed_path = repository.root / stage_candidate(
        repository.root, mixed, write_gate_hook=_hook(repository.root)
    )
    assert _frontmatter(public_path)["privacy"] == "public"
    assert _frontmatter(mixed_path)["privacy"] == "local-private"


def test_i12_enforce_quarantine_carries_tombstoned(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    body = "sliceA-r6 tombstone body marker"
    document = repository.add("Gone", body, privacy="public")
    repository.delete(document.id, actor="human")
    remembered = stage_remember(
        repository.root,
        repository,
        body,
        "Again",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
        privacy="public",
        write_gate_hook=_hook(repository.root),
    )
    remembered_path = repository.root / str(remembered["staged_candidate"])
    assert _frontmatter(remembered_path)["tombstoned"] is True

    lesson = Candidate(
        operation="distill",
        action="distill",
        memory_ids=[],
        reason="a different claim",
        oid="concept-1",
        changes={"new_memory": {"body": body}},
    )
    stage(
        repository.root,
        "dream-r6",
        [lesson],
        {"ok": True},
        created_at="2026-03-01T00:00:00Z",
        write_gate_hook=_hook(repository.root),
    )
    quarantine = list((repository.root / "_candidates" / "quarantine").rglob("*.md"))
    dream_files = [path for path in quarantine if path != remembered_path]
    assert dream_files
    assert any(_frontmatter(path).get("tombstoned") is True for path in dream_files)


def test_m4_lesson_body_marks_the_candidate_in_pairs(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    body = "sliceA-r6 lesson body marker"
    document = repository.add("Gone", body, privacy="public")
    repository.delete(document.id, actor="human")
    hit = Candidate(
        operation="distill",
        action="distill",
        memory_ids=[],
        reason="does not match",
        oid="concept-hit",
        changes={"new_memory": {"body": body}},
    )
    miss = Candidate(
        operation="distill",
        action="distill",
        memory_ids=[],
        reason="does not match",
        oid="concept-miss",
        changes={"new_memory": {"body": "a completely different lesson"}},
    )
    _mark_tombstoned_candidates(repository.root, [hit, miss])
    assert hit.tombstoned is True
    assert miss.tombstoned is False
