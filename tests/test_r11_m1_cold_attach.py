"""0.8.1 step 11 minors 1 and 2: a stale proxy build answers, then is discarded.

A YAML comment changes the accepted generation without changing the event
fingerprint. The in-flight build may answer this request. It must not replace
the shared index.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from memfw.core.vault_yaml import read_vault_yaml
from memfw.index import proxies
from memfw.index.proxies import ProxyIndex, proxy_index_path
from memfw.mcp.server import Gateway
from tests.test_attachment_search import _corpus, _enable


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)


def _search(gateway: Gateway) -> dict[str, object]:
    responses: list[dict[str, object]] = []
    gateway.respond = responses.append  # type: ignore[method-assign]
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "attachment_search",
                "arguments": {"query": "backup schedule"},
            },
        }
    )
    result = responses.pop()["result"]
    assert isinstance(result, dict)
    assert not result.get("isError"), result
    content = result["content"]
    assert isinstance(content, list)
    body = json.loads(str(content[0]["text"]))
    return {
        "rows": len(body["results"]),
        "attachments": len({hit["attachment_id"] for hit in body["results"]}),
        "has_recall": bool(body["recall"]),
    }


def test_cold_attach_answers_from_the_temporary_index(tmp_path: Path) -> None:
    repo, _ids = _corpus(tmp_path)
    _enable(repo)
    gateway = Gateway(repo.root, fleet_compat=False)
    shared = proxy_index_path(repo)
    called: list[bool] = []

    def modify(*args: object, **kwargs: object) -> object:
        found = original(*args, **kwargs)
        with repo.config_path.open("ab") as handle:
            handle.write(b"# inventory comment\n")
        called.append(True)
        return found

    original = proxies.active_proxies
    with patch.object(proxies, "active_proxies", modify):
        first = _search(gateway)
    assert called == [True]
    assert first == {"rows": 3, "attachments": 3, "has_recall": True}
    assert not shared.exists()
    second = _search(gateway)
    assert second == {"rows": 3, "attachments": 3, "has_recall": True}
    assert shared.is_file()


def test_stale_generation_does_not_replace_the_published_index(tmp_path: Path) -> None:
    repo, ids = _corpus(tmp_path)
    _enable(repo)
    index = ProxyIndex(proxy_index_path(repo))
    today = datetime.now(UTC).date()
    snapshot = read_vault_yaml(repo.root)
    assert index.rebuild(repo, today=today, vault_yaml=snapshot) > 0
    before = index.path.read_bytes()

    def modify(*args: object, **kwargs: object) -> object:
        found = original(*args, **kwargs)
        with repo.config_path.open("ab") as handle:
            handle.write(b"# inventory comment\n")
        return found

    original = proxies.active_proxies
    with patch.object(proxies, "active_proxies", modify):
        rebuilt = index.rebuild(repo, today=today, vault_yaml=snapshot)
    assert rebuilt > 0
    assert index.path.read_bytes() == before
    assert index.ephemeral is not None and index.ephemeral.is_file()
    hits = index.search("backup schedule", tenant="", clearance=None, limit=10)
    assert {hit.attachment_id for hit in hits} == set(ids.values())
    index.discard_ephemeral()
    assert index.ephemeral is None
    assert not any(index.path.parent.glob(f".{index.path.name}.*.tmp"))
    assert index.path.read_bytes() == before


def test_proxy_module_documents_the_publish_lock() -> None:
    text = proxies.__doc__ or ""
    assert "No lock is needed" not in text
    assert "prepared in parallel" in text
    assert "inter-process lock" in text
