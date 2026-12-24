"""Evidence contracts for the composed retrieval pipeline (design slice S1).

Only data classes and Protocols live here. They sit in ``memfw.runtime`` (L4),
not in ``memfw.ports`` or ``memfw.recall``: they type against recall's own types
and the reranker, and ``memfw.recall`` may import only ``memfw.ports``, so the
``memfw-ports`` pin and ``tests/test_port_versions.py`` stay untouched. Nothing
here does I/O, imports a provider or changes the wire shape of ``Candidate`` /
``RecallHit`` / ``SegmentHit``: an ``EvidencePack`` is built *after* fusion from
an outcome the kernel already produced.

Spans are 1-based, inclusive, and carry the hash of the source file read when
the span was located, so a later reader can tell a stale span from a live one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from ..recall.coordinator import RecallHit, SegmentHit
    from ..recall.kernel import RecallOutcome, SourceScope, TieredOutcome
    from ..recall.policy import FilterPolicy
    from ..retrieval.rerank import Reranker
    from .section_map import SectionMapReader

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


def locate_note_span(
    section_map: SectionMapReader,
    path: str,
    line_num: int,
    *,
    sha256: str,
    text: str,
    next_sibling_line: int | None = None,
) -> EvidenceSpan | None:
    """The span path for a note section: always bounded by a sibling line.

    The index already stores an ``end_line``, but an index written before the
    end-line fix is one line short, so the assembler never trusts it: it hands
    ``node_span`` an explicit ``next_sibling_line`` every time, and the span is
    ``[line_num, next_sibling_line - 1]``.

    * ``next_sibling_line`` given: the caller's exact bound (for instance the next
      PageIndex node's ``line_num``), clamped to just past the end of ``text``.
    * not given: the first later section start in the index's rows.
    * none of those (the last section): the real end of the file, one line past
      ``len(text.splitlines())``. The bound is ``EOF + 1`` so the last line is in.

    ``text`` must be the file as read when ``sha256`` was computed (the same
    decode ``NotesIndexSectionMap.file_sha256`` uses); a text that does not hash
    to ``sha256`` answers ``None``, as does a stale or unknown index.
    ``line_num == 0`` names the preamble (the text before the first heading).

    Limits:

    * **"Next section start" is not "next sibling".** The index stores
      ``level = 0`` for every section, so the automatic bound is the smallest
      later ``start_line`` among the index rows and no level is compared. A child
      heading that has body text stops its parent's span early; a heading without
      body text has no row and is crossed, so its lines are included in the
      previous span. Distinguish "the next indexed start" from "the real sibling in
      the tree": supply the tree's sibling ``line_num`` as ``next_sibling_line``
      when the difference matters. A ``#`` line inside a fence is body text for the
      index too, though a complex fence can still leave the index and the tree
      parser with different rows.
    * **An explicit ``next_sibling_line`` is only bounded, not validated.** It must
      exceed the anchor (otherwise ``None``) and is clamped to ``EOF + 1``. Whether
      ``line_num`` is really a heading anchor is not checked; a matching ``sha256``
      proves only that the text is the indexed file, not that the start is a valid
      anchor. Callers own that check.
    * With no bound given, the last section runs to the real end of the file,
      trailing blank lines included, while the index's own ``end_line`` stops at
      the last non-blank line.
    """

    if hashlib.sha256(text.encode("utf-8")).hexdigest() != sha256:
        return None
    rows = section_map.sections(path, sha256=sha256)
    if rows is None or line_num < 0:
        return None
    anchor = line_num
    if line_num == 0:
        preamble = [row.start_line for row in rows if not row.heading]
        if not preamble:
            return None
        anchor = min(preamble)
    past_eof = len(text.splitlines()) + 1
    if next_sibling_line is None:
        later = [row.start_line for row in rows if row.start_line > anchor]
        next_sibling_line = min(later) if later else past_eof
    bound = min(next_sibling_line, past_eof)
    return section_map.node_span(path, anchor, sha256=sha256, next_sibling_line=bound)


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
