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

Known index quirks, kept visible instead of hidden (see the S1 report):

* ``end_line`` is ``start_line + piece.count("\\n")`` of the *stripped body*,
  which excludes the heading line, so it can sit one line short of the last body
  line, and for a section split into several chunks every chunk restarts the
  count at ``start_line``. ``node_span`` without ``next_sibling_line`` returns the
  index's own range; pass ``next_sibling_line`` for an exact upper bound.
* A heading with no body text has no row at all.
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
    :meth:`file_sha256` to hash a note the way the index does. Every call opens
    and closes its own read-only connection; any SQLite error (missing file,
    hot journal, unknown schema) is "cannot confirm" and returns ``None``.
    """

    def __init__(self, db: Path, root: Path) -> None:
        self.db = Path(db)
        self.root = Path(root)

    def file_sha256(self, path: str) -> str | None:
        """SHA-256 of ``root/path`` as the index computes ``content_hash``."""
        target = self.root / path
        if not note_file_inside_root(target, self.root):
            return None
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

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
        if rows is None or line_num < 1:
            return None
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
