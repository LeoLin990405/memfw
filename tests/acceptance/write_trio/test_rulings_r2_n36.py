"""070-N36 black-box acceptance: reserved keys inside ``WriteRequest.extra``.

Contract: <inbox>/contracts/memory-write-v1.md
  §2.2 (line 72) ``extra: Mapping[str, Any] = {}`` -- reserved keys (Leo 2026-11-25,
  070-N36): if ``extra`` contains any of ``privacy``, ``privacy_class``, ``sensitivity``,
  ``sensitivity_class``, ``authority``, ``actor``, ``human_decision``, ``source_*``,
  ``lint_*``, ``quarantine*``, ``status``, ``lifecycle``, ``entry_path``, ``created_at``,
  ``recorded_at`` the write is rejected with ``WriteValidationError`` and nothing is
  written to disk.
  §2.1: ``WriteValidationError`` is a ``ValueError`` subclass.
Ruling background: <inbox>/rulings-070-080-20261125.md (070-N36, option A).

Independence: written by an acceptance author (not the developer) from the contract
text only.  No implementation code under ``src/`` was read; only public names from the
contract are used.  The product is imported inside helpers so a baseline without the
behaviour fails cleanly instead of erroring at collection.  All data is synthetic and
lives under ``tmp_path``; HOME points at tmp and proxy variables are cleared.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
MISSING = object()
LOCK_NAME = ".write-gate.lock"

_ENV_TO_CLEAR = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "FLEET_MEMORY_APP",
    "MEMFW_APP",
    "FLEET_MEMORY_TEST_MODE",
)


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in _ENV_TO_CLEAR:
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------- helpers
# (copied/adapted from test_memory_write_gaps_mx15.py; not imported)


def _meta() -> Any:
    import memfw.meta as meta  # imported lazily: baseline must fail, not error

    return meta


def _context(**changes: Any) -> Any:
    values: dict[str, Any] = {
        "source_app": "n36-acceptance",
        "source_session": "n36-session",
        "source_path": "synthetic:n36",
    }
    values.update(changes)
    return _meta().SourceContext(**values)


def _request(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "entry_path": "remember",
        "title": "Synthetic n36 observation",
        "content": "A reusable synthetic observation for n36 acceptance.",
        "epistemic": "inference",
        "causal": "none",
        "evidence": ("kh:synthetic/n36",),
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
        vault, _request(proposal_id="n36-seed-review"), context=_context(), now=NOW
    )
    isolated = meta.stage_write(
        vault,
        _request(proposal_id="n36-seed-quarantine"),
        context=_context(source_session="n36-seed-q", test_mode=True),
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
    try:
        return f"result {value.as_dict()!r}"
    except Exception:  # noqa: BLE001
        return f"result {value!r}"


def _assert_n36_reject(
    outcome: tuple[str, Any], before: dict[str, Any], vault: Path, label: str
) -> None:
    """§2.2 070-N36: WriteValidationError (a ValueError subclass), vault byte-identical."""
    meta = _meta()
    after = _snapshot(vault)
    disk = (
        "unchanged"
        if after == before
        else (
            f"CHANGED before files={sorted(before['files'])} dirs={before['dirs']} "
            f"after files={sorted(after['files'])} dirs={after['dirs']}"
        )
    )
    kind, value = outcome
    assert kind == "raised" and isinstance(value, meta.WriteValidationError), (
        f"{label}: expected WriteValidationError, got {_describe(outcome)}; disk {disk}"
    )
    assert isinstance(value, ValueError), f"{label}: {_describe(outcome)}"
    assert after == before, f"{label}: vault changed on rejection; disk {disk}; {_describe(outcome)}"


def _assert_staged_ok(vault: Path, outcome: tuple[str, Any], label: str) -> None:
    kind, value = outcome
    files = sorted(p.relative_to(vault).as_posix() for p in vault.rglob("*") if p.is_file())
    assert kind == "result", f"{label}: expected staged result, got {_describe(outcome)}; files={files}"
    assert value.staged is True and value.rejected is False, (
        f"{label}: {_describe(outcome)}; files={files}"
    )
    assert value.quarantined is False, f"{label}: {_describe(outcome)}; files={files}"
    assert value.staged_path is not None, f"{label}: {_describe(outcome)}"
    target = (vault / value.staged_path).resolve()
    assert target.is_file(), f"{label}: staged_path missing on disk: {value.staged_path!r}"
    assert target.is_relative_to((vault / "_candidates").resolve()), (
        f"{label}: staged outside _candidates: {value.staged_path!r}"
    )


EXACT_RESERVED = [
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
]

WILDCARD_RESERVED = [
    "source_app",  # source_*
    "source_x",
    "source_",  # prefix alone; '*' matches empty
    "lint_status",  # lint_*
    "lint_",
    "quarantine",  # quarantine*
    "quarantined",
    "quarantine_reason",
]


# --------------------------------------------------------------------------- negatives: key names


@pytest.mark.parametrize("key", EXACT_RESERVED)
def test_extra_exact_reserved_key_rejected_without_write(tmp_path: Path, key: str) -> None:
    """§2.2 070-N36: exact reserved key in extra -> WriteValidationError, nothing written."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(extra={key: "public"}))
    _assert_n36_reject(outcome, before, vault, f"extra[{key!r}]")


@pytest.mark.parametrize("key", WILDCARD_RESERVED)
def test_extra_wildcard_reserved_key_rejected_without_write(tmp_path: Path, key: str) -> None:
    """§2.2 070-N36: source_* / lint_* / quarantine* in extra -> WriteValidationError, nothing written."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(extra={key: "synthetic"}))
    _assert_n36_reject(outcome, before, vault, f"extra[{key!r}]")


def test_extra_reserved_key_rejected_on_fresh_vault_touches_nothing(tmp_path: Path) -> None:
    """§2.2 070-N36: on an empty vault, a reserved key leaves the directory empty."""
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    before = _snapshot(fresh)
    outcome = _attempt(fresh, _request(extra={"privacy_class": "public"}))
    _assert_n36_reject(outcome, before, fresh, "fresh extra['privacy_class']")
    assert list(fresh.iterdir()) == [], f"fresh vault touched: {list(fresh.rglob('*'))}"


# --------------------------------------------------------------------------- negatives: value boundaries

VALUE_CASES = [
    pytest.param(None, id="none"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="spaces"),
    pytest.param(" \t\n", id="mixed-whitespace"),
    pytest.param(0, id="int"),
    pytest.param(["public"], id="list"),
    pytest.param({"value": "public"}, id="dict"),
    pytest.param("public", id="legal-public"),
    pytest.param("local-private", id="legal-local-private"),
]


@pytest.mark.parametrize("value", VALUE_CASES)
@pytest.mark.parametrize("key", ["privacy", "sensitivity_class", "source_app", "lint_flags", "quarantine"])
def test_extra_reserved_key_rejected_regardless_of_value(
    tmp_path: Path, key: str, value: Any
) -> None:
    """§2.2 070-N36: 'any key name present' -> reject, independent of the value."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(extra={key: value}))
    _assert_n36_reject(outcome, before, vault, f"extra[{key!r}]={value!r}")


# --------------------------------------------------------------------------- negatives: combinations


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"privacy": "public", "authority": True}, id="two-exact"),
        pytest.param(
            {"sensitivity": "low", "source_app": "x", "lint_x": "y", "quarantined": False},
            id="exact-and-wildcards",
        ),
        pytest.param({"topic": "x", "privacy_class": "public"}, id="legal-then-reserved"),
        pytest.param({"status": "approved", "topic": "x", "note": "y"}, id="reserved-then-legal"),
        pytest.param({"topic": "x", "created_at": None}, id="legal-and-reserved-none"),
    ],
)
def test_extra_multiple_or_mixed_reserved_keys_rejected(tmp_path: Path, extra: dict[str, Any]) -> None:
    """§2.2 070-N36: several reserved keys, or reserved mixed with legal keys -> reject, no write."""
    vault = _seeded_vault(tmp_path)
    before = _snapshot(vault)
    outcome = _attempt(vault, _request(extra=extra))
    _assert_n36_reject(outcome, before, vault, f"extra={extra!r}")


# --------------------------------------------------------------------------- controls (positive)


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(MISSING, id="extra-missing"),
        pytest.param({}, id="extra-empty"),
        pytest.param({"topic": "x"}, id="topic"),
        pytest.param({"my_privacy": "x"}, id="my_privacy"),
        pytest.param({"resource_x": "x"}, id="resource_x"),
        pytest.param({"xstatus": "x"}, id="xstatus"),
        pytest.param({"statuses": "x"}, id="statuses"),
        pytest.param({"xsource_app": "x"}, id="xsource_app"),
        pytest.param({"unlint_x": "x"}, id="unlint_x"),
        pytest.param({"prequarantine": "x"}, id="prequarantine"),
        pytest.param({"topic": "x", "note": "y"}, id="two-legal"),
    ],
)
def test_extra_without_reserved_keys_still_stages(tmp_path: Path, extra: Any) -> None:
    """§2.2: extra without any reserved key name is accepted and staged under _candidates/."""
    vault = tmp_path / "vault"
    vault.mkdir()
    outcome = _attempt(vault, _request(extra=extra))
    _assert_staged_ok(vault, outcome, f"extra={'<missing>' if extra is MISSING else extra!r}")


# --------------------------------------------------------------------------- 契约未写清（不写断言）
#
# 〔判断〕1. 大小写/空白规整：契约未说键名是否规整，因此 "Privacy"、"PRIVACY"、
#    " privacy "、"Source_app"、"LINT_x"、"Quarantine" 是否命中保留名单未写清，本文件不断言。
# 〔判断〕2. 无下划线前缀："lint"、"source" 字面上不匹配 `lint_*` / `source_*`（要求下划线），
#    但 `source` 同时是 WriteRequest 顶层字段名，意图上是否应拒存在歧义，本文件不断言。
# 〔判断〕3. 通配语义：本文件按 glob 理解 `source_*` 与 `quarantine*`（`*` 可匹配空串），
#    因此 "source_"、"lint_"、"quarantine" 算命中；契约没有明说 `*` 可否为空。
# 〔判断〕4. extra 是否写进 frontmatter：契约 §2.2/§3 未规定 extra 的落盘位置与格式
#    （裁定单只把「原样进 frontmatter」记作现象），故正例只断言暂存成功，不断言键出现在 frontmatter。
# 〔判断〕5. 非字符串键（如 extra={1: "x"}）或嵌套 dict 里的保留键（extra={"meta": {"privacy": ...}}）
#    是否检查，契约未写，本文件不断言。
# 〔判断〕6. 拒绝的时机：契约只说 WriteValidationError + 不写盘，未说 coerce_write_request /
#    WriteRequest 构造时是否就拒；本文件只经 stage_write 验证。
# 〔判断〕7. 名单外的其他服务端盖章字段（如 `validator_version`、`content_hash`、`type`、`tenant`）
#    不在 N36 名单内，是否另由 §3.1 规则拒绝未写清，本文件不断言。
