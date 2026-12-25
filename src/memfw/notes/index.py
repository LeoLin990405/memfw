"""A disposable, section-level index over a Markdown notes tree.

This module deliberately keeps the derived index independent of any one
search engine:

* SQLite FTS5 provides lexical recall (trigram when available, unicode61
  with jieba fallback otherwise).
* sqlite-vec provides vector recall when the extension is installed.
* A provider-neutral embedding interface lets a deployment use a local
  OpenAI-compatible server, a cloud endpoint, or a deterministic test double.
* If embeddings are unavailable, search degrades to FTS instead of failing.

The index is derived data: it never writes the Markdown tree.
"""

from __future__ import annotations

import hashlib
import html
import inspect
import json
import math
import os
import re
import sqlite3
import time
import urllib.request
from array import array
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol, TypedDict

import yaml

from ..index.fts_terms import (
    MAX_TERMS,
    has_cjk,
    query_terms,
    short_terms_clause,
    split_short_terms,
)
from ..note_keywords import NoteQueryPlan, plan_note_query, record_note_keywords
from ..ports.fts import run_fts_match
from ..ports.searchable import is_change_event
from . import cjk_scoring
from . import http as notes_http

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
MAX_SECTION_CHARS = 4000
SECTION_OVERLAP = 200
EMBED_MAX_CHARS = 8000
BACKFILL_BATCH = 64
FTS_K = 60
FTS_TOKENIZERS = ("trigram", "unicode61")
CHANGE_EVENT_MODES: Final[frozenset[str]] = frozenset({"include", "exclude", "only"})
_TOKENIZE_RE = re.compile(r"tokenize\s*=\s*['\"]?(\w+)")


def _validate_change_event_mode(mode: str) -> str:
    if not isinstance(mode, str) or mode not in CHANGE_EVENT_MODES:
        raise ValueError("change_event_mode must be include, exclude or only")
    return mode


class NoteParseError(RuntimeError):
    """A Markdown note could not be parsed."""


#: ``(path relative to the indexed root, parsed frontmatter) -> may it be embedded``.
EmbedFilter = Callable[[str, Mapping[str, Any]], bool]
#: Version of the frontmatter split the stored frontmatter came from
#: (``index_versions``); an index from another version is re-read once.
FRONTMATTER_SPLIT_VERSION = "2"
#: Version of the section hash formula (``_chunks``); an index whose stored
#: ``sections.hash`` rows come from another formula is rebuilt once, because
#: nothing else notices a formula change: an unchanged note would keep its old
#: hashes and line ranges forever. Bump this whenever ``_chunks`` changes how
#: a section's ``hash`` is computed.
#: Known boundary: an index the fence fix's parent commit already upgraded (new
#: ``notes.title``, old ``sections_fts.title`` and vectors, this version already
#: recorded) looks current and is not repaired, because nothing compares the
#: derived rows with the note row. It needs a one-time rebuild; no released
#: version contains that parent commit.
SECTION_HASH_VERSION = "2"
#: ``errors`` code when a search's query was not embedded (an off-host embedder
#: without the opt-in): the semantic side did not run.
SEMANTIC_QUERY_WITHHELD = "semantic_query_withheld"


#: The opt-in that lets an off-host embedder receive every note, memory and query.
ALLOW_REMOTE_ENV = "MEMFW_EMBEDDING_ALLOW_REMOTE"
CATALOG_EMBEDDER_NOTES_ENV = "MEMFW_CATALOG_EMBEDDER_NOTES"
CATALOG_EMBEDDER_HYBRID_ENV = "MEMFW_CATALOG_EMBEDDER_HYBRID"
EMBEDDER_MISMATCH = "embedder_mismatch"


class EmbedderMismatchError(RuntimeError):
    """The stored vector projection cannot be compared with this embedder."""

    def __init__(self) -> None:
        super().__init__(EMBEDDER_MISMATCH)


def catalog_embedder_opt_in(
    environ: Mapping[str, str] | None = None,
    *,
    switch: str = CATALOG_EMBEDDER_NOTES_ENV,
) -> bool:
    """One projection's canonical-fingerprint behavior, independently opted in."""

    import os

    return (os.environ if environ is None else environ).get(switch) == "1"


class CatalogEmbeddingOptions(TypedDict, total=False):
    version: str
    query_instruction: str
    document_instruction: str


def catalog_embedding_options(
    environ: Mapping[str, str] | None = None,
    *,
    switch: str = CATALOG_EMBEDDER_NOTES_ENV,
) -> CatalogEmbeddingOptions:
    """New embedder fields only while this projection's switch is enabled."""

    env = os.environ if environ is None else environ
    if not catalog_embedder_opt_in(env, switch=switch):
        return {}
    return {
        "version": env.get("MEMFW_EMBEDDING_VERSION", ""),
        "query_instruction": env.get("MEMFW_EMBEDDING_QUERY_INSTRUCTION", ""),
        "document_instruction": env.get("MEMFW_EMBEDDING_DOCUMENT_INSTRUCTION", ""),
    }


def canonical_embedder_fingerprint(embedder: EmbeddingProvider) -> str:
    """The contract package's full fingerprint for a configured embedder."""

    from memfw_catalog_contract.fingerprints import embedder_fingerprint

    def text(value: Any) -> str:
        return "" if value is None else str(value)

    return embedder_fingerprint(
        text(getattr(embedder, "model", "")) or type(embedder).__name__,
        text(getattr(embedder, "version", "")),
        int(getattr(embedder, "dimension", 0) or 0),
        text(getattr(embedder, "query_instruction", "")),
        text(getattr(embedder, "document_instruction", "")),
    )


def remote_embedding_allowed(environ: Mapping[str, str] | None = None) -> bool:
    """``MEMFW_EMBEDDING_ALLOW_REMOTE`` is ``1``/``true``/``yes``/``on`` (anything else: no)."""

    import os

    value = (os.environ if environ is None else environ).get(ALLOW_REMOTE_ENV, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _shareable(frontmatter: Mapping[str, Any], legacy: str) -> bool:
    """Whether a note's level (``metadata_level``) is ``public`` or ``shared``."""

    from ..ports.privacy import metadata_level

    try:
        return metadata_level(dict(frontmatter), legacy) in ("public", "shared")
    except Exception:  # noqa: BLE001 - an odd value is never shared
        return False


def _stored_frontmatter(raw: Any) -> dict[str, Any]:
    try:
        loaded = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {"privacy": "unknown"}  # unreadable: never shared
    return loaded if isinstance(loaded, dict) else {"privacy": "unknown"}


class EmbeddingProvider(Protocol):
    dimension: int

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        """Return one vector per input text; role selects query/document policy."""


class HashEmbeddingProvider:
    """Deterministic local embedding double for tests and offline fallback."""

    def __init__(self, dimension: int = 32) -> None:
        self.dimension = dimension

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        vectors: list[list[float]] = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            values = [
                ((digest[i % len(digest)] / 255.0) * 2.0 - 1.0) for i in range(self.dimension)
            ]
            norm = math.sqrt(sum(value * value for value in values)) or 1.0
            vectors.append([value / norm for value in values])
        return vectors


class HttpEmbeddingProvider:
    """OpenAI-compatible ``/v1/embeddings`` client with batching and retries."""

    def __init__(
        self,
        endpoint: str,
        *,
        model: str,
        dimension: int,
        api_key: str | None = None,
        batch_size: int = 16,
        timeout: float = 120.0,
        retries: int = 3,
        version: str = "",
        query_instruction: str = "",
        document_instruction: str = "",
    ) -> None:
        self.endpoint = endpoint
        self.model = model
        self.version = version
        self.dimension = dimension
        self.api_key = api_key
        self.batch_size = max(1, batch_size)
        self.timeout = timeout
        self.retries = max(0, retries)
        self.query_instruction = query_instruction
        self.document_instruction = document_instruction

    @property
    def fingerprint(self) -> str:
        marker = (
            f"{self.model}|{self.dimension}|{self.query_instruction}|{self.document_instruction}"
        )
        return hashlib.sha256(marker.encode("utf-8")).hexdigest()[:16]

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        instruction = self.query_instruction if role == "query" else self.document_instruction
        prepared = [instruction + text if instruction else text for text in texts]
        vectors: list[list[float]] = []
        for start in range(0, len(prepared), self.batch_size):
            batch = list(prepared[start : start + self.batch_size])
            payload = json.dumps({"model": self.model, "input": batch}).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            last: Exception | None = None
            for attempt in range(self.retries + 1):
                try:
                    request = urllib.request.Request(self.endpoint, data=payload, headers=headers)
                    with notes_http.open_http(request, timeout=self.timeout) as response:
                        body = json.loads(response.read().decode("utf-8"))
                    rows = body.get("data") if isinstance(body, dict) else None
                    if not isinstance(rows, list) or len(rows) != len(batch):
                        raise RuntimeError("embedding endpoint returned an unexpected shape")
                    ordered = sorted(rows, key=lambda item: int(item.get("index", 0)))
                    for item in ordered:
                        vector = item.get("embedding")
                        if not isinstance(vector, list) or len(vector) != self.dimension:
                            raise RuntimeError("embedding dimension mismatch")
                        vectors.append([float(value) for value in vector])
                    break
                except Exception as exc:  # noqa: BLE001 - retry boundary
                    last = exc
                    if attempt < self.retries:
                        time.sleep(min(10.0, 0.5 * 2**attempt))
            else:
                raise RuntimeError(f"embedding request failed: {last}") from last
        return vectors


def embedder_from_env(
    environ: Mapping[str, str], *, switch: str = CATALOG_EMBEDDER_HYBRID_ENV
) -> HttpEmbeddingProvider | None:
    """Build the configured HTTP embedder for one projection's gated view."""

    endpoint = environ.get("MEMFW_EMBEDDING_URL")
    if not endpoint:
        return None
    options = catalog_embedding_options(environ, switch=switch)
    return HttpEmbeddingProvider(
        endpoint,
        model=environ.get("MEMFW_EMBEDDING_MODEL", "embedding-model"),
        dimension=int(environ.get("MEMFW_EMBEDDING_DIMENSION", "1024")),
        version=options.get("version", ""),
        query_instruction=options.get("query_instruction", ""),
        document_instruction=options.get("document_instruction", ""),
    )


@dataclass(frozen=True)
class ParsedSection:
    heading: str
    level: int
    ordinal: int
    content: str
    start_line: int
    end_line: int
    hash: str


@dataclass(frozen=True)
class ParsedNote:
    path: str
    title: str
    content_hash: str
    mtime: float
    frontmatter: dict[str, Any]
    tags: list[str]
    links: list[str]
    course: str
    sections: list[ParsedSection] = field(default_factory=list)
    line_count: int = 0  # absolute EOF, including trailing blank lines


@dataclass(frozen=True)
class NoteHit:
    path: str
    title: str
    heading: str
    content: str
    score: float
    rank: int
    source: str
    tags: list[str] = field(default_factory=list)
    section_id: int | None = None
    content_hash: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "path": self.path,
            "title": self.title,
            "heading": self.heading,
            "content": self.content,
            "score": self.score,
            "rank": self.rank,
            "source": self.source,
            "tags": self.tags,
        }
        if self.section_id is not None:
            payload["section_id"] = self.section_id
        if self.content_hash:
            payload["content_hash"] = self.content_hash
        return payload


def _embed(provider: EmbeddingProvider, texts: Sequence[str], *, role: str) -> list[list[float]]:
    """Call role-aware providers while tolerating older embed(texts) implementations."""
    method = provider.embed
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return method(texts)
    if "role" in parameters:
        return method(texts, role=role)
    return method(texts)


def _sha256(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


#: A line that sets a frontmatter key deciding a note's privacy
#: (``memfw.ports.privacy.metadata_level`` reads ``privacy``, ``sensitivity``
#: and the ``tags``/``tag`` lists), quoted or not, an explicit ``? key`` or a
#: merge key ``<<`` (which can carry any of them).
_PRIVACY_KEY_LINE_RE = re.compile(
    r"""^(?:\?\s+)?["']?(?:privacy|sensitivity|tags?|<<)["']?\s*(?::|$)""", re.IGNORECASE
)
_PRIVACY_KEYS = ("privacy", "sensitivity", "tags", "tag")
#: Most closing candidates tried when the first one is ambiguous; more is
#: itself ambiguous.
_MAX_CLOSE_CANDIDATES = 64
#: Longest frontmatter region (bytes before the first column-0 ``---``, or the
#: whole note) resolved with YAML; a longer one is ambiguous.
_MAX_CLOSE_SCAN = 256 * 1024
#: Most YAML bytes parsed while resolving one close; past it, ambiguous.
_MAX_CLOSE_PARSE = 1024 * 1024
_KNOWN_LEVELS = ("public", "shared", "local-private")


def _indented(line: str) -> bool:
    return line[:1] in (" ", "\t")


def _yaml_mapping(lines: Sequence[str]) -> dict[str, Any] | None:
    try:
        loaded = yaml.safe_load("".join(lines)) or {}
    except (yaml.YAMLError, RecursionError, ValueError, TypeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _privacy_view(mapping: dict[str, Any] | None) -> list[Any] | None:
    if mapping is None:
        return None
    return [mapping.get(key) for key in _PRIVACY_KEYS]


def _legacy_forced_privacy(*values: Any) -> Any:
    """The ``privacy`` an ambiguous close is read with: never looser than any reading.

    ``local-private``, unless one of ``values`` (the ``privacy`` of each
    reading) is an unrecognised value: that one is kept, so the note stays
    ``unknown`` (stricter still) instead of being relaxed to ``local-private``.
    """

    for value in values:
        if value is None:
            continue
        if not isinstance(value, str) or value.strip().lower() not in _KNOWN_LEVELS:
            return value
    return "local-private"


forced_privacy = _legacy_forced_privacy


def frontmatter_close(lines: Sequence[str]) -> tuple[int | None, bool]:
    """``(index of the line that closes the frontmatter, ambiguous)``.

    ``lines`` is the note split with ``str.splitlines(keepends=True)``, its
    first line the opening ``---``. A closing candidate is any later line that
    is ``---`` once surrounding whitespace is stripped; ``None`` when there
    is none (no frontmatter).

    - The first candidate at column 0 closes the block: YAML ends every
      scalar at a column-0 ``---`` (a document marker), so nothing after it
      can be frontmatter. Ordinary notes always take this path.
    - An indented first candidate may be scalar content instead (a line of a
      ``|``/``>`` block scalar, or of a multi-line plain or quoted scalar).
      The block then closes at the last candidate, up to and including the
      first column-0 one, whose text before it still parses as a YAML
      mapping, so a ``privacy`` key after a ``---`` inside a block scalar is
      read as frontmatter, not body.
    - ``ambiguous`` (the caller fails closed: ``forced_privacy``) when that
      longer reading and the reading that stops at the first candidate give
      different ``privacy``/``sensitivity``/``tags``/``tag`` values; when any
      reading up to a candidate does not parse as a mapping; when there are
      more than ``_MAX_CLOSE_CANDIDATES`` candidates, the region is longer
      than ``_MAX_CLOSE_SCAN`` bytes or the parsing budget runs out; or when
      a line setting a privacy key is left between the chosen close and the
      first column-0 candidate (the end of the note without one).

    The same rule is mirrored, for parity, by the PageIndex and QMD adapters.
    """

    candidates = [index for index in range(1, len(lines)) if lines[index].strip() == "---"]
    if not candidates:
        return None, False
    first = candidates[0]
    if not _indented(lines[first]):
        return first, False
    hard = next((index for index in candidates if not _indented(lines[index])), None)
    limit = hard if hard is not None else len(lines)
    if sum(len(line) for line in lines[1:limit]) > _MAX_CLOSE_SCAN:
        return first, True  # too large to resolve: fail closed
    budget = _MAX_CLOSE_PARSE
    budget -= sum(len(line) for line in lines[1:first])
    short = _yaml_mapping(lines[1:first])
    ambiguous = short is None
    end, chosen = first, short
    later = [index for index in candidates[1:] if index <= limit]
    if len(later) > _MAX_CLOSE_CANDIDATES:
        ambiguous = True
        later = later[:_MAX_CLOSE_CANDIDATES]
    for index in later:
        budget -= sum(len(line) for line in lines[1:index])
        if budget < 0:
            ambiguous = True
            break
        loaded = _yaml_mapping(lines[1:index])
        if loaded is None:
            ambiguous = True
            continue
        end, chosen = index, loaded
    if end != first and _privacy_view(short) != _privacy_view(chosen):
        ambiguous = True
    if any(_PRIVACY_KEY_LINE_RE.match(line) for line in lines[end + 1 : limit]):
        ambiguous = True
    return end, ambiguous


def split_frontmatter(text: str) -> tuple[dict[str, Any], str, int]:
    """``(frontmatter, body, index of the first body line)`` of a note's text.

    The block opens only when the text starts with ``---`` and its first line
    is ``---``, and closes as :func:`frontmatter_close` says (no close: no
    frontmatter). A YAML error (or a value the YAML constructors reject, or
    nesting too deep) or a block that is not a mapping raises
    ``NoteParseError``. When the close is ambiguous the frontmatter's
    ``privacy`` is :func:`forced_privacy` of every reading's (fail closed:
    ``local-private``, or the unrecognised value one reading gave).
    """

    if not text.startswith("---"):
        return {}, text, 0
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text, 0
    end, ambiguous = frontmatter_close(lines)
    if end is None:
        return {}, text, 0
    raw = "".join(lines[1:end])
    try:
        loaded = yaml.safe_load(raw) or {}
    except (yaml.YAMLError, RecursionError, ValueError, TypeError) as exc:
        raise NoteParseError(f"invalid frontmatter: {exc}") from exc
    if not isinstance(loaded, dict):
        raise NoteParseError("frontmatter must be a mapping")
    frontmatter = dict(loaded)
    if ambiguous:
        frontmatter["privacy"] = forced_privacy(
            frontmatter.get("privacy"), *_first_reading_privacy(lines)
        )
    return frontmatter, "".join(lines[end + 1 :]), end + 1


def _first_reading_privacy(lines: Sequence[str]) -> tuple[Any, ...]:
    """``privacy`` of the reading that stops at the first ``---`` candidate.

    ``"unknown"`` when that reading does not parse: before the YAML-aware
    split such a note was withheld altogether, so it must not come back less
    private than ``unknown`` (never admitted by any clearance).
    """

    first = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if first is None or sum(len(line) for line in lines[1:first]) > _MAX_CLOSE_SCAN:
        return ("unknown",)
    short = _yaml_mapping(lines[1:first])
    return ("unknown",) if short is None else (short.get("privacy"),)


#: The name this helper had before it was public (kept for existing callers).
_split_frontmatter = split_frontmatter


def _tags(frontmatter: dict[str, Any]) -> list[str]:
    raw = frontmatter.get("tags", frontmatter.get("tag", []))
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


#: Every character ``str.splitlines`` treats as a line terminator. Heading lines are
#: numbered with ``splitlines`` (``parse_markdown``), so section ends are counted with it too.
_LINE_BREAKS = "\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def _line_breaks(text: str) -> int:
    """How many line terminators ``str.splitlines`` finds in ``text``."""

    return sum(1 for segment in text.splitlines(keepends=True) if segment[-1] in _LINE_BREAKS)


def _chunks(
    content: str, heading: str, ordinal: int, start_line: int, first_body_line: int
) -> list[ParsedSection]:
    """Split one section's body into indexed chunks.

    Line numbers are the file's absolute, 1-based lines (frontmatter included).
    ``start_line`` is the section's anchor and is the same for every chunk of the
    section: the heading line, or the first body line for a preamble.
    ``first_body_line`` is the line ``content`` begins on. ``end_line`` is the line
    holding the *last character of this chunk*, so it counts the body's leading
    blank lines and the heading line itself, and for a section cut into chunks
    the last chunk ends on the section's last text line instead of every chunk
    restarting the count at ``start_line``.

    The last chunk of a section stops at the line of its last *non-whitespace*
    character, not at the line before the next heading: blank lines between that
    text and the next heading (or the end of the file) are not part of the range.
    A section whose body is followed by blank lines therefore ends earlier than
    ``next heading - 1``; the two only coincide when no blank line trails the body.
    ``level`` is always ``0`` here (the index keeps no heading depth), so nothing
    downstream can tell a child heading from a sibling.
    """

    text = content.strip("\n")
    if not text.strip():
        return []
    lead_blank_lines = len(content) - len(content.lstrip("\n"))
    # (start, end) character offsets of each piece inside ``text``. A section that
    # fits is kept whole, as it always was (only ``\n`` trimmed); chunks are stripped.
    spans: list[tuple[int, int]] = []
    if len(text) <= MAX_SECTION_CHARS:
        spans.append((0, len(text)))
    else:
        offset = 0
        while offset < len(text):
            end = min(len(text), offset + MAX_SECTION_CHARS)
            if end < len(text):
                newline = text.rfind("\n", offset + MAX_SECTION_CHARS // 2, end)
                if newline > offset:
                    end = newline
            raw = text[offset:end]
            piece = raw.strip()
            if piece:
                left = offset + len(raw) - len(raw.lstrip())
                spans.append((left, left + len(piece)))
            if end >= len(text):
                break
            offset = max(offset + 1, end - SECTION_OVERLAP)
    base = first_body_line + lead_blank_lines
    return [
        ParsedSection(
            heading=heading,
            level=0,
            ordinal=ordinal + index,
            content=text[left:right],
            start_line=start_line,
            # The line of the last non-blank character of the piece.
            end_line=base + _line_breaks(text[: left + len(text[left:right].rstrip()) - 1]),
            hash=_sha256(heading + "\n" + text[left:right]),
        )
        for index, (left, right) in enumerate(spans)
    ]


#: A fence opens on up to three spaces of indent followed by three or more
#: `` ` `` or ``~``. A backtick fence's info string may not hold a backtick, so
#: a one-line ``` ```code``` ``` span does not open a block.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _opens_fence(line: str) -> tuple[str, int] | None:
    """The fence character and length ``line`` opens, or ``None``."""

    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    run, info = match.group(1), match.group(2)
    if run[0] == "`" and "`" in info:
        return None
    return run[0], len(run)


def _closes_fence(line: str, char: str, length: int) -> bool:
    """True when ``line`` closes a ``char`` fence of at least ``length``."""

    text = line.lstrip(" ")
    if len(line) - len(text) > 3:
        return False
    run = len(text) - len(text.lstrip(char))
    return run >= length and not text[run:].strip()


def _heading_lines(lines: list[str]) -> list[tuple[int, re.Match[str]]]:
    """``(index, match)`` of every real heading line; fenced ones are skipped.

    One scan answers both the section split and the title fallback, so a ``#``
    line inside a ``` or ~~~ fence is never read as a heading by either. A fence
    closes only on the same character, at least as long as the one that opened
    it and with nothing but whitespace after it; an unclosed fence runs to the
    end of the note.
    """

    headings: list[tuple[int, re.Match[str]]] = []
    fence: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        text = line.rstrip("\n")
        if fence is not None:
            if _closes_fence(text, *fence):
                fence = None
            continue
        opened = _opens_fence(text)
        if opened is not None:
            fence = opened
            continue
        match = HEADING_RE.match(text)
        if match:
            headings.append((index, match))
    return headings


def parse_markdown(path: Path, root: Path) -> ParsedNote:
    """Parse one Markdown note into heading sections without writing it."""

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise NoteParseError(str(exc)) from exc
    relative = path.relative_to(root).as_posix()
    frontmatter, body, offset = split_frontmatter(text)
    lines = body.splitlines(keepends=True)
    heading_lines = _heading_lines(lines)
    title = str(frontmatter.get("title") or "").strip()
    if not title:
        # The first level-one heading outside a fence, from the same scan the
        # sections use: a fenced ``#`` line is not a title either.
        title = next(
            (m.group(2).strip() for _, m in heading_lines if m.group(1) == "#"),
            path.stem,
        )
    course = relative.split("/", 1)[0] if "/" in relative else ""
    sections: list[ParsedSection] = []
    current_heading = ""
    # Text before the first heading (the preamble) is anchored on the first body
    # line, so it has a real line like every other section (older indexes stored 0).
    current_start = offset + 1
    first_body_line = offset + 1
    buffer: list[str] = []
    ordinal = 0

    def flush() -> None:
        nonlocal ordinal
        content = "".join(buffer)
        for section in _chunks(content, current_heading, ordinal, current_start, first_body_line):
            sections.append(section)
            ordinal += 1

    real_headings = dict(heading_lines)
    for index, line in enumerate(lines):
        match = real_headings.get(index)
        if match:
            flush()
            buffer = []
            current_heading = match.group(2).strip()
            current_start = offset + index + 1
            first_body_line = current_start + 1
        else:
            buffer.append(line)
    flush()
    links = [target.strip() for target in WIKILINK_RE.findall(body) if target.strip()]
    return ParsedNote(
        path=relative,
        title=html.unescape(title),
        content_hash=_sha256(text),
        mtime=path.stat().st_mtime,
        frontmatter=frontmatter,
        tags=_tags(frontmatter),
        links=links,
        course=course,
        sections=sections,
        line_count=offset + len(lines),
    )


def note_file_inside_root(path: Path, root: Path) -> bool:
    """False for symlinks and for files that resolve outside ``root``."""

    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    cursor = root
    for part in relative.parts:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                return False
        except OSError:
            return False
    try:
        resolved = path.resolve()
        resolved_root = root.resolve()
    except OSError:
        return False
    if not resolved.is_file():
        return False
    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        return False
    return True


Filters = tuple[list[str], list[object]]
NO_FILTERS: Filters = ([], [])
#: Temporary table of the notes ``NotesIndex.cjk_joint_admit`` admits.
_JOINT_ADMITTED: Final = "memfw_joint_admitted_notes"


#: The name this helper had before it was public (kept for existing callers).
_note_file_inside_root = note_file_inside_root


def _where(filters: Filters) -> tuple[str, list[object]]:
    """`` AND ...`` suffix for ``filters`` (clauses over ``s`` and ``n``)."""
    clauses, parameters = filters
    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), list(parameters)


def _substring_rows(
    connection: sqlite3.Connection, needle: str, limit: int, filters: Filters = NO_FILTERS
) -> list[sqlite3.Row]:
    """Bounded LIKE probe. A too-complex pattern yields no rows, not a sqlite message."""

    pattern = f"%{needle}%"
    suffix, parameters = _where(filters)
    try:
        return list(
            connection.execute(
                "SELECT s.id, 0.0 AS score FROM sections s "
                "JOIN notes n ON n.id=s.note_id "
                "WHERE (s.content LIKE ? OR s.heading LIKE ? OR n.title LIKE ?)"
                + suffix
                + " LIMIT ?",
                (pattern, pattern, pattern, *parameters, limit),
            ).fetchall()
        )
    except sqlite3.OperationalError:
        return []


def _decode_tags(tags: object, tags_json: object = None) -> list[str]:
    """Tags of a ``notes`` row: ``tags_json`` when present, else the legacy space-joined text."""
    if isinstance(tags_json, str) and tags_json:
        try:
            loaded = json.loads(tags_json)
        except ValueError:
            loaded = None
        if isinstance(loaded, list):
            return [str(item) for item in loaded]
    return str(tags or "").split()


def _has_tags(tags: object, tags_json: object, wanted_json: str) -> int:
    """SQL function: 1 when the note carries every tag in ``wanted_json``."""
    note_tags = set(_decode_tags(tags, tags_json))
    return int(all(str(tag) in note_tags for tag in json.loads(wanted_json)))


def _is_change_event_sql(tags_json: object, frontmatter: object) -> int:
    """SQL function: 1 when stored ``tags_json`` or ``frontmatter`` marks a change event."""
    if isinstance(tags_json, str) and tags_json:
        try:
            loaded = json.loads(tags_json)
        except (TypeError, ValueError):
            return 0
        if isinstance(loaded, list):
            return int(is_change_event({"tags": loaded}))
        return 0
    if isinstance(frontmatter, str) and frontmatter:
        try:
            loaded = json.loads(frontmatter)
        except (TypeError, ValueError):
            return 0
        if isinstance(loaded, dict):
            return int(is_change_event(loaded))
    return 0


def _has_active_sqlite_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size > 0):
                return True
        except OSError:
            return True
    return False


class _closing_connection:
    """Minimal closing context manager for SQLite connections (avoids shifting line numbers)."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self._conn

    def __exit__(self, *_exc: object) -> None:
        self._conn.close()


class NotesIndex:
    """SQLite-backed section index. All writes are explicit; search is read-only."""

    diagnostic = False
    #: Class defaults, so an instance made without ``__init__`` keeps the
    #: original ``_fts_search`` path (``"off"``).
    cjk_short_scoring: str = cjk_scoring.DEFAULT_CJK_SHORT_SCORING
    cjk_short_scoring_failed: bool = False
    cjk_short_scoring_max_sections: int = cjk_scoring.DEFAULT_MAX_SECTIONS
    #: Why the joint scoring was last skipped (``"size"``/``"admission"``), or
    #: ``None``; set here, reset and reported by the caller like ``_failed``.
    cjk_short_scoring_skipped: str | None = None
    #: The caller's admission for the joint scoring only (``note path ->
    #: visible``), applied when the search has no ``path_admit`` of its own;
    #: ``MemoryHybridRetriever`` sets it per search. ``None``: the filters alone.
    cjk_joint_admit: Callable[[str], bool] | None = None

    def __init__(
        self,
        db_path: Path | str,
        *,
        embedder: EmbeddingProvider | None = None,
        embed_filter: EmbedFilter | None = None,
        allow_remote: bool | None = None,
        legacy_privacy_default: str = "local-private",
        catalog_embedder_switch: str = CATALOG_EMBEDDER_NOTES_ENV,
        read_only: bool = False,
        diagnostic: bool = False,
        cjk_short_scoring: str = cjk_scoring.DEFAULT_CJK_SHORT_SCORING,
        cjk_short_scoring_max_sections: int = cjk_scoring.DEFAULT_MAX_SECTIONS,
    ) -> None:
        self.diagnostic = diagnostic
        self.db_path = Path(db_path)
        self.cjk_short_scoring_max_sections = cjk_scoring.validate_max_sections(
            cjk_short_scoring_max_sections
        )
        self.cjk_short_scoring_skipped = None
        self.cjk_joint_admit = None
        #: ``search.fts.cjk_short_scoring`` (``memfw.notes.cjk_scoring``):
        #: ``"bm25"`` scores a query's CJK short terms together with its long
        #: terms on a trigram index; ``"off"`` (the default) keeps the
        #: original order. Only ``MemoryHybridRetriever`` passes it.
        self.cjk_short_scoring = cjk_scoring.validate_cjk_short_scoring(cjk_short_scoring)
        #: Set (never cleared here) when the joint scoring failed and the
        #: original order was returned; the caller resets and reports it.
        self.cjk_short_scoring_failed = False
        self.embedder = embedder
        self.read_only = read_only
        self.catalog_embedder_switch = catalog_embedder_switch
        self.catalog_embedder_enabled = catalog_embedder_opt_in(
            switch=catalog_embedder_switch
        )
        #: The locality gate: the embedder sends text off this machine
        #: (``notes_http.embedder_sends_off_host``) and ``allow_remote`` is off.
        #: Then no query text is embedded (``_vector_search`` returns nothing,
        #: ``query_withheld`` is set) and only notes ``embed_filter`` admits are
        #: (by default the notes whose level is ``public`` or ``shared``).
        #: A loopback or in-process embedder, or the opt-in: as before.
        if allow_remote is None:
            allow_remote = remote_embedding_allowed()
        self.remote_gated = (
            embedder is not None
            and not allow_remote
            and notes_http.embedder_sends_off_host(embedder)
        )
        self.query_withheld = False
        if embed_filter is None and self.remote_gated:
            legacy = legacy_privacy_default

            def embed_filter(_path: str, frontmatter: Mapping[str, Any]) -> bool:
                return _shareable(frontmatter, legacy)

        #: Which notes (path relative to the indexed root, parsed frontmatter)
        #: may be sent to the embedder; ``None`` embeds every note (the
        #: default). A note it refuses is indexed for FTS only, gets no vector,
        #: and loses any stored one.
        self.embed_filter = embed_filter
        self.vec_enabled = False
        self.fts_tokenizer = ""
        self._segment: Callable[[str], str] | None = None
        self._set_tokenizer("trigram" if _supports_trigram() else "unicode61")

    def _set_tokenizer(self, tokenizer: str) -> None:
        self.fts_tokenizer = tokenizer
        self._segment = None
        if tokenizer == "unicode61":
            try:
                import jieba
            except ImportError as exc:  # pragma: no cover - environment dependent
                raise RuntimeError("jieba is required when FTS5 trigram is unavailable") from exc
            self._segment = lambda text: " ".join(jieba.lcut(text, cut_all=False))

    def _stored_tokenizer(self, connection: sqlite3.Connection) -> str:
        """Tokenizer the existing index was built with, or "" for a new index.

        ``meta.fts_tokenizer`` is written at build time; an index from before
        that key existed is read from the ``sections_fts`` schema instead.
        """
        if self._has_table(connection, "meta"):
            row = connection.execute("SELECT value FROM meta WHERE key='fts_tokenizer'").fetchone()
            if row is not None and str(row[0]) in FTS_TOKENIZERS:
                return str(row[0])
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='sections_fts'"
        ).fetchone()
        if row is not None and row[0]:
            match = _TOKENIZE_RE.search(str(row[0]))
            if match and match.group(1) in FTS_TOKENIZERS:
                return match.group(1)
            return "unicode61"  # FTS5's default tokenizer
        return ""

    def _use_stored_tokenizer(self, connection: sqlite3.Connection) -> None:
        stored = self._stored_tokenizer(connection)
        if stored and stored != self.fts_tokenizer:
            self._set_tokenizer(stored)

    def _connect(self) -> sqlite3.Connection:
        if self.diagnostic:
            uri = f"{self.db_path.absolute().as_uri()}?mode=ro&immutable=1"
            connection = sqlite3.connect(uri, uri=True)
            connection.execute("PRAGMA temp_store=MEMORY")
        elif self.read_only:
            if (
                self.db_path.is_symlink()
                or not self.db_path.is_file()
                or _has_active_sqlite_sidecar(self.db_path)
            ):
                raise FileNotFoundError(self.db_path)
            uri = f"{self.db_path.resolve().as_uri()}?mode=ro&immutable=1"
            connection = sqlite3.connect(uri, uri=True)
            connection.execute("PRAGMA query_only=ON")
        else:
            connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.create_function("memfw_has_tags", 3, _has_tags, deterministic=True)
        connection.create_function(
            "memfw_is_change_event", 2, _is_change_event_sql, deterministic=True
        )
        return connection

    @staticmethod
    def _column_or_null(connection: sqlite3.Connection, column: str) -> str:
        """``n.<column>`` on current indexes, ``NULL`` on ones built before it existed."""
        if not re.fullmatch(r"[A-Za-z0-9_]+", column):
            raise ValueError("column name must be an identifier")
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(notes)")}
        return f"n.{column}" if column in columns else "NULL"

    @classmethod
    def _tags_json_column(cls, connection: sqlite3.Connection) -> str:
        """``n.tags_json`` on current indexes, ``NULL`` on ones built before it existed."""
        return cls._column_or_null(connection, "tags_json")

    def _filters(
        self,
        connection: sqlite3.Connection,
        *,
        path_prefix: str | None = None,
        tags: Sequence[str] = (),
        course: str | None = None,
        metadata: dict[str, str] | None = None,
        since: float | None = None,
        until: float | None = None,
        change_event_mode: str = "include",
    ) -> Filters:
        """SQL clauses over ``sections s JOIN notes n`` for the search filters.

        They are applied while collecting candidates, so a filter never
        empties a result that the candidate cap cut short.
        """
        _validate_change_event_mode(change_event_mode)
        clauses: list[str] = []
        parameters: list[object] = []
        if path_prefix:
            clauses.append("substr(n.path, 1, ?) = ?")
            parameters.extend([len(path_prefix), path_prefix])
        if course:
            clauses.append("n.course = ?")
            parameters.append(course)
        if tags:
            tags_json = self._tags_json_column(connection)
            clauses.append(f"memfw_has_tags(n.tags, {tags_json}, ?) = 1")
            parameters.append(json.dumps([str(tag) for tag in tags], ensure_ascii=False))
        if change_event_mode != "include":
            tags_col = self._column_or_null(connection, "tags_json")
            fm_col = self._column_or_null(connection, "frontmatter")
            expected = 0 if change_event_mode == "exclude" else 1
            clauses.append(f"memfw_is_change_event({tags_col}, {fm_col}) = {expected}")
        if since is not None:
            clauses.append("n.mtime >= ?")
            parameters.append(float(since))
        if until is not None:
            clauses.append("n.mtime <= ?")
            parameters.append(float(until))
        for key, value in (metadata or {}).items():
            if not re.fullmatch(r"[A-Za-z0-9_]+", key):
                raise ValueError("metadata filter keys must be identifiers")
            clauses.append(f"json_extract(n.frontmatter, '$.{key}') = ?")
            parameters.append(str(value))
        return clauses, parameters

    @staticmethod
    def _admitted_note_ids(
        connection: sqlite3.Connection, filters: Filters, path_admit: Callable[[str], bool],
    ) -> Iterator[tuple[int]]:
        suffix, parameters = _where(filters)
        rows = connection.execute("SELECT n.id, n.path FROM notes n WHERE 1" + suffix, parameters)
        return ((int(row[0]),) for row in rows if path_admit(str(row[1])))

    def count_admitted_notes(
        self, path_admit: Callable[[str], bool], *, change_event_mode: str,
        cap: int | None = None,
    ) -> int:
        """Count notes in the same scope used to choose search candidates.

        ``cap`` stops the count once it reaches that many (``None``: count all),
        so a caller that only compares the count with a bound does not admit
        the rest of the vault.
        """

        with closing(self._connect()) as connection:
            filters = self._filters(connection, change_event_mode=change_event_mode)
            admitted = self._admitted_note_ids(connection, filters, path_admit)
            if cap is not None:
                from itertools import islice  # local: keeps the module's line numbers

                admitted = islice(admitted, max(0, cap))
            return sum(1 for _ in admitted)

    def _load_vec(self, connection: sqlite3.Connection) -> bool:
        try:
            import importlib

            sqlite_vec = importlib.import_module("sqlite_vec")
            connection.enable_load_extension(True)
            sqlite_vec.load(connection)
            connection.enable_load_extension(False)
            self.vec_enabled = True
            return True
        except Exception:  # noqa: BLE001 - optional extension
            self.vec_enabled = False
            return False

    def _dimension(self) -> int:
        return int(getattr(self.embedder, "dimension", 0) or 0)

    def current_embedder_fingerprint(self) -> str:
        """Canonical full64 only for an opted-in projection, else the legacy value."""

        if self.embedder is None:
            return ""
        if self.catalog_embedder_enabled:
            return canonical_embedder_fingerprint(self.embedder)
        return str(getattr(self.embedder, "fingerprint", ""))

    def embedder_mismatch(self) -> str | None:
        """Compare stored and query fingerprints without embedding or writing."""

        if not self.catalog_embedder_enabled or self.embedder is None:
            return None
        from memfw_catalog_contract.fingerprints import check_embedder

        stored = ""
        if self.read_only:
            try:
                with _closing_connection(self._connect()) as connection:
                    if self._has_table(connection, "meta"):
                        row = connection.execute(
                            "SELECT value FROM meta WHERE key='embedding_fingerprint'"
                        ).fetchone()
                        stored = str(row[0] or "") if row is not None else ""
            except FileNotFoundError:
                return None
        elif self.db_path.is_file():
            with _closing_connection(self._connect()) as connection:
                if self._has_table(connection, "meta"):
                    row = connection.execute(
                        "SELECT value FROM meta WHERE key='embedding_fingerprint'"
                    ).fetchone()
                    stored = str(row[0] or "") if row is not None else ""
        return check_embedder(
            canonical_embedder_fingerprint(self.embedder), stored
        )

    def _require_embedder_match(self) -> None:
        if self.embedder_mismatch() is not None:
            raise EmbedderMismatchError

    def _embedder_identity(self) -> str:
        """Provider class, dimension and fingerprint the stored vectors came from."""
        if self.embedder is None:
            return ""
        fingerprint = getattr(self.embedder, "fingerprint", "")
        return f"{type(self.embedder).__name__}|{self._dimension()}|{fingerprint}"

    def _vectors_stale(self, meta: dict[str, str]) -> bool:
        """True when stored vectors came from a different embedder or dimension."""
        stored = meta.get("embedding_identity")
        if stored is not None:
            return stored != self._embedder_identity()
        # Index from before ``embedding_identity``: compare the legacy keys.
        expected = {
            "embedding_model": type(self.embedder).__name__,
            "embedding_fingerprint": str(getattr(self.embedder, "fingerprint", "")),
            "dimension": str(self._dimension()),
        }
        return any(meta.get(key, value) != value for key, value in expected.items())

    def _defer_vector_deletes(
        self, connection: sqlite3.Connection, section_ids: Sequence[int]
    ) -> None:
        """Record vec0 rows this run cannot delete because sqlite-vec is unavailable.

        ``sections.id`` is ``AUTOINCREMENT``, so an id is never handed out
        again: once its section row is gone a recorded id can only be an
        orphan, and deleting it later cannot remove a live vector.
        """

        connection.execute(
            "CREATE TABLE IF NOT EXISTS vec_orphan_sections (section_id INTEGER PRIMARY KEY)"
        )
        connection.executemany(
            "INSERT OR IGNORE INTO vec_orphan_sections(section_id) VALUES (?)",
            [(int(section_id),) for section_id in section_ids],
        )

    def _reap_orphan_vectors(self, connection: sqlite3.Connection) -> int:
        """Delete the vec0 rows a run without sqlite-vec had to leave behind.

        Only the ids this call read are resolved. Another connection can record
        new orphans between the read and the deletes, and clearing the whole
        table would drop those records: their vec0 rows would then survive
        every later run and keep taking candidate slots away from live
        sections. A recorded id whose vec0 row is already gone is resolved
        too, so a record can never keep the queue from draining.

        Returns how many recorded ids were resolved; while the extension is
        still unavailable the records stay for the next run.
        """

        if not self._has_table(connection, "vec_orphan_sections"):
            return 0
        ids = [
            int(row[0])
            for row in connection.execute(
                "SELECT section_id FROM vec_orphan_sections ORDER BY section_id"
            )
        ]
        if not ids:
            return 0
        if self._has_table(connection, "vec_sections"):
            if not self.vec_enabled:
                return 0
            for section_id in ids:
                connection.execute("DELETE FROM vec_sections WHERE section_id=?", (section_id,))
        connection.executemany(
            "DELETE FROM vec_orphan_sections WHERE section_id=?",
            [(section_id,) for section_id in ids],
        )
        connection.commit()
        return len(ids)

    def _drop_vectors(self, connection: sqlite3.Connection) -> None:
        for table in ("vec_sections", "section_vectors"):
            if self._has_table(connection, table):
                try:
                    connection.execute(f"DROP TABLE {table}")
                except sqlite3.OperationalError:
                    pass  # vec0 table without sqlite-vec loaded; unusable anyway

    def _store_vectors(
        self,
        connection: sqlite3.Connection,
        section_ids: Sequence[int],
        vectors: Sequence[Sequence[float]],
    ) -> None:
        for section_id, vector in zip(section_ids, vectors, strict=True):
            if len(vector) != self._dimension():
                raise RuntimeError("embedding dimension mismatch")
            if self.vec_enabled:
                connection.execute(
                    "INSERT INTO vec_sections(section_id,embedding) VALUES (?,?)",
                    (section_id, array("f", vector).tobytes()),
                )
            else:
                connection.execute(
                    "INSERT INTO section_vectors(section_id,dim,data) VALUES (?,?,?)",
                    (section_id, len(vector), array("f", vector).tobytes()),
                )

    def _backfill_vectors(self, connection: sqlite3.Connection) -> int:
        """Embed every section that has no vector yet, e.g. after an embedder change."""
        if self.embedder is None:
            return 0
        table = "vec_sections" if self.vec_enabled else "section_vectors"
        if not self._has_table(connection, table):
            return 0
        rows = connection.execute(
            "SELECT s.id, s.heading, s.content, n.title, n.path, n.frontmatter FROM sections s "
            f"JOIN notes n ON n.id=s.note_id WHERE s.id NOT IN (SELECT section_id FROM {table}) "
            "ORDER BY s.id"
        ).fetchall()
        if self.embed_filter is not None:
            allowed: dict[str, bool] = {}
            for row in rows:
                path = str(row["path"])
                if path not in allowed:
                    allowed[path] = self.embed_filter(path, _stored_frontmatter(row["frontmatter"]))
            rows = [row for row in rows if allowed[str(row["path"])]]
        embedded = 0
        for start in range(0, len(rows), BACKFILL_BATCH):
            batch = rows[start : start + BACKFILL_BATCH]
            texts = [
                (str(row["title"]) + "\n" + str(row["heading"]) + "\n" + str(row["content"]))[
                    :EMBED_MAX_CHARS
                ]
                for row in batch
            ]
            vectors = _embed(self.embedder, texts, role="document")
            self._store_vectors(connection, [int(row["id"]) for row in batch], vectors)
            embedded += len(batch)
            connection.commit()
        return embedded

    def _tokenize(self, text: str) -> str:
        if self._segment is None:
            return text
        return self._segment(text)

    def initialize(self) -> None:
        if self.read_only:
            raise PermissionError("NotesIndex is read-only")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            self._load_vec(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    mtime REAL NOT NULL,
                    frontmatter TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    course TEXT NOT NULL,
                    tags_json TEXT,
                    line_count INTEGER
                );
                CREATE TABLE IF NOT EXISTS sections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    heading TEXT NOT NULL,
                    level INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    hash TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS links (
                    note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    target TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            if self._tags_json_column(connection) == "NULL":
                # ``tags`` stays space-joined for older readers; ``tags_json``
                # keeps tags that contain spaces intact.
                connection.execute("ALTER TABLE notes ADD COLUMN tags_json TEXT")
            if self._column_or_null(connection, "line_count") == "NULL":
                # Old rows have no trustworthy EOF until this version reads them.
                connection.execute("ALTER TABLE notes ADD COLUMN line_count INTEGER")
            self._use_stored_tokenizer(connection)
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES ('fts_tokenizer',?)",
                (self.fts_tokenizer,),
            )
            dimension = self._dimension()
            connection.execute(f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
                    heading, content, title, tokenize='{self.fts_tokenizer}'
                )
            """)
            meta = {
                str(row[0]): str(row[1])
                for row in connection.execute("SELECT key,value FROM meta").fetchall()
            }
            fingerprint = self.current_embedder_fingerprint()
            stale = self.embedder is not None and self._vectors_stale(meta)
            if self.embedder is not None and self.catalog_embedder_enabled:
                from memfw_catalog_contract.fingerprints import check_embedder

                stale = stale or check_embedder(
                    fingerprint, meta.get("embedding_fingerprint", "")
                ) is not None
            if stale:
                # A different model or dimension: old vectors are not comparable.
                self._drop_vectors(connection)
            if dimension:
                if self.vec_enabled:
                    connection.execute(
                        f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_sections USING vec0("
                        f"section_id INTEGER PRIMARY KEY, embedding float[{dimension}])"
                    )
                else:
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS section_vectors ("
                        "section_id INTEGER PRIMARY KEY, dim INTEGER NOT NULL, data BLOB NOT NULL)"
                    )
            embedding_meta = {
                "embedding_model": type(self.embedder).__name__ if self.embedder else "",
                "embedding_fingerprint": str(fingerprint),
                "dimension": str(dimension),
            }
            if self.embedder is not None:
                embedding_meta["embedding_identity"] = self._embedder_identity()
            # Without an embedder the stored vectors and their metadata stay
            # as they are, so a later run with the same embedder reuses them.
            verb = "REPLACE" if self.embedder is not None else "IGNORE"
            for key, value in embedding_meta.items():
                connection.execute(
                    f"INSERT OR {verb} INTO meta(key,value) VALUES (?,?)", (key, value)
                )
            connection.commit()

    @staticmethod
    def _has_table(connection: sqlite3.Connection, name: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
            (name,),
        ).fetchone()
        return row is not None

    def status(self) -> dict[str, Any]:
        if not self.db_path.exists():
            return {"exists": False, "notes": 0, "sections": 0, "vectors": 0}
        with _closing_connection(self._connect()) as connection:
            return self.read_status(connection)

    def read_status(
        self, connection: sqlite3.Connection, *, overview: bool = False
    ) -> dict[str, Any]:
        """Read status from a caller-managed connection using sqlite3.Row."""
        self._load_vec(connection)
        self._use_stored_tokenizer(connection)
        notes = connection.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        sections = connection.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
        vector_table = "vec_sections" if self.vec_enabled else "section_vectors"
        if overview:
            if self._has_table(connection, "vec_sections"):
                if not self.vec_enabled:
                    from ..core.status_sqlite import StatusDatabaseUnavailable

                    raise StatusDatabaseUnavailable("SQLite vector extension unavailable")
                vector_table = "vec_sections"
            else:
                # A portable index can be reopened where sqlite-vec is installed.
                vector_table = "section_vectors"
        vectors = 0
        pending = 0
        if not overview or self._has_table(connection, vector_table):
            try:
                vectors = connection.execute(f"SELECT COUNT(*) FROM {vector_table}").fetchone()[0]
                if overview:
                    pending = self._pending_vectors(connection, vector_table)
            except sqlite3.OperationalError:
                if overview:
                    raise
        meta_query = "SELECT key,value FROM meta"
        if overview:
            meta_query += " WHERE key = 'dimension'"
        meta = {row["key"]: row["value"] for row in connection.execute(meta_query)}
        return {
            "exists": True,
            "notes": notes,
            "sections": sections,
            "vectors": vectors,
            "fts_tokenizer": self.fts_tokenizer,
            "vec_enabled": self.vec_enabled,
            **({"pending_embeddings": pending} if overview else {}),
            **meta,
        }

    def _delete_note(self, connection: sqlite3.Connection, note_id: int) -> None:
        section_ids = [
            row[0]
            for row in connection.execute("SELECT id FROM sections WHERE note_id=?", (note_id,))
        ]
        # Vector tables exist only when an embedder was configured, and
        # vec_sections can only be touched with sqlite-vec loaded.
        vec0 = self._has_table(connection, "vec_sections")
        portable = self._has_table(connection, "section_vectors")
        for section_id in section_ids:
            connection.execute("DELETE FROM sections_fts WHERE rowid=?", (section_id,))
            if vec0 and self.vec_enabled:
                connection.execute("DELETE FROM vec_sections WHERE section_id=?", (section_id,))
            if portable:
                connection.execute("DELETE FROM section_vectors WHERE section_id=?", (section_id,))
        if vec0 and not self.vec_enabled and section_ids:
            # sqlite-vec is not loaded on this connection, so its rows cannot be
            # deleted now; leaving them silently would keep orphan vectors that
            # crowd out live sections in a later vector search.
            self._defer_vector_deletes(connection, section_ids)
        connection.execute("DELETE FROM links WHERE note_id=?", (note_id,))
        connection.execute("DELETE FROM sections WHERE note_id=?", (note_id,))
        connection.execute("DELETE FROM notes WHERE id=?", (note_id,))

    def index(
        self,
        root: Path | str,
        *,
        max_files: int | None = None,
        progress: Any | None = None,
        commit_every: int = 100,
    ) -> dict[str, int]:
        """Incrementally index ``root`` and return counts of work performed."""

        root = Path(root).expanduser()
        if not root.is_dir():
            raise ValueError("root must be a directory")
        self.initialize()
        counts = {
            "files": 0,
            "updated": 0,
            "unchanged": 0,
            "deleted": 0,
            "sections": 0,
            "embedded": 0,
        }
        paths = [path for path in sorted(root.rglob("*.md")) if note_file_inside_root(path, root)]
        if max_files is not None:
            paths = paths[: max(0, max_files)]
        with self._connect() as connection:
            self._load_vec(connection)
            # A previous run without sqlite-vec could not delete its vec0 rows.
            self._reap_orphan_vectors(connection)
            # Frontmatter stored by an older split may be wrong (a ``---``
            # inside a block scalar), and section rows hashed by an older
            # formula keep stale hashes and line ranges: every note is re-read
            # once, and its stored rows replaced, before anything trusts them.
            # Known boundary (documented, not repaired here): a historical,
            # partially upgraded index whose version keys already read current
            # while its derived rows (sections_fts, vectors) are still stale
            # does not heal itself. Nothing compares those rows with the note
            # row, so a run repairs only what the version keys and the title
            # check can see; such an index needs a full rebuild (delete the
            # database and index again).
            reparse = (
                self._index_version(connection, "frontmatter_split")
                != FRONTMATTER_SPLIT_VERSION
                or self._index_version(connection, "section_hash") != SECTION_HASH_VERSION
            )
            # Until every note has been re-read, only a note re-read in this run
            # may be embedded (the stored frontmatter of the others is stale):
            # this covers the backfill and the withholding below as well.
            reread: set[str] = set()
            original_filter = self.embed_filter
            if reparse and original_filter is not None:
                trusted = original_filter

                def reread_only(path: str, frontmatter: Mapping[str, Any]) -> bool:
                    return path in reread and trusted(path, frontmatter)

                self.embed_filter = reread_only
            try:
                return self._index_paths(
                    connection,
                    root,
                    paths,
                    counts,
                    reparse,
                    reread,
                    max_files,
                    progress,
                    commit_every,
                )
            finally:
                self.embed_filter = original_filter

    def _index_paths(
        self,
        connection: sqlite3.Connection,
        root: Path,
        paths: Sequence[Path],
        counts: dict[str, int],
        reparse: bool,
        reread: set[str],
        max_files: int | None,
        progress: Any | None,
        commit_every: int,
    ) -> dict[str, int]:
        """The body of :meth:`index` over ``paths`` (``reread`` collects what it read)."""

        seen: set[str] = set()
        for path in paths:
            try:
                note = parse_markdown(path, root)
            except NoteParseError:
                continue
            counts["files"] += 1
            seen.add(note.path)
            reread.add(note.path)
            row = connection.execute(
                "SELECT id,content_hash,line_count FROM notes WHERE path=?", (note.path,)
            ).fetchone()
            if row is not None and row["content_hash"] == note.content_hash:
                if not reparse or self._refresh_frontmatter(connection, int(row["id"]), note):
                    if row["line_count"] != note.line_count:
                        connection.execute(
                            "UPDATE notes SET line_count=? WHERE id=?", (note.line_count, row["id"])
                        )
                    self._refresh_section_lines(connection, int(row["id"]), note)
                    counts["unchanged"] += 1
                    continue
            # A changed note, or one whose stored rows must be rebuilt: delete
            # the old note once and index it again below.
            if row is not None:
                self._delete_note(connection, int(row["id"]))
            cursor = connection.execute(
                "INSERT INTO notes("
                "path,title,content_hash,mtime,frontmatter,tags,course,tags_json,line_count"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    note.path,
                    note.title,
                    note.content_hash,
                    note.mtime,
                    json.dumps(note.frontmatter, ensure_ascii=False, default=str),
                    " ".join(note.tags),
                    note.course,
                    json.dumps(note.tags, ensure_ascii=False),
                    note.line_count,
                ),
            )
            note_id = int(cursor.lastrowid or 0)
            for target in note.links:
                connection.execute(
                    "INSERT INTO links(note_id,target) VALUES (?,?)", (note_id, target)
                )
            section_rows: list[tuple[int, str, str]] = []
            for section in note.sections:
                section_cursor = connection.execute(
                    "INSERT INTO sections("
                    "note_id,heading,level,ordinal,content,hash,start_line,end_line"
                    ") VALUES (?,?,?,?,?,?,?,?)",
                    (
                        note_id,
                        section.heading,
                        section.level,
                        section.ordinal,
                        section.content,
                        section.hash,
                        section.start_line,
                        section.end_line,
                    ),
                )
                section_id = int(section_cursor.lastrowid or 0)
                connection.execute(
                    "INSERT INTO sections_fts(rowid,heading,content,title) VALUES (?,?,?,?)",
                    (
                        section_id,
                        self._tokenize(section.heading),
                        self._tokenize(section.content),
                        self._tokenize(note.title),
                    ),
                )
                section_rows.append((section_id, section.heading, section.content))
                counts["sections"] += 1
            if (
                self.embedder is not None
                and section_rows
                and (self.embed_filter is None or self.embed_filter(note.path, note.frontmatter))
            ):
                texts = [
                    (note.title + "\n" + heading + "\n" + content)[:EMBED_MAX_CHARS]
                    for _, heading, content in section_rows
                ]
                vectors = _embed(self.embedder, texts, role="document")
                self._store_vectors(connection, [row[0] for row in section_rows], vectors)
                counts["embedded"] += len(section_rows)
            counts["updated"] += 1
            if commit_every > 0 and counts["updated"] % commit_every == 0:
                connection.commit()
            if progress is not None:
                progress(counts)
        if max_files is None:
            for row in connection.execute("SELECT id,path FROM notes").fetchall():
                if row["path"] not in seen:
                    self._delete_note(connection, int(row["id"]))
                    counts["deleted"] += 1
        connection.commit()
        if max_files is None:
            # Only a complete run that got this far records the versions: a
            # partial or interrupted run has not re-read every note, and a key
            # written early would make the next run treat the notes still
            # stale as current, for good.
            if reparse:
                self._set_index_version(
                    connection, "frontmatter_split", FRONTMATTER_SPLIT_VERSION
                )
            self._set_index_version(connection, "section_hash", SECTION_HASH_VERSION)
        if self.embed_filter is not None and self.embedder is not None:
            counts["embedding_withheld"] = self._withhold_vectors(connection)
        if not (reparse and max_files is not None):
            # A partial run over an index from an older split backfills
            # nothing: most notes have not been re-read yet.
            counts["embedded"] += self._backfill_vectors(connection)
        connection.commit()
        return counts

    def _index_version(self, connection: sqlite3.Connection, key: str) -> str:
        """The version stored under ``key`` (``""``: no table or no such key yet)."""

        if not self._has_table(connection, "index_versions"):
            return ""
        row = connection.execute(
            "SELECT value FROM index_versions WHERE key=?", (key,)
        ).fetchone()
        return str(row[0]) if row is not None else ""

    def _set_index_version(
        self, connection: sqlite3.Connection, key: str, value: str
    ) -> None:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS index_versions (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT OR REPLACE INTO index_versions(key,value) VALUES (?,?)",
            (key, value),
        )
        connection.commit()

    def _refresh_frontmatter(
        self, connection: sqlite3.Connection, note_id: int, note: ParsedNote
    ) -> bool:
        """Store ``note``'s freshly split frontmatter; ``False`` when it must be re-indexed.

        With the same sections (the split moved nothing, the usual case) only
        the note row is rewritten and its vectors are kept; otherwise the
        caller re-indexes the note in full.

        A changed title returns ``False`` too. The title is derived data
        stored a second time in every ``sections_fts`` row and in every section
        vector, and a parser change that moves only the title leaves the
        section hashes untouched: rewriting the note row alone would leave the
        old title in FTS and in the vectors for good, so the caller deletes
        the note and indexes it again.
        """

        stored = [
            str(row[0])
            for row in connection.execute(
                "SELECT hash FROM sections WHERE note_id=? ORDER BY ordinal, id", (note_id,)
            )
        ]
        if stored != [section.hash for section in note.sections]:
            return False
        row = connection.execute("SELECT title FROM notes WHERE id=?", (note_id,)).fetchone()
        if row is not None and str(row[0]) != note.title:
            return False
        connection.execute(
            "UPDATE notes SET title=?, frontmatter=?, tags=?, tags_json=? WHERE id=?",
            (
                note.title,
                json.dumps(note.frontmatter, ensure_ascii=False, default=str),
                " ".join(note.tags),
                json.dumps(note.tags, ensure_ascii=False),
                note_id,
            ),
        )
        return True

    def _refresh_section_lines(
        self, connection: sqlite3.Connection, note_id: int, note: ParsedNote
    ) -> None:
        """Bring the stored line ranges of an unchanged note to the current rule.

        Rows written before ``end_line`` counted the heading line (and before a
        preamble had a real start line) keep their old ranges as long as the file
        does not change (the ranges end at each chunk's last non-blank line, see
        ``_chunks``). The section ``hash`` covers heading and text only, so when
        the stored hashes equal the parsed ones the same rows are updated in place:
        no text, FTS row or vector is touched, and a note already on the current
        rule costs one SELECT.
        """

        stored = connection.execute(
            "SELECT id, hash, start_line, end_line FROM sections "
            "WHERE note_id=? ORDER BY ordinal, id",
            (note_id,),
        ).fetchall()
        if [str(row[1]) for row in stored] != [section.hash for section in note.sections]:
            return
        for row, section in zip(stored, note.sections, strict=True):
            if (int(row[2]), int(row[3])) != (section.start_line, section.end_line):
                connection.execute(
                    "UPDATE sections SET start_line=?, end_line=? WHERE id=?",
                    (section.start_line, section.end_line, int(row[0])),
                )

    def _withhold_vectors(self, connection: sqlite3.Connection) -> int:
        """Drop stored vectors of notes ``embed_filter`` refuses; how many notes it refuses.

        A note that became private since it was embedded keeps no vector.
        """

        assert self.embed_filter is not None
        table = "vec_sections" if self.vec_enabled else "section_vectors"
        has_table = self._has_table(connection, table)
        withheld = 0
        rows = connection.execute("SELECT id, path, frontmatter FROM notes ORDER BY id").fetchall()
        for row in rows:
            if self.embed_filter(str(row["path"]), _stored_frontmatter(row["frontmatter"])):
                continue
            withheld += 1
            if has_table:
                connection.execute(
                    f"DELETE FROM {table} WHERE section_id IN "
                    "(SELECT id FROM sections WHERE note_id = ?)",
                    (int(row["id"]),),
                )
        connection.commit()
        return withheld

    def unembedded_sections(self) -> int:
        """Sections with no stored vector (0 without an embedder or a vector table)."""

        if self.embedder is None or not self.db_path.is_file():
            return 0
        if self.read_only and (
            self.db_path.is_symlink() or _has_active_sqlite_sidecar(self.db_path)
        ):
            return 0
        with _closing_connection(self._connect()) as connection:
            self._load_vec(connection)
            table = "vec_sections" if self.vec_enabled else "section_vectors"
            if not self._has_table(connection, table):
                return 0
            return self._pending_vectors(connection, table)

    @staticmethod
    def _pending_vectors(connection: sqlite3.Connection, table: str) -> int:
        row = connection.execute(
            f"SELECT COUNT(*) FROM sections WHERE id NOT IN (SELECT section_id FROM {table})"
        ).fetchone()
        return int(row[0] or 0)

    def _fts_terms(self, needle: str) -> list[str]:
        """Terms for ``needle`` against this index's tokenizer.

        A double-quoted query is one phrase. Otherwise the shared
        ``query_terms`` builder is used; on a trigram index CJK tokens are
        also split by jieba so a sentence matches notes containing only part
        of it. Terms shorter than three characters are kept: ``_fts_search``
        routes them around the trigram tokenizer.
        """
        stripped = needle.strip()
        if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
            phrase = stripped[1:-1].strip()
            return [phrase] if len(phrase) >= 2 else []
        tokenizer = "trigram" if self.diagnostic and stripped.isascii() else self.fts_tokenizer
        base = query_terms(stripped, tokenizer)
        tokens: list[str] = []
        for term in base:
            tokens.append(term)
            if self.fts_tokenizer == "trigram" and not term.isascii():
                try:
                    import jieba

                    tokens.extend(piece.strip() for piece in jieba.lcut(term, cut_all=False))
                except ImportError:  # pragma: no cover - declared dependency
                    pass
        seen: set[str] = set()
        output: list[str] = []
        for token in tokens:
            key = token.casefold()
            if len(token) < 2 or key in seen:
                continue
            seen.add(key)
            output.append(token)
            if len(output) == MAX_TERMS:
                break
        return output

    def _scoped_fts_table(self, connection: sqlite3.Connection, filters: Filters) -> str:
        """Build BM25 statistics from the admitted sections for this search."""

        table = "memfw_admitted_sections"
        if connection.execute("SELECT 1 FROM sqlite_temp_master WHERE name=?", (table,)).fetchone():
            return table
        connection.execute(
            f"CREATE VIRTUAL TABLE temp.{table} USING fts5("
            f"heading, content, title, tokenize='{self.fts_tokenizer}')"
        )
        suffix, parameters = _where(filters)
        connection.execute(
            f"INSERT INTO {table}(rowid, heading, content, title) "
            "SELECT f.rowid, f.heading, f.content, f.title FROM sections_fts f "
            "JOIN sections s ON s.id=f.rowid JOIN notes n ON n.id=s.note_id WHERE 1" + suffix,
            parameters,
        )
        return table

    def _fts_search(
        self,
        connection: sqlite3.Connection,
        query: str,
        limit: int,
        filters: Filters = NO_FILTERS,
        *,
        scoped_corpus: bool = False,
    ) -> list[tuple[int, float]]:
        needle = query.strip()
        if not needle:
            return []
        terms = self._fts_terms(needle)
        long_terms, short_terms = split_short_terms(terms, self.fts_tokenizer)
        if self.cjk_short_scoring == "bm25" and short_terms:
            joint = self._fts_search_cjk_joint(
                connection, needle, long_terms, short_terms, limit, filters,
                scoped=scoped_corpus,
            )
            if joint is not None:
                return joint
        rows: list[sqlite3.Row] = []
        if long_terms:
            expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in long_terms)
            fts_table = (
                self._scoped_fts_table(connection, filters) if scoped_corpus else "sections_fts"
            )
            suffix, filter_parameters = _where(filters)
            join = (
                f" JOIN sections s ON s.id={fts_table}.rowid JOIN notes n ON n.id=s.note_id"
                if suffix
                else ""
            )
            try:
                sql = (
                    f"SELECT {fts_table}.rowid AS id, bm25({fts_table}) AS score "
                    f"FROM {fts_table}" + join + f" WHERE {fts_table} MATCH ?" + suffix + " "
                    "ORDER BY score LIMIT ?"
                )
                cursor = run_fts_match(
                    expression,
                    lambda expr: connection.execute(sql, (expr, *filter_parameters, limit)),
                )
                rows = [] if cursor is None else cursor.fetchall()
            except sqlite3.OperationalError:
                rows = []
        if short_terms and len(rows) < limit:
            # Trigram FTS5 cannot match a term shorter than three characters
            # ("AI", "数据"); match those by substring and rank them after the
            # BM25 hits.
            clause, parameters = short_terms_clause(
                ["s.heading", "s.content", "n.title"], short_terms
            )
            found = {int(row["id"]) for row in rows}
            suffix, filter_parameters = _where(filters)
            try:
                extra = connection.execute(
                    "SELECT s.id AS id, 0.0 AS score FROM sections s "
                    "JOIN notes n ON n.id=s.note_id WHERE " + clause + suffix + " "
                    "ORDER BY s.id LIMIT ?",
                    (*parameters, *filter_parameters, limit + len(found)),
                ).fetchall()
            except sqlite3.OperationalError:
                extra = []
            for row in extra:
                if int(row["id"]) not in found:
                    found.add(int(row["id"]))
                    rows.append(row)
                if len(rows) >= limit:
                    break
        if not rows:
            # A single character, or terms no tokenizer matched: fall back to a
            # bounded substring probe rather than dropping the query.
            rows = _substring_rows(connection, needle, limit, filters)
        return [(int(row["id"]), float(row["score"])) for row in rows[:limit]]

    def _fts_search_cjk_joint(
        self,
        connection: sqlite3.Connection,
        needle: str,
        long_terms: list[str],
        short_terms: list[str],
        limit: int,
        filters: Filters,
        *,
        scoped: bool = False,
    ) -> list[tuple[int, float]] | None:
        """Joint BM25 ranking (``memfw.notes.cjk_scoring``), or ``None`` for the original path.

        ``None`` unless the index is trigram, the query is not a quoted
        phrase and a short term contains a CJK character; also ``None``
        when nothing matched (the original path then probes by substring),
        on a database error (``cjk_short_scoring_failed`` is set), when
        ``cjk_joint_admit`` raised, or when the sections the call can see
        (filters and admission) outnumber the cap (``cjk_short_scoring_skipped``).

        Candidates and statistics use only the sections the filters keep
        and, when the search is not already ``scoped`` by ``path_admit``,
        the notes ``cjk_joint_admit`` admits: a section the caller cannot
        see never changes a visible section's score.
        """

        if self.fts_tokenizer != "trigram":
            return None
        if len(needle) >= 2 and needle[0] == '"' and needle[-1] == '"':
            return None
        if not any(has_cjk(term) for term in short_terms):
            return None
        suffix, parameters = _where(filters)
        try:
            admit = None if scoped else self.cjk_joint_admit
            if admit is not None:
                if not self._joint_admission_table(connection, filters, admit):
                    self.cjk_short_scoring_skipped = cjk_scoring.SKIPPED_ADMISSION
                    return None
                suffix += f" AND n.id IN (SELECT id FROM {_JOINT_ADMITTED})"
            # The cap counts only the sections this call can see (after the
            # admission; ``scoped`` filters already hold ``path_admit``), so
            # hidden memories never decide whether the joint scoring runs.
            in_scope = connection.execute(
                "SELECT count(*) FROM sections s JOIN notes n ON n.id=s.note_id WHERE 1" + suffix,
                parameters,
            ).fetchone()
            if int(in_scope[0] or 0) > self.cjk_short_scoring_max_sections:
                self.cjk_short_scoring_skipped = cjk_scoring.SKIPPED_SIZE
                return None
            ranked = cjk_scoring.joint_search(
                connection,
                long_terms=long_terms,
                short_terms=short_terms,
                where_suffix=suffix,
                where_parameters=parameters,
                limit=limit,
                run_match=run_fts_match,
                short_clause=short_terms_clause,
            )
        except sqlite3.Error:
            self.cjk_short_scoring_failed = True
            return None
        return ranked or None

    def _joint_admission_table(
        self, connection: sqlite3.Connection, filters: Filters, admit: Callable[[str], bool],
    ) -> bool:
        """Fill the temporary table of notes ``admit`` keeps (once per connection).

        ``False`` when ``admit`` raised: no table is made and the caller keeps
        the original order rather than score over unadmitted notes.
        """

        if connection.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE name=?", (_JOINT_ADMITTED,)
        ).fetchone():
            return True
        try:
            admitted = list(self._admitted_note_ids(connection, filters, admit))
        except sqlite3.Error:
            raise
        except Exception:  # noqa: BLE001 - a caller admission that fails admits nothing
            return False
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute(f"CREATE TEMP TABLE {_JOINT_ADMITTED}(id INTEGER PRIMARY KEY)")
        connection.executemany(f"INSERT INTO {_JOINT_ADMITTED}(id) VALUES (?)", admitted)
        return True

    def _vector_search(
        self,
        connection: sqlite3.Connection,
        query: str,
        limit: int,
        filters: Filters = NO_FILTERS,
    ) -> list[tuple[int, float]]:
        if self.embedder is None:
            return []
        if self.remote_gated:
            # The query may be private: never sent off this machine.
            self.query_withheld = True
            return []
        try:
            vector = _embed(self.embedder, [query], role="query")[0]
        except Exception:  # noqa: BLE001 - degrade to FTS
            if self.diagnostic:
                raise
            return []
        if len(vector) != self._dimension():
            if self.diagnostic:
                raise ValueError("invalid query vector")
            return []
        stored = (
            connection.execute("SELECT value FROM meta WHERE key='embedding_identity'").fetchone()
            if self._has_table(connection, "meta")
            else None
        )
        if stored is not None and str(stored[0]) != self._embedder_identity():
            if self.diagnostic:
                raise EmbedderMismatchError()
            return []  # vectors from another embedder; reindex rebuilds them
        allowed: set[int] | None = None
        suffix, filter_parameters = _where(filters)
        if suffix:
            allowed = {
                int(row[0])
                for row in connection.execute(
                    "SELECT s.id FROM sections s JOIN notes n ON n.id=s.note_id WHERE 1" + suffix,
                    tuple(filter_parameters),
                )
            }
            if not allowed:
                return []
        if self._has_table(connection, "vec_sections"):
            vec_limit = max(1, min(int(limit), 4096))
            blob = array("f", vector).tobytes()
            try:
                if allowed is None:
                    rows = connection.execute(
                        "SELECT section_id, distance FROM vec_sections "
                        "WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
                        (blob, vec_limit),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        "SELECT section_id, distance FROM vec_sections WHERE embedding MATCH ? "
                        "AND section_id IN (SELECT value FROM json_each(?)) "
                        "ORDER BY distance LIMIT ?",
                        (blob, json.dumps(sorted(allowed)), vec_limit),
                    ).fetchall()
                return [(int(row["section_id"]), float(row["distance"])) for row in rows]
            except sqlite3.OperationalError:
                if self.diagnostic:
                    raise
                return []
        if not self._has_table(connection, "section_vectors"):
            if self.diagnostic:
                raise ValueError("vector projection unavailable")
            return []
        rows = connection.execute("SELECT section_id,dim,data FROM section_vectors").fetchall()
        scored: list[tuple[int, float]] = []
        for row in rows:
            dim = int(row["dim"])
            if dim != len(vector):
                continue
            if allowed is not None and int(row["section_id"]) not in allowed:
                continue
            data = array("f")
            data.frombytes(row["data"])
            dot = sum(a * b for a, b in zip(data, vector, strict=True))
            scored.append((int(row["section_id"]), 1.0 - dot))
        scored.sort(key=lambda item: item[1])
        return scored[:limit]

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        path_prefix: str | None = None,
        tags: Sequence[str] = (),
        course: str | None = None,
        metadata: dict[str, str] | None = None,
        since: float | None = None,
        until: float | None = None,
        change_event_mode: str = "include",
        mode: str = "hybrid",
        candidates: int | None = None,
        rrf_k: int = FTS_K,
        path_admit: Callable[[str], bool] | None = None,
    ) -> list[NoteHit]:
        _validate_change_event_mode(change_event_mode)
        if not query.strip() or limit <= 0:
            return []
        if (
            mode in {"vector", "hybrid"}
            and self.catalog_embedder_enabled
            and self.embedder is not None
        ):
            self._require_embedder_match()
        if not self.db_path.exists():
            return []
        if mode not in {"fts", "vector", "hybrid"}:
            raise ValueError("mode must be fts, vector or hybrid")
        if candidates is not None and candidates < 1:
            raise ValueError("candidates must be positive")
        candidate_limit = candidates or max(limit * 8, 50)
        with closing(self._connect()) as connection, connection:
            self._load_vec(connection)
            self._use_stored_tokenizer(connection)
            filters = self._filters(
                connection,
                path_prefix=path_prefix,
                tags=tags,
                course=course,
                metadata=metadata,
                since=since,
                until=until,
                change_event_mode=change_event_mode,
            )
            if path_admit is not None:
                connection.execute("PRAGMA temp_store=MEMORY")
                connection.execute("CREATE TEMP TABLE memfw_admitted_notes(id INTEGER PRIMARY KEY)")
                connection.executemany(
                    "INSERT INTO memfw_admitted_notes(id) VALUES (?)",
                    self._admitted_note_ids(connection, filters, path_admit),
                )
                filters[0].append("n.id IN (SELECT id FROM memfw_admitted_notes)")
            lexical_mode = mode in {"fts", "hybrid"}
            plan = None
            if lexical_mode:
                plan = (
                    NoteQueryPlan("off", query, "", "")
                    if self.diagnostic else plan_note_query(query)
                )
            lexical_options = {"scoped_corpus": True} if path_admit is not None else {}
            lexical = (
                self._fts_search(connection, plan.search_text, candidate_limit, filters,
                                 **lexical_options)
                if plan is not None
                else []
            )
            if plan is not None and plan.shadow_text:
                started = time.perf_counter()
                # The shadow query never reports for the primary one: its
                # joint-scoring flags are dropped (fix-cjk-short-term-scoring).
                primary_flags = (self.cjk_short_scoring_failed, self.cjk_short_scoring_skipped)
                try:
                    shadow_rows = self._fts_search(
                        connection, plan.shadow_text, candidate_limit, filters,
                        **lexical_options,
                    )
                except Exception:
                    record_note_keywords("note_keywords_shadow_error")
                else:
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    record_note_keywords(
                        "note_keywords_shadow",
                        primary_hits=len(lexical),
                        shadow_hits=len(shadow_rows),
                        elapsed_ms=elapsed_ms,
                    )
                finally:
                    if self.cjk_short_scoring_failed and not primary_flags[0]:
                        # Fixed text, no query: the shadow log only.
                        import logging

                        logging.getLogger(__name__).info(
                            "note_keywords_shadow %s", cjk_scoring.CJK_SHORT_SCORING_FAILED,
                        )
                    self.cjk_short_scoring_failed, self.cjk_short_scoring_skipped = primary_flags
            elif plan is not None and plan.reason:
                record_note_keywords(plan.reason)
            semantic = (
                self._vector_search(connection, query, candidate_limit, filters)
                if mode in {"vector", "hybrid"}
                else []
            )
            tags_json = self._tags_json_column(connection)
            fused: dict[int, tuple[float, str]] = {}
            for rank, (section_id, _) in enumerate(lexical, start=1):
                score, source = fused.get(section_id, (0.0, ""))
                fused[section_id] = (score + 1.0 / (rrf_k + rank), source + "fts")
            for rank, (section_id, _) in enumerate(semantic, start=1):
                score, source = fused.get(section_id, (0.0, ""))
                fused[section_id] = (score + 1.0 / (rrf_k + rank), source + "vec")
            if not fused:
                return []
            suffix, filter_parameters = _where(filters)
            rows = connection.execute(
                "SELECT s.id AS section_id, s.heading, s.content, s.ordinal, "
                "s.hash AS section_hash, n.path, n.title, n.tags, n.course, "
                f"{tags_json} AS tags_json "
                "FROM sections s JOIN notes n ON n.id=s.note_id "
                f"WHERE s.id IN ({','.join('?' for _ in fused)})" + suffix,
                (*fused, *filter_parameters),
            ).fetchall()
        hits: list[NoteHit] = []
        seen_notes: set[str] = set()
        for row in sorted(rows, key=lambda item: -fused.get(int(item["section_id"]), (0, ""))[0]):
            path = str(row["path"])
            if path in seen_notes:
                continue
            note_tags = _decode_tags(row["tags"], row["tags_json"])
            seen_notes.add(path)
            fused_score, sources = fused[int(row["section_id"])]
            hits.append(
                NoteHit(
                    path=path,
                    title=str(row["title"]),
                    heading=str(row["heading"]),
                    content=str(row["content"]),
                    score=fused_score,
                    rank=len(hits) + 1,
                    source=(
                        "hybrid"
                        if "fts" in sources and "vec" in sources
                        else "vector"
                        if "vec" in sources
                        else "fts"
                    ),
                    tags=note_tags,
                    section_id=int(row["section_id"]),
                    content_hash=str(row["section_hash"] or ""),
                )
            )
            if len(hits) >= limit:
                break
        return hits


def _supports_trigram() -> bool:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE probe USING fts5(value, tokenize='trigram')")
        connection.execute("DROP TABLE probe")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()
