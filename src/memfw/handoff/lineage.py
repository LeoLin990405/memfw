"""Privacy annotation for a handoff pack. Applied after ``build_pack``.

``build_pack`` stays byte-identical. This module adds ``privacy`` and
``memories`` only when ``privacy.missing_default_unified`` is on (the default).
A remote clearance drops memories it may not read, and their bodies are removed
from the pack text. No vault, or an unreadable switch, fails closed (on).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from memfw.core.errors import MemfwError
from memfw.core.repository import Repository
from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    admits,
    inherited_privacy,
    parse_clearance,
    unified_read_level,
)

from .pack import json_size, trim_bytes
from .schema import GOAL_BYTES, TURN_BYTES

# Same variable ``resolve_settings`` reads. Duplicated so this L3 module does not
# import ``memfw.runtime`` (L4).
_CLEARANCE_ENV = "MEMFW_MCP_CLEARANCE"

_MEM_REF = re.compile(r"mem:([A-Za-z0-9][A-Za-z0-9_-]{0,127})")
_MIN_BODY = 8
_STORABLE = frozenset({"public", "shared", "local-private"})


def annotate_pack(pack: dict[str, Any], vault: Path | None) -> dict[str, Any]:
    """Return ``pack`` with lineage fields, or the same object when the switch is off."""

    enabled, repository, legacy = _switch(vault)
    if not enabled:
        return pack
    clearance = parse_clearance(os.environ.get(_CLEARANCE_ENV))
    included: list[dict[str, str]] = []
    withheld: list[str] = []
    # A withheld body shorter than the scrub floor cannot be masked. The pack
    # is then local-private even when a longer public memory was included.
    short_withheld = False
    seen: set[str] = set()
    if repository is not None:
        for memory_id in _MEM_REF.findall(json.dumps(pack, ensure_ascii=False)):
            if memory_id in seen:
                continue
            seen.add(memory_id)
            try:
                document = repository.get(memory_id)
            except MemfwError:
                continue
            level = unified_read_level(
                document.privacy,
                document.tags,
                legacy=legacy,
                sensitivity=document.top_level_sensitivity,
                unified=True,
            )
            body = document.body or ""
            if level not in _STORABLE or not admits(clearance, level):
                if len(body.strip()) >= _MIN_BODY:
                    withheld.append(body)
                else:
                    short_withheld = True
                continue
            included.append(
                {
                    "id": document.id,
                    "privacy": level,
                    "title": document.title,
                    "body": body,
                }
            )
    needles = _needles(withheld)
    if needles:
        _redact(pack, needles)
    included.sort(key=lambda item: item["id"])
    pack["memories"] = included
    if needles:
        # An admitted body can quote a withheld one. Scrub after it is attached.
        _redact(pack, needles)
    forced_private = short_withheld or _leaks(pack, needles)
    if forced_private:
        # A trimmed quote survived, or a withheld body was too short to scrub.
        pack["privacy"] = "local-private"
    else:
        pack["privacy"] = inherited_privacy(item["privacy"] for item in included)
    cap = pack.get("max_bytes")
    if isinstance(cap, int) and json_size(pack) > cap:
        # The memory list is derived. A forced local-private label stays: dropping
        # it would leave an unscubbed body in a pack that no longer says so.
        pack.pop("memories", None)
        if json_size(pack) > cap and not forced_private:
            pack.pop("privacy", None)
    return pack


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
