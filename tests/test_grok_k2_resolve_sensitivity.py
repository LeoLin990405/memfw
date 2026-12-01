"""Build and resolve admit the same synthetic record (catalog-v1 §4 / §6.4)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.core.models import MemoryDocument
from memfw.projection import (
    FILTER_COUNTERS,
    FilterSettings,
    JoinResult,
    ProjectionPolicy,
    _skip_reason,
    filter_decision,
    joined_record,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
BOTH = frozenset({"public", "shared"})
PUBLIC = frozenset({"public"})

# privacy field, tags, admitted when the caller may see public and shared.
_CASES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("public", ("sensitivity:public",), True),
    ("public", ("sensitivity:shared",), True),
    ("public", ("sensitivity:private",), False),
    ("public", ("sensitivity:",), False),
    ("public", ("x-sensitivity:public",), True),
    ("public", ("x-sensitivity:secret",), True),
    ("shared", ("sensitivity:public",), True),
    ("public", ("sensitivity:public", "privacy:shared"), True),
    ("public", ("sensitivity:public", "privacy:local-private"), False),
    ("public", ("privacy:public", "sensitivity:shared"), True),
    ("fleet", ("sensitivity:public",), True),
    ("", ("sensitivity:public",), True),
)


@pytest.fixture(autouse=True)
def _catalog_on(monkeypatch: pytest.MonkeyPatch) -> None:
    contract = Path(__file__).resolve().parents[1] / "packages" / "memfw-catalog-contract" / "src"
    if str(contract) not in sys.path:
        sys.path.insert(0, str(contract))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")


def _record(privacy: str, tags: tuple[str, ...]) -> tuple[MemoryDocument, dict]:
    document = MemoryDocument(
        id="alpha",
        title="synthetic",
        created_at=NOW,
        updated_at=NOW,
        body="synthetic body",
        source="synthetic-source",
        tags=["fleet_path:synthetic.md", *tags],
    )
    item = {"lifecycle": "active", "privacy": privacy}
    record = joined_record(
        document, JoinResult("ok", "synthetic.md", item, "ok"), ProjectionPolicy()
    )
    return document, record


def _admitted(
    privacy: str,
    tags: tuple[str, ...],
    clearance: frozenset[str],
    *,
    off_host: bool,
) -> tuple[bool, bool]:
    document, record = _record(privacy, tags)
    build = _skip_reason(document, record, ProjectionPolicy(), tombstones={}, off_host=off_host)
    resolve = filter_decision(
        record,
        FilterSettings(clearance=clearance, now=NOW),
        tombstones={},
        off_host=off_host,
    )
    return build is None, resolve[0] is None


@pytest.mark.parametrize(("privacy", "tags", "admit"), _CASES)
def test_build_and_resolve_admit_together(privacy: str, tags: tuple[str, ...], admit: bool) -> None:
    build, resolve = _admitted(privacy, tags, BOTH, off_host=False)
    assert build is admit
    assert resolve is admit
    assert "admission_tags" in _record(privacy, tags)[1]
    assert not any(
        str(tag).lower().startswith("sensitivity:") for tag in _record(privacy, tags)[1]["tags"]
    )


@pytest.mark.parametrize("privacy", ["shared", "fleet"])
def test_shared_field_with_public_tag_needs_shared_clearance(privacy: str) -> None:
    build_both, resolve_both = _admitted(privacy, ("sensitivity:public",), BOTH, off_host=False)
    _build_public, resolve_public = _admitted(
        privacy, ("sensitivity:public",), PUBLIC, off_host=False
    )
    assert build_both is True and resolve_both is True
    assert resolve_public is False


def test_public_shared_tie_is_refused_for_public_only() -> None:
    build_both, resolve_both = _admitted("public", ("sensitivity:shared",), BOTH, off_host=False)
    build_public, resolve_public = _admitted(
        "public", ("sensitivity:shared",), PUBLIC, off_host=False
    )
    assert build_both is True and resolve_both is True
    assert build_public is True and resolve_public is False


@pytest.mark.parametrize(
    ("privacy", "tags"),
    [("public", ("sensitivity:private",)), ("public", ("sensitivity:",)), ("local-private", ())],
)
def test_off_host_refuses_local_private_and_unknown(privacy: str, tags: tuple[str, ...]) -> None:
    build, resolve = _admitted(privacy, tags, BOTH, off_host=True)
    assert build is False and resolve is False


def test_off_host_still_admits_public() -> None:
    build, resolve = _admitted("public", ("sensitivity:public",), BOTH, off_host=True)
    assert build is True and resolve is True


def test_section_64_control_labels_stay() -> None:
    """A record with no sensitivity tag keeps the §6.4 reason and label output."""

    assert FILTER_COUNTERS[:9] == (
        "filtered_unjoined",
        "filtered_archived",
        "filtered_privacy",
        "filtered_tenant",
        "filtered_lifecycle_unknown",
        "filtered_expiry_unparsable",
        "filtered_retired",
        "filtered_superseded",
        "filtered_expired",
    )
    document = MemoryDocument(
        id="alpha",
        title="synthetic",
        created_at=NOW,
        updated_at=NOW,
        body="synthetic body",
        source="synthetic-source",
        tags=["fleet_path:synthetic.md", "topic:synthetic"],
        status="disputed",
        epistemic="fact",
        causal="verified",
    )
    item = {"lifecycle": "active", "privacy": "public", "scope": "fleet"}
    record = joined_record(
        document, JoinResult("ok", "synthetic.md", item, "ok"), ProjectionPolicy()
    )
    record["layer"] = "anchor"
    record["epistemic"] = "fact"
    record["causal"] = "verified"
    reason, labels = filter_decision(
        record, FilterSettings(clearance=BOTH, now=NOW), tombstones={}
    )
    assert reason is None
    assert labels == ["disputed", "anchor", "epistemic:fact", "causal:verified"]
