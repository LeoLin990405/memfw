"""QMD primary recall must reject active catalog tombstones when opted in."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_SRC = ROOT / "packages" / "memfw-catalog-contract" / "src"
if str(CONTRACT_SRC) not in sys.path:
    sys.path.insert(0, str(CONTRACT_SRC))

import memfw_adapter_qmd.provider as provider_module  # noqa: E402
import memfw_catalog_contract as catalog  # noqa: E402
from memfw_adapter_qmd.provider import MemorySettings, QmdMemoryProvider  # noqa: E402

from memfw.ports import ProviderUnavailable, RecallBudget  # noqa: E402
from memfw.recall import Coordinator, FilterPolicy, MemoryMeta, Resolution  # noqa: E402

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
IDS = ("deleted", "kept")


@pytest.fixture(autouse=True)
def _isolate_qmd_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)


class _FakeQmdClient:
    def __init__(self) -> None:
        self.calls = 0

    def call_tool(self, name: str, arguments: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        del deadline
        assert name == "query"
        assert arguments["collections"] == ["memfw-memory"]
        self.calls += 1
        return {
            "structuredContent": {
                "results": [
                    {
                        "file": f"memfw-memory/memories/{memory_id}.md",
                        "score": 1.0 - index * 0.1,
                        "line": 1,
                    }
                    for index, memory_id in enumerate(IDS)
                ]
            }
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


def _legacy_manifest(path: Path) -> Path:
    manifest = path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tree": "legacy-tree",
                "generated_at_utc": NOW.isoformat(),
                "lifecycle_source_status": "ok",
                "documents": [
                    {
                        "id": memory_id,
                        "path": f"memories/{memory_id}.md",
                        "meta": {
                            "privacy_class": "none",
                            "tenant": "",
                            "lifecycle": "active",
                        },
                    }
                    for memory_id in IDS
                ],
            }
        ),
        encoding="utf-8",
    )
    return manifest


def _provider(tmp_path: Path) -> tuple[QmdMemoryProvider, _FakeQmdClient]:
    client = _FakeQmdClient()
    settings = MemorySettings.from_mapping(
        {
            "endpoint": "http://127.0.0.1:8181/mcp",
            "manifest": str(_legacy_manifest(tmp_path)),
        }
    )
    return QmdMemoryProvider(settings, client=client), client  # type: ignore[arg-type]


def _database(path: Path) -> Path:
    database = path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, "
            "PRIMARY KEY (ref, time, reason))"
        )
        connection.executemany(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            [
                ("mem:deleted", "deleted", "2026-01-01T00:00:00Z"),
                ("mem:deleted", "forgotten", "2026-02-01T00:00:00Z"),
            ],
        )
    return database


def _enable(monkeypatch: pytest.MonkeyPatch, database: Path) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))


def _refs(provider: QmdMemoryProvider) -> list[str]:
    return [
        candidate.ref
        for candidate in provider.search(
            "q", limit=10, budget=RecallBudget(timeout_seconds=5), tenant="", as_of=None
        )
    ]


def test_provider_uses_read_only_tombstones_and_unified_object_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path)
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
    assert seen["mem:deleted"].tombstone is not None
    assert seen["mem:deleted"].tombstone.reason == "forgotten"
    assert seen["mem:kept"].tombstone is None


def test_coordinator_ids_exclude_tombstone_and_keep_normal_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, _client = _provider(tmp_path)
    _enable(monkeypatch, _database(tmp_path))
    coordinator = Coordinator([provider], resolvers={"memory_id": _Resolver()})

    result = coordinator.search("q", limit=10, policy=FilterPolicy())

    assert result.ids == ["kept"]
    assert result.labels.degraded == {}


def test_catalog_read_failure_fails_provider_and_coordinator_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path)
    _enable(monkeypatch, tmp_path / "missing.sqlite3")

    with pytest.raises(ProviderUnavailable, match="catalog_admission_unavailable"):
        _refs(provider)
    assert client.calls == 0

    result = Coordinator([provider], resolvers={"memory_id": _Resolver()}).search(
        "q", limit=10, policy=FilterPolicy()
    )
    assert result.ids == []
    assert result.labels.degraded == {"qmd": "unavailable"}
    assert client.calls == 0


def test_default_off_never_reads_catalog_and_preserves_legacy_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))

    def unexpected_read(contract: Any) -> dict[str, Any]:
        raise AssertionError(f"legacy QMD read catalog tombstones: {contract}")

    monkeypatch.setattr(provider_module, "_catalog_tombstones", unexpected_read)

    assert _refs(provider) == ["deleted", "kept"]
    assert client.calls == 1


def test_concurrent_searches_keep_independent_catalog_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path)
    _enable(monkeypatch, _database(tmp_path))
    a_calling = threading.Event()
    b_admission = threading.Event()
    allow_a = threading.Event()
    allow_b = threading.Event()
    real_admission = provider_module._catalog_admission
    real_call_tool = client.call_tool

    def controlled_admission(tenant: str) -> Any:
        if threading.current_thread().name == "search-b":
            b_admission.set()
            assert allow_b.wait(5)
        return real_admission(tenant)

    def controlled_call_tool(
        name: str, arguments: dict[str, Any], *, deadline: float
    ) -> dict[str, Any]:
        if threading.current_thread().name == "search-a":
            a_calling.set()
            assert allow_a.wait(5)
        return real_call_tool(name, arguments, deadline=deadline)

    monkeypatch.setattr(provider_module, "_catalog_admission", controlled_admission)
    monkeypatch.setattr(client, "call_tool", controlled_call_tool)
    results: dict[str, list[str]] = {}
    contexts: dict[str, Any] = {}
    errors: list[Exception] = []

    def run(name: str) -> None:
        try:
            results[name] = _refs(provider)
        except Exception as exc:
            errors.append(exc)
        finally:
            contexts[name] = provider._catalog.get()

    first = threading.Thread(name="search-a", target=run, args=("a",))
    second = threading.Thread(name="search-b", target=run, args=("b",))
    first.start()
    try:
        assert a_calling.wait(5)
        second.start()
        assert b_admission.wait(5)
    finally:
        allow_a.set()
        allow_b.set()
    first.join(5)
    second.join(5)

    assert not first.is_alive() and not second.is_alive()
    assert not errors, errors
    assert results == {"a": ["kept"], "b": ["kept"]}
    assert contexts == {"a": None, "b": None}


def test_catalog_context_is_reset_after_transport_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, client = _provider(tmp_path)
    _enable(monkeypatch, _database(tmp_path))

    def fail_call_tool(name: str, arguments: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        del name, arguments, deadline
        raise RuntimeError("synthetic transport failure")

    monkeypatch.setattr(client, "call_tool", fail_call_tool)

    with pytest.raises(RuntimeError, match="synthetic transport failure"):
        _refs(provider)
    assert provider._catalog.get() is None
