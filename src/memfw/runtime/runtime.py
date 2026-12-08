"""``Runtime`` and ``build_runtime``: recall, context (C1-C3, U6), tool and usage (C5) wiring."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from memfw.context import (
    CORE_SLOT,
    CURRENT_SLOT,
    DEFAULT_SLOTS,
    HANDOFF_SLOT,
    OPTIONAL_SLOT_SPECS,
    RECALL_SLOT,
    SLOT_NAMES,
    TASK_SLOT,
    TOPICS_SLOT,
    WORKING_SLOT,
    WRITEBACK_GENERATORS,
    CoreSlotProvider,
    CurrentSlotProvider,
    HandoffSlotProvider,
    Keep,
    OptionalSlotSpec,
    RecallSlotProvider,
    SlotInflight,
    TaskSlotProvider,
    TopicsSlotProvider,
    WorkingSlotProvider,
    WritebackContext,
    WritebackGenerator,
    assemble_pack,
    build_writeback,
    context_request,
    core_context_v1,
    if_version_request,
    slots_request,
)
from memfw.core.errors import MemfwError, NotFoundError
from memfw.core.models import EventKind, MemoryDocument, Tier
from memfw.core.repository import Repository
from memfw.index.readonly import vault_legacy_privacy
from memfw.ports.context import (
    CLOSING_READ_TIMEOUT_S,
    MAX_CLOSING_CITED_IDS,
    MAX_METERING_SLOT_IDS,
    ContextPack,
    ContextSlot,
    ContextSlotProvider,
    SlotRequest,
)
from memfw.ports.fts import (
    DEFAULT_FTS_TERM_FALLBACK,
    FTS_TERM_FALLBACK_ENV,
    FtsTermFallback,
    validate_fts_term_fallback,
)
from memfw.ports.privacy import REMOTE_CLEARANCE, admits, effective_level, privacy_value
from memfw.ports.types import PATH_REF_RE
from memfw.ports.usage import MEMORY_ID_RULE, UsageSignal, UsageSink
from memfw.ports.working import (
    WORKING_IO_TIMEOUT_S,
    WorkingGraphStore,
    WorkingRequestError,
    WorkingStoreError,
    WorkingTimeoutError,
    validate_app_identity,
    validate_include_removed,
    validate_ops_container,
    validate_session_ref,
)
from memfw.ports.write_gate import WriteGateHook, WriteGateMode
from memfw.recall.coordinator import InflightRegistry
from memfw.retrieval.health import HEALTH_KEY, from_context_pack, from_memory_search
from memfw.searchable import (
    PROGRESS_INTENT,
    count_vault_searchable,
    is_change_event,
    validate_searchable_scope,
)

from .auth_meta import (
    classify_context_item_id,
    filter_working_nodes,
    is_memory_auth_visible,
    read_vault_memory_auth_meta,
    verify_writeback_outer,
)
from .context_cache import ContextCache, cached_core_candidates
from .context_sources import concept_catalogue, recall_feed, share_feed
from .context_validation import validate_context_call
from .index import ensure_search_index
from .recall_adapters import LoadedAdapter, RecallAdapterError, load_adapters, parse_entries
from .recall_wiring import RecallWiring, parse_wiring
from .usage import (
    RuntimeOptions,
    checked_used_request,
    read_options_from_root,
    signal_app,
)

if TYPE_CHECKING:
    from memfw.conversations import ConversationShare
    from memfw.history import TranscriptIndex
    from memfw.projection import Lifecycle
    from memfw.recall import RecallResult
    from memfw.recall.kernel import RecallKernel
    from memfw.recall.resolve import Resolver

#: Default per-provider wait in ``mode=two_stage`` (the coordinator's total
#: deadline still applies). Above the 1.5 s port default so a cold SQLite page
#: does not count as a timeout.
TWO_STAGE_PROVIDER_TIMEOUT = 3.0
#: Default total wait for all ``mode=two_stage`` providers and resolvers together.
TWO_STAGE_TOTAL_TIMEOUT = 4.0

#: The ``policy_name`` values ``Runtime.recall`` accepts.
RECALL_POLICIES = ("compat_fts", "strict")

#: Per-slot deadline of ``memory_context`` (seconds from the start of the call).
#: A slot that misses it is returned as ``degraded: timeout``.
CONTEXT_SLOT_TIMEOUTS: dict[str, float] = {
    CORE_SLOT: 10.0,
    HANDOFF_SLOT: 3.0,
    TOPICS_SLOT: 3.0,
    CURRENT_SLOT: 10.0,
    **{name: spec.timeout_s for name, spec in OPTIONAL_SLOT_SPECS.items()},
}

#: What one provider's ``observe`` hook recorded: its raw index rows keyed by
#: memory id, and its raw page payloads.
Observed = tuple[dict[str, dict[str, Any]], list[Any]]


class _CatalogTombstones:
    """Active catalog tombstones, read through one ``mode=ro`` connection per recall."""

    def __init__(self, database: str, *, strict_readonly: bool = False) -> None:
        self._connection: sqlite3.Connection | None = None
        connection: sqlite3.Connection | None = None
        try:
            raw_path = Path(database).expanduser()
            if strict_readonly:
                if raw_path.is_symlink() or not raw_path.is_file():
                    return
                db_path = raw_path.resolve()
                for base in (raw_path, db_path):
                    for suffix in ("-wal", "-journal"):
                        sidecar = Path(f"{base}{suffix}")
                        if sidecar.is_symlink() or (
                            sidecar.exists() and sidecar.stat().st_size > 0
                        ):
                            return
                uri = f"{db_path.as_uri()}?mode=ro&immutable=1"
            else:
                db_path = raw_path.absolute()
                has_sidecar = (
                    Path(f"{db_path}-wal").exists() or Path(f"{db_path}-journal").exists()
                )
                query = "mode=ro" if has_sidecar else "mode=ro&immutable=1"
                uri = f"{db_path.as_uri()}?{query}"
            connection = sqlite3.connect(uri, uri=True, timeout=5)
            connection.execute("PRAGMA query_only = ON")
            self._connection = connection
        except (OSError, sqlite3.Error, ValueError):
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
            # The admission callback turns the unavailable reader into a closed verdict.
            self._connection = None

    def get(self, memory_id: str) -> dict[str, object] | None:
        """Return the newest active marker for ``mem:<id>``; never create the database."""

        if self._connection is None:
            raise ValueError("catalog tombstones unavailable")
        try:
            row = self._connection.execute(
                """
                SELECT ref, reason, time FROM tombstones
                WHERE ref = ? ORDER BY time DESC LIMIT 1
                """,
                (f"mem:{memory_id}",),
            ).fetchone()
        except (OSError, sqlite3.Error, ValueError):
            self.close()
            raise ValueError("catalog tombstones unavailable") from None
        if row is None:
            return None
        return {"ref": row[0], "reason": row[1], "time": row[2]}

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


@dataclass(frozen=True, slots=True)
class RecallOutcome:
    """One ``Runtime.recall`` call.

    ``observed`` holds what each provider that answered (per the result's
    labels) recorded for this call, taken when the coordinator returned; a
    provider that timed out is never in it, even if its worker writes later.
    """

    result: RecallResult
    observed: dict[str, Observed] = field(default_factory=dict)
    #: Fixed codes for post-filter side effects that failed (``ACCESS_ERROR``);
    #: the hits are unaffected.
    errors: tuple[str, ...] = ()


#: The ``RecallOutcome.errors`` code when warming or logging a returned hit
#: failed (read-only log, unreadable archive): the hits are still returned.
ACCESS_ERROR = "access_not_recorded"


def _touch_returned(
    repository: Repository,
    memory_ids: Sequence[str],
    keep: Callable[[MemoryDocument], bool] | None = None,
) -> tuple[str, ...]:
    """Warm and access-log the hits ``recall`` returns, best effort.

    Per returned id, in hit order, as the direct hybrid path does per hit: a
    cold or stub memory is warmed (``autowarm``), then one ``memory_access``
    event (``operation: two_stage_retrieve``) is appended. ``keep`` (the
    interface's privacy clearance, when one is set) skips a hit the caller
    will never be shown: it is neither warmed nor logged. A failure (for
    example a read-only ``events.jsonl``) never drops a hit; it is reported
    as ``ACCESS_ERROR`` once.
    """

    failed = False
    for memory_id in dict.fromkeys(memory_ids):
        try:
            document = repository.get(memory_id)
            if keep is not None and not keep(document):
                continue
            if document.is_stub or document.tier == Tier.COLD:
                repository.autowarm(memory_id, actor="mechanism")
            repository.capture_event(
                EventKind.MEMORY_ACCESS,
                actor="mechanism",
                details={"memory_id": memory_id, "operation": "two_stage_retrieve"},
            )
        except (MemfwError, OSError, ValueError):
            failed = True
    return (ACCESS_ERROR,) if failed else ()


class Runtime:
    """Capability objects for one vault: one Runtime per Gateway.

    ``root`` is the configured vault path (``expanduser`` only, never
    resolved): a symlinked or relative root follows its target per call, so
    every call takes the caller's open ``Repository`` (resolved per call, as
    the interface opens it) and uses ``repository.root``. Holds the
    settings the interface resolved (tenant, allowed sources, embedder, entity
    flag), the two_stage timeouts, and one ``InflightRegistry`` per Runtime.

    In-flight slots are counted per provider name and shared by every caller
    of this Runtime: a hung provider holds at most ``max_inflight`` worker
    threads per Runtime, not one per call, and while it hangs every later call
    on this Runtime (from any tool) reports that provider as ``busy``.

    ``context_cache`` (C3): ``True`` (default) gives this Runtime its own
    ``ContextCache``; ``False`` or ``None`` disables caching; a
    ``ContextCache`` instance is used as given (it may be shared). The cache
    never changes ``memory_context`` output (see ``context_cache``).
    """

    def __init__(
        self,
        root: Path,
        *,
        tenant: str,
        allowed_sources: tuple[str, ...],
        embedder: Any,
        entity_enabled: bool,
        provider_timeout: float = TWO_STAGE_PROVIDER_TIMEOUT,
        total_timeout: float = TWO_STAGE_TOTAL_TIMEOUT,
        context_cache: ContextCache | bool | None = True,
        usage_signal: bool | None = None,
        record_access: bool | None = None,
        usage_sink: UsageSink | None = None,
        clearance: frozenset[str] | None = None,
        context_current: bool | None = None,
        embedding_allow_remote: bool | None = None,
        lifecycle_source: Path | None = None,
        write_gate_mode: WriteGateMode | None = None,
        write_gate_hook: WriteGateHook | None = None,
        source_app: str | None = None,
        fts_term_fallback: str | None = None,
        working_graph: bool | None = None,
        working_store: WorkingGraphStore | None = None,
        working_clock: Callable[[], datetime] | None = None,
        optional_slot_specs: Mapping[str, OptionalSlotSpec] | None = None,
        slot_providers: Mapping[str, ContextSlotProvider] | None = None,
        writeback_generators: Mapping[str, WritebackGenerator] | None = None,
    ) -> None:
        resolved_term_fallback: FtsTermFallback | None = None
        if fts_term_fallback is not None:
            resolved_term_fallback = validate_fts_term_fallback(fts_term_fallback)
        else:
            env_term_fallback = os.environ.get(FTS_TERM_FALLBACK_ENV)
            if env_term_fallback is not None and env_term_fallback != "":
                validate_fts_term_fallback(env_term_fallback)
        self._fts_term_fallback = resolved_term_fallback
        self.root = root
        #: Replaces ``runtime.recall.lifecycle_source`` when set (the C4
        #: evaluation points it at its private copy of the meta-index).
        self._lifecycle_source_override = lifecycle_source
        #: ``MEMFW_EMBEDDING_ALLOW_REMOTE``; ``None``: ``runtime.embedding.allow_remote``.
        self._embedding_allow_remote = embedding_allow_remote
        self._write_gate_mode = write_gate_mode
        self._write_gate_hook = write_gate_hook
        self._source_app = source_app
        self.tenant = tenant
        #: Privacy levels this interface may return (MM0). ``None`` filters
        #: nothing, the behaviour before MM0.
        self.clearance = clearance
        self._legacy_privacy_cache: tuple[tuple[int, int] | None, str] | None = None
        self.allowed_sources = allowed_sources
        self.embedder = embedder
        self.entity_enabled = entity_enabled
        self.provider_timeout = provider_timeout
        self.total_timeout = total_timeout
        self.recall_inflight = InflightRegistry()
        #: Slot builds still running after their deadline, per slot name (C2).
        self.context_inflight = SlotInflight()
        self.optional_slot_specs: Mapping[str, OptionalSlotSpec] = (
            MappingProxyType(dict(optional_slot_specs))
            if optional_slot_specs is not None
            else OPTIONAL_SLOT_SPECS
        )
        self._slot_providers: Mapping[str, ContextSlotProvider] = (
            MappingProxyType(dict(slot_providers))
            if slot_providers is not None
            else MappingProxyType({})
        )
        self.writeback_generators: Mapping[str, WritebackGenerator] = (
            MappingProxyType(dict(writeback_generators))
            if writeback_generators is not None
            else WRITEBACK_GENERATORS
        )
        self.context_slot_timeouts = {
            **CONTEXT_SLOT_TIMEOUTS,
            **{name: spec.timeout_s for name, spec in self.optional_slot_specs.items()},
        }
        #: The ``core`` slot's id cache (C3), or None when disabled.
        self.context_cache: ContextCache | None = _context_cache(context_cache)
        # C5/C6 switches: an explicit value (MEMFW_*) wins; otherwise vault.yaml
        # ``runtime:`` decides, read once on first use (``options``).
        self._usage_signal = usage_signal
        self._record_access = record_access
        self._context_current = context_current
        self._working_graph = working_graph
        self._usage_sink = usage_sink
        self._working_store = working_store
        self._options: RuntimeOptions | None = None
        self._options_lock = threading.Lock()
        #: ``runtime.recall.adapters`` (built once, on the first ``recall``).
        self._recall_adapters: tuple[LoadedAdapter, ...] | None = None
        self._recall_adapters_lock = threading.Lock()
        #: ``runtime.recall`` ``lifecycle_source`` and ``notes`` (read once, on first use).
        self._recall_wiring: RecallWiring | None = None
        #: The time a usage signal is stamped with (a seam for tests).
        self.usage_clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        #: The time a working graph write is stamped with (CLI passes
        #: ``invocation.clock()`` via ``working_clock``; otherwise UTC wall clock).
        self.working_clock: Callable[[], datetime] = (
            working_clock if working_clock is not None else (lambda: datetime.now(UTC))
        )
        #: Bounded synchronous wait (seconds) for context metering writes (I6: 50 ms max).
        self.context_metering_timeout_s: float = 0.05
        #: Closing history read deadline (seconds, capped by ``context_slot_timeouts["closing"]``).
        self.closing_read_timeout_s: float = CLOSING_READ_TIMEOUT_S
        self._context_metering_dropped: int = 0
        self._metering_lock = threading.Lock()

    @property
    def context_metering_dropped(self) -> int:
        """Number of context metering rows dropped after exceeding the 50 ms wait cap."""

        with self._metering_lock:
            return self._context_metering_dropped

    def ensure_index(self, repository: Repository | None = None) -> None:
        """Rebuild the memory index when it is stale (see ``ensure_search_index``).

        ``repository`` is the caller's open vault for this root. Without one
        the Runtime opens ``Repository(self.root)``, but only an existing
        vault: a missing root (or one without ``vault.yaml``) raises
        ``ValueError("vault root does not exist")``, like the MCP server's
        vault opener; it never creates one.
        """

        if repository is None:
            repository = self.open_repository()
        ensure_search_index(repository)

    def open_repository(self) -> Repository:
        """Open the existing vault at ``root``; never create one.

        A missing root (or one without ``vault.yaml``) raises
        ``ValueError("vault root does not exist")``. Opened per call from the
        configured (unresolved) root, so a symlinked or relative root follows
        its current target on every call; the Runtime never keeps one open.
        """

        root = self.root
        if not root.is_dir() or not (root / "vault.yaml").is_file():
            raise ValueError("vault root does not exist")
        return Repository(root)

    def visible(self, document: MemoryDocument) -> bool:
        """In the bound tenant and, when allowed sources are set, an allowed source.

        With a ``clearance``, also a privacy level it admits.
        """

        return self._visible(document)

    def require_visible(self, document: MemoryDocument) -> None:
        """Raise unless the caller may see ``document``.

        A memory the privacy clearance withholds raises the same
        ``NotFoundError`` as a missing one, so its existence is not revealed;
        any other rule keeps the tenant message.
        """

        if not self.privacy_admits(document):
            raise NotFoundError(f"Memory not found: {document.id}")
        if not self._visible(document):
            raise ValueError("memory is not visible in this tenant")

    def _legacy_legacy_privacy(self) -> str:
        """The vault's ``legacy_privacy_default``, re-read when ``vault.yaml`` changes."""

        path = self.root / "vault.yaml"
        try:
            stat = path.stat()
            key: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            key = None
        cached = self._legacy_privacy_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        value = vault_legacy_privacy(self.root)
        self._legacy_privacy_cache = (key, value)
        return value

    legacy_privacy = _legacy_legacy_privacy

    def _question_keep(self) -> Callable[[MemoryDocument], bool] | None:
        """Which open questions may label a hit: ``None`` (all) without a clearance."""

        return None if self.clearance is None else self.privacy_admits

    def privacy_admits(self, document: MemoryDocument) -> bool:
        """Whether the clearance admits ``document`` (always, without a clearance)."""

        if self.clearance is None:
            return True
        legacy = self.legacy_privacy()
        try:
            from memfw.core.catalog_admit import admit_document_privacy
        except ImportError:
            level = effective_level(
                document.privacy,
                document.tags,
                legacy=legacy,
                sensitivity=document.top_level_sensitivity,
            )
            return admits(self.clearance, level)
        return admit_document_privacy(
            document,
            clearance=self.clearance,
            legacy_privacy=legacy,
        )

    # --- runtime options and memory_used (C5, C6) ------------------------------

    def options(self) -> RuntimeOptions:
        """The usage, record-access and ``current`` slot switches (``memfw.runtime.usage``).

        Explicit values (``build_runtime`` arguments, i.e. ``MEMFW_USAGE_SIGNAL``
        and ``MEMFW_RECORD_ACCESS``, and ``context_current``) win; for one left
        ``None`` the vault's ``runtime:`` section decides (``current_ttl_days``
        always comes from it). A successful read is kept for the Runtime's
        life; ``vault.yaml`` is not read when the first two are explicit and
        ``context_current`` is ``False``. No
        vault, or an unreadable ``vault.yaml``, fails closed (usage off, access
        not recorded) and is not cached: the next use reads again.
        """

        with self._options_lock:
            if self._options is not None:
                return self._options
            from_vault, cacheable = read_options_from_root(self.root)
            usage_enabled = (
                from_vault.usage_enabled if self._usage_signal is None else self._usage_signal
            )
            options = RuntimeOptions(
                usage_enabled=usage_enabled,
                record_access=(
                    from_vault.record_access if self._record_access is None else self._record_access
                ),
                context_current=(
                    from_vault.context_current
                    if self._context_current is None
                    else self._context_current
                ),
                current_ttl_days=from_vault.current_ttl_days,
                working_enabled=(
                    from_vault.working_enabled
                    if self._working_graph is None
                    else self._working_graph
                ),
                working_max_age_days=from_vault.working_max_age_days,
                working_max_rows=from_vault.working_max_rows,
                context_extended=from_vault.context_extended,
                context_task=from_vault.context_task,
                context_recall=from_vault.context_recall,
                context_metering=bool(
                    from_vault.usage_enabled and from_vault.context_metering_flag and usage_enabled
                ),
                context_metering_flag=from_vault.context_metering_flag,
            )
            if cacheable:
                self._options = options
            return options

    def embedding_allow_remote(self, repository: Repository | None = None) -> bool:
        """Whether an off-host embedder may receive ``local-private``/``unknown`` memories.

        The explicit setting (``MEMFW_EMBEDDING_ALLOW_REMOTE``) wins; otherwise
        ``vault.yaml`` ``runtime.embedding.allow_remote`` (a boolean, default
        ``false``; anything else, a missing vault or an unreadable file is
        ``false``). Read only when the embedder is off-host
        (``memfw.notes.http.embedder_sends_off_host``), so a loopback or
        in-process embedder never reads it. Off, only ``public``/``shared``
        memories are embedded (``memfw.memory_hybrid``).
        """

        if self._embedding_allow_remote is not None:
            return self._embedding_allow_remote
        if self.embedder is None:
            return False
        from memfw.notes.http import embedder_sends_off_host

        if not embedder_sends_off_host(self.embedder):
            return False
        try:
            config = (repository or self.open_repository()).read_config()
        except (MemfwError, OSError, ValueError):
            return False
        section = config.get("runtime")
        if not isinstance(section, dict):
            return False
        embedding = section.get("embedding")
        if not isinstance(embedding, dict):
            return False
        return embedding.get("allow_remote") is True

    def usage_enabled(self) -> bool:
        """Whether ``memory_used`` is registered (default off)."""

        return self.options().usage_enabled

    def working_enabled(self) -> bool:
        """Whether the session working graph is enabled (L3b, default off)."""

        return self.options().working_enabled

    def working_store(self, repository: Repository) -> WorkingGraphStore:
        """The working graph store for ``repository`` (never inside the vault)."""

        if self._working_store is not None:
            return self._working_store
        from memfw.working.store import SqliteWorkingGraphStore, working_store_path

        opts = self.options()
        return SqliteWorkingGraphStore(
            working_store_path(repository.root),
            vault_root=repository.root,
            max_age_days=opts.working_max_age_days,
            max_rows=opts.working_max_rows,
            clock=self.working_clock,
        )

    def working_update(
        self,
        *,
        session_ref: object,
        ops: object,
        app: str,
    ) -> dict[str, Any]:
        """Validate and apply working graph ops for ``(app, session_ref)``."""

        norm_app = validate_app_identity(signal_app(app))
        ref = validate_session_ref(session_ref)
        op_list = validate_ops_container(ops)
        repository = self.open_repository()
        try:
            return self.working_store(repository).update(
                app=norm_app,
                session_ref=ref,
                ops=op_list,
                deadline=time.monotonic() + WORKING_IO_TIMEOUT_S,
            )
        except WorkingTimeoutError as exc:
            raise WorkingStoreError("store_unavailable") from exc

    def working_read(
        self,
        *,
        session_ref: object,
        include_removed: object = False,
        app: str,
    ) -> dict[str, Any]:
        """Read working graph nodes for ``(app, session_ref)`` without creating storage."""

        norm_app = validate_app_identity(signal_app(app))
        ref = validate_session_ref(session_ref)
        show_removed = validate_include_removed(include_removed)
        repository = self.open_repository()
        try:
            payload = self.working_store(repository).read(
                app=norm_app,
                session_ref=ref,
                include_removed=show_removed,
                deadline=time.monotonic() + WORKING_IO_TIMEOUT_S,
            )
        except WorkingTimeoutError as exc:
            raise WorkingStoreError("store_unavailable") from exc
        # One catalog verdict for this read. Admission off excludes nothing;
        # an unreadable catalog excludes every memory id and does not raise.
        catalog_excluded = self._catalog_memory_exclusion()
        payload["nodes"] = self._filter_working_nodes(
            repository,
            payload["nodes"],
            policy_name="compat_fts",
            now=datetime.now(UTC),
            catalog_excluded=catalog_excluded,
        )
        return payload

    def record_access(self) -> bool:
        """Whether search modes append ``memory_access`` events and warm hits (default on)."""

        return self.options().record_access

    def usage_sink(self, repository: Repository) -> UsageSink:
        """The sink for this vault: the injected one, else SQLite when enabled, else null."""

        if self._usage_sink is not None:
            return self._usage_sink
        if not self.usage_enabled():
            from memfw.ports.reference.usage import NullUsageSink

            return NullUsageSink()
        from memfw.usage import SqliteUsageSink, projection_path

        return SqliteUsageSink(projection_path(repository.root))

    def memory_used(self, ids: object, session_ref: object, *, app: str) -> dict[str, Any]:
        """``memory_used``: record one usage signal; never touch a memory or the vault.

        ``ids`` (1 to ``MAX_USAGE_IDS`` strings) and ``session_ref`` (an opaque
        token) are checked by shape first (``ValueError``). Then the vault is
        opened and each well-formed id read: an id that does not exist, is
        unreadable, or is outside the caller's tenant or allowed sources (the
        ``memory_get`` rule) is dropped. The rest, if any, become one
        ``UsageSignal`` (ids, ``session_ref``, the calling app, the time) for
        ``usage_sink``. A sink failure is swallowed: the signal is best effort.
        The answer's content is the same whatever was dropped or recorded. That
        is not a hiding guarantee: timing differs (a kept id costs a write), and
        ``memory_get`` already tells a visible id from an unknown one.
        """

        wanted, ref = checked_used_request(ids, session_ref)
        repository = self.open_repository()
        legacy = vault_legacy_privacy(repository.root)
        kept_list: list[str] = []
        # r22 I5: v0.8.0 read each id via ``Repository.get``, which refuses a vault
        # with a pending multi-file transaction (``.pending.json``), so every id
        # was silently omitted. Keep that exact check ahead of the minimal
        # metadata read; the answer stays ``{"ok": True}``.
        try:
            repository.assert_no_pending()
        except (MemfwError, OSError):
            wanted = ()
        for memory_id in wanted:
            meta = read_vault_memory_auth_meta(repository.root, memory_id)
            if meta is None:
                continue
            if is_memory_auth_visible(
                meta,
                tenant=self.tenant,
                allowed_sources=self.allowed_sources,
                clearance=self.clearance,
                legacy_privacy=legacy,
                policy_name="compat_fts",
                exclude_change_events=False,
            ):
                kept_list.append(memory_id)
        kept = tuple(kept_list)
        now = self.usage_clock()
        normalized_app = signal_app(app)
        if kept:
            signal = UsageSignal(memory_ids=kept, session_ref=ref, app=normalized_app, at=now)
            try:
                self.usage_sink(repository).record(signal)
            except Exception:  # noqa: BLE001 - best effort; the answer must not depend on it
                pass
        if self.context_metering_enabled() and isinstance(ids, list):
            item_candidates = tuple(
                dict.fromkeys(
                    item
                    for item in ids
                    if isinstance(item, str)
                    and not MEMORY_ID_RULE.fullmatch(item)
                    and PATH_REF_RE.fullmatch(item)
                )
            )
            if item_candidates:
                try:
                    sink = self.usage_sink(repository)
                    returned_fn = getattr(sink, "returned_item_ids", None)
                    record_items_fn = getattr(sink, "record_used_items", None)
                    if callable(returned_fn) and callable(record_items_fn):
                        from .search import _supports_kwarg

                        scope_hash = self._context_scope_hash()
                        returned_kwargs: dict[str, Any] = {
                            "session_ref": ref,
                            "app": normalized_app,
                            "now": now,
                        }
                        if _supports_kwarg(returned_fn, "scope_hash"):
                            returned_kwargs["scope_hash"] = scope_hash
                        returned = set(returned_fn(**returned_kwargs))
                        kept_items = tuple(
                            item
                            for item in item_candidates
                            if item in returned
                            and self._item_report_visible(item, vault_root=repository.root)
                        )
                        if kept_items:
                            record_kwargs: dict[str, Any] = {
                                "session_ref": ref,
                                "app": normalized_app,
                                "at": now,
                            }
                            if _supports_kwarg(record_items_fn, "scope_hash"):
                                record_kwargs["scope_hash"] = scope_hash
                            record_items_fn(kept_items, **record_kwargs)
                except Exception:  # noqa: BLE001 - best effort; never alters the answer
                    pass
        return {"ok": True}

    # --- memory_search (A3b) ----------------------------------------------------

    def search(
        self,
        query: str,
        limit: int = 10,
        *,
        mode: str = "hybrid",
        source: str = "",
        include_history: bool = False,
        as_of: str | None = None,
        rounds: int | None = None,
        scope: object = "",
        policy: str | None = "compat_fts",
        labels: bool = False,
        client_message: Callable[[str, Path], str] | None = None,
        app: str | None = None,
        include_change_events: bool = False,
        intent: str | None = None,
        search_scope: str | None = None,
        read_only: bool = False,
    ) -> dict[str, Any]:
        """``memory_search``: check the arguments, open the vault, run ``mode``.

        Checks, in this order and before the vault is opened (each raises
        ``ValueError``): a non-blank ``query`` (``query required``); ``policy``
        (``None``/``""`` mean ``compat_fts``) one of ``RECALL_POLICIES``
        (``unknown policy``) and other than ``compat_fts`` only with
        ``mode=two_stage`` (``policy only applies to mode=two_stage``);
        ``scope`` ``None`` or a string of at most 512 characters (``scope must
        be a string``, ``scope too long``; it is stripped); an explicit
        ``source`` in the allowed sources when they are set (``source is not
        allowed for this account``). Then ``open_repository`` (per call) and
        the mode: fts (the shared read-only reader), hybrid and vector
        (``MemoryHybridRetriever``), multihop, two_stage (``recall``), plus
        ontology alias expansion and the U2 labels; rows are built here.
        ``labels=true`` also gives every row, in every mode, the U5
        ``corroboration`` field as ``app`` (the calling app) may see it
        (``memfw.runtime.corroboration``); ``app`` is read for nothing else.

        ``client_message(text, root)`` cleans error texts that may name vault
        paths (the MCP server passes its own); the default returns the text.

        The payload also carries ``retrieval_health`` (``retrieval-health/1``,
        ``memfw.retrieval.health``), derived from its own ``degraded``,
        ``errors`` and ``recall`` fields; rows, order and scores are unchanged.
        """

        from .search import checked_scope, memory_search, resolve_scopes

        if not query.strip():
            raise ValueError("query required")
        if policy is None or policy == "":
            policy = "compat_fts"  # absent, as before this argument existed
        if policy not in RECALL_POLICIES:
            raise ValueError("unknown policy")
        if mode != "two_stage" and policy != "compat_fts":
            raise ValueError("policy only applies to mode=two_stage")
        if not isinstance(include_change_events, bool):
            raise ValueError("include_change_events must be a boolean")
        if intent is not None and not isinstance(intent, str):
            raise ValueError("intent must be a string")
        cleaned_scope = checked_scope(scope)
        doc_scope, _ontology_scope = resolve_scopes(cleaned_scope, search_scope)
        if source and self.allowed_sources and source not in self.allowed_sources:
            raise ValueError("source is not allowed for this account")
        repository = self.open_repository()
        payload = memory_search(
            self,
            repository,
            query,
            limit,
            mode=mode,
            source=source,
            include_history=include_history,
            as_of=as_of,
            rounds=rounds,
            scope=cleaned_scope,
            policy=policy,
            labels=labels,
            client_message=client_message or _plain_message,
            app=app,
            include_change_events=include_change_events,
            intent=intent,
            search_scope=search_scope,
            read_only=read_only,
        )
        accounting = count_vault_searchable(self._visible_vault_documents(repository))
        health_kwargs: dict[str, Any] = {}
        if (
            accounting["change_event_documents"] > 0
            or doc_scope != "memories"
            or include_change_events
            or intent is not None
            or search_scope is not None
        ):
            health_kwargs = accounting
        # Read from the payload's own signals only; nothing above changes.
        health = from_memory_search(
            payload,
            requested_mode=mode,
            semantic_configured=self.embedder is not None,
            **health_kwargs,
        )
        import os

        catalog_database = os.environ.get("MEMFW_CATALOG_DB")
        if catalog_database:
            import sqlite3

            from memfw.core.catalog_admit import registered_projection_health

            try:
                projections = registered_projection_health(
                    catalog_database, strict_readonly=read_only
                )
            except (OSError, sqlite3.Error, TypeError, ValueError):
                projections = None
            health["projections"] = projections or []
            unavailable = (
                {"catalog"}
                if projections is None
                else {str(row["name"]) for row in projections if not row["fresh"]}
            )
            if unavailable:
                health["reasons"] = sorted(
                    set(health["reasons"])
                    | {f"source_unavailable:{name}" for name in sorted(unavailable)}
                )
                if health["mode"] == "full":
                    health["mode"] = "degraded"
                    health["confidence"] = "medium"
                    health["note"] = "部分投影不是最新或其来源不可用。"
        payload[HEALTH_KEY] = health
        return payload

    def recall_query(
        self,
        query: str,
        limit: int = 10,
        *,
        scope: str = "memories",
        intent: str | None = None,
        policy: str = "compat_fts",
        source: str = "",
        include_history: bool = False,
        as_of: str | None = None,
        include_change_events: bool = False,
        app: str | None = None,
        read_only: bool = False,
    ) -> dict[str, Any]:
        """Two-stage recall entry point with strict searchable-scope and intent handling."""

        validated_scope = validate_searchable_scope(scope, allow_empty=True)
        payload = self.search(
            query,
            limit,
            mode="two_stage",
            source=source,
            include_history=include_history,
            as_of=as_of,
            policy=policy,
            include_change_events=include_change_events,
            intent=intent,
            search_scope=validated_scope,
            app=app,
            read_only=read_only,
        )
        if intent is not None and intent != PROGRESS_INTENT:
            payload["events"] = []
        return payload

    # --- memory_remember, memory_related, memory_status (A3b) -------------------

    def remember(
        self,
        content: str,
        title: str,
        *,
        tags: list[str] | None,
        related: list[str] | None,
        privacy: str | None = None,
    ) -> dict[str, Any]:
        """Stage ``content`` as a candidate under ``_candidates/remember/`` (no authority).

        ``privacy`` (MM0) must be one of the three levels when given.
        """

        from .memories import REMEMBER_MAX_BYTES, stage_remember

        checked_privacy = privacy_value(privacy)

        if len(content.encode("utf-8")) > REMEMBER_MAX_BYTES:
            raise ValueError("content exceeds 64 KiB")
        text = content.strip()
        if not text:
            raise ValueError("content required")
        repository = self.open_repository()
        return stage_remember(
            self.root,
            repository,
            text,
            title,
            tenant=self.tenant,
            embedder=self.embedder,
            tags=tags,
            related=related,
            privacy=checked_privacy,
            embedding_allow_remote=self.embedding_allow_remote(repository),
            allowed_sources=tuple(self.allowed_sources),
            # Tenant, allowed sources and the privacy clearance: a suggestion
            # never names a memory this caller could not read.
            visible=self._visible,
            record_access=self.record_access(),
            write_gate_hook=self._write_gate_hook,
            write_gate_mode=self._write_gate_mode,
            source_app=self._source_app,
        )

    def related(self, repository: Repository, memory_id: str, limit: int) -> dict[str, Any]:
        """``memory_related`` for a memory visible to this Runtime's caller."""

        import os

        from memfw.related import related_query_embedder

        from .memories import related_memories
        from .settings import embedder_from_env

        embedder = self.embedder
        if os.environ.get("MEMFW_CATALOG_EMBEDDER_RELATED") == "1" and os.environ.get(
            "MEMFW_EMBEDDING_URL"
        ):
            embedder = embedder_from_env(os.environ, switch="MEMFW_CATALOG_EMBEDDER_RELATED")
        with related_query_embedder(embedder):
            return related_memories(
                self.root,
                repository,
                memory_id,
                limit,
                tenant=self.tenant,
                visible=self._visible,
                require=self.require_visible,
            )

    def status(self, repository: Repository) -> dict[str, Any]:
        """``memory_status``: visible memories per layer and tier, and the log head."""

        from .memories import vault_status

        return vault_status(repository, visible=self._visible)

    # --- conversations and history (A3b) ----------------------------------------

    def _working_graph_reader(
        self, repository: Repository
    ) -> Callable[[str, str], list[dict[str, Any]]]:
        store = self.working_store(repository)

        def _read(owner_app: str, session_ref: str) -> list[dict[str, Any]]:
            result = store.read(app=owner_app, session_ref=session_ref, include_removed=False)
            # One catalog verdict for this handoff attachment. Unset clearance
            # is the remote set. The filter does not read the catalog again.
            catalog_excluded = self._catalog_memory_exclusion()
            return self._filter_working_nodes(
                repository,
                result["nodes"],
                policy_name="compat_fts",
                now=datetime.now(UTC),
                catalog_excluded=catalog_excluded,
            )

        return _read

    def conversation_share(self, app: str) -> ConversationShare:
        """The shared conversation store as ``app`` sees it.

        ``app`` is required and may not be the reserved operator name; the
        vault must exist.
        """

        from .sharing import check_conversation_app, open_share

        check_conversation_app(app)
        repository = self.open_repository()
        working_reader = self._working_graph_reader(repository) if self.working_enabled() else None
        # The embedder serves only ``conversations_search(mode=two_stage)``.
        return open_share(self.root, app, embedder=self.embedder, working_graph=working_reader)

    def history_scoped(
        self, repository: Repository, app: str, *, refresh_seconds: float
    ) -> tuple[TranscriptIndex, frozenset[str] | None]:
        """The transcript index and the source names ``app`` may read (``None``: all).

        The same visibility as the conversation share: a source named after
        an opted-out app or with ``readable: false`` is never returned, and
        the caller's own rule applies (opted out or ``can_read: false`` is
        refused; a ``can_read`` list narrows the sources).
        """

        from .sharing import history_scoped

        return history_scoped(repository, app, refresh_seconds=refresh_seconds)

    @staticmethod
    def history_ref_source(ref: str) -> str:
        """The source name of a history ``ref`` (``SOURCE:FILE@OFFSET``)."""

        from .sharing import ref_source

        return ref_source(ref)

    # --- dreams (A3b) -------------------------------------------------------------

    def dream_run(
        self,
        repository: Repository,
        *,
        now: datetime,
        dry_run: bool,
        focus: str,
        all_memories: bool,
        limit: int,
        max_sessions: int,
        source: str,
        since: str,
        until: str,
        stale_days: int,
        min_events: int,
    ) -> dict[str, Any]:
        """One dream for this tenant, without a judge or a transcript index refresh."""

        from .dreams import run_interface_dream

        return run_interface_dream(
            repository,
            now=now,
            dry_run=dry_run,
            tenant=self.tenant,
            focus=focus,
            all_memories=all_memories,
            limit=limit,
            max_sessions=max_sessions,
            source=source,
            since=since,
            until=until,
            stale_days=stale_days,
            min_events=min_events,
            write_gate_hook=self._write_gate_hook,
            write_gate_mode=self._write_gate_mode,
            source_app=self._source_app,
        )

    def staged_dreams(self, repository: Repository) -> tuple[list[dict[str, Any]], list[str]]:
        """This tenant's staged dreams, newest first, and the entries skipped."""

        from .dreams import staged_dreams

        return staged_dreams(repository, tenant=self.tenant)

    def _two_stage_providers(
        self,
        root: Path,
        *,
        source: str,
        include_history: bool,
        scope: str,
        observe: Callable[[str], Any],
        change_event_mode: str = "exclude",
        term_fallback: str | None = None,
        read_only: bool = False,
    ) -> tuple[list[Any], dict[str, Any]]:
        """The ``two_stage`` providers and their configs for one call.

        ``observe(name)`` returns the hook that records that provider's raw
        rows for this call only. A seam for tests, which add stub providers.
        """

        from memfw.ports import RecallBudget
        from memfw.recall import ProviderConfig
        from memfw.recall.builtin import FtsProvider, HybridProvider

        from .search import _supports_kwarg

        allowed = tuple(self.allowed_sources)
        budget = RecallBudget(timeout_seconds=self.provider_timeout)
        fts_kwargs: dict[str, Any] = {}
        fts_scope = scope
        if _supports_kwarg(FtsProvider, "change_event_mode"):
            fts_kwargs["change_event_mode"] = change_event_mode
        elif change_event_mode == "only":
            if _supports_kwarg(FtsProvider, "only_change_events"):
                fts_kwargs["only_change_events"] = True
            else:
                fts_scope = "events"
        elif change_event_mode == "include":
            if _supports_kwarg(FtsProvider, "include_change_events"):
                fts_kwargs["include_change_events"] = True
        if term_fallback is not None and _supports_kwarg(FtsProvider, "term_fallback"):
            fts_kwargs["term_fallback"] = term_fallback
        if read_only and _supports_kwarg(FtsProvider, "read_only"):
            fts_kwargs["read_only"] = True

        providers: list[Any] = [
            FtsProvider(
                root,
                source=source,
                include_history=include_history,
                scope=fts_scope,
                allowed_sources=allowed,
                observe=observe("fts"),
                **fts_kwargs,
            )
        ]
        configs: dict[str, Any] = {"fts": ProviderConfig(budget=budget)}
        if self.embedder:
            hybrid_kwargs: dict[str, Any] = {}
            if _supports_kwarg(HybridProvider, "change_event_mode"):
                hybrid_kwargs["change_event_mode"] = change_event_mode
            elif change_event_mode == "only":
                if _supports_kwarg(HybridProvider, "only_change_events"):
                    hybrid_kwargs["only_change_events"] = True
            elif change_event_mode == "include":
                if _supports_kwarg(HybridProvider, "include_change_events"):
                    hybrid_kwargs["include_change_events"] = True
            if read_only and _supports_kwarg(HybridProvider, "read_only"):
                hybrid_kwargs["read_only"] = True
            providers.append(
                HybridProvider(
                    root,
                    embedder=self.embedder,
                    source=source,
                    include_history=include_history,
                    allowed_sources=allowed,
                    entity_enabled=self.entity_enabled,
                    observe=observe("hybrid"),
                    embedding_allow_remote=self.embedding_allow_remote(),
                    **hybrid_kwargs,
                )
            )
            configs["hybrid"] = ProviderConfig(budget=budget)
        return providers, configs

    def recall_adapters(
        self, repository: Repository, *, taken: Sequence[str] = ()
    ) -> tuple[LoadedAdapter, ...]:
        """The operator's ``runtime.recall.adapters`` (``memfw.runtime.recall_adapters``).

        Read and built on first use, then kept for the Runtime's life (restart
        to pick up a change), so an adapter keeps its state (an index, a
        connection) between calls. No key: none, and nothing is imported. An
        unreadable ``vault.yaml`` adds none and is read again next time (fewer
        providers is the closed side). A malformed entry or an adapter that
        cannot be built raises ``RecallAdapterError`` every time (fail closed).

        Factories run outside the lock, so a slow one never blocks another
        caller; concurrent first calls may each build the adapters, and the
        first set stored is the one every caller uses (the others are dropped).
        Factories should therefore be cheap: no network or heavy I/O, which
        belongs in ``available()``/``search()``.
        """

        with self._recall_adapters_lock:
            if self._recall_adapters is not None:
                return self._recall_adapters
        try:
            config = repository.read_config()
        except (MemfwError, OSError, ValueError):
            return ()
        entries = parse_entries(config)
        loaded = (
            load_adapters(entries, root=repository.root, embedder=self.embedder, taken=taken)
            if entries
            else ()
        )
        with self._recall_adapters_lock:
            if self._recall_adapters is None:
                self._recall_adapters = loaded
            return self._recall_adapters

    def recall_wiring(self, repository: Repository | None = None) -> RecallWiring:
        """The operator's ``runtime.recall`` wiring (``memfw.runtime.recall_wiring``).

        ``lifecycle_source`` and ``notes``, read on first use and kept for the
        Runtime's life (restart to pick up a change). No key: the defaults
        (``RecallWiring()``), and every output is what it was. No vault (no
        ``vault.yaml``) gives the defaults and is checked again next time.
        A ``vault.yaml`` that exists but cannot be read or parsed raises
        ``RecallAdapterError("bad_config")`` (not cached): it might name a
        ``lifecycle_source``, so it never silently widens strict recall. A
        malformed value raises ``RecallAdapterError`` every time (fail
        closed).
        """

        with self._recall_adapters_lock:
            if self._recall_wiring is not None:
                return self._recall_wiring
        if repository is None:
            try:
                repository = self.open_repository()
            except ValueError:
                return RecallWiring()  # no vault: nothing is configured
        config_path = repository.config_path
        if not config_path.exists() and not config_path.is_symlink():
            return RecallWiring()
        try:
            config = repository.read_config()
        except (MemfwError, OSError, ValueError):
            raise RecallAdapterError("bad_config") from None
        wiring = parse_wiring(config, root=repository.root)
        if self._lifecycle_source_override is not None:
            from dataclasses import replace

            wiring = replace(wiring, lifecycle_source=self._lifecycle_source_override)
        with self._recall_adapters_lock:
            if self._recall_wiring is None:
                self._recall_wiring = wiring
            return self._recall_wiring

    def fts_term_fallback(self, repository: Repository | None = None) -> FtsTermFallback:
        """Resolved ``recall.fts.term_fallback`` (explicit > env > ``vault.yaml`` > ``'off'``)."""

        wiring = self.recall_wiring(repository)
        if self._fts_term_fallback is not None:
            return self._fts_term_fallback
        env_val = os.environ.get(FTS_TERM_FALLBACK_ENV)
        if env_val is not None and env_val != "":
            return validate_fts_term_fallback(env_val)
        if wiring.fts_term_fallback is not None:
            return wiring.fts_term_fallback
        return DEFAULT_FTS_TERM_FALLBACK

    def configured_lifecycle(self, repository: Repository | None = None) -> Lifecycle | None:
        """The ``lifecycle_source`` meta-index, or ``None`` when none is configured.

        ``None`` keeps the vault-only reading of ``memory_context`` strict and
        the open-question queue and labels. A configured file is read through
        ``memfw.projection.load_lifecycle`` (cached while it is unchanged; a
        missing or unreadable one is ``unreadable``, which fails closed).
        """

        source = self.recall_wiring(repository).lifecycle_source
        if source is None:
            return None
        from memfw.projection import load_lifecycle

        root = repository.root if repository is not None else self.root
        return load_lifecycle(root, source)

    def _notes_schemes(
        self, repository: Repository, *, read_only: bool = False
    ) -> dict[str, Resolver] | None:
        """``{"kh": NotesSegmentResolver}`` when ``runtime.recall.notes`` is set, else ``None``.

        The resolver's clearance is this Runtime's (``MEMFW_MCP_CLEARANCE``),
        else ``public,shared``: without a clearance, ``local-private`` notes
        are never resolved.
        """

        notes = self.recall_wiring(repository).notes
        if notes is None:
            return None
        from memfw.ports.privacy import REMOTE_CLEARANCE
        from memfw.recall.builtin import NotesSegmentResolver

        clearance = REMOTE_CLEARANCE if self.clearance is None else self.clearance
        resolver_kwargs: dict[str, Any] = {
            "clearance": clearance,
            "legacy_privacy_default": notes.legacy_privacy,
            "tenant": notes.tenant,
        }
        if read_only and self._kwarg_supported(NotesSegmentResolver, "read_only"):
            resolver_kwargs["read_only"] = True
        return {
            "kh": NotesSegmentResolver(
                notes.root,
                notes.index,
                **resolver_kwargs,
            )
        }

    def _access_keep(self, change_event_mode: str) -> Callable[[MemoryDocument], bool] | None:
        base = None if self.clearance is None else self.privacy_admits
        if change_event_mode == "include":
            return base
        want_event = change_event_mode == "only"

        def keep(document: MemoryDocument) -> bool:
            if base is not None and not base(document):
                return False
            return is_change_event(document) is want_event

        return keep

    def recall(
        self,
        repository: Repository,
        query: str,
        *,
        limit: int,
        policy_name: str,
        source: str,
        include_history: bool,
        as_of: datetime | None,
        scope: str,
        change_event_mode: str = "exclude",
        read_only: bool = False,
    ) -> RecallOutcome:
        """Run the ``two_stage`` providers through the coordinator.

        ``repository`` is the caller's open vault (its resolved ``root`` is
        used, so recall reads the same target as ``ensure_index`` and the
        other modes of that call). ``limit`` is the page size, already
        clamped by the caller; ``as_of`` is already parsed. ``policy_name``
        is ``"compat_fts"`` or ``"strict"``; any other value raises
        ``ValueError`` (fail closed) before a provider runs. Providers: FTS
        always, plus hybrid when an embedder is configured, plus the
        operator's ``runtime.recall.adapters`` (``recall_adapters``; none by
        default, a bad entry raises ``RecallAdapterError``). Call
        ``ensure_index`` first: the coordinator's deadline starts here.

        Providers are read-only: none appends an event or warms a memory.
        After the filter and fusion, unless ``record_access()`` is off (the
        session-safe setting, C6), each returned hit that is cold or a stub
        is warmed and gets one ``memory_access`` event (``operation:
        two_stage_retrieve``, the same shape the direct hybrid path writes),
        so a hit the policy dropped (privacy, tenant, source, validity) is
        never warmed or access-logged. This is best effort: a failure is
        reported in ``RecallOutcome.errors`` and never drops a hit.

        Warming happens here, before the caller builds rows, but the rows
        are built from what the providers saw: for a hit this call warmed,
        the provider's index row describes the pre-warm version, so its row
        is marked ``stale`` on this call (the vault file changed: tier and
        version). The next call's index refresh makes it fresh. Direct
        ``mode=hybrid`` marks a warmed hit ``stale`` the same way (and until
        its vector index is rebuilt).

        Known race: the caller builds rows after this returns and re-checks
        each hit against the vault; a hit removed or changed in between is
        logged here but not shown. Logging follows the coordinator's output,
        not the final rows.
        """

        if policy_name not in RECALL_POLICIES:
            raise ValueError("unknown policy")
        if change_event_mode not in ("exclude", "only", "include"):
            raise ValueError("unknown change_event_mode")
        root = repository.root

        # Imported here so callers that never recall never load them.
        from memfw.recall import Coordinator
        from memfw.recall.builtin import default_resolvers

        moment = datetime.now(UTC)
        captured: dict[str, Observed] = {}

        def observe(name: str) -> Callable[[Any, Any], None]:
            def record(items: Any, payloads: Any) -> None:
                # One assignment, so a late (timed-out) worker never leaves
                # a half-written entry.
                captured[name] = (
                    {str(item.get("id") or ""): dict(item) for item in items},
                    [dict(payload) for payload in payloads],
                )

            return record

        from .search import _supports_kwarg

        resolved_term_fallback = self.fts_term_fallback(repository)
        provider_kwargs: dict[str, Any] = {}
        if _supports_kwarg(self._two_stage_providers, "change_event_mode"):
            provider_kwargs["change_event_mode"] = change_event_mode
        elif change_event_mode != "exclude":
            provider_kwargs["change_event_mode"] = change_event_mode
        if _supports_kwarg(self._two_stage_providers, "term_fallback"):
            provider_kwargs["term_fallback"] = resolved_term_fallback
        if read_only and _supports_kwarg(self._two_stage_providers, "read_only"):
            provider_kwargs["read_only"] = True
        providers, configs = self._two_stage_providers(
            root,
            source=source,
            include_history=include_history,
            scope=scope,
            observe=observe,
            **provider_kwargs,
        )
        adapters = self.recall_adapters(
            repository, taken=[str(getattr(p, "name", "")) for p in providers]
        )
        if adapters:
            from memfw.ports import RecallBudget
            from memfw.recall import ProviderConfig

            for adapter in adapters:
                name = adapter.provider.name
                if name in configs or any(getattr(p, "name", None) == name for p in providers):
                    raise RecallAdapterError("duplicate_name")
                providers.append(adapter.provider)
                timeout = adapter.timeout_seconds or self.provider_timeout
                configs[name] = ProviderConfig(
                    weight=adapter.weight, budget=RecallBudget(timeout_seconds=timeout)
                )
        filter_policy = self._filter_policy(
            policy_name,
            source=source,
            include_history=include_history,
            as_of=as_of,
            change_event_mode=change_event_mode,
        )
        if change_event_mode == "only" and configs:
            from dataclasses import replace

            event_overfetch = max(1, (50 + limit - 1) // max(1, limit))
            configs = {
                name: replace(cfg, overfetch=max(cfg.overfetch, event_overfetch))
                for name, cfg in configs.items()
            }
        wiring = self.recall_wiring(repository)
        # One meta-index snapshot judges the whole call (resolve and labels).
        lifecycle = self.configured_lifecycle(repository)
        import os

        catalog_enabled = os.environ.get("MEMFW_CATALOG_ADMIT_RECALL") == "1"
        catalog_database = os.environ.get("MEMFW_CATALOG_DB") if catalog_enabled else None
        catalog_tombstones = (
            _CatalogTombstones(catalog_database, strict_readonly=read_only)
            if catalog_database
            else None
        )
        catalog_admission: Callable[[Any, Any, datetime], Any] | None = None
        if catalog_enabled:
            from memfw.recall.policy import Verdict, catalog_evaluate

            def admit_with_tombstone(meta: Any, policy: Any, now: datetime) -> Any:
                tombstone = None
                if meta is not None and catalog_tombstones is not None:
                    try:
                        tombstone = catalog_tombstones.get(meta.memory_id)
                    except ValueError:
                        return Verdict("missing_meta")
                return catalog_evaluate(meta, policy, now=now, tombstone=tombstone)

            # Without a configured database the coordinator keeps its previous
            # flag-on path; with one, catalog admission also guards the first pass.
            catalog_admission = admit_with_tombstone
        coordinator = Coordinator(
            providers,
            # ``lifecycle_source`` unset: the vault's default meta-index, as
            # before; ``notes`` unset: no ``kh:`` resolver, as before.
            resolvers=default_resolvers(
                root,
                lifecycle_source=wiring.lifecycle_source,
                schemes=self._notes_schemes(repository, read_only=read_only),
                lifecycle=lifecycle,
            ),
            configs=configs,
            inflight=self.recall_inflight,
            total_timeout=self.total_timeout,
            fusion=wiring.fusion,
            # One instant for the whole call: the coordinator's filter and the
            # open-question labels judge validity at the same ``now``.
            clock=lambda: moment,
            admission=catalog_admission if catalog_database else None,
        )
        try:
            result = coordinator.search(query, limit=limit, policy=filter_policy)
            if catalog_enabled:
                # Recheck the vault document with the same active tombstone view.
                from dataclasses import replace

                from memfw.recall.builtin import document_meta

                assert catalog_admission is not None
                kept_hits = []
                dropped = dict(result.metrics.dropped)
                recheck_dropped = False
                for hit in result.hits:
                    try:
                        document = repository.get(hit.memory_id)
                        meta = document_meta(document, lifecycle)
                    except (MemfwError, OSError, ValueError):
                        dropped["missing_meta"] = dropped.get("missing_meta", 0) + 1
                        recheck_dropped = True
                        continue
                    verdict = catalog_admission(meta, filter_policy, moment)
                    if verdict.kept:
                        kept_hits.append(hit)
                        continue
                    reason = verdict.reason or "missing_meta"
                    dropped[reason] = dropped.get(reason, 0) + 1
                    recheck_dropped = True
                if recheck_dropped:
                    result = replace(
                        result,
                        hits=tuple(kept_hits),
                        metrics=replace(
                            result.metrics,
                            returned=len(kept_hits),
                            dropped=dropped,
                        ),
                    )
        finally:
            if catalog_tombstones is not None:
                catalog_tombstones.close()
        result = _with_open_question_labels(
            repository,
            result,
            filter_policy,
            now=moment,
            keep=self._question_keep(),
            lifecycle=lifecycle,
            strict_readonly=read_only,
        )
        errors: tuple[str, ...] = ()
        if not read_only and self.record_access():
            # The rows are cleared later (``_cleared_rows``); a hit the
            # clearance withholds must not feed access or tier signals either.
            keep = self._access_keep(change_event_mode)
            errors = _touch_returned(repository, [hit.memory_id for hit in result.hits], keep)
        answered = set(result.labels.providers)
        seen = {name: captured[name] for name in list(captured) if name in answered}
        return RecallOutcome(result=result, observed=seen, errors=errors)

    def build_recall_kernel(
        self,
        repository: Repository | None = None,
        *,
        source: str = "",
        include_history: bool = False,
        scope: str = "",
        include_builtin: bool = True,
        timer: Callable[[], float] | None = None,
    ) -> RecallKernel:
        """Assemble an opt-in ``RecallKernel`` with built-in and configured adapters."""

        if repository is None:
            repository = self.open_repository()
        root = repository.root

        from memfw.ports import RecallBudget
        from memfw.recall import ProviderConfig
        from memfw.recall.builtin import default_resolvers
        from memfw.recall.kernel import RecallKernel

        from .search import _supports_kwarg

        resolved_term_fallback = self.fts_term_fallback(repository)
        providers: list[Any]
        configs: dict[str, Any]
        if include_builtin:
            provider_kwargs: dict[str, Any] = {}
            if _supports_kwarg(self._two_stage_providers, "term_fallback"):
                provider_kwargs["term_fallback"] = resolved_term_fallback
            providers, configs = self._two_stage_providers(
                root,
                source=source,
                include_history=include_history,
                scope=scope,
                observe=lambda _name: None,
                **provider_kwargs,
            )
        else:
            providers, configs = [], {}

        adapters = self.recall_adapters(
            repository, taken=[str(getattr(p, "name", "")) for p in providers]
        )
        for adapter in adapters:
            name = adapter.provider.name
            if name in configs or any(getattr(p, "name", None) == name for p in providers):
                raise RecallAdapterError("duplicate_name")
            providers.append(adapter.provider)
            timeout = adapter.timeout_seconds or self.provider_timeout
            configs[name] = ProviderConfig(
                weight=adapter.weight, budget=RecallBudget(timeout_seconds=timeout)
            )

        wiring = self.recall_wiring(repository)
        lifecycle = self.configured_lifecycle(repository)
        resolvers = default_resolvers(
            root,
            lifecycle_source=wiring.lifecycle_source,
            schemes=self._notes_schemes(repository),
            lifecycle=lifecycle,
        )
        return RecallKernel(
            providers,
            resolvers=resolvers,
            timer=timer,
            provider_configs=configs,
            inflight=self.recall_inflight,
            fusion=wiring.fusion,
            fts_term_fallback=resolved_term_fallback,
        )

    def _filter_policy(
        self,
        policy_name: str,
        *,
        source: str,
        include_history: bool,
        as_of: datetime | None,
        change_event_mode: str = "exclude",
    ) -> Any:
        """The ``FilterPolicy`` for ``policy_name`` (already checked by the caller)."""

        from memfw.recall import FilterPolicy

        allowed = tuple(self.allowed_sources)
        if policy_name == "strict":
            return FilterPolicy(
                tenant=self.tenant,
                allowed_sources=allowed,
                source=source,
                as_of=as_of,
                include_history=include_history,
                change_event_mode=change_event_mode,
            )
        return FilterPolicy.compat_fts(
            tenant=self.tenant,
            allowed_sources=allowed,
            source=source,
            as_of=as_of,
            include_history=include_history,
            change_event_mode=change_event_mode,
        )

    def open_question_labels(
        self,
        repository: Repository,
        memory_ids: Sequence[str],
        *,
        policy_name: str,
        source: str,
        include_history: bool,
        as_of: datetime | None,
        scope: str = "",
        now: datetime | None = None,
        strict_readonly: bool = False,
    ) -> dict[str, tuple[str, ...]]:
        """U2 labels for hits of the other ``memory_search`` modes (``labels: true``).

        The same labels and the same ``FilterPolicy`` as ``recall`` adds to
        ``two_stage`` hits: ``open_question:<id>`` for each unresolved open
        question the policy keeps whose ``about`` shares a concept with the
        hit's, and ``conflicted`` when such a question lists the hit in its
        ``conflicts``. ``repository`` is the caller's open vault. Ids without
        labels are absent. Any other ``policy_name`` raises ``ValueError``.

        ``scope`` is taken as ``mode=fts`` takes it: it only selects scoped
        alias labels and filters no hit, and labels match ``about`` concept
        ids, never aliases, so it changes no label. ``now`` defaults to the
        current time. No ids means nothing is read; otherwise the index
        staleness check runs first (the hybrid and vector paths do not run it).
        """

        if policy_name not in RECALL_POLICIES:
            raise ValueError("unknown policy")
        del scope  # see the docstring: no label depends on it
        if not memory_ids:
            return {}
        from memfw.recall.builtin import open_question_labels_for

        policy = self._filter_policy(
            policy_name, source=source, include_history=include_history, as_of=as_of
        )
        if not strict_readonly:
            self.ensure_index(repository)
        moment = now if now is not None else datetime.now(UTC)
        return open_question_labels_for(
            repository,
            memory_ids,
            policy,
            now=moment,
            keep=self._question_keep(),
            lifecycle=self.configured_lifecycle(repository),
            strict_readonly=strict_readonly,
        )

    def open_question_queue(
        self,
        repository: Repository,
        *,
        app: str | None,
        policy_name: str = "strict",
        allow_operator: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """The open-question review queue, corroborated conflicts first (U5 reverse signal).

        Fails closed: ``policy_name`` defaults to ``strict`` (privacy clearance
        ``none``, status, lifecycle, archive), and both the questions and the
        conflicts that may add support must pass it, so a private, rejected or
        archived question is never listed and a private conflict never moves
        one. The questions are the unresolved, current ones the policy keeps
        for this Runtime's tenant and sources. Order: ``memfw.recall.priority``,
        from corroboration trimmed to what ``app`` may read; ``allow_operator``
        is for the memfw CLI only. Never writes the vault or the corroboration
        projection.
        """

        if policy_name not in RECALL_POLICIES:
            raise ValueError("unknown policy")
        from memfw.recall import evaluate
        from memfw.recall.builtin import document_meta, open_questions

        from .corroboration import open_question_queue

        policy = self._filter_policy(policy_name, source="", include_history=False, as_of=None)
        self.ensure_index(repository)
        moment = now if now is not None else datetime.now(UTC)
        # ``lifecycle_source`` set: questions and conflicts are judged with the
        # meta-index lifecycle (as ``two_stage``); unset, the vault alone.
        lifecycle = self.configured_lifecycle(repository)

        def keep(document: MemoryDocument) -> bool:
            if not self._visible(document):
                return False
            return evaluate(document_meta(document, lifecycle), policy, now=moment).kept

        questions = open_questions(repository, policy, now=moment, lifecycle=lifecycle)
        queue = open_question_queue(
            repository,
            [item for item in questions if keep(item)],
            app=app,
            visible=keep,
            allow_operator=allow_operator,
        )
        if self.clearance is not None:
            # MM0: a listed question may still name a memory the clearance
            # withholds; such an id is not shown.
            for row in queue["questions"]:
                row["conflicts"] = [
                    memory_id
                    for memory_id in row["conflicts"]
                    if self._conflict_shown(repository, memory_id)
                ]
        return queue

    def _conflict_shown(self, repository: Repository, memory_id: str) -> bool:
        try:
            document = repository.get(memory_id)
        except (MemfwError, OSError, UnicodeDecodeError, ValueError):
            return False
        return self.privacy_admits(document)

    # --- memory_context (C1) ---------------------------------------------------

    @staticmethod
    def context_request(v: object, policy: object) -> tuple[int, str]:
        """Validate ``memory_context`` ``v`` and ``policy`` (see ``memfw.context``)."""

        return context_request(v, policy)

    def _visible_vault_documents(self, repository: Repository) -> list[MemoryDocument]:
        """Visible vault documents for accounting without triggering ``Path.read_bytes``."""

        if type(repository).list is not Repository.list:
            return [document for document in repository.list() if self._visible(document)]
        repository.assert_no_pending()
        memories_dir = repository.memories_dir
        if not memories_dir.exists():
            return []
        documents: list[MemoryDocument] = []
        for path in sorted(memories_dir.glob("*.md")):
            try:
                with path.open("rb") as handle:
                    raw_text = handle.read().decode("utf-8")
                document = repository.parse(raw_text, expected_id=path.stem)
            except (MemfwError, OSError, UnicodeDecodeError):
                continue
            if self._visible(document):
                documents.append(document)
        return documents

    def _legacy__visible(self, document: MemoryDocument) -> bool:
        """v1's rule: the bound tenant and, when set, an allowed source."""

        if document.tenant != self.tenant:
            return False
        if self.allowed_sources and document.source not in self.allowed_sources:
            return False
        return self.privacy_admits(document)

    _visible = _legacy__visible

    def _context_visible(self, document: MemoryDocument) -> bool:
        """Context visibility excludes change events in addition to ``self._visible``."""

        return self._visible(document) and not is_change_event(document)

    def context_keep(
        self, policy_name: str, *, now: datetime, repository: Repository | None = None
    ) -> Keep:
        """Who may see a memory in a context pack under ``policy_name``.

        ``compat_fts`` is v1's tenant/source rule (what
        ``FilterPolicy.compat_fts`` checks when the slot does its own temporal
        filtering), excluding change events. ``strict`` is the recall strict
        ``FilterPolicy`` evaluated on ``meta_from_document``: privacy clearance
        ``none`` (fail-closed tag reading), status, lifecycle, supersession,
        validity and archive; with ``runtime.recall.lifecycle_source`` set,
        imported documents are joined to that meta-index first
        (``document_meta``), as in ``two_stage``. ``repository`` is the caller's
        open vault (opened here when omitted, only for ``strict``). Any other
        name raises ``ValueError`` (fail closed).
        """

        if policy_name not in RECALL_POLICIES:
            raise ValueError("unknown policy")
        if policy_name == "compat_fts":
            return self._context_visible
        # Imported here so callers that never use strict never load them.
        from memfw.recall import FilterPolicy, evaluate
        from memfw.recall.builtin import document_meta

        rules = FilterPolicy(tenant=self.tenant, allowed_sources=tuple(self.allowed_sources))
        lifecycle = self.configured_lifecycle(repository)

        def keep(document: MemoryDocument) -> bool:
            if not self.privacy_admits(document):
                return False
            return evaluate(document_meta(document, lifecycle), rules, now=now).kept

        return keep

    def context_v1(self, repository: Repository, *, limit_tokens: Any) -> dict[str, Any]:
        """The original ``memory_context`` payload for the caller's open vault."""

        return core_context_v1(repository, keep=self._context_visible, limit_tokens=limit_tokens)

    def context_health(self, payload: dict[str, Any]) -> dict[str, Any]:
        """``retrieval_health`` of a ``memory_context`` v=2 payload (its slots' codes).

        Read from the payload only (``memfw.retrieval.health``); the pack and
        its ``pack_version`` are unchanged.
        """

        return from_context_pack(payload)

    def context_current_enabled(self) -> bool:
        """Whether the ``current`` slot exists (U6, ``runtime.context.current``; default off)."""

        return self.options().context_current

    def context_extended_enabled(self) -> bool:
        """Whether ``runtime.context.extended`` is enabled (default off)."""

        return self.options().context_extended

    def context_metering_enabled(self) -> bool:
        """Whether ``runtime.context.metering`` is effective (requires ``usage_enabled``)."""

        return self.options().context_metering

    def context_slot_names(self) -> tuple[str, ...]:
        """The slots ``memory_context`` knows: ``SLOT_NAMES``, ``current``, and enabled specs."""

        opts = self.options()
        names: list[str] = list(SLOT_NAMES)
        if opts.context_current:
            names.append(CURRENT_SLOT)
        for name, spec in self.optional_slot_specs.items():
            if spec.enabled(opts) and name not in names:
                names.append(name)
        return tuple(names)

    def context_slots_request(self, v: int, slots: object) -> tuple[str, ...]:
        """Validate ``memory_context`` ``slots`` for version ``v`` (see ``memfw.context``).

        ``current`` is a known name only while it is enabled; off, it is
        refused with the same message as before U6.
        """

        # The options are read only for a request that names a slot outside
        # ``SLOT_NAMES``: every request valid before U6 takes the same path.
        if not isinstance(slots, list) or all(name in SLOT_NAMES for name in slots):
            return slots_request(v, slots)
        return slots_request(v, slots, self.context_slot_names())

    @staticmethod
    def context_if_version_request(v: int, if_version: object) -> str | None:
        """Validate ``memory_context`` ``if_version`` for version ``v`` (see ``memfw.context``)."""

        return if_version_request(v, if_version)

    def context_slot_provider(
        self,
        name: str,
        repository: Repository,
        *,
        keep: Keep,
        app: str,
        policy_name: str = "",
        session_ref: str | None = None,
    ) -> ContextSlotProvider:
        """The provider of slot ``name`` for one call (a seam for tests).

        ``core`` reads the caller's ``repository``, its selection served from
        ``context_cache`` when there is one and ``policy_name`` is given (C3);
        ``handoff`` reads the conversation share as ``app``
        (``conversation_share`` applies); ``topics`` reads the concept
        catalogue and counts the memories ``keep`` keeps, on its own
        ``Repository`` of the same root (the slots run in parallel);
        ``current`` (U6) reads its own ``Repository`` too, with the vault's
        ``current_ttl_days``. Only ``core`` is ever cached: ``current`` depends
        on the clock, so a cached selection could serve an expired memory.
        """

        root = repository.root
        if name in self._slot_providers:
            return self._slot_providers[name]
        if name == CORE_SLOT:
            if self.context_cache is None or not policy_name:
                return CoreSlotProvider(repository, keep)
            candidates = cached_core_candidates(
                self.context_cache,
                tenant=self.tenant,
                policy=policy_name,
                allowed_sources=tuple(self.allowed_sources),
                visible=self._context_visible,
            )
            return CoreSlotProvider(repository, keep, candidates=candidates)
        if name == HANDOFF_SLOT:
            return HandoffSlotProvider(share_feed(root, app))
        if name == TOPICS_SLOT:
            return TopicsSlotProvider(Repository(root), keep, lambda: concept_catalogue(root))
        if name == CURRENT_SLOT:
            return CurrentSlotProvider(
                Repository(root), keep, ttl_days=self.options().current_ttl_days
            )
        if name == TASK_SLOT:
            live_opts, _ = read_options_from_root(root)
            task_cfg = (
                live_opts.context_task
                if live_opts.context_task is not None
                else self.options().context_task
            )
            if task_cfg is None:
                raise ValueError("unknown slot")
            effective_clearance = REMOTE_CLEARANCE if self.clearance is None else self.clearance
            task_kwargs: dict[str, Any] = {
                "view_file": task_cfg.view_file,
                "max_items": task_cfg.max_items,
                "privacy": task_cfg.privacy,
                "clearance": effective_clearance,
                "base_dir": root,
            }
            if "max_items_cap" in TaskSlotProvider.__dataclass_fields__:
                task_kwargs["max_items_cap"] = MAX_METERING_SLOT_IDS
            return TaskSlotProvider(**task_kwargs)
        if name == RECALL_SLOT:
            if not (self.options().context_extended and self.options().context_recall):
                raise ValueError("unknown slot")
            return RecallSlotProvider(recall_feed(self, Repository(root), app=app))
        if name == WORKING_SLOT:
            if not (self.options().context_extended and self.working_enabled()):
                raise ValueError("unknown slot")
            store = self.working_store(Repository(root))
            norm_app = signal_app(app)
            ref = session_ref or ""
            slot_repo = Repository(root)

            def _read_working_slot() -> list[dict[str, Any]]:
                # The slot's own 2s wait lives in assemble_pack. This read uses
                # the 5s port budget so a stuck lock cannot outlive that budget.
                # Catalog is read once for this slot, not once per node.
                nodes = store.read_for_context(app=norm_app, session_ref=ref)
                catalog_excluded = self._catalog_memory_exclusion()
                return self._filter_working_nodes(
                    slot_repo,
                    nodes,
                    policy_name=policy_name,
                    now=datetime.now(UTC),
                    catalog_excluded=catalog_excluded,
                )

            return WorkingSlotProvider(_read_working_slot)
        raise ValueError("unknown slot")

    def context_pack(
        self,
        repository: Repository,
        *,
        policy_name: str,
        limit_tokens: int,
        now: datetime | None = None,
        slots: Sequence[str] = DEFAULT_SLOTS,
        app: str = "",
        slot_budgets: Mapping[str, int] | None = None,
        query: str | None = None,
        session_ref: str | None = None,
        working_app_unpinned: bool = False,
    ) -> ContextPack:
        """The ``memory_context`` v2 pack for the caller's open vault."""

        moment = now if now is not None else datetime.now(UTC)
        keep = self.context_keep(policy_name, now=moment, repository=repository)
        names = tuple(slots)
        known = SLOT_NAMES if set(names) <= set(SLOT_NAMES) else self.context_slot_names()
        if not names or any(name not in known for name in names):
            raise ValueError("unknown slot")
        providers = [
            ContextSlot.degraded_slot(name, "app_unpinned")
            if name == WORKING_SLOT and working_app_unpinned
            else self.context_slot_provider(
                name,
                repository,
                keep=keep,
                app=app,
                policy_name=policy_name,
                session_ref=session_ref,
            )
            for name in names
        ]
        request = SlotRequest(
            limit_tokens=int(limit_tokens), policy=policy_name, now=moment, query=query
        )
        if names == DEFAULT_SLOTS:
            # The default request keeps C1's semantics exactly: core runs in the
            # caller's thread and a vault error (a pending transaction, say)
            # propagates as the tool error it always was, never a degraded slot.
            core = providers[0]
            core_request = (
                SlotRequest(
                    limit_tokens=slot_budgets[CORE_SLOT],
                    policy=policy_name,
                    now=moment,
                    query=query,
                )
                if slot_budgets is not None and CORE_SLOT in slot_budgets
                else request
            )
            slot = core.build_raw(core_request) if isinstance(core, CoreSlotProvider) else None
            if slot is not None:
                return ContextPack.build((slot,), policy=policy_name, generated_at=moment)
        return assemble_pack(
            providers,
            request,
            timeouts=self.context_slot_timeouts,
            default_timeout=max(self.context_slot_timeouts.values(), default=3.0),
            inflight=self.context_inflight,
            slot_budgets=slot_budgets,
        )

    def _context_scope_hash(self) -> str:
        """Opaque hash binding metering history rows to the caller's authorization scope."""

        payload = {
            "tenant": self.tenant,
            "allowed_sources": sorted(set(self.allowed_sources)),
            "clearance": None if self.clearance is None else sorted(self.clearance),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _task_item_visible(
        self,
        task_id: str,
        *,
        clearance: frozenset[str] | None,
        vault_root: Path | None = None,
    ) -> bool:
        """Check ``task:<id>`` visibility live against ``runtime.context.task.privacy``."""

        kind, _ = classify_context_item_id(task_id)
        if kind != "task":
            return False
        root = self.root if vault_root is None else vault_root
        live_opts, _ = read_options_from_root(root)
        task_cfg = live_opts.context_task
        if task_cfg is None:
            return False
        return admits(clearance, task_cfg.privacy)

    def _item_report_visible(
        self, item_id: str, *, vault_root: Path | None = None
    ) -> bool:
        """Re-verify current visibility for a non-memory item id reported via ``memory_used``."""

        if item_id.startswith("task:"):
            effective_clearance = REMOTE_CLEARANCE if self.clearance is None else self.clearance
            return self._task_item_visible(
                item_id, clearance=effective_clearance, vault_root=vault_root
            )
        return True

    def context_usage_item_visible(
        self, repository: Repository | None = None
    ) -> Callable[[str], bool]:
        """Read-only visibility predicate using ONLY shared ``auth_meta`` & task privacy rules.

        - Memory ids (``MEMORY_ID_RULE`` / ``mem:<id>``): re-verified via the unbuffered
          ``auth_meta`` reader without reading body bytes or retaining ``title``.
        - ``task:<id>`` items: re-verified against ``runtime.context.task.privacy`` using
          this caller's clearance (local operator for CLI ``eval context-usage``).
        - Other external refs (e.g. ``kh:...``): preserved as-is.
        """

        vault_root = repository.root if repository is not None else self.root
        legacy = self.legacy_privacy() if repository is None else vault_legacy_privacy(vault_root)
        tenant = self.tenant
        allowed_sources = self.allowed_sources
        clearance = self.clearance
        # r22 I2: the summary counts what default ``memfw search`` shows: current
        # entries only (no superseded/expired), and with FTS catalog admission on,
        # no catalog-tombstoned memory. An unreadable catalog cannot confirm any
        # memory id, so all are omitted (fail closed). r23 N1: closing shares this
        # catalog verdict through the same helper.
        catalog_excluded = self._catalog_memory_exclusion()

        def _check(item_id: str) -> bool:
            kind, target = classify_context_item_id(item_id)
            if kind == "mem":
                if catalog_excluded(target):
                    return False
                meta = read_vault_memory_auth_meta(vault_root, target)
                if meta is None:
                    return False
                return is_memory_auth_visible(
                    meta,
                    tenant=tenant,
                    allowed_sources=allowed_sources,
                    clearance=clearance,
                    legacy_privacy=legacy,
                    policy_name="compat_fts",
                    exclude_change_events=True,
                    require_current=True,
                )
            if kind == "task":
                return self._task_item_visible(
                    target, clearance=clearance, vault_root=vault_root
                )
            if kind == "external":
                return True
            return False

        return _check

    @staticmethod
    def _catalog_memory_exclusion() -> Callable[[str], bool]:
        """One read-only catalog verdict for memory ids: ``excluded(memory_id)``.

        Shared by the CLI usage summary and both closing phases (r22 I2, r23 N1)
        so they agree with ``memfw search`` under one catalog context: the same
        switch (``MEMFW_CATALOG_ADMIT_FTS``) and tombstone read as
        ``search_vault``. Admission off -> nothing excluded (behaviour unchanged).
        A catalog that cannot be read confirms nothing -> every memory id is
        excluded (fail closed). The tombstones are read once per call; the
        caller calls it once per phase.
        """

        from memfw.index.readonly import catalog_tombstoned_refs

        try:
            tombstoned = catalog_tombstoned_refs(strict_readonly=True)
        except Exception:  # noqa: BLE001 - unconfirmable -> omit memory ids
            return lambda _memory_id: True
        if tombstoned is None:
            return lambda _memory_id: False
        refs = tombstoned
        return lambda memory_id: f"mem:{memory_id}" in refs

    def _filter_working_nodes(
        self,
        repository: Repository,
        nodes: Sequence[Mapping[str, Any]],
        *,
        policy_name: str,
        now: datetime,
        legacy_privacy: str | None = None,
        lifecycle: Any = None,
        clearance: frozenset[str] | None = None,
        cache: dict[str, bool] | None = None,
        catalog_excluded: Callable[[str], bool],
    ) -> list[dict[str, Any]]:
        """Re-check ``mem:`` / ``task:`` refs the way closing does, at output time.

        ``catalog_excluded`` is that stage's one ``_catalog_memory_exclusion``
        result. This method does not read the catalog again.
        """

        legacy = vault_legacy_privacy(repository.root) if legacy_privacy is None else legacy_privacy
        if clearance is None:
            effective = REMOTE_CLEARANCE if self.clearance is None else self.clearance
        else:
            effective = clearance
        seen = cache if cache is not None else {}
        return filter_working_nodes(
            nodes,
            vault_root=repository.root,
            memory_visible=lambda memory_id: self._memory_id_visible_for_closing(
                repository.root,
                memory_id,
                policy_name=policy_name,
                now=now,
                legacy_privacy=legacy,
                lifecycle=lifecycle,
                clearance=effective,
                cache=seen,
                catalog_excluded=catalog_excluded,
            ),
            task_visible=lambda task_id: self._task_item_visible(
                task_id, clearance=effective, vault_root=repository.root
            ),
        )

    def _memory_id_visible_for_closing(
        self,
        vault_root: Path,
        memory_id: str,
        *,
        policy_name: str,
        now: datetime,
        legacy_privacy: str,
        lifecycle: Lifecycle | None,
        clearance: frozenset[str] | None,
        cache: dict[str, bool],
        catalog_excluded: Callable[[str], bool],
    ) -> bool:
        cached = cache.get(memory_id)
        if cached is not None:
            return cached
        if catalog_excluded(memory_id):
            cache[memory_id] = False
            return False
        meta = read_vault_memory_auth_meta(vault_root, memory_id)
        visible = (
            meta is not None
            and is_memory_auth_visible(
                meta,
                tenant=self.tenant,
                allowed_sources=self.allowed_sources,
                clearance=clearance,
                legacy_privacy=legacy_privacy,
                policy_name=policy_name,
                now=now,
                lifecycle=lifecycle,
                exclude_change_events=True,
            )
        )
        cache[memory_id] = visible
        return visible

    def _reverify_history_ids(
        self,
        repository: Repository,
        item_ids: Sequence[str],
        *,
        policy_name: str,
        now: datetime,
        legacy_privacy: str,
        lifecycle: Lifecycle | None,
        clearance: frozenset[str] | None,
        cache: dict[str, bool],
        catalog_excluded: Callable[[str], bool],
        invisible_mem_ids: set[str],
        invisible_task_ids: set[str],
        limit: int | None = None,
    ) -> tuple[str, ...]:
        """Re-verify historical ids against the current caller's vault scope and policy."""

        kept: list[str] = []
        seen: set[str] = set()
        for item_id in item_ids:
            if limit is not None and len(kept) >= limit:
                break
            if type(item_id) is not str or item_id in seen:
                continue
            kind, target = classify_context_item_id(item_id)
            if kind == "mem":
                if not self._memory_id_visible_for_closing(
                    repository.root,
                    target,
                    policy_name=policy_name,
                    now=now,
                    legacy_privacy=legacy_privacy,
                    lifecycle=lifecycle,
                    clearance=clearance,
                    cache=cache,
                    catalog_excluded=catalog_excluded,
                ):
                    invisible_mem_ids.add(target)
                    continue
                seen.add(item_id)
                kept.append(item_id)
            elif kind == "task":
                if not self._task_item_visible(
                    target, clearance=clearance, vault_root=repository.root
                ):
                    invisible_task_ids.add(target)
                    continue
                seen.add(item_id)
                kept.append(item_id)
            elif kind == "external":
                seen.add(item_id)
                kept.append(item_id)
        return tuple(kept)

    @staticmethod
    def _kwarg_supported(target: Any, name: str) -> bool:
        """Return True if ``target`` accepts keyword argument ``name`` or ``**kwargs``."""

        try:
            params = inspect.signature(target).parameters
        except (TypeError, ValueError):
            return False
        return name in params or any(
            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
        )

    def _record_metering_drop(self) -> None:
        with self._metering_lock:
            self._context_metering_dropped += 1
        sys.stderr.write("context_metering_dropped\n")
        sys.stderr.flush()

    def _run_context_metering(
        self,
        write_op_factory: Callable[..., None],
        *,
        timeout_s: float | None = None,
        deadline: float | None = None,
    ) -> None:
        """Run one context metering write within ONE bounded budget (default 50 ms).

        ``deadline`` is a ``time.monotonic()`` instant set at the metering entry
        (r22 I1); without one the budget starts here. Thread start, the wait for
        the worker and the pre-commit cancel all share what is left of it: the
        wait after ``start()`` is only the remainder, never a fresh budget.

        Coordinates commit/drop atomically via ``(cancel, commit_tx)`` so a write
        that times out can never commit late after ``context_metering_dropped``
        has been recorded. A COMMIT that already started is not waited for and
        still lands (D19). Non-timeout failures are swallowed silently without
        changing the response.
        """

        from memfw.usage import UsageStoreTimeoutError

        if deadline is None:
            raw_timeout = self.context_metering_timeout_s if timeout_s is None else timeout_s
            deadline = time.monotonic() + max(0.001, float(raw_timeout))
        done = threading.Event()
        cancel = threading.Event()
        state_lock = threading.Lock()
        decision: list[str | None] = [None]
        timed_out = [False]

        def commit_tx(do_commit: Callable[[], None]) -> bool:
            with state_lock:
                if decision[0] is not None or cancel.is_set():
                    return False
                # Atomically claim the commit gate BEFORE releasing state_lock so
                # the main response thread never blocks on an already-started COMMIT
                # (L3 Round-21 Ruling 1 / D19-R3).
                decision[0] = "committing"
            try:
                do_commit()
            except BaseException:
                with state_lock:
                    if decision[0] == "committing":
                        decision[0] = None
                raise
            with state_lock:
                decision[0] = "committed"
            return True

        try:
            params = list(inspect.signature(write_op_factory).parameters.values())
            positional = [
                p
                for p in params
                if p.kind
                in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            accepts_two = len(positional) >= 2 or any(
                p.kind is inspect.Parameter.VAR_POSITIONAL for p in params
            )
        except (TypeError, ValueError):
            accepts_two = False

        def runner() -> None:
            try:
                if accepts_two:
                    write_op_factory(cancel, commit_tx)
                else:
                    write_op_factory()
            except UsageStoreTimeoutError:
                timed_out[0] = True
            except Exception:  # noqa: BLE001 - best effort; metering failure never changes response
                pass
            finally:
                done.set()

        worker = threading.Thread(target=runner, name="memfw-context-metering", daemon=True)
        try:
            worker.start()
        except Exception:  # noqa: BLE001 - thread exhaustion drops silently
            return
        remaining = deadline - time.monotonic()
        finished = done.is_set() if remaining <= 0 else done.wait(remaining)
        should_drop = False
        with state_lock:
            if decision[0] is None and (not finished or timed_out[0]):
                decision[0] = "dropped"
                cancel.set()
                should_drop = True
        if should_drop:
            self._record_metering_drop()

    def _record_context_metering(
        self,
        repository: Repository,
        *,
        pack: ContextPack,
        limit_tokens: int,
        slot_budgets: Mapping[str, int] | None,
        phase: str | None,
        session_ref: str | None,
        app: str,
        at: datetime,
    ) -> None:
        if not self.context_metering_enabled():
            return
        # r22 I1: the one metering budget starts at this entry.
        max_wait = max(0.001, float(self.context_metering_timeout_s))
        deadline = time.monotonic() + max_wait
        try:
            sink = self.usage_sink(repository)
            record_fn = getattr(sink, "record_context_assembly", None)
            if not callable(record_fn):
                return
            slot_rows: list[tuple[str, int, int, str, int, tuple[str, ...]]] = []
            for slot in pack.slots:
                budget = (
                    slot_budgets[slot.name]
                    if slot_budgets is not None and slot.name in slot_budgets
                    else int(limit_tokens)
                )
                entry_ids = tuple(entry.id for entry in slot.entries)[:MAX_METERING_SLOT_IDS]
                slot_rows.append(
                    (
                        slot.name,
                        slot.used_tokens_est,
                        slot.overflow,
                        slot.degraded or "",
                        budget,
                        entry_ids,
                    )
                )
            base_kwargs: dict[str, Any] = {
                "at": at,
                "app": signal_app(app),
                "session_ref": session_ref or "",
                "phase": phase or "",
                "pack_version": pack.pack_version,
                "call_id": uuid.uuid4().hex,
                "slots": slot_rows,
            }
            if self._kwarg_supported(record_fn, "scope_hash"):
                base_kwargs["scope_hash"] = self._context_scope_hash()
            supports_timeout = self._kwarg_supported(record_fn, "timeout")
            supports_cancel = self._kwarg_supported(record_fn, "cancel")
            supports_commit_tx = self._kwarg_supported(record_fn, "commit_tx")

            def _write_op(
                cancel: threading.Event,
                commit_tx: Callable[[Callable[[], None]], bool],
            ) -> None:
                kwargs = dict(base_kwargs)
                if supports_timeout:
                    kwargs["timeout"] = _store_timeout(deadline)
                if supports_cancel:
                    kwargs["cancel"] = cancel
                if supports_commit_tx:
                    kwargs["commit_tx"] = commit_tx
                record_fn(**kwargs)

            self._run_context_metering(_write_op, deadline=deadline)
        except Exception:  # noqa: BLE001 - best effort; metering failure never changes response
            pass

    def context_closing(
        self,
        repository: Repository,
        *,
        session_ref: str | None,
        app: str,
        now: datetime,
        policy_name: str = "compat_fts",
        working_app_unpinned: bool = False,
    ) -> dict[str, Any]:
        """Build the advisory ``phase="closing"`` writeback response (never writes vault)."""

        closing_slot_timeout = float(
            self.context_slot_timeouts.get("closing", self.closing_read_timeout_s)
        )
        read_timeout = max(0.001, min(float(self.closing_read_timeout_s), closing_slot_timeout))
        read_deadline = time.monotonic() + read_timeout
        normalized_app = signal_app(app)
        scope_hash = self._context_scope_hash()
        if policy_name not in RECALL_POLICIES:
            raise ValueError("unknown policy")
        closing_legacy_privacy = vault_legacy_privacy(repository.root)
        closing_lifecycle = (
            self.configured_lifecycle(repository) if policy_name == "strict" else None
        )
        closing_clearance = REMOTE_CLEARANCE if self.clearance is None else self.clearance
        closing_cache: dict[str, bool] = {}
        invisible_mem_ids: set[str] = set()
        invisible_task_ids: set[str] = set()
        cited_ids: tuple[str, ...] = ()
        used_ids: tuple[str, ...] = ()
        cited_basis = "unavailable"
        if self.context_metering_enabled() and session_ref:
            try:
                sink = self.usage_sink(repository)
                returned_fn = getattr(sink, "returned_item_ids", None)
                used_fn = getattr(sink, "session_used_ids", None)
                if callable(returned_fn) and callable(used_fn):
                    # Correlate history strictly by (session_ref, app, now); do not
                    # filter SQL by scope_hash so narrowing clearance or sources
                    # retains still-visible memories. History reads have their own
                    # monotonic deadline (min(CLOSING_READ_TIMEOUT_S, closing slot
                    # timeout)), independent of vault re-verification and the 50 ms
                    # metering write budget.
                    remaining = read_deadline - time.monotonic()
                    if remaining > 0:
                        ret_supports_timeout = self._kwarg_supported(returned_fn, "timeout")
                        used_supports_timeout = self._kwarg_supported(used_fn, "timeout")
                        read_done = threading.Event()
                        read_result: list[tuple[tuple[str, ...], tuple[str, ...]] | None] = [None]

                        def _read_history() -> None:
                            try:
                                r_rem = read_deadline - time.monotonic()
                                if r_rem <= 0:
                                    return
                                ret_kwargs: dict[str, Any] = {
                                    "session_ref": session_ref,
                                    "app": normalized_app,
                                    "now": now,
                                }
                                if ret_supports_timeout:
                                    ret_kwargs["timeout"] = max(0.001, r_rem)
                                raw_cited = tuple(returned_fn(**ret_kwargs))

                                u_rem = read_deadline - time.monotonic()
                                if u_rem <= 0:
                                    return
                                used_kwargs: dict[str, Any] = {
                                    "session_ref": session_ref,
                                    "app": normalized_app,
                                    "now": now,
                                }
                                if used_supports_timeout:
                                    used_kwargs["timeout"] = max(0.001, u_rem)
                                raw_used = tuple(used_fn(**used_kwargs))
                                read_result[0] = (raw_cited, raw_used)
                            except Exception:  # noqa: BLE001 - unreadable/timed-out usage store
                                pass
                            finally:
                                read_done.set()

                        reader = threading.Thread(
                            target=_read_history,
                            name="memfw-context-closing-read",
                            daemon=True,
                        )
                        reader.start()
                        if read_done.wait(max(0.001, remaining)) and read_result[0] is not None:
                            raw_cited, raw_used = read_result[0]
                            # r23 N1: the history phase reads the catalog verdict once.
                            history_catalog_excluded = self._catalog_memory_exclusion()
                            cited_ids = self._reverify_history_ids(
                                repository,
                                raw_cited,
                                policy_name=policy_name,
                                now=now,
                                legacy_privacy=closing_legacy_privacy,
                                lifecycle=closing_lifecycle,
                                clearance=closing_clearance,
                                cache=closing_cache,
                                catalog_excluded=history_catalog_excluded,
                                invisible_mem_ids=invisible_mem_ids,
                                invisible_task_ids=invisible_task_ids,
                                limit=MAX_CLOSING_CITED_IDS,
                            )
                            used_ids = self._reverify_history_ids(
                                repository,
                                raw_used,
                                policy_name=policy_name,
                                now=now,
                                legacy_privacy=closing_legacy_privacy,
                                lifecycle=closing_lifecycle,
                                clearance=closing_clearance,
                                cache=closing_cache,
                                catalog_excluded=history_catalog_excluded,
                                invisible_mem_ids=invisible_mem_ids,
                                invisible_task_ids=invisible_task_ids,
                            )
                            cited_basis = "metering"
            except Exception:  # noqa: BLE001 - unreadable usage store degrades cleanly
                cited_ids = ()
                used_ids = ()
                cited_basis = "unavailable"

        # An unpinned fleet caller must not use its self-reported name to read
        # a working graph. Closing still returns the non-working writeback.
        working_on = bool(
            self.options().context_extended
            and self.working_enabled()
            and not working_app_unpinned
        )
        def _read_closing_nodes() -> list[dict[str, Any]]:
            # One catalog verdict for this closing working stage. History and
            # the output phase keep their own reads.
            nodes = self.working_store(repository).read_for_context(
                app=normalized_app,
                session_ref=session_ref or "",
                deadline=read_deadline,
            )
            catalog_excluded = self._catalog_memory_exclusion()
            return self._filter_working_nodes(
                repository,
                nodes,
                policy_name=policy_name,
                now=now,
                legacy_privacy=closing_legacy_privacy,
                lifecycle=closing_lifecycle,
                clearance=closing_clearance,
                cache=closing_cache,
                catalog_excluded=catalog_excluded,
            )

        working_reader = _read_closing_nodes if working_on and session_ref is not None else None
        ctx = WritebackContext(
            session_ref=session_ref,
            app=normalized_app,
            cited_ids=cited_ids,
            used_ids=used_ids,
            cited_basis=cited_basis,
            now=now,
            working_enabled=working_on,
            working_nodes_reader=working_reader,
        )
        working_timed_out = False
        try:
            raw_writeback = build_writeback(ctx, self.writeback_generators)
        except WorkingTimeoutError:
            # The graph read shared the closing budget and missed it. Return the
            # free pack instead of an empty working generator.
            working_timed_out = True
            ctx = replace(ctx, working_enabled=False, working_nodes_reader=None)
            raw_writeback = build_writeback(ctx, self.writeback_generators)
        # r22 C1: the output phase re-confirms every id AFTER the generator
        # returned. Authorization metadata and policy state (legacy privacy
        # default, strict lifecycle) are read again and cached only inside this
        # phase; the history-phase cache is never reused here, so an id revoked or
        # deleted while the generator ran cannot reach the response.
        output_cache: dict[str, bool] = {}
        output_legacy_privacy = vault_legacy_privacy(repository.root)
        output_lifecycle = (
            self.configured_lifecycle(repository) if policy_name == "strict" else None
        )
        # r23 N1: the output phase re-reads the catalog verdict the summary and
        # search use, so a catalog-deleted memory never reaches the response.
        output_catalog_excluded = self._catalog_memory_exclusion()
        writeback = verify_writeback_outer(
            raw_writeback,
            vault_root=repository.root,
            memory_visible=lambda mid: self._memory_id_visible_for_closing(
                repository.root,
                mid,
                policy_name=policy_name,
                now=now,
                legacy_privacy=output_legacy_privacy,
                lifecycle=output_lifecycle,
                clearance=closing_clearance,
                cache=output_cache,
                catalog_excluded=output_catalog_excluded,
            ),
            task_visible=lambda tid: self._task_item_visible(
                tid, clearance=closing_clearance, vault_root=repository.root
            ),
            invisible_mem_ids=invisible_mem_ids,
            invisible_task_ids=invisible_task_ids,
            max_cited_ids=MAX_CLOSING_CITED_IDS,
        )
        if self.context_metering_enabled():
            # r22 I1: the one metering budget starts at this entry.
            closing_deadline = time.monotonic() + max(0.001, float(self.context_metering_timeout_s))
            try:
                sink = self.usage_sink(repository)
                record_closing = getattr(sink, "record_context_closing", None)
                if callable(record_closing):
                    closing_kwargs: dict[str, Any] = {
                        "at": now,
                        "app": normalized_app,
                        "session_ref": session_ref or "",
                        "call_id": uuid.uuid4().hex,
                        "cited_count": len(writeback["cited_ids"]),
                        "suggestion_count": len(writeback["suggestions"]),
                    }
                    if self._kwarg_supported(record_closing, "scope_hash"):
                        closing_kwargs["scope_hash"] = scope_hash
                    closing_supports_timeout = self._kwarg_supported(record_closing, "timeout")
                    supports_cancel = self._kwarg_supported(record_closing, "cancel")
                    supports_commit_tx = self._kwarg_supported(record_closing, "commit_tx")

                    def _write_closing(
                        cancel: threading.Event,
                        commit_tx: Callable[[Callable[[], None]], bool],
                    ) -> None:
                        kwargs = dict(closing_kwargs)
                        if closing_supports_timeout:
                            kwargs["timeout"] = _store_timeout(closing_deadline)
                        if supports_cancel:
                            kwargs["cancel"] = cancel
                        if supports_commit_tx:
                            kwargs["commit_tx"] = commit_tx
                        record_closing(**kwargs)

                    self._run_context_metering(_write_closing, deadline=closing_deadline)
            except Exception:  # noqa: BLE001 - best effort; never alters closing response
                pass
        response = {
            "v": 2,
            "phase": "closing",
            "generated_at": now.isoformat(),
            "writeback": writeback,
        }
        if working_timed_out:
            response["degraded"] = "working_timeout"
        return response

    def allows_anonymous_working_context(
        self,
        *,
        v: Any = 1,
        policy: Any = "compat_fts",
        slots: Any = None,
        if_version: Any = None,
        slot_budgets: Any = None,
        phase: Any = None,
        query: Any = None,
        session_ref: Any = None,
    ) -> bool:
        """Reject a reserved fleet name that asks for closing or the working slot.

        Ordinary and anonymous clients do not call this. A reserved name gets
        ``app_unpinned`` for both shapes. Other requests return false so the
        gateway keeps its existing reserved-name error.
        """

        if not self.working_enabled():
            return False

        extended = self.context_extended_enabled()
        known = self.context_slot_names() if extended or slots is not None else SLOT_NAMES
        try:
            checked = validate_context_call(
                v=v,
                policy=policy,
                slots=slots,
                if_version=if_version,
                slot_budgets=slot_budgets,
                phase=phase,
                query=query,
                session_ref=session_ref,
                extended=extended,
                known_slots=known,
                optional_slot_specs=self.optional_slot_specs,
            )
        except ValueError as exc:
            targets_working = (isinstance(slots, list) and WORKING_SLOT in slots) or (
                phase == "closing" and session_ref is not None
            )
            if (
                extended
                and targets_working
                and str(exc).startswith("invalid_argument:session_ref:")
            ):
                raise
            return False

        # Reserved fleet names report app_unpinned for both closing and the
        # working slot. Ordinary and anonymous callers never reach this method.
        if extended and (
            WORKING_SLOT in checked.slots
            or (checked.phase == "closing" and checked.session_ref is not None)
        ):
            raise WorkingRequestError("app_unpinned")
        return False

    def memory_context(
        self,
        limit_tokens: int = 2000,
        *,
        v: Any = 1,
        policy: Any = "compat_fts",
        slots: Any = None,
        if_version: Any = None,
        slot_budgets: Any = None,
        phase: Any = None,
        query: Any = None,
        session_ref: Any = None,
        app: str = "",
        working_app_unpinned: bool = False,
        now: datetime | None = None,
        repository_factory: Callable[[], Repository] | None = None,
    ) -> dict[str, Any]:
        """Full ``memory_context`` entrypoint: validate first, then open vault and assemble."""

        extended = self.context_extended_enabled()
        known = self.context_slot_names() if extended or slots is not None else SLOT_NAMES
        checked = validate_context_call(
            v=v,
            policy=policy,
            slots=slots,
            if_version=if_version,
            slot_budgets=slot_budgets,
            phase=phase,
            query=query,
            session_ref=session_ref,
            extended=extended,
            known_slots=known,
            optional_slot_specs=self.optional_slot_specs,
        )
        open_repo = repository_factory if repository_factory is not None else self.open_repository
        repository = open_repo()
        if checked.version == 1:
            return self.context_v1(repository, limit_tokens=limit_tokens)
        moment = now if now is not None else datetime.now(UTC)
        metering_now = now if now is not None else self.usage_clock()
        if checked.phase == "closing":
            return self.context_closing(
                repository,
                session_ref=checked.session_ref,
                app=app,
                now=metering_now,
                policy_name=checked.policy_name,
                working_app_unpinned=working_app_unpinned,
            )
        pack = self.context_pack(
            repository,
            policy_name=checked.policy_name,
            limit_tokens=int(limit_tokens),
            now=moment,
            slots=checked.slots,
            app=app,
            slot_budgets=checked.slot_budgets,
            query=checked.query,
            session_ref=checked.session_ref,
            working_app_unpinned=working_app_unpinned,
        )
        self._record_context_metering(
            repository,
            pack=pack,
            limit_tokens=int(limit_tokens),
            slot_budgets=checked.slot_budgets,
            phase=checked.phase,
            session_ref=checked.session_ref,
            app=app,
            at=metering_now,
        )
        if checked.if_version is not None and pack.pack_version == checked.if_version:
            payload: dict[str, Any] = {
                "v": 2,
                "limit_tokens": limit_tokens,
                "pack_version": pack.pack_version,
                "policy": pack.policy,
                "generated_at": pack.generated_at.isoformat(),
                "unchanged": True,
            }
            if checked.phase is not None:
                payload["phase"] = checked.phase
            if checked.slot_budgets is not None:
                payload["slot_budgets"] = dict(checked.slot_budgets)
            return payload
        payload = {"v": 2, "limit_tokens": limit_tokens, **pack.as_dict()}
        if checked.if_version is not None:
            payload["unchanged"] = False
        if checked.phase is not None:
            payload["phase"] = checked.phase
        if checked.slot_budgets is not None:
            payload["slot_budgets"] = dict(checked.slot_budgets)
        payload["retrieval_health"] = self.context_health(payload)
        return payload


def _context_cache(value: ContextCache | bool | None) -> ContextCache | None:
    if value is True:
        return ContextCache()
    if value is False or value is None:
        return None
    if not isinstance(value, ContextCache):
        raise TypeError("context_cache must be a ContextCache, True, False or None")
    return value


def _plain_message(message: str, root: Path) -> str:
    """The default ``client_message``: the text unchanged."""

    del root
    return message


def _with_open_question_labels(
    repository: Repository,
    result: RecallResult,
    policy: Any,
    *,
    now: datetime,
    keep: Callable[[MemoryDocument], bool] | None = None,
    lifecycle: Lifecycle | None = None,
    strict_readonly: bool = False,
) -> RecallResult:
    """``result`` with each hit's open-question labels appended to its ``labels``."""

    if not result.hits:
        return result
    from dataclasses import replace

    from memfw.recall.builtin import open_question_labels_for

    extra = open_question_labels_for(
        repository,
        [hit.memory_id for hit in result.hits],
        policy,
        now=now,
        keep=keep,
        lifecycle=lifecycle,
        strict_readonly=strict_readonly,
    )
    if not extra:
        return result
    hits = tuple(
        replace(hit, labels=(*hit.labels, *extra[hit.memory_id])) if hit.memory_id in extra else hit
        for hit in result.hits
    )
    return replace(result, hits=hits)


def _store_timeout(deadline: float) -> float:
    """SQLite busy timeout for a metering write: at most 40 ms, never past ``deadline``."""

    return max(0.001, min(0.04, deadline - time.monotonic()))


def build_runtime(
    root: Path | str,
    *,
    tenant: str = "",
    allowed_sources: tuple[str, ...] = (),
    embedder: Any = None,
    entity_enabled: bool = False,
    provider_timeout: float = TWO_STAGE_PROVIDER_TIMEOUT,
    total_timeout: float = TWO_STAGE_TOTAL_TIMEOUT,
    context_cache: ContextCache | bool | None = True,
    usage_signal: bool | None = None,
    record_access: bool | None = None,
    usage_sink: UsageSink | None = None,
    clearance: frozenset[str] | None = None,
    context_current: bool | None = None,
    embedding_allow_remote: bool | None = None,
    lifecycle_source: Path | None = None,
    write_gate_mode: WriteGateMode | None = None,
    write_gate_hook: WriteGateHook | None = None,
    source_app: str | None = None,
    fts_term_fallback: str | None = None,
    working_graph: bool | None = None,
    working_store: WorkingGraphStore | None = None,
    working_clock: Callable[[], datetime] | None = None,
    optional_slot_specs: Mapping[str, OptionalSlotSpec] | None = None,
    slot_providers: Mapping[str, ContextSlotProvider] | None = None,
    writeback_generators: Mapping[str, WritebackGenerator] | None = None,
) -> Runtime:
    """The default assembly: today's behaviour unless a switch is set.

    ``root`` is kept as configured (``expanduser`` only; see ``Runtime``).
    Other values are taken as given: ``resolve_settings`` turns explicit
    values or ``MEMFW_*`` into them (the MCP server passes its result).
    ``usage_signal`` and ``record_access`` left ``None`` are read from the
    vault's ``runtime:`` section (``memfw.runtime.usage``); ``usage_sink``
    replaces the sink ``memory_used`` writes to (a seam for tests and adapters).
    ``context_current`` left ``None`` is ``runtime.context.current`` (U6).
    """

    return Runtime(
        Path(root).expanduser(),
        tenant=tenant,
        allowed_sources=tuple(allowed_sources),
        embedder=embedder,
        entity_enabled=entity_enabled,
        provider_timeout=provider_timeout,
        total_timeout=total_timeout,
        context_cache=context_cache,
        usage_signal=usage_signal,
        record_access=record_access,
        usage_sink=usage_sink,
        clearance=clearance,
        context_current=context_current,
        embedding_allow_remote=embedding_allow_remote,
        lifecycle_source=lifecycle_source,
        write_gate_mode=write_gate_mode,
        write_gate_hook=write_gate_hook,
        source_app=source_app,
        fts_term_fallback=fts_term_fallback,
        working_graph=working_graph,
        working_store=working_store,
        working_clock=working_clock,
        optional_slot_specs=optional_slot_specs,
        slot_providers=slot_providers,
        writeback_generators=writeback_generators,
    )


__all__ = [
    "CONTEXT_SLOT_TIMEOUTS",
    "RECALL_POLICIES",
    "TWO_STAGE_PROVIDER_TIMEOUT",
    "TWO_STAGE_TOTAL_TIMEOUT",
    "Observed",
    "RecallOutcome",
    "Runtime",
    "build_runtime",
]
