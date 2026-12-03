"""D10: ``memfw --now`` controls working-graph store timestamps, retention, and eviction."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.repository import Repository
from memfw.runtime import build_runtime
from memfw.working.store import working_store_path

runner = CliRunner()


def _init_vault(tmp_path: Path, *, working_cfg: dict[str, Any] | None = None) -> Repository:
    vault_root = tmp_path / "vault"
    repo = Repository(vault_root)
    repo.init()
    cfg = yaml.safe_load((vault_root / "vault.yaml").read_text(encoding="utf-8")) or {}
    cfg.setdefault("runtime", {})["working"] = {"enabled": True, **(working_cfg or {})}
    (vault_root / "vault.yaml").write_text(
        yaml.safe_dump(cfg, sort_keys=False),
        encoding="utf-8",
    )
    return repo


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_WORKING_GRAPH", raising=False)
    return home


def _cli_update(
    root: Path,
    session_ref: str,
    ops: list[dict[str, Any]],
    *,
    now: str | None = None,
) -> dict[str, Any]:
    args: list[str] = []
    if now is not None:
        args.extend(["--now", now])
    args.extend(
        [
            "working",
            "update",
            "--root",
            str(root),
            "--session-ref",
            session_ref,
            "--ops",
            "-",
        ]
    )
    res = runner.invoke(cli_app, args, input=json.dumps(ops))
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert all(item["ok"] for item in payload["results"]), payload
    return payload


def _cli_read(
    root: Path,
    session_ref: str,
    *,
    now: str | None = None,
    include_removed: bool = False,
) -> dict[str, Any]:
    args: list[str] = []
    if now is not None:
        args.extend(["--now", now])
    args.extend(
        [
            "working",
            "read",
            "--root",
            str(root),
            "--session-ref",
            session_ref,
        ]
    )
    if include_removed:
        args.append("--include-removed")
    res = runner.invoke(cli_app, args)
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_build_runtime_accepts_working_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``build_runtime(..., working_clock=...)`` wires an explicit clock into working_store."""
    _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path)
    fixed = datetime(2025, 1, 15, 8, 30, 0, tzinfo=UTC)

    rt = build_runtime(repo.root, working_clock=lambda: fixed)
    store = rt.working_store(repo)
    store.update(
        app="operator",
        session_ref="s-clock",
        ops=[{"op": "add", "id": "f1", "type": "finding", "text": "seeded"}],
    )
    out = store.read(app="operator", session_ref="s-clock")
    assert len(out["nodes"]) == 1
    assert out["nodes"][0]["created_at"] == "2025-01-15T08:30:00.000000+00:00"
    assert out["nodes"][0]["updated_at"] == "2025-01-15T08:30:00.000000+00:00"


def test_cli_now_controls_node_and_session_timestamps_for_all_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--now`` stamps add/edit/link/remove node timestamps and session last_written_*."""
    home = _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path)

    t1 = "2025-03-01T10:00:00Z"
    t1_fmt = "2025-03-01T10:00:00.000000+00:00"
    t2 = "2025-03-01T14:30:00+02:00"  # normalizes to 2025-03-01T12:30:00Z
    t2_fmt = "2025-03-01T12:30:00.000000+00:00"
    t3 = "2025-03-02T09:00:00Z"
    t3_fmt = "2025-03-02T09:00:00.000000+00:00"
    t4 = "2025-03-03T15:00:00Z"
    t4_fmt = "2025-03-03T15:00:00.000000+00:00"

    # add
    _cli_update(
        repo.root,
        "s-ts",
        [
            {"op": "add", "id": "f1", "type": "finding", "text": "v1"},
            {"op": "add", "id": "f2", "type": "finding", "text": "v2"},
        ],
        now=t1,
    )
    nodes = {n["id"]: n for n in _cli_read(repo.root, "s-ts")["nodes"]}
    assert nodes["f1"]["created_at"] == t1_fmt
    assert nodes["f1"]["updated_at"] == t1_fmt

    # edit with non-UTC offset
    _cli_update(
        repo.root,
        "s-ts",
        [{"op": "edit", "id": "f1", "text": "v1-edited"}],
        now=t2,
    )
    nodes = {n["id"]: n for n in _cli_read(repo.root, "s-ts")["nodes"]}
    assert nodes["f1"]["created_at"] == t1_fmt
    assert nodes["f1"]["updated_at"] == t2_fmt
    assert nodes["f2"]["updated_at"] == t1_fmt

    # link
    _cli_update(
        repo.root,
        "s-ts",
        [{"op": "link", "id": "f1", "parents": ["f2"]}],
        now=t3,
    )
    nodes = {n["id"]: n for n in _cli_read(repo.root, "s-ts")["nodes"]}
    assert nodes["f1"]["created_at"] == t1_fmt
    assert nodes["f1"]["updated_at"] == t3_fmt

    # remove
    _cli_update(
        repo.root,
        "s-ts",
        [{"op": "remove", "id": "f2"}],
        now=t4,
    )
    all_nodes = {
        n["id"]: n for n in _cli_read(repo.root, "s-ts", include_removed=True)["nodes"]
    }
    assert all_nodes["f2"]["created_at"] == t1_fmt
    assert all_nodes["f2"]["updated_at"] == t4_fmt

    # sessions.last_written_at / last_written_epoch match --now
    db_path = working_store_path(repo.root, home=home)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT last_written_at, last_written_epoch FROM sessions WHERE session_ref = ?",
            ("s-ts",),
        ).fetchone()
    assert row is not None
    assert row[0] == t4_fmt
    assert row[1] == pytest.approx(datetime(2025, 3, 3, 15, 0, 0, tzinfo=UTC).timestamp())


def test_cli_now_does_not_leak_when_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier ``--now`` invocation must not leak into a subsequent invocation without ``--now``."""
    _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path)

    _cli_update(
        repo.root,
        "s-past",
        [{"op": "add", "id": "f1", "type": "finding", "text": "old"}],
        now="2020-01-01T00:00:00Z",
    )

    before = datetime.now(UTC) - timedelta(seconds=5)
    _cli_update(
        repo.root,
        "s-wall",
        [{"op": "add", "id": "f1", "type": "finding", "text": "now"}],
    )
    after = datetime.now(UTC) + timedelta(seconds=5)

    nodes = _cli_read(repo.root, "s-wall")["nodes"]
    assert len(nodes) == 1
    written = datetime.fromisoformat(nodes[0]["created_at"].replace("Z", "+00:00"))
    assert before <= written <= after


def test_cli_now_drives_eviction_order_by_logical_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row-limit eviction orders sessions by ``--now`` timestamp, not wall-clock call order."""
    _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path, working_cfg={"max_rows": 1000})

    def _fill(session_ref: str, ts: str) -> None:
        for batch in range(4):
            ops = [
                {
                    "op": "add",
                    "id": f"n{batch * 50 + idx}",
                    "type": "finding",
                    "text": f"item {batch * 50 + idx}",
                }
                for idx in range(50)
            ]
            _cli_update(repo.root, session_ref, ops, now=ts)

    # Write s-newer FIRST in wall-clock time, but with a NEWER --now timestamp than s-older.
    _fill("s-newer", "2026-06-10T12:00:00Z")
    _fill("s-mid1", "2026-06-05T12:00:00Z")
    _fill("s-mid2", "2026-06-06T12:00:00Z")
    _fill("s-mid3", "2026-06-07T12:00:00Z")
    _fill("s-older", "2026-06-01T12:00:00Z")  # written LAST, but logically OLDEST

    # Trigger row-limit eviction (1000 + 1 > 1000): must evict s-older, NOT s-newer.
    _cli_update(
        repo.root,
        "s-trigger",
        [{"op": "add", "id": "t1", "type": "finding", "text": "trigger"}],
        now="2026-06-11T12:00:00Z",
    )

    assert _cli_read(repo.root, "s-older")["nodes"] == []
    assert len(_cli_read(repo.root, "s-newer")["nodes"]) == 200
    assert len(_cli_read(repo.root, "s-trigger")["nodes"]) == 1


def test_cli_now_respects_custom_max_age_days_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention cutoff ``now - max_age_days`` uses ``--now`` at exact second granularity."""
    _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path, working_cfg={"max_age_days": 7})

    base = datetime(2026, 5, 15, 12, 0, 0, tzinfo=UTC)
    expired_ts = (base - timedelta(days=7, seconds=1)).isoformat()
    boundary_ts = (base - timedelta(days=7)).isoformat()

    _cli_update(
        repo.root,
        "s-expired",
        [{"op": "add", "id": "f1", "type": "finding", "text": "one second too old"}],
        now=expired_ts,
    )
    _cli_update(
        repo.root,
        "s-boundary",
        [{"op": "add", "id": "f1", "type": "finding", "text": "exactly at cutoff"}],
        now=boundary_ts,
    )
    _cli_update(
        repo.root,
        "s-current",
        [{"op": "add", "id": "f1", "type": "finding", "text": "current write"}],
        now=base.isoformat(),
    )

    assert _cli_read(repo.root, "s-expired", now=base.isoformat())["nodes"] == []
    assert len(_cli_read(repo.root, "s-boundary", now=base.isoformat())["nodes"]) == 1
    assert len(_cli_read(repo.root, "s-current", now=base.isoformat())["nodes"]) == 1


def test_spec_scenario_retention_30_days_via_cli_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario 「30 天」 using ``memfw --now`` as the clock."""
    home = _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path)

    base = datetime(2026, 7, 15, 12, 0, 0, tzinfo=UTC)
    t_old = (base - timedelta(days=31)).isoformat()
    t_mid = (base - timedelta(days=29)).isoformat()
    t_now = base.isoformat()

    _cli_update(
        repo.root,
        "old",
        [{"op": "add", "id": "n-old", "type": "finding", "text": "older than 30 days"}],
        now=t_old,
    )
    _cli_update(
        repo.root,
        "mid",
        [{"op": "add", "id": "n-mid", "type": "finding", "text": "within 30 days"}],
        now=t_mid,
    )
    _cli_update(
        repo.root,
        "new",
        [{"op": "add", "id": "n-new", "type": "finding", "text": "triggers prune"}],
        now=t_now,
    )

    assert _cli_read(repo.root, "old", now=t_now)["nodes"] == []
    mid_nodes = _cli_read(repo.root, "mid", now=t_now)["nodes"]
    assert len(mid_nodes) == 1
    assert mid_nodes[0]["id"] == "n-mid"
    assert mid_nodes[0]["text"] == "within 30 days"
    new_nodes = _cli_read(repo.root, "new", now=t_now)["nodes"]
    assert len(new_nodes) == 1
    assert new_nodes[0]["id"] == "n-new"

    db_path = working_store_path(repo.root, home=home)
    with sqlite3.connect(db_path) as conn:
        old_nodes_cnt = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE session_ref = ?", ("old",)
        ).fetchone()[0]
        old_sess_cnt = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE session_ref = ?", ("old",)
        ).fetchone()[0]
    assert old_nodes_cnt == 0
    assert old_sess_cnt == 0


def test_spec_scenario_read_does_not_prune_via_cli_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario 「读不清理」 using ``memfw --now`` as the clock."""
    home = _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path)

    base = datetime(2026, 7, 15, 12, 0, 0, tzinfo=UTC)
    t_old = (base - timedelta(days=31)).isoformat()
    t_now = base.isoformat()

    _cli_update(
        repo.root,
        "old",
        [{"op": "add", "id": "n-old", "type": "finding", "text": "expired but unread"}],
        now=t_old,
    )

    out = _cli_read(repo.root, "old", now=t_now)
    assert len(out["nodes"]) == 1
    assert out["nodes"][0]["id"] == "n-old"
    assert out["nodes"][0]["text"] == "expired but unread"

    db_path = working_store_path(repo.root, home=home)
    with sqlite3.connect(db_path) as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE session_ref = ?", ("old",)
        ).fetchone()[0]
    assert cnt == 1


def test_spec_scenario_max_rows_limit_via_cli_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario 「总行数上限」 using ``memfw --now`` with strictly increasing times."""
    home = _setup_env(tmp_path, monkeypatch)
    repo = _init_vault(tmp_path, working_cfg={"max_rows": 1000})

    base = datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC)

    for s_idx in range(1, 7):
        session_ref = f"s{s_idx}"
        ts = (base + timedelta(hours=s_idx)).isoformat()
        for batch in range(4):
            ops = [
                {
                    "op": "add",
                    "id": f"n{batch * 50 + idx}",
                    "type": "finding",
                    "text": f"{session_ref} item {batch * 50 + idx}",
                }
                for idx in range(50)
            ]
            _cli_update(repo.root, session_ref, ops, now=ts)

    t_s7 = (base + timedelta(hours=7)).isoformat()
    _cli_update(
        repo.root,
        "s7",
        [{"op": "add", "id": "n-s7", "type": "finding", "text": "seventh session"}],
        now=t_s7,
    )

    # Oldest sessions deleted whole until total rows <= 1000:
    # s1 (200) evicted during s6's first batch; s2 (200) evicted when s7 adds 1 -> 801 rows left.
    assert _cli_read(repo.root, "s1", now=t_s7)["nodes"] == []
    assert _cli_read(repo.root, "s2", now=t_s7)["nodes"] == []
    for kept in ("s3", "s4", "s5", "s6"):
        assert len(_cli_read(repo.root, kept, now=t_s7)["nodes"]) == 200
    s7_nodes = _cli_read(repo.root, "s7", now=t_s7)["nodes"]
    assert len(s7_nodes) == 1
    assert s7_nodes[0]["id"] == "n-s7"

    db_path = working_store_path(repo.root, home=home)
    with sqlite3.connect(db_path) as conn:
        total_rows = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        remaining_sessions = [
            row[0]
            for row in conn.execute(
                "SELECT session_ref FROM sessions ORDER BY last_written_epoch ASC"
            ).fetchall()
        ]
    assert total_rows == 801
    assert total_rows <= 1000
    assert remaining_sessions == ["s3", "s4", "s5", "s6", "s7"]
