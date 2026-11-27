"""rev34 catalog store contract tests; synthetic L0 data only."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from memfw_catalog.builder import CatalogBuilder, CatalogError, LegacyConflictError
from memfw_catalog.store import catalog_status, export_bytes, export_catalog, export_hash


def _memory(
    path: Path, memory_id: str, *, tags: list[str] | None = None, body: str = "body"
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tags = tags if tags is not None else ["fleet_path:synthetic/memory-one"]
    path.write_text(
        "---\n"
        f"id: {memory_id}\n"
        "title: Synthetic memory\n"
        "type: memory\n"
        "tenant: tenant-a\n"
        "privacy: public\n"
        "status: confirmed\n"
        "lifecycle: active\n"
        "tier: hot\n"
        "is_stub: false\n"
        "layer: current\n"
        "about: [concept:tool:hammer]\n"
        "evidence: [kh:notes/a.md]\n"
        f"tags: [{', '.join(tags)}]\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )


def _vault(root: Path) -> None:
    _memory(root / "memories" / "mem-one.md", "mem-one", body="unique memory body")
    _memory(
        root / "memories" / "mem-event.md",
        "mem-event",
        tags=["fleet_path:feedback-change-event-synthetic"],
        body="event body",
    )
    concept = root / "concepts" / "Tool" / "hammer.md"
    concept.parent.mkdir(parents=True, exist_ok=True)
    concept.write_text(
        "---\noid: concept:tool:hammer\nclass: Tool\npref_label: Hammer\nstatus: active\n---\n",
        encoding="utf-8",
    )
    card = root / "knowledge" / "cards" / "card-one.md"
    card.parent.mkdir(parents=True, exist_ok=True)
    card.write_text(
        "---\nid: card-one\nkind: summary\nsource_refs: [mem-one]\nmissing_source_refs: []\n---\n",
        encoding="utf-8",
    )
    notes = root / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# Synthetic note\n\nunique note body\n", encoding="utf-8")
    note_path = "a.md"
    sidecar = root / "note-meta" / f"{hashlib.sha256(note_path.encode()).hexdigest()}.md"
    sidecar.parent.mkdir()
    # catalog-store-v1.md §5 L237-241 (070-N47): confirmed sidecar requires canonical tenant "".
    sidecar.write_text(
        '---\npath: a.md\ntenant: ""\nprivacy: shared\nabout: [concept:tool:hammer]\n---\n',
        encoding="utf-8",
    )
    candidates = root / "_candidates" / "links"
    candidates.mkdir(parents=True)
    (candidates / "synthetic.jsonl").write_text(
        json.dumps(
            {
                "relation": "explains",
                "src": "mem:mem-one",
                "dst": "kh:a.md",
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "mem:mem-event"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "conversations.sqlite").write_bytes(b"synthetic non rebuildable")


def test_build_schema_objects_links_and_no_body(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    result = CatalogBuilder(root).build(database)
    assert result.objects == 5
    assert result.inserted == 5
    status = catalog_status(database)
    assert status["counts"] == {
        "objects": 5,
        "links": 7,
        "legacy_ids": 1,
        "projections": 1,
        "tombstones": 0,
    }
    assert status["generation"] == 1
    with sqlite3.connect(database) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert {"objects", "links", "legacy_ids", "projections", "tombstones"} <= tables
        kinds = dict(connection.execute("SELECT ref, kind FROM objects"))
    assert kinds == {
        "card:card-one": "card",
        "concept:tool:hammer": "concept",
        "kh:a.md": "note",
        "mem:mem-event": "event",
        "mem:mem-one": "memory",
    }
    payload = export_bytes(database)
    assert b"unique memory body" not in payload
    assert b"unique note body" not in payload
    assert b"conversations" not in payload
    exported = export_catalog(database)
    origins = {(row["relation"], row["origin"]) for row in exported["links"]}
    assert ("explains", "candidate") in origins
    assert ("about", "authored") in origins
    assert len(status["authority_head"]) == 64


def test_content_hash_incremental_and_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    assert builder.build(database).inserted == 0
    memory = root / "memories" / "mem-one.md"
    memory.write_text(memory.read_text().replace("unique memory body", "changed body"))
    assert builder.build(database).inserted == 1
    (root / "events.jsonl").write_text(
        json.dumps(
            {"kind": "delete", "memory_id": "mem-event", "timestamp": "2026-01-01T00:00:00Z"}
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "memories" / "mem-event.md").unlink()
    result = builder.build(database)
    assert result.objects == 4
    with sqlite3.connect(database) as connection:
        tombstone = connection.execute("SELECT ref, reason, time FROM tombstones").fetchone()
    assert tombstone[0] == "mem:mem-event"
    assert tombstone[1] == "deleted"
    assert tombstone[2]


def test_delete_and_rebuild_has_identical_export_hash(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    CatalogBuilder(root).build(first)
    first_hash = export_hash(first)
    second.unlink(missing_ok=True)
    CatalogBuilder(root).build(second)
    assert export_hash(second) == first_hash


def test_legacy_conflict_is_listed_and_old_database_is_preserved(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    before = database.read_bytes()
    _memory(root / "memories" / "mem-two.md", "mem-two")
    with pytest.raises(LegacyConflictError) as caught:
        CatalogBuilder(root).build(database)
    assert caught.value.conflicts == [
        {"legacy_id": "synthetic/memory-one", "refs": ["mem:mem-one", "mem:mem-two"]}
    ]
    assert database.read_bytes() == before


def test_accounting_failure_preserves_old_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    before = database.read_bytes()

    def fail(*args: object) -> None:
        raise CatalogError("projection_accounting_mismatch")

    monkeypatch.setattr("memfw_catalog.builder._validate_accounting", fail)
    with pytest.raises(CatalogError, match="projection_accounting_mismatch"):
        CatalogBuilder(root).build(database)
    assert database.read_bytes() == before


def test_k3_sqlite_inputs_are_read_only_and_merged(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    edges = tmp_path / "edges.sqlite3"
    with sqlite3.connect(edges) as connection:
        connection.execute(
            "CREATE TABLE edges(relation,source,target,source_kind,target_kind,field,"
            "source_tenant,target_tenant,source_privacy,target_privacy,valid_from,valid_to,epistemic_max)"
        )
        connection.execute(
            "INSERT INTO edges VALUES('broader','concept:tool:hammer','concept:tool:other',"
            "'concept','concept','broader',NULL,NULL,NULL,NULL,NULL,NULL,'fact')"
        )
    related = tmp_path / "related.sqlite3"
    with sqlite3.connect(related) as connection:
        connection.execute(
            "CREATE TABLE related_edges(src_source,src_id,dst_source,dst_id,method,score,evidence)"
        )
        connection.execute(
            "INSERT INTO related_edges VALUES("
            "'memories','mem-one','notes','a.md','explicit',2.0,'{}')"
        )
    entities = tmp_path / "entities.sqlite3"
    with sqlite3.connect(entities) as connection:
        connection.execute("CREATE TABLE entities(entity,memory_id)")
        connection.execute("INSERT INTO entities VALUES('hammer','mem-one')")
    before = (edges.read_bytes(), related.read_bytes(), entities.read_bytes())
    result = CatalogBuilder(root).build(
        tmp_path / "catalog.sqlite3",
        edges_db=edges,
        related_db=related,
        entities_db=entities,
    )
    assert result.links == 10
    assert before == (edges.read_bytes(), related.read_bytes(), entities.read_bytes())
    exported = export_catalog(tmp_path / "catalog.sqlite3")
    origins = {(row["relation"], row["origin"]) for row in exported["links"]}
    assert ("broader", "authored") in origins
    assert ("related", "derived") in origins
    assert ("about", "derived") in origins


def test_catalog_cli_build_status_export_and_panel(tmp_path: Path) -> None:
    from memfw_catalog.cli import main
    from typer.testing import CliRunner

    from memfw.cli import HELP_PANELS, app

    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    assert main(["build", "--root", str(root), "--db", str(database)]) == 0
    assert main(["status", "--db", str(database)]) == 0
    output = tmp_path / "catalog.json"
    assert main(["export", "--db", str(database), "--out", str(output)]) == 0
    assert json.loads(output.read_text())["format"] == "memfw-catalog-export-v1"
    assert HELP_PANELS["catalog"] == "Ops"
    result = CliRunner().invoke(app, ["catalog", "status", "--db", str(database)])
    assert result.exit_code == 0, result.output
    assert '"objects": 5' in result.output


def test_attachment_original_and_sidecar_only_change_is_dirty(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    attachment = root / "attachments" / "att-01a1e931-1818-772b-8713-76e6bea4a716.md"
    attachment.parent.mkdir()
    attachment.write_text(
        "---\nid: att-01a1e931-1818-772b-8713-76e6bea4a716\nprivacy: local-private\n---\n",
        encoding="utf-8",
    )
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    with sqlite3.connect(database) as connection:
        kind = connection.execute(
            "SELECT kind FROM objects WHERE ref='att:att-01a1e931-1818-772b-8713-76e6bea4a716'"
        ).fetchone()[0]
    assert kind == "attachment"
    assert builder.build(database).inserted == 0
    sidecar = root / "note-meta" / f"{hashlib.sha256(b'a.md').hexdigest()}.md"
    sidecar.write_text(sidecar.read_text().replace("shared", "public"))
    result = builder.build(database)
    assert result.inserted == 1
    assert builder.build(database).inserted == 0


def test_related_evidence_and_sidecar_tenant_cannot_smuggle_body(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    related = tmp_path / "related.sqlite3"
    with sqlite3.connect(related) as connection:
        connection.execute(
            "CREATE TABLE related_edges(src_source,src_id,dst_source,dst_id,method,score,evidence)"
        )
        connection.execute(
            "INSERT INTO related_edges VALUES("
            "'memories','mem-one','notes','a.md','explicit',1.0,?)",
            (json.dumps({"body": "SYNTHETIC_SECRET"}),),
        )
    with pytest.raises(CatalogError):
        CatalogBuilder(root).build(tmp_path / "catalog.sqlite3", related_db=related)
    sidecar = root / "note-meta" / f"{hashlib.sha256(b'a.md').hexdigest()}.md"
    original_sidecar = sidecar.read_text(encoding="utf-8")
    updated = original_sidecar.replace('tenant: ""', 'tenant: "first-line\\nsecond-line"')
    assert updated != original_sidecar
    sidecar.write_text(updated, encoding="utf-8")
    with pytest.raises(CatalogError):
        CatalogBuilder(root).build(tmp_path / "catalog.sqlite3")


def test_concurrent_builders_are_serialized_and_generation_monotonic(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"

    def build() -> int:
        return CatalogBuilder(root).build(database).generation

    with ThreadPoolExecutor(max_workers=2) as pool:
        generations = sorted(pool.map(lambda _: build(), range(2)))
    assert generations == [1, 2]
    assert catalog_status(database)["generation"] == 2


def test_snapshot_mixed_generation_is_rejected_and_old_preserved(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    before = database.read_bytes()
    builder = CatalogBuilder(root)
    original = builder._read
    changed = False

    def read_and_change(path: Path) -> tuple[bytes, float]:
        nonlocal changed
        raw, mtime = original(path)
        if not changed:
            changed = True
            sidecar = root / "note-meta" / f"{hashlib.sha256(b'a.md').hexdigest()}.md"
            original_sidecar = sidecar.read_text(encoding="utf-8")
            updated = original_sidecar.replace("privacy: shared", "privacy: public")
            assert updated != original_sidecar
            sidecar.write_text(updated, encoding="utf-8")
        return raw, mtime

    builder._read = read_and_change  # type: ignore[method-assign]
    with pytest.raises(CatalogError, match="source_changed_during_build"):
        builder.build(database)
    assert database.read_bytes() == before


def test_event_tombstone_is_rebuilt_from_l0_after_database_delete(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    (root / "events.jsonl").write_text(
        json.dumps(
            {"kind": "delete", "memory_id": "mem-event", "timestamp": "2026-01-01T00:00:00Z"}
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "memories" / "mem-event.md").unlink()
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    first = export_bytes(database)
    database.unlink()
    CatalogBuilder(root).build(database)
    assert export_bytes(database) == first


def test_previous_legacy_mapping_change_and_reverse_conflicts_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    memory = root / "memories" / "mem-one.md"
    memory.write_text(memory.read_text().replace("id: mem-one", "id: mem-two"))
    with pytest.raises(LegacyConflictError) as caught:
        CatalogBuilder(root).build(database)
    assert caught.value.conflicts == [
        {"legacy_id": "synthetic/memory-one", "refs": ["mem:mem-one", "mem:mem-two"]}
    ]


def test_reverse_legacy_conflict_lists_every_claim(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _memory(root / "memories" / "a.md", "a", tags=["fleet_path:x", "fleet_path:z"])
    _memory(root / "memories" / "b.md", "b", tags=["fleet_path:x", "fleet_path:y"])
    with pytest.raises(LegacyConflictError) as caught:
        CatalogBuilder(root).build(tmp_path / "catalog.sqlite3")
    assert caught.value.conflicts == [
        {"legacy_id": "x", "refs": ["mem:a", "mem:b"]},
        {"legacy_id": "y", "refs": ["mem:b"]},
        {"legacy_id": "z", "refs": ["mem:a"]},
    ]


def test_k3_bytes_and_meta_hash_affect_authority_and_are_validated(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    related = tmp_path / "related.sqlite3"
    with sqlite3.connect(related) as connection:
        connection.execute(
            "CREATE TABLE related_edges(src_source,src_id,dst_source,dst_id,method,score,evidence)"
        )
        connection.execute(
            "INSERT INTO related_edges VALUES("
            "'memories','mem-one','notes','a.md','explicit',1.0,'{}')"
        )
    database = tmp_path / "catalog.sqlite3"
    first = CatalogBuilder(root).build(database, related_db=related).authority_head
    with sqlite3.connect(related) as connection:
        connection.execute("UPDATE related_edges SET score=2.0")
    second = CatalogBuilder(root).build(database, related_db=related).authority_head
    assert first != second
    with pytest.raises(CatalogError, match="invalid_meta_index"):
        CatalogBuilder(root).build(tmp_path / "other.sqlite3", meta_index={"items_sha256": "bad"})


def test_conversation_notes_root_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "conversations").mkdir()
    (root / "conversations" / "session.md").write_text("synthetic")
    with pytest.raises(CatalogError, match="conversation_not_rebuildable"):
        CatalogBuilder(root, notes_root=root / "conversations")


def test_k3_declared_kind_cannot_override_ref_kind(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    edges = tmp_path / "edges.sqlite3"
    with sqlite3.connect(edges) as connection:
        connection.execute(
            "CREATE TABLE edges(relation,source,target,source_kind,target_kind,field,"
            "source_tenant,target_tenant,source_privacy,target_privacy,valid_from,valid_to,epistemic_max)"
        )
        connection.execute(
            "INSERT INTO edges VALUES('broader','concept:external','concept:tool:hammer',"
            "'memory','concept','broader',NULL,NULL,NULL,NULL,NULL,NULL,'fact')"
        )
    with pytest.raises(CatalogError, match="object_kind_mismatch"):
        CatalogBuilder(root).build(tmp_path / "catalog.sqlite3", edges_db=edges)


def test_export_has_exact_canonical_shape_and_newline(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    raw = export_bytes(database)
    assert raw.endswith(b"\n") and not raw.endswith(b"\n\n")
    document = json.loads(raw)
    assert set(document) == {
        "format",
        "authority_head",
        "objects",
        "links",
        "legacy_ids",
        "projections",
        "tombstones",
    }
    assert document["format"] == "memfw-catalog-export-v1"
    assert all("source_path" not in item and "metadata" not in item for item in document["objects"])
    assert all(isinstance(item["evidence"], (dict, list)) for item in document["links"])
    assert all(
        "status" not in item and "generation" not in item for item in document["projections"]
    )
    assert all(set(item) == {"ref", "reason"} for item in document["tombstones"])


def test_cli_defaults_to_vault_catalog_and_conflict_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from memfw_catalog.cli import main

    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    assert main(["build", "--vault", str(root)]) == 0
    assert (root / "catalog.sqlite3").exists()
    _memory(root / "memories" / "mem-two.md", "mem-two")
    assert main(["build", "--vault", str(root)]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "legacy_id_conflict"
    assert error["conflicts"]


def test_unchanged_objects_reuse_l0_inputs_without_yaml_reparse(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    calls = 0
    import memfw_catalog.builder as module

    original = module._frontmatter

    def counting(raw: bytes, *, required: bool = True) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return original(raw, required=required)

    module._frontmatter = counting  # type: ignore[assignment]
    try:
        assert builder.build(database).inserted == 0
    finally:
        module._frontmatter = original
    assert calls == 1  # only the note-meta sidecar needs parsing


def test_provenance_aliases_and_noncanonical_tenant_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    related = tmp_path / "related.sqlite3"
    with sqlite3.connect(related) as connection:
        connection.execute(
            "CREATE TABLE related_edges(src_source,src_id,dst_source,dst_id,method,score,evidence)"
        )
        connection.execute(
            "INSERT INTO related_edges VALUES("
            "'memories','mem-one','notes','a.md','explicit',1.0,?)",
            (json.dumps({"body_md": "SYNTHETIC_SECRET"}),),
        )
    with pytest.raises(CatalogError):
        CatalogBuilder(root).build(tmp_path / "catalog.sqlite3", related_db=related)
    sidecar = root / "note-meta" / f"{hashlib.sha256(b'a.md').hexdigest()}.md"
    baseline = sidecar.read_text(encoding="utf-8")
    for noncanonical in ("SYNTHETIC_SECRET", "default", "tenant-a"):
        updated = baseline.replace('tenant: ""', f'tenant: "{noncanonical}"')
        assert updated != baseline
        sidecar.write_text(updated, encoding="utf-8")
        with pytest.raises(CatalogError, match="invalid_note_sidecar"):
            CatalogBuilder(root).build(tmp_path / "catalog.sqlite3")


def test_absence_without_event_does_not_create_unrebuildable_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    database = tmp_path / "catalog.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(database)
    (root / "memories" / "mem-event.md").unlink()
    builder.build(database)
    incremental = export_bytes(database)
    database.unlink()
    builder.build(database)
    assert export_bytes(database) == incremental


def test_wal_and_event_log_are_in_snapshot_and_authority(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    related = tmp_path / "related.sqlite3"
    with sqlite3.connect(related) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE related_edges(src_source,src_id,dst_source,dst_id,method,score,evidence)"
        )
        connection.execute(
            "INSERT INTO related_edges VALUES("
            "'memories','mem-one','notes','a.md','explicit',1.0,'{}')"
        )
        connection.commit()
    database = tmp_path / "catalog.sqlite3"
    first = CatalogBuilder(root).build(database, related_db=related).authority_head
    with sqlite3.connect(related) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("UPDATE related_edges SET score=2.0")
        connection.commit()
    second = CatalogBuilder(root).build(database, related_db=related).authority_head
    assert first != second
    (root / "events.jsonl").write_text(
        json.dumps(
            {"kind": "delete", "memory_id": "mem-event", "timestamp": "2026-01-01T00:00:00Z"}
        )
        + "\n",
        encoding="utf-8",
    )
    third = CatalogBuilder(root).build(database, related_db=related).authority_head
    assert third != second


def test_change_event_is_counted_under_default_projection(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    event = root / "memories" / "mem-event.md"
    event.write_text(
        event.read_text().replace("status: confirmed", "status: confirmed\njoin_status: ok")
    )
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    with sqlite3.connect(database) as connection:
        counts = json.loads(connection.execute("SELECT counts FROM projections").fetchone()[0])
    assert counts["skipped"]["change_event"] == 1
    assert counts["admitted"] + sum(counts["skipped"].values()) == 5


def test_nested_transcript_directory_is_excluded(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _vault(root)
    nested = root / "notes" / "transcripts"
    nested.mkdir()
    (nested / "session.md").write_text("synthetic transcript")
    CatalogBuilder(root).build(tmp_path / "catalog.sqlite3")
    with sqlite3.connect(tmp_path / "catalog.sqlite3") as connection:
        refs = {row[0] for row in connection.execute("SELECT ref FROM objects")}
    assert "kh:transcripts/session.md" not in refs
