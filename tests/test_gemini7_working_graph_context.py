"""Canon TDD tests for D6: working context slot & closing writeback generator."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.context import WRITEBACK_GENERATORS
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime.runtime import Runtime, build_runtime
from memfw.working.store import SqliteWorkingGraphStore, working_store_path


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep all default working store paths inside tmp_path, never touching real HOME."""

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)


def _apply_runtime_config(
    vault: Path,
    *,
    extended: bool,
    working: bool,
    recall: bool = False,
    metering: bool = False,
) -> None:
    repo = Repository(vault)
    cfg = repo.read_config()
    cfg["runtime"] = {
        "context": {
            "extended": extended,
            "recall": recall,
            "metering": metering,
        },
        "working": {
            "enabled": working,
        },
    }
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


def _write_vault(
    base: Path,
    *,
    extended: bool,
    working: bool,
    recall: bool = False,
    metering: bool = False,
) -> tuple[Path, Path]:
    """Create an isolated vault with one core memory and return (vault, working_db)."""

    vault = base / "vault"
    repo = Repository(vault)
    repo.init()
    _apply_runtime_config(
        vault,
        extended=extended,
        working=working,
        recall=recall,
        metering=metering,
    )
    repo.add(
        "Core deployment fact",
        "Production deploys run through the verified release pipeline.",
        anchor="core-deploy",
    )
    return vault, working_store_path(vault)


def _clone_vault(
    src_vault: Path,
    dst_base: Path,
    *,
    extended: bool,
    working: bool,
    recall: bool = False,
    metering: bool = False,
) -> tuple[Path, Path]:
    """Clone an initialized vault so pair comparisons have identical IDs and timestamps."""

    dst_vault = dst_base / "vault"
    shutil.copytree(src_vault, dst_vault)
    _apply_runtime_config(
        dst_vault,
        extended=extended,
        working=working,
        recall=recall,
        metering=metering,
    )
    return dst_vault, working_store_path(dst_vault)


def _fixed_now() -> datetime:
    return datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _make_runtime(vault: Path) -> Runtime:
    return build_runtime(vault)


def _make_gateway(vault: Path, *, app: str = "claude-code") -> Gateway:
    return Gateway(vault, app=app)


def _vault_snapshot(vault: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(vault.rglob("*")):
        if p.is_file():
            rel = p.relative_to(vault).as_posix()
            snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Closed-state & flag-gating contract
# ---------------------------------------------------------------------------


def test_closed_state_rejects_working_slot_identically_to_unknown_slot(tmp_path: Path) -> None:
    vault, _ = _write_vault(tmp_path, extended=True, working=False, recall=True)
    rt = _make_runtime(vault)

    for phase, query in [(None, None), ("start", None), ("query", "deploy")]:
        with pytest.raises(ValueError) as working_exc:
            rt.memory_context(
                v=2,
                slots=["working"],
                phase=phase,
                query=query,
                session_ref="s1",
                app="claude-code",
                now=_fixed_now(),
            )
        with pytest.raises(ValueError) as nope_exc:
            rt.memory_context(
                v=2,
                slots=["nope"],
                phase=phase,
                query=query,
                session_ref="s1",
                app="claude-code",
                now=_fixed_now(),
            )
        w_msg = str(working_exc.value)
        n_msg = str(nope_exc.value)
        if phase == "query":
            # L3 r6: query rejects every slot outside {recall} with one code,
            # whether the name is a disabled working slot or unknown.
            assert w_msg == "invalid_argument:slots:phase_mismatch"
            assert n_msg == w_msg
        else:
            assert "unknown slot" in w_msg
            assert "working" not in w_msg.split("known:", 1)[-1]
            assert w_msg.replace("working", "nope", 1) == n_msg

    # slot_budgets={"working": 300} is also rejected when working is off.
    with pytest.raises(ValueError, match="unknown"):
        rt.memory_context(
            v=2,
            slots=["core"],
            slot_budgets={"working": 300},
            session_ref="s1",
            app="claude-code",
            now=_fixed_now(),
        )


def test_only_working_on_without_extended_keeps_memory_context_tool_and_slot_unchanged(
    tmp_path: Path,
) -> None:
    vault_off, _ = _write_vault(tmp_path / "off", extended=False, working=False)
    vault_wg_only, _ = _clone_vault(vault_off, tmp_path / "wg_only", extended=False, working=True)

    gw_off = _make_gateway(vault_off)
    gw_wg = _make_gateway(vault_wg_only)

    tool_off = next(t for t in gw_off.tools() if t["name"] == "memory_context")
    tool_wg = next(t for t in gw_wg.tools() if t["name"] == "memory_context")
    assert _json_bytes(tool_wg) == _json_bytes(tool_off)

    with pytest.raises(ValueError, match="unknown slot"):
        gw_wg.context(v=2, slots=["working"], session_ref="s1")


def test_both_enabled_exposes_working_in_tools_list_but_not_resources(tmp_path: Path) -> None:
    vault_off, _ = _write_vault(tmp_path / "off", extended=True, working=False)
    vault_on, _ = _clone_vault(vault_off, tmp_path / "on", extended=True, working=True)

    gw_off = _make_gateway(vault_off)
    gw_on = _make_gateway(vault_on)

    tool_off = next(t for t in gw_off.tools() if t["name"] == "memory_context")
    tool_on = next(t for t in gw_on.tools() if t["name"] == "memory_context")

    enum_off = tool_off["inputSchema"]["properties"]["slots"]["items"]["enum"]
    enum_on = tool_on["inputSchema"]["properties"]["slots"]["items"]["enum"]
    assert "working" not in enum_off
    assert enum_on == [*enum_off, "working"]

    assert _json_bytes(gw_on.resources()) == _json_bytes(gw_off.resources())
    assert gw_on.read_resource("memfw://context/working") is None


def test_closed_and_enabled_but_unused_byte_identical(tmp_path: Path) -> None:
    vault_off, _ = _write_vault(tmp_path / "off", extended=True, working=False)
    vault_on, _ = _clone_vault(vault_off, tmp_path / "on", extended=True, working=True)

    rt_off = _make_runtime(vault_off)
    rt_on = _make_runtime(vault_on)
    now = _fixed_now()

    # Probe pack_version from closed vault for if_version scenario.
    core_pack = rt_off.memory_context(v=2, slots=["core"], app="claude-code", now=now)
    pack_ver = core_pack["pack_version"]

    requests: list[dict[str, Any]] = [
        {"v": 1},
        {"v": 2, "slots": ["core"]},
        {"v": 2, "slots": ["core", "handoff"]},
        {"v": 2, "slots": ["core", "topics"]},
        {"v": 2, "slots": ["core"], "if_version": pack_ver},
        {"v": 2, "slots": ["core"], "session_ref": "s1"},
        {"v": 2, "phase": "closing"},
    ]
    for kwargs in requests:
        out_off = rt_off.memory_context(app="claude-code", now=now, **kwargs)
        out_on = rt_on.memory_context(app="claude-code", now=now, **kwargs)
        assert _json_bytes(out_on) == _json_bytes(out_off), f"mismatch for {kwargs}"

    # session_ref on a non-working request matches omitting session_ref.
    with_ref = rt_on.memory_context(
        v=2, slots=["core"], session_ref="s1", app="claude-code", now=now
    )
    without_ref = rt_on.memory_context(v=2, slots=["core"], app="claude-code", now=now)
    assert _json_bytes(with_ref) == _json_bytes(without_ref)


# ---------------------------------------------------------------------------
# 2. Phase & session_ref validation before vault/slot work
# ---------------------------------------------------------------------------


def test_phase_query_rejects_working_slot(tmp_path: Path) -> None:
    vault, _ = _write_vault(tmp_path, extended=True, working=True, recall=True)
    rt = _make_runtime(vault)

    with pytest.raises(ValueError, match=r"^invalid_argument:slots:phase_mismatch$"):
        rt.memory_context(
            v=2,
            phase="query",
            slots=["working"],
            query="deploy",
            session_ref="s1",
            app="claude-code",
            now=_fixed_now(),
        )


def test_working_slot_requires_valid_session_ref_before_opening_vault(tmp_path: Path) -> None:
    vault, _ = _write_vault(tmp_path, extended=True, working=True)
    rt = _make_runtime(vault)
    called = False

    def _forbid_repo() -> Any:
        nonlocal called
        called = True
        raise AssertionError("vault must not be opened when validation fails")

    # Missing or None -> required
    for kwargs in [
        {"slots": ["working"]},
        {"slots": ["working"], "session_ref": None},
        {"slots": ["core", "working"], "phase": "start"},
    ]:
        with pytest.raises(ValueError, match=r"^invalid_argument:session_ref:required$"):
            rt.memory_context(
                v=2,
                app="claude-code",
                now=_fixed_now(),
                repository_factory=_forbid_repo,
                **kwargs,
            )
        assert not called

    # Empty / whitespace / non-string / bad chars -> invalid
    for bad_ref in ["", "  ", 9, "bad/ref", "../escape"]:
        with pytest.raises(ValueError, match=r"^invalid_argument:session_ref:invalid$"):
            rt.memory_context(
                v=2,
                slots=["working"],
                session_ref=bad_ref,
                app="claude-code",
                now=_fixed_now(),
                repository_factory=_forbid_repo,
            )
        assert not called

    # Closing phase with invalid session_ref also fails before opening vault.
    with pytest.raises(ValueError, match=r"^invalid_argument:session_ref:invalid$"):
        rt.memory_context(
            v=2,
            phase="closing",
            session_ref="bad/ref",
            app="claude-code",
            now=_fixed_now(),
            repository_factory=_forbid_repo,
        )
    assert not called


# ---------------------------------------------------------------------------
# 3. Working slot ordering, item shape, empty graph, truncation
# ---------------------------------------------------------------------------


def test_working_slot_ordering_shape_and_empty_graph(tmp_path: Path) -> None:
    vault, working_db = _write_vault(tmp_path, extended=True, working=True)
    rt = _make_runtime(vault)

    # Empty graph -> entries == [], no degraded field
    empty_pack = rt.memory_context(
        v=2, slots=["working"], session_ref="s-empty", app="claude-code", now=_fixed_now()
    )
    empty_slot = empty_pack["slots"][0]
    assert empty_slot["name"] == "working"
    assert empty_slot["entries"] == []
    assert "degraded" not in empty_slot

    # Populate nodes with deterministic timestamps to verify exact ordering & tie-break
    base = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
    ticks = iter(base + timedelta(seconds=i * 10) for i in range(50))
    store = SqliteWorkingGraphStore(working_db, vault_root=vault, clock=lambda: next(ticks))

    # Add nodes in shuffled order; h1 older than s2, c1 newest among remainder
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[{"op": "add", "id": "h1", "type": "hypothesis", "text": "Maybe DNS cache"}],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "f1",
                "type": "finding",
                "text": "Timeout occurs at TLS handshake",
                "source": ["mem:mem-0001"],
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[{"op": "add", "id": "s1", "type": "subgoal", "text": "Check proxy logs"}],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "s2",
                "type": "subgoal",
                "text": "Inspect local resolver",
                "status": "done",
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[{"op": "add", "id": "d1", "type": "dead_end", "text": "Not an MTU issue"}],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "a1",
                "type": "answer",
                "text": "Rotate proxy pool",
                "status": "done",
                "source": ["mem:mem-0001", "conversation:claude-code/s1#t3"],
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Restore API connectivity"}],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[{"op": "add", "id": "c1", "type": "risk_note", "text": "Retry storm risk"}],
    )
    store.update(
        app="claude-code",
        session_ref="s1",
        ops=[
            {"op": "add", "id": "f0", "type": "finding", "text": "Stale finding"},
            {"op": "remove", "id": "f0"},
        ],
    )

    pack = rt.memory_context(
        v=2, slots=["working"], session_ref="s1", app="claude-code", now=_fixed_now()
    )
    slot = pack["slots"][0]
    assert slot["name"] == "working"
    assert "degraded" not in slot

    entries = slot["entries"]
    ids = [e["id"] for e in entries]
    assert ids == [
        "working:g1",
        "working:a1",
        "working:s1",
        "working:d1",
        "working:f1",
        "working:c1",
        "working:s2",
        "working:h1",
    ]
    assert "working:f0" not in ids

    by_id = {e["id"]: e for e in entries}
    # Open status omits parenthetical; non-open appends " (<status>)"
    assert by_id["working:g1"]["kind"] == "goal"
    assert by_id["working:g1"]["label"] == "goal"
    assert by_id["working:g1"]["text"] == "Restore API connectivity"
    assert by_id["working:g1"]["refs"] == []
    assert by_id["working:g1"]["count"] is None
    assert "attrs" not in by_id["working:g1"]

    assert by_id["working:a1"]["kind"] == "answer"
    assert by_id["working:a1"]["label"] == "answer (done)"
    assert by_id["working:a1"]["refs"] == ["mem:mem-0001", "conversation:claude-code/s1#t3"]

    assert by_id["working:s2"]["label"] == "subgoal (done)"
    assert by_id["working:c1"]["kind"] == "risk_note"
    assert by_id["working:c1"]["label"] == "risk_note"


def test_working_slot_truncates_whole_items_into_truncated_ids(tmp_path: Path) -> None:
    vault, working_db = _write_vault(tmp_path, extended=True, working=True)
    rt = _make_runtime(vault)

    base = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
    ticks = iter(base + timedelta(seconds=i) for i in range(100))
    store = SqliteWorkingGraphStore(working_db, vault_root=vault, clock=lambda: next(ticks))

    store.update(
        app="claude-code",
        session_ref="s-trunc",
        ops=[
            {"op": "add", "id": "g1", "type": "goal", "text": "G" * 400},
            {"op": "add", "id": "a1", "type": "answer", "text": "A" * 400},
        ],
    )
    for i in range(1, 31):
        store.update(
            app="claude-code",
            session_ref="s-trunc",
            ops=[
                {
                    "op": "add",
                    "id": f"f{i:02d}",
                    "type": "finding",
                    "text": f"{i:02d}-" + "x" * 397,
                }
            ],
        )

    pack = rt.memory_context(
        v=2,
        limit_tokens=300,
        slots=["working"],
        session_ref="s-trunc",
        app="claude-code",
        now=_fixed_now(),
    )
    slot = pack["slots"][0]
    entries = slot["entries"]
    truncated = slot["truncated_ids"]

    assert entries[0]["id"] == "working:g1"
    assert len(truncated) > 0
    assert slot["overflow"] == len(truncated)
    combined = [e["id"] for e in entries] + truncated
    expected_order = ["working:g1", "working:a1"] + [f"working:f{i:02d}" for i in range(30, 0, -1)]
    assert combined == expected_order
    # Whole items only: no item text is sliced mid-way (each is 400 chars <= ITEM_TEXT_CHARS).
    for entry in entries:
        assert len(entry["text"]) == 400

    # slot_budgets["working"] overrides limit_tokens=2000 identically.
    budget_pack = rt.memory_context(
        v=2,
        limit_tokens=2000,
        slots=["working"],
        slot_budgets={"working": 300},
        session_ref="s-trunc",
        app="claude-code",
        now=_fixed_now(),
    )
    assert _json_bytes(budget_pack["slots"][0]) == _json_bytes(slot)


# ---------------------------------------------------------------------------
# 4. Degraded isolation (symlink / corrupt store, both app="" and app="claude-code")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller_app", ["claude-code", ""])
@pytest.mark.parametrize("corruption", ["symlink", "foreign_sqlite", "garbage"])
def test_working_slot_degrades_only_itself_without_leaking_paths(
    tmp_path: Path, caller_app: str, corruption: str
) -> None:
    vault, working_db = _write_vault(tmp_path, extended=True, working=True)
    rt = _make_runtime(vault)
    now = _fixed_now()

    core_only = rt.memory_context(v=2, slots=["core"], app=caller_app, now=now)

    working_db.parent.mkdir(parents=True, exist_ok=True)
    if corruption == "symlink":
        target = tmp_path / "secret_target.sqlite"
        target.write_text("do not open", encoding="utf-8")
        working_db.symlink_to(target)
    elif corruption == "foreign_sqlite":
        conn = sqlite3.connect(working_db)
        conn.execute("CREATE TABLE other (k TEXT)")
        conn.commit()
        conn.close()
    else:
        working_db.write_bytes(b"not a sqlite database at all")

    pack = rt.memory_context(
        v=2,
        slots=["core", "working"],
        session_ref="s1",
        app=caller_app,
        now=now,
    )
    slots_by_name = {s["name"]: s for s in pack["slots"]}
    assert _json_bytes(slots_by_name["core"]) == _json_bytes(core_only["slots"][0])
    assert slots_by_name["working"]["entries"] == []
    assert slots_by_name["working"]["degraded"] == "unavailable"

    rendered = json.dumps(pack, ensure_ascii=False)
    assert str(tmp_path) not in rendered
    assert str(working_db) not in rendered
    assert "secret_target" not in rendered


# ---------------------------------------------------------------------------
# 5. Closing writeback generator
# ---------------------------------------------------------------------------


def test_writeback_generators_registers_working_before_free() -> None:
    names = list(WRITEBACK_GENERATORS.keys())
    assert "working" in names
    assert "free" in names
    assert names.index("working") < names.index("free")


def test_closing_writeback_from_working_graph_and_vault_immutability(tmp_path: Path) -> None:
    vault, working_db = _write_vault(tmp_path, extended=True, working=True)
    rt = _make_runtime(vault)
    # Unset clearance is remote (L3 r6). The vault default is local-private, so
    # mark this memory public or closing will drop its mem: evidence.
    memory_path = next((vault / "memories").glob("*.md"))
    memory_id = memory_path.stem
    memory_path.write_text(
        memory_path.read_text(encoding="utf-8").replace("\nlayer:", "\nprivacy: public\nlayer:", 1),
        encoding="utf-8",
    )

    base = datetime(2026, 12, 2, 11, 0, 0, tzinfo=UTC)
    ticks = iter(base + timedelta(seconds=i * 10) for i in range(50))
    store = SqliteWorkingGraphStore(working_db, vault_root=vault, clock=lambda: next(ticks))

    store.update(
        app="claude-code",
        session_ref="wg-1",
        ops=[
            {
                "op": "add",
                "id": "f1",
                "type": "finding",
                "text": "Older finding on retry backoff",
                "source": ["kh:notes/example.md#L3"],
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="wg-1",
        ops=[
            {
                "op": "add",
                "id": "f2",
                "type": "finding",
                "text": "Newer finding on circuit breaker",
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="wg-1",
        ops=[
            {
                "op": "add",
                "id": "d1",
                "type": "dead_end",
                "text": "Disabling keepalive broke streaming",
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="wg-1",
        ops=[
            {
                "op": "add",
                "id": "a1",
                "type": "answer",
                "text": "Use jittered exponential backoff",
                "source": [f"mem:{memory_id}"],
            }
        ],
    )
    store.update(
        app="claude-code",
        session_ref="wg-1",
        ops=[
            {"op": "add", "id": "g1", "type": "goal", "text": "Stabilize API client"},
            {"op": "add", "id": "c1", "type": "risk_note", "text": "Watch p99 latency"},
            {"op": "add", "id": "f0", "type": "finding", "text": "Removed finding"},
            {"op": "remove", "id": "f0"},
        ],
    )

    before_snap = _vault_snapshot(vault)
    resp = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="wg-1",
        app="claude-code",
        now=_fixed_now(),
    )
    after_snap = _vault_snapshot(vault)
    assert after_snap == before_snap

    assert resp["v"] == 2
    assert resp["phase"] == "closing"
    wb = resp["writeback"]
    assert wb["schema"] == "memfw-writeback/1"
    assert wb["advisory"] is True
    assert wb["generator"] == "working"
    assert "cited_ids" in wb
    assert "cited_basis" in wb

    suggestions = wb["suggestions"]
    assert [s["node_id"] for s in suggestions] == ["a1", "d1", "f2", "f1"]
    assert [s["kind"] for s in suggestions] == ["decision", "experience", "fact", "fact"]

    for s in suggestions:
        assert set(s.keys()) == {"kind", "text", "evidence", "node_id", "tool"}
        assert "hint" not in s
        assert s["tool"] == "memory_remember"

    assert suggestions[0]["text"] == "Use jittered exponential backoff"
    assert suggestions[0]["evidence"] == [f"mem:{memory_id}", "wg:wg-1/a1"]
    assert suggestions[1]["evidence"] == ["wg:wg-1/d1"]
    assert suggestions[2]["evidence"] == ["wg:wg-1/f2"]
    assert suggestions[3]["evidence"] == ["kh:notes/example.md#L3", "wg:wg-1/f1"]


def test_closing_writeback_empty_graph_disabled_and_missing_session_ref(tmp_path: Path) -> None:
    vault_off, _ = _write_vault(tmp_path / "off", extended=True, working=False)
    vault_on, working_db = _clone_vault(vault_off, tmp_path / "on", extended=True, working=True)

    rt_off = _make_runtime(vault_off)
    rt_on = _make_runtime(vault_on)
    now = _fixed_now()

    # Empty graph with working enabled + session_ref -> generator="working", suggestions=[]
    empty_resp = rt_on.memory_context(
        v=2, phase="closing", session_ref="wg-empty", app="claude-code", now=now
    )
    assert empty_resp["writeback"]["generator"] == "working"
    assert empty_resp["writeback"]["suggestions"] == []

    # Working disabled -> generator="free", byte-identical with or without session_ref
    off_no_ref = rt_off.memory_context(v=2, phase="closing", app="claude-code", now=now)
    off_with_ref = rt_off.memory_context(
        v=2, phase="closing", session_ref="wg-1", app="claude-code", now=now
    )
    assert off_no_ref["writeback"]["generator"] == "free"
    assert off_with_ref["writeback"]["generator"] == "free"

    # Working enabled WITHOUT session_ref -> generator="free", byte-identical to closed state
    on_no_ref = rt_on.memory_context(v=2, phase="closing", app="claude-code", now=now)
    assert on_no_ref["writeback"]["generator"] == "free"
    assert _json_bytes(on_no_ref) == _json_bytes(off_no_ref)

    # Working store unavailable during closing -> degrades cleanly without path leakage
    working_db.parent.mkdir(parents=True, exist_ok=True)
    working_db.write_bytes(b"corrupt")
    degraded_resp = rt_on.memory_context(
        v=2, phase="closing", session_ref="wg-1", app="claude-code", now=now
    )
    assert degraded_resp["writeback"]["generator"] == "working"
    assert degraded_resp["writeback"]["suggestions"] == []
    assert str(tmp_path) not in json.dumps(degraded_resp, ensure_ascii=False)


def _rpc(gateway: Gateway, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    gateway.respond = replies.append  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gateway.handle(msg)
    assert len(replies) == 1
    return replies[0]


def _call_tool(gateway: Gateway, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    reply = _rpc(gateway, "tools/call", {"name": name, "arguments": arguments})
    assert "result" in reply, reply
    res = reply["result"]
    text = res["content"][0]["text"]
    if res.get("isError"):
        return True, text
    return False, json.loads(text)


def test_closing_explicit_null_session_ref_matches_omitted_runtime_and_mcp(
    tmp_path: Path,
) -> None:
    """Round-15 contract: closing with explicit session_ref=None matches omitting it.

    Meanwhile, slots=['working'] with session_ref=None must still fail with
    invalid_argument:session_ref:required across both Runtime and MCP.
    """
    vault, working_db = _write_vault(tmp_path, extended=True, working=True)
    store = SqliteWorkingGraphStore(working_db, vault_root=vault)
    store.update(
        app="claude-code",
        session_ref="wg-other",
        ops=[
            {
                "op": "add",
                "id": "f1",
                "type": "finding",
                "text": "Unrelated session finding must not leak into session_ref=None closing",
            }
        ],
    )

    rt = _make_runtime(vault)
    now = _fixed_now()

    omitted = rt.memory_context(v=2, phase="closing", app="claude-code", now=now)
    explicit_null = rt.memory_context(
        v=2, phase="closing", session_ref=None, app="claude-code", now=now
    )
    assert explicit_null["writeback"]["generator"] == "free"
    assert _json_bytes(explicit_null) == _json_bytes(omitted)

    gw = _make_gateway(vault, app="claude-code")
    err_omitted, mcp_omitted = _call_tool(gw, "memory_context", {"v": 2, "phase": "closing"})
    err_null, mcp_null = _call_tool(
        gw, "memory_context", {"v": 2, "phase": "closing", "session_ref": None}
    )
    assert not err_omitted, mcp_omitted
    assert not err_null, mcp_null
    assert mcp_null["v"] == 2
    assert mcp_null["phase"] == "closing"
    assert mcp_null["writeback"]["generator"] == "free"
    assert set(mcp_null.keys()) == set(mcp_omitted.keys())
    assert _json_bytes(mcp_null["writeback"]) == _json_bytes(mcp_omitted["writeback"])

    # Contrast: working slot with explicit null session_ref still fails required check.
    with pytest.raises(ValueError, match=r"^invalid_argument:session_ref:required$"):
        rt.memory_context(
            v=2,
            slots=["working"],
            session_ref=None,
            app="claude-code",
            now=now,
        )

    err_working_null, working_null_msg = _call_tool(
        gw, "memory_context", {"v": 2, "slots": ["working"], "session_ref": None}
    )
    assert err_working_null
    assert "invalid_argument:session_ref:required" in str(working_null_msg)


@pytest.mark.xfail(strict=True, reason="add-remember-router not merged yet")
def test_closing_suggestion_accepted_by_remember_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass a working closing suggestion through the real remember tool."""
    monkeypatch.setenv("MEMFW_REMEMBER_ROUTER", "shadow")
    vault, working_db = _write_vault(tmp_path, extended=True, working=True)
    store = SqliteWorkingGraphStore(working_db, vault_root=vault)
    store.update(
        app="claude-code",
        session_ref="wg-1",
        ops=[
            {
                "op": "add",
                "id": "f1",
                "type": "finding",
                "text": "Keepalive timeout matches proxy idle limit",
                "source": ["file:src/example.py#L3"],
            }
        ],
    )
    gateway = _make_gateway(vault)
    is_error, closing = _call_tool(
        gateway, "memory_context", {"v": 2, "phase": "closing", "session_ref": "wg-1"}
    )
    assert not is_error, closing
    assert closing["writeback"]["generator"] == "working"
    suggestion = closing["writeback"]["suggestions"][0]
    assert suggestion["evidence"] == ["file:src/example.py#L3", "wg:wg-1/f1"]

    is_error, result = _call_tool(
        gateway, "remember", {key: suggestion[key] for key in ("text", "kind", "evidence")}
    )
    assert not is_error, result
    assert result["authority"] is False
    assert (vault / result["staged_candidate"]).is_file()
