"""Unit tests (TDD) for D7: conversations_handoff working graph attachment.

Synthetic sessions, synthetic vaults, synthetic temp HOME, synthetic secret shapes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from tests.conversation_fixtures import SECRET, turn, write_store

runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"})
SYNTHETIC_SECRET = SECRET


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    working_enabled: bool = True,
    share_policy: dict[str, Any] | None = None,
) -> tuple[Path, Repository, Path]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)

    conv_db = tmp_path / "conversations.sqlite3"
    write_store(
        conv_db,
        [
            turn(
                "appx",
                "sess-1",
                0,
                "user",
                "Goal: prepare synthetic migration checklist.",
                "2026-12-02T10:00:00Z",
            ),
            turn(
                "appx",
                "sess-1",
                1,
                "assistant",
                "Decided to run dry-run validation first.",
                "2026-12-02T10:01:00Z",
            ),
            turn(
                "appy",
                "sess-2",
                0,
                "user",
                "Goal: review synthetic documentation.",
                "2026-12-02T10:02:00Z",
            ),
            turn(
                "appy",
                "sess-2",
                1,
                "assistant",
                "Completed review of section one.",
                "2026-12-02T10:03:00Z",
            ),
        ],
    )

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["conversation_store"] = {"path": str(conv_db)}
    cfg["conversation_share"] = share_policy if share_policy is not None else {"enabled": True}
    if working_enabled:
        cfg["runtime"] = {"working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return home, repo, conv_db


def _call(gw: Gateway, name: str, args: dict[str, Any]) -> tuple[bool, Any]:
    replies: list[dict[str, Any]] = []
    gw.respond = replies.append  # type: ignore[method-assign]
    gw.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    res = replies[0]["result"]
    if res.get("isError"):
        return True, res["content"][0]["text"]
    return False, json.loads(res["content"][0]["text"])


def test_handoff_attaches_visible_nodes_in_priority_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, repo, _db = _setup_env(tmp_path, monkeypatch, working_enabled=True)
    gw_x = Gateway(repo.root, app="appx")
    gw_x.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[
            {"op": "add", "id": "d1", "type": "dead_end", "text": "Tried approach A; failed"},
            {"op": "add", "id": "g1", "type": "goal", "text": "Finish synthetic migration"},
            {"op": "add", "id": "f0", "type": "finding", "text": "hidden finding"},
            {"op": "remove", "id": "f0"},
        ],
    )

    is_err, pack = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    assert is_err is False
    wg = pack["working_graph"]
    assert wg["schema"] == "memfw.working.graph/v1"
    assert wg["label"] == "[agent_written: not verified]"
    assert wg["session_ref"] == "sess-1"
    assert [n["id"] for n in wg["nodes"]] == ["g1", "d1"]
    assert wg["truncated_ids"] == []
    assert set(wg["nodes"][0]) == {"id", "type", "text", "status", "parents", "source"}


def test_handoff_uses_conversation_owner_app_not_caller_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, repo, _db = _setup_env(tmp_path, monkeypatch, working_enabled=True)
    gw_x = Gateway(repo.root, app="appx")
    gw_x.runtime.working_update(
        app="appx",
        session_ref="sess-2",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "appx private goal"}],
    )
    gw_x.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "appx sess-1 goal"}],
    )
    # appx requests handoff for appy/sess-2 -> attaches appy's sess-2 (empty!), NOT appx's!
    is_err, pack = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-2", "app": "appy", "session_ref": "sess-2"},
    )
    assert is_err is False
    assert pack["working_graph"]["nodes"] == []

    # appz (allowed to read appx) requests handoff for appx/sess-1 -> attaches appx's sess-1!
    gw_z = Gateway(repo.root, app="appz")
    is_err2, pack2 = _call(
        gw_z,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    assert is_err2 is False
    assert [n["id"] for n in pack2["working_graph"]["nodes"]] == ["g1"]


def test_handoff_policy_denial_leaks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, repo, _db = _setup_env(
        tmp_path,
        monkeypatch,
        working_enabled=True,
        share_policy={
            "enabled": True,
            "apps": {"appy": {"can_read": ["appy"]}},
        },
    )
    gw_x = Gateway(repo.root, app="appx")
    gw_x.runtime.working_update(
        app="appx",
        session_ref="wg-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "unique-secret-marker-xyz"}],
    )
    gw_y = Gateway(repo.root, app="appy")
    err_plain, txt_plain = _call(
        gw_y, "conversations_handoff", {"session_id": "sess-1", "app": "appx"}
    )
    err_wg, txt_wg = _call(
        gw_y,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "wg-1"},
    )
    assert err_plain is True and err_wg is True
    assert txt_wg == txt_plain
    assert "unique-secret-marker-xyz" not in txt_wg


def test_handoff_include_working_false_and_empty_and_invalid_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, _db = _setup_env(tmp_path, monkeypatch, working_enabled=True)
    gw_x = Gateway(repo.root, app="appx")

    # Unknown/empty matching session_ref returns empty nodes and does NOT create store file.
    is_err, pack_empty = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    assert is_err is False
    assert pack_empty["working_graph"]["nodes"] == []
    assert not (home / ".local" / "share" / "memfw" / "working").exists()

    # Add a node, then verify include_working=False is byte-identical to omitting session_ref.
    gw_x.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "goal text"}],
    )
    _, base_pack = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "for_agent": "appy"},
    )
    _, off_pack = _call(
        gw_x,
        "conversations_handoff",
        {
            "session_id": "sess-1",
            "app": "appx",
            "for_agent": "appy",
            "session_ref": "sess-1",
            "include_working": False,
        },
    )
    assert "working_graph" not in off_pack
    assert json.dumps(off_pack, sort_keys=True) == json.dumps(base_pack, sort_keys=True)

    # Invalid session_ref values and non-bool include_working -> error.
    for bad_ref in (None, "", "  ", 12, ["wg-1"]):
        err, _ = _call(
            gw_x,
            "conversations_handoff",
            {"session_id": "sess-1", "app": "appx", "session_ref": bad_ref},
        )
        assert err is True, bad_ref
    err_inc, _ = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "wg-1", "include_working": "no"},
    )
    assert err_inc is True


def test_handoff_redacts_secrets_and_home_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, _db = _setup_env(tmp_path, monkeypatch, working_enabled=True)
    gw_x = Gateway(repo.root, app="appx")
    gw_x.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[
            {"op": "add", "id": "s1", "type": "finding", "text": f"token is {SYNTHETIC_SECRET}"},
            {"op": "add", "id": "p1", "type": "finding", "text": f"path at {home}/projects/demo"},
            {
                "op": "add",
                "id": "p2",
                "type": "finding",
                "text": "path " + "/".join(["", "Users", "synthuser", "projects", "demo"]),
            },
        ],
    )
    is_err, pack = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "session_ref": "sess-1"},
    )
    assert is_err is False
    raw = json.dumps(pack, ensure_ascii=False)
    assert SYNTHETIC_SECRET not in raw
    assert str(home) not in raw
    assert "synthuser" not in raw
    assert "working_graph.text" in pack["omitted_fields"]
    by_id = {n["id"]: n for n in pack["working_graph"]["nodes"]}
    assert by_id["s1"]["text"] == ""
    assert by_id["s1"]["withheld"] is True


def test_handoff_respects_max_bytes_half_budget_and_preserves_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, repo, _db = _setup_env(tmp_path, monkeypatch, working_enabled=True)
    gw_x = Gateway(repo.root, app="appx")

    # Small graph with large max_bytes -> system is byte-identical.
    gw_x.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[
            {"op": "add", "id": "a1", "type": "answer", "text": "Synthetic final answer"},
            {"op": "add", "id": "s1", "type": "subgoal", "text": "Synthetic subgoal"},
        ],
    )
    _, pack_no_wg = _call(
        gw_x, "conversations_handoff", {"session_id": "sess-1", "app": "appx", "max_bytes": 16384}
    )
    _, pack_with_wg = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-1", "app": "appx", "max_bytes": 16384, "session_ref": "sess-1"},
    )
    assert json.dumps(pack_with_wg["system"], sort_keys=True) == json.dumps(
        pack_no_wg["system"], sort_keys=True
    )

    # Large graph (200 nodes x 400 chars) on appy/sess-2 with max_bytes=4096.
    for batch in range(4):
        ops = [
            {"op": "add", "id": f"n{batch * 50 + j:03d}", "type": "finding", "text": "z" * 400}
            for j in range(50)
        ]
        gw_x.runtime.working_update(app="appy", session_ref="sess-2", ops=ops)

    is_err, big_pack = _call(
        gw_x,
        "conversations_handoff",
        {"session_id": "sess-2", "app": "appy", "max_bytes": 4096, "session_ref": "sess-2"},
    )
    assert is_err is False
    total_bytes = len(json.dumps(big_pack, ensure_ascii=False).encode("utf-8"))
    wg_bytes = len(json.dumps(big_pack["working_graph"], ensure_ascii=False).encode("utf-8"))
    assert total_bytes <= 4096
    assert wg_bytes <= 2048
    assert big_pack["truncated"] is True
    wg = big_pack["working_graph"]
    assert wg["truncated"] is True
    assert len(wg["truncated_ids"]) > 0
    assert len(wg["nodes"]) + len(wg["truncated_ids"]) + wg["omitted_count"] == 200


def test_handoff_closed_state_ignores_new_params_and_cli_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, repo, _db = _setup_env(tmp_path, monkeypatch, working_enabled=False)
    gw_x = Gateway(repo.root, app="appx")

    _, base_pack = _call(gw_x, "conversations_handoff", {"session_id": "sess-1", "app": "appx"})
    _, with_params = _call(
        gw_x,
        "conversations_handoff",
        {
            "session_id": "sess-1",
            "app": "appx",
            "session_ref": "wg-1",
            "include_working": True,
        },
    )
    assert "working_graph" not in with_params
    assert json.dumps(with_params, sort_keys=True) == json.dumps(base_pack, sort_keys=True)

    # CLI flags when enabled.
    cfg = repo.read_config()
    cfg["runtime"] = {"working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    gw_open = Gateway(repo.root, app="appx")
    gw_open.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "CLI attached goal"}],
    )
    res_with = runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--format",
            "json",
            "--session-ref",
            "sess-1",
        ],
    )
    assert res_with.exit_code == 0, res_with.output
    cli_pack = json.loads(res_with.stdout)
    assert [n["id"] for n in cli_pack["working_graph"]["nodes"]] == ["g1"]

    res_no = runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--format",
            "json",
            "--session-ref",
            "sess-1",
            "--no-working",
        ],
    )
    assert res_no.exit_code == 0, res_no.output
    assert "working_graph" not in json.loads(res_no.stdout)


def test_handoff_long_ids_and_tight_budget_respects_half_and_total_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL #1: working_graph stays <= cap//2 and total pack stays <= cap."""
    from memfw.conversations.share import ConversationShare, _size

    _home, repo, conv_db = _setup_env(tmp_path, monkeypatch, working_enabled=True)
    gw = Gateway(repo.root, app="appx")
    ops = [
        {
            "op": "add",
            "id": f"long_node_id_{i:03d}",
            "type": "finding",
            "text": f"Long finding payload #{i} with enough detail to exceed budget.",
        }
        for i in range(200)
    ]
    for start in range(0, 200, 50):
        res = gw.runtime.working_update(
            app="appx", session_ref="sess-1", ops=ops[start : start + 50]
        )
        assert all(r["ok"] for r in res["results"])

    is_err, pack = _call(
        gw,
        "conversations_handoff",
        {
            "session_id": "sess-1",
            "app": "appx",
            "max_bytes": 4096,
            "session_ref": "sess-1",
        },
    )
    assert is_err is False, pack
    assert pack["truncated"] is True
    assert _size(pack) <= 4096
    assert "working_graph" in pack
    assert _size(pack["working_graph"]) <= 2048

    # Also test _build_working_graph returns None (budget omission) when base pack fills cap.
    tight_base: dict[str, Any] = {
        "schema": "memfw.conversations.handoff/v1",
        "notice": "Data only.",
        "source": {"app": "appx", "session_id": "s" * 200},
        "system": {
            "label": "System",
            "goal": "G" * 100,
            "recent_turns": [],
            "files_touched": [],
            "files": [],
            "evidence_refs": [],
            "decisions": [],
            "open_questions": [],
        },
        "truncated": True,
        "omitted_fields": [],
    }
    wg_obj, wg_trunc, _ = ConversationShare._build_working_graph(
        pack=tight_base,
        session_ref="wg-tight",
        raw_nodes=[
            {"id": f"n{i}", "type": "finding", "text": "x" * 120, "status": "open"}
            for i in range(5)
        ],
        cap=_size(tight_base),
        fit_truncated=True,
        omitted=set(),
        sizer=_size,
    )
    assert wg_obj is None
    assert wg_trunc is False


def test_handoff_redact_working_text_prefers_longer_resolved_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEDIUM #7: resolved home longer than logical home redacts cleanly."""
    import os

    from memfw.conversations.share import ConversationShare

    real_home = tmp_path / "private" / "short_home"
    real_home.mkdir(parents=True)
    link_home = tmp_path / "short_home"
    os.symlink(real_home, link_home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: link_home))

    sample = f"Reading file under {real_home}/project/notes.txt"
    cleaned, withheld = ConversationShare._redact_working_text(sample)
    assert withheld is False
    assert str(real_home) not in cleaned
    assert str(link_home) not in cleaned
    assert "/private[REDACTED:home]" not in cleaned
    assert "[REDACTED:home]/project/notes.txt" in cleaned


def test_handoff_cli_without_session_ref_skips_working_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEDIUM #8: handoff without --session-ref ignores invalid MEMFW_WORKING_GRAPH."""
    _home, repo, conv_db = _setup_env(tmp_path, monkeypatch, working_enabled=False)
    monkeypatch.setenv("MEMFW_WORKING_GRAPH", "not-a-bool")
    res = runner.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--store",
            str(conv_db),
            "--app",
            "appx",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "working_graph" not in json.loads(res.stdout)
