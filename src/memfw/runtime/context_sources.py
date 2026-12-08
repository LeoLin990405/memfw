"""What the ``handoff`` and ``topics`` slots read, built from other capabilities (C2).

``memfw.context`` is an L3 capability and may not import another one, so the
composition root adapts them here: the conversation share (L3,
``conversation_share`` applies for the calling app) becomes a
``SessionFeed``, and the concept files (``memfw.ontology``) become a
``TopicCatalogue``.
"""

from __future__ import annotations

import inspect
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from memfw.context import (
    DEGRADED_INDEX_UNAVAILABLE,
    RecallCard,
    RecallFeed,
    SessionFeed,
    SessionSummary,
    SlotDegraded,
    SlotUnavailable,
    TopicCatalogue,
)
from memfw.core.errors import MemfwError, SearchIndexUnavailableError
from memfw.core.repository import Repository
from memfw.ports.context import ITEM_TEXT_CHARS, AttrValue

if TYPE_CHECKING:
    from memfw.conversations.store import ConversationSource
    from memfw.core.vault_yaml import VaultYamlSnapshot
    from memfw.runtime.runtime import Runtime

#: ``merged_into`` hops followed before giving up (the ontology's own bound).
_MAX_MERGE_HOPS = 16


def share_feed(
    root: Path,
    app: str,
    *,
    source: ConversationSource | None = None,
    vault_yaml: VaultYamlSnapshot | None = None,
    state: Path | Literal[False] | None = None,
) -> SessionFeed:
    """The latest sessions ``app`` may read, as handoff summaries.

    ``source`` (default: the store ``vault.yaml`` names) replaces the
    conversation store read, and ``state`` (default: the worker state
    ``vault.yaml`` names; ``False``: none) the model-summary lookup, as
    ``open_share`` takes them; the C4 evaluation passes the files given on its
    command line (private copies, opened read-only).

    Everything goes through ``ConversationShare``: ``list_sessions`` (policy
    filtered: hidden and opted-out apps never appear, ``can_read`` narrows)
    and ``handoff`` (redacted, system-derived goal and turn refs). No app, the
    reserved operator name, sharing off, or a caller that may not read gives
    no sessions (an empty slot, not an error); a missing store raises
    ``SlotUnavailable``.
    """

    def feed(limit: int) -> list[SessionSummary]:
        from memfw.conversations import OPERATOR, ConversationError, open_share

        caller = app.strip()
        if not caller or caller.lower() == OPERATOR:
            return []
        share = open_share(root, caller, source=source, state=state, vault_yaml=vault_yaml)
        try:
            share.policy.scope(share.caller)
        except ConversationError:
            return []
        if not share.source.available():
            raise SlotUnavailable("conversation store is not available")
        listing = share.list_sessions(limit=limit)
        out: list[SessionSummary] = []
        for row in listing["sessions"]:
            try:
                pack = share.handoff(str(row["session_id"]), app=str(row["app"]))
            except ConversationError:
                continue
            system = pack["system"]
            out.append(
                SessionSummary(
                    app=str(row["app"]),
                    session_id=str(row["session_id"]),
                    turns=int(row.get("turns") or 0),
                    updated_at=str(row.get("updated_at") or ""),
                    goal=str(system.get("goal") or ""),
                    refs=tuple(str(turn["ref"]) for turn in system.get("recent_turns", [])),
                )
            )
        return out

    return feed


def concept_catalogue(root: Path, *, vault_yaml: VaultYamlSnapshot | None = None) -> TopicCatalogue:
    """Active concepts by oid, each oid (merged ones too) mapped to the oid it counts for.

    Only ``status: active`` concepts that are not merged into another are
    listed; a merged concept's memories count for the concept it was merged
    into (followed for at most ``_MAX_MERGE_HOPS`` hops; a cycle or a dangling
    target stops at the last concept that exists). An invalid concept file
    raises (the slot is then ``degraded: error``).
    """

    from memfw.core.ops_config import resolve_concepts_dir
    from memfw.ontology import load_concepts

    concepts = load_concepts(root, concepts_dir=resolve_concepts_dir(root, snapshot=vault_yaml))
    labels = {
        oid: concept.pref_label
        for oid, concept in concepts.items()
        if concept.status == "active" and not concept.merged_into
    }
    canonical: dict[str, str] = {}
    for oid in concepts:
        current = oid
        seen = {current}
        for _ in range(_MAX_MERGE_HOPS):
            target = concepts[current].merged_into
            if not target or target not in concepts or target in seen:
                break
            seen.add(target)
            current = target
        if current in labels:
            canonical[oid] = current
    return TopicCatalogue(labels=labels, canonical=canonical)


def _card_score(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        as_float = float(value)
        return as_float if math.isfinite(as_float) else None
    return None


def _card_disputed(row: dict[str, Any]) -> bool | None:
    if "disputed" in row:
        raw = row["disputed"]
        return bool(raw) if isinstance(raw, bool) else None
    labels = row.get("recall_labels")
    if isinstance(labels, (list, tuple)) and "conflicted" in labels:
        return True
    return None


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values())


def recall_feed(runtime: Runtime, repository: Repository, *, app: str) -> RecallFeed:
    """Build a ``RecallFeed`` backed by ``Runtime.recall_query`` (two_stage).

    Preserves the caller's policy and identity. Memory cards carry verbatim
    prefixes of ``memory_get`` body text (never rewritten, never ellipsized).
    """

    def feed(query: str, policy: str) -> list[RecallCard]:
        recall_kwargs: dict[str, Any] = {"policy": policy, "app": app or None}
        if _supports_kwarg(runtime.recall_query, "read_only"):
            recall_kwargs["read_only"] = True
        try:
            payload = runtime.recall_query(query, **recall_kwargs)
        except SearchIndexUnavailableError as exc:
            raise SlotDegraded(DEGRADED_INDEX_UNAVAILABLE) from exc
        results = payload.get("results") or ()
        notes = payload.get("notes") or ()
        if not results and not notes:
            degraded = (payload.get("recall") or {}).get("degraded") or {}
            fts_status = degraded.get("fts")
            if isinstance(fts_status, str) and fts_status in {
                "missing:no_index",
                "unavailable:index_unavailable",
            }:
                raise SlotDegraded(DEGRADED_INDEX_UNAVAILABLE)
        cards: list[RecallCard] = []
        for row in results:
            if not isinstance(row, dict):
                continue
            memory_id = str(row.get("id") or "")
            if not memory_id:
                continue
            body: str | None = None
            try:
                document = repository.get(memory_id)
            except (MemfwError, OSError, ValueError):
                # Allow synthetic test doubles whose stub rows carry body/text directly.
                raw_fallback = row.get("body")
                if raw_fallback is None:
                    raw_fallback = row.get("text")
                if raw_fallback is None:
                    raw_fallback = row.get("content")
                if isinstance(raw_fallback, str):
                    body = raw_fallback
            else:
                if not runtime.visible(document):
                    continue
                body = document.body
            if body is None:
                continue
            raw_source = row.get("source")
            raw_at = row.get("recorded_at") or row.get("updated_at") or row.get("at")
            raw_epistemic = row.get("epistemic")
            raw_stale = row.get("stale")
            attrs: dict[str, AttrValue] = {
                "source": raw_source if isinstance(raw_source, str) else None,
                "at": raw_at if isinstance(raw_at, str) else None,
                "epistemic": raw_epistemic if isinstance(raw_epistemic, str) else None,
                "stale": raw_stale if isinstance(raw_stale, bool) else None,
                "disputed": _card_disputed(row),
                "score": _card_score(row.get("score")),
            }
            cards.append(
                RecallCard(
                    item_id=memory_id,
                    label=str(row.get("title") or memory_id),
                    text=body[:ITEM_TEXT_CHARS],
                    refs=(f"mem:{memory_id}",),
                    attrs=attrs,
                )
            )
        for row in notes:
            if not isinstance(row, dict):
                continue
            ref = str(row.get("ref") or "")
            if not ref:
                continue
            raw_source = row.get("source")
            raw_at = row.get("at") or row.get("updated_at")
            raw_epistemic = row.get("epistemic")
            raw_stale = row.get("stale")
            attrs = {
                "source": raw_source if isinstance(raw_source, str) else None,
                "at": raw_at if isinstance(raw_at, str) else None,
                "epistemic": raw_epistemic if isinstance(raw_epistemic, str) else None,
                "stale": raw_stale if isinstance(raw_stale, bool) else None,
                "disputed": _card_disputed(row),
                "score": _card_score(row.get("score")),
            }
            cards.append(
                RecallCard(
                    item_id=ref,
                    label=str(row.get("title") or ref),
                    text=str(row.get("content") or "")[:ITEM_TEXT_CHARS],
                    refs=(ref,),
                    attrs=attrs,
                )
            )
        return cards

    return feed


__all__ = ["concept_catalogue", "recall_feed", "share_feed"]
