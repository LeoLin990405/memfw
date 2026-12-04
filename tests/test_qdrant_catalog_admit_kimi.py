"""Qdrant catalog admission and caller-supplied tombstones; fakes only."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
for source in (
    ROOT / "packages" / "adapters" / "memfw-adapter-qdrant" / "src",
    ROOT / "packages" / "memfw-catalog-contract" / "src",
):
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from memfw_adapter_qdrant import QdrantProvider, Settings  # noqa: E402
from memfw_adapter_qdrant import sync as qsync  # noqa: E402
from memfw_adapter_qdrant import vault as qvault  # noqa: E402
from memfw_adapter_qdrant._ports import MemoryFile  # noqa: E402
from memfw_adapter_qdrant.vault import Outgoing  # noqa: E402

NOW = datetime(2026, 11, 23, tzinfo=UTC)


def memory(memory_id: str, privacy: str, lifecycle: str = "active") -> MemoryFile:
    return MemoryFile(
        memory_id=memory_id,
        raw=b"",
        front={
            "title": memory_id,
            "privacy": privacy,
            "lifecycle": lifecycle,
            "tenant": "tenant-a",
        },
        body=f"body of {memory_id}",
    )


def outgoing_items(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qvault, "legacy_privacy", lambda _vault: "public")
    monkeypatch.setattr(
        qvault,
        "iter_memories",
        lambda _vault: iter(
            [
                ("public", memory("public", "public")),
                ("shared", memory("shared", "shared")),
                ("unknown", memory("unknown", "unknown")),
                ("private", memory("private", "local-private")),
                ("retired", memory("retired", "public", "retired")),
            ]
        ),
    )


def test_catalog_admit_defaults_to_legacy_outgoing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outgoing_items(monkeypatch)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QDRANT", raising=False)

    skipped: dict[str, int] = {}
    found = list(qvault.outgoing(tmp_path, frozenset({"public", "shared"}), skipped))

    assert [item.memory_id for item in found] == ["public", "shared", "retired"]
    assert skipped == {"privacy": 2}


def test_catalog_admit_opt_in_uses_off_host_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outgoing_items(monkeypatch)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QDRANT", "1")

    skipped: dict[str, int] = {}
    found = list(qvault.outgoing(tmp_path, frozenset({"public", "shared"}), skipped))

    assert [item.memory_id for item in found] == ["public", "shared"]
    assert skipped == {"privacy": 2, "retired": 1}
    assert not {"unknown", "private", "retired"} & {item.memory_id for item in found}


class FakeEmbedder:
    dimension = 2
    fingerprint = "fake-qdrant-catalog-test"

    def __init__(self, events: list[tuple[str, Any]], *, fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.seen: list[str] = []

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        assert role == "document"
        self.events.append(("embed", tuple(texts)))
        self.seen.extend(texts)
        if self.fail:
            raise RuntimeError("injected embedding failure")
        return [[1.0, 0.0] for _text in texts]


class FakeClient:
    """In-memory subset of QdrantClient.call; records mutation ordering."""

    def __init__(self, provider: QdrantProvider, events: list[tuple[str, Any]]) -> None:
        self.provider = provider
        self.events = events
        self.points: dict[str, dict[str, Any]] = {}

    def seed(self, memory_id: str) -> None:
        identifier = qsync.point_id(self.provider.vault_key, memory_id)
        self.points[identifier] = {
            "memory_id": memory_id,
            "sha": "old",
            "embedder": "old",
            "tenant": "tenant-a",
            "vault": self.provider.vault_key,
        }

    def call(self, method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        del kwargs
        if method == "GET":
            return {"config": {"params": {"vectors": {"size": 2}}}}
        if method == "POST" and path.endswith("/points/scroll"):
            return {
                "points": [
                    {"id": identifier, "payload": dict(payload)}
                    for identifier, payload in sorted(self.points.items())
                ],
                "next_page_offset": None,
            }
        if method == "POST" and path.endswith("/points/delete?wait=true"):
            identifiers = list(body["points"])
            self.events.append(("delete", tuple(identifiers)))
            for identifier in identifiers:
                self.points.pop(identifier, None)
            return {"status": "completed"}
        if method == "PUT" and path.endswith("/points?wait=true"):
            memory_ids = tuple(point["payload"]["memory_id"] for point in body["points"])
            self.events.append(("upsert", memory_ids))
            for point in body["points"]:
                self.points[str(point["id"])] = dict(point["payload"])
            return {"status": "completed"}
        raise AssertionError((method, path, body))


def provider_with_fake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tombstones: Sequence[dict[str, Any]] = (),
    fail: bool = False,
) -> tuple[QdrantProvider, FakeClient, FakeEmbedder, list[tuple[str, Any]]]:
    monkeypatch.setattr(
        qsync,
        "outgoing",
        lambda _root, _clearance, _skipped, *, vault_config=None: iter(
            [
                Outgoing("alive", "tenant-a", "alive text", "alive-sha"),
                Outgoing("gone", "tenant-a", "gone text", "gone-sha"),
            ]
        ),
    )
    events: list[tuple[str, Any]] = []
    embedder = FakeEmbedder(events, fail=fail)
    settings = Settings(vault=tmp_path, vault_id="catalog-test")
    provider = QdrantProvider(settings, embedder=embedder, tombstones=tombstones)
    client = FakeClient(provider, events)
    provider.client = client  # type: ignore[assignment]
    return provider, client, embedder, events


@pytest.mark.parametrize("reason", ["deleted", "forgotten", "private", "retired"])
def test_tombstone_deletes_before_embedding_and_never_readds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    provider, client, embedder, events = provider_with_fake(
        tmp_path,
        monkeypatch,
        tombstones=[{"ref": "mem:gone", "reason": reason, "time": NOW}],
    )
    client.seed("gone")

    report = qsync.sync(provider)

    gone_id = qsync.point_id(provider.vault_key, "gone")
    assert gone_id not in client.points
    assert {payload["memory_id"] for payload in client.points.values()} == {"alive"}
    assert embedder.seen == ["alive text"]
    assert events[0] == ("delete", (gone_id,))
    assert events[1][0] == "embed"
    assert (report.deleted, report.upserted, report.unchanged, report.remaining) == (1, 1, 0, 0)
    assert report.skipped == {"tombstone": 1}


def test_tombstone_stays_deleted_when_embedding_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client, _embedder, events = provider_with_fake(
        tmp_path,
        monkeypatch,
        tombstones=[{"ref": "mem:gone", "reason": "deleted", "time": NOW.isoformat()}],
        fail=True,
    )
    client.seed("gone")

    with pytest.raises(RuntimeError, match="injected embedding failure"):
        qsync.sync(provider)

    assert qsync.point_id(provider.vault_key, "gone") not in client.points
    assert events[0][0] == "delete" and events[1][0] == "embed"
    assert not any(event[0] == "upsert" for event in events)


def test_tombstone_reason_is_a_fixed_short_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="tombstone reason"):
        provider_with_fake(
            tmp_path,
            monkeypatch,
            tombstones=[
                {"ref": "mem:gone", "reason": "verbose free-form explanation", "time": NOW}
            ],
        )
