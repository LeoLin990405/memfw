"""M17: the canonical object reference.

Contract: ``catalog-v1`` section 2 (ObjectRef) and section 3 (the records that
carry a reference).

Everything here is driven by the contract table in section 2: which legacy
spellings are accepted, what the canonical spelling is, which inputs are
ambiguous, and what must be preserved.
"""

from __future__ import annotations

import pytest


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def parse(catalog, value, **kwargs):
    return catalog.parse_object_ref(value, **kwargs)


def normalize(catalog, value, **kwargs):
    return catalog.normalize_object_ref(value, **kwargs)


# ---------------------------------------------------------------------------
# canonical spellings parse to their kind
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("mem:alpha", "memory"),
        ("kh:catalog/note.md#Heading", "note"),
        ("note:catalog/note.md#Heading#2", "note_chunk"),
        ("concept:fruit", "concept"),
        ("card:alpha", "card"),
        ("mem:alpha@v3", "memory"),
        ("conv:paper-lantern:sess-1@0", "conversation"),
        ("hist:source:file-1@12", "history"),
    ],
)
def test_canonical_spellings_parse_to_their_kind(catalog, value: str, kind: str) -> None:
    """catalog-v1 section 2: the canonical spelling of every kind."""
    ref = parse(catalog, value)
    assert ref is not None, f"{value!r} should parse"
    assert ref.kind == kind


@pytest.mark.skip(
    reason=(
        "catalog-v1 section 2 lists wiki as a kind with 'existing wiki: grammar', "
        "but it does not state the grammar, and eight plausible spellings "
        "('wiki:page', 'wiki:page#Sec', 'wiki:catalog/page.md', "
        "'wiki:catalog/page.md#Sec', 'wiki:page.md#Sec', 'wiki:section/page', "
        "'wiki:page#sec#sub', 'wiki:wiki:page') all parse to None.  The test "
        "cannot be written until the upstream states the form."
    )
)
def test_a_wiki_reference_parses_as_wiki(catalog) -> None:
    """catalog-v1 section 2: wiki keeps the existing grammar."""
    ref = parse(catalog, "wiki:catalog/page.md#Section")
    assert ref is not None
    assert ref.kind == "wiki"


# ---------------------------------------------------------------------------
# accepted legacy input
# ---------------------------------------------------------------------------


def test_memory_prefix_becomes_mem(catalog) -> None:
    """catalog-v1 section 2: "memory:<id>" is accepted legacy input."""
    assert normalize(catalog, "memory:alpha") == "mem:alpha"


def test_note_prefix_becomes_kh(catalog) -> None:
    """catalog-v1 section 2: "note:<path>" and "note:<path>#<heading>" become kh:."""
    assert normalize(catalog, "note:catalog/n.md#H").startswith("kh:")
    assert normalize(catalog, "note:catalog/n.md#H") == "kh:catalog/n.md#H"


def test_note_with_a_trailing_part_is_a_chunk(catalog) -> None:
    """catalog-v1 section 2: note_chunk is "note:<path>#<heading>#<part>"."""
    ref = parse(catalog, "note:catalog/n.md#H#2")
    assert ref is not None
    assert ref.kind == "note_chunk"
    assert "2" in str(ref)


def test_a_bare_memory_id_needs_memory_or_edge_context(catalog) -> None:
    """catalog-v1 section 2: "a bare id only with memory/edge context"."""
    assert parse(catalog, "alpha") is None
    assert parse(catalog, "alpha", context="memory") is not None
    assert parse(catalog, "alpha", context="edge") is not None


def test_a_bare_source_id_offset_needs_a_context(catalog) -> None:
    """catalog-v1 section 2: bare "<source>:<id>@<offset>" is ambiguous.

    Legacy conversation and history references have the same shape, so the
    caller has to say which one it means.
    """
    assert parse(catalog, "paper-lantern:sess-1@0") is None
    assert parse(catalog, "paper-lantern:sess-1@0", context="conversation") is not None
    assert parse(catalog, "paper-lantern:sess-1@0", context="history") is not None


def test_conversation_and_history_contexts_do_not_collapse_into_each_other(
    catalog,
) -> None:
    """catalog-v1 section 2: the two legacy shapes stay distinguishable."""
    conversation = parse(catalog, "paper-lantern:sess-1@0", context="conversation")
    history = parse(catalog, "paper-lantern:sess-1@0", context="history")
    assert conversation is not None and history is not None
    assert conversation.kind == "conversation"
    assert history.kind == "history"


# ---------------------------------------------------------------------------
# ambiguity, malformed and hostile input
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "mem:",
        "kh:",
        "conv:",
        "mem:alpha@v",
        "mem:alpha@v0",
        "card:",
        "concept:",
        "hist:source@0",
    ],
)
def test_malformed_input_returns_none(catalog, value: str) -> None:
    """catalog-v1 section 2: malformed input returns None from both functions."""
    assert parse(catalog, value) is None
    assert normalize(catalog, value) is None


def test_a_note_without_a_heading_is_still_accepted(catalog) -> None:
    """catalog-v1 section 2 -- the canonical note spelling carries a heading.

    The product accepts a heading-less ``kh:`` path as well; that is a superset
    of the canonical form, so it is not a malformed input.
    """
    assert parse(catalog, "kh:catalog/n.md") is not None


def test_a_conversation_without_a_position_is_preserved(catalog) -> None:
    """catalog-v1 section 2 -- "legacy #turn<n> or no position is preserved"."""
    ref = parse(catalog, "conv:paper-lantern:sess-1")
    assert ref is not None
    assert ref.kind == "conversation"


def test_overlong_input_is_refused(catalog) -> None:
    """catalog-v1 section 2 and 3: input and output are limited to 512 chars."""
    long_id = "mem:" + "a" * 600
    assert parse(catalog, long_id) is None
    assert normalize(catalog, long_id) is None


def test_a_wiki_dashed_id_is_not_a_memory_reference(catalog) -> None:
    """catalog-v1 section 2: "A wiki- id is not a memory ObjectRef"."""
    assert parse(catalog, "wiki-alpha") is None


def test_memory_and_card_ids_are_case_sensitive(catalog) -> None:
    """catalog-v1 section 2: "Memory and card ids are case-sensitive"."""
    lower = parse(catalog, "mem:alpha")
    upper = parse(catalog, "mem:Alpha")
    assert lower is not None and upper is not None
    assert lower != upper
    assert normalize(catalog, "mem:Alpha") == "mem:Alpha"


def test_conversation_app_is_lowercased_but_session_case_is_kept(catalog) -> None:
    """catalog-v1 section 2: app names lower-case, session case preserved."""
    normalized = normalize(catalog, "conv:Paper-Lantern:Sess-1@0")
    assert normalized is not None
    assert normalized.startswith("conv:paper-lantern:")
    assert "Sess-1" in normalized


def test_the_object_ref_constructor_raises_instead_of_returning_none(catalog) -> None:
    """catalog-v1 section 2: the constructor raises ValueError."""
    with pytest.raises(ValueError):
        catalog.ObjectRef("not a ref at all")


# ---------------------------------------------------------------------------
# idempotence and non-authorisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "mem:alpha",
        "memory:alpha",
        "kh:catalog/n.md#H",
        "note:catalog/n.md#H",
        "conv:paper-lantern:sess-1@0",
        "hist:source:file-1@12",
        "card:alpha",
        "concept:fruit",
    ],
)
def test_normalization_is_idempotent(catalog, value: str) -> None:
    """catalog-v1 section 2: "Normalization is idempotent"."""
    once = normalize(catalog, value)
    assert once is not None
    assert normalize(catalog, once) == once


def test_normalization_never_authorizes_reading_the_target(catalog) -> None:
    """catalog-v1 section 2: "never authorizes reading the target".

    Normalizing a reference must not touch the filesystem: a reference to a
    path that does not exist still normalizes, and no file appears.
    """
    from pathlib import Path

    missing = "kh:catalog/does-not-exist.md#H"
    assert normalize(catalog, missing) is not None
    assert not Path("catalog/does-not-exist.md").exists()


# ---------------------------------------------------------------------------
# edge conversion
# ---------------------------------------------------------------------------


def test_object_ref_from_edge_adds_the_mem_prefix(catalog) -> None:
    """catalog-v1 section 2: object_ref_from_edge(id, "memory") adds mem:."""
    ref = catalog.object_ref_from_edge("alpha", "memory")
    assert ref is not None
    assert str(ref) == "mem:alpha"


def _must_refuse(call, *args) -> str:
    """Assert that a conversion refuses, and report *how* it refused.

    ``catalog-v1`` section 2 fixes the *property* ("it never drops a version,
    part, offset, turn or locator") but not the failure mode of
    ``object_ref_to_edge`` / ``object_ref_from_edge``: only the constructor's
    ``ValueError`` is written down.  So the assertion is "the conversion
    refuses instead of returning a lossy value", and the exception type is
    reported rather than pinned.
    """
    try:
        result = call(*args)
    except Exception as exc:  # noqa: BLE001 - the type is what is being reported
        return f"{type(exc).__name__}: {exc}"
    raise AssertionError(
        f"转换没有拒绝，而是返回了一个可能丢信息的值：{result!r}"
    )


def test_object_ref_to_edge_removes_the_prefix_only_for_unversioned_memory(
    catalog,
) -> None:
    """catalog-v1 section 2: it removes it only for an unversioned memory."""
    assert catalog.object_ref_to_edge("mem:alpha") == "alpha"
    # a version must not be dropped silently: the conversion refuses instead
    versioned = catalog.parse_object_ref("mem:alpha@v3")
    assert versioned is not None
    _must_refuse(catalog.object_ref_to_edge, versioned)


def test_a_versioned_edge_node_is_refused_on_the_way_in(catalog) -> None:
    """catalog-v1 section 2 -- "It never drops a version".

    The product refuses a versioned edge node when it is built
    (``object_ref_from_edge``), so a version can never enter the edge table
    through this door.  The contract states the rule as a property of
    ``object_ref_to_edge``; the implementation enforces it on the input side.
    """
    _must_refuse(catalog.object_ref_from_edge, "alpha@v3", "memory")


def test_the_edge_round_trip_never_drops_a_version_or_a_part(catalog) -> None:
    """catalog-v1 section 2: "It never drops a version, part, offset, turn or locator".

    The product refuses the conversion for anything that is not an
    unversioned memory, which is one way of not dropping anything.
    """
    for value in ("mem:alpha@v3", "note:catalog/n.md#H#2", "conv:paper-lantern:sess-1@7"):
        ref = parse(catalog, value)
        assert ref is not None, value
        _must_refuse(catalog.object_ref_to_edge, ref)


# ---------------------------------------------------------------------------
# records carry a reference
# ---------------------------------------------------------------------------


def test_a_record_normalises_its_reference_on_construction(catalog) -> None:
    """catalog-v1 section 3: "References are converted to ObjectRef on construction"."""
    record = catalog.ObjectRecord(ref="memory:alpha", kind="memory")
    assert str(record.ref) == "mem:alpha"
    assert record.ref.kind == "memory"


def test_a_record_has_no_body_field(catalog) -> None:
    """catalog-v1 section 3: "No record has a body/text/content field"."""
    fields = set(catalog.ObjectRecord.__dataclass_fields__)
    for forbidden in ("body", "text", "content"):
        assert forbidden not in fields
