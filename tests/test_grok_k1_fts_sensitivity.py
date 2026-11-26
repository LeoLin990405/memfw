"""Contract oracle for sensitivity on the FTS read path. Levels are literals."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from memfw.core.models import MemoryDocument
from memfw.dream.model import Candidate
from memfw.dream.questions import conflict_questions, is_private
from memfw.index import read_path, readonly
from memfw.okf.export import _concept

_NOW = datetime(2026, 1, 1, tzinfo=UTC)

_PUBLIC = frozenset({"public"})
_PUBLIC_SHARED = frozenset({"public", "shared"})
_ADMISSION = {
    "public": (True, True),
    "shared": (False, True),
    "local-private": (False, False),
    "unknown": (False, False),
}

# (sensitivity field, single tag, expected level). None omits that key.
# privacy is always public, so a missing sensitivity key is public.
_CASES: tuple[tuple[str | None, str | None, str], ...] = (
    ("public", None, "public"),
    ("PUBLIC", None, "public"),
    (" Public ", None, "public"),
    ("shared", None, "shared"),
    ("fleet", None, "shared"),
    ("local-private", None, "local-private"),
    ("   ", None, "unknown"),
    ("secret", None, "unknown"),
    ("private", None, "local-private"),
    ("", None, "public"),
    ("public", "sensitivity:public", "public"),
    ("PUBLIC", "sensitivity:public", "public"),
    (" Public ", "sensitivity:public", "public"),
    ("shared", "sensitivity:public", "shared"),
    ("fleet", "sensitivity:public", "shared"),
    ("local-private", "sensitivity:public", "local-private"),
    ("   ", "sensitivity:public", "unknown"),
    ("secret", "sensitivity:public", "unknown"),
    ("private", "sensitivity:public", "local-private"),
    ("", "sensitivity:public", "public"),
    (None, "sensitivity:public", "public"),
    (None, "sensitivity:private", "local-private"),
    (None, "sensitivity:", "unknown"),
    (None, "sensitivity:PUBLIC", "unknown"),
    (None, "sensitivity: public", "unknown"),
    (None, "x-sensitivity:public", "public"),
    (None, "x-sensitivity:secret", "public"),
    ("public", "sensitivity:shared", "shared"),
    ("public", "sensitivity:", "unknown"),
    ("public", "sensitivity:PUBLIC", "unknown"),
    ("public", "sensitivity: public", "unknown"),
    ("public", "sensitivity:private", "local-private"),
    ("public", "x-sensitivity:local-private", "public"),
)


def _quoted(value: str) -> str:
    dumped = yaml.safe_dump(value, default_style='"').splitlines()[0]
    assert yaml.safe_load(dumped) == value
    return dumped


def _level(field: str | None, tag: str | None) -> str:
    lines = ["---", "privacy: public"]
    if field is not None:
        lines.append("sensitivity: " + _quoted(field))
    if tag is not None:
        lines.append("tags:")
        lines.append("  - " + _quoted(tag))
    lines.extend(["---", "synthetic"])
    raw = "\n".join(lines) + "\n"
    meta = yaml.safe_load(raw.split("---\n", 2)[1])
    assert isinstance(meta, dict)
    level = readonly.metadata_privacy(raw, meta, "public")
    assert level == read_path.metadata_level(meta, "public")
    return level


def _case_id(field: str | None, tag: str | None, expected: str) -> str:
    field_text = "omit" if field is None else repr(field)
    tag_text = "omit" if tag is None else repr(tag)
    return f"field={field_text} tag={tag_text} -> {expected}"


@pytest.mark.parametrize(
    ("field", "tag", "expected"),
    _CASES,
    ids=[_case_id(*case) for case in _CASES],
)
def test_sensitivity_level(field: str | None, tag: str | None, expected: str) -> None:
    level = _level(field, tag)
    assert level == expected
    only_public, public_and_shared = _ADMISSION[level]
    assert read_path.admits(_PUBLIC, level) is only_public
    assert read_path.admits(_PUBLIC_SHARED, level) is public_and_shared


def test_read_path_version_contract() -> None:
    assert read_path.READ_PATH_VERSION == 3
    assert readonly.REQUIRED_READ_PATH_VERSION == 3
    assert readonly.INDEX_SCHEMA_VERSION == 2


def test_check_read_path_rejects_older_copy() -> None:
    module = SimpleNamespace(READ_PATH_VERSION=2)
    with pytest.raises(ImportError, match="older than the 3"):
        readonly._check_read_path(module, "synthetic-origin")


def test_check_read_path_rejects_missing_version() -> None:
    with pytest.raises(ImportError):
        readonly._check_read_path(SimpleNamespace(), "synthetic-origin")


def test_check_read_path_accepts_version_3() -> None:
    module = SimpleNamespace(READ_PATH_VERSION=3)
    assert readonly._check_read_path(module, "synthetic-origin") is module


def test_reference_reader_does_not_export_shared_as_unrestricted() -> None:
    """The 3-class reference reader has no shared bucket. Fail closed, not none."""

    from memfw.ports.reference._vault import _sensitivity_class, _sensitivity_tag_class

    assert _sensitivity_class("public") == "none"
    assert _sensitivity_class("shared") == "unknown"
    assert _sensitivity_class("fleet") == "unknown"
    assert _sensitivity_class("local-private") == "local-private"
    assert _sensitivity_tag_class("sensitivity:public") == "none"
    assert _sensitivity_tag_class("sensitivity:shared") == "unknown"
    assert _sensitivity_tag_class("sensitivity:fleet") == "unknown"
    assert _sensitivity_tag_class("sensitivity:local-private") == "local-private"


def _memory(memory_id: str, privacy: str | None, sensitivity: str | None) -> MemoryDocument:
    document = MemoryDocument(
        id=memory_id,
        title="synthetic",
        created_at=_NOW,
        updated_at=_NOW,
        body="synthetic body",
        privacy=privacy,
    )
    if sensitivity is not None:
        document._sensitivity_key = (sensitivity,)
    return document


@pytest.mark.parametrize(
    ("privacy", "sensitivity", "expected"),
    [
        ("public", "shared", "shared"),
        ("public", "fleet", "shared"),
        (None, "shared", "shared"),
        (None, "fleet", "shared"),
        ("public", "public", "public"),
        (None, "public", None),
        ("local-private", "shared", "local-private"),
        ("public", "private", "local-private"),
    ],
)
def test_okf_concept_exports_shared_sensitivity(
    privacy: str | None, sensitivity: str, expected: str | None
) -> None:
    _concept_id, _concept_type, front = _concept(
        _memory("m-synth", privacy, sensitivity), "synthetic"
    )
    assert front["memfw"].get("privacy") == expected


def test_open_question_stamps_shared_when_privacy_fields_are_absent() -> None:
    left = _memory("m-left", None, "shared")
    right = _memory("m-right", None, "fleet")
    assert is_private(left) is False
    assert is_private(right) is False
    found, stats = conflict_questions(
        [
            Candidate(
                operation="curate",
                action="supersede",
                memory_ids=["m-left", "m-right"],
                reason="synthetic disagreement",
            )
        ],
        [left, right],
        tenant="",
    )
    assert stats.skipped_private == 0
    assert len(found) == 1
    assert found[0].changes["new_memory"]["privacy"] == "shared"


def test_open_question_stays_unstamped_without_a_sensitivity_class() -> None:
    left = _memory("m-left", None, None)
    right = _memory("m-right", None, "public")
    found, _stats = conflict_questions(
        [
            Candidate(
                operation="curate",
                action="supersede",
                memory_ids=["m-left", "m-right"],
                reason="synthetic disagreement",
            )
        ],
        [left, right],
        tenant="",
    )
    assert "privacy" not in found[0].changes["new_memory"]


def test_service_script_keeps_required_read_path_version_2() -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "memfw_readonly_service.py"
    lines = script.read_text(encoding="utf-8").splitlines()
    assert "REQUIRED_READ_PATH_VERSION = 2" in lines
