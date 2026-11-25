"""MX15 gap tests for contracts/obsidian-ide-enforce-v1.md (incl. v1.1 supplement).

Independent black-box acceptance that only fills gaps left by
``test_obsidian_ide_enforce_independent_kimi_20261122.py``:

* default-off behaviour when nothing (or something malformed) is configured;
* boolean switches (``leo_approved`` / ``force_check``) given as non-bool JSON;
* identity fields (audit-log ``committer``, inventory ``committer_id`` / ``role``
  / ``verified`` / ``complete``) under missing / null / "" / whitespace /
  non-string values;
* who may approve ("sign") a protected mutation: missing, forged, self-asserted
  and mis-scoped approvals, cryptographic signatures that are *not* approvals;
* a black-box replay of Kimi's ``test_contract_10`` scenario.

All repositories, keys, logs and configuration are synthetic and live under
``tmp_path``.  The module under test is imported inside a helper so that a ref
without it fails cleanly instead of raising a collection error.
"""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

NOW = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
ZERO = "0" * 40
COMMITTER = "ide-author-a"
META_RULE = (
    "---\n"
    "schema: memfw-meta-rule/1\n"
    "id: m-mx15-001\n"
    "scope: base\n"
    "section: testing\n"
    "effect: narrow\n"
    'rule: "Narrow the synthetic scope."\n'
    "rationale: Synthetic gap acceptance.\n"
    "evidence:\n  - test:synthetic#1\n"
    "epistemic: inference\n"
    "causal: hypothesis\n"
    "privacy: shared\n"
    "priority: 1\n"
    "---\nSynthetic body.\n"
)
BAD_NOTE = "no frontmatter at all\n"


def _m() -> Any:
    from memfw.meta import ide_prereceive

    return ide_prereceive


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "synthetic-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.delenv("MEMFW_PRERECEIVE_CONFIG", raising=False)
    for key in list(os.environ):
        if key.startswith("GIT_PUSH_OPTION"):
            monkeypatch.delenv(key, raising=False)

    def network_forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("IDE pre-receive gap acceptance attempted network access")

    monkeypatch.setattr(socket, "create_connection", network_forbidden)


# --------------------------------------------------------------------------- helpers


def git(cwd: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("MEMFW_PRERECEIVE_CONFIG", None)
    env.update(
        {
            "HOME": os.environ["HOME"],
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
    )
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, timeout=60, check=False
    )


def ok(proc: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    assert proc.returncode == 0, f"git failed rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return proc


def repos(tmp: Path) -> tuple[Path, Path]:
    bare = tmp / "synthetic-bare.git"
    work = tmp / "synthetic-work"
    bare.mkdir()
    ok(git(bare, "init", "--bare"))
    ok(git(bare, "symbolic-ref", "HEAD", "refs/heads/main"))
    ok(git(bare, "config", "receive.advertisePushOptions", "true"))
    ok(git(tmp, "clone", str(bare), str(work)))
    ok(git(work, "checkout", "-b", "main"))
    ok(git(work, "config", "user.name", COMMITTER))
    ok(git(work, "config", "user.email", "author-a@example.invalid"))
    ok(git(work, "config", "commit.gpgsign", "false"))
    return bare, work


def write_cfg(tmp: Path, **payload: Any) -> Path:
    payload.setdefault("audit_log_path", str(tmp / "audit.jsonl"))
    path = tmp / "pre-receive-config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def hook_with_config(bare: Path, cfg: Path) -> None:
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(_m().render_hook_script(sys.executable, cfg), encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)


def hook_with_args(bare: Path, *args: str) -> None:
    hook = bare / "hooks" / "pre-receive"
    quoted = " ".join(f"'{a}'" for a in args)
    hook.write_text(f"#!/bin/sh\nexec '{sys.executable}' -m memfw.meta.ide_prereceive {quoted}\n", encoding="utf-8")
    hook.chmod(0o755)


def commit(work: Path, message: str, *extra: str) -> str:
    ok(git(work, "add", "-A"))
    ok(git(work, *extra, "commit", "-m", message))
    return ok(git(work, "rev-parse", "HEAD")).stdout.strip()


def head(bare: Path, ref: str = "refs/heads/main") -> str | None:
    proc = git(bare, "rev-parse", "--verify", "-q", ref)
    return proc.stdout.strip() if proc.returncode == 0 else None


def last_event(tmp: Path) -> dict[str, Any]:
    lines = (tmp / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])


def dump(tag: str, proc: subprocess.CompletedProcess[str]) -> None:
    print(f"\n--- {tag}: rc={proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


def add_meta(work: Path, name: str = "rule.md", text: str = META_RULE) -> None:
    (work / "meta").mkdir(exist_ok=True)
    (work / "meta" / name).write_text(text, encoding="utf-8")


def audit_rec(day: datetime, **over: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "schema": "memfw-ide-prereceive-audit/1",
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
    rec.update(over)
    return rec


def inv_doc(**entry_over: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "committer_id": COMMITTER,
        "role": "ide_user",
        "commit_count": 7,
        "paths_touched": ["files/"],
        "can_mutate_meta": False,
        "verified": True,
    }
    entry.update(entry_over)
    return {
        "schema": "memfw-ide-committer-inventory/1",
        "generated_at": "2026-11-22T00:00:00Z",
        "repo_name": "synthetic-vault",
        "audit_window_start": "2026-11-16",
        "audit_window_end": "2026-11-22",
        "committers": [entry],
        "unverified_committers": [],
        "total_commits_audited": 7,
        "complete": True,
    }


_DROP = object()


def preconditions(
    tmp: Path,
    *,
    inventory: dict[str, Any] | None = None,
    extra_record: dict[str, Any] | None = None,
    leo_approved: Any = True,
) -> Any:
    m = _m()
    records = [audit_rec(NOW - timedelta(days=offset)) for offset in range(6, -1, -1)]
    if extra_record is not None:
        records.append(extra_record)
    audit = tmp / "audit-window.jsonl"
    audit.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    inv_path = tmp / "inventory.json"
    inv_path.write_text(json.dumps(inventory if inventory is not None else inv_doc()), encoding="utf-8")
    cfg = m.PreReceiveConfig(
        mode="enforce", audit_log_path=audit, committer_inventory_path=inv_path, leo_approved=leo_approved
    )
    status = m.check_enforce_preconditions(cfg, as_of=NOW)
    print("precondition status:", status)
    return status


def drop_key(doc: dict[str, Any], key: str) -> dict[str, Any]:
    doc = dict(doc)
    doc.pop(key, None)
    return doc


# --------------------------------------------------------------------------- default off


@pytest.mark.parametrize("env_value", [None, ""], ids=["env-unset", "env-empty"])
def test_default_off_hook_without_config_allows_violating_push(tmp_path: Path, env_value: str | None) -> None:
    """obsidian-ide-enforce-v1.md §1 默认关闭 + §4.2 audit 恒放行 + §7 MEMFW_PRERECEIVE_CONFIG。

    No --config and MEMFW_PRERECEIVE_CONFIG unset/empty: the hook must run in
    audit mode and accept a push that would violate every rule.
    """
    bare, work = repos(tmp_path)
    # git itself refuses to delete the bare repo's current branch by default;
    # lift that so only the hook decides about the deletion below.
    ok(git(bare, "config", "receive.denyDeleteCurrent", "ignore"))
    hook_with_args(bare)
    (work / "bad.md").write_text(BAD_NOTE, encoding="utf-8")
    add_meta(work, "x.md", BAD_NOTE)
    local = commit(work, "violations with no configuration")
    extra = {} if env_value is None else {"MEMFW_PRERECEIVE_CONFIG": env_value}
    pushed = git(work, "push", "-u", "origin", "main", env_extra=extra)
    dump("default-off push", pushed)
    assert pushed.returncode == 0
    assert head(bare) == local
    # Ref deletion of a protected ref is also only audited when nothing is configured.
    deleted = git(work, "push", "origin", ":main", env_extra=extra)
    dump("default-off delete main", deleted)
    assert deleted.returncode == 0 and head(bare) is None


def test_default_off_json_config_without_switch_keys(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §2.1 DEFAULT_MODE / §2.4 PreReceiveConfig.from_json_file 默认值。"""
    m = _m()
    for payload in ({}, {"audit_log_path": str(tmp_path / "a.jsonl")}):
        path = tmp_path / "cfg.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        cfg = m.PreReceiveConfig.from_json_file(path)
        print(payload, "->", cfg.mode, cfg.leo_approved, cfg.force_check)
        assert cfg.mode == "audit"
        assert cfg.leo_approved is False
        assert cfg.force_check is False
        assert cfg.require_approval_for_protected is True


@pytest.mark.parametrize("value", [None, "", "   ", 1, True, "ENFORCE", " enforce ", "bogus"])
def test_invalid_mode_value_never_becomes_enforce(tmp_path: Path, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §2.1 ALLOWED_MODES、§2.4 mode: Literal[audit, enforce]。

    A malformed ``mode`` must never silently become ``enforce``: either the
    config is refused (ValueError/TypeError) or it falls back to ``audit``.
    """
    m = _m()
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps({"mode": value}), encoding="utf-8")
    try:
        cfg = m.PreReceiveConfig.from_json_file(path)
    except (ValueError, TypeError) as exc:
        print("refused:", exc)
    else:
        print("loaded mode:", cfg.mode)
        assert cfg.mode == "audit"
    try:
        direct = m.PreReceiveConfig(mode=value)
    except (ValueError, TypeError) as exc:
        print("ctor refused:", exc)
    else:
        assert direct.mode == "audit"


@pytest.mark.parametrize("value", [None, False, 0, "", _DROP], ids=["null", "false", "zero", "empty", "missing"])
def test_switch_falsy_json_values_stay_off(tmp_path: Path, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §2.4 leo_approved=False / force_check=False 默认关闭。"""
    m = _m()
    for key in ("leo_approved", "force_check"):
        payload: dict[str, Any] = {"mode": "enforce"}
        if value is not _DROP:
            payload[key] = value
        path = tmp_path / f"cfg-{key}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        cfg = m.PreReceiveConfig.from_json_file(path)
        print(key, repr(value), "->", repr(getattr(cfg, key)))
        assert getattr(cfg, key) is not True


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="缺陷：obsidian-ide-enforce-v1.md §2.4/§4.1.3 leo_approved 是 bool 且须 `is True`；"
    "from_json_file 把 JSON 字符串 \"false\"/\"no\"/\"0\"/\"off\" 读成 True（等于自动获得 Leo 批准）",
)
def test_leo_approved_false_like_strings_do_not_approve(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §2.4 leo_approved: bool、§4.1 第 3 项 `config.leo_approved is True`。"""
    m = _m()
    wrong = {}
    for value in ("false", "False", "no", "0", "off", " false "):
        path = tmp_path / "cfg.json"
        path.write_text(json.dumps({"leo_approved": value}), encoding="utf-8")
        try:
            loaded = m.PreReceiveConfig.from_json_file(path).leo_approved
        except (ValueError, TypeError):
            continue
        if loaded is True:
            wrong[value] = loaded
    print("false-like strings read as approved:", wrong)
    assert wrong == {}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="缺陷：obsidian-ide-enforce-v1.md §2.4 force_check 仅限隔离测试、默认 False；"
    "from_json_file 把 \"false\"/\"no\"/\"0\"/\"off\" 读成 True，绕过 §4.1 前提门禁",
)
def test_force_check_false_like_strings_do_not_enable_bypass(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §2.4 force_check（生产禁止）、§4.2 前提未过须降级。"""
    m = _m()
    wrong = {}
    for value in ("false", "False", "no", "0", "off", " false "):
        path = tmp_path / "cfg.json"
        path.write_text(json.dumps({"force_check": value}), encoding="utf-8")
        try:
            loaded = m.PreReceiveConfig.from_json_file(path).force_check
        except (ValueError, TypeError):
            continue
        if loaded is True:
            wrong[value] = loaded
    print("false-like strings read as force_check=True:", wrong)
    assert wrong == {}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="缺陷：obsidian-ide-enforce-v1.md §4.2 前提未通过须降级 audit 且 exit 0；"
    "配置 force_check=\"false\"（字符串）时被当成 True，真实推送被拒",
)
def test_force_check_string_false_does_not_lock_real_push(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §4.2「不意外锁死推送」端到端：mode=enforce、无审计历史、force_check="false"。"""
    bare, work = repos(tmp_path)
    hook_with_config(bare, write_cfg(tmp_path, mode="enforce", force_check="false"))
    (work / "bad.md").write_text(BAD_NOTE, encoding="utf-8")
    local = commit(work, "premature enforce with a string false")
    pushed = git(work, "push", "-u", "origin", "main")
    dump("force_check='false' push", pushed)
    print("audit:", last_event(tmp_path))
    assert pushed.returncode == 0
    assert head(bare) == local
    assert last_event(tmp_path)["effective_mode"] == "audit"


def test_cli_leo_flag_alone_or_without_history_does_not_enforce(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §7 CLI --leo-approved / --mode、§4.2 前提未过降级、§8 Checkpoint 2。"""
    bare, work = repos(tmp_path)
    audit = tmp_path / "cli-audit.jsonl"
    hook_with_args(bare, "--leo-approved", "--audit-log", str(audit))
    (work / "bad1.md").write_text(BAD_NOTE, encoding="utf-8")
    first = commit(work, "leo flag without enforce")
    pushed = git(work, "push", "-u", "origin", "main")
    dump("--leo-approved only", pushed)
    assert pushed.returncode == 0 and head(bare) == first

    hook_with_args(bare, "--mode", "enforce", "--leo-approved", "--audit-log", str(audit))
    (work / "bad2.md").write_text(BAD_NOTE, encoding="utf-8")
    second = commit(work, "enforce + leo flag but no clean window or inventory")
    pushed = git(work, "push", "origin", "main")
    dump("--mode enforce --leo-approved, no history", pushed)
    assert pushed.returncode == 0 and head(bare) == second
    event = json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])
    print("audit:", event)
    assert event["configured_mode"] == "enforce" and event["effective_mode"] == "audit"
    assert event["precondition_blocked"] is True and event["precondition_reasons"]


# --------------------------------------------------------------------------- preconditions / identity


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="缺陷：obsidian-ide-enforce-v1.md §4.1 第 3 项要求 `config.leo_approved is True`；"
    "leo_approved=\"false\"/\"yes\"/1 时 check_enforce_preconditions 仍 allowed=True",
)
def test_precondition_leo_approved_must_be_literal_true(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §4.1 第 3 项 Leo 显式批准。"""
    wrong = {}
    for value in ("false", "yes", 1):
        sub = tmp_path / f"v{len(wrong)}-{value!s}"
        sub.mkdir()
        try:
            status = preconditions(sub, leo_approved=value)
        except (ValueError, TypeError):
            continue
        if status.allowed:
            wrong[repr(value)] = status.allowed
    print("non-True leo_approved accepted:", wrong)
    assert wrong == {}


def test_precondition_baseline_is_allowed(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §4.1 三项齐备时 allowed=True（本文件其余前提测试的对照组）。"""
    status = preconditions(tmp_path)
    assert status.allowed is True and status.inventory_valid is True


@pytest.mark.parametrize("value", [None, "", _DROP], ids=["null", "empty", "missing"])
def test_audit_log_empty_committer_is_not_uninventoried(tmp_path: Path, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §3 校验规则末条：只有「非空 committer」须在盘点中。"""
    rec = audit_rec(NOW)
    rec = drop_key(rec, "committer") if value is _DROP else {**rec, "committer": value}
    status = preconditions(tmp_path, extra_record=rec)
    assert status.allowed is True
    assert "uninventoried_committer" not in status.reasons


@pytest.mark.parametrize("value", ["IDE-AUTHOR-A", "ide-author-b"])
def test_audit_log_unknown_committer_is_uninventoried(tmp_path: Path, value: str) -> None:
    """obsidian-ide-enforce-v1.md §3：日志中的非空 committer 不在 committers 中 → uninventoried_committer（大小写变体不算同一人）。"""
    status = preconditions(tmp_path, extra_record=audit_rec(NOW, committer=value))
    assert status.allowed is False
    assert "uninventoried_committer" in status.reasons


@pytest.mark.parametrize("value", ["   ", 123, " ide-author-a "], ids=["blank", "int", "padded"])
def test_audit_log_odd_committer_values_do_not_crash(tmp_path: Path, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §3（规范缺口：纯空白 / 非字符串 / 带空白的 committer 未定义）。

    Only asserts the gate returns a status instead of crashing; the observed
    allowed/reasons are printed and reported as a spec gap.
    """
    status = preconditions(tmp_path, extra_record=audit_rec(NOW, committer=value))
    assert isinstance(status.allowed, bool)


@pytest.mark.parametrize("value", [None, "", "   ", 123, _DROP], ids=["null", "empty", "blank", "int", "missing"])
def test_inventory_committer_id_invalid_values_rejected(tmp_path: Path, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §3 CommitterInventoryEntry.committer_id；§4.1 第 2 项盘点完备。"""
    doc = inv_doc()
    entry = dict(doc["committers"][0])
    if value is _DROP:
        entry.pop("committer_id")
    else:
        entry["committer_id"] = value
    doc["committers"] = [entry]
    try:
        status = preconditions(tmp_path, inventory=doc)
    except (ValueError, TypeError, KeyError) as exc:
        print("refused:", exc)
        return
    assert status.allowed is False
    assert status.inventory_valid is False


@pytest.mark.parametrize("value", [None, "", "   ", "root", 5], ids=["null", "empty", "blank", "unknown", "int"])
def test_inventory_role_outside_enum_rejected(tmp_path: Path, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §3 role 枚举 ide_user|service_apply|automation|admin。"""
    doc = inv_doc()
    entry = dict(doc["committers"][0])
    if value is _DROP:
        entry.pop("role")
    else:
        entry["role"] = value
    doc["committers"] = [entry]
    try:
        status = preconditions(tmp_path, inventory=doc)
    except (ValueError, TypeError, KeyError) as exc:
        print("refused:", exc)
        return
    assert status.allowed is False and status.inventory_valid is False


def test_inventory_role_key_missing_is_spec_gap(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §3（规范缺口：role 键缺失时是否判 invalid 未写明，校验规则清单不含 role）。

    Observed on 56422e7e: missing ``role`` is accepted while null/""/unknown are
    refused.  Only asserts a status comes back; the value is printed.
    """
    doc = inv_doc()
    doc["committers"] = [drop_key(doc["committers"][0], "role")]
    status = preconditions(tmp_path, inventory=doc)
    assert isinstance(status.allowed, bool)


@pytest.mark.parametrize("field", ["verified", "complete"])
@pytest.mark.parametrize("value", [None, False, "", 0, _DROP], ids=["null", "false", "empty", "zero", "missing"])
def test_inventory_flags_falsy_values_rejected(tmp_path: Path, field: str, value: Any) -> None:
    """obsidian-ide-enforce-v1.md §3：`complete is True`、每个 entry `verified is True`。"""
    doc = inv_doc()
    target: dict[str, Any] = dict(doc["committers"][0]) if field == "verified" else doc
    if value is _DROP:
        target.pop(field)
    else:
        target[field] = value
    if field == "verified":
        doc["committers"] = [target]
    try:
        status = preconditions(tmp_path, inventory=doc)
    except (ValueError, TypeError, KeyError) as exc:
        print("refused:", exc)
        return
    assert status.allowed is False


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="缺陷：obsidian-ide-enforce-v1.md §3 要求 `complete is True` / `verified is True`；"
    "字符串 \"false\" 与 \"true\"、整数 1 都被当成 True 放行",
)
@pytest.mark.parametrize("field", ["verified", "complete"])
def test_inventory_flags_must_be_literal_true(tmp_path: Path, field: str) -> None:
    """obsidian-ide-enforce-v1.md §3 校验规则（`is True` 字面要求）。"""
    wrong = {}
    for value in ("false", "true", 1):
        doc = inv_doc()
        if field == "verified":
            doc["committers"] = [{**doc["committers"][0], "verified": value}]
        else:
            doc["complete"] = value
        sub = tmp_path / f"{field}-{value!s}"
        sub.mkdir()
        try:
            status = preconditions(sub, inventory=doc)
        except (ValueError, TypeError):
            continue
        if status.allowed:
            wrong[repr(value)] = True
    print(field, "non-True values accepted:", wrong)
    assert wrong == {}


@pytest.mark.parametrize("value", [[""], ["   "], [COMMITTER]], ids=["empty", "blank", "known"])
def test_inventory_any_unverified_committer_entry_rejected(tmp_path: Path, value: list[str]) -> None:
    """obsidian-ide-enforce-v1.md §3：`len(unverified_committers) == 0`（含空串 / 空白项）。"""
    doc = inv_doc()
    doc["unverified_committers"] = value
    status = preconditions(tmp_path, inventory=doc)
    assert status.allowed is False


# --------------------------------------------------------------------------- who may approve ("sign")


def test_kimi10_replay_unscoped_decision_ref_rejected_only_in_enforce(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §5.4 + v1.1 安全补充第 4 条（enforce 下决定号须有范围绑定）。

    Black-box replay of Kimi ``test_contract_10``: an ``approved_decision_refs``
    entry without a manifest scope is honoured in audit mode, but refused in
    effective enforce mode; the same trailer with a scoped manifest decision is
    accepted.  stderr/stdout are printed as evidence.
    """
    enforce_dir, audit_dir, scoped_dir = (tmp_path / n for n in ("enforce", "audit", "scoped"))
    for d in (enforce_dir, audit_dir, scoped_dir):
        d.mkdir()
    message = "approved synthetic meta\n\nDecision-Ref: decision:synthetic-approved"

    bare, work = repos(enforce_dir)
    hook_with_config(
        bare,
        write_cfg(enforce_dir, mode="enforce", force_check=True, approved_decision_refs=["decision:synthetic-approved"]),
    )
    add_meta(work, "approved.md")
    commit(work, message)
    enforce_push = git(work, "push", "-u", "origin", "main")
    dump("enforce + unscoped approved_decision_refs", enforce_push)
    print("audit:", last_event(enforce_dir))
    assert enforce_push.returncode != 0
    assert "unapproved_protected_mutation" in enforce_push.stderr
    assert head(bare) is None

    bare, work = repos(audit_dir)
    hook_with_config(bare, write_cfg(audit_dir, mode="audit", approved_decision_refs=["decision:synthetic-approved"]))
    add_meta(work, "approved.md")
    commit(work, message)
    audit_push = git(work, "push", "-u", "origin", "main")
    dump("audit + unscoped approved_decision_refs", audit_push)
    event = last_event(audit_dir)
    print("audit:", event)
    assert audit_push.returncode == 0
    assert event["finding_count"] == 0 and event["clean"] is True

    manifest = scoped_dir / "approval-manifest.json"
    manifest.write_text(
        json.dumps(
            {"decisions": {"decision:synthetic-approved": {"paths": ["meta/approved.md"], "refname": "refs/heads/main"}}}
        ),
        encoding="utf-8",
    )
    bare, work = repos(scoped_dir)
    hook_with_config(
        bare, write_cfg(scoped_dir, mode="enforce", force_check=True, approval_manifest_path=str(manifest))
    )
    add_meta(work, "approved.md")
    local = commit(work, message)
    scoped_push = git(work, "push", "-u", "origin", "main")
    dump("enforce + manifest-scoped decision", scoped_push)
    assert scoped_push.returncode == 0 and head(bare) == local


def _manifest_push(tmp: Path, decision: dict[str, Any], *, via: str, ref: str = "decision:mx15") -> tuple[subprocess.CompletedProcess[str], Path, str]:
    manifest = tmp / "approval-manifest.json"
    bare, work = repos(tmp)
    hook_with_config(bare, write_cfg(tmp, mode="enforce", force_check=True, approval_manifest_path=str(manifest)))
    add_meta(work, "approved.md")
    msg = "protected change" + (f"\n\nDecision-Ref: {ref}" if via == "trailer" else "")
    sha = commit(work, msg)
    resolved = json.loads(json.dumps(decision).replace("<SHA>", sha))
    manifest.write_text(json.dumps({"decisions": {ref: resolved}}), encoding="utf-8")
    args = ["push", *(["-o", f"decision_ref={ref}"] if via == "option" else []), "-u", "origin", "main"]
    return git(work, *args), bare, sha


@pytest.mark.parametrize("via", ["trailer", "option"])
@pytest.mark.parametrize(
    "decision",
    [{"paths": ["meta/approved.md"]}, {"refname": "refs/heads/main"}, {"commits": ["<SHA>"]}],
    ids=["paths", "refname", "commits"],
)
def test_scoped_manifest_decision_approves_in_enforce(tmp_path: Path, decision: dict[str, Any], via: str) -> None:
    """obsidian-ide-enforce-v1.md §5.4 decision_ref 经 approval_manifest_path 验证 + v1.1 第 4 条任一非空范围绑定。"""
    pushed, bare, sha = _manifest_push(tmp_path, decision, via=via)
    dump(f"scoped {decision} via {via}", pushed)
    assert pushed.returncode == 0 and head(bare) == sha


@pytest.mark.parametrize(
    "decision",
    [
        {"paths": ["meta/other.md"]},
        {"refname": "refs/heads/dev"},
        {"commits": ["b" * 40]},
        {"paths": ["meta/approved.md"], "refname": "refs/heads/dev"},
    ],
    ids=["other-path", "other-ref", "other-commit", "path-ok-ref-wrong"],
)
def test_mis_scoped_manifest_decision_rejected(tmp_path: Path, decision: dict[str, Any]) -> None:
    """obsidian-ide-enforce-v1.md §5.4「若 manifest 指定 paths/refname 则同时校验覆盖范围」：错签范围被拒。"""
    pushed, bare, _ = _manifest_push(tmp_path, decision, via="trailer")
    dump(f"mis-scoped {decision}", pushed)
    assert pushed.returncode != 0
    assert "unapproved_protected_mutation" in pushed.stderr
    assert head(bare) is None


@pytest.mark.parametrize(
    "decision",
    [
        {},
        {"paths": []},
        {"paths": None},
        {"paths": [""]},
        {"paths": ["   "]},
        {"refname": ""},
        {"refname": "   "},
        {"refname": None},
        {"refname": 123},
        {"commits": []},
        {"commits": [""]},
    ],
    ids=[
        "no-scope", "paths-empty-list", "paths-null", "paths-empty-str", "paths-blank",
        "refname-empty", "refname-blank", "refname-null", "refname-int", "commits-empty-list", "commits-empty-str",
    ],
)
def test_manifest_decision_with_empty_scope_rejected_in_enforce(tmp_path: Path, decision: dict[str, Any]) -> None:
    """obsidian-ide-enforce-v1.md v1.1 第 4 条：enforce 下 decision_ref 须有「非空」范围绑定（paths/refname/commits 至少一项）。"""
    pushed, bare, _ = _manifest_push(tmp_path, decision, via="trailer")
    dump(f"empty scope {decision}", pushed)
    assert pushed.returncode != 0
    assert head(bare) is None


@pytest.mark.parametrize(
    "trailers",
    [
        "Approved-By: leo",
        "Signed-off-by: Leo <leo@example.invalid>",
        "Reviewed-by: Leo <leo@example.invalid>",
        "Candidate-Apply-Ref: candidate:not-on-server",
        "Decision-Ref: decision:mx15-forged",
        "Decision-Ref: decision:mx1",
        "Decision-Ref: decision:mx15-ok-suffix",
    ],
    ids=["approved-by", "signed-off-by", "reviewed-by", "cand-apply-unknown", "decision-unknown", "decision-prefix", "decision-suffix"],
)
def test_forged_or_self_asserted_trailers_do_not_approve(tmp_path: Path, trailers: str) -> None:
    """obsidian-ide-enforce-v1.md §5.4「未经服务端验证的自填 trailer 一律不予放行」；设计稿 v2 威胁模型：签名/trailer 只是来源标记。"""
    manifest = tmp_path / "approval-manifest.json"
    manifest.write_text(json.dumps({"decisions": {"decision:mx15-ok": {"paths": ["meta/"]}}}), encoding="utf-8")
    bare, work = repos(tmp_path)
    hook_with_config(bare, write_cfg(tmp_path, mode="enforce", force_check=True, approval_manifest_path=str(manifest)))
    add_meta(work)
    commit(work, f"self asserted\n\n{trailers}")
    pushed = git(work, "push", "-u", "origin", "main")
    dump(trailers, pushed)
    assert pushed.returncode != 0
    assert "unapproved_protected_mutation" in pushed.stderr
    assert head(bare) is None


@pytest.mark.parametrize(
    "option",
    ["decision_ref=", "decision_ref=   ", "decision_ref", "decision_ref=decision:other"],
    ids=["empty", "blank", "no-equals", "unknown"],
)
def test_empty_or_unknown_push_option_decision_ref_does_not_approve(tmp_path: Path, option: str) -> None:
    """obsidian-ide-enforce-v1.md §5.4 `git push -o decision_ref=<ref>`：空 / 空白 / 无值 / 未登记的 ref 不放行。

    Audit mode with ``approved_decision_refs`` containing "" and "   " so that an
    empty ref can only be refused by the checker itself, not by the scope rule.
    """
    bare, work = repos(tmp_path)
    hook_with_config(bare, write_cfg(tmp_path, mode="audit", approved_decision_refs=["decision:ok", "", "   "]))
    add_meta(work)
    commit(work, "protected change with empty push option")
    pushed = git(work, "push", "-o", option, "-u", "origin", "main")
    dump(option, pushed)
    event = last_event(tmp_path)
    print("audit:", event)
    assert pushed.returncode == 0  # audit always allows
    assert "unapproved_protected_mutation" in {f["code"] for f in event["findings"]}


@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "blank"])
def test_empty_trailer_does_not_match_empty_approved_ref(tmp_path: Path, value: str) -> None:
    """obsidian-ide-enforce-v1.md §5.4 Decision-Ref trailer：空 / 空白值不是决定号，不能匹配同样为空的登记项。"""
    bare, work = repos(tmp_path)
    hook_with_config(bare, write_cfg(tmp_path, mode="audit", approved_decision_refs=["", "   "]))
    add_meta(work)
    commit(work, f"protected change\n\nDecision-Ref: {value}\nCandidate-Apply-Ref: {value}", "-c", "trailer.ifmissing=add")
    pushed = git(work, "push", "-u", "origin", "main")
    dump(f"trailer {value!r}", pushed)
    event = last_event(tmp_path)
    print("audit:", event)
    assert "unapproved_protected_mutation" in {f["code"] for f in event["findings"]}


def test_ssh_signed_commit_is_not_an_approval(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §5.4 批准只认服务端登记；设计稿 v2 威胁模型第 2 条「本稿不依赖任何签名」。"""
    key = tmp_path / "synthetic-signing-key"
    keygen = subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "synthetic", "-f", str(key)],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert keygen.returncode == 0, keygen.stderr
    bare, work = repos(tmp_path)
    hook_with_config(bare, write_cfg(tmp_path, mode="enforce", force_check=True))
    add_meta(work)
    ok(git(work, "config", "gpg.format", "ssh"))
    ok(git(work, "config", "user.signingkey", str(key)))
    commit(work, "signed but not approved", "-c", "commit.gpgsign=true")
    shown = ok(git(work, "cat-file", "commit", "HEAD")).stdout
    assert "gpgsig" in shown, shown
    pushed = git(work, "push", "-u", "origin", "main")
    dump("ssh-signed unapproved", pushed)
    assert pushed.returncode != 0
    assert "unapproved_protected_mutation" in pushed.stderr
    assert head(bare) is None


@pytest.mark.parametrize("which", ["first-only", "empty-string", "short-prefix", "uppercase"])
def test_approved_commits_cover_only_exact_listed_commit(tmp_path: Path, which: str) -> None:
    """obsidian-ide-enforce-v1.md §5.4「提交 SHA 在 approved_commits 中」：只放行登记的完整 SHA，不外溢到同次推送的其它提交。"""
    bare, work = repos(tmp_path)
    cfg = write_cfg(tmp_path, mode="enforce", force_check=True)
    hook_with_config(bare, cfg)
    add_meta(work, "one.md")
    first = commit(work, "first protected change")
    add_meta(work, "two.md")
    second = commit(work, "second protected change")
    listed = {
        "first-only": [first],
        "empty-string": [""],
        "short-prefix": [first[:7], second[:7]],
        "uppercase": [first.upper(), second.upper()],
    }[which]
    payload = json.loads(cfg.read_text(encoding="utf-8"))
    payload["approved_commits"] = listed
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    pushed = git(work, "push", "-u", "origin", "main")
    dump(f"approved_commits={listed}", pushed)
    print("audit:", last_event(tmp_path))
    if which == "uppercase":
        # 规范缺口：SHA 大小写是否等价未定义；只记录，不断言方向。
        return
    assert pushed.returncode != 0
    assert head(bare) is None


def test_approval_checker_context_and_non_true_results(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §2.2 ApprovalChecker(ProtectedChange) -> bool、§5.4「approval_checker 返回 True」。"""
    m = _m()
    bare, work = repos(tmp_path)
    add_meta(work)
    sha = commit(work, "protected change for checker")
    ok(git(work, "push", "-u", "origin", "main"))  # no hook installed yet
    seen: list[Any] = []

    def recording(change: Any) -> bool:
        seen.append(change)
        return True

    update = [m.RefUpdate(ZERO, sha, "refs/heads/main")]
    approved = m.evaluate_prereceive(bare, update, m.PreReceiveConfig(mode="enforce", force_check=True, approval_checker=recording))
    print("approved:", approved, "seen:", seen)
    assert approved.allowed is True and approved.exit_code == 0
    assert len(seen) == 1
    change = seen[0]
    assert change.path == "meta/rule.md" and change.refname == "refs/heads/main"
    assert change.new_oid == sha and sha in change.commits
    assert change.committer == COMMITTER

    for result in (False, None, 0, "", []):
        res = m.evaluate_prereceive(
            bare, update, m.PreReceiveConfig(mode="enforce", force_check=True, approval_checker=lambda c, r=result: r)
        )
        print(repr(result), "->", res.allowed, [f.code for f in res.findings])
        assert res.allowed is False and res.exit_code == 1
        assert "unapproved_protected_mutation" in {f.code for f in res.findings}

    def broken(change: Any) -> bool:
        raise RuntimeError("synthetic checker failure")

    try:
        res = m.evaluate_prereceive(bare, update, m.PreReceiveConfig(mode="enforce", force_check=True, approval_checker=broken))
    except RuntimeError as exc:
        print("checker exception propagated (fail closed for a hook):", exc)
    else:
        print("checker exception handled:", res)
        assert res.allowed is False


def test_protected_ref_deletion_needs_approval_per_ref(tmp_path: Path) -> None:
    """obsidian-ide-enforce-v1.md §5.4 删除 protected_refs 须批准，否则 protected_ref_deletion（error、带 ref 名）。"""
    m = _m()
    bare, work = repos(tmp_path)
    (work / "note.md").write_text("---\nid: n1\ntitle: T\n---\nbody\n", encoding="utf-8")
    sha = commit(work, "plain note")
    for ref in ("main", "master", "main-x", "feature/main"):
        ok(git(work, "push", "origin", f"HEAD:refs/heads/{ref}"))
    cfg = m.PreReceiveConfig(mode="enforce", force_check=True)
    for ref, protected in (("refs/heads/main", True), ("refs/heads/master", True),
                           ("refs/heads/main-x", False), ("refs/heads/feature/main", False)):
        res = m.evaluate_prereceive(bare, [m.RefUpdate(sha, ZERO, ref)], cfg)
        codes = [(f.code, f.severity, f.path) for f in res.findings]
        print(ref, res.allowed, codes)
        if protected:
            assert res.allowed is False
            assert ("protected_ref_deletion", "error", ref) in codes
        else:
            assert res.allowed is True and not res.findings

    seen: list[Any] = []
    approved = m.evaluate_prereceive(
        bare,
        [m.RefUpdate(sha, ZERO, "refs/heads/main")],
        m.PreReceiveConfig(mode="enforce", force_check=True, approval_checker=lambda c: (seen.append(c), True)[1]),
    )
    print("checker-approved deletion:", approved, seen)
    assert approved.allowed is True
    assert seen and seen[0].refname == "refs/heads/main"


def test_run_hook_from_streams_push_option_reaches_checker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """obsidian-ide-enforce-v1.md §7 读取 GIT_PUSH_OPTION_*；§2.2 ProtectedChange.decision_refs。"""
    m = _m()
    bare, work = repos(tmp_path)
    add_meta(work)
    sha = commit(work, "protected change")
    ok(git(work, "push", "-u", "origin", "main"))
    monkeypatch.setenv("GIT_PUSH_OPTION_COUNT", "1")
    monkeypatch.setenv("GIT_PUSH_OPTION_0", "decision_ref=decision:from-option")
    seen: list[Any] = []

    def refuse(change: Any) -> bool:
        seen.append(change)
        return False

    stderr = io.StringIO()
    rc = m.run_hook_from_streams(
        bare, io.StringIO(f"{ZERO} {sha} refs/heads/main\n"), stderr,
        m.PreReceiveConfig(mode="enforce", force_check=True, approval_checker=refuse),
    )
    print("rc", rc, "stderr", stderr.getvalue(), "seen", seen)
    assert rc == 1
    assert seen and "decision:from-option" in seen[0].decision_refs
