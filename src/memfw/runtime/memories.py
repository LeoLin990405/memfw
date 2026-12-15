"""``memory_remember``, ``memory_related`` and ``memory_status`` below the interface (A3b).

Moved from ``memfw.mcp.tools_memory`` unchanged; ``Runtime.remember``,
``Runtime.related`` and ``Runtime.status`` call these.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from memfw.capture.staging import (
    CANDIDATE_DIR,
    MAX_CANDIDATE_BYTES,
    candidate_document,
    publish_candidate,
)
from memfw.capture.suggestions import suggest_related
from memfw.core.errors import MemfwError, NotFoundError
from memfw.core.models import Event, EventKind, Layer, MemoryDocument, Tier
from memfw.core.repository import Repository
from memfw.index.readonly import vault_legacy_privacy
from memfw.meta import (
    MetaWriteGateHook,
    QuotaConfig,
    SourceContext,
    WriteRequest,
    normalize_source_app,
    stage_write,
)
from memfw.notes.http import embedder_sends_off_host
from memfw.ports.privacy import effective_level
from memfw.ports.write_gate import (
    WriteGateHook,
    WriteGateMode,
    WriteGateOutcome,
    WriteGateRejectedError,
    enforce_outcome_allowed,
)
from memfw.related import RelatedIndex, RelatedProjectionError, iter_related_batches
from memfw.runtime.vault_yaml import read_vault_yaml
from memfw.searchable import count_vault_searchable

#: The largest ``memory_remember`` content, in UTF-8 bytes (64 KiB).
REMEMBER_MAX_BYTES = MAX_CANDIDATE_BYTES


def _slug(text: str) -> str:
    value = re.sub(r"[^a-z0-9_-]+", "-", text.lower()).strip("-")
    return value[:48] or "memory"


def stage_remember(
    root: Path,
    repository: Repository,
    text: str,
    title: str,
    *,
    tenant: str,
    embedder: Any,
    tags: list[str] | None,
    related: list[str] | None,
    privacy: str | None = None,
    embedding_allow_remote: bool = False,
    allowed_sources: tuple[str, ...] = (),
    visible: Callable[[MemoryDocument], bool] | None = None,
    record_access: bool = True,
    write_gate_hook: WriteGateHook | None = None,
    write_gate_mode: WriteGateMode | None = None,
    source_app: str | None = None,
) -> dict[str, Any]:
    """Stage one candidate under ``_candidates/remember/`` of ``root``.

    ``text`` is already stripped and non-empty; ``repository`` is the open
    vault the related suggestions are read from. The suggestions embed the
    candidate's title or text as the query: with an off-host embedder and no
    ``embedding_allow_remote``, a candidate that is not ``public``/``shared``
    (its ``privacy``, tags and the vault default) gets lexical suggestions
    only, so its text never leaves the machine.
    """

    first_proposal_id = f"mcp-{uuid.uuid4().hex}"
    if write_gate_hook is not None:
        hook = write_gate_hook
    else:
        env_ctx = SourceContext.from_env()
        ctx = (
            SourceContext(
                source_app=normalize_source_app(source_app),
                source_session=env_ctx.source_session,
                source_path=env_ctx.source_path,
                test_mode=env_ctx.test_mode,
                actor=env_ctx.actor,
                human_decision=env_ctx.human_decision,
                previous_causal=env_ctx.previous_causal,
                provenance=env_ctx.provenance,
            )
            if source_app is not None and source_app.strip()
            else env_ctx
        )
        hook = MetaWriteGateHook(root, mode=write_gate_mode, context=ctx)
    gate_now: datetime | None = hook.now if isinstance(hook, MetaWriteGateHook) else None
    stable_now = (gate_now or datetime.now(UTC)).astimezone(UTC)
    compact_ts = stable_now.strftime("%Y%m%dT%H%M%SZ")
    stable_session = ""
    if isinstance(hook, MetaWriteGateHook):
        raw_session = hook.context.source_session.strip()
        stable_session = raw_session or f"local:{os.getpid()}:{compact_ts}"
    gate_outcome: WriteGateOutcome | None = None
    if hook.mode != "off":
        gate_outcome = hook.check_write(
            root,
            entry_path="remember",
            content=text,
            title=title,
            tags=list(tags or ()),
            related=list(related or ()),
            privacy=privacy,
            tenant=tenant,
            proposal_id=first_proposal_id,
            source_session=stable_session or None,
        )
        enforce_outcome_allowed(gate_outcome)

    if embedder is not None and not embedding_allow_remote and embedder_sends_off_host(embedder):
        legacy = vault_legacy_privacy(repository.root)
        try:
            from memfw.core.catalog_admit import admit_privacy_values
        except ImportError:
            may_embed = (
                effective_level(privacy, list(tags or []), legacy=legacy) in ("public", "shared")
            )
        else:
            may_embed = admit_privacy_values(
                privacy,
                list(tags or []),
                clearance=frozenset({"public", "shared"}),
                legacy_privacy=legacy,
            )
        if not may_embed:
            embedder = None
    suggestions = suggest_related(
        repository,
        title,
        text,
        embedder=embedder,
        embedding_allow_remote=embedding_allow_remote,
        tenant=tenant,
        allowed_sources=allowed_sources,
        admit=visible,
        record_access=record_access,
    )
    suggestion_rows = [item.as_dict() for item in suggestions]
    related_ids = list(related) if related else [item.memory_id for item in suggestions]
    from memfw.core.content_tombstone import TombstoneUnreadable, is_tombstoned

    try:
        tombstoned = is_tombstoned(root, text)
    except TombstoneUnreadable as exc:
        raise ValueError("tombstone_unreadable") from exc
    tombstone_extra: dict[str, Any] | None = {"tombstoned": True} if tombstoned else None
    if gate_outcome is not None and hook.mode == "enforce" and gate_outcome.quarantined:
        request = WriteRequest(
            entry_path="remember",
            content=text,
            title=title,
            tags=tuple(tags or ()),
            related=tuple(related_ids),
            privacy=privacy,
            tenant=tenant,
            proposal_id=first_proposal_id,
            source_session=stable_session or None,
            extra=tombstone_extra or {},
        )
        if isinstance(hook, MetaWriteGateHook):
            stage_res = stage_write(
                root, request, context=hook.context, gate=hook.gate, now=stable_now
            )
        else:
            stage_res = stage_write(
                root,
                request,
                context=SourceContext.from_env(),
                quota=QuotaConfig(
                    session_limit=0, daily_app_limit=0, quota_mode="quarantine"
                ),
            )
        if stage_res.rejected or stage_res.staged_path is None:
            raise WriteGateRejectedError(
                f"write gate rejected ({stage_res.rule or stage_res.reason})",
                rule=stage_res.rule,
            )
        return {
            "staged_candidate": stage_res.staged_path,
            "quarantined": stage_res.quarantined,
            "quarantine_reasons": list(
                gate_outcome.quarantine_reasons or stage_res.quarantine_reasons
            ),
            "authority": False,
            "suggestions": suggestion_rows,
        }
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    published: str | None = None
    for attempt in range(5):
        proposal_id = first_proposal_id if attempt == 0 else f"mcp-{uuid.uuid4().hex}"
        filename = f"{stamp}-{_slug(title)}-{proposal_id}.md"
        extra = tombstone_extra
        document = candidate_document(
            title=title,
            text=text,
            proposal_id=proposal_id,
            tenant=tenant,
            tags=list(tags or []),
            related=list(related_ids),
            suggestions=suggestion_rows,
            privacy=privacy,
            extra=extra,
        )
        try:
            publish_candidate(root, filename, document)
        except FileExistsError:
            continue
        published = filename
        break
    if published is None:
        raise RuntimeError("could not publish candidate")
    return {
        "staged_candidate": (CANDIDATE_DIR / published).as_posix(),
        "authority": False,
        "suggestions": suggestion_rows,
    }


class RelatedUnavailableError(MemfwError):
    """Derived related projection could not be read or held malformed rows."""

    def __init__(self) -> None:
        super().__init__("related_unavailable")


def related_memories(
    root: Path,
    repository: Repository,
    memory_id: str,
    limit: int,
    *,
    tenant: str,
    visible: Any,
    require: Any = None,
) -> dict[str, Any]:
    """``memory_related``: neighbours of a visible memory, only visible ones.

    ``require`` (when given) raises for a memory the caller may not see.
    """

    from_vault = related_from_vault_enabled(read_vault_yaml(repository.root).checked_config())
    document = repository.get(memory_id)
    if require is not None:
        require(document)
    elif not visible(document):
        raise ValueError("memory is not visible in this tenant")
    bounded = max(1, min(limit, 50))
    db_path = root / ".memfw-related.sqlite"
    if not from_vault:
        rows = RelatedIndex(db_path).related(
            "memory",
            memory_id,
            limit=50,
            tenant=tenant,
        )
        found = visible_related_rows(repository, rows, visible)
        return {"memory_id": memory_id, "related": found[:bounded]}
    try:
        found = collect_related_from_vault(
            db_path,
            repository,
            memory_id,
            bounded,
            tenant=tenant,
            visible=visible,
            max_neighbors=50,
        )
    except (
        RelatedProjectionError,
        sqlite3.Error,
        OSError,
        json.JSONDecodeError,
        TypeError,
        RecursionError,
    ) as exc:
        raise RelatedUnavailableError from exc
    return {"memory_id": memory_id, "related": found}


def _admitted_neighbour(
    repository: Repository,
    row: dict[str, Any],
    visible: Callable[[MemoryDocument], bool],
) -> MemoryDocument | None:
    if str(row.get("source") or "") != "memory":
        return None
    try:
        neighbour = repository.get(str(row.get("id") or ""))
    except NotFoundError:
        return None
    return neighbour if bool(visible(neighbour)) else None


def visible_related_rows(
    repository: Repository,
    rows: list[dict[str, Any]],
    visible: Callable[[MemoryDocument], bool],
) -> list[dict[str, Any]]:
    """Keep the related-index rows whose memory the caller may see, in order.

    The one neighbour rule of ``memory_related`` (native and Fleet MCP) and of
    ``memfw memory-related`` under a clearance: a row survives only when it is
    a ``memory`` row, the vault still holds that memory and ``visible`` admits
    it. Anything else (another source, a memory gone from the vault) is
    dropped, so a stale projection never names a memory the vault cannot judge.
    """

    return [row for row in rows if _admitted_neighbour(repository, row, visible) is not None]


def visible_related_rows_from_vault(
    repository: Repository,
    rows: list[dict[str, Any]],
    visible: Callable[[MemoryDocument], bool],
) -> list[dict[str, Any]]:
    """Filter neighbour rows by ``visible`` and hydrate ``title``/``path`` from the vault."""

    kept: list[dict[str, Any]] = []
    for row in rows:
        neighbour = _admitted_neighbour(repository, row, visible)
        if neighbour is None:
            continue
        kept.append(
            {
                "source": row["source"],
                "id": row["id"],
                "title": neighbour.title,
                "path": f"memories/{neighbour.id}.md",
                "methods": row["methods"],
                "score": row["score"],
                "evidence": row["evidence"],
            }
        )
    return kept


def collect_related_from_vault(
    db_path: Path | str,
    repository: Repository,
    memory_id: str,
    limit: int,
    *,
    tenant: str | None,
    visible: Callable[[MemoryDocument], bool],
    max_neighbors: int | None = None,
) -> list[dict[str, Any]]:
    """Read neighbour batches from ``db_path``, judge visibility, and stop once ``limit`` fill."""

    if limit <= 0:
        for _batch in iter_related_batches(
            db_path,
            "memory",
            memory_id,
            tenant=tenant,
            max_neighbors=max_neighbors,
            validate_first_batch=True,
        ):
            pass
        return []
    kept: list[dict[str, Any]] = []
    for batch in iter_related_batches(
        db_path,
        "memory",
        memory_id,
        tenant=tenant,
        max_neighbors=max_neighbors,
    ):
        kept.extend(visible_related_rows_from_vault(repository, batch, visible))
        if len(kept) >= limit:
            break
    return kept[:limit]


RELATED_CLEARANCE_SWITCH = ("privacy", "related_clearance")
RELATED_FROM_VAULT_SWITCH = ("privacy", "related_from_vault")


class RelatedSwitchError(ValueError):
    """A related privacy switch is present but does not load as a boolean."""

    def __init__(self) -> None:
        super().__init__("config_error")


def _privacy_bool_switch(config: object, switch: tuple[str, str]) -> bool:
    section, key = switch
    if not isinstance(config, dict):
        return True
    privacy = config.get(section)
    if not isinstance(privacy, dict) or key not in privacy:
        return True
    value = privacy[key]
    if not isinstance(value, bool):
        raise RelatedSwitchError
    return value


def related_clearance_enabled(config: object) -> bool:
    """Whether ``memfw memory-related`` applies a set clearance (default on).

    A missing key, or a ``privacy`` value that is not a mapping, keeps it on.
    A present ``privacy.related_clearance`` must load (``yaml.safe_load``) as a
    Python ``bool``, so the YAML 1.1 spellings ``no``/``off``/``yes``/``on``
    count; any other value (``"false"``, ``0``, ``null``, a list...) raises
    :class:`RelatedSwitchError` (``config_error``).
    """

    return _privacy_bool_switch(config, RELATED_CLEARANCE_SWITCH)


def related_from_vault_enabled(config: object) -> bool:
    """Whether cleared ``memory-related`` / ``memory_related`` read titles from vault (default on).

    Uses the exact same YAML boolean rules as :func:`related_clearance_enabled`.
    """

    return _privacy_bool_switch(config, RELATED_FROM_VAULT_SWITCH)


def _recent_memory_changes(events: Iterable[Event], now: datetime) -> dict[str, int]:
    cutoff = now - timedelta(days=7)
    counts = {"added": 0, "updated": 0, "retired": 0}
    lifecycles: dict[str, str] = {}
    for event in events:
        stamp = event.timestamp
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if stamp > now:
            continue
        lifecycle = event.details.get("lifecycle")
        retired = lifecycle == "retired" and lifecycles.get(event.memory_id) != "retired"
        if isinstance(lifecycle, str):
            lifecycles[event.memory_id] = lifecycle
        if stamp >= cutoff:
            counts["added"] += int(event.kind == EventKind.CREATE)
            counts["updated"] += int(event.kind == EventKind.UPDATE)
            counts["retired"] += int(retired)
    return counts


def vault_status(
    repository: Repository, *, visible: Any, overview_at: datetime | None = None,
) -> dict[str, Any]:
    """``memory_status``: counts of the visible memories and the log head."""

    documents: list[MemoryDocument] = [
        document for document in repository.list() if visible(document)
    ]
    accounting = count_vault_searchable(documents)
    layers = {layer.value: 0 for layer in Layer}
    tiers = {tier.value: 0 for tier in Tier}
    for document in documents:
        layers[document.layer.value] += 1
        tiers[document.tier.value] += 1
    events = repository.events()
    status = {
        "memories": len(documents),
        "memory_documents": accounting["memory_documents"],
        "change_event_documents": accounting["change_event_documents"],
        "vault_documents_considered": accounting["vault_documents_considered"],
        "layers": layers,
        "tiers": tiers,
        "index_exists": repository.index_path.exists(),
        "log": {
            "event_count": len(events),
            "head": events[-1].event_hash if events else "0" * 64,
        },
    }
    if overview_at is not None:
        status["changed_7d"] = _recent_memory_changes(events, overview_at)
        status["conflicts_open"] = sum(
            1 for document in documents
            if document.open_question is not None
            and document.open_question.conflicts
            and document.open_question.resolved_by is None
        )
    return status


__all__ = [
    "RELATED_CLEARANCE_SWITCH",
    "RELATED_FROM_VAULT_SWITCH",
    "REMEMBER_MAX_BYTES",
    "RelatedSwitchError",
    "RelatedUnavailableError",
    "collect_related_from_vault",
    "related_clearance_enabled",
    "related_from_vault_enabled",
    "related_memories",
    "stage_remember",
    "vault_status",
    "visible_related_rows",
    "visible_related_rows_from_vault",
]
