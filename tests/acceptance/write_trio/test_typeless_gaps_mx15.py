"""MX15 gap-filling black-box acceptance for contracts/typeless-ingest-v1.md.

Complements ``test_typeless_ingest_independent_kimi_20261122.py`` and only
covers what that file does not:

* read-only guarantees measured from the outside (read-only file modes,
  SHA-256 / mtime / directory listing before and after, no write SQL, no
  lingering locks or open connections, no sidecars for WAL sources);
* every privacy / encryption / deletion / status marker tested on its own;
* identity fields (agent, session_id, created_at, mode, cwd, project,
  privacy, tags) with the key missing, ``None``, ``""``, whitespace-only
  and a non-string value.

All databases are synthetic and live under ``tmp_path``; HOME points at
``tmp_path`` and sockets are fail-closed.  The module under test is imported
inside the tests (``_tl()``) so a ref that does not ship it fails cleanly
instead of erroring at collection.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import socket
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SYNTHETIC_TOKEN = "gh" + "p_" + "Z9y8X7w6" * 5
SKIP_STATUSES = ("dismissed", "error", "deleted", "failed", "cancelled", "canceled")
WRITE_SQL = re.compile(
    r"^\s*(insert|update|delete|replace|create|drop|alter|vacuum|attach|reindex|analyze)\b"
    r"|pragma\s+\w+\s*=",
    re.IGNORECASE | re.MULTILINE,
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _tl() -> SimpleNamespace:
    """Import the public API under test (fails, not errors, on a bare ref)."""
    typeless = importlib.import_module("memfw.history.sources.typeless")
    base = importlib.import_module("memfw.history.sources.base")
    conversations = importlib.import_module("memfw.history.conversations")
    return SimpleNamespace(
        mod=typeless,
        base=base,
        READER=typeless.READER,
        ConversationRecord=base.ConversationRecord,
        SessionLocator=base.SessionLocator,
        StoreRoot=base.StoreRoot,
        ConversationStore=conversations.ConversationStore,
    )


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "synthetic-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in list(os.environ):
        if name.startswith("MEMFW_") and name != "MEMFW_BIN":
            monkeypatch.delenv(name, raising=False)

    def no_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("typeless acceptance attempted a socket/network call")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


def make_db(
    path: Path,
    schema: str,
    rows: list[tuple[str, tuple[Any, ...]]] | None = None,
    *,
    journal_mode: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        if journal_mode:
            connection.execute(f"PRAGMA journal_mode={journal_mode}")
        connection.executescript(schema)
        for statement, params in rows or []:
            connection.execute(statement, params)
        connection.commit()
    finally:
        connection.close()
    return path


def simple_db(path: Path, rows: list[dict[str, Any]], columns: tuple[str, ...]) -> Path:
    """history_v2 with the given (contract-named) columns and rows."""
    ddl = "CREATE TABLE history_v2 (" + ", ".join(f"{c} ANY" for c in columns) + ")"
    stmt = (
        "INSERT INTO history_v2 ("
        + ", ".join(columns)
        + ") VALUES ("
        + ", ".join("?" for _ in columns)
        + ")"
    )
    return make_db(path, ddl, [(stmt, tuple(row.get(c) for c in columns)) for row in rows])


def snapshot(directory: Path) -> dict[str, tuple[int, int, str]]:
    result = {}
    for item in sorted(directory.rglob("*")):
        if item.is_file() and not item.is_symlink():
            data = item.read_bytes()
            st = item.stat()
            result[str(item.relative_to(directory))] = (
                st.st_size,
                st.st_mtime_ns,
                hashlib.sha256(data).hexdigest(),
            )
    return result


def all_records(api: SimpleNamespace, root: Path) -> list[Any]:
    out: list[Any] = []
    for locator in api.READER.sessions(root):
        out.extend(api.READER.read(locator))
    return out


def texts(api: SimpleNamespace, root: Path) -> list[str]:
    return [r.text for r in all_records(api, root)]


def record(api: SimpleNamespace, **overrides: Any) -> Any:
    fields: dict[str, Any] = dict(
        agent="typeless",
        session_id="typeless:2026-11-22",
        offset=3,
        turn=0,
        role="user",
        text="Decided to keep the synthetic alpha plan local.",
        cwd="/synthetic/work/alpha",
        project="alpha",
    )
    fields.update(overrides)
    return api.ConversationRecord(**fields)


# --------------------------------------------------------------------------
# §2 read-only: modes, hashes, sidecars, SQL, locks, connections
# --------------------------------------------------------------------------


def test_ro_01_readonly_permissions_hash_and_listing_unchanged(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §2 + §7: reader never writes/locks/migrates the source.

    Source file chmod 0444 and its directory 0555; sessions(), read() and an
    end-to-end ConversationStore.ingest must still work and leave every byte,
    mtime and the directory listing unchanged."""
    api = _tl()
    root = tmp_path / "src"
    db = simple_db(
        root / "typeless.db",
        [
            {"id": "a", "refined_text": "ro row one", "created_at": "2026-11-22T01:00:00Z"},
            {"id": "b", "refined_text": "ro row two", "created_at": "2026-11-23T01:00:00Z"},
        ],
        ("id", "refined_text", "created_at"),
    )
    before = snapshot(root)
    os.chmod(db, 0o444)
    os.chmod(root, 0o555)
    try:
        got = texts(api, root)
        store = api.ConversationStore(tmp_path / "out" / "store.sqlite")
        result = store.ingest(api.READER, [api.StoreRoot(root)])
        listing = sorted(p.name for p in root.iterdir())
    finally:
        os.chmod(root, 0o755)
        os.chmod(db, 0o644)
    after = snapshot(root)
    assert got == ["ro row one", "ro row two"], got
    assert result.records_new == 2, result
    assert listing == ["typeless.db"], listing
    assert after == before, {"before": before, "after": after}


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_ro_02_no_sidecar_in_clean_directory(tmp_path: Path, journal_mode: str) -> None:
    """typeless-ingest-v1.md §2: no sidecar files (-wal/-shm/-journal) created in a clean directory.

    The source is in WAL or rollback mode and its directory is clean (the
    writer has closed)."""
    api = _tl()
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [{"refined_text": f"{journal_mode} row", "created_at": "2026-11-22T01:00:00Z"}],
        ("refined_text", "created_at"),
    )
    # switch journal mode on an existing db, then close so the dir is clean
    connection = sqlite3.connect(root / "typeless.db")
    connection.execute(f"PRAGMA journal_mode={journal_mode}")
    connection.close()
    before_names = sorted(p.name for p in root.iterdir())
    before = snapshot(root)
    got = texts(api, root)
    after_names = sorted(p.name for p in root.iterdir())
    assert got == [f"{journal_mode} row"], got
    assert after_names == before_names, {"before": before_names, "after": after_names}
    assert snapshot(root) == before


def _traced(
    api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], list[sqlite3.Connection]]:
    statements: list[str] = []
    connections: list[sqlite3.Connection] = []
    real_open = api.base.open_sqlite_readonly

    def observed(path: Path) -> sqlite3.Connection | None:
        connection = real_open(path)
        if connection is not None:
            connection.set_trace_callback(statements.append)
            connections.append(connection)
        return connection

    monkeypatch.setattr(api.base, "open_sqlite_readonly", observed)
    if hasattr(api.mod, "open_sqlite_readonly"):
        monkeypatch.setattr(api.mod, "open_sqlite_readonly", observed)
    return statements, connections


def test_ro_03_only_read_sql_and_connections_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """typeless-ingest-v1.md §2: opened only via open_sqlite_readonly, no writes/migrations, \
closed in finally."""
    api = _tl()
    statements, connections = _traced(api, monkeypatch)
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [
            {
                "id": "a",
                "refined_text": "traced",
                "created_at": "2026-11-22T01:00:00Z",
                "status": "completed",
            }
        ],
        ("id", "refined_text", "created_at", "status"),
    )
    locators = list(api.READER.sessions(root))
    records = [r for loc in locators for r in api.READER.read(loc)]
    assert [r.text for r in records] == ["traced"], records
    assert connections, "reader did not open the source through open_sqlite_readonly"
    joined = "\n".join(statements)
    assert not WRITE_SQL.search(joined), joined
    still_open = []
    for connection in connections:
        try:
            connection.execute("SELECT 1")
            still_open.append(connection)
        except sqlite3.ProgrammingError:
            pass
    assert not still_open, f"{len(still_open)}/{len(connections)} connections left open"


def test_ro_04_uncommitted_writer_not_seen_and_not_blocked(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §2: read-only, no lock retained; a concurrent writer is unaffected."""
    api = _tl()
    root = tmp_path / "src"
    db = simple_db(
        root / "typeless.db",
        [{"refined_text": "committed", "created_at": "2026-11-22T01:00:00Z"}],
        ("refined_text", "created_at"),
    )
    writer = sqlite3.connect(db, timeout=0, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO history_v2 (refined_text, created_at) "
            "VALUES ('pending', '2026-11-22T02:00:00Z')"
        )
        got = texts(api, root)
        writer.execute("COMMIT")
    finally:
        writer.close()
    assert got == ["committed"], got

    # after a partially consumed read() is closed, an exclusive lock is free
    locator = next(iter(api.READER.sessions(root)))
    generator = api.READER.read(locator)
    first = next(generator)
    generator.close()
    probe = sqlite3.connect(db, timeout=0, isolation_level=None)
    try:
        probe.execute("BEGIN EXCLUSIVE")
        probe.execute("ROLLBACK")
    finally:
        probe.close()
    assert first.text == "committed"


# --------------------------------------------------------------------------
# §3.3 / §4.2 privacy markers, each on its own
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "envelope",
    [
        {"_encrypted": True, "_data": "CANARY-ENV-A"},
        {"encrypted": True, "_data": "CANARY-ENV-B"},
    ],
    ids=["_encrypted", "encrypted"],
)
def test_priv_01_refined_text_envelope_each_marker(
    tmp_path: Path, envelope: dict[str, Any]
) -> None:
    """typeless-ingest-v1.md §3.3(2): refined_text JSON envelope with each marker is skipped."""
    api = _tl()
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [
            {"refined_text": json.dumps(envelope), "created_at": "2026-11-22T01:00:00Z"},
            {"refined_text": "kept", "created_at": "2026-11-22T02:00:00Z"},
        ],
        ("refined_text", "created_at"),
    )
    records = all_records(api, root)
    rendered = json.dumps([r.__dict__ for r in records], default=str)
    assert [r.text for r in records] == ["kept"], rendered
    assert "CANARY-ENV" not in rendered


@pytest.mark.parametrize(
    "envelope",
    [
        {"_encrypted": True, "_v": 1, "_data": "CANARY-AC"},
        {"encrypted": True, "_data": "CANARY-AC"},
        {"_key": "CANARY-AC-KEY", "_data": "CANARY-AC"},
    ],
    ids=["_encrypted", "encrypted", "_key+_data"],
)
@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
def test_priv_02_audio_context_envelope_each_marker(
    tmp_path: Path, envelope: dict[str, Any], nested: bool
) -> None:
    """typeless-ingest-v1.md §4.2: each audio_context envelope marker is ignored, top level or \
nested.

    Nested: the sibling plaintext field still renders; ciphertext/key never does."""
    api = _tl()
    value = {"label": "visible-sibling", "inner": envelope} if nested else envelope
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [
            {
                "refined_text": "spoken",
                "created_at": "2026-11-22T01:00:00Z",
                "audio_context": json.dumps(value),
            }
        ],
        ("refined_text", "created_at", "audio_context"),
    )
    records = all_records(api, root)
    rendered = json.dumps([r.__dict__ for r in records], default=str)
    assert len(records) == 1, rendered
    assert "CANARY-AC" not in rendered, rendered
    if nested:
        assert records[0].text.startswith("spoken\n[audio_context] "), records[0].text
        assert "visible-sibling" in records[0].text, records[0].text
    else:
        assert records[0].text == "spoken", records[0].text


@pytest.mark.parametrize("value", [False, "no"], ids=["false", "string-no"])
@pytest.mark.parametrize("marker", ["_encrypted", "encrypted"])
def test_priv_03_refined_text_marker_not_true_is_plain_text(
    tmp_path: Path, marker: str, value: Any
) -> None:
    """typeless-ingest-v1.md §3.3(2): only marker == true is an envelope; otherwise plain text \
kept."""
    api = _tl()
    raw = json.dumps({marker: value, "note": "plain"})
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [{"refined_text": raw, "created_at": "2026-11-22T01:00:00Z"}],
        ("refined_text", "created_at"),
    )
    got = texts(api, root)
    assert got == [raw], got


@pytest.mark.parametrize(
    "column,value,skipped",
    [
        ("deleted", 1, True),
        ("deleted", "true", True),
        ("deleted", 0, False),
        ("deleted", "false", False),
        ("deleted", None, False),
        ("is_deleted", 1, True),
        ("is_deleted", "true", True),
        ("is_deleted", 0, False),
        ("is_deleted", None, False),
        ("deleted_at", "2026-11-23T00:00:00Z", True),
        ("deleted_at", None, False),
    ],
)
def test_priv_04_each_deletion_column_alone(
    tmp_path: Path, column: str, value: Any, skipped: bool
) -> None:
    """typeless-ingest-v1.md §3.3(3): each of deleted / is_deleted / deleted_at, alone in its own \
table."""
    api = _tl()
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [
            {"refined_text": "target", "created_at": "2026-11-22T01:00:00Z", column: value},
            {"refined_text": "control", "created_at": "2026-11-22T02:00:00Z"},
        ],
        ("refined_text", "created_at", column),
    )
    got = texts(api, root)
    expected = ["control"] if skipped else ["target", "control"]
    assert got == expected, {"column": column, "value": value, "got": got}


@pytest.mark.parametrize("status", SKIP_STATUSES)
@pytest.mark.parametrize("variant", ["plain", "upper-padded"])
def test_priv_05_each_skip_status(tmp_path: Path, status: str, variant: str) -> None:
    """typeless-ingest-v1.md §3.3(4): each skip status separately, also upper-case with \
whitespace."""
    api = _tl()
    value = status if variant == "plain" else f"  {status.upper()}\t"
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [
            {"refined_text": "target", "created_at": "2026-11-22T01:00:00Z", "status": value},
            {
                "refined_text": "control",
                "created_at": "2026-11-22T02:00:00Z",
                "status": "completed",
            },
        ],
        ("refined_text", "created_at", "status"),
    )
    got = texts(api, root)
    assert got == ["control"], {"status": value, "got": got}


@pytest.mark.parametrize(
    "status",
    [None, "", "   ", "completed", "pending_upload", 7],
    ids=["null", "empty", "blank", "completed", "pending_upload", "non-string"],
)
def test_priv_06_non_skip_status_kept(tmp_path: Path, status: Any) -> None:
    """typeless-ingest-v1.md §3.3(4): status outside the skip set (null/""/blank/other/non-string) \
is kept."""
    api = _tl()
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [{"refined_text": "target", "created_at": "2026-11-22T01:00:00Z", "status": status}],
        ("refined_text", "created_at", "status"),
    )
    got = texts(api, root)
    assert got == ["target"], {"status": status, "got": got}


def test_priv_07_database_with_only_invalid_rows_has_no_locator(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §5: a database with no valid rows yields no locator."""
    api = _tl()
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [
            {"refined_text": None},
            {"refined_text": "   "},
            {"refined_text": json.dumps({"_encrypted": True, "_data": "x"})},
            {"refined_text": "gone", "status": "dismissed"},
            {"refined_text": "gone", "deleted": 1},
        ],
        ("refined_text", "status", "deleted"),
    )
    locators = list(api.READER.sessions(root))
    assert locators == [], locators


# --------------------------------------------------------------------------
# §5 identity fields of the reader: created_at / session_id / mode / locator
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "created_at",
    ["MISSING", None, "", "   ", 1795000000, 1795000000.5, "2026-11-22T23:30:00-02:00"],
    ids=["missing", "null", "empty", "blank", "int", "float", "offset-tz"],
)
def test_id_01_created_at_variants_give_valid_session_id(tmp_path: Path, created_at: Any) -> None:
    """typeless-ingest-v1.md §5: session_id = typeless:<UTC date from iso_timestamp> or \
typeless:undated."""
    api = _tl()
    root = tmp_path / "src"
    if created_at == "MISSING":
        simple_db(root / "typeless.db", [{"refined_text": "x"}], ("refined_text",))
        expected = "typeless:undated"
    else:
        simple_db(
            root / "typeless.db",
            [{"refined_text": "x", "created_at": created_at}],
            ("refined_text", "created_at"),
        )
        ts = api.base.iso_timestamp(created_at) if created_at is not None else ""
        ts = ts or ""
        expected = (
            f"typeless:{ts[:10]}" if re.match(r"^\d{4}-\d{2}-\d{2}", ts) else "typeless:undated"
        )
    locators = list(api.READER.sessions(root))
    ids = [loc.session_id for loc in locators]
    assert ids == [expected], {"created_at": created_at, "iso": expected, "ids": ids}
    loc = locators[0]
    assert loc.extra == {"session_id": expected}, loc.extra
    assert loc.key == f"typeless.db#{expected}", loc.key
    records = list(api.READER.read(loc))
    assert [r.session_id for r in records] == [expected], records
    assert records[0].agent == "typeless" and records[0].role == "user"


def test_id_02_utc_normalisation_moves_date(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §5: grouping is by normalised UTC date, not local wall clock."""
    api = _tl()
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [{"refined_text": "late", "created_at": "2026-11-22T23:30:00-02:00"}],
        ("refined_text", "created_at"),
    )
    ids = [loc.session_id for loc in api.READER.sessions(root)]
    assert ids == ["typeless:2026-11-23"], ids


@pytest.mark.parametrize(
    "mode",
    ["MISSING", None, "", "   ", 42, "voice_transcript", "voice_command"],
    ids=["missing", "null", "empty", "blank", "non-string", "transcript", "command"],
)
def test_id_03_mode_variants_model_empty(tmp_path: Path, mode: Any) -> None:
    """typeless-ingest-v1.md §5: model is "typeless:translation" only for mode == \
voice_translation, else ""."""
    api = _tl()
    root = tmp_path / "src"
    if mode == "MISSING":
        simple_db(
            root / "typeless.db",
            [{"refined_text": "m", "created_at": "2026-11-22"}],
            ("refined_text", "created_at"),
        )
    else:
        simple_db(
            root / "typeless.db",
            [{"refined_text": "m", "created_at": "2026-11-22", "mode": mode}],
            ("refined_text", "created_at", "mode"),
        )
    records = all_records(api, root)
    assert [(r.text, r.model, r.role) for r in records] == [("m", "", "user")], records


def test_id_04_locator_session_id_variants(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §5 read(): empty/None session_id reads all rows; an unknown one reads \
none."""
    api = _tl()
    root = tmp_path / "src"
    db = simple_db(
        root / "typeless.db",
        [
            {"refined_text": "d1", "created_at": "2026-11-22T01:00:00Z"},
            {"refined_text": "d2", "created_at": "2026-11-23T01:00:00Z"},
        ],
        ("refined_text", "created_at"),
    )
    for sid in ("", None):
        loc = api.SessionLocator("typeless", db, "all", session_id=sid)
        got = [(r.session_id, r.text) for r in api.READER.read(loc)]
        assert got == [("typeless:2026-11-22", "d1"), ("typeless:2026-11-23", "d2")], {
            "sid": sid,
            "got": got,
        }
    unknown = api.SessionLocator("typeless", db, "x", session_id="typeless:1999-01-01")
    assert list(api.READER.read(unknown)) == []


def test_id_05_fingerprint_tracks_each_field_and_is_per_session(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §5: fingerprint covers \
offset,id,created_at,updated_at,text,audio_context,status,mode.

    Changing any one of those on a row changes only that session's fingerprint."""
    api = _tl()
    root = tmp_path / "src"
    columns = ("id", "refined_text", "created_at", "updated_at", "audio_context", "status", "mode")
    db = simple_db(
        root / "typeless.db",
        [
            {
                "id": "a",
                "refined_text": "day one",
                "created_at": "2026-11-22T01:00:00Z",
                "updated_at": "2026-11-22T01:00:00Z",
                "audio_context": "ctx",
                "status": "completed",
                "mode": "voice_transcript",
            },
            {
                "id": "b",
                "refined_text": "day two",
                "created_at": "2026-11-23T01:00:00Z",
                "updated_at": "2026-11-23T01:00:00Z",
                "audio_context": "ctx",
                "status": "completed",
                "mode": "voice_transcript",
            },
        ],
        columns,
    )

    def prints() -> dict[str, str]:
        return {loc.session_id: loc.fingerprint for loc in api.READER.sessions(root)}

    base = prints()
    assert set(base) == {"typeless:2026-11-22", "typeless:2026-11-23"}, base
    assert all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{24}", v) for v in base.values()), base
    assert base["typeless:2026-11-22"] != base["typeless:2026-11-23"], base
    changes = {
        "id": "a2",
        "refined_text": "day one edited",
        "updated_at": "2026-11-22T05:00:00Z",
        "audio_context": "ctx changed",
        "status": "pending_upload",
        "mode": "voice_translation",
    }
    failures = {}
    for column, new in changes.items():
        connection = sqlite3.connect(db)
        old = connection.execute(f"SELECT {column} FROM history_v2 WHERE rowid = 1").fetchone()[0]
        connection.execute(f"UPDATE history_v2 SET {column} = ? WHERE rowid = 1", (new,))
        connection.commit()
        now = prints()
        connection.execute(f"UPDATE history_v2 SET {column} = ? WHERE rowid = 1", (old,))
        connection.commit()
        connection.close()
        if now.get("typeless:2026-11-22") == base["typeless:2026-11-22"]:
            failures[column] = "own session fingerprint unchanged"
        if now.get("typeless:2026-11-23") != base["typeless:2026-11-23"]:
            failures[column + ":other"] = "other session fingerprint changed"
    assert not failures, failures
    assert prints() == base


# --------------------------------------------------------------------------
# §4.2 identity fields from audio_context: cwd / project keys
# --------------------------------------------------------------------------


def _ctx_record(api: SimpleNamespace, tmp_path: Path, context: Any) -> Any:
    root = tmp_path / "src"
    simple_db(
        root / "typeless.db",
        [{"refined_text": "ctx", "created_at": "2026-11-22T01:00:00Z", "audio_context": context}],
        ("refined_text", "created_at", "audio_context"),
    )
    records = all_records(api, root)
    assert len(records) == 1, records
    return records[0]


@pytest.mark.parametrize("key", ["cwd", "workspace", "workspace_path", "working_dir"])
def test_id_06_each_cwd_key_alone(tmp_path: Path, key: str) -> None:
    """typeless-ingest-v1.md §4.2: each cwd source key alone sets cwd; project falls back to \
basename."""
    api = _tl()
    rec = _ctx_record(api, tmp_path, json.dumps({key: "/synthetic/vault/beta/"}))
    assert (rec.cwd, rec.project) == ("/synthetic/vault/beta/", "beta"), rec


@pytest.mark.parametrize("key", ["project", "project_name", "repo"])
def test_id_07_each_project_key_alone_beats_basename(tmp_path: Path, key: str) -> None:
    """typeless-ingest-v1.md §4.2: each project source key alone wins over the cwd basename."""
    api = _tl()
    rec = _ctx_record(api, tmp_path, json.dumps({"cwd": "/synthetic/beta", key: "gamma"}))
    assert (rec.cwd, rec.project) == ("/synthetic/beta", "gamma"), rec


@pytest.mark.parametrize(
    "bad",
    ["MISSING", None, "", 17, ["/x"], {"v": "/x"}],
    ids=["missing", "null", "empty", "int", "list", "dict"],
)
def test_id_08_cwd_first_key_unusable_falls_through(tmp_path: Path, bad: Any) -> None:
    """typeless-ingest-v1.md §4.2: cwd takes the first *non-empty string*; null/""/non-string fall \
through."""
    api = _tl()
    ctx: dict[str, Any] = {"working_dir": "/synthetic/delta"}
    if bad != "MISSING":
        ctx["cwd"] = bad
    rec = _ctx_record(api, tmp_path, json.dumps(ctx))
    assert (rec.cwd, rec.project) == ("/synthetic/delta", "delta"), {"cwd_in": bad, "rec": rec}


@pytest.mark.parametrize(
    "bad",
    ["MISSING", None, "", 17, ["p"]],
    ids=["missing", "null", "empty", "int", "list"],
)
def test_id_09_project_first_key_unusable_falls_through(tmp_path: Path, bad: Any) -> None:
    """typeless-ingest-v1.md §4.2: project takes the first non-empty string, else cwd basename."""
    api = _tl()
    ctx: dict[str, Any] = {"cwd": "/synthetic/epsilon"}
    if bad != "MISSING":
        ctx["project"] = bad
    rec = _ctx_record(api, tmp_path, json.dumps(ctx))
    assert rec.project == "epsilon", {"project_in": bad, "rec": rec}
    ctx["repo"] = "zeta"
    rec2 = _ctx_record(api, tmp_path / "second", json.dumps(ctx))
    assert rec2.project == "zeta", {"project_in": bad, "rec": rec2}


def test_id_10_no_identity_keys_gives_empty_cwd_project(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §4.2: no cwd/project keys -> cwd == project == ""."""
    api = _tl()
    rec = _ctx_record(api, tmp_path, json.dumps({"note": "only a note"}))
    assert (rec.cwd, rec.project) == ("", ""), rec
    assert rec.text == "ctx\n[audio_context] note: only a note", rec.text


@pytest.mark.parametrize(
    "context",
    [None, "", "   ", "{}", "[]", 12345],
    ids=["null", "empty", "blank", "empty-object", "empty-array", "non-string"],
)
def test_id_11_empty_or_odd_audio_context_no_suffix(tmp_path: Path, context: Any) -> None:
    """typeless-ingest-v1.md §4.2: None/""/blank/"{}"/"[]" add no suffix; a non-string never \
crashes."""
    api = _tl()
    rec = _ctx_record(api, tmp_path, context)
    if context == 12345:
        assert rec.text in ("ctx", "ctx\n[audio_context] 12345"), rec.text
    else:
        assert rec.text == "ctx", rec.text
    assert (rec.cwd, rec.project) == ("", ""), rec


# --------------------------------------------------------------------------
# §6.2 candidates: identity, privacy, tags, secrets in each field
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent",
    ["TYPELESS", " typeless ", "typeless-app", "", "   ", None, 7],
    ids=["upper", "padded", "alias", "empty", "blank", "null", "non-string"],
)
def test_cand_01_agent_must_equal_typeless(agent: Any) -> None:
    """typeless-ingest-v1.md §6.2(1): only record.agent == "typeless" (exact) is accepted, else \
ValueError."""
    api = _tl()
    bad = record(api, agent=agent)
    with pytest.raises(ValueError):
        api.mod.memory_candidate_payload(bad)
    with pytest.raises(ValueError):
        api.mod.memory_candidates_from_records([record(api), bad])


@pytest.mark.parametrize("field", ["cwd", "project"])
def test_cand_02_secret_in_each_identity_field_drops_candidate(field: str) -> None:
    """typeless-ingest-v1.md §6.2(2): has_secret on cwd / project (each alone) -> None."""
    api = _tl()
    rec = record(api, **{field: f"/synthetic/{SYNTHETIC_TOKEN}"})
    payload = api.mod.memory_candidate_payload(rec)
    assert payload is None, payload
    assert api.mod.memory_candidates_from_records([rec]) == []


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        pytest.param(
            9,
            marks=pytest.mark.xfail(
                strict=True,
                raises=(AttributeError, TypeError),
                reason="缺陷：typeless-ingest-v1.md §6.2(2) 非字符串 cwd/project 让 "
                "memory_candidate_payload 抛 AttributeError（未 fail-closed 为 None/ValueError）",
            ),
        ),
    ],
    ids=["null", "empty", "blank", "non-string"],
)
@pytest.mark.parametrize("field", ["cwd", "project"])
def test_cand_03_identity_field_odd_values_do_not_crash(field: str, value: Any) -> None:
    """typeless-ingest-v1.md §6.2(2)(5): odd cwd/project values never raise anything but \
ValueError; output stays local."""
    api = _tl()
    rec = record(api, **{field: value})
    try:
        payload = api.mod.memory_candidate_payload(rec)
    except ValueError:
        return
    if value in (None, "", "   "):
        assert payload is not None, {"field": field, "value": value}
    if payload is not None:
        assert payload["privacy"] == "local-private", payload
        assert payload["candidate_kind"] == "memory", payload


@pytest.mark.parametrize(
    "privacy",
    ["   ", "\t\n", 0, 123, ["local-private"], True, "not-a-level", "LOCAL-PRIVATE "],
    ids=["blank", "ws", "zero", "int", "list", "bool", "unknown", "upper-padded"],
)
def test_cand_04_privacy_fail_closed_odd_values(privacy: Any) -> None:
    """typeless-ingest-v1.md §6.2(4): blank / non-string / unknown privacy fails closed to \
local-private."""
    api = _tl()
    payload = api.mod.memory_candidate_payload(record(api), privacy=privacy)
    assert payload is not None
    got = (payload["privacy"], payload["metadata"]["privacy"])
    assert got == ("local-private", "local-private"), {"privacy_in": privacy, "got": got}
    privacy_tags = [t for t in payload["tags"] if str(t).startswith("privacy:")]
    assert privacy_tags == ["privacy:local-private"], {
        "privacy_in": privacy,
        "tags": payload["tags"],
    }


def test_cand_05_explicit_local_private_and_missing_kwarg() -> None:
    """typeless-ingest-v1.md §6.2(4): explicit "local-private" and the default both resolve to \
local-private."""
    api = _tl()
    for kwargs in ({}, {"privacy": "local-private"}):
        payload = api.mod.memory_candidate_payload(record(api), **kwargs)
        assert payload is not None
        assert payload["privacy"] == payload["metadata"]["privacy"] == "local-private", (
            kwargs,
            payload,
        )
        assert "privacy:local-private" in payload["tags"], payload["tags"]


@pytest.mark.parametrize(
    "tag",
    ["privacy:public", "privacy:shared", "privacy:"],
)
def test_cand_06_user_privacy_tag_cannot_override(tag: str) -> None:
    """typeless-ingest-v1.md §6.2(4)(5): a caller tag with the privacy: prefix never leaves a \
second privacy level."""
    api = _tl()
    payload = api.mod.memory_candidate_payload(record(api), tags=(tag, "topic:alpha"))
    assert payload is not None
    privacy_tags = [t for t in payload["tags"] if str(t).startswith("privacy:")]
    assert payload["privacy"] == "local-private", payload
    assert privacy_tags == ["privacy:local-private"], {"tag_in": tag, "tags": payload["tags"]}


@pytest.mark.parametrize(
    "tag", ["authority:true", "schema:memfw-meta-rule/1", "candidate_kind:meta-rule"]
)
def test_cand_07_user_tag_prefixes_do_not_change_kind(tag: str) -> None:
    """typeless-ingest-v1.md §6.2(5): each kind-like tag prefix, alone, cannot turn the payload \
into a meta rule."""
    api = _tl()
    payload = api.mod.memory_candidate_payload(record(api), tags=(tag,))
    assert payload is not None
    got = (payload["schema"], payload["candidate_kind"], payload["type"], payload["authority"])
    assert got == ("memfw-memory-candidate/1", "memory", "candidate", False), {
        "tag": tag,
        "got": got,
    }
    assert to_item_ok(api, payload)


def to_item_ok(api: SimpleNamespace, payload: dict[str, Any]) -> bool:
    item = api.mod.to_ingest_item(payload)
    ports = importlib.import_module("memfw.ports.types")
    return isinstance(item, ports.IngestItem)


def test_cand_08a_secret_in_title_never_emitted() -> None:
    """typeless-ingest-v1.md §6.2(2)(3): a secret in the caller title never reaches the payload.

    The contract lists only text/cwd/project for "return None" and says the
    title is redacted; dropping the candidate is the stricter outcome and is
    accepted here (recorded as a spec gap)."""
    api = _tl()
    payload = api.mod.memory_candidate_payload(record(api), title=f"note {SYNTHETIC_TOKEN}")
    if payload is not None:
        assert SYNTHETIC_TOKEN not in json.dumps(payload, default=str), payload["title"]
    items = api.mod.memory_candidates_from_records([record(api)], title=f"note {SYNTHETIC_TOKEN}")
    assert SYNTHETIC_TOKEN not in json.dumps(items, default=str), items


def test_cand_08b_personal_data_in_body_is_redacted() -> None:
    """typeless-ingest-v1.md §6.2(3): body passes through redact (personal e-mail masked)."""
    api = _tl()
    rec = record(api, text="Mail synthetic.person@example.invalid about the plan")
    payload = api.mod.memory_candidate_payload(rec)
    assert payload is not None
    assert "synthetic.person@example.invalid" not in payload["body"], payload["body"]
    assert "synthetic.person@example.invalid" not in payload["title"], payload["title"]


@pytest.mark.parametrize(
    "session_id",
    ["typeless:undated", "", "   ", None],
    ids=["undated", "empty", "blank", "null"],
)
def test_cand_09_session_id_variants_external_ref(session_id: Any) -> None:
    """typeless-ingest-v1.md §6.2(5): external_ref/evidence formula; odd session_id only \
ValueError/None, never a crash."""
    api = _tl()
    rec = record(api, session_id=session_id, offset=11)
    try:
        payload = api.mod.memory_candidate_payload(rec)
    except ValueError:
        assert session_id != "typeless:undated"
        return
    if payload is None:
        assert session_id != "typeless:undated"
        return
    assert payload["evidence"] == [payload["external_ref"]], payload
    if session_id == "typeless:undated":
        assert payload["external_ref"] == "conversation:typeless/typeless:undated@11", payload


@pytest.mark.parametrize(
    "payload",
    [
        {"schema": "memfw-meta-rule/1", "candidate_kind": "memory", "title": "t", "body": "b"},
        {
            "schema": "memfw-memory-candidate/1",
            "candidate_kind": "meta-rule",
            "title": "t",
            "body": "b",
        },
        {
            "schema": "memfw-memory-candidate/1",
            "candidate_kind": "metacognition",
            "title": "t",
            "body": "b",
        },
    ],
    ids=["schema-meta", "kind-meta-rule", "kind-metacognition"],
)
def test_cand_10_to_ingest_item_rejects_each_meta_marker(payload: dict[str, Any]) -> None:
    """typeless-ingest-v1.md §6.2(5): to_ingest_item never turns any meta-rule marker into an \
IngestItem."""
    api = _tl()
    with pytest.raises(ValueError):
        api.mod.to_ingest_item(payload)


def test_cand_11_candidates_pure_no_disk_writes(tmp_path: Path) -> None:
    """typeless-ingest-v1.md §6.2: candidate builders are pure (no disk side effects under \
HOME/tmp)."""
    api = _tl()
    home = Path(os.environ["HOME"])
    before = snapshot(home)
    out = api.mod.memory_candidates_from_records(
        [record(api), record(api, offset=4)], cloud_enabled=True
    )
    for payload in out:
        api.mod.to_ingest_item(payload)
    assert len(out) == 2 and all(p["metadata"]["cloud_allowed"] is False for p in out), out
    assert snapshot(home) == before
