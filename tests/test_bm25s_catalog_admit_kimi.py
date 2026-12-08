"""Synthetic tests for the opt-in catalogue admission path in the bm25s adapter."""

from __future__ import annotations

import pickle
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "src"
CONTRACT_SRC = ROOT / "packages" / "memfw-catalog-contract" / "src"
for source in (CONTRACT_SRC, ADAPTER_SRC):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

import memfw_catalog_contract as catalog  # noqa: E402
from memfw_adapter_bm25s import store  # noqa: E402

from memfw.ports.reference._vault import MemoryFile  # noqa: E402

ENV = "MEMFW_CATALOG_ADMIT_BM25S"
CLEARANCE = frozenset({"public", "shared"})


@pytest.fixture(autouse=True)
def _synthetic_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep corpus comparisons independent of optional tokenizer dependencies."""

    monkeypatch.setattr(store, "tokenize", lambda text: text.split())
    monkeypatch.setattr(store, "hashed", lambda tokens: [f"hash:{token}" for token in tokens])


def memory(memory_id: str, **front: object) -> MemoryFile:
    values: dict[str, str | list[str]] = {
        "title": f"title {memory_id}",
        "tenant": "tenant-a",
        "privacy": "public",
        "lifecycle": "active",
        "join_status": "ok",
    }
    values.update(front)  # type: ignore[arg-type]
    return MemoryFile(
        memory_id=memory_id,
        raw=f"raw {memory_id}".encode(),
        front=values,
        body=f"body {memory_id}",
    )


def corpus_for(
    monkeypatch: pytest.MonkeyPatch,
    memories: list[tuple[str, MemoryFile | None]],
    *,
    clearance: frozenset[str] = CLEARANCE,
) -> store.Corpus:
    monkeypatch.setattr(store, "iter_memories", lambda _vault: iter(memories))
    return store.read_corpus(Path("synthetic-vault"), clearance)


def test_default_off_preserves_legacy_path_and_exact_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(store, "legacy_privacy", lambda _vault: "public")
    calls: list[MemoryFile] = []
    original_privacy_level = store.privacy_level

    def privacy_spy(item: MemoryFile, legacy: str) -> str:
        calls.append(item)
        return original_privacy_level(item, legacy)

    monkeypatch.setattr(store, "privacy_level", privacy_spy)

    def catalog_must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("catalogue admission must stay off by default")

    monkeypatch.setattr(catalog, "admit", catalog_must_not_run)
    public = memory("m-public")
    private = memory("m-private", privacy="local-private")
    result = corpus_for(
        monkeypatch,
        [("m-public", public), ("m-private", private), ("m-broken", None)],
    )

    assert result == store.Corpus(
        ids=("m-public",),
        tenants=("tenant-a",),
        tokens=(["hash:title", "hash:m-public", "hash:body", "hash:m-public"],),
        skipped={"unreadable": 1, "privacy": 1},
    )
    assert calls == [public, private]


def test_opt_in_matches_legacy_result_byte_for_byte_at_default_clearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memories = [
        ("m-public", memory("m-public")),
        ("m-shared", memory("m-shared", privacy="shared")),
        ("m-private", memory("m-private", privacy="local-private")),
        ("m-unknown", memory("m-unknown", privacy="unknown")),
        ("m-broken", None),
    ]
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(store, "legacy_privacy", lambda _vault: "public")
    before = corpus_for(monkeypatch, memories)

    monkeypatch.setenv(ENV, "1")

    def legacy_admission_must_not_run(_clearance: frozenset[str], _privacy: str) -> bool:
        raise AssertionError("the catalogue path must not use legacy admission")

    monkeypatch.setattr(store, "admits", legacy_admission_must_not_run)
    after = corpus_for(monkeypatch, memories)

    assert pickle.dumps(after) == pickle.dumps(before)


@pytest.mark.parametrize("privacy", ["unknown", "local-private"])
def test_opt_in_never_admits_unknown_or_local_private_off_host(
    monkeypatch: pytest.MonkeyPatch, privacy: str
) -> None:
    monkeypatch.setenv(ENV, "1")
    result = corpus_for(
        monkeypatch,
        [
            ("m-public", memory("m-public")),
            ("m-excluded", memory("m-excluded", privacy=privacy)),
        ],
        clearance=frozenset({"public", "shared", "local-private"}),
    )

    assert result.ids == ("m-public",)
    assert result.skipped == {"unreadable": 0, "privacy": 1}


def test_opt_in_skips_change_events_and_conserves_participant_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    participants = [
        ("m-public", memory("m-public")),
        ("m-shared", memory("m-shared", privacy="shared")),
        ("m-private", memory("m-private", privacy="local-private")),
        ("m-unknown", memory("m-unknown", privacy="unknown")),
        (
            "m-event",
            memory(
                "m-event",
                tags=["fleet_path:feedback-change-event-synthetic"],
            ),
        ),
        ("m-retired", memory("m-retired", lifecycle="retired")),
        ("m-broken", None),
    ]
    result = corpus_for(monkeypatch, participants)

    assert result.ids == ("m-public", "m-shared")
    assert result.skipped == {
        "unreadable": 1,
        "privacy": 2,
        "change_event": 1,
        "retired": 1,
    }
    assert len(result.ids) + sum(result.skipped.values()) == len(participants)


def test_opt_in_maps_frontmatter_into_object_record_and_projection_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")
    seen: list[tuple[catalog.ObjectRecord, catalog.AdmissionProfile]] = []
    original_admit = catalog.admit

    def admit_spy(
        obj: catalog.ObjectRecord, profile: catalog.AdmissionProfile
    ) -> catalog.Verdict:
        assert isinstance(obj, catalog.ObjectRecord)
        assert isinstance(profile, catalog.AdmissionProfile)
        seen.append((obj, profile))
        return original_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", admit_spy)
    item = memory(
        "m-metadata",
        source="synthetic-source",
        status="confirmed",
        privacy="shared",
        sensitivity_class="shared",
        lifecycle="active",
        superseded_by="mem:m-next",
        valid_from="2026-01-01T00:00:00Z",
        valid_to="2027-01-01T00:00:00Z",
        valid_until="2027-02-01T00:00:00Z",
        created_at="2025-12-01T00:00:00Z",
        tier="warm",
        is_stub="false",
        layer="anchor",
        version="3",
        lifecycle_join="ok",
        meta_valid_to="2027-03-01T00:00:00Z",
        join_status="ok",
        tags=["synthetic-tag"],
        type="fact",
        epistemic="observed",
        causal="none",
    )
    result = corpus_for(monkeypatch, [("m-metadata", item)])

    assert result.ids == ("m-metadata",)
    assert len(seen) == 1
    obj, profile = seen[0]
    assert str(obj.ref) == "mem:m-metadata"
    assert obj.kind == "memory"
    assert obj.tenant == "tenant-a"
    assert obj.source == "synthetic-source"
    assert obj.status == "confirmed"
    assert obj.privacy == "shared"
    assert obj.sensitivity_class == "shared"
    assert obj.lifecycle == "active"
    assert obj.superseded_by == "mem:m-next"
    assert obj.valid_from == "2026-01-01T00:00:00Z"
    assert obj.valid_to == "2027-01-01T00:00:00Z"
    assert obj.valid_until == "2027-02-01T00:00:00Z"
    assert obj.created_at == "2025-12-01T00:00:00Z"
    assert obj.tier == "warm"
    assert obj.is_stub is False
    assert obj.layer == "anchor"
    assert obj.version == 3
    assert obj.lifecycle_join == "ok"
    assert obj.meta_valid_to == "2027-03-01T00:00:00Z"
    assert obj.join_status == "ok"
    assert obj.tags == ("synthetic-tag",)
    assert obj.type == "fact"
    assert obj.epistemic == "observed"
    assert obj.causal == "none"
    assert profile.name == "projection"
    assert profile.stage == "build"
    assert profile.off_host is True
    assert profile.include_change_events is False


def test_opt_in_counts_unreadable_without_calling_admit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV, "1")

    def no_admit(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("an unreadable memory has no ObjectRecord to admit")

    monkeypatch.setattr(catalog, "admit", no_admit)
    result = corpus_for(monkeypatch, [("m-broken", None)])

    assert result.ids == ()
    assert result.skipped == {"unreadable": 1, "privacy": 0}
    assert len(result.ids) + sum(result.skipped.values()) == 1


def test_adapter_declares_catalog_contract_dependency() -> None:
    path = ROOT / "packages" / "adapters" / "memfw-adapter-bm25s" / "pyproject.toml"
    project = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "memfw-catalog-contract==0.1.0" in project["project"]["dependencies"]
