"""rev35 FTS5 and hybrid opt-in admission tests; synthetic documents only."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.core.models import MemoryDocument
from memfw.index.readonly import visible_related
from memfw.memory_hybrid import MemoryHybridRetriever


def _document(**changes: object) -> MemoryDocument:
    values: dict[str, object] = {
        "id": "synthetic-1",
        "title": "Synthetic",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
        "body": "synthetic body",
        "tenant": "tenant-a",
        "privacy": "public",
        "status": "confirmed",
    }
    values.update(changes)
    return MemoryDocument.model_validate(values)


def test_hybrid_switch_matches_old_visibility_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = [
        _document(),
        _document(valid_to=datetime(2026, 2, 1, tzinfo=UTC)),
        _document(superseded_by="synthetic-2"),
        _document(valid_from=datetime(2026, 3, 1, tzinfo=UTC)),
        _document(privacy="sensitive"),
    ]
    for document in cases:
        for as_of in (None, datetime(2026, 2, 1, tzinfo=UTC)):
            expected = MemoryHybridRetriever._visible(
                document, include_history=False, as_of=as_of
            )
            monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
            actual = MemoryHybridRetriever._visible(
                document, include_history=False, as_of=as_of
            )
            assert actual == expected
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_HYBRID", "1")
    assert MemoryHybridRetriever._visible(
        cases[1], include_history=True, as_of=datetime(2026, 2, 1, tzinfo=UTC)
    )


def test_fts_switch_matches_old_related_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "vault"
    (root / "memories").mkdir(parents=True)
    for memory_id, privacy in (
        ("public-doc", "public"),
        ("private-doc", "local-private"),
        ("bad-doc", "unknown"),
    ):
        (root / "memories" / f"{memory_id}.md").write_text(
            "---\n"
            f"id: {memory_id}\n"
            "title: Synthetic\n"
            "tenant: tenant-a\n"
            f"privacy: {privacy}\n"
            "status: confirmed\n"
            "---\n\nbody\n",
            encoding="utf-8",
        )
    expected = visible_related(
        root,
        ["public-doc", "private-doc", "bad-doc", "missing-doc"],
        tenant="tenant-a",
        clearance=frozenset({"public"}),
        legacy_privacy="local-private",
    )
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    actual = visible_related(
        root,
        ["public-doc", "private-doc", "bad-doc", "missing-doc"],
        tenant="tenant-a",
        clearance=frozenset({"public"}),
        legacy_privacy="local-private",
    )
    assert actual == expected
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    allowed = visible_related(
        root,
        ["private-doc"],
        tenant="tenant-a",
        clearance=frozenset({"local-private"}),
        legacy_privacy="local-private",
    )
    assert allowed == ["private-doc"]
    rejected = visible_related(
        root,
        ["bad-doc"],
        tenant="tenant-a",
        clearance=frozenset({"unknown", "none"}),
        legacy_privacy="local-private",
    )
    assert rejected == []
