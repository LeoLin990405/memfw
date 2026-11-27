"""K1-fix behaviors from catalog-v1 §4. The list is the behavior.

1. OKF export folds a public privacy field before comparing it with a shared
   sensitivity key, and writes shared.
2. A privacy field ``fleet`` is shared on the FTS path and is admitted under
   {public, shared}.
3. A top-level sensitivity field that is whitespace or the string none/null
   is absent. It does not change the level.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import yaml

from memfw.core.models import MemoryDocument
from memfw.index import read_path, readonly
from memfw.okf.export import _concept
from memfw.ports.privacy import effective_level

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_PUBLIC_SHARED = frozenset({"public", "shared"})


def _memory(privacy: str | None, sensitivity: str | None) -> MemoryDocument:
    document = MemoryDocument(
        id="m-k1fix",
        title="synthetic",
        created_at=_NOW,
        updated_at=_NOW,
        body="synthetic body",
        privacy=privacy,
    )
    if sensitivity is not None:
        document._sensitivity_key = (sensitivity,)
    return document


def _quoted(value: str) -> str:
    dumped = yaml.safe_dump(value, default_style='"').splitlines()[0]
    assert yaml.safe_load(dumped) == value
    return dumped


def _frontmatter_level(privacy: str, sensitivity: str | None) -> str:
    lines = ["---", "privacy: " + _quoted(privacy)]
    if sensitivity is not None:
        lines.append("sensitivity: " + _quoted(sensitivity))
    lines.extend(["---", "synthetic"])
    raw = "\n".join(lines) + "\n"
    meta = yaml.safe_load(raw.split("---\n", 2)[1])
    assert isinstance(meta, dict)
    level = readonly.metadata_privacy(raw, meta, "public")
    assert level == read_path.metadata_level(meta, "public")
    return level


@pytest.mark.parametrize("privacy", ["PUBLIC", " Public "])
@pytest.mark.parametrize("sensitivity", ["shared", "fleet"])
def test_okf_writes_shared_when_public_privacy_is_not_canonical(
    privacy: str, sensitivity: str
) -> None:
    _concept_id, _concept_type, front = _concept(
        _memory(privacy, sensitivity), "synthetic"
    )
    assert front["memfw"]["privacy"] == "shared"


def test_privacy_field_fleet_is_shared_on_the_fts_path() -> None:
    level = _frontmatter_level("fleet", None)
    assert level == "shared"
    assert read_path.admits(_PUBLIC_SHARED, level) is True
    assert read_path.admits(frozenset({"public"}), level) is False


@pytest.mark.parametrize("field", ["   ", "\t", "none", "null", " NONE ", "Null"])
def test_blank_or_none_sensitivity_field_is_absent(field: str) -> None:
    assert _frontmatter_level("public", field) == "public"
    assert effective_level("public", (), sensitivity=field) == "public"
