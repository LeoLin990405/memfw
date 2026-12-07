"""Privacy annotation for a handoff pack.

``build_pack`` stays byte-identical when ``privacy.missing_default_unified`` is
off. When it is on (the default), citations are ``mem:<id>`` tokens from the
original turn text (not the task or other non-turn fields). A remote clearance
drops memories it may not read. Their bodies are removed from turn text before
the pack cuts it, and again from the rendered JSON and Markdown. No vault, or
an unreadable switch, fails closed (on).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from memfw.core.errors import MemfwError
from memfw.core.privacy_snapshot import privacy_inputs
from memfw.core.repository import Repository
from memfw.history.transcripts import safe_text
from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    admits,
    inherited_privacy,
    parse_clearance,
    unified_read_level,
)

from .pack import HandoffError, json_size, render_json, render_markdown, trim_bytes
from .schema import EXIT_USAGE, GOAL_BYTES, MIN_BYTES, TURN_BYTES
from .source import StoredSession

# Same variable ``resolve_settings`` reads. Duplicated so this L3 module does not
# import ``memfw.runtime`` (L4).
_CLEARANCE_ENV = "MEMFW_MCP_CLEARANCE"

_MEM_REF = re.compile(r"mem:([A-Za-z0-9][A-Za-z0-9_-]{0,127})")
_MIN_BODY = 8
_WINDOW = 16
_STORABLE = frozenset({"public", "shared", "local-private"})


class _Resolved(NamedTuple):
    included: list[dict[str, str]]
    withheld: list[str]
    withheld_levels: list[str]
    short_withheld: bool


def lineage_enabled(vault: Path | None) -> bool:
    """Whether handoff lineage fields are on for ``vault`` (fail closed)."""

    return _switch(vault)[0]


def turn_citation_text(session: StoredSession) -> str:
    """Turn text that can cite a memory, before ``--recent`` or truncation.

    Citations are read from every stored turn. ``recent_turns`` still stops at
    ``TAIL_ROWS``. The goal's task file is not turn text and is not included.
    """

    cited = session.citations.strip()
    if cited:
        blob = cited
    else:
        parts = [turn.text for turn in session.tail if turn.text]
        blob = "\n".join(parts)
    first = session.first_user.strip()
    if first and first not in blob:
        return f"{first}\n{blob}" if blob else first
    return blob


def reserving_measure(
    measure: Callable[[dict[str, Any]], int],
) -> Callable[[dict[str, Any]], int]:
    """Measure ``pack`` as if empty ``memories`` and ``privacy`` were already there."""

    def inner(pack: dict[str, Any]) -> int:
        if "privacy" in pack and "memories" in pack:
            return measure(pack)
        pack["memories"] = []
        pack["privacy"] = "local-private"
        try:
            return measure(pack)
        finally:
            pack.pop("memories", None)
            pack.pop("privacy", None)

    return inner


def scrub_plan(
    citation_text: str, vault: Path | None
) -> tuple[Callable[[str], str] | None, list[str]]:
    """``(rewrite, withheld bodies)`` from original turn text. No rewrite if none."""

    enabled, repository, legacy = _switch(vault)
    if not enabled or repository is None:
        return None, []
    resolved = _resolve(citation_text, repository, legacy)
    needles = _needles(resolved.withheld)
    grams = _grams(resolved.withheld)
    if not needles and not grams:
        return None, list(resolved.withheld)

    def rewrite(text: str) -> str:
        return _mask_window_text(_mask(text, needles), grams)

    return rewrite, list(resolved.withheld)


def annotate_pack(
    pack: dict[str, Any],
    vault: Path | None,
    *,
    citation_text: str | None = None,
    measure: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any]:
    """Return ``pack`` with lineage fields, or the same object when the switch is off.

    ``citation_text`` is the original turn text. ``None`` keeps the previous
    scan of the built pack (a ``mem:`` token in the goal still counts).
    """

    enabled, repository, legacy = _switch(vault)
    if not enabled:
        return pack
    blob = json.dumps(pack, ensure_ascii=False) if citation_text is None else citation_text
    resolved = (
        _resolve(blob, repository, legacy)
        if repository is not None
        else _Resolved([], [], [], False)
    )
    cited = citation_text is not None
    needles = _needles(resolved.withheld)
    if needles:
        _redact(pack, needles)
    included = resolved.included
    included.sort(key=lambda item: item["id"])
    pack["memories"] = included
    if needles:
        # An admitted body can quote a withheld one. Scrub after it is attached.
        _redact(pack, needles)
    grams = _grams(resolved.withheld)
    window_hit = bool(grams) and _mask_windows_in(pack, grams)
    forced = resolved.short_withheld or _leaks(pack, needles) or window_hit
    pack["privacy"] = _label(
        included, resolved.withheld_levels, cited=cited, forced=forced
    )
    _budget(
        pack,
        pack.get("max_bytes"),
        measure or json_size,
        included,
        resolved.withheld_levels,
        cited=cited,
        forced=forced,
    )
    return pack


def finish_rendered(
    pack: dict[str, Any],
    bodies: list[str],
    *,
    cap: int,
    measure: Callable[[dict[str, Any]], int],
    render: Callable[[dict[str, Any]], str],
) -> str:
    """Rendered pack. A leftover withheld window forces ``local-private``."""

    grams = _grams(bodies)
    if grams and (
        _has_window(render_json(pack), grams) or _has_window(render_markdown(pack), grams)
    ):
        _mask_windows_in(pack, grams)
        pack["privacy"] = "local-private"
        _shrink_forced(pack, cap, measure)
    body = render(pack)
    if grams and _has_window(body, grams):
        pack["privacy"] = "local-private"
        _shrink_forced(pack, cap, measure)
        body = _mask_window_text(render(pack), grams)
    return body


def _switch(vault: Path | None) -> tuple[bool, Repository | None, str]:
    if vault is None:
        return True, None, LEGACY_PRIVACY_FALLBACK
    try:
        repository = Repository(vault)
        return (
            repository.privacy_missing_unified(),
            repository,
            repository.legacy_privacy_default(),
        )
    except (MemfwError, OSError, ValueError, TypeError):
        return True, None, LEGACY_PRIVACY_FALLBACK


def _resolve(blob: str, repository: Repository, legacy: str) -> _Resolved:
    clearance = parse_clearance(os.environ.get(_CLEARANCE_ENV))
    included: list[dict[str, str]] = []
    withheld: list[str] = []
    withheld_levels: list[str] = []
    short_withheld = False
    seen: set[str] = set()
    for memory_id in _MEM_REF.findall(blob):
        if memory_id in seen:
            continue
        seen.add(memory_id)
        try:
            document = repository.get(memory_id)
        except MemfwError:
            continue
        raw, present = privacy_inputs(document)
        level = unified_read_level(
            raw,
            document.tags,
            present=present,
            legacy=legacy,
            sensitivity=document.top_level_sensitivity,
            unified=True,
        )
        body = document.body or ""
        if level not in _STORABLE or not admits(clearance, level):
            withheld_levels.append(level if level in _STORABLE else "local-private")
            if len(body.strip()) >= _MIN_BODY:
                withheld.append(body)
            else:
                short_withheld = True
            continue
        title, _title_secret = safe_text(document.title or "")
        shown, _body_secret = safe_text(body)
        included.append(
            {"id": document.id, "privacy": level, "title": title, "body": shown}
        )
    return _Resolved(included, withheld, withheld_levels, short_withheld)


def _label(
    included: list[dict[str, str]],
    withheld_levels: list[str],
    *,
    cited: bool,
    forced: bool,
) -> str:
    if forced:
        return "local-private"
    # A fully scrubbed citation does not change the level. Privacy is the
    # strictest level actually included. No included entry is local-private.
    del cited, withheld_levels
    return inherited_privacy(item["privacy"] for item in included)


def _budget(
    pack: dict[str, Any],
    cap: Any,
    measure: Callable[[dict[str, Any]], int],
    included: list[dict[str, str]],
    withheld_levels: list[str],
    *,
    cited: bool,
    forced: bool,
) -> None:
    if not isinstance(cap, int):
        return
    # Callers that pass a cap below MIN_BYTES still pop keys (historical annotate_pack).
    if cap < MIN_BYTES:
        if json_size(pack) > cap:
            pack.pop("memories", None)
            if json_size(pack) > cap and not forced:
                pack.pop("privacy", None)
        return
    while measure(pack) > cap and included:
        included.pop()
        pack["memories"] = included
        pack["privacy"] = _label(
            included, withheld_levels, cited=cited, forced=forced
        )
    if measure(pack) > cap:
        raise HandoffError(
            EXIT_USAGE, "pack_too_large", f"the pack does not fit in {cap} bytes"
        )


def _shrink_forced(
    pack: dict[str, Any], cap: int, measure: Callable[[dict[str, Any]], int]
) -> None:
    memories = pack.get("memories")
    if not isinstance(memories, list):
        pack["memories"] = []
        memories = pack["memories"]
    while measure(pack) > cap and memories:
        memories.pop()
    if measure(pack) > cap:
        raise HandoffError(
            EXIT_USAGE, "pack_too_large", f"the pack does not fit in {cap} bytes"
        )


def _needles(bodies: list[str]) -> list[str]:
    """Longest first. Include the turn and goal cuts ``build_pack`` already applied."""

    found: list[str] = []
    seen: set[str] = set()
    for body in bodies:
        for piece in (body, trim_bytes(body, GOAL_BYTES), trim_bytes(body, TURN_BYTES)):
            if len(piece.strip()) < _MIN_BODY or piece in seen:
                continue
            seen.add(piece)
            found.append(piece)
    found.sort(key=len, reverse=True)
    return found


def _grams(bodies: list[str]) -> set[str]:
    found: set[str] = set()
    for body in bodies:
        text = body.strip()
        if len(text) < _WINDOW:
            continue
        found.update(text[index : index + _WINDOW] for index in range(len(text) - _WINDOW + 1))
    return found


def _redact(value: Any, needles: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if isinstance(item, str):
                value[key] = _mask(item, needles)
            else:
                _redact(item, needles)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str):
                value[index] = _mask(item, needles)
            else:
                _redact(item, needles)


def _mask(text: str, needles: list[str]) -> str:
    for needle in needles:
        if needle in text:
            text = text.replace(needle, "[withheld]")
    return text


def _mask_windows_in(value: Any, grams: set[str]) -> bool:
    changed = False
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if isinstance(item, str):
                masked = _mask_window_text(item, grams)
                if masked != item:
                    value[key] = masked
                    changed = True
            elif _mask_windows_in(item, grams):
                changed = True
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str):
                masked = _mask_window_text(item, grams)
                if masked != item:
                    value[index] = masked
                    changed = True
            elif _mask_windows_in(item, grams):
                changed = True
    return changed


def _mask_window_text(text: str, grams: set[str]) -> str:
    if not grams or len(text) < _WINDOW:
        return text
    parts: list[str] = []
    index = 0
    limit = len(text)
    while index < limit:
        if index + _WINDOW <= limit and text[index : index + _WINDOW] in grams:
            end = index + _WINDOW
            while end < limit and text[end - _WINDOW + 1 : end + 1] in grams:
                end += 1
            parts.append("[withheld]")
            index = end
            continue
        parts.append(text[index])
        index += 1
    return "".join(parts)


def _has_window(text: str, grams: set[str]) -> bool:
    if not grams or len(text) < _WINDOW:
        return False
    last = len(text) - _WINDOW + 1
    return any(text[index : index + _WINDOW] in grams for index in range(last))


def _leaks(value: Any, needles: list[str]) -> bool:
    if not needles:
        return False
    if isinstance(value, str):
        return any(needle in value for needle in needles)
    if isinstance(value, dict):
        return any(_leaks(item, needles) for item in value.values())
    if isinstance(value, list):
        return any(_leaks(item, needles) for item in value)
    return False
