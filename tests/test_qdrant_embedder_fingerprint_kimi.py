"""rev37: opt-in canonical embedders and multi-kind Qdrant sync; synthetic fakes only."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-qdrant" / "src"
CONTRACT_SRC = ROOT / "packages" / "memfw-catalog-contract" / "src"
for source in (ADAPTER_SRC, CONTRACT_SRC):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from memfw_adapter_qdrant import embed as qembed  # noqa: E402
from memfw_adapter_qdrant import factory  # noqa: E402
from memfw_adapter_qdrant import provider as qprovider  # noqa: E402
from memfw_adapter_qdrant import sources as qsources  # noqa: E402
from memfw_adapter_qdrant import sync as qsync  # noqa: E402
from memfw_adapter_qdrant.embed import EmbedderError  # noqa: E402
from memfw_adapter_qdrant.fake import FakeQdrant  # noqa: E402
from memfw_adapter_qdrant.http import QdrantError  # noqa: E402
from memfw_adapter_qdrant.vault import Outgoing  # noqa: E402

from memfw.ports import ProviderUnavailable, RecallBudget  # noqa: E402

SWITCH = "MEMFW_CATALOG_EMBEDDER_QDRANT"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        SWITCH,
        "MEMFW_CATALOG_DB",
        "MEMFW_CATALOG_ADMIT_QDRANT",
        "MEMFW_EMBEDDING_VERSION",
        "MEMFW_EMBEDDING_QUERY_INSTRUCTION",
        "MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake() -> Iterator[FakeQdrant]:
    server = FakeQdrant()
    try:
        yield server
    finally:
        server._server.server_close()


class LocalClient:
    """Exercise FakeQdrant through the adapter's existing client call surface."""

    def __init__(self, fake: FakeQdrant, events: list[tuple[str, Any]] | None = None) -> None:
        self.fake = fake
        self.events = events if events is not None else []

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        allow_missing: bool = False,
        envelope: bool = True,
        **_kwargs: Any,
    ) -> Any:
        status, payload = self.fake.route(method, path.split("?", 1)[0], body)
        if status == 404 and allow_missing:
            return None
        if status != 200:
            raise QdrantError(f"http_{status}", status=status)
        if not envelope:
            return payload
        if payload.get("status") != "ok":
            raise QdrantError("bad_response", status=status)
        if method == "POST" and path.endswith("/points/delete?wait=true"):
            self.events.append(("delete", tuple(body["points"])))
        elif method == "PUT" and path.endswith("/points?wait=true"):
            self.events.append(("upsert", tuple(body["points"])))
        return payload["result"]


class SyntheticEmbedder:
    dimension = 4
    model = "synthetic-embedder"
    fingerprint = "legacy-synthetic-fingerprint"

    def __init__(self, events: list[tuple[str, Any]] | None = None) -> None:
        self.events = events if events is not None else []
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.fail = False

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        prepared = tuple(texts)
        self.calls.append((role, prepared))
        self.events.append(("embed", role, prepared))
        if self.fail:
            raise EmbedderError("embedding_unreachable")
        return [[1.0, 0.0, 0.0, 0.0] for _text in texts]


class ModelVectors(SyntheticEmbedder):
    """Return observably different vectors after a test mutates the model."""

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        prepared = tuple(texts)
        self.calls.append((role, prepared))
        vector = [0.0, 1.0, 0.0, 0.0] if self.model == "model-b" else [1.0, 0.0, 0.0, 0.0]
        return [list(vector) for _text in texts]


def _provider(
    tmp_path: Path,
    fake: FakeQdrant,
    embedder: SyntheticEmbedder | None = None,
    *,
    events: list[tuple[str, Any]] | None = None,
    collection: str | None = None,
    tombstones: Sequence[dict[str, Any]] = (),
) -> tuple[Any, SyntheticEmbedder]:
    chosen = embedder or SyntheticEmbedder(events)
    settings: dict[str, Any] = {
        "vault": str(tmp_path),
        "embedder": chosen,
        "tombstones": list(tombstones),
    }
    if collection is not None:
        settings["collection"] = collection
    provider = factory(settings)
    provider.client = LocalClient(fake, events)
    return provider, chosen


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SWITCH, "1")


def _markdown(path: Path, metadata: dict[str, Any], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip()
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")


def _concept(
    root: Path,
    oid: str,
    *,
    status: str = "active",
    privacy: str = "public",
    merged_into: str | None = None,
    body: str = "A deterministic synthetic definition.",
) -> None:
    _markdown(
        root / "concepts" / "Concept" / f"{oid.rsplit(':', 1)[-1]}.md",
        {
            "oid": oid,
            "class": "Concept",
            "pref_label": oid.rsplit(":", 1)[-1],
            "status": status,
            "merged_into": merged_into,
            "privacy": privacy,
            "tenant": "tenant-a",
        },
        body,
    )


def _memory_source(monkeypatch: pytest.MonkeyPatch, *items: Outgoing) -> None:
    monkeypatch.setattr(qsync, "outgoing", lambda *_args, vault_config=None: iter(items))


def _points(fake: FakeQdrant, collection: str) -> dict[str, dict[str, Any]]:
    return fake.collections[collection]["points"]


def _refs(fake: FakeQdrant, collection: str, kind: str) -> set[str]:
    return {
        point["payload"]["ref"]
        for point in _points(fake, collection).values()
        if point["payload"].get("kind") == kind
    }


def test_default_off_preserves_legacy_collection_payload_filter_and_mapping(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_source(monkeypatch, Outgoing("m-old", "tenant-a", "legacy text", "legacy-sha"))
    provider, embedder = _provider(tmp_path, fake)

    report = qsync.sync(provider)
    found = provider.search("legacy", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None)

    assert report.upserted == 1
    assert set(fake.collections) == {"memfw"}
    (point,) = _points(fake, "memfw").values()
    assert set(point["payload"]) == {"memory_id", "tenant", "vault", "embedder", "sha"}
    assert len(point["payload"]["embedder"]) == 16
    assert [candidate.ref for candidate in found] == ["m-old"]
    assert embedder.calls[-1] == ("query", ("legacy",))


def test_full_fingerprint_collection_and_instructions_reach_actual_inputs(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    monkeypatch.setenv("MEMFW_EMBEDDING_VERSION", "model-revision-37")
    monkeypatch.setenv("MEMFW_EMBEDDING_QUERY_INSTRUCTION", "query: ")
    monkeypatch.setenv("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", "document: ")
    _memory_source(monkeypatch, Outgoing("m-new", "tenant-a", "body", "new-sha"))
    provider, embedder = _provider(tmp_path, fake)
    expected = hashlib.sha256(
        b"synthetic-embedder|model-revision-37|4|query: |document: "
    ).hexdigest()

    assert qembed.canonical_fingerprint_of(embedder) == expected
    assert provider.projection_collection == f"memfw-{expected}"
    qsync.sync(provider)
    found = provider.search("needle", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None)

    assert embedder.calls == [("document", ("document: body",)), ("query", ("query: needle",))]
    assert [candidate.ref for candidate in found] == ["m-new"]
    (point,) = _points(fake, f"memfw-{expected}").values()
    assert point["payload"] == {
        "kind": "memory",
        "ref": "mem:m-new",
        "memory_id": "m-new",
        "tenant": "tenant-a",
        "vault": provider.vault_key,
        "embedder": expected,
        "sha": "new-sha",
    }


@pytest.mark.parametrize("collection", ["memfw-other-projection", "memfw"])
def test_collection_mismatch_fails_before_query_embedding_or_sync(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch, collection: str
) -> None:
    _enable(monkeypatch)
    _memory_source(monkeypatch, Outgoing("m-new", "tenant-a", "body", "new-sha"))
    provider, embedder = _provider(tmp_path, fake, collection=collection)

    with pytest.raises(ProviderUnavailable, match="embedder_mismatch"):
        provider.search("needle", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None)
    with pytest.raises(ProviderUnavailable, match="embedder_mismatch"):
        qsync.sync(provider)

    assert embedder.calls == []
    assert fake.collections == {}


def test_one_collection_mixes_kinds_without_cross_kind_deletion(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    _memory_source(monkeypatch, Outgoing("m-new", "tenant-a", "memory body", "memory-sha"))
    notes = tmp_path / "notes"
    _markdown(notes / "note.md", {"privacy": "shared", "tenant": "tenant-a"}, "# N\n\n" + "n" * 50)
    _concept(tmp_path, "concept:tool:hammer")
    provider, _embedder = _provider(tmp_path, fake)

    qsync.sync(provider)
    qsync.sync_notes(provider, notes_root=notes)
    qsync.sync_concepts(provider)
    collection = provider.projection_collection
    assert set(fake.collections) == {collection}
    assert {point["payload"]["kind"] for point in _points(fake, collection).values()} == {
        "memory",
        "note",
        "concept",
    }

    qsync.sync_notes(provider, notes_root=notes)
    qsync.sync_concepts(provider)
    assert _refs(fake, collection, "memory") == {"mem:m-new"}
    assert _refs(fake, collection, "concept") == {"concept:tool:hammer"}
    assert all(
        {"kind", "ref", "tenant", "vault", "embedder", "sha"} <= set(point["payload"])
        for point in _points(fake, collection).values()
    )


def test_note_parts_privacy_containment_and_whole_note_tombstone(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    notes = tmp_path / "notes"
    _markdown(
        notes / "course" / "long note.md",
        {"privacy": "public", "tenant": "tenant-a"},
        "# Alpha\n\n" + "a" * 1300,
    )
    _markdown(notes / "private.md", {"privacy": "local-private"}, "SECRET_PRIVATE_NOTE")
    _markdown(notes / "unknown.md", {"privacy": "unrecognised"}, "SECRET_UNKNOWN_NOTE")
    outside = tmp_path / "outside.md"
    _markdown(outside, {"privacy": "public"}, "SECRET_OUTSIDE_NOTE" + "x" * 50)
    (notes / "course").mkdir(parents=True, exist_ok=True)
    (notes / "course" / "link.md").symlink_to(outside)
    provider, embedder = _provider(tmp_path, fake)

    report = qsync.sync_notes(provider, notes_root=notes)
    collection = provider.projection_collection
    payloads = [point["payload"] for point in _points(fake, collection).values()]

    assert report.upserted == 2
    assert not any("SECRET" in text for _role, texts in embedder.calls for text in texts)
    assert {payload["parent_ref"] for payload in payloads} == {"kh:course/long%20note.md"}
    assert {payload["segment_ref"] for payload in payloads} == {"kh:course/long%20note.md#Alpha"}
    assert {payload["ref"] for payload in payloads} == {
        "note:course/long%20note.md#Alpha#1",
        "note:course/long%20note.md#Alpha#2",
    }
    assert qsync.sync_notes(provider, notes_root=notes).unchanged == 2

    tombstoned, embedder_after = _provider(
        tmp_path,
        fake,
        tombstones=[
            {
                "ref": "kh:course/long%20note.md",
                "reason": "deleted",
                "time": "2026-01-01T00:00:00Z",
            }
        ],
    )
    embedder_after.fail = True
    failed = qsync.sync_notes(tombstoned, notes_root=notes)
    assert failed.deleted == 2 and failed.remaining == 0
    assert not _points(fake, collection)


@pytest.mark.parametrize(
    ("oid", "status", "privacy", "merged"),
    [
        ("concept:tool:candidate", "candidate", "public", None),
        ("concept:tool:retired", "retired", "public", None),
        ("concept:tool:merged", "active", "public", "concept:tool:hammer"),
        ("concept:tool:private", "active", "local-private", None),
        ("concept:tool:unknown", "active", "mystery", None),
    ],
)
def test_concept_refuses_lifecycle_privacy_and_merged_records(
    tmp_path: Path,
    fake: FakeQdrant,
    monkeypatch: pytest.MonkeyPatch,
    oid: str,
    status: str,
    privacy: str,
    merged: str | None,
) -> None:
    _enable(monkeypatch)
    _concept(tmp_path, oid, status=status, privacy=privacy, merged_into=merged)
    provider, embedder = _provider(tmp_path, fake)

    report = qsync.sync_concepts(provider)

    assert report.upserted == 0 and report.remaining == 0
    assert embedder.calls == []
    assert not _points(fake, provider.projection_collection)


def test_concept_tombstone_deletes_only_that_concept(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    _concept(tmp_path, "concept:tool:hammer")
    _concept(tmp_path, "concept:tool:wedge")
    _memory_source(monkeypatch, Outgoing("m-new", "tenant-a", "memory body", "memory-sha"))
    provider, _embedder = _provider(tmp_path, fake)
    qsync.sync(provider)
    qsync.sync_concepts(provider)
    collection = provider.projection_collection

    tombstoned, _embedder = _provider(
        tmp_path,
        fake,
        tombstones=[
            {"ref": "concept:tool:hammer", "reason": "deleted", "time": "2026-01-01T00:00:00Z"}
        ],
    )
    report = qsync.sync_concepts(tombstoned)

    assert report.deleted == 1
    assert _refs(fake, collection, "concept") == {"concept:tool:wedge"}
    assert _refs(fake, collection, "memory") == {"mem:m-new"}


def test_stale_delete_precedes_failed_embedding_and_next_run_recovers(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    notes = tmp_path / "notes"
    _markdown(notes / "gone.md", {"privacy": "public"}, "# Gone\n\n" + "g" * 50)
    _markdown(notes / "change.md", {"privacy": "public"}, "# Change\n\n" + "c" * 50)
    events: list[tuple[str, Any]] = []
    provider, embedder = _provider(tmp_path, fake, events=events)
    qsync.sync_notes(provider, notes_root=notes)
    collection = provider.projection_collection
    (notes / "gone.md").unlink()
    _markdown(notes / "change.md", {"privacy": "public"}, "# Change\n\n" + "d" * 50)
    events.clear()
    embedder.fail = True

    failed = qsync.sync_notes(provider, notes_root=notes)
    assert failed.deleted == 1 and failed.remaining == 1
    assert events[0][0] == "delete" and events[1][0] == "embed"
    assert _refs(fake, collection, "note") == {"note:change.md#Change#1"}

    embedder.fail = False
    recovered = qsync.sync_notes(provider, notes_root=notes)
    assert recovered.upserted == 1 and recovered.complete
    assert qsync.sync_notes(provider, notes_root=notes).unchanged == 1


def test_chunker_moves_to_ports_with_legacy_reexport_and_no_core_dependency() -> None:
    from memfw.ports.note_chunks import chunk_note as ports_chunk
    from memfw.retrieval.note_chunks import chunk_note as legacy_chunk

    assert legacy_chunk is ports_chunk
    source = (ADAPTER_SRC / "memfw_adapter_qdrant" / "sources.py").read_text(encoding="utf-8")
    assert "memfw.core" not in source and "memfw.ontology" not in source
    ports_pyproject = (ROOT / "packages" / "memfw-ports" / "pyproject.toml").read_text("utf-8")
    assert '"../../src/memfw/ports" = "memfw_ports"' in ports_pyproject

    script = """
import sys
import types
from pathlib import Path

root = Path.cwd()
ports = types.ModuleType("memfw_ports")
ports.__path__ = [str(root / "src/memfw/ports")]
sys.modules["memfw_ports"] = ports

class Block:
    def find_spec(self, name, path=None, target=None):
        if name == "memfw" or name.startswith("memfw."):
            raise ModuleNotFoundError(name)

sys.meta_path.insert(0, Block())
sys.path.insert(0, str(root / "packages/adapters/memfw-adapter-qdrant/src"))
sys.path.insert(0, str(root / "packages/memfw-catalog-contract/src"))
from memfw_adapter_qdrant._ports import chunk_note
from memfw_adapter_qdrant.sources import concept_items, note_items
assert chunk_note("x.md", "x" * 40).chunks[0].id == "note:x.md#(root)"
assert not any(name == "memfw" or name.startswith("memfw.") for name in sys.modules)
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_new_kind_sync_is_refused_while_the_switch_is_off(
    tmp_path: Path, fake: FakeQdrant
) -> None:
    notes = tmp_path / "notes"
    _markdown(notes / "note.md", {"privacy": "public"}, "# N\n\n" + "n" * 50)
    provider, embedder = _provider(tmp_path, fake)

    with pytest.raises(QdrantError, match="fingerprint_disabled"):
        qsync.sync_notes(provider, notes_root=notes)
    with pytest.raises(QdrantError, match="fingerprint_disabled"):
        qsync.sync_concepts(provider)

    assert embedder.calls == [] and fake.collections == {}


def test_ambiguous_privacy_metadata_never_reaches_the_embedder(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "duplicate.md").write_text(
        "---\nprivacy: local-private\nprivacy: public\n---\nSECRET_DUPLICATE" + "x" * 50,
        encoding="utf-8",
    )
    _markdown(
        notes / "merge.md",
        {"privacy": "public", "tag": ["sensitivity:private"]},
        "SECRET_TAG" + "x" * 50,
    )
    provider, embedder = _provider(tmp_path, fake)

    report = qsync.sync_notes(provider, notes_root=notes)

    assert report.upserted == 0
    assert embedder.calls == []
    assert not _points(fake, provider.projection_collection)



def test_fingerprint_switch_loads_new_kind_tombstones_without_query_admission(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    monkeypatch.setenv("MEMFW_CATALOG_DB", "synthetic-catalog")
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QDRANT", raising=False)
    monkeypatch.setattr(
        qprovider,
        "_read_catalog_tombstones",
        lambda: (
            {"ref": "kh:gone.md", "reason": "deleted", "time": "2026-01-01T00:00:00Z"},
            {
                "ref": "concept:tool:gone",
                "reason": "deleted",
                "time": "2026-01-01T00:00:00Z",
            },
        ),
    )

    provider, _embedder = _provider(tmp_path, fake)

    assert {str(stone.ref) for stone in provider.tombstones} == {
        "kh:gone.md",
        "concept:tool:gone",
    }



def test_opt_in_embedder_view_is_frozen_at_provider_construction(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    monkeypatch.setenv("MEMFW_EMBEDDING_VERSION", "revision-a")
    monkeypatch.setenv("MEMFW_EMBEDDING_QUERY_INSTRUCTION", "query-a: ")
    monkeypatch.setenv("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", "document-a: ")
    _memory_source(monkeypatch, Outgoing("m-frozen", "tenant-a", "body", "frozen-sha"))
    provider, embedder = _provider(tmp_path, fake)
    expected = hashlib.sha256(
        b"synthetic-embedder|revision-a|4|query-a: |document-a: "
    ).hexdigest()
    collection = f"memfw-{expected}"
    assert provider.projection_collection == collection

    monkeypatch.setenv("MEMFW_EMBEDDING_VERSION", "revision-b")
    monkeypatch.setenv("MEMFW_EMBEDDING_QUERY_INSTRUCTION", "query-b: ")
    monkeypatch.setenv("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", "document-b: ")
    qsync.sync(provider)
    found = provider.search(
        "needle", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None
    )

    assert set(fake.collections) == {collection}
    (point,) = _points(fake, collection).values()
    assert point["payload"]["embedder"] == expected
    assert len(point["vector"]) == 4
    assert embedder.calls == [
        ("document", ("document-a: body",)),
        ("query", ("query-a: needle",)),
    ]
    assert [candidate.ref for candidate in found] == ["m-frozen"]


def test_default_off_keeps_dynamic_legacy_embedder_behavior(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_EMBEDDING_VERSION", "ignored-legacy-version")
    monkeypatch.setenv("MEMFW_EMBEDDING_QUERY_INSTRUCTION", "ignored-query: ")
    monkeypatch.setenv("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", "ignored-document: ")
    _memory_source(monkeypatch, Outgoing("m-legacy", "tenant-a", "body", "legacy-sha"))
    provider, embedder = _provider(tmp_path, fake)
    embedder.fingerprint = "changed-legacy-fingerprint"

    qsync.sync(provider)
    provider.search("needle", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None)

    assert embedder.calls == [("document", ("body",)), ("query", ("needle",))]
    (point,) = _points(fake, "memfw").values()
    assert point["payload"]["embedder"] == qembed.fingerprint_of(embedder)


def test_single_chunk_note_ref_always_has_first_part(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    notes = tmp_path / "notes"
    _markdown(notes / "single.md", {"privacy": "public"}, "# Solo\n\n" + "s" * 50)
    provider, _embedder = _provider(tmp_path, fake)

    qsync.sync_notes(provider, notes_root=notes)

    collection = provider.projection_collection
    assert _refs(fake, collection, "note") == {"note:single.md#Solo#1"}
    (point,) = _points(fake, collection).values()
    assert point["payload"]["parent_ref"] == "kh:single.md"
    assert point["payload"]["segment_ref"] == "kh:single.md#Solo"


def test_symlink_replacement_between_scan_and_read_never_reaches_embedder(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    notes = tmp_path / "notes"
    target = notes / "course" / "target.md"
    _markdown(target, {"privacy": "public"}, "# Safe\n\n" + "s" * 50)
    outside = tmp_path / "outside.md"
    _markdown(outside, {"privacy": "public"}, "# Secret\n\nTOCTOU_SECRET" + "x" * 50)
    original = qsources._contained_markdown

    def replace_after_scan(root: Path, *, missing_ok: bool, **kwargs: Any) -> Any:
        listed = tuple(original(root, missing_ok=missing_ok, **kwargs))
        target.unlink()
        target.symlink_to(outside)
        return listed

    monkeypatch.setattr(qsources, "_contained_markdown", replace_after_scan)
    provider, embedder = _provider(tmp_path, fake)

    report = qsync.sync_notes(provider, notes_root=notes)

    assert report.upserted == 0
    assert embedder.calls == []
    assert "TOCTOU_SECRET" not in repr(fake.collections)


def test_default_off_invalid_collection_restores_legacy_error_text(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as caught:
        factory(
            {
                "vault": str(tmp_path),
                "collection": "not/a/collection",
                "embedder": SyntheticEmbedder(),
            }
        )

    assert str(caught.value) == "collection must be 1-64 letters, digits, _ or -"



def test_model_b_vector_is_refused_before_sync_embedding(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    _memory_source(monkeypatch, Outgoing("m-model", "tenant-a", "body", "model-sha"))
    embedder = ModelVectors()
    embedder.model = "model-a"
    provider, _embedder = _provider(tmp_path, fake, embedder)
    embedder.model = "model-b"

    with pytest.raises(ProviderUnavailable, match="embedder_mismatch"):
        qsync.sync(provider)

    assert embedder.calls == []
    assert not _points(fake, provider.projection_collection)


def test_model_b_vector_is_refused_before_query_embedding(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    _memory_source(monkeypatch, Outgoing("m-model", "tenant-a", "body", "model-sha"))
    embedder = ModelVectors()
    embedder.model = "model-a"
    provider, _embedder = _provider(tmp_path, fake, embedder)
    qsync.sync(provider)
    collection = provider.projection_collection
    assert [point["vector"] for point in _points(fake, collection).values()] == [
        [1.0, 0.0, 0.0, 0.0]
    ]
    embedder.calls.clear()
    embedder.model = "model-b"

    with pytest.raises(ProviderUnavailable, match="embedder_mismatch"):
        provider.search("needle", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None)

    assert embedder.calls == []
    assert [point["vector"] for point in _points(fake, collection).values()] == [
        [1.0, 0.0, 0.0, 0.0]
    ]


def test_constructed_off_then_on_never_adds_instructions_to_legacy_inputs(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _memory_source(monkeypatch, Outgoing("m-legacy", "tenant-a", "body", "legacy-sha"))
    provider, embedder = _provider(tmp_path, fake)
    _enable(monkeypatch)
    monkeypatch.setenv("MEMFW_EMBEDDING_QUERY_INSTRUCTION", "late-query: ")
    monkeypatch.setenv("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", "late-document: ")

    qsync.sync(provider)
    provider.search("needle", limit=2, budget=RecallBudget(), tenant="tenant-a", as_of=None)

    assert set(fake.collections) == {"memfw"}
    assert embedder.calls == [("document", ("body",)), ("query", ("needle",))]


def test_root_ancestor_replacement_cannot_switch_to_external_tree(
    tmp_path: Path, fake: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    holder = tmp_path / "holder"
    notes = holder / "notes"
    _markdown(notes / "course" / "target.md", {"privacy": "public"}, "# Safe\n\n" + "s" * 50)
    external_holder = tmp_path / "external-holder"
    _markdown(
        external_holder / "notes" / "course" / "target.md",
        {"privacy": "public"},
        "# Secret\n\nANCESTOR_SECRET" + "x" * 50,
    )
    original = qsources._contained_markdown

    def replace_ancestor(root: Path, *, missing_ok: bool, **kwargs: Any) -> Any:
        listed = tuple(original(root, missing_ok=missing_ok, **kwargs))
        holder.rename(tmp_path / "original-holder")
        holder.symlink_to(external_holder, target_is_directory=True)
        return listed

    monkeypatch.setattr(qsources, "_contained_markdown", replace_ancestor)
    provider, embedder = _provider(tmp_path, fake)

    report = qsync.sync_notes(provider, notes_root=notes)

    assert report.upserted == 1
    assert all(
        "ANCESTOR_SECRET" not in text for _role, texts in embedder.calls for text in texts
    )
    assert _refs(fake, provider.projection_collection, "note") == {
        "note:course/target.md#Safe#1"
    }
