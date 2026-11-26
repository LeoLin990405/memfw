"""rev32 contract tests for the new memfw-catalog-contract package.

These are new contract tests, not pre-existing acceptance tests.  They use only
synthetic identifiers and note titles, import only the package's public API, and
are expected to fail on a baseline before memfw_catalog_contract exists.  NFC
change-event behaviour is deliberately outside this refs test module.
"""

from __future__ import annotations

import pytest
from memfw_catalog_contract import (
    ObjectRef,
    normalize_object_ref,
    object_ref_from_edge,
    object_ref_to_edge,
    parse_object_ref,
)

PRX = "prx-01a1e931-1818-772b-8713-76e6bea4a716"
WIKI = "wiki-0123456789abcdef"


def assert_rejected(value: str, *, context: str = "auto") -> None:
    """The total helpers return None; the strict constructor raises ValueError."""

    assert normalize_object_ref(value, context=context) is None
    assert parse_object_ref(value, context=context) is None
    with pytest.raises(ValueError):
        ObjectRef(value, context=context)


@pytest.mark.parametrize(
    ("canonical", "kind"),
    [
        ("mem:mem-demo-001", "memory"),
        ("mem:mem-demo-001@v7", "memory"),
        ("kh:Projects/Alpha%20Plan.md#Review%20Notes", "note"),
        ("note:Projects/Alpha.md#Review#2", "note_chunk"),
        ("card:card-demo-001", "card"),
        (f"wiki:{WIKI}#facts", "wiki"),
        (f"att:{PRX}:3", "attachment_segment"),
        ("conv:claude:Session_01@42", "conversation"),
        ("hist:source:file@42", "history"),
    ],
)
def test_object_ref_is_a_canonical_str_with_kind_and_value(canonical: str, kind: str) -> None:
    ref = ObjectRef(canonical)

    assert isinstance(ref, str)
    assert str(ref) == canonical
    assert ref == canonical
    assert ref.value == canonical
    assert ref.kind == kind
    assert normalize_object_ref(canonical) == canonical
    assert parse_object_ref(canonical) == ref


@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        ("mem:mem-demo-001", "mem:mem-demo-001"),
        ("mem:mem-demo-001@v1", "mem:mem-demo-001@v1"),
        ("mem:mem-demo-001@v999999999", "mem:mem-demo-001@v999999999"),
        ("memory:mem-demo-001", "mem:mem-demo-001"),
        ("memory:mem-demo-001@v7", "mem:mem-demo-001@v7"),
    ],
)
def test_memory_id_version_and_memory_alias(value: str, canonical: str) -> None:
    assert normalize_object_ref(value) == canonical
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("memory", canonical)


def test_memory_context_accepts_a_bare_id_and_adds_the_prefix() -> None:
    assert normalize_object_ref("mem-demo-001", context="memory") == "mem:mem-demo-001"
    ref = ObjectRef("mem-demo-001", context="memory")
    assert (ref.kind, ref.value) == ("memory", "mem:mem-demo-001")


@pytest.mark.parametrize(
    "value",
    [
        "mem:mem-demo-001@v0",
        "mem:mem-demo-001@v01",
        "mem:mem-demo-001@v-1",
        "mem:mem-demo-001@v",
        "mem:mem-demo-001@v1x",
        "mem:mem-demo-001@v1000000000",
        "memory:mem-demo-001@v0",
    ],
)
def test_memory_rejects_invalid_or_unbounded_versions(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize("memory_id", ["mem-edge-001", "m", "A_1-b"])
def test_edge_bare_memory_id_round_trip(memory_id: str) -> None:
    ref = object_ref_from_edge(memory_id)

    assert isinstance(ref, ObjectRef)
    assert (ref.kind, ref.value) == ("memory", f"mem:{memory_id}")
    assert object_ref_to_edge(ref) == memory_id
    assert object_ref_from_edge(object_ref_to_edge(ref)) == ref


def test_edge_context_also_canonicalizes_a_bare_memory_id() -> None:
    assert normalize_object_ref("mem-edge-001", context="edge") == "mem:mem-edge-001"
    assert parse_object_ref("mem-edge-001", context="edge") == ObjectRef("mem:mem-edge-001")


def test_versioned_memory_cannot_be_converted_to_an_edge_id() -> None:
    versioned = ObjectRef("mem:mem-edge-001@v2")

    with pytest.raises(ValueError):
        object_ref_to_edge(versioned)
    with pytest.raises(ValueError):
        object_ref_from_edge("mem-edge-001@v2")
    assert normalize_object_ref("mem:mem-edge-001@v2", context="edge") is None


def test_non_memory_object_cannot_be_converted_to_an_edge_id() -> None:
    with pytest.raises(ValueError):
        object_ref_to_edge(ObjectRef("kh:Projects/Alpha.md"))


@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        ("kh:Projects/Alpha.md", "kh:Projects/Alpha.md"),
        ("kh:Projects/Alpha.md#Review", "kh:Projects/Alpha.md#Review"),
        ("kh:Projects/Alpha.md#", "kh:Projects/Alpha.md"),
        (
            "kh:Projects/Alpha Plan.md# Review Notes ",
            "kh:Projects/Alpha%20Plan.md#Review%20Notes",
        ),
        (
            "kh:Projects/Alpha%20Plan.md#Review%20Notes",
            "kh:Projects/Alpha%20Plan.md#Review%20Notes",
        ),
        ("kh:Projects/Alpha%2Emd#Review", "kh:Projects/Alpha.md#Review"),
        ("kh:%E5%A4%87.md#%E8%AE%A1%E5%88%92", "kh:备.md#计划"),
        ("kh:Projects/Alpha.md#A#B", "kh:Projects/Alpha.md#A%23B"),
    ],
)
def test_kh_original_rules_and_normalization(value: str, canonical: str) -> None:
    assert normalize_object_ref(value) == canonical
    assert normalize_object_ref(canonical) == canonical
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("note", canonical)


@pytest.mark.parametrize(
    "value",
    [
        "kh:../outside.md",
        "kh:Projects/../../outside.md",
        "kh:Projects/%2E%2E/outside.md",
        "kh:/absolute.md",
        "kh:./Alpha.md",
        "kh:Projects//Alpha.md",
        "kh:Projects\\Alpha.md",
        "kh:%FF.md",
        "kh:#Review",
        "kh:",
    ],
)
def test_kh_rejects_path_traversal_and_malformed_paths(value: str) -> None:
    assert_rejected(value)


def test_note_without_part_normalizes_to_kh() -> None:
    value = "note:Projects/Alpha Plan.md#Review Notes"
    canonical = "kh:Projects/Alpha%20Plan.md#Review%20Notes"

    assert normalize_object_ref(value) == canonical
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("note", canonical)


@pytest.mark.parametrize("part", ["1", "2", "37"])
def test_note_with_positive_decimal_part_stays_a_note_chunk(part: str) -> None:
    value = f"note:Projects/Alpha.md#Review#{part}"

    assert normalize_object_ref(value) == value
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("note_chunk", value)


def test_note_with_part_uses_kh_normalization_without_changing_prefix() -> None:
    value = "note:Projects/Alpha Plan.md# Review Notes #2"
    canonical = "note:Projects/Alpha%20Plan.md#Review%20Notes#2"

    assert normalize_object_ref(value) == canonical
    assert ObjectRef(value).kind == "note_chunk"


def test_explicit_note_chunk_context_still_maps_note_without_part_to_kh() -> None:
    value = "note:Projects/Alpha.md#Review"
    canonical = "kh:Projects/Alpha.md#Review"

    assert normalize_object_ref(value, context="note_chunk") == canonical
    parsed = parse_object_ref(value, context="note_chunk")
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("note", canonical)


@pytest.mark.parametrize("value", ["card:card-demo-001", "card:A_1-b"])
def test_card_refs(value: str) -> None:
    assert normalize_object_ref(value) == value
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("card", value)


@pytest.mark.parametrize(
    "value", ["card:", "card:../outside", "card:has space", "card:card-demo@v2"]
)
def test_card_rejects_malformed_ids(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        (f"wiki:{WIKI}", f"wiki:{WIKI}"),
        (f"wiki:{WIKI}#summary", f"wiki:{WIKI}#summary"),
        (f"wiki:{WIKI}#facts", f"wiki:{WIKI}#facts"),
        (f"wiki:{WIKI}#timeline", f"wiki:{WIKI}#timeline"),
        (f"wiki:{WIKI}#relations", f"wiki:{WIKI}#relations"),
        (f"wiki:{WIKI}#open", f"wiki:{WIKI}#open"),
    ],
)
def test_wiki_original_rules_and_normalization(value: str, canonical: str) -> None:
    assert normalize_object_ref(value) == canonical
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert parsed.value == canonical


@pytest.mark.parametrize(
    "value",
    [
        "wiki:wiki-123",
        f"wiki:{WIKI.upper()}",
        f"wiki:{WIKI}#sources",
        f"wiki:{WIKI}#facts#extra",
        "wiki:",
    ],
)
def test_wiki_rejects_invalid_keys_and_sections(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize("segment", [1, 2, 999999])
def test_attachment_original_rules(segment: int) -> None:
    value = f"att:{PRX}:{segment}"

    assert normalize_object_ref(value) == value
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert parsed.value == value


@pytest.mark.parametrize(
    "value",
    [
        f"att:{PRX}:0",
        f"att:{PRX}:01",
        f"att:{PRX}:1000000",
        f"att:{PRX}:-1",
        "att:prx-not-a-uuid:1",
        f"att:{PRX}",
    ],
)
def test_attachment_rejects_invalid_segments(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize(
    ("value", "canonical"),
    [
        ("conv:Claude:Session_01@42", "conv:claude:Session_01@42"),
        ("CONV:CLAUDE:Session_01@42", "conv:claude:Session_01@42"),
        ("conv:Qwen:Session_01", "conv:qwen:Session_01"),
        ("conv:Codex:Session_01#turn3", "conv:codex:Session_01#turn3"),
    ],
)
def test_conv_normalizes_app_case_and_forces_canonical_prefix(value: str, canonical: str) -> None:
    assert normalize_object_ref(value) == canonical
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("conversation", canonical)


def test_conv_bare_form_is_accepted_only_in_conversation_context() -> None:
    bare = "Claude:Session_01@42"
    canonical = "conv:claude:Session_01@42"

    assert normalize_object_ref(bare, context="conversation") == canonical
    assert ObjectRef(bare, context="conversation").value == canonical
    assert_rejected(bare)
    assert normalize_object_ref(bare, context="history") != canonical


@pytest.mark.parametrize(
    "value",
    [
        "conv:claude@42",
        "conv:claude:@42",
        "conv::Session_01@42",
        "conv:bad app:Session_01@42",
        "conv:claude:../outside@42",
    ],
)
def test_conv_rejects_malformed_refs(value: str) -> None:
    assert_rejected(value)


def test_history_ref_requires_its_prefix_in_auto_context() -> None:
    value = "hist:source:file@42"

    assert normalize_object_ref(value) == value
    parsed = parse_object_ref(value)
    assert parsed is not None
    assert (parsed.kind, parsed.value) == ("history", value)
    assert_rejected("source:file@42")


def test_history_bare_form_is_accepted_only_in_history_context() -> None:
    bare = "source:file@42"
    canonical = "hist:source:file@42"

    assert normalize_object_ref(bare, context="history") == canonical
    assert ObjectRef(bare, context="history").value == canonical
    assert normalize_object_ref(bare, context="conversation") != canonical


def test_auto_rejects_bare_source_file_offset_as_ambiguous() -> None:
    bare = "source:file@42"

    assert normalize_object_ref(bare) is None
    assert parse_object_ref(bare) is None
    with pytest.raises(ValueError):
        ObjectRef(bare)

    assert normalize_object_ref(bare, context="conversation") == "conv:source:file@42"
    assert normalize_object_ref(bare, context="history") == "hist:source:file@42"


@pytest.mark.parametrize(
    "value",
    [
        f"mem:{WIKI}",
        f"mem:{WIKI}@v1",
        f"memory:{WIKI}",
        f"memory:{WIKI}@v9",
    ],
)
def test_wiki_record_ids_are_rejected_as_memory(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize(
    "value",
    [
        "mem:mem-demo-001\n",
        "kh:Projects/Alpha.md#Review\x00",
        "note:Projects/Alpha.md#Review\x00#1",
        "card:card-demo-001\x07",
        f"wiki:{WIKI}#facts\n",
        f"att:{PRX}:1\x00",
        "conv:claude:Session_01@42\n",
        "hist:source:file@42\r",
    ],
)
def test_control_characters_are_rejected(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize(
    "value",
    ["kh:Projects/\ud800.md", "note:Projects/Alpha.md#Review\ud800#1"],
)
def test_lone_surrogates_are_rejected_without_unicode_errors(value: str) -> None:
    assert normalize_object_ref(value) is None
    assert parse_object_ref(value) is None
    with pytest.raises(ValueError) as caught:
        ObjectRef(value)
    assert not isinstance(caught.value, UnicodeError)


@pytest.mark.parametrize(
    "value",
    [
        "mem:" + "m" * 600,
        "kh:Projects/" + "a" * 600 + ".md",
        "card:" + "c" * 600,
        "conv:claude:" + "s" * 600 + "@1",
        "hist:source:" + "f" * 600 + "@1",
    ],
)
def test_overlong_refs_are_rejected_without_crashing(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize(
    "value",
    [
        "mem:mem-demo-001@v" + "9" * 5000,
        "note:Projects/Alpha.md#Review#" + "9" * 5000,
        f"att:{PRX}:" + "9" * 5000,
        "conv:claude:Session_01@" + "9" * 5000,
        "hist:source:file@" + "9" * 5000,
    ],
)
def test_huge_decimal_fields_are_rejected_without_crashing(value: str) -> None:
    assert_rejected(value)


@pytest.mark.parametrize(
    "value",
    [
        "kh:a" + " " * 200 + ".md",
        "note:a" + " " * 200 + ".md#Heading#2",
        "kh:a" + "%" * 200 + ".md",
    ],
)
def test_encoded_output_is_bounded_and_never_produces_unreadable_object_ref(value: str) -> None:
    once = normalize_object_ref(value)
    if once is not None:
        assert len(once) <= 512
        assert normalize_object_ref(once) == once
        assert parse_object_ref(ObjectRef(value)) is not None
    else:
        assert_rejected(value)


def test_unicode_normalization_output_remains_idempotent() -> None:
    value = "kh:目录/合成 文档.md# 标题 "
    canonical = normalize_object_ref(value)
    assert canonical is not None
    assert normalize_object_ref(canonical) == canonical
    assert parse_object_ref(ObjectRef(value)) == ObjectRef(canonical)


def test_attachment_original_is_distinct_from_proxy_segment() -> None:
    value = "att:att-01a1e931-1818-772b-8713-76e6bea4a716"
    ref = parse_object_ref(value)
    assert ref is not None
    assert ref.kind == "attachment"
    assert normalize_object_ref(value) == value
