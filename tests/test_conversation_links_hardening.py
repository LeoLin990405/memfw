"""Hardening tests for conversation-links-v1 safety, privacy, and staging invariants."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from memfw.conversations.links import (
    ConversationLinkCandidate,
    LinkCandidate,
    LinkEvidenceRef,
    extract_conversation_links,
    stage_conversation_links,
)
from memfw.history.sources.base import ConversationRecord


def _record(text: str, *, project: str = "") -> ConversationRecord:
    return ConversationRecord(
        agent="lumen",
        session_id="session-hardening",
        offset=42,
        turn=3,
        role="user",
        text=text,
        timestamp="2026-11-22T01:00:00Z",
        project=project,
    )


def test_project_equals_slug_and_record_project_whitespace_and_case() -> None:
    links = extract_conversation_links(
        _record(
            "Check project=Lumen-Lab and project:Lumen-Lab and project=Extra-Slug.",
            project="  Lumen-Lab  ",
        )
    )
    assert [(item.kind, item.target, item.project) for item in links] == [
        ("relate", "project:Lumen-Lab", "Lumen-Lab"),
        ("relate", "project:Extra-Slug", "Lumen-Lab"),
    ]


def test_has_secret_rejected_across_memory_note_wikilink_and_project() -> None:
    sk_secret = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    gh_secret = "ghp_" + "123456789012345678901234567890123456"
    aws_secret = "AKIA" + "IOSFODNN7EXAMPLE"
    kv_secret = "password=" + "hunter2secretvalue"

    text = (
        f"memory:{sk_secret} "
        f"note:secrets/{gh_secret}.md "
        f"[[notes/{aws_secret}.md]] "
        f"[[notes/{kv_secret}.md]] "
        f"project:{aws_secret} "
        f"project={sk_secret} "
        "memory:safe-mem-01 note:docs/safe.md"
    )
    links = extract_conversation_links(_record(text, project=f"  {aws_secret}  "))
    assert {(item.kind, item.target) for item in links} == {
        ("cite", "memory:safe-mem-01"),
        ("cite", "note:docs/safe.md"),
    }


@pytest.mark.parametrize(
    "bad_text",
    [
        "[[notes/a\x00b.md]]",
        "[[notes/a\rb.md]]",
        "[[notes/a\nb.md]]",
        "[[notes/a\tb.md]]",
        "[[notes\\b.md]]",
        "note:notes/a\x00b.md",
        "note:notes\\b.md",
        "note:notes/a\nb.md",
        "note:notes/a\rb.md",
        "note:notes/a\tb.md",
        "memory:mem\x00id",
        "memory:mem\\id",
        "project:proj\x00id",
        "project=proj\\id",
    ],
)
def test_control_chars_nul_and_backslashes_rejected(bad_text: str) -> None:
    assert extract_conversation_links(_record(bad_text)) == []


@pytest.mark.parametrize(
    "bad_project",
    [
        "proj\x00name",
        "proj\nname",
        "proj\rname",
        "proj\tname",
        "proj\\name",
        "proj/name",
        "../escape",
        "proj..name",
        "/abs/proj",
        "C:\\abs\\proj",
        "https://example.invalid/proj",
    ],
)
def test_unsafe_record_project_values_rejected(bad_project: str) -> None:
    assert extract_conversation_links(_record("hello", project=bad_project)) == []


def test_multiline_transcript_still_extracts_valid_tokens_bounded_by_whitespace() -> None:
    links = extract_conversation_links(
        _record("First memory:mem-01\nSecond note:docs/a.md\tThird project=lumen-lab\r\nDone")
    )
    assert {(item.kind, item.target) for item in links} == {
        ("cite", "memory:mem-01"),
        ("cite", "note:docs/a.md"),
        ("relate", "project:lumen-lab"),
    }


@pytest.mark.parametrize(
    "unsafe_text",
    [
        "memory:/etc/passwd",
        "memory:~/secret",
        "memory:C:\\secret",
        "memory:C:/secret",
        "memory:../secret",
        "memory:a/../secret",
        "memory:a..b",
        "memory:http://example.invalid/x",
        "memory:https://example.invalid/x",
        "note:/etc/passwd.md",
        "note:~/secret.md",
        "note:C:/Users/secret.md",
        "note:C:\\Users\\secret.md",
        "note:d:relative.md",
        "note:../secret.md",
        "note:sub/../secret.md",
        "note:http://example.invalid/a.md",
        "note:https://example.invalid/a.md",
        "note:file:///etc/passwd.md",
        "note:obsidian://vault/a.md",
        "note:mailto:a@b.md",
        "[[/etc/passwd.md]]",
        "[[~/secret.md]]",
        "[[C:/Users/secret.md]]",
        "[[C:\\Users\\secret.md]]",
        "[[../secret.md]]",
        "[[sub/../secret.md]]",
        "[[http://example.invalid/a.md]]",
        "[[https://example.invalid/a.md]]",
        "[[file:///etc/passwd.md]]",
        "project:/abs",
        "project=C:\\abs",
        "project=../escape",
        "project=bad..slug",
        "project=https://example.invalid/slug",
        "project:bad/slug",
        "project=bad/slug",
    ],
)
def test_absolute_paths_drive_letters_traversal_and_urls_rejected(unsafe_text: str) -> None:
    assert extract_conversation_links(_record(unsafe_text)) == []


def test_deduplication_across_syntax_variants_and_staging(tmp_path: Path) -> None:
    links = extract_conversation_links(
        _record(
            "memory:mem-1 memory:mem-1 note:docs/a.md [[docs/a.md]] "
            "project:lumen-lab project=lumen-lab",
            project="  lumen-lab  ",
        )
    )
    assert [(item.kind, item.target) for item in links] == [
        ("cite", "memory:mem-1"),
        ("cite", "note:docs/a.md"),
        ("relate", "project:lumen-lab"),
    ]
    duplicated = [*links, *links]
    assert stage_conversation_links(
        tmp_path, "dedup-batch", duplicated, created_at="2026-11-22T01:00:00Z"
    )
    report = json.loads(
        (tmp_path / "_candidates" / "dream" / "dedup-batch" / "report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["count"] == 3
    assert report["counts_by_kind"] == {"cite": 2, "relate": 1}


def test_staging_idempotency_and_symlink_nofollow_refusal(tmp_path: Path) -> None:
    links = extract_conversation_links(_record("memory:mem-1 note:docs/a.md", project="lumen-lab"))

    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "_candidates").mkdir()
    os.symlink(outside, tmp_path / "_candidates" / "dream")
    with pytest.raises(ValueError, match="not a plain directory"):
        stage_conversation_links(
            tmp_path, "sym-dream", links, created_at="2026-11-22T01:00:00Z"
        )
    assert list(outside.iterdir()) == []

    vault2 = tmp_path / "vault2"
    vault2.mkdir()
    dream_dir = vault2 / "_candidates" / "dream"
    dream_dir.mkdir(parents=True)
    os.symlink(outside, dream_dir / "sym-batch")
    with pytest.raises(ValueError, match="symlink"):
        stage_conversation_links(
            vault2, "sym-batch", links, created_at="2026-11-22T01:00:00Z"
        )
    assert list(outside.iterdir()) == []

    assert stage_conversation_links(
        vault2, "clean-batch", links, created_at="2026-11-22T01:00:00Z"
    )
    assert not stage_conversation_links(
        vault2, "clean-batch", links, created_at="2026-11-22T01:00:00Z"
    )


@pytest.mark.parametrize("raw_key", ["text", "snippet", "body", "content", "prompt", "Content"])
def test_pre_staging_rejects_any_raw_text_field_in_serialized_payload(
    tmp_path: Path, raw_key: str
) -> None:
    class TamperedLink(ConversationLinkCandidate):
        def to_candidate(self) -> LinkCandidate:
            base = super().to_candidate()
            base.changes[raw_key] = "raw private transcript text"
            return base

    bad = TamperedLink(
        kind="cite",
        target="memory:mem-1",
        app="lumen",
        session_id="s-1",
        offset=1,
        project="lumen-lab",
    )
    with pytest.raises(ValueError, match="forbidden raw-text key"):
        stage_conversation_links(
            tmp_path, "bad-raw-key", [bad], created_at="2026-11-22T01:00:00Z"
        )
    assert not (tmp_path / "_candidates" / "dream" / "bad-raw-key").exists()


@pytest.mark.parametrize(
    "bad_target",
    [
        "note:/etc/passwd.md",
        "note:C:/Users/secret.md",
        "note:C:\\Users\\secret.md",
        "note:../secret.md",
        "note:https://example.invalid/a.md",
        "note:docs/a\nb.md",
        "note:docs/a\tb.md",
        "note:docs/a\rb.md",
        "note:docs/a\x00b.md",
        "memory:/etc/passwd",
        "memory:sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456",
        "memory:a..b",
        "project:../escape",
        "file:///etc/passwd",
    ],
)
def test_pre_staging_rejects_disallowed_target_and_absolute_paths(
    tmp_path: Path, bad_target: str
) -> None:
    bad = ConversationLinkCandidate(
        kind="relate" if bad_target.startswith("project:") else "cite",
        target=bad_target,
        app="lumen",
        session_id="s-1",
        offset=1,
        project="lumen-lab",
    )
    with pytest.raises(ValueError):
        stage_conversation_links(
            tmp_path, "bad-target", [bad], created_at="2026-11-22T01:00:00Z"
        )
    assert not (tmp_path / "_candidates" / "dream" / "bad-target").exists()


def test_pre_staging_rejects_absolute_path_or_secret_in_evidence(tmp_path: Path) -> None:
    class TamperedEvidence(ConversationLinkCandidate):
        def to_candidate(self) -> LinkCandidate:
            base = super().to_candidate()
            base.evidence = [
                LinkEvidenceRef(
                    ref="/Users/private/transcript.jsonl",
                    polarity="support",
                    session_id="s-1",
                )
            ]
            return base

    bad: Any = TamperedEvidence(
        kind="cite",
        target="memory:mem-1",
        app="lumen",
        session_id="s-1",
        offset=1,
        project="lumen-lab",
    )
    with pytest.raises(ValueError):
        stage_conversation_links(
            tmp_path, "bad-evidence", [bad], created_at="2026-11-22T01:00:00Z"
        )
    assert not (tmp_path / "_candidates" / "dream" / "bad-evidence").exists()
