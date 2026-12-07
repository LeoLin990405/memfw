"""Advisory closing writeback suggestions and generator registry (ADR-engine-02).

``phase="closing"`` never writes the vault, event log or candidate directories.
It asks registered ``WritebackGenerator`` objects in order which one applies
and wraps the chosen generator's suggestions in the fixed ``memfw-writeback/1``
envelope (``advisory: true``). Follow-up changes such as
``add-session-working-graph`` register an additional generator ahead of
``free`` without changing the closing envelope.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Protocol, runtime_checkable

from memfw.ports.context import MAX_CLOSING_CITED_IDS
from memfw.ports.refs import (
    WIKI_RECORD_PREFIX,
    canonical_ref,
    normalize_object_ref,
    parse_attachment_ref,
    parse_memory_ref,
    parse_note_ref,
)
from memfw.ports.usage import APP_RULE, MEMORY_ID_RULE, SESSION_REF_RULE
from memfw.ports.working import (
    WRITEBACK_KIND_MAP,
    WorkingStoreError,
    WorkingTimeoutError,
    order_nodes_for_writeback,
)

WRITEBACK_SCHEMA: Final[str] = "memfw-writeback/1"
FREE_GENERATOR_NAME: Final[str] = "free"
WORKING_GENERATOR_NAME: Final[str] = "working"

_CONTROL_OR_SPACE_RE: Final[re.Pattern[str]] = re.compile(r"[\s\x00-\x1f\x7f]")
_MAX_EVIDENCE_REF_BYTES: Final[int] = 512
_EXP_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_WG_NODE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_TURN_NUM_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]{0,17})$")
_FILE_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^L([1-9][0-9]{0,8})(?:-([1-9][0-9]{0,8}))?$")

_FREE_SUGGESTION_TEMPLATES: Final[tuple[tuple[str, str], ...]] = (
    ("fact", "Review durable facts confirmed during this session and stage them if worth keeping."),
    (
        "experience",
        "Review reusable lessons or pitfalls observed in this session and stage them if useful.",
    ),
    ("decision", "Review architectural or workflow decisions made in this session and stage them."),
)


def _valid_file_ref(ref: str) -> bool:
    body = ref[5:]
    path_part, sep, frag = body.partition("#")
    if not path_part or path_part.startswith(("/", "~")) or "\\" in path_part:
        return False
    if any(part in ("", ".", "..") for part in path_part.split("/")):
        return False
    if sep:
        match = _FILE_LINE_RE.fullmatch(frag)
        if match is None:
            return False
        if match.group(2) is not None and int(match.group(2)) < int(match.group(1)):
            return False
    return True


def _valid_conversation_turn_ref(ref: str) -> bool:
    body = ref[len("conversation:") :]
    head, sep, turn = body.partition("#t")
    if not sep or not _TURN_NUM_RE.fullmatch(turn):
        return False
    app, slash, session = head.partition("/")
    if not slash or not APP_RULE.fullmatch(app) or not SESSION_REF_RULE.fullmatch(session):
        return False
    return ".." not in session


def _valid_wg_ref(ref: str) -> bool:
    body = ref[3:]
    session_ref, slash, node_id = body.partition("/")
    if not slash:
        return False
    return bool(SESSION_REF_RULE.fullmatch(session_ref) and _WG_NODE_ID_RE.fullmatch(node_id))


def to_evidence_ref(item_id: str) -> str | None:
    """Format a cited+used item id into a GLOSSARY REF-TABLE evidence ref, or ``None``.

    - ``task:*``, ``wiki:*``, ``concept:*`` and ``mem:wiki-*`` are excluded.
    - Bare vault memory ids are rewritten as ``mem:<id>``.
    - Prefixed refs are validated strictly against the GLOSSARY REF-TABLE grammar.
    """

    if type(item_id) is not str:
        return None
    ref = item_id.strip()
    if not ref or len(ref.encode("utf-8")) > _MAX_EVIDENCE_REF_BYTES:
        return None
    if _CONTROL_OR_SPACE_RE.search(ref):
        return None
    if ref.startswith(("task:", "wiki:", "concept:")):
        return None
    if MEMORY_ID_RULE.fullmatch(ref):
        if ref.startswith(WIKI_RECORD_PREFIX):
            return None
        return f"mem:{ref}"
    if ref.startswith("mem:"):
        parsed = parse_memory_ref(ref)
        if parsed is None or parsed[0].startswith(WIKI_RECORD_PREFIX):
            return None
        return ref if canonical_ref(ref) == ref else None
    if ref.startswith("kh:"):
        if parse_note_ref(ref) is None:
            return None
        return ref if canonical_ref(ref) == ref else None
    if ref.startswith("att:"):
        return ref if parse_attachment_ref(ref) is not None else None
    if ref.startswith("conv:"):
        return ref if normalize_object_ref(ref, context="conversation") is not None else None
    if ref.startswith("exp:"):
        return ref if _EXP_ID_RE.fullmatch(ref[4:]) else None
    if ref.startswith("file:"):
        return ref if _valid_file_ref(ref) else None
    if ref.startswith("wg:"):
        return ref if _valid_wg_ref(ref) else None
    if ref.startswith("conversation:"):
        return ref if _valid_conversation_turn_ref(ref) else None
    if ":" in ref and "@" in ref:
        return ref if normalize_object_ref(ref, context="conversation") is not None else None
    return None


@dataclass(frozen=True, slots=True)
class WritebackContext:
    """Inputs supplied to each registered ``WritebackGenerator``."""

    session_ref: str | None
    app: str
    cited_ids: tuple[str, ...]
    used_ids: tuple[str, ...]
    cited_basis: str
    now: datetime
    working_enabled: bool = False
    working_nodes_reader: Callable[[], Sequence[Mapping[str, Any]]] | None = None


@runtime_checkable
class WritebackGenerator(Protocol):
    """Produces advisory writeback suggestions for ``phase="closing"``."""

    def applicable(self, ctx: WritebackContext) -> bool:
        """Return True when this generator should handle ``ctx``."""
        ...

    def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
        """Return suggestion dicts (each with ``kind``, ``evidence``, ``tool``)."""
        ...


class FreeWritebackGenerator:
    """Default fallback generator: always applicable, fixed three advisory suggestions."""

    def applicable(self, ctx: WritebackContext) -> bool:
        del ctx
        return True

    def generate(self, ctx: WritebackContext) -> list[dict[str, Any]]:
        used_set = set(ctx.used_ids)
        evidence: list[str] = []
        seen: set[str] = set()
        for item_id in ctx.cited_ids:
            if item_id not in used_set:
                continue
            formatted = to_evidence_ref(item_id)
            if formatted is not None and formatted not in seen:
                seen.add(formatted)
                evidence.append(formatted)
        return [
            {
                "kind": kind,
                "hint": hint,
                "evidence": list(evidence),
                "tool": "memory_remember",
            }
            for kind, hint in _FREE_SUGGESTION_TEMPLATES
        ]


class WorkingWritebackGenerator:
    """Closing writeback generator backed by the session's working graph (ADR-engine-04)."""

    def applicable(self, ctx: WritebackContext) -> bool:
        return bool(ctx.working_enabled and ctx.session_ref is not None)

    def generate(self, ctx: WritebackContext) -> list[dict[str, Any]]:
        if ctx.working_nodes_reader is None or ctx.session_ref is None:
            return []
        try:
            raw_nodes = ctx.working_nodes_reader()
        except WorkingTimeoutError:
            raise
        except WorkingStoreError:
            return []
        suggestions: list[dict[str, Any]] = []
        for node in order_nodes_for_writeback(raw_nodes):
            node_id = str(node.get("id", ""))
            node_type = str(node.get("type", ""))
            if not node_id or node_type not in WRITEBACK_KIND_MAP:
                continue
            wg_ref = f"wg:{ctx.session_ref}/{node_id}"
            evidence = [str(ref) for ref in node.get("source", ()) if isinstance(ref, str)]
            if wg_ref not in evidence:
                evidence.append(wg_ref)
            suggestions.append(
                {
                    "kind": WRITEBACK_KIND_MAP[node_type],
                    "text": str(node.get("text", "")),
                    "evidence": evidence,
                    "node_id": node_id,
                    "tool": "memory_remember",
                }
            )
        return suggestions


_WORKING_GENERATOR = WorkingWritebackGenerator()
_FREE_GENERATOR = FreeWritebackGenerator()

#: Read-only registry of writeback generators; ``free`` is always last.
WRITEBACK_GENERATORS: Final[Mapping[str, WritebackGenerator]] = MappingProxyType(
    {
        WORKING_GENERATOR_NAME: _WORKING_GENERATOR,
        FREE_GENERATOR_NAME: _FREE_GENERATOR,
    }
)


def build_writeback(
    ctx: WritebackContext,
    generators: Mapping[str, WritebackGenerator] = WRITEBACK_GENERATORS,
) -> dict[str, Any]:
    """Select the first applicable generator and wrap its suggestions in the fixed envelope."""

    chosen_name = FREE_GENERATOR_NAME
    chosen_generator: WritebackGenerator = _FREE_GENERATOR
    for name, generator in generators.items():
        if generator.applicable(ctx):
            chosen_name = name
            chosen_generator = generator
            break
    suggestions = [dict(item) for item in chosen_generator.generate(ctx)]
    cited = list(ctx.cited_ids[:MAX_CLOSING_CITED_IDS])
    return {
        "schema": WRITEBACK_SCHEMA,
        "advisory": True,
        "generator": chosen_name,
        "cited_ids": cited,
        "cited_basis": ctx.cited_basis,
        "suggestions": suggestions,
    }


__all__ = [
    "FREE_GENERATOR_NAME",
    "WORKING_GENERATOR_NAME",
    "WRITEBACK_GENERATORS",
    "WRITEBACK_SCHEMA",
    "FreeWritebackGenerator",
    "WorkingWritebackGenerator",
    "WritebackContext",
    "WritebackGenerator",
    "build_writeback",
    "to_evidence_ref",
]
