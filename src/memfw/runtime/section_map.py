"""Read-only map from a note's heading line to a line span (design slice S1).

The notes index (``memfw.notes.index.NotesIndex``) stores one row per heading
section with ``start_line`` / ``end_line`` and, per note, the SHA-256 of the
whole file text (``notes.content_hash``). This module reads those rows without
ever writing, and only answers while the index still describes the file the
caller holds: the caller passes the hash of the file it read; a different hash
means the index (or the file) moved on, and the answer is ``None``.

Line numbers are the file's absolute 1-based lines, frontmatter included
(``notes/index.py``: ``start_line = offset + index + 1``). A heading's
``start_line`` is the heading line itself, which is the ``line_num`` a
PageIndex markdown node records (``tree.py: markdown_structure``).

What a row means (``notes/index.py: _chunks``):

* ``start_line`` is the section's anchor and the same for every chunk of one
  section: the heading line, or, for the text before the first heading (the
  preamble, ``heading == ""``), its first body line.
* ``end_line`` is the file line holding the last character of that chunk. It
  includes the heading line and the body's leading blank lines, and the last
  chunk of a section ends on the section's last text line, so
  ``max(end_line)`` over the rows sharing a ``start_line`` is the section's end.
  Trailing blank lines before the next heading are not part of the range.
* A heading with no body text has no row at all, and a range ends at its last
  text line, so the ranges of its neighbours do not cover it; the heading-to-
  heading extent of a node is what ``next_sibling_line`` gives.
* Indexes written before this rule stored ``end_line = start_line + body
  newlines`` (one line short, and restarting at ``start_line`` in every chunk)
  and ``start_line = 0`` for a preamble. ``NotesIndex.index`` rewrites those
  ranges in place on its next run; until then ``node_span(path, 0, ...)`` returns
  ``None`` for a legacy preamble and any range without ``next_sibling_line``
  may be short. ``runtime.evidence.locate_note_span`` always passes the bound.

Limits the caller must know:

* **No heading levels.** The index stores ``sections.level = 0`` for every row
  (``notes/index.py: _chunks``), and ``SectionRow`` carries no level. Any bound
  derived from the rows is therefore "the smallest later ``start_line``", not
  "the next true sibling". A child heading *with* body text ends its parent's
  automatic range early; a heading *without* body text has no row and is
  stepped over (its lines fall inside the previous range). A ``#`` line inside
  a fence is body text for the index as well, but the two parsers still differ
  on complex fences (one that never closes, or that closes only on its own
  character and length). Pass the tree's real next-sibling ``line_num`` as
  ``next_sibling_line`` when the true sibling extent matters.
* **Explicit bounds are trusted, not verified.** With ``next_sibling_line`` the
  only checks are ``next_sibling_line > line_num`` (and, for ``0``, that a
  preamble row exists). ``line_num`` is not checked against any row or heading,
  so an arbitrary line yields a span. A valid ``sha256`` only shows the index
  describes the same file text; it does not show that ``line_num`` is a heading
  anchor. Validating the anchor is the caller's job.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..notes.index import note_file_inside_root
from .evidence import EvidenceSpan


@dataclass(frozen=True, slots=True)
class SectionRow:
    heading: str
    ordinal: int
    start_line: int
    end_line: int
    hash: str


@dataclass(frozen=True, slots=True)
class NoteText:
    """One read of a note: ``sha256`` is the hash of exactly this ``text``."""

    text: str
    sha256: str


class SectionMapReader(Protocol):
    def sections(self, path: str, *, sha256: str) -> Sequence[SectionRow] | None:
        """The note's rows, or ``None`` when ``sha256`` is not the indexed hash."""
        ...

    def node_span(
        self,
        path: str,
        line_num: int,
        *,
        sha256: str,
        next_sibling_line: int | None = None,
    ) -> EvidenceSpan | None: ...


class NotesIndexSectionMap:
    """``SectionMapReader`` over a ``NotesIndex`` SQLite file, opened ``mode=ro``.

    ``root`` is the notes root the index was built from; it is only used by
    :meth:`read_note` (and :meth:`file_sha256`) to read and hash a note the way
    the index does. Every call opens
    and closes its own read-only connection; any SQLite error (missing file,
    hot journal, unknown schema) is "cannot confirm" and returns ``None``.
    """

    def __init__(self, db: Path, root: Path) -> None:
        self.db = Path(db)
        self.root = Path(root)

    def read_note(self, path: str) -> NoteText | None:
        """``root/path``, read once, with its hash as the index computes ``content_hash``.

        The hash covers the whole decoded text (UTF-8, newlines translated), so
        for a CRLF file it is not the hash of the raw bytes. Slice the returned
        ``text``; reading the file again could give another version.
        """
        target = self.root / path
        if not note_file_inside_root(target, self.root):
            return None
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return NoteText(text, hashlib.sha256(text.encode("utf-8")).hexdigest())

    def file_sha256(self, path: str) -> str | None:
        """SHA-256 of ``root/path`` as the index computes ``content_hash``."""
        note = self.read_note(path)
        return None if note is None else note.sha256

    def indexed_sha256(self, path: str) -> str | None:
        """The whole-file hash the index holds for ``path``; ``None`` when unknown."""
        try:
            connection = self._open()
        except sqlite3.Error:
            return None
        try:
            row = connection.execute(
                "SELECT content_hash FROM notes WHERE path = ?", (path,)
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            connection.close()
        return None if row is None else str(row[0])

    def indexed_line_count(self, path: str, *, sha256: str) -> int | None:
        """EOF of this exact version, unknown on indexes predating line counts."""
        try:
            connection = self._open()
            try:
                row = connection.execute(
                    "SELECT line_count FROM notes WHERE path = ? AND content_hash = ?",
                    (path, sha256),
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            return None
        return row[0] if row is not None and isinstance(row[0], int) else None

    def sections(self, path: str, *, sha256: str) -> Sequence[SectionRow] | None:
        try:
            connection = self._open()
        except sqlite3.Error:
            return None
        try:
            note = connection.execute(
                "SELECT id, content_hash FROM notes WHERE path = ?", (path,)
            ).fetchone()
            if note is None or note[1] != sha256:
                return None
            rows = connection.execute(
                "SELECT heading, ordinal, start_line, end_line, hash "
                "FROM sections WHERE note_id = ? ORDER BY ordinal",
                (note[0],),
            ).fetchall()
        except sqlite3.Error:
            return None
        finally:
            connection.close()
        return tuple(
            SectionRow(str(r[0]), int(r[1]), int(r[2]), int(r[3]), str(r[4])) for r in rows
        )

    def node_span(
        self,
        path: str,
        line_num: int,
        *,
        sha256: str,
        next_sibling_line: int | None = None,
    ) -> EvidenceSpan | None:
        rows = self.sections(path, sha256=sha256)
        if rows is None or line_num < 0:
            return None
        if line_num == 0:
            # ``0`` names the preamble: the unnamed section before the first
            # heading. An index that still stores ``start_line = 0`` for it has
            # no real range yet (re-run ``memfw notes index``).
            preamble = [row for row in rows if not row.heading]
            if not preamble or min(row.start_line for row in preamble) < 1:
                return None
            line_num = min(row.start_line for row in preamble)
        if next_sibling_line is not None:
            # The caller's sibling bound is exact, and a bodiless heading has no
            # row, so the bound alone defines the span.
            if next_sibling_line <= line_num:
                return None
            return EvidenceSpan("lines", line_num, next_sibling_line - 1, sha256)
        # A heading owns every chunk that starts on its line; for a line inside
        # a section, the rows that contain it.
        pool = [row for row in rows if row.start_line == line_num] or [
            row for row in rows if row.start_line <= line_num <= row.end_line
        ]
        if not pool:
            return None
        start = min(row.start_line for row in pool)
        end = max(row.end_line for row in pool)
        return EvidenceSpan("lines", start, end, sha256)

    def _open(self) -> sqlite3.Connection:
        uri = f"{self.db.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only=ON")
        return connection
