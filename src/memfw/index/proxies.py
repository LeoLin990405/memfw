"""``proxy_segments``: the disposable full-text index over attachment proxies (MM2b).

A separate SQLite file **outside the vault**,
``~/.local/share/memfw/proxy_index/<vault key>.sqlite3``
(``memfw.core.local_data.projection_file``, directory 0700, file 0600), never
the memory index: memory search, the HTTP read-only service and every memory
export keep reading ``index.sqlite3`` alone, so they can never return proxy
text. Being outside the vault, it is not hashed by the transaction
fingerprint, not counted in the vault's size, not copied by vault snapshots
(``memfw eval context``), and it can be rebuilt from a read-only vault without
the vault's write lock. A ``proxy_index.sqlite3`` an earlier build left in the
vault root is never read, written or deleted (it can be removed by hand). The
table uses the memory index's tokenizer choice (FTS5 trigram when SQLite has
it, else jieba segments in unicode61) and the same query terms, including the
two-character ``instr`` fallback on a trigram index.

Each row is one segment of an **active** proxy (not superseded) of a
committed, readable, **active** attachment (not detached, missing or purged:
``attachment_state_map``) whose retention has not ended, with the
segment's canonical locator, the proxy's kind and coverage, the tenant
(attachments belong to the vault's default tenant ``""``) and the effective
privacy level (the strictest of the proxy's and the attachment's). Search
filters by tenant and clearance in SQL; callers re-check every hit against the
proxy file and the attachment record before returning text.

The index records the vault identity (``memfw.core.local_data.vault_identity``:
resolved path, ``vault_id``, first event hash) and a fingerprint of the vault
id and the attachment and proxy events it was built from; a file from another
vault (deleted and re-created at the same path) is never used.
:meth:`ProxyIndex.is_current` compares both with the vault, and
:func:`ensure_proxy_index` rebuilds when they differ. The fingerprint
is taken *before* the vault is read, so a write that lands during a rebuild
leaves the new file stale and the next call rebuilds again; it is taken again
*after* the file is in place, and a changed log deletes the new file (a purge
that ran meanwhile may already have dropped the index, and the new file could
hold its text). Temporary databases may be prepared in parallel; publication
and cleanup of a superseded build share one inter-process lock. A generation
change after rename, with the event fingerprint unchanged, moves that file
back to a request-private path under the same lock; the shared index is not
published. It is never
built on a vault without proxies.

:func:`drop_proxy_index` deletes the file (``attach purge`` must call it, so
purged text leaves no copy), and :func:`proxy_index_residue` counts what it
still holds for one attachment (for the purge residue check).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final

from filelock import FileLock, Timeout

from ..attachments.proxies import (
    PROXY_INDEX_KIND,
    ProxyRecord,
    drop_proxy_index_file,
    orphan_private_sidecars,
    private_index_in_use,
    private_index_paths,
    proxy_index_file,
    proxy_log,
    refresh_private_index_lease,
    register_live_private_index,
    release_live_private_index,
)
from ..attachments.records import AttachmentRecord
from ..core.errors import IntegrityError, MemfwError, NotFoundError
from ..core.local_data import VaultIdentity, ensure_private_dir, vault_identity
from ..core.models import ATTACHMENT_EVENT_KINDS, Event, EventKind
from ..core.repository import Repository
from ..core.vault_yaml import VaultYamlSnapshot
from ..ports.fts import run_fts_match
from ..ports.vault_yaml_io import inspect_generation
from .fts_terms import (
    fts_query_from_terms,
    jieba_segmenter,
    query_terms,
    short_terms_clause,
    split_short_terms,
)

#: The ``memfw.core.local_data`` kind: ``~/.local/share/memfw/proxy_index/<key>.sqlite3``.
#: Where MM2b's first draft put the index (the vault root). Never read or deleted.
LEGACY_PROXY_INDEX_NAME: Final = "proxy_index.sqlite3"
PROXY_INDEX_SCHEMA_VERSION: Final = 2
_PROXY_KINDS: Final = frozenset({EventKind.PROXY_ADD, EventKind.PROXY_SUPERSEDE})


def proxy_index_path(repository: Repository | Path, *, home: Path | None = None) -> Path:
    """The vault's proxy index: outside it, under the home directory."""

    root = repository if isinstance(repository, Path) else repository.root
    return proxy_index_file(root, home=home)


def drop_proxy_index(repository: Repository | Path, *, home: Path | None = None) -> bool:
    """Delete the vault's proxy index (and SQLite side files); ``True`` when one existed.

    ``attach purge`` does this (``memfw.attachments.proxies.
    remove_attachment_proxies``) so no index page keeps purged text; the next
    search rebuilds from the remaining proxies.
    """

    root = repository if isinstance(repository, Path) else repository.root
    return drop_proxy_index_file(root, home=home)


def proxy_index_residue(
    repository: Repository | Path, attachment_id: str, *, home: Path | None = None
) -> int:
    """Rows the proxy index holds for ``attachment_id`` (0 without an index).

    Counts both tables, so a residue check after a purge sees a stale row in
    either. An unreadable index counts as one row (it must be dropped).
    """

    path = proxy_index_path(repository, home=home)
    total = _proxy_index_residue_at(path, attachment_id) if path.is_file() else 0
    for private in private_index_paths(path):
        if private.is_file() and not private_index_in_use(private):
            total += _proxy_index_residue_at(private, attachment_id)
    for sidecar in orphan_private_sidecars(path):
        total += _proxy_index_residue_at(sidecar, attachment_id)
    return total


def _proxy_index_residue_at(path: Path, attachment_id: str) -> int:
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
            rows = connection.execute(
                "SELECT COUNT(*) FROM segment_rows WHERE attachment_id = ?", (attachment_id,)
            ).fetchone()[0]
            prefixes = [
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT proxy_id FROM segment_rows WHERE attachment_id = ?",
                    (attachment_id,),
                )
            ]
            fts = 0
            for proxy_id in prefixes:
                prefix = f"{proxy_id}:"
                fts += connection.execute(
                    "SELECT COUNT(*) FROM proxy_segments WHERE substr(ref, 1, ?) = ?",
                    (len(prefix), prefix),
                ).fetchone()[0]
    except sqlite3.DatabaseError:
        return 1
    return int(rows) + int(fts)


def _active_attachments(repository: Repository) -> Callable[[str], bool]:
    """Which attachments are active: not detached, missing or purged (MM1b states)."""

    states = repository.attachment_state_map()

    def active(attachment_id: str) -> bool:
        state = states.get(attachment_id)
        return state is not None and state.label == "active"

    return active


def attachment_active(repository: Repository, attachment_id: str) -> bool:
    """One attachment's state (see :func:`_active_attachments`)."""

    return _active_attachments(repository)(attachment_id)


def _vault_id(repository: Repository) -> str:
    try:
        value = repository.read_config().get("vault_id")
    except (MemfwError, OSError, ValueError):
        return ""
    return value if isinstance(value, str) else ""


def proxy_fingerprint(events: Iterable[Event], *, vault_id: str = "") -> str:
    """Hash of the vault id and every attachment and proxy event (kind, id, hashes, by)."""

    digest = hashlib.sha256()
    digest.update(vault_id.encode() + b"\n")
    for event in events:
        if event.kind in ATTACHMENT_EVENT_KINDS or event.kind in _PROXY_KINDS:
            item = [
                event.kind.value,
                event.memory_id,
                event.before_hash,
                event.after_hash,
                event.details.get("by"),
            ]
            digest.update(json.dumps(item).encode())
            digest.update(b"\n")
    return digest.hexdigest()


def retention_ended(record: AttachmentRecord, today: date) -> bool:
    """``until:<date>`` retention ends after that day (design 2: no longer searchable)."""

    if not record.retention.startswith("until:"):
        return False
    return date.fromisoformat(record.retention.split(":", 1)[1]) < today


def _supports_trigram() -> bool:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(value, tokenize='trigram')")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()


@dataclass(frozen=True)
class SegmentHit:
    """One indexed segment that matched (no text: callers read it from the proxy file)."""

    ref: str
    proxy_id: str
    n: int
    attachment_id: str
    kind: str
    locator: str
    coverage: str
    privacy: str
    score: float


def active_proxies(
    repository: Repository, *, today: date
) -> list[tuple[ProxyRecord, AttachmentRecord]]:
    """Active, readable proxies of committed, readable, retained attachments.

    A proxy or attachment that cannot be read (missing, modified, invalid) or
    whose sha256 no longer matches is left out: fail closed.
    """

    attachments: dict[str, AttachmentRecord | None] = {}
    rows: list[tuple[ProxyRecord, AttachmentRecord]] = []
    active = _active_attachments(repository)
    for _proxy_id, record, _by in repository.proxy_records():
        if not isinstance(record, ProxyRecord):
            continue
        owner = record.attachment_id
        if not active(owner):
            continue
        if owner not in attachments:
            try:
                attachments[owner] = repository.get_attachment(owner)
            except (IntegrityError, NotFoundError):
                attachments[owner] = None
        attachment = attachments[owner]
        if attachment is None or attachment.sha256 != record.source_sha256:
            continue
        if retention_ended(attachment, today):
            continue
        rows.append((record, attachment))
    return rows


class ProxyIndex:
    """The ``proxy_segments`` SQLite file of one vault."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.ephemeral: Path | None = None

    def serving_path(self) -> Path:
        """The shared index, or this request's unpublished temporary index."""

        return self.ephemeral if self.ephemeral is not None else self.path

    def discard_ephemeral(self) -> None:
        """Delete the unpublished temporary index, if this request still holds one.

        A failed delete keeps the path for a later purge, recover, or search.
        """

        temporary = self.ephemeral
        self.ephemeral = None
        if temporary is None:
            return
        release_live_private_index(temporary)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            # The request is over. The next cleanup can retry this file.
            return

    def meta(self) -> dict[str, str] | None:
        """The ``proxy_meta`` rows; ``None`` without a readable current-schema file."""

        if not self.path.is_file():
            return None
        try:
            with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version != PROXY_INDEX_SCHEMA_VERSION:
                    return None
                rows = connection.execute("SELECT key, value FROM proxy_meta").fetchall()
        except sqlite3.DatabaseError:
            return None
        return {str(key): str(value) for key, value in rows}

    def fingerprint(self) -> str | None:
        meta = self.meta()
        return None if meta is None else meta.get("fingerprint")

    def is_current(
        self,
        events: Iterable[Event],
        *,
        today: date,
        vault_id: str = "",
        identity: VaultIdentity | None = None,
    ) -> bool:
        """Built from this log (and, with ``identity``, from this very vault)."""

        meta = self.meta()
        if meta is None:
            return False
        if identity is not None and not identity.matches(meta):
            return False
        expected = _built_for(proxy_fingerprint(events, vault_id=vault_id), today)
        return meta.get("fingerprint") == expected

    def rebuild(
        self, repository: Repository, *, today: date, vault_yaml: VaultYamlSnapshot | None = None,
    ) -> int:
        """Write a complete replacement (no vault lock); returns the segment count.

        The fingerprint is read before the proxies: a write that lands while
        this runs makes the stored fingerprint stale, so the next call
        rebuilds again. The file is created 0600 in a 0700 directory and
        replaces the old one atomically; the vault is only read. Afterwards
        the fingerprint is read again: when the log moved meanwhile (an
        ``attach purge`` may already have dropped the index), the new file and
        its SQLite side files are deleted and 0 is returned, so a rebuild can
        never write back text a purge removed.
        """

        self.discard_ephemeral()
        temporary = self.path.with_name(f".{self.path.name}.{secrets.token_hex(8)}.tmp")
        # The identity and the fingerprint are read before the proxies.
        config = None if vault_yaml is None else vault_yaml.checked_config() or {}
        identity = vault_identity(repository, config=config)
        fingerprint = _built_for(
            proxy_fingerprint(repository.events(), vault_id=identity.vault_id), today
        )

        def events_current() -> bool:
            current_id = _vault_id(repository) if vault_yaml is None else identity.vault_id
            current = proxy_fingerprint(repository.events(), vault_id=current_id)
            return _built_for(current, today) == fingerprint

        def generation_current() -> bool:
            if vault_yaml is None:
                return True
            return inspect_generation(repository.root) == (vault_yaml.generation, "")

        rows = active_proxies(repository, today=today)
        tokenizer = "trigram" if _supports_trigram() else "unicode61"
        segment: Callable[[str], list[str]] | None = (
            None if tokenizer == "trigram" else jieba_segmenter()
        )
        ensure_private_dir(self.path.parent, vault_root=repository.root)
        connection: sqlite3.Connection | None = None
        private_held: Path | None = None
        try:
            # The ``.live`` mark exists before the SQLite name. Another process's
            # search can otherwise unlink an open temp: on macOS that removes the
            # directory entry, and the later replace fails. A lost claim stops
            # this build instead of taking the other process's file.
            if not register_live_private_index(temporary):
                raise RuntimeError("proxy_index_lease_lost")
            os.close(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            connection = sqlite3.connect(temporary)
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute(
                "CREATE TABLE proxy_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE segment_rows (ref TEXT PRIMARY KEY, proxy_id TEXT NOT NULL, "
                "n INTEGER NOT NULL, attachment_id TEXT NOT NULL, kind TEXT NOT NULL, "
                "locator TEXT NOT NULL, coverage TEXT NOT NULL, tenant TEXT NOT NULL, "
                "privacy TEXT NOT NULL, text TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE VIRTUAL TABLE proxy_segments USING "
                f"fts5(ref UNINDEXED, text, tokenize='{tokenizer}')"
            )
            count = 0
            lease_beat = time.monotonic()
            for record, attachment in rows:
                level = record.effective_level(attachment)
                for index, item in enumerate(record.segments, start=1):
                    ref = f"{record.id}:{index}"
                    connection.execute(
                        "INSERT INTO segment_rows VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            ref,
                            record.id,
                            index,
                            record.attachment_id,
                            record.kind,
                            item.locator.fragment(),
                            record.coverage.status,
                            "",
                            level,
                            item.text,
                        ),
                    )
                    searchable = item.text if segment is None else " ".join(segment(item.text))
                    connection.execute(
                        "INSERT INTO proxy_segments (ref, text) VALUES (?,?)", (ref, searchable)
                    )
                    count += 1
                    now = time.monotonic()
                    if now - lease_beat >= 30:
                        refresh_private_index_lease(temporary)
                        lease_beat = now
            connection.executemany(
                "INSERT INTO proxy_meta VALUES (?,?)",
                [
                    ("fingerprint", fingerprint),
                    ("tokenizer", tokenizer),
                    *identity.meta().items(),
                ],
            )
            connection.execute(f"PRAGMA user_version = {PROXY_INDEX_SCHEMA_VERSION}")
            connection.commit()
            connection.close()
            connection = None
            os.chmod(temporary, 0o600)
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            # Builders prepare separate SQLite files. Only publication is serialized:
            # a superseded builder must finish its cleanup before its successor renames.
            # Refresh while waiting so a long lock queue cannot expire the mark.
            while True:
                refresh_private_index_lease(temporary)
                try:
                    with FileLock(f"{self.path}.publish.lock", timeout=30, mode=0o600):
                        refresh_private_index_lease(temporary)
                        events_ok = events_current()
                        generation_ok = generation_current()
                        if events_ok and generation_ok:
                            os.replace(temporary, self.path)
                            release_live_private_index(temporary)
                            if events_current() and generation_current():
                                return count
                            if events_current() and vault_yaml is not None and count > 0:
                                # The YAML generation moved after rename. The events did
                                # not, so answer this request from a private file and
                                # do not leave that generation on the shared path.
                                private = self.path.with_name(
                                    f".{self.path.name}.{secrets.token_hex(8)}.private"
                                )
                                if not register_live_private_index(private):
                                    raise RuntimeError("proxy_index_lease_lost")
                                private_held = private
                                os.replace(self.path, private)
                                self.ephemeral = private
                                private_held = None
                                return count
                            # Purge appends its event before dropping the index. A purge
                            # between the first check and rename must not leave its text
                            # behind.
                            for suffix in ("", "-wal", "-shm", "-journal"):
                                Path(f"{self.path}{suffix}").unlink(missing_ok=True)
                            return 0
                        # The accepted request's YAML moved, but the events did not.
                        # Answer from the temporary index and leave the shared file alone.
                        if events_ok and vault_yaml is not None and count > 0:
                            if not register_live_private_index(temporary):
                                raise RuntimeError("proxy_index_lease_lost")
                            self.ephemeral = temporary
                            return count
                        release_live_private_index(temporary)
                        temporary.unlink()
                        return 0
                except Timeout:
                    continue
        except BaseException:
            if connection is not None:
                connection.close()
            self.discard_ephemeral()
            release_live_private_index(temporary)
            temporary.unlink(missing_ok=True)
            if private_held is not None:
                release_live_private_index(private_held)
            raise

    def search(
        self,
        query: str,
        *,
        tenant: str,
        clearance: frozenset[str] | None,
        limit: int,
    ) -> list[SegmentHit]:
        """Matching segments in this tenant whose level the clearance admits, best first."""

        needle = query.strip()
        path = self.serving_path()
        if not needle or limit < 1 or not path.is_file():
            return []
        if clearance is not None:
            levels = sorted(level for level in clearance if level != "unknown")
            if not levels:
                return []
            where = "r.tenant = ? AND r.privacy IN (" + ",".join("?" * len(levels)) + ")"
            params: list[Any] = [tenant, *levels]
        else:
            where, params = "r.tenant = ?", [tenant]
        columns = (
            "r.ref, r.proxy_id, r.n, r.attachment_id, r.kind, r.locator, r.coverage, r.privacy"
        )
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
            tokenizer = str(
                connection.execute("SELECT value FROM proxy_meta WHERE key='tokenizer'").fetchone()[
                    0
                ]
            )
            found: list[SegmentHit] = []
            seen: set[str] = set()

            def add(rows: Iterable[tuple[Any, ...]], score: Callable[[Any], float]) -> None:
                for row in rows:
                    if row[0] in seen or len(found) >= limit:
                        continue
                    seen.add(str(row[0]))
                    found.append(
                        SegmentHit(
                            ref=str(row[0]),
                            proxy_id=str(row[1]),
                            n=int(row[2]),
                            attachment_id=str(row[3]),
                            kind=str(row[4]),
                            locator=str(row[5]),
                            coverage=str(row[6]),
                            privacy=str(row[7]),
                            score=score(row),
                        )
                    )

            if tokenizer == "trigram" and len(needle) == 2:
                rows = connection.execute(
                    f"SELECT {columns} FROM segment_rows AS r WHERE {where} "
                    "AND instr(lower(r.text), lower(?)) > 0 ORDER BY r.ref LIMIT ?",
                    [*params, needle, limit],
                )
                add(rows, lambda _row: 1.0)
                return found
            long_terms, short_terms = split_short_terms(query_terms(needle, tokenizer), tokenizer)
            match = fts_query_from_terms(long_terms)
            if match is not None:
                sql = (
                    f"SELECT {columns}, bm25(proxy_segments) FROM proxy_segments AS f "
                    f"JOIN segment_rows AS r ON r.ref = f.ref WHERE proxy_segments MATCH ? "
                    f"AND {where} ORDER BY bm25(proxy_segments), r.ref LIMIT ?"
                )
                cursor = run_fts_match(
                    match,
                    lambda expr: connection.execute(sql, [expr, *params, limit]),
                )
                if cursor is not None:
                    add(cursor, lambda row: -float(row[8]))
            if short_terms and len(found) < limit:
                clause, short_params = short_terms_clause(["r.text"], short_terms)
                rows = connection.execute(
                    f"SELECT {columns} FROM segment_rows AS r WHERE {where} AND {clause} "
                    "ORDER BY r.ref",
                    [*params, *short_params],
                )
                add(rows, lambda _row: 0.0)
            return found


def _built_for(fingerprint: str, today: date) -> str:
    # Retention ends by date, so the same log is a new index on a new day.
    return f"{fingerprint}:{today.isoformat()}"


def ensure_proxy_index(
    repository: Repository, *, now: datetime, home: Path | None = None,
    vault_yaml: VaultYamlSnapshot | None = None,
) -> ProxyIndex | None:
    """The vault's proxy index, rebuilt when stale; ``None`` when the vault has no proxies.

    A vault without a ``proxy_add`` event never gets an index file. Works on a
    read-only vault (the index lives under the home directory).
    """

    events = repository.events()
    if not proxy_log(events).committed:
        return None
    index = ProxyIndex(proxy_index_path(repository, home=home))
    today = now.date()
    config = None if vault_yaml is None else vault_yaml.checked_config() or {}
    identity = vault_identity(repository, config=config)
    if not index.is_current(events, today=today, vault_id=identity.vault_id, identity=identity):
        count = index.rebuild(repository, today=today, vault_yaml=vault_yaml)
        if index.ephemeral is not None:
            return index
        if vault_yaml is not None and not count and not index.is_current(
            events, today=today, vault_id=identity.vault_id, identity=identity,
        ):
            # A superseded build may leave an older, unrelated projection at this path.
            return None
    return index


__all__ = [
    "LEGACY_PROXY_INDEX_NAME",
    "PROXY_INDEX_KIND",
    "PROXY_INDEX_SCHEMA_VERSION",
    "ProxyIndex",
    "SegmentHit",
    "active_proxies",
    "attachment_active",
    "drop_proxy_index",
    "ensure_proxy_index",
    "proxy_fingerprint",
    "proxy_index_path",
    "proxy_index_residue",
    "retention_ended",
]
