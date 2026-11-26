"""QMD custom privacy policies must never readmit unknown privacy."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from memfw import projection as qmd
from memfw.core.models import MemoryDocument
from memfw.projection import ProjectionPolicy

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _document() -> MemoryDocument:
    return MemoryDocument(
        id="synthetic",
        title="Synthetic memory",
        created_at=NOW,
        updated_at=NOW,
        body="synthetic body",
        tags=["fleet_path:synthetic.md"],
    )


def _record(privacy_class: str) -> dict[str, Any]:
    return {
        "id": "synthetic",
        "path": "memories/synthetic.md",
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": privacy_class,
        "tenant": "",
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "type": "memory",
        "epistemic": None,
        "causal": None,
        "tags": [],
        "content_sha256": None,
    }


@pytest.mark.parametrize(
    ("skip_privacy", "expected"),
    [
        (("none",), {"none": "privacy", "local-private": None, "unknown": "privacy"}),
        (("local-private",), {"none": None, "local-private": "privacy", "unknown": "privacy"}),
        (
            ("none", "local-private"),
            {"none": "privacy", "local-private": "privacy", "unknown": "privacy"},
        ),
    ],
)
def test_qmd_custom_skip_privacy_always_excludes_unknown(
    monkeypatch: pytest.MonkeyPatch,
    skip_privacy: tuple[str, ...],
    expected: dict[str, str | None],
) -> None:
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    policy = ProjectionPolicy(skip_privacy=skip_privacy)
    document = _document()

    actual = {
        privacy: qmd._skip_reason(document, _record(privacy), policy)
        for privacy in ("none", "local-private", "unknown")
    }

    assert actual == expected


def test_qmd_disabled_preserves_legacy_custom_skip_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    policy = ProjectionPolicy(skip_privacy=("none",))
    document = _document()

    for privacy in ("none", "local-private", "unknown"):
        record = _record(privacy)
        assert qmd._skip_reason(document, record, policy) == qmd._legacy_skip_reason(
            document, record, policy
        )
