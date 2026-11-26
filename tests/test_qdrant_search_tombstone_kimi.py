"""Qdrant primary recall must reject the latest active catalog tombstones."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Mapping, Sequence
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

import memfw_adapter_qdrant.provider as provider_module  # noqa: E402
import memfw_catalog_contract as catalog  # noqa: E402
from memfw_adapter_qdrant import QdrantProvider  # noqa: E402

from memfw.ports import ProviderUnavailable, RecallBudget  # noqa: E402
from memfw.recall import Coordinator, FilterPolicy, MemoryMeta, Resolution  # noqa: E402

IDS = ("gone", "kept")


@pytest.fixture(autouse=True)
def _isolate_qdrant_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QDRANT", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)


class _FakeEmbedder:
    dimension = 2
    fingerprint = "qdrant-search-tombstone-test"

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        assert role == "query"
        return [[1.0, 0.0] for _text in texts]


class _FakeQdrantClient:
    def __init__(self) -> None:
        self.calls = 0

    def call(self, method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        del kwargs
        if method == "GET" and path == "/":
            return {"version": provider_module.SERVER_VERSION}
        if method == "GET" and path.endswith("/exists"):
            return {"exists": True}
        assert method == "POST"
        assert path.endswith("/points/query")
        filters = {item["key"]: item["match"]["value"] for item in body["filter"]["must"]}
        self.calls += 1
        return {
            "points": [
                {
                    "score": 1.0 - index * 0.1,
                    "payload": {
                        "memory_id": memory_id,
                        "tenant": filters["tenant"],
                        "vault": filters["vault"],
                        "embedder": filters["embedder"],
                    },
                }
                for index, memory_id in enumerate(IDS)
            ]
        }


class _Resolver:
    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {
            ref: Resolution(
                ref,
                MemoryMeta(
                    memory_id=ref,
                    tenant="",
                    source="manual",
                    privacy="none",
                    status="confirmed",
                    lifecycle="active",
                ),
            )
            for ref in refs
            if ref in IDS
        }


def _provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[QdrantProvider, _FakeQdrantClient]:
    (tmp_path / "vault.yaml").write_text("{}\n", encoding="utf-8")
    client = _FakeQdrantClient()
    monkeypatch.setattr(provider_module, "QdrantClient", lambda *_args, **_kwargs: client)
    provider = provider_module.factory({"vault": str(tmp_path), "embedder": _FakeEmbedder()})
    return provider, client


def _database(
    path: Path,
    *,
    rows: Sequence[tuple[str, str, str]] = (
        ("mem:gone", "deleted", "2026-01-01T00:00:00Z"),
        ("mem:gone", "forgotten", "2026-02-01T00:00:00Z"),
    ),
) -> Path:
    database = path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, "
            "PRIMARY KEY (ref, time, reason))"
        )
        connection.executemany("INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)", rows)
    return database


def _add_tombstone(database: Path, ref: str, reason: str, stamp: str) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            (ref, reason, stamp),
        )


def _enable(monkeypatch: pytest.MonkeyPatch, database: Path) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QDRANT", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))


def _refs(provider: QdrantProvider) -> list[str]:
    return [
        candidate.ref
        for candidate in provider.search(
            "q", limit=10, budget=RecallBudget(timeout_seconds=5), tenant="", as_of=None
        )
    ]


def test_provider_uses_read_only_latest_tombstones_and_unified_object_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path, monkeypatch)
    database = _database(tmp_path)
    _enable(monkeypatch, database)
    before = database.stat().st_mtime_ns
    seen: dict[str, catalog.ObjectRecord] = {}
    real_admit = catalog.admit

    def admit_spy(obj: catalog.ObjectRecord, profile: catalog.AdmissionProfile) -> catalog.Verdict:
        assert isinstance(obj, catalog.ObjectRecord)
        seen[str(obj.ref)] = obj
        return real_admit(obj, profile)

    monkeypatch.setattr(catalog, "admit", admit_spy)

    assert _refs(provider) == ["kept"]
    assert client.calls == 1
    assert database.stat().st_mtime_ns == before
    assert seen["mem:gone"].tombstone is not None
    assert seen["mem:gone"].tombstone.reason == "forgotten"
    assert seen["mem:kept"].tombstone is None


def test_tombstone_added_after_factory_construction_is_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path, rows=())
    _enable(monkeypatch, database)
    provider, client = _provider(tmp_path, monkeypatch)
    assert provider.tombstones == ()

    _add_tombstone(database, "mem:gone", "deleted", "2026-03-01T00:00:00Z")

    assert _refs(provider) == ["kept"]
    assert client.calls == 1


def test_coordinator_ids_exclude_tombstone_and_keep_normal_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, _client = _provider(tmp_path, monkeypatch)
    _enable(monkeypatch, _database(tmp_path))
    coordinator = Coordinator([provider], resolvers={"memory_id": _Resolver()})

    result = coordinator.search("q", limit=10, policy=FilterPolicy())

    assert result.ids == ["kept"]
    assert result.labels.degraded == {}


def test_catalog_read_failure_fails_provider_and_coordinator_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path, monkeypatch)
    _enable(monkeypatch, tmp_path / "missing.sqlite3")

    with pytest.raises(ProviderUnavailable, match="catalog_admission_unavailable"):
        _refs(provider)
    assert client.calls == 0

    result = Coordinator([provider], resolvers={"memory_id": _Resolver()}).search(
        "q", limit=10, policy=FilterPolicy()
    )
    assert result.ids == []
    assert result.labels.degraded == {"qdrant": "unavailable"}
    assert client.calls == 0


def test_default_off_never_reads_catalog_and_preserves_legacy_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path, monkeypatch)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))

    def unexpected_read(contract: Any) -> dict[str, Any]:
        raise AssertionError(f"legacy Qdrant read catalog tombstones: {contract}")

    monkeypatch.setattr(provider_module, "_catalog_tombstones", unexpected_read)

    assert _refs(provider) == ["gone", "kept"]
    assert client.calls == 1
