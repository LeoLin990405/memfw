from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from memfw.core.errors import NotFoundError
from memfw.core.repository import Repository
from memfw.notes import NotesIndex
from memfw.runtime.cards import card_read, search_cards

ALL_PRIVACY = frozenset({"public", "shared", "local-private"})


def repo_at(path: Path) -> Repository:
    sequence = iter(f"event-{index}" for index in range(100))
    return Repository(
        path,
        clock=lambda: datetime(2026, 11, 23, tzinfo=UTC),
        id_factory=lambda: next(sequence),
    )


def concept(
    repository: Repository,
    oid: str,
    *,
    merged_into: str = "",
    privacy: str = "",
    tenant: str | None = None,
    source: str | None = None,
) -> None:
    slug = oid.replace(":", "-")
    path = repository.root / "concepts" / "Concept" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = {
        "oid": oid,
        "class": "Concept",
        "pref_label": oid.rsplit(":", 1)[-1],
        "status": "active",
    }
    if merged_into:
        metadata["merged_into"] = merged_into
    if privacy:
        metadata["privacy"] = privacy
    if tenant is not None:
        metadata["tenant"] = tenant
    if source is not None:
        metadata["source"] = source
    frontmatter = yaml.safe_dump(metadata, sort_keys=False).rstrip()
    path.write_text(f"---\n{frontmatter}\n---\n\nSynthetic concept.\n", encoding="utf-8")


def notes(
    repository: Repository, tmp_path: Path, *, tenant: str = "", privacy: str = "public"
) -> tuple[Path, bytes]:
    root = tmp_path / "notes"
    root.mkdir()
    path = root / "restore guide.md"
    path.write_text(
        f"---\nprivacy: {privacy}\n---\n# Restore Drill\nRun the synthetic restore drill.\n",
        encoding="utf-8",
    )
    db = tmp_path / "notes.sqlite3"
    NotesIndex(db).index(root)
    config_path = repository.root / "vault.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["runtime"] = {
        "recall": {
            "notes": {
                "root": str(root),
                "index": str(db),
                "legacy_privacy": "local-private",
                "tenant": tenant,
            }
        }
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path, path.read_bytes()


def test_mixed_refs_canonicalize_and_card_lane_does_not_return_same_named_memory(
    tmp_path: Path,
) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    repository.add("Evidence", "synthetic evidence", memory_id="evidence", privacy="public")
    repository.add(
        "mixed-card lexical needle",
        "a memory with the same id and lexical text must not enter the card lane",
        memory_id="mixed-card",
        privacy="public",
    )
    note_path, note_before = notes(repository, tmp_path)
    concept(
        repository,
        "concept:restore:new",
        privacy="public",
        tenant="",
        source="manual",
    )
    concept(repository, "concept:restore:old", merged_into="concept:restore:new")

    created = repository.create_knowledge_card(
        "mixed-card",
        "insight",
        "lexical needle from mixed sources",
        ["evidence", "kh:restore%20guide.md#Restore%20Drill", "concept:restore:old"],
    )

    assert created.source_refs == (
        "evidence",
        "kh:restore%20guide.md#Restore%20Drill",
        "concept:restore:old",
    )
    expected = {
        "kind": "card",
        "card_id": "mixed-card",
        "statement": "lexical needle from mixed sources",
        "source_refs": [
            "evidence",
            "kh:restore%20guide.md#Restore%20Drill",
            "concept:restore:new",
        ],
    }
    kwargs = {"tenant": "", "clearance": ALL_PRIVACY, "allowed_sources": ()}
    assert search_cards(repository, "LEXICAL NEEDLE", **kwargs) == [expected]
    assert card_read(repository, "mixed-card", **kwargs) == expected
    assert note_path.read_bytes() == note_before


@pytest.mark.parametrize(
    "source_ref",
    ["kh:missing.md", "kh:restore%20guide.md#Missing%20Heading", "concept:missing"],
)
def test_low_layer_accepts_nonmemory_syntax_and_runtime_drops_missing_targets(
    tmp_path: Path, source_ref: str
) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    note_path, note_before = notes(repository, tmp_path)

    created = repository.create_knowledge_card(
        "unresolved", "insight", "No runtime-visible card", [source_ref]
    )

    assert created.status == "unverified_sources"
    assert (repository.root / "knowledge" / "cards" / "unresolved.md").exists()
    kwargs = {"tenant": "", "clearance": ALL_PRIVACY, "allowed_sources": ()}
    assert search_cards(repository, "No runtime-visible card", **kwargs) == []
    with pytest.raises(NotFoundError):
        card_read(repository, "unresolved", **kwargs)
    assert note_path.read_bytes() == note_before


def test_nonexistent_concept_is_unverified_in_return_markdown_and_validation(
    tmp_path: Path,
) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()

    created = repository.create_knowledge_card(
        "unverified-concept", "insight", "Existence is checked only at runtime", ["concept:absent"]
    )

    assert created.status == "unverified_sources"
    assert repository.get_knowledge_card("unverified-concept").status == "unverified_sources"
    path = repository.root / "knowledge" / "cards" / "unverified-concept.md"
    metadata = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n", 2)[1])
    assert metadata["status"] == "unverified_sources"
    assert repository.validate_knowledge_cards()[0].status == "unverified_sources"


def test_malformed_concept_is_rejected_without_poisoning_catalog(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()

    with pytest.raises(ValueError, match="Invalid knowledge source reference"):
        repository.create_knowledge_card(
            "bad-concept", "insight", "Must not persist", ["concept:a/b"]
        )

    assert not (repository.root / "knowledge" / "cards" / "bad-concept.md").exists()
    from memfw_catalog.builder import CatalogBuilder

    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    assert database.is_file()


def test_overlong_kh_is_rejected_without_poisoning_catalog(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    overlong = "kh:" + "a" * 520 + ".md"

    with pytest.raises(ValueError, match="Invalid knowledge source reference"):
        repository.create_knowledge_card("bad-kh", "insight", "Must not persist", [overlong])

    assert not (repository.root / "knowledge" / "cards" / "bad-kh.md").exists()
    from memfw_catalog.builder import CatalogBuilder

    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    assert database.is_file()


@pytest.mark.parametrize("source_ref", ["kh:../escape.md", "concept:"])
def test_low_layer_rejects_malformed_nonmemory_refs(tmp_path: Path, source_ref: str) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()

    with pytest.raises(ValueError, match="Invalid knowledge source reference"):
        repository.create_knowledge_card("broken", "insight", "No persisted card", [source_ref])

    assert not (repository.root / "knowledge" / "cards" / "broken.md").exists()


def test_validation_and_repoint_treat_only_bare_ids_as_memories(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    repository.add("Old", "old memory", memory_id="old", privacy="public")
    repository.add("Survivor", "new memory", memory_id="survivor", privacy="public")
    note_path, note_before = notes(repository, tmp_path)
    concept(repository, "concept:restore", privacy="public", tenant="", source="manual")
    note_ref = "kh:restore%20guide.md#Restore%20Drill"
    repository.create_knowledge_card(
        "mixed", "pattern", "mixed refs", ["old", note_ref, "concept:restore"]
    )

    assert repository.knowledge_source_counts() == {"old": 1}
    assert repository.repoint_knowledge_sources("old", "survivor") == 1
    repointed = repository.get_knowledge_card("mixed")
    assert repointed.source_refs == ("survivor", note_ref, "concept:restore")
    assert repointed.source_repoint_history == (("old", "survivor"),)

    note_path.write_text(
        "---\nprivacy: public\n---\n# Changed\nSynthetic edit.\n", encoding="utf-8"
    )
    (repository.root / "concepts" / "Concept" / "concept-restore.md").unlink()
    validated = repository.validate_knowledge_cards()
    assert validated[0].missing_source_refs == ()
    assert repository.knowledge_source_counts() == {"survivor": 1}
    assert note_path.read_bytes() != note_before
    kwargs = {"tenant": "", "clearance": ALL_PRIVACY, "allowed_sources": ()}
    assert search_cards(repository, "mixed refs", **kwargs) == []
    with pytest.raises(NotFoundError):
        card_read(repository, "mixed", **kwargs)


def test_card_visibility_requires_every_source_and_matching_scope(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    memories = [
        ("open", "tenant-a", "manual", "public"),
        ("private", "tenant-a", "manual", "local-private"),
        ("other-tenant", "tenant-b", "manual", "public"),
        ("other-source", "tenant-a", "import", "public"),
    ]
    for memory_id, tenant, source, privacy in memories:
        repository.add(
            memory_id,
            "scope needle",
            memory_id=memory_id,
            tenant=tenant,
            source=source,
            privacy=privacy,
        )
    for memory_id, *_ in memories:
        repository.create_knowledge_card(memory_id, "insight", "scope needle", [memory_id])
    concept(repository, "concept:unknown-privacy", privacy="not-a-level")
    repository.create_knowledge_card(
        "unknown-privacy", "insight", "scope needle", ["concept:unknown-privacy"]
    )
    note_path, _note_before = notes(repository, tmp_path, tenant="tenant-b")
    repository.create_knowledge_card(
        "note-tenant", "insight", "scope needle", ["kh:restore%20guide.md"]
    )

    kwargs = {
        "tenant": "tenant-a",
        "clearance": frozenset({"public"}),
        "allowed_sources": ("manual",),
    }
    assert [row["card_id"] for row in search_cards(repository, "scope needle", **kwargs)] == [
        "open"
    ]
    for card_id in ("private", "other-tenant", "other-source", "unknown-privacy", "note-tenant"):
        with pytest.raises(NotFoundError):
            card_read(repository, card_id, **kwargs)


def test_unscoped_concept_does_not_expose_secret_card(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    concept(repository, "concept:unscoped")
    created = repository.create_knowledge_card(
        "secret-card", "insight", "secret statement from an unscoped concept", ["concept:unscoped"]
    )
    # Low-layer persistence is syntax-only; runtime still checks existence/scope.
    assert created.status == "unverified_sources"
    kwargs = {
        "tenant": "tenant-a",
        "clearance": frozenset({"public"}),
        "allowed_sources": ("manual",),
    }

    assert search_cards(repository, "secret statement", **kwargs) == []
    with pytest.raises(NotFoundError):
        card_read(repository, "secret-card", **kwargs)


def test_one_unscoped_source_drops_the_whole_mixed_card(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    repository.add(
        "Visible evidence",
        "synthetic evidence",
        memory_id="visible-evidence",
        tenant="tenant-a",
        source="manual",
        privacy="public",
    )
    concept(repository, "concept:unscoped")
    repository.create_knowledge_card(
        "mixed-secret",
        "insight",
        "secret statement from mixed sources",
        ["visible-evidence", "concept:unscoped"],
    )
    kwargs = {
        "tenant": "tenant-a",
        "clearance": frozenset({"public"}),
        "allowed_sources": ("manual",),
    }

    assert search_cards(repository, "secret statement", **kwargs) == []
    with pytest.raises(NotFoundError):
        card_read(repository, "mixed-secret", **kwargs)


def test_search_is_stable_bounded_and_read_does_not_emit_memory_access(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    repository.add("Evidence", "evidence", memory_id="evidence", privacy="public")
    for card_id in ("card-c", "card-a", "card-b"):
        repository.create_knowledge_card(card_id, "insight", "stable needle", ["evidence"])
    events_before = (repository.root / "events.jsonl").read_bytes()
    kwargs = {"tenant": "", "clearance": ALL_PRIVACY, "allowed_sources": ()}

    first = search_cards(repository, "stable needle", limit=2, **kwargs)
    second = search_cards(repository, "stable needle", limit=2, **kwargs)

    assert first == second
    assert [row["card_id"] for row in first] == ["card-a", "card-b"]
    assert all(row["kind"] == "card" for row in first)
    assert search_cards(repository, "stable needle", limit=0, **kwargs) == []
    assert (repository.root / "events.jsonl").read_bytes() == events_before


def test_default_legacy_memory_refs_need_no_notes_or_ontology_config(tmp_path: Path) -> None:
    repository = repo_at(tmp_path / "vault")
    repository.init()
    repository.add("Legacy", "legacy source", memory_id="legacy")
    created = repository.create_knowledge_card(
        "legacy-card", "methodology", "legacy default", ["legacy"]
    )

    assert created.source_refs == ("legacy",)
    assert repository.validate_knowledge_cards()[0].missing_source_refs == ()
    assert repository.knowledge_source_counts() == {"legacy": 1}
    kwargs = {"tenant": "", "clearance": ALL_PRIVACY, "allowed_sources": ()}
    assert card_read(repository, "legacy-card", **kwargs)["source_refs"] == ["legacy"]
