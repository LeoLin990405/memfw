"""S1 of the composed retrieval pipeline: evidence contracts + read-only SectionMap.

Line-number basis (measured, not assumed)
-----------------------------------------
``notes/index.py:727`` stores ``start_line = offset + index + 1`` where ``offset``
is the number of frontmatter lines and ``index`` the 0-based line within the
body: the file's absolute, 1-based line of the heading, frontmatter included.
PageIndex ``tree.py`` ``markdown_structure`` enumerates ``lines[start:]`` from
``start + 1`` with the same frontmatter split, so ``line_num`` is the same
absolute, 1-based line. ``test_pageindex_line_num_is_notes_index_start_line``
checks that on notes with frontmatter, a preamble and CRLF endings: every
PageIndex node's ``line_num`` equals the ``start_line`` of the ParsedSection
with that heading, and that file line is the heading line. The bases agree.

What the index's ``end_line`` means (fixed in S3, see the tests at the end): the
file line of the last character of a chunk, heading line included; every chunk of
a long section keeps the section's ``start_line`` and the last chunk ends on the
section's last text line; a preamble starts on its first body line (older indexes
stored 0 and a one-line-short end, and are rewritten in place by the next
``NotesIndex.index`` run). A ``#`` line inside a code fence is neither a section
for the notes index nor a node for PageIndex. The fence corpus below also
checks QMD's heading at each line. ``node_span`` without ``next_sibling_line``
returns the index's own range; the assembler path always passes the bound.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from memfw.notes.index import NotesIndex, ParsedNote, parse_markdown
from memfw.recall.kernel import TieredOutcome
from memfw.recall.policy import FilterPolicy
from memfw.runtime.evidence import (
    EvidenceAssembler,
    EvidenceItem,
    EvidencePack,
    EvidenceSpan,
    locate_note_span,
)
from memfw.runtime.section_map import NotesIndexSectionMap, SectionMapReader, SectionRow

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


def test_contracts_are_frozen_and_an_empty_outcome_gives_an_empty_pack() -> None:
    span = EvidenceSpan("lines", 3, 9, "ab" * 32)
    with pytest.raises(AttributeError):
        span.start = 4  # type: ignore[misc]
    assert {EvidenceItem, EvidencePack}  # importable, S1 only fixes the shape
    assembler = EvidenceAssembler([], max_items=5)
    assert (assembler.max_items, assembler.snippet_chars, assembler.locators) == (5, 1200, ())
    outcome = TieredOutcome(found=False, hits=(), partial=False, scope=())
    assert assembler.assemble("q", outcome, policy=FilterPolicy()) == EvidencePack(
        query="q", tier="balanced", items=(), scope=(), partial=False, degraded=()
    )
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


def test_pageindex_and_notes_index_agree_on_this_simple_fenced_fixture(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    """The notes index stopped reading a ``#`` line inside a fence as a heading.

    Keep the original simple line anchors alongside the three-way cases below,
    which cover longer fences and one-line code spans. QMD also checks the
    active heading on every line inside and after each fence.
    """
    tree = pytest.importorskip("memfw_adapter_pageindex.tree")
    _, root, _ = indexed
    text = (root / "course/fence.md").read_text(encoding="utf-8")
    node_lines = {n["line_num"] for n in _flat(tree.markdown_structure(text))}
    section_lines = {s.start_line for s in _parsed(root, "course/fence.md").sections}
    assert section_lines == node_lines == {1, 6}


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


# --- S3: end_line, chunk drift, sibling bound, preamble -----------------------------


def _last_text_line(lines: list[str], start: int, stop: int) -> int:
    """1-based number of the last non-blank line in ``lines[start-1:stop]``."""
    return max(i for i in range(start, stop + 1) if lines[i - 1].strip())


def test_end_line_includes_the_heading_line(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    _, root, _ = indexed
    for relative in ("course/plain.md", "course/front.md", "course/preamble.md"):
        lines = (root / relative).read_text(encoding="utf-8").splitlines()
        sections = _parsed(root, relative).sections
        starts = sorted({s.start_line for s in sections})
        for section in sections:
            later = [x for x in starts if x > section.start_line]
            stop = (later[0] - 1) if later else len(lines)
            assert section.end_line == _last_text_line(lines, section.start_line, stop), (
                relative,
                section.heading,
            )
            # The old rule (start + body newlines) was one short for a one-line body.
            assert section.end_line > section.start_line or not section.heading
    plain = {
        s.heading: (s.start_line, s.end_line) for s in _parsed(root, "course/plain.md").sections
    }
    assert plain == {"A": (1, 2), "B": (4, 6), "C": (8, 9)}


def test_chunked_section_end_lines_do_not_drift(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, root, _ = indexed
    relative = "course/long.md"
    lines = (root / relative).read_text(encoding="utf-8").splitlines()
    big = [s for s in _parsed(root, relative).sections if s.heading == "Big"]
    assert len(big) > 2 and {s.start_line for s in big} == {1}
    ends = [s.end_line for s in big]
    assert ends == sorted(ends) and len(set(ends)) == len(ends)  # grows chunk by chunk
    after = next(i for i, text in enumerate(lines, 1) if text == "## After")
    # The last chunk ends on the section's last non-blank line. That equals
    # ``after - 1`` only because this fixture has no blank line before "## After";
    # with trailing blank lines the end would be earlier than the next heading - 1.
    assert ends[-1] == after - 1
    for section in big:  # every chunk's end is a line holding that chunk's last text
        assert lines[section.end_line - 1].strip() == section.content.splitlines()[-1].strip()
    sha = section_map.file_sha256(relative)
    assert section_map.node_span(relative, 1, sha256=sha) == EvidenceSpan(
        "lines", 1, after - 1, sha
    )


class _SpyMap:
    """Wraps a real map and records the ``next_sibling_line`` of every call."""

    def __init__(self, inner: NotesIndexSectionMap) -> None:
        self.inner = inner
        self.calls: list[tuple[int, int | None]] = []

    def sections(self, path: str, *, sha256: str):  # noqa: ANN201
        return self.inner.sections(path, sha256=sha256)

    def node_span(self, path, line_num, *, sha256, next_sibling_line=None):  # noqa: ANN001, ANN201
        self.calls.append((line_num, next_sibling_line))
        return self.inner.node_span(
            path, line_num, sha256=sha256, next_sibling_line=next_sibling_line
        )


def test_assembler_span_path_always_passes_next_sibling_line(
    indexed: tuple[NotesIndexSectionMap, Path, Path],
) -> None:
    section_map, root, db = indexed
    relative = "course/plain.md"
    text = (root / relative).read_text(encoding="utf-8")
    sha = section_map.file_sha256(relative)
    spy = _SpyMap(section_map)
    # Derived from the rows: ``## B`` (4) runs to the line before ``## C`` (8).
    assert locate_note_span(spy, relative, 4, sha256=sha, text=text) == EvidenceSpan(
        "lines", 4, 7, sha
    )
    # Caller's own exact bound wins over the index's rows.
    assert locate_note_span(
        spy, relative, 1, sha256=sha, text=text, next_sibling_line=3
    ) == EvidenceSpan("lines", 1, 2, sha)
    # Last section: no sibling, bounded by the real end of the file (9 lines).
    assert locate_note_span(spy, relative, 8, sha256=sha, text=text) == EvidenceSpan(
        "lines", 8, 9, sha
    )
    # A bound past the end is clamped to EOF + 1.
    assert locate_note_span(
        spy, relative, 8, sha256=sha, text=text, next_sibling_line=500
    ) == EvidenceSpan("lines", 8, 9, sha)
    assert spy.calls == [(4, 8), (1, 3), (8, 10), (8, 10)]
    assert all(bound is not None for _, bound in spy.calls)

    # The index's end_line is NOT trusted: with a stale (old-rule) range stored,
    # the sibling bound still yields the true span.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sections SET end_line = start_line")
    assert section_map.node_span(relative, 4, sha256=sha) == EvidenceSpan("lines", 4, 4, sha)
    assert locate_note_span(spy, relative, 4, sha256=sha, text=text) == EvidenceSpan(
        "lines", 4, 7, sha
    )
    # Wrong text (hash mismatch) or unknown path answers None, never a guess.
    assert locate_note_span(spy, relative, 4, sha256=sha, text=text + "x") is None
    assert locate_note_span(spy, "course/missing.md", 1, sha256=sha, text=text) is None
    assert locate_note_span(spy, relative, 4, sha256="0" * 64, text=text) is None


def test_preamble_has_a_real_interval(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    files = {
        "n/front.md": "---\ntitle: T\n---\nintro one\nintro two\n\n# A\nalpha\n",
        "n/bare.md": "intro only\nsecond\n",
        "n/crlf.md": "intro\r\n\r\n# A\r\nalpha\r\n",
    }
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8", newline="")
    db = tmp_path / "idx" / "notes.sqlite"
    NotesIndex(db).index(root)
    section_map = NotesIndexSectionMap(db, root)

    def span(relative: str, line: int, **kw):  # noqa: ANN202
        return section_map.node_span(
            relative, line, sha256=section_map.file_sha256(relative), **kw
        )

    sha = section_map.file_sha256
    # Frontmatter is lines 1-3, so the preamble is lines 4-5, never line 1.
    assert [
        (s.heading, s.start_line, s.end_line) for s in _parsed(root, "n/front.md").sections
    ] == [
        ("", 4, 5),
        ("A", 7, 8),
    ]
    assert span("n/front.md", 0) == EvidenceSpan("lines", 4, 5, sha("n/front.md"))
    assert span("n/front.md", 4) == span("n/front.md", 0)
    assert span("n/front.md", 0, next_sibling_line=7) == EvidenceSpan(
        "lines", 4, 6, sha("n/front.md")
    )
    assert span("n/crlf.md", 0) == EvidenceSpan("lines", 1, 1, sha("n/crlf.md"))
    # No heading at all: no sibling, the real EOF bounds it.
    text = (root / "n/bare.md").read_text(encoding="utf-8")
    assert span("n/bare.md", 0) == EvidenceSpan("lines", 1, 2, sha("n/bare.md"))
    assert locate_note_span(
        section_map, "n/bare.md", 0, sha256=sha("n/bare.md"), text=text
    ) == EvidenceSpan("lines", 1, 2, sha("n/bare.md"))
    front = (root / "n/front.md").read_text(encoding="utf-8")
    assert locate_note_span(
        section_map, "n/front.md", 0, sha256=sha("n/front.md"), text=front
    ) == EvidenceSpan("lines", 4, 6, sha("n/front.md"))
    # A note with headings but no preamble has nothing at 0.
    assert span("n/crlf.md", 3) is not None
    plain = tmp_path / "notes" / "n" / "nohead.md"
    plain.write_text("# H\nx\n", encoding="utf-8")
    NotesIndex(db).index(root)
    assert span("n/nohead.md", 0) is None


def test_reindex_rewrites_old_rule_ranges_in_place(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text("pre\n# A\nalpha\nbeta\n## B\ngamma\n", encoding="utf-8")
    db = tmp_path / "idx" / "notes.sqlite"
    index = NotesIndex(db)
    index.index(root)
    with sqlite3.connect(db) as conn:
        good = conn.execute(
            "SELECT id, heading, start_line, end_line, hash FROM sections ORDER BY ordinal"
        ).fetchall()
        # What an older index stored: preamble at 0, end = start + body newlines.
        conn.execute("UPDATE sections SET start_line = 0, end_line = 0 WHERE heading = ''")
        conn.execute("UPDATE sections SET end_line = start_line + 1 WHERE heading = 'A'")
        conn.execute("UPDATE sections SET end_line = start_line WHERE heading = 'B'")
    section_map = NotesIndexSectionMap(db, root)
    sha = section_map.file_sha256("a.md")
    assert section_map.node_span("a.md", 0, sha256=sha) is None  # legacy preamble: no range
    counts = index.index(root)
    assert counts["unchanged"] == 1 and counts["updated"] == 0
    with sqlite3.connect(db) as conn:
        now = conn.execute(
            "SELECT id, heading, start_line, end_line, hash FROM sections ORDER BY ordinal"
        ).fetchall()
    assert now == good  # same rows (ids and hashes untouched), ranges back on the new rule
    assert [(r[1], r[2], r[3]) for r in now] == [("", 1, 1), ("A", 2, 4), ("B", 5, 6)]
    assert section_map.node_span("a.md", 0, sha256=sha) == EvidenceSpan("lines", 1, 1, sha)


# --- guards: real EOF, pinned chunk hashes, zero updates, legacy preamble -----------


@pytest.mark.parametrize(
    ("text", "anchor", "index_end", "eof"),
    [
        ("# A\nalpha\n\n## B\nbeta\n\n\n", 4, 5, 7),  # last section after another one
        ("---\ntitle: T\n---\n# A\nalpha\n \n\t\n\n", 4, 5, 8),  # frontmatter, blank-ish lines
        ("# A\r\nalpha\r\n\r\n\r\n", 1, 2, 4),  # CRLF
        ("intro\n\n\n", 0, 1, 3),  # a preamble is the last section too
        ("# A\nalpha", 1, 2, 2),  # nothing trails: both ends coincide
    ],
)
def test_last_section_runs_to_the_real_eof_with_trailing_blank_lines(
    tmp_path: Path, text: str, anchor: int, index_end: int, eof: int
) -> None:
    """Contract: the automatic EOF bound keeps trailing blank lines, ``end_line`` does not."""
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text(text, encoding="utf-8", newline="")
    db = tmp_path / "idx" / "notes.sqlite"
    NotesIndex(db).index(root)
    section_map = NotesIndexSectionMap(db, root)
    sha = section_map.file_sha256("a.md")
    read = (root / "a.md").read_text(encoding="utf-8")
    assert len(read.splitlines()) == eof  # the fixture really has that many lines
    start = anchor or 1
    assert section_map.node_span("a.md", anchor, sha256=sha) == EvidenceSpan(
        "lines", start, index_end, sha
    )
    assert locate_note_span(section_map, "a.md", anchor, sha256=sha, text=read) == EvidenceSpan(
        "lines", start, eof, sha
    )


def test_section_hashes_are_pinned(tmp_path: Path) -> None:
    """The hash recipe is stored data: changing it stops old rows from being refreshed.

    The three literals are ``printf '<heading>\\n<text>' | shasum -a 256``, computed
    outside memfw. ``text`` has its outer newlines trimmed and inner ones kept.
    """
    (tmp_path / "a.md").write_text(
        "pre\n\n# A\n\nalpha\n\nbeta\n\n\n## B\ngamma\n", encoding="utf-8"
    )
    assert [(s.heading, s.hash) for s in _parsed(tmp_path, "a.md").sections] == [
        ("", "fd047c4f05ef2a6a3e828f3abb9d4703f6af598cc032de665855fbcaf619202e"),
        ("A", "9241cecb5c9dd000723e60936276d2e52cab95f0884585c6f1689b51bcaf8e9d"),
        ("B", "1c49b52063d33f40827d346328faf6236e9f91ddb0ab5039f30168fb25a5b7f4"),
    ]
    # Every chunk of a long section hashes the heading plus that chunk's own text.
    (tmp_path / "long.md").write_text(f"# Big\n{LONG_BODY}\n", encoding="utf-8")
    chunks = _parsed(tmp_path, "long.md").sections
    assert len(chunks) > 1
    assert [s.hash for s in chunks] == [
        hashlib.sha256(f"Big\n{s.content}".encode()).hexdigest() for s in chunks
    ]


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(
            "UPDATE sections SET hash = 'other' WHERE heading = 'B'", id="last-hash-differs"
        ),
        pytest.param("DELETE FROM sections WHERE heading = 'B'", id="stored-row-missing"),
        pytest.param(
            "INSERT INTO sections(note_id,heading,level,ordinal,content,hash,start_line,end_line)"
            " SELECT note_id,'C',0,99,'c','extra',9,9 FROM sections WHERE heading = 'B'",
            id="stored-row-extra",
        ),
        pytest.param("UPDATE sections SET ordinal = 2 - ordinal", id="same-hashes-other-order"),
        pytest.param(None, id="control-hashes-match"),
    ],
)
def test_hash_sequence_mismatch_updates_nothing(tmp_path: Path, tamper: str | None) -> None:
    """All or nothing: one differing hash and no row is touched, not even the matching ones."""
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text("pre\n# A\nalpha\n## B\ngamma\n", encoding="utf-8")
    db = tmp_path / "idx" / "notes.sqlite"
    index = NotesIndex(db)
    index.index(root)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sections SET start_line = 0, end_line = 0")  # all ranges are old
        if tamper is not None:
            conn.execute(tamper)
        # Installed last, so the log holds only what the next index run does.
        conn.execute("CREATE TABLE write_log (op TEXT, row_id INTEGER)")
        for table in ("notes", "sections"):
            for op, row in (("INSERT", "NEW"), ("UPDATE", "OLD"), ("DELETE", "OLD")):
                conn.execute(
                    f"CREATE TRIGGER log_{table}_{op} AFTER {op} ON {table} BEGIN "
                    f"INSERT INTO write_log VALUES ('{op} {table}', {row}.id); END"
                )
        before = conn.execute("SELECT * FROM sections ORDER BY id").fetchall()
    conn.close()
    counts = index.index(root)
    assert counts["unchanged"] == 1 and counts["updated"] == 0
    with sqlite3.connect(db) as conn:
        log = conn.execute("SELECT op FROM write_log").fetchall()
        after = conn.execute("SELECT * FROM sections ORDER BY id").fetchall()
    conn.close()
    if tamper is None:  # the triggers do see the refresh when it is allowed
        assert log == [("UPDATE sections",)] * 3 and after != before
    else:
        assert log == [] and after == before


def test_legacy_preamble_is_none_through_locate_note_span(tmp_path: Path) -> None:
    """An index that stores ``start_line = 0`` has no real preamble range to give."""
    root = tmp_path / "notes"
    root.mkdir()
    text = "pre\n\n# A\nalpha\n"
    (root / "a.md").write_text(text, encoding="utf-8")
    db = tmp_path / "idx" / "notes.sqlite"
    index = NotesIndex(db)
    index.index(root)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE sections SET start_line = 0, end_line = 0 WHERE heading = ''")
    conn.close()
    section_map = NotesIndexSectionMap(db, root)
    sha = section_map.file_sha256("a.md")

    def locate(line: int, bound: int | None = None) -> EvidenceSpan | None:
        return locate_note_span(
            section_map, "a.md", line, sha256=sha, text=text, next_sibling_line=bound
        )

    assert locate(0) is None
    assert locate(0, 3) is None  # an explicit bound does not make up a start
    assert locate(3) == EvidenceSpan("lines", 3, 4, sha)  # headings are not affected
    index.index(root)
    assert locate(0) == EvidenceSpan("lines", 1, 2, sha)  # repaired by the next run


@pytest.mark.parametrize(
    ("middle", "visible"),
    [
        ("````py\n```\n# Hidden\n````", False),
        ("```\n~~~\n# Hidden\n```", False),
        ("~~~\n```\n# Hidden\n~~~~", False),
        ("   ~~~~info\n  ~~~\n# Hidden\n ~~~~~\t", False),
        ("  ```py\n``` not closed\n# Hidden\n   ```", False),
        ("~~~\n    ~~~\n# Hidden\n~~~", False),
        ("    ```\n# Visible", True),
        ("\t~~~\n# Visible", True),
        ("```code```\n# Visible", True),
        ("   # Indented\n# Visible", True),
    ],
)
def test_three_way_fence_headings(tmp_path: Path, middle: str, visible: bool) -> None:
    lines = ["# Start", *middle.splitlines(), "body", "## End", "tail"]
    expected = {1: "Start", len(lines) - 1: "End"}
    if visible:
        expected[len(lines) - 3] = "Visible"
    _assert_heading_parity(tmp_path, lines, expected)


@pytest.mark.parametrize("opener", ["````", "~~~"])
def test_three_way_unclosed_fence(tmp_path: Path, opener: str) -> None:
    _assert_heading_parity(
        tmp_path, ["# Start", opener, "# Hidden", "## Still hidden"], {1: "Start"}
    )


@pytest.mark.parametrize("title", ["C#", "Tag##", "Name #", "Name ##", "Name #####"])
def test_three_way_trailing_hashes(tmp_path: Path, title: str) -> None:
    _assert_heading_parity(tmp_path, [f"## {title}  ", "body"], {1: title})


def _assert_heading_parity(tmp_path: Path, lines: list[str], expected: dict[int, str]) -> None:
    from memfw_adapter_pageindex.tree import markdown_structure
    from memfw_adapter_qmd.paths import heading_at

    text = "\n".join(lines)
    path = tmp_path / "parity.md"
    path.write_text(text, encoding="utf-8")
    sections = parse_markdown(path, tmp_path).sections
    assert [(s.start_line, s.heading) for s in sections] == sorted(expected.items())
    nodes = _flat(markdown_structure(text))
    assert [(n["line_num"], n["title"]) for n in nodes] == sorted(expected.items())
    heading = ""
    for number in range(1, len(lines) + 1):
        heading = expected.get(number, heading)
        assert heading_at(lines, number, body_start=0) == heading, number
