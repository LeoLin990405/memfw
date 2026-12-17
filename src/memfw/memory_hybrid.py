"""Hybrid retrieval for the memory vault.

Markdown under ``memories/`` remains authoritative. The notes index used here is
a disposable projection, rebuilt from that directory and never written back.
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import time
from collections.abc import Callable, Hashable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from functools import cache
from itertools import islice
from pathlib import Path
from typing import Any, cast

from . import cjk_joint_admission
from .core.errors import SearchIndexUnavailableError
from .core.models import EventKind, MemoryDocument, Tier
from .core.repository import Repository
from .core.vault_yaml import VaultYamlSnapshot
from .entities import EntityIndex, load_dictionary
from .index.readonly import shared_readonly as shared_readonly  # re-export for old callers
from .index.readonly import vault_legacy_privacy
from .notes import HttpEmbeddingProvider, NotesIndex, NotesRetriever, RetrievalConfig
from .notes.cjk_scoring import (
    CJK_SHORT_SCORING_FAILED,
    CJK_SHORT_SCORING_SKIPPED,
    DEFAULT_CJK_SHORT_SCORING,
    DEFAULT_MAX_SECTIONS,
)
from .notes.http import embedder_sends_off_host
from .notes.index import (
    CATALOG_EMBEDDER_HYBRID_ENV,
    SEMANTIC_QUERY_WITHHELD,
    EmbedderMismatchError,
)
from .notes.versioning import (
    IndexCompatibilityError,
    IndexManifest,
    build_manifest,
    read_manifest,
    verify_manifest,
    write_manifest,
)
from .ports.privacy import effective_level
from .retrieval import VaultRetriever
from .retrieval.vault import record_access_errors
from .searchable import CHANGE_EVENT_KIND, is_change_event

#: ``errors`` code of a ``hybrid``/``vector`` search whose semantic side skips
#: memories the locality gate kept from an off-host embedder.
SEMANTIC_PARTIAL = "semantic_partial"
#: Levels an off-host embedder may receive without the opt-in.
_EMBEDDABLE_LEVELS = frozenset({"public", "shared"})
#: Manifest label recording that the index was built under the gate.
#: Upper bound of a candidate fetch; the admitted-note count stops there too.
FETCH_COUNT_CAP = 4096

EMBEDDING_GATE_LABEL = "embedding_gate"
EMBEDDING_GATE_VALUE = "public,shared"


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


def _supports_kwarg(target: Any, name: str) -> bool:
    """Return True if ``target`` accepts keyword argument ``name`` or ``**kwargs``."""

    try:
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _search_notes_retriever(
    retriever: NotesRetriever,
    query: str,
    *,
    limit: int,
    change_event_mode: str,
    path_admit: Callable[[str], bool] | None = None,
) -> Any:
    """Pass scoped admission only for a caller that provided it."""

    kwargs: dict[str, Any] = {}
    if _supports_kwarg(retriever.search, "change_event_mode"):
        kwargs["change_event_mode"] = change_event_mode
    if path_admit is not None:
        kwargs["path_admit"] = path_admit
    return retriever.search(query, limit=limit, **kwargs)


class MemoryHybridRetriever:
    """Search memory Markdown with FTS or optional hybrid retrieval.

    A single retriever is bound to one repository, so tenant/source isolation is
    the vault boundary; an optional source filter narrows results further.

    ``record_access`` (default true) appends one ``memory_access`` event per
    returned hit, as the direct ``hybrid``/``vector``/``fts`` paths always
    have. A caller that filters the hits afterwards (the ``two_stage`` recall
    provider) passes false and records access itself for what it returns, so
    a hit it later drops is never logged. Building or refreshing the
    disposable ``.memory-hybrid.sqlite`` index on first search is an index
    projection, not an event: it writes no event either way.

    ``autowarm`` (default true) restores a cold or stub hit to hot, and only
    after the hit passed the tenant, source and visibility checks: a memory
    the retriever does not return is never warmed. The ``two_stage`` provider
    passes false; the Runtime warms only the hits it returns.

    **Embedding locality gate.** When the embedder sends text off this machine
    (an ``endpoint`` that is not a loopback literal,
    :func:`memfw.notes.http.embedder_sends_off_host`) and
    ``embedding_allow_remote`` is false (the default), only ``public`` and
    ``shared`` memories are embedded: a ``local-private`` or ``unknown`` one
    is indexed for FTS only, gets no vector (a stored one is dropped on the
    next rebuild), and a ``hybrid``/``vector`` search over an index with such
    memories reports ``degraded`` with ``semantic_partial`` in ``errors``. A
    loopback or in-process embedder, or the opt-in, embeds every memory, as
    before.

    ``admit`` (default none) is asked about each hit's document after those
    checks: a hit it rejects is still returned, for the caller to drop (the
    MCP server's privacy clearance, MM0), but is neither warmed nor logged.
    """

    def __init__(
        self,
        repository: Repository,
        *,
        embedder: HttpEmbeddingProvider | None = None,
        index_path: Path | str | None = None,
        manifest_path: Path | str | None = None,
        candidates: int = 50,
        rrf_k: int = 60,
        entity_enabled: bool = False,
        entity_dictionary: Path | str | None = None,
        tenant: str = "",
        allowed_sources: tuple[str, ...] = (),
        record_access: bool = True,
        autowarm: bool = True,
        admit: Callable[[MemoryDocument], bool] | None = None,
        embedding_allow_remote: bool = False,
        legacy_privacy_default: str | None = None,
        vault_yaml: VaultYamlSnapshot | None = None,
        read_only: bool = False,
        diagnostic: bool = False,
        cjk_short_scoring: str = DEFAULT_CJK_SHORT_SCORING,
        cjk_short_scoring_max_sections: int = DEFAULT_MAX_SECTIONS,
        admit_key: Hashable | None = None,
    ) -> None:
        self.diagnostic = diagnostic
        self.repository = repository
        self._vault_yaml = vault_yaml
        self.embedder = embedder
        self.read_only = read_only
        self.record_access = False if read_only else record_access
        self.autowarm = False if read_only else autowarm
        self.admit = admit
        #: A hashable identity of ``admit`` (same key: same verdicts for the
        #: same memory file), so the CJK joint scoring can reuse its admitted
        #: ids (``memfw.cjk_joint_admission``). ``None`` with an ``admit``:
        #: the admission is computed on every search.
        self.admit_key = admit_key
        #: The locality gate is on (see the class docstring).
        self.embedding_gated = (
            embedder is not None
            and not embedding_allow_remote
            and embedder_sends_off_host(embedder)
        )
        self.notes_index = NotesIndex(
            index_path or (repository.root / ".memory-hybrid.sqlite"),
            embedder=embedder,
            embed_filter=self._embeddable if self.embedding_gated else None,
            allow_remote=embedding_allow_remote,
            catalog_embedder_switch=CATALOG_EMBEDDER_HYBRID_ENV,
            read_only=self.read_only,
            diagnostic=diagnostic,
            cjk_short_scoring=cjk_short_scoring,
            cjk_short_scoring_max_sections=cjk_short_scoring_max_sections,
        )
        self.manifest_path = Path(
            manifest_path or (repository.root / ".memory-hybrid.manifest.json")
        )
        self.candidates = max(1, candidates)
        self.rrf_k = max(1, rrf_k)
        self.entity_enabled = entity_enabled
        self.tenant = tenant
        self.allowed_sources = tuple(allowed_sources)
        self.entity_index = EntityIndex(
            repository.root / ".memory-entities.sqlite",
            dictionary=load_dictionary(entity_dictionary),
        )
        self.last_metrics: dict[str, Any] = {}
        self._legacy_privacy_default = legacy_privacy_default
        self._legacy: str | None = None
        #: One read-only catalog snapshot, installed only for an opted-in rebuild.
        self._rebuild_tombstones: Mapping[str, Any] | None = None
        #: The ``memory_access`` operation of the path that answered the last
        #: ``search`` (``hybrid_retrieve``, ``fts_retrieve`` or ``retrieve``),
        #: for a caller that records access itself for the hits it keeps.
        self.last_access_operation = ""

    def _embeddable(self, path: str, _frontmatter: Mapping[str, Any] | None = None) -> bool:
        """Whether the memory at ``path`` (``<id>.md``) may be embedded.

        An opted-in rebuild first rejects active catalog tombstones. The locality
        gate then retains its legacy rule: only a readable memory whose effective
        MM0 level is ``public`` or ``shared`` may leave this machine.
        """

        if self._rebuild_tombstones is not None:
            if f"mem:{Path(path).stem}" in self._rebuild_tombstones:
                return False
            if not self.embedding_gated:
                return True
        try:
            document = self.repository.get(Path(path).stem)
        except Exception:  # noqa: BLE001 - unreadable: never sent
            return False
        legacy = self._legacy_privacy()
        try:
            from .core.catalog_admit import admit_document_privacy
        except ImportError:
            level = effective_level(
                document.privacy,
                document.tags,
                legacy=legacy,
                sensitivity=document.top_level_sensitivity,
            )
            return level in _EMBEDDABLE_LEVELS
        return admit_document_privacy(
            document,
            clearance=frozenset(_EMBEDDABLE_LEVELS),
            legacy_privacy=legacy,
        )

    def _legacy_privacy(self) -> str:
        if self._legacy_privacy_default is not None:
            return self._legacy_privacy_default
        if self._legacy is None:
            self._legacy = vault_legacy_privacy(self.repository.root)
        return self._legacy

    @staticmethod
    def _load_rebuild_tombstones() -> dict[str, Any] | None:
        """Load one active-tombstone snapshot for an opted-in rebuild, or fail closed."""

        database = os.environ.get("MEMFW_CATALOG_DB")
        if os.environ.get("MEMFW_CATALOG_ADMIT_HYBRID") != "1" or not database:
            return None
        from .core.catalog_admit import active_tombstones

        try:
            return active_tombstones(database)
        except (
            ImportError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError,
            UnicodeError,
        ) as exc:
            raise RuntimeError(f"catalog tombstones unreadable: {database}: {exc}") from exc

    def _manifest_labels(self) -> dict[str, str]:
        labels = {"kind": "memory-vault"}
        if self.embedding_gated:
            labels[EMBEDDING_GATE_LABEL] = EMBEDDING_GATE_VALUE
        return labels

    def _projection_registration(
        self,
        *,
        admitted: int,
        skipped: Mapping[str, int],
        fingerprint: str,
        validate: bool,
    ) -> tuple[Path, dict[str, Any]] | None:
        if not os.environ.get("MEMFW_CATALOG_DB"):
            return None
        from memfw_catalog.registration import (
            configured_catalog_database,
            validate_projection_counts,
        )

        database = configured_catalog_database()
        if database is None:
            return None
        counts = {"admitted": admitted, "skipped": dict(skipped)}
        from .core.catalog_admit import vault_content_head

        authority_head = vault_content_head(self.repository.root)
        if validate:
            validate_projection_counts(
                database,
                kind_set=("memory", "event"),
                counts=counts,
                authority_head=authority_head,
            )
        return database, {
            "name": "hybrid",
            "kind_set": ("memory", "event"),
            "authority_head": authority_head,
            "embedder_fingerprint": fingerprint,
            "counts": counts,
            "status": "ok",
        }

    def rebuild(self) -> dict[str, Any]:
        if self._vault_yaml is None:
            self.repository.init()
        self._legacy = None
        tombstones = self._load_rebuild_tombstones()
        documents = self.repository.list() if os.environ.get("MEMFW_CATALOG_DB") else []
        tombstoned = (
            {document.id for document in documents if f"mem:{document.id}" in tombstones}
            if tombstones is not None
            else set()
        )
        skipped = {"tombstone": len(tombstoned)} if tombstoned else {}
        fingerprint = self.notes_index.current_embedder_fingerprint()
        registration = self._projection_registration(
            admitted=len(documents) - len(tombstoned),
            skipped=skipped,
            fingerprint=fingerprint,
            validate=True,
        )
        original_filter = self.notes_index.embed_filter
        self._rebuild_tombstones = tombstones
        if tombstones is not None:
            self.notes_index.embed_filter = self._embeddable
        try:
            counts = self.notes_index.index(self.repository.memories_dir)
        finally:
            self.notes_index.embed_filter = original_filter
            self._rebuild_tombstones = None
        if self.entity_enabled:
            counts["entities"] = self.entity_index.rebuild(self.repository)
        manifest = build_manifest(self.notes_index, labels=self._manifest_labels())
        write_manifest(self.manifest_path, manifest)
        if registration is not None:
            from memfw_catalog.registration import record_projection

            database, arguments = registration
            arguments["counts"] = {
                "admitted": counts["files"] - len(tombstoned),
                "skipped": skipped,
            }
            record_projection(database, **arguments)
        return {**counts, "manifest": manifest.as_dict()}

    @staticmethod
    def _require_existing_index() -> None:
        raise IndexCompatibilityError("index_unavailable")

    def _ensure_index(self) -> None:
        if self.read_only:
            path = self.notes_index.db_path
            if path.is_symlink() or not path.is_file() or _has_active_sqlite_sidecar(path):
                raise SearchIndexUnavailableError("hybrid index unavailable in read-only mode")
        prepare = self._require_existing_index if self.diagnostic else self.rebuild
        if not self.notes_index.db_path.exists():
            if self.read_only:
                raise SearchIndexUnavailableError("hybrid index missing in read-only mode")
            prepare()
            return
        if self.notes_index.catalog_embedder_enabled:
            # Only an explicit rebuild adopts a canonical fingerprint. Semantic
            # queries have already passed the closed precheck; pure FTS needs no
            # manifest-driven vector rebuild.
            return
        if not self.manifest_path.exists():
            if self.embedding_gated:
                if self.read_only:
                    raise SearchIndexUnavailableError("hybrid manifest missing in read-only mode")
                # An index from before the gate (or without a manifest) may
                # hold vectors of private memories: rebuild, which drops them.
                prepare()
            return
        try:
            manifest = read_manifest(self.manifest_path)
            verify_manifest(self.notes_index, manifest)
            current_fingerprint = self.notes_index.current_embedder_fingerprint()
            if manifest.embedding_fingerprint != current_fingerprint:
                if self.read_only:
                    raise SearchIndexUnavailableError("hybrid index stale in read-only mode")
                prepare()
            elif manifest.labels.get(EMBEDDING_GATE_LABEL) != self._manifest_labels().get(
                EMBEDDING_GATE_LABEL
            ):
                if self.read_only:
                    raise SearchIndexUnavailableError("hybrid gate changed in read-only mode")
                # The gate turned on (drop vectors of private memories) or off
                # (the opt-in: embed what was withheld).
                prepare()
        except IndexCompatibilityError as exc:
            if self.read_only:
                raise SearchIndexUnavailableError(
                    "hybrid index incompatible in read-only mode"
                ) from exc
            prepare()

    def notes_index_manifest(self) -> IndexManifest:
        return read_manifest(self.manifest_path)

    @staticmethod
    def _epistemic_labels(document: MemoryDocument) -> dict[str, Any]:
        """The two labels every retrieval row carries, so an answer can see them.

        ``epistemic`` is absent on documents written before the field existed;
        ``causal`` is always present and defaults to ``none``.
        """

        return {"epistemic": document.epistemic, "causal": document.causal}

    @staticmethod
    def _legacy__visible(
        document: MemoryDocument,
        *,
        include_history: bool,
        as_of: datetime | None,
        strict_readonly: bool = False,
    ) -> bool:
        if os.environ.get("MEMFW_CATALOG_ADMIT_HYBRID") == "1":
            from memfw_catalog_contract import admit

            from .core.catalog_admit import compat_profile, object_record_from_document

            tombstone = None
            database = os.environ.get("MEMFW_CATALOG_DB")
            if database:
                try:
                    from .core.catalog_admit import active_tombstones

                    tombstones = (
                        active_tombstones(database, strict_readonly=True)
                        if strict_readonly
                        else active_tombstones(database)
                    )
                except (
                    ImportError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError,
                    UnicodeError,
                ):
                    return False
                tombstone = tombstones.get(f"mem:{document.id}")
            verdict = admit(
                object_record_from_document(document, tombstone=tombstone),
                compat_profile(
                    tenant=document.tenant,
                    clearance=frozenset({"none", "local-private"}),
                    as_of=as_of,
                    include_history=include_history,
                ),
            )
            kept = verdict.kept
            return kept if isinstance(kept, bool) else False
        if include_history:
            return True
        if as_of is not None:
            start = document.valid_from or document.created_at
            end = document.valid_to
            return start <= as_of and (end is None or end > as_of)
        # A superseded memory is history even when no valid_to was written.
        return document.valid_to is None and not document.superseded_by

    _visible = _legacy__visible

    def _is_document_visible(
        self,
        document: MemoryDocument,
        *,
        include_history: bool,
        as_of: datetime | None,
    ) -> bool:
        if self.read_only:
            try:
                sig = inspect.signature(self._visible)
            except (TypeError, ValueError):
                sig = None
            if sig is not None and (
                "strict_readonly" in sig.parameters
                or any(
                    param.kind is inspect.Parameter.VAR_KEYWORD
                    for param in sig.parameters.values()
                )
            ):
                return self._visible(
                    document,
                    include_history=include_history,
                    as_of=as_of,
                    strict_readonly=True,
                )
        return self._visible(document, include_history=include_history, as_of=as_of)

    def _source_allowed(self, source: str, requested: str) -> bool:
        if requested and source != requested:
            return False
        return not self.allowed_sources or source in self.allowed_sources

    @staticmethod
    def _parse_as_of(value: str | datetime | None) -> datetime | None:
        if value is None or isinstance(value, datetime):
            parsed = value
        else:
            parsed = datetime.fromisoformat(value)
        if parsed is None:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("as_of must include a timezone")
        return parsed.astimezone(UTC)

    def _connect_notes_file(self, path: Path) -> sqlite3.Connection:
        if self.diagnostic:
            return sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
        return sqlite3.connect(path)

    def _projection_stamp(self, memory_id: str) -> tuple[str, str]:
        """Version and file hash stored in the notes projection.

        An unknown version is empty. Callers must not replace it with the
        live document version.
        """

        path = self.notes_index.db_path
        if path.is_symlink() or not path.is_file():
            return "", ""
        if self.read_only and _has_active_sqlite_sidecar(path):
            return "", ""
        try:
            conn_ctx = (
                closing(
                    sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
                )
                if self.read_only
                else closing(self._connect_notes_file(path))
            )
            with conn_ctx as connection:
                if self.read_only:
                    connection.execute("PRAGMA query_only = ON")
                row = connection.execute(
                    "SELECT content_hash, frontmatter FROM notes WHERE path = ?",
                    (f"{memory_id}.md",),
                ).fetchone()
        except (OSError, sqlite3.Error):
            return "", ""
        if row is None:
            return "", ""
        digest = str(row[0] or "")
        version = ""
        try:
            frontmatter = json.loads(row[1] or "{}")
        except json.JSONDecodeError:
            frontmatter = {}
        if isinstance(frontmatter, dict) and frontmatter.get("version") not in (None, ""):
            version = str(frontmatter["version"])
        return version, digest

    def _joint_admission_key(
        self,
        tenant: str,
        source: str,
        *,
        include_history: bool,
        as_of: datetime | None,
        include_change_events: bool,
        only_change_events: bool,
    ) -> Hashable | None:
        """Everything ``can_return`` depends on besides the memory file, or ``None``.

        ``None`` (no cache) when ``admit`` is set without an ``admit_key``.
        The class and the visibility rule are part of the key, so a subclass
        or a replaced rule never reads another's admitted ids.
        """

        if self.admit is not None and self.admit_key is None:
            return None
        # A bound method hashes at runtime; mypy 2.5 no longer treats callables as Hashable.
        return cast(
            Hashable,
            (
                type(self),
                self._visible,
                tenant,
                source,
                self.allowed_sources,
                include_history,
                None if as_of is None else as_of.isoformat(),
                include_change_events,
                only_change_events,
                self.admit_key,
            ),
        )

    def _admitted(self, document: MemoryDocument) -> bool:
        """Whether ``admit`` lets this call warm and log ``document`` (always without one)."""

        return self.admit is None or self.admit(document)

    @staticmethod
    def _matches_event_scope(
        document: MemoryDocument,
        *,
        include_change_events: bool,
        only_change_events: bool,
    ) -> bool:
        event = is_change_event(document)
        if only_change_events:
            return event
        if include_change_events:
            return True
        return not event

    def _notes_count(
        self, path_admit: Callable[[str], bool] | None = None, *,
        change_event_mode: str = "include",
    ) -> int:
        path = self.notes_index.db_path
        if path.is_symlink() or not path.is_file():
            return 0
        if self.read_only and _has_active_sqlite_sidecar(path):
            return 0
        try:
            if path_admit is not None:
                # ``_fetch_limit`` only compares the count with FETCH_COUNT_CAP.
                return self.notes_index.count_admitted_notes(
                    path_admit, change_event_mode=change_event_mode, cap=FETCH_COUNT_CAP,
                )
            conn_ctx = (
                closing(
                    sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
                )
                if self.read_only
                else closing(self._connect_notes_file(path))
            )
            with conn_ctx as connection:
                if self.read_only:
                    connection.execute("PRAGMA query_only = ON")
                row = connection.execute("SELECT COUNT(*) FROM notes").fetchone()
            return int(row[0] or 0) if row is not None else 0
        except (OSError, sqlite3.Error):
            return 0

    def _memories_count(self) -> int:
        directory = self.repository.memories_dir
        if not directory.is_dir():
            return 0
        try:
            with os.scandir(directory) as entries:
                return sum(1 for entry in entries if entry.name.endswith(".md"))
        except OSError:
            return 0

    def _fetch_limit(
        self, limit: int, *, use_repo_count: bool = False,
        path_admit: Callable[[str], bool] | None = None,
        change_event_mode: str = "include",
    ) -> int:
        target = max(1, limit)
        total = (
            self._memories_count() if use_repo_count
            else self._notes_count(path_admit, change_event_mode=change_event_mode)
        )
        return min(
            max(target * 4, self.candidates, min(total, FETCH_COUNT_CAP)), FETCH_COUNT_CAP,
        )

    def _touch_hit(
        self, document: MemoryDocument, operation: str, errors: list[str],
    ) -> MemoryDocument:
        with record_access_errors(errors if self._vault_yaml is not None else None):
            if self.autowarm and (document.is_stub or document.tier == Tier.COLD):
                self.repository.autowarm(document.id, actor="mechanism")
                document = self.repository.get(document.id)
            if self.record_access:
                self.repository.capture_event(
                    EventKind.MEMORY_ACCESS, actor="mechanism",
                    details={"memory_id": document.id, "operation": operation},
                )
        return document

    def _fts_search(
        self,
        query: str,
        limit: int,
        source: str,
        *,
        include_history: bool = False,
        as_of: datetime | None = None,
        tenant: str = "",
        include_change_events: bool = False,
        only_change_events: bool = False,
        path_admit: Callable[[str], bool] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        errors: list[str] = []
        notes_result = None
        target_limit = max(1, limit)
        change_event_mode = (
            "only" if only_change_events else ("include" if include_change_events else "exclude")
        )
        try:
            self._ensure_index()
            fetch_limit = self._fetch_limit(
                target_limit, path_admit=path_admit, change_event_mode=change_event_mode,
            )
            retriever = NotesRetriever(
                self.notes_index,
                config=RetrievalConfig(
                    mode="fts",
                    candidates=fetch_limit,
                    final_k=fetch_limit,
                    rrf_k=self.rrf_k,
                ),
            )
            notes_result = _search_notes_retriever(
                retriever,
                query,
                limit=fetch_limit,
                change_event_mode=change_event_mode,
                path_admit=path_admit,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"fts index unavailable: {exc}")
        if notes_result is not None:
            self.last_access_operation = "fts_retrieve"
            results: list[dict[str, Any]] = []
            for hit in notes_result.hits:
                memory_id = Path(hit.path).stem
                try:
                    document = self.repository.get(memory_id)
                except Exception:
                    continue
                if document.tenant != tenant:
                    continue
                if not self._is_document_visible(
                    document, include_history=include_history, as_of=as_of
                ):
                    continue
                if not self._source_allowed(document.source, source):
                    continue
                admitted = self._admitted(document)
                if not self._matches_event_scope(
                    document,
                    include_change_events=include_change_events,
                    only_change_events=only_change_events,
                ):
                    continue
                if admitted:
                    document = self._touch_hit(document, "fts_retrieve", errors)
                index_version, projection_hash = self._projection_stamp(document.id)
                item: dict[str, Any] = {
                    "id": document.id,
                    "title": document.title,
                    "score": hit.score,
                    "source": document.source,
                    **self._epistemic_labels(document),
                    "path": f"memories/{document.id}.md",
                    "index_version": index_version,
                    "projection_hash": projection_hash,
                }
                if (include_change_events or only_change_events) and is_change_event(document):
                    item["kind"] = CHANGE_EVENT_KIND
                results.append(item)
                if len(results) >= target_limit:
                    break
            return results, errors

        if path_admit is not None:
            # The legacy retriever cannot apply this scope before scoring.
            return [], errors
        if self.read_only:
            return [], errors

        legacy_limit = max(0, limit)
        kept_count = 0

        def admit(document: MemoryDocument) -> bool:
            # Warm and log only what this call can return (the loop below).
            nonlocal kept_count
            if kept_count >= legacy_limit:
                return False
            if not (
                document.tenant == tenant
                and self._is_document_visible(
                    document, include_history=include_history, as_of=as_of
                )
                and self._source_allowed(document.source, source)
            ):
                return False
            admitted = self._admitted(document)
            if not self._matches_event_scope(
                document,
                include_change_events=include_change_events,
                only_change_events=only_change_events,
            ):
                return False
            if admitted:
                kept_count += 1
            return admitted

        self.last_access_operation = "retrieve"
        legacy_fetch = (
            self._fetch_limit(legacy_limit, use_repo_count=True) if legacy_limit > 0 else 0
        )
        legacy = VaultRetriever(
            self.repository,
            record_access=self.record_access,
            autowarm=self.autowarm,
            admit=admit,
            access_errors=errors if self._vault_yaml is not None else None,
        ).retrieve(
            query,
            limit=legacy_fetch,
            include_change_events=include_change_events or only_change_events,
        )
        results = []
        for memory_id in legacy:
            document = self.repository.get(memory_id)
            if document.tenant != tenant:
                continue
            if not self._is_document_visible(
                document, include_history=include_history, as_of=as_of
            ):
                continue
            if not self._source_allowed(document.source, source):
                continue
            if not self._matches_event_scope(
                document,
                include_change_events=include_change_events,
                only_change_events=only_change_events,
            ):
                continue
            index_version, projection_hash = self._projection_stamp(document.id)
            item = {
                "id": document.id,
                "title": document.title,
                "score": 0.0,
                "source": document.source,
                **self._epistemic_labels(document),
                "path": f"memories/{document.id}.md",
                "index_version": index_version,
                "projection_hash": projection_hash,
            }
            if (include_change_events or only_change_events) and is_change_event(document):
                item["kind"] = CHANGE_EVENT_KIND
            results.append(item)
            if len(results) >= legacy_limit:
                break
        return results, errors

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        mode: str = "hybrid",
        source: str = "",
        include_history: bool = False,
        as_of: str | datetime | None = None,
        tenant: str | None = None,
        include_change_events: bool = False,
        only_change_events: bool = False,
        cjk_admit: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Search memory projections, optionally scoping short CJK ranking by memory ID."""

        if not query.strip():
            raise ValueError("query required")
        if self.read_only or self.diagnostic:
            pass
        elif self._vault_yaml is None:
            self.repository.init()
        elif self.record_access:
            self.repository.ensure_legacy_search_layout()
        if mode not in {"fts", "hybrid", "vector"}:
            raise ValueError("mode must be fts, hybrid or vector")
        started = time.perf_counter()
        self.notes_index.cjk_short_scoring_failed = False
        self.notes_index.cjk_short_scoring_skipped = None

        def mismatch_result() -> dict[str, Any]:
            model_versions = {}
            if self.embedder is not None:
                model_versions["embedding"] = self.notes_index.current_embedder_fingerprint()
            self.last_metrics = {
                "elapsed_seconds": max(0.0, time.perf_counter() - started),
                "result_count": 0,
            }
            return {
                "mode": mode,
                "degraded": True,
                "errors": ["embedder_mismatch"],
                "model_versions": model_versions,
                "results": [],
            }

        if mode != "fts" and self.notes_index.embedder_mismatch() is not None:
            return mismatch_result()
        as_of_dt = self._parse_as_of(as_of)
        tenant_value = self.tenant if tenant is None else tenant
        target_limit = max(1, limit)
        errors: list[str] = []
        mode_used = "fts"
        degraded = mode != "fts"
        results: list[dict[str, Any]] = []
        change_event_mode = (
            "only" if only_change_events else ("include" if include_change_events else "exclude")
        )
        def can_return(document: MemoryDocument) -> bool:
            # What this call can return: tenant, source, history/as_of, event
            # scope and the caller's ``admit`` (a clearance's privacy_admits).
            return (
                document.tenant == tenant_value
                and self._source_allowed(document.source, source)
                and self._visible(document, include_history=include_history, as_of=as_of_dt)
                and self._matches_event_scope(
                    document, include_change_events=include_change_events,
                    only_change_events=only_change_events,
                )
                and self._admitted(document)
            )

        @cache
        def returnable(memory_id: str) -> bool:
            try:
                document = self.repository.get(memory_id)
            except Exception:  # noqa: BLE001 - unreadable live memory cannot influence rank
                return False
            return can_return(document)

        @cache
        def scoped_admit(memory_id: str) -> bool:
            return cjk_admit is not None and cjk_admit(memory_id) and returnable(memory_id)

        def admit_path(path: str) -> bool:
            memory_id = Path(path).stem
            return path == f"{memory_id}.md" and scoped_admit(memory_id)

        joint_key = self._joint_admission_key(
            tenant_value, source, include_history=include_history, as_of=as_of_dt,
            include_change_events=include_change_events,
            only_change_events=only_change_events,
        )
        joint_ids: list[frozenset[str]] = []

        def joint_admit_path(path: str) -> bool:
            # The admitted ids are computed once per search (or taken from
            # the per-generation cache); an exception from ``can_return``
            # propagates and the joint scoring is skipped (``:admission``).
            if not joint_ids:
                joint_ids.append(
                    cjk_joint_admission.CACHE.admitted_ids(
                        self.repository, can_return, key=joint_key,
                    )
                )
            memory_id = Path(path).stem
            return path == f"{memory_id}.md" and memory_id in joint_ids[0]

        path_admit = admit_path if cjk_admit is not None else None
        # The CJK joint scoring (``bm25``) counts only what this call can
        # return. A ``cjk_admit`` caller already scopes the whole search with
        # ``path_admit``; any other (native MCP, with or without a clearance)
        # scopes the joint scoring alone, so every other query is unchanged.
        self.notes_index.cjk_joint_admit = (
            joint_admit_path
            if cjk_admit is None
            and getattr(self.notes_index, "cjk_short_scoring", "off") == "bm25"
            else None
        )
        # Under the gate no query is embedded either (it may be private):
        # hybrid and vector answer from FTS, degraded, with a fixed code.
        if mode != "fts" and self.embedder is not None and not self.embedding_gated:
            try:
                self._ensure_index()
                fetch_limit = self._fetch_limit(
                    target_limit, path_admit=path_admit, change_event_mode=change_event_mode,
                )
                retriever = NotesRetriever(
                    self.notes_index,
                    config=RetrievalConfig(
                        mode=mode,  # type: ignore[arg-type]
                        candidates=fetch_limit,
                        final_k=fetch_limit,
                        rrf_k=self.rrf_k,
                        auto_degrade=not self.diagnostic,
                    ),
                )
                notes_result = _search_notes_retriever(
                    retriever,
                    query,
                    limit=fetch_limit,
                    change_event_mode=change_event_mode,
                    path_admit=path_admit,
                )
                self.last_access_operation = "hybrid_retrieve"
                for hit in notes_result.hits:
                    path = Path(hit.path)
                    memory_id = path.stem
                    try:
                        document = self.repository.get(memory_id)
                    except Exception:
                        continue
                    # Checks first, on the stub's retained metadata: a memory
                    # this call does not return is never warmed.
                    if document.tenant != tenant_value:
                        continue
                    if not self._source_allowed(document.source, source):
                        continue
                    if not self._is_document_visible(
                        document, include_history=include_history, as_of=as_of_dt
                    ):
                        continue
                    admitted = self._admitted(document)
                    if not self._matches_event_scope(
                        document,
                        include_change_events=include_change_events,
                        only_change_events=only_change_events,
                    ):
                        continue
                    if admitted:
                        document = self._touch_hit(document, "hybrid_retrieve", errors)
                    index_version, projection_hash = self._projection_stamp(document.id)
                    item: dict[str, Any] = {
                        "id": document.id,
                        "title": document.title,
                        "score": hit.score,
                        "source": document.source,
                        **self._epistemic_labels(document),
                        "path": f"memories/{document.id}.md",
                        "index_version": index_version,
                        "projection_hash": projection_hash,
                    }
                    if (include_change_events or only_change_events) and is_change_event(document):
                        item["kind"] = CHANGE_EVENT_KIND
                    results.append(item)
                    if len(results) >= target_limit:
                        break
                mode_used = notes_result.mode_used
                degraded = notes_result.degraded
                errors.extend(notes_result.errors)
                if self.diagnostic and not results and not errors:
                    degraded = False
            except EmbedderMismatchError:
                return mismatch_result()
            except Exception as exc:  # noqa: BLE001 - optional index/model boundary
                errors.append(f"hybrid unavailable: {exc}")
                results = []
        if not results and not self.diagnostic:
            results, fts_errors = self._fts_search(
                query,
                limit,
                source,
                include_history=include_history,
                as_of=as_of_dt,
                tenant=tenant_value,
                include_change_events=include_change_events,
                only_change_events=only_change_events,
                path_admit=path_admit,
            )
            errors.extend(fts_errors)
            mode_used = "fts"
            degraded = mode != "fts"
            if self.embedding_gated and mode != "fts":
                errors.append(SEMANTIC_QUERY_WITHHELD)
                if self.notes_index.unembedded_sections():
                    # Private memories were not sent to the off-host embedder.
                    errors.append(SEMANTIC_PARTIAL)
        if self.diagnostic and self.embedding_gated:
            errors.append(SEMANTIC_QUERY_WITHHELD)
        if self.entity_enabled and not self.diagnostic:
            if not self.read_only and not self.entity_index.path.exists():
                self.entity_index.rebuild(self.repository)
            if cjk_admit is None:
                entity_ids = self.entity_index.search(
                    query, limit=self.candidates, read_only=self.read_only
                )
            else:
                # The SQL LIMIT must count admitted results, so take it after filtering.
                matches = self.entity_index.search(query, limit=-1, read_only=self.read_only)
                entity_ids = list(islice((item for item in matches if scoped_admit(item)),
                                         self.candidates))
            if entity_ids:
                scores: dict[str, float] = {
                    item["id"]: 1.0 / (self.rrf_k + position)
                    for position, item in enumerate(results, start=1)
                }
                for position, memory_id in enumerate(entity_ids, start=1):
                    scores[memory_id] = scores.get(memory_id, 0.0) + 1.0 / (self.rrf_k + position)
                by_id = {item["id"]: item for item in results}
                for memory_id in scores:
                    if memory_id in by_id:
                        continue
                    try:
                        document = self.repository.get(memory_id)
                    except Exception:
                        continue
                    if document.tenant != tenant_value:
                        continue
                    if not self._is_document_visible(
                        document, include_history=include_history, as_of=as_of_dt
                    ):
                        continue
                    if not self._source_allowed(document.source, source):
                        continue
                    if not self._matches_event_scope(
                        document,
                        include_change_events=include_change_events,
                        only_change_events=only_change_events,
                    ):
                        continue
                    entity_item: dict[str, Any] = {
                        "id": document.id,
                        "title": document.title,
                        "score": 0.0,
                        "source": document.source,
                        **self._epistemic_labels(document),
                        "path": f"memories/{document.id}.md",
                        "why": "related",
                    }
                    if (include_change_events or only_change_events) and is_change_event(document):
                        entity_item["kind"] = CHANGE_EVENT_KIND
                    by_id[memory_id] = entity_item
                results = sorted(
                    by_id.values(), key=lambda item: (-scores.get(item["id"], 0.0), item["id"])
                )
                for item in results:
                    item["score"] = scores.get(item["id"], 0.0)
        results = results[:target_limit]
        if self.notes_index.cjk_short_scoring_failed:
            # The joint CJK scoring failed; the original order was returned.
            errors.append(CJK_SHORT_SCORING_FAILED)
        skipped = self.notes_index.cjk_short_scoring_skipped
        if skipped is not None:
            # Not attempted (over the section cap, or the admission failed).
            errors.append(f"{CJK_SHORT_SCORING_SKIPPED}:{skipped}")
        model_versions = {}
        if self.embedder is not None:
            model_versions["embedding"] = str(
                self.notes_index.current_embedder_fingerprint()
                or getattr(self.embedder, "model", "")
                or type(self.embedder).__name__
            )
        self.last_metrics = {
            "elapsed_seconds": max(0.0, time.perf_counter() - started),
            "result_count": len(results),
        }
        return {
            "mode": mode_used,
            "degraded": degraded,
            "errors": errors,
            "model_versions": model_versions,
            "results": results,
        }


__all__ = ["MemoryHybridRetriever"]
