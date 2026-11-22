"""Conversation-links-v1 rule and staging tests (all data synthetic)."""

from __future__ import annotations

import json
from pathlib import Path

from memfw.conversations.links import extract_conversation_links, stage_conversation_links
from memfw.history.sources.base import ConversationRecord


def record(text: str, *, project: str = "lumen-lab") -> ConversationRecord:
    return ConversationRecord(
        agent="lumen",
        session_id="session-synthetic",
        offset=83,
        turn=4,
        role="user",
        text=text,
        timestamp="2026-11-20T08:00:00Z",
        project=project,
    )


def test_extracts_deduped_typed_links_with_positions_not_text() -> None:
    source = (
        "请对照 memory:mem-lumen_01、note:research/lumen.md 和 [[notes/相位 笔记.md]]，"
        "project:lumen-lab；再重复一次 memory:mem-lumen_01"
    )
    links = extract_conversation_links(record(source))
    assert {(link.kind, link.target) for link in links} == {
        ("cite", "memory:mem-lumen_01"),
        ("cite", "note:research/lumen.md"),
        ("cite", "note:notes/相位 笔记.md"),
        ("relate", "project:lumen-lab"),
    }
    assert all(link.session_id == "session-synthetic" and link.offset == 83 for link in links)
    serialized = json.dumps([link.to_candidate().as_dict() for link in links], ensure_ascii=False)
    assert "请对照" not in serialized
    assert "再重复一次" not in serialized
    assert "lumen:session-synthetic@83" in serialized


def test_rejects_absolute_parent_url_and_unsafe_project_targets() -> None:
    links = extract_conversation_links(
        record(
            "memory:../secret note:/private/secret.md [[../secret.md]] "
            "note:https://example.invalid/x.md project:bad/slug",
            project="also/bad",
        )
    )
    assert links == []


def test_staging_is_candidate_only_and_idempotent(tmp_path: Path) -> None:
    links = extract_conversation_links(record("memory:mem-lumen_01 note:research/lumen.md"))
    assert stage_conversation_links(
        tmp_path, "links-synthetic", links, created_at="2026-11-22T00:00:00Z"
    )
    staged = tmp_path / "_candidates" / "dream" / "links-synthetic"
    assert staged.is_dir()
    payload = staged.joinpath("report.json").read_text(encoding="utf-8")
    assert '"authority": false' in payload
    assert '"count": 3' in payload  # two citations and the record's project relation
    concept_files = list(staged.glob("*.md"))
    assert concept_files
    assert "memory:mem-lumen_01" in concept_files[0].read_text(encoding="utf-8")
    assert not stage_conversation_links(
        tmp_path, "links-synthetic", links, created_at="2026-11-22T00:00:00Z"
    )
