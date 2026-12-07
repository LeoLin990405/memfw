"""Unit tests for derived-artifact privacy inheritance (G2)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.dream.distill import distill
from memfw.dream.skills.distill import Procedure, VerifiedStep
from memfw.dream.skills.draft import Draft, render_skill
from memfw.experience.candidate import render_candidate
from memfw.experience.cli import _lineage_privacy
from memfw.experience.model import DraftDocument, ExperienceDraftInput, build_draft
from memfw.handoff.lineage import annotate_pack
from memfw.handoff.pack import trim_bytes
from memfw.handoff.schema import TURN_BYTES

NOW = datetime(2026, 6, 1, tzinfo=UTC)
CONCEPT = "concept:fixture:uploader"


def _event(memory_id: str, **fields: object) -> MemoryDocument:
    stamp = NOW - timedelta(days=10)
    values: dict[str, object] = {
        "id": memory_id,
        "title": f"Uploader timeout {memory_id}",
        "body": f"The uploader timed out and the retry backoff was missing ({memory_id}).",
        "type": "incident",
        "about": [CONCEPT],
        "created_at": stamp,
        "updated_at": stamp,
        "evidence": [f"logs:{memory_id}aaaa@10"],
    }
    values.update(fields)
    return MemoryDocument(**values)


def _lesson(docs: list[MemoryDocument], *, inherit: bool) -> dict[str, object]:
    candidates, _stats = distill(docs, inherit_privacy=inherit)
    assert len(candidates) == 1
    memory = candidates[0].changes["new_memory"]
    assert isinstance(memory, dict)
    return memory


def test_lesson_omits_privacy_when_inheritance_is_off() -> None:
    docs = [
        _event("e1", privacy="local-private"),
        _event("e2", privacy="local-private", created_at=NOW - timedelta(days=3)),
    ]
    assert "privacy" not in _lesson(docs, inherit=False)


def test_lesson_private_sources_stay_private() -> None:
    docs = [
        _event("e1", privacy="local-private"),
        _event("e2", privacy="public", created_at=NOW - timedelta(days=3)),
    ]
    assert _lesson(docs, inherit=True)["privacy"] == "local-private"


def test_lesson_public_sources_stay_public() -> None:
    docs = [
        _event("e1", privacy="public"),
        _event("e2", privacy="public", created_at=NOW - timedelta(days=3)),
    ]
    assert _lesson(docs, inherit=True)["privacy"] == "public"


def test_lesson_missing_privacy_fails_closed() -> None:
    docs = [
        _event("e1"),
        _event("e2", created_at=NOW - timedelta(days=3)),
    ]
    assert _lesson(docs, inherit=True)["privacy"] == "local-private"


def _procedure() -> tuple[Draft, Procedure]:
    step = VerifiedStep(
        key="s1",
        signature="cmd:echo",
        sessions=2,
        refs=["logs:s1"],
        position=0.0,
        session_ids=["fixture:s1"],
    )
    procedure = Procedure(
        episodes=[],
        steps=[step],
        dropped=[],
        keywords=["echo"],
        sessions=[{"source": "fixture", "session_id": "s1"}],
        agents={"fixture": 1},
        independent=2,
        days=["2026-06-01"],
        outcomes={"success": 2},
    )
    draft = Draft(
        name="echo-token",
        description="Echo a synthetic token",
        when_to_use="When a synthetic check needs an echo",
        steps=[{"text": "Echo the token", "evidence": ["s1"]}],
    )
    return draft, procedure


def test_skill_frontmatter_gains_privacy_only_when_asked() -> None:
    draft, procedure = _procedure()
    plain = render_skill("skill-1", draft, procedure, 0.5)
    marked = render_skill("skill-1", draft, procedure, 0.5, privacy="local-private")
    assert "privacy:" not in plain.split("---", 2)[1]
    assert "privacy: local-private" in marked.split("---", 2)[1]


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def _switch(repository: Repository, enabled: bool) -> None:
    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": enabled}
    repository.configure(config)


def _review() -> dict[str, object]:
    return {"reviewer": "synthetic-reviewer", "verdict": "accepted"}


def test_experience_inherits_the_strictest_evidence_memory(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add(
        "Public source",
        "public body for the experience source",
        memory_id="pub1",
        privacy="public",
    )
    repository.add(
        "Private source",
        "private body for the experience source",
        memory_id="priv1",
        privacy="local-private",
    )
    assert _lineage_privacy(repository.root, ["mem:pub1", "priv1"]) == "public"
    assert _lineage_privacy(repository.root, ["pub1"]) == "local-private"
    assert _lineage_privacy(repository.root, ["mem:pub1"]) == "public"
    assert _lineage_privacy(repository.root, ["mem:pub1", "mem:priv1"]) == "local-private"
    assert _lineage_privacy(repository.root, ["missing-id"]) == "local-private"
    draft = build_draft(
        ExperienceDraftInput.model_validate(
            {
                "task": "synthetic task",
                "conditions": ["a synthetic vault"],
                "actions": ["record the outcome"],
                "evidence": ["mem:priv1"],
                "review": _review(),
            }
        ),
        privacy="local-private",
    )
    assert draft.payload["privacy"] == "local-private"
    bare = build_draft(
        ExperienceDraftInput.model_validate(
            {
                "task": "synthetic task",
                "conditions": ["a synthetic vault"],
                "actions": ["record the outcome"],
                "evidence": ["mem:priv1"],
                "review": _review(),
            }
        )
    )
    assert "privacy" not in bare.payload
    _switch(repository, False)
    assert _lineage_privacy(repository.root, ["priv1"]) is None


def _front(draft: DraftDocument) -> dict[str, object]:
    text = render_candidate(draft, created_at="2026-06-01T00:00:00+00:00")
    loaded = yaml.safe_load(text.split("---", 2)[1])
    assert isinstance(loaded, dict)
    return loaded


def test_experience_apply_puts_privacy_on_the_candidate_frontmatter(tmp_path: Path) -> None:
    """``--apply`` observes privacy at the candidate frontmatter top level.

    The dry-run payload stays the ``document`` object: privacy sits beside
    ``title`` and ``tags``. The switch off adds no key.
    """

    repository = _vault(tmp_path)
    repository.add(
        "Private source",
        "private body for the experience source",
        memory_id="priv1",
        privacy="local-private",
    )
    repository.add(
        "Public source",
        "public body for the experience source",
        memory_id="pub1",
        privacy="public",
    )
    base = {
        "task": "synthetic task",
        "conditions": ["a synthetic vault"],
        "actions": ["record the outcome"],
        "review": _review(),
    }
    private = build_draft(
        ExperienceDraftInput.model_validate({**base, "evidence": ["mem:priv1"]}),
        privacy=_lineage_privacy(repository.root, ["mem:priv1"]),
    )
    private_front = _front(private)
    assert private_front["privacy"] == "local-private"
    assert private.payload["privacy"] == "local-private"
    assert "title" in private.payload and "tags" in private.payload

    public = build_draft(
        ExperienceDraftInput.model_validate({**base, "evidence": ["mem:pub1"]}),
        privacy=_lineage_privacy(repository.root, ["mem:pub1"]),
    )
    assert _front(public)["privacy"] == "public"

    untraced = build_draft(
        ExperienceDraftInput.model_validate({**base, "evidence": ["not a memory"]}),
        privacy=_lineage_privacy(repository.root, ["plain sentence"]),
    )
    assert _front(untraced)["privacy"] == "local-private"

    _switch(repository, False)
    closed = build_draft(
        ExperienceDraftInput.model_validate({**base, "evidence": ["mem:priv1"]}),
        privacy=_lineage_privacy(repository.root, ["mem:priv1"]),
    )
    assert "privacy" not in _front(closed)
    assert "privacy" not in closed.payload


def test_handoff_remote_clearance_drops_private_bodies(tmp_path: Path, monkeypatch) -> None:
    repository = _vault(tmp_path)
    repository.add("Public note", "public handoff body AAAA", memory_id="pub1", privacy="public")
    private = repository.add(
        "Private note",
        "private handoff body BBBB that must not leak",
        memory_id="priv1",
        privacy="local-private",
    )
    pack = {
        "notice": "synthetic",
        "system": {
            "goal": "continue mem:pub1 and mem:priv1",
            "recent_turns": [{"role": "assistant", "text": private.body}],
        },
        "max_bytes": 65536,
    }
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    remote = annotate_pack(copy.deepcopy(pack), repository.root)
    assert remote["privacy"] == "public"
    assert [item["id"] for item in remote["memories"]] == ["pub1"]
    rendered = json.dumps(remote)
    assert "public handoff body AAAA" in rendered
    assert private.body not in rendered
    assert "[withheld]" in rendered

    monkeypatch.delenv("MEMFW_MCP_CLEARANCE")
    local = annotate_pack(copy.deepcopy(pack), repository.root)
    assert local["privacy"] == "local-private"
    assert {item["id"] for item in local["memories"]} == {"pub1", "priv1"}

    _switch(repository, False)
    closed = annotate_pack(copy.deepcopy(pack), repository.root)
    assert "privacy" not in closed
    assert "memories" not in closed
    assert private.body in json.dumps(closed)


def test_handoff_remote_clearance_masks_a_trimmed_private_body(tmp_path: Path, monkeypatch) -> None:
    repository = _vault(tmp_path)
    body = ("P" * 3000) + " private-tail-marker-8841"
    repository.add("Public note", "public handoff body AAAA", memory_id="pub1", privacy="public")
    repository.add("Private note", body, memory_id="priv1", privacy="local-private")
    trimmed = trim_bytes(body, TURN_BYTES)
    assert trimmed != body and trimmed.endswith("…")
    pack = {
        "notice": "synthetic",
        "system": {
            "goal": "continue mem:pub1 and mem:priv1",
            "recent_turns": [{"role": "assistant", "text": trimmed}],
        },
        "max_bytes": 65536,
    }
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    remote = annotate_pack(copy.deepcopy(pack), repository.root)
    rendered = json.dumps(remote)
    assert remote["privacy"] == "public"
    assert "private-tail-marker-8841" not in rendered
    assert trimmed not in rendered
    assert "P" * 80 not in rendered
    assert "[withheld]" in rendered


def test_handoff_masks_the_longer_withheld_body_first(tmp_path: Path, monkeypatch) -> None:
    repository = _vault(tmp_path)
    short = "abcdefghij"
    longer = short + "KLMNOPQR"
    repository.add("Public note", "public handoff body AAAA", memory_id="pub1", privacy="public")
    repository.add("Short", short, memory_id="short1", privacy="local-private")
    repository.add("Long", longer, memory_id="long1", privacy="local-private")
    pack = {
        "notice": "synthetic",
        "system": {
            "goal": "mem:pub1 mem:short1 mem:long1",
            "recent_turns": [{"role": "assistant", "text": longer}],
        },
        "max_bytes": 65536,
    }
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    remote = annotate_pack(pack, repository.root)
    rendered = json.dumps(remote)
    assert "KLMNOPQR" not in rendered
    assert short not in rendered
    assert remote["privacy"] == "public"


def test_handoff_scrubs_a_private_quote_inside_an_admitted_memory(
    tmp_path: Path, monkeypatch
) -> None:
    repository = _vault(tmp_path)
    private_body = "secret-body-marker-zz"
    public_body = "see " + private_body + " in the public note"
    repository.add("Public note", public_body, memory_id="pub1", privacy="public")
    repository.add("Private note", private_body, memory_id="priv1", privacy="local-private")
    pack = {
        "notice": "synthetic",
        "system": {"goal": "mem:pub1 mem:priv1", "recent_turns": []},
        "max_bytes": 65536,
    }
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    remote = annotate_pack(pack, repository.root)
    rendered = json.dumps(remote)
    assert private_body not in rendered
    assert "[withheld]" in rendered
    assert remote["privacy"] == "public"
    assert [item["id"] for item in remote["memories"]] == ["pub1"]


def test_handoff_short_withheld_body_marks_the_pack_private(
    tmp_path: Path, monkeypatch
) -> None:
    repository = _vault(tmp_path)
    repository.add("Public note", "public handoff body AAAA", memory_id="pub1", privacy="public")
    repository.add("Tiny", "secret", memory_id="tiny1", privacy="local-private")
    pack = {
        "notice": "synthetic",
        "system": {"goal": "mem:pub1 mem:tiny1", "recent_turns": [{"text": "secret"}]},
        "max_bytes": 65536,
    }
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    remote = annotate_pack(pack, repository.root)
    assert remote["privacy"] == "local-private"
    assert [item["id"] for item in remote["memories"]] == ["pub1"]


def test_handoff_keeps_local_private_when_a_short_body_breaks_the_cap(
    tmp_path: Path, monkeypatch
) -> None:
    repository = _vault(tmp_path)
    repository.add("Public note", "public handoff body AAAA", memory_id="pub1", privacy="public")
    repository.add("Tiny", "secret", memory_id="tiny1", privacy="local-private")
    pack = {
        "notice": "synthetic",
        "system": {"goal": "mem:pub1 mem:tiny1", "recent_turns": [{"text": "secret"}]},
        "max_bytes": 1,
    }
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    remote = annotate_pack(pack, repository.root)
    assert remote["privacy"] == "local-private"
    assert "memories" not in remote
