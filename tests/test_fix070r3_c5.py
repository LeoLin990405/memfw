"""fix070r3 C5 (070-N50): MEMFW_CATALOG_ADMIT_QMD is on only when exactly "1".

admit-everywhere-v1 §1: unset, "0", "" and whitespace-only are off (legacy
path); any other value raises ValueError. Both readers are covered: the
projection (memfw.projection) and the QMD recall provider (memfw_adapter_qmd).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _src in (
    ROOT / "packages" / "memfw-catalog-contract" / "src",
    ROOT / "packages" / "adapters" / "memfw-adapter-qmd" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import memfw_adapter_qmd.provider as provider_module  # noqa: E402
from memfw_adapter_qmd.provider import MemorySettings, QmdMemoryProvider  # noqa: E402

import memfw.projection as projection  # noqa: E402
from memfw.ports import RecallBudget  # noqa: E402
from memfw.projection import FilterSettings, filter_decision, filter_resolved  # noqa: E402
from memfw.recall import Coordinator, FilterPolicy, MemoryMeta, Resolution  # noqa: E402

FLAG = "MEMFW_CATALOG_ADMIT_QMD"
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
OFF = [None, "0", "", "  ", "\t\n"]
BAD = ["true", "yes", "2", "1 ", " 1", "on", "01", "TRUE"]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for key in ("MEMFW_CATALOG_ADMIT_QMD", "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS"):
        monkeypatch.delenv(key, raising=False)


def _set(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)


# --------------------------------------------------------------------------- projection


def _record(memory_id: str = "m1") -> dict[str, Any]:
    return {
        "id": memory_id,
        "join_status": "ok",
        "privacy_class": "none",
        "tenant": "",
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "epistemic": None,
        "causal": None,
    }


def _spy_legacy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = projection._legacy_filter_decision

    def spy(record: Mapping[str, Any], settings: FilterSettings) -> Any:
        calls.append(str(record.get("id")))
        return real(record, settings)

    monkeypatch.setattr(projection, "_legacy_filter_decision", spy)
    return calls


@pytest.mark.parametrize("value", OFF)
def test_projection_off_values_take_legacy_path(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    _set(monkeypatch, value)
    assert projection._catalog_admit_qmd_enabled() is False
    calls = _spy_legacy(monkeypatch)
    assert filter_decision(_record(), FilterSettings(now=NOW))[0] is None
    assert calls == ["m1"]
    out = filter_resolved(
        {"lifecycle_source_status": "ok", "documents": [_record("m2")]}, FilterSettings(now=NOW)
    )
    assert out["output_meta"]["fail_closed"] is False
    assert calls == ["m1", "m2"]


def test_projection_exact_one_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "1")
    assert projection._catalog_admit_qmd_enabled() is True
    calls = _spy_legacy(monkeypatch)
    assert filter_decision(_record(), FilterSettings(now=NOW), tombstones={})[0] is None
    assert calls == []


@pytest.mark.parametrize("value", BAD)
def test_projection_other_values_raise_value_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _set(monkeypatch, value)
    with pytest.raises(ValueError, match=FLAG):
        projection._catalog_admit_qmd_enabled()
    calls = _spy_legacy(monkeypatch)
    with pytest.raises(ValueError, match=FLAG):
        filter_decision(_record(), FilterSettings(now=NOW))
    with pytest.raises(ValueError, match=FLAG):
        filter_resolved(
            {"lifecycle_source_status": "ok", "documents": [_record()]}, FilterSettings(now=NOW)
        )
    with pytest.raises(ValueError, match=FLAG):
        projection._load_catalog_tombstones()
    assert calls == []  # never fell back to the legacy filter


# --------------------------------------------------------------------------- QMD provider


class _FakeQmdClient:
    def __init__(self) -> None:
        self.calls = 0

    def call_tool(self, name: str, arguments: dict[str, Any], *, deadline: float) -> dict[str, Any]:
        del deadline, arguments
        assert name == "query"
        self.calls += 1
        return {
            "structuredContent": {
                "results": [{"file": "memfw-memory/memories/kept.md", "score": 1.0, "line": 1}]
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
            if ref == "kept"
        }


def _provider(tmp_path: Path) -> tuple[QmdMemoryProvider, _FakeQmdClient]:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tree": "synthetic-tree",
                "generated_at_utc": NOW.isoformat(),
                "lifecycle_source_status": "ok",
                "documents": [
                    {
                        "id": "kept",
                        "path": "memories/kept.md",
                        "meta": {"privacy_class": "none", "tenant": "", "lifecycle": "active"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    client = _FakeQmdClient()
    settings = MemorySettings.from_mapping(
        {"endpoint": "http://127.0.0.1:8181/mcp", "manifest": str(manifest)}
    )
    return QmdMemoryProvider(settings, client=client), client  # type: ignore[arg-type]


def _spy_admission(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake(tenant: str) -> Any:
        calls.append(tenant)
        return None  # same downstream behavior as off; only the call is observed

    monkeypatch.setattr(provider_module, "_catalog_admission", fake)
    return calls


def _search(provider: QmdMemoryProvider) -> list[str]:
    assert provider.available().available
    return [
        candidate.ref
        for candidate in provider.search(
            "q", limit=10, budget=RecallBudget(timeout_seconds=5), tenant="", as_of=None
        )
    ]


@pytest.mark.parametrize("value", OFF)
def test_provider_off_values_take_legacy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    provider, client = _provider(tmp_path)
    calls = _spy_admission(monkeypatch)
    _set(monkeypatch, value)
    assert provider_module._catalog_admit_qmd_enabled() is False
    assert _search(provider) == ["kept"]
    assert calls == []
    assert client.calls == 1


def test_provider_exact_one_is_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _client = _provider(tmp_path)
    calls = _spy_admission(monkeypatch)
    _set(monkeypatch, "1")
    assert provider_module._catalog_admit_qmd_enabled() is True
    _search(provider)
    assert calls == [""]


@pytest.mark.parametrize("value", BAD)
def test_provider_other_values_raise_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    provider, client = _provider(tmp_path)
    calls = _spy_admission(monkeypatch)
    _set(monkeypatch, value)
    with pytest.raises(ValueError, match=FLAG):
        provider_module._catalog_admit_qmd_enabled()
    with pytest.raises(ValueError, match=FLAG):
        _search(provider)
    assert calls == []
    assert client.calls == 0  # no QMD query, so no legacy-filtered results


@pytest.mark.parametrize("value", ["true", "1 "])
def test_coordinator_reports_bad_flag_as_error_not_legacy_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    provider, client = _provider(tmp_path)
    _set(monkeypatch, value)
    result = Coordinator([provider], resolvers={"memory_id": _Resolver()}).search(
        "q", limit=10, policy=FilterPolicy()
    )
    assert result.ids == []
    assert result.labels.degraded == {"qmd": "error:exception"}
    assert client.calls == 0
