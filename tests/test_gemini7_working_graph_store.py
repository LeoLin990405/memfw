"""Unit tests (TDD) for D2/D3: working graph refs, store security, retention, and ops.

All data is synthetic (synthetic app names, session_refs, texts, temp homes).
"""

from __future__ import annotations

import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.ports.refs import (
    CITATION_REF_KINDS,
    evidence_ref_kind,
    is_valid_evidence_ref,
    parse_conversation_turn_ref,
    parse_experience_ref,
    parse_file_ref,
    parse_working_graph_ref,
)
from memfw.ports.working import (
    WorkingRequestError,
    WorkingStoreError,
    order_nodes_for_context,
)
from memfw.working.store import SqliteWorkingGraphStore, working_store_path

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _make_store(
    tmp_path: Path,
    *,
    max_age_days: int = 30,
    max_rows: int = 50_000,
    clock: Any = None,
    before_connect_hook: Any = None,
    before_commit_hook: Any = None,
) -> tuple[Path, Path, SqliteWorkingGraphStore]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    db_path = working_store_path(vault, home=home)
    store = SqliteWorkingGraphStore(
        db_path,
        vault_root=vault,
        home=home,
        max_age_days=max_age_days,
        max_rows=max_rows,
        clock=clock or (lambda: NOW),
        before_connect_hook=before_connect_hook,
        before_commit_hook=before_commit_hook,
    )
    return home, vault, store


# --- REF-TABLE (memfw.ports.refs) --------------------------------------------


def test_citation_ref_kinds_unchanged() -> None:
    assert set(CITATION_REF_KINDS) == {"memory", "note_segment", "attachment_segment", "wiki_page"}


def test_parse_conversation_turn_ref_and_wg_ref() -> None:
    assert parse_conversation_turn_ref("conversation:appx/sess-9#t7") == ("appx", "sess-9", 7)
    assert parse_conversation_turn_ref("conversation:appx/sess-9#t0") == ("appx", "sess-9", 0)
    assert parse_conversation_turn_ref("conversation:appx/sess-9") == ("appx", "sess-9", None)
    assert parse_conversation_turn_ref("conversation:appx/sess-9#t07") is None
    assert parse_conversation_turn_ref("conversation:appx/sess-9#7") is None
    assert parse_conversation_turn_ref("conversation:appx/sess-9#t-1") is None
    assert parse_conversation_turn_ref("conversation:APPX/sess-9#t1") is None
    assert parse_conversation_turn_ref("conversation:appx/a..b#t1") is None

    assert parse_working_graph_ref("wg:wg-1/n1") == ("wg-1", "n1")
    assert parse_working_graph_ref("wg:s1:a@b/node_1.2-x") == ("s1:a@b", "node_1.2-x")
    assert parse_working_graph_ref("wg:-bad/n1") is None
    assert parse_working_graph_ref("wg:s1/-bad") is None
    assert parse_working_graph_ref("wg:s1/a/b") is None
    assert parse_working_graph_ref("wg:s1/") is None


@pytest.mark.parametrize(
    ("ref", "expected_kind"),
    [
        ("mem:mem-0001", "memory"),
        ("mem:mem-0001@v2", "memory"),
        ("kh:Synthetic/Notes.md#Intro", "note_segment"),
        ("kh:Synthetic/Notes.md", "note_segment"),
        ("att:prx-01a1e931-1818-772b-8713-76e6bea4a716:3", "attachment_segment"),
        ("appx:sess-9@1024", "conversation_offset"),
        ("conv:appx:sess-9@1024", "conversation_object"),
        ("conv:appx:sess-9#turn7", "conversation_object"),
        ("conversation:appx/sess-9#t7", "conversation_turn"),
        ("conversation:appx/sess-9", "conversation_turn"),
        ("wg:wg-1/n1", "working_graph"),
        ("file:src/example.py#L10-20", "file"),
        ("exp:exp-0001", "experience"),
    ],
)
def test_evidence_ref_valid(ref: str, expected_kind: str) -> None:
    assert evidence_ref_kind(ref) == expected_kind
    assert is_valid_evidence_ref(ref) is True


@pytest.mark.parametrize(
    "bad",
    [
        "",
        " ",
        None,
        5,
        "notes.md",
        "file:/abs/path.py",
        "file:~/x.py",
        "file:../x.py",
        "mem:",
        "mem:wiki-0123456789abcdef",
        "mem:mem-1 with space",
        "kh:Notes.md#has space",
        "wiki:wiki-0123456789abcdef",
        "wiki:wiki-0123456789abcdef#facts",
        "mem:" + "a" * 510,
        "mem:abc\x00def",
        "mem:abc\ndef",
    ],
)
def test_evidence_ref_invalid(bad: Any) -> None:
    assert is_valid_evidence_ref(bad) is False


def test_wg_ref_rejected_as_node_source() -> None:
    assert is_valid_evidence_ref("wg:wg-1/n1", allow_working_graph=True) is True
    assert is_valid_evidence_ref("wg:wg-1/n1", allow_working_graph=False) is False


def test_parse_file_and_experience_refs_and_store_source(tmp_path: Path) -> None:
    assert parse_file_ref("file:src/example.py") == ("src/example.py", None, None)
    assert parse_file_ref("file:src/example.py#L10") == ("src/example.py", 10, None)
    assert parse_file_ref("file:src/example.py#L10-20") == ("src/example.py", 10, 20)
    for bad_file in (
        "file:",
        "file:/abs/path.py",
        "file:~/x.py",
        "file:../x.py",
        "file:a//b.py",
        "file:a/./b.py",
        "file:a b.py",
        "file:a\\b.py",
        "file:src/example.py#L0",
        "file:src/example.py#L20-10",
        "file:src/example.py#bad",
        "notfile:src/example.py",
    ):
        assert parse_file_ref(bad_file) is None
        assert is_valid_evidence_ref(bad_file) is False

    assert parse_experience_ref("exp:exp-0001") == "exp-0001"
    for bad_exp in ("exp:", "exp:-bad", "exp:a/b", "exp:a b", "mem:exp-0001"):
        assert parse_experience_ref(bad_exp) is None
        if bad_exp.startswith("exp:"):
            assert is_valid_evidence_ref(bad_exp) is False

    _home, _vault, store = _make_store(tmp_path)
    out = store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "f1",
                "type": "fact",
                "text": "Grounded in file and experience",
                "source": ["file:src/example.py#L10-20", "exp:exp-0001"],
            }
        ],
    )
    assert out == {"results": [{"index": 0, "ok": True}], "visible_nodes": 1}
    bad_out = store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {
                "op": "add",
                "id": "f2",
                "type": "fact",
                "text": "Self-reference still refused",
                "source": ["wg:s1/f1"],
            },
            {
                "op": "add",
                "id": "f3",
                "type": "fact",
                "text": "Wiki still refused",
                "source": ["wiki:wiki-0123456789abcdef"],
            },
        ],
    )
    assert bad_out["results"][0]["error"] == "invalid_source"
    assert bad_out["results"][1]["error"] == "invalid_source"
    assert bad_out["visible_nodes"] == 1


# --- D2: Store location, permissions, symlinks, pre-planted, TOCTOU ----------


def test_store_location_and_permissions_and_tightening(tmp_path: Path) -> None:
    home, vault, store = _make_store(tmp_path)
    working_dir = home / ".local" / "share" / "memfw" / "working"
    # Read on missing store creates nothing.
    res = store.read(app="appx", session_ref="s1")
    assert res == {"session_ref": "s1", "nodes": [], "visible_nodes": 0, "removed_nodes": 0}
    assert not working_dir.exists()

    # Pre-create working dir with 0755; write must tighten to 0700 and create 0600 file.
    working_dir.mkdir(parents=True, mode=0o755)
    os.chmod(working_dir, 0o755)
    out = store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "Synthetic goal"}],
    )
    assert out == {"results": [{"index": 0, "ok": True}], "visible_nodes": 1}
    assert store.path.parent == working_dir
    assert len(store.path.stem) == 24
    assert store.path.suffix == ".sqlite3"
    assert stat.S_IMODE(os.lstat(working_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(store.path).st_mode) == 0o600
    assert list(vault.iterdir()) == []


def test_store_refuses_symlink_file_and_leaks_no_path(tmp_path: Path) -> None:
    home, _vault, store = _make_store(tmp_path)
    target = tmp_path / "target.db"
    target.write_bytes(b"precious-target-bytes")
    store.path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, store.path)

    with pytest.raises(WorkingStoreError) as exc_info:
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "x"}],
        )
    msg = str(exc_info.value)
    assert "store_unavailable" in msg
    assert str(tmp_path) not in msg
    assert str(home) not in msg
    assert target.read_bytes() == b"precious-target-bytes"

    with pytest.raises(WorkingStoreError) as read_exc:
        store.read(app="appx", session_ref="s1")
    assert "store_unavailable" in str(read_exc.value)


def test_store_refuses_symlink_working_dir(tmp_path: Path) -> None:
    home, _vault, store = _make_store(tmp_path)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    parent = home / ".local" / "share" / "memfw"
    parent.mkdir(parents=True, exist_ok=True)
    os.symlink(decoy, parent / "working")

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "x"}],
        )
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    assert list(decoy.iterdir()) == []


@pytest.mark.parametrize("kind", ["text", "empty", "other_sqlite"])
def test_store_refuses_preplanted_files_without_modifying_them(tmp_path: Path, kind: str) -> None:
    _home, _vault, store = _make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "text":
        store.path.write_bytes(b"not a sqlite database\n")
    elif kind == "empty":
        store.path.write_bytes(b"")
    else:
        conn = sqlite3.connect(store.path)
        conn.execute("CREATE TABLE other (x INTEGER)")
        conn.commit()
        conn.close()
    before = store.path.read_bytes()

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "x"}],
        )
    assert store.path.read_bytes() == before
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    assert store.path.read_bytes() == before


def test_store_toctou_swap_to_symlink_detected(tmp_path: Path) -> None:
    home, vault, base_store = _make_store(tmp_path)
    base_store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "init"}],
    )
    target = tmp_path / "race-target.db"
    target.write_bytes(b"untouched-race-target")
    swapped = False

    def swap_to_symlink() -> None:
        nonlocal swapped
        if not swapped:
            swapped = True
            base_store.path.unlink()
            os.symlink(target, base_store.path)

    racy = SqliteWorkingGraphStore(
        base_store.path,
        vault_root=vault,
        home=home,
        clock=lambda: NOW,
        before_connect_hook=swap_to_symlink,
    )
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        racy.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g2", "type": "finding", "text": "race"}],
        )
    assert target.read_bytes() == b"untouched-race-target"


def test_store_commit_failure_rolls_back_all_ops(tmp_path: Path) -> None:
    def fail_commit(_conn: Any) -> None:
        raise sqlite3.OperationalError("simulated disk error")

    _home, _vault, store = _make_store(tmp_path, before_commit_hook=fail_commit)
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[
                {"op": "add", "id": "n1", "type": "goal", "text": "one"},
                {"op": "add", "id": "n2", "type": "finding", "text": "two"},
                {"op": "add", "id": "n3", "type": "dead_end", "text": "three"},
            ],
        )
    # Read with clean store confirms 0 ops persisted.
    clean = SqliteWorkingGraphStore(store.path, vault_root=store.vault_root, home=store.home)
    assert clean.read(app="appx", session_ref="s1")["nodes"] == []


def test_store_delete_recovery(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": f"n{i}", "type": "finding", "text": f"t{i}"} for i in range(5)],
    )
    assert store.read(app="appx", session_ref="s1")["visible_nodes"] == 5
    store.path.unlink()
    assert store.read(app="appx", session_ref="s1")["nodes"] == []
    out = store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "n1", "type": "goal", "text": "fresh"}],
    )
    assert out["visible_nodes"] == 1


# --- D2: Isolation and retention ---------------------------------------------


def test_session_and_app_isolation(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="wg-1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "appx goal"}],
    )
    # Different session_ref in same app sees nothing and can reuse id.
    assert store.read(app="appx", session_ref="wg-2")["nodes"] == []
    res = store.update(
        app="appx",
        session_ref="wg-2",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "wg2 goal"}],
    )
    assert res["results"] == [{"index": 0, "ok": True}]
    assert store.read(app="appx", session_ref="wg-1")["nodes"][0]["text"] == "appx goal"

    # Different app with SAME session_ref sees nothing and cannot remove appx's node.
    assert store.read(app="appy", session_ref="wg-1")["nodes"] == []
    rm = store.update(app="appy", session_ref="wg-1", ops=[{"op": "remove", "id": "g1"}])
    assert rm["results"] == [{"index": 0, "ok": False, "error": "not_found"}]
    assert len(store.read(app="appx", session_ref="wg-1")["nodes"]) == 1


def test_retention_age_and_read_does_not_prune(tmp_path: Path) -> None:
    current_time = [NOW - timedelta(days=31)]
    _home, _vault, store = _make_store(tmp_path, max_age_days=30, clock=lambda: current_time[0])
    store.update(
        app="appx",
        session_ref="old",
        ops=[{"op": "add", "id": "n1", "type": "finding", "text": "old"}],
    )
    current_time[0] = NOW - timedelta(days=29)
    store.update(
        app="appx",
        session_ref="mid",
        ops=[{"op": "add", "id": "n1", "type": "finding", "text": "mid"}],
    )
    # Reading at NOW does NOT prune old.
    current_time[0] = NOW
    assert len(store.read(app="appx", session_ref="old")["nodes"]) == 1
    # Updating a new session prunes old (31d) and keeps mid (29d).
    store.update(
        app="appx",
        session_ref="new",
        ops=[{"op": "add", "id": "n1", "type": "finding", "text": "new"}],
    )
    assert store.read(app="appx", session_ref="old")["nodes"] == []
    assert len(store.read(app="appx", session_ref="mid")["nodes"]) == 1
    assert len(store.read(app="appx", session_ref="new")["nodes"]) == 1


def test_retention_max_rows_evicts_oldest_sessions_whole(tmp_path: Path) -> None:
    current_time = [NOW]
    _home, _vault, store = _make_store(tmp_path, max_rows=1000, clock=lambda: current_time[0])
    for idx in range(1, 7):
        current_time[0] = NOW + timedelta(minutes=idx)
        for batch in range(4):
            ops = [
                {
                    "op": "add",
                    "id": f"n{batch * 50 + j}",
                    "type": "finding",
                    "text": f"s{idx}-{j}",
                }
                for j in range(50)
            ]
            store.update(app="appx", session_ref=f"s{idx}", ops=ops)
    # 6 * 200 = 1200 rows; on s6's last write, s1 was already evicted -> 1000 rows.
    # Now write s7 with 1 node -> s2 evicted (whole session), total <= 1000, s7 survives.
    current_time[0] = NOW + timedelta(minutes=10)
    store.update(
        app="appx",
        session_ref="s7",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "survives"}],
    )
    assert store.read(app="appx", session_ref="s1")["nodes"] == []
    assert store.read(app="appx", session_ref="s2")["nodes"] == []
    assert len(store.read(app="appx", session_ref="s7")["nodes"]) == 1
    conn = sqlite3.connect(store.path)
    total_rows = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    conn.close()
    assert total_rows <= 1000


# --- D3: Ops validation, types, limits, answer, edit, link, remove -----------


def test_ops_partial_failure_and_invalid_ops(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    res = store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {"op": "add", "id": "n1", "type": "goal", "text": "one"},
            {"op": "add", "id": "n1", "type": "finding", "text": "dup"},
            "x",
            {"op": "delete", "id": "n1"},
            {"id": "n1"},
            {"op": "add", "id": "n2", "type": "finding", "text": "two"},
        ],
    )
    assert res == {
        "results": [
            {"index": 0, "ok": True},
            {"index": 1, "ok": False, "error": "duplicate_id"},
            {"index": 2, "ok": False, "error": "invalid_op"},
            {"index": 3, "ok": False, "error": "invalid_op"},
            {"index": 4, "ok": False, "error": "invalid_op"},
            {"index": 5, "ok": True},
        ],
        "visible_nodes": 2,
    }
    nodes = store.read(app="appx", session_ref="s1")["nodes"]
    assert [n["id"] for n in nodes] == ["n1", "n2"]
    assert nodes[0]["type"] == "goal"


@pytest.mark.parametrize("bad_ops", [[], None, {}, "add", [{} for _ in range(51)]])
def test_ops_request_level_rejection(tmp_path: Path, bad_ops: Any) -> None:
    _home, _vault, store = _make_store(tmp_path)
    with pytest.raises(WorkingRequestError):
        store.update(app="appx", session_ref="s1", ops=bad_ops)
    assert not store.path.exists()


@pytest.mark.parametrize(
    "bad_ref",
    [None, "", "   ", "\t", 123, True, ["s1"], {"id": "s1"}, "s" + "a" * 200, "s 1", "-s1"],
)
def test_session_ref_rejection(tmp_path: Path, bad_ref: Any) -> None:
    _home, _vault, store = _make_store(tmp_path)
    with pytest.raises(WorkingRequestError, match="session_ref"):
        store.update(
            app="appx",
            session_ref=bad_ref,
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "x"}],
        )
    with pytest.raises(WorkingRequestError, match="session_ref"):
        store.read(app="appx", session_ref=bad_ref)
    assert not store.path.exists()


def test_session_ref_200_chars_accepted(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    ref200 = "s" + "a" * 199
    out = store.update(
        app="appx",
        session_ref=ref200,
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "ok"}],
    )
    assert out["visible_nodes"] == 1


def test_node_types_and_single_answer(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    core_ops = [
        {"op": "add", "id": f"c{i}", "type": t, "text": f"t-{t}"}
        for i, t in enumerate(["goal", "subgoal", "hypothesis", "finding", "dead_end", "answer"])
    ]
    core_ops.append({"op": "add", "id": "cu1", "type": "risk_note", "text": "custom"})
    res = store.update(app="appx", session_ref="s1", ops=core_ops)
    assert all(r["ok"] for r in res["results"])

    bad_types: list[Any] = ["Goal", "", "  ", None, 7, "dead end", "x-y", "a" * 33]
    bad_ops: list[dict[str, Any]] = [
        {"op": "add", "id": f"b{i}", "type": bt, "text": "x"} for i, bt in enumerate(bad_types)
    ]
    bad_ops.append({"op": "add", "id": "bmissing", "text": "x"})
    bad_res = store.update(app="appx", session_ref="s1", ops=bad_ops)
    assert [r["error"] for r in bad_res["results"]] == ["invalid_type"] * len(bad_ops)

    # Second answer fails on add and edit; allowed after remove.
    r2 = store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {"op": "add", "id": "a2", "type": "answer", "text": "dup answer"},
            {"op": "edit", "id": "c3", "type": "answer"},
            {"op": "remove", "id": "c5"},
            {"op": "add", "id": "a2", "type": "answer", "text": "new answer"},
        ],
    )
    assert r2["results"] == [
        {"index": 0, "ok": False, "error": "answer_exists"},
        {"index": 1, "ok": False, "error": "answer_exists"},
        {"index": 2, "ok": True},
        {"index": 3, "ok": True},
    ]


def test_limits_nodes_text_sources_parents(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    # 200 nodes ok, 201 node_limit, remove 1 -> add ok.
    for batch in range(4):
        ops = [
            {"op": "add", "id": f"n{batch * 50 + j}", "type": "finding", "text": f"t{j}"}
            for j in range(50)
        ]
        res = store.update(app="appx", session_ref="lim", ops=ops)
        assert all(r["ok"] for r in res["results"])
    r201 = store.update(
        app="appx",
        session_ref="lim",
        ops=[
            {"op": "add", "id": "n200", "type": "finding", "text": "too many"},
            {"op": "remove", "id": "n0"},
            {"op": "add", "id": "n200", "type": "finding", "text": "fits now"},
        ],
    )
    assert r201["results"] == [
        {"index": 0, "ok": False, "error": "node_limit"},
        {"index": 1, "ok": True},
        {"index": 2, "ok": True},
    ]

    # 500 vs 501 CJK chars on add and edit; 5 vs 6 sources; 20 vs 21 parents.
    refs5 = [f"mem:mem-000{i}" for i in range(1, 6)]
    refs6 = [f"mem:mem-000{i}" for i in range(1, 7)]
    r_text = store.update(
        app="appx",
        session_ref="lim2",
        ops=[
            {"op": "add", "id": "c500", "type": "finding", "text": "汉" * 500, "source": refs5},
            {"op": "add", "id": "c501", "type": "finding", "text": "汉" * 501},
            {"op": "edit", "id": "c500", "text": "汉" * 501},
            {"op": "add", "id": "s6", "type": "finding", "text": "x", "source": refs6},
            {"op": "edit", "id": "c500", "source": refs6},
        ],
    )
    assert r_text["results"] == [
        {"index": 0, "ok": True},
        {"index": 1, "ok": False, "error": "text_too_long"},
        {"index": 2, "ok": False, "error": "text_too_long"},
        {"index": 3, "ok": False, "error": "too_many_sources"},
        {"index": 4, "ok": False, "error": "too_many_sources"},
    ]

    # 20 vs 21 parents
    p_ops: list[dict[str, Any]] = [
        {"op": "add", "id": f"p{i}", "type": "subgoal", "text": f"p{i}"} for i in range(21)
    ]
    p_ops.append(
        {
            "op": "add",
            "id": "child20",
            "type": "finding",
            "text": "ok",
            "parents": [f"p{i}" for i in range(20)],
        }
    )
    p_ops.append(
        {
            "op": "add",
            "id": "child21",
            "type": "finding",
            "text": "bad",
            "parents": [f"p{i}" for i in range(21)],
        }
    )
    p_ops.append({"op": "link", "id": "child20", "parents": ["p20"]})
    r_p = store.update(app="appx", session_ref="lim3", ops=p_ops)
    assert all(r["ok"] for r in r_p["results"][:22])
    assert r_p["results"][22] == {"index": 22, "ok": False, "error": "too_many_parents"}
    assert r_p["results"][23] == {"index": 23, "ok": False, "error": "too_many_parents"}


def test_edit_link_cycles_and_remove(tmp_path: Path) -> None:
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="dag",
        ops=[
            {"op": "add", "id": "s1", "type": "subgoal", "text": "sub 1"},
            {"op": "add", "id": "s2", "type": "subgoal", "text": "sub 2"},
            {"op": "add", "id": "f1", "type": "finding", "text": "init", "parents": ["s1"]},
            {"op": "add", "id": "d1", "type": "dead_end", "text": "dead end text"},
        ],
    )
    before = {n["id"]: n for n in store.read(app="appx", session_ref="dag")["nodes"]}
    res = store.update(
        app="appx",
        session_ref="dag",
        ops=[
            {"op": "edit", "id": "f1", "text": "updated", "status": "done"},
            {"op": "link", "id": "f1", "parents": ["s2", "s1"]},
            {"op": "link", "id": "s1", "parents": ["f1"]},
            {"op": "link", "id": "s1", "parents": ["s1"]},
            {"op": "remove", "id": "d1"},
            {"op": "remove", "id": "d1"},
            {"op": "edit", "id": "d1", "text": "nope"},
            {"op": "link", "id": "d1", "parents": ["s1"]},
            {"op": "add", "id": "d1", "type": "finding", "text": "reuse removed id"},
            {
                "op": "add",
                "id": "f2",
                "type": "finding",
                "text": "parent removed",
                "parents": ["d1"],
            },
        ],
    )
    assert res["results"] == [
        {"index": 0, "ok": True},
        {"index": 1, "ok": True},
        {"index": 2, "ok": False, "error": "cycle"},
        {"index": 3, "ok": False, "error": "cycle"},
        {"index": 4, "ok": True},
        {"index": 5, "ok": False, "error": "removed"},
        {"index": 6, "ok": False, "error": "removed"},
        {"index": 7, "ok": False, "error": "removed"},
        {"index": 8, "ok": False, "error": "duplicate_id"},
        {"index": 9, "ok": False, "error": "removed"},
    ]
    vis = store.read(app="appx", session_ref="dag")
    assert vis["visible_nodes"] == 3 and vis["removed_nodes"] == 1
    f1 = next(n for n in vis["nodes"] if n["id"] == "f1")
    assert f1["text"] == "updated"
    assert f1["status"] == "done"
    assert f1["parents"] == ["s1", "s2"]
    assert f1["created_at"] == before["f1"]["created_at"]
    assert f1["updated_at"] > before["f1"]["updated_at"]
    assert "removed" not in f1

    all_nodes = store.read(app="appx", session_ref="dag", include_removed=True)
    assert len(all_nodes["nodes"]) == 4
    d1 = next(n for n in all_nodes["nodes"] if n["id"] == "d1")
    assert d1["removed"] is True
    assert d1["text"] == "dead end text"


def test_order_nodes_for_context_priority() -> None:
    nodes = [
        {
            "id": "h1",
            "type": "hypothesis",
            "status": "open",
            "updated_at": "2026-12-02T10:00:01+00:00",
        },
        {
            "id": "f1",
            "type": "finding",
            "status": "open",
            "updated_at": "2026-12-02T10:00:02+00:00",
        },
        {
            "id": "s1",
            "type": "subgoal",
            "status": "open",
            "updated_at": "2026-12-02T10:00:03+00:00",
        },
        {
            "id": "s2",
            "type": "subgoal",
            "status": "done",
            "updated_at": "2026-12-02T10:00:04+00:00",
        },
        {
            "id": "d1",
            "type": "dead_end",
            "status": "open",
            "updated_at": "2026-12-02T10:00:05+00:00",
        },
        {"id": "a1", "type": "answer", "status": "open", "updated_at": "2026-12-02T10:00:06+00:00"},
        {"id": "g1", "type": "goal", "status": "open", "updated_at": "2026-12-02T10:00:07+00:00"},
        {
            "id": "c1",
            "type": "risk_note",
            "status": "open",
            "updated_at": "2026-12-02T10:00:08+00:00",
        },
    ]
    ordered = order_nodes_for_context(nodes)
    assert [n["id"] for n in ordered] == ["g1", "a1", "s1", "d1", "f1", "c1", "s2", "h1"]


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_store_rejects_sidecar_symlinks(tmp_path: Path, suffix: str) -> None:
    """CRITICAL #2: pre-planted SQLite sidecar symlink is rejected before connect."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    victim = tmp_path / f"victim{suffix}.txt"
    victim.write_text("do-not-clobber", encoding="utf-8")
    sidecar = store.path.parent / f"{store.path.name}{suffix}"
    os.symlink(victim, sidecar)

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")

    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f1", "type": "finding", "text": "nope"}],
        )
    assert victim.read_text(encoding="utf-8") == "do-not-clobber"


def test_store_rejects_parent_dir_swap_toctou(tmp_path: Path) -> None:
    """CRITICAL #2: swapping parent working/ dir to symlink before connect is rejected."""
    _home, _vault, seed_store = _make_store(tmp_path)
    seed_store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    working_dir = seed_store.path.parent
    backup_dir = working_dir.parent / "working.real"
    evil_dir = tmp_path / "evil_dir"
    evil_dir.mkdir()
    swapped = False

    def swap_parent() -> None:
        nonlocal swapped
        if not swapped:
            swapped = True
            working_dir.rename(backup_dir)
            os.symlink(evil_dir, working_dir)

    _home2, _vault2, store = _make_store(tmp_path, before_connect_hook=swap_parent)
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    assert list(evil_dir.iterdir()) == []

    # Restore and test update path too.
    working_dir.unlink()
    backup_dir.rename(working_dir)
    swapped = False
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f1", "type": "finding", "text": "nope"}],
        )
    assert list(evil_dir.iterdir()) == []


def test_store_rejects_dangling_symlink_swap_on_update(tmp_path: Path) -> None:
    """CRITICAL #2: swapping DB to dangling symlink right before RW connect never creates target."""
    _home, _vault, seed_store = _make_store(tmp_path)
    seed_store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )
    victim = tmp_path / "should_never_exist.db"
    calls = 0

    def swap_on_rw() -> None:
        nonlocal calls
        calls += 1
        # Call 1 is _verify_meta_kind_ro; call 2 is right before RW connect in _execute_update_tx.
        if calls == 2:
            seed_store.path.unlink()
            os.symlink(victim, seed_store.path)

    _home2, _vault2, store = _make_store(tmp_path, before_connect_hook=swap_on_rw)
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f1", "type": "finding", "text": "nope"}],
        )
    assert not victim.exists()


def test_store_rejects_vault_inside_symlinked_home(tmp_path: Path) -> None:
    """CRITICAL #3: _assert_outside_vault catches symlinked HOME / vault alias."""
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    link_home = tmp_path / "link_home"
    os.symlink(real_home, link_home)

    # Vault is the real_home directory; store uses link_home so logical paths differ
    # while resolved parent sits inside the vault!
    # 0.8.2 integration: 0.8.1 refuses the location while resolving the path,
    # so the refusal can come from the path itself or from the first update.
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store = SqliteWorkingGraphStore(
            working_store_path(real_home, home=link_home),
            vault_root=real_home,
            home=link_home,
        )
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "g1", "type": "goal", "text": "must fail"}],
        )
    assert not (real_home / ".local").exists()


def test_store_rejects_corrupted_json_and_wrong_schema_version(tmp_path: Path) -> None:
    """MEDIUM #4 & LOW #1: corrupted non-list JSON and wrong schema_version -> store_unavailable."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    # Corrupt parents_json to non-list JSON ("null").
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE nodes SET parents_json = 'null' WHERE id = 'g1'")
        conn.commit()
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f1", "type": "finding", "text": "more"}],
        )

    # Restore parents_json, corrupt schema_version.
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE nodes SET parents_json = '[]' WHERE id = 'g1'")
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
        conn.commit()
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.read_for_context(app="appx", session_ref="s1")
    with pytest.raises(WorkingStoreError, match="store_unavailable"):
        store.update(
            app="appx",
            session_ref="s1",
            ops=[{"op": "add", "id": "f1", "type": "finding", "text": "more"}],
        )


def test_op_link_rejects_more_than_max_parents_even_with_duplicates(tmp_path: Path) -> None:
    """MEDIUM #5: link rejects len(parents) > MAX_PARENTS before iterating duplicates."""
    _home, _vault, store = _make_store(tmp_path)
    store.update(
        app="appx",
        session_ref="s1",
        ops=[
            {"op": "add", "id": "g1", "type": "goal", "text": "root"},
            {"op": "add", "id": "f1", "type": "finding", "text": "child"},
        ],
    )
    res = store.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "link", "id": "f1", "parents": ["g1"] * 25}],
    )
    assert res["results"] == [{"index": 0, "ok": False, "error": "too_many_parents"}]


def test_failed_only_update_does_not_refresh_session_ttl(tmp_path: Path) -> None:
    """LOW #2: an update where every op fails does not extend the session TTL."""
    current = [NOW]
    _home, _vault, store = _make_store(tmp_path, max_age_days=30, clock=lambda: current[0])
    store.update(
        app="appx",
        session_ref="old-sess",
        ops=[{"op": "add", "id": "g1", "type": "goal", "text": "seed"}],
    )

    # At day 20, perform a failed-only update against old-sess.
    current[0] = NOW + timedelta(days=20)
    res = store.update(
        app="appx",
        session_ref="old-sess",
        ops=[{"op": "edit", "id": "missing", "status": "done"}],
    )
    assert res["results"] == [{"index": 0, "ok": False, "error": "not_found"}]

    # At day 31, write to another session; old-sess should be pruned (age 31 > 30, not 11).
    current[0] = NOW + timedelta(days=31)
    store.update(
        app="appx",
        session_ref="fresh-sess",
        ops=[{"op": "add", "id": "g2", "type": "goal", "text": "fresh"}],
    )
    old_read = store.read(app="appx", session_ref="old-sess")
    assert old_read["nodes"] == []
