"""Read-only sharing of the unified conversation store with local agent apps.

Every result is redacted again on the way out (:func:`store.safe_text`),
paginated and size-capped, filtered by :class:`policy.SharePolicy` for the
calling app, and labelled as data, not instructions. There are no write
operations here.

Archive state (settled ingest) is opt-in: ``with_archive_state`` adds
``archived: bool`` to each session / result, ``archived_only`` keeps archived
sessions only. Both default off, and the output is then unchanged.

Tag filters (``task_type``, ``outcome``, ``project``, ``component``,
``intent_like``) keep sessions whose worker tags (``conv-v2``) match; a session
without tags never matches one. ``mode="two_stage"`` is the two-stage search of
:mod:`.two_stage`. With none of these the output is unchanged.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from memfw.handoff.schema import (
    CONVERSATIONS_HANDOFF_SCHEMA,
    OMITTED_FIELD_NAMES,
    REDACTION_POLICY,
    listed_omissions,
)
from memfw.history.simple_fts import conversation_query_terms
from memfw.ports.usage import SESSION_REF_RULE
from memfw.ports.working import (
    WORKING_GRAPH_LABEL,
    WORKING_GRAPH_SCHEMA,
    WorkingStoreError,
    order_nodes_for_context,
)
from memfw.retrieval.health import HEALTH_KEY, from_conversation_search

from .policy import SharePolicy
from .store import (
    DATA_NOTICE,
    GOAL_SCAN_TURNS,
    WITHHELD,
    ConversationError,
    ConversationSource,
    SessionInfo,
    Turn,
    check_app,
    check_id,
    goal_text,
    safe_text,
)
from .two_stage import (
    MODES,
    SUMMARY_CHARS,
    LabelLookup,
    parse_tags,
    session_card,
    tag_filters,
    tags_match,
    two_stage_search,
)

MAX_LIMIT = 50
SNIPPET_CHARS = 400
TURN_CHARS = 8 * 1024
DEFAULT_BYTES = 16 * 1024
MAX_BYTES = 64 * 1024
MIN_BYTES = 4096
WORKING_GRAPH_MAX_BYTES = 2048
LONGEST_WORKING_OMITTED_REASON = "session_mismatch"
WORKING_OMITTED_RESERVE_BYTES = len(
    f', "working_omitted": "{LONGEST_WORKING_OMITTED_REASON}"'.encode()
)
# Drop the project label before the more actionable working directory.
HANDOFF_SOURCE_BUDGET_ORDER = ("project", "cwd")
HANDOFF_BUDGET_ERROR = "invalid_argument:max_bytes:handoff_budget"
MAX_RANGE = 200
HANDOFF_MAX_TURNS = 5000
GOAL_CHARS = 2048
RECENT_CHARS = 1024
ITEM_CHARS = 200
MAX_ITEMS = 10
MAX_FILES = 50

SummaryLookup = Callable[[str, str], "str | None"]
"""``(app, session_id) -> session summary`` from the worker, if there is one."""
WorkingGraphLookup = Callable[[str, str], Sequence[Mapping[str, Any]]]
"""``(owner_app, session_ref) -> visible working graph nodes`` (read-only)."""
_UNSET: Any = object()
_WG_OMITTED_KEY = "working_graph.text"

_EDIT_TOOL = re.compile(r"(?i)edit|write|patch|str_replace|create_file|multiedit|apply")
_PATHLIKE = re.compile(r"(?:~|\.{0,2}/)?(?:[\w@+.-]+/)*[\w@+-][\w@+.-]*\.[A-Za-z0-9]{1,8}\b")
_DECISION = re.compile(
    r"(?i)\b(?:decided|decision|we will|we'll go with|going with|chose|agreed|settled on)\b"
)
_SENTENCE = re.compile(r"[^.!?\n]{8,400}[.!?]?")


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _snippet(text: str, terms: Sequence[str]) -> str:
    lowered = text.lower()
    position = min(
        (index for index in (lowered.find(term.lower()) for term in terms) if index >= 0),
        default=0,
    )
    start = max(0, position - SNIPPET_CHARS // 4)
    window = text[start : start + SNIPPET_CHARS]
    return ("…" if start else "") + window + ("…" if start + SNIPPET_CHARS < len(text) else "")


def _calls(turn: Turn, omitted: set[str]) -> list[dict[str, str]]:
    """Tool calls with secrets removed. A secret name is dropped; a secret summary is emptied."""

    out = []
    for call in turn.tool_calls[:20]:
        name, name_withheld = safe_text(call.get("name", ""), 80)
        summary, summary_withheld = safe_text(call.get("summary", ""), ITEM_CHARS)
        if name_withheld or summary_withheld:
            omitted.add("tool_calls")
            if name_withheld:
                continue
            summary = ""
        out.append({"name": name, "summary": summary})
    return out


def _label_summary_tags(
    row: dict[str, Any] | None, omitted: set[str]
) -> tuple[str | None, dict[str, Any] | None]:
    """Worker summary and tags for a session card. A withheld summary is null, not invented."""

    if not row:
        return None, None
    raw = str(row.get("summary") or "")
    summary = None
    if raw:
        full, withheld = safe_text(raw)
        if withheld:
            omitted.add("summary")
        else:
            summary = full
            if len(full) > SUMMARY_CHARS:
                summary = full[: SUMMARY_CHARS - 1] + "…"
                omitted.add("summary")
            if not summary:
                summary = None
    return summary, parse_tags(row.get("tags"))


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def working_omitted_reserve_bytes(
    sizer: Callable[[Mapping[str, Any]], int],
    *,
    sample: Mapping[str, Any],
) -> int:
    """UTF-8 bytes needed to append the longest ``working_omitted`` reason under ``sizer``."""

    return max(
        0,
        sizer({**sample, "working_omitted": LONGEST_WORKING_OMITTED_REASON}) - sizer(sample),
    )


def _trim_bytes(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` UTF-8 bytes (on a character boundary)."""

    data = text.encode()
    if len(data) <= limit:
        return text
    return data[: max(0, limit - 3)].decode(errors="ignore") + "…"


T = TypeVar("T")
SCAN_FACTOR = 10
#: The fixed error text of a session list stopped by its timeout.
LIST_TIMEOUT = "conversation_list_timeout"
#: ``runtime.conversations.list_timeout_ms``: default and accepted range.
DEFAULT_LIST_TIMEOUT_MS = 20_000
LIST_TIMEOUT_RANGE_MS = (1_000, 120_000)


def list_timeout_ms(config: Mapping[str, Any] | None) -> int:
    """The session-list timeout from ``vault.yaml``; the default when absent or invalid."""

    runtime = (config or {}).get("runtime")
    section = runtime.get("conversations") if isinstance(runtime, Mapping) else None
    value = section.get("list_timeout_ms") if isinstance(section, Mapping) else None
    low, high = LIST_TIMEOUT_RANGE_MS
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    return DEFAULT_LIST_TIMEOUT_MS


def _page(
    fetch: Callable[[int, int], list[T]],
    keep: Callable[[T], bool],
    limit: int,
    offset: int,
    *,
    single_fetch: bool = False,
) -> tuple[list[T], int | None]:
    """``limit`` kept items from raw position ``offset`` and the raw offset of the next page.

    Filtering happens before paging, so a dropped row never ends a page early.
    The scan is bounded; when the bound is hit the next page starts there.

    ``single_fetch`` asks for the whole scan budget at once instead of growing
    batches, for a ``fetch`` whose every call costs a full aggregation (the
    session list) and whose order is total: the rows, their order and the next
    offset are those of the batched scan.
    """

    kept: list[T] = []
    raw = offset
    budget = limit * SCAN_FACTOR + 100
    if single_fetch:
        requested = budget
        for item in fetch(requested, raw):
            raw += 1
            budget -= 1
            if not keep(item):
                continue
            if len(kept) == limit:
                return kept, raw - 1
            kept.append(item)
        # A short answer means the rows ran out (the batched scan's empty
        # batch); a full one means the budget did.
        return kept, (raw if budget == 0 else None)
    batch_size = limit + 1
    while budget > 0:
        batch = fetch(min(batch_size, budget), raw)
        if not batch:
            return kept, None
        for item in batch:
            raw += 1
            budget -= 1
            if not keep(item):
                continue
            if len(kept) == limit:
                return kept, raw - 1
            kept.append(item)
        batch_size = max(batch_size, 2 * limit)
    return kept, raw


class ConversationShare:
    """Search, read and hand off shared conversations as ``caller`` sees them."""

    def __init__(
        self,
        source: ConversationSource,
        policy: SharePolicy,
        caller: str,
        *,
        summaries: SummaryLookup | None = None,
        labels: LabelLookup | None = None,
        embedder: Any = None,
        embed_cloud: bool = False,
        working_graph: WorkingGraphLookup | None = None,
        list_timeout_ms: int | None = None,
    ) -> None:
        self.source = source
        self.policy = policy
        self.caller = check_app(caller)
        self.summaries = summaries
        #: Worker summaries and tags (tag filters, two_stage); ``None``: none.
        self.labels = labels
        #: The runtime's embedding provider (two_stage semantic list); ``None``: none.
        self.embedder = embedder
        #: ``conversations.cloud``: a non-loopback embedder may receive summaries.
        self.embed_cloud = embed_cloud
        #: Working graph reader (L3b); ``None`` when working graph is disabled.
        self.working_graph = working_graph
        #: ``runtime.conversations.list_timeout_ms``: ``list_sessions`` stops a
        #: source query running past it (``LIST_TIMEOUT``); ``None``: no limit.
        self.list_timeout_ms = list_timeout_ms

    # -- helpers ----------------------------------------------------------------

    def _ready(self) -> None:
        self.policy.scope(self.caller)  # raises when off or not allowed
        if not self.source.available():
            raise ConversationError("conversation store is not available")

    @staticmethod
    def _requested(app: str | None, agent: str | None) -> list[str] | None:
        names = {check_app(value) for value in (app, agent) if value}
        if len(names) > 1:
            raise ConversationError("app and agent name different apps; pass one")
        return sorted(names) or None

    def _resolve(self, session_id: str, app: str | None) -> SessionInfo:
        check_id(session_id)
        include, exclude = self.policy.narrow(self.caller, [app] if app else None)
        found = [
            item
            for item in self.source.find_session(session_id, include, exclude)
            if self.policy.allowed(self.caller, item.app)
        ]
        if not found:
            # Same answer for "missing" and "hidden": existence is not disclosed.
            raise ConversationError("session not found")
        if len(found) > 1:
            apps = ", ".join(sorted(item.app for item in found))
            raise ConversationError(f"session id is ambiguous; pass app (one of: {apps})")
        return found[0]

    def _archive_states(self, infos: Sequence[SessionInfo]) -> dict[tuple[str, str], bool]:
        lookup = getattr(self.source, "archive_state", None)
        if not callable(lookup):
            raise ConversationError("this conversation store does not record archive state")
        return dict(lookup(list(infos)))

    def _hit_states(self, hits: Sequence[Turn], states: dict[tuple[str, str], bool]) -> None:
        """Add the archive state of every session in ``hits`` not yet in ``states``."""

        infos = []
        for key in dict.fromkeys((hit.app, hit.session_id) for hit in hits):
            if key in states:
                continue
            info = self.source.session(*key)
            if info is None:
                states[key] = False
            else:
                infos.append(info)
        states.update(self._archive_states(infos))

    # -- operations -------------------------------------------------------------

    def list_sessions(
        self,
        *,
        app: str | None = None,
        agent: str | None = None,
        since: str | None = None,
        limit: int = 20,
        offset: int = 0,
        with_archive_state: bool = False,
        archived_only: bool = False,
    ) -> dict[str, Any]:
        self._ready()
        limit = _clamp(limit, 1, MAX_LIMIT)
        offset = max(0, int(offset))
        include, exclude = self.policy.narrow(self.caller, self._requested(app, agent))
        states: dict[tuple[str, str], bool] = {}
        tracked = with_archive_state or archived_only

        def fetch(count: int, position: int) -> list[SessionInfo]:
            rows = self.source.sessions(
                apps=include, exclude=exclude, since=since, limit=count, offset=position
            )
            if tracked:
                states.update(self._archive_states(rows))
            return rows

        def keep(row: SessionInfo) -> bool:
            if not self.policy.allowed(self.caller, row.app):
                return False
            return not archived_only or states.get((row.app, row.session_id), False)

        rows, next_offset = self._timed_page(fetch, keep, limit, offset)
        sessions = []
        for row in rows:
            item = row.as_dict()
            if with_archive_state:
                item["archived"] = states.get((row.app, row.session_id), False)
            sessions.append(item)
        return {"notice": DATA_NOTICE, "sessions": sessions, "next_offset": next_offset}

    def _timed_page(
        self,
        fetch: Callable[[int, int], list[SessionInfo]],
        keep: Callable[[SessionInfo], bool],
        limit: int,
        offset: int,
    ) -> tuple[list[SessionInfo], int | None]:
        """``_page`` in one fetch, under the list timeout when the source supports one.

        Past the timeout the running query is interrupted and the fixed
        ``LIST_TIMEOUT`` error is raised: a partial list would be wrongly ordered.
        """

        timeout = self.list_timeout_ms
        supports = hasattr(self.source, "deadline")
        if timeout is None or not supports:
            return _page(fetch, keep, limit, offset, single_fetch=True)
        from .adapter import StoreDeadline, clock

        source: Any = self.source
        previous = source.deadline
        source.deadline = clock() + timeout / 1000.0
        try:
            return _page(fetch, keep, limit, offset, single_fetch=True)
        except StoreDeadline:
            raise ConversationError(LIST_TIMEOUT) from None
        finally:
            source.deadline = previous

    def search(
        self,
        query: str,
        *,
        app: str | None = None,
        agent: str | None = None,
        since: str | None = None,
        limit: int = 10,
        offset: int = 0,
        with_archive_state: bool = False,
        archived_only: bool = False,
        mode: str | None = None,
        task_type: str | None = None,
        outcome: str | None = None,
        project: str | None = None,
        component: str | None = None,
        intent_like: str | None = None,
        windows: int | None = None,
        window_turns: int | None = None,
        max_bytes: int | None = None,
        with_session_card: bool = False,
    ) -> dict[str, Any]:
        """Default mode: each item is exactly ``ref/app/session_id/offset/role/ts/snippet``
        (contract conversations-v3 §3), plus ``archived`` with ``with_archive_state``.

        ``with_session_card=True`` adds a ``session_card`` per item (worker summary,
        tags, ``suggested_start`` == the item ``offset``). It is opt-in so the
        contract shape stays exact; ``mode="two_stage"`` always carries cards.
        """
        self._ready()
        query = str(query or "").strip()[:500]
        mode = mode or "default"
        if mode not in MODES:
            raise ConversationError(f"mode must be one of: {', '.join(MODES)}")
        filters = tag_filters(
            task_type=task_type,
            outcome=outcome,
            project=project,
            component=component,
            intent_like=intent_like,
        )
        if mode == "two_stage":
            return two_stage_search(
                self,
                query,
                app=app,
                agent=agent,
                since=since,
                filters=filters,
                archived_only=archived_only,
                limit=limit,
                offset=offset,
                windows=2 if windows is None else windows,
                window_turns=1 if window_turns is None else window_turns,
                max_bytes=DEFAULT_BYTES if max_bytes is None else max_bytes,
                min_bytes=MIN_BYTES,
                max_cap=MAX_BYTES,
                max_limit=MAX_LIMIT,
            )
        if windows is not None or window_turns is not None or max_bytes is not None:
            raise ConversationError("windows, window_turns and max_bytes need mode=two_stage")
        with_session_card = bool(with_session_card)
        if not query:
            raise ConversationError("query is required")
        limit = _clamp(limit, 1, MAX_LIMIT)
        offset = max(0, int(offset))
        include, exclude = self.policy.narrow(self.caller, self._requested(app, agent))
        terms = conversation_query_terms(query) or query.split()
        states: dict[tuple[str, str], bool] = {}
        tracked = with_archive_state or archived_only

        def fetch(count: int, position: int) -> list[Turn]:
            hits = self.source.search(
                query, apps=include, exclude=exclude, since=since, limit=count, offset=position
            )
            if tracked:
                self._hit_states(
                    [hit for hit in hits if self.policy.allowed(self.caller, hit.app)], states
                )
            return hits

        tagged: dict[tuple[str, str], bool] = {}

        def session_matches(key: tuple[str, str]) -> bool:
            if key not in tagged:
                rows = (
                    self.labels.session_labels(
                        keys=[key], apps=include, exclude=exclude, filters=filters, limit=1
                    )
                    if self.labels is not None
                    else None
                )
                # Re-checked on the parsed, canonical tags (as two_stage does).
                tagged[key] = bool(rows) and tags_match(
                    parse_tags((rows or [{}])[0].get("tags")), filters
                )
            return tagged[key]

        def keep(hit: Turn) -> bool:
            # A turn that would be withheld is not a hit: no probing for its content.
            if not self.policy.allowed(self.caller, hit.app) or safe_text(hit.text)[1]:
                return False
            if filters and not session_matches((hit.app, hit.session_id)):
                return False
            return not archived_only or states.get((hit.app, hit.session_id), False)

        hits, next_offset = _page(fetch, keep, limit, offset)
        if not hits:
            next_offset = None  # an empty page never hints at filtered matches
        omitted: set[str] = set()
        # Labels and session rows feed only the opt-in session card.
        keys = (
            list(dict.fromkeys((hit.app, hit.session_id) for hit in hits))
            if with_session_card
            else []
        )
        label_rows: dict[tuple[str, str], dict[str, Any]] = {}
        if keys and self.labels is not None:
            rows = self.labels.session_labels(keys=keys, limit=len(keys))
            if rows:
                for row in rows:
                    label_rows[(str(row["app"]), str(row["session_id"]))] = row
        infos: dict[tuple[str, str], SessionInfo | None] = {}
        for key in keys:
            if key not in infos:
                infos[key] = self.source.session(*key)
        results = []
        for hit in hits:
            text, _ = safe_text(hit.text)
            item: dict[str, Any] = {
                "ref": hit.ref,
                "app": hit.app,
                "session_id": hit.session_id,
                "offset": hit.offset,
                "role": hit.role,
                "ts": hit.ts,
                "snippet": _snippet(text, terms),
            }
            if with_session_card:
                key = (hit.app, hit.session_id)
                info = infos.get(key)
                summary, tags = _label_summary_tags(label_rows.get(key), omitted)
                if summary is None and key not in label_rows and self.summaries is not None:
                    raw = self.summaries(*key)
                    if raw:
                        summary, tags = _label_summary_tags({"summary": raw, "tags": None}, omitted)
                item["session_card"] = session_card(
                    app=hit.app,
                    session_id=hit.session_id,
                    started_at=None if info is None else info.started_at,
                    updated_at=None if info is None else info.updated_at,
                    turns=None if info is None else info.turns,
                    summary=summary,
                    tags=tags,
                    suggested_start=hit.offset,
                )
            results.append(item)
            if with_archive_state:
                results[-1]["archived"] = states.get((hit.app, hit.session_id), False)
        payload: dict[str, Any] = {
            "notice": DATA_NOTICE,
            "results": results,
            "next_offset": next_offset,
            "redaction_policy": REDACTION_POLICY,
            "omitted_fields": listed_omissions(omitted),
        }
        # Newest-first keyword turns: no score; only an empty page changes it.
        payload[HEALTH_KEY] = from_conversation_search(payload)
        return payload

    def get(
        self,
        session_id: str,
        *,
        app: str | None = None,
        start: int = 0,
        end: int | None = None,
        max_bytes: int = DEFAULT_BYTES,
        with_archive_state: bool = False,
        archived_only: bool = False,
        around: int | None = None,
        radius: int | None = None,
    ) -> dict[str, Any]:
        self._ready()
        info = self._resolve(session_id, app)
        session = info.as_dict()
        if with_archive_state or archived_only:
            archived = self._archive_states([info]).get((info.app, info.session_id), False)
            if archived_only and not archived:
                raise ConversationError("session is not archived")
            if with_archive_state:
                session["archived"] = archived
        center_offset: int | None = None
        center_index: int | None = None
        if around is not None:
            # ``--around`` is a store offset (ref after ``@``, session_card.suggested_start),
            # not a turn index. start/end are ignored. A missing offset is an error, not [].
            if isinstance(around, bool) or not isinstance(around, int) or around < 0:
                raise ConversationError("around must be a store offset (integer >= 0)")
            if radius is None:
                radius = 2
            elif isinstance(radius, bool) or not isinstance(radius, int) or radius < 0:
                raise ConversationError("radius must be an integer >= 0")
            found = self._turn_index_for_offset(info, around)
            if found is None:
                raise ConversationError(f"around offset {around} is not a turn in this session")
            center_offset = around
            center_index = found
            start = max(0, found - radius)
            end = found + radius + 1  # inclusive window, radius turns each side
        elif radius is not None:
            raise ConversationError("radius requires around")
        else:
            start = max(0, int(start))
        stop = start + MAX_RANGE if end is None else _clamp(int(end), start, start + MAX_RANGE)
        cap = _clamp(max_bytes, MIN_BYTES, MAX_BYTES)
        turns = self.source.turns(info.app, info.session_id, start=start, limit=stop - start)
        out: list[dict[str, Any]] = []
        omitted: set[str] = set()
        frame = {
            "notice": DATA_NOTICE,
            "session": session,
            "turns": [],
            "truncated": True,
            "next_start": 10**9,
            "redaction_policy": REDACTION_POLICY,
            "omitted_fields": list(OMITTED_FIELD_NAMES),
        }
        if center_offset is not None:
            # Wider than any real offset/index, so writing the real pair cannot overflow.
            frame["center_offset"] = 10**18
            frame["center_index"] = 10**9
        used = _size(frame)
        truncated = False
        for position, turn in enumerate(turns, start=start):
            full, withheld = safe_text(turn.text)
            withheld = withheld or turn.withheld
            if withheld:
                # Contract conversations-v3 privacy: the fixed placeholder, never content.
                text = WITHHELD
                omitted.add("text")
                calls: list[dict[str, str]] = []
                if turn.tool_calls:
                    omitted.add("tool_calls")
            else:
                text = full if len(full) <= TURN_CHARS else full[: TURN_CHARS - 1] + "…"
                if text != full:
                    omitted.add("text")
                calls = _calls(turn, omitted)
            item: dict[str, Any] = {
                "index": position,
                "ref": turn.ref,
                "role": turn.role,
                "ts": turn.ts,
                "text": text,
                "withheld": withheld,
                "tool_calls": calls,
            }
            size = _size(item) + 2
            if used + size > cap:
                truncated = True
                if out:
                    break
                # The first turn alone is too big: drop its tool calls, then cut its text.
                if item["tool_calls"]:
                    omitted.add("tool_calls")
                item["tool_calls"] = []
                item["text"] = ""
                omitted.add("text")
                room = cap - used - _size(item) - 8
                source_text = WITHHELD if withheld else full
                while room > 0:
                    item["text"] = _trim_bytes(source_text, room)
                    size = _size(item) + 2
                    if used + size <= cap:
                        break
                    room -= max(16, used + size - cap)
                if room <= 0:
                    break
            out.append(item)
            used += size
            if truncated:
                break
        next_index = start + len(out)
        limit_end = info.turns if end is None else min(int(end), info.turns)
        payload = {
            "notice": DATA_NOTICE,
            "session": session,
            "turns": out,
            "truncated": truncated,
            # Nothing fitted: no cursor, so a paging client cannot loop on the same start.
            "next_start": next_index if out and next_index < limit_end else None,
            "redaction_policy": REDACTION_POLICY,
            "omitted_fields": listed_omissions(omitted),
        }
        if center_offset is not None:
            # Both coordinates of the window center: store offset, and which turn it is.
            payload["center_offset"] = center_offset
            payload["center_index"] = center_index
        return payload

    def _turn_index_for_offset(self, info: SessionInfo, offset: int) -> int | None:
        """0-based index of the turn stored at ``offset``, or None.

        Offsets increase with the index but are not contiguous (a JSONL byte
        offset, or a gapped ordinal). ``start``/``end`` stay indexes.
        """

        lo = 0
        hi = info.turns
        while lo < hi:
            mid = (lo + hi) // 2
            page = self.source.turns(info.app, info.session_id, start=mid, limit=1)
            if not page:
                return None
            found = page[0].offset
            if found == offset:
                return mid
            if found < offset:
                lo = mid + 1
            else:
                hi = mid
        return None

    def handoff(
        self,
        session_id: str,
        *,
        app: str | None = None,
        for_agent: str | None = None,
        max_bytes: int = DEFAULT_BYTES,
        recent: int = 12,
        session_ref: Any = _UNSET,
        include_working: Any = _UNSET,
        output_sizer: Callable[[Mapping[str, Any]], int] | None = None,
        section_sizer: Callable[[Mapping[str, Any]], int] | None = None,
        working_app_unpinned: bool = False,
    ) -> dict[str, Any]:
        wg_ref: str | None = None
        include_working_explicit: bool | None = None
        if self.working_graph is not None:
            if include_working is not _UNSET:
                if type(include_working) is not bool:
                    raise ConversationError("invalid_argument:include_working:not_boolean")
                include_working_explicit = include_working
            if session_ref is not _UNSET:
                if type(session_ref) is not str or not SESSION_REF_RULE.fullmatch(session_ref):
                    raise ConversationError("invalid_argument:session_ref:invalid")
                wg_ref = session_ref

        self._ready()
        info = self._resolve(session_id, app)
        target = check_app(for_agent) if for_agent else None
        if target is not None:
            try:
                target_allowed = self.policy.allowed(target, info.app)
            except ConversationError:
                target_allowed = False
            if not target_allowed:
                # Generic on purpose: another app's opt-out status is not disclosed.
                raise ConversationError(f"app {target} may not read this session")
        cap = _clamp(max_bytes, MIN_BYTES, MAX_BYTES)
        recent = _clamp(recent, 1, 50)
        # The latest turns (a long session's head is not what "recent" means).
        start = max(0, int(info.turns) - HANDOFF_MAX_TURNS)
        turns = self.source.turns(info.app, info.session_id, start=start, limit=HANDOFF_MAX_TURNS)
        # The goal comes from the session's head: a small bounded read when the
        # tail above does not start at the first turn.
        head = (
            turns[:GOAL_SCAN_TURNS]
            if start == 0
            else self.source.turns(info.app, info.session_id, start=0, limit=GOAL_SCAN_TURNS)
        )
        goal = ""
        found = goal_text([turn.text for turn in head if turn.role == "user" and not turn.withheld])
        if found:
            goal, _ = safe_text(found, GOAL_CHARS)
        talk = [turn for turn in turns if turn.role in {"user", "assistant"}]
        omitted: set[str] = set()
        recent_turns = []
        for turn in talk[-recent:]:
            full, withheld = safe_text(turn.text)
            withheld = withheld or turn.withheld
            if withheld:
                text = ""
                omitted.add("text")
            else:
                text = full if len(full) <= RECENT_CHARS else full[: RECENT_CHARS - 1] + "…"
                if text != full:
                    omitted.add("text")
            recent_turns.append(
                {
                    "ref": turn.ref,
                    "role": turn.role,
                    "ts": turn.ts,
                    "text": text,
                    "withheld": withheld,
                }
            )
        files_touched = self._files(turns)
        pack: dict[str, Any] = {
            "schema": CONVERSATIONS_HANDOFF_SCHEMA,
            "notice": DATA_NOTICE,
            "kind": "handoff",
            "for_agent": target,
            "source": {**info.as_dict(), "turns_read": len(turns), "turns_start": start},
            "system": {
                "label": "[system] derived by code from the stored, redacted session",
                "goal": goal,
                "files_touched": files_touched,
                "files": list(files_touched),
                "decisions": self._sentences(talk, _DECISION),
                "open_questions": self._questions(talk[-20:]),
                "constraints": [],
                "next_step": "",
                "evidence_refs": [turn["ref"] for turn in recent_turns],
                "recent_turns": recent_turns,
            },
            "redaction_policy": REDACTION_POLICY,
            "omitted_fields": list(OMITTED_FIELD_NAMES),
        }
        summary = self.summaries(info.app, info.session_id) if self.summaries else None
        if summary:
            text, withheld = safe_text(summary, 4096)
            if withheld:
                omitted.add("summary")
            elif text:
                pack["model_summarized"] = {
                    "label": "[model_summarized: not verified]",
                    "summary": text,
                }
        pack["truncated"] = True  # sized with the flag present
        sizer = output_sizer if output_sizer is not None else _size
        pre_fit_omitted = set(omitted)
        original_system = copy.deepcopy(pack["system"])
        original_summary = (
            copy.deepcopy(pack["model_summarized"]) if "model_summarized" in pack else None
        )
        if self.working_graph is not None:
            reserve = working_omitted_reserve_bytes(sizer, sample=pack)
            base_cap = max(0, cap - reserve)

            def _worst_truncated_sizer(candidate: Mapping[str, Any]) -> int:
                other = {**candidate, "truncated": not bool(candidate.get("truncated"))}
                return max(sizer(candidate), sizer(other))

            def _source_field_shown(key: str) -> bool:
                """False when this serializer never prints ``source[key]``.

                Markdown has no project line. Cutting that field only adds an
                omission line, so the output gets larger. Skip it.
                """

                if not pack["source"].get(key):
                    return False
                probe = copy.deepcopy(pack)
                source = dict(probe["source"])
                del source[key]
                probe["source"] = source
                return sizer(probe) < sizer(pack)

            fit_truncated = self._fit(pack, base_cap, omitted, sizer=_worst_truncated_sizer)
        else:
            fit_truncated = self._fit(pack, cap, omitted)
        pack["truncated"] = bool(fit_truncated)
        pack["omitted_fields"] = listed_omissions(omitted)
        if self.working_graph is not None and _worst_truncated_sizer(pack) > base_cap:
            # Keep cutting optional source fields until the omission reserve fits.
            # A field this output format does not print is not a cut.
            for key in HANDOFF_SOURCE_BUDGET_ORDER:
                if _worst_truncated_sizer(pack) <= base_cap:
                    break
                if not pack["source"].get(key) or not _source_field_shown(key):
                    continue
                source = dict(pack["source"])
                del source[key]
                omitted.add(key)
                pack = {
                    **pack,
                    "source": source,
                    "source_omissions": {**pack.get("source_omissions", {}), key: "budget"},
                    "truncated": True,
                    "omitted_fields": listed_omissions(omitted),
                }
            if pack.get("source_omissions"):
                # Give the bytes those fields freed back to the original system.
                pack["system"] = copy.deepcopy(original_system)
                if original_summary is not None:
                    pack["model_summarized"] = copy.deepcopy(original_summary)
                elif "model_summarized" in pack:
                    del pack["model_summarized"]
                omitted.clear()
                omitted.update(pre_fit_omitted)
                omitted.update(pack.get("source_omissions", {}))
                fit_truncated = self._fit(pack, base_cap, omitted, sizer=_worst_truncated_sizer)
                pack["truncated"] = bool(fit_truncated)
                pack["omitted_fields"] = listed_omissions(omitted)
            if _worst_truncated_sizer(pack) > base_cap:
                # --no-working and a mismatched session_ref both stop here,
                # before either path adds or omits the graph.
                raise ConversationError(HANDOFF_BUDGET_ERROR)

        if wg_ref is not None and self.working_graph is not None:
            if include_working_explicit is not None:
                wants_working = include_working_explicit
            else:
                # Cross-vendor handoff defaults to NOT attaching working graph unless explicit.
                is_cross_vendor = target is not None and target != info.app
                wants_working = not is_cross_vendor

            if wants_working:
                if working_app_unpinned:
                    pack["working_omitted"] = "app_unpinned"
                elif wg_ref != info.session_id:
                    pack["working_omitted"] = "session_mismatch"
                else:
                    try:
                        raw_nodes = self.working_graph(info.app, wg_ref)
                    except WorkingStoreError as exc:
                        raise ConversationError("store_unavailable") from exc
                    wg_obj, wg_truncated, wg_had_withheld = self._build_working_graph(
                        pack=pack,
                        session_ref=wg_ref,
                        raw_nodes=raw_nodes,
                        cap=cap,
                        fit_truncated=fit_truncated,
                        omitted=omitted,
                        sizer=sizer,
                        section_sizer=section_sizer,
                    )
                    if wg_obj is None:
                        pack["working_omitted"] = "budget"
                    else:
                        pack["working_graph"] = wg_obj
                        pack["truncated"] = bool(fit_truncated or wg_truncated)
                        if wg_had_withheld:
                            omitted.add(_WG_OMITTED_KEY)
                            omitted_list = listed_omissions(omitted)
                            omitted_list.append(_WG_OMITTED_KEY)
                            pack["omitted_fields"] = omitted_list
        if self.working_graph is not None and sizer(pack) > cap:
            raise ConversationError(HANDOFF_BUDGET_ERROR)
        return pack

    @staticmethod
    def _redact_working_text(text: str) -> tuple[str, bool]:
        home = Path.home()
        bases = sorted(
            {b for b in (str(home), str(home.resolve())) if b and b != "/"},
            key=len,
            reverse=True,
        )
        pre = text
        for base in bases:
            pre = pre.replace(base, "[REDACTED:home]")
        cleaned, withheld = safe_text(pre)
        if withheld:
            return "", True
        for base in bases:
            cleaned = cleaned.replace(base, "[REDACTED:home]")
        return cleaned, False

    @classmethod
    def _build_working_graph(
        cls,
        *,
        pack: Mapping[str, Any],
        session_ref: str,
        raw_nodes: Sequence[Mapping[str, Any]],
        cap: int,
        fit_truncated: bool,
        omitted: set[str],
        sizer: Callable[[Mapping[str, Any]], int],
        section_sizer: Callable[[Mapping[str, Any]], int] | None = None,
    ) -> tuple[dict[str, Any] | None, bool, bool]:
        """Fit ``working_graph`` strictly inside remaining budget <= min(2048, cap - base).

        Never modifies ``pack["system"]`` or any existing field. Whole nodes are packed in
        priority order; remaining nodes get full (never truncated) IDs in ``truncated_ids``;
        any IDs that still do not fit are counted in ``omitted_count``. Returns
        ``(None, False, False)`` when remaining budget cannot fit even the minimal shell.
        A custom ``section_sizer`` measures the graph within a candidate final pack.
        """

        ordered = order_nodes_for_context(raw_nodes)
        redacted_nodes: list[tuple[dict[str, Any], bool]] = []
        for node in ordered:
            node_withheld = False
            text, text_withheld = cls._redact_working_text(str(node.get("text") or ""))
            if text_withheld:
                node_withheld = True
            clean_sources: list[str] = []
            for src in node.get("source") or ():
                cleaned_src, src_withheld = cls._redact_working_text(str(src))
                if src_withheld:
                    node_withheld = True
                else:
                    clean_sources.append(cleaned_src)
            entry: dict[str, Any] = {
                "id": str(node.get("id") or ""),
                "type": str(node.get("type") or ""),
                "text": text,
                "status": str(node.get("status") or "open"),
                "parents": [str(p) for p in (node.get("parents") or ())],
                "source": clean_sources,
            }
            if text_withheld:
                entry["withheld"] = True
            redacted_nodes.append((entry, node_withheld))

        base_omitted = listed_omissions(omitted)
        total = len(redacted_nodes)
        all_ids = [item["id"] for item, _ in redacted_nodes]

        def make_wg(
            nodes_list: list[dict[str, Any]],
            ids_list: list[str],
            omitted_count: int,
        ) -> dict[str, Any]:
            is_trunc = len(nodes_list) < total
            return {
                "schema": WORKING_GRAPH_SCHEMA,
                "label": WORKING_GRAPH_LABEL,
                "session_ref": session_ref,
                "nodes": nodes_list,
                "truncated_ids": ids_list,
                "truncated": is_trunc,
                "omitted_count": omitted_count,
            }

        def fits(wg_candidate: dict[str, Any], had_withheld: bool) -> bool:
            trial = dict(pack)
            trial["working_graph"] = wg_candidate
            trial["truncated"] = bool(fit_truncated or wg_candidate["truncated"])
            if had_withheld:
                trial["omitted_fields"] = [*base_omitted, _WG_OMITTED_KEY]
            section_bytes = _size(wg_candidate) if section_sizer is None else section_sizer(trial)
            return section_bytes <= WORKING_GRAPH_MAX_BYTES and sizer(trial) <= cap

        # A complete Markdown graph has no omission diagnostics or truncation
        # footer, so it can fit in less space than an incomplete candidate.
        complete_wg = make_wg([item for item, _ in redacted_nodes], [], 0)
        complete_withheld = any(withheld for _, withheld in redacted_nodes)
        if fits(complete_wg, complete_withheld):
            return complete_wg, False, complete_withheld

        minimal_wg = make_wg([], [], total)
        if not fits(minimal_wg, False):
            return None, False, False

        # Phase 1: greedily pack whole nodes in priority order.
        carried: list[dict[str, Any]] = []
        carried_withheld = False
        for idx, (item, item_withheld) in enumerate(redacted_nodes):
            rem = total - (idx + 1)
            next_withheld = carried_withheld or item_withheld
            candidate = make_wg([*carried, item], [], rem)
            if fits(candidate, next_withheld):
                carried.append(item)
                carried_withheld = next_withheld
            else:
                break

        # Phase 2: pack as many complete IDs as fit into truncated_ids; rest go to omitted_count.
        kept_ids: list[str] = []
        remaining_ids = all_ids[len(carried) :]
        for idx, node_id in enumerate(remaining_ids):
            omitted_after = len(remaining_ids) - (idx + 1)
            candidate = make_wg(carried, [*kept_ids, node_id], omitted_after)
            if fits(candidate, carried_withheld):
                kept_ids.append(node_id)
            else:
                break

        final_omitted_count = total - len(carried) - len(kept_ids)
        final_wg = make_wg(carried, kept_ids, final_omitted_count)
        return final_wg, bool(final_wg["truncated"]), carried_withheld

    # -- handoff parts ----------------------------------------------------------

    @staticmethod
    def _files(turns: Sequence[Turn]) -> list[str]:
        seen: list[str] = []
        for turn in turns:
            for call in turn.tool_calls:
                if not _EDIT_TOOL.search(call.get("name", "")):
                    continue
                for match in _PATHLIKE.findall(call.get("summary", "")):
                    # safe_text applies the full redact() (home-directory names included).
                    cleaned, withheld = safe_text(match, 300)
                    if not withheld and cleaned not in seen:
                        seen.append(cleaned)
                    if len(seen) >= MAX_FILES:
                        return seen
        return seen

    @staticmethod
    def _sentences(turns: Sequence[Turn], pattern: re.Pattern[str]) -> list[str]:
        found: list[str] = []
        for turn in turns:
            text, withheld = safe_text(turn.text)
            if withheld or turn.withheld:
                continue
            for sentence in _SENTENCE.findall(text):
                if pattern.search(sentence):
                    item = sentence.strip()[:ITEM_CHARS]
                    if item not in found:
                        found.append(item)
        return found[-MAX_ITEMS:]

    @staticmethod
    def _questions(turns: Sequence[Turn]) -> list[str]:
        found: list[str] = []
        for turn in turns:
            text, withheld = safe_text(turn.text)
            if withheld or turn.withheld:
                continue
            for sentence in _SENTENCE.findall(text):
                item = sentence.strip()
                if item.endswith("?") and item[:ITEM_CHARS] not in found:
                    found.append(item[:ITEM_CHARS])
        return found[-MAX_ITEMS:]

    @staticmethod
    def _fit(
        pack: dict[str, Any],
        cap: int,
        omitted: set[str],
        *,
        sizer: Callable[[Mapping[str, Any]], int] | None = None,
    ) -> bool:
        """Trim to ``cap`` bytes: recent turns, then files, then the model part.

        ``files`` and ``evidence_refs`` stay aligned with what remains. Refs are the
        turn refs still in ``recent_turns`` (``app:session@offset``), never new text.
        """

        measure = _size if sizer is None else sizer
        system = pack["system"]
        truncated = False

        def sync() -> None:
            system["files"] = list(system["files_touched"])
            system["evidence_refs"] = [turn["ref"] for turn in system["recent_turns"]]

        while measure(pack) > cap and system["recent_turns"]:
            system["recent_turns"].pop(0)
            sync()
            omitted.add("recent_turns")
            truncated = True
        while measure(pack) > cap and system["files_touched"]:
            system["files_touched"].pop()
            sync()
            omitted.add("files_touched")
            omitted.add("files")
            truncated = True
        if measure(pack) > cap and "model_summarized" in pack:
            del pack["model_summarized"]
            omitted.add("model_summarized")
            truncated = True
        for key in ("decisions", "open_questions"):
            while measure(pack) > cap and system[key]:
                system[key].pop(0)
                omitted.add(key)
                truncated = True
        if measure(pack) > cap:
            if sizer is None:
                shortened = system["goal"][: max(0, len(system["goal"]) - (_size(pack) - cap))]
                if shortened != system["goal"]:
                    system["goal"] = shortened
                    omitted.add("goal")
                truncated = True
            else:
                goal_text_val = system["goal"]
                if goal_text_val:
                    lo, hi = 0, len(goal_text_val)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        system["goal"] = goal_text_val[:mid]
                        if measure(pack) <= cap:
                            lo = mid
                        else:
                            hi = mid - 1
                    system["goal"] = goal_text_val[:lo]
                    if system["goal"] != goal_text_val:
                        omitted.add("goal")
                        truncated = True
        return truncated


def render_working_graph_markdown(graph: Mapping[str, Any], *, followed_by_footer: bool) -> str:
    lines = ["## Working graph", "", graph["label"], ""]
    for node in graph["nodes"]:
        status_part = f" ({node['status']})" if node["status"] != "open" else ""
        lines.append(f"- [{node['type']}{status_part}] `{node['id']}`: {node['text']}")
    if graph["truncated"]:
        if graph["truncated_ids"]:
            ids = ", ".join(f"`{node_id}`" for node_id in graph["truncated_ids"])
            lines.append(f"Truncated IDs: {ids}")
        lines.append(f"Omitted count: {graph['omitted_count']}")
    body = "\n".join(lines).rstrip()
    return body + ("\n\n" if followed_by_footer else "\n")


def render_markdown(pack: Mapping[str, Any]) -> str:
    """A handoff pack as Markdown to paste into another agent."""

    system = pack["system"]
    source = pack["source"]
    lines = [
        f"> {pack['notice']}",
        "",
        f"# Handoff: {source['app']} session {source['session_id']}",
        "",
        f"{system['label']}",
        "",
        f"- turns: {source['turns']} (updated {source['updated_at'] or 'unknown'})",
    ]
    if source.get("cwd"):
        lines.append(f"- cwd: {source['cwd']}")
    for field, reason in pack.get("source_omissions", {}).items():
        lines.append(f"- Source omitted: {field} ({reason})")
    if "working_omitted" in pack:
        lines.append(f"- Working graph omitted: {pack['working_omitted']}")
    lines += ["", "## Goal", "", system["goal"] or "(no user message)", ""]
    for title, key in (
        ("Files touched", "files_touched"),
        ("Decisions (heuristic)", "decisions"),
        ("Open questions (heuristic)", "open_questions"),
    ):
        if system[key]:
            lines += [f"## {title}", "", *(f"- {item}" for item in system[key]), ""]
    if "model_summarized" in pack:
        part = pack["model_summarized"]
        lines += ["## Summary", "", part["label"], "", part["summary"], ""]
    lines += ["## Recent turns", ""]
    for turn in system["recent_turns"]:
        lines += [f"**{turn['role']}** `{turn['ref']}`", "", turn["text"], ""]
    truncated = bool(pack.get("truncated"))
    if "working_graph" in pack:
        graph = render_working_graph_markdown(pack["working_graph"], followed_by_footer=truncated)
        lines.append(graph.removesuffix("\n"))
    if truncated:
        lines.append("_(truncated to the size cap)_")
    return "\n".join(lines).rstrip() + "\n"
