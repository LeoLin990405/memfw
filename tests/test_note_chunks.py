"""Shared note chunks: one split feeds QMD, BM25, Qdrant and the long-note directory."""

from __future__ import annotations

from memfw.retrieval.note_chunks import (
    MAX_CHUNK_CHARS,
    MIN_CHUNK_CHARS,
    PAGEINDEX_MIN_CHARS,
    bm25_inputs,
    chunk_note,
    qdrant_inputs,
    qmd_inputs,
)


def _matches_id_formula(path: str, heading: str, chunk_id: str) -> bool:
    base = f"note:{path}#{heading}"
    if chunk_id == base:
        return True
    prefix = f"{base}#"
    suffix = chunk_id[len(prefix) :] if chunk_id.startswith(prefix) else ""
    return bool(suffix) and suffix.isdigit()


def _assert_same_chunks(note) -> None:
    """The three exports are views of this chunk tuple, not a second split."""

    qmd = note.qmd_inputs()
    bm25 = note.bm25_inputs()
    qdrant = note.qdrant_inputs()
    assert qmd == qmd_inputs(note.chunks)
    assert bm25 == bm25_inputs(note.chunks)
    assert qdrant == qdrant_inputs(note.chunks)
    chunk_ids = {chunk.id for chunk in note.chunks}
    assert {row.id for row in bm25} == {row.id for row in qdrant} == chunk_ids
    chunk_text = [chunk.text for chunk in note.chunks]
    assert [row.text for row in qmd] == [row.text for row in bm25] == chunk_text
    assert [row.path for row in qmd] == [chunk.path for chunk in note.chunks]
    assert [row.heading for row in qmd] == [chunk.heading for chunk in note.chunks]
    for row, chunk in zip(qmd, note.chunks, strict=True):
        assert row.text is chunk.text
        assert row.path in chunk.id
        assert row.heading in chunk.id
    for row, chunk in zip(bm25, note.chunks, strict=True):
        assert row.id == chunk.id
        assert row.text is chunk.text
    for row, chunk in zip(qdrant, note.chunks, strict=True):
        assert row.id == chunk.id
        assert row.text is chunk.text
        assert row.privacy == chunk.privacy


def test_constants_are_fixed() -> None:
    assert MIN_CHUNK_CHARS == 40
    assert MAX_CHUNK_CHARS == 1200
    assert PAGEINDEX_MIN_CHARS == 4000


def test_id_is_stable_and_contains_path_and_heading() -> None:
    text = (
        "# Alpha\n\n"
        + ("y" * MIN_CHUNK_CHARS)
        + "\n\n## Beta\n\n"
        + ("z" * MIN_CHUNK_CHARS)
        + "\n"
    )
    first = chunk_note("./dir\\leaf.md", text)
    second = chunk_note("dir/leaf.md", text)
    assert [chunk.id for chunk in first.chunks] == [chunk.id for chunk in second.chunks]
    assert first == second
    assert first.pageindex == ()
    headings = {chunk.heading for chunk in first.chunks}
    assert headings == {"Alpha", "Alpha / Beta"}
    for chunk in first.chunks:
        assert chunk.path == "dir/leaf.md"
        assert _matches_id_formula(chunk.path, chunk.heading, chunk.id)
        assert chunk.path in chunk.id
        assert chunk.heading in chunk.id
    nested = chunk_note("dir/./leaf.md", text)
    assert nested.chunks[0].path == "dir/./leaf.md"
    repeated = chunk_note("././dir/leaf.md", text)
    assert repeated.chunks[0].path == "dir/leaf.md"
    _assert_same_chunks(first)


def test_privacy_is_inherited_and_frontmatter_stays_out() -> None:
    text = (
        "---\n"
        "title: ignored\n"
        "sensitivity: hidden\n"
        "privacy: team\n"
        "---\n"
        "# Kept\n\n"
        + ("word " * 20)
    )
    note = chunk_note("notes/sample.md", text)
    assert note.chunks
    assert {chunk.privacy for chunk in note.chunks} == {"team"}
    assert all("title:" not in chunk.text for chunk in note.chunks)
    assert all("sensitivity:" not in chunk.text for chunk in note.chunks)
    assert all(not chunk.text.startswith("---") for chunk in note.chunks)
    sensitivity_only = "---\nsensitivity: restricted\n---\n" + ("z" * MIN_CHUNK_CHARS)
    assert chunk_note("notes/sample.md", sensitivity_only).chunks[0].privacy == "restricted"
    privacy_empty = "---\nprivacy:\nsensitivity: restricted\n---\n" + ("z" * MIN_CHUNK_CHARS)
    assert chunk_note("notes/sample.md", privacy_empty).chunks[0].privacy == ""
    crlf = "---\r\nprivacy: team\r\n---\r\n" + ("z" * MIN_CHUNK_CHARS)
    assert chunk_note("notes/sample.md", crlf).chunks[0].privacy == "team"
    bom = "\ufeff---\nprivacy: team\n---\n" + ("z" * MIN_CHUNK_CHARS)
    assert chunk_note("notes/sample.md", bom).chunks[0].privacy == "team"
    body_key = "# Kept\n\n" + ("y" * 30) + "\nprivacy: no\n"
    body_note = chunk_note("notes/sample.md", body_key)
    assert body_note.chunks[0].privacy == ""
    assert "privacy: no" in body_note.chunks[0].text


def test_short_chunk_merges_into_the_next() -> None:
    merged = "# Tiny\n\nshort\n\n# Real heading\n\n" + ("y" * MIN_CHUNK_CHARS) + "\n"
    note = chunk_note("notes/sample.md", merged)
    assert len(note.chunks) == 1
    assert note.chunks[0].heading == "Real heading"
    assert note.chunks[0].text.startswith("short")
    assert "y" * MIN_CHUNK_CHARS in note.chunks[0].text
    assert "Tiny" not in note.chunks[0].id
    almost = "# A\n\n" + ("x" * (MIN_CHUNK_CHARS - 1)) + "\n\n# B\n\n" + ("y" * MIN_CHUNK_CHARS)
    almost_note = chunk_note("notes/sample.md", almost)
    assert len(almost_note.chunks) == 1
    assert almost_note.chunks[0].heading == "B"
    assert almost_note.chunks[0].text.startswith("x" * (MIN_CHUNK_CHARS - 1))
    exact = "# A\n\n" + ("x" * MIN_CHUNK_CHARS) + "\n\n# B\n\n" + ("y" * MIN_CHUNK_CHARS)
    exact_note = chunk_note("notes/sample.md", exact)
    assert [chunk.heading for chunk in exact_note.chunks] == ["A", "B"]
    trailing = "# Real heading\n\n" + ("y" * MIN_CHUNK_CHARS) + "\n\n# Tiny\n\nshort\n"
    trailing_note = chunk_note("notes/sample.md", trailing)
    assert [chunk.heading for chunk in trailing_note.chunks] == ["Real heading", "Tiny"]
    assert trailing_note.chunks[1].text == "short"


def test_short_document_has_no_directory() -> None:
    short = chunk_note("notes/sample.md", "z" * MIN_CHUNK_CHARS)
    assert short.pageindex == ()
    assert len(short.chunks) == 1
    assert short.chunks[0].heading == "(root)"
    assert _matches_id_formula(short.chunks[0].path, short.chunks[0].heading, short.chunks[0].id)
    body = "z" * PAGEINDEX_MIN_CHARS
    note = chunk_note("notes/sample.md", body)
    assert note.pageindex == ()
    assert "".join(chunk.text for chunk in note.chunks) == body
    assert all(chunk.heading == "(root)" for chunk in note.chunks)
    with_frontmatter = "---\nprivacy: level-z\n---\n" + body
    wrapped = chunk_note("notes/sample.md", with_frontmatter)
    assert wrapped.pageindex == ()
    assert {chunk.privacy for chunk in wrapped.chunks} == {"level-z"}
    assert "".join(chunk.text for chunk in wrapped.chunks) == body
    longer = chunk_note("notes/sample.md", "z" * (PAGEINDEX_MIN_CHARS + 1))
    assert longer.pageindex
    assert longer.pageindex[0].heading_path == "(root)"
    empty = chunk_note("notes/sample.md", "")
    assert empty.chunks == ()
    assert empty.pageindex == ()
    only_fence = chunk_note("notes/sample.md", "---\nprivacy: level-z\n---\n")
    assert only_fence.chunks == ()
    assert only_fence.pageindex == ()


def test_length_split_uses_paragraphs_then_a_hard_cut() -> None:
    left = "a" * 800
    right = "b" * 800
    paragraphs = chunk_note("notes/sample.md", f"# P\n\n{left}\n\n{right}\n")
    assert [chunk.text for chunk in paragraphs.chunks] == [left, right]
    assert paragraphs.chunks[0].heading == paragraphs.chunks[1].heading == "P"
    assert paragraphs.pageindex == ()
    for chunk in paragraphs.chunks:
        assert _matches_id_formula(chunk.path, chunk.heading, chunk.id)
        assert chunk.id != f"note:{chunk.path}#{chunk.heading}"
    hard = "q" * (MAX_CHUNK_CHARS + 10)
    hard_note = chunk_note("notes/sample.md", f"# H\n\n{hard}\n")
    assert [chunk.text for chunk in hard_note.chunks] == [
        hard[:MAX_CHUNK_CHARS],
        hard[MAX_CHUNK_CHARS:],
    ]
    assert len(hard_note.chunks[1].text) < MIN_CHUNK_CHARS
    line = "a" * 600
    wrapped = "\n".join((line, line, line))
    wrapped_note = chunk_note("notes/sample.md", f"# H\n\n{wrapped}\n")
    assert "".join(chunk.text for chunk in wrapped_note.chunks) == wrapped
    assert wrapped_note.chunks[0].text == wrapped[:MAX_CHUNK_CHARS]
    at_max = chunk_note("notes/sample.md", "n" * MAX_CHUNK_CHARS)
    assert len(at_max.chunks) == 1
    over = chunk_note("notes/sample.md", "n" * (MAX_CHUNK_CHARS + 1))
    assert [len(chunk.text) for chunk in over.chunks] == [MAX_CHUNK_CHARS, 1]


def test_short_tail_merges_forward_without_cutting_again() -> None:
    hard = "q" * (MAX_CHUNK_CHARS + 10)
    nxt = "n" * MAX_CHUNK_CHARS
    text = f"# H\n\n{hard}\n\n# N\n\n{nxt}\n"
    note = chunk_note("notes/sample.md", text)
    assert [chunk.heading for chunk in note.chunks] == ["H", "N"]
    assert note.chunks[0].text == "q" * MAX_CHUNK_CHARS
    assert note.chunks[1].text == ("q" * 10) + "\n\n" + nxt
    assert len(note.chunks[1].text) > MAX_CHUNK_CHARS


def test_unclosed_frontmatter_and_hash_lines() -> None:
    text = "---\nprivacy: hidden\n# Title\n\n" + ("y" * MIN_CHUNK_CHARS)
    note = chunk_note("notes/sample.md", text)
    assert note.chunks[0].privacy == ""
    assert note.chunks[0].heading == "Title"
    assert "privacy: hidden" in note.chunks[0].text
    glued = chunk_note("notes/sample.md", "#Title\n\n" + ("y" * MIN_CHUNK_CHARS))
    assert glued.chunks[0].heading == "(root)"
    assert "#Title" in glued.chunks[0].text
    fenced = "# Outer\n\n```\n# Inside fence\n```\n\n" + ("y" * MIN_CHUNK_CHARS)
    fence_note = chunk_note("notes/sample.md", fenced)
    assert any(chunk.heading == "Inside fence" for chunk in fence_note.chunks)


def _long_note() -> str:
    paragraph = "alpha " * 100
    parts = [
        "---\nprivacy: team\n---\n",
        "# Alpha\n\n" + ((paragraph + "\n\n") * 3),
        "# Tiny\n\nshort\n\n",
        "# Beta\n\n" + ("beta " * 200) + "\n\n",
        "# Gamma\n\n" + ("gamma " * 400) + "\n",
    ]
    return "".join(parts)


def test_long_document_has_directory_and_shared_ids() -> None:
    text = _long_note()
    assert len("".join(text.split())) > PAGEINDEX_MIN_CHARS
    first = chunk_note("course/leaf.md", text)
    second = chunk_note("course/leaf.md", text)
    assert [chunk.id for chunk in first.chunks] == [chunk.id for chunk in second.chunks]
    assert first.pageindex == second.pageindex
    assert first.pageindex
    assert {chunk.privacy for chunk in first.chunks} == {"team"}
    assert all(chunk.heading != "Tiny" for chunk in first.chunks)
    beta = [chunk for chunk in first.chunks if chunk.heading == "Beta"]
    assert len(beta) == 1
    assert beta[0].text.startswith("short")
    assert any(len(node.chunk_ids) >= 2 for node in first.pageindex)
    seen: list[str] = []
    for node in first.pageindex:
        grouped = [chunk for chunk in first.chunks if chunk.id in node.chunk_ids]
        assert [chunk.id for chunk in grouped] == list(node.chunk_ids)
        assert node.heading_path == grouped[0].heading
        assert node.char_count == sum(len(chunk.text) for chunk in grouped)
        seen.extend(node.chunk_ids)
    assert seen == [chunk.id for chunk in first.chunks]
    assert len(seen) == len(set(seen))
    for chunk in first.chunks:
        assert chunk.path == "course/leaf.md"
        assert chunk.path in chunk.id
        assert chunk.heading in chunk.id
        assert _matches_id_formula(chunk.path, chunk.heading, chunk.id)
    _assert_same_chunks(first)


def test_exporters_do_not_chunk_again(monkeypatch) -> None:
    note = chunk_note("notes/sample.md", "n" * MIN_CHUNK_CHARS)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("chunked again")

    monkeypatch.setattr("memfw.retrieval.note_chunks.chunk_note", fail)
    note.qmd_inputs()
    note.bm25_inputs()
    note.qdrant_inputs()
    qmd_inputs(note.chunks)
    bm25_inputs(note.chunks)
    qdrant_inputs(note.chunks)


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
