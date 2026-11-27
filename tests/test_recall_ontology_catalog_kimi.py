"""rev36 D: opt-in lexical catalog ontology recall provider."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.ontology_provider import CatalogOntologyProvider, factory
from memfw_catalog_contract import Tombstone

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports import Availability, Candidate, RecallBudget
from memfw.recall import Coordinator, FilterPolicy, MemoryMeta, Resolution, SegmentResolution
from memfw.recall.policy import catalog_evaluate
from memfw.runtime import build_runtime
from memfw.runtime.recall_adapters import AdapterEntry, load_adapters

NOW = datetime(2026, 11, 23, tzinfo=UTC)


def _markdown(path: Path, metadata: dict[str, object], body: str = "synthetic") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip()
    path.write_text(f"---\n{header}\n---\n\n{body}\n", encoding="utf-8")


def _memory(
    root: Path,
    memory_id: str,
    about: list[str],
    *,
    tenant: str = "",
) -> None:
    _markdown(
        root / "memories" / f"{memory_id}.md",
        {
            "id": memory_id,
            "title": memory_id,
            "tenant": tenant,
            "source": "manual",
            "privacy": "public",
            "status": "confirmed",
            "lifecycle": "active",
            "about": about,
        },
    )


def _note(root: Path, relative: str, about: list[str]) -> None:
    path = root / "notes" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Synthetic\n", encoding="utf-8")
    digest = hashlib.sha256(relative.encode()).hexdigest()
    # Canonical vault tenant "" per catalog-store-v1.md §5 L237-241 (070-N47).
    _markdown(
        root / "note-meta" / f"{digest}.md",
        {"path": relative, "tenant": "", "privacy": "shared", "about": about},
    )


def _policy_catalog(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "vault"
    root.mkdir()
    for oid, label in (
        ("concept:tool:hammer", "Hammer"),
        ("concept:tool:parent", "Parent"),
    ):
        _markdown(
            root / "concepts" / "Concept" / f"{oid.rsplit(':', 1)[-1]}.md",
            {
                "oid": oid,
                "class": "Concept",
                "pref_label": label,
                "alt_labels": ["mallet"] if oid.endswith("hammer") else [],
                "same_as": [],
                "status": "active",
                "merged_into": None,
            },
        )
    for memory_id in ("m-visible", "m-wrong-tenant", "m-private", "m-gone"):
        _memory(root, memory_id, ["concept:tool:hammer"])
    _memory(root, "m-other-catalog-tenant", ["concept:tool:hammer"], tenant="tenant-b")
    _memory(root, "m-parent", ["concept:tool:parent"])
    _memory(root, "m-candidate", [])
    for relative in ("visible.md", "wrong-tenant.md", "private.md"):
        _note(root, relative, ["concept:tool:hammer"])
    _markdown(
        root / "knowledge" / "cards" / "card-one.md",
        {"id": "card-one", "source_refs": ["m-parent"]},
    )
    candidate = {
        "relation": "about",
        "src": "mem:m-candidate",
        "dst": "concept:tool:hammer",
        "origin": "candidate",
        "weight": 0.5,
        "evidence": {},
    }
    candidate_path = root / "_candidates" / "links" / "about.jsonl"
    candidate_path.parent.mkdir(parents=True)
    candidate_path.write_text(json.dumps(candidate) + "\n", encoding="utf-8")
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
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database, edges_db=edges)
    return root, database


def _provider(
    root: Path, database: Path, monkeypatch: pytest.MonkeyPatch
) -> CatalogOntologyProvider:
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    provider = factory({"vault": str(root), "embedder": None})
    assert isinstance(provider, CatalogOntologyProvider)
    return provider


def _search(provider: CatalogOntologyProvider, query: str = "mallet", limit: int = 20):
    return provider.search(
        query,
        limit=limit,
        budget=RecallBudget(),
        tenant="",
        as_of=None,
    )


def test_provider_returns_memory_and_kh_candidates_without_taxonomy_or_candidate_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, database = _policy_catalog(tmp_path)
    provider = _provider(root, database, monkeypatch)
    assert provider.lexical is True
    assert provider.available() == Availability.ok()
    found = _search(provider)
    refs = [item.ref for item in found]
    assert "m-visible" in refs
    assert "kh:visible.md" in refs
    assert "m-other-catalog-tenant" not in refs
    assert "m-candidate" not in refs
    assert "card:card-one" not in refs
    assert len(refs) == len(set(refs))
    assert [item.rank for item in found] == list(range(1, len(found) + 1))
    assert {item.ref_kind for item in found} == {"memory_id", "path"}
    assert all(item.provider == provider.name for item in found)
    assert len(_search(provider, limit=1)) == 1
    parent = _search(provider, "Parent")
    assert [item.ref for item in parent] == ["m-parent"]


class _MemoryResolver:
    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        found: dict[str, Resolution] = {}
        for ref in refs:
            tenant = "tenant-b" if ref == "m-wrong-tenant" else ""
            privacy = "local-private" if ref == "m-private" else "public"
            found[ref] = Resolution(
                ref,
                MemoryMeta(
                    memory_id=ref,
                    tenant=tenant,
                    source="manual",
                    privacy=privacy,
                    status="confirmed",
                    lifecycle="active",
                ),
            )
        return found


class _NoteResolver:
    def resolve(self, refs: Sequence[str]) -> Mapping[str, SegmentResolution]:
        found: dict[str, SegmentResolution] = {}
        for ref in refs:
            path = ref.removeprefix("kh:")
            found[ref] = SegmentResolution(
                source="notes",
                path=path,
                anchor="",
                title="Synthetic",
                snippet="",
                privacy="local-private" if path == "private.md" else "shared",
                tenant="tenant-b" if path == "wrong-tenant.md" else "",
            )
        return found


def test_existing_resolver_and_policy_do_final_kind_tenant_privacy_and_tombstone_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, database = _policy_catalog(tmp_path)
    provider = _provider(root, database, monkeypatch)

    def admission(meta: MemoryMeta | None, policy: FilterPolicy, now: datetime):
        tombstone = (
            Tombstone("mem:m-gone", "deleted", NOW)
            if meta is not None and meta.memory_id == "m-gone"
            else None
        )
        return catalog_evaluate(meta, policy, now=now, tombstone=tombstone)

    coordinator = Coordinator(
        [provider],
        resolvers={"memory_id": _MemoryResolver(), "path": _NoteResolver()},
        admission=admission,
        clock=lambda: NOW,
    )
    result = coordinator.search(
        "mallet",
        limit=20,
        policy=FilterPolicy(
            tenant="",
            privacy_clearance=frozenset({"none"}),
        ),
    )
    assert result.ids == ["m-visible"]
    assert [segment.path for segment in result.segments] == ["visible.md"]
    assert result.metrics.dropped["tenant"] == 2
    assert result.metrics.dropped["privacy"] == 2
    assert result.metrics.dropped["tombstone"] == 1
    assert result.labels.degraded == {}


def test_default_runtime_does_not_import_or_register_the_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = Repository(tmp_path / "default-vault")
    repository.init()
    repository.add("Synthetic lexical", "unique default output", memory_id="m-default")
    MemoryIndex(repository.index_path).rebuild(repository)
    database = tmp_path / "unused-catalog.sqlite3"
    database.write_bytes(b"not even a catalog")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    runtime = build_runtime(repository.root, record_access=False)

    import memfw.runtime.recall_adapters as adapters

    def forbidden(_name: str):
        raise AssertionError("an unconfigured provider must not be imported")

    with monkeypatch.context() as patch:
        patch.setattr(adapters.importlib, "import_module", forbidden)
        assert runtime.recall_adapters(repository) == ()
    payload = runtime.search("unique default", limit=5, mode="two_stage")
    assert payload["recall"]["providers"] == ["fts"]
    assert [row["id"] for row in payload["results"]] == ["m-default"]


def test_only_explicit_adapter_configuration_loads_the_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, database = _policy_catalog(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    loaded = load_adapters(
        [AdapterEntry("memfw_catalog.ontology_provider:factory")],
        root=root,
        embedder=None,
    )
    assert len(loaded) == 1
    assert isinstance(loaded[0].provider, CatalogOntologyProvider)
    assert loaded[0].provider.available().available


@pytest.mark.parametrize("state", ["unset", "missing", "corrupt", "stale"])
def test_bad_catalog_degrades_only_this_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    root, database = _policy_catalog(tmp_path)
    if state == "unset":
        monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
        expected = "no_catalog"
    else:
        monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
        if state == "missing":
            database.unlink()
            expected = "catalog_missing"
        elif state == "corrupt":
            database.write_bytes(b"SYNTHETIC_NOT_SQLITE")
            expected = "catalog_corrupt"
        else:
            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE projections SET status='stale' WHERE name='shadow'")
            expected = "catalog_stale"
    provider = factory({"vault": str(root), "embedder": None})
    availability = provider.available()
    assert not availability.available
    assert availability.reason == expected


class _StaticProvider:
    name = "static"
    lexical = True
    projection_version = ""

    def available(self) -> Availability:
        return Availability.ok()

    def search(self, query: str, *, limit: int, **kwargs: Any) -> Sequence[Candidate]:
        return [Candidate("m-visible", "memory_id", 1.0, self.name, 1)]


def test_stale_provider_leaves_other_recall_lane_answerable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, database = _policy_catalog(tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE projections SET status='failed' WHERE name='shadow'")
    ontology = _provider(root, database, monkeypatch)
    coordinator = Coordinator(
        [_StaticProvider(), ontology],
        resolvers={"memory_id": _MemoryResolver()},
        clock=lambda: NOW,
    )
    result = coordinator.search("mallet", limit=5, policy=FilterPolicy(tenant=""))
    assert result.ids == ["m-visible"]
    assert result.labels.providers == ("static",)
    assert result.labels.degraded == {ontology.name: "unavailable:catalog_stale"}



def test_real_runtime_adapter_filters_active_memory_and_note_tombstones_without_third_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.notes import NotesIndex

    repository = Repository(tmp_path / "runtime-vault")
    repository.init()
    for memory_id in ("m-visible", "m-gone"):
        repository.add(
            "Synthetic ontology target",
            "opaque body with no lexical query term",
            memory_id=memory_id,
            about=["concept:tool:hammer"],
        )
    MemoryIndex(repository.index_path).rebuild(repository)
    root = repository.root
    _markdown(
        root / "concepts" / "Concept" / "hammer.md",
        {
            "oid": "concept:tool:hammer",
            "class": "Concept",
            "pref_label": "Hammer",
            "alt_labels": [{"label": "mallet", "scope": "project:workshop"}],
            "same_as": [],
            "status": "active",
            "merged_into": None,
        },
    )
    (root / "notes").mkdir()
    for relative in ("visible.md", "gone.md"):
        (root / "notes" / relative).write_text(
            f"---\nprivacy: public\n---\n# {relative}\nSynthetic note.\n",
            encoding="utf-8",
        )
        digest = hashlib.sha256(relative.encode()).hexdigest()
        _markdown(
            root / "note-meta" / f"{digest}.md",
            {"path": relative, "tenant": "", "privacy": "public", "about": ["concept:tool:hammer"]},
        )
    database = tmp_path / "runtime-catalog.sqlite3"
    CatalogBuilder(root).build(database)
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
            [
                ("mem:m-gone", "deleted", "2026-11-23T00:00:00Z"),
                ("kh:gone.md", "deleted", "2026-11-23T00:00:00Z"),
            ],
        )
    notes_db = tmp_path / "runtime-notes.sqlite3"
    NotesIndex(notes_db).index(root / "notes")
    config = {
        "runtime": {
            "recall": {
                "adapters": [
                    {
                        "factory": "memfw_catalog.ontology_provider:factory",
                        "options": {"scope": "project:workshop"},
                    }
                ],
                "notes": {"root": str(root / "notes"), "index": str(notes_db)},
            }
        }
    }
    repository.config_path.write_text(
        repository.config_path.read_text(encoding="utf-8") + yaml.safe_dump(config),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_RECALL", raising=False)

    payload = build_runtime(root, record_access=False).search(
        "mallet", limit=10, mode="two_stage", scope=""
    )
    assert [row["id"] for row in payload["results"]] == ["m-visible"]
    assert [row["path"] for row in payload.get("notes", [])] == ["visible.md"]
    assert "catalog-ontology" in payload["recall"]["providers"]


def test_catalog_query_tombstones_uses_latest_event_and_rejects_stale_catalog(
    tmp_path: Path,
) -> None:
    from memfw_catalog.query import CatalogQuery, CatalogQueryError

    _root, database = _policy_catalog(tmp_path)
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
            [
                ("mem:m-visible", "deleted", "2026-01-01T00:00:00Z"),
                ("mem:m-visible", "retired", "2026-03-01T00:00:00Z"),
                ("mem:m-visible", "deleted", "2026-02-01T00:00:00Z"),
                ("kh:visible.md", "deleted", "2026-01-01T00:00:00Z"),
            ],
        )
    query = CatalogQuery(database)
    markers = query.active_tombstones()
    assert markers["mem:m-visible"].reason == "retired"
    assert markers["mem:m-visible"].time == datetime(2026, 3, 1, tzinfo=UTC)
    assert set(markers) == {"mem:m-visible", "kh:visible.md"}

    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE projections SET status='stale' WHERE name='shadow'")
    with pytest.raises(CatalogQueryError) as caught:
        query.active_tombstones()
    assert caught.value.reason == "stale"


def test_tombstone_read_failure_is_provider_unavailable_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw_catalog.query import CatalogQuery, CatalogQueryError

    from memfw.ports import ProviderUnavailable

    root, database = _policy_catalog(tmp_path)
    provider = _provider(root, database, monkeypatch)
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE tombstones")

    with pytest.raises(CatalogQueryError) as caught:
        CatalogQuery(database).active_tombstones()
    assert caught.value.reason == "tombstones"
    with pytest.raises(ProviderUnavailable, match="catalog_tombstones"):
        _search(provider)



def test_provider_tombstone_update_between_reads_cannot_cross_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw_catalog.query import CatalogQuery

    root, database = _policy_catalog(tmp_path)
    provider = _provider(root, database, monkeypatch)
    original_about = CatalogQuery.about
    inserted = False

    def update_before_about(self: CatalogQuery, *args: Any, **kwargs: Any):
        nonlocal inserted
        if not inserted:
            inserted = True
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
                    ("mem:m-visible", "deleted", "2026-11-23T01:00:00Z"),
                )
        return original_about(self, *args, **kwargs)

    monkeypatch.setattr(CatalogQuery, "about", update_before_about)
    found = _search(provider)
    assert "m-visible" not in {item.ref for item in found}


def test_about_tombstone_exclusion_uses_one_transaction_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memfw_catalog.query as query_module
    from memfw_catalog.query import CatalogQuery

    _root, database = _policy_catalog(tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    original_status = query_module._status
    inserted = False

    def update_after_status(connection: sqlite3.Connection):
        nonlocal inserted
        status = original_status(connection)
        if not inserted:
            inserted = True
            # WAL permits this committed writer while the RO transaction keeps
            # the snapshot established by the status SELECT above.
            with sqlite3.connect(database) as writer:
                writer.execute(
                    "INSERT INTO tombstones(ref,reason,time) VALUES(?,?,?)",
                    ("mem:m-visible", "deleted", "2026-11-23T01:00:00Z"),
                )
        return status

    monkeypatch.setattr(query_module, "_status", update_after_status)
    query = CatalogQuery(database)
    old_snapshot = query.about(
        "mallet", tenant="", limit=20, exclude_tombstoned=True
    )
    assert "mem:m-visible" in {hit.ref for hit in old_snapshot.hits}
    next_snapshot = query.about(
        "mallet", tenant="", limit=20, exclude_tombstoned=True
    )
    assert "mem:m-visible" not in {hit.ref for hit in next_snapshot.hits}
