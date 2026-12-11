"""``working`` context slot provider (L3b, ADR-engine-04).

Layer L3-capability: depends only on ``memfw.ports`` and sibling ``memfw.context.slots``.
Never imports ``memfw.working`` or ``memfw.runtime``; the composition root
(``memfw.runtime``) injects a read-only ``WorkingNodesReader`` callable bound to the
caller's ``(app, session_ref)``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from memfw.ports.context import (
    ITEM_LABEL_CHARS,
    ITEM_MAX_REFS,
    ITEM_TEXT_CHARS,
    ContextItem,
    ContextSlot,
    SlotRequest,
)
from memfw.ports.types import PATH_REF_RE
from memfw.ports.working import WorkingStoreError, order_nodes_for_context

from .slots import WORKING_SLOT, SlotUnavailable, cut_items

WorkingNodesReader = Callable[[], Sequence[Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class WorkingSlotProvider:
    """Builds the ``working`` context slot from a session's visible working graph nodes."""

    read_nodes: WorkingNodesReader
    name: str = WORKING_SLOT

    def build(self, request: SlotRequest) -> ContextSlot:
        try:
            raw_nodes = self.read_nodes()
        except WorkingStoreError as exc:
            raise SlotUnavailable("working graph unavailable") from exc

        items: list[ContextItem] = []
        for node in order_nodes_for_context(raw_nodes):
            node_id = str(node.get("id", ""))
            node_type = str(node.get("type", ""))
            if not node_id or not node_type:
                continue
            status = str(node.get("status", "open"))
            text = str(node.get("text", ""))
            label = node_type if status == "open" else f"{node_type} ({status})"
            raw_sources = node.get("source", ())
            refs = tuple(
                ref for ref in raw_sources if isinstance(ref, str) and PATH_REF_RE.fullmatch(ref)
            )[:ITEM_MAX_REFS]
            items.append(
                ContextItem.build(
                    node_type,
                    f"working:{node_id}",
                    label=label[:ITEM_LABEL_CHARS],
                    text=text[:ITEM_TEXT_CHARS],
                    count=None,
                    refs=refs,
                )
            )
        return cut_items(self.name, items, request.limit_tokens)


__all__ = [
    "WorkingNodesReader",
    "WorkingSlotProvider",
]
