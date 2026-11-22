"""Chunk ids, inherited privacy, and shared index inputs on a fabricated note."""

from __future__ import annotations

from memfw.retrieval.note_chunks import bm25_inputs, chunk_note, qdrant_inputs, qmd_inputs

SHORT = """---
privacy: local-private
---
# Alpha
tiny

## Beta
This paragraph is long enough to remain its own chunk in the fabricated note.
"""

LONG_BODY = "word " * 900
LONG = f"""---
sensitivity: shared
---
# Alpha
{LONG_BODY}

## Beta
{LONG_BODY}
"""


def test_ids_are_stable_and_carry_the_path_and_heading() -> None:
    first = chunk_note("./notes/made-up.md", SHORT)
    second = chunk_note("./notes/made-up.md", SHORT)
    assert [chunk.id for chunk in first.chunks] == [chunk.id for chunk in second.chunks]
    assert first.chunks[0].path == "notes/made-up.md"
    assert all(chunk.id.startswith("note:notes/made-up.md#") for chunk in first.chunks)
    assert any("Alpha" in chunk.id for chunk in first.chunks)
    assert all(chunk.privacy == "local-private" for chunk in first.chunks)


def test_short_section_merges_forward() -> None:
    chunks = chunk_note("notes/made-up.md", SHORT).chunks
    assert len(chunks) == 1
    assert "tiny" in chunks[0].text
    assert "paragraph" in chunks[0].text


def test_three_views_use_the_same_chunks() -> None:
    note = chunk_note("notes/made-up.md", SHORT)
    qmd = qmd_inputs(note.chunks)
    bm25 = bm25_inputs(note.chunks)
    vectors = qdrant_inputs(note.chunks)
    assert [row.text for row in qmd] == [chunk.text for chunk in note.chunks]
    assert {row.id for row in bm25} == {chunk.id for chunk in note.chunks}
    assert {row.id for row in vectors} == {chunk.id for chunk in note.chunks}
    assert vectors[0].privacy == "local-private"


def test_short_note_has_no_page_tree_and_long_note_does() -> None:
    short = chunk_note("notes/made-up.md", SHORT)
    assert short.pageindex == ()
    long_note = chunk_note("notes/long-made-up.md", LONG)
    assert long_note.pageindex
    assert {node.heading_path for node in long_note.pageindex} >= {"Alpha", "Alpha / Beta"}
    assert all(node.chunk_ids for node in long_note.pageindex)
    assert all(chunk.privacy == "shared" for chunk in long_note.chunks)
