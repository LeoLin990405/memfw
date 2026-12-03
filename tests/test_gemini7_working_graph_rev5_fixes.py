"""Regression tests for rev5 D13 fixes (Codex reaudit N1-N9 + Round 25 Rulings 1-3)."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.conversations.share import WORKING_GRAPH_MAX_BYTES, WORKING_OMITTED_RESERVE_BYTES
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.working import WorkingRequestError, WorkingStoreError
from memfw.working.store import SqliteWorkingGraphStore, working_store_path
from tests.conversation_fixtures import turn, write_store

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
_CLI_RUNNER = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"})


def _make_store(
    tmp_path: Path,
    *,
    max_rows: int = 10_000,
    max_age_days: int = 30,
    clock: Any = None,
    before_connect_hook: Any = None,
    before_commit_hook: Any = None,
) -> tuple[Path, Path, SqliteWorkingGraphStore]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    path = working_store_path(vault, home=home)
    store = SqliteWorkingGraphStore(
        path,
        vault_root=vault,
        home=home,
        max_rows=max_rows,
        max_age_days=max_age_days,
        clock=clock or (lambda: NOW),
        before_connect_hook=before_connect_hook,
        before_commit_hook=before_commit_hook,
    )
    return home, vault, store


def _flip_db_to_wal(db_path: Path) -> bytes:
    """Switch an existing working DB to WAL with a real write and verify no sidecars remain."""
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        assert str(mode).lower() == "wal"
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('wal_probe', '1')")
        conn.commit()
    finally:
        conn.close()
    raw = db_path.read_bytes()
    assert raw[18:20] == b"\x02\x02", f"Expected WAL header bytes (2,2), got {raw[18:20]!r}"
    assert sorted(os.listdir(db_path.parent)) == [db_path.name]
    return raw


# ---------------------------------------------------------------------------
# Commit 1: N1 (permission tightening race) + N3 (WAL-safe read-only path)
# ---------------------------------------------------------------------------


def test_n1_existing_non_0600_db_rejected_without_chmod(tmp_path: Path) -> None:
    """N1: pre-existing working DB with mode != 0600 is rejected without chmodding it."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    os.chmod(store.path, 0o644)
    bytes_before = store.path.read_bytes()

    for call in (
        lambda: store.read(app="appx", session_ref="s1"),
        lambda: store.read_for_context(app="appx", session_ref="s1"),
        lambda: store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g2", "type": "finding", "text": "more"}],
        ),
    ):
        with pytest.raises(WorkingStoreError, match="store_unavailable"):
            call()

    assert stat.S_IMODE(store.path.stat().st_mode) == 0o644
    assert store.path.read_bytes() == bytes_before


@pytest.mark.parametrize("swap_on_call", [1, 2])
def test_n1_hook_swap_to_vault_hardlink_never_chmods_vault_file(
    tmp_path: Path, swap_on_call: int
) -> None:
    """N1: replacing DB path with a vault hardlink in hook never chmods or modifies vault file."""
    home, vault, seed = _make_store(tmp_path)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    vault_file = vault / "innocent.md"
    vault_file.write_bytes(seed.path.read_bytes())
    os.chmod(vault_file, 0o644)
    vault_bytes_before = vault_file.read_bytes()

    calls = 0

    def hook() -> None:
        nonlocal calls
        calls += 1
        if calls == swap_on_call:
            seed.path.unlink()
            os.link(vault_file, seed.path)

    attacker_store = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
        before_connect_hook=hook,
    )
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        attacker_store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g2", "type": "finding", "text": "blocked"}],
        )

    assert calls == swap_on_call
    assert stat.S_IMODE(vault_file.stat().st_mode) == 0o644
    assert vault_file.read_bytes() == vault_bytes_before


def test_n1_newly_initialized_store_has_0600_mode(tmp_path: Path) -> None:
    """N1: freshly initialized working DB is created and published with strict 0600 mode."""
    _home, _vault, store = _make_store(tmp_path)
    old_umask = os.umask(0o000)
    try:
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "fresh"}],
        )
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("op_kind", "flip_on_call"),
    [
        ("read", 1),
        ("read_for_context", 1),
        ("update", 1),
        ("update", 2),
    ],
)
def test_n3_wal_flip_in_before_connect_hook_rejected_with_zero_sidecars(
    tmp_path: Path, op_kind: str, flip_on_call: int
) -> None:
    """N3: flipping DB to WAL inside before_connect_hook fails cleanly with zero -wal/-shm."""
    home, vault, seed = _make_store(tmp_path)
    seed.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    calls = 0
    wal_bytes: list[bytes] = []

    def hook() -> None:
        nonlocal calls
        calls += 1
        if calls == flip_on_call:
            wal_bytes.append(_flip_db_to_wal(seed.path))

    store = SqliteWorkingGraphStore(
        seed.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
        before_connect_hook=hook,
    )

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        if op_kind == "read":
            store.read(app="appx", session_ref="s1")
        elif op_kind == "read_for_context":
            store.read_for_context(app="appx", session_ref="s1")
        else:
            store.update(
                app="appx",
                session_ref="s1",
                ops=[{"op": "add", "id": "g2", "type": "finding", "text": "blocked"}],
            )

    assert calls == flip_on_call
    assert len(wal_bytes) == 1
    assert sorted(os.listdir(seed.path.parent)) == [seed.path.name]
    assert seed.path.read_bytes() == wal_bytes[0]


def test_n3_concurrent_reader_writer_stress_with_dir_lock(tmp_path: Path) -> None:
    """N3: mode=ro&nolock=1 + dir flock handles concurrent cross-process writes cleanly."""
    home, vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g0", "type": "goal", "text": "seed"}],
    )

    writer_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from memfw.working.store import SqliteWorkingGraphStore\n"
        "s = SqliteWorkingGraphStore(Path(sys.argv[1]), vault_root=Path(sys.argv[2]), "
        "home=Path(sys.argv[3]))\n"
        "for i in range(1, 61):\n"
        "    s.update(app='appx', session_ref='s1', "
        "ops=[{'op': 'add', 'id': f'g{i}', 'type': 'finding', 'text': f'node-{i}'}])\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", writer_code, str(store.path), str(vault), str(home)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    reads = 0
    try:
        while proc.poll() is None:
            res = store.read(app="appx", session_ref="s1")
            assert len(res["nodes"]) >= 1
            ctx = store.read_for_context(app="appx", session_ref="s1")
            assert len(ctx) >= 1
            reads += 2
        stdout, stderr = proc.communicate(timeout=30.0)
        assert proc.returncode == 0, f"writer failed: stdout={stdout} stderr={stderr}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert reads > 0
    final = store.read(app="appx", session_ref="s1")
    assert len(final["nodes"]) == 61
    assert sorted(os.listdir(store.path.parent)) == [store.path.name]


# ---------------------------------------------------------------------------
# Commit 2: N2 (handoff exact serialization cap + section cap) + Ruling 2
# ---------------------------------------------------------------------------


def _setup_handoff_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    turns: list[Any],
    working_enabled: bool = True,
) -> tuple[Path, Repository, Path]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)

    conv_db = tmp_path / "conversations.sqlite3"
    write_store(conv_db, turns)

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["conversation_store"] = {"path": str(conv_db)}
    cfg["conversation_share"] = {"enabled": True}
    if working_enabled:
        cfg["runtime"] = {"working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return home, repo, conv_db


def _mcp_call_raw(gw: Gateway, name: str, args: dict[str, Any]) -> tuple[bool, str]:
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
    return bool(res.get("isError")), res["content"][0]["text"]


def _extract_nested_json_object(stdout_text: str, key: str) -> str:
    """Extract the exact nested JSON object literal for ``key`` from pretty-printed JSON."""
    marker = f'  "{key}": '
    start = stdout_text.index(marker) + len(marker)
    assert stdout_text[start] == "{"
    depth = 0
    in_str = False
    esc = False
    for idx in range(start, len(stdout_text)):
        ch = stdout_text[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return stdout_text[start : idx + 1]
    raise AssertionError(f"Unclosed JSON object for key {key!r}")


def _tight_turns(sid: str, pad_len: int) -> list[Any]:
    """Two-turn fixture whose CLI JSON handoff smoothly crosses 4096 bytes as ``pad_len`` grows."""
    if pad_len < 0:
        # Large-goal case: _fit binary-searches goal right up to base_cap = 4096 - reserve.
        return [
            turn("appx", sid, 0, "user", "Goal: " + ("a" * 1900), "2026-12-03T10:00:00Z"),
            turn("appx", sid, 1, "assistant", "Note: " + ("b" * 900), "2026-12-03T10:01:00Z"),
        ]
    return [
        turn("appx", sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-03T10:00:00Z"),
        turn("appx", sid, 1, "assistant", "Note: " + ("b" * pad_len), "2026-12-03T10:01:00Z"),
    ]


def test_n2_cli_json_tight_sweep_respects_cap_and_system_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N2 + Ruling 2: CLI --format json stays <= 4096 bytes across tight base sizes."""
    sid = "sess-" + ("1" * 160)
    home, repo, conv_db = _setup_handoff_vault(
        tmp_path,
        monkeypatch,
        turns=_tight_turns(sid, 60),
        working_enabled=True,
    )
    wg_path = working_store_path(repo.root, home=home)
    saw_budget = False
    sweep_lens = (60, 75, 90, 105, 120, 135, 165, -1)

    # Sweep turn lengths across the 4096-byte boundary before touching the working DB.
    for pad_len in sweep_lens:
        write_store(conv_db, _tight_turns(sid, pad_len))
        res_no_ref = _CLI_RUNNER.invoke(
            cli_app,
            [
                "conversations",
                "handoff",
                sid,
                "--root",
                str(repo.root),
                "--app",
                "appx",
                "--format",
                "json",
                "--max-bytes",
                "4096",
            ],
        )
        assert res_no_ref.exit_code == 0, res_no_ref.output
        assert len(res_no_ref.stdout.encode("utf-8")) <= 4096
        assert not wg_path.exists(), "CLI without --session-ref must not create working DB"
        pack_no_ref = json.loads(res_no_ref.stdout)

        res_mismatch = _CLI_RUNNER.invoke(
            cli_app,
            [
                "conversations",
                "handoff",
                sid,
                "--root",
                str(repo.root),
                "--app",
                "appx",
                "--session-ref",
                "other-sess",
                "--format",
                "json",
                "--max-bytes",
                "4096",
            ],
        )
        assert res_mismatch.exit_code == 0, res_mismatch.output
        assert len(res_mismatch.stdout.encode("utf-8")) <= 4096
        pack_mismatch = json.loads(res_mismatch.stdout)
        assert pack_mismatch["working_omitted"] == "session_mismatch"
        assert "working_graph" not in pack_mismatch
        assert pack_mismatch["system"] == pack_no_ref["system"]

    # Now populate working nodes and verify both fit and budget-omitted stay <= 4096.
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref=sid,
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Finish synthetic migration"}],
    )
    for pad_len in sweep_lens:
        write_store(conv_db, _tight_turns(sid, pad_len))
        res_no_ref = _CLI_RUNNER.invoke(
            cli_app,
            [
                "conversations",
                "handoff",
                sid,
                "--root",
                str(repo.root),
                "--app",
                "appx",
                "--format",
                "json",
                "--max-bytes",
                "4096",
            ],
        )
        res_with_ref = _CLI_RUNNER.invoke(
            cli_app,
            [
                "conversations",
                "handoff",
                sid,
                "--root",
                str(repo.root),
                "--app",
                "appx",
                "--session-ref",
                sid,
                "--format",
                "json",
                "--max-bytes",
                "4096",
            ],
        )
        assert res_no_ref.exit_code == 0 and res_with_ref.exit_code == 0
        assert len(res_with_ref.stdout.encode("utf-8")) <= 4096
        pack_no_ref = json.loads(res_no_ref.stdout)
        pack_with_ref = json.loads(res_with_ref.stdout)
        assert pack_with_ref["system"] == pack_no_ref["system"]
        if pack_with_ref.get("working_omitted") == "budget":
            saw_budget = True
            assert "working_graph" not in pack_with_ref
        else:
            nested = _extract_nested_json_object(res_with_ref.stdout, "working_graph")
            assert len(nested.encode("utf-8")) <= WORKING_GRAPH_MAX_BYTES

    assert saw_budget, "Expected at least one sweep size to trigger working_omitted=budget"


def test_n2_cli_json_200_nodes_caps_total_and_indented_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N2 + Ruling 2: 200 large nodes stay <= 4096 total and <= 2048 indented working_graph."""
    _home, repo, _db = _setup_handoff_vault(
        tmp_path,
        monkeypatch,
        turns=[
            turn(
                "appx",
                "sess-1",
                0,
                "user",
                "Goal: stress working graph.",
                "2026-12-03T10:00:00Z",
            ),
            turn("appx", "sess-1", 1, "assistant", "Short reply.", "2026-12-03T10:01:00Z"),
        ],
        working_enabled=True,
    )
    gw = Gateway(repo.root, app="appx")
    for batch in range(4):
        ops = [
            {
                "op": "add",
                "id": f"n{batch * 50 + j:03d}",
                "type": "finding",
                "text": f"node-{batch * 50 + j:03d}-" + ("a" * 380),
            }
            for j in range(50)
        ]
        gw.runtime.working_update(app="appx", session_ref="sess-1", ops=ops)

    res_no_ref = _CLI_RUNNER.invoke(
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
            "--max-bytes",
            "4096",
        ],
    )
    res_with_ref = _CLI_RUNNER.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "sess-1",
            "--format",
            "json",
            "--max-bytes",
            "4096",
        ],
    )
    assert res_no_ref.exit_code == 0, res_no_ref.output
    assert res_with_ref.exit_code == 0, res_with_ref.output
    assert len(res_with_ref.stdout.encode("utf-8")) <= 4096

    pack_no_ref = json.loads(res_no_ref.stdout)
    pack_with_ref = json.loads(res_with_ref.stdout)
    assert pack_with_ref["system"] == pack_no_ref["system"]

    wg = pack_with_ref["working_graph"]
    assert wg["truncated"] is True
    assert len(wg["nodes"]) + len(wg["truncated_ids"]) + wg["omitted_count"] == 200

    nested_literal = _extract_nested_json_object(res_with_ref.stdout, "working_graph")
    assert len(nested_literal.encode("utf-8")) <= WORKING_GRAPH_MAX_BYTES
    standalone_indented = json.dumps(wg, ensure_ascii=False, indent=2, sort_keys=False)
    assert len(standalone_indented.encode("utf-8")) <= WORKING_GRAPH_MAX_BYTES


def test_n2_cli_markdown_respects_total_and_section_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N2 + Ruling 2: CLI --format md enforces <= 4096 total and <= 2048 Working graph section."""
    _home, repo, _db = _setup_handoff_vault(
        tmp_path,
        monkeypatch,
        turns=[
            turn(
                "appx",
                "sess-1",
                0,
                "user",
                "Goal: md working graph cap.",
                "2026-12-03T10:00:00Z",
            ),
            turn("appx", "sess-1", 1, "assistant", "Short reply.", "2026-12-03T10:01:00Z"),
        ],
        working_enabled=True,
    )
    gw = Gateway(repo.root, app="appx")
    ops = [
        {"op": "add", "id": f"m{i:03d}", "type": "finding", "text": f"md-{i:03d}-" + ("b" * 300)}
        for i in range(40)
    ]
    gw.runtime.working_update(app="appx", session_ref="sess-1", ops=ops)

    res = _CLI_RUNNER.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            "sess-1",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "sess-1",
            "--format",
            "md",
            "--max-bytes",
            "4096",
        ],
    )
    assert res.exit_code == 0, res.output
    assert len(res.stdout.encode("utf-8")) <= 4096
    assert "## Working graph\n" in res.stdout
    start = res.stdout.index("## Working graph\n")
    tail = res.stdout[start:]
    if "_(truncated to the size cap)_" in tail:
        tail = tail[: tail.index("_(truncated to the size cap)_")]
    assert len(tail.encode("utf-8")) <= WORKING_GRAPH_MAX_BYTES


def test_n2_all_three_surfaces_tight_budget_and_system_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N2 + Ruling 2: standard MCP, fleet MCP, and CLI all stay <= 4096 with identical system."""
    long_sid = "sess-" + ("1" * 100)
    _home, repo, conv_db = _setup_handoff_vault(
        tmp_path,
        monkeypatch,
        turns=[
            turn("appx", long_sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-03T10:00:00Z"),
            turn("appx", long_sid, 1, "assistant", "Note: " + ("b" * 740), "2026-12-03T10:01:00Z"),
        ],
        working_enabled=True,
    )
    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref=long_sid,
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Large goal " + ("q" * 200)}],
    )

    # 1. Standard MCP (conversations_handoff)
    err0, raw_no_ref = _mcp_call_raw(
        gw, "conversations_handoff", {"session_id": long_sid, "max_bytes": 4096}
    )
    err1, raw_budget = _mcp_call_raw(
        gw,
        "conversations_handoff",
        {"session_id": long_sid, "session_ref": long_sid, "max_bytes": 4096},
    )
    err2, raw_mismatch = _mcp_call_raw(
        gw,
        "conversations_handoff",
        {"session_id": long_sid, "session_ref": "other-sess", "max_bytes": 4096},
    )
    assert not err0 and not err1 and not err2
    assert len(raw_no_ref.encode("utf-8")) <= 4096
    assert len(raw_budget.encode("utf-8")) <= 4096
    assert len(raw_mismatch.encode("utf-8")) <= 4096
    p0, p1, p2 = json.loads(raw_no_ref), json.loads(raw_budget), json.loads(raw_mismatch)
    assert p1["working_omitted"] == "budget" and "working_graph" not in p1
    assert p2["working_omitted"] == "session_mismatch" and "working_graph" not in p2
    assert p1["system"] == p0["system"] == p2["system"]

    # 2. Fleet compat MCP (conversation_handoff with as_app + for_app)
    fleet_gw = Gateway(repo.root, app="appx", fleet_compat=True)
    # Fleet adds as_app/for_app overhead (~35 bytes); trim slightly so pack fits without dropping
    # turns while still leaving less than the minimal working_graph shell.
    write_store(
        conv_db,
        [
            turn("appx", long_sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-03T10:00:00Z"),
            turn("appx", long_sid, 1, "assistant", "Note: " + ("b" * 700), "2026-12-03T10:01:00Z"),
        ],
    )
    ferr0, fraw_no_ref = _mcp_call_raw(
        fleet_gw,
        "conversation_handoff",
        {"session_id": long_sid, "for_app": "appx", "max_bytes": 4096},
    )
    ferr1, fraw_budget = _mcp_call_raw(
        fleet_gw,
        "conversation_handoff",
        {"session_id": long_sid, "for_app": "appx", "session_ref": long_sid, "max_bytes": 4096},
    )
    ferr2, fraw_mismatch = _mcp_call_raw(
        fleet_gw,
        "conversation_handoff",
        {
            "session_id": long_sid,
            "for_app": "appx",
            "session_ref": "other-sess",
            "max_bytes": 4096,
        },
    )
    assert not ferr0 and not ferr1 and not ferr2
    assert len(fraw_no_ref.encode("utf-8")) <= 4096
    assert len(fraw_budget.encode("utf-8")) <= 4096
    assert len(fraw_mismatch.encode("utf-8")) <= 4096
    fp0, fp1, fp2 = json.loads(fraw_no_ref), json.loads(fraw_budget), json.loads(fraw_mismatch)
    assert fp0["as_app"] == "appx" and fp0["for_app"] == "appx"
    assert fp1["working_omitted"] == "budget" and "working_graph" not in fp1
    assert fp2["working_omitted"] == "session_mismatch" and "working_graph" not in fp2
    assert fp1["system"] == fp0["system"] == fp2["system"]

    # 3. CLI --format json (tight for indented JSON too)
    cli_sid = "sess-" + ("2" * 160)
    gw.runtime.working_update(
        app="appx",
        session_ref=cli_sid,
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Large goal " + ("q" * 200)}],
    )
    write_store(
        conv_db,
        [
            turn("appx", cli_sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-03T10:00:00Z"),
            turn("appx", cli_sid, 1, "assistant", "Note: " + ("b" * 105), "2026-12-03T10:01:00Z"),
        ],
    )
    c0 = _CLI_RUNNER.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            cli_sid,
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--format",
            "json",
            "--max-bytes",
            "4096",
        ],
    )
    c1 = _CLI_RUNNER.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            cli_sid,
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            cli_sid,
            "--format",
            "json",
            "--max-bytes",
            "4096",
        ],
    )
    c2 = _CLI_RUNNER.invoke(
        cli_app,
        [
            "conversations",
            "handoff",
            cli_sid,
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "other-sess",
            "--format",
            "json",
            "--max-bytes",
            "4096",
        ],
    )
    assert c0.exit_code == 0 and c1.exit_code == 0 and c2.exit_code == 0
    assert len(c0.stdout.encode("utf-8")) <= 4096
    assert len(c1.stdout.encode("utf-8")) <= 4096
    assert len(c2.stdout.encode("utf-8")) <= 4096
    cp0, cp1, cp2 = json.loads(c0.stdout), json.loads(c1.stdout), json.loads(c2.stdout)
    assert cp1["working_omitted"] == "budget" and "working_graph" not in cp1
    assert cp2["working_omitted"] == "session_mismatch" and "working_graph" not in cp2
    assert cp1["system"] == cp0["system"] == cp2["system"]


def test_ruling2_disabled_mode_deducts_zero_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 2: when working_graph is disabled, 0 reserve is deducted (zero golden drift)."""
    long_sid = "sess-" + ("1" * 100)
    _home_off, repo_off, conv_db = _setup_handoff_vault(
        tmp_path / "off",
        monkeypatch,
        turns=[
            turn("appx", long_sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-03T10:00:00Z"),
            turn("appx", long_sid, 1, "assistant", "Note: " + ("b" * 750), "2026-12-03T10:01:00Z"),
        ],
        working_enabled=False,
    )
    vault_on = tmp_path / "on" / "vault"
    repo_on = Repository(vault_on)
    repo_on.init()
    cfg_on = repo_on.read_config()
    cfg_on["conversation_store"] = {"path": str(conv_db)}
    cfg_on["conversation_share"] = {"enabled": True}
    cfg_on["runtime"] = {"working": {"enabled": True}}
    repo_on.config_path.write_text(yaml.safe_dump(cfg_on, sort_keys=False), encoding="utf-8")

    gw_off = Gateway(repo_off.root, app="appx")
    gw_on = Gateway(repo_on.root, app="appx")

    # Find a pad length right in the 39-byte reserve window: disabled keeps truncated=False,
    # while enabled reserves WORKING_OMITTED_RESERVE_BYTES and trims (truncated=True).
    assert WORKING_OMITTED_RESERVE_BYTES > 0
    found_reserve_window = False
    for pad_len in range(735, 800, 2):
        write_store(
            conv_db,
            [
                turn("appx", long_sid, 0, "user", "Goal: " + ("a" * 720), "2026-12-03T10:00:00Z"),
                turn(
                    "appx",
                    long_sid,
                    1,
                    "assistant",
                    "Note: " + ("b" * pad_len),
                    "2026-12-03T10:01:00Z",
                ),
            ],
        )
        err_off, raw_off = _mcp_call_raw(
            gw_off, "conversations_handoff", {"session_id": long_sid, "max_bytes": 4096}
        )
        err_on, raw_on = _mcp_call_raw(
            gw_on, "conversations_handoff", {"session_id": long_sid, "max_bytes": 4096}
        )
        assert not err_off and not err_on
        assert len(raw_off.encode("utf-8")) <= 4096
        assert len(raw_on.encode("utf-8")) <= 4096
        p_off = json.loads(raw_off)
        p_on = json.loads(raw_on)
        if not p_off["truncated"] and p_on["truncated"]:
            found_reserve_window = True
            break
    assert found_reserve_window, "Expected reserve window where disabled does not truncate"


# ---------------------------------------------------------------------------
# Commit 3: N4 (cold-start publication race) + N5 (lowered max_rows) + N6 (time bounds)
# ---------------------------------------------------------------------------


def test_n4_cold_start_publication_race_second_writer_waits_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N4: second normal writer arriving between os.link and os.unlink waits and succeeds."""
    _home, _vault, store = _make_store(tmp_path)
    real_link = os.link
    entered = threading.Event()
    release = threading.Event()
    intercepted = False

    def pausing_link(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal intercepted
        real_link(src, dst, *args, **kwargs)
        if not intercepted and str(dst) in {str(store.path), store.path.name}:
            intercepted = True
            entered.set()
            assert release.wait(timeout=5.0), "Timed out waiting to release first writer"

    monkeypatch.setattr(os, "link", pausing_link)

    results: dict[str, Any] = {}
    errors: dict[str, BaseException] = {}

    def run_writer(name: str, node_id: str) -> None:
        try:
            results[name] = store.update(
                app="appx",
                session_ref="s1",
                ops=[{"op": "add", "id": node_id, "type": "finding", "text": f"from-{name}"}],
            )
        except BaseException as exc:  # pragma: no cover - asserted absent
            errors[name] = exc

    t1 = threading.Thread(target=run_writer, args=("w1", "n1"))
    t1.start()
    assert entered.wait(timeout=5.0), "Writer 1 did not reach cold-start link"

    t2 = threading.Thread(target=run_writer, args=("w2", "n2"))
    t2.start()
    # Give writer 2 time to hit the dir lock while DB still has st_nlink == 2.
    time.sleep(0.15)
    assert t2.is_alive(), f"Writer 2 should block until publish finishes; errors={errors}"

    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == {}
    assert set(results.keys()) == {"w1", "w2"}

    st = os.lstat(store.path)
    assert st.st_nlink == 1
    assert stat.S_IMODE(st.st_mode) == 0o600

    snap = store.read(app="appx", session_ref="s1")
    assert {n["id"] for n in snap["nodes"]} == {"n1", "n2"}


def test_n4_cold_start_concurrent_burst_all_succeed(tmp_path: Path) -> None:
    """N4: 6 concurrent writers on a brand-new working DB all succeed cleanly."""
    _home, _vault, store = _make_store(tmp_path)
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            store.update(
                app="appx",
                session_ref="burst",
                ops=[{"op": "add", "id": f"n{idx}", "type": "finding", "text": f"item-{idx}"}],
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert errors == []
    st = os.lstat(store.path)
    assert st.st_nlink == 1
    assert stat.S_IMODE(st.st_mode) == 0o600
    snap = store.read(app="appx", session_ref="burst")
    assert {n["id"] for n in snap["nodes"]} == {f"n{i}" for i in range(6)}


def test_n4_existing_persistent_hardlink_still_rejected(tmp_path: Path) -> None:
    """N4: a persistent external hardlink (st_nlink == 2) is still rejected across all entries."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    extra = tmp_path / "persistent-hardlink.sqlite3"
    os.link(store.path, extra)
    assert os.lstat(store.path).st_nlink == 2

    for fn in (
        lambda: store.read(app="appx", session_ref="s1"),
        lambda: store.read_for_context(app="appx", session_ref="s1"),
        lambda: store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "edit", "id": "g1", "text": "changed"}],
        ),
    ):
        with pytest.raises(WorkingStoreError, match="store_unavailable"):
            fn()


def _count_rows(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
    finally:
        conn.close()


def test_n5_lowered_max_rows_rejects_pure_edit_and_mixed_batch_atomically(
    tmp_path: Path,
) -> None:
    """N5: lowering max_rows below an existing session rejects both pure edit and mixed batches."""
    home, vault, big_store = _make_store(tmp_path, max_rows=5000)
    # Seed 1000 removed rows + 1 visible row in a single session = 1001 total rows.
    for batch in range(20):
        add_ops = [
            {
                "op": "add",
                "id": f"r{batch * 50 + j:04d}",
                "type": "finding",
                "text": f"old-{batch * 50 + j}",
            }
            for j in range(50)
        ]
        big_store.update(app="appx", session_ref="s1", ops=add_ops)
        rm_ops = [{"op": "remove", "id": f"r{batch * 50 + j:04d}"} for j in range(50)]
        big_store.update(app="appx", session_ref="s1", ops=rm_ops)
    big_store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "keep", "type": "goal", "text": "original"}],
    )
    assert _count_rows(big_store.path) == 1001

    small_store = SqliteWorkingGraphStore(
        big_store.path,
        vault_root=vault,
        home=home,
        max_rows=1000,
        clock=lambda: NOW,
    )
    # Pure edit must be rejected with working_total_limit and keep original text.
    with pytest.raises(WorkingRequestError, match="working_total_limit"):
        small_store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "edit", "id": "keep", "text": "mutated"}],
        )
    assert _count_rows(small_store.path) == 1001
    snap = small_store.read(app="appx", session_ref="s1")
    assert [n["text"] for n in snap["nodes"]] == ["original"]

    # Mixed edit + add batch must also be rejected atomically.
    with pytest.raises(WorkingRequestError, match="working_total_limit"):
        small_store.update(
            app="appx",
            session_ref="s1",
            ops=[
                {"op": "edit", "id": "keep", "text": "mutated-mixed"},
                {"op": "add", "id": "extra", "type": "finding", "text": "extra"},
            ],
        )
    assert _count_rows(small_store.path) == 1001
    snap = small_store.read(app="appx", session_ref="s1")
    assert [(n["id"], n["text"]) for n in snap["nodes"]] == [("keep", "original")]


def test_n5_lowered_max_rows_prunes_older_session_and_allows_edit(tmp_path: Path) -> None:
    """N5: lowering max_rows prunes older sessions first so an edit on the active session fits."""
    t_old = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    t_new = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    current_clock = [t_old]
    home, vault, big_store = _make_store(tmp_path, max_rows=5000, clock=lambda: current_clock[0])

    # Older session A: 100 rows.
    for batch in range(2):
        ops = [
            {"op": "add", "id": f"a{batch * 50 + j:03d}", "type": "finding", "text": "old"}
            for j in range(50)
        ]
        big_store.update(app="appx", session_ref="sess-old", ops=ops)

    # Middle sessions M0..M4: 5 * 150 = 750 rows, newer than sess-old.
    current_clock[0] = t_new - timedelta(hours=1)
    for m in range(5):
        for batch in range(3):
            ops = [
                {"op": "add", "id": f"m{m}_{batch * 50 + j:03d}", "type": "finding", "text": "mid"}
                for j in range(50)
            ]
            big_store.update(app="appx", session_ref=f"sess-mid-{m}", ops=ops)

    # Active newest session B: 151 rows (3 * 50 + 1) -> total = 100 + 750 + 151 = 1001.
    current_clock[0] = t_new
    for batch in range(3):
        ops = [
            {"op": "add", "id": f"b{batch * 50 + j:03d}", "type": "finding", "text": "new"}
            for j in range(50)
        ]
        big_store.update(app="appx", session_ref="sess-new", ops=ops)
    big_store.update(
        app="appx",
        session_ref="sess-new",
        ops=[{"op": "add", "id": "target", "type": "goal", "text": "before"}],
    )
    assert _count_rows(big_store.path) == 1001

    small_store = SqliteWorkingGraphStore(
        big_store.path,
        vault_root=vault,
        home=home,
        max_rows=1000,
        clock=lambda: t_new,
    )
    small_store.update(
        app="appx",
        session_ref="sess-new",
        ops=[{"op": "edit", "id": "target", "text": "after"}],
    )
    assert _count_rows(small_store.path) == 901
    assert small_store.read(app="appx", session_ref="sess-old")["nodes"] == []
    snap_new = small_store.read(app="appx", session_ref="sess-new")
    by_id = {n["id"]: n["text"] for n in snap_new["nodes"]}
    assert by_id["target"] == "after"


@pytest.mark.parametrize(
    "bad_ts",
    ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"],
)
def test_n6_out_of_range_utc_row_timestamp_maps_to_store_unavailable_and_context_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_ts: str
) -> None:
    """N6: valid ISO timestamp overflowing UTC maps to store_unavailable and slot unavailable."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {"working": {"enabled": True}, "context": {"extended": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    gw = Gateway(repo.root, app="appx")
    gw.runtime.working_update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    db_path = working_store_path(repo.root, home=home)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE nodes SET created_at = ?, updated_at = ?", (bad_ts, bad_ts))
        conn.commit()
    finally:
        conn.close()

    store = SqliteWorkingGraphStore(db_path, vault_root=repo.root, home=home, clock=lambda: NOW)
    for fn in (
        lambda: store.read(app="appx", session_ref="s1"),
        lambda: store.read_for_context(app="appx", session_ref="s1"),
        lambda: store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g2", "type": "finding", "text": "more"}],
        ),
    ):
        with pytest.raises(WorkingStoreError, match="store_unavailable"):
            fn()

    # MCP memory_context(v=2, slots=["core", "working"]): working is "unavailable", core is "ok".
    err_ctx, raw_ctx = _mcp_call_raw(
        gw,
        "memory_context",
        {"v": 2, "slots": ["core", "working"], "session_ref": "s1"},
    )
    assert not err_ctx
    pack = json.loads(raw_ctx)
    slots_by_name = {entry["name"]: entry for entry in pack["slots"]}
    assert slots_by_name["core"].get("degraded") is None
    assert slots_by_name["working"].get("degraded") == "unavailable"
    assert slots_by_name["working"].get("degraded") != "error"

    # MCP memory_context(v=2, phase="closing"): degrades cleanly with no crash/OverflowError.
    err_close, raw_close = _mcp_call_raw(
        gw,
        "memory_context",
        {"v": 2, "phase": "closing", "session_ref": "s1"},
    )
    assert not err_close
    closing = json.loads(raw_close)
    assert closing["phase"] == "closing"
    wb = closing.get("writeback")
    assert isinstance(wb, dict)
    assert wb.get("generator") == "working"
    assert wb.get("suggestions") == []


def test_n6_clock_utc_upper_and_lower_bounds_in_store(tmp_path: Path) -> None:
    """N6: store handles UTC upper bound (+1us clamp) and lower bound (prune clamp)."""
    utc_max = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
    _h1, _v1, store_hi = _make_store(tmp_path / "hi", clock=lambda: utc_max)
    store_hi.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "v1"}],
    )
    store_hi.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "edit", "id": "g1", "text": "v2"}],
    )
    snap = store_hi.read(app="appx", session_ref="s1")
    assert snap["nodes"][0]["text"] == "v2"
    assert snap["nodes"][0]["updated_at"] == "9999-12-31T23:59:59.999999+00:00"

    utc_min = datetime(1, 1, 1, 0, 0, 0, tzinfo=UTC)
    _h2, _v2, store_lo = _make_store(tmp_path / "lo", clock=lambda: utc_min)
    store_lo.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "epoch"}],
    )
    snap_lo = store_lo.read(app="appx", session_ref="s1")
    assert snap_lo["nodes"][0]["created_at"] == "0001-01-01T00:00:00.000000+00:00"


def test_n6_cli_now_utc_bounds_and_overflow_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N6: CLI --now rejects UTC-overflowing offsets cleanly (exit 2) and handles UTC bounds."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {"working": {"enabled": True}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    # Out-of-range offsets must exit 2 with no Traceback / OverflowError.
    for bad_now in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
        res = _CLI_RUNNER.invoke(
            cli_app,
            [
                "--now",
                bad_now,
                "working",
                "read",
                "--root",
                str(repo.root),
                "--app",
                "appx",
                "--session-ref",
                "s1",
            ],
        )
        assert res.exit_code == 2
        combined = res.stdout + (res.stderr or "")
        assert "Traceback" not in combined
        assert "OverflowError" not in combined

    # Upper bound UTC: add + same-instant edit both succeed (exit 0).
    res_add_hi = _CLI_RUNNER.invoke(
        cli_app,
        [
            "--now",
            "9999-12-31T23:59:59.999999+00:00",
            "working",
            "update",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "s-hi",
            "--ops",
            "-",
        ],
        input=json.dumps([{"op": "add", "id": "g1", "type": "goal", "text": "v1"}]),
    )
    assert res_add_hi.exit_code == 0, res_add_hi.output
    res_edit_hi = _CLI_RUNNER.invoke(
        cli_app,
        [
            "--now",
            "9999-12-31T23:59:59.999999+00:00",
            "working",
            "update",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "s-hi",
            "--ops",
            "-",
        ],
        input=json.dumps([{"op": "edit", "id": "g1", "text": "v2"}]),
    )
    assert res_edit_hi.exit_code == 0, res_edit_hi.output
    res_read_hi = _CLI_RUNNER.invoke(
        cli_app,
        [
            "--now",
            "9999-12-31T23:59:59.999999+00:00",
            "working",
            "read",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "s-hi",
        ],
    )
    assert res_read_hi.exit_code == 0, res_read_hi.output
    assert json.loads(res_read_hi.stdout)["nodes"][0]["text"] == "v2"

    # Lower bound UTC: add + pruning succeeds (exit 0).
    res_add_lo = _CLI_RUNNER.invoke(
        cli_app,
        [
            "--now",
            "0001-01-01T00:00:00+00:00",
            "working",
            "update",
            "--root",
            str(repo.root),
            "--app",
            "appx",
            "--session-ref",
            "s-lo",
            "--ops",
            "-",
        ],
        input=json.dumps([{"op": "add", "id": "g1", "type": "goal", "text": "lo"}]),
    )
    assert res_add_lo.exit_code == 0, res_add_lo.output


# ---------------------------------------------------------------------------
# Commit 4: Round 25 Ruling 1 (tools/list schema gate) & Ruling 3 (cross-vendor handoff)
# ---------------------------------------------------------------------------


def _rpc_list(gw: Gateway) -> list[dict[str, Any]]:
    replies: list[dict[str, Any]] = []
    gw.respond = replies.append  # type: ignore[method-assign]
    gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    return list(replies[0]["result"]["tools"])


def _rpc_call_full(
    gw: Gateway,
    method: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gw.respond = replies.append  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gw.handle(msg)
    return replies[0]


def _setup_ruling3_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    working_enabled: bool = True,
    extended_enabled: bool = False,
) -> tuple[Path, Repository, Path]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    monkeypatch.delenv("MEMFW_CONTEXT_EXTENDED", raising=False)

    conv_db = tmp_path / "conversations.sqlite3"
    write_store(
        conv_db,
        [
            turn(
                "appx",
                "sess-1",
                0,
                "user",
                "Goal: prepare synthetic ruling3 migration checklist.",
                "2026-12-03T10:00:00Z",
            ),
            turn(
                "appx",
                "sess-1",
                1,
                "assistant",
                "Decided to run dry-run validation first.",
                "2026-12-03T10:01:00Z",
            ),
        ],
    )
    repo = Repository(tmp_path / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["conversation_store"] = {"path": str(conv_db)}
    cfg["conversation_share"] = {"enabled": True}
    runtime_cfg: dict[str, Any] = {}
    if working_enabled:
        runtime_cfg["working"] = {"enabled": True}
    if extended_enabled:
        runtime_cfg["context"] = {"extended": True}
    if runtime_cfg:
        cfg["runtime"] = runtime_cfg
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return home, repo, conv_db


@pytest.mark.parametrize("fleet_compat", [False, True])
def test_ruling1_tools_list_exact_byte_diff_across_all_flag_combinations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fleet_compat: bool,
) -> None:
    """Round 25 Ruling 1: exact tools/list contract across 2x2 (working x extended) flags."""
    handoff_names = (
        ("conversations_handoff", "conversation_handoff")
        if fleet_compat
        else ("conversations_handoff",)
    )

    def _get_tools(working: bool, extended: bool, name: str) -> list[dict[str, Any]]:
        sub = tmp_path / f"{name}_{int(fleet_compat)}"
        sub.mkdir()
        _home, repo, _db = _setup_ruling3_repo(
            sub,
            monkeypatch,
            working_enabled=working,
            extended_enabled=extended,
        )
        gw = Gateway(repo.root, app="appx", fleet_compat=fleet_compat)
        return _rpc_list(gw)

    base_off_off = _get_tools(False, False, "off_off")
    base_off_on = _get_tools(False, True, "off_on")
    open_on_off = _get_tools(True, False, "on_off")
    open_on_on = _get_tools(True, True, "on_on")

    # Closed state: working=False never advertises working tools, slot, or handoff props.
    for closed in (base_off_off, base_off_on):
        names = [t["name"] for t in closed]
        assert "working_update" not in names
        assert "working_read" not in names
        mc = next(t for t in closed if t["name"] == "memory_context")
        assert "working" not in mc["inputSchema"]["properties"]["slots"]["items"]["enum"]
        for hname in handoff_names:
            ho = next(t for t in closed if t["name"] == hname)
            assert "session_ref" not in ho["inputSchema"]["properties"]
            assert "include_working" not in ho["inputSchema"]["properties"]

    # Helper: strip ONLY the Ruling 1 permitted additions and compare exact JSON bytes.
    def _strip_working_additions(
        tools: list[dict[str, Any]], *, expect_slot: bool
    ) -> list[dict[str, Any]]:
        copied = copy.deepcopy(tools)
        # Tail must end with working_update, working_read in that exact order.
        assert [copied[-2]["name"], copied[-1]["name"]] == ["working_update", "working_read"]
        stripped = copied[:-2]

        # Exception (a): memory_context.slots appends "working" at tail ONLY when extended=True.
        mc = next(t for t in stripped if t["name"] == "memory_context")
        slots_enum = mc["inputSchema"]["properties"]["slots"]["items"]["enum"]
        if expect_slot:
            assert slots_enum[-1] == "working"
            slots_enum.pop()
        else:
            assert "working" not in slots_enum

        # Exception (b): handoff (and fleet alias) appends session_ref & include_working.
        for hname in handoff_names:
            ho = next(t for t in stripped if t["name"] == hname)
            props = ho["inputSchema"]["properties"]
            prop_keys = list(props.keys())
            assert prop_keys[-2:] == ["session_ref", "include_working"]
            del props["session_ref"]
            del props["include_working"]
        return stripped

    stripped_on_off = _strip_working_additions(open_on_off, expect_slot=False)
    assert json.dumps(stripped_on_off, sort_keys=False) == json.dumps(
        base_off_off, sort_keys=False
    )

    stripped_on_on = _strip_working_additions(open_on_on, expect_slot=True)
    assert json.dumps(stripped_on_on, sort_keys=False) == json.dumps(base_off_on, sort_keys=False)


@pytest.mark.parametrize("tool_name", ["conversations_handoff", "conversation_handoff"])
def test_ruling3_mcp_cross_vendor_default_vs_explicit_include_working(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    """Round 25 Ruling 3: cross-vendor default omits working_omitted across error cases."""
    _home, repo, _db = _setup_ruling3_repo(tmp_path, monkeypatch, working_enabled=True)
    seed_gw = Gateway(repo.root, app="appx")
    seed_gw.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Finish synthetic ruling3 check"}],
    )

    # 1. Unpinned fleet Gateway: cross-vendor default MUST NOT return working_omitted.
    fleet_gw = Gateway(repo.root, app="", fleet_compat=True)
    _rpc_call_full(
        fleet_gw,
        "initialize",
        {"clientInfo": {"name": "appx"}},
    )
    for_key = "for_app" if tool_name == "conversation_handoff" else "for_agent"
    res_default = _rpc_call_full(
        fleet_gw,
        "tools/call",
        {
            "name": tool_name,
            "arguments": {
                "session_id": "sess-1",
                "app": "appx",
                for_key: "appz",
                "session_ref": "sess-1",
            },
        },
    )["result"]
    assert not res_default.get("isError"), res_default
    payload_default = json.loads(res_default["content"][0]["text"])
    assert "working_graph" not in payload_default
    assert "working_omitted" not in payload_default

    # Explicit include_working=True on unpinned fleet cross-vendor -> working_omitted=app_unpinned.
    res_explicit_unpinned = _rpc_call_full(
        fleet_gw,
        "tools/call",
        {
            "name": tool_name,
            "arguments": {
                "session_id": "sess-1",
                "app": "appx",
                for_key: "appz",
                "session_ref": "sess-1",
                "include_working": True,
            },
        },
    )["result"]
    assert not res_explicit_unpinned.get("isError"), res_explicit_unpinned
    payload_unpinned = json.loads(res_explicit_unpinned["content"][0]["text"])
    assert "working_graph" not in payload_unpinned
    assert payload_unpinned.get("working_omitted") == "app_unpinned"

    # 2. Pinned Gateway: cross-vendor default omits working_omitted on mismatch or tight budget.
    pinned_gw = Gateway(repo.root, app="appx", fleet_compat=(tool_name == "conversation_handoff"))
    for extra in (
        {"session_ref": "other-ref"},
        {"session_ref": "sess-1", "max_bytes": 400},
    ):
        res_cv = _rpc_call_full(
            pinned_gw,
            "tools/call",
            {
                "name": tool_name,
                "arguments": {
                    "session_id": "sess-1",
                    "app": "appx",
                    for_key: "appz",
                    **extra,
                },
            },
        )["result"]
        assert not res_cv.get("isError"), res_cv
        payload_cv = json.loads(res_cv["content"][0]["text"])
        assert "working_graph" not in payload_cv
        assert "working_omitted" not in payload_cv

    # Explicit include_working=True on pinned cross-vendor attaches or reports exact reason.
    res_cv_attach = _rpc_call_full(
        pinned_gw,
        "tools/call",
        {
            "name": tool_name,
            "arguments": {
                "session_id": "sess-1",
                "app": "appx",
                for_key: "appz",
                "session_ref": "sess-1",
                "include_working": True,
            },
        },
    )["result"]
    payload_attach = json.loads(res_cv_attach["content"][0]["text"])
    assert "working_graph" in payload_attach
    assert "working_omitted" not in payload_attach

    res_cv_mismatch = _rpc_call_full(
        pinned_gw,
        "tools/call",
        {
            "name": tool_name,
            "arguments": {
                "session_id": "sess-1",
                "app": "appx",
                for_key: "appz",
                "session_ref": "other-ref",
                "include_working": True,
            },
        },
    )["result"]
    payload_mismatch = json.loads(res_cv_mismatch["content"][0]["text"])
    assert "working_graph" not in payload_mismatch
    assert payload_mismatch.get("working_omitted") == "session_mismatch"

    # Explicit include_working=False is byte-identical to omitting session_ref.
    res_no_ref = _rpc_call_full(
        pinned_gw,
        "tools/call",
        {
            "name": tool_name,
            "arguments": {"session_id": "sess-1", "app": "appx", for_key: "appx"},
        },
    )["result"]["content"][0]["text"]
    res_false = _rpc_call_full(
        pinned_gw,
        "tools/call",
        {
            "name": tool_name,
            "arguments": {
                "session_id": "sess-1",
                "app": "appx",
                for_key: "appx",
                "session_ref": "sess-1",
                "include_working": False,
            },
        },
    )["result"]["content"][0]["text"]
    assert res_false == res_no_ref


def test_ruling3_cli_include_working_and_mutual_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 25 Ruling 3: CLI --include-working, cross-vendor default, --no-working, exclusivity."""
    _home, repo, _db = _setup_ruling3_repo(tmp_path, monkeypatch, working_enabled=True)
    seed_gw = Gateway(repo.root, app="appx")
    seed_gw.runtime.working_update(
        app="appx",
        session_ref="sess-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Finish synthetic cli ruling3"}],
    )

    base_args = [
        "conversations",
        "handoff",
        "sess-1",
        "--root",
        str(repo.root),
        "--app",
        "appx",
        "--format",
        "json",
    ]

    # 1. Cross-vendor default (no --include-working): no working_graph and no working_omitted.
    for extra in (
        ["--for", "appz", "--session-ref", "sess-1"],
        ["--for", "appz", "--session-ref", "other-ref"],
        ["--for", "appz", "--session-ref", "sess-1", "--max-bytes", "400"],
    ):
        res = _CLI_RUNNER.invoke(cli_app, [*base_args, *extra])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert "working_graph" not in payload
        assert "working_omitted" not in payload

    # 2. Cross-vendor WITH --include-working: attaches on match, reports session_mismatch.
    res_inc = _CLI_RUNNER.invoke(
        cli_app,
        [*base_args, "--for", "appz", "--session-ref", "sess-1", "--include-working"],
    )
    assert res_inc.exit_code == 0, res_inc.output
    payload_inc = json.loads(res_inc.stdout)
    assert "working_graph" in payload_inc
    assert payload_inc["working_graph"]["nodes"][0]["id"] == "g1"
    assert "working_omitted" not in payload_inc

    res_inc_mismatch = _CLI_RUNNER.invoke(
        cli_app,
        [*base_args, "--for", "appz", "--session-ref", "other-ref", "--include-working"],
    )
    assert res_inc_mismatch.exit_code == 0, res_inc_mismatch.output
    payload_inc_mm = json.loads(res_inc_mismatch.stdout)
    assert "working_graph" not in payload_inc_mm
    assert payload_inc_mm.get("working_omitted") == "session_mismatch"

    # 3. --no-working is byte-identical to omitting --session-ref.
    res_plain = _CLI_RUNNER.invoke(cli_app, [*base_args, "--for", "appx"])
    res_no_wg = _CLI_RUNNER.invoke(
        cli_app,
        [*base_args, "--for", "appx", "--session-ref", "sess-1", "--no-working"],
    )
    assert res_plain.exit_code == 0 and res_no_wg.exit_code == 0
    assert res_no_wg.stdout == res_plain.stdout

    # 4. --include-working and --no-working together -> exit 2, no pack output (open state).
    res_both_open = _CLI_RUNNER.invoke(
        cli_app,
        [
            *base_args,
            "--for",
            "appz",
            "--session-ref",
            "sess-1",
            "--include-working",
            "--no-working",
        ],
    )
    assert res_both_open.exit_code == 2
    assert res_both_open.stdout == ""

    # 5. Closed state: --session-ref + --include-working is byte-identical to baseline,
    #    and --include-working + --no-working still exits 2 with no pack output.
    sub_closed = tmp_path / "closed"
    sub_closed.mkdir()
    _h2, repo_closed, _db2 = _setup_ruling3_repo(sub_closed, monkeypatch, working_enabled=False)
    closed_base = [
        "conversations",
        "handoff",
        "sess-1",
        "--root",
        str(repo_closed.root),
        "--app",
        "appx",
        "--format",
        "json",
    ]
    res_c_plain = _CLI_RUNNER.invoke(cli_app, closed_base)
    res_c_inc = _CLI_RUNNER.invoke(
        cli_app,
        [*closed_base, "--session-ref", "sess-1", "--include-working"],
    )
    assert res_c_plain.exit_code == 0 and res_c_inc.exit_code == 0
    assert res_c_inc.stdout == res_c_plain.stdout

    res_both_closed = _CLI_RUNNER.invoke(
        cli_app,
        [*closed_base, "--include-working", "--no-working"],
    )
    assert res_both_closed.exit_code == 2
    assert res_both_closed.stdout == ""

