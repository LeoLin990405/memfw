"""A context pack and a review queue finish against their accepted configuration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import scripts.memfw_readonly_service as service
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime import build_runtime
from memfw.runtime.recall_wiring import RecallConfigError
from memfw.runtime.runtime import Runtime
from tests.test_context_slots import SHARE, _vault
from tests.test_corroboration_display import _queue_vault
from tests.test_r10_tool_dispatch import _request
from tests.test_readonly_service import httpd as httpd
from tests.test_readonly_service_v3 import _assert_error, _use_vault, _v3
from tests.test_readonly_service_v3 import disable_network as disable_network


def _rotate_after_accept(
    patch: pytest.MonkeyPatch, repo: Repository, replacement: bytes = b"\xff",
) -> list[Any]:
    capture = Runtime.vault_yaml_snapshot
    captured = []

    def swap(runtime: Runtime, *args: Any, **kwargs: Any) -> Any:
        snapshot = capture(runtime, *args, **kwargs)
        captured.append(snapshot)
        if len(captured) == 1:
            repo.config_path.write_bytes(replacement)
        return snapshot

    patch.setattr(Runtime, "vault_yaml_snapshot", swap)
    return captured


@pytest.mark.parametrize("clearance", [None, "public"])
@pytest.mark.parametrize(
    "args",
    [
        {"v": 1},
        {"v": 2, "policy": "compat_fts"},
        {"v": 2, "policy": "strict", "slots": ["core", "handoff", "topics", "current"]},
    ],
)
def test_mcp_context_reads_one_snapshot_then_rejects_the_bad_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: dict, clearance: str | None,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _vault(tmp_path, SHARE)
    repo.configure({**repo.read_config(), "runtime": {"context": {"current": True}}})
    repo.add(
        "Public anchor", "Fixture.", layer="anchor", memory_id="public-anchor", privacy="public",
    )
    gw = Gateway(repo.root, app="claude", clearance=clearance, fleet_compat=False)

    def call() -> dict:
        return _request(gw, "tools/call", name="memory_context", arguments=args)["result"]

    def stable(response: dict) -> dict:
        assert not response["isError"], response
        payload = json.loads(response["content"][0]["text"])
        payload.pop("generated_at", None)
        return payload

    expected = stable(call())
    assert "public-anchor" in json.dumps(expected)
    if "slots" in args:
        assert all("degraded" not in slot for slot in expected["slots"])
    # Fresh runtime exercises current-slot discovery on its first request as well.
    gw = Gateway(repo.root, app="claude", clearance=clearance, fleet_compat=False)
    with monkeypatch.context() as patch:
        captures = _rotate_after_accept(patch, repo)
        assert stable(call()) == expected
        assert len(captures) == 1
    failed = call()
    assert failed["isError"] and failed["content"][0]["text"] == "config_error"


def test_http_context_uses_the_accepted_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, httpd: str,
) -> None:
    repo = _vault(tmp_path, SHARE)
    repo.add("Public anchor", "Fixture.", layer="anchor", memory_id="fixture", privacy="public")
    _use_vault(monkeypatch, repo.root)
    monkeypatch.setenv(service.CLEARANCE_ENV, "public")
    status, expected = _v3(httpd, "/context", {"v": 2})
    assert status == 200
    with monkeypatch.context() as patch:
        captures = _rotate_after_accept(patch, repo)
        status, result = _v3(httpd, "/context", {"v": 2})
        assert status == 200 and result["slots"] == expected["slots"]
        assert len(captures) == 1
    status, result = _v3(httpd, "/context", {"v": 2})
    assert status == 500
    _assert_error(result, "config_error", service.CONTRACT_V3)


def test_open_question_queue_shares_config_with_conflicts_and_corroboration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _queue_vault(tmp_path)
    repo.configure({**repo.read_config(), "legacy_privacy_default": "public"})
    runtime = build_runtime(repo.root, clearance=frozenset({"public"}))

    def queue() -> dict:
        return runtime.open_question_queue(repo, app="claude")

    expected = queue()
    assert expected["questions"][0]["priority"]["support"] == 4
    with monkeypatch.context() as patch:
        captures = _rotate_after_accept(patch, repo)
        assert queue() == expected
        assert len(captures) == 1
    with pytest.raises(RecallConfigError) as failed:
        queue()
    assert failed.value.code == "bad_config"
    assert failed.value.diagnostic == "config_unreadable"

def test_context_cache_refilters_after_a_generation_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Legacy anchor", "Fixture.", layer="anchor", memory_id="fixture")
    gw = Gateway(repo.root, clearance="public", fleet_compat=False)
    newer = yaml.safe_dump({**repo.read_config(), "legacy_privacy_default": "public"})

    def ids() -> set[str]:
        return {entry["id"] for entry in gw.context(v=2)["slots"][0]["entries"]}

    with monkeypatch.context() as patch:
        _rotate_after_accept(patch, repo, replacement=newer.encode())
        assert "fixture" not in ids()
    assert "fixture" in ids()


def test_current_resource_shares_its_configuration_with_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure({**repo.read_config(), "runtime": {"context": {"current": True}}})
    gw = Gateway(repo.root, fleet_compat=False)
    with monkeypatch.context() as patch:
        captures = _rotate_after_accept(patch, repo)
        result = _request(gw, "resources/read", uri="memfw://context/current")
        slot = json.loads(result["result"]["contents"][0]["text"])["slots"][0]
        assert slot["name"] == "current" and "degraded" not in slot
        assert len(captures) == 1


def test_direct_open_question_labels_use_one_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _queue_vault(tmp_path)
    repo.configure({**repo.read_config(), "legacy_privacy_default": "public"})
    runtime = build_runtime(repo.root, clearance=frozenset({"public"}))

    def labels() -> dict:
        return runtime.open_question_labels(
            repo, ["m-port-a"], policy_name="compat_fts", source="", include_history=False,
            as_of=None,
        )

    expected = labels()
    assert expected["m-port-a"]
    with monkeypatch.context() as patch:
        captures = _rotate_after_accept(patch, repo)
        assert labels() == expected
        assert len(captures) == 1


@pytest.mark.parametrize("wide_first", [False, True])
def test_shared_core_cache_keeps_caller_clearances_separate(
    tmp_path: Path, wide_first: bool,
) -> None:
    from memfw.runtime.context_cache import ContextCache

    repo = Repository(tmp_path / "vault")
    repo.init()
    for level in ("public", "shared"):
        repo.add(
            "Calibration", "Fixture.", memory_id=level, privacy=level, memory_type="procedural",
        )
    cache = ContextCache()
    groups = [frozenset({"public"}), frozenset({"public", "shared"})]
    if wide_first:
        groups.reverse()
    for clearance in groups * 2:
        runtime = build_runtime(repo.root, clearance=clearance, context_cache=cache)
        cold = build_runtime(repo.root, clearance=clearance, context_cache=False)
        for caller in (cold, runtime):
            pack = caller.context_pack(repo, policy_name="compat_fts", limit_tokens=2000)
            assert {entry.id for entry in pack.slot("core").entries} == clearance
    assert cache.stats() == {"size": 2, "hits": 2, "misses": 2}


def test_accepted_context_cache_uses_config_generation_even_when_stat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    from memfw.runtime import context_cache

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Anchor", "Fixture.", memory_id="fixture", privacy="public", layer="anchor")
    runtime = build_runtime(repo.root, clearance=frozenset({"public"}))
    snapshot = runtime.vault_yaml_snapshot()
    real_stat = context_cache._stat_line
    inspected = []

    def fail_config_stat(label: str, path: str) -> str:
        inspected.append(label)
        if path == str(repo.config_path):
            raise OSError(errno.EIO, "synthetic cache metadata error")
        return real_stat(label, path)

    monkeypatch.setattr(context_cache, "_stat_line", fail_config_stat)
    for _ in range(2):
        pack = runtime.context_pack(
            repo, policy_name="strict", limit_tokens=2000, vault_yaml=snapshot,
        )
        assert [entry.id for entry in pack.slot("core").entries] == ["fixture"]
    assert {"fixture.md", "events", "pending"} <= set(inspected)
    assert "vault.yaml" not in inspected
    # The standalone fingerprint still checks the current file.
    with pytest.raises(OSError) as error:
        context_cache.vault_fingerprint(repo)
    assert error.value.errno == errno.EIO
