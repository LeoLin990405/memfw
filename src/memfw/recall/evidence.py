"""Evidence contracts for the composed retrieval pipeline (design slice S1).

Only data classes and Protocols live here. They sit in core, not in
``memfw.ports``, so the ``memfw-ports`` pin and ``tests/test_port_versions.py``
stay untouched. Nothing here does I/O, imports a provider or changes the wire
shape of ``Candidate`` / ``RecallHit`` / ``SegmentHit``: an ``EvidencePack`` is
built *after* fusion from an outcome the kernel already produced.

Spans are 1-based, inclusive, and carry the hash of the source file read when
the span was located, so a later reader can tell a stale span from a live one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from ..retrieval.rerank import Reranker
    from .coordinator import RecallHit, SegmentHit
    from .kernel import RecallOutcome, SourceScope, TieredOutcome
    from .policy import FilterPolicy

SpanKind = Literal["lines", "pages", "whole"]
EvidenceKind = Literal["memory", "note_section", "pdf_pages", "wiki_entry", "attachment_segment"]


@dataclass(frozen=True, slots=True)
class EvidenceSpan:
    """Where a hit lives inside its source: lines, pages or the whole source."""

    kind: SpanKind
    start: int | None  # 1-based, inclusive; ``None`` for ``whole``
    end: int | None
    content_sha256: str | None  # hash of the source as read when the span was located


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """One located hit. ``score`` is the fusion score, never recomputed here."""

    ref: str  # mem:<id> | kh:<path>#<heading> | att:<id>#page=<n>
    kind: EvidenceKind
    path: str
    heading_path: tuple[str, ...]
    span: EvidenceSpan
    snippet: str  # at most ``snippet_chars``; empty when ``stale``
    score: float
    providers: tuple[str, ...]
    ranks: Mapping[str, int]
    via: tuple[str, ...]  # ("bm25s",) / ("sag:related",) / ("pageindex:walk", "wiki:w-...")
    privacy: str
    tenant: str
    stale: bool


@dataclass(frozen=True, slots=True)
class EvidencePack:
    """The assembled answer for one query."""

    query: str
    tier: str
    items: tuple[EvidenceItem, ...]
    scope: tuple[SourceScope, ...]  # passed through from the ``TieredOutcome`` unchanged
    partial: bool
    degraded: tuple[str, ...]  # names of locators that failed; codes only, no text


class SpanLocator(Protocol):
    """Turns one fused hit into an ``EvidenceItem`` with a span, or ``None``."""

    name: str

    def handles(self, hit: RecallHit | SegmentHit) -> bool: ...

    def locate(
        self, hit: RecallHit | SegmentHit, *, policy: FilterPolicy
    ) -> EvidenceItem | None: ...


class EvidenceAssembler:
    """Runs the locators over a fused outcome and returns an ``EvidencePack``.

    TODO(S3): S1 ships the signature only. The assembly (locator dispatch,
    hash re-check, snippet cut, stale marking, ``max_items`` cap, optional
    rerank) is implemented in slice S3, together with the three locators.
    """

    def __init__(
        self,
        locators: Sequence[SpanLocator],
        *,
        max_items: int = 20,
        snippet_chars: int = 1200,
        reranker: Reranker | None = None,
    ) -> None:
        self.locators = tuple(locators)
        self.max_items = max_items
        self.snippet_chars = snippet_chars
        self.reranker = reranker

    def assemble(
        self,
        query: str,
        outcome: TieredOutcome | RecallOutcome,
        *,
        policy: FilterPolicy,
    ) -> EvidencePack:
        raise NotImplementedError("EvidenceAssembler.assemble is implemented in slice S3")
