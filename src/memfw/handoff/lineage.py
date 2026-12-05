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

from .pack import json_size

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
                continue
            included.append(
                {
                    "id": document.id,
                    "privacy": level,
                    "title": document.title,
                    "body": body,
                }
            )
    if withheld:
        _redact(pack, withheld)
    included.sort(key=lambda item: item["id"])
    pack["memories"] = included
    pack["privacy"] = inherited_privacy(item["privacy"] for item in included)
    cap = pack.get("max_bytes")
    if isinstance(cap, int) and json_size(pack) > cap:
        # The privacy field stays: the spec requires it. The memory list is derived.
        pack.pop("memories", None)
        if json_size(pack) > cap:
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


def _redact(value: Any, bodies: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if isinstance(item, str):
                value[key] = _mask(item, bodies)
            else:
                _redact(item, bodies)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str):
                value[index] = _mask(item, bodies)
            else:
                _redact(item, bodies)


def _mask(text: str, bodies: list[str]) -> str:
    for body in bodies:
        if body in text:
            text = text.replace(body, "[withheld]")
    return text
