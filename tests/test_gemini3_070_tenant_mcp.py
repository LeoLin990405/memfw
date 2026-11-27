"""Canon TDD tests for Q10 (default resolve tenant) and Q2 (MCP privacy via admit()).

Contracts:
- ``catalog-store-v1`` §5 & ``catalog-v1`` §6.4: canonical vault tenant is ``""``;
  ``AdmissionProfile(stage="resolve")`` without explicit ``tenants`` admits only
  ``""`` and filters ``"fleet"`` as ``filtered_tenant``. Explicit ``tenants``
  sets remain unaffected.
- ``catalog-v1`` §4: MCP privacy clearance routes through
  ``memfw_catalog_contract.admit()``; tag classes are matched literally (no case
  folding, no trimming after the colon, empty class is ``unknown``); ``unknown``
  always fails closed under every clearance.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_CONTRACT_SRC = _ROOT / "packages" / "memfw-catalog-contract" / "src"
if _CONTRACT_SRC.is_dir() and str(_CONTRACT_SRC) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_SRC))

from memfw_catalog_contract import AdmissionProfile, ObjectRecord, admit  # noqa: E402

from memfw.core.errors import NotFoundError  # noqa: E402
from memfw.core.models import MemoryDocument  # noqa: E402
from memfw.core.repository import Repository  # noqa: E402
from memfw.index import MemoryIndex  # noqa: E402
from memfw.mcp.server import Gateway  # noqa: E402
from memfw.storage.markdown import MarkdownStorageMixin  # noqa: E402

_NOW = datetime(2026, 11, 27, tzinfo=UTC)
_NEEDLE = "synthquartzneedle"


def _resolve_record(tenant: str) -> ObjectRecord:
    return ObjectRecord(
        ref=f"mem:tenant-{tenant or 'empty'}",
        kind="memory",
        tenant=tenant,
        privacy="public",
        join_status="ok",
        lifecycle="active",
    )


# ------------------------------------------------------------------ Q10: resolve default tenants


def test_admit_resolve_default_profile_rejects_fleet_and_keeps_empty() -> None:
    profile = AdmissionProfile(name="projection", stage="resolve", now=_NOW)
    assert admit(_resolve_record(""), profile).reason is None
    assert admit(_resolve_record("fleet"), profile).reason == "filtered_tenant"
    assert admit(_resolve_record("default"), profile).reason == "filtered_tenant"
    assert admit(_resolve_record("tenant-a"), profile).reason == "filtered_tenant"


def test_admit_resolve_mapping_default_rejects_fleet() -> None:
    profile = {"name": "projection", "stage": "resolve", "now": _NOW}
    assert admit(_resolve_record(""), profile).reason is None
    assert admit(_resolve_record("fleet"), profile).reason == "filtered_tenant"


def test_admit_resolve_explicit_tenants_remain_unaffected() -> None:
    both = AdmissionProfile(
        name="projection",
        stage="resolve",
        tenants=frozenset({"", "fleet"}),
        now=_NOW,
    )
    assert admit(_resolve_record(""), both).reason is None
    assert admit(_resolve_record("fleet"), both).reason is None
    assert admit(_resolve_record("tenant-a"), both).reason == "filtered_tenant"

    fleet_only = AdmissionProfile(
        name="projection",
        stage="resolve",
        tenants=frozenset({"fleet"}),
        now=_NOW,
    )
    assert admit(_resolve_record("fleet"), fleet_only).reason is None
    assert admit(_resolve_record(""), fleet_only).reason == "filtered_tenant"

    empty_set = AdmissionProfile(
        name="projection",
        stage="resolve",
        tenants=frozenset(),
        now=_NOW,
    )
    assert admit(_resolve_record(""), empty_set).reason == "filtered_tenant"
    assert admit(_resolve_record("fleet"), empty_set).reason == "filtered_tenant"


# ------------------------------------------------------------------ Q2: MCP privacy via admit()


def _write_doc(
    root: Path,
    memory_id: str,
    *,
    privacy: str | None = "public",
    tags: tuple[str, ...] = (),
    body: str | None = None,
) -> None:
    doc = MemoryDocument(
        id=memory_id,
        title=f"Synthetic {memory_id}",
        body=body or f"{_NEEDLE} body for {memory_id}",
        tags=list(tags),
        privacy=privacy,
        created_at=_NOW,
        updated_at=_NOW,
    )
    (root / "memories").mkdir(exist_ok=True)
    path = root / "memories" / f"{memory_id}.md"
    path.write_bytes(MarkdownStorageMixin.render(doc).encode("utf-8"))


def _build_mcp_vault(root: Path) -> Path:
    repo = Repository(root)
    repo.init()
    # Positive controls
    _write_doc(root, "m-pub", privacy="public")
    _write_doc(root, "m-pub-field-case", privacy="PUBLIC")
    _write_doc(root, "m-pub-field-space", privacy=" Public ")
    _write_doc(root, "m-shared", privacy="shared")
    _write_doc(root, "m-pub-tag-shared", privacy="public", tags=("privacy:shared",))
    _write_doc(root, "m-lp", privacy="local-private")
    _write_doc(root, "m-sens-private", privacy="public", tags=("sensitivity:private",))
    _write_doc(root, "m-absent", privacy=None)
    # Q2 literal-unknown tag classes (catalog-v1 §4)
    _write_doc(root, "m-tag-badcase", privacy="public", tags=("privacy:PUBLIC",))
    _write_doc(root, "m-tag-empty", privacy="public", tags=("privacy:",))
    _write_doc(root, "m-tag-space", privacy="public", tags=("privacy: public",))
    _write_doc(root, "m-tag-shared-case", privacy="public", tags=("privacy:Shared",))
    _write_doc(root, "m-tag-lp-case", privacy="public", tags=("privacy:LOCAL-PRIVATE",))
    _write_doc(root, "m-sens-badcase", privacy="public", tags=("sensitivity:PUBLIC",))
    _write_doc(root, "m-sens-empty", privacy="public", tags=("sensitivity:",))
    _write_doc(root, "m-sens-space", privacy="public", tags=("sensitivity: public",))
    # Leading-whitespace tag around valid local-private class (§4 trims outer tag whitespace)
    _write_doc(root, "m-tag-outer-ws-lp", privacy="public", tags=("  privacy:local-private\n",))
    MemoryIndex(repo.index_path).rebuild(repo)
    return root


_UNKNOWN_TAG_IDS = {
    "m-tag-badcase",
    "m-tag-empty",
    "m-tag-space",
    "m-tag-shared-case",
    "m-tag-lp-case",
    "m-sens-badcase",
    "m-sens-empty",
    "m-sens-space",
}


@pytest.mark.parametrize("mode", ["fts", "two_stage"])
def test_mcp_public_clearance_rejects_unknown_privacy_tags(tmp_path: Path, mode: str) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance="public")
    ids = {row["id"] for row in gateway.search(_NEEDLE, limit=50, mode=mode)["results"]}
    assert {"m-pub", "m-pub-field-case", "m-pub-field-space"} <= ids
    assert ids & _UNKNOWN_TAG_IDS == set()
    assert ids & {"m-shared", "m-pub-tag-shared", "m-lp", "m-sens-private", "m-absent"} == set()
    assert "m-tag-outer-ws-lp" not in ids


@pytest.mark.parametrize("mode", ["fts", "two_stage"])
def test_mcp_public_shared_clearance_rejects_unknown_and_local_private(
    tmp_path: Path, mode: str
) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance="public,shared")
    ids = {row["id"] for row in gateway.search(_NEEDLE, limit=50, mode=mode)["results"]}
    assert {"m-pub", "m-pub-field-case", "m-shared", "m-pub-tag-shared"} <= ids
    assert ids & _UNKNOWN_TAG_IDS == set()
    assert ids & {"m-lp", "m-sens-private", "m-absent", "m-tag-outer-ws-lp"} == set()


@pytest.mark.parametrize("mode", ["fts", "two_stage"])
def test_mcp_full_clearance_still_rejects_unknown_tags(tmp_path: Path, mode: str) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance="public,shared,local-private")
    ids = {row["id"] for row in gateway.search(_NEEDLE, limit=50, mode=mode)["results"]}
    assert {"m-pub", "m-shared", "m-lp", "m-sens-private", "m-tag-outer-ws-lp"} <= ids
    assert ids & _UNKNOWN_TAG_IDS == set()


@pytest.mark.parametrize("clearance", ["public", "public,shared", "public,shared,local-private"])
@pytest.mark.parametrize(
    "bad_id",
    ["m-tag-badcase", "m-tag-empty", "m-tag-space", "m-tag-shared-case"],
)
def test_mcp_get_hides_unknown_tag_memories_as_not_found(
    tmp_path: Path, clearance: str, bad_id: str
) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance=clearance)
    with pytest.raises(NotFoundError):
        gateway.get(bad_id)
    assert gateway.get("m-pub")["id"] == "m-pub"


def test_mcp_fts_small_limit_not_crowded_out_by_unknown_tag_records(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    for i in range(4):
        _write_doc(
            root,
            f"m-bad-{i}",
            privacy="public",
            tags=("privacy:PUBLIC",),
            body=f"{_NEEDLE} {_NEEDLE} {_NEEDLE} crowded bad {i}",
        )
    for i in range(2):
        _write_doc(root, f"m-good-{i}", privacy="public", body=f"{_NEEDLE} good {i}")
    MemoryIndex(repo.index_path).rebuild(repo)
    gateway = Gateway(root, entity_enabled=False, clearance="public")
    ids = {row["id"] for row in gateway.search(_NEEDLE, limit=2, mode="fts")["results"]}
    assert ids == {"m-good-0", "m-good-1"}


def test_mcp_privacy_admits_keeps_public_change_event(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    _write_doc(
        root,
        "m-evt-pub",
        privacy="public",
        tags=("fleet_path:feedback-change-event-001",),
    )
    gateway = Gateway(root, entity_enabled=False, clearance="public")
    doc = repo.get("m-evt-pub")
    assert gateway.runtime.privacy_admits(doc) is True


def test_mcp_without_clearance_keeps_unfiltered_behavior(tmp_path: Path) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False)
    ids = {row["id"] for row in gateway.search(_NEEDLE, limit=50, mode="fts")["results"]}
    assert {"m-pub", "m-lp", "m-tag-badcase", "m-tag-empty"} <= ids


def test_mcp_privacy_admits_delegates_to_contract_admit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memfw_catalog_contract

    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance="public")
    doc = Repository(root).get("m-tag-badcase")
    calls: list[Any] = []
    real_admit = memfw_catalog_contract.admit

    def spy(obj: Any, profile: Any) -> Any:
        calls.append((obj, profile))
        return real_admit(obj, profile)

    monkeypatch.setattr(memfw_catalog_contract, "admit", spy)
    assert gateway.runtime.privacy_admits(doc) is False
    assert len(calls) == 1


def test_admit_privacy_values_rejects_bare_string_tags_and_handles_tag_matrix() -> None:
    from types import SimpleNamespace

    from memfw.core.catalog_admit import admit_document_privacy, contract_privacy_band

    bare = SimpleNamespace(
        privacy="public", tags="privacy:local-private", top_level_sensitivity=None
    )
    assert (
        admit_document_privacy(bare, clearance=frozenset({"public"}), legacy_privacy="public")
        is False
    )
    assert (
        contract_privacy_band("public", ["privacy:private"], legacy_privacy="public") == "unknown"
    )
    assert (
        contract_privacy_band("public", ["sensitivity:private"], legacy_privacy="public")
        == "local-private"
    )
    assert contract_privacy_band("public", ["privacy:none"], legacy_privacy="public") == "public"
    assert contract_privacy_band("public", ["privacy:null"], legacy_privacy="public") == "public"
    assert contract_privacy_band("public", ["privacy:fleet"], legacy_privacy="public") == "shared"
    # One-shot generator / iterator tags must not be exhausted across calls (fail-closed).
    assert (
        contract_privacy_band(
            "public", (t for t in ["privacy:PUBLIC"]), legacy_privacy="local-private"
        )
        == "unknown"
    )
    assert (
        contract_privacy_band(
            "public", (t for t in ["privacy:local-private"]), legacy_privacy="local-private"
        )
        == "local-private"
    )
    assert contract_privacy_band("public", {"privacy:public": 1}, legacy_privacy="public") == (
        "unknown"
    )


def test_mcp_fleet_compat_rejects_unknown_privacy_tags(tmp_path: Path) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance="public", fleet_compat=True)
    handlers = gateway.handlers()
    found = handlers["memory_search"]({"query": _NEEDLE, "limit": 50})
    ids = {row["id"] for row in found["results"]}
    assert "m-pub" in ids
    assert ids & _UNKNOWN_TAG_IDS == set()
    for bad_id in ("m-tag-badcase", "m-tag-empty", "m-tag-space", "m-tag-shared-case"):
        with pytest.raises((FileNotFoundError, NotFoundError)):
            handlers["memory_get"]({"memory_id": bad_id})
    status_full = Gateway(
        root, entity_enabled=False, clearance="public,shared,local-private", fleet_compat=True
    ).handlers()["memory_search"]({"query": _NEEDLE, "limit": 50})
    assert {row["id"] for row in status_full["results"]} & _UNKNOWN_TAG_IDS == set()


def test_mcp_cards_reject_unknown_tag_source_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _build_mcp_vault(tmp_path / "vault")
    repo = Repository(root)
    repo.create_knowledge_card(
        "card-bad",
        "insight",
        f"{_NEEDLE} card statement from unknown tag",
        ["m-tag-badcase"],
    )
    repo.create_knowledge_card(
        "card-good",
        "insight",
        f"{_NEEDLE} card statement from public memory",
        ["m-pub"],
    )
    gateway = Gateway(root, entity_enabled=False, clearance="public")
    with pytest.raises(NotFoundError):
        gateway.card_read("card-bad")
    assert gateway.card_read("card-good")["card_id"] == "card-good"
    monkeypatch.setenv("MEMFW_KNOWLEDGE_CARDS", "1")
    search_res = gateway.search(_NEEDLE, limit=50, mode="fts")
    card_ids = {card["card_id"] for card in search_res.get("cards", [])}
    assert "card-bad" not in card_ids


def test_off_host_embedder_refuses_unknown_privacy_tags(tmp_path: Path) -> None:
    from memfw.memory_hybrid import MemoryHybridRetriever

    class _FakeOffHostEmbedder:
        endpoint = "https://api.example.com/v1/embeddings"

        def __init__(self) -> None:
            self.seen: list[str] = []

        def embed(self, texts: list[str]) -> list[list[float]]:
            self.seen.extend(texts)
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    root = _build_mcp_vault(tmp_path / "vault")
    repo = Repository(root)
    emb = _FakeOffHostEmbedder()
    retriever = MemoryHybridRetriever(repo, embedder=emb, embedding_allow_remote=False)
    for bad_id in ("m-tag-badcase", "m-tag-empty", "m-tag-space", "m-tag-shared-case"):
        assert retriever._embeddable(root / "memories" / f"{bad_id}.md") is False
    assert retriever._embeddable(root / "memories" / "m-pub.md") is True

    gateway = Gateway(root, entity_enabled=False, embedder=emb, clearance="public")
    gateway.remember(
        f"{_NEEDLE} secret offhost remember",
        "Remember Bad Tag",
        tags=["privacy:PUBLIC"],
        privacy="public",
    )
    assert emb.seen == []


def test_mcp_two_stage_and_hybrid_small_limit_not_crowded_out(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    for i in range(4):
        _write_doc(
            root,
            f"m-bad-{i}",
            privacy="public",
            tags=("privacy:PUBLIC",),
            body=f"{_NEEDLE} {_NEEDLE} {_NEEDLE} crowded bad {i}",
        )
    for i in range(2):
        _write_doc(root, f"m-good-{i}", privacy="public", body=f"{_NEEDLE} good {i}")
    MemoryIndex(repo.index_path).rebuild(repo)
    gateway = Gateway(root, entity_enabled=False, clearance="public")
    for mode in ("two_stage", "hybrid"):
        ids = {row["id"] for row in gateway.search(_NEEDLE, limit=2, mode=mode)["results"]}
        assert ids == {"m-good-0", "m-good-1"}, mode


def test_notes_segment_resolver_rejects_unknown_privacy_tags(tmp_path: Path) -> None:
    from memfw.recall.builtin import NotesSegmentResolver

    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    resolver = NotesSegmentResolver(
        notes_root,
        tmp_path / "notes.sqlite3",
        clearance=frozenset({"public", "shared"}),
    )
    bad = "---\nprivacy: public\ntags:\n  - privacy:PUBLIC\n---\n\nbody\n"
    good = "---\nprivacy: public\ntags:\n  - privacy:public\n---\n\nbody\n"
    assert resolver._level(bad) == "unknown"
    assert resolver._level(good) == "public"
