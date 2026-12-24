"""S1 of the composed retrieval pipeline: evidence contracts + read-only SectionMap.

Line-number basis (measured, not assumed)
-----------------------------------------
``notes/index.py:616`` stores ``start_line = offset + index + 1`` where ``offset``
is the number of frontmatter lines and ``index`` the 0-based line within the
body: the file's absolute, 1-based line of the heading, frontmatter included.
PageIndex ``tree.py`` ``markdown_structure`` enumerates ``lines[start:]`` from
``start + 1`` with the same frontmatter split, so ``line_num`` is the same
absolute, 1-based line. ``test_pageindex_line_num_is_notes_index_start_line``
checks that on notes with frontmatter, a preamble and CRLF endings: every
PageIndex node's ``line_num`` equals the ``start_line`` of the ParsedSection
with that heading, and that file line is the heading line. The bases agree.

What does NOT line up (documented, not fixed here): ``ParsedSection.end_line`` is
``start_line + piece.count("\\n")`` of the stripped body, which leaves the heading
line out, so it can be one line short, and each chunk of a long section restarts
the count at ``start_line``. Headings inside fenced code are sections for the
notes index but not nodes for PageIndex. ``node_span`` therefore returns the
index's own range unless the caller gives ``next_sibling_line``.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from memfw.notes.index import NotesIndex, ParsedNote, parse_markdown
from memfw.recall.evidence import (
    EvidenceAssembler,
    EvidenceItem,
    EvidencePack,
    EvidenceSpan,
)
from memfw.recall.section_map import NotesIndexSectionMap, SectionMapReader, SectionRow

LONG_BODY = "\n".join(f"line {i} of a long section with enough words to chunk" for i in range(220))

NOTES = {
    "course/plain.md": "# A\nalpha\n\n## B\nbeta\nbeta2\n\n## C\ngamma\n",
    "course/front.md": "---\ntitle: T\ntags: [x]\n---\n# A\nalpha\n## B\nbeta\n",
    "course/preamble.md": "intro line\r\n\r\n# A\r\nalpha\r\n## B\r\nbeta\r\n",
    "course/fence.md": "# A\n```\n# not heading\n```\ntext\n## B\nb\n",
    "course/long.md": f"# Big\n{LONG_BODY}\n## After\ntail\n",
}


def _write_notes(root: Path) -> None:
    for relative, text in NOTES.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")


@pytest.fixture
def indexed(tmp_path: Path) -> tuple[NotesIndexSectionMap, Path, Path]:
    root = tmp_path / "notes"
    root.mkdir()
    _write_notes(root)
    db = tmp_path / "idx" / "notes.sqlite"
    NotesIndex(db).index(root)
    return NotesIndexSectionMap(db, root), root, db


def _parsed(root: Path, relative: str) -> ParsedNote:
    return parse_markdown(root / relative, root)


def _flat(nodes: list[dict]) -> list[dict]:
    out: list[dict] = []
    for node in nodes:
        out.append(node)
        out.extend(_flat(node["nodes"]))
    return out


def test_contracts_are_frozen_and_the_assembler_is_a_shell() -> None:
    span = EvidenceSpan("lines", 3, 9, "ab" * 32)
    with pytest.raises(AttributeError):
        span.start = 4  # type: ignore[misc]
    assert {EvidenceItem, EvidencePack}  # importable, S1 only fixes the shape
    assembler = EvidenceAssembler([], max_items=5)
    assert (assembler.max_items, assembler.snippet_chars, assembler.locators) == (5, 1200, ())
    with pytest.raises(NotImplementedError):
        assembler.assemble("q", None, policy=None)  # type: ignore[arg-type]
    assert isinstance(NotesIndexSectionMap, type)
    assert SectionMapReader and SectionRow


# --- acceptance 1: node_span == ParsedSection range --------------------------------


@pytest.mark.parametrize("relative", sorted(NOTES))
def test_node_span_matches_parsed_section_range(
    indexed: tuple[NotesIndexSectionMap, Path, Path], relative: str
) -> None:
    section_map, root, _ = indexed
    parsed = _parsed(root, relative)
    sha = section_map.file_sha256(relative)
    assert sha == parsed.content_hash  # the map hashes a file exactly as the index does
    rows = section_map.sections(relative, sha256=sha)
    assert rows is not None
    assert [(r.heading, r.start_line, r.end_line, r.hash) for r in rows] == [
        (s.heading, s.start_line, s.end_line, s.hash) for s in parsed.sections
    ]
    checked = 0
    for start in sorted({s.start_line for s in parsed.sections if s.start_line >= 1}):
        same_start = [s for s in parsed.sections if s.start_line == start]
        span = section_map.node_span(relative, start, sha256=sha)
        assert span == EvidenceSpan(
            "lines", start, max(s.end_line for s in same_start), sha
        ), (relative, start)
        checked += 1
    assert checked >= 1


def test_chunked_section_keeps_one_start_line(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, root, _ = indexed
    parsed = _parsed(root, "course/long.md")
    big = [s for s in parsed.sections if s.heading == "Big"]
    assert len(big) > 1 and len({s.start_line for s in big}) == 1  # really chunked
    sha = section_map.file_sha256("course/long.md")
    span = section_map.node_span("course/long.md", big[0].start_line, sha256=sha)
    assert span is not None and span.end == max(s.end_line for s in big)


def test_pageindex_line_num_is_notes_index_start_line(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    """Measured: both sides number lines absolutely from 1, frontmatter included."""
    tree = pytest.importorskip("memfw_adapter_pageindex.tree")
    _, root, _ = indexed
    compared = 0
    for relative in ("course/plain.md", "course/front.md", "course/preamble.md", "course/long.md"):
        text = (root / relative).read_text(encoding="utf-8")
        file_lines = text.splitlines()
        starts: dict[str, int] = {}
        for section in _parsed(root, relative).sections:
            starts.setdefault(section.heading, section.start_line)
        for node in _flat(tree.markdown_structure(text)):
            line_num = node["line_num"]
            assert file_lines[line_num - 1].lstrip("# ").strip() == node["title"], (relative, node)
            assert starts[node["title"]] == line_num, (relative, node)
            compared += 1
    assert compared >= 8


def test_pageindex_and_notes_index_differ_only_on_fenced_headings(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    """G9 in the design: a ``#`` line inside a code fence is a section, not a node."""
    tree = pytest.importorskip("memfw_adapter_pageindex.tree")
    _, root, _ = indexed
    text = (root / "course/fence.md").read_text(encoding="utf-8")
    node_lines = {n["line_num"] for n in _flat(tree.markdown_structure(text))}
    section_lines = {s.start_line for s in _parsed(root, "course/fence.md").sections}
    assert node_lines == {1, 6}
    assert section_lines - node_lines == {3}  # the fenced ``# not heading``


def test_next_sibling_line_gives_the_exact_upper_bound(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, root, _ = indexed
    relative = "course/plain.md"
    sha = section_map.file_sha256(relative)
    span = section_map.node_span(relative, 4, sha256=sha, next_sibling_line=8)  # ## B .. ## C
    assert span == EvidenceSpan("lines", 4, 7, sha)
    body = (root / relative).read_text(encoding="utf-8").splitlines()[span.start - 1 : span.end]
    assert body[0] == "## B" and "beta2" in body
    index_span = section_map.node_span(relative, 4, sha256=sha)
    assert index_span is not None and index_span.end <= span.end
    # A sibling line at or before the node is not a bound.
    assert section_map.node_span(relative, 4, sha256=sha, next_sibling_line=4) is None


def test_unanchored_line_and_bad_input_return_none(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, _, _ = indexed
    sha = section_map.file_sha256("course/plain.md")
    assert section_map.node_span("course/plain.md", 99, sha256=sha) is None
    assert section_map.node_span("course/plain.md", 0, sha256=sha) is None
    assert section_map.node_span("course/missing.md", 1, sha256=sha) is None
    assert section_map.file_sha256("../escape.md") is None


# --- acceptance 2: changed content -> sections() is None ---------------------------


def test_changed_file_makes_sections_none_until_reindexed(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, root, db = indexed
    relative = "course/plain.md"
    old = section_map.file_sha256(relative)
    assert section_map.sections(relative, sha256=old) is not None

    (root / relative).write_text(NOTES[relative] + "\n## D\nnew\n", encoding="utf-8")
    new = section_map.file_sha256(relative)
    assert new != old
    assert section_map.sections(relative, sha256=new) is None  # index still holds the old text
    assert section_map.node_span(relative, 4, sha256=new) is None
    assert section_map.node_span(relative, 4, sha256=new, next_sibling_line=8) is None
    assert section_map.sections(relative, sha256="0" * 64) is None  # any other hash

    NotesIndex(db).index(root)
    rows = section_map.sections(relative, sha256=new)
    assert rows is not None and rows[-1].heading == "D"
    assert section_map.sections(relative, sha256=old) is None


def test_unreadable_or_missing_database_is_none_not_an_error(tmp_path: Path) -> None:
    section_map = NotesIndexSectionMap(tmp_path / "nope.sqlite", tmp_path)
    assert section_map.sections("a.md", sha256="0" * 64) is None
    assert not (tmp_path / "nope.sqlite").exists()  # mode=ro never creates it
    bogus = tmp_path / "bogus.sqlite"
    bogus.write_bytes(b"not a database" * 100)
    assert NotesIndexSectionMap(bogus, tmp_path).sections("a.md", sha256="0" * 64) is None


# --- acceptance 3: read-only open writes nothing -----------------------------------


def _snapshot(directory: Path) -> tuple[int, dict[str, tuple[int, int, str]]]:
    files = {}
    for entry in sorted(directory.iterdir()):
        stat = entry.stat()
        files[entry.name] = (
            stat.st_mtime_ns,
            stat.st_size,
            hashlib.sha256(entry.read_bytes()).hexdigest(),
        )
    return os.stat(directory).st_mtime_ns, files


def test_read_only_open_leaves_index_directory_untouched(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, root, db = indexed
    before = _snapshot(db.parent)
    for relative in NOTES:
        sha = section_map.file_sha256(relative)
        section_map.sections(relative, sha256=sha)
        section_map.node_span(relative, 1, sha256=sha)
        section_map.node_span(relative, 1, sha256=sha, next_sibling_line=3)
    section_map.sections("course/plain.md", sha256="0" * 64)  # the mismatch path too
    after = _snapshot(db.parent)
    assert after == before  # directory mtime, plus every file's mtime, size and bytes
    assert sorted(before[1]) == ["notes.sqlite"]  # no -journal / -wal / -shm appeared


def test_connection_refuses_writes(indexed: tuple[NotesIndexSectionMap, Path, Path]) -> None:
    section_map, _, _ = indexed
    connection = section_map._open()
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM sections")
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE leak (x)")
    finally:
        connection.close()
