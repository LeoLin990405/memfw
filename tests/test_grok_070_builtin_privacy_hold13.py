"""Whitespace privacy is unknown, and a shared sensitivity key joins the rank.

catalog-v1 §4 (070-N46): a non-empty whitespace-only privacy value is unknown
and fails closed, whichever input arrives first. A top-level sensitivity of
shared or fleet joins that same rank (HOLD-3). The zero-length privacy string
stays legacy public. An empty or whitespace sensitivity field stays unset.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from memfw.core.models import MemoryDocument
from memfw.projection import Lifecycle, MetaIndex
from memfw.recall.builtin import (
    _legacy__strictest_privacy,
    document_meta,
    meta_from_document,
)
from memfw.recall.policy import FilterPolicy, catalog_evaluate

NOW = datetime(2026, 1, 2, tzinfo=UTC)
PUBLIC_ONLY = FilterPolicy.strict(tenant="", privacy_clearance=frozenset({"public"}))
SHARED_OK = FilterPolicy.strict(
    tenant="", privacy_clearance=frozenset({"public", "shared"})
)
ALL_NAMED = FilterPolicy.strict(
    tenant="",
    privacy_clearance=frozenset({"public", "shared", "local-private"}),
)


def _doc(tags: list[str], privacy: str | None) -> MemoryDocument:
    return MemoryDocument(
        id="m-hold13",
        title="t",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        body="synthetic",
        privacy=privacy,
        tags=tags,
    )


def _with_sensitivity(privacy: str | None, sensitivity: str | None) -> MemoryDocument:
    document = _doc([], privacy)
    if sensitivity is not None:
        document._sensitivity_key = (sensitivity,)
    return document


def _joined(field: str) -> MemoryDocument:
    return _doc(["fleet_path:notes/a.md"], field)


def _index(privacy: str) -> MetaIndex:
    return MetaIndex(
        generated_at=None,
        items={"notes/a.md": {"path": "notes/a.md", "privacy": privacy}},
        duplicate_paths=frozenset(),
        items_sha256="synthetic",
    )


# Non-empty whitespace is the strictest input. Every order must yield the
# unknown token, not the other value that happened to be listed first.
_WHITESPACE_WINS = [
    ["   ", "shared"],
    ["shared", "   "],
    ["   ", "local-private"],
    ["local-private", "   "],
    ["public", "\t"],
    ["\t", "public"],
    ["\n", "public"],
    ["public", "\n"],
    ["   ", "public", "shared", "local-private"],
    ["local-private", "shared", "public", "\t"],
    ["fleet", "\n"],
    ["\n", "fleet"],
]


@pytest.mark.parametrize("values", _WHITESPACE_WINS)
def test_whitespace_privacy_is_unknown_in_either_order(values: list[str]) -> None:
    assert _legacy__strictest_privacy(values) == "unknown"


def test_empty_string_privacy_is_not_treated_as_whitespace() -> None:
    assert _legacy__strictest_privacy([""]) == ""
    assert _legacy__strictest_privacy(["", "public"]) in {"", "public"}
    assert _legacy__strictest_privacy(["public", ""]) in {"", "public"}
    meta = meta_from_document(_doc([], ""))
    assert meta.privacy == ""
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is True
    assert catalog_evaluate(meta, SHARED_OK, now=NOW).kept is True


@pytest.mark.parametrize("blank", ["   ", "\t", "\n"])
def test_index_whitespace_plus_public_field_fails_closed(blank: str) -> None:
    meta = document_meta(_joined("public"), Lifecycle(meta=_index(blank)))
    assert meta.privacy == "unknown"
    for policy in (PUBLIC_ONLY, ALL_NAMED):
        verdict = catalog_evaluate(meta, policy, now=NOW)
        assert verdict.kept is False
        assert verdict.reason == "privacy"


@pytest.mark.parametrize("blank", ["   ", "\t", "\n"])
def test_public_index_plus_whitespace_field_stays_unknown(blank: str) -> None:
    meta = document_meta(_joined(blank), Lifecycle(meta=_index("public")))
    assert meta.privacy == "unknown"
    assert catalog_evaluate(meta, ALL_NAMED, now=NOW).kept is False


@pytest.mark.parametrize("sensitivity", ["shared", "fleet"])
def test_shared_sensitivity_key_beats_public_privacy(sensitivity: str) -> None:
    meta = meta_from_document(_with_sensitivity("public", sensitivity))
    assert meta.privacy == "shared"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is False
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).reason == "privacy"
    assert catalog_evaluate(meta, SHARED_OK, now=NOW).kept is True
    assert catalog_evaluate(meta, ALL_NAMED, now=NOW).kept is True


def test_empty_privacy_plus_shared_sensitivity_is_shared() -> None:
    meta = meta_from_document(_with_sensitivity("", "shared"))
    assert meta.privacy == "shared"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is False
    assert catalog_evaluate(meta, SHARED_OK, now=NOW).kept is True


def test_local_private_privacy_stays_above_shared_sensitivity() -> None:
    meta = meta_from_document(_with_sensitivity("local-private", "shared"))
    assert meta.privacy == "local-private"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is False
    assert catalog_evaluate(meta, SHARED_OK, now=NOW).kept is False
    assert catalog_evaluate(meta, ALL_NAMED, now=NOW).kept is True


@pytest.mark.parametrize("sensitivity", ["", "   ", "\t", "\n", "none", "null", " NONE "])
def test_blank_sensitivity_field_stays_unset(sensitivity: str) -> None:
    meta = meta_from_document(_with_sensitivity("public", sensitivity))
    assert meta.privacy == "public"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is True


def test_absent_sensitivity_key_does_not_change_public() -> None:
    meta = meta_from_document(_doc([], "public"))
    assert meta.privacy == "public"
    assert catalog_evaluate(meta, PUBLIC_ONLY, now=NOW).kept is True
