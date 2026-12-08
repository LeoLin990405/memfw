"""Catalog tombstones must reach Qdrant through its factory and CLI; no network."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Sequence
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
from memfw_adapter_qdrant import provider as qprovider  # noqa: E402
from memfw_adapter_qdrant import sync as qsync  # noqa: E402
from memfw_adapter_qdrant.cli import main as cli_main  # noqa: E402
from memfw_adapter_qdrant.vault import Outgoing, points_key  # noqa: E402

TOMBSTONES = (
    ("mem:gone-public", "deleted", "2026-01-01T00:00:00Z"),
    ("mem:gone-public", "forgotten", "2026-02-01T00:00:00Z"),
    ("mem:gone-retired", "retired", "2026-01-01T00:00:00Z"),
)


@pytest.fixture(autouse=True)
def _catalog_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


class FakeEmbedder:
    dimension = 2
    fingerprint = "qdrant-tombstone-factory-test"

    def __init__(self, events: list[tuple[str, Any]]) -> None:
        self.events = events
        self.seen: list[str] = []

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        assert role == "document"
        self.events.append(("embed", tuple(texts)))
        self.seen.extend(texts)
        return [[1.0, 0.0] for _text in texts]


class FakeClient:
    def __init__(self, vault_key: str, events: list[tuple[str, Any]]) -> None:
        self.vault_key = vault_key
        self.events = events
        self.points: dict[str, dict[str, Any]] = {}

    def seed(self, memory_id: str) -> None:
        identifier = qsync.point_id(self.vault_key, memory_id)
        self.points[identifier] = {
            "memory_id": memory_id,
            "sha": "old",
            "embedder": "old",
            "tenant": "tenant-a",
            "vault": self.vault_key,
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


def write_catalog(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, PRIMARY KEY (ref, time))"
        )
        connection.executemany(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)", TOMBSTONES
        )


def fake_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeClient, FakeEmbedder, list[tuple[str, Any]]]:
    events: list[tuple[str, Any]] = []
    client = FakeClient(points_key(tmp_path), events)
    embedder = FakeEmbedder(events)
    monkeypatch.setattr(qprovider, "QdrantClient", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(
        qsync,
        "outgoing",
        lambda _root, _clearance, _skipped, *, vault_config=None: iter(
            [
                Outgoing("alive", "tenant-a", "alive text", "alive-sha"),
                Outgoing("gone-public", "tenant-a", "public text", "public-sha"),
                Outgoing("gone-retired", "tenant-a", "retired text", "retired-sha"),
            ]
        ),
    )
    monkeypatch.setattr(qsync, "_projection_registration", lambda *args, **kwargs: None)
    return client, embedder, events


def assert_tombstones_stay_deleted(
    client: FakeClient, embedder: FakeEmbedder, events: list[tuple[str, Any]], report: Any
) -> None:
    identifiers = {
        qsync.point_id(client.vault_key, "gone-public"),
        qsync.point_id(client.vault_key, "gone-retired"),
    }
    assert identifiers.isdisjoint(client.points)
    assert {payload["memory_id"] for payload in client.points.values()} == {"alive"}
    assert embedder.seen == ["alive text"]
    assert events[0][0] == "delete" and set(events[0][1]) == identifiers
    assert events[1][0] == "embed"
    assert events[2] == ("upsert", ("alive",))
    counts = report if isinstance(report, dict) else report.as_dict()
    assert tuple(counts[key] for key in ("deleted", "upserted", "unchanged", "remaining")) == (
        2,
        1,
        0,
        0,
    )
    assert counts["skipped"] == {"tombstone": 2}


def test_factory_loads_every_catalog_tombstone_and_prevents_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.sqlite3"
    write_catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QDRANT", "1")
    client, embedder, events = fake_backend(tmp_path, monkeypatch)
    client.seed("gone-public")
    client.seed("gone-retired")
    before = database.stat().st_mtime_ns

    provider = qprovider.factory({"vault": str(tmp_path), "embedder": embedder})

    assert database.stat().st_mtime_ns == before
    assert [(str(stone.ref), stone.reason) for stone in provider.tombstones] == [
        (ref, reason) for ref, reason, _time in TOMBSTONES
    ]
    report = qsync.sync(provider)
    assert_tombstones_stay_deleted(client, embedder, events, report)


def test_cli_loads_catalog_tombstones_and_prevents_resurrection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "catalog.sqlite3"
    write_catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QDRANT", "1")
    client, embedder, events = fake_backend(tmp_path, monkeypatch)
    client.seed("gone-public")
    client.seed("gone-retired")
    monkeypatch.setattr(qprovider, "embedder_from_env", lambda **_kwargs: embedder)

    assert cli_main(["sync", "--vault", str(tmp_path)]) == 0

    report = json.loads(capsys.readouterr().out)
    assert_tombstones_stay_deleted(client, embedder, events, report)


def test_empty_tombstones_and_sync_do_not_need_the_optional_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, embedder, _events = fake_backend(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "memfw_catalog_contract", None)
    monkeypatch.setitem(sys.modules, "memfw_catalog", None)
    monkeypatch.setitem(sys.modules, "memfw_catalog.registration", None)

    for empty in (None, [], ()):
        assert qprovider._checked_tombstones(empty) == ()
    provider = QdrantProvider(Settings(vault=tmp_path), embedder=embedder)
    assert qprovider.factory(
        {"vault": str(tmp_path), "embedder": embedder, "tombstones": []}
    ).tombstones == ()

    report = qsync.sync(provider)

    assert report.upserted == 3 and report.complete
    assert len(client.points) == 3


def test_factory_and_cli_fail_closed_when_catalog_cannot_be_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QDRANT", "1")

    with pytest.raises(ValueError, match="catalog tombstones"):
        qprovider.factory({"vault": str(tmp_path)})
    assert cli_main(["sync", "--vault", str(tmp_path)]) == 2
    assert "catalog tombstones" in capsys.readouterr().err


def test_catalog_tombstones_are_not_loaded_when_qdrant_switch_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.sqlite3"
    write_catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QDRANT", raising=False)

    provider = qprovider.factory({"vault": str(tmp_path), "embedder": object()})
    assert provider.tombstones == ()

    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))
    provider = qprovider.factory({"vault": str(tmp_path), "embedder": object()})
    assert provider.tombstones == ()
