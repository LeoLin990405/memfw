"""Runtime end-to-end catalog tombstones for provider/resolver memory hits."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from memfw.ports import Availability, Candidate
from memfw.recall import MemoryMeta, ProviderConfig
from memfw.recall import policy as policy_module
from memfw.recall.resolve import Resolution
from memfw.runtime.recall_wiring import RecallWiring
from memfw.runtime.runtime import Runtime


def _meta() -> MemoryMeta:
    return MemoryMeta(
        memory_id="m1",
        tenant="",
        source="manual",
        privacy="none",
        status="confirmed",
        lifecycle="active",
    )


class _Provider:
    name = "synthetic"
    lexical = True

    @staticmethod
    def available() -> Availability:
        return Availability.ok()

    @staticmethod
    def search(*args: object, **kwargs: object) -> list[Candidate]:
        del args, kwargs
        return [Candidate("m1", "memory_id", 1.0, "synthetic", 1)]


class _Resolver:
    @staticmethod
    def resolve(refs: object) -> dict[str, Resolution]:
        del refs
        return {"m1": Resolution("m1", _meta())}


def _runtime_with_synthetic_recall(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> tuple[Runtime, SimpleNamespace]:
    runtime = Runtime(
        root,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
        context_cache=False,
        record_access=False,
    )
    repository = SimpleNamespace(root=root, get=lambda memory_id: SimpleNamespace())
    monkeypatch.setattr(
        runtime,
        "_two_stage_providers",
        lambda root, **kwargs: ([_Provider()], {"synthetic": ProviderConfig()}),
    )
    monkeypatch.setattr(runtime, "recall_adapters", lambda repository, taken=(): ())
    monkeypatch.setattr(runtime, "recall_wiring", lambda repository: RecallWiring())
    monkeypatch.setattr(runtime, "configured_lifecycle", lambda repository: None)
    monkeypatch.setattr(
        "memfw.recall.builtin.default_resolvers",
        lambda root, **kwargs: {"memory_id": _Resolver()},
    )
    monkeypatch.setattr("memfw.recall.builtin.document_meta", lambda document, lifecycle: _meta())
    monkeypatch.setattr("memfw.recall.builtin.open_question_labels_for", lambda *args, **kwargs: {})
    return runtime, repository


def _catalog(path: Path, *, tombstone: bool) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, PRIMARY KEY (ref, time))"
        )
        if tombstone:
            connection.execute(
                "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
                ("mem:m1", "deleted", "2026-11-23T12:00:00+00:00"),
            )


def _recall(runtime: Runtime, repository: SimpleNamespace) -> Any:
    return runtime.recall(
        repository,  # type: ignore[arg-type]
        "synthetic",
        limit=10,
        policy_name="strict",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )


def test_public_valid_document_with_active_tombstone_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.db"
    _catalog(database, tombstone=True)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_RECALL", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    runtime, repository = _runtime_with_synthetic_recall(monkeypatch, tmp_path)
    calls: list[dict[str, object]] = []
    real_catalog = policy_module.catalog_evaluate

    def catalog_spy(
        meta: MemoryMeta | None, policy: object, *, now: object, tombstone: object = None
    ) -> Any:
        calls.append({"meta": meta, "tombstone": tombstone})
        return real_catalog(meta, policy, now=now, tombstone=tombstone)  # type: ignore[arg-type]

    monkeypatch.setattr(policy_module, "catalog_evaluate", catalog_spy)
    outcome = _recall(runtime, repository)

    assert outcome.result.ids == []
    assert outcome.result.metrics.dropped == {"tombstone": 1}
    assert len(calls) == 1  # the coordinator's first admission rejects before fusion
    assert calls[0]["tombstone"] == {
        "ref": "mem:m1",
        "reason": "deleted",
        "time": "2026-11-23T12:00:00+00:00",
    }


def test_no_tombstone_passes_none_to_first_and_final_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.db"
    _catalog(database, tombstone=False)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_RECALL", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    runtime, repository = _runtime_with_synthetic_recall(monkeypatch, tmp_path)
    calls: list[object] = []
    real_catalog = policy_module.catalog_evaluate

    def catalog_spy(
        meta: MemoryMeta | None, policy: object, *, now: object, tombstone: object = None
    ) -> Any:
        calls.append(tombstone)
        return real_catalog(meta, policy, now=now, tombstone=tombstone)  # type: ignore[arg-type]

    monkeypatch.setattr(policy_module, "catalog_evaluate", catalog_spy)
    outcome = _recall(runtime, repository)

    assert outcome.result.ids == ["m1"]
    assert calls == [None, None]


def test_catalog_read_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_RECALL", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.db"))
    runtime, repository = _runtime_with_synthetic_recall(monkeypatch, tmp_path)

    outcome = _recall(runtime, repository)

    assert outcome.result.ids == []
    assert outcome.result.metrics.dropped == {"missing_meta": 1}


def test_default_off_preserves_legacy_behavior_with_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.db"
    _catalog(database, tombstone=True)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_RECALL", raising=False)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    runtime, repository = _runtime_with_synthetic_recall(monkeypatch, tmp_path)

    outcome = _recall(runtime, repository)

    assert outcome.result.ids == ["m1"]
