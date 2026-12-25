"""Evidence for the composed retrieval pipeline: contracts, locators, assembler.

This sits in ``memfw.runtime`` (L4), not in ``memfw.ports`` or
``memfw.recall``: it types against recall's own types and the reranker, and
``memfw.recall`` may import only ``memfw.ports``, so the ``memfw-ports`` pin and
``tests/test_port_versions.py`` stay untouched. Nothing here imports a provider
or changes the wire shape of ``Candidate`` / ``RecallHit`` / ``SegmentHit``: an
``EvidencePack`` is built *after* fusion from an outcome the kernel already
produced. The only I/O is the locators reading the source files (and the notes
index, read-only).

Spans are 1-based, inclusive, and carry the hash of the source file read when
the span was located, so a later reader can tell a stale span from a live one.

Two identities are kept apart: fusion keys a hit by its stable id (memory id, or
source + path + anchor), evidence by :attr:`EvidenceItem.key`, which changes
when the content or the span does. The evidence key never reaches fusion.
"""

from __future__ import annotations

import hashlib
import heapq
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from ..core.errors import MemfwError
from ..core.markdown_parse import parse_memory_markdown
from ..recall.coordinator import RecallHit, SegmentHit
from ..recall.policy import segment_verdict
from ..recall.resolve import MemoryPathResolver

if TYPE_CHECKING:
    from ..core.models import MemoryDocument
    from ..recall.kernel import RecallOutcome, SourceScope, TieredOutcome
    from ..recall.policy import FilterPolicy
    from ..retrieval.rerank import Reranker
    from .section_map import NotesIndexSectionMap, SectionMapReader

SpanKind = Literal["lines", "pages", "whole"]
EvidenceKind = Literal["memory", "note_section", "pdf_pages", "wiki_entry", "attachment_segment"]
#: ``(kind, path, content_sha256, span.kind, start, end)``.
EvidenceKey = tuple[EvidenceKind, str, str | None, SpanKind, int | None, int | None]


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
    #: The source no longer hashes to ``span.content_sha256``: ``span`` is where the
    #: index last saw the section, its lines must not be read from the live file.
    stale: bool

    @property
    def key(self) -> EvidenceKey:
        """What this evidence is: a source version and a range in it.

        Not the fusion key: an edit gives new evidence for the same fused hit.
        """

        span = self.span
        return (self.kind, self.path, span.content_sha256, span.kind, span.start, span.end)


@dataclass(frozen=True, slots=True)
class EvidencePack:
    """The assembled answer for one query.

    Scope and upstream partial are trusted search metadata. Scope may include
    pre-filter counts and must not cross a permission boundary verbatim.
    """

    query: str
    tier: str
    items: tuple[EvidenceItem, ...]
    scope: tuple[SourceScope, ...]  # passed through from the ``TieredOutcome`` unchanged
    partial: bool  # the outcome's own flag, or anything in ``degraded``
    degraded: tuple[str, ...]  # distinct ``<locator>:<code>``; codes only, no text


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


_LOCATOR_NAMES = frozenset({"memory", "notes", "attachments"})
_LOCATOR_CODES = frozenset(
    {
        "unindexed",
        "index_changed",
        "section_missing",
        "no_span",
        "no_locator",
        "stale",
        "unreadable",
    }
)


def _locator_name(name: str) -> str:
    return name if type(name) is str and name in _LOCATOR_NAMES else "unknown"


class LocatorError(Exception):
    """Internal locator failure. Only allowlisted diagnostics reach the pack."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SpanLocator(Protocol):
    """Turns one fused hit into an ``EvidenceItem`` with a span.

    ``None`` means the caller may not see the source as it is now; the hit is
    left out without a trace, as search does. A failure raises (``LocatorError``
    for a known reason). Unreadable sources are indistinguishable from hidden
    ones in the pack. Other failures are reported in ``EvidencePack.degraded``.
    ``snippet`` is the whole located text: the assembler applies the cap.
    """

    name: str

    def handles(self, hit: RecallHit | SegmentHit) -> bool: ...

    def locate(
        self, hit: RecallHit | SegmentHit, *, policy: FilterPolicy
    ) -> EvidenceItem | None: ...


class NoteSectionLocator:
    """A notes ``SegmentHit`` → the lines of the section its resolver selected.

    **This is the resolver's section, not the line a provider matched.** A
    ``SegmentHit`` carries only ``path`` and ``anchor`` (the heading), so the
    span is that whole section, up to the next indexed section start.

    TODO(W3): a heading that occurs more than once in a note always means its
    first section here, as in ``NotesSegmentResolver``. Telling them apart needs
    the candidate's own location, which the coordinator does not pass on yet.

    ``admit`` maps the text just read to its privacy level, or ``None`` when the
    caller may not see it.
    """

    name = "notes"

    def __init__(
        self,
        section_map: NotesIndexSectionMap,
        *,
        tenant: str,
        admit: Callable[[str], str | None],
    ) -> None:
        self._map = section_map
        self._tenant = tenant
        self._admit = admit

    def handles(self, hit: RecallHit | SegmentHit) -> bool:
        return isinstance(hit, SegmentHit) and hit.source == "notes"

    def locate(self, hit: RecallHit | SegmentHit, *, policy: FilterPolicy) -> EvidenceItem | None:
        assert isinstance(hit, SegmentHit)
        # Read once: privacy, hash, span and snippet all come from this text.
        note = self._map.read_note(hit.path)
        if note is None:
            raise LocatorError("unreadable")
        level = self._admit(note.text)
        if (
            level is None
            or not segment_verdict(
                source=hit.source, tenant=self._tenant, privacy=level, policy=policy
            ).kept
        ):
            return None
        sha256 = note.sha256
        rows = self._map.sections(hit.path, sha256=sha256)
        stale = rows is None
        if rows is None:
            indexed = self._map.indexed_sha256(hit.path)
            if indexed is None:
                raise LocatorError("unindexed")
            if indexed != sha256:
                sha256 = indexed
                rows = self._map.sections(hit.path, sha256=sha256)
            if rows is None:  # the index was rewritten between two reads of it
                raise LocatorError("index_changed")
        start = next((row.start_line for row in rows if row.heading == hit.anchor), None)
        if start is None:
            raise LocatorError("section_missing")
        if stale:
            # The old rows stop at the last non-blank line of each chunk.
            # Use the same bounds as fresh evidence, never the live file's EOF.
            bound = min((row.start_line for row in rows if row.start_line > start), default=None)
            if bound is None:
                eof = self._map.indexed_line_count(hit.path, sha256=sha256)
                if eof is None:
                    raise LocatorError("no_span")
                bound = eof + 1
            span = self._map.node_span(hit.path, start, sha256=sha256, next_sibling_line=bound)
        else:
            span = locate_note_span(self._map, hit.path, start, sha256=sha256, text=note.text)
        if span is None or span.start is None:
            raise LocatorError("no_span")
        lines = [] if stale else note.text.splitlines(keepends=True)
        return EvidenceItem(
            ref=hit.ref,
            kind="note_section",
            path=hit.path,
            heading_path=(hit.anchor,) if hit.anchor else (),
            span=span,
            snippet="".join(lines[span.start - 1 : span.end]),
            score=hit.score,
            providers=hit.providers,
            ranks=hit.ranks,
            via=hit.providers,
            privacy=level,
            tenant=self._tenant,
            stale=stale,
        )


class MemoryFileLocator:
    """A ``RecallHit`` → its whole Markdown file in the vault at ``root``.

    ``content_sha256`` is the hash of the raw file bytes, the ``content_hash`` of
    a search row without its ``sha256:`` prefix; the snippet is the body, without
    frontmatter, parsed from the same bytes. A fused memory hit names no source
    version, so there is nothing to compare with here and ``stale`` is always
    false: a later reader compares ``content_sha256`` with the file.

    ``admit`` maps the document just read to its privacy level, or ``None`` when
    the caller may not see it.
    """

    name = "memory"

    def __init__(
        self, root: Path, *, admit: Callable[[MemoryDocument, FilterPolicy], str | None]
    ) -> None:
        self._root = root
        self._admit = admit

    def handles(self, hit: RecallHit | SegmentHit) -> bool:
        return isinstance(hit, RecallHit)

    def locate(self, hit: RecallHit | SegmentHit, *, policy: FilterPolicy) -> EvidenceItem | None:
        assert isinstance(hit, RecallHit)
        relative = f"memories/{hit.memory_id}.md"
        path = self._root / relative
        try:
            # Match the vault resolver before opening anything that could block.
            if (
                MemoryPathResolver.memory_id_of(relative) != hit.memory_id
                or path.is_symlink()
                or not path.is_file()
            ):
                raise LocatorError("unreadable")
            raw = path.read_bytes()
            document = parse_memory_markdown(raw.decode("utf-8"), expected_id=hit.memory_id)
        except (OSError, ValueError, MemfwError):
            raise LocatorError("unreadable") from None
        level = self._admit(document, policy)
        if level is None:
            return None
        return EvidenceItem(
            ref=f"mem:{hit.memory_id}",
            kind="memory",
            path=relative,
            heading_path=(),
            span=EvidenceSpan("whole", None, None, hashlib.sha256(raw).hexdigest()),
            snippet=document.body,
            score=hit.score,
            providers=hit.providers,
            ranks=hit.ranks,
            via=hit.providers,
            privacy=level,
            tenant=document.tenant,
            stale=False,
        )


class EvidenceAssembler:
    """Runs the locators over a fused outcome and returns an ``EvidencePack``.

    Order is the outcome's: memory hits and segments each keep their own order
    and the two lists are merged by the fusion scores they already have (memory
    first on a tie). Nothing is re-ranked, so a ``reranker`` is refused for now.

    * Hidden and unreadable hits are silently omitted. Other failures omit
      just the failed hit and add ``<locator>:<code>`` to ``degraded``
      (``error`` for an unexpected exception, ``no_locator`` for an unhandled hit).
    * Runtime's optional ``allow_segment_source`` and the caller's source filters
      are both enforced before requesting a locator for a segment.
    * A stale item stays in the pack with an empty snippet, plus
      ``<locator>:stale`` in ``degraded``.
    * At most ``max_items`` items (later hits are not read at all) and
      ``snippet_chars`` characters per snippet. Items with the same evidence key
      count once.
    * ``outcome.events`` (the separate change-event list) is not assembled.
    """

    def __init__(
        self,
        locators: Sequence[SpanLocator],
        *,
        max_items: int = 20,
        snippet_chars: int = 1200,
        reranker: Reranker | None = None,
        allow_segment_source: Callable[[str], bool] | None = None,
    ) -> None:
        if max_items < 0 or snippet_chars < 0:
            raise ValueError("max_items and snippet_chars must be >= 0")
        self.locators = tuple(locators)
        self.max_items = max_items
        self.snippet_chars = snippet_chars
        self.reranker = reranker
        self._allow_segment_source = allow_segment_source

    def assemble(
        self,
        query: str,
        outcome: TieredOutcome | RecallOutcome,
        *,
        policy: FilterPolicy,
    ) -> EvidencePack:
        if self.reranker is not None:
            raise NotImplementedError("reranking evidence is not implemented")
        ranked: tuple[Sequence[RecallHit | SegmentHit], ...] = (outcome.hits, outcome.segments)
        items: dict[EvidenceKey, EvidenceItem] = {}
        degraded: dict[str, None] = {}  # an ordered set
        for hit in heapq.merge(*ranked, key=lambda hit: -hit.score):
            if len(items) >= self.max_items:
                break
            if isinstance(hit, SegmentHit) and (
                (
                    self._allow_segment_source is not None
                    and not self._allow_segment_source(hit.source)
                )
                or (policy.source and hit.source != policy.source)
                or (policy.allowed_sources and hit.source not in policy.allowed_sources)
            ):
                continue
            name = _locator_name(hit.source) if isinstance(hit, SegmentHit) else "memory"
            try:
                locator = next((each for each in self.locators if each.handles(hit)), None)
                if locator is None:
                    raise LocatorError("no_locator")
                name = _locator_name(locator.name)
                item = locator.locate(hit, policy=policy)
            except LocatorError as exc:
                code = exc.code
                if type(code) is not str or code not in _LOCATOR_CODES:
                    code = "error"
                if code != "unreadable":  # no admission decision was possible
                    degraded[f"{name}:{code}"] = None
                continue
            except Exception:  # noqa: BLE001 - one bad source must not lose the others
                degraded[f"{name}:error"] = None
                continue
            if item is None:
                continue
            if item.stale:
                degraded[f"{name}:stale"] = None
            snippet = "" if item.stale else item.snippet[: self.snippet_chars]
            items.setdefault(item.key, replace(item, snippet=snippet))
        return EvidencePack(
            query=query,
            tier=outcome.tier,
            items=tuple(items.values()),
            scope=outcome.scope,
            partial=outcome.partial or bool(degraded),
            degraded=tuple(degraded),
        )
