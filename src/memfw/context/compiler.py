"""Graded Detail Context Compiler & Prompt-Cache-Friendly Ordering (L3 capability).

Inspired by Mirabase's Graded Detail Compilation, this module compiles ranked
context candidates into a token-budgeted pack with three properties:

1. **Prompt-Cache-Friendly Source Ordering** (``cache_friendly_order=True``):
   places slow-changing authoritative prefixes (``anchor`` -> ``core`` ->
   ``memory`` -> ``wiki``) ahead of volatile tails (``notes`` ->
   ``conversations`` -> ``changes``), maximizing LLM KV-cache prefix reuse.
2. **Three-Tier Graded Detail** (``graded_detail=True``): allocates budget across
   ``full`` (top items), ``excerpt`` (query-focused +-1 paragraph window), and
   ``pointer`` (compact one-line ``id@v<ver>: <summary>``) instead of abruptly
   dropping tail evidence.
3. **Explicit Staleness / Supersession Annotation**: superseded or older items
   remain explicitly tagged with ``newer_source="older than [cM]"`` rather than
   being silently dropped or misrepresented as current truth.

Stdlib + ``memfw.context.core.estimate_tokens`` only (strict L3 layer purity).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from .core import estimate_tokens

#: Deterministic source stability order for prompt-cache prefix stability.
SOURCE_ORDER_RANK: Final[dict[str, int]] = {
    "anchor": 0,
    "core": 1,
    "memory": 2,
    "wiki": 3,
    "notes": 4,
    "conversations": 5,
    "changes": 6,
}

STABLE_PREFIX_SOURCES: Final[frozenset[str]] = frozenset({"anchor", "core", "memory", "wiki"})

DEFAULT_FULL_SLOTS: Final[int] = 2
DEFAULT_EXCERPT_SLOTS: Final[int] = 3
POINTER_SUMMARY_MAX_CHARS: Final[int] = 120
EXCERPT_MAX_CHARS: Final[int] = 600

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


@dataclass(frozen=True, slots=True)
class CompilableItem:
    """One candidate piece of context to be compiled into a budgeted pack."""

    id: str
    title: str
    text: str
    source_kind: str = "memory"
    version: int = 1
    relevance: float = 0.0
    topic_key: str | None = None
    superseded_by: str | None = None
    updated_at: str | None = None
    stale: bool = False
    citation_ref: str | None = None


@dataclass(frozen=True, slots=True)
class CompiledItem:
    """One compiled entry inside a :class:`CompiledContextPack`."""

    cite: str
    id: str
    title: str
    source_kind: str
    version: int
    detail_tier: str
    text: str
    tokens_est: int
    citation_ref: str
    newer_source: str | None = None
    stale: bool = False

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "cite": self.cite,
            "id": self.id,
            "title": self.title,
            "source_kind": self.source_kind,
            "version": self.version,
            "detail_tier": self.detail_tier,
            "text": self.text,
            "tokens_est": self.tokens_est,
            "citation_ref": self.citation_ref,
        }
        if self.newer_source is not None:
            row["newer_source"] = self.newer_source
        if self.stale:
            row["stale"] = True
        return row


@dataclass(frozen=True, slots=True)
class CompiledContextPack:
    """Result of :func:`compile_graded_context`."""

    order_policy: str
    graded_detail: bool
    budget_tokens: int
    total_tokens_est: int
    items: tuple[CompiledItem, ...]
    dropped_ids: tuple[str, ...]
    tier_counts: dict[str, int]
    stale_annotations: dict[str, str]
    prefix_fingerprint: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "order_policy": self.order_policy,
            "graded_detail": self.graded_detail,
            "budget_tokens": self.budget_tokens,
            "total_tokens_est": self.total_tokens_est,
            "items": [item.as_dict() for item in self.items],
            "dropped_ids": list(self.dropped_ids),
            "tier_counts": dict(self.tier_counts),
            "stale_annotations": dict(self.stale_annotations),
            "prefix_fingerprint": self.prefix_fingerprint,
        }


def _query_terms(query: str) -> set[str]:
    """Extract normalized ASCII tokens and CJK bigrams/unigrams from ``query``."""

    terms: set[str] = set()
    lowered = query.lower()
    for match in _ASCII_TOKEN_RE.findall(lowered):
        terms.add(match)
    for run in _CJK_RUN_RE.findall(query):
        if len(run) == 1:
            terms.add(run)
        else:
            for idx in range(len(run) - 1):
                terms.add(run[idx : idx + 2])
    return terms


def _paragraph_score(paragraph: str, terms: set[str]) -> int:
    if not terms:
        return 0
    lowered = paragraph.lower()
    return sum(1 for term in terms if term in lowered)


def build_focused_excerpt(text: str, query: str = "", *, max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """Return a +-1 paragraph focused excerpt around the best matching paragraph."""

    cleaned = text.strip()
    if not cleaned:
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if len(paragraphs) <= 1:
        if len(cleaned) <= max_chars:
            return cleaned
        return cleaned[: max(1, max_chars - 3)].rstrip() + "..."

    terms = _query_terms(query)
    best_idx = 0
    best_score = -1
    if terms:
        for idx, para in enumerate(paragraphs):
            score = _paragraph_score(para, terms)
            if score > best_score:
                best_score = score
                best_idx = idx

    start = max(0, best_idx - 1)
    end = min(len(paragraphs), best_idx + 2)
    window = "\n\n".join(paragraphs[start:end])
    if len(window) <= max_chars:
        return window
    # Fall back to the focal paragraph alone if +-1 exceeds max_chars.
    focal = paragraphs[best_idx]
    if len(focal) <= max_chars:
        return focal
    return focal[: max(1, max_chars - 3)].rstrip() + "..."


def build_pointer_line(
    item: CompilableItem, *, max_summary_chars: int = POINTER_SUMMARY_MAX_CHARS
) -> str:
    """Render a compact single-line pointer ``<id>@v<ver>: <one-line summary>``."""

    first_line = ""
    for raw_line in item.text.splitlines():
        stripped = raw_line.strip()
        if stripped:
            first_line = stripped
            break
    summary_source = item.title.strip() or first_line or "(empty)"
    if first_line and item.title.strip() and first_line.lower() != item.title.strip().lower():
        summary_source = f"{item.title.strip()} — {first_line}"
    summary = re.sub(r"\s+", " ", summary_source).strip()
    if len(summary) > max_summary_chars:
        summary = summary[: max(1, max_summary_chars - 3)].rstrip() + "..."
    return f"{item.id}@v{item.version}: {summary}"


def _source_rank(source_kind: str) -> int:
    return SOURCE_ORDER_RANK.get(source_kind.strip().lower(), len(SOURCE_ORDER_RANK))


def _sort_items(
    items: Sequence[CompilableItem], *, cache_friendly_order: bool
) -> list[CompilableItem]:
    if cache_friendly_order:
        return sorted(
            items,
            key=lambda it: (_source_rank(it.source_kind), -float(it.relevance), it.id),
        )
    return sorted(
        items,
        key=lambda it: (-float(it.relevance), _source_rank(it.source_kind), it.id),
    )


def _detect_supersession(
    ordered: Sequence[tuple[str, CompilableItem]],
) -> dict[str, str]:
    """Return ``{item_id: "older than [cM]"}`` for superseded items in ``ordered``."""

    cite_by_id: dict[str, str] = {item.id: cite for cite, item in ordered}
    by_topic: dict[str, list[tuple[str, CompilableItem]]] = {}
    for cite, item in ordered:
        if item.topic_key:
            by_topic.setdefault(item.topic_key, []).append((cite, item))

    best_for_topic: dict[str, tuple[str, CompilableItem]] = {}
    for topic, group in by_topic.items():
        if len(group) < 2:
            continue
        winner_pair = max(
            group,
            key=lambda pair: (
                0 if pair[1].stale else 1,
                pair[1].version,
                pair[1].updated_at or "",
                pair[1].id,
            ),
        )
        best_for_topic[topic] = winner_pair

    annotations: dict[str, str] = {}
    for _cite, item in ordered:
        if (
            item.superseded_by
            and item.superseded_by in cite_by_id
            and item.superseded_by != item.id
        ):
            annotations[item.id] = f"older than [{cite_by_id[item.superseded_by]}]"
            continue
        if item.topic_key and item.topic_key in best_for_topic:
            winner_cite, winner_item = best_for_topic[item.topic_key]
            if winner_item.id != item.id and (
                (not winner_item.stale and item.stale)
                or winner_item.version > item.version
                or (
                    winner_item.version == item.version
                    and (winner_item.updated_at or "") > (item.updated_at or "")
                )
            ):
                annotations[item.id] = f"older than [{winner_cite}]"
    return annotations


def _prefix_fingerprint(items: Sequence[CompiledItem]) -> str:
    """Hash stable-prefix items (``anchor``/``core``/``memory``/``wiki``) for cache diagnostics."""

    prefix_rows = [
        [it.id, it.version, it.detail_tier, it.source_kind, it.text]
        for it in items
        if it.source_kind.strip().lower() in STABLE_PREFIX_SOURCES
    ]
    encoded = json.dumps(prefix_rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def compile_graded_context(
    items: Sequence[CompilableItem],
    *,
    budget_tokens: int = 2000,
    query: str = "",
    graded_detail: bool = True,
    cache_friendly_order: bool = True,
    full_slots: int = DEFAULT_FULL_SLOTS,
    excerpt_slots: int = DEFAULT_EXCERPT_SLOTS,
) -> CompiledContextPack:
    """Compile ``items`` under ``budget_tokens`` with optional graded detail and cache ordering."""

    budget = max(1, int(budget_tokens))
    ordered = _sort_items(items, cache_friendly_order=cache_friendly_order)

    # Rank items by relevance to decide which ones deserve higher detail tiers
    # even when prompt-cache ordering places volatile high-relevance items later.
    relevance_order = sorted(
        range(len(ordered)),
        key=lambda idx: (
            -float(ordered[idx].relevance),
            _source_rank(ordered[idx].source_kind),
            ordered[idx].id,
        ),
    )
    desired_tier_by_idx: dict[int, str] = {}
    if graded_detail:
        for rank_pos, idx in enumerate(relevance_order):
            if rank_pos < max(0, full_slots):
                desired_tier_by_idx[idx] = "full"
            elif rank_pos < max(0, full_slots) + max(0, excerpt_slots):
                desired_tier_by_idx[idx] = "excerpt"
            else:
                desired_tier_by_idx[idx] = "pointer"
    else:
        for idx in range(len(ordered)):
            desired_tier_by_idx[idx] = "full"

    # Allocate budget in relevance priority order so high-value items never get
    # starved by long low-priority prefix entries, then emit in final display order.
    chosen_text: dict[int, tuple[str, str, int]] = {}
    used_tokens = 0

    for idx in relevance_order:
        item = ordered[idx]
        desired = desired_tier_by_idx[idx]
        candidates: list[tuple[str, str]] = []
        full_text = item.text.strip()
        excerpt_text = build_focused_excerpt(item.text, query)
        pointer_text = build_pointer_line(item)

        if desired == "full":
            candidates = [("full", full_text), ("excerpt", excerpt_text), ("pointer", pointer_text)]
        elif desired == "excerpt":
            candidates = [("excerpt", excerpt_text), ("pointer", pointer_text)]
        else:
            candidates = [("pointer", pointer_text)]

        remaining = budget - used_tokens
        placed = False
        for tier, text in candidates:
            tok = estimate_tokens(len(text))
            if tok <= remaining:
                chosen_text[idx] = (tier, text, tok)
                used_tokens += tok
                placed = True
                break
        if not placed and not graded_detail and remaining > 0 and full_text:
            # Non-graded fallback mirrors hard prefix cut within remaining budget.
            cut_text = full_text[: remaining * 4]
            tok = estimate_tokens(len(cut_text))
            if cut_text and tok <= remaining:
                chosen_text[idx] = ("full", cut_text, tok)
                used_tokens += tok

    kept_pairs: list[tuple[str, CompilableItem, str, str, int]] = []
    dropped_ids: list[str] = []
    cite_num = 1
    for idx, item in enumerate(ordered):
        if idx not in chosen_text:
            dropped_ids.append(item.id)
            continue
        tier, text, tok = chosen_text[idx]
        kept_pairs.append((f"c{cite_num}", item, tier, text, tok))
        cite_num += 1

    annotations = _detect_supersession([(cite, item) for cite, item, _, _, _ in kept_pairs])

    tier_counts = {"full": 0, "excerpt": 0, "pointer": 0}
    compiled_items: list[CompiledItem] = []
    for cite, item, tier, text, tok in kept_pairs:
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
        citation_ref = item.citation_ref or f"{item.source_kind}:{item.id}@v{item.version}"
        newer = annotations.get(item.id)
        compiled_items.append(
            CompiledItem(
                cite=cite,
                id=item.id,
                title=item.title,
                source_kind=item.source_kind,
                version=item.version,
                detail_tier=tier,
                text=text,
                tokens_est=tok,
                citation_ref=citation_ref,
                newer_source=newer,
                stale=item.stale or (newer is not None),
            )
        )

    compiled_tuple = tuple(compiled_items)
    return CompiledContextPack(
        order_policy="cache_friendly" if cache_friendly_order else "relevance",
        graded_detail=graded_detail,
        budget_tokens=budget,
        total_tokens_est=sum(it.tokens_est for it in compiled_tuple),
        items=compiled_tuple,
        dropped_ids=tuple(dropped_ids),
        tier_counts=tier_counts,
        stale_annotations=annotations,
        prefix_fingerprint=_prefix_fingerprint(compiled_tuple),
    )


def compile_context_pack_payload(
    pack_payload: dict[str, Any],
    *,
    budget_tokens: int,
    query: str = "",
    graded_detail: bool = True,
    cache_friendly_order: bool = True,
) -> dict[str, Any]:
    """Compile a v=2 ``memory_context`` payload's slots into a graded view."""

    slot_source_map = {
        "core": "core",
        "recall": "memory",
        "topics": "wiki",
        "handoff": "conversations",
        "current": "changes",
        "task": "changes",
        "working": "changes",
    }
    candidates: list[CompilableItem] = []
    slots = pack_payload.get("slots")
    if isinstance(slots, list):
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            slot_name = str(slot.get("name") or "memory")
            entries = slot.get("entries")
            if not isinstance(entries, list):
                continue
            for idx, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                entry_id = str(entry.get("id") or f"{slot_name}-{idx}")
                title = str(entry.get("title") or entry.get("label") or entry_id)
                text = str(entry.get("text") or "")
                if not text and not title:
                    continue
                is_anchor = bool(entry.get("anchor")) or str(entry.get("layer") or "") == "anchor"
                source_kind = "anchor" if is_anchor else slot_source_map.get(slot_name, "memory")
                raw_ver = entry.get("version")
                version = (
                    raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else 1
                )
                # Higher relevance for earlier entries in each slot.
                relevance = round(max(0.1, 1.0 - idx * 0.05), 4)
                candidates.append(
                    CompilableItem(
                        id=entry_id,
                        title=title,
                        text=text,
                        source_kind=source_kind,
                        version=version,
                        relevance=relevance,
                        citation_ref=f"{slot_name}:{entry_id}@v{version}",
                    )
                )
    return compile_graded_context(
        candidates,
        budget_tokens=budget_tokens,
        query=query,
        graded_detail=graded_detail,
        cache_friendly_order=cache_friendly_order,
    ).as_dict()


__all__ = [
    "DEFAULT_EXCERPT_SLOTS",
    "DEFAULT_FULL_SLOTS",
    "EXCERPT_MAX_CHARS",
    "POINTER_SUMMARY_MAX_CHARS",
    "SOURCE_ORDER_RANK",
    "STABLE_PREFIX_SOURCES",
    "CompilableItem",
    "CompiledContextPack",
    "CompiledItem",
    "build_focused_excerpt",
    "build_pointer_line",
    "compile_context_pack_payload",
    "compile_graded_context",
]
