"""Protocol dispatch and tool discovery consume a single accepted configuration."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.vault_yaml import VaultYamlSnapshot
from memfw.index import MemoryIndex, proxies
from memfw.mcp.server import Gateway
from tests.test_attachment_search import _corpus, _enable


def _request(gateway: Gateway, method: str, **params: Any) -> dict:
    responses: list[dict] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return responses.pop()


@pytest.mark.parametrize("name", ["memory_get", "memory_search", "tools/list", "handlers",
                                   "attachment_get", "attachment_search", "memory_used"])
def test_dispatch_uses_one_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo, ids = _corpus(tmp_path)
    _enable(repo, originals=True)
    config = repo.read_config()
    config["runtime"] = {"usage": {"enabled": True}, "context": {"current": True}}
    repo.configure(config)
    repo.add("Calibration", "Synthetic runbook.", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    if name == "attachment_search":
        assert proxies.ensure_proxy_index(repo, now=datetime.now(UTC)) is not None
    gateway = Gateway(repo.root, fleet_compat=False)
    read = gateway.runtime.vault_yaml_snapshot
    reads = 0

    def rotate(*args: Any, **kwargs: Any) -> VaultYamlSnapshot:
        nonlocal reads
        snapshot = read(*args, **kwargs)
        reads += 1
        if reads == 1:
            repo.config_path.unlink()
            os.mkfifo(repo.config_path)
        return snapshot

    monkeypatch.setattr(gateway.runtime, "vault_yaml_snapshot", rotate)
    if name in {"tools/list", "handlers"}:
        if name == "tools/list":
            result = _request(gateway, name)["result"]
            tools = {tool["name"]: tool for tool in result["tools"]}
            context = tools["memory_context"]["inputSchema"]["properties"]["slots"]
            assert "current" in context["items"]["enum"]
            listed = tools.keys()
        else:
            listed = gateway.handlers().keys()
        assert {"attachment_search", "attachment_get", "memory_used"} <= listed
    else:
        arguments = {
            "memory_get": {"memory_id": "fixture"},
            "memory_search": {"query": "Calibration", "mode": "fts"},
            "attachment_search": {"query": "backup schedule"},
            "attachment_get": {"id": ids["shared"], "original": "path"},
            "memory_used": {"ids": ["fixture"], "session_ref": "test"},
        }
        result = _request(gateway, "tools/call", name=name, arguments=arguments[name])
        assert "error" not in result, result
        assert not result["result"]["isError"], result
        data = json.loads(result["result"]["content"][0]["text"])
        if name == "memory_search":
            assert [row["id"] for row in data["results"]] == ["fixture"]
        if name == "attachment_search":
            assert {row["attachment_id"] for row in data["results"]} == set(ids.values())
        if name == "attachment_get":
            assert Path(data["original"]["path"]).is_file()
    assert reads == 1


def test_saved_optional_handler_refreshes_its_own_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo, ids = _corpus(tmp_path)
    _enable(repo, originals=True)
    gateway = Gateway(repo.root)
    saved = gateway.handlers()["attachment_get"]
    result = saved({"id": ids["shared"], "original": "path"})
    assert Path(result["original"]["path"]).is_file()
    config = repo.read_config()
    config["mcp"]["attachments"] = False
    repo.configure(config)
    with pytest.raises((ValueError, PermissionError)):
        saved({"id": ids["shared"], "original": "path"})

@pytest.mark.parametrize("when", ["before", "after"])
def test_stale_rebuild_does_not_leave_an_attachment_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo, _ = _corpus(tmp_path)
    _enable(repo)
    gateway = Gateway(repo.root, fleet_compat=False)
    path = proxies.proxy_index_path(repo)
    assert not path.exists()

    rotated = False

    def rotate() -> None:
        nonlocal rotated
        if rotated:
            return
        with repo.config_path.open("ab") as handle:
            handle.write(b"# replaced generation\n")
        rotated = True

    if when == "before":
        active = proxies.active_proxies

        def rotate_before(*args: Any, **kwargs: Any) -> Any:
            rows = active(*args, **kwargs)
            rotate()
            return rows

        monkeypatch.setattr(proxies, "active_proxies", rotate_before)
    else:
        replace = os.replace

        def rotate_after(src: Path, dst: Path) -> None:
            replace(src, dst)
            if dst == path:
                rotate()

        monkeypatch.setattr(os, "replace", rotate_after)
    result = _request(gateway, "tools/call", name="attachment_search",
                      arguments={"query": "backup schedule"})
    assert not result["result"]["isError"]
    assert not path.exists()
    body = json.loads(result["result"]["content"][0]["text"])
    if when == "before":
        # The comment lands after segment collection. This request answers
        # from the temporary index and does not publish that generation.
        assert len(body["results"]) == 3
    else:
        # The comment lands after rename and before the second generation
        # check. Events did not change, so this request still answers from
        # the private file and the shared index stays unpublished.
        assert len(body["results"]) == 3
    result = _request(gateway, "tools/call", name="attachment_search",
                      arguments={"query": "backup schedule"})
    assert path.is_file()
    assert json.loads(result["result"]["content"][0]["text"])["results"]


def test_superseded_builder_cannot_remove_the_new_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause A after rename. B reaches publication (or finishes) before A validates."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from filelock import FileLock

    from memfw.core.vault_yaml import read_vault_yaml

    monkeypatch.setenv("HOME", str(tmp_path))
    repo, ids = _corpus(tmp_path)
    path = proxies.proxy_index_path(repo)
    index = proxies.ProxyIndex(path)
    today = datetime.now(UTC).date()
    first = read_vault_yaml(repo.root)
    first_replaced = Event()
    second_at_publication = Event()
    release_first = Event()
    replace = os.replace
    acquire = FileLock.acquire

    def paused_replace(src: Path, dst: Path) -> None:
        replace(src, dst)
        if dst == path and not first_replaced.is_set():
            first_replaced.set()
            assert release_first.wait(10)

    def observe_acquire(lock: Any, *args: Any, **kwargs: Any) -> Any:
        # On a serialized implementation B cannot replace A until A validates.
        if first_replaced.is_set() and lock.lock_file == str(path) + ".publish.lock":
            second_at_publication.set()
        return acquire(lock, *args, **kwargs)

    monkeypatch.setattr(os, "replace", paused_replace)
    monkeypatch.setattr(FileLock, "acquire", observe_acquire)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(index.rebuild, repo, today=today, vault_yaml=first)
        try:
            assert first_replaced.wait(10)
            config = repo.read_config()
            config["vault_id"] = "22222222-2222-4222-8222-222222222222"
            repo.configure(config)
            current = read_vault_yaml(repo.root)
            new = pool.submit(index.rebuild, repo, today=today, vault_yaml=current)
            new.add_done_callback(lambda _future: second_at_publication.set())
            assert second_at_publication.wait(10)
        finally:
            release_first.set()
        # A answers its own request from the private file. It must not be the
        # generation left on the shared index; B publishes that.
        assert old.result(timeout=10) > 0
        assert new.result(timeout=10) > 0

    meta = index.meta()
    assert meta is not None and meta["vault_id"] == config["vault_id"]
    hits = index.search("backup schedule", tenant="", clearance=None, limit=10)
    assert {hit.attachment_id for hit in hits} == set(ids.values())
