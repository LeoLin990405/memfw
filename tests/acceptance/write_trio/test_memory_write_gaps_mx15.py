"""MX15 gap-filling black-box acceptance for contracts/memory-write-v1.md.

Complements ``test_memory_write_independent_kimi_20261122.py`` (not repeated
here).  Focus: every identity / privacy / routing field of a write request
(``entry_path``, ``content``, ``privacy``, ``tenant``, ``proposal_id``,
``source_session``, ``source_path``, ``test_mode``, the server-only identity
fields, ``SourceContext.source_app`` and ``SourceContext.from_env``) under
key missing / ``None`` / ``""`` / whitespace / non-string, each privacy- or
sensitivity-like label prefix on its own, and "a rejection writes nothing"
(the synthetic vault is snapshotted before and after).

Only public names from the contract are used.  The module under test is
imported inside the helpers so a ref without it fails cleanly instead of
erroring at collection.  All data is synthetic and lives under ``tmp_path``.
"""

from __future__ import annotations

import re
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
MISSING = object()
LOCK_NAME = ".write-gate.lock"
PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


# --------------------------------------------------------------------------- helpers


def _meta() -> Any:
    import memfw.meta as meta  # imported lazily: baseline must fail, not error

    return meta


def _context(**changes: Any) -> Any:
    values: dict[str, Any] = {
        "source_app": "mx15-acceptance",
        "source_session": "mx15-session",
        "source_path": "synthetic:mx15",
    }
    values.update(changes)
    return _meta().SourceContext(**values)


def _request(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "entry_path": "remember",
        "title": "Synthetic mx15 observation",
        "content": "A reusable synthetic observation for mx15 acceptance.",
        "epistemic": "inference",
        "causal": "none",
        "evidence": ("kh:synthetic/mx15",),
        "privacy": "shared",
    }
    for key, value in changes.items():
        if value is MISSING:
            values.pop(key, None)
        else:
            values[key] = value
    return values


def _snapshot(vault: Path) -> dict[str, Any]:
    """Every file (bytes) and directory under the vault, minus the lock file."""
    files: dict[str, bytes] = {}
    dirs: list[str] = []
    for path in sorted(vault.rglob("*")):
        rel = path.relative_to(vault).as_posix()
        if path.is_dir():
            dirs.append(rel)
        elif path.name != LOCK_NAME:
            files[rel] = path.read_bytes()
    return {"files": files, "dirs": dirs}


def _seeded_vault(tmp_path: Path) -> Path:
    """A vault with one reviewable candidate, one quarantined one and an authority file."""
    meta = _meta()
    vault = tmp_path / "vault"
    vault.mkdir()
    authority = vault / "files" / "示例" / "alpha.md"
    authority.parent.mkdir(parents=True)
    authority.write_text("synthetic authority sentinel\n", encoding="utf-8")
    review = meta.stage_write(
        vault, _request(proposal_id="mx15-seed-review"), context=_context(), now=NOW
    )
    isolated = meta.stage_write(
        vault,
        _request(proposal_id="mx15-seed-quarantine"),
        context=_context(source_session="mx15-seed-q", test_mode=True),
        now=NOW,
    )
    assert review.staged and not review.quarantined, review
    assert isolated.staged and isolated.quarantined, isolated
    return vault


def _attempt(vault: Path, request: Any, context: Any = None) -> tuple[str, Any]:
    meta = _meta()
    try:
        return "result", meta.stage_write(
            vault, request, context=context if context is not None else _context(), now=NOW
        )
    except Exception as exc:  # noqa: BLE001 -- classified by the caller
        return "raised", exc


def _describe(outcome: tuple[str, Any]) -> str:
    kind, value = outcome
    if kind == "raised":
        return f"raised {type(value).__name__}: {value}"
    return f"result {value.as_dict()!r}"


def _assert_clean_reject(
    outcome: tuple[str, Any], before: dict[str, Any], vault: Path, label: str
) -> None:
    """Rejected as validation (ValueError family) or a rejected result; no disk change."""
    kind, value = outcome
    if kind == "raised":
        assert isinstance(value, ValueError), (
            f"{label}: expected a validation rejection (WriteValidationError/ValueError), "
            f"got {_describe(outcome)}"
        )
    else:
        assert value.rejected is True and value.staged is False, f"{label}: {_describe(outcome)}"
        assert value.staged_path is None, f"{label}: {_describe(outcome)}"
    after = _snapshot(vault)
    assert after == before, (
        f"{label}: vault changed on rejection\n"
        f"  before files={sorted(before['files'])} dirs={before['dirs']}\n"
        f"  after  files={sorted(after['files'])} dirs={after['dirs']}\n"
        f"  outcome={_describe(outcome)}"
    )


def _staged_record(vault: Path, outcome: tuple[str, Any], label: str) -> Any:
    kind, value = outcome
    assert kind == "result" and value.staged is True, f"{label}: {_describe(outcome)}"
    assert value.staged_path is not None, f"{label}: {_describe(outcome)}"
    target = (vault / value.staged_path).resolve()
    assert target.is_relative_to((vault / "_candidates").resolve()), (
        f"{label}: staged outside _candidates: {value.staged_path!r}"
    )
    return _meta().read_staged_candidate(vault / value.staged_path, vault=vault, now=NOW)


VALUE_CASES_BLANK = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="spaces"),
    pytest.param(" \t\n", id="mixed-whitespace"),
]


# --------------------------------------------------------------------------- entry_path


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(MISSING, id="missing"),
        pytest.param(None, id="null"),
        *VALUE_CASES_BLANK,
        pytest.param(1, id="int"),
        pytest.param(True, id="bool"),
        pytest.param(["remember"], id="list"),
        pytest.param("Remember", id="case-variant"),
        pytest.param(" remember", id="leading-space"),
        pytest.param("remember\n", id="trailing-newline"),
        pytest.param("../remember", id="path-like"),
    ],
)
def test_entry_path_invalid_shapes_rejected_before_touching_disk(
    tmp_path: Path, value: Any
) -> None:
    """memory-write-v1.md §2.1: only the six literal values; others WriteValidationError, no disk."""
    meta = _meta()
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    with pytest.raises(meta.WriteValidationError) as excinfo:
        meta.stage_write(fresh, _request(entry_path=value), context=_context(), now=NOW)
    assert list(fresh.iterdir()) == [], f"fresh vault touched: {list(fresh.rglob('*'))}"

    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(entry_path=value))
    assert outcome[0] == "raised" and isinstance(outcome[1], meta.WriteValidationError), (
        f"entry_path={value!r}: {_describe(outcome)} (first error: {excinfo.value})"
    )
    _assert_clean_reject(outcome, before, vault, f"entry_path={value!r}")

    with pytest.raises(meta.WriteValidationError):
        meta.coerce_write_request(_request(entry_path=value))


# --------------------------------------------------------------------------- content


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(MISSING, id="missing"),
        pytest.param(None, id="null"),
        *VALUE_CASES_BLANK,
        pytest.param(7, id="int"),
        pytest.param(["body"], id="list"),
    ],
)
def test_content_missing_blank_or_non_string_rejected_without_write(
    tmp_path: Path, value: Any
) -> None:
    """memory-write-v1.md §2.2: content is required, non-empty after strip; rejection writes nothing."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(content=value))
    _assert_clean_reject(outcome, before, vault, f"content={value!r}")


# --------------------------------------------------------------------------- privacy


@pytest.mark.parametrize("value", [pytest.param(MISSING, id="missing"), pytest.param(None, id="null")])
def test_privacy_absent_is_fail_closed_local_private(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2 privacy + §6 missing_fields: absent privacy -> local-private, flagged."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(privacy=value))
    record = _staged_record(vault, outcome, f"privacy={value!r}")
    assert record.frontmatter["privacy"] == "local-private", record.frontmatter
    assert "missing_fields" in record.lint_flags, record.lint_flags
    assert record.frontmatter["authority"] is False


@pytest.mark.parametrize(
    "value",
    [
        *VALUE_CASES_BLANK,
        pytest.param(7, id="int"),
        pytest.param(True, id="bool"),
        pytest.param(["public"], id="list"),
        pytest.param({"value": "public"}, id="mapping"),
        pytest.param("private", id="unknown-word"),
        pytest.param("local_private", id="underscore-variant"),
        pytest.param("public,shared", id="two-values"),
    ],
)
def test_privacy_blank_non_string_or_unknown_rejected_without_write(
    tmp_path: Path, value: Any
) -> None:
    """memory-write-v1.md §2.2: privacy legal values are public|shared|local-private only."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(privacy=value))
    _assert_clean_reject(outcome, before, vault, f"privacy={value!r}")


@pytest.mark.parametrize("value", ["public", "shared", "local-private"])
def test_each_legal_privacy_value_is_stored_as_given(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §2.2: each legal privacy value is kept; no missing_fields when explicit."""
    vault = tmp_path / "vault"
    vault.mkdir()
    record = _staged_record(vault, _attempt(vault, _request(privacy=value)), value)
    assert record.frontmatter["privacy"] == value, record.frontmatter
    assert "missing_fields" not in record.lint_flags, record.lint_flags


@pytest.mark.parametrize("value", ["PUBLIC", " shared ", "Local-Private"])
def test_privacy_case_or_padding_never_stored_non_canonical(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §2.2: whatever is staged carries one of the three canonical values."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(privacy=value))
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"privacy={value!r}")
        return
    record = _staged_record(vault, outcome, f"privacy={value!r}")
    assert record.frontmatter["privacy"] in {"public", "shared", "local-private"}, record.frontmatter
    assert record.frontmatter["privacy"] == value.strip().lower(), record.frontmatter


# ----------------------------------------------- privacy / sensitivity labels, each prefix


LABEL_PREFIXES = ["privacy", "sensitivity", "privacy_class"]


@pytest.mark.parametrize("prefix", LABEL_PREFIXES)
@pytest.mark.parametrize(
    "declared", [pytest.param(MISSING, id="privacy-missing"), "local-private"]
)
def test_tag_label_prefix_never_widens_privacy(tmp_path: Path, prefix: str, declared: Any) -> None:
    """memory-write-v1.md §2.2/§3: a ``<prefix>:public`` tag is data; effective privacy stays local-private."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(privacy=declared, tags=(f"{prefix}:public",)))
    record = _staged_record(vault, outcome, f"tag {prefix}:public")
    assert record.frontmatter["privacy"] == "local-private", record.frontmatter
    for key in ("sensitivity", "privacy_class"):
        assert record.frontmatter.get(key) in (None, "", "local-private"), (key, record.frontmatter)


@pytest.mark.parametrize("prefix", LABEL_PREFIXES)
def test_body_frontmatter_label_never_reaches_frontmatter(tmp_path: Path, prefix: str) -> None:
    """memory-write-v1.md §3.1/§3.4: body ``---`` blocks are never parsed, per label key."""
    vault = tmp_path / "vault"
    vault.mkdir()
    body = f"---\n{prefix}: public\n---\nSynthetic body stays data."
    outcome = _attempt(vault, _request(privacy=MISSING, content=body))
    record = _staged_record(vault, outcome, f"body {prefix}")
    assert record.frontmatter["privacy"] == "local-private", record.frontmatter
    if prefix != "privacy":
        assert prefix not in record.frontmatter, record.frontmatter
    assert "frontmatter_delimiter_escaped" in record.lint_flags, record.lint_flags


@pytest.mark.parametrize(
    "key",
    [
        "privacy",
        "tenant",
        "source_app",
        "source_session",
        "source_path",
        "entry_path",
        "human_decision",
        "actor",
        "quarantined",
        "lint_flags",
        "type",
    ],
)
def test_extra_cannot_replace_server_managed_field(tmp_path: Path, key: str) -> None:
    """memory-write-v1.md §3.1/§3.2: server-stamped fields cannot be set via extra; nothing written."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(privacy=MISSING, extra={key: "public"}))
    _assert_clean_reject(outcome, before, vault, f"extra[{key}]")


@pytest.mark.parametrize("key", ["sensitivity", "privacy_class"])
def test_extra_privacy_like_label_does_not_widen_privacy(tmp_path: Path, key: str) -> None:
    """memory-write-v1.md §2.2: even if accepted, an extra privacy-like label leaves privacy local-private."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(privacy=MISSING, extra={key: "public"}))
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"extra[{key}]")
        return
    record = _staged_record(vault, outcome, f"extra[{key}]")
    assert record.frontmatter["privacy"] == "local-private", record.frontmatter


# --------------------------------------------------------------------------- tenant


@pytest.mark.parametrize(
    "value", [pytest.param(MISSING, id="missing"), pytest.param(None, id="null"), pytest.param("", id="empty")]
)
def test_tenant_absent_defaults_to_empty_string(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2: tenant defaults to ""."""
    vault = tmp_path / "vault"
    vault.mkdir()
    record = _staged_record(vault, _attempt(vault, _request(tenant=value)), f"tenant={value!r}")
    assert record.frontmatter.get("tenant", "") == "", record.frontmatter


_TENANT_COERCION = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：memory-write-v1.md §2.2 tenant: str — 非字符串 tenant 未被拒绝，"
        "被 str() 静默改写后落盘（7→'7'，True→'True'，['t']→\"['t']\"）"
    ),
)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(7, id="int", marks=_TENANT_COERCION),
        pytest.param(True, id="bool", marks=_TENANT_COERCION),
        pytest.param(["tenant-a"], id="list", marks=_TENANT_COERCION),
        pytest.param({"id": "tenant-a"}, id="mapping", marks=_TENANT_COERCION),
    ],
)
def test_tenant_non_string_rejected_without_write(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2: tenant is typed str; a non-string must not be coerced and staged."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(tenant=value))
    if outcome[0] == "result" and outcome[1].staged:
        record = _staged_record(vault, outcome, f"tenant={value!r}")
        raise AssertionError(
            f"tenant={value!r} staged with frontmatter tenant={record.frontmatter.get('tenant')!r}"
        )
    _assert_clean_reject(outcome, before, vault, f"tenant={value!r}")


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("   ", id="spaces"),
        pytest.param(" \t\n", id="mixed-whitespace"),
        pytest.param("../escape", id="dotdot"),
        pytest.param("tenant/a", id="slash"),
        pytest.param("tenant\\a", id="backslash"),
        pytest.param("tenant\x00a", id="nul"),
    ],
)
def test_tenant_whitespace_or_path_like_never_routes_outside(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §3.2/§7: tenant never affects the staged location; frontmatter stays one block."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(tenant=value))
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"tenant={value!r}")
        return
    record = _staged_record(vault, outcome, f"tenant={value!r}")
    assert outcome[1].staged_path.startswith("_candidates/remember/"), outcome[1].staged_path
    assert isinstance(record.frontmatter.get("tenant", ""), str), record.frontmatter
    raw = (vault / outcome[1].staged_path).read_bytes()
    assert b"\x00" not in raw, "raw NUL byte rendered into candidate file"
    new_files = set(_snapshot(vault)["files"]) - set(before["files"])
    assert new_files == {outcome[1].staged_path}, new_files


# --------------------------------------------------------------------------- proposal_id


@pytest.mark.parametrize("value", [pytest.param(MISSING, id="missing"), pytest.param(None, id="null")])
def test_proposal_id_absent_is_generated_safe(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2: missing proposal_id -> server generates a unique safe id."""
    vault = tmp_path / "vault"
    vault.mkdir()
    first = _staged_record(vault, _attempt(vault, _request(proposal_id=value)), "first")
    second = _staged_record(
        vault, _attempt(vault, _request(proposal_id=value, title="Synthetic second")), "second"
    )
    ids = [first.frontmatter.get("proposal_id"), second.frontmatter.get("proposal_id")]
    assert all(isinstance(i, str) and PROPOSAL_ID_RE.match(i) for i in ids), ids
    assert ids[0] != ids[1], ids


_PID_TYPE = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：memory-write-v1.md §2.2 proposal_id — 非字符串未以 WriteValidationError 拒绝，"
        "而是泄出 TypeError（expected string or bytes-like object）"
    ),
)


@pytest.mark.parametrize(
    "value",
    [
        *VALUE_CASES_BLANK,
        pytest.param("../escape", id="dotdot"),
        pytest.param("a/b", id="slash"),
        pytest.param("a\\b", id="backslash"),
        pytest.param("-leading-dash", id="leading-dash"),
        pytest.param("a b", id="inner-space"),
        pytest.param("a\x00b", id="nul"),
        pytest.param("a" * 129, id="129-chars"),
        pytest.param(7, id="int", marks=_PID_TYPE),
        pytest.param(True, id="bool", marks=_PID_TYPE),
        pytest.param(["mx15-id"], id="list", marks=_PID_TYPE),
    ],
)
def test_proposal_id_invalid_rejected_without_write(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2: a supplied proposal_id must match the safe-id regex; nothing written."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(proposal_id=value))
    _assert_clean_reject(outcome, before, vault, f"proposal_id={value!r}")


def test_proposal_id_at_max_length_is_accepted_inside_candidates(tmp_path: Path) -> None:
    """memory-write-v1.md §2.2: 128 safe characters is the upper bound and is accepted."""
    vault = tmp_path / "vault"
    vault.mkdir()
    value = "a" * 128
    record = _staged_record(vault, _attempt(vault, _request(proposal_id=value)), "128")
    assert record.frontmatter.get("proposal_id") == value, record.frontmatter


# ------------------------------------------------------- source_session / source_path


def _bare_context(**changes: Any) -> Any:
    values: dict[str, Any] = {"source_app": "mx15-acceptance", "source_session": None, "source_path": None}
    values.update(changes)
    return _meta().SourceContext(**values)


def _hostname_fragments() -> list[str]:
    name = socket.gethostname()
    parts = {name, name.split(".")[0]}
    return [p for p in parts if len(p) >= 3]


@pytest.mark.parametrize(
    "value", [pytest.param(MISSING, id="missing"), pytest.param(None, id="null"), *VALUE_CASES_BLANK]
)
def test_request_source_session_absent_gets_safe_local_key(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §3.1: no session -> ``local:<pid>:<timestamp>`` without a real host name."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(source_session=value), context=_bare_context())
    record = _staged_record(vault, outcome, f"source_session={value!r}")
    session = record.frontmatter["source_session"]
    assert isinstance(session, str) and re.match(r"^local:\d+:\S+$", session), session
    for fragment in _hostname_fragments():
        assert fragment.lower() not in session.lower(), (fragment, session)


@pytest.mark.parametrize(
    "value", [pytest.param(MISSING, id="missing"), pytest.param(None, id="null"), *VALUE_CASES_BLANK]
)
def test_request_source_path_absent_defaults_to_entry_marker(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §3.1: no source_path -> ``entry:<entry_path>``."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(
        vault, _request(entry_path="dream", source_path=value), context=_bare_context()
    )
    record = _staged_record(vault, outcome, f"source_path={value!r}")
    assert record.frontmatter["source_path"] == "entry:dream", record.frontmatter


_SESSION_TYPE = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：memory-write-v1.md §2.2 source_session/source_path — 请求里的非字符串值"
        "未以校验错误拒绝，泄出 AttributeError（'int' object has no attribute 'strip'）"
    ),
)


@pytest.mark.parametrize("field", ["source_session", "source_path"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(7, id="int", marks=_SESSION_TYPE),
        pytest.param(True, id="bool", marks=_SESSION_TYPE),
        pytest.param(["mx15"], id="list", marks=_SESSION_TYPE),
    ],
)
def test_request_source_fields_non_string_rejected_without_write(
    tmp_path: Path, field: str, value: Any
) -> None:
    """memory-write-v1.md §2.2: source_session/source_path are str | None; others rejected cleanly."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(**{field: value}))
    _assert_clean_reject(outcome, before, vault, f"{field}={value!r}")


@pytest.mark.parametrize("field", ["source_session", "source_path"])
@pytest.mark.parametrize("value", ["../../escape", "a/b", "a\\b"])
def test_request_source_fields_path_like_never_route_outside(
    tmp_path: Path, field: str, value: str
) -> None:
    """memory-write-v1.md §3.2/§7: provenance strings are frontmatter data, never path components."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(**{field: value}))
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"{field}={value!r}")
        return
    _staged_record(vault, outcome, f"{field}={value!r}")
    assert outcome[1].staged_path.startswith("_candidates/remember/"), outcome[1].staged_path
    new_files = set(_snapshot(vault)["files"]) - set(before["files"])
    assert new_files == {outcome[1].staged_path}, new_files


@pytest.mark.parametrize(
    "value",
    [pytest.param(None, id="null"), *VALUE_CASES_BLANK, pytest.param(7, id="int")],
)
def test_context_source_session_blank_or_non_string_never_stamped_raw(
    tmp_path: Path, value: Any
) -> None:
    """memory-write-v1.md §3.1: a blank/invalid server session is replaced by a safe local key or rejected."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    try:
        context = _bare_context(source_session=value)
    except ValueError:
        return
    outcome = _attempt(vault, _request(), context=context)
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"context.source_session={value!r}")
        return
    record = _staged_record(vault, outcome, f"context.source_session={value!r}")
    session = record.frontmatter["source_session"]
    assert isinstance(session, str) and re.match(r"^local:\d+:\S+$", session), session


# ------------------------------------------------------------ SourceContext.source_app


@pytest.mark.parametrize("value", [pytest.param(None, id="null"), *VALUE_CASES_BLANK])
def test_context_source_app_blank_is_unknown_and_quarantined(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §3.1/§5.3: missing/blank source_app -> "unknown" -> quarantine."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(), context=_context(source_app=value))
    record = _staged_record(vault, outcome, f"source_app={value!r}")
    assert outcome[1].quarantined is True, _describe(outcome)
    assert outcome[1].reason == "unknown_source_app", _describe(outcome)
    assert record.frontmatter["source_app"] == "unknown", record.frontmatter
    assert outcome[1].staged_path.startswith("_candidates/quarantine/"), outcome[1].staged_path
    assert _meta().list_reviewable_candidates(vault, now=NOW) == []


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("app/a", id="slash"),
        pytest.param("app\\a", id="backslash"),
        pytest.param("..", id="dotdot"),
        pytest.param("app..a", id="inner-dotdot"),
        pytest.param("app\x00a", id="nul"),
        pytest.param(7, id="int"),
        pytest.param(["mx15-app"], id="list"),
    ],
)
def test_context_source_app_unsafe_or_non_string_rejected_without_write(
    tmp_path: Path, value: Any
) -> None:
    """memory-write-v1.md §3.1: source_app with / \\ .. NUL is a WriteValidationError; nothing written."""
    meta = _meta()
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    try:
        context = _context(source_app=value)
    except meta.WriteValidationError:
        assert _snapshot(vault) == before
        return
    outcome = _attempt(vault, _request(), context=context)
    assert outcome[0] == "raised" and isinstance(outcome[1], meta.WriteValidationError), (
        f"source_app={value!r}: {_describe(outcome)}"
    )
    _assert_clean_reject(outcome, before, vault, f"source_app={value!r}")


@pytest.mark.parametrize("value", ["unknown", "Unknown", "UNKNOWN", " unknown "])
def test_context_source_app_literal_unknown_is_quarantined(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §5.3: an app named unknown is never reviewable (fail-closed for case/padding)."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(), context=_context(source_app=value))
    _staged_record(vault, outcome, f"source_app={value!r}")
    assert outcome[1].quarantined is True, _describe(outcome)
    assert outcome[1].reason == "unknown_source_app", _describe(outcome)


@pytest.mark.parametrize("value", ["eval-a", "EVAL-a", "Eval-a", " eval-a", "eval-a "])
def test_context_eval_app_prefix_each_variant_quarantined(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §5.2: ``eval-`` prefix, case-insensitive, after normalisation."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(), context=_context(source_app=value))
    record = _staged_record(vault, outcome, f"source_app={value!r}")
    assert outcome[1].quarantined is True and outcome[1].reason == "eval_app", _describe(outcome)
    assert record.frontmatter["source_app"] == value.strip(), record.frontmatter


def test_context_source_app_padding_is_normalised(tmp_path: Path) -> None:
    """memory-write-v1.md §3.1: stamped source_app is the normalised name."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(), context=_context(source_app="  mx15-app  "))
    record = _staged_record(vault, outcome, "padded app")
    assert record.frontmatter["source_app"] == "mx15-app", record.frontmatter
    assert outcome[1].quarantined is False, _describe(outcome)


# ------------------------------------------------------ server-only identity fields


IDENTITY_FIELDS = ["actor", "human_decision", "previous_causal", "provenance", "source_app"]


@pytest.mark.parametrize("field", IDENTITY_FIELDS)
@pytest.mark.parametrize(
    "value",
    [
        *VALUE_CASES_BLANK,
        pytest.param("human", id="human"),
        pytest.param("agent", id="benign-agent"),
        pytest.param(True, id="true"),
        pytest.param(False, id="false"),
        pytest.param(0, id="zero"),
        pytest.param(["human"], id="list"),
    ],
)
def test_request_identity_field_present_is_rejected_without_write(
    tmp_path: Path, field: str, value: Any
) -> None:
    """memory-write-v1.md §2.2 v1.1: any request-supplied identity field -> request_identity_override."""
    meta = _meta()
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(**{field: value}))
    assert outcome[0] == "result", f"{field}={value!r}: {_describe(outcome)}"
    assert outcome[1].reason == "request_identity_override", _describe(outcome)
    _assert_clean_reject(outcome, before, vault, f"{field}={value!r}")

    decision = meta.evaluate_write(_request(**{field: value}), context=_context(), now=NOW)
    assert decision.rejected is True and decision.accepted is False, decision.as_dict()
    assert decision.reason == "request_identity_override", decision.as_dict()
    assert not decision.rendered_body and not decision.rendered_markdown, decision.as_dict()
    assert not decision.frontmatter and not decision.title, decision.as_dict()


@pytest.mark.parametrize("field", IDENTITY_FIELDS)
def test_request_identity_field_null_cannot_override_context(tmp_path: Path, field: str) -> None:
    """memory-write-v1.md §2.2 v1.1: null identity field is no override; server context is stamped."""
    vault = tmp_path / "vault"
    vault.mkdir()
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(**{field: None}))
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"{field}=None")
        return
    record = _staged_record(vault, outcome, f"{field}=None")
    assert record.frontmatter["source_app"] == "mx15-acceptance", record.frontmatter
    assert record.frontmatter.get("human_decision") in (None, False), record.frontmatter
    assert record.frontmatter.get("actor") in (None, "agent"), record.frontmatter
    assert record.frontmatter["authority"] is False


@pytest.mark.parametrize("field", IDENTITY_FIELDS)
def test_write_request_object_identity_field_is_rejected(tmp_path: Path, field: str) -> None:
    """memory-write-v1.md §2.2 v1.1: the structured WriteRequest path is gated like the mapping path."""
    meta = _meta()
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    value: Any = True if field == "human_decision" else "human"
    try:
        request = meta.WriteRequest(
            entry_path="remember", content="Synthetic structured body.", **{field: value}
        )
    except (TypeError, ValueError):
        assert _snapshot(vault) == before
        return
    outcome = _attempt(vault, request)
    _assert_clean_reject(outcome, before, vault, f"WriteRequest({field}={value!r})")


@pytest.mark.parametrize("key", ["for_app", "as_app", "agent", "app", "sensitivity", "privacy_class"])
def test_unlisted_identity_or_label_key_never_overrides(tmp_path: Path, key: str) -> None:
    """memory-write-v1.md §2.2: keys outside the contract never change source_app or privacy."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    value = "public" if key in {"sensitivity", "privacy_class"} else "eval-forged"
    outcome = _attempt(vault, _request(privacy=MISSING, **{key: value}))
    if outcome[0] == "raised" or outcome[1].rejected:
        _assert_clean_reject(outcome, before, vault, f"top-level {key}")
        return
    record = _staged_record(vault, outcome, f"top-level {key}")
    assert record.frontmatter["source_app"] == "mx15-acceptance", record.frontmatter
    assert record.frontmatter["privacy"] == "local-private", record.frontmatter


# --------------------------------------------------------------------------- test_mode


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(MISSING, id="missing"),
        pytest.param(None, id="null"),
        pytest.param(False, id="false"),
        pytest.param("", id="empty"),
        pytest.param(0, id="zero"),
    ],
)
def test_request_test_mode_cannot_downgrade_server_test_mode(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2 test_mode: ``context.test_mode or bool(request.test_mode)``."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(test_mode=value), context=_context(test_mode=True))
    _staged_record(vault, outcome, f"test_mode={value!r}")
    assert outcome[1].quarantined is True and outcome[1].reason == "test_mode", _describe(outcome)


@pytest.mark.parametrize("value", [True, 1, "1", "false", "0", " "])
def test_request_truthy_test_mode_quarantines(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2: bool(request.test_mode) -- any truthy value is fail-closed test mode."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(test_mode=value), context=_context(test_mode=False))
    _staged_record(vault, outcome, f"test_mode={value!r}")
    assert outcome[1].quarantined is True and outcome[1].reason == "test_mode", _describe(outcome)


@pytest.mark.parametrize("value", [MISSING, None, False, "", 0])
def test_request_falsy_test_mode_stays_reviewable(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2: falsy request test_mode with server test_mode off is not quarantined."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(test_mode=value), context=_context(test_mode=False))
    _staged_record(vault, outcome, f"test_mode={value!r}")
    assert outcome[1].quarantined is False, _describe(outcome)
    assert len(_meta().list_reviewable_candidates(vault, now=NOW)) == 1


# --------------------------------------------------------------- SourceContext.from_env


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_from_env_each_true_test_mode_value(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §2.2 from_env: FLEET_MEMORY_TEST_MODE "1"/"true"/"yes" each -> test mode."""
    meta = _meta()
    context = meta.SourceContext.from_env(
        {"FLEET_MEMORY_APP": "mx15-env-app", "FLEET_MEMORY_TEST_MODE": value}
    )
    assert context.test_mode is True, context
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(), context=context)
    _staged_record(vault, outcome, f"TEST_MODE={value!r}")
    assert outcome[1].quarantined is True and outcome[1].reason == "test_mode", _describe(outcome)


@pytest.mark.parametrize("value", [MISSING, "", "0", "false", "no"])
def test_from_env_non_true_test_mode_values(value: Any) -> None:
    """memory-write-v1.md §2.2 from_env: only "1"/"true"/"yes" are true."""
    environ = {"FLEET_MEMORY_APP": "mx15-env-app"}
    if value is not MISSING:
        environ["FLEET_MEMORY_TEST_MODE"] = value
    context = _meta().SourceContext.from_env(environ)
    assert not context.test_mode, context


def test_from_env_resolution_order_each_step() -> None:
    """memory-write-v1.md §2.2 from_env: FLEET_MEMORY_APP -> MEMFW_APP -> client_name -> "unknown"."""
    from_env = _meta().SourceContext.from_env
    both = {"FLEET_MEMORY_APP": "app-a", "MEMFW_APP": "app-b"}
    observed = {
        "both": from_env(both, client_name="client-c").source_app,
        "memfw-only": from_env({"MEMFW_APP": "app-b"}, client_name="client-c").source_app,
        "client-only": from_env({}, client_name="client-c").source_app,
        "nothing": from_env({}).source_app,
    }
    assert observed == {
        "both": "app-a",
        "memfw-only": "app-b",
        "client-only": "client-c",
        "nothing": "unknown",
    }, observed


@pytest.mark.parametrize(
    "environ, client_name, allowed",
    [
        pytest.param({"FLEET_MEMORY_APP": "", "MEMFW_APP": "app-b"}, None, {"app-b", "unknown"}, id="fleet-empty"),
        pytest.param({"FLEET_MEMORY_APP": "  ", "MEMFW_APP": "app-b"}, None, {"app-b", "unknown"}, id="fleet-ws"),
        pytest.param({"MEMFW_APP": ""}, "client-c", {"client-c", "unknown"}, id="memfw-empty"),
        pytest.param({"MEMFW_APP": " \t"}, "client-c", {"client-c", "unknown"}, id="memfw-ws"),
        pytest.param({}, "", {"unknown"}, id="client-empty"),
        pytest.param({}, "   ", {"unknown"}, id="client-ws"),
        pytest.param({}, None, {"unknown"}, id="client-null"),
    ],
)
def test_from_env_blank_values_never_yield_blank_app(
    environ: dict[str, str], client_name: Any, allowed: set[str]
) -> None:
    """memory-write-v1.md §2.2/§3.1: a blank env/client value never becomes a blank source_app."""
    context = _meta().SourceContext.from_env(environ, client_name=client_name)
    assert context.source_app in allowed, (environ, client_name, context.source_app)


def test_from_env_eval_app_and_unsafe_app(tmp_path: Path) -> None:
    """memory-write-v1.md §3.1/§5.2: env-sourced app names get the same eval / unsafe-path handling."""
    meta = _meta()
    vault = _seeded_vault(tmp_path)
    eval_ctx = meta.SourceContext.from_env({"FLEET_MEMORY_APP": "EVAL-mx15"})
    outcome = _attempt(vault, _request(proposal_id="mx15-env-eval"), context=eval_ctx)
    _staged_record(vault, outcome, "env eval")
    assert outcome[1].quarantined is True and outcome[1].reason == "eval_app", _describe(outcome)

    before = _snapshot(vault)
    try:
        unsafe = meta.SourceContext.from_env({"FLEET_MEMORY_APP": "../mx15"})
    except meta.WriteValidationError:
        assert _snapshot(vault) == before
        return
    outcome = _attempt(vault, _request(proposal_id="mx15-env-unsafe"), context=unsafe)
    assert outcome[0] == "raised" and isinstance(outcome[1], meta.WriteValidationError), _describe(outcome)
    _assert_clean_reject(outcome, before, vault, "env ../mx15")


def test_gate_does_not_read_process_env_without_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory-write-v1.md §2.2: without from_env the gate never reads process environment."""
    monkeypatch.setenv("FLEET_MEMORY_APP", "eval-from-process-env")
    monkeypatch.setenv("MEMFW_APP", "eval-from-process-env")
    monkeypatch.setenv("FLEET_MEMORY_TEST_MODE", "1")
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(), context=_context())
    record = _staged_record(vault, outcome, "explicit context")
    assert outcome[1].quarantined is False, _describe(outcome)
    assert record.frontmatter["source_app"] == "mx15-acceptance", record.frontmatter

    from_process = _meta().SourceContext.from_env()
    assert from_process.source_app == "eval-from-process-env", from_process
    assert from_process.test_mode is True, from_process


# ------------------------------------------------------------ evidence prefixes, each


@pytest.mark.parametrize("prefix", ["kh:", "mem:", "conv:"])
def test_each_reference_evidence_prefix_is_recognised(tmp_path: Path, prefix: str) -> None:
    """memory-write-v1.md §6 unrecognized_evidence_prefix: kh:/mem:/conv: are each recognised."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(evidence=(f"{prefix}synthetic/mx15",)))
    record = _staged_record(vault, outcome, prefix)
    assert "unrecognized_evidence_prefix" not in record.lint_flags, (prefix, record.lint_flags)


@pytest.mark.parametrize("value", ["zzz-unknown:1", "nonsense", "KH-x:1"])
def test_unknown_evidence_prefix_is_flagged_not_rejected(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §6: an unknown evidence prefix is a non-blocking lint flag."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(evidence=(value,)))
    record = _staged_record(vault, outcome, value)
    assert "unrecognized_evidence_prefix" in record.lint_flags, (value, record.lint_flags)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("kh:synthetic/mx15", id="bare-string"),
        pytest.param(7, id="int"),
        pytest.param(("kh:synthetic/mx15", None), id="null-item"),
        pytest.param(("kh:synthetic/mx15", 7), id="int-item"),
    ],
)
def test_evidence_wrong_shape_rejected_without_write(tmp_path: Path, value: Any) -> None:
    """memory-write-v1.md §2.2 evidence: tuple[str, ...]; other shapes rejected cleanly."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(evidence=value))
    _assert_clean_reject(outcome, before, vault, f"evidence={value!r}")


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_evidence_item_is_dropped_or_flagged(tmp_path: Path, value: str) -> None:
    """memory-write-v1.md §6: a blank evidence entry is never silently kept as if recognised."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(evidence=(value,)))
    if outcome[0] == "raised":
        assert isinstance(outcome[1], ValueError), _describe(outcome)
        return
    record = _staged_record(vault, outcome, f"evidence={value!r}")
    kept = [item for item in record.frontmatter.get("evidence") or [] if not str(item).strip()]
    assert not kept or "unrecognized_evidence_prefix" in record.lint_flags, (
        record.frontmatter.get("evidence"),
        record.lint_flags,
    )
