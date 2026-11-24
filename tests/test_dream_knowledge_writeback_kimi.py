"""rev36 review: unverifiable dream knowledge use must never publish candidates."""

from __future__ import annotations

import hashlib
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.dream import link_candidates
from memfw.dream.run import DreamOptions, run_dream

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
ENV = "MEMFW_DREAM_KNOWLEDGE_WRITEBACK"
UNAVAILABLE = "knowledge_usage_unavailable"


def _vault(root: Path) -> Repository:
    repository = Repository(root)
    repository.init()
    return repository


def _self_report(ref: str) -> Any:
    """Use the old API when present so this test fails on the vulnerable base."""
    self_report_type = getattr(link_candidates, "KnowledgeUse", None)
    if self_report_type is None:
        return {"question": "Self-reported?", "conclusion": "Self-reported.", "note_refs": (ref,)}
    return self_report_type("Self-reported?", "Self-reported.", (ref,))


def _paths(root: Path, kind: str) -> list[Path]:
    directory = root / "_candidates" / kind
    pattern = "*.md" if kind == "remember" else "*.jsonl"
    return sorted(directory.glob(pattern)) if directory.is_dir() else []


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _assert_refused(repository: Repository, use: Any, before: str) -> None:
    with pytest.raises(link_candidates.KnowledgeWritebackError) as caught:
        link_candidates.write_knowledge_candidates(
            repository, (use,), tenant="tenant-a", now=NOW
        )
    assert str(caught.value) == UNAVAILABLE
    assert not _paths(repository.root, "remember")
    assert not _paths(repository.root, "links")
    assert not list((repository.root / "memories").glob("*.md"))
    assert _tree_hash(repository.root) == before


def test_pure_self_report_cannot_publish_or_consume_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, "1")
    repository = _vault(tmp_path / "vault")
    before = _tree_hash(repository.root)
    _assert_refused(repository, _self_report("kh:notes/self-reported.md"), before)
    # No per-day counter, candidate or link may appear after the refused attempt.
    assert _tree_hash(repository.root) == before


@pytest.mark.parametrize("ref", ["kh:notes/does-not-exist.md", "kh:notes/existing.md"])
def test_missing_and_existing_note_refs_are_both_insufficient_without_usage_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    monkeypatch.setenv(ENV, "1")
    repository = _vault(tmp_path / "vault")
    notes = repository.root / "notes"
    notes.mkdir()
    (notes / "existing.md").write_text("# Synthetic existing note\n", encoding="utf-8")
    before = _tree_hash(repository.root)
    _assert_refused(repository, _self_report(ref), before)


def test_public_self_report_api_and_dream_option_are_removed() -> None:
    assert not hasattr(link_candidates, "KnowledgeUse")
    assert "knowledge_uses" not in {item.name for item in fields(DreamOptions)}


def test_run_dream_ignores_legacy_self_report_and_stages_only_ordinary_dream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, "1")
    repository = _vault(tmp_path / "vault")
    options = DreamOptions(dream_id="dream-review")
    # Simulate an old caller smuggling the removed option through the dataclass
    # instance. run_dream must not consult it or any caller-supplied usage text.
    options.knowledge_uses = (_self_report("kh:notes/does-not-exist.md"),)  # type: ignore[attr-defined]
    result = run_dream(repository.root, now=NOW, options=options)
    assert result.staged == "_candidates/dream/dream-review"
    assert "knowledge_writeback" not in result.report
    assert not _paths(repository.root, "remember")
    assert not _paths(repository.root, "links")
    assert not list((repository.root / "memories").glob("*.md"))


def test_switch_does_not_change_ordinary_dream_without_verified_upstream_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV, raising=False)
    repository = _vault(tmp_path / "vault")
    options = DreamOptions(dream_id="dream-ordinary")
    disabled = run_dream(repository.root, now=NOW, dry_run=True, options=options)
    monkeypatch.setenv(ENV, "1")
    enabled = run_dream(repository.root, now=NOW, dry_run=True, options=options)
    assert enabled.as_dict() == disabled.as_dict()
    assert not (repository.root / "_candidates").exists()
