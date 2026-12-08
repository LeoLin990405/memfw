"""Fleet get and propose make every admission decision from one accepted snapshot."""

import json
from datetime import UTC, datetime

import pytest

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime.fleet_compat import FleetCompatEngine
from memfw.runtime.runtime import Runtime
from tests.test_s4_mcp_fleet_compat import _stable_id
from tests.test_wire_fleet_notes_gateway import _rpc


@pytest.mark.parametrize("tool", ["memory_get", "memory_propose"])
def test_fleet_admission_uses_one_policy_generation(tmp_path, monkeypatch, capsys, tool):
    repo = Repository(tmp_path / "vault")
    repo.init()
    relative = "guides/fixture.md"
    mid = _stable_id(relative)
    repo.add("Fixture", "Fixture", memory_id=mid, tags=[f"fleet_path:{relative}"])
    meta = repo.root / "fixture-index.json"
    meta.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).isoformat(),
                "root": "/synthetic/files",
                "stats": {"items": 1},
                "items": [
                    {"path": relative, "privacy": "local-private", "lifecycle": "active"},
                ],
            }
        )
    )
    original = repo.read_config()
    policy_a = {
        **original,
        "legacy_privacy_default": "public",
        "runtime": {"recall": {"lifecycle_source": str(meta)}},
    }
    policy_b = {**original, "legacy_privacy_default": "local-private"}
    repo.configure(policy_a)
    gw = Gateway(repo.root, fleet_compat=True, clearance="public", app="codex")
    args = {"path": f"memories/{mid}.md"}
    if tool == "memory_propose":
        args["lifecycle"] = "retired"

    def denied():
        result = _rpc(gw, "tools/call", {"name": tool, "arguments": args}, capsys=capsys)["result"]
        assert result.get("isError") is True
        assert result["content"] == [{"type": "text", "text": "not found"}]
        assert not (repo.root / "_candidates" / "proposals").exists()

    # The same document is readable when both restrictions are absent.
    repo.configure({**original, "legacy_privacy_default": "public"})
    result = _rpc(
        gw, "tools/call", {"name": "memory_get", "arguments": {"memory_id": mid}}, capsys=capsys
    )["result"]
    assert not result.get("isError"), result
    repo.configure(policy_a)
    denied()
    repo.configure(policy_b)
    denied()
    repo.configure(policy_a)
    read_snapshot = Runtime.vault_yaml_snapshot
    load_lifecycle = FleetCompatEngine._load_lifecycle_strict
    accepted = []

    def accept_then_replace(runtime, *args, **kwargs):
        snapshot = read_snapshot(runtime, *args, **kwargs)
        assert not accepted, "request attempted to accept another configuration"
        accepted.append(snapshot)
        repo.configure(policy_b)
        return snapshot

    def check_lifecycle_snapshot(compat, repository, **kwargs):
        assert accepted and kwargs.get("vault_yaml") is accepted[0]
        return load_lifecycle(compat, repository, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Runtime, "vault_yaml_snapshot", accept_then_replace)
        patch.setattr(FleetCompatEngine, "_load_lifecycle_strict", check_lifecycle_snapshot)
        denied()
        assert len(accepted) == 1
    denied()


def test_fleet_status_counts_with_the_accepted_privacy_and_wiring(tmp_path, monkeypatch, capsys):
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure({**repo.read_config(), "legacy_privacy_default": "public"})
    repo.add("Fixture", "Fixture", memory_id="fixture")
    gateway = Gateway(repo.root, app="codex", clearance="public", fleet_compat=True)
    read_snapshot = Runtime.vault_yaml_snapshot

    def rotate(runtime, *args, **kwargs):
        accepted = read_snapshot(runtime, *args, **kwargs)
        repo.config_path.write_bytes(b"\xff")
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(Runtime, "vault_yaml_snapshot", rotate)
        response = _rpc(
            gateway, "tools/call", {"name": "memory_status", "arguments": {}}, capsys=capsys
        )["result"]
    assert not response.get("isError"), response
    status = json.loads(response["content"][0]["text"])
    assert status["memories"] == 1
    assert not any(s.startswith("recall_adapter_error:") for s in status["issues"])
    rejected = _rpc(
        gateway, "tools/call", {"name": "memory_status", "arguments": {}}, capsys=capsys
    )["result"]
    assert rejected["content"] == [{"type": "text", "text": "config_error"}]
