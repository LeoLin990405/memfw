"""fix070 W1-W3: non-string identity/routing fields of a write request.

memory-write-v1.md §2.2 types ``tenant: str``, ``proposal_id: str | None``,
``source_session: str | None`` and ``source_path: str | None``.  A value of any
other type must be rejected with ``WriteValidationError`` before anything is
written; valid strings (and the contract's ``None`` / missing defaults) keep
their current behaviour.  All data is synthetic and lives under ``tmp_path``.
"""

from __future__ import annotations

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
MISSING = object()
NON_STRINGS = [
    pytest.param(7, id="int"),
    pytest.param(True, id="bool"),
    pytest.param(1.5, id="float"),
    pytest.param(b"bytes", id="bytes"),
    pytest.param(["x"], id="list"),
    pytest.param({"id": "x"}, id="mapping"),
]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    import os

    for name in list(os.environ):
        if name.startswith("MEMFW_") or name.startswith("FLEET_MEMORY_"):
            monkeypatch.delenv(name, raising=False)


def _context(**changes: Any) -> SourceContext:
    values: dict[str, Any] = {
        "source_app": "fix070-test",
        "source_session": "fix070-session",
        "source_path": "synthetic:fix070",
    }
    values.update(changes)
    return SourceContext(**values)


def _request(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "entry_path": "remember",
        "title": "Synthetic fix070 observation",
        "content": "A reusable synthetic observation for fix070 tests.",
        "epistemic": "inference",
        "causal": "none",
        "evidence": ("kh:synthetic/fix070",),
        "privacy": "shared",
    }
    for key, value in changes.items():
        if value is MISSING:
            values.pop(key, None)
        else:
            values[key] = value
    return values


def _tree(vault: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(vault).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in sorted(vault.rglob("*"))
        if p.name != ".write-gate.lock"
    }


def _seeded_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    seeded = stage_write(vault, _request(proposal_id="fix070-seed"), context=_context(), now=NOW)
    assert seeded.staged
    return vault


def _assert_rejected_no_write(tmp_path: Path, request: Any, field: str) -> None:
    vault = _seeded_vault(tmp_path)
    before = _tree(vault)
    with pytest.raises(WriteValidationError, match=field):
        stage_write(vault, request, context=_context(), now=NOW)
    assert _tree(vault) == before


def _staged_frontmatter(vault: Path, request: Any, context: SourceContext | None = None) -> dict:
    result = stage_write(vault, request, context=context or _context(), now=NOW)
    assert result.staged and result.staged_path
    return dict(read_staged_candidate(vault / result.staged_path, vault=vault, now=NOW).frontmatter)


# ----------------------------------------------------------------- W1 tenant


@pytest.mark.parametrize("value", NON_STRINGS)
def test_w1_tenant_non_string_rejected_without_write(tmp_path: Path, value: Any) -> None:
    _assert_rejected_no_write(tmp_path, _request(tenant=value), "tenant")


@pytest.mark.parametrize("value", NON_STRINGS)
def test_w1_tenant_non_string_rejected_by_coerce_and_evaluate(value: Any) -> None:
    with pytest.raises(WriteValidationError, match="tenant"):
        coerce_write_request(_request(tenant=value))
    with pytest.raises(WriteValidationError, match="tenant"):
        evaluate_write(_request(tenant=value), context=_context(), now=NOW)


@pytest.mark.parametrize("value", [MISSING, ""])
def test_w1_tenant_absent_still_defaults_to_empty(tmp_path: Path, value: Any) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(vault, _request(tenant=value))
    assert fm.get("tenant", "") == ""


def test_w1_tenant_explicit_null_rejected(tmp_path: Path) -> None:
    # fix070r3 C3: explicit null is not a string (memory-write-v1 §2.2).
    with pytest.raises(WriteValidationError, match="tenant"):
        coerce_write_request(_request(tenant=None))
    _assert_rejected_no_write(tmp_path, _request(tenant=None), "tenant")


@pytest.mark.parametrize("value", ["tenant-a", "   "])
def test_w1_tenant_string_kept_verbatim(tmp_path: Path, value: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(vault, _request(tenant=value))
    assert fm.get("tenant", "") == value


# ------------------------------------------------------------ W2 proposal_id


@pytest.mark.parametrize("value", NON_STRINGS)
def test_w2_proposal_id_non_string_rejected_without_write(tmp_path: Path, value: Any) -> None:
    _assert_rejected_no_write(tmp_path, _request(proposal_id=value), "proposal_id")


@pytest.mark.parametrize("value", NON_STRINGS)
def test_w2_proposal_id_non_string_rejected_by_evaluate(value: Any) -> None:
    with pytest.raises(WriteValidationError, match="proposal_id"):
        evaluate_write(_request(proposal_id=value), context=_context(), now=NOW)


@pytest.mark.parametrize("value", [MISSING, None])
def test_w2_proposal_id_absent_still_generated(tmp_path: Path, value: Any) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(vault, _request(proposal_id=value))
    assert isinstance(fm.get("proposal_id"), str) and fm["proposal_id"].startswith("remember-")


def test_w2_proposal_id_valid_string_kept(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(vault, _request(proposal_id="fix070-ok.1:a"))
    assert fm["proposal_id"] == "fix070-ok.1:a"


def test_w2_proposal_id_invalid_string_still_validation_error() -> None:
    with pytest.raises(WriteValidationError, match="proposal_id"):
        evaluate_write(_request(proposal_id="../escape"), context=_context(), now=NOW)


# ------------------------------------------------ W3 source_session / source_path


@pytest.mark.parametrize("field", ["source_session", "source_path"])
@pytest.mark.parametrize("value", NON_STRINGS)
def test_w3_source_fields_non_string_rejected_without_write(
    tmp_path: Path, field: str, value: Any
) -> None:
    _assert_rejected_no_write(tmp_path, _request(**{field: value}), field)


@pytest.mark.parametrize("field", ["source_session", "source_path"])
@pytest.mark.parametrize("value", NON_STRINGS)
def test_w3_source_fields_non_string_rejected_by_evaluate(field: str, value: Any) -> None:
    with pytest.raises(WriteValidationError, match=field):
        evaluate_write(_request(**{field: value}), context=_context(), now=NOW)


@pytest.mark.parametrize("field", ["source_session", "source_path"])
def test_w3_direct_write_request_dataclass_also_rejected(tmp_path: Path, field: str) -> None:
    """A hand-built WriteRequest bypasses mapping coercion; it must still be rejected."""
    base = _request()
    base["evidence"] = tuple(base["evidence"])
    _assert_rejected_no_write(tmp_path, WriteRequest(**base, **{field: 7}), field)


def test_w3_source_fields_strings_kept(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(
        vault, _request(source_session="req-session", source_path="req:path")
    )
    assert fm["source_session"] == "req-session"
    assert fm["source_path"] == "req:path"


@pytest.mark.parametrize("value", [MISSING, None, "", "   "])
def test_w3_source_fields_absent_fall_back(tmp_path: Path, value: Any) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    bare = SourceContext(source_app="fix070-test", source_session=None, source_path=None)
    fm = _staged_frontmatter(
        vault, _request(entry_path="dream", source_session=value, source_path=value), bare
    )
    assert fm["source_session"].startswith("local:")
    assert fm["source_path"] == "entry:dream"
