"""Regression tests for L0-effective privacy in opt-in bm25s catalogue admission."""

from __future__ import annotations

import pickle
import sys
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
PRIVATE_IDS = {
    "m-null",
    "m-empty",
    "m-tag-private",
    "m-mixed-tags",
    "m-unknown-tag",
}


@pytest.fixture(autouse=True)
def _synthetic_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "tokenize", lambda text: text.split())
    monkeypatch.setattr(store, "hashed", lambda tokens: [f"hash:{token}" for token in tokens])


def memory(memory_id: str, **front: object) -> MemoryFile:
    values: dict[str, object] = {
        "title": f"title {memory_id}",
        "tenant": "tenant-a",
        "privacy": "public",
        "lifecycle": "active",
        "join_status": "ok",
    }
    values.update(front)
    return MemoryFile(
        memory_id=memory_id,
        raw=f"raw {memory_id}".encode(),
        front=values,
        body=f"body {memory_id}",
    )


def participants() -> list[tuple[str, MemoryFile]]:
    missing = memory("m-missing")
    missing.front.pop("privacy")
    return [
        ("m-public", memory("m-public")),
        ("m-missing", missing),
        ("m-null", memory("m-null", privacy=None)),
        ("m-empty", memory("m-empty", privacy="")),
        ("m-tag-private", memory("m-tag-private", tags=["privacy:local-private"])),
        (
            "m-mixed-tags",
            memory("m-mixed-tags", tags=["privacy:shared", "privacy:local-private"]),
        ),
        ("m-unknown-tag", memory("m-unknown-tag", tags=["privacy:unknown-value"])),
        ("m-shared-tag", memory("m-shared-tag", tags=["privacy:shared"])),
        ("m-shared-field", memory("m-shared-field", privacy="shared")),
    ]


def corpus_for(
    monkeypatch: pytest.MonkeyPatch,
    memories: list[tuple[str, MemoryFile]],
) -> store.Corpus:
    monkeypatch.setattr(store, "iter_memories", lambda _vault: iter(memories))
    return store.read_corpus(Path("synthetic-vault"), CLEARANCE)


@pytest.mark.parametrize(
    ("legacy", "expected_ids"),
    [
        (
            "local-private",
            ("m-public", "m-shared-tag", "m-shared-field"),
        ),
        (
            "public",
            ("m-public", "m-missing", "m-shared-tag", "m-shared-field"),
        ),
    ],
)
def test_opt_in_matches_legacy_effective_privacy_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch, legacy: str, expected_ids: tuple[str, ...]
) -> None:
    monkeypatch.setattr(store, "legacy_privacy", lambda _vault: legacy)
    memories = participants()

    monkeypatch.delenv(ENV, raising=False)
    before = corpus_for(monkeypatch, memories)
    monkeypatch.setenv(ENV, "1")
    after = corpus_for(monkeypatch, memories)

    assert before.ids == expected_ids
    assert after.ids == expected_ids
    assert PRIVATE_IDS.isdisjoint(after.ids)
    if legacy == "local-private":
        assert "m-missing" not in after.ids
    assert pickle.dumps(after) == pickle.dumps(before)


def test_default_off_is_byte_identical_and_never_calls_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "legacy_privacy", lambda _vault: "local-private")

    def catalog_must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("catalogue admission must remain opt-in")

    monkeypatch.setattr(catalog, "admit", catalog_must_not_run)
    memories = participants()
    monkeypatch.delenv(ENV, raising=False)
    expected = corpus_for(monkeypatch, memories)

    for value in ("", "0", "true"):
        monkeypatch.setenv(ENV, value)
        actual = corpus_for(monkeypatch, memories)
        assert pickle.dumps(actual) == pickle.dumps(expected)
