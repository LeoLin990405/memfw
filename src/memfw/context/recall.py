"""The optional ``recall`` context slot (ADR-engine-02): verbatim-prefix cards.

The composition root (``memfw.runtime``) injects a ``RecallFeed`` backed by
``Runtime.recall_query`` (two_stage) so this L3 package stays decoupled from
``memfw.recall`` and ``memfw.runtime``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from memfw.ports.context import (
    ITEM_LABEL_CHARS,
    ITEM_MAX_REFS,
    ITEM_TEXT_CHARS,
    MAX_METERING_SLOT_IDS,
    AttrValue,
    ContextItem,
    ContextSlot,
    SlotRequest,
)
from memfw.ports.types import PATH_REF_RE

from .slots import RECALL_SLOT, cut_items, truncate_attr_str

#: Canonical keys required in every recall card's ``attrs`` mapping.
RECALL_CARD_ATTR_KEYS: tuple[str, ...] = (
    "source",
    "at",
    "epistemic",
    "stale",
    "disputed",
    "score",
)


@dataclass(frozen=True, slots=True)
class RecallCard:
    """One recall hit projected into card form (verbatim prefix, never rewritten)."""

    item_id: str
    label: str
    text: str
    refs: tuple[str, ...]
    attrs: Mapping[str, AttrValue]


#: ``(query, policy) -> ordered RecallCard sequence`` injected by ``memfw.runtime``.
RecallFeed = Callable[[str, str], Sequence[RecallCard]]


@dataclass(frozen=True, slots=True)
class RecallSlotProvider:
    """The optional ``recall`` slot provider (``ContextSlotProvider``)."""

    feed: RecallFeed
    name: str = RECALL_SLOT

    def build(self, request: SlotRequest) -> ContextSlot:
        query = (request.query or "").strip()
        if not query:
            return ContextSlot(name=self.name, entries=(), used_tokens_est=0)
        items: list[ContextItem] = []
        seen: set[str] = set()
        for card in self.feed(query, request.policy):
            item_id = card.item_id
            if not item_id or item_id in seen or not PATH_REF_RE.fullmatch(item_id):
                continue
            seen.add(item_id)
            refs = tuple(
                ref for ref in card.refs if isinstance(ref, str) and PATH_REF_RE.fullmatch(ref)
            )[:ITEM_MAX_REFS]
            attrs: dict[str, AttrValue] = {}
            for key in RECALL_CARD_ATTR_KEYS:
                val = card.attrs.get(key)
                attrs[key] = truncate_attr_str(val) if isinstance(val, str) else val
            items.append(
                ContextItem.build(
                    "card",
                    item_id,
                    label=card.label[:ITEM_LABEL_CHARS],
                    text=card.text[:ITEM_TEXT_CHARS],
                    count=None,
                    refs=refs,
                    attrs=attrs,
                )
            )
        return cut_items(
            self.name, items, request.limit_tokens, max_items=MAX_METERING_SLOT_IDS
        )


__all__ = [
    "RECALL_CARD_ATTR_KEYS",
    "RecallCard",
    "RecallFeed",
    "RecallSlotProvider",
]
