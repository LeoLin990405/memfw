"""Regression tests for pointer recall adapter isolation, concurrency, ordering, and contracts."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports.types import Availability, Candidate, RecallBudget
from memfw.recall.kernel import SourceScope
from memfw.retrieval import health as retrieval_health
from memfw.runtime import build_runtime
from memfw.runtime.fleet_compat import FleetCompatEngine
from memfw.runtime.notes_gateway_loader import BoundedGatewayRunner
from memfw.runtime.recall_adapters import (
    AdapterEntry,
    FailedAdapter,
    RecallAdapterError,
    _spec_name_or_fallback,
    load_adapters_isolated,
    parse_entries,
    parse_entries_isolated,
)

_ALLOWED_SOURCE_REASON_PREFIXES: tuple[str, ...] = (
    "source_timeout:",
    "source_busy:",
    "source_unavailable:",
    "source_skipped:",
    "source_error:",
    "source_fallback:",
)

_FORBIDDEN_POINTER_KEYS: frozenset[str] = frozenset(
    {"snippet", "body", "text", "content", "full_text", "excerpt", "ref", "path"}
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    monkeypatch.delenv("MEMFW_SESSION_ID", raising=False)


# ---------------------------------------------------------------------------
# Synthetic in-process fakes (zero external packages, zero network, zero sleep)
# ---------------------------------------------------------------------------


class _FakePointerProvider:
    """In-process RecallProvider + duck-typed pointer provider for isolation tests."""

    def __init__(
        self,
        *,
        name: str,
        rows: Sequence[Mapping[str, Any]] = (),
        availability: Availability | None = None,
        error: Exception | None = None,
        started_event: threading.Event | None = None,
        wait_event: threading.Event | None = None,
        wait_cap_seconds: float = 5.0,
    ) -> None:
        self.name = name
        self._rows = tuple(dict(row) for row in rows)
        self._availability = (
            availability if availability is not None else Availability(available=True)
        )
        self._error = error
        self._started_event = started_event
        self._wait_event = wait_event
        self._wait_cap_seconds = wait_cap_seconds
        self.available_calls = 0
        self.search_calls = 0
        self.pointer_calls = 0

    def available(self) -> Availability:
        self.available_calls += 1
        return self._availability

    def search(
        self,
        query: str,
        limit: int,
        *,
        budget: RecallBudget | None = None,
        tenant: str = "",
        as_of: datetime | None = None,
    ) -> Sequence[Candidate]:
        del query, limit, budget, tenant, as_of
        self.search_calls += 1
        return ()

    def search_pointers(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str = "",
        as_of: datetime | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        del query, limit, budget, tenant, as_of
        self.pointer_calls += 1
        if self._started_event is not None:
            self._started_event.set()
        if self._wait_event is not None:
            self._wait_event.wait(timeout=self._wait_cap_seconds)
        if self._error is not None:
            raise self._error
        return [dict(row) for row in self._rows]


class _SyntheticNotesGateway:
    """Minimal in-memory remote notes gateway for multi-source recall tests."""

    def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        del query, limit
        return [
            {
                "path": "guides/calibration-note.md",
                "title": "Calibration Note",
                "score": 0.88,
                "snippet": "Synthetic calibration note snippet.",
                "privacy": "public",
            }
        ]

    def read(self, path: str) -> str:
        raise FileNotFoundError(path)


class _SyntheticConversationShare:
    """Minimal in-memory conversation share for canonical ordering tests."""

    def search(
        self,
        query: str,
        *,
        since: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        del query, since, limit, offset
        return {
            "results": [
                {
                    "app": "codex",
                    "session_id": "sess-cal-01",
                    "ref": "codex:sess-cal-01@0",
                    "role": "assistant",
                    "ts": "2026-01-01T00:00:00Z",
                    "snippet": "Calibration conversation snippet.",
                }
            ]
        }


class _StubGateway:
    """Lightweight gateway wrapper for direct ``FleetCompatEngine`` testing."""

    def __init__(
        self,
        root: Path,
        runtime: Any,
        *,
        notes_gateway: Any = None,
        app: str = "",
    ) -> None:
        self.root = root
        self.runtime = runtime
        self._notes_gateway = notes_gateway
        self._notes_gateway_state = None
        self.app = app
        self._locked_caller_app = ""
        self._initialize_seen = False
        self._operator_init_rejected = False


def _register_module(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    **attrs: Any,
) -> types.ModuleType:
    mod = types.ModuleType(module_name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, module_name, mod)
    return mod


def _init_vault(
    root: Path,
    vault_cfg: Mapping[str, Any] | None = None,
) -> Repository:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repository(root)
    repo.init()
    repo.add(
        "Calibration Memory Anchor",
        "Synthetic calibration reference for pointer adapter isolation tests.",
        memory_id="mem-cal-01",
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    if vault_cfg is not None:
        (root / "vault.yaml").write_text(
            yaml.safe_dump(dict(vault_cfg), sort_keys=False),
            encoding="utf-8",
        )
    return repo


def _make_engine(
    root: Path,
    *,
    notes_gateway: Any = None,
    app: str = "",
) -> FleetCompatEngine:
    runtime = build_runtime(root, record_access=False)
    gw = _StubGateway(root, runtime, notes_gateway=notes_gateway, app=app)
    return FleetCompatEngine(gw, client_message=lambda msg, _root: msg)


def _call_recall(engine: FleetCompatEngine, query: str = "calibration") -> dict[str, Any]:
    handler = engine.handlers()["recall"]
    result: dict[str, Any] = handler({"query": query, "limit": 10})
    return result


def _capture_scope_rows(monkeypatch: pytest.MonkeyPatch) -> list[SourceScope]:
    """Capture the exact ``scope_rows`` passed to ``health.source_breakdown_from_scope``."""

    captured: list[SourceScope] = []
    orig = retrieval_health.source_breakdown_from_scope

    def spy(scope: Sequence[SourceScope], *args: Any, **kwargs: Any) -> Any:
        captured.clear()
        captured.extend(scope)
        return orig(scope, *args, **kwargs)

    monkeypatch.setattr(retrieval_health, "source_breakdown_from_scope", spy)
    return captured


# ---------------------------------------------------------------------------
# 1. parse_entries_isolated + fail-closed parse_entries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"runtime": "bad"},
        {"runtime": {"recall": "bad"}},
        {"runtime": {"recall": {"adapters": "bad"}}},
        {"runtime": {"recall": {"adapters": 123}}},
        {"runtime": {"recall": {"adapters": [{"factory": "mod_ok:factory"}] * 9}}},
    ],
)
def test_parse_entries_isolated_non_list_and_invalid_sections(config: dict[str, Any]) -> None:
    entries, failures = parse_entries_isolated(config)
    assert entries == ()
    assert failures == (FailedAdapter(name="adapter_0", code="bad_config"),)

    with pytest.raises(RecallAdapterError) as exc_info:
        parse_entries(config)
    assert exc_info.value.code == "bad_config"


@pytest.mark.parametrize(
    ("bad_entry", "expected_code"),
    [
        ("not-a-mapping", "bad_entry"),
        (42, "bad_entry"),
        ({}, "bad_factory"),
        ({"factory": "missing_colon_spec"}, "bad_factory"),
        ({"factory": "mod_ok:factory", "module": "mod_ok"}, "bad_entry"),
        ({"factory": "mod_ok:factory", "config": {"k": "v"}}, "bad_entry"),
        ({"factory": "mod_ok:factory", "timeout_seconds": 0}, "bad_timeout"),
        ({"factory": "mod_ok:factory", "timeout_seconds": -2.5}, "bad_timeout"),
        ({"factory": "mod_ok:factory", "timeout_seconds": True}, "bad_timeout"),
        ({"factory": "mod_ok:factory", "timeout_seconds": 31.0}, "bad_timeout"),
        ({"factory": "mod_ok:factory", "timeout_seconds": 2.0, "timeout_s": 2.0}, "bad_timeout"),
        ({"factory": "mod_ok:factory", "options": ["not", "a", "mapping"]}, "bad_options"),
        ({"factory": "mod_ok:factory", "options": "not-a-mapping"}, "bad_options"),
        ({"factory": "mod_ok:factory", "options": {"vault": "/tmp/x"}}, "reserved_option"),
        ({"factory": "mod_ok:factory", "weight": -1.0}, "bad_weight"),
        ({"factory": "mod_ok:factory", "weight": True}, "bad_weight"),
    ],
)
def test_parse_entries_isolated_isolates_index_0_and_preserves_sibling_index(
    bad_entry: Any,
    expected_code: str,
) -> None:
    valid_sibling = {
        "factory": "mod_ok:factory",
        "options": {"tag": "sibling"},
        "weight": 0.75,
        "timeout_seconds": 2.5,
    }
    config = {"runtime": {"recall": {"adapters": [bad_entry, valid_sibling]}}}

    entries, failures = parse_entries_isolated(config)
    assert failures == (FailedAdapter(name="adapter_0", code=expected_code),)
    assert len(entries) == 1
    orig_index, parsed_entry = entries[0]
    assert orig_index == 1  # original index preserved, NOT renumbered to 0
    assert parsed_entry == AdapterEntry(
        factory="mod_ok:factory",
        options={"tag": "sibling"},
        weight=0.75,
        timeout_seconds=2.5,
    )

    with pytest.raises(RecallAdapterError) as exc_info:
        parse_entries(config)
    assert exc_info.value.code == expected_code


# ---------------------------------------------------------------------------
# 2. _spec_name_or_fallback and load_adapters_isolated
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reserved_name",
    ["fts", "hybrid", "memory", "notes", "conversations", "events"],
)
def test_spec_name_or_fallback_rejects_reserved_names(reserved_name: str) -> None:
    mod = types.SimpleNamespace(SPEC=types.SimpleNamespace(name=reserved_name))
    assert _spec_name_or_fallback(mod, 3) == "adapter_3"


def test_spec_name_or_fallback_rejects_taken_and_accepts_safe_name() -> None:
    mod = types.SimpleNamespace(SPEC=types.SimpleNamespace(name="catalog_ext"))
    assert _spec_name_or_fallback(mod, 2, taken=("catalog_ext",)) == "adapter_2"
    assert _spec_name_or_fallback(mod, 2, taken=("fts", "other_ext")) == "catalog_ext"

    bad_mod = types.SimpleNamespace(SPEC=types.SimpleNamespace(name="bad name!"))
    assert _spec_name_or_fallback(bad_mod, 4) == "adapter_4"


def test_load_adapters_isolated_duplicate_spec_name_falls_back_self_name_is_not_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ok_factory(_settings: Mapping[str, Any]) -> _FakePointerProvider:
        return _FakePointerProvider(name="catalog_ext")

    def boom_factory(_settings: Mapping[str, Any]) -> Any:
        raise RuntimeError("boom")

    def dup_provider_factory(_settings: Mapping[str, Any]) -> _FakePointerProvider:
        return _FakePointerProvider(name="catalog_ext")

    _register_module(
        monkeypatch,
        "fake_iso_ok_mod",
        SPEC=types.SimpleNamespace(name="catalog_ext"),
        factory=ok_factory,
    )
    _register_module(
        monkeypatch,
        "fake_iso_dup_spec_mod",
        SPEC=types.SimpleNamespace(name="catalog_ext"),
        factory=boom_factory,
    )
    _register_module(
        monkeypatch,
        "fake_iso_dup_provider_mod",
        SPEC=types.SimpleNamespace(name="other_ext"),
        factory=dup_provider_factory,
    )

    entries = (
        AdapterEntry("fake_iso_ok_mod:factory"),
        AdapterEntry("fake_iso_dup_spec_mod:factory"),
        AdapterEntry("fake_iso_dup_provider_mod:factory"),
    )
    loaded, failed = load_adapters_isolated(
        entries,
        root=tmp_path,
        embedder=None,
        taken=("fts",),
        indices=(0, 1, 2),
    )

    # 0.8.2 M2: undeclared pointers are deduplicated by index identity, so a
    # repeated self-reported name is not a collision.
    assert [item.index for item in loaded] == [0, 2]
    assert [item.provider.name for item in loaded] == ["catalog_ext", "catalog_ext"]
    assert failed == (FailedAdapter(name="adapter_1", code="factory_error"),)


def test_load_adapters_isolated_unimportable_preserves_index_and_hides_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "RAW_CONFIG_SECRET_SHOULD_NOT_LEAK_7744"

    def raising_factory(settings: Mapping[str, Any]) -> Any:
        raise RuntimeError(f"failed with token={settings.get('token')}")

    _register_module(
        monkeypatch,
        "fake_iso_raising_mod",
        SPEC=types.SimpleNamespace(name="ext_err"),
        factory=raising_factory,
    )

    loaded, failed = load_adapters_isolated(
        (
            AdapterEntry(
                "no_such_fake_adapter_pkg_xyz_9911:factory",
                options={"token": secret},
            ),
            AdapterEntry(
                "fake_iso_raising_mod:factory",
                options={"token": secret},
            ),
        ),
        root=tmp_path,
        embedder=None,
        indices=(1, 2),
    )
    assert loaded == ()
    assert failed == (
        FailedAdapter(name="adapter_1", code="not_importable"),
        FailedAdapter(name="adapter_2", code="factory_error"),
    )
    assert secret not in repr(failed)

    # End-to-end via Runtime.recall_adapters_isolated with bad entry at index 0
    repo = _init_vault(
        tmp_path / "vault-rt-iso",
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        "bad_entry_at_zero",
                        {
                            "factory": "no_such_fake_adapter_pkg_xyz_9911:factory",
                            "options": {"token": secret},
                        },
                    ]
                }
            }
        },
    )
    runtime = build_runtime(repo.root, record_access=False)
    rt_loaded, rt_failed = runtime.recall_adapters_isolated(repo, taken=("fts",))
    assert rt_loaded == ()
    assert rt_failed == (
        FailedAdapter(name="adapter_0", code="bad_entry"),
        FailedAdapter(name="adapter_1", code="not_importable"),
    )
    assert secret not in repr(rt_failed)


# ---------------------------------------------------------------------------
# 3. Reserved-name and duplicate pointer adapter collision in FleetCompatEngine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("colliding_name", ["memory", "notes"])
def test_recall_reserved_name_pointer_collision_isolated_under_adapter_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    colliding_name: str,
) -> None:
    colliding_provider = _FakePointerProvider(
        name=colliding_name,
        rows=[
            {
                "title": "Should Never Run",
                "matched_sources": ["bad"],
                "synced_at": "2026-01-01T00:00:00Z",
                "stale": False,
                "score": 0.99,
                "okf": {"privacy": "public"},
            }
        ],
    )
    mod_name = f"fake_reserved_ptr_{colliding_name}"
    _register_module(
        monkeypatch,
        mod_name,
        SPEC=types.SimpleNamespace(name=colliding_name),
        factory=lambda _settings: colliding_provider,
    )

    repo = _init_vault(
        tmp_path / f"vault-collide-{colliding_name}",
        {
            "runtime": {
                "recall": {
                    "adapters": [{"factory": f"{mod_name}:factory"}],
                }
            }
        },
    )
    engine = _make_engine(repo.root, notes_gateway=_SyntheticNotesGateway())
    scope_rows = _capture_scope_rows(monkeypatch)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert colliding_provider.pointer_calls == 0
    assert payload["degraded"] == {"adapter_0": "source_error:adapter_0"}
    assert "memory" not in payload["degraded"]
    assert "notes" not in payload["degraded"]
    assert "source_unavailable:adapter_0" in payload["retrieval_health"]["reasons"]
    assert "source_error:adapter_0" in payload["retrieval_health"]["reasons"]

    by_source = payload["retrieval_health"]["by_source"]
    assert by_source["memory"]["status"] == "ok"
    assert by_source["notes"]["status"] == "ok"

    scope_by_name = {row.source: row for row in scope_rows}
    assert scope_by_name["notes"].status == "ok"
    assert scope_by_name["fts"].status == "ok"
    assert "memory" not in scope_by_name
    assert scope_by_name["adapter_0"].status == "unavailable"
    assert scope_by_name["adapter_0"].reason == "source_error:adapter_0"
    assert any(row["source"] == "memory" for row in payload["results"])
    assert any(row["source"] == "notes" for row in payload["results"])


def test_recall_duplicate_declared_pointer_name_isolated_under_adapter_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_provider = _FakePointerProvider(
        name="ext_ptr",
        rows=[
            {
                "title": "Primary Pointer Hit",
                "matched_sources": ["doc-1"],
                "synced_at": "2026-01-02T00:00:00Z",
                "stale": False,
                "score": 0.85,
                "okf": {"privacy": "public"},
            }
        ],
    )
    dup_provider = _FakePointerProvider(
        name="ext_ptr",
        rows=[
            {
                "title": "Duplicate Pointer Hit",
                "matched_sources": ["doc-dup"],
                "synced_at": "2026-01-02T00:00:00Z",
                "stale": False,
                "score": 0.99,
                "okf": {"privacy": "public"},
            }
        ],
    )
    _register_module(
        monkeypatch,
        "fake_dup_ptr_first",
        SPEC=types.SimpleNamespace(name="ext_ptr", source_name="ext_ptr"),
        factory=lambda _settings: first_provider,
    )
    _register_module(
        monkeypatch,
        "fake_dup_ptr_second",
        SPEC=types.SimpleNamespace(name="ext_ptr", source_name="ext_ptr"),
        factory=lambda _settings: dup_provider,
    )

    repo = _init_vault(
        tmp_path / "vault-dup-ptr",
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": "fake_dup_ptr_first:factory"},
                        {"factory": "fake_dup_ptr_second:factory"},
                    ]
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    scope_rows = _capture_scope_rows(monkeypatch)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert first_provider.pointer_calls == 1
    assert dup_provider.pointer_calls == 0
    assert payload["degraded"] == {"adapter_1": "source_error:adapter_1"}
    assert "ext_ptr" not in payload["degraded"]
    assert "memory" not in payload["degraded"]
    assert "source_unavailable:adapter_1" in payload["retrieval_health"]["reasons"]
    assert "source_error:adapter_1" in payload["retrieval_health"]["reasons"]
    assert payload["retrieval_health"]["by_source"]["memory"]["status"] == "ok"
    scope_by_name = {row.source: row for row in scope_rows}
    assert scope_by_name["ext_ptr"].status == "ok"
    assert scope_by_name["adapter_1"].status == "unavailable"
    assert scope_by_name["adapter_1"].reason == "source_error:adapter_1"
    assert any(
        row["source"] == "ext_ptr" and row["title"] == "Primary Pointer Hit"
        for row in payload["results"]
    )
    assert not any(row.get("title") == "Duplicate Pointer Hit" for row in payload["results"])


# ---------------------------------------------------------------------------
# 4. BoundedGatewayRunner concurrency cap (busy) for pointer adapters
# ---------------------------------------------------------------------------


def test_recall_pointer_adapter_reports_busy_when_runner_saturated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _FakePointerProvider(
        name="ext_busy",
        rows=[
            {
                "title": "Should Not Run While Saturated",
                "matched_sources": ["doc-b"],
                "synced_at": "2026-01-03T00:00:00Z",
                "stale": False,
                "score": 0.9,
                "okf": {"privacy": "public"},
            }
        ],
    )
    _register_module(
        monkeypatch,
        "fake_busy_ptr_mod",
        SPEC=types.SimpleNamespace(name="ext_busy"),
        factory=lambda _settings: provider,
    )

    repo = _init_vault(
        tmp_path / "vault-busy-ptr",
        {
            "runtime": {
                "recall": {
                    "adapters": [{"factory": "fake_busy_ptr_mod:factory"}],
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    scope_rows = _capture_scope_rows(monkeypatch)
    runner = BoundedGatewayRunner(max_inflight=1)
    engine._pointer_adapter_runner = runner

    slot_entered = threading.Event()
    release_slot = threading.Event()

    def occupy_slot() -> str:
        slot_entered.set()
        release_slot.wait(timeout=5.0)
        return "released"

    pending_blocker = runner.submit(occupy_slot)
    try:
        assert slot_entered.wait(timeout=2.0), "blocker did not acquire runner slot"
        t0 = time.monotonic()
        payload = _call_recall(engine)
        elapsed = time.monotonic() - t0
    finally:
        release_slot.set()
        pending_blocker.wait(2.0)

    assert elapsed < 1.5, f"recall blocked on saturated pointer runner: {elapsed:.2f}s"
    assert payload["ok"] is True
    assert provider.pointer_calls == 0
    assert any(row["source"] == "memory" for row in payload["results"])
    assert not any(row["source"] == "ext_busy" for row in payload["results"])
    assert payload["degraded"] == {"adapter_0": "source_busy:adapter_0"}
    assert "source_busy:adapter_0" in payload["retrieval_health"]["reasons"]
    assert "source_unavailable:adapter_0" in payload["retrieval_health"]["reasons"]
    assert "adapter_0" in payload["sources"]
    busy_rows = [row for row in scope_rows if row.source == "adapter_0"]
    assert len(busy_rows) == 1
    assert busy_rows[0].status == "busy"
    assert busy_rows[0].reason == "source_busy:adapter_0"


# ---------------------------------------------------------------------------
# 5. Parallel launch before ensure_index & wiring controls
# ---------------------------------------------------------------------------


def test_recall_launches_pointer_adapter_before_ensure_index_completes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pointer_started = threading.Event()
    provider = _FakePointerProvider(
        name="ext_parallel",
        rows=[
            {
                "title": "Parallel Pointer Result",
                "matched_sources": ["doc-p"],
                "synced_at": "2026-01-04T00:00:00Z",
                "stale": False,
                "score": 0.87,
                "okf": {"privacy": "public"},
            }
        ],
        started_event=pointer_started,
    )
    _register_module(
        monkeypatch,
        "fake_parallel_ptr_mod",
        SPEC=types.SimpleNamespace(name="ext_parallel"),
        factory=lambda _settings: provider,
    )

    repo = _init_vault(
        tmp_path / "vault-parallel-ptr",
        {
            "runtime": {
                "recall": {
                    "adapters": [{"factory": "fake_parallel_ptr_mod:factory"}],
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    orig_ensure_index = engine._runtime.ensure_index
    observed: dict[str, bool] = {"launched_before_ensure_index": False}

    def hooked_ensure_index(repository: Repository | None = None) -> None:
        # Must fire without waiting for ensure_index to complete.
        observed["launched_before_ensure_index"] = pointer_started.wait(timeout=2.0)
        orig_ensure_index(repository)

    monkeypatch.setattr(engine._runtime, "ensure_index", hooked_ensure_index)

    payload = _call_recall(engine)
    assert payload["ok"] is True
    assert observed["launched_before_ensure_index"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert any(row["source"] == "adapter_0" for row in payload["results"])


def test_recall_explicit_adapter_mode_off_skips_pointer_adapters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _FakePointerProvider(
        name="ext_off",
        rows=[
            {
                "title": "Should Be Skipped",
                "matched_sources": ["doc-off"],
                "synced_at": "2026-01-05T00:00:00Z",
                "stale": False,
                "score": 0.9,
                "okf": {"privacy": "public"},
            }
        ],
    )
    _register_module(
        monkeypatch,
        "fake_off_ptr_mod",
        SPEC=types.SimpleNamespace(name="ext_off"),
        factory=lambda _settings: provider,
    )

    repo = _init_vault(
        tmp_path / "vault-adapter-off",
        {
            "runtime": {
                "recall": {
                    "adapter_mode": "off",
                    "adapters": [{"factory": "fake_off_ptr_mod:factory"}],
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert provider.available_calls == 0
    assert provider.search_calls == 0
    assert provider.pointer_calls == 0
    assert "ext_off" not in payload["sources"]
    assert "ext_off" not in payload["degraded"]
    assert any(row["source"] == "memory" for row in payload["results"])


def test_recall_wiring_source_timeouts_overrides_adapter_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_slow = threading.Event()
    provider = _FakePointerProvider(
        name="slow_ptr",
        rows=[
            {
                "title": "Late Pointer Hit",
                "matched_sources": ["doc-late"],
                "synced_at": "2026-01-06T00:00:00Z",
                "stale": False,
                "score": 0.9,
                "okf": {"privacy": "public"},
            }
        ],
        wait_event=release_slow,
        wait_cap_seconds=5.0,
    )
    _register_module(
        monkeypatch,
        "fake_slow_ptr_mod",
        SPEC=types.SimpleNamespace(name="slow_ptr"),
        factory=lambda _settings: provider,
    )

    repo = _init_vault(
        tmp_path / "vault-source-timeout",
        {
            "runtime": {
                "recall": {
                    "source_timeouts": {"adapter_0": 0.05},
                    "adapters": [
                        {
                            "factory": "fake_slow_ptr_mod:factory",
                            "timeout_seconds": 5.0,
                        }
                    ],
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    scope_rows = _capture_scope_rows(monkeypatch)
    try:
        t0 = time.monotonic()
        payload = _call_recall(engine)
        elapsed = time.monotonic() - t0
    finally:
        release_slow.set()

    assert elapsed < 1.5, f"source_timeouts override did not bound wait: {elapsed:.2f}s"
    assert payload["ok"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert not any(row["source"] == "slow_ptr" for row in payload["results"])
    assert payload["degraded"] == {"adapter_0": "source_timeout:adapter_0"}
    assert "source_timeout:adapter_0" in payload["retrieval_health"]["reasons"]
    assert "source_unavailable:adapter_0" in payload["retrieval_health"]["reasons"]
    timeout_rows = [row for row in scope_rows if row.source == "adapter_0"]
    assert len(timeout_rows) == 1
    assert timeout_rows[0].status == "timeout"
    assert timeout_rows[0].reason == "source_timeout:adapter_0"


# ---------------------------------------------------------------------------
# 6. Canonical scope_rows ordering
# ---------------------------------------------------------------------------


def test_recall_canonical_scope_rows_ordering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _FakePointerProvider(
        name="catalog_ext",
        rows=[
            {
                "title": "Catalog Pointer Row",
                "matched_sources": ["doc-cat"],
                "synced_at": "2026-01-07T00:00:00Z",
                "stale": False,
                "score": 0.82,
                "okf": {"privacy": "public"},
            }
        ],
    )
    _register_module(
        monkeypatch,
        "fake_order_ptr_mod",
        SPEC=types.SimpleNamespace(name="catalog_ext"),
        factory=lambda _settings: provider,
    )

    repo = _init_vault(
        tmp_path / "vault-order",
        {
            "conversation_store": str(tmp_path / "conv-store"),
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": "no_such_order_adapter_xyz:factory"},
                        {"factory": "fake_order_ptr_mod:factory"},
                    ]
                }
            },
        },
    )
    engine = _make_engine(repo.root, notes_gateway=_SyntheticNotesGateway(), app="codex")
    scope_rows = _capture_scope_rows(monkeypatch)
    monkeypatch.setattr(
        engine._runtime,
        "conversation_share",
        lambda _app, **_kwargs: _SyntheticConversationShare(),
    )

    payload = _call_recall(engine)
    assert payload["ok"] is True

    scope_sources = [row.source for row in scope_rows]
    # Built-in memory provider ("fts") -> notes -> conversations -> failed/pointer adapters
    assert scope_sources == ["fts", "notes", "conversations", "adapter_0", "adapter_1"]
    assert payload["sources"] == scope_sources
    assert scope_sources.index("fts") < scope_sources.index("notes")
    assert scope_sources.index("notes") < scope_sources.index("conversations")
    assert scope_sources.index("conversations") < scope_sources.index("adapter_0")
    assert scope_sources.index("conversations") < scope_sources.index("adapter_1")
    assert scope_sources.index("adapter_0") > scope_sources.index("notes")

    by_source = payload["retrieval_health"]["by_source"]
    assert list(by_source.keys()) == ["memory", "notes", "conversations", "other"]
    assert by_source["memory"]["status"] == "ok"
    assert by_source["notes"]["status"] == "ok"
    assert by_source["conversations"]["status"] == "ok"


# ---------------------------------------------------------------------------
# 7. Per-source failure isolation, pointer row contract, and 0.8.1 reason prefixes
# ---------------------------------------------------------------------------


def test_recall_failure_isolation_no_secret_leak_and_pointer_row_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel_secret = "SECRET_CONFIG_SHOULD_NOT_LEAK_9911"

    def broken_factory(settings: Mapping[str, Any]) -> Any:
        raise RuntimeError(f"broken init secret={settings.get('api_key')}")

    healthy_provider = _FakePointerProvider(
        name="catalog_ext",
        rows=[
            {
                "title": "Public Pointer Entry",
                "matched_sources": ["guide-alpha", "guide-beta"],
                "synced_at": "2026-01-08T12:00:00Z",
                "stale": False,
                "score": 0.91,
                "okf": {"privacy": "public"},
                "url": "https://example.invalid/catalog/1",
                # Forbidden body / ref fields that must be stripped
                "snippet": "FORBIDDEN_SNIPPET_BODY",
                "body": "FORBIDDEN_FULL_BODY",
                "text": "FORBIDDEN_TEXT",
                "content": "FORBIDDEN_CONTENT",
                "full_text": "FORBIDDEN_FULL_TEXT",
                "excerpt": "FORBIDDEN_EXCERPT",
                "ref": "mem:forbidden-ref",
                "path": "private/forbidden.md",
            },
            {
                "title": "Private Pointer Entry",
                "matched_sources": ["secret-doc"],
                "synced_at": "2026-01-08T12:00:00Z",
                "stale": False,
                "score": 0.99,
                "okf": {"privacy": "local-private"},
            },
            {
                "title": "Unmarked Pointer Entry",
                "matched_sources": ["unmarked-doc"],
                "synced_at": "2026-01-08T12:00:00Z",
                "stale": False,
                "score": 0.95,
            },
        ],
    )

    _register_module(
        monkeypatch,
        "fake_broken_secret_mod",
        SPEC=types.SimpleNamespace(name="broken_ext"),
        factory=broken_factory,
    )
    _register_module(
        monkeypatch,
        "fake_healthy_ptr_mod",
        SPEC=types.SimpleNamespace(name="catalog_ext"),
        factory=lambda _settings: healthy_provider,
    )

    repo = _init_vault(
        tmp_path / "vault-isolation-contract",
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {
                            "factory": "fake_broken_secret_mod:factory",
                            "options": {"api_key": sentinel_secret},
                        },
                        {"factory": "fake_healthy_ptr_mod:factory"},
                    ]
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    serialized = json.dumps(payload)
    assert sentinel_secret not in serialized
    assert "FORBIDDEN_SNIPPET_BODY" not in serialized
    assert "FORBIDDEN_FULL_BODY" not in serialized
    assert "Private Pointer Entry" not in serialized
    assert "Unmarked Pointer Entry" not in serialized

    assert payload["degraded"] == {"adapter_0": "source_error:adapter_0"}
    assert "memory" not in payload["degraded"]
    assert "catalog_ext" not in payload["degraded"]
    assert "broken_ext" not in payload["degraded"]

    memory_rows = [row for row in payload["results"] if row["source"] == "memory"]
    pointer_rows = [row for row in payload["results"] if row["source"] == "adapter_1"]
    assert memory_rows
    assert len(pointer_rows) == 1

    ptr = pointer_rows[0]
    assert ptr["source"] == "adapter_1"
    assert ptr["title"] == "Public Pointer Entry"
    assert ptr["matched_sources"] == ["guide-alpha", "guide-beta"]
    assert ptr["synced_at"] == "2026-01-08T12:00:00Z"
    assert ptr["stale"] is False
    assert isinstance(ptr["score"], float)
    assert ptr["okf"] == {"privacy": "public"}
    assert ptr["url"] == "https://example.invalid/catalog/1"
    assert _FORBIDDEN_POINTER_KEYS.isdisjoint(ptr.keys())

    # Private/unmarked pointer drops must not inflate output_meta.withheld
    assert payload["output_meta"]["withheld"] == {
        "privacy": 0,
        "tenant": 0,
        "retired": 0,
        "other": 0,
    }

    non_semantic_reasons = [
        reason
        for reason in payload["retrieval_health"]["reasons"]
        if reason != "semantic_unavailable"
    ]
    assert non_semantic_reasons
    assert all(
        reason.startswith(_ALLOWED_SOURCE_REASON_PREFIXES) for reason in non_semantic_reasons
    )


def test_recall_pointer_failure_modes_emit_only_allowed_health_reason_prefixes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_provider = _FakePointerProvider(
        name="ext_stale",
        availability=Availability(available=False, reason="index_stale"),
    )
    offline_provider = _FakePointerProvider(
        name="ext_offline",
        availability=Availability(available=False, reason="offline"),
    )
    error_provider = _FakePointerProvider(
        name="ext_boom",
        error=RuntimeError("internal boom"),
    )
    _register_module(
        monkeypatch,
        "fake_stale_ptr_mod",
        SPEC=types.SimpleNamespace(name="ext_stale"),
        factory=lambda _settings: stale_provider,
    )
    _register_module(
        monkeypatch,
        "fake_offline_ptr_mod",
        SPEC=types.SimpleNamespace(name="ext_offline"),
        factory=lambda _settings: offline_provider,
    )
    _register_module(
        monkeypatch,
        "fake_boom_ptr_mod",
        SPEC=types.SimpleNamespace(name="ext_boom"),
        factory=lambda _settings: error_provider,
    )

    repo = _init_vault(
        tmp_path / "vault-health-prefixes",
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": "fake_stale_ptr_mod:factory"},
                        {"factory": "fake_offline_ptr_mod:factory"},
                        {"factory": "fake_boom_ptr_mod:factory"},
                    ]
                }
            }
        },
    )
    engine = _make_engine(repo.root)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert payload["degraded"] == {
        "adapter_0": "unavailable:index_stale",
        "adapter_1": "source_unavailable:adapter_1",
        "adapter_2": "source_error:adapter_2",
    }

    reasons = list(payload["retrieval_health"]["reasons"])
    assert "source_unavailable:adapter_0" in reasons
    assert "source_unavailable:adapter_1" in reasons
    assert "source_unavailable:adapter_2" in reasons
    assert "source_error:adapter_2" in reasons
    assert "unavailable:index_stale" not in reasons

    non_semantic_reasons = [r for r in reasons if r != "semantic_unavailable"]
    assert non_semantic_reasons
    assert all(r.startswith(_ALLOWED_SOURCE_REASON_PREFIXES) for r in non_semantic_reasons)


def test_load_adapters_isolated_undeclared_failure_does_not_reserve_spec_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An undeclared factory failure is keyed by index and does not reserve SPEC.name."""

    def _boom_factory(_settings: Mapping[str, Any]) -> Any:
        raise RuntimeError("init failed")

    healthy_dup = _FakePointerProvider(
        name="dup_src",
        rows=[
            {
                "source": "dup_src",
                "title": "Undeclared Sibling Loads",
                "matched_sources": [],
                "synced_at": "2026-01-08T12:00:00Z",
                "stale": False,
                "score": 0.9,
                "okf": {"privacy": "public"},
            }
        ],
    )
    _register_module(
        monkeypatch,
        "fake_dup_fail_mod",
        SPEC=types.SimpleNamespace(name="dup_src"),
        factory=_boom_factory,
    )
    _register_module(
        monkeypatch,
        "fake_dup_ok_mod",
        SPEC=types.SimpleNamespace(name="dup_src"),
        factory=lambda _settings: healthy_dup,
    )
    _register_module(
        monkeypatch,
        "fake_dup_fail2_mod",
        SPEC=types.SimpleNamespace(name="dup_src"),
        factory=_boom_factory,
    )

    loaded, failed = load_adapters_isolated(
        (
            AdapterEntry(factory="fake_dup_fail_mod:factory", weight=1.0, options={}),
            AdapterEntry(factory="fake_dup_ok_mod:factory", weight=1.0, options={}),
            AdapterEntry(factory="fake_dup_fail2_mod:factory", weight=1.0, options={}),
        ),
        root=tmp_path,
        embedder=None,
    )
    assert len(loaded) == 1
    assert loaded[0].index == 1
    assert loaded[0].provider.name == "dup_src"
    assert failed == (
        FailedAdapter(name="adapter_0", code="factory_error"),
        FailedAdapter(name="adapter_2", code="factory_error"),
    )

    repo = _init_vault(
        tmp_path / "vault-dup-collision",
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": "fake_dup_fail_mod:factory"},
                        {"factory": "fake_dup_ok_mod:factory"},
                    ]
                }
            }
        },
    )
    captured = _capture_scope_rows(monkeypatch)
    engine = _make_engine(repo.root)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert not any(row["source"] == "dup_src" for row in payload["results"])
    assert any(
        row["source"] == "adapter_1" and row["title"] == "Undeclared Sibling Loads"
        for row in payload["results"]
    )
    assert payload["degraded"] == {"adapter_0": "source_error:adapter_0"}
    scope_names = [row.source for row in captured]
    assert len(scope_names) == len(set(scope_names))
    assert healthy_dup.pointer_calls == 1


@pytest.mark.parametrize(
    ("recall_cfg", "expected_code"),
    [
        ({"adapter_mode": "bogus"}, "config_error"),
        ({"adapter_mode": "off", "source_timeouts": {"ext_closed": -1}}, "config_error"),
    ],
)
def test_compat_recall_fails_closed_on_malformed_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recall_cfg: dict[str, Any],
    expected_code: str,
) -> None:
    """Malformed runtime.recall wiring must fail closed and never execute adapters."""

    factory_calls = 0
    provider = _FakePointerProvider(
        name="ext_closed",
        rows=[
            {
                "source": "ext_closed",
                "title": "Must Not Execute",
                "matched_sources": [],
                "synced_at": "2026-01-08T12:00:00Z",
                "stale": False,
                "score": 0.9,
                "okf": {"privacy": "public"},
            }
        ],
    )

    def _counting_factory(_settings: Mapping[str, Any]) -> _FakePointerProvider:
        nonlocal factory_calls
        factory_calls += 1
        return provider

    _register_module(
        monkeypatch,
        "fake_closed_wiring_mod",
        SPEC=types.SimpleNamespace(name="ext_closed"),
        factory=_counting_factory,
    )

    repo = _init_vault(
        tmp_path / "vault-bad-wiring",
        {
            "runtime": {
                "recall": {
                    **recall_cfg,
                    "adapters": [{"factory": "fake_closed_wiring_mod:factory"}],
                }
            }
        },
    )
    captured = _capture_scope_rows(monkeypatch)
    engine = _make_engine(repo.root)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert not any(row["source"] == "ext_closed" for row in payload["results"])
    assert not any(row.source == "ext_closed" for row in captured)
    assert any(
        row.source == "memory" and row.status == "error" and row.reason == expected_code
        for row in captured
    )
    assert factory_calls == 0
    assert provider.pointer_calls == 0


def test_compat_recall_classifies_direct_timeout_error_as_source_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider raising TimeoutError directly must map to source_timeout, not source_error."""

    timeout_provider = _FakePointerProvider(
        name="ext_timeout",
        error=TimeoutError("provider read timed out"),
    )
    _register_module(
        monkeypatch,
        "fake_direct_timeout_mod",
        SPEC=types.SimpleNamespace(name="ext_timeout"),
        factory=lambda _settings: timeout_provider,
    )

    repo = _init_vault(
        tmp_path / "vault-direct-timeout",
        {
            "runtime": {
                "recall": {
                    "adapters": [{"factory": "fake_direct_timeout_mod:factory"}],
                }
            }
        },
    )
    captured = _capture_scope_rows(monkeypatch)
    engine = _make_engine(repo.root)
    payload = _call_recall(engine)

    assert payload["ok"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert payload["degraded"] == {"adapter_0": "source_timeout:adapter_0"}
    reasons = set(payload["retrieval_health"]["reasons"])
    assert "source_timeout:adapter_0" in reasons
    assert "source_unavailable:adapter_0" in reasons
    assert "source_error:adapter_0" not in reasons
    ext_scopes = [row for row in captured if row.source == "adapter_0"]
    assert len(ext_scopes) == 1
    assert ext_scopes[0].status == "timeout"
