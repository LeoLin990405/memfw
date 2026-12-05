"""Status and shadow log projections keep the policy accepted by their request."""

from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime.runtime import Runtime
from tests.test_cursor_081_shadowlog_hold import _read_shadow_row
from tests.test_wire_fleet_notes_gateway import _call_tool


def test_native_status_uses_accepted_privacy(tmp_path, monkeypatch):
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure({**repo.read_config(), "legacy_privacy_default": "public"})
    repo.add("Fixture", "Fixture", memory_id="fixture")
    runtime = Gateway(repo.root, clearance="public").runtime
    accept = runtime.vault_yaml_snapshot

    def rotate(*args, **kwargs):
        snapshot = accept(*args, **kwargs)
        repo.config_path.write_bytes(b"\xff")
        return snapshot

    monkeypatch.setattr(runtime, "vault_yaml_snapshot", rotate)
    assert runtime.status(repo)["memories"] == 1


@pytest.mark.parametrize("entry", ["native", "fleet"])
@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_trace_uses_accepted_policy_and_live_document(
    tmp_path: Path,
    monkeypatch,
    capsys,
    entry,
    mode,
):
    repo = Repository(tmp_path.resolve() / "vault")
    repo.init()
    log = repo.root.parent / "outside" / "trace.jsonl"
    repo.configure(
        {
            **repo.read_config(),
            "legacy_privacy_default": "public",
            "runtime": {"recall": {"adapter_mode": mode, "shadow_log": str(log)}},
        }
    )
    repo.add("Calibrator", "Calibration procedure", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    gateway = Gateway(repo.root, clearance="public", app="codex", fleet_compat=entry == "fleet")
    write = Runtime._write_recall_shadow

    def rotate(runtime, *args, **kwargs):
        repo.config_path.write_bytes(b"\xff")
        return write(runtime, *args, **kwargs)

    monkeypatch.setattr(Runtime, "_write_recall_shadow", rotate)
    if entry == "fleet":
        page, error = _call_tool(gateway, "recall", {"query": "Calibrator"}, capsys=capsys)
    else:
        page, error = _call_tool(
            gateway, "memory_search", {"query": "Calibrator", "mode": "two_stage"}, capsys=capsys
        )
    assert not error and [row["id"] for row in page["results"]] == ["fixture"]
    assert _read_shadow_row(log)["ids"] == ["fixture"]


def test_usage_projection_keeps_accepted_visibility_and_switch(tmp_path, monkeypatch):
    from memfw.usage import SqliteUsageSink, projection_path

    monkeypatch.setenv("HOME", str(tmp_path))
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure(
        {
            **repo.read_config(),
            "legacy_privacy_default": "public",
            "runtime": {"usage": {"enabled": True}},
        }
    )
    repo.add("Usage", "Signal", memory_id="fixture")
    runtime = Gateway(repo.root, clearance="public").runtime
    accepted = runtime.vault_yaml_snapshot(repo.root)
    repo.config_path.write_bytes(b"\xff")
    assert runtime.memory_used(["fixture"], "s1", app="codex", vault_yaml=accepted) == {"ok": True}
    assert SqliteUsageSink(projection_path(repo.root)).counts() == {"fixture": 1}
