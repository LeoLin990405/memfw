"""F2 and F3 privacy loosenings, plus the F1 tag gap that is also a loosening.

catalog-v1 §4: a whitespace-only privacy field is unknown. A tag is recognised
after trimming the whole tag; its class is literal. An empty tag class is
unknown. public and shared together resolve to shared, and unknown is refused.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from memfw.core.models import MemoryDocument
from memfw.dream.questions import is_private
from memfw.index import read_path
from memfw.ports.privacy import effective_level
from memfw.ports.reference._vault import MemoryFile
from memfw.projection import _field_for_contract


def _doc(tags: list[str], privacy: str | None = "public") -> MemoryDocument:
    return MemoryDocument(
        id="m1",
        title="t",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        body="synthetic",
        privacy=privacy,
        tags=tags,
    )


def _ref(front: dict[str, object]) -> str:
    return MemoryFile("m1", b"", front=front).privacy_class()  # type: ignore[arg-type]


@pytest.mark.parametrize("raw", ["   ", "\t", " \n "])
def test_whitespace_privacy_field_is_unknown_for_the_contract(raw: str) -> None:
    assert _field_for_contract(raw) == "unknown"


@pytest.mark.parametrize("raw", [None, "", "public", " PUBLIC ", " Public "])
def test_empty_or_public_privacy_field_stays_public_for_the_contract(raw: object) -> None:
    assert _field_for_contract(raw) == "public"


@pytest.mark.parametrize("raw", ["shared", "fleet", " Shared "])
def test_shared_privacy_field_stays_shared_for_the_contract(raw: str) -> None:
    assert _field_for_contract(raw) == "shared"


@pytest.mark.parametrize("raw", ["   ", "\t"])
def test_reference_reader_does_not_export_whitespace_privacy(raw: str) -> None:
    assert _ref({"privacy": raw}) == "unknown"


def test_reference_reader_keeps_an_empty_privacy_field_public() -> None:
    assert _ref({"privacy": ""}) == "none"


@pytest.mark.parametrize(
    "value",
    [["public"], ["local-private"], ["shared"], []],
)
def test_reference_reader_fails_closed_on_a_privacy_list(value: list[str]) -> None:
    assert _ref({"privacy": value}) == "unknown"


_LOOSE_TAGS = [
    " sensitivity:private",
    " privacy:local-private",
    "privacy:",
    "privacy:PUBLIC",
    "privacy: public",
    "privacy:Shared",
]


@pytest.mark.parametrize("tag", _LOOSE_TAGS)
def test_mm0_does_not_admit_a_non_literal_or_untrimmed_tag(tag: str) -> None:
    tightened = tag.strip() in {"sensitivity:private", "privacy:local-private"}
    level = "local-private" if tightened else "unknown"
    assert effective_level("public", [tag]) == level
    assert read_path.effective_level("public", [tag]) == level
    assert is_private(_doc([tag])) is True


@pytest.mark.parametrize("tag", _LOOSE_TAGS)
def test_reference_reader_does_not_export_a_non_literal_tag(tag: str) -> None:
    tightened = tag.strip() in {"privacy:local-private", "sensitivity:private"}
    assert _ref({"privacy": "public", "tags": [tag]}) == (
        "local-private" if tightened else "unknown"
    )


def test_recall_refuses_a_padded_private_tag_and_whitespace_field() -> None:
    from memfw.recall.builtin import meta_from_document
    from memfw.recall.policy import FilterPolicy, evaluate

    padded = meta_from_document(_doc([" sensitivity:private"]))
    assert padded.sensitivity_class == "local-private"
    policy = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"none"}))
    verdict = evaluate(padded, policy, now=datetime(2026, 1, 2, tzinfo=UTC))
    assert verdict.reason == "privacy"
    blank = meta_from_document(_doc([], privacy="   "))
    assert blank.privacy_class()[0] == "unknown"
    kept = evaluate(blank, policy, now=datetime(2026, 1, 2, tzinfo=UTC))
    assert kept.reason == "privacy"
    declared = meta_from_document(_doc(["privacy:team-only"], privacy="public"))
    assert declared.privacy == "team-only"
    folded = meta_from_document(_doc(["sensitivity:PRIVATE"]))
    assert folded.sensitivity_class == "unknown"
    refused = evaluate(folded, policy, now=datetime(2026, 1, 2, tzinfo=UTC))
    assert refused.reason == "privacy"


def test_dream_join_refuses_whitespace_privacy_and_keeps_empty_public() -> None:
    from memfw.projection import Lifecycle, MetaIndex

    document = _doc(["fleet_path:notes/a.md"], privacy="public")

    def joined(privacy: str) -> bool:
        meta = MetaIndex(
            generated_at=None,
            items={"notes/a.md": {"path": "notes/a.md", "privacy": privacy}},
            duplicate_paths=frozenset(),
            items_sha256="synthetic",
        )
        return is_private(document, Lifecycle(meta=meta))

    assert joined("   ") is True
    assert joined("") is False


def test_recall_catalog_sees_a_literal_shared_sensitivity_tag() -> None:
    """``sensitivity:shared`` / ``fleet`` are shared, not dropped.

    Dropping them left a public field in place, and catalog admission then
    gave the memory to a caller who only holds ``{public}``. ``{none}`` still
    expands to public and shared, so those callers keep it.
    """

    from memfw.recall.builtin import meta_from_document
    from memfw.recall.policy import FilterPolicy, catalog_evaluate

    now = datetime(2026, 1, 2, tzinfo=UTC)
    public_only = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"public"}))
    legacy_none = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"none"}))
    remote = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"public", "shared"}))
    for tag in ("sensitivity:shared", "sensitivity:fleet", " sensitivity:shared"):
        meta = meta_from_document(_doc([tag], privacy="public"))
        assert meta.privacy == "shared"
        assert meta.sensitivity_class == "none"
        assert catalog_evaluate(meta, public_only, now=now).reason == "privacy"
        assert catalog_evaluate(meta, legacy_none, now=now).reason is None
        assert catalog_evaluate(meta, remote, now=now).reason is None
    with_public_tag = meta_from_document(
        _doc(["privacy:public", "sensitivity:shared"], privacy="public")
    )
    assert with_public_tag.privacy == "shared"
    assert catalog_evaluate(with_public_tag, public_only, now=now).reason == "privacy"
    missing = meta_from_document(_doc(["sensitivity:shared"], privacy=None))
    assert missing.privacy == "shared"
    assert catalog_evaluate(missing, public_only, now=now).reason == "privacy"
    public_tag = meta_from_document(_doc(["sensitivity:public"], privacy="public"))
    assert public_tag.privacy == "public"
    assert catalog_evaluate(public_tag, public_only, now=now).reason is None
    stricter = meta_from_document(_doc(["sensitivity:shared"], privacy="local-private"))
    assert stricter.privacy == "local-private"


def test_literal_tags_keep_their_contract_class() -> None:
    assert effective_level("public", ["privacy:shared"]) == "shared"
    assert read_path.effective_level("public", ["privacy:public"]) == "public"
    assert effective_level("public", ["sensitivity:public"]) == "public"
    assert effective_level("public", ["sensitivity:PRIVATE"]) == "unknown"
    assert read_path.admits(frozenset({"public"}), "shared") is False
