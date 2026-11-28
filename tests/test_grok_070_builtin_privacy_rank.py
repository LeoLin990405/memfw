"""Shared must beat public in builtin recall, whatever order the inputs arrive.

catalog-v1 §4: a record that carries both public and shared is shared. A
caller cleared only for ``{public}`` does not receive it. Legacy ``{none}``
still expands to ``{public, shared}``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from memfw.core.models import MemoryDocument
from memfw.projection import Lifecycle, MetaIndex
from memfw.recall.builtin import document_meta, meta_from_document
from memfw.recall.policy import FilterPolicy, catalog_evaluate

NOW = datetime(2026, 1, 2, tzinfo=UTC)
PUBLIC_ONLY = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"public"}))
LEGACY_NONE = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"none"}))
REMOTE = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"public", "shared"}))


def _doc(tags: list[str], privacy: str | None) -> MemoryDocument:
    return MemoryDocument(
        id="m-rank",
        title="t",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        body="synthetic",
        privacy=privacy,
        tags=tags,
    )


# The two inputs from the review, plus the order swaps and the fleet spelling
# of shared. ``None`` means the privacy field is absent.
_SHARED_OVER_PUBLIC = [
    (["privacy:public"], "shared"),
    (["privacy:shared"], "public"),
    (["privacy:public", "privacy:shared"], None),
    (["privacy:shared", "privacy:public"], None),
    (["privacy:public"], "fleet"),
    (["privacy:fleet"], "public"),
    (["privacy:public", "privacy:fleet"], None),
    (["privacy:fleet", "privacy:public"], None),
]


@pytest.mark.parametrize(("tags", "privacy"), _SHARED_OVER_PUBLIC)
def test_public_clearance_does_not_receive_a_shared_record(
    tags: list[str], privacy: str | None
) -> None:
    meta = meta_from_document(_doc(tags, privacy))
    verdict = catalog_evaluate(meta, PUBLIC_ONLY, now=NOW)
    assert verdict.kept is False
    assert verdict.reason == "privacy"
    assert meta.privacy in {"shared", "fleet"}


@pytest.mark.parametrize(("tags", "privacy"), _SHARED_OVER_PUBLIC)
def test_legacy_none_and_remote_still_receive_shared(tags: list[str], privacy: str | None) -> None:
    meta = meta_from_document(_doc(tags, privacy))
    assert catalog_evaluate(meta, LEGACY_NONE, now=NOW).kept is True
    assert catalog_evaluate(meta, REMOTE, now=NOW).kept is True


def test_field_and_tag_order_store_the_same_shared_value() -> None:
    field_second = meta_from_document(_doc(["privacy:public"], "shared")).privacy
    tag_second = meta_from_document(_doc(["privacy:shared"], "public")).privacy
    assert field_second == tag_second == "shared"


def test_tag_order_stores_the_same_shared_value() -> None:
    public_first = meta_from_document(_doc(["privacy:public", "privacy:shared"], None)).privacy
    shared_first = meta_from_document(_doc(["privacy:shared", "privacy:public"], None)).privacy
    assert public_first == shared_first == "shared"


def test_joined_index_privacy_uses_the_same_rank() -> None:
    def joined(field: str, index_privacy: str) -> str | None:
        document = _doc(["fleet_path:notes/a.md"], field)
        index = MetaIndex(
            generated_at=None,
            items={"notes/a.md": {"path": "notes/a.md", "privacy": index_privacy}},
            duplicate_paths=frozenset(),
            items_sha256="synthetic",
        )
        return document_meta(document, Lifecycle(meta=index)).privacy

    assert joined("public", "shared") == "shared"
    assert joined("shared", "public") == "shared"
    leaked = meta_from_document(_doc(["fleet_path:notes/a.md"], "public"))
    # Re-read through the join the public caller actually sees.
    index = MetaIndex(
        generated_at=None,
        items={"notes/a.md": {"path": "notes/a.md", "privacy": "shared"}},
        duplicate_paths=frozenset(),
        items_sha256="synthetic",
    )
    meta = document_meta(_doc(["fleet_path:notes/a.md"], "public"), Lifecycle(meta=index))
    assert meta.privacy == "shared"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is False
    assert leaked.privacy == "public"


def test_local_private_and_unknown_stay_stricter_than_shared() -> None:
    assert meta_from_document(_doc(["privacy:shared"], "local-private")).privacy == "local-private"
    assert (
        meta_from_document(_doc(["privacy:local-private", "privacy:public"], "shared")).privacy
        == "local-private"
    )
    assert meta_from_document(_doc(["privacy:team-only"], "shared")).privacy == "team-only"
    assert meta_from_document(_doc(["privacy:PUBLIC"], "shared")).privacy == "unknown"
    blank = meta_from_document(_doc(["privacy:shared"], "   "))
    assert blank.privacy == "unknown"
    assert catalog_evaluate(blank, PUBLIC_ONLY, now=NOW).reason == "privacy"


def test_public_only_stays_visible_to_a_public_caller() -> None:
    meta = meta_from_document(_doc(["privacy:public"], "public"))
    assert meta.privacy == "public"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is True
    assert catalog_evaluate(meta, LEGACY_NONE, now=NOW).kept is True
