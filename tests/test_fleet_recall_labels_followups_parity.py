"""Closed-state, native-entry, and pending-transaction parity checks for g5f."""

from __future__ import annotations

import base64
import contextlib
import io
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.epistemic import OPEN_QUESTION_TYPE
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway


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


def _rpc(gw: Gateway, method: str, params: dict[str, Any], req_id: int = 1) -> dict[str, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gw.handle({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    return json.loads(out.getvalue().strip().splitlines()[-1])  # type: ignore[no-any-return]


def _init_gw(root: Path, *, fleet_compat_mode: bool) -> Gateway:
    gw = Gateway(root, fleet_compat=fleet_compat_mode, app="probe")
    _rpc(gw, "initialize", {"clientInfo": {"name": "probe"}}, req_id=1)
    return gw


def _small_vault(root: Path) -> Repository:
    repo = Repository(root)
    repo.init()
    for idx in range(20):
        mem_id = f"m-{idx:02d}"
        repo.add(
            f"Memory {idx}",
            f"alpha shared concept note {idx}",
            memory_id=mem_id,
            about=["c-topic"],
            privacy="public",
        )
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def test_small_vault_before_deadline_preserves_staleness_metadata(tmp_path: Path) -> None:
    repo = _small_vault(tmp_path / "vault")
    gw = _init_gw(repo.root, fleet_compat_mode=True)
    for intent in ("any", "progress"):
        for limit in (1, 20):
            resp = _rpc(
                gw,
                "tools/call",
                {
                    "name": "recall",
                    "arguments": {"query": "alpha", "intent": intent, "limit": limit},
                },
                req_id=10,
            )
            assert resp["result"]["isError"] is False
            payload = json.loads(resp["result"]["content"][0]["text"])
            assert payload["degraded"] == {}
            assert any(row.get("possibly_stale") for row in payload["results"])
            assert any(row.get("newer_ref") == "m-19" for row in payload["results"])


def test_dual_off_matches_absent_labels_on_small_vault_and_tools_list(tmp_path: Path) -> None:
    repo = _small_vault(tmp_path / "vault")
    (repo.root / "vault.yaml").write_text("{}\n", encoding="utf-8")
    gw_default = _init_gw(repo.root, fleet_compat_mode=True)
    tools_default = _rpc(gw_default, "tools/list", {}, req_id=2)

    recalls_default: list[str] = []
    for intent in ("any", "progress"):
        for limit in (1, 20):
            resp = _rpc(
                gw_default,
                "tools/call",
                {
                    "name": "recall",
                    "arguments": {"query": "alpha", "intent": intent, "limit": limit},
                },
                req_id=3,
            )
            payload = json.loads(resp["result"]["content"][0]["text"])
            payload["elapsed_ms"] = 0
            recalls_default.append(json.dumps(payload, ensure_ascii=False, sort_keys=False))

    (repo.root / "vault.yaml").write_text(
        "mcp:\n  fleet_recall_labels: false\n"
        "runtime:\n  recall:\n    memory_metadata_deadline: false\n",
        encoding="utf-8",
    )
    gw_dual_off = _init_gw(repo.root, fleet_compat_mode=True)
    tools_dual_off = _rpc(gw_dual_off, "tools/list", {}, req_id=2)
    assert tools_dual_off == tools_default

    recalls_dual_off: list[str] = []
    for intent in ("any", "progress"):
        for limit in (1, 20):
            resp = _rpc(
                gw_dual_off,
                "tools/call",
                {
                    "name": "recall",
                    "arguments": {"query": "alpha", "intent": intent, "limit": limit},
                },
                req_id=3,
            )
            payload = json.loads(resp["result"]["content"][0]["text"])
            payload["elapsed_ms"] = 0
            recalls_dual_off.append(json.dumps(payload, ensure_ascii=False, sort_keys=False))

    assert recalls_dual_off == recalls_default


def test_native_memory_search_labels_unchanged_with_huge_0000_and_tag_files(
    tmp_path: Path,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Row One", "alpha target", memory_id="m-row1", about=["c-topic"], privacy="public")
    repo.add(
        "Normal Q",
        "unrelated",
        memory_id="q-norm",
        about=["c-topic"],
        privacy="public",
        memory_type=OPEN_QUESTION_TYPE,
        open_question={"question": "norm?"},
    )
    # 2.5 MB file (Fleet skips, native STILL processes!)
    big_prefix = (
        b"---\nid: q-big\ntitle: Big Q\ntype: open-question\nprivacy: public\n"
        b"created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        b"about: [c-topic]\nopen_question:\n  question: big?\n---\n\n"
    )
    (repo.memories_dir / "q-big.md").write_bytes(big_prefix + b"x" * (2_600_000))

    # 0000 unreadable question (native silently skips)
    q_perm = repo.memories_dir / "q-perm.md"
    q_perm.write_text(
        "---\nid: q-perm\ntitle: P\ntype: open-question\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        "about: [c-topic]\nopen_question:\n  question: p?\n---\n\nunrelated\n",
        encoding="utf-8",
    )
    # %TAG question
    b64 = base64.b64encode(b"c-topic").decode("ascii")
    (repo.memories_dir / "q-tag.md").write_text(
        "---\n%TAG !e! tag:yaml.org,2002:\n--- \n"
        "id: q-tag\ntitle: Tag Q\ntype: !e!str open-question\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        f"about:\n  - !e!binary {b64}\nopen_question:\n  question: t?\n---\n\nunrelated\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    q_perm.chmod(0o000)
    try:
        gw = _init_gw(repo.root, fleet_compat_mode=False)
        resp = _rpc(
            gw,
            "tools/call",
            {
                "name": "memory_search",
                "arguments": {"query": "alpha", "mode": "fts", "labels": True, "limit": 50},
            },
            req_id=2,
        )
        assert resp["result"]["isError"] is False
        payload = json.loads(resp["result"]["content"][0]["text"])
        row1 = next(r for r in payload["results"] if r["id"] == "m-row1")
        assert set(row1["recall_labels"]) >= {
            "open_question:q-norm",
            "open_question:q-big",
            "open_question:q-tag",
        }
        assert "open_question:q-perm" not in row1["recall_labels"]
    finally:
        q_perm.chmod(0o644)


def test_pending_transaction_message_unchanged_for_cli_show_and_mcp_memory_get(
    tmp_path: Path,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Row One", "alpha target", memory_id="m-row1", about=["c-topic"], privacy="public")
    repo.pending_path.write_text('{"operation":"update"}', encoding="utf-8")

    result = CliRunner().invoke(app, ["show", "m-row1", "--root", str(repo.root)])
    assert result.exit_code != 0
    assert "Vault has a pending transaction; run `memfw recover` first" in (
        result.stdout + result.stderr
    )

    gw = _init_gw(repo.root, fleet_compat_mode=False)
    resp = _rpc(
        gw,
        "tools/call",
        {"name": "memory_get", "arguments": {"id": "m-row1"}},
        req_id=2,
    )
    assert resp["result"]["isError"] is True
    assert (
        "A pending transaction needs explicit `memfw recover`"
        in (resp["result"]["content"][0]["text"])
    )
