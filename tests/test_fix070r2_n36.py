"""fix070r2 070-N36: reserved key names inside ``WriteRequest.extra``.

memory-write-v1.md §2.2 (Leo 2026-11-25, 070-N36): any of ``privacy``,
``privacy_class``, ``sensitivity``, ``sensitivity_class``, ``authority``,
``actor``, ``human_decision``, ``source_*``, ``lint_*``, ``quarantine*``,
``status``, ``lifecycle``, ``entry_path``, ``created_at``, ``recorded_at`` in
``extra`` is rejected with ``WriteValidationError`` and nothing is written.
Keys outside the list keep their current behaviour.  All data is synthetic and
lives under ``tmp_path``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.meta import (
    SourceContext,
    WriteRequest,
    WriteValidationError,
    coerce_write_request,
    evaluate_write,
    read_staged_candidate,
    stage_write,
)

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

RESERVED_KEYS = [
    "privacy",
    "privacy_class",
    "sensitivity",
    "sensitivity_class",
    "authority",
    "actor",
    "human_decision",
    "status",
    "lifecycle",
    "entry_path",
    "created_at",
    "recorded_at",
    # source_* prefix
    "source_",
    "source_x",
    "source_app",
    "source_kind",
    # lint_* prefix
    "lint_",
    "lint_y",
    "lint_flags",
    "lint_override",
    # quarantine* prefix
    "quarantine",
    "quarantined",
    "quarantine_reason",
    "quarantinex",
]

ALLOWED_KEYS = [
    "topic",
    "note_kind",
    "sourcex",  # `source_*` needs the underscore
    "lintx",  # `lint_*` needs the underscore
    "quarantin",  # shorter than the `quarantine` prefix
    "my_privacy_class",  # reserved names are matched whole / by prefix only
    "x_status",
]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    for name in list(os.environ):
        if name.startswith("MEMFW_") or name.startswith("FLEET_MEMORY_"):
            monkeypatch.delenv(name, raising=False)


def _context() -> SourceContext:
    return SourceContext(
        source_app="fix070r2-test",
        source_session="fix070r2-session",
        source_path="synthetic:fix070r2",
    )


def _request(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "entry_path": "remember",
        "title": "Synthetic fix070r2 observation",
        "content": "A reusable synthetic observation for fix070r2 tests.",
        "epistemic": "inference",
        "causal": "none",
        "evidence": ("kh:synthetic/fix070r2",),
        "privacy": "shared",
    }
    values.update(changes)
    return values


def _tree(vault: Path) -> dict[str, bytes | None]:
    if not vault.exists():
        return {}
    return {
        str(path.relative_to(vault)): path.read_bytes() if path.is_file() else None
        for path in sorted(vault.rglob("*"))
    }


@pytest.mark.parametrize("key", RESERVED_KEYS)
def test_reserved_extra_key_rejected_by_coerce_mapping(key: str) -> None:
    with pytest.raises(WriteValidationError, match="reserved"):
        coerce_write_request(_request(extra={key: "self-declared"}))


@pytest.mark.parametrize("key", RESERVED_KEYS)
def test_reserved_extra_key_rejected_by_coerce_dataclass(key: str) -> None:
    request = WriteRequest(**_request(extra={key: "self-declared"}))
    with pytest.raises(WriteValidationError, match="reserved"):
        coerce_write_request(request)


@pytest.mark.parametrize("key", RESERVED_KEYS)
def test_reserved_extra_key_rejected_by_evaluate(key: str) -> None:
    with pytest.raises(WriteValidationError):
        evaluate_write(_request(extra={key: "self-declared"}), context=_context(), now=NOW)


@pytest.mark.parametrize("key", RESERVED_KEYS)
def test_reserved_extra_key_rejected_by_stage_without_writing(
    key: str, tmp_path: Path
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    before = _tree(vault)
    with pytest.raises(WriteValidationError):
        stage_write(
            vault, _request(extra={key: "self-declared"}), context=_context(), now=NOW
        )
    assert _tree(vault) == before


def test_reserved_key_among_allowed_keys_still_rejected() -> None:
    with pytest.raises(WriteValidationError, match="sensitivity_class"):
        coerce_write_request(
            _request(extra={"topic": "a", "sensitivity_class": "public", "note_kind": "b"})
        )


def test_non_mapping_extra_on_dataclass_rejected() -> None:
    request = WriteRequest(**_request(extra=["privacy_class"]))  # type: ignore[arg-type]
    with pytest.raises(WriteValidationError, match="extra must be a mapping"):
        coerce_write_request(request)


@pytest.mark.parametrize("key", ALLOWED_KEYS)
def test_allowed_extra_key_still_written(key: str, tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    req = coerce_write_request(_request(extra={key: "synthetic-value"}))
    assert dict(req.extra) == {key: "synthetic-value"}
    decision = evaluate_write(_request(extra={key: "synthetic-value"}), context=_context(), now=NOW)
    assert decision.accepted
    assert decision.frontmatter[key] == "synthetic-value"
    staged = stage_write(
        vault, _request(extra={key: "synthetic-value"}), context=_context(), now=NOW
    )
    parsed = read_staged_candidate(vault / staged.staged_path, vault=vault, now=NOW)
    assert parsed.frontmatter[key] == "synthetic-value"


def test_empty_and_missing_extra_unchanged() -> None:
    assert dict(coerce_write_request(_request()).extra) == {}
    assert dict(coerce_write_request(_request(extra=None)).extra) == {}
    assert dict(coerce_write_request(_request(extra={})).extra) == {}


# Coordinator 2026-11-25: same normalisation as the existing reserved-key check
# (str() -> strip() -> casefold()) before whole-name / prefix comparison.
FOLDED_RESERVED_KEYS = [
    "Sensitivity",
    " sensitivity",
    "PRIVACY_CLASS",
    "privacy_class ",
    "Source_x",
    "LINT_x",
    "Quarantine_x",
]
FOLDED_ALLOWED_KEYS = ["Topic", "sourcex", "Note_Kind", "LINTX"]


@pytest.mark.parametrize("key", FOLDED_RESERVED_KEYS)
def test_case_and_whitespace_variants_rejected(key: str) -> None:
    with pytest.raises(WriteValidationError, match="reserved"):
        coerce_write_request(_request(extra={key: "self-declared"}))
    with pytest.raises(WriteValidationError, match="reserved"):
        coerce_write_request(WriteRequest(**_request(extra={key: "self-declared"})))


@pytest.mark.parametrize("key", FOLDED_ALLOWED_KEYS)
def test_case_variants_outside_list_still_written(key: str) -> None:
    decision = evaluate_write(_request(extra={key: "synthetic-value"}), context=_context(), now=NOW)
    assert decision.accepted
    assert decision.frontmatter[key] == "synthetic-value"
