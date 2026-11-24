"""One heading split shared by QMD, BM25, Qdrant and the long-note directory.

The caller passes ``(path, text)``. Nothing in this module reads a note
library, opens a file, or parses YAML. Frontmatter contributes only the
single-line ``privacy`` or ``sensitivity`` value, and the three index exports
read the chunk objects ``chunk_note`` already built.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

MIN_CHUNK_CHARS: Final = 40
MAX_CHUNK_CHARS: Final = 1200
PAGEINDEX_MIN_CHARS: Final = 4000

_ROOT_HEADING: Final = "(root)"
_HEADING_RE: Final = re.compile(r"^(#{1,6})(?:[ \t]+(.*))?$")
_FENCE_RE: Final = re.compile(r"^---[ \t]*$")
_PRIVACY_RE: Final = re.compile(r"^[ \t]*privacy[ \t]*:[ \t]*(.*?)\s*$")
_SENSITIVITY_RE: Final = re.compile(r"^[ \t]*sensitivity[ \t]*:[ \t]*(.*?)\s*$")
_PARAGRAPH_RE: Final = re.compile(r"(\n[ \t]*\n)")


@dataclass(frozen=True, slots=True)
class NoteChunk:
    """One indexed piece of a note. ``heading`` is the heading path, not only the leaf."""

    id: str
    path: str
    heading: str
    text: str
    privacy: str


@dataclass(frozen=True, slots=True)
class PageIndexNode:
    """One surviving section in a long note's directory.

    ``char_count`` is the sum of ``len(text)`` over ``chunk_ids``, not the
    whitespace-stripped size used for the long-note threshold.
    """

    heading_path: str
    chunk_ids: tuple[str, ...]
    char_count: int


@dataclass(frozen=True, slots=True)
class QmdInput:
    path: str
    heading: str
    text: str


@dataclass(frozen=True, slots=True)
class Bm25Input:
    id: str
    text: str


@dataclass(frozen=True, slots=True)
class QdrantInput:
    id: str
    text: str
    privacy: str


@dataclass(frozen=True, slots=True)
class _Piece:
    section: int
    heading: str
    text: str


def _compact_len(text: str) -> int:
    return len("".join(text.split()))


def _normalize_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _join(left: str, right: str) -> str:
    left = left.strip()
    right = right.strip()
    if not left:
        return right
    if not right:
        return left
    return f"{left}\n\n{right}"


def _frontmatter(text: str) -> tuple[str, str]:
    """``(privacy, body)``. An unclosed opening fence is not frontmatter."""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]
    lines = normalized.split("\n")
    if not lines or _FENCE_RE.fullmatch(lines[0]) is None:
        return "", normalized
    end: int | None = None
    for index in range(1, len(lines)):
        if _FENCE_RE.fullmatch(lines[index]) is not None:
            end = index
            break
    if end is None:
        return "", normalized
    privacy = ""
    privacy_seen = False
    sensitivity = ""
    sensitivity_seen = False
    for line in lines[1:end]:
        privacy_match = _PRIVACY_RE.fullmatch(line)
        if privacy_match is not None and not privacy_seen:
            privacy = privacy_match.group(1).strip()
            privacy_seen = True
            continue
        sensitivity_match = _SENSITIVITY_RE.fullmatch(line)
        if sensitivity_match is not None and not sensitivity_seen:
            sensitivity = sensitivity_match.group(1).strip()
            sensitivity_seen = True
    chosen = privacy if privacy_seen else sensitivity if sensitivity_seen else ""
    return chosen, "\n".join(lines[end + 1 :])


def _heading_path(stack: list[tuple[int, str]]) -> str:
    if not stack:
        return _ROOT_HEADING
    return " / ".join(title for _, title in stack)


def _sections(body: str) -> list[_Piece]:
    pieces: list[_Piece] = []
    stack: list[tuple[int, str]] = []
    heading = _ROOT_HEADING
    buffer: list[str] = []
    section = 0

    def flush() -> None:
        nonlocal section
        text = "\n".join(buffer).strip()
        buffer.clear()
        if not text:
            return
        pieces.append(_Piece(section, heading, text))
        section += 1

    for line in body.split("\n"):
        match = _HEADING_RE.fullmatch(line)
        if match is None:
            buffer.append(line)
            continue
        flush()
        level = len(match.group(1))
        title = (match.group(2) or "").strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        heading = _heading_path(stack)
    flush()
    return pieces


def _merge_short(pieces: list[_Piece]) -> list[_Piece]:
    """Move a piece shorter than ``MIN_CHUNK_CHARS`` into the next piece.

    The survivor keeps the next piece's heading. A trailing short piece has
    no next piece, so it stays, still short.
    """

    merged: list[_Piece] = []
    pending: _Piece | None = None
    for piece in pieces:
        text = piece.text if pending is None else _join(pending.text, piece.text)
        if _compact_len(text) < MIN_CHUNK_CHARS:
            pending = _Piece(piece.section, piece.heading, text)
            continue
        merged.append(_Piece(piece.section, piece.heading, text))
        pending = None
    if pending is not None:
        merged.append(pending)
    return merged


def _hard_slices(text: str) -> list[str]:
    return [text[start : start + MAX_CHUNK_CHARS] for start in range(0, len(text), MAX_CHUNK_CHARS)]


def _render(group: Sequence[tuple[str, str]]) -> str:
    if not group:
        return ""
    parts = [group[0][0]]
    for index in range(len(group) - 1):
        separator = group[index][1] or "\n\n"
        parts.append(separator)
        parts.append(group[index + 1][0])
    return "".join(parts).strip()


def _paragraphs(text: str) -> list[tuple[str, str]]:
    """``(paragraph, separator that followed it)`` using blank lines only."""

    parts = _PARAGRAPH_RE.split(text)
    paragraphs: list[tuple[str, str]] = []
    index = 0
    while index < len(parts):
        content = parts[index]
        separator = parts[index + 1] if index + 1 < len(parts) else ""
        index += 2
        if content.strip():
            paragraphs.append((content.strip(), separator))
            continue
        if paragraphs and (content or separator):
            previous, previous_separator = paragraphs[-1]
            paragraphs[-1] = (previous, previous_separator + content + separator)
    return paragraphs


def _split_text(text: str) -> list[str]:
    """Split ``text`` so each piece is at most ``MAX_CHUNK_CHARS``.

    Blank lines are the only paragraph boundaries. A paragraph that is itself
    longer than the maximum is cut at that index, then the remainder is packed
    with the following paragraphs when it fits.
    """

    text = text.strip()
    if not text:
        return []
    if len(text) <= MAX_CHUNK_CHARS:
        return [text]
    paragraphs = _paragraphs(text)
    if len(paragraphs) <= 1:
        return _hard_slices(paragraphs[0][0] if paragraphs else text)
    chunks: list[str] = []
    current: list[tuple[str, str]] = []
    for para, separator in paragraphs:
        if len(para) > MAX_CHUNK_CHARS:
            rendered = _render(current)
            if rendered:
                chunks.append(rendered)
            current = []
            slices = _hard_slices(para)
            # The tail of a hard cut may still fit with later paragraphs.
            chunks.extend(slices[:-1])
            current = [(slices[-1], separator)]
            continue
        trial = _render([*current, (para, separator)])
        if current and len(trial) > MAX_CHUNK_CHARS:
            rendered = _render(current)
            if rendered:
                chunks.append(rendered)
            current = [(para, separator)]
            continue
        current.append((para, separator))
    rendered = _render(current)
    if rendered:
        chunks.append(rendered)
    return chunks


def _split_long(pieces: list[_Piece]) -> list[_Piece]:
    split: list[_Piece] = []
    for piece in pieces:
        split.extend(_Piece(piece.section, piece.heading, part) for part in _split_text(piece.text))
    return split


def _chunk_id(path: str, heading: str, part: int | None) -> str:
    base = f"note:{path}#{heading}"
    if part is None:
        return base
    return f"{base}#{part}"


@dataclass(frozen=True, slots=True)
class _Identified:
    section: int
    chunk: NoteChunk


def _identify(path: str, privacy: str, pieces: Sequence[_Piece]) -> list[_Identified]:
    totals = Counter(piece.heading for piece in pieces)
    seen: Counter[str] = Counter()
    identified: list[_Identified] = []
    for piece in pieces:
        seen[piece.heading] += 1
        part = seen[piece.heading] if totals[piece.heading] > 1 else None
        chunk = NoteChunk(
            id=_chunk_id(path, piece.heading, part),
            path=path,
            heading=piece.heading,
            text=piece.text,
            privacy=privacy,
        )
        identified.append(_Identified(piece.section, chunk))
    return identified


def _pageindex(identified: Sequence[_Identified]) -> tuple[PageIndexNode, ...]:
    order: list[int] = []
    grouped: dict[int, list[NoteChunk]] = {}
    for item in identified:
        if item.section not in grouped:
            order.append(item.section)
            grouped[item.section] = []
        grouped[item.section].append(item.chunk)
    nodes: list[PageIndexNode] = []
    for section in order:
        chunks = grouped[section]
        nodes.append(
            PageIndexNode(
                heading_path=chunks[0].heading,
                chunk_ids=tuple(chunk.id for chunk in chunks),
                char_count=sum(len(chunk.text) for chunk in chunks),
            )
        )
    return tuple(nodes)


def _qmd_rows(chunks: Sequence[NoteChunk]) -> tuple[QmdInput, ...]:
    return tuple(
        QmdInput(path=chunk.path, heading=chunk.heading, text=chunk.text) for chunk in chunks
    )


def _bm25_rows(chunks: Sequence[NoteChunk]) -> tuple[Bm25Input, ...]:
    return tuple(Bm25Input(id=chunk.id, text=chunk.text) for chunk in chunks)


def _qdrant_rows(chunks: Sequence[NoteChunk]) -> tuple[QdrantInput, ...]:
    return tuple(
        QdrantInput(id=chunk.id, text=chunk.text, privacy=chunk.privacy) for chunk in chunks
    )


@dataclass(frozen=True, slots=True)
class ChunkedNote:
    """The chunks of one note, plus a directory that is empty unless the note is long."""

    chunks: tuple[NoteChunk, ...]
    pageindex: tuple[PageIndexNode, ...]

    def qmd_inputs(self) -> tuple[QmdInput, ...]:
        return _qmd_rows(self.chunks)

    def bm25_inputs(self) -> tuple[Bm25Input, ...]:
        return _bm25_rows(self.chunks)

    def qdrant_inputs(self) -> tuple[QdrantInput, ...]:
        return _qdrant_rows(self.chunks)


def qmd_inputs(chunks: Sequence[NoteChunk]) -> tuple[QmdInput, ...]:
    """QMD rows for these chunk objects. Does not split again."""

    return _qmd_rows(chunks)


def bm25_inputs(chunks: Sequence[NoteChunk]) -> tuple[Bm25Input, ...]:
    """BM25 rows for these chunk objects. Does not split again."""

    return _bm25_rows(chunks)


def qdrant_inputs(chunks: Sequence[NoteChunk]) -> tuple[QdrantInput, ...]:
    """Qdrant rows for these chunk objects. Does not split again."""

    return _qdrant_rows(chunks)


def chunk_note(path: str, text: str) -> ChunkedNote:
    """Split one note into stable chunks.

    ``path`` is an identifier, not a file to open. Short pieces merge forward.
    After a hard cut, a following merge may leave a chunk a few characters over
    ``MAX_CHUNK_CHARS``; it is not cut again, or the short tail would bounce.
    """

    normalized = _normalize_path(path)
    privacy, body = _frontmatter(text)
    pieces = _merge_short(_sections(body))
    pieces = _merge_short(_split_long(pieces))
    identified = _identify(normalized, privacy, pieces)
    directory: tuple[PageIndexNode, ...] = ()
    if identified and _compact_len(body) > PAGEINDEX_MIN_CHARS:
        directory = _pageindex(identified)
    return ChunkedNote(
        chunks=tuple(item.chunk for item in identified),
        pageindex=directory,
    )


__all__ = [
    "MAX_CHUNK_CHARS",
    "MIN_CHUNK_CHARS",
    "PAGEINDEX_MIN_CHARS",
    "Bm25Input",
    "ChunkedNote",
    "NoteChunk",
    "PageIndexNode",
    "QdrantInput",
    "QmdInput",
    "bm25_inputs",
    "chunk_note",
    "qdrant_inputs",
    "qmd_inputs",
]
