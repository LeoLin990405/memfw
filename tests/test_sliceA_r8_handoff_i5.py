"""Slice A r8 regression for handoff single session read (I5)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import memfw.handoff.cli as handoff_cli
from memfw.core.repository import Repository
from memfw.history.conversations import ConversationStore
from memfw.history.sources.base import StoreRoot
from tests.handoff_fixtures import ListReader, record


def test_r8_i5_handoff_single_session_load_prevents_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I5: handoff reads the session once so concurrent ingest cannot leak private text."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()

    priv_token = "SYNTH_I5_PRIV_BODY_1234567890"
    pub_token = "SYNTH_I5_PUB_BODY_1234567890"
    repo.add("Private", priv_token, memory_id="m-priv", privacy="local-private")
    repo.add("Public", pub_token, memory_id="m-pub", privacy="public")

    db_path = tmp_path / "conv.sqlite"
    roots = tmp_path / "roots"
    roots.mkdir()
    ConversationStore(db_path).ingest(
        ListReader(
            "claude",
            {
                "s1": [
                    record("claude", "s1", 0, "user", "start synthetic task"),
                    record("claude", "s1", 1, "assistant", "ok mem:m-pub"),
                ]
            },
        ),
        [StoreRoot(roots, "worker")],
    )

    real_load = handoff_cli.load_session
    calls = 0

    def racing_load(db: Path, agent: str, session_id: str) -> object:
        nonlocal calls
        calls += 1
        session = real_load(db, agent, session_id)
        if calls == 1:
            with sqlite3.connect(db_path) as con:
                cols = [d[1] for d in con.execute("pragma table_info(conversation_turns)")]
                query_sql = (
                    "select * from conversation_turns where session_id='s1'"
                    " order by offset desc limit 1"
                )
                last = dict(zip(cols, con.execute(query_sql).fetchone(), strict=True))
                for step, (role, text) in enumerate(
                    [("assistant", "cite mem:m-priv"), ("user", f"quoted: {priv_token}")], 1
                ):
                    row = dict(
                        last,
                        offset=last["offset"] + step,
                        turn=last["turn"] + step,
                        role=role,
                        text=text,
                        digest=f"race-d{step}",
                    )
                    col_list = ",".join(row)
                    placeholders = ",".join("?" * len(row))
                    con.execute(
                        f"insert into conversation_turns ({col_list}) values ({placeholders})",
                        list(row.values()),
                    )
                con.commit()
        return session

    monkeypatch.setattr(handoff_cli, "load_session", racing_load)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    pack, body = handoff_cli.run(
        "claude",
        "s1",
        fmt="json",
        root=vault,
        store=db_path,
        save=False,
        git=False,
        recent=3,
    )
    assert calls == 1
    assert priv_token not in body
    assert priv_token not in json.dumps(pack)
