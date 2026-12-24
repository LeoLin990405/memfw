"""Section hash formula versioning: an index hashed by another formula is rebuilt once.

``sections.hash`` and the line ranges beside it are written by `_chunks`. When that
formula changes, ``memfw notes index`` cannot notice: a note whose file did not
change keeps its ``content_hash``, takes the early return, and its stored rows
stay as the old formula wrote them, so a section span reads ``None`` or the wrong
lines forever. ``index_versions`` now records the section hash formula too
(``SECTION_HASH_VERSION``), and a mismatch makes the next complete run re-read
every note through the ordinary reparse path.

What these tests pin:

* an index whose stored hashes come from an older formula is rebuilt in full
  (new section ids, current hashes, current line ranges, span back);
* an index already on the current formula still updates nothing;
* the version key is written only when a complete run finishes, so a partial or
  interrupted run leaves the notes it did not reach to be rebuilt next time.
"""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from memfw.notes import NotesIndex
from memfw.notes import index as notes_index
from memfw.notes.index import parse_markdown
from memfw.runtime.evidence import EvidenceSpan
from memfw.runtime.section_map import NotesIndexSectionMap

#: One heading, so the section owns every line after the frontmatter.
NOTE = "---\ntitle: A\n---\n# A\n\nbody one\nmore body\n"
OLD_SECTION_HASH_VERSION = "0"


def _old_formula_hash(content: str) -> str:
    """The formula before the current one: the text only, no heading."""

    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _connect(db: Path) -> Any:
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    return connection


def _section_rows(db: Path, path: str) -> list[sqlite3.Row]:
    with contextlib.closing(_connect(db)) as connection:
        return list(
            connection.execute(
                "SELECT s.id, s.hash, s.start_line, s.end_line, s.heading, s.content "
                "FROM sections s JOIN notes n ON n.id = s.note_id "
                "WHERE n.path = ? ORDER BY s.ordinal, s.id",
                (path,),
            )
        )


def _version(db: Path, key: str) -> str | None:
    with contextlib.closing(_connect(db)) as connection:
        row = connection.execute(
            "SELECT value FROM index_versions WHERE key = ?", (key,)
        ).fetchone()
    return None if row is None else str(row[0])


def _stale_index(db: Path, root: Path) -> dict[str, list[int]]:
    """Index ``root``, then rewrite it the way an older hash formula left it.

    Every stored ``sections.hash`` becomes the old content-only formula and the
    line ranges move, while ``notes.content_hash`` stays the file's own: exactly
    the state ``index()`` cannot notice by itself. Returns the old section ids.
    """

    NotesIndex(db).index(root)
    ids: dict[str, list[int]] = {}
    with contextlib.closing(_connect(db)) as connection:
        for note in connection.execute("SELECT id, path FROM notes").fetchall():
            ids[str(note["path"])] = [
                int(row["id"])
                for row in connection.execute(
                    "SELECT id FROM sections WHERE note_id = ? ORDER BY ordinal, id",
                    (int(note["id"]),),
                )
            ]
        for row in connection.execute("SELECT id, content FROM sections").fetchall():
            connection.execute(
                "UPDATE sections SET hash = ?, start_line = start_line + 3, "
                "end_line = end_line - 1 WHERE id = ?",
                (_old_formula_hash(str(row["content"])), int(row["id"])),
            )
        connection.execute(
            "INSERT OR REPLACE INTO index_versions(key, value) VALUES ('section_hash', ?)",
            (OLD_SECTION_HASH_VERSION,),
        )
        connection.commit()
    return ids


def _file_sha(db: Path, root: Path, path: str) -> str:
    sha = NotesIndexSectionMap(db, root).file_sha256(path)
    assert sha is not None
    return sha


def _span(db: Path, root: Path, path: str, line_num: int) -> EvidenceSpan | None:
    return NotesIndexSectionMap(db, root).node_span(
        path, line_num, sha256=_file_sha(db, root, path)
    )


def test_an_index_hashed_by_an_older_formula_is_rebuilt(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text(NOTE, encoding="utf-8")
    db = tmp_path / "n.sqlite"
    old_ids = _stale_index(db, root)
    parsed = parse_markdown(root / "a.md", root)
    expected = parsed.sections[0]

    # The stale rows answer no span for the section's own line.
    assert _span(db, root, "a.md", expected.start_line) is None

    counts = NotesIndex(db).index(root)

    assert counts["updated"] == 1
    assert counts["unchanged"] == 0
    rows = _section_rows(db, "a.md")
    assert {int(row["id"]) for row in rows}.isdisjoint(old_ids["a.md"])
    assert [str(row["hash"]) for row in rows] == [section.hash for section in parsed.sections]
    assert [(int(row["start_line"]), int(row["end_line"])) for row in rows] == [
        (section.start_line, section.end_line) for section in parsed.sections
    ]
    assert _version(db, "section_hash") == notes_index.SECTION_HASH_VERSION
    assert _span(db, root, "a.md", expected.start_line) == EvidenceSpan(
        "lines", expected.start_line, expected.end_line, _file_sha(db, root, "a.md")
    )


def test_an_index_on_the_current_formula_updates_nothing(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text(NOTE, encoding="utf-8")
    db = tmp_path / "n.sqlite"
    NotesIndex(db).index(root)
    before = _section_rows(db, "a.md")

    counts = NotesIndex(db).index(root)

    assert counts["updated"] == 0
    assert counts["unchanged"] == 1
    assert _section_rows(db, "a.md") == before
    assert _version(db, "section_hash") == notes_index.SECTION_HASH_VERSION


def test_a_partial_run_does_not_record_the_section_hash_version(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    for number in range(3):
        (root / f"n{number}.md").write_text(
            f"# N{number}\n\nbody {number}\n", encoding="utf-8"
        )
    db = tmp_path / "n.sqlite"
    _stale_index(db, root)

    partial = NotesIndex(db).index(root, max_files=1)

    assert partial["updated"] == 1
    assert _version(db, "section_hash") == OLD_SECTION_HASH_VERSION

    full = NotesIndex(db).index(root)

    # The note the partial run rebuilt is current; the two it never reached are not.
    assert full["updated"] == 2
    assert full["unchanged"] == 1
    assert _version(db, "section_hash") == notes_index.SECTION_HASH_VERSION


def test_an_interrupted_run_leaves_the_version_unset_and_the_rest_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    for number in range(5):
        (root / f"n{number}.md").write_text(
            f"# N{number}\n\nbody {number}\n", encoding="utf-8"
        )
    db = tmp_path / "n.sqlite"
    _stale_index(db, root)
    real = notes_index.parse_markdown
    calls = {"n": 0}

    def interrupted(path: Path, base: Path) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return real(path, base)

    with monkeypatch.context() as patch:
        patch.setattr(notes_index, "parse_markdown", interrupted)
        with pytest.raises(KeyboardInterrupt):
            NotesIndex(db).index(root, commit_every=1)

    assert calls["n"] == 3
    assert _version(db, "section_hash") == OLD_SECTION_HASH_VERSION

    full = NotesIndex(db).index(root)

    # Two notes were rebuilt before the interrupt; the other three are still
    # stale, and only a key written at the end of a complete run keeps them so.
    assert full["updated"] == 3
    assert full["unchanged"] == 2
    assert _version(db, "section_hash") == notes_index.SECTION_HASH_VERSION
    for number in range(5):
        parsed = parse_markdown(root / f"n{number}.md", root)
        assert [str(row["hash"]) for row in _section_rows(db, f"n{number}.md")] == [
            section.hash for section in parsed.sections
        ]


def test_an_index_on_the_current_formula_rereads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The half of the zero-update guard the counts cannot show.

    With both version keys current ``reparse`` is false, so an unchanged note
    takes the early return: no stored-hash ``SELECT`` and no ``UPDATE notes``.
    ``updated`` / ``unchanged`` and the stored rows read the same either way, so
    the re-read itself is counted here; without that, a mutant that always
    reparses survives every other test in this file.
    """

    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text(NOTE, encoding="utf-8")
    db = tmp_path / "n.sqlite"
    NotesIndex(db).index(root)
    before = _section_rows(db, "a.md")
    real = NotesIndex._refresh_frontmatter
    calls = {"n": 0}

    def counting(self: NotesIndex, *args: Any) -> bool:
        calls["n"] += 1
        return real(self, *args)

    with monkeypatch.context() as patch:
        patch.setattr(NotesIndex, "_refresh_frontmatter", counting)
        counts = NotesIndex(db).index(root)

    assert counts["updated"] == 0
    assert counts["unchanged"] == 1
    assert calls["n"] == 0
    assert _section_rows(db, "a.md") == before
    assert _version(db, "section_hash") == notes_index.SECTION_HASH_VERSION

    # The counter is not vacuous: drop the key and the same run does re-read.
    with contextlib.closing(_connect(db)) as connection:
        connection.execute("DELETE FROM index_versions WHERE key = 'section_hash'")
        connection.commit()

    with monkeypatch.context() as patch:
        patch.setattr(NotesIndex, "_refresh_frontmatter", counting)
        again = NotesIndex(db).index(root)

    assert again["updated"] == 0
    assert again["unchanged"] == 1
    assert calls["n"] == 1
    assert _version(db, "section_hash") == notes_index.SECTION_HASH_VERSION
