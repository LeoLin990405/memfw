"""Disposable SQLite FTS5 projection over current Markdown memories."""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import tarfile
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

from .. import searchable as _searchable
from ..core.errors import IntegrityError
from ..core.models import MemoryDocument
from ..core.repository import Repository
from ..ports.fts import run_fts_match
from ..searchable import is_change_event, verify_searchable_accounting
from .fts_terms import (
    fts_match,
    fts_query_from_terms,
    jieba_segmenter,
    query_terms,
    short_terms_clause,
    split_short_terms,
)

_ORIG_VERIFY_SEARCHABLE_ACCOUNTING = verify_searchable_accounting


def _verify_searchable_accounting(
    *,
    memory_documents: int,
    change_event_documents: int,
    vault_documents_considered: int,
) -> dict[str, int]:
    """Verify rebuild accounting, honoring monkeypatches on index or searchable."""

    verifier = verify_searchable_accounting
    if (
        verifier is _ORIG_VERIFY_SEARCHABLE_ACCOUNTING
        and _searchable.verify_searchable_accounting is not _ORIG_VERIFY_SEARCHABLE_ACCOUNTING
    ):
        verifier = _searchable.verify_searchable_accounting
    return verifier(
        memory_documents=memory_documents,
        change_event_documents=change_event_documents,
        vault_documents_considered=vault_documents_considered,
    )

_ROW_COLUMNS = (
    "id",
    "title",
    "body",
    "layer",
    "tier",
    "source",
    "provenance",
    "anchor",
    "tags",
    "version",
    "summary",
    "is_stub",
    "archive_ref",
    "archived_hash",
    "created_at",
    "updated_at",
)
_SEARCH_COLUMNS = ("title", "body", "summary", "tags")
_TOKENIZER = Literal["trigram", "unicode61"]

#: Tables every index this version writes carries. An index written by an
#: earlier version lacks ``memory_temporal`` (and possibly ``memory_access``),
#: and a query against it fails with ``no such table``. The index is a
#: disposable projection, so a stale schema is rebuilt, never read in place.
_INDEX_TABLES = frozenset({"memory_rows", "memory_temporal", "memory_access", "memory_fts"})

#: Schema generation of the disposable index, stored in ``PRAGMA user_version``.
#: Checking table *names* alone misses a future column change, which would keep
#: ``schema_is_current`` answering True on an index this version cannot read
#: correctly. Bump this when a table's columns change: every older file then
#: reads as stale and is rebuilt on first use. 1 is the first generation that
#: wrote ``memory_temporal``/``memory_access`` (2026-11), and 0 is what an index
#: from an even older memfw carries.
_INDEX_SCHEMA_VERSION = 2


def _supports_trigram(connect: Callable[..., Any] | None = None) -> bool:
    """Probe SQLite FTS5 trigram support without touching a vault or index file."""

    connector = connect or sqlite3.connect
    connection = connector(":memory:")
    try:
        connection.execute(
            "CREATE VIRTUAL TABLE trigram_probe USING fts5(value, tokenize='trigram')"
        )
        connection.execute("DROP TABLE trigram_probe")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()


def _jieba() -> Callable[[str], list[str]]:
    return jieba_segmenter()


def _match_text(needle: str, tokenizer: _TOKENIZER) -> str | None:
    """Quoted-term OR used by both ``search`` entry points.

    ``fts_match`` builds the terms for either tokenizer; the HTTP readonly
    service uses the same function for a unicode61 index. Either way the
    match is an OR, not one phrase.
    """

    return fts_match(needle, tokenizer)


def _tokenize(text: str, tokenizer: _TOKENIZER, segment: Callable[[str], list[str]] | None) -> str:
    if tokenizer == "trigram":
        return text
    if segment is None:
        raise RuntimeError("unicode61 fallback requires jieba tokenization")
    return " ".join(segment(text))


def _row(document: MemoryDocument) -> tuple[object, ...]:
    return (
        document.id,
        document.title,
        document.body,
        document.layer.value,
        document.tier.value,
        document.source,
        document.provenance,
        document.anchor or "",
        " ".join(document.tags),
        document.version,
        document.summary,
        int(document.is_stub),
        document.archive_ref or "",
        document.archived_hash or "",
        document.created_at.isoformat(),
        document.updated_at.isoformat(),
    )


def _create_schema(connection: sqlite3.Connection, tokenizer: _TOKENIZER) -> None:
    connection.execute(
        "CREATE TABLE memory_rows ("
        "id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, "
        "search_body TEXT NOT NULL DEFAULT '', layer TEXT NOT NULL, "
        "tier TEXT NOT NULL, source TEXT NOT NULL, provenance TEXT NOT NULL, anchor TEXT NOT NULL, "
        "tags TEXT NOT NULL, version INTEGER NOT NULL, summary TEXT NOT NULL, "
        "is_stub INTEGER NOT NULL, "
        "archive_ref TEXT NOT NULL, archived_hash TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE memory_temporal ("
        "id TEXT PRIMARY KEY, valid_from TEXT NOT NULL DEFAULT '', "
        "valid_to TEXT NOT NULL DEFAULT '', superseded_by TEXT NOT NULL DEFAULT '')"
    )
    connection.execute(
        "CREATE TABLE memory_access (id TEXT PRIMARY KEY, tenant TEXT NOT NULL, memory_type TEXT)"
    )
    connection.execute(
        "CREATE VIRTUAL TABLE memory_fts USING fts5("
        "id UNINDEXED, title, body, summary, tags, tokenize='" + tokenizer + "')"
    )
    connection.execute(f"PRAGMA user_version = {_INDEX_SCHEMA_VERSION:d}")


def _insert_documents(
    connection: sqlite3.Connection,
    documents: Iterable[MemoryDocument],
    tokenizer: _TOKENIZER,
    segment: Callable[[str], list[str]] | None,
    searchable_bodies: dict[str, str] | None = None,
) -> int:
    row_placeholders = ",".join("?" for _ in _ROW_COLUMNS)
    row_sql = f"INSERT INTO memory_rows ({','.join(_ROW_COLUMNS)}) VALUES ({row_placeholders})"
    fts_sql = "INSERT INTO memory_fts (id,title,body,summary,tags) VALUES (?,?,?,?,?)"
    count = 0
    for document in sorted(documents, key=lambda item: item.id):
        effective_body = (
            searchable_bodies.get(document.id, document.body)
            if searchable_bodies is not None
            else document.body
            if not document.is_stub
            else document.summary
        )
        row_values = list(_row(document))
        connection.execute(row_sql, tuple(row_values))
        # Preserve the public raw row contract (cold stubs have an empty body)
        # while keeping a separately verified search projection for retrieval.
        connection.execute(
            "UPDATE memory_rows SET search_body=? WHERE id=?",
            (effective_body, document.id),
        )
        connection.execute(
            "INSERT OR REPLACE INTO memory_temporal"
            "(id,valid_from,valid_to,superseded_by) VALUES (?,?,?,?)",
            (
                document.id,
                document.valid_from.isoformat() if document.valid_from else "",
                document.valid_to.isoformat() if document.valid_to else "",
                document.superseded_by or "",
            ),
        )
        connection.execute(
            "INSERT INTO memory_access (id, tenant, memory_type) VALUES (?,?,?)",
            (document.id, document.tenant, document.type),
        )
        fts_values = (
            document.id,
            _tokenize(document.title, tokenizer, segment),
            _tokenize(effective_body, tokenizer, segment),
            _tokenize(document.summary, tokenizer, segment),
            _tokenize(" ".join(document.tags), tokenizer, segment),
        )
        connection.execute(fts_sql, fts_values)
        count += 1
    return count


def _load_rebuild_tombstones() -> dict[str, Any] | None:
    """Load one active-tombstone snapshot for an opted-in rebuild, or fail closed."""

    database = os.environ.get("MEMFW_CATALOG_DB")
    if os.environ.get("MEMFW_CATALOG_ADMIT_FTS") != "1" or not database:
        return None
    from ..core.catalog_admit import active_tombstones

    try:
        return active_tombstones(database)
    except (
        ImportError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError,
        UnicodeError,
    ) as exc:
        raise RuntimeError(f"catalog tombstones unreadable: {database}: {exc}") from exc


def _fts_projection_registration(
    repository: Repository,
    *,
    admitted: int,
    skipped: dict[str, int],
    tokenizer: str,
    validate: bool,
) -> tuple[Path, dict[str, Any]] | None:
    if not os.environ.get("MEMFW_CATALOG_DB"):
        return None
    from memfw_catalog.registration import configured_catalog_database, validate_projection_counts

    database = configured_catalog_database()
    if database is None:
        return None
    counts = {"admitted": admitted, "skipped": skipped}
    from ..core.catalog_admit import vault_content_head

    authority_head = vault_content_head(repository.root)
    if validate:
        validate_projection_counts(
            database,
            kind_set=("memory", "event"),
            counts=counts,
            authority_head=authority_head,
        )
    return database, {
        "name": "fts",
        "kind_set": ("memory", "event"),
        "authority_head": authority_head,
        "embedder_fingerprint": tokenizer,
        "counts": counts,
        "status": "ok",
    }


def _record_fts_projection(registration: tuple[Path, dict[str, Any]] | None) -> None:
    if registration is None:
        return
    from memfw_catalog.registration import record_projection

    database, arguments = registration
    record_projection(database, **arguments)


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


class MemoryIndex:
    """Search projection. All writes happen in ``rebuild``; ``search`` is read-only."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.last_build_report: dict[str, Any] = {}

    def schema_is_current(self, *, strict_readonly: bool = False) -> bool:
        """True when the file carries the table set and schema generation we write.

        The index is disposable, so an index built by an earlier memfw is not
        read in place: it has no ``memory_temporal``/``memory_access``
        projection and the first query would fail with ``no such table``. The
        table check alone would miss a later column change, so every index also
        records :data:`_INDEX_SCHEMA_VERSION` in ``PRAGMA user_version``; an
        index without that generation is rebuilt even when its table names
        happen to match. A missing file and a stale file both answer ``False``,
        which is the signal callers rebuild on. Any SQLite error reads as stale:
        a corrupt projection is rebuilt rather than trusted.
        """
        if strict_readonly:
            if (
                self.path.is_symlink()
                or not self.path.is_file()
                or _has_active_sqlite_sidecar(self.path)
            ):
                return False
        elif not self.path.is_file():
            return False
        try:
            with closing(self._connect_ro(strict_readonly=strict_readonly)) as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                names = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                    )
                }
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return False
        return version == _INDEX_SCHEMA_VERSION and _INDEX_TABLES <= names

    def _connect_ro(self, *, strict_readonly: bool = False) -> sqlite3.Connection:
        if strict_readonly:
            if (
                self.path.is_symlink()
                or not self.path.is_file()
                or _has_active_sqlite_sidecar(self.path)
            ):
                raise FileNotFoundError(self.path)
            uri = f"{self.path.resolve().as_uri()}?mode=ro&immutable=1"
        else:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only = ON")
        return connection

    def rebuild(self, repository: Repository) -> int:
        """Build a complete replacement under the Repository's shared file lock."""

        tombstones = _load_rebuild_tombstones()
        temporary = self.path.with_name(self.path.name + ".tmp")

        # Share the vault lock with Repository mutations. list() is read-only and the
        # reentrant lock permits rebuild to call it while holding the same file lock.
        with repository._locked():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.unlink(missing_ok=True)
            documents = repository.list()
            tombstoned = (
                sum(f"mem:{document.id}" in tombstones for document in documents)
                if tombstones is not None
                else 0
            )
            memory_documents = 0
            change_event_documents = 0
            for document in documents:
                if is_change_event(document):
                    change_event_documents += 1
                else:
                    memory_documents += 1
            vault_documents_considered = memory_documents + change_event_documents
            searchable_bodies = {
                document.id: _read_archived_body(repository, document)
                for document in documents
                if document.is_stub
            }
            tokenizer: _TOKENIZER = "trigram" if _supports_trigram() else "unicode61"
            segment = None if tokenizer == "trigram" else _jieba()
            connection: sqlite3.Connection | None = None
            try:
                connection = sqlite3.connect(temporary)
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA synchronous=FULL")
                _create_schema(connection, tokenizer)
                count = _insert_documents(
                    connection, documents, tokenizer, segment, searchable_bodies
                )
                connection.commit()
                connection.close()
                connection = None
                registration = _fts_projection_registration(
                    repository,
                    admitted=count - tombstoned,
                    skipped={"tombstone": tombstoned} if tombstoned else {},
                    tokenizer=tokenizer,
                    validate=True,
                )

                _verify_searchable_accounting(
                    memory_documents=memory_documents,
                    change_event_documents=change_event_documents,
                    vault_documents_considered=vault_documents_considered,
                )

                # The old index remains readable until the complete new database is
                # durable. The temporary file is a sibling, so os.replace is atomic.
                with temporary.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                try:
                    directory_fd = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    # Some filesystems do not support syncing directory handles.
                    pass
                _record_fts_projection(registration)
                self.last_build_report = {
                    "skipped": {"change_event": 0},
                    "indexed_documents": count,
                    "memory_documents": memory_documents,
                    "change_event_documents": change_event_documents,
                    "vault_documents_considered": vault_documents_considered,
                }
                return count
            except BaseException:
                if connection is not None:
                    connection.close()
                temporary.unlink(missing_ok=True)
                for suffix in ("-wal", "-shm"):
                    Path(f"{temporary}{suffix}").unlink(missing_ok=True)
                raise

    def remove(self, memory_id: str) -> None:
        """Drop the disposable database after a hard delete."""

        del memory_id  # A full rebuild/drop avoids residual deleted FTS pages.
        for suffix in ("", "-wal", "-shm"):
            Path(f"{self.path}{suffix}").unlink(missing_ok=True)

    def rows(self) -> list[tuple[object, ...]]:
        """Return complete raw metadata/content rows ordered by stable memory id."""

        if not self.path.is_file():
            return []
        with closing(self._connect_ro()) as connection:
            return list(
                connection.execute(
                    "SELECT " + ",".join(_ROW_COLUMNS) + " FROM memory_rows ORDER BY id"
                )
            )

    def search(self, query: str, limit: int = 20) -> list[tuple[str, str]]:
        """Return (id, title) matches without writing or warming any memory."""

        needle = query.strip()
        if not self.path.is_file() or limit <= 0 or len(needle) < 2:
            return []
        with closing(self._connect_ro()) as connection:
            tokenizer = self._tokenizer(connection)
            return _search_connection(connection, needle, tokenizer, limit)

    def search_many(
        self, queries: Iterable[str], *, limit: int = 100_000
    ) -> dict[str, list[tuple[str, str]]]:
        """Search many terms on one read-only connection.

        Queries longer than two characters use the same quoted-term OR as
        ``search``. A query with no usable term returns an empty list.
        """
        if not self.path.is_file() or limit <= 0:
            return {query: [] for query in dict.fromkeys(queries)}
        unique_queries = tuple(dict.fromkeys(queries))
        output: dict[str, list[tuple[str, str]]] = {}
        with closing(self._connect_ro()) as connection:
            tokenizer = self._tokenizer(connection)
            for query in unique_queries:
                needle = query.strip()
                if len(needle) < 2:
                    output[query] = []
                    continue
                output[query] = _search_connection(connection, needle, tokenizer, limit)
        return output

    def ranked_search(
        self,
        query: str,
        limit: int = 20,
        *,
        ranking: str = "bm25",
        candidate_ids: Iterable[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Rank indexed memories with shared BM25 or legacy per-term hit counts."""
        if limit <= 0 or not self.path.is_file():
            return []
        if ranking not in {"bm25", "count"}:
            raise ValueError("ranking must be 'bm25' or 'count'")
        with closing(self._connect_ro()) as connection:
            rows = connection.execute(
                "SELECT r.id,r.title,r.search_body,r.summary,r.tags,t.valid_to,t.superseded_by "
                "FROM memory_rows r LEFT JOIN memory_temporal t ON t.id=r.id ORDER BY r.id"
            ).fetchall()
        allowed = None if candidate_ids is None else set(candidate_ids)
        retained = [
            row
            for row in rows
            if (allowed is None or str(row[0]) in allowed)
            and str(row[5]) == ""
            and not row[6]  # superseded without valid_to is history too (I5)
        ]
        if ranking == "bm25":
            from ..stats.bm25 import BM25Scorer

            documents = {
                str(identifier): " ".join((str(title), str(body), str(summary), str(tags)))
                for identifier, title, body, summary, tags, _valid_to, _superseded in retained
            }
            ranked = BM25Scorer(documents).rank(query)
        else:
            from ..stats.keyness import tokenize

            terms = tuple(dict.fromkeys(tokenize(query)))
            hits = self.search_many(terms, limit=max(100_000, len(retained)))
            allowed_ids = {str(row[0]) for row in retained}
            counts: Counter[str] = Counter(
                identifier
                for term in terms
                for identifier, _title in hits.get(term, [])
                if identifier in allowed_ids
            )
            ranked = [
                identifier
                for identifier, _count in sorted(
                    counts.items(), key=lambda item: (-item[1], item[0])
                )
            ]
        titles = {str(row[0]): str(row[1]) for row in retained}
        return [(identifier, titles[identifier]) for identifier in ranked[:limit]]

    @staticmethod
    def _tokenizer(connection: sqlite3.Connection) -> _TOKENIZER:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_fts'"
        ).fetchone()
        if row is None or row[0] is None:
            raise sqlite3.DatabaseError("memory_fts schema is missing")
        return "trigram" if "trigram" in str(row[0]).lower() else "unicode61"


#: Current view: neither closed (``valid_to``) nor replaced (``superseded_by``).
#: A memory superseded without a ``valid_to`` is history too, matching the
#: multihop and hybrid retrievers.
_CURRENT = "id NOT IN (SELECT id FROM memory_temporal WHERE valid_to != '' OR superseded_by != '')"
_SHORT_COLUMNS = ["title", "search_body", "summary", "tags"]


def _search_connection(
    connection: sqlite3.Connection, needle: str, tokenizer: _TOKENIZER, limit: int
) -> list[tuple[str, str]]:
    """Shared body of ``search`` and ``search_many`` for one stripped needle.

    A two-character needle keeps its whole-needle substring lookup. Longer
    needles split into terms; on a trigram index, terms shorter than three
    code points cannot match FTS, so they are matched with ``instr`` over the
    same fields. FTS hits come first in bm25 order, then substring hits by id.
    """

    if len(needle) == 2:
        # Trigram cannot match fewer than three code points. Preserve substring
        # lookup across every user-visible searchable field.
        rows = connection.execute(
            "SELECT id,title FROM memory_rows "
            f"WHERE {_CURRENT} "
            "AND (instr(title, ?) > 0 OR instr(search_body, ?) > 0 "
            "OR instr(summary, ?) > 0 OR instr(tags, ?) > 0) "
            "ORDER BY id LIMIT ?",
            (needle, needle, needle, needle, limit),
        )
        return [(str(row[0]), str(row[1])) for row in rows]

    if tokenizer != "trigram":
        match = _match_text(needle, tokenizer)
        return _fts_rows(connection, match, limit) if match is not None else []
    long_terms, short_terms = split_short_terms(query_terms(needle, tokenizer), tokenizer)
    output: list[tuple[str, str]] = []
    match = fts_query_from_terms(long_terms)
    if match is not None:
        output = _fts_rows(connection, match, limit)
    if short_terms and len(output) < limit:
        clause, params = short_terms_clause(_SHORT_COLUMNS, short_terms)
        seen = {identifier for identifier, _title in output}
        rows = connection.execute(
            f"SELECT id,title FROM memory_rows WHERE {_CURRENT} AND {clause} ORDER BY id",
            params,
        )
        for row in rows:
            identifier = str(row[0])
            if identifier in seen:
                continue
            seen.add(identifier)
            output.append((identifier, str(row[1])))
            if len(output) >= limit:
                break
    return output


def _fts_rows(connection: sqlite3.Connection, match: str, limit: int) -> list[tuple[str, str]]:
    sql = (
        "SELECT r.id,r.title FROM memory_fts AS f "
        "JOIN memory_rows AS r ON r.id=f.id "
        f"WHERE memory_fts MATCH ? AND r.{_CURRENT} "
        "ORDER BY bm25(memory_fts),r.id LIMIT ?"
    )
    cursor = run_fts_match(match, lambda expr: connection.execute(sql, (expr, limit)))
    if cursor is None:
        return []
    return [(str(row[0]), str(row[1])) for row in cursor.fetchall()]


def _read_archived_body(repository: Repository, document: MemoryDocument) -> str:
    """Read and verify the original body for a cold stub without warming it."""
    if not document.archive_ref or not document.archived_hash:
        raise IntegrityError(f"Cold stub {document.id} has no verified archive reference")
    if Path(document.archive_ref).name != document.archive_ref:
        raise IntegrityError(f"Cold stub {document.id} has an unsafe archive reference")
    archive_path = repository.archives_dir / f"{document.archive_ref}.tar.zst"
    try:
        import zstandard

        raw_tar = zstandard.ZstdDecompressor().decompress(archive_path.read_bytes())
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as archive:
            member = archive.extractfile(f"memories/{document.id}.md")
            if member is None:
                raise IntegrityError(f"Cold archive is missing source {document.id}")
            raw_markdown = member.read()
        if hashlib.sha256(raw_markdown).hexdigest() != document.archived_hash:
            raise IntegrityError(f"Cold archive hash mismatch for {document.id}")
        archived = repository.parse(raw_markdown.decode("utf-8"), expected_id=document.id)
        if archived.is_stub or archived.id != document.id:
            raise IntegrityError(f"Cold archive contains an invalid source {document.id}")
        return archived.body
    except IntegrityError:
        raise
    except Exception as exc:
        raise IntegrityError(f"Unable to read cold archive for {document.id}: {exc}") from exc
