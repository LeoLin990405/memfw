"""M17: the metadata records, the fingerprints and the privacy vocabulary.

Contract: ``catalog-v1`` section 3 (metadata records), section 4 (privacy
vocabulary) and section 7 (fingerprints and accounting).

Everything here is black box: only the published surface of
``memfw_catalog_contract`` is called, and every input is synthetic.  The
contract text is cited by section and line number (``contracts/catalog-v1.md``
at ``kimi/catalog-contract``); where the contract is silent the docstring
says so and the test pins the *measured* behaviour instead of inventing a
rule.

Three measurements in this file contradict the contract and are therefore
kept red or marked ``xfail`` rather than relaxed:

* ``test_unknown_privacy_fails_closed_even_when_the_clearance_names_it`` --
  a real product defect (see the docstring), expected to FAIL.
* ``test_an_upper_case_privacy_word_is_not_in_the_contract_table`` -- the
  contract table does not mention case folding.
* ``test_local_private_produces_a_privacy_label_in_the_resolve_stage`` --
  the resolve stage drops the label.
"""

from __future__ import annotations

import dataclasses
import hashlib

import pytest
from conftest import HASH_A, HASH_B, NOW, record

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


#: The four record classes of ``catalog-v1`` section 3.
RECORD_CLASSES = ("ObjectRecord", "Link", "ProjectionRecord", "Tombstone")

#: The profiles that actually check the privacy class, and the reason string
#: each of them uses.  ``compat`` only checks privacy when it is switched on.
COMPAT_PRIVACY = {"name": "compat", "check_privacy": True}
RESOLVE = {"name": "projection", "stage": "resolve"}
BUILD_OFF_HOST = {"name": "projection", "stage": "build", "off_host": True}

#: Every profile that checks privacy, with the reason string it reports.
#: All four are given as profile mappings so that a clearance can be added
#: to them; a mapping with ``name`` is the same profile as the bare string.
PRIVACY_PROFILES = (
    ("compat", COMPAT_PRIVACY, "privacy"),
    ("strict", {"name": "strict"}, "privacy"),
    ("resolve", RESOLVE, "filtered_privacy"),
    ("build+off_host", BUILD_OFF_HOST, "privacy"),
)


def projection_record(catalog, **overrides):
    """A valid ``ProjectionRecord``; ``overrides`` may break one field."""
    kwargs = {
        "name": "projection",
        "kind_set": ("memory",),
        "generation": 1,
        "built_at": NOW,
        "authority_head": HASH_A,
        "embedder_fingerprint": HASH_B,
        "counts": {"admitted": 2, "skipped": {"cold": 1}},
        "status": "ok",
    }
    kwargs.update(overrides)
    return catalog.ProjectionRecord(**kwargs)


def reference_authority_head(files, meta_items_sha256=None):
    """An independent implementation of the section 7 algorithm.

    Written from the contract text alone (``catalog-v1`` L204-206), so that
    the product can be compared against it instead of against itself.
    """
    digest = hashlib.sha256()
    digest.update(b"memfw-authority-content-v1\n")
    for file_id, payload in sorted(files, key=lambda item: item[0]):
        digest.update(f"{file_id}\t{hashlib.sha256(payload).hexdigest()}\n".encode())
    items = "unavailable" if meta_items_sha256 is None else str(meta_items_sha256)
    digest.update(f"meta\t{items}\n".encode())
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# section 3: the records are immutable, slotted and body free
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", RECORD_CLASSES)
def test_every_record_is_a_frozen_slotted_dataclass(catalog, name: str) -> None:
    """catalog-v1 section 3, L56: "All record classes are immutable, slotted dataclasses"."""
    cls = getattr(catalog, name)
    assert dataclasses.is_dataclass(cls)
    assert cls.__dataclass_params__.frozen is True
    assert getattr(cls, "__slots__", None), "the class must declare real __slots__"


@pytest.mark.parametrize("name", RECORD_CLASSES)
def test_a_record_instance_has_no_instance_dictionary(catalog, name: str) -> None:
    """catalog-v1 section 3, L56: "slotted" -- no per-instance ``__dict__``."""
    cls = getattr(catalog, name)
    if name == "ObjectRecord":
        instance = cls(ref="mem:alpha", kind="memory")
    elif name == "Link":
        instance = cls(
            relation="rel",
            src="mem:alpha",
            dst="mem:beta",
            src_kind="memory",
            dst_kind="memory",
            origin="authored",
        )
    elif name == "ProjectionRecord":
        instance = projection_record(catalog)
    else:
        instance = cls(ref="mem:alpha", reason="deleted", time=NOW)
    assert not hasattr(instance, "__dict__")


def test_assigning_to_a_record_field_is_refused(catalog) -> None:
    """catalog-v1 section 3, L56: the records are immutable.

    Measured: the assignment raises ``dataclasses.FrozenInstanceError``,
    which is a subclass of ``AttributeError``.
    """
    obj = catalog.ObjectRecord(ref="mem:alpha", kind="memory")
    with pytest.raises(dataclasses.FrozenInstanceError):
        obj.kind = "event"
    with pytest.raises(dataclasses.FrozenInstanceError):
        del obj.kind
    assert issubclass(dataclasses.FrozenInstanceError, AttributeError)


@pytest.mark.parametrize("name", RECORD_CLASSES)
def test_no_record_has_a_body_text_or_content_field(catalog, name: str) -> None:
    """catalog-v1 section 3, L57: "No record has a body/text/content field"."""
    fields = set(getattr(catalog, name).__dataclass_fields__)
    for forbidden in ("body", "text", "content"):
        assert forbidden not in fields, f"{name} must not carry a {forbidden} field"


# ---------------------------------------------------------------------------
# section 3: references are converted to ObjectRef on construction
# ---------------------------------------------------------------------------


def test_a_record_converts_its_reference_on_construction(catalog) -> None:
    """catalog-v1 section 3, L57: "References are converted to ObjectRef on construction"."""
    obj = catalog.ObjectRecord(ref="memory:alpha", kind="memory")
    assert str(obj.ref) == "mem:alpha"
    assert obj.ref.kind == "memory"
    assert obj.kind == "memory"


def test_a_link_converts_both_of_its_references(catalog) -> None:
    """catalog-v1 section 3, L57: the same rule for ``Link.src`` and ``Link.dst``."""
    link = catalog.Link(
        relation="rel",
        src="memory:alpha",
        dst="mem:beta",
        src_kind="memory",
        dst_kind="memory",
        origin="authored",
    )
    assert str(link.src) == "mem:alpha"
    assert str(link.dst) == "mem:beta"


def test_a_tombstone_converts_its_reference(catalog) -> None:
    """catalog-v1 section 3, L57: the same rule for ``Tombstone.ref``."""
    stone = catalog.Tombstone(ref="memory:alpha", reason="deleted", time=NOW)
    assert str(stone.ref) == "mem:alpha"


# ---------------------------------------------------------------------------
# section 3, L73-74: kind must agree with the ref prefix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "kind"),
    [
        ("mem:alpha", "note"),
        ("kh:catalog/n.md#H", "memory"),
        ("card:alpha", "memory"),
        ("conv:app:sess-1@0", "memory"),
    ],
)
def test_kind_must_agree_with_the_ref_prefix(catalog, ref: str, kind: str) -> None:
    """catalog-v1 section 3, L73-74: "kind must agree with the ref prefix"."""
    with pytest.raises(ValueError, match="kind must agree with the ObjectRef prefix"):
        catalog.ObjectRecord(ref=ref, kind=kind)


def test_mem_permits_only_the_memory_and_event_kinds(catalog) -> None:
    """catalog-v1 section 3, L74: "mem: permits only the explicit memory/event distinction"."""
    assert catalog.ObjectRecord(ref="mem:alpha", kind="memory").kind == "memory"
    assert catalog.ObjectRecord(ref="mem:alpha", kind="event").kind == "event"
    for other in ("card", "note", "concept", "conversation"):
        with pytest.raises(ValueError, match="kind must agree with the ObjectRef prefix"):
            catalog.ObjectRecord(ref="mem:alpha", kind=other)


@pytest.mark.parametrize("ref", ["not a ref at all", "mem:", "", "   "])
def test_a_malformed_ref_is_refused_at_construction(catalog, ref: str) -> None:
    """catalog-v1 section 3, L57/L73: a reference that does not parse is refused.

    Measured: the constructor raises ``ValueError("malformed or ambiguous
    object ref")`` instead of returning ``None``.
    """
    with pytest.raises(ValueError, match="malformed or ambiguous object ref"):
        catalog.ObjectRecord(ref=ref, kind="memory")


# ---------------------------------------------------------------------------
# section 3, L74-76: the hash fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["content_hash", "authority_head", "embedder_fingerprint"])
@pytest.mark.parametrize(
    "bad",
    [
        "deadbeef",  # not hex
        "g" * 64,  # not hex
        "A" * 64,  # uppercase
        "a" * 63,  # too short
        "a" * 65,  # too long
    ],
)
def test_a_hash_field_must_be_64_lowercase_hex(catalog, field: str, bad: str) -> None:
    """catalog-v1 section 3, L74-76: the hash fields are 64 lowercase SHA-256 hex."""
    with pytest.raises(ValueError, match=f"{field} must be 64 lowercase SHA-256 hex characters"):
        if field == "content_hash":
            catalog.ObjectRecord(ref="mem:alpha", kind="memory", content_hash=bad)
        else:
            projection_record(catalog, **{field: bad})


def test_a_valid_hash_field_is_accepted(catalog) -> None:
    """catalog-v1 section 3, L74-76: the accepted form."""
    obj = catalog.ObjectRecord(ref="mem:alpha", kind="memory", content_hash=HASH_A)
    assert obj.content_hash == HASH_A
    projection = projection_record(catalog)
    assert projection.authority_head == HASH_A
    assert projection.embedder_fingerprint == HASH_B


def test_an_empty_hash_field_is_refused(catalog) -> None:
    """catalog-v1 section 3, L74-76: 64 characters means 64.

    Measured: the empty string is refused with its own message
    (``content_hash must not be empty``) instead of the 64-hex one; the
    contract does not fix the wording.
    """
    with pytest.raises(ValueError, match="content_hash"):
        catalog.ObjectRecord(ref="mem:alpha", kind="memory", content_hash="")


def test_a_hash_field_must_be_a_string(catalog) -> None:
    """catalog-v1 section 3, L74-76: a hash field is a string.

    Measured: a non-string raises ``TypeError``.  The contract constrains the
    *format* but not the exception type, so both are accepted here.
    """
    with pytest.raises((TypeError, ValueError)):
        catalog.ObjectRecord(ref="mem:alpha", kind="memory", content_hash=123)


# ---------------------------------------------------------------------------
# section 3, L63-69: the closed vocabularies of Link and ProjectionRecord
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["authored", "derived", "candidate"])
def test_the_three_link_origins_are_accepted(catalog, origin: str) -> None:
    """catalog-v1 section 3, L64-65: "Origin is authored, derived or candidate"."""
    link = catalog.Link(
        relation="rel",
        src="mem:alpha",
        dst="mem:beta",
        src_kind="memory",
        dst_kind="memory",
        origin=origin,
    )
    assert link.origin == origin


def test_any_other_link_origin_is_refused(catalog) -> None:
    """catalog-v1 section 3, L64-65: the origin vocabulary is closed."""
    with pytest.raises(ValueError, match="origin must be"):
        catalog.Link(
            relation="rel",
            src="mem:alpha",
            dst="mem:beta",
            src_kind="memory",
            dst_kind="memory",
            origin="invented",
        )


@pytest.mark.parametrize("status", ["ok", "stale", "failed"])
def test_the_three_projection_statuses_are_accepted(catalog, status: str) -> None:
    """catalog-v1 section 3, L69: "status is ok, stale or failed"."""
    assert projection_record(catalog, status=status).status == status


def test_any_other_projection_status_is_refused(catalog) -> None:
    """catalog-v1 section 3, L69: the status vocabulary is closed."""
    with pytest.raises(ValueError, match="status must be"):
        projection_record(catalog, status="half-done")


# ---------------------------------------------------------------------------
# section 3, L70-71: the tombstone carries no body
# ---------------------------------------------------------------------------


def test_the_tombstone_has_exactly_ref_reason_and_time(catalog) -> None:
    """catalog-v1 section 3, L70: "Tombstone: ref, reason, time, with no body"."""
    assert set(catalog.Tombstone.__dataclass_fields__) == {"ref", "reason", "time"}


# ---------------------------------------------------------------------------
# section 3, L79-81: the projection accounting
# ---------------------------------------------------------------------------


def test_a_balanced_projection_validates(catalog) -> None:
    """catalog-v1 section 3, L79-81: admitted + sum(skipped) == projected."""
    projection = projection_record(catalog)
    assert projection.validate(3) is None


@pytest.mark.parametrize("projected", [0, 1, 2, 4])
def test_an_unbalanced_projection_is_refused(catalog, projected: int) -> None:
    """catalog-v1 section 3, L80-81: the mismatch raises with a fixed message."""
    projection = projection_record(catalog)
    with pytest.raises(ValueError) as excinfo:
        projection.validate(projected)
    assert str(excinfo.value) == "projection_accounting_mismatch"


@pytest.mark.parametrize(
    "counts",
    [
        {"admitted": 1},
        {"skipped": {}},
        {},
        {"admitted": 1, "skipped": {}, "extra": 1},
    ],
)
def test_the_counts_must_hold_exactly_admitted_and_skipped(catalog, counts: dict) -> None:
    """catalog-v1 section 3, L67-69: "counts has admitted and nested skipped{reason:n}"."""
    with pytest.raises(ValueError, match="counts must contain exactly admitted and skipped"):
        projection_record(catalog, counts=counts)


# ---------------------------------------------------------------------------
# section 7, L204-206: the authority content head
# ---------------------------------------------------------------------------


FILE_SETS = (
    (),
    (("a.txt", b"alpha"),),
    (("b.txt", b"beta"), ("a.txt", b"alpha"), ("c.txt", b"")),
    (("notes/one.md", b"first"), ("notes/two.md", b"second"), ("empty", b"")),
)


@pytest.mark.parametrize("files", FILE_SETS)
@pytest.mark.parametrize("meta_items_sha256", [None, HASH_A, "deadbeef", "", 123])
def test_the_authority_head_matches_an_independent_implementation(
    catalog, files: tuple, meta_items_sha256
) -> None:
    """catalog-v1 section 7, L204-206: the documented SHA-256 algorithm."""
    assert catalog.authority_content_head(files, meta_items_sha256) == reference_authority_head(
        files, meta_items_sha256
    )


def test_the_authority_head_is_pinned_to_a_known_digest(catalog) -> None:
    """catalog-v1 section 7, L204-206: the algorithm, pinned to known values.

    The digests below were measured on ``kimi/catalog-contract@7e7ab31f``;
    they change if the algorithm changes, which is exactly the point.
    """
    assert (
        catalog.authority_content_head([("b.txt", b"beta"), ("a.txt", b"alpha"), ("c.txt", b"")])
        == "ea5015b7085a46da0a00df47fd634d8434b36615fe2e4d408cacf0435232bbb7"
    )
    assert (
        catalog.authority_content_head([])
        == "918916a44d82582e67852b11ea0b6e6b9c3240cf6e32c9fe10de05cc3a5f76c7"
    )
    assert (
        catalog.authority_content_head([("a.txt", b"alpha")], HASH_A)
        == "4e54e0fc894e7751c218f995fbe3b6a3240b56be79b051281a1962912004cf0c"
    )


def test_the_files_are_sorted_by_id(catalog) -> None:
    """catalog-v1 section 7, L205: "files sorted by id"."""
    ordered = catalog.authority_content_head([("a.txt", b"alpha"), ("b.txt", b"beta")])
    shuffled = catalog.authority_content_head([("b.txt", b"beta"), ("a.txt", b"alpha")])
    assert ordered == shuffled


def test_the_ids_are_used_verbatim(catalog) -> None:
    """catalog-v1 section 7, L205: the id is the file id, not a path it chose.

    Two different ids for the same bytes must not collapse into one digest.
    """
    assert catalog.authority_content_head([("a.txt", b"alpha")]) != catalog.authority_content_head(
        [("b.txt", b"alpha")]
    )


def test_the_meta_tail_is_unavailable_when_no_items_hash_is_given(catalog) -> None:
    """catalog-v1 section 7, L206: "meta\\t<items-hash-or-unavailable>\\n".

    The contract does not give the literal behind ``<items-hash-or-unavailable>``.
    MEASURED on ``kimi/catalog-contract@7e7ab31f``: the tail is exactly
    ``meta\\tunavailable\\n`` -- the lower-case word ``unavailable``, without
    quotes.  The digest below is the one that literal produces.
    """
    expected = hashlib.sha256(
        b"memfw-authority-content-v1\n" b"meta\tunavailable\n"
    ).hexdigest()
    assert catalog.authority_content_head([]) == expected
    assert catalog.authority_content_head([], None) == expected


def test_the_meta_items_hash_is_folded_in_verbatim(catalog) -> None:
    """catalog-v1 section 7, L206: the items hash enters the digest as it is.

    The contract does not say the items hash is validated, and MEASURED on
    ``kimi/catalog-contract@7e7ab31f`` it is not: ``"deadbeef"``, ``""`` and
    ``123`` are all accepted and folded into the digest unchanged.  This test
    documents that measurement; it is not an endorsement.
    """
    for meta in ("deadbeef", "", 123):
        assert catalog.authority_content_head([], meta) == reference_authority_head([], meta)
    assert catalog.authority_content_head([], "deadbeef") != catalog.authority_content_head([], "")


@pytest.mark.parametrize(
    ("files", "error"),
    [
        ({"a.txt": b"alpha"}, ValueError),
        ([("a.txt",)], ValueError),
        ([("a.txt", "alpha")], TypeError),
        (None, TypeError),
    ],
)
def test_the_authority_head_needs_a_sequence_of_id_bytes_pairs(
    catalog, files, error: type
) -> None:
    """catalog-v1 section 7, L204: "files" is a sequence of ``(id, bytes)`` pairs.

    Measured: a mapping raises ``ValueError("too many values to unpack")``,
    a one-element tuple ``ValueError("not enough values to unpack")``, a
    ``str`` payload ``TypeError("Strings must be encoded before hashing")``
    and ``None`` ``TypeError("'NoneType' object is not iterable")``.
    """
    with pytest.raises(error):
        catalog.authority_content_head(files)


# ---------------------------------------------------------------------------
# section 7, L208-211: the embedder fingerprint
# ---------------------------------------------------------------------------


def test_the_embedder_fingerprint_is_the_documented_sha256(catalog) -> None:
    """catalog-v1 section 7, L208-209: sha256(model|version|dimension|query|doc)."""
    expected = hashlib.sha256(b"bge-m3|1|1024|query:|doc:").hexdigest()
    assert catalog.embedder_fingerprint("bge-m3", "1", 1024, "query:", "doc:") == expected


def test_the_default_instructions_are_empty(catalog) -> None:
    """catalog-v1 section 7, L208: the two instructions default to the empty string."""
    assert catalog.embedder_fingerprint("bge-m3", "1", 1024) == catalog.embedder_fingerprint(
        "bge-m3", "1", 1024, "", ""
    )
    assert catalog.embedder_fingerprint("bge-m3", "1", 1024) == hashlib.sha256(
        b"bge-m3|1|1024||"
    ).hexdigest()


def test_the_dimension_may_be_given_as_a_string(catalog) -> None:
    """catalog-v1 section 7, L208-209: the dimension is concatenated as it is."""
    assert catalog.embedder_fingerprint("bge-m3", "1", 1024) == catalog.embedder_fingerprint(
        "bge-m3", "1", "1024"
    )


def test_check_embedder_reports_a_mismatch(catalog) -> None:
    """catalog-v1 section 7, L210-211: "embedder_mismatch" when they differ."""
    query = catalog.embedder_fingerprint("bge-m3", "1", 1024)
    other = catalog.embedder_fingerprint("bge-m3", "2", 1024)
    assert catalog.check_embedder(query, other) == "embedder_mismatch"


def test_check_embedder_is_silent_when_the_fingerprints_agree(catalog) -> None:
    """catalog-v1 section 7, L210-211: "otherwise None"."""
    query = catalog.embedder_fingerprint("bge-m3", "1", 1024)
    collection = catalog.embedder_fingerprint("bge-m3", "1", 1024)
    assert catalog.check_embedder(query, collection) is None


# ---------------------------------------------------------------------------
# section 4, L87-95: the privacy vocabulary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "public"),
        ("", "public"),
        ("none", "public"),
        ("null", "public"),
        ("public", "public"),
        ("fleet", "shared"),
        ("shared", "shared"),
        ("local-private", "local-private"),
        ("something-else", "unknown"),
    ],
)
def test_the_privacy_vocabulary(catalog, raw, expected: str) -> None:
    """catalog-v1 section 4, L90-95: the legacy input table."""
    assert catalog.normalize_privacy(raw) == expected


def test_normalize_privacy_returns_a_plain_string(catalog) -> None:
    """catalog-v1 section 4, L87: the canonical classes are plain strings.

    Measured: the value is a ``str`` and carries no ``.value`` attribute, so
    it is not an enum member.
    """
    value = catalog.normalize_privacy("public")
    assert type(value) is str
    assert not hasattr(value, "value")


def test_the_contract_classifier_returns_the_canonical_class(catalog) -> None:
    """catalog-v1 section 4, L87: the contract classifier agrees with the table.

    Measured: ``classify_privacy`` returns the same plain string as
    ``normalize_privacy`` -- not the ``(class, is_private)`` tuple that the
    legacy product returns.
    """
    for raw in (None, "", "none", "public", "fleet", "shared", "local-private", "mystery"):
        assert catalog.classify_privacy(raw) == catalog.normalize_privacy(raw)


def test_the_legacy_classifier_returns_a_class_and_a_flag(legacy) -> None:
    """catalog-v1 section 4: the legacy product's classifier shape.

    The legacy product returns ``(class, is_private)``.  Its public class is
    named ``none``, not ``public``, so the two vocabularies are compared by
    behaviour below, not by class name.
    """
    result = legacy.classify_privacy("local-private")
    assert isinstance(result, tuple) and len(result) == 2
    assert result == ("local-private", True)
    public = legacy.classify_privacy("public")
    assert isinstance(public, tuple) and len(public) == 2
    assert public[1] is False


def test_the_contract_folds_case_and_whitespace(catalog) -> None:
    """catalog-v1 section 4, L90-95: the measured behaviour.

    The contract table does not mention case or whitespace, but the product
    folds both, and the legacy product folds case as well.  This test pins
    that the two implementations agree on it.
    """
    assert catalog.normalize_privacy("PUBLIC") == catalog.normalize_privacy("public")
    assert catalog.normalize_privacy("LOCAL-PRIVATE") == catalog.normalize_privacy("local-private")
    assert catalog.normalize_privacy(" fleet") == catalog.normalize_privacy("fleet")
    # Aligned 2026-11-26 to catalog-v1 §4 :98, :100-101 and :116-118 (070-N46):
    # fields are trimmed and case-folded, but a whitespace-only value is not
    # "empty" -- it is ``unknown``, while the zero-length string stays public.
    assert catalog.normalize_privacy("  ") == "unknown"
    assert catalog.normalize_privacy("") == "public"


def test_the_legacy_classifier_folds_case_too(legacy) -> None:
    """catalog-v1 section 4: the legacy product is case insensitive as well."""
    assert legacy.classify_privacy("PUBLIC") == legacy.classify_privacy("public")
    assert legacy.classify_privacy("LOCAL-PRIVATE") == legacy.classify_privacy("local-private")
    assert legacy.classify_privacy(" fleet") == legacy.classify_privacy("fleet")


@pytest.mark.xfail(
    strict=False,
    reason=(
        "catalog-v1 section 4, L90-95 gives an exact table of legacy inputs "
        "and says 'anything else -> unknown'.  'PUBLIC' is not in the table, "
        "so a strict reading makes it unknown.  Measured on "
        "kimi/catalog-contract@7e7ab31f: the product folds the case and "
        "returns 'public'."
    ),
)
def test_an_upper_case_privacy_word_is_not_in_the_contract_table(catalog) -> None:
    """catalog-v1 section 4, L95: "anything else" means unknown."""
    assert catalog.normalize_privacy("PUBLIC") == "unknown"


# ---------------------------------------------------------------------------
# section 4, L88: unknown fails closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("label", "profile", "reason"), PRIVACY_PROFILES)
def test_unknown_privacy_fails_closed(catalog, label: str, profile, reason: str) -> None:
    """catalog-v1 section 4, L88: "Unknown always fails closed when privacy is checked"."""
    verdict = catalog.admit(record(privacy="unknown"), profile)
    assert verdict.reason == reason, label


@pytest.mark.parametrize(("label", "profile", "reason"), PRIVACY_PROFILES)
def test_an_unrecognised_privacy_word_fails_closed(
    catalog, label: str, profile, reason: str
) -> None:
    """catalog-v1 section 4, L95: an unknown legacy word becomes the unknown class."""
    verdict = catalog.admit(record(privacy="mystery"), profile)
    assert verdict.reason == reason, label


@pytest.mark.parametrize(
    ("label", "profile"),
    [
        ("compat", COMPAT_PRIVACY),
        ("strict", {"name": "strict"}),
        ("build+off_host", BUILD_OFF_HOST),
    ],
)
def test_the_other_profiles_refuse_unknown_even_with_a_clearance(
    catalog, label: str, profile
) -> None:
    """catalog-v1 section 4, L88: a clearance cannot open the unknown class.

    Measured on ``kimi/catalog-contract@7e7ab31f``: compat, strict and the
    build stage still refuse an unknown object when the clearance names
    ``unknown``.  The resolve stage is the exception -- see
    ``test_unknown_privacy_fails_closed_even_when_the_clearance_names_it``.
    """
    verdict = catalog.admit(record(privacy="unknown"), {**profile, "clearance": ("unknown",)})
    assert verdict.reason is not None, label


def test_unknown_privacy_fails_closed_even_when_the_clearance_names_it(catalog) -> None:
    """catalog-v1 section 4, L88: "Unknown always fails closed when privacy is checked".

    KNOWN PRODUCT DEFECT -- this test is expected to FAIL on
    ``kimi/catalog-contract@7e7ab31f`` and is kept red on purpose.

    Measured: in the resolve stage a clearance that names ``unknown`` admits
    an object whose privacy class is ``unknown``: the verdict comes back with
    ``reason=None``.  The other three profiles (compat with the privacy check
    on, strict and the build stage) still refuse it.  A clearance is a
    statement about what the *caller* may see, not a way to promote an
    unclassified object into the visible set, so the contract says the
    unknown class always fails closed.

    Do not relax the assertion and do not change the product to make this
    green: the fix belongs in the product.
    """
    verdict = catalog.admit(
        record(privacy="unknown"),
        {"name": "projection", "stage": "resolve", "clearance": ("unknown",)},
    )
    assert verdict.reason is not None


# ---------------------------------------------------------------------------
# section 4, L97-99: legacy clearance none
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("label", "profile", "reason"), PRIVACY_PROFILES)
@pytest.mark.parametrize("privacy", ["public", "shared"])
def test_legacy_clearance_none_admits_public_and_shared(
    catalog, label: str, profile, reason: str, privacy: str
) -> None:
    """catalog-v1 section 4, L98-99: "Legacy clearance none expands to {public, shared}"."""
    profile = {**profile, "clearance": ("none",)} if isinstance(profile, dict) else profile
    verdict = catalog.admit(record(privacy=privacy), profile)
    assert verdict.reason is None, f"{label}/{privacy}"


@pytest.mark.parametrize(("label", "profile", "reason"), PRIVACY_PROFILES)
@pytest.mark.parametrize("privacy", ["local-private", "unknown"])
def test_legacy_clearance_none_refuses_the_stricter_classes(
    catalog, label: str, profile, reason: str, privacy: str
) -> None:
    """catalog-v1 section 4, L98-99: the expansion stops at shared."""
    profile = {**profile, "clearance": ("none",)} if isinstance(profile, dict) else profile
    verdict = catalog.admit(record(privacy=privacy), profile)
    assert verdict.reason is not None, f"{label}/{privacy}"


# ---------------------------------------------------------------------------
# section 4, L99-100: the privacy labels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("label", "profile", "reason"), PRIVACY_PROFILES)
@pytest.mark.parametrize("privacy", ["public", "shared"])
def test_public_and_shared_produce_no_privacy_label(
    catalog, label: str, profile, reason: str, privacy: str
) -> None:
    """catalog-v1 section 4, L99-100: "public/shared produce no privacy label"."""
    verdict = catalog.admit(record(privacy=privacy), profile)
    assert "privacy:public" not in tuple(verdict.labels)
    assert "privacy:shared" not in tuple(verdict.labels)


@pytest.mark.parametrize(
    ("label", "profile"),
    [
        ("compat", COMPAT_PRIVACY),
        ("strict", {"name": "strict", "clearance": ("local-private",)}),
    ],
)
def test_local_private_produces_a_privacy_label(catalog, label: str, profile) -> None:
    """catalog-v1 section 4, L100: "local-private produces privacy:local-private".

    Measured on ``kimi/catalog-contract@7e7ab31f``: compat (with the privacy
    check on) and strict (with a clearance that admits the class) both emit
    the label.
    """
    verdict = catalog.admit(record(privacy="local-private"), profile)
    assert verdict.reason is None, label
    assert "privacy:local-private" in tuple(verdict.labels), label


def test_local_private_produces_a_privacy_label_in_the_resolve_stage(catalog) -> None:
    """catalog-v1 section 4, L100: the resolve stage keeps the label as well.

    Historical note: this used to be a **product defect**.  The resolve stage
    admitted the object when the clearance allowed the class, but dropped the
    ``privacy:local-private`` label (``labels=()``); the label only appeared
    in the compat and strict profiles.  Rev 26 reported it
    (``/Users/leo/conductor-wt/inbox/reports/minimax-rev26-20261123.md``
    section 3.2, measured on ``kimi/catalog-contract@7e7ab31f``), and the
    developer fixed it in the same commit as the unknown-privacy fix,
    ``8bc762ba`` ("fix: close catalog admission privacy gaps"), which is an
    ancestor of ``kimi/admit-everywhere`` @ ``eaf3fe7a``.  The fix is read
    from that commit's diff -- the resolve stage gained
    ``if privacy == "local-private": labels.append("privacy:local-private")``
    -- not from a runtime experiment at that commit.

    On ``eaf3fe7a`` this test XPASSed -- that was measured in rev 32
    (2026-11-23) by running this suite at that ref; the ``xfail`` marker was
    therefore removed on that date and the assertion became a hard one: a
    regression is now a failure, not an expected outcome.

    (On a ref older than ``8bc762ba`` this one **fails** instead of xfail --
    that is the state before the defect was fixed, and it is expected.)
    """
    verdict = catalog.admit(
        record(privacy="local-private"),
        {"name": "projection", "stage": "resolve", "clearance": ("local-private",)},
    )
    assert verdict.reason is None
    assert "privacy:local-private" in tuple(verdict.labels)
