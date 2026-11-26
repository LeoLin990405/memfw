"""fix070 group I: obsidian-ide-enforce-v1 boolean switches must be literal ``True``.

Contract references (contracts/obsidian-ide-enforce-v1.md):

* §2.2 ``PreReceiveConfig.leo_approved: bool = False`` / ``force_check: bool = False``
  (force_check is isolated-test only; production must never enable it).
* §3 inventory validation: ``complete is True`` and every entry ``verified is True``.
* §4.1 item 3: ``config.leo_approved is True``.
* §4.2: enforce + failed preconditions + no force_check -> degrade to audit, exit 0.

All data is synthetic and lives under ``tmp_path``.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.meta import ide_prereceive as m

NOW = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
ZERO = "0" * 40
COMMITTER = "synthetic-author"
FALSE_LIKE = ("false", "False", "no", "0", "off", " false ")
NON_TRUE = ("false", "true", "yes", 1, 0, "1", None, [], {"x": 1})


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in list(os.environ):
        if key.startswith("MEMFW_") or key.startswith("GIT_PUSH_OPTION"):
            monkeypatch.delenv(key, raising=False)


def _cfg_file(tmp_path: Path, payload: dict[str, Any]) -> Path:
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _audit_rec(day: datetime) -> dict[str, Any]:
    return {
        "schema": m.AUDIT_LOG_SCHEMA,
        "event_type": "push_audit",
        "timestamp": day.strftime("%Y-%m-%dT12:00:00Z"),
        "date": day.date().isoformat(),
        "configured_mode": "audit",
        "effective_mode": "audit",
        "decision": "allow",
        "clean": True,
        "finding_count": 0,
        "files_checked": 1,
        "committer": COMMITTER,
        "precondition_blocked": False,
        "precondition_reasons": [],
        "refs": [],
        "findings": [],
    }


def _inv_doc() -> dict[str, Any]:
    return {
        "schema": m.COMMITTER_INVENTORY_SCHEMA,
        "generated_at": "2026-11-22T00:00:00Z",
        "repo_name": "synthetic-vault",
        "audit_window_start": "2026-11-16",
        "audit_window_end": "2026-11-22",
        "committers": [
            {
                "committer_id": COMMITTER,
                "role": "ide_user",
                "commit_count": 7,
                "paths_touched": ["files/"],
                "can_mutate_meta": False,
                "verified": True,
            }
        ],
        "unverified_committers": [],
        "total_commits_audited": 7,
        "complete": True,
    }


def _preconditions(
    tmp: Path, *, leo_approved: Any = True, inventory: dict[str, Any] | None = None
) -> m.PreconditionStatus:
    audit = tmp / "audit.jsonl"
    audit.write_text(
        "".join(json.dumps(_audit_rec(NOW - timedelta(days=d))) + "\n" for d in range(6, -1, -1)),
        encoding="utf-8",
    )
    inv = tmp / "inventory.json"
    inv.write_text(json.dumps(inventory if inventory is not None else _inv_doc()), encoding="utf-8")
    cfg = m.PreReceiveConfig(
        mode="enforce",
        audit_log_path=audit,
        committer_inventory_path=inv,
        leo_approved=leo_approved,
    )
    return m.check_enforce_preconditions(cfg, as_of=NOW)


# --- I1 / I2: from_json_file


@pytest.mark.parametrize("key", ["leo_approved", "force_check"])
@pytest.mark.parametrize("value", FALSE_LIKE + ("true", "yes", 1, "1", [1]))
def test_from_json_non_bool_switch_is_not_true(tmp_path: Path, key: str, value: Any) -> None:
    cfg = m.PreReceiveConfig.from_json_file(_cfg_file(tmp_path, {key: value}))
    assert getattr(cfg, key) is False


@pytest.mark.parametrize("key", ["leo_approved", "force_check"])
def test_from_json_literal_true_still_enables(tmp_path: Path, key: str) -> None:
    cfg = m.PreReceiveConfig.from_json_file(_cfg_file(tmp_path, {key: True}))
    assert getattr(cfg, key) is True


@pytest.mark.parametrize("key", ["leo_approved", "force_check"])
@pytest.mark.parametrize("value", [False, None, "__drop__"])
def test_from_json_false_or_missing_stays_off(tmp_path: Path, key: str, value: Any) -> None:
    payload = {} if value == "__drop__" else {key: value}
    cfg = m.PreReceiveConfig.from_json_file(_cfg_file(tmp_path, payload))
    assert getattr(cfg, key) is False


# --- I4: §4.1 item 3


@pytest.mark.parametrize("value", NON_TRUE, ids=repr)
def test_precondition_leo_approved_non_true_blocks(tmp_path: Path, value: Any) -> None:
    status = _preconditions(tmp_path, leo_approved=value)
    assert status.allowed is False
    assert "missing_leo_approval" in status.reasons
    assert status.leo_approved is False


def test_precondition_literal_true_allowed(tmp_path: Path) -> None:
    status = _preconditions(tmp_path, leo_approved=True)
    assert status.allowed is True
    assert status.leo_approved is True
    assert status.reasons == ()


# --- I5 / I6: §3 inventory flags


@pytest.mark.parametrize("value", ("false", "true", 1, "1", "yes"), ids=repr)
def test_inventory_verified_must_be_literal_true(tmp_path: Path, value: Any) -> None:
    doc = _inv_doc()
    doc["committers"][0]["verified"] = value
    status = _preconditions(tmp_path, inventory=doc)
    assert status.allowed is False
    assert status.inventory_valid is False
    report = m.CommitterInventoryReport.from_dict(doc)
    assert report.committers[0].verified is False


@pytest.mark.parametrize("value", ("false", "true", 1, "1", "yes"), ids=repr)
def test_inventory_complete_must_be_literal_true(tmp_path: Path, value: Any) -> None:
    doc = _inv_doc()
    doc["complete"] = value
    status = _preconditions(tmp_path, inventory=doc)
    assert status.allowed is False
    assert status.inventory_valid is False
    assert m.CommitterInventoryReport.from_dict(doc).complete is False


def test_inventory_object_with_non_bool_flags_rejected(tmp_path: Path) -> None:
    """Inventory passed directly as an object (not via JSON) is also checked with ``is True``."""
    entry = m.CommitterInventoryEntry(committer_id=COMMITTER, verified="true")  # type: ignore[arg-type]
    report = m.CommitterInventoryReport(
        generated_at="2026-11-22T00:00:00Z",
        audit_window_start="2026-11-16",
        audit_window_end="2026-11-22",
        committers=(entry,),
        complete=1,  # type: ignore[arg-type]
    )
    audit = tmp_path / "audit.jsonl"
    audit.write_text(
        "".join(json.dumps(_audit_rec(NOW - timedelta(days=d))) + "\n" for d in range(6, -1, -1)),
        encoding="utf-8",
    )
    cfg = m.PreReceiveConfig(mode="enforce", audit_log_path=audit, leo_approved=True)
    status = m.check_enforce_preconditions(cfg, inventory=report, as_of=NOW)
    assert status.allowed is False
    assert "incomplete_committer_inventory" in status.reasons
    assert "unverified_committer_present" in status.reasons


def test_inventory_literal_true_flags_valid(tmp_path: Path) -> None:
    report = m.CommitterInventoryReport.from_dict(_inv_doc())
    assert report.complete is True and report.committers[0].verified is True
    status = _preconditions(tmp_path)
    assert status.allowed is True and status.inventory_valid is True


# --- I3: §4.2 degrade, not lock


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"})
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=60,
    )


def _repo_with_bad_note(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "work"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", COMMITTER)
    _git(repo, "config", "user.email", "synthetic@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "bad.md").write_text("no frontmatter\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bad note")
    new = _git(repo, "rev-parse", "HEAD").stdout.strip()
    bare = tmp_path / "bare.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    return bare, new


@pytest.mark.parametrize("value", FALSE_LIKE + (1, "true"), ids=repr)
def test_enforce_without_history_and_string_force_check_degrades(
    tmp_path: Path, value: Any
) -> None:
    repo, new = _repo_with_bad_note(tmp_path)
    audit = tmp_path / "audit.jsonl"
    cfg_path = _cfg_file(
        tmp_path, {"mode": "enforce", "force_check": value, "audit_log_path": str(audit)}
    )
    cfg = m.PreReceiveConfig.from_json_file(cfg_path)
    stderr = io.StringIO()
    code = m.run_hook_from_streams(
        repo, io.StringIO(f"{ZERO} {new} refs/heads/main\n"), stderr, cfg, environ={}
    )
    assert code == 0
    event = json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])
    assert event["configured_mode"] == "enforce"
    assert event["effective_mode"] == "audit"
    assert event["precondition_blocked"] is True


def test_direct_config_string_force_check_does_not_bypass(tmp_path: Path) -> None:
    repo, new = _repo_with_bad_note(tmp_path)
    cfg = m.PreReceiveConfig(mode="enforce", force_check="false")  # type: ignore[arg-type]
    result = m.evaluate_prereceive(
        repo, [m.RefUpdate(ZERO, new, "refs/heads/main")], cfg, environ={}
    )
    assert result.allowed is True
    assert result.effective_mode == "audit"


def test_literal_true_force_check_still_enforces(tmp_path: Path) -> None:
    repo, new = _repo_with_bad_note(tmp_path)
    cfg = m.PreReceiveConfig.from_json_file(
        _cfg_file(tmp_path, {"mode": "enforce", "force_check": True})
    )
    result = m.evaluate_prereceive(
        repo, [m.RefUpdate(ZERO, new, "refs/heads/main")], cfg, environ={}
    )
    assert result.effective_mode == "enforce"
    assert result.allowed is False


# --- §4.1 item 1: audit record flags


def _window_status(tmp: Path, **over: Any) -> m.PreconditionStatus:
    """7 synthetic audit days where every record carries ``over``; inventory and approval valid."""
    audit = tmp / "audit.jsonl"
    audit.write_text(
        "".join(
            json.dumps({**_audit_rec(NOW - timedelta(days=d)), **over}) + "\n"
            for d in range(6, -1, -1)
        ),
        encoding="utf-8",
    )
    inv = tmp / "inventory.json"
    inv.write_text(json.dumps(_inv_doc()), encoding="utf-8")
    cfg = m.PreReceiveConfig(
        mode="enforce", audit_log_path=audit, committer_inventory_path=inv, leo_approved=True
    )
    return m.check_enforce_preconditions(cfg, as_of=NOW)


def _assert_not_clean(status: m.PreconditionStatus) -> None:
    assert status.allowed is False
    assert status.clean_audit_days == 0
    assert "insufficient_clean_audit_days" in status.reasons


@pytest.mark.parametrize("value", ("false", "true", 1, "yes", "1", [True]), ids=repr)
def test_audit_clean_must_be_literal_true(tmp_path: Path, value: Any) -> None:
    _assert_not_clean(_window_status(tmp_path, clean=value))


@pytest.mark.parametrize("value", ("false", 1, "0", "no", [False], "", 0, None), ids=repr)
def test_audit_precondition_blocked_non_bool_is_dirty(tmp_path: Path, value: Any) -> None:
    _assert_not_clean(_window_status(tmp_path, precondition_blocked=value))


@pytest.mark.parametrize("value", ("0", False, 0.0, -1, None), ids=repr)
def test_audit_finding_count_must_be_int_zero(tmp_path: Path, value: Any) -> None:
    _assert_not_clean(_window_status(tmp_path, finding_count=value))


def test_audit_literal_flags_still_clean(tmp_path: Path) -> None:
    status = _window_status(tmp_path, clean=True, finding_count=0, precondition_blocked=False)
    assert status.allowed is True
    assert status.clean_audit_days == 7
    assert status.reasons == ()


def test_audit_missing_optional_flags_keep_existing_defaults(tmp_path: Path) -> None:
    """Missing keys are not specified by the contract; keep pre-fix defaults (clean)."""
    audit = tmp_path / "audit.jsonl"
    recs = []
    for d in range(6, -1, -1):
        rec = _audit_rec(NOW - timedelta(days=d))
        for key in ("clean", "precondition_blocked", "finding_count"):
            rec.pop(key)
        recs.append(rec)
    audit.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    inv = tmp_path / "inventory.json"
    inv.write_text(json.dumps(_inv_doc()), encoding="utf-8")
    cfg = m.PreReceiveConfig(
        mode="enforce", audit_log_path=audit, committer_inventory_path=inv, leo_approved=True
    )
    status = m.check_enforce_preconditions(cfg, as_of=NOW)
    assert status.allowed is True and status.clean_audit_days == 7


def test_audit_enforced_rejection_with_string_clean_does_not_dirty(tmp_path: Path) -> None:
    """§4.1: an enforced rejection never pollutes the window, whatever its flags."""
    audit = tmp_path / "audit.jsonl"
    recs = [_audit_rec(NOW - timedelta(days=d)) for d in range(6, -1, -1)]
    recs.append(
        {
            **_audit_rec(NOW),
            "effective_mode": "enforce",
            "decision": "reject",
            "clean": "false",
            "finding_count": 1,
        }
    )
    audit.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    inv = tmp_path / "inventory.json"
    inv.write_text(json.dumps(_inv_doc()), encoding="utf-8")
    cfg = m.PreReceiveConfig(
        mode="enforce", audit_log_path=audit, committer_inventory_path=inv, leo_approved=True
    )
    assert m.check_enforce_preconditions(cfg, as_of=NOW).allowed is True
