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
  re-read because of it, while the same version keeps its stale rows;
* an index whose only stale data is the title (FTS rows and vectors) is
  rebuilt too, and ends up equal to a fresh one;
* the QMD adapter's ``heading_at`` -- a mirror of the scan, because the adapter
  cannot import memfw -- agrees with it on every line, so a
  ``kh:<path>#<heading>`` reference never names a fenced ``#`` line, which the
  index has no section for.
* a rebuild during a sqlite-vec outage records the vec0 rows it cannot
  delete, and the next run that can load the extension reaps them;
* a reap resolves only the ids it read, so orphans another connection records
  between its read and its deletes keep their records and their vectors, whether
  their ids are larger or smaller than the ones it read, and a record whose
  vector is already gone is still removed;
* a run that still cannot load sqlite-vec resolves no record, so the queue
  is intact for the next run that can delete the vec0 rows;
* an index the parent commit already upgraded with the new title is not
  repaired by this branch (the documented boundary of version ``"2"``).
"""

from __future__ import annotations

import contextlib
import hashlib
import random
import sqlite3
import sys
from array import array
from pathlib import Path

import pytest
from memfw_adapter_qmd import NOTES_SPEC, handelize
from memfw_adapter_qmd.paths import heading_at
from memfw_adapter_qmd.provider import _Row, note_level

from memfw.notes import NotesIndex
from memfw.notes import index as notes_index
from memfw.notes.index import (
    HEADING_RE,
    HashEmbeddingProvider,
    _heading_lines,
    parse_markdown,
    split_frontmatter,
)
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


def _connect(db: Path) -> sqlite3.Connection:
    """A connection that can touch ``vec_sections``, the way the index opens one.

    SQLite registers an extension per connection: a ``vec0`` table written by
    ``NotesIndex`` is unusable from a connection that never loaded sqlite-vec,
    so every helper that reads or rewrites vectors loads it the way production
    does. A ``vec_sections`` table on a connection that failed to load it is a
    broken fixture, not something to skip.
    """

    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    loaded = NotesIndex(db)._load_vec(connection)
    if not loaded and connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_sections'"
    ).fetchone():
        connection.close()
        pytest.fail("vec_sections exists but sqlite-vec could not be loaded here")
    return connection


def _dump(db: Path) -> dict[str, list[tuple[object, ...]]]:
    """What the index stores, keyed by note path and section ordinal (not by id)."""

    with contextlib.closing(_connect(db)) as connection:
        out: dict[str, list[tuple[object, ...]]] = {}
        out["notes"] = [
            tuple(row) for row in connection.execute("SELECT path, title FROM notes ORDER BY path")
        ]
        out["sections"] = [
            tuple(row)
            for row in connection.execute(
                "SELECT n.path, s.ordinal, s.heading, s.content, s.hash, "
                "s.start_line, s.end_line FROM sections s JOIN notes n ON n.id = s.note_id "
                "ORDER BY n.path, s.ordinal"
            )
        ]
        out["fts"] = [
            tuple(row)
            for row in connection.execute(
                "SELECT n.path, s.ordinal, f.heading, f.title FROM sections_fts f "
                "JOIN sections s ON s.id = f.rowid JOIN notes n ON n.id = s.note_id "
                "ORDER BY n.path, s.ordinal"
            )
        ]
        out["fts_orphans"] = [
            (int(row[0]),)
            for row in connection.execute(
                "SELECT rowid FROM sections_fts WHERE rowid NOT IN (SELECT id FROM sections)"
            )
        ]
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('vec_sections', 'section_vectors')"
        ).fetchone()
        out["vectors"] = []
        out["vector_orphans"] = []
        if table is not None:
            name = str(table[0])
            column = "embedding" if name == "vec_sections" else "data"
            out["vectors"] = [
                tuple(row)
                for row in connection.execute(
                    f"SELECT n.path, s.ordinal, v.{column} FROM {name} v "
                    "JOIN sections s ON s.id = v.section_id JOIN notes n ON n.id = s.note_id "
                    "ORDER BY n.path, s.ordinal"
                )
            ]
            out["vector_orphans"] = [
                (int(row[0]),)
                for row in connection.execute(
                    f"SELECT section_id FROM {name} "
                    "WHERE section_id NOT IN (SELECT id FROM sections)"
                )
            ]
    return out


def _write_title_only_stale_index(
    db: Path, path: str, *, old_title: str, embedder: HashEmbeddingProvider
) -> None:
    """Leave the index the way the old parser's title fallback wrote it.

    The file, its ``content_hash`` and every section row stay current: the old
    parser split this note into the same sections, so only the title-derived
    data is old -- ``notes.title``, the ``sections_fts.title`` of each section
    and the vectors, which were embedded from the old title. ``section_hash``
    is recorded as ``"1"``, so only the version bump makes ``index()`` re-read
    the note.
    """

    with contextlib.closing(_connect(db)) as connection:
        note_id = int(
            connection.execute("SELECT id FROM notes WHERE path = ?", (path,)).fetchone()["id"]
        )
        rows = connection.execute(
            "SELECT id, heading, content FROM sections WHERE note_id = ? ORDER BY ordinal, id",
            (note_id,),
        ).fetchall()
        connection.execute("UPDATE notes SET title = ? WHERE id = ?", (old_title, note_id))
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('vec_sections', 'section_vectors')"
        ).fetchone()
        for row in rows:
            section_id = int(row["id"])
            connection.execute(
                "UPDATE sections_fts SET title = ? WHERE rowid = ?", (old_title, section_id)
            )
            if table is None:
                continue
            name = str(table[0])
            text = (
                old_title + "\n" + str(row["heading"]) + "\n" + str(row["content"])
            )[: notes_index.EMBED_MAX_CHARS]
            blob = array("f", embedder.embed([text], role="document")[0]).tobytes()
            # Delete and insert, the way the index itself writes vectors.
            connection.execute(f"DELETE FROM {name} WHERE section_id = ?", (section_id,))
            if name == "vec_sections":
                connection.execute(
                    "INSERT INTO vec_sections(section_id, embedding) VALUES (?, ?)",
                    (section_id, blob),
                )
            else:
                connection.execute(
                    "INSERT INTO section_vectors(section_id, dim, data) VALUES (?, ?, ?)",
                    (section_id, embedder.dimension, blob),
                )
        connection.execute(
            "INSERT OR REPLACE INTO index_versions(key, value) VALUES ('section_hash', '1')"
        )
        connection.commit()


def test_a_title_only_change_rebuilds_fts_and_vectors_on_upgrade(tmp_path: Path) -> None:
    """A stale title must not survive in FTS or in the vectors after the upgrade.

    Two notes: the old parser took the first one's title from a fenced line,
    the second mentions that file name in its body, so a search for it has to
    return both -- a single-note fixture would hide a stale FTS row behind
    the substring fallback.
    """

    root = tmp_path / "notes"
    root.mkdir()
    (root / "UniqueFilename.md").write_text("#\n```python\nsample\n```\n", encoding="utf-8")
    (root / "other.md").write_text("# Elsewhere\nUniqueFilename\n", encoding="utf-8")
    embedder = HashEmbeddingProvider(dimension=32)
    upgraded = tmp_path / "upgraded.sqlite"
    fresh = tmp_path / "fresh.sqlite"
    NotesIndex(upgraded, embedder=embedder).index(root)
    _write_title_only_stale_index(
        upgraded, "UniqueFilename.md", old_title="```python", embedder=embedder
    )
    NotesIndex(fresh, embedder=embedder).index(root)
    stale = _dump(upgraded)
    assert ("UniqueFilename.md", "```python") in stale["notes"]
    assert stale["fts"] != _dump(fresh)["fts"]
    assert stale["vectors"] != _dump(fresh)["vectors"]

    counts = NotesIndex(upgraded, embedder=embedder).index(root)

    assert counts["updated"] == 1 and counts["unchanged"] == 1
    after = _dump(upgraded)
    assert after == _dump(fresh)
    assert after["fts_orphans"] == [] and after["vector_orphans"] == []
    hits = NotesIndex(upgraded, embedder=embedder).search("UniqueFilename", mode="fts", limit=10)
    assert {hit.path for hit in hits} == {"UniqueFilename.md", "other.md"}


# --------------------------------------------------------------------------- QMD
#
# ``heading_at`` (``memfw_adapter_qmd.paths``) names the section of a QMD hit in a
# ``kh:<path>#<heading>`` reference. It claimed to follow the heading rule above
# but matched ``HEADING_RE`` on every line, so a hit in a code fence produced a
# reference to a section this index does not have. The adapter ships as a wheel
# installed without memfw and cannot import this module, so it mirrors the fence
# rule; the tests below pin the mirror against the real scan.

#: The review's end-to-end repro: ``# install`` is a comment inside a fence.
QMD_FENCED = "# A\n```bash\n# install\nmake\n```\nafter\n"

#: ``(id, note text)``. Every line of every note is compared with the scan above.
QMD_CASES = (
    ("fenced", QMD_FENCED),
    (
        "four_backticks",
        "# Outer\n````python\n# fake one\n~~~\n# fake two\n```\n# fake three\n"
        "```` trailing text\n# fake four\n````\nafter\n## Next\nend\n",
    ),
    ("other_character_same_length", "# Outer\n````\n~~~~\n# fake\n````\nafter\n## Next\nend\n"),
    ("inline_info_with_backtick", "# Outer\n```code```\n# real\nbody\n"),
    ("four_space_indent", "# Outer\n    ```\n# real\nbody\n"),
    ("tilde_info_with_backtick", "# Outer\n~~~ `x`\n# fake\n~~~\n## Next\nend\n"),
    ("unclosed", "# Outer\nbefore\n```\n# fake\n## Next\nend\n"),
    ("crlf", "# Outer\r\n```\r\n# fake\r\n```\r\nafter\r\n## Next\r\nend\r\n"),
    ("frontmatter", "---\ntitle: t\n---\n# A\n```\n# install\n```\nafter\n"),
)

#: What the sweep composes notes from: real and fake headings, every fence rule
#: (both characters, longer runs, info strings, up to four spaces of indent,
#: closing lines with trailing text) and plain body text.
QMD_SWEEP_LINES = (
    "# A",
    "## B",
    "### C",
    "###### F",
    "####### seven",
    "#NoSpace",
    "#\tTab H",
    "  # Indented",
    "# Trailing   ",
    "```",
    "````",
    "`````",
    "~~~",
    "~~~~",
    "```python",
    "~~~ text",
    "``` with `tick`",
    "~~~ `x`",
    "   ```",
    "    ```",
    "````   ",
    "```   ",
    "``` trailing",
    "~~~ x",
    "text",
    "",
    "    indented",
    "\ttab",
)


def _notes_heading_at_or_above(text: str, line: int) -> str:
    """The last real heading at or above 1-based ``line``, by the index's own scan."""

    _, body, offset = split_frontmatter(text)
    last = ""
    for index, match in _heading_lines(body.splitlines(keepends=True)):
        if offset + index + 1 <= line:
            last = match.group(2).strip()
    return last


def test_qmd_heading_at_never_reads_a_fenced_hash_line() -> None:
    lines = QMD_FENCED.splitlines(keepends=True)
    # Lines 3-5 are the fence: a hit there belongs to the heading above it.
    assert [heading_at(lines, line, body_start=0) for line in (3, 4, 5, 6)] == ["A"] * 4
    assert heading_at(lines, 1, body_start=0) == "A"
    assert heading_at(lines, 0, body_start=0) == ""  # out of range: unchanged
    assert heading_at(lines, 99, body_start=0) == ""


@pytest.mark.parametrize(
    "text", [text for _, text in QMD_CASES], ids=[name for name, _ in QMD_CASES]
)
def test_qmd_heading_at_agrees_with_the_notes_scan_on_every_line(text: str) -> None:
    lines = text.splitlines(keepends=True)
    body_start = split_frontmatter(text)[2]
    # The adapter's frontmatter split is a mirror too; it must land on the same body.
    assert note_level(text, "shared")[1] == body_start
    for line in range(1, len(lines) + 1):
        assert heading_at(lines, line, body_start=body_start) == _notes_heading_at_or_above(
            text, line
        ), f"line {line}"


def test_qmd_heading_at_agrees_with_the_notes_scan_on_random_notes() -> None:
    """The fixed cases each pin one rule; this one pins their combinations."""

    rng = random.Random(20261224)
    with_a_fenced_heading = 0
    for _ in range(300):
        newline = "\r\n" if rng.random() < 0.3 else "\n"
        text = newline.join(rng.choices(QMD_SWEEP_LINES, k=rng.randint(1, 14))) + newline
        lines = text.splitlines(keepends=True)
        matched = sum(1 for line in lines if HEADING_RE.match(line.rstrip("\n")))
        with_a_fenced_heading += matched > len(_heading_lines(lines))
        for line in range(1, len(lines) + 1):
            assert heading_at(lines, line, body_start=0) == _notes_heading_at_or_above(
                text, line
            ), (text, line)
    # Not a vacuous sweep: most notes have a ``#`` line the index does not read.
    assert with_a_fenced_heading >= 100


@pytest.mark.parametrize("line", [3, 4, 5, 6])
def test_a_qmd_hit_inside_a_fence_references_the_real_heading(tmp_path: Path, line: int) -> None:
    """End to end through ``QmdNotesProvider._map``: never ``kh:bash.md#install``."""

    (tmp_path / "bash.md").write_text(QMD_FENCED, encoding="utf-8")
    provider = NOTES_SPEC.factory(
        {
            "endpoint": "http://127.0.0.1:1/mcp",  # _map never calls QMD
            "collection": "kh",
            "notes_root": str(tmp_path),
            "legacy_privacy": "shared",
        }
    )
    row = _Row(file="kh/" + handelize("bash.md"), score=1.0, line=line)
    assert provider._map(row, tenant="") == ("kh:bash.md#A", "path")
def test_a_rebuild_without_sqlite_vec_leaves_no_orphan_vectors_once_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild that cannot load sqlite-vec must not leave orphan vectors behind.

    ``vec_sections`` can only be touched by a connection that loaded the
    extension. A rebuild during an outage deletes the ``sections`` rows while
    their vec0 rows survive, and nothing else ever removes them: once the
    extension is back they still take candidate slots away from live sections.
    The ids the outage could not delete are recorded and reaped by the next
    run that can load the extension.
    """

    pytest.importorskip("sqlite_vec")

    root = tmp_path / "notes"
    root.mkdir()
    (root / "UniqueFilename.md").write_text("#\n```python\nsample\n```\n", encoding="utf-8")
    (root / "other.md").write_text("# Elsewhere\nUniqueFilename\n", encoding="utf-8")
    embedder = HashEmbeddingProvider(dimension=32)
    db = tmp_path / "outage.sqlite"
    fresh = tmp_path / "fresh.sqlite"
    NotesIndex(db, embedder=embedder).index(root)
    _write_title_only_stale_index(
        db, "UniqueFilename.md", old_title="```python", embedder=embedder
    )
    NotesIndex(fresh, embedder=embedder).index(root)

    with contextlib.closing(_connect(db)) as connection:
        row = connection.execute(
            "SELECT s.heading, s.content FROM sections s JOIN notes n ON n.id = s.note_id "
            "WHERE n.path = ? ORDER BY s.ordinal, s.id LIMIT 1",
            ("UniqueFilename.md",),
        ).fetchone()
    assert row is not None
    # The text the stale vector was embedded from: it stays the nearest
    # neighbour of itself, so it wins the single candidate slot below.
    stale_text = ("```python\n" + str(row["heading"]) + "\n" + str(row["content"]))[
        : notes_index.EMBED_MAX_CHARS
    ]

    # The outage: sqlite-vec cannot be imported and no embedder is configured,
    # so this run writes no vector at all while it rebuilds the note.
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    NotesIndex(db).index(root)
    monkeypatch.undo()

    assert _dump(db)["vector_orphans"], "the outage must leave the stale vec0 rows"
    with contextlib.closing(_connect(db)) as connection:
        pending = [
            int(row[0]) for row in connection.execute("SELECT section_id FROM vec_orphan_sections")
        ]
    assert pending, "the outage run must record what it could not delete"

    NotesIndex(db, embedder=embedder).index(root)

    after = _dump(db)
    assert after == _dump(fresh)
    assert after["vector_orphans"] == [] and after["fts_orphans"] == []
    with contextlib.closing(_connect(db)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM vec_orphan_sections").fetchone()[0] == 0
    hits = NotesIndex(db, embedder=embedder).search(
        stale_text, mode="vector", limit=1, candidates=1
    )
    assert hits, "an orphan vector must not take the only candidate slot"


def test_an_index_already_upgraded_with_the_new_title_is_not_repaired(tmp_path: Path) -> None:
    """The documented boundary of ``SECTION_HASH_VERSION = "2"``, not a promise.

    The parent commit wrote the new ``notes.title`` while ``sections_fts`` and
    the vectors kept the old one. This branch re-reads a note only when the
    stored version differs or ``notes.title`` disagrees with the parsed title,
    so such an index looks current and keeps its stale derived rows: it needs
    a one-time rebuild (delete the database and index again). No released
    version contains that parent commit.
    """

    root = tmp_path / "notes"
    root.mkdir()
    (root / "UniqueFilename.md").write_text("#\n```python\nsample\n```\n", encoding="utf-8")
    embedder = HashEmbeddingProvider(dimension=32)
    db = tmp_path / "already.sqlite"
    fresh = tmp_path / "fresh.sqlite"
    NotesIndex(db, embedder=embedder).index(root)
    NotesIndex(fresh, embedder=embedder).index(root)
    with contextlib.closing(_connect(db)) as connection:
        note_id = int(
            connection.execute(
                "SELECT id FROM notes WHERE path = ?", ("UniqueFilename.md",)
            ).fetchone()["id"]
        )
        for row in connection.execute(
            "SELECT id FROM sections WHERE note_id = ? ORDER BY ordinal, id", (note_id,)
        ).fetchall():
            connection.execute(
                "UPDATE sections_fts SET title = ? WHERE rowid = ?",
                ("```python", int(row["id"])),
            )
        connection.commit()

    before = _dump(db)["fts"]
    counts = NotesIndex(db, embedder=embedder).index(root)

    assert counts["updated"] == 0 and counts["unchanged"] == 1
    assert _dump(db)["fts"] == before
    assert _dump(db)["fts"] != _dump(fresh)["fts"]


def _index_with_orphan_vectors(
    tmp_path: Path, embedder: HashEmbeddingProvider, section_ids: list[int]
) -> Path:
    """A database whose ``vec_sections`` holds exactly ``section_ids``, all orphans.

    The ``sections`` rows are gone, so a vector search can only return these
    rows. The stored identity stays the embedder's own, so ``_vector_search``
    compares them instead of refusing the projection. A ``vec_sections`` table
    that cannot be created or read here is a broken fixture, not a skip.
    """

    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text("# A\nbody\n", encoding="utf-8")
    db = tmp_path / "reap.sqlite"
    NotesIndex(db, embedder=embedder).index(root)
    rows = [
        (section_id, array("f", embedder.embed([f"orphan {section_id}"])[0]).tobytes())
        for section_id in section_ids
    ]
    with contextlib.closing(_connect(db)) as connection:
        connection.execute("DELETE FROM vec_sections")
        connection.execute("DELETE FROM sections_fts")
        connection.execute("DELETE FROM sections")
        connection.executemany(
            "INSERT INTO vec_sections(section_id, embedding) VALUES (?, ?)", rows
        )
        connection.commit()
    return db


def test_a_reap_keeps_the_records_another_connection_added_after_its_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reap resolves the ids it read, never the whole queue.

    Connection A reads the queue and sees one id; connection B then records 52
    more orphans and commits before A deletes anything. Clearing the table
    would drop B's records, and their vec0 rows would stay behind for good,
    taking candidate slots away from live sections in every later search.
    """

    embedder = HashEmbeddingProvider(dimension=32)
    db = _index_with_orphan_vectors(tmp_path, embedder, list(range(1, 54)))

    reaper = NotesIndex(db, embedder=embedder)
    connection = reaper._connect()
    assert reaper._load_vec(connection), "sqlite-vec must load: this reap needs vec0"
    reaper._defer_vector_deletes(connection, [1])
    connection.commit()

    fired: list[str] = []
    real_has_table = NotesIndex._has_table

    def interleaved(conn: sqlite3.Connection, name: str) -> bool:
        if name == "vec_sections" and not fired:
            # The pause point: A has read the queue and has deleted nothing yet.
            fired.append(name)
            with contextlib.closing(_connect(db)) as other:
                other.executemany(
                    "INSERT OR IGNORE INTO vec_orphan_sections(section_id) VALUES (?)",
                    [(section_id,) for section_id in range(2, 54)],
                )
                other.commit()
        return real_has_table(conn, name)

    monkeypatch.setattr(NotesIndex, "_has_table", staticmethod(interleaved))
    resolved = reaper._reap_orphan_vectors(connection)
    monkeypatch.undo()
    connection.close()

    assert fired, "the reap never reached the point between its read and its deletes"
    assert resolved == 1

    with contextlib.closing(_connect(db)) as check:
        pending = [
            int(row[0])
            for row in check.execute(
                "SELECT section_id FROM vec_orphan_sections ORDER BY section_id"
            )
        ]
        stored = [
            int(row[0])
            for row in check.execute("SELECT section_id FROM vec_sections ORDER BY section_id")
        ]
        hits = NotesIndex(db, embedder=embedder)._vector_search(check, "orphan 7", limit=53)

    assert pending == list(range(2, 54)), "B's records must survive A's reap"
    assert stored == list(range(2, 54)), "A may only delete the vector it read"
    assert {section_id for section_id, _ in hits} == set(range(2, 54))
    assert hits[0][0] == 7, "the surviving vectors must still be searchable"


def test_a_reap_keeps_smaller_ids_another_connection_added_after_its_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reverse order: the ids B records are all smaller than the one A read.

    The test above has A read the smallest id and B add larger ones, so a reap
    that deletes ``section_id <= max(ids read)`` instead of the exact ids would
    still pass it. Here A reads 53 and B then records 1..52, which is a real
    order: an orphan id belongs to whichever section was deleted, and a note
    indexed long ago has smaller ids than one indexed yesterday. A range
    delete up to 53 would take B's records and their vec0 rows with it.

    The fixture writes the vec0 rows with explicit ids and no ``sections``
    rows, so ``AUTOINCREMENT`` does not limit the ids this test can choose.
    """

    embedder = HashEmbeddingProvider(dimension=32)
    db = _index_with_orphan_vectors(tmp_path, embedder, list(range(1, 54)))

    reaper = NotesIndex(db, embedder=embedder)
    connection = reaper._connect()
    assert reaper._load_vec(connection), "sqlite-vec must load: this reap needs vec0"
    reaper._defer_vector_deletes(connection, [53])
    connection.commit()

    fired: list[str] = []
    real_has_table = NotesIndex._has_table

    def interleaved(conn: sqlite3.Connection, name: str) -> bool:
        if name == "vec_sections" and not fired:
            # The pause point: A has read [53] and has deleted nothing yet.
            fired.append(name)
            with contextlib.closing(_connect(db)) as other:
                other.executemany(
                    "INSERT OR IGNORE INTO vec_orphan_sections(section_id) VALUES (?)",
                    [(section_id,) for section_id in range(1, 53)],
                )
                other.commit()
        return real_has_table(conn, name)

    monkeypatch.setattr(NotesIndex, "_has_table", staticmethod(interleaved))
    resolved = reaper._reap_orphan_vectors(connection)
    monkeypatch.undo()
    connection.close()

    assert fired, "the reap never reached the point between its read and its deletes"
    assert resolved == 1

    with contextlib.closing(_connect(db)) as check:
        pending = [
            int(row[0])
            for row in check.execute(
                "SELECT section_id FROM vec_orphan_sections ORDER BY section_id"
            )
        ]
        stored = [
            int(row[0])
            for row in check.execute("SELECT section_id FROM vec_sections ORDER BY section_id")
        ]
        hits = NotesIndex(db, embedder=embedder)._vector_search(check, "orphan 7", limit=53)

    assert pending == list(range(1, 53)), "B's smaller records must survive A's reap"
    assert stored == list(range(1, 53)), "A may only delete the vector it read, 53"
    assert {section_id for section_id, _ in hits} == set(range(1, 53))
    assert hits[0][0] == 7, "the surviving vectors must still be searchable"


def test_a_reap_keeps_ids_another_connection_added_between_the_ids_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scattered ids: A reads 2 and 53, B then records 1 and 3..52.

    Both tests above have A read a single id, so ``min(ids) == max(ids)`` and a
    reap that deletes the whole range ``min(ids) <= section_id <= max(ids)``
    behaves exactly like one that deletes the exact ids: neither test can tell
    them apart. Here the ids A read are not contiguous, B's ids sit below, in
    between and nowhere above them, and only an exact-id delete keeps every
    one of B's records and vectors.
    """

    embedder = HashEmbeddingProvider(dimension=32)
    db = _index_with_orphan_vectors(tmp_path, embedder, list(range(1, 54)))
    read_by_a = [2, 53]
    added_by_b = [1, *range(3, 53)]

    reaper = NotesIndex(db, embedder=embedder)
    connection = reaper._connect()
    assert reaper._load_vec(connection), "sqlite-vec must load: this reap needs vec0"
    reaper._defer_vector_deletes(connection, read_by_a)
    connection.commit()

    fired: list[str] = []
    real_has_table = NotesIndex._has_table

    def interleaved(conn: sqlite3.Connection, name: str) -> bool:
        if name == "vec_sections" and not fired:
            # The pause point: A has read [2, 53] and has deleted nothing yet.
            fired.append(name)
            with contextlib.closing(_connect(db)) as other:
                other.executemany(
                    "INSERT OR IGNORE INTO vec_orphan_sections(section_id) VALUES (?)",
                    [(section_id,) for section_id in added_by_b],
                )
                other.commit()
        return real_has_table(conn, name)

    monkeypatch.setattr(NotesIndex, "_has_table", staticmethod(interleaved))
    resolved = reaper._reap_orphan_vectors(connection)
    monkeypatch.undo()
    connection.close()

    assert fired, "the reap never reached the point between its read and its deletes"
    assert resolved == 2

    with contextlib.closing(_connect(db)) as check:
        pending = [
            int(row[0])
            for row in check.execute(
                "SELECT section_id FROM vec_orphan_sections ORDER BY section_id"
            )
        ]
        stored = [
            int(row[0])
            for row in check.execute("SELECT section_id FROM vec_sections ORDER BY section_id")
        ]
        hits = NotesIndex(db, embedder=embedder)._vector_search(check, "orphan 7", limit=53)

    assert pending == added_by_b, "B's records between A's ids must survive A's reap"
    assert stored == added_by_b, "A may only delete the vectors it read, 2 and 53"
    assert {section_id for section_id, _ in hits} == set(added_by_b)
    assert not set(read_by_a) & set(pending), "A's records must be resolved"
    assert not set(read_by_a) & set(stored), "A's vectors must be deleted"
    assert hits[0][0] == 7, "the surviving vectors must still be searchable"


def test_a_reap_resolves_a_record_whose_vector_is_already_gone(tmp_path: Path) -> None:
    """A recorded id with no vec0 row left must not keep the queue from draining."""

    embedder = HashEmbeddingProvider(dimension=32)
    db = _index_with_orphan_vectors(tmp_path, embedder, [1])

    reaper = NotesIndex(db, embedder=embedder)
    with contextlib.closing(reaper._connect()) as connection:
        assert reaper._load_vec(connection), "sqlite-vec must load: this reap needs vec0"
        # 900 has no vec0 row at all: a malformed record must still be removed.
        reaper._defer_vector_deletes(connection, [1, 900])
        connection.commit()

        assert reaper._reap_orphan_vectors(connection) == 2
        assert reaper._reap_orphan_vectors(connection) == 0
        remaining = [
            int(row[0]) for row in connection.execute("SELECT section_id FROM vec_orphan_sections")
        ]
        stored = [
            int(row[0]) for row in connection.execute("SELECT section_id FROM vec_sections")
        ]

    assert remaining == []
    assert stored == []


def test_a_run_still_without_sqlite_vec_keeps_the_records_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the extension is still unavailable, the records stay queued.

    ``_reap_orphan_vectors`` runs at the start of every ``index()``. A second
    run during the same outage cannot delete the vec0 rows either; resolving
    the records anyway would drop the only note of which rows are orphans, so
    they would survive every later run and keep taking candidate slots.

    No sqlite-vec is needed here, so the guard is checked wherever this runs.
    ``vec_sections`` is an ordinary table: the reaper decides by the name
    in ``sqlite_master`` and ``vec_enabled``, so the same branch runs. A real
    vec0 table would turn a missing guard into "no such module: vec0" instead
    of the failed assertion this test is meant to produce. The outage itself
    is real: ``sqlite_vec`` cannot be imported, so ``_load_vec`` fails the
    way it does in production.
    """

    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text("# A\nbody\n", encoding="utf-8")
    db = tmp_path / "still-out.sqlite"
    orphans = [900, 901]

    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    NotesIndex(db).index(root)
    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.execute(
            "CREATE TABLE vec_sections (section_id INTEGER PRIMARY KEY, embedding BLOB)"
        )
        connection.executemany(
            "INSERT INTO vec_sections(section_id, embedding) VALUES (?, ?)",
            [(section_id, b"\0" * 4) for section_id in orphans],
        )
        NotesIndex(db)._defer_vector_deletes(connection, orphans)
        connection.commit()

    def queued() -> tuple[list[int], list[int]]:
        with contextlib.closing(sqlite3.connect(db)) as check:
            pending = [
                int(row[0])
                for row in check.execute(
                    "SELECT section_id FROM vec_orphan_sections ORDER BY section_id"
                )
            ]
            stored = [
                int(row[0])
                for row in check.execute("SELECT section_id FROM vec_sections ORDER BY section_id")
            ]
        return pending, stored

    # The next run, still in the outage: the real index() path reaps first.
    still_out = NotesIndex(db)
    still_out.index(root)
    assert still_out.vec_enabled is False, "the outage must reach the reaper"
    assert queued() == (orphans, orphans), "the records must wait for a run with vec0"

    with contextlib.closing(sqlite3.connect(db)) as connection:
        assert still_out._load_vec(connection) is False
        assert still_out._reap_orphan_vectors(connection) == 0
    assert queued() == (orphans, orphans)

    # A later run that can delete the rows still finds every record.
    monkeypatch.undo()
    back = NotesIndex(db)
    back.vec_enabled = True  # the plain stand-in needs no extension to delete from
    with contextlib.closing(sqlite3.connect(db)) as connection:
        assert back._reap_orphan_vectors(connection) == len(orphans)
    assert queued() == ([], [])
