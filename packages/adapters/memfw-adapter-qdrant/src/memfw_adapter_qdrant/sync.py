"""``sync``: make the Qdrant collection hold exactly this vault's sendable memories.

Run by the operator (``memfw-adapter-qdrant sync``), never by a search; it
reads the vault and writes only to Qdrant. Steps:

1. the collection exists with the embedder's dimension and cosine distance
   (created with keyword payload indexes on ``vault``, ``tenant``,
   ``embedder`` and ``memory_id`` when missing; another dimension refuses);
2. the points of this vault are listed (``scroll``, payload ``memory_id``,
   ``sha`` and ``embedder`` only, no vectors);
3. every memory the clearance admits whose text hash or embedder changed is
   embedded with memfw's embedder and upserted; its payload is
   ``memory_id``, ``tenant``, ``vault`` (the vault key), ``embedder`` (the
   fingerprint) and ``sha`` (a hash of tenant and text). No text is stored;
4. every point of this vault that is no longer sendable (deleted, now
   ``local-private`` or ``unknown``, unreadable) is deleted, **before**
   anything is embedded or upserted (step 3 runs last), so a failing
   embedder or upsert cannot keep a withdrawn memory in Qdrant.

Step 3 goes batch by batch (``embedding_batch_size``, default 16 memories),
shortest text first (then id): each batch is embedded and upserted before
the next one starts, so progress is kept. Every failed embedding request
(``EmbedderError``) is counted in ``failed_requests`` / ``failures``. A
failed batch of several memories is retried once, one memory at a time, so
one bad memory cannot sink the others. ``embedding_rejected`` (HTTP 400, 413 or 422:
the endpoint refuses that input) skips that memory (``rejected``) and does
not count toward the stop below. Everything else counts as the endpoint
failing: timeouts, connection errors, 5xx, bad answers and the other 4xx
(``embedding_refused``: wrong path, auth, rate limit); three such failures
in a row stop the run (``stopped: failures``). With ``max_seconds`` the run also
stops, between requests, once that budget is spent. What was not written is
``remaining``; the next run embeds exactly that, because what was written is
``unchanged`` by its hash. A Qdrant error still ends the run at once
(earlier batches stay). Any other exception from an injected embedder
propagates as before.

Point ids are UUIDv5 of the vault key and the memory id, so a re-run is
idempotent. The returned counts carry no id or text.
"""

from __future__ import annotations

import math
import os
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any

from ._ports import (
    AdapterVaultConfig,
    SearchableAccountingError,
    note_ref,
    parse_note_ref,
    verify_searchable_accounting,
)
from .embed import (
    DEFAULT_BATCH_SIZE,
    MAX_BATCH_SIZE,
    EmbedderError,
    dimension_of,
    fingerprint_of,
)
from .http import QdrantClient, QdrantError, collection_path
from .provider import QdrantProvider
from .sources import SourceItem, concept_items, note_items
from .vault import Outgoing, outgoing

#: Payload fields with a keyword index (filters and the sync diff).
INDEXED_FIELDS = ("vault", "tenant", "embedder", "memory_id")
PROJECTION_INDEXED_FIELDS = (
    "vault",
    "tenant",
    "embedder",
    "kind",
    "ref",
    "memory_id",
    "parent_ref",
)
_NAMESPACE = uuid.UUID("0b6f1c8e-6d0a-5c5e-9a43-6d656d66770a")
UPSERT_BATCH = 64
SCROLL_PAGE = 256
#: Failed embedding batches in a row after which a run stops.
MAX_CONSECUTIVE_FAILURES = 3
#: Upper bound of ``max_seconds`` (one day).
MAX_RUN_SECONDS = 86400.0
#: The endpoint refused one input (HTTP 400/413/422); never counts as "endpoint down".
REJECTED = "embedding_rejected"


def point_id(vault: str, memory_id: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{vault}:{memory_id}"))


@dataclass(slots=True)
class SyncReport:
    """Counts only."""

    upserted: int = 0
    unchanged: int = 0
    deleted: int = 0
    created_collection: bool = False
    skipped: dict[str, int] = field(default_factory=dict)
    #: Memories embedded in this run (upserted unless the upsert failed).
    embedded: int = 0
    #: Failed embedding requests (whole batches and per-memory retries), and their codes.
    failed_requests: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    #: Memories still to embed: failed or not attempted; the next run does them.
    remaining: int = 0
    #: Of ``remaining``: memories the endpoint refused (HTTP 4xx, e.g. too long).
    rejected: int = 0
    #: Why the run stopped before the end: ``max_seconds``, ``failures`` or "".
    stopped: str = ""
    memory_documents: int = 0
    change_event_documents: int = 0
    vault_documents_considered: int = 0

    @property
    def complete(self) -> bool:
        """Everything sendable is in Qdrant (a retried batch may have failed first)."""

        return self.remaining == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "upserted": self.upserted,
            "unchanged": self.unchanged,
            "deleted": self.deleted,
            "created_collection": self.created_collection,
            "skipped": dict(self.skipped),
            "memory_documents": self.memory_documents,
            "change_event_documents": self.change_event_documents,
            "vault_documents_considered": self.vault_documents_considered,
            "embedded": self.embedded,
            "failed_requests": self.failed_requests,
            "failures": dict(self.failures),
            "remaining": self.remaining,
            "rejected": self.rejected,
            "stopped": self.stopped,
        }


def _vector_size(info: Any) -> int | None:
    try:
        vectors = info["config"]["params"]["vectors"]
        size = vectors["size"]
    except (KeyError, TypeError):
        return None
    return size if isinstance(size, int) and not isinstance(size, bool) else None


def ensure_collection(
    client: QdrantClient,
    collection: str,
    dimension: int,
    indexed_fields: Sequence[str] = INDEXED_FIELDS,
) -> bool:
    """Create the collection when missing; True when it was created."""

    info = client.call("GET", collection_path(collection), allow_missing=True)
    if info is not None:
        if _vector_size(info) != dimension:
            raise QdrantError("dimension_mismatch")
        return False
    client.call(
        "PUT",
        collection_path(collection),
        {"vectors": {"size": dimension, "distance": "Cosine"}},
    )
    for name in indexed_fields:
        client.call(
            "PUT",
            collection_path(collection, "/index?wait=true"),
            {"field_name": name, "field_schema": "keyword"},
        )
    return True


def existing_points(
    client: QdrantClient, collection: str, vault: str, kind: str | None = None
) -> dict[str, dict[str, Any]]:
    """``{point id: payload}`` of this vault's points (references and hashes only)."""

    found: dict[str, dict[str, Any]] = {}
    offset: Any = None
    while True:
        conditions = [{"key": "vault", "match": {"value": vault}}]
        if kind is not None:
            conditions.append({"key": "kind", "match": {"value": kind}})
        body: dict[str, Any] = {
            "limit": SCROLL_PAGE,
            "filter": {"must": conditions},
            "with_payload": (
                ["memory_id", "sha", "embedder"]
                if kind is None
                else ["kind", "ref", "memory_id", "tenant", "sha", "embedder", "parent_ref"]
            ),
            "with_vector": False,
        }
        if offset is not None:
            body["offset"] = offset
        result = client.call("POST", collection_path(collection, "/points/scroll"), body)
        points = result.get("points") if isinstance(result, dict) else None
        if not isinstance(points, list):
            raise QdrantError("bad_response")
        for point in points:
            if isinstance(point, dict) and isinstance(point.get("payload"), dict):
                found[str(point.get("id"))] = point["payload"]
        offset = result.get("next_page_offset")
        if offset is None or not points:
            return found


def _upsert(
    provider: QdrantProvider, batch: Sequence[Outgoing], fingerprint: str, report: SyncReport
) -> None:
    vectors = provider.embedder.embed([item.text for item in batch], role="document")
    if len(vectors) != len(batch):
        raise EmbedderError("embedding_bad_response")
    report.embedded += len(batch)
    points = [
        {
            "id": point_id(provider.vault_key, item.memory_id),
            "vector": [float(value) for value in vector],
            "payload": {
                "memory_id": item.memory_id,
                "tenant": item.tenant,
                "vault": provider.vault_key,
                "embedder": fingerprint,
                "sha": item.sha,
            },
        }
        for item, vector in zip(batch, vectors, strict=True)
    ]
    provider.client.call(
        "PUT",
        collection_path(provider.settings.collection, "/points?wait=true"),
        {"points": points},
    )
    report.upserted += len(points)


def batch_size_of(provider: QdrantProvider) -> int:
    """``embedding_batch_size``, else the embedder's ``batch_size``, else 16."""

    configured = provider.settings.embedding_batch_size
    if configured is not None:
        return configured
    own = getattr(provider.embedder, "batch_size", None)
    if isinstance(own, int) and not isinstance(own, bool) and own >= 1:
        return min(own, MAX_BATCH_SIZE)
    return DEFAULT_BATCH_SIZE


def check_max_seconds(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("max_seconds must be a number")
    if not math.isfinite(value) or not 0 < value <= MAX_RUN_SECONDS:
        raise ValueError(f"max_seconds must be in (0, {MAX_RUN_SECONDS:g}]")
    return float(value)


def _projection_registration(
    root: Path,
    *,
    fingerprint: str,
    admitted: int,
    skipped: dict[str, int],
    validate: bool,
) -> tuple[Path, dict[str, Any]] | None:
    if not os.environ.get("MEMFW_CATALOG_DB"):
        return None
    registration = import_module("memfw_catalog.registration")
    database = registration.configured_catalog_database()
    if database is None:
        return None
    contract = import_module("memfw_catalog_contract")
    files = [
        (path.stem, path.read_bytes())
        for path in sorted((root / "memories").glob("*.md"))
        if path.is_file()
    ]
    counts: dict[str, Any] = {"admitted": admitted, "skipped": dict(skipped)}
    authority_head = str(contract.authority_content_head(files, "unavailable"))
    if validate:
        registration.validate_projection_counts(
            database,
            kind_set=("memory", "event"),
            counts=counts,
            authority_head=authority_head,
        )
    return database, {
        "name": "qdrant",
        "kind_set": ("memory", "event"),
        "authority_head": authority_head,
        "embedder_fingerprint": fingerprint,
        "counts": counts,
        "status": "ok",
    }


def _accounted_outgoing(
    root: Path,
    clearance: frozenset[str],
    skipped: dict[str, int],
    include_change_events: bool,
    vault_config: AdapterVaultConfig,
) -> tuple[list[Outgoing], dict[str, int]]:
    """``outgoing`` plus its searchable-memory accounting (verified by the caller).

    With change events excluded (the default) every sent item is a memory and
    every considered event is counted in ``skipped["change_event"]``, so the
    accounting follows from those two numbers. The opt-in asks ``outgoing`` for
    the split.
    """

    if include_change_events:
        accounting: dict[str, int] = {}
        items = list(
            outgoing(
                root,
                clearance,
                skipped,
                vault_config=vault_config,
                include_change_events=True,
                accounting=accounting,
            )
        )
        return items, accounting
    items = list(outgoing(root, clearance, skipped, vault_config=vault_config))
    events = skipped.get("change_event", 0)
    return items, {
        "memory_documents": len(items),
        "change_event_documents": events,
        "vault_documents_considered": len(items) + events,
    }


def sync(
    provider: QdrantProvider,
    *,
    max_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    vault_config: AdapterVaultConfig | None = None,
) -> SyncReport:
    """Bring the collection in line with the vault (see the module docstring)."""

    settings = provider.settings
    if provider.fingerprint_enabled:
        return _sync_memory_projection(
            provider, max_seconds=max_seconds, clock=clock,
            vault_config=settings.checked_vault_config(vault_config),
        )
    budget = None if max_seconds is None else check_max_seconds(max_seconds)
    started = clock()
    vault_config = settings.checked_vault_config(vault_config)
    if provider.embedder is None:
        raise QdrantError("no_embedder")
    client = provider.client
    dimension = dimension_of(provider.embedder)
    fingerprint = provider.embedder_fingerprint() or fingerprint_of(provider.embedder)
    report = SyncReport()
    # Decide what may stay and verify accounting before touching Qdrant or
    # embedding anything, so an accounting failure leaves the collection
    # untouched; then delete withdrawn points before anything is embedded/sent.
    sendable, accounting = _accounted_outgoing(
        provider.root, settings.clearance, report.skipped, settings.include_change_events,
        vault_config,
    )
    try:
        verify_searchable_accounting(**accounting)
    except (ValueError, SearchableAccountingError, TypeError) as exc:
        raise QdrantError("searchable_accounting_mismatch") from exc
    report.memory_documents = accounting["memory_documents"]
    report.change_event_documents = accounting["change_event_documents"]
    report.vault_documents_considered = accounting["vault_documents_considered"]
    report.created_collection = ensure_collection(client, settings.collection, dimension)
    existing = existing_points(client, settings.collection, provider.vault_key)
    # Tombstoned memories are withheld here (after the accounting above, which
    # counts what the vault holds) and their points deleted below, before
    # anything is embedded or sent.
    tombstoned = {
        str(stone.ref)[4:].split("@v", 1)[0]
        for stone in provider.tombstones
        if str(stone.ref).startswith("mem:")
    }
    candidates = sendable
    sendable = []
    for item in candidates:
        if item.memory_id in tombstoned:
            report.skipped["tombstone"] = report.skipped.get("tombstone", 0) + 1
        else:
            sendable.append(item)
    registration = _projection_registration(
        provider.root,
        fingerprint=fingerprint,
        admitted=len(sendable),
        skipped=report.skipped,
        validate=True,
    )
    keep = {point_id(provider.vault_key, item.memory_id) for item in sendable}
    tombstone_points = {point_id(provider.vault_key, memory_id) for memory_id in tombstoned}
    # Tombstones are deleted even when the object remains in the vault. They are
    # also excluded above, so no later failure or retry can add the point back.
    stale = sorted((set(existing) - keep) | tombstone_points)
    for start in range(0, len(stale), UPSERT_BATCH * 4):
        chunk = stale[start : start + UPSERT_BATCH * 4]
        client.call(
            "POST",
            collection_path(settings.collection, "/points/delete?wait=true"),
            {"points": chunk},
        )
        report.deleted += len(chunk)
    pending: list[Outgoing] = []
    for item in sendable:
        current = existing.get(point_id(provider.vault_key, item.memory_id))
        if (
            current is not None
            and current.get("sha") == item.sha
            and current.get("embedder") == fingerprint
            and current.get("memory_id") == item.memory_id
        ):
            report.unchanged += 1
            continue
        pending.append(item)
    # Shortest first (then id): on a slow CPU host the time to embed grows with
    # the text, so short memories land before a budget runs out and a long one
    # that keeps timing out sits at the tail instead of blocking the rest.
    pending.sort(key=lambda item: (len(item.text), item.memory_id))
    size = batch_size_of(provider)
    queue: deque[list[Outgoing]] = deque(
        pending[start : start + size] for start in range(0, len(pending), size)
    )
    in_a_row = 0
    while queue:
        if budget is not None and clock() - started >= budget:
            report.stopped = "max_seconds"
            break
        batch = queue.popleft()
        try:
            _upsert(provider, batch, fingerprint, report)
        except EmbedderError as exc:
            report.failed_requests += 1
            report.failures[exc.code] = report.failures.get(exc.code, 0) + 1
            if exc.code != REJECTED:
                in_a_row += 1  # a rejection is about one input, not the endpoint
            if len(batch) > 1:
                # Once more, one by one: one bad memory must not sink the others.
                queue.extendleft([item] for item in reversed(batch))
            else:
                report.remaining += 1
                if exc.code == REJECTED:
                    report.rejected += 1
            if in_a_row >= MAX_CONSECUTIVE_FAILURES:
                report.stopped = "failures"
                break
            continue
        in_a_row = 0
    report.remaining += sum(len(batch) for batch in queue)
    if report.complete and registration is not None:
        database, arguments = registration
        arguments["counts"] = {
            "admitted": report.upserted + report.unchanged,
            "skipped": dict(report.skipped),
        }
        import_module("memfw_catalog.registration").record_projection(database, **arguments)
    return report


def projection_point_id(vault: str, kind: str, ref: str) -> str:
    """A deterministic id namespaced by kind, so refs can never collide across kinds."""

    return str(uuid.uuid5(_NAMESPACE, f"{vault}:{kind}:{ref}"))


def _projection_point_id(provider: QdrantProvider, item: SourceItem) -> str:
    if item.kind == "memory" and item.memory_id:
        return point_id(provider.vault_key, item.memory_id)
    return projection_point_id(provider.vault_key, item.kind, item.ref)


def _tombstoned(item: SourceItem, stones: set[str]) -> bool:
    if item.kind == "note":
        return item.parent_ref in stones
    return item.ref in stones


def _projection_tombstones(provider: QdrantProvider, kind: str) -> set[str]:
    refs: set[str] = set()
    for stone in provider.tombstones:
        ref = str(stone.ref)
        if kind == "memory" and ref.startswith("mem:"):
            refs.add(ref)
        elif kind == "concept" and ref.startswith("concept:"):
            refs.add(ref)
        elif kind == "note" and ref.startswith("kh:"):
            parsed = parse_note_ref(ref)
            if parsed is not None:
                # A tombstone at any heading withdraws the complete note.
                refs.add(note_ref(parsed[0]))
    return refs


def _upsert_projection(
    provider: QdrantProvider,
    batch: Sequence[SourceItem],
    fingerprint: str,
    report: SyncReport,
) -> None:
    texts = provider.projection_texts([item.text for item in batch], role="document")
    provider.require_projection_execution()
    vectors = provider.embedder.embed(texts, role="document")
    if len(vectors) != len(batch):
        raise EmbedderError("embedding_bad_response")
    report.embedded += len(batch)
    points = []
    for item, vector in zip(batch, vectors, strict=True):
        payload: dict[str, Any] = {
            "kind": item.kind,
            "ref": item.ref,
            "tenant": item.tenant,
            "vault": provider.vault_key,
            "embedder": fingerprint,
            "sha": item.sha,
        }
        if item.memory_id:
            payload["memory_id"] = item.memory_id
        if item.parent_ref:
            payload["parent_ref"] = item.parent_ref
        if item.segment_ref:
            payload["segment_ref"] = item.segment_ref
        points.append(
            {
                "id": _projection_point_id(provider, item),
                "vector": [float(value) for value in vector],
                "payload": payload,
            }
        )
    provider.client.call(
        "PUT",
        collection_path(provider.projection_collection, "/points?wait=true"),
        {"points": points},
    )
    report.upserted += len(points)


def _sync_projection(
    provider: QdrantProvider,
    items: Sequence[SourceItem],
    *,
    kind: str,
    max_seconds: float | None,
    clock: Callable[[], float],
) -> SyncReport:
    """Shared delete/diff/retry engine; its scroll and deletes are kind-scoped."""

    if provider.embedder is None:
        raise QdrantError("no_embedder")
    provider.require_projection_embedder()
    if any(item.kind != kind for item in items):
        raise ValueError("a projection run cannot mix item kinds")
    budget = None if max_seconds is None else check_max_seconds(max_seconds)
    started = clock()
    fingerprint = provider.canonical_embedder_fingerprint()
    report = SyncReport()
    client = provider.client
    collection = provider.projection_collection
    report.created_collection = ensure_collection(
        client,
        collection,
        provider.projection_dimension(),
        PROJECTION_INDEXED_FIELDS,
    )
    existing = existing_points(client, collection, provider.vault_key, kind)
    tombstones = _projection_tombstones(provider, kind)
    sendable: list[SourceItem] = []
    for item in items:
        if _tombstoned(item, tombstones):
            report.skipped["tombstone"] = report.skipped.get("tombstone", 0) + 1
        else:
            sendable.append(item)
    keep = {_projection_point_id(provider, item) for item in sendable}
    stale = sorted(set(existing) - keep)
    for start in range(0, len(stale), UPSERT_BATCH * 4):
        chunk = stale[start : start + UPSERT_BATCH * 4]
        client.call(
            "POST",
            collection_path(collection, "/points/delete?wait=true"),
            {"points": chunk},
        )
        report.deleted += len(chunk)

    pending: list[SourceItem] = []
    for item in sendable:
        current = existing.get(_projection_point_id(provider, item))
        if (
            current is not None
            and current.get("kind") == kind
            and current.get("ref") == item.ref
            and current.get("tenant") == item.tenant
            and current.get("sha") == item.sha
            and current.get("embedder") == fingerprint
        ):
            report.unchanged += 1
            continue
        pending.append(item)
    pending.sort(key=lambda item: (len(item.text), item.ref))
    size = batch_size_of(provider)
    queue: deque[list[SourceItem]] = deque(
        pending[start : start + size] for start in range(0, len(pending), size)
    )
    in_a_row = 0
    while queue:
        if budget is not None and clock() - started >= budget:
            report.stopped = "max_seconds"
            break
        batch = queue.popleft()
        try:
            _upsert_projection(provider, batch, fingerprint, report)
        except EmbedderError as exc:
            report.failed_requests += 1
            report.failures[exc.code] = report.failures.get(exc.code, 0) + 1
            if exc.code != REJECTED:
                in_a_row += 1
            if len(batch) > 1:
                queue.extendleft([item] for item in reversed(batch))
            else:
                report.remaining += 1
                if exc.code == REJECTED:
                    report.rejected += 1
            if in_a_row >= MAX_CONSECUTIVE_FAILURES:
                report.stopped = "failures"
                break
            continue
        in_a_row = 0
    report.remaining += sum(len(batch) for batch in queue)
    return report


def _sync_memory_projection(
    provider: QdrantProvider,
    *,
    max_seconds: float | None,
    clock: Callable[[], float],
    vault_config: AdapterVaultConfig,
) -> SyncReport:
    provider.require_projection_embedder()
    report = SyncReport()
    candidates = list(
        outgoing(
            provider.root, provider.settings.clearance, report.skipped, vault_config=vault_config,
        )
    )
    items = [
        SourceItem(
            kind="memory",
            ref=f"mem:{item.memory_id}",
            memory_id=item.memory_id,
            tenant=item.tenant,
            text=item.text,
            sha=item.sha,
        )
        for item in candidates
    ]
    projected = _sync_projection(
        provider, items, kind="memory", max_seconds=max_seconds, clock=clock
    )
    projected.skipped = {**report.skipped, **projected.skipped}
    return projected


def sync_notes(
    provider: QdrantProvider,
    *,
    notes_root: str | os.PathLike[str],
    max_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    vault_config: AdapterVaultConfig | None = None,
) -> SyncReport:
    """Explicit note-only sync; never registers a recall lane or authority head."""

    if not provider.fingerprint_enabled:
        raise QdrantError("fingerprint_disabled")
    provider.settings.checked_vault_config(vault_config)
    provider.require_projection_embedder()
    report = SyncReport()
    items = note_items(Path(notes_root), provider.settings.clearance, report.skipped)
    projected = _sync_projection(
        provider, items, kind="note", max_seconds=max_seconds, clock=clock
    )
    projected.skipped = {**report.skipped, **projected.skipped}
    return projected


def sync_concepts(
    provider: QdrantProvider,
    *,
    max_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    vault_config: AdapterVaultConfig | None = None,
) -> SyncReport:
    """Explicit metadata-only concept sync from ``<vault>/concepts``."""

    if not provider.fingerprint_enabled:
        raise QdrantError("fingerprint_disabled")
    provider.settings.checked_vault_config(vault_config)
    provider.require_projection_embedder()
    report = SyncReport()
    items = concept_items(
        provider.root / "concepts", provider.settings.clearance, report.skipped
    )
    projected = _sync_projection(
        provider, items, kind="concept", max_seconds=max_seconds, clock=clock
    )
    projected.skipped = {**report.skipped, **projected.skipped}
    return projected


__all__ = [
    "INDEXED_FIELDS",
    "MAX_CONSECUTIVE_FAILURES",
    "PROJECTION_INDEXED_FIELDS",
    "REJECTED",
    "SyncReport",
    "batch_size_of",
    "check_max_seconds",
    "ensure_collection",
    "existing_points",
    "point_id",
    "projection_point_id",
    "sync",
    "sync_concepts",
    "sync_notes",
]
