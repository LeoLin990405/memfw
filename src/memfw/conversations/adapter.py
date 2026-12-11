"""The one file that knows the unified store's schema and ingest entry point.

The store (tables, readers, write-time redaction) belongs to
:mod:`memfw.history.conversations` (schema version ``SCHEMA_VERSION``). This
module reads its ``conversation_turns`` table read-only and drives its ingest
(``ConversationStore.ingest`` with the store's own ``OptOut``); when the store
module changes shape, only this file changes.

Store schema used here: ``conversation_turns(agent, session_id, offset, turn,
role, ts, text, tool_calls, cwd, project, model, origin, withheld, ...)``.
``withheld = 1`` marks a turn the store refused to keep (secret-shaped): its
text and tool calls are empty and it is reported as withheld, never as text.

Archive state (settled ingest) is read from ``conversation_archive(agent,
session_id, archived_at, archived_fingerprint)``: a session is archived while
its ``archived_fingerprint`` equals :func:`~.store.session_fingerprint` of its
current turns. A store without that table holds no archived session.

Store location: ``conversation_store.path`` in ``vault.yaml``, else
``~/.local/share/memfw/conversations.sqlite`` (the store module's own
default). It is refused inside a git work tree, the vault or a synced folder:
both this package's rules and the store module's
(:func:`memfw.history.store_location.check_store_path`) apply.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from memfw.history import conversation_sessions
from memfw.history.index import HistoryError
from memfw.history.simple_fts import (
    plan_conversation_query,
    search_with_simple_fts,
)
from memfw.history.store_location import (
    DEFAULT_RELATIVE,
    check_store_path,
    store_path_from_config,
)

from .store import (
    ConversationError,
    SessionInfo,
    Turn,
    check_private_location,
    session_fingerprint,
    ts_display,
    ts_key,
)

DATA_DIR = DEFAULT_RELATIVE.parent
STORE_NAME = DEFAULT_RELATIVE.name
TURNS_TABLE = "conversation_turns"
ARCHIVE_TABLE = "conversation_archive"
REQUIRED_COLUMNS = frozenset(
    {"agent", "session_id", "offset", "turn", "role", "ts", "text", "tool_calls"}
    | {"cwd", "project", "origin", "withheld"}
)
MAX_TERMS = 8
_SINCE_CHARS = "0123456789-:TZ.+ "


def data_dir() -> Path:
    return Path.home() / DATA_DIR


def store_path(config: Mapping[str, Any] | None, *, vault: Path | None = None) -> Path:
    """Where the unified store lives, checked against the private-location rules."""

    section = (config or {}).get("conversation_store") or {}
    if not isinstance(section, Mapping):
        raise ConversationError("conversation_store must be a mapping")
    try:
        path = store_path_from_config(dict(config or {}))
    except HistoryError as exc:
        raise ConversationError(str(exc)) from exc
    return checked_location(path, config, vault=vault)


def checked_location(
    path: Path, config: Mapping[str, Any] | None, *, vault: Path | None = None
) -> Path:
    """``path`` resolved, or :class:`ConversationError` when either rule set refuses it."""

    resolved = check_private_location(path, vault=vault, extra_synced=synced_dirs(config))
    try:
        return check_store_path(resolved, vault_root=vault)
    except HistoryError as exc:
        raise ConversationError(str(exc)) from exc


def synced_dirs(config: Mapping[str, Any] | None) -> list[Path]:
    section = (config or {}).get("conversation_store") or {}
    raw = (section.get("synced_dirs") or []) if isinstance(section, Mapping) else []
    if not isinstance(raw, (list, tuple)):
        raise ConversationError("conversation_store.synced_dirs must be a list")
    return [Path(str(item)).expanduser() for item in raw]


TS_FUNCTION = "memfw_ts_key"
"""SQL function registered on every read connection: :func:`~.store.ts_key`."""


def _since(value: str | None) -> str | None:
    """The ``since`` bound as a :func:`~.store.ts_key` (offsets normalised to UTC)."""

    if not value:
        return None
    text = str(value).strip()
    if len(text) > 40 or any(char not in _SINCE_CHARS for char in text):
        raise ConversationError("since must be an ISO-8601 timestamp or date")
    return ts_key(text)


#: SQLite VM steps between deadline checks (about a millisecond of work).
PROGRESS_STEPS = 10_000
#: The clock deadlines are read against (``time.monotonic``; tests replace it).
clock: Callable[[], float] = time.monotonic


class StoreDeadline(TimeoutError):
    """The source's ``deadline`` passed while a query ran; the query was interrupted."""


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class SqliteStoreSource:
    """:class:`~memfw.conversations.store.ConversationSource` over the store file."""

    def __init__(
        self,
        db: Path,
        *,
        simple_path: str | None = None,
        simple_loader: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        self.db = Path(db)
        self.simple_path = simple_path
        self.simple_loader = simple_loader
        #: Absolute ``clock()`` time after which a running query is interrupted
        #: (:class:`StoreDeadline`); ``None``: no deadline. Set per call by the
        #: owner of this source (the share's list timeout, recall's cutoff).
        self.deadline: float | None = None

    def available(self) -> bool:
        if not self.db.is_file() or self.db.is_symlink():
            return False
        try:
            with self._open() as connection:
                return REQUIRED_COLUMNS <= self._columns(connection)
        except sqlite3.Error:
            return False

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        if self.db.is_symlink():
            raise ConversationError("conversation store is a symlink")
        uri = f"file:{quote(str(self.db))}?mode=ro"
        deadline = self.deadline
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = 1")
            # Stored rows may still hold offset timestamps (written before ingest
            # normalised them): compare and order through the key, never raw text.
            connection.create_function(TS_FUNCTION, 1, ts_key, deterministic=True)
            if deadline is not None:
                # A non-zero return interrupts the running statement; the
                # connection is closed on the way out, releasing its read lock.
                connection.set_progress_handler(
                    lambda: 1 if clock() >= deadline else 0, PROGRESS_STEPS
                )
            try:
                yield connection
            except sqlite3.OperationalError as exc:
                if deadline is not None and clock() >= deadline:
                    raise StoreDeadline("conversation store deadline") from exc
                raise

    @staticmethod
    def _columns(connection: sqlite3.Connection) -> set[str]:
        rows = connection.execute(f"PRAGMA table_info({TURNS_TABLE})").fetchall()
        return {str(row["name"]) for row in rows}

    @staticmethod
    def _scope(apps: Sequence[str] | None, exclude: Sequence[str]) -> tuple[str, list[Any]] | None:
        """SQL filter for the app scope; ``None`` when the scope is empty."""

        clauses: list[str] = []
        params: list[Any] = []
        if apps is not None:
            if not apps:
                return None
            clauses.append(f"agent IN ({','.join('?' * len(apps))})")
            params.extend(apps)
        if exclude:
            clauses.append(f"agent NOT IN ({','.join('?' * len(exclude))})")
            params.extend(exclude)
        return (" AND ".join(clauses) or "1"), params

    def _session_rows(
        self, where: str, params: list[Any], having: str, limit: int, offset: int
    ) -> list[SessionInfo]:
        with self._open() as connection:
            return self._grouped_rows(connection, where, params, having, limit, offset)

    @classmethod
    def _grouped_rows(
        cls,
        connection: sqlite3.Connection,
        where: str,
        params: list[Any],
        having: str,
        limit: int,
        offset: int,
    ) -> list[SessionInfo]:
        rows = connection.execute(
            "SELECT agent, session_id, COUNT(*) AS turns, MIN(offset) AS first_offset,"
            f" MAX(offset) AS last_offset, MIN({TS_FUNCTION}(NULLIF(ts, ''))) AS started_at,"
            f" MAX({TS_FUNCTION}(NULLIF(ts, ''))) AS updated_at, MAX(cwd) AS cwd,"
            " MAX(project) AS project,"
            f" MAX(origin) AS origin FROM {TURNS_TABLE} WHERE {where}"
            f" GROUP BY agent, session_id {having}"
            " ORDER BY updated_at DESC, agent, session_id LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return cls._infos(rows)

    @classmethod
    def _summary_rows(
        cls,
        connection: sqlite3.Connection,
        where: str,
        params: list[Any],
        since_value: str | None,
        limit: int,
        offset: int,
    ) -> list[SessionInfo]:
        """The same page from ``conversation_sessions`` (one ordered index read)."""

        clause = where
        values = list(params)
        if since_value:
            clause = f"({where}) AND updated_at >= ?"
            values.append(since_value)
        rows = connection.execute(
            "SELECT agent, session_id, turns, first_offset, last_offset, started_at,"
            f" updated_at, cwd, project, origin FROM {conversation_sessions.TABLE}"
            f" WHERE {clause} ORDER BY updated_at DESC, agent, session_id LIMIT ? OFFSET ?",
            [*values, limit, offset],
        ).fetchall()
        return cls._infos(rows)

    @staticmethod
    def _infos(rows: Sequence[sqlite3.Row]) -> list[SessionInfo]:
        return [
            SessionInfo(
                app=str(row["agent"]),
                session_id=str(row["session_id"]),
                turns=int(row["turns"]),
                first_offset=int(row["first_offset"]),
                last_offset=int(row["last_offset"]),
                started_at=ts_display(row["started_at"]),
                updated_at=ts_display(row["updated_at"]),
                cwd=str(row["cwd"] or ""),
                project=str(row["project"] or ""),
                origin=str(row["origin"] or ""),
            )
            for row in rows
        ]

    def sessions(
        self,
        *,
        apps: Sequence[str] | None = None,
        exclude: Sequence[str] = (),
        since: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SessionInfo]:
        scope = self._scope(apps, exclude)
        if scope is None:
            return []
        where, params = scope
        having = ""
        since_value = _since(since)
        with self._open() as connection:
            # One read transaction: the state check and the page see one snapshot
            # (a concurrent ``sessions drop`` cannot fall between them).
            connection.execute("BEGIN")
            if conversation_sessions.usable(connection):
                return self._summary_rows(connection, where, params, since_value, limit, offset)
            if since_value:
                having = f"HAVING MAX({TS_FUNCTION}(NULLIF(ts, ''))) >= ?"
                params = [*params, since_value]
            return self._grouped_rows(connection, where, params, having, limit, offset)

    def archive_state(self, sessions: Sequence[SessionInfo]) -> dict[tuple[str, str], bool]:
        """Per ``(app, session_id)``: archived in the shape ``sessions`` reports."""

        out = {(item.app, item.session_id): False for item in sessions}
        if not out:
            return out
        with self._open() as connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (ARCHIVE_TABLE,)
            ).fetchone()
            if table is None:
                return out
            for item in sessions:
                row = connection.execute(
                    f"SELECT archived_fingerprint FROM {ARCHIVE_TABLE}"
                    " WHERE agent = ? AND session_id = ?",
                    (item.app, item.session_id),
                ).fetchone()
                mark = session_fingerprint(item.turns, item.last_offset, item.updated_at)
                out[(item.app, item.session_id)] = row is not None and str(row[0]) == mark
        return out

    def session(self, app: str, session_id: str) -> SessionInfo | None:
        rows = self._session_rows("agent = ? AND session_id = ?", [app, session_id], "", 1, 0)
        return rows[0] if rows else None

    def find_session(
        self, session_id: str, apps: Sequence[str] | None, exclude: Sequence[str] = ()
    ) -> list[SessionInfo]:
        scope = self._scope(apps, exclude)
        if scope is None:
            return []
        where, params = scope
        return self._session_rows(f"session_id = ? AND {where}", [session_id, *params], "", 20, 0)

    @staticmethod
    def _turn(row: sqlite3.Row) -> Turn:
        if int(row["withheld"] or 0):
            # The store kept no text for it: report the turn, never its content.
            return Turn(
                app=str(row["agent"]),
                session_id=str(row["session_id"]),
                offset=int(row["offset"]),
                turn=int(row["turn"]),
                role=str(row["role"] or ""),
                ts=ts_display(ts_key(str(row["ts"] or ""))),
                text="",
                withheld=True,
            )
        try:
            calls_raw = json.loads(row["tool_calls"] or "[]")
        except ValueError:
            calls_raw = []
        calls = tuple(
            {"name": str(item.get("name") or ""), "summary": str(item.get("summary") or "")}
            for item in calls_raw
            if isinstance(item, dict)
        )
        return Turn(
            app=str(row["agent"]),
            session_id=str(row["session_id"]),
            offset=int(row["offset"]),
            turn=int(row["turn"]),
            role=str(row["role"] or ""),
            ts=ts_display(ts_key(str(row["ts"] or ""))),
            text=str(row["text"] or ""),
            tool_calls=calls,
        )

    def turns(self, app: str, session_id: str, *, start: int = 0, limit: int = 200) -> list[Turn]:
        with self._open() as connection:
            rows = connection.execute(
                "SELECT agent, session_id, offset, turn, role, ts, text, tool_calls, withheld"
                f" FROM {TURNS_TABLE} WHERE agent = ? AND session_id = ?"
                " ORDER BY offset LIMIT ? OFFSET ?",
                (app, session_id, max(0, limit), max(0, start)),
            ).fetchall()
        return [self._turn(row) for row in rows]

    def search(
        self,
        query: str,
        *,
        apps: Sequence[str] | None = None,
        exclude: Sequence[str] = (),
        since: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[Turn]:
        plan = plan_conversation_query(
            query,
            max_terms=MAX_TERMS,
            path=self.simple_path,
            loader=self.simple_loader,
        )
        if not plan.terms:
            return []
        scope = self._scope(apps, exclude)
        if scope is None:
            return []
        where, scope_params = scope
        since_value = _since(since)
        since_clause = f"{TS_FUNCTION}(ts) >= ?" if since_value else None

        with self._open() as connection:
            if plan.has_cjk and plan.tokenizer == "simple":
                fts_rows = search_with_simple_fts(
                    self.db,
                    connection,
                    plan,
                    where_scope=where,
                    scope_params=scope_params,
                    since_clause=since_clause,
                    since_value=since_value,
                    ts_key_fn=ts_key,
                    limit=limit,
                    offset=offset,
                    simple_path=self.simple_path,
                    simple_loader=self.simple_loader,
                )
                if fts_rows is not None:
                    return [self._turn(row) for row in fts_rows]

            base_clauses = [where, "withheld = 0", "text != ''"]
            base_params: list[Any] = [*scope_params]
            if since_clause and since_value is not None:
                base_clauses.append(since_clause)
                base_params.append(since_value)

            and_clauses = [*base_clauses, *(r"text LIKE ? ESCAPE '\'" for _ in plan.terms)]
            and_params = [*base_params, *(_like(term) for term in plan.terms)]
            if not plan.has_cjk or len(plan.terms) == 1:
                rows = connection.execute(
                    "SELECT agent, session_id, offset, turn, role, ts, text, tool_calls, withheld"
                    f" FROM {TURNS_TABLE} WHERE {' AND '.join(and_clauses)}"
                    f" ORDER BY {TS_FUNCTION}(ts) DESC, agent, session_id, offset"
                    " LIMIT ? OFFSET ?",
                    [*and_params, limit, offset],
                ).fetchall()
                return [self._turn(row) for row in rows]

            has_all = connection.execute(
                f"SELECT 1 FROM {TURNS_TABLE} WHERE {' AND '.join(and_clauses)} LIMIT 1",
                and_params,
            ).fetchone()
            if has_all is not None:
                rows = connection.execute(
                    "SELECT agent, session_id, offset, turn, role, ts, text, tool_calls, withheld"
                    f" FROM {TURNS_TABLE} WHERE {' AND '.join(and_clauses)}"
                    f" ORDER BY {TS_FUNCTION}(ts) DESC, agent, session_id, offset"
                    " LIMIT ? OFFSET ?",
                    [*and_params, limit, offset],
                ).fetchall()
                return [self._turn(row) for row in rows]

            like_params = [_like(term) for term in plan.terms]
            coverage_expr = " + ".join(
                r"(CASE WHEN text LIKE ? ESCAPE '\' THEN 1 ELSE 0 END)" for _ in plan.terms
            )
            or_clause = "(" + " OR ".join(r"text LIKE ? ESCAPE '\'" for _ in plan.terms) + ")"
            rows = connection.execute(
                "SELECT agent, session_id, offset, turn, role, ts, text, tool_calls, withheld,"
                f" ({coverage_expr}) AS _coverage"
                f" FROM {TURNS_TABLE} WHERE {' AND '.join(base_clauses)} AND {or_clause}"
                f" ORDER BY _coverage DESC, {TS_FUNCTION}(ts) DESC, agent, session_id, offset"
                " LIMIT ? OFFSET ?",
                [*like_params, *base_params, *like_params, limit, offset],
            ).fetchall()
        return [self._turn(row) for row in rows]


# -- ingest -----------------------------------------------------------------------

Ingestor = Callable[[], dict[str, Any]]
"""Run one incremental ingest; return counts only (never text or paths)."""

STORE_MODULE = "memfw.history.conversations"
SOURCES_MODULE = "memfw.history.sources"


def store_ingestor(
    config: Mapping[str, Any] | None,
    db: Path,
    *,
    skip_apps: Sequence[str] = (),
    settled_minutes: float | None = None,
) -> Ingestor:
    """An ingestor that drives the store module the way ``memfw history ingest`` does.

    Every registered reader is ingested from its existing roots (the
    interactive home plus every Worker home, ``store_roots``) through
    ``ConversationStore.ingest``, with the store's own opt-out
    (``conversation_optout``: agents, cwd globs, marker files) applied.
    ``skip_apps`` are added to that opt-out: the store then also forgets what
    it held for them, exactly as for a configured opt-out. Names are compared
    with each reader's canonical name, so an alias cannot bypass them.
    ``settled_minutes`` runs a settled ingest (``history ingest
    --settled-minutes``): active sessions stay out of the store.
    """

    def run() -> dict[str, Any]:
        try:
            store_module = importlib.import_module(STORE_MODULE)
            sources_module = importlib.import_module(SOURCES_MODULE)
        except ImportError:
            return {"status": "unavailable", "reason": "store_module_missing"}
        readers = getattr(sources_module, "READERS", None)
        store_roots = getattr(sources_module, "store_roots", None)
        store_type = getattr(store_module, "ConversationStore", None)
        optout_type = getattr(store_module, "OptOut", None)
        if (
            not isinstance(readers, Mapping)
            or not callable(store_roots)
            or store_type is None
            or optout_type is None
        ):
            return {"status": "unavailable", "reason": "store_api_mismatch"}
        skip = {str(app).strip().lower() for app in skip_apps if str(app).strip()}
        try:
            optout = optout_type.from_config(dict(config or {}))
        except Exception as exc:  # a bad opt-out section: report the kind only
            return {"status": "error", "error": type(exc).__name__}
        if skip:
            optout = dataclasses.replace(optout, agents=frozenset(optout.agents) | skip)
        store = store_type(db, optout=optout)
        report: dict[str, Any] = {"status": "ok", "agents": {}}
        for reader in readers.values():
            agent = str(getattr(reader, "agent", "") or "")[:64]
            if not agent:
                continue
            try:
                roots = [] if agent in optout.agents else list(store_roots(reader))
                if settled_minutes is None:
                    counts = store.ingest(reader, roots)
                else:
                    counts = store.ingest(reader, roots, settled_minutes=settled_minutes)
            except Exception as exc:  # report the kind only: messages may hold paths
                report["agents"][agent] = {"status": "error", "error": type(exc).__name__}
                continue
            as_dict = counts.as_dict() if hasattr(counts, "as_dict") else {}
            numbers = {
                key: value
                for key, value in as_dict.items()
                if isinstance(value, int) and not isinstance(value, bool)
            }
            if agent in optout.agents or as_dict.get("opted_out") is True:
                report["agents"][agent] = {"status": "opted_out", **numbers}
                continue
            report["agents"][agent] = {"status": "ok", "roots": len(roots), **numbers}
        return report

    return run
