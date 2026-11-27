"""rev36 D: metadata-only ontology catalog and read-only about queries."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import yaml
from memfw_catalog.builder import CatalogBuilder, CatalogError
from memfw_catalog.query import CatalogQuery, CatalogQueryError
from memfw_catalog.store import export_bytes, export_catalog
from memfw_catalog_contract import ObjectRecord


def _markdown(path: Path, metadata: dict[str, object], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip()
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")


def _concept(
    root: Path,
    oid: str,
    label: str,
    *,
    alt_labels: list[object] | None = None,
    same_as: list[str] | None = None,
    merged_into: str | None = None,
    status: str = "active",
    body: str = "SYNTHETIC_CONCEPT_BODY",
) -> None:
    _markdown(
        root / "concepts" / "Concept" / f"{oid.rsplit(':', 1)[-1]}.md",
        {
            "oid": oid,
            "class": "Concept",
            "pref_label": label,
            "alt_labels": alt_labels or [],
            "same_as": same_as or [],
            "status": status,
            "merged_into": merged_into,
        },
        body,
    )


def _memory(
    root: Path,
    memory_id: str,
    about: list[str],
    *,
    # Canonical default tenant "" aligns with catalog-store-v1.md §5 L237-241 (070-N47).
    tenant: str = "",
    privacy: str = "public",
) -> None:
    _markdown(
        root / "memories" / f"{memory_id}.md",
        {
            "id": memory_id,
            "title": f"Synthetic {memory_id}",
            "type": "memory",
            "tenant": tenant,
            "source": "manual",
            "privacy": privacy,
            "status": "confirmed",
            "lifecycle": "active",
            "about": about,
        },
        f"SYNTHETIC_MEMORY_BODY_{memory_id}",
    )


def _note(
    root: Path,
    relative: str,
    about: list[str],
    *,
    # Confirmed note-meta sidecars require canonical tenant "";
    # see catalog-store-v1.md §5 L237-241 (070-N47).
    tenant: str = "",
    privacy: str = "shared",
) -> None:
    path = root / "notes" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Synthetic {relative}\n\nSYNTHETIC_NOTE_BODY_{relative}\n", encoding="utf-8")
    digest = hashlib.sha256(relative.encode("utf-8")).hexdigest()
    _markdown(
        root / "note-meta" / f"{digest}.md",
        {"path": relative, "tenant": tenant, "privacy": privacy, "about": about},
        "sidecar body is not exported",
    )


def _catalog(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "vault"
    root.mkdir()
    _concept(
        root,
        "concept:tool:hammer",
        "Hammer",
        alt_labels=["mallet", {"label": "forge-tool", "scope": "project:workshop"}],
        same_as=["pounder"],
    )
    _concept(
        root,
        "concept:tool:old",
        "Old Hammer",
        merged_into="concept:tool:hammer",
    )
    _concept(
        root,
        "concept:tool:wedge",
        "Wedge",
        alt_labels=[{"label": "forge-tool", "scope": "project:smithy"}],
    )
    _concept(root, "concept:tool:parent", "Parent tool")
    _concept(root, "concept:tool:alpha", "Alpha", alt_labels=["shared-label"])
    _concept(root, "concept:tool:beta", "Beta", alt_labels=["shared-label"])
    _concept(root, "concept:tool:candidate", "Candidate", status="candidate")

    _memory(root, "m-hammer", ["concept:tool:old"])
    _memory(root, "m-wedge", ["concept:tool:wedge"])
    _memory(root, "m-parent", ["concept:tool:parent"])
    _memory(root, "m-other-tenant", ["concept:tool:hammer"], tenant="tenant-b")
    _memory(root, "m-candidate", [])
    _markdown(
        root / "knowledge" / "cards" / "card-one.md",
        {"id": "card-one", "source_refs": ["m-parent"]},
        "SYNTHETIC_CARD_BODY",
    )
    _note(root, "hammer.md", ["concept:tool:old"])
    # Canonical tenant "" with empty about keeps two sidecars without polluting hammer queries.
    _note(root, "other.md", [])

    candidates = root / "_candidates" / "links"
    candidates.mkdir(parents=True)
    rows = [
        {
            "relation": "about",
            "src": "mem:m-candidate",
            "dst": "concept:tool:hammer",
            "origin": "candidate",
            "weight": 0.5,
            "evidence": {},
        },
        {
            "relation": "promoted_from",
            "src": "mem:m-hammer",
            "dst": "kh:hammer.md",
            "origin": "candidate",
            "weight": 0.5,
            "evidence": {},
        },
        {
            "relation": "answered_by",
            "src": "mem:m-hammer",
            "dst": "card:card-one",
            "origin": "candidate",
            "weight": 0.5,
            "evidence": {},
        },
        {
            "relation": "explains",
            "src": "mem:m-hammer",
            "dst": "kh:hammer.md",
            "origin": "candidate",
            "weight": 0.5,
            "evidence": {},
        },
        {
            "relation": "resolved_by",
            "src": "mem:m-parent",
            "dst": "mem:m-hammer",
            "origin": "candidate",
            "weight": 0.5,
            "evidence": {},
        },
    ]
    (candidates / "synthetic.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    edges = tmp_path / "edges.sqlite3"
    with sqlite3.connect(edges) as connection:
        connection.execute(
            "CREATE TABLE edges(relation,source,target,source_kind,target_kind,field,"
            "source_tenant,target_tenant,source_privacy,target_privacy,valid_from,valid_to,"
            "epistemic_max)"
        )
        connection.executemany(
            "INSERT INTO edges VALUES(?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'fact')",
            [
                ("about", "card:card-one", "concept:tool:hammer", "card", "concept"),
                (
                    "broader",
                    "concept:tool:hammer",
                    "concept:tool:parent",
                    "concept",
                    "concept",
                ),
            ],
        )
    entities = tmp_path / "entities.sqlite3"
    with sqlite3.connect(entities) as connection:
        connection.execute("CREATE TABLE entities(entity,memory_id)")
        connection.execute("INSERT INTO entities VALUES('hammer','m-hammer')")
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database, edges_db=edges, entities_db=entities)
    return root, database


def test_concept_metadata_incremental_input_and_export_have_no_body(tmp_path: Path) -> None:
    root, database = _catalog(tmp_path)
    exported = export_catalog(database)
    hammer = next(row for row in exported["objects"] if row["ref"] == "concept:tool:hammer")
    assert hammer["pref_label"] == "Hammer"
    assert hammer["alt_labels"] == [
        "mallet",
        {"label": "forge-tool", "scope": "project:workshop"},
    ]
    assert hammer["same_as"] == ["pounder"]
    old = next(row for row in exported["objects"] if row["ref"] == "concept:tool:old")
    assert old["merged_into"] == "concept:tool:hammer"
    assert b"SYNTHETIC_MEMORY_BODY" not in export_bytes(database)
    assert b"SYNTHETIC_NOTE_BODY" not in export_bytes(database)
    assert b"SYNTHETIC_CONCEPT_BODY" not in export_bytes(database)
    assert b"SYNTHETIC_CARD_BODY" not in export_bytes(database)

    builder = CatalogBuilder(root)
    assert builder.build(database).inserted == 0
    path = root / "concepts" / "Concept" / "hammer.md"
    path.write_text(path.read_text(encoding="utf-8").replace("- mallet", "- sledge"), "utf-8")
    assert builder.build(database).inserted == 1
    result = CatalogQuery(database).about("sledge", tenant="", limit=10)
    assert {hit.ref for hit in result.hits} == {"mem:m-hammer", "kh:hammer.md"}


def test_object_record_accepts_scoped_labels_without_body_fields() -> None:
    record = ObjectRecord(
        ref="concept:tool:hammer",
        kind="concept",
        pref_label="Hammer",
        alt_labels=("mallet", {"label": "forge", "scope": "project:workshop"}),
        same_as=("pounder",),
        merged_into="concept:tool:other",
    )
    assert record.pref_label == "Hammer"
    assert record.alt_labels[1]["label"] == "forge"  # type: ignore[index]
    assert not hasattr(record, "definition")
    assert not hasattr(record, "body")


def test_relation_v2_candidates_keep_direction_and_card_cites_semantics(tmp_path: Path) -> None:
    _root, database = _catalog(tmp_path)
    links = export_catalog(database)["links"]
    by_relation = {(row["relation"], row["src"], row["dst"]) for row in links}
    assert (
        "promoted_from",
        "mem:m-hammer",
        "kh:hammer.md",
    ) in by_relation
    assert ("answered_by", "mem:m-hammer", "card:card-one") in by_relation
    assert ("explains", "mem:m-hammer", "kh:hammer.md") in by_relation
    assert ("resolved_by", "mem:m-parent", "mem:m-hammer") in by_relation
    assert ("cites", "card:card-one", "mem:m-parent") in by_relation


def test_about_query_memory_and_note_aliases_merge_dedupe_tenant_and_limit(
    tmp_path: Path,
) -> None:
    _root, database = _catalog(tmp_path)
    before = database.read_bytes()
    query = CatalogQuery(database)
    for label in ("Hammer", "mallet", "pounder", "Old Hammer"):
        result = query.about(label, tenant="", limit=10)
        assert [(hit.ref, hit.kind) for hit in result.hits] == [
            ("mem:m-hammer", "memory"),
            ("kh:hammer.md", "note"),
        ], label
        assert {hit.concept for hit in result.hits} == {"concept:tool:hammer"}
    other = query.about("mallet", tenant="tenant-b", limit=10)
    # note-meta sidecars only allow canonical tenant "" (catalog-store-v1.md §5 L237-241).
    assert {hit.ref for hit in other.hits} == {"mem:m-other-tenant"}
    assert len(query.about("mallet", tenant="", limit=1).hits) == 1
    assert database.read_bytes() == before

    mismatch_root = tmp_path / "noncanonical-sidecar-vault"
    for bad_tenant in ("tenant-b", "default"):
        _note(mismatch_root, "other.md", ["concept:tool:hammer"], tenant=bad_tenant)
        with pytest.raises(CatalogError, match="invalid_note_sidecar"):
            CatalogBuilder(mismatch_root).build(tmp_path / "mismatch.sqlite3")


def test_scoped_alias_and_ambiguity_fail_closed(tmp_path: Path) -> None:
    _root, database = _catalog(tmp_path)
    query = CatalogQuery(database)
    workshop = query.about("forge-tool", tenant="", scope="project:workshop", limit=10)
    assert {hit.ref for hit in workshop.hits} == {"mem:m-hammer", "kh:hammer.md"}
    smithy = query.about("forge-tool", tenant="", scope="project:smithy", limit=10)
    assert [hit.ref for hit in smithy.hits] == ["mem:m-wedge"]
    assert query.about("forge-tool", tenant="", limit=10).hits == ()
    ambiguous = query.about("shared-label", tenant="", limit=10)
    assert ambiguous.hits == ()
    assert ambiguous.ambiguities[0]["oids"] == ["concept:tool:alpha", "concept:tool:beta"]
    assert query.about("Candidate", tenant="", limit=10).hits == ()


def test_about_never_expands_broader_and_excludes_candidate_and_other_kinds(
    tmp_path: Path,
) -> None:
    _root, database = _catalog(tmp_path)
    query = CatalogQuery(database)
    parent = query.about("Parent tool", tenant="", limit=10)
    assert [hit.ref for hit in parent.hits] == ["mem:m-parent"]
    hammer = query.about("mallet", tenant="", limit=10)
    refs = {hit.ref for hit in hammer.hits}
    assert "m-candidate" not in refs
    assert "card:card-one" not in refs
    assert "mem:m-parent" not in refs


def test_stale_catalog_is_refused_without_writing(tmp_path: Path) -> None:
    _root, database = _catalog(tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE projections SET status='stale' WHERE name='shadow'")
    before = database.read_bytes()
    with pytest.raises(CatalogQueryError) as caught:
        CatalogQuery(database).about("mallet", tenant="", limit=10)
    assert caught.value.reason == "stale"
    assert database.read_bytes() == before



def test_legacy_source_inputs_upgrade_once_and_incremental_matches_fresh(tmp_path: Path) -> None:
    root, incremental = _catalog(tmp_path)
    ontology_keys = {"pref_label", "alt_labels", "same_as", "merged_into"}
    with sqlite3.connect(incremental) as connection:
        input_rows = connection.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'input:concept:%'"
        ).fetchall()
        assert input_rows
        for key, raw in input_rows:
            value = json.loads(raw)
            for name in ontology_keys:
                value.pop(name, None)
            connection.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(value), key))
        object_rows = connection.execute(
            "SELECT ref, metadata FROM objects WHERE kind='concept'"
        ).fetchall()
        for ref, raw in object_rows:
            value = json.loads(raw)
            for name in ontology_keys:
                value.pop(name, None)
            connection.execute(
                "UPDATE objects SET metadata=? WHERE ref=?", (json.dumps(value), ref)
            )

    edges = tmp_path / "edges.sqlite3"
    entities = tmp_path / "entities.sqlite3"
    result = CatalogBuilder(root).build(incremental, edges_db=edges, entities_db=entities)
    assert result.inserted == 0
    fresh = tmp_path / "fresh.sqlite3"
    CatalogBuilder(root).build(fresh, edges_db=edges, entities_db=entities)
    assert export_bytes(incremental) == export_bytes(fresh)

    # Once upgraded, unchanged concepts have the complete key marker and are
    # genuinely reused: only the two note sidecars need frontmatter parsing.
    import memfw_catalog.builder as builder_module

    calls = 0
    original = builder_module._frontmatter

    def counting(raw: bytes, *, required: bool = True) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return original(raw, required=required)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(builder_module, "_frontmatter", counting)
    try:
        assert CatalogBuilder(root).build(
            incremental, edges_db=edges, entities_db=entities
        ).inserted == 0
    finally:
        monkeypatch.undo()
    assert calls == 2


def test_export_omits_empty_ontology_fields_and_preserves_legacy_object_shape(
    tmp_path: Path,
) -> None:
    _root, database = _catalog(tmp_path)
    exported = export_catalog(database)
    ontology_keys = {"pref_label", "alt_labels", "same_as", "merged_into"}
    memory = next(row for row in exported["objects"] if row["ref"] == "mem:m-hammer")
    legacy_keys = {
        "ref",
        "kind",
        "content_hash",
        "tenant",
        "source",
        "privacy",
        "sensitivity_private",
        "sensitivity_class",
        "status",
        "lifecycle",
        "superseded_by",
        "valid_from",
        "valid_to",
        "valid_until",
        "created_at",
        "tier",
        "is_stub",
        "layer",
        "version",
        "lifecycle_join",
        "meta_valid_to",
        "join_status",
        "tags",
        "type",
        "epistemic",
        "causal",
        "tombstone",
    }
    assert set(memory) == legacy_keys
    assert all(
        ontology_keys.isdisjoint(row)
        for row in exported["objects"]
        if row["kind"] != "concept"
    )
    old = next(row for row in exported["objects"] if row["ref"] == "concept:tool:old")
    assert old["pref_label"] == "Old Hammer"
    assert old["merged_into"] == "concept:tool:hammer"
    assert "alt_labels" not in old
    assert "same_as" not in old
