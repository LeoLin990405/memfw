"""Fenced ``#`` lines are not headings: sections, spans, title and re-parse.

``parse_markdown`` matched ``HEADING_RE`` on every line, so a ``#`` line inside a
``` or ~~~ fence started a section. That cut the real heading's body at the
fence, created a section a resolver could address (``kh:<path>#fake``) and
changed the ordered section hash sequence. The parser now tracks fences: inside
one no heading is matched, and the title fallback reads the same scan.

What these tests pin:

* neither fence character produces a section, and a fence closes only on its own
  character, at least as long as the opener, with nothing but whitespace after;
* the automatic evidence span of the real heading is no longer cut at the fence;
* an explicit real sibling bound keeps its exact meaning;
* ``SECTION_HASH_VERSION`` is ``"2"`` and an index written by the old parser is
  re-read because of it, while the same version keeps its stale rows.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from pathlib import Path

import pytest

from memfw.notes import NotesIndex
from memfw.notes import index as notes_index
from memfw.notes.index import parse_markdown
from memfw.runtime.evidence import EvidenceSpan, locate_note_span
from memfw.runtime.section_map import NotesIndexSectionMap

#: Lines 1-8: ``# fake`` sits inside the fence, between two real headings.
FENCE_NOTE = (
    "# Outer\n"  # 1
    "before\n"  # 2
    "```\n"  # 3
    "# fake\n"  # 4
    "```\n"  # 5
    "after\n"  # 6
    "## Next\n"  # 7
    "end\n"  # 8
)


def _note(tmp_path: Path, text: str, name: str = "fence.md") -> Path:
    root = tmp_path / "notes"
    root.mkdir(exist_ok=True)
    (root / name).write_text(text, encoding="utf-8")
    return root


def _indexed(
    tmp_path: Path, text: str, name: str = "fence.md"
) -> tuple[Path, Path, NotesIndexSectionMap, str, str]:
    root = _note(tmp_path, text, name)
    db = tmp_path / "notes.sqlite"
    NotesIndex(db).index(root)
    section_map = NotesIndexSectionMap(db, root)
    sha = section_map.file_sha256(name)
    assert sha is not None
    return root, db, section_map, sha, (root / name).read_text(encoding="utf-8")


def _version(db: Path, key: str) -> str | None:
    with contextlib.closing(sqlite3.connect(db)) as connection:
        row = connection.execute(
            "SELECT value FROM index_versions WHERE key = ?", (key,)
        ).fetchone()
    return None if row is None else str(row[0])


def _write_old_index(db: Path, path: str, *, version: str) -> None:
    """Leave the index the way the old parser wrote it: a row for the fenced ``#``.

    ``notes.content_hash`` stays the file's own, so nothing but the stored
    ``section_hash`` version can make ``index()`` re-read this note.
    """

    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        note_id = int(
            connection.execute("SELECT id FROM notes WHERE path = ?", (path,)).fetchone()["id"]
        )
        connection.execute(
            "INSERT INTO sections"
            "(note_id,heading,level,ordinal,content,hash,start_line,end_line) "
            "VALUES (?,?,0,?,?,?,?,?)",
            (
                note_id,
                "fake",
                1,
                "# fake",
                hashlib.sha256(b"# fake").hexdigest(),
                4,
                5,
            ),
        )
        connection.execute(
            "INSERT OR REPLACE INTO index_versions(key,value) VALUES ('section_hash',?)",
            (version,),
        )
        connection.commit()


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_neither_fence_makes_a_section(tmp_path: Path, fence: str) -> None:
    root = _note(tmp_path, FENCE_NOTE.replace("```", fence))
    parsed = parse_markdown(root / "fence.md", root)
    assert [section.heading for section in parsed.sections] == ["Outer", "Next"]
    assert [(s.heading, s.start_line, s.end_line) for s in parsed.sections] == [
        ("Outer", 1, 6),
        ("Next", 7, 8),
    ]
    # The fenced line is body text of ``Outer``, never a section of its own.
    assert "# fake" in parsed.sections[0].content


def test_a_fence_closes_only_on_its_own_character_and_length(tmp_path: Path) -> None:
    root = _note(
        tmp_path,
        "# Outer\n"  # 1
        "````python\n"  # 2 opens four backticks
        "# fake one\n"  # 3
        "~~~\n"  # 4 another character: still inside
        "# fake two\n"  # 5
        "```\n"  # 6 shorter than the opener: still inside
        "# fake three\n"  # 7
        "```` trailing text\n"  # 8 long enough, but not a closing fence
        "# fake four\n"  # 9
        "````\n"  # 10 closes
        "after\n"  # 11
        "## Next\n"  # 12
        "end\n",  # 13
    )
    parsed = parse_markdown(root / "fence.md", root)
    assert [(s.heading, s.start_line, s.end_line) for s in parsed.sections] == [
        ("Outer", 1, 11),
        ("Next", 12, 13),
    ]


def test_an_unclosed_fence_runs_to_the_end_of_the_note(tmp_path: Path) -> None:
    root = _note(tmp_path, "# Outer\nbefore\n```\n# fake\n## Next\nend\n")
    parsed = parse_markdown(root / "fence.md", root)
    # ``## Next`` is inside the unclosed fence, so ``Outer`` owns every line.
    assert [(s.heading, s.start_line, s.end_line) for s in parsed.sections] == [("Outer", 1, 6)]


def test_the_title_fallback_skips_a_fenced_level_one_heading(tmp_path: Path) -> None:
    root = _note(tmp_path, "```\n# Fenced Title\n```\n# Real Title\nbody\n")
    assert parse_markdown(root / "fence.md", root).title == "Real Title"

    only_fenced = _note(tmp_path, "```\n# Fenced Title\n```\nbody\n", name="only.md")
    assert parse_markdown(only_fenced / "only.md", only_fenced).title == "only"


def test_the_automatic_span_is_not_cut_at_the_fence(tmp_path: Path) -> None:
    _, _, section_map, sha, text = _indexed(tmp_path, FENCE_NOTE)
    rows = section_map.sections("fence.md", sha256=sha)
    assert rows is not None and [row.heading for row in rows] == ["Outer", "Next"]

    span = locate_note_span(section_map, "fence.md", 1, sha256=sha, text=text)
    assert span == EvidenceSpan("lines", 1, 6, sha)
    body = text.splitlines()[span.start - 1 : span.end]
    assert body[0] == "# Outer" and "after" in body


def test_an_explicit_real_sibling_bound_keeps_its_meaning(tmp_path: Path) -> None:
    _, _, section_map, sha, text = _indexed(tmp_path, FENCE_NOTE)
    explicit = locate_note_span(
        section_map, "fence.md", 1, sha256=sha, text=text, next_sibling_line=7
    )
    assert explicit == EvidenceSpan("lines", 1, 6, sha)
    # A bound at or before the anchor is still not a bound.
    assert (
        locate_note_span(section_map, "fence.md", 1, sha256=sha, text=text, next_sibling_line=1)
        is None
    )
    # The last section still runs to the real end of the file.
    last = locate_note_span(section_map, "fence.md", 7, sha256=sha, text=text)
    assert last == EvidenceSpan("lines", 7, 8, sha)


def test_the_version_bump_reparses_an_index_written_by_the_old_parser(tmp_path: Path) -> None:
    assert notes_index.SECTION_HASH_VERSION == "2"
    root, db, section_map, sha, text = _indexed(tmp_path, FENCE_NOTE)
    _write_old_index(db, "fence.md", version="1")
    stale = section_map.sections("fence.md", sha256=sha)
    assert stale is not None and any(row.heading == "fake" for row in stale)

    NotesIndex(db).index(root)

    rows = section_map.sections("fence.md", sha256=sha)
    assert rows is not None and [row.heading for row in rows] == ["Outer", "Next"]
    assert _version(db, "section_hash") == "2"
    assert locate_note_span(section_map, "fence.md", 1, sha256=sha, text=text) == EvidenceSpan(
        "lines", 1, 6, sha
    )


def test_the_same_version_keeps_the_stale_rows_so_the_bump_is_what_repairs(tmp_path: Path) -> None:
    root, db, section_map, sha, _ = _indexed(tmp_path, FENCE_NOTE)
    _write_old_index(db, "fence.md", version=notes_index.SECTION_HASH_VERSION)

    NotesIndex(db).index(root)

    rows = section_map.sections("fence.md", sha256=sha)
    assert rows is not None and any(row.heading == "fake" for row in rows)
