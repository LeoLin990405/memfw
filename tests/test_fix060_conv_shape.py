"""fix060 F4: conversations-v3 response shapes match the frozen contract.

Synthetic data only (made-up apps, sessions and a runtime-built secret shape);
every store and vault lives under ``tmp_path`` and HOME is isolated.

1. Default ``search`` items carry exactly ``ref/app/session_id/offset/role/ts/
   snippet``. The session card is opt-in (``with_session_card=True`` /
   ``--with-session-card``) and its ``suggested_start`` equals the item ``offset``.
2. In ``get`` a withheld turn keeps ``withheld=True`` and shows the fixed
   placeholder ``transcripts.WITHHELD`` as its text, never the content and
   never ``""``. The source rows keep ``""`` (internal readers rely on it).
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.conversations import open_share
from memfw.conversations.adapter import SqliteStoreSource
from memfw.core.repository import Repository
from memfw.history.transcripts import WITHHELD

SEARCH_FIELDS = ("ref", "app", "session_id", "offset", "role", "ts", "snippet")
TURN_FIELDS = ("index", "ref", "role", "ts", "text", "withheld", "tool_calls")
CARD_KEYS = {"suggested_start"}

# Built at runtime so the file holds no credential-shaped literal.
SECRET = "pass" + "word=demo-staple-battery-42"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_turns (
    agent TEXT NOT NULL, session_id TEXT NOT NULL, offset INTEGER NOT NULL,
    turn INTEGER NOT NULL, role TEXT NOT NULL, ts TEXT NOT NULL, text TEXT NOT NULL,
    tool_calls TEXT NOT NULL, cwd TEXT NOT NULL, project TEXT NOT NULL, model TEXT NOT NULL,
    origin TEXT NOT NULL, withheld INTEGER NOT NULL, parser_version TEXT NOT NULL,
    locator TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY (agent, session_id, offset));
"""


def _row(app: str, session: str, offset: int, role: str, text: str, *, held: int = 0) -> dict:
    return {
        "agent": app,
        "session_id": session,
        "offset": offset,
        "turn": offset,
        "role": role,
        "ts": f"2026-02-01T00:0{offset % 10}:00Z",
        "text": text,
        "tool_calls": "[]",
        "cwd": "/work/example",
        "project": "example",
        "model": "example-model",
        "origin": "interactive",
        "withheld": held,
        "parser_version": "1",
        "locator": f"{app}/{session}",
        "digest": f"d{offset}",
    }


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "vault"
    repository = Repository(vault)
    repository.init()
    config = repository.read_config()
    config.update({"conversation_share": {"enabled": True}})
    repository.configure(config)
    store = tmp_path / "data" / "conversations.sqlite"
    store.parent.mkdir(parents=True)
    rows = [
        _row("demoagent", "s-one", 0, "user", "Wire the lantern parser."),
        _row("demoagent", "s-one", 7, "assistant", "The lantern parser now passes."),
        # The store refused to keep this turn: empty text, withheld flag set.
        _row("demoagent", "s-held", 0, "user", "", held=1),
        _row("demoagent", "s-held", 1, "assistant", "lantern follow-up"),
    ]
    with sqlite3.connect(store) as connection:
        connection.executescript(_SCHEMA)
        connection.executemany(
            "INSERT INTO conversation_turns VALUES (:agent, :session_id, :offset, :turn, :role,"
            " :ts, :text, :tool_calls, :cwd, :project, :model, :origin, :withheld,"
            " :parser_version, :locator, :digest)",
            rows,
        )
    os.chmod(store, 0o600)
    return vault, store


def _hits(payload: dict[str, Any]) -> list[dict[str, Any]]:
    assert payload["results"], payload
    return payload["results"]


def test_default_search_items_carry_exactly_the_contract_fields(setup) -> None:
    vault, store = setup
    payload = open_share(vault, "claude", store=store).search("lantern")
    for hit in _hits(payload):
        assert tuple(hit) == SEARCH_FIELDS
    assert {"results", "next_offset", "notice"} <= set(payload)


def test_archive_state_still_only_adds_archived(setup) -> None:
    vault, store = setup
    payload = open_share(vault, "claude", store=store).search("lantern", with_archive_state=True)
    for hit in _hits(payload):
        assert tuple(hit) == (*SEARCH_FIELDS, "archived")


def test_session_card_is_opt_in_and_matches_offset(setup) -> None:
    vault, store = setup
    payload = open_share(vault, "claude", store=store).search("lantern", with_session_card=True)
    for hit in _hits(payload):
        assert tuple(hit)[: len(SEARCH_FIELDS)] == SEARCH_FIELDS
        card = hit["session_card"]
        assert CARD_KEYS <= set(card)
        assert card["suggested_start"] == hit["offset"]


def test_cli_search_default_has_no_card_and_flag_adds_it(setup) -> None:
    vault, store = setup
    runner = CliRunner()
    base = ["--root", str(vault), "--store", str(store)]
    plain = runner.invoke(cli_app, ["conversations", "search", "lantern", *base])
    assert plain.exit_code == 0, plain.output
    for hit in json.loads(plain.output)["results"]:
        assert tuple(hit) == SEARCH_FIELDS
    carded = runner.invoke(
        cli_app, ["conversations", "search", "lantern", "--with-session-card", *base]
    )
    assert carded.exit_code == 0, carded.output
    results = json.loads(carded.output)["results"]
    assert results and all(
        item["session_card"]["suggested_start"] == item["offset"] for item in results
    )


def test_adapter_keeps_store_withheld_text_empty(setup) -> None:
    """The source row stays ``""``: internal readers (summary worker, backfill
    sizing, goal text) skip withheld turns by empty text; only the ``get``
    response shows the placeholder."""
    _, store = setup
    rows = SqliteStoreSource(store).turns("demoagent", "s-held")
    held = [row for row in rows if row.withheld]
    assert len(held) == 1
    assert held[0].text == ""


def test_get_shows_placeholder_for_store_withheld_turn(setup) -> None:
    vault, store = setup
    got = open_share(vault, "claude", store=store).get("s-held")
    held = [turn for turn in got["turns"] if turn["withheld"]]
    assert len(held) == 1
    assert tuple(held[0]) == TURN_FIELDS
    assert held[0]["withheld"] is True
    assert held[0]["text"] == WITHHELD
    assert held[0]["tool_calls"] == []
    assert "text" in got["omitted_fields"]


def test_get_shows_placeholder_for_secret_shaped_text(setup) -> None:
    vault, store = setup
    with sqlite3.connect(store) as connection:
        connection.execute(
            "INSERT INTO conversation_turns VALUES (:agent, :session_id, :offset, :turn, :role,"
            " :ts, :text, :tool_calls, :cwd, :project, :model, :origin, :withheld,"
            " :parser_version, :locator, :digest)",
            _row("demoagent", "s-leaky", 0, "user", f"keep {SECRET}"),
        )
    got = open_share(vault, "claude", store=store).get("s-leaky")
    turn = got["turns"][0]
    assert turn["withheld"] is True
    assert turn["text"] == WITHHELD
    assert SECRET not in json.dumps(got)


def test_placeholder_is_not_searchable_content(setup) -> None:
    """The placeholder lives only in ``get`` output: searching its words finds nothing."""
    vault, store = setup
    payload = open_share(vault, "claude", store=store).search("secret-shaped content")
    assert payload["results"] == []
