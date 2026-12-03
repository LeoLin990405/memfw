"""Unit and integration tests for D4: notebook catalog recall provider & runtime wiring."""

from __future__ import annotations

import contextlib
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_notebook_catalog import NotebookCatalogProvider, factory
from memfw_adapter_notebook_catalog.config import parse_config
from memfw_adapter_notebook_catalog.snapshot import (
    NotebookRecord,
    SourceRecord,
    write_snapshot_atomic,
)

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.types import ProviderUnavailable, RecallBudget
from memfw.runtime import build_runtime


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)


def _make_vault(tmp_path: Path, *, fleet_compat: bool = True) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "Synthetic Architecture Note",
        "Quantum computing qubits notes for baseline memory recall.",
        memory_id="m-quantum",
        privacy="shared",
    )
    repo.add(
        "Synthetic CJK Memory",
        "合成示例：关于分布式检索系统的基础设计记录。",
        memory_id="m-zh-arch",
        privacy="shared",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    if fleet_compat:
        v_yaml = repo.root / "vault.yaml"
        v_yaml.write_text(
            v_yaml.read_text(encoding="utf-8") + "mcp:\n  fleet_compat: true\n",
            encoding="utf-8",
        )
    return repo


def _configure_adapter(
    repo: Repository,
    options: dict[str, Any],
    *,
    name: str | None = None,
    weight: float = 1.0,
) -> None:
    entry: dict[str, Any] = {
        "factory": "memfw_adapter_notebook_catalog:factory",
        "options": options,
        "weight": weight,
    }
    if name is not None:
        entry["name"] = name
    v_yaml = repo.root / "vault.yaml"
    v_yaml.write_text(
        v_yaml.read_text(encoding="utf-8")
        + "runtime:\n  recall:\n    adapters: "
        + json.dumps([entry])
        + "\n",
        encoding="utf-8",
    )


def _write_sample_snapshot(
    snap_dir: Path,
    *,
    synced_at: str = "2026-12-03T05:00:00Z",
    notebooks: list[NotebookRecord] | None = None,
) -> None:
    if notebooks is None:
        notebooks = [
            NotebookRecord(
                name="notebooks/abc123",
                display_name="Synthetic Quantum Reading",
                create_time="2026-01-01T00:00:00Z",
                sources=(
                    SourceRecord(
                        name="notebooks/abc123/sources/s1",
                        display_name="Intro to qubits (synthetic)",
                        mime_type="text/plain",
                        state="ACTIVE",
                    ),
                    SourceRecord(
                        name="notebooks/abc123/sources/s2",
                        display_name="Linear algebra primer (synthetic)",
                        mime_type="text/plain",
                        state="ACTIVE",
                    ),
                ),
            ),
            NotebookRecord(
                name="notebooks/zh-title",
                display_name="合成示例：机器学习读书笔记",
                create_time="2026-01-02T00:00:00Z",
                sources=(
                    SourceRecord(
                        name="notebooks/zh-title/sources/s1",
                        display_name="合成示例：梯度下降推导",
                        mime_type="text/plain",
                        state="ACTIVE",
                    ),
                ),
            ),
            NotebookRecord(
                name="notebooks/zh-source",
                display_name="合成示例：通用资料箱",
                create_time="2026-01-03T00:00:00Z",
                sources=(
                    SourceRecord(
                        name="notebooks/zh-source/sources/s1",
                        display_name="合成示例：机器学习入门",
                        mime_type="text/plain",
                        state="ACTIVE",
                    ),
                ),
            ),
        ]
    write_snapshot_atomic(snap_dir, notebooks, synced_at=synced_at, truncated=False)


def _mcp_request(
    repo_root: Path,
    request: dict[str, Any],
    *,
    fleet_compat: bool = True,
) -> dict[str, Any]:
    buf = io.StringIO()
    gw = Gateway(repo_root, fleet_compat=fleet_compat)
    with contextlib.redirect_stdout(buf):
        gw.handle(request)
    raw = buf.getvalue().strip()
    assert raw, "gateway produced no JSON-RPC reply"
    return json.loads(raw)  # type: ignore[no-any-return]


def _mcp_call(
    repo_root: Path,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    fleet_compat: bool = True,
) -> dict[str, Any]:
    resp = _mcp_request(
        repo_root,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        fleet_compat=fleet_compat,
    )
    assert isinstance(resp, dict)
    result = resp["result"]
    assert result["isError"] is False
    return json.loads(result["content"][0]["text"])  # type: ignore[no-any-return]


def _normalize_recall_for_golden(payload: dict[str, Any]) -> dict[str, Any]:
    copied = json.loads(json.dumps(payload))
    copied.pop("elapsed_ms", None)
    return copied  # type: ignore[no-any-return]


def test_unconfigured_recall_and_tools_list_are_byte_identical_to_baseline(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    list_req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    tools1 = _mcp_request(repo.root, list_req)
    tools2 = _mcp_request(repo.root, list_req)
    assert json.dumps(tools1, sort_keys=True) == json.dumps(tools2, sort_keys=True)
    r1 = _normalize_recall_for_golden(
        _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    )
    r2 = _normalize_recall_for_golden(
        _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    )
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
    assert all(row.get("source") != "notebooks" for row in r1["results"])
    assert "notebooks" not in r1["sources"]


def test_configured_source_contributes_pointer_rows_without_body(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    snap_dir = tmp_path / "snap"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)
    _configure_adapter(repo, {"snapshot_dir": str(snap_dir), "privacy": "shared"})

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
    assert len(nb_rows) == 1
    row = nb_rows[0]
    assert row["title"] == "Synthetic Quantum Reading"
    assert row["matched_sources"] == ["Intro to qubits (synthetic)"]
    assert row["synced_at"] == now_iso
    assert isinstance(row["score"], float) and row["score"] > 0
    assert row["privacy"] == "shared"
    for forbidden in ("body", "content", "snippet", "text", "url"):
        assert forbidden not in row
    assert "notebooks" not in payload["degraded"]


def test_cjk_query_ranks_title_match_above_source_only_match(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snap"
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    _write_sample_snapshot(snap_dir, synced_at="2026-12-03T05:00:00Z")
    provider = NotebookCatalogProvider(
        parse_config({"snapshot_dir": str(snap_dir), "privacy": "shared"}),
        clock=lambda: now,
    )
    rows = provider.search_pointers(
        "机器学习",
        limit=10,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="",
        as_of=None,
    )
    assert len(rows) == 2
    assert rows[0]["title"] == "合成示例：机器学习读书笔记"
    assert rows[1]["title"] == "合成示例：通用资料箱"
    assert rows[1]["matched_sources"] == ["合成示例：机器学习入门"]
    assert rows[0]["score"] > rows[1]["score"]

    # Natural-language Chinese question should also hit both with title ranked first.
    nat_rows = provider.search_pointers(
        "我之前收集过关于机器学习的资料吗",
        limit=10,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="",
        as_of=None,
    )
    assert [r["title"] for r in nat_rows] == [
        "合成示例：机器学习读书笔记",
        "合成示例：通用资料箱",
    ]


def test_no_match_returns_zero_rows_and_not_degraded(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    snap_dir = tmp_path / "snap"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)
    _configure_adapter(repo, {"snapshot_dir": str(snap_dir), "privacy": "shared"})

    payload = _mcp_call(repo.root, "recall", {"query": "xylophone_absent_term", "limit": 10})
    assert all(row.get("source") != "notebooks" for row in payload["results"])
    assert "notebooks" not in payload["degraded"]
    assert "source_unavailable:notebooks" not in payload["retrieval_health"]["reasons"]


def test_default_privacy_and_invalid_privacy_hide_all_rows_under_default_clearance(
    tmp_path: Path,
) -> None:
    snap_dir = tmp_path / "snap"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)

    cases: list[dict[str, Any]] = [
        {"snapshot_dir": str(snap_dir)},  # omitted privacy -> local-private
        {"snapshot_dir": str(snap_dir), "privacy": ""},
        {"snapshot_dir": str(snap_dir), "privacy": "   "},
        {"snapshot_dir": str(snap_dir), "privacy": None},
        {"snapshot_dir": str(snap_dir), "privacy": 5},
        {"snapshot_dir": str(snap_dir), "privacy": "weird"},
    ]
    for idx, opts in enumerate(cases):
        case_dir = tmp_path / f"case-{idx}"
        case_dir.mkdir()
        repo = _make_vault(case_dir)
        _configure_adapter(repo, opts)
        payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
        nb_rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
        assert nb_rows == [], f"failed for opts={opts!r}"
        assert payload["output_meta"]["withheld"]["privacy"] >= 1


def test_missing_snapshot_degrades_cleanly_while_memories_return(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    empty_dir = tmp_path / "empty-snap"
    empty_dir.mkdir()
    _configure_adapter(repo, {"snapshot_dir": str(empty_dir), "privacy": "shared"})

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    assert any(row.get("source") == "memory" for row in payload["results"])
    assert all(row.get("source") != "notebooks" for row in payload["results"])
    assert payload["degraded"].get("notebooks") == "source_unavailable:notebooks"
    assert "source_unavailable:notebooks" in payload["retrieval_health"]["reasons"]


def test_stale_72h_returns_stale_true_and_not_degraded(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    snap_dir = tmp_path / "snap-stale"
    old_iso = (datetime.now(UTC) - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=old_iso)
    _configure_adapter(repo, {"snapshot_dir": str(snap_dir), "privacy": "shared"})

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
    assert len(nb_rows) == 1
    assert nb_rows[0]["stale"] is True
    assert "notebooks" not in payload["degraded"]
    assert "source_unavailable:notebooks" not in payload["retrieval_health"]["reasons"]


def test_too_old_200h_reports_index_stale_and_source_unavailable(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    snap_dir = tmp_path / "snap-expired"
    expired_iso = (datetime.now(UTC) - timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=expired_iso)

    provider = factory({"snapshot_dir": str(snap_dir), "privacy": "shared"})
    avail = provider.available()
    assert not avail.available and avail.reason == "index_stale"
    with pytest.raises(ProviderUnavailable) as caught:
        provider.search_pointers(
            "qubits",
            limit=5,
            budget=RecallBudget(timeout_seconds=2.0),
            tenant="",
            as_of=None,
        )
    assert caught.value.code == "index_stale"

    _configure_adapter(repo, {"snapshot_dir": str(snap_dir), "privacy": "shared"})
    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    assert all(row.get("source") != "notebooks" for row in payload["results"])
    assert payload["degraded"].get("notebooks") == "source_unavailable:notebooks"
    assert "source_unavailable:notebooks" in payload["retrieval_health"]["reasons"]


def test_link_template_builds_url_and_custom_source_name_override(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    snap_dir = tmp_path / "snap-link"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)
    _configure_adapter(
        repo,
        {
            "snapshot_dir": str(snap_dir),
            "privacy": "shared",
            "link_template": "https://example.invalid/nb/{id}",
        },
        name="my_catalog",
    )

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [row for row in payload["results"] if row.get("source") == "my_catalog"]
    assert len(nb_rows) == 1
    assert nb_rows[0]["url"] == "https://example.invalid/nb/abc123"


def test_two_stage_runtime_recall_also_supports_pointer_adapter_and_clearance(
    tmp_path: Path,
) -> None:
    repo = _make_vault(tmp_path, fleet_compat=False)
    snap_dir = tmp_path / "snap-twostage"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)
    _configure_adapter(
        repo,
        {
            "snapshot_dir": str(snap_dir),
            "privacy": "shared",
            "link_template": "https://example.invalid/nb/{id}",
        },
    )

    rt = build_runtime(repo.root, record_access=False)
    payload = rt.recall_query("qubits", limit=10)
    nb_rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
    assert len(nb_rows) == 1
    assert nb_rows[0]["url"] == "https://example.invalid/nb/abc123"
    assert "body" not in nb_rows[0]


def test_limit_caps_results_and_tenant_isolation_fails_closed(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snap-limit"
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    notebooks = [
        NotebookRecord(
            name=f"notebooks/n{i}",
            display_name=f"Synthetic Quantum Notebook {i}",
            sources=(),
        )
        for i in range(8)
    ]
    write_snapshot_atomic(
        snap_dir,
        notebooks,
        synced_at="2026-12-03T05:00:00Z",
        truncated=False,
    )
    provider = NotebookCatalogProvider(
        parse_config({"snapshot_dir": str(snap_dir), "privacy": "shared"}),
        clock=lambda: now,
    )
    rows = provider.search_pointers(
        "quantum",
        limit=3,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="",
        as_of=None,
    )
    assert len(rows) == 3
    other_tenant = provider.search_pointers(
        "quantum",
        limit=10,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="alpha",
        as_of=None,
    )
    assert other_tenant == ()
