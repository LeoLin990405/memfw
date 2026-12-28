"""Follow-up tests for Fleet recall memory_metadata deadline and rollback switch (int082a M-9)."""

from __future__ import annotations

import contextlib
import io
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import memfw.runtime.fleet_compat as fleet_compat
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway

QUERY = "alpha"


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_APP",
        "MEMFW_SESSION_ID",
        "FLEET_MEMORY_APP",
        "MEMFW_ROOT",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_USAGE_SIGNAL",
        "MEMFW_RECORD_ACCESS",
        "MEMFW_TENANT",
    ):
        monkeypatch.delenv(var, raising=False)


def _write_large_vault(root: Path, count: int = 1500) -> Repository:
    repo = Repository(root)
    repo.init()
    tags_yaml = "".join(f"  - tag-{k:02d}\n" for k in range(30))
    about_yaml = "".join(f"  - c-topic-{k:02d}\n" for k in range(10))
    body = "word " * 700
    for idx in range(count):
        mem_id = f"m-{idx:04d}"
        text = (
            "---\n"
            f"id: {mem_id}\n"
            f"title: Memory {idx}\n"
            "type: fact\n"
            "privacy: public\n"
            "created_at: 2026-12-01T00:00:00Z\n"
            "updated_at: 2026-12-01T00:00:00Z\n"
            f"tags:\n{tags_yaml}"
            f"about:\n{about_yaml}"
            "---\n\n" + ("alpha signal target\n" if idx == 0 else f"{body}\n")
        )
        path = repo.memories_dir / f"{mem_id}.md"
        assert len(text.encode("utf-8")) < 8192
        path.write_text(text, encoding="utf-8")
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _gateway(root: Path) -> Gateway:
    gw = Gateway(root, fleet_compat=True, app="probe")
    with contextlib.redirect_stdout(io.StringIO()):
        gw.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "probe"}},
            }
        )
    return gw


def _call(gw: Gateway, tool: str, arguments: dict[str, Any], req_id: int = 2) -> dict[str, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gw.handle(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
    resp = json.loads(out.getvalue().strip().splitlines()[-1])
    assert resp["result"]["isError"] is False, resp
    return json.loads(resp["result"]["content"][0]["text"])  # type: ignore[no-any-return]


def _is_busy(payload: dict[str, Any]) -> bool:
    degraded = payload.get("degraded") or {}
    if isinstance(degraded, dict) and any(
        isinstance(v, str) and v.startswith("source_busy:") for v in degraded.values()
    ):
        return True
    reasons = (payload.get("retrieval_health") or {}).get("reasons") or []
    return any(isinstance(r, str) and r.startswith("source_busy:") for r in reasons)


def _write_vault_yaml(repo: Repository, text: str) -> None:
    (repo.root / "vault.yaml").write_text(text, encoding="utf-8")


def _wait_inflight_drained(gw: Gateway, timeout: float = 15.0) -> None:
    """Wait until background recall worker threads on ``gw`` release all inflight slots."""
    registry = gw._engine()._runtime.recall_inflight
    deadline = time.monotonic() + timeout
    with registry._changed:
        while sum(registry.counts.values()) > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            registry._changed.wait(min(remaining, 0.25))


# --- Unit tests for _collect_visible_concept_latest and TimeoutError mapping ---


def test_collect_visible_concept_latest_checks_deadline_per_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    for idx in range(3):
        (repo.memories_dir / f"m-{idx:02d}.md").write_text(
            f"---\nid: m-{idx:02d}\ntitle: M {idx}\ntype: fact\nprivacy: public\n"
            "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
            "about: [c-topic]\n---\n\nbody\n",
            encoding="utf-8",
        )

    clock = [10.0]
    monkeypatch.setattr(fleet_compat.time, "monotonic", lambda: clock[0])
    orig_inspect = fleet_compat._inspect_live_memory_file
    inspected: list[str] = []

    def advancing_inspect(path: Path, *args: Any, **kwargs: Any) -> Any:
        inspected.append(path.name)
        clock[0] = 20.0
        return orig_inspect(path, *args, **kwargs)

    monkeypatch.setattr(fleet_compat, "_inspect_live_memory_file", advancing_inspect)
    with pytest.raises(TimeoutError):
        fleet_compat._collect_visible_concept_latest(
            repo.root,
            tenant="",
            allowed_sources=(),
            clearance=frozenset({"public", "shared"}),
            legacy_privacy="local-private",
            lifecycle=None,
            now=datetime.now(UTC),
            deadline=15.0,
        )
    assert inspected == ["m-00.md"]


def test_metadata_worker_timeout_error_maps_to_source_timeout_not_source_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    (repo.memories_dir / "m-row1.md").write_text(
        "---\nid: m-row1\ntitle: Row One\ntype: fact\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        "about: [c-topic]\n---\n\nalpha signal target\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    def raise_timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(fleet_compat, "_collect_visible_concept_latest", raise_timeout)
    res = _call(_gateway(repo.root), "recall", {"query": QUERY})
    assert res["degraded"] == {"memory_metadata": "source_timeout:memory_metadata"}
    assert "source_timeout:memory_metadata" in res["retrieval_health"]["reasons"]
    assert "source_error:memory_metadata" not in res["retrieval_health"]["reasons"]


def test_metadata_worker_deadline_matches_source_timeout_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``source_timeouts.memory_metadata`` is earlier than ``memory``, worker gets it."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    (repo.memories_dir / "m-row1.md").write_text(
        "---\nid: m-row1\ntitle: Row One\ntype: fact\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        "about: [c-topic]\n---\n\nalpha signal target\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    _write_vault_yaml(
        repo,
        "runtime:\n  recall:\n    source_timeouts:\n"
        "      memory: 5.0\n      memory_metadata: 0.25\n",
    )
    seen_deadlines: list[float | None] = []
    orig_collect = fleet_compat._collect_visible_concept_latest

    def spy_collect(*args: Any, **kwargs: Any) -> Any:
        seen_deadlines.append(kwargs.get("deadline"))
        return orig_collect(*args, **kwargs)

    monkeypatch.setattr(fleet_compat, "_collect_visible_concept_latest", spy_collect)
    t0 = time.monotonic()
    _call(_gateway(repo.root), "recall", {"query": QUERY})
    assert len(seen_deadlines) == 1
    dl = seen_deadlines[0]
    assert dl is not None
    assert 0.1 <= (dl - t0) <= 0.4


# --- Large vault timing & rollback switch scenarios ---------------------------


@pytest.mark.load_sensitive
def test_m9_large_vault_default_on_immediate_retry_not_busy_and_bounded(tmp_path: Path) -> None:
    repo = _write_large_vault(tmp_path / "vault", count=1500)
    _write_vault_yaml(
        repo,
        "runtime:\n  recall:\n    max_inflight: 1\n    source_timeouts:\n      memory: 0.15\n",
    )
    gw = _gateway(repo.root)

    t0 = time.monotonic()
    first = _call(gw, "recall", {"query": QUERY}, req_id=2)
    first_elapsed = time.monotonic() - t0
    assert first["degraded"].get("memory_metadata") == "source_timeout:memory_metadata"
    assert first_elapsed <= 0.15 + 0.1 + 0.2

    busy = 0
    for i in range(20):
        res = _call(gw, "recall", {"query": QUERY}, req_id=10 + i)
        if _is_busy(res):
            busy += 1
        assert any(r["source"] == "memory" for r in res["results"])
    assert busy == 0


@pytest.mark.load_sensitive
def test_m9_rollback_switch_false_restores_v082_busy_and_non_bool_stays_on(
    tmp_path: Path,
) -> None:
    repo = _write_large_vault(tmp_path / "vault", count=1500)

    # 1. Boolean false turns deadline off -> immediate retry becomes busy like v0.8.2
    _write_vault_yaml(
        repo,
        "runtime:\n"
        "  recall:\n"
        "    max_inflight: 1\n"
        "    source_timeouts:\n"
        "      memory: 0.15\n"
        "    memory_metadata_deadline: false\n",
    )
    gw_off = _gateway(repo.root)
    busy_off = 0
    for i in range(20):
        res = _call(gw_off, "recall", {"query": QUERY}, req_id=100 + i)
        if _is_busy(res):
            busy_off += 1
    assert busy_off >= 1
    _wait_inflight_drained(gw_off)

    # 2. Non-boolean values ("false", 0, null) keep metadata deadline ON, no config_error
    for raw_val in ('"false"', "0", "null"):
        _write_vault_yaml(
            repo,
            "runtime:\n"
            "  recall:\n"
            "    max_inflight: 1\n"
            "    source_timeouts:\n"
            "      memory: 0.15\n"
            f"    memory_metadata_deadline: {raw_val}\n",
        )
        gw = _gateway(repo.root)
        busy = 0
        for i in range(20):
            res = _call(gw, "recall", {"query": QUERY}, req_id=200 + i)
            assert res["ok"] is True
            if _is_busy(res):
                busy += 1
        _wait_inflight_drained(gw)
        assert busy == 0, f"expected 0 busy for {raw_val}, got {busy}"


@pytest.mark.load_sensitive
def test_m9_switch_takes_effect_without_restart(tmp_path: Path) -> None:
    repo = _write_large_vault(tmp_path / "vault", count=1500)
    _write_vault_yaml(
        repo,
        "runtime:\n  recall:\n    max_inflight: 1\n    source_timeouts:\n      memory: 0.15\n",
    )
    gw = _gateway(repo.root)

    busy_before = 0
    for i in range(20):
        res = _call(gw, "recall", {"query": QUERY}, req_id=10 + i)
        if _is_busy(res):
            busy_before += 1
    assert busy_before == 0

    _write_vault_yaml(
        repo,
        "runtime:\n"
        "  recall:\n"
        "    max_inflight: 1\n"
        "    source_timeouts:\n"
        "      memory: 0.15\n"
        "    memory_metadata_deadline: false\n",
    )
    busy_after = 0
    for i in range(20):
        res = _call(gw, "recall", {"query": QUERY}, req_id=50 + i)
        if _is_busy(res):
            busy_after += 1
    assert busy_after >= 1
    _wait_inflight_drained(gw)


def test_memory_metadata_deadline_yaml_1_1_booleans_and_non_bools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YAML 1.1 bare ``no``/``off`` parse as ``bool False`` and turn the switch off."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    (repo.memories_dir / "m-row1.md").write_text(
        "---\nid: m-row1\ntitle: Row One\ntype: fact\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        "about: [c-topic]\n---\n\nalpha signal target\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    seen_deadlines: list[float | None] = []
    orig_collect = fleet_compat._collect_visible_concept_latest

    def spy_collect(*args: Any, **kwargs: Any) -> Any:
        seen_deadlines.append(kwargs.get("deadline"))
        return orig_collect(*args, **kwargs)

    monkeypatch.setattr(fleet_compat, "_collect_visible_concept_latest", spy_collect)
    gw = _gateway(repo.root)

    for yaml_val, expect_none in [
        (None, False),  # absent -> default on (with finite total_timeout)
        ("true", False),
        ("yes", False),
        ("on", False),
        ('"false"', False),
        ("0", False),
        ("null", False),
        ("false", True),
        ("no", True),
        ("off", True),
    ]:
        if yaml_val is None:
            _write_vault_yaml(repo, "runtime:\n  recall:\n    total_timeout_seconds: 5.0\n")
        else:
            _write_vault_yaml(
                repo,
                f"runtime:\n  recall:\n    total_timeout_seconds: 5.0\n"
                f"    memory_metadata_deadline: {yaml_val}\n",
            )
        seen_deadlines.clear()
        _call(gw, "recall", {"query": QUERY})
        assert len(seen_deadlines) == 1
        if expect_none:
            assert seen_deadlines[0] is None, f"expected None for {yaml_val}"
        else:
            assert seen_deadlines[0] is not None, f"expected finite deadline for {yaml_val}"


def test_memory_status_unchanged_across_metadata_switch_values(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    (repo.memories_dir / "m-row1.md").write_text(
        "---\nid: m-row1\ntitle: Row One\ntype: fact\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        "about: [c-topic]\n---\n\nalpha signal target\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    gw = _gateway(repo.root)

    outputs: list[str] = []
    for suffix in [
        "{}\n",
        "runtime:\n  recall:\n    memory_metadata_deadline: true\n",
        "runtime:\n  recall:\n    memory_metadata_deadline: false\n",
        'runtime:\n  recall:\n    memory_metadata_deadline: "x"\n',
    ]:
        _write_vault_yaml(repo, suffix)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gw.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "memory_status", "arguments": {}},
                }
            )
        resp = json.loads(out.getvalue().strip().splitlines()[-1])
        assert resp["result"]["isError"] is False
        outputs.append(resp["result"]["content"][0]["text"])

    assert len(set(outputs)) == 1
