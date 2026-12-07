"""Unit and integration tests for D4/D8: notebook catalog provider & N1 core changes."""

from __future__ import annotations

import contextlib
import io
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import memfw_adapter_notebook_catalog.snapshot as snapshot_mod
import pytest
from memfw_adapter_notebook_catalog import NotebookCatalogProvider, factory
from memfw_adapter_notebook_catalog.config import parse_config
from memfw_adapter_notebook_catalog.snapshot import (
    NotebookRecord,
    SnapshotError,
    SnapshotMeta,
    SourceRecord,
    read_snapshot_meta_and_stat_key,
    write_snapshot_atomic,
)

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.types import ProviderUnavailable, RecallBudget
from memfw.runtime import build_runtime

_POINTER_BASE_KEYS = frozenset(
    {"source", "title", "matched_sources", "synced_at", "stale", "score", "okf"}
)
_BODY_KEYS = frozenset({"snippet", "body", "text", "content", "full_text", "excerpt"})


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    monkeypatch.delenv("MEMFW_TEST_NOW", raising=False)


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


def _configure_adapters(repo: Repository, entries: list[dict[str, Any]]) -> None:
    v_yaml = repo.root / "vault.yaml"
    v_yaml.write_text(
        v_yaml.read_text(encoding="utf-8")
        + "runtime:\n  recall:\n    adapters: "
        + json.dumps(entries)
        + "\n",
        encoding="utf-8",
    )


def _configure_adapter(
    repo: Repository,
    options: dict[str, Any],
    *,
    weight: float = 1.0,
    timeout_s: float | None = None,
) -> None:
    entry: dict[str, Any] = {
        "factory": "memfw_adapter_notebook_catalog:factory",
        "source": "notebooks",
        "options": options,
        "weight": weight,
    }
    if timeout_s is not None:
        entry["timeout_s"] = timeout_s
    _configure_adapters(repo, [entry])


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
            NotebookRecord(
                name="notebooks/zh-lib",
                display_name="合成示例：资料库管理与茶道",
                create_time="2026-01-04T00:00:00Z",
                sources=(
                    SourceRecord(
                        name="notebooks/zh-lib/sources/s1",
                        display_name="Synthetic C Programming Notes",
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


def test_configured_source_pointer_row_exact_keys_and_withheld_unchanged(tmp_path: Path) -> None:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    base_repo = _make_vault(base_dir)
    base_payload = _mcp_call(base_repo.root, "recall", {"query": "qubits", "limit": 10})

    conf_dir = tmp_path / "conf"
    conf_dir.mkdir()
    repo = _make_vault(conf_dir)
    snap_dir = tmp_path / "snap"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(
        snap_dir,
        synced_at=now_iso,
        notebooks=[
            NotebookRecord(
                name="notebooks/abc123",
                display_name="Synthetic Qubits Reading",
                sources=(
                    SourceRecord(
                        name="notebooks/abc123/sources/s1",
                        display_name="Intro to qubits (synthetic)",
                    ),
                    SourceRecord(
                        name="notebooks/abc123/sources/s2",
                        display_name="Advanced qubits lab (synthetic)",
                    ),
                ),
            )
        ],
    )
    _configure_adapter(
        repo, {"snapshot_dir": str(snap_dir), "privacy": "shared"}, timeout_s=4.0
    )

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
    assert len(nb_rows) == 1
    row = nb_rows[0]
    assert set(row.keys()) == _POINTER_BASE_KEYS
    assert row["title"] == "Synthetic Qubits Reading"
    assert set(row["matched_sources"]) == {
        "Intro to qubits (synthetic)",
        "Advanced qubits lab (synthetic)",
    }
    assert row["synced_at"] == now_iso
    assert row["stale"] is False
    assert isinstance(row["score"], float) and row["score"] > 0
    assert row["okf"] == {"privacy": "shared"}
    assert not (_BODY_KEYS & set(row.keys()))
    assert "url" not in row
    assert "notebooks" not in payload["degraded"]
    assert payload["output_meta"]["withheld"] == base_payload["output_meta"]["withheld"]


def test_cjk_query_single_char_and_framing_safety_ranking(tmp_path: Path) -> None:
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

    # Natural-language Chinese question keeps title match ranked first.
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

    # Framing-word prefix ("资料库"), 1-char CJK ("茶"), and 1-char Latin ("C") all match.
    for q in ("资料库", "茶", "C"):
        found = provider.search_pointers(
            q,
            limit=10,
            budget=RecallBudget(timeout_seconds=2.0),
            tenant="",
            as_of=None,
        )
        assert any(r["title"] == "合成示例：资料库管理与茶道" for r in found), f"missed {q!r}"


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


@pytest.mark.parametrize(
    "opts_patch",
    [
        {},
        {"privacy": ""},
        {"privacy": "  "},
        {"privacy": None},
        {"privacy": 5},
        {"privacy": "weird"},
        {"privacy": "SHARED"},
        {"privacy": "\tshared\n"},
        {"privacy": " public"},
        {"privacy": "fleet"},
    ],
)
def test_privacy_exact_match_hides_under_default_and_shows_under_local_private_clearance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    opts_patch: dict[str, Any],
) -> None:
    snap_dir = tmp_path / "snap"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)

    repo = _make_vault(tmp_path)
    _configure_adapter(repo, {"snapshot_dir": str(snap_dir), **opts_patch})

    # Default clearance (public,shared) hides all rows and does not alter output_meta.withheld.
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    default_payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    assert [r for r in default_payload["results"] if r.get("source") == "notebooks"] == []
    assert default_payload["output_meta"]["withheld"]["privacy"] == 0

    # Clearance allowing local-private surfaces the rows with okf.privacy == "local-private".
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared,local-private")
    priv_payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [r for r in priv_payload["results"] if r.get("source") == "notebooks"]
    assert len(nb_rows) == 1
    assert nb_rows[0]["okf"] == {"privacy": "local-private"}


def test_missing_snapshot_degrades_cleanly_while_memories_return(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    empty_dir = tmp_path / "empty-snap"
    empty_dir.mkdir()
    _configure_adapter(repo, {"snapshot_dir": str(empty_dir), "privacy": "shared"})

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    assert any(row.get("source") == "memory" for row in payload["results"])
    assert all(row.get("source") != "notebooks" for row in payload["results"])
    assert "notebooks" in payload["degraded"]
    assert "memory" not in payload["degraded"]
    assert "source_unavailable:notebooks" in payload["retrieval_health"]["reasons"]


@pytest.mark.parametrize("bad_snap", ["<OMIT>", None, "", "   ", 5])
def test_invalid_snapshot_dir_does_not_raise_at_load_and_degrades_at_recall(
    tmp_path: Path, bad_snap: Any
) -> None:
    repo = _make_vault(tmp_path)
    opts: dict[str, Any] = {"privacy": "shared"}
    if bad_snap != "<OMIT>":
        opts["snapshot_dir"] = bad_snap
    # Loading directly via factory must NOT raise.
    prov = factory(opts)
    assert not prov.available().available

    _configure_adapter(repo, opts)
    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    assert payload["ok"] is True
    assert any(row.get("source") == "memory" for row in payload["results"])
    assert all(row.get("source") != "notebooks" for row in payload["results"])
    assert "notebooks" in payload["degraded"]
    assert "memory" not in payload["degraded"]
    assert "source_unavailable:notebooks" in payload["retrieval_health"]["reasons"]


def test_testing_clock_stale_72h_expired_200h_and_ungated_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    snap_dir = tmp_path / "snap-clock"
    synced_dt = datetime.now(UTC) - timedelta(minutes=10)
    synced_iso = synced_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=synced_iso)
    _configure_adapter(repo, {"snapshot_dir": str(snap_dir), "privacy": "shared"})

    # 1) Only MEMFW_TEST_NOW set (+200h) without MEMFW_TESTING=1 -> ignored, fresh (stale=False).
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    monkeypatch.setenv(
        "MEMFW_TEST_NOW", (synced_dt + timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    ungated = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [row for row in ungated["results"] if row.get("source") == "notebooks"]
    assert len(nb_rows) == 1 and nb_rows[0]["stale"] is False
    assert "notebooks" not in ungated["degraded"]

    # 2) MEMFW_TESTING=1 + MEMFW_TEST_NOW (+72h) -> stale=True, not degraded.
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv(
        "MEMFW_TEST_NOW", (synced_dt + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    stale_payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    stale_rows = [row for row in stale_payload["results"] if row.get("source") == "notebooks"]
    assert len(stale_rows) == 1 and stale_rows[0]["stale"] is True
    assert "notebooks" not in stale_payload["degraded"]
    assert "source_unavailable:notebooks" not in stale_payload["retrieval_health"]["reasons"]

    # 3) MEMFW_TESTING=1 + MEMFW_TEST_NOW (+200h) -> unavailable:index_stale.
    monkeypatch.setenv(
        "MEMFW_TEST_NOW", (synced_dt + timedelta(hours=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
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

    expired = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    assert all(row.get("source") != "notebooks" for row in expired["results"])
    assert "index_stale" in expired["degraded"].get("notebooks", "")
    assert "source_unavailable:notebooks" in expired["retrieval_health"]["reasons"]


def test_core_change_b_isolates_sibling_and_self_load_failures(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snap-iso"
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_sample_snapshot(snap_dir, synced_at=now_iso)

    # Case 1: valid notebooks + broken sibling adapter -> memory AND notebooks both return.
    d1 = tmp_path / "case1"
    d1.mkdir()
    r1 = _make_vault(d1)
    _configure_adapters(
        r1,
        [
            {
                "factory": "memfw_adapter_notebook_catalog:factory",
                "source": "notebooks",
                "options": {"snapshot_dir": str(snap_dir), "privacy": "shared"},
            },
            {"factory": "nonexistent_sibling_adapter_xyz:factory"},
        ],
    )
    p1 = _mcp_call(r1.root, "recall", {"query": "qubits", "limit": 10})
    assert any(row.get("source") == "memory" for row in p1["results"])
    assert any(row.get("source") == "notebooks" for row in p1["results"])
    assert "memory" not in p1["degraded"]
    assert "notebooks" not in p1["degraded"]
    assert "adapter_1" in p1["degraded"]

    # Case 2: notebooks bad_link_template -> only notebooks degrades, memory returns, no leak.
    d2 = tmp_path / "case2"
    d2.mkdir()
    r2 = _make_vault(d2)
    bad_tpl = "https://example.invalid/nb/no-placeholder-secret-marker"
    _configure_adapter(
        r2,
        {
            "snapshot_dir": str(snap_dir),
            "privacy": "shared",
            "link_template": bad_tpl,
        },
    )
    p2 = _mcp_call(r2.root, "recall", {"query": "qubits", "limit": 10})
    assert p2["ok"] is True
    assert any(row.get("source") == "memory" for row in p2["results"])
    assert all(row.get("source") != "notebooks" for row in p2["results"])
    assert "notebooks" in p2["degraded"]
    assert "memory" not in p2["degraded"]
    assert "source_unavailable:notebooks" in p2["retrieval_health"]["reasons"]
    assert bad_tpl not in json.dumps(p2)

    # Case 3: a memory-only unimportable entry has no pointer source. Fleet recall
    # fail-closes that list as config_error (0.8.1). It does not return memory rows
    # or publish adapter_0 / not_importable. Case 1 still isolates because its
    # sibling declares source: notebooks.
    d3 = tmp_path / "case3"
    d3.mkdir()
    r3 = _make_vault(d3)
    _configure_adapters(r3, [{"factory": "nonexistent_notebooks_mod_xyz:factory"}])
    p3 = _mcp_call(r3.root, "recall", {"query": "qubits", "limit": 10})
    assert p3["ok"] is True
    assert all(row.get("source") != "memory" for row in p3["results"])
    assert p3["degraded"].get("memory") == "config_error"
    assert "adapter_0" not in p3["degraded"]
    blob3 = json.dumps(p3)
    assert "nonexistent_notebooks_mod_xyz" not in blob3
    assert "not_importable" not in blob3


def test_link_template_builds_url_and_two_stage_scope_all_labels_safe(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path, fleet_compat=True)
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
    )

    payload = _mcp_call(repo.root, "recall", {"query": "qubits", "limit": 10})
    nb_rows = [row for row in payload["results"] if row.get("source") == "notebooks"]
    assert len(nb_rows) == 1
    assert set(nb_rows[0].keys()) == _POINTER_BASE_KEYS | {"url"}
    assert nb_rows[0]["url"] == "https://example.invalid/nb/abc123"

    # two_stage stays on the memory kernel. Notebooks rows are MCP recall only.
    rt = build_runtime(repo.root, record_access=False)
    ts_all = rt.search("qubits", limit=10, mode="two_stage", search_scope="all", labels=True)
    assert all(row.get("source") != "notebooks" for row in ts_all["results"])
    ts_events = rt.search("qubits", limit=10, mode="two_stage", search_scope="events")
    assert all(row.get("source") != "notebooks" for row in ts_events["results"])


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


def test_read_snapshot_meta_and_stat_key_retries_once_on_atomic_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "snap-rot-ok"
    gen1_notebooks = [
        NotebookRecord(name="notebooks/gen1", display_name="Synthetic Gen1", sources=())
    ]
    gen2_notebooks = [
        NotebookRecord(
            name="notebooks/gen2",
            display_name="Synthetic Gen2",
            sources=(SourceRecord(name="notebooks/gen2/sources/s1", display_name="Gen2 Source"),),
        )
    ]
    meta1 = write_snapshot_atomic(
        snap_dir, gen1_notebooks, synced_at="2026-12-03T05:00:00Z", truncated=False
    )

    real_read_meta: Callable[[Path], SnapshotMeta] = snapshot_mod.read_snapshot_meta
    real_stat_key: Callable[[Path, SnapshotMeta], tuple[int, int, int, int, int, int]] = (
        snapshot_mod.snapshot_stat_key
    )
    read_calls = 0
    stat_calls = 0
    in_writer = False
    meta2_holder: list[SnapshotMeta] = []

    def _spy_read_meta(path: Path) -> SnapshotMeta:
        nonlocal read_calls
        if not in_writer:
            read_calls += 1
        return real_read_meta(path)

    def _rotating_stat_key(
        path: Path, meta: SnapshotMeta
    ) -> tuple[int, int, int, int, int, int]:
        nonlocal stat_calls, in_writer
        stat_calls += 1
        if stat_calls == 1:
            assert meta == meta1
            in_writer = True
            try:
                meta2 = write_snapshot_atomic(
                    snap_dir,
                    gen2_notebooks,
                    synced_at="2026-12-03T05:05:00Z",
                    truncated=False,
                )
            finally:
                in_writer = False
            meta2_holder.append(meta2)
            assert meta2.data_file != meta1.data_file
            assert not (snap_dir / meta1.data_file).exists()
        return real_stat_key(path, meta)

    monkeypatch.setattr(snapshot_mod, "read_snapshot_meta", _spy_read_meta)
    monkeypatch.setattr(snapshot_mod, "snapshot_stat_key", _rotating_stat_key)

    got_meta, got_key = read_snapshot_meta_and_stat_key(snap_dir)
    assert read_calls == 2
    assert stat_calls == 2
    assert len(meta2_holder) == 1
    assert got_meta == meta2_holder[0]
    assert got_key == real_stat_key(snap_dir, meta2_holder[0])


def test_read_snapshot_meta_and_stat_key_fails_closed_when_data_file_did_not_rotate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "snap-no-rot"
    meta1 = write_snapshot_atomic(
        snap_dir,
        [NotebookRecord(name="notebooks/gen1", display_name="Synthetic Gen1", sources=())],
        synced_at="2026-12-03T05:00:00Z",
        truncated=False,
    )
    (snap_dir / meta1.data_file).unlink()

    real_read_meta: Callable[[Path], SnapshotMeta] = snapshot_mod.read_snapshot_meta
    real_stat_key: Callable[[Path, SnapshotMeta], tuple[int, int, int, int, int, int]] = (
        snapshot_mod.snapshot_stat_key
    )
    read_calls = 0
    stat_calls = 0

    def _spy_read_meta(path: Path) -> SnapshotMeta:
        nonlocal read_calls
        read_calls += 1
        return real_read_meta(path)

    def _spy_stat_key(
        path: Path, meta: SnapshotMeta
    ) -> tuple[int, int, int, int, int, int]:
        nonlocal stat_calls
        stat_calls += 1
        return real_stat_key(path, meta)

    monkeypatch.setattr(snapshot_mod, "read_snapshot_meta", _spy_read_meta)
    monkeypatch.setattr(snapshot_mod, "snapshot_stat_key", _spy_stat_key)

    with pytest.raises(SnapshotError) as exc_info:
        read_snapshot_meta_and_stat_key(snap_dir)
    assert exc_info.value.code == "invalid_snapshot"
    assert read_calls == 2
    assert stat_calls == 1


def test_read_snapshot_meta_and_stat_key_fails_closed_on_second_stat_failure_no_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "snap-double-rot"
    write_snapshot_atomic(
        snap_dir,
        [NotebookRecord(name="notebooks/gen1", display_name="Synthetic Gen1", sources=())],
        synced_at="2026-12-03T05:00:00Z",
        truncated=False,
    )

    real_read_meta: Callable[[Path], SnapshotMeta] = snapshot_mod.read_snapshot_meta
    real_stat_key: Callable[[Path, SnapshotMeta], tuple[int, int, int, int, int, int]] = (
        snapshot_mod.snapshot_stat_key
    )
    read_calls = 0
    stat_calls = 0
    in_writer = False

    def _spy_read_meta(path: Path) -> SnapshotMeta:
        nonlocal read_calls
        if not in_writer:
            read_calls += 1
        return real_read_meta(path)

    def _double_rotating_stat_key(
        path: Path, meta: SnapshotMeta
    ) -> tuple[int, int, int, int, int, int]:
        nonlocal stat_calls, in_writer
        stat_calls += 1
        next_gen = stat_calls + 1
        in_writer = True
        try:
            write_snapshot_atomic(
                snap_dir,
                [
                    NotebookRecord(
                        name=f"notebooks/gen{next_gen}",
                        display_name=f"Synthetic Gen{next_gen}",
                        sources=(),
                    )
                ],
                synced_at=f"2026-12-03T05:0{next_gen}:00Z",
                truncated=False,
            )
        finally:
            in_writer = False
        return real_stat_key(path, meta)

    monkeypatch.setattr(snapshot_mod, "read_snapshot_meta", _spy_read_meta)
    monkeypatch.setattr(snapshot_mod, "snapshot_stat_key", _double_rotating_stat_key)

    with pytest.raises(SnapshotError) as exc_info:
        read_snapshot_meta_and_stat_key(snap_dir)
    assert exc_info.value.code == "invalid_snapshot"
    assert read_calls == 2
    assert stat_calls == 2


def test_provider_available_and_search_succeed_across_atomic_generation_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "snap-provider-rot"
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    write_snapshot_atomic(
        snap_dir,
        [
            NotebookRecord(
                name="notebooks/gen1",
                display_name="Synthetic Alpha Orbit",
                sources=(),
            )
        ],
        synced_at="2026-12-03T05:00:00Z",
        truncated=False,
    )

    provider = NotebookCatalogProvider(
        parse_config({"snapshot_dir": str(snap_dir), "privacy": "shared"}),
        clock=lambda: now,
    )
    # Warm the provider cache on gen-1 first.
    warm = provider.search(
        "alpha",
        limit=5,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="",
        as_of=None,
    )
    assert [c.ref for c in warm] == ["notebooks/gen1"]

    real_stat_key: Callable[[Path, SnapshotMeta], tuple[int, int, int, int, int, int]] = (
        snapshot_mod.snapshot_stat_key
    )

    def _rotate_once_on_first_stat(
        next_records: list[NotebookRecord], next_synced_at: str
    ) -> list[int]:
        calls = [0]

        def _wrapped(
            path: Path, meta: SnapshotMeta
        ) -> tuple[int, int, int, int, int, int]:
            calls[0] += 1
            if calls[0] == 1:
                write_snapshot_atomic(
                    snap_dir,
                    next_records,
                    synced_at=next_synced_at,
                    truncated=False,
                )
            return real_stat_key(path, meta)

        monkeypatch.setattr(snapshot_mod, "snapshot_stat_key", _wrapped)
        return calls

    # 1) available() succeeds transparently across gen-1 -> gen-2 rotation.
    avail_calls = _rotate_once_on_first_stat(
        [
            NotebookRecord(
                name="notebooks/gen2",
                display_name="Synthetic Nebula Optics",
                sources=(
                    SourceRecord(
                        name="notebooks/gen2/sources/s1",
                        display_name="Synthetic Prism Calibration",
                    ),
                ),
            )
        ],
        "2026-12-03T05:10:00Z",
    )
    avail = provider.available()
    assert avail.available is True
    assert avail.reason == ""
    assert avail_calls[0] == 2

    # 2) search() (via _read_fresh_snapshot) succeeds transparently across gen-2 -> gen-3 rotation.
    search_calls = _rotate_once_on_first_stat(
        [
            NotebookRecord(
                name="notebooks/gen3",
                display_name="Synthetic Pulsar Atlas",
                sources=(
                    SourceRecord(
                        name="notebooks/gen3/sources/s1",
                        display_name="Synthetic Radio Timing",
                    ),
                ),
            )
        ],
        "2026-12-03T05:20:00Z",
    )
    candidates = provider.search(
        "pulsar",
        limit=5,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="",
        as_of=None,
    )
    assert search_calls[0] == 2
    assert [c.ref for c in candidates] == ["notebooks/gen3"]

    # 3) search_pointers() also returns gen-4 rows transparently across gen-3 -> gen-4 rotation.
    ptr_calls = _rotate_once_on_first_stat(
        [
            NotebookRecord(
                name="notebooks/gen4",
                display_name="Synthetic Quasar Catalog",
                sources=(
                    SourceRecord(
                        name="notebooks/gen4/sources/s1",
                        display_name="Synthetic Redshift Survey",
                    ),
                ),
            )
        ],
        "2026-12-03T05:30:00Z",
    )
    rows = provider.search_pointers(
        "quasar",
        limit=5,
        budget=RecallBudget(timeout_seconds=2.0),
        tenant="",
        as_of=None,
    )
    assert ptr_calls[0] == 2
    assert len(rows) == 1
    assert rows[0]["title"] == "Synthetic Quasar Catalog"
    assert rows[0]["synced_at"] == "2026-12-03T05:30:00Z"
