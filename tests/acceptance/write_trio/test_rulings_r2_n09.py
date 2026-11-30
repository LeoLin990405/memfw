"""Acceptance tests for ruling 070-N09: an empty ``MEMFW_ACTOR`` counts as *present*.

Item: 070-N09 (memfw 0.7.0, ruling round 2).

Contract: ``<inbox>/contracts/write-gate-wiring-v1.md``
§4.5 "已确认 Fail-Closed 边界" item 1 and its sub-bullet
"空值算存在（Leo 2026-11-25, 070-N09）":

* ``MEMFW_ACTOR`` / ``FLEET_MEMORY_ACTOR``: the condition is *presence*.  Set to
  ``""`` or to any value that is not exactly ``"human"`` -> fail-closed exit
  code ``2`` with reason ``request_identity_override``.  Only an *unset*
  variable does not trigger the rule.
* ``MEMFW_APP`` / ``FLEET_MEMORY_APP``: still judged by "non-empty"; ``""``
  does not trigger.
* §4.7: the read-only ``--action check-signer-isolation`` is explicitly not
  blocked by these variables.

Constrained entry points (from §4.5 / §4.7): the non-read-only review actions
``memfw candidates-review --action approve`` and ``--action reject`` (the
actions that build a human ``SourceContext``).  Both are parametrised below.

Background: ``<inbox>/rulings-070-080-20261125.md``
(070-N09, option A: literal reading, "" is refused).

Independence: written by the acceptance-test author only from the contract,
the ruling and the existing black-box test
``tests/acceptance/write_gate_070/test_write_gate_gaps_mx15.py`` (for the CLI
call pattern and the vault / key fixtures).  No implementation code under
``src/`` was read.

All data is synthetic under ``tmp_path``; ``HOME`` points into ``tmp_path``;
every ``MEMFW_*`` / ``FLEET_MEMORY_*`` / ssh-agent / proxy variable is removed
from the parent and from every subprocess environment before a case sets its
own.  Product imports happen inside function bodies so a ref without the
feature fails test by test, not at collection.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_STRIP_PREFIXES = ("MEMFW_", "FLEET_MEMORY_")
_STRIP_KEYS = (
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)
_REVIEWER = "operator-a"
_NAMESPACE = "memfw-candidate-review"
_ACTIONS = ["approve", "reject"]
_ACTOR_VARS = ["MEMFW_ACTOR", "FLEET_MEMORY_ACTOR"]
_APP_VARS = ["MEMFW_APP", "FLEET_MEMORY_APP"]


# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(_STRIP_PREFIXES) or key in _STRIP_KEYS:
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _base_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not (k.startswith(_STRIP_PREFIXES) or k in _STRIP_KEYS)
    }
    env["PYTHONWARNINGS"] = "ignore"
    return env


def _cli(*args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = _base_env()
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, "-W", "ignore", "-c", "from memfw.cli import app; app()", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def _show(proc: subprocess.CompletedProcess) -> str:
    return f"rc={proc.returncode}\nstdout={proc.stdout[-1500:]!r}\nstderr={proc.stderr[-1500:]!r}"


# ---------------------------------------------------------------------------
# Synthetic keys and vault
# ---------------------------------------------------------------------------


def _ssh_keygen() -> str:
    exe = shutil.which("ssh-keygen")
    assert exe, "ssh-keygen (OpenSSH) is required by contract §4.5 Option A and was not found"
    return exe


def _keygen(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / name
    subprocess.run(
        [_ssh_keygen(), "-q", "-t", "ed25519", "-N", "", "-C", "synthetic", "-f", str(key)],
        check=True,
        capture_output=True,
        env=_base_env(),
    )
    key.chmod(0o600)
    return key


def _signers_file(path: Path, key: Path, principal: str = _REVIEWER) -> Path:
    tokens = " ".join(Path(str(key) + ".pub").read_text().split()[:2])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{principal} {tokens}\n", encoding="utf-8")
    path.chmod(0o644)
    return path


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    """Every path under ``root`` -> file bytes (``None`` for directories)."""
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        snap[rel] = None if p.is_dir() and not p.is_symlink() else p.read_bytes()
    return snap


class _Vault:
    """Initialised vault, one staged ``remember`` candidate, trusted signer key."""

    def __init__(self, tmp_path: Path, name: str = "vault-n09") -> None:
        from memfw.meta import SourceContext, stage_write

        self.tmp = tmp_path
        self.root = tmp_path / name
        proc = _cli("init", str(self.root))
        assert proc.returncode == 0, _show(proc)
        result = stage_write(
            self.root,
            {
                "entry_path": "remember",
                "content": "# Alpha\n\nsynthetic fact about host-a",
                "title": "Alpha",
            },
            context=SourceContext(source_app="claude"),
        )
        assert result.staged, result
        self.staged_path = self.root / result.staged_path
        self.key = _keygen(tmp_path / "human-keys", "k")
        signers = _signers_file(tmp_path / "trust" / "signers", self.key)
        base_yaml = (self.root / "vault.yaml").read_text(encoding="utf-8")
        (self.root / "vault.yaml").write_text(
            base_yaml + f"runtime:\n  review:\n    allowed_signers: {signers}\n",
            encoding="utf-8",
        )

    def review(self, *args: str, extra_env: dict[str, str] | None = None):
        return _cli("candidates-review", "-r", str(self.root), *args, extra_env=extra_env)

    def sign_ticket(self, action: str, decision_id: str) -> Path:
        # Prepared and signed with a clean environment (no identity variables).
        proc = self.review(
            "--action",
            "prepare-ticket",
            "--target-action",
            action,
            "--decision-id",
            decision_id,
            "--reviewer",
            _REVIEWER,
            "--category",
            "remember",
        )
        assert proc.returncode == 0, f"prepare-ticket ({action})\n{_show(proc)}"
        ticket = self.tmp / f"ticket-{decision_id}"
        ticket.write_text(proc.stdout, encoding="utf-8")
        subprocess.run(
            [_ssh_keygen(), "-q", "-Y", "sign", "-f", str(self.key), "-n", _NAMESPACE, str(ticket)],
            check=True,
            capture_output=True,
            env=_base_env(),
        )
        return Path(str(ticket) + ".sig")

    def decide(
        self, action: str, extra_env: dict[str, str] | None = None, decision_id: str = "dec-n09-01"
    ):
        sig = self.sign_ticket(action, decision_id)
        return self.review(
            "--action",
            action,
            "--decision-id",
            decision_id,
            "--category",
            "remember",
            "--reviewer",
            _REVIEWER,
            "--confirm-human",
            "--approval-sig",
            str(sig),
            extra_env=extra_env,
        )

    def audit_records(self) -> list[dict]:
        audit = self.root / "_candidates" / "review-audit.jsonl"
        if not audit.exists():
            return []
        return [json.loads(line) for line in audit.read_text().splitlines() if line.strip()]


def _assert_refused_without_writes(v: _Vault, action: str, env: dict[str, str]) -> None:
    sig_decision = "dec-n09-01"
    sig = v.sign_ticket(action, sig_decision)
    before = _tree_snapshot(v.root)
    proc = v.review(
        "--action",
        action,
        "--decision-id",
        sig_decision,
        "--category",
        "remember",
        "--reviewer",
        _REVIEWER,
        "--confirm-human",
        "--approval-sig",
        str(sig),
        extra_env=env,
    )
    label = f"action={action} env={env!r}"
    assert proc.returncode == 2, f"{label}: expected exit 2\n{_show(proc)}"
    assert "request_identity_override" in (proc.stdout + proc.stderr), (
        f"{label}: reason code missing\n{_show(proc)}"
    )
    after = _tree_snapshot(v.root)
    assert after == before, (
        f"{label}: vault changed despite refusal; "
        f"added={sorted(set(after) - set(before))} removed={sorted(set(before) - set(after))} "
        f"changed={sorted(k for k in set(before) & set(after) if before[k] != after[k])}\n"
        f"{_show(proc)}"
    )
    assert v.staged_path.exists(), f"{label}: candidate moved\n{_show(proc)}"


def _assert_accepted(v: _Vault, action: str, env: dict[str, str]) -> None:
    proc = v.decide(action, extra_env=env)
    label = f"action={action} env={env!r}"
    assert proc.returncode == 0, f"{label}: expected exit 0\n{_show(proc)}"
    assert "request_identity_override" not in (proc.stdout + proc.stderr), f"{label}\n{_show(proc)}"
    records = v.audit_records()
    assert len(records) == 1, f"{label}: audit records={records!r}\n{_show(proc)}"
    assert records[0].get("action") == action and records[0].get("actor") == "human", (
        f"{label}: record={records[0]!r}"
    )
    assert not v.staged_path.exists(), f"{label}: candidate not moved\n{_show(proc)}"


# ---------------------------------------------------------------------------
# Positive: unset or exactly "human" -> not refused by this rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", _ACTIONS)
def test_positive_actor_vars_unset_is_accepted(tmp_path: Path, action: str):
    """§4.5 item 1 / 070-N09 — only an unset variable does not trigger."""
    _assert_accepted(_Vault(tmp_path), action, {})


@pytest.mark.parametrize("env_name", _ACTOR_VARS)
@pytest.mark.parametrize("action", _ACTIONS)
def test_positive_actor_exactly_human_is_accepted(tmp_path: Path, action: str, env_name: str):
    """§4.5 item 1 — ``ACTOR == "human"`` does not trigger."""
    _assert_accepted(_Vault(tmp_path), action, {env_name: "human"})


@pytest.mark.parametrize("action", _ACTIONS)
def test_positive_both_actor_vars_human_is_accepted(tmp_path: Path, action: str):
    _assert_accepted(
        _Vault(tmp_path), action, {"MEMFW_ACTOR": "human", "FLEET_MEMORY_ACTOR": "human"}
    )


# ---------------------------------------------------------------------------
# Negative: set to "" -> exit 2 request_identity_override, nothing written
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_name", _ACTOR_VARS)
@pytest.mark.parametrize("action", _ACTIONS)
def test_negative_actor_empty_string_fails_closed(tmp_path: Path, action: str, env_name: str):
    """070-N09 — ``ACTOR=""`` counts as present and is ``!= "human"``."""
    _assert_refused_without_writes(_Vault(tmp_path), action, {env_name: ""})


@pytest.mark.parametrize("action", _ACTIONS)
def test_negative_one_actor_human_other_empty_fails_closed(tmp_path: Path, action: str):
    """Each variable is checked on its own: one ``""`` is enough to refuse."""
    _assert_refused_without_writes(
        _Vault(tmp_path), action, {"MEMFW_ACTOR": "human", "FLEET_MEMORY_ACTOR": ""}
    )


# ---------------------------------------------------------------------------
# Boundary: any value that is not literally "human"
# ---------------------------------------------------------------------------


_NON_HUMAN_VALUES = [" ", "\t", "HUMAN", "Human", " human ", "human\n", "agent"]


@pytest.mark.parametrize("value", _NON_HUMAN_VALUES, ids=repr)
@pytest.mark.parametrize("env_name", _ACTOR_VARS)
@pytest.mark.parametrize("action", _ACTIONS)
def test_boundary_actor_not_literally_human_fails_closed(
    tmp_path: Path, action: str, env_name: str, value: str
):
    """§4.5 item 1 — literal ``!= "human"`` comparison, no strip / casefold."""
    _assert_refused_without_writes(_Vault(tmp_path), action, {env_name: value})


# ---------------------------------------------------------------------------
# Controls: APP variables are still judged by "non-empty"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_name", _APP_VARS)
@pytest.mark.parametrize("action", _ACTIONS)
def test_control_app_empty_string_is_not_an_override(tmp_path: Path, action: str, env_name: str):
    """§4.5 item 1 / 070-N09 — ``APP=""`` is empty, so it does not trigger."""
    _assert_accepted(_Vault(tmp_path), action, {env_name: ""})


@pytest.mark.parametrize("env_name", _APP_VARS)
@pytest.mark.parametrize("action", _ACTIONS)
def test_control_app_whitespace_is_non_empty_override(tmp_path: Path, action: str, env_name: str):
    """§4.5 item 1 — literal reading: ``" "`` is a non-empty string."""
    _assert_refused_without_writes(_Vault(tmp_path), action, {env_name: " "})


@pytest.mark.parametrize("env_name", _APP_VARS)
@pytest.mark.parametrize("action", _ACTIONS)
def test_control_app_non_empty_value_fails_closed(tmp_path: Path, action: str, env_name: str):
    _assert_refused_without_writes(_Vault(tmp_path), action, {env_name: "claude"})


@pytest.mark.parametrize("action", _ACTIONS)
def test_control_app_empty_does_not_mask_empty_actor(tmp_path: Path, action: str):
    """``APP=""`` is ignored, but ``ACTOR=""`` alongside it still refuses."""
    _assert_refused_without_writes(
        _Vault(tmp_path), action, {"MEMFW_APP": "", "FLEET_MEMORY_APP": "", "MEMFW_ACTOR": ""}
    )


# ---------------------------------------------------------------------------
# Control: §4.7 read-only check-signer-isolation is not blocked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_name", _ACTOR_VARS)
def test_control_check_signer_isolation_not_blocked_by_empty_actor(tmp_path: Path, env_name: str):
    """§4.7 — the read-only diagnostic is never blocked by the identity variables."""
    v = _Vault(tmp_path)
    proc = v.review("--action", "check-signer-isolation", extra_env={env_name: ""})
    assert proc.returncode == 0, f"{env_name}=''\n{_show(proc)}"
    assert "request_identity_override" not in (proc.stdout + proc.stderr), _show(proc)
    assert json.loads(proc.stdout).get("schema") == "signer-isolation-audit/1", _show(proc)


# ---------------------------------------------------------------------------
# Not tested / contract unclear
# ---------------------------------------------------------------------------
#
# * Non-string environment values cannot be constructed: ``os.environ`` and
#   ``subprocess`` env only accept ``str`` (a ``None`` value raises TypeError in
#   the test harness, not in the product), so "unset" vs "set to some string"
#   are the only two states that exist.  Not tested.
#
# 契约未写清（无断言）:
# 1. §4.5 item 1 does not say whether ``--action list`` and
#    ``--action prepare-ticket`` are subject to the identity check.  §4.7 only
#    exempts ``check-signer-isolation`` explicitly, and item 3 talks about
#    "非只读审批动作（approve / reject）".  So only approve/reject are asserted;
#    list / prepare-ticket with ``MEMFW_ACTOR=""`` are left unasserted.
# 2. Whether ``--dry-run`` approve/reject is also refused (exit 2) is not
#    stated explicitly; the tests above use real (non-dry-run) runs only.
# 3. Whether ``request_identity_override`` must appear on stderr or stdout is
#    not stated; the tests accept either.
# 4. When both the identity rule and another fail-closed rule apply (e.g.
#    ``MEMFW_ACTOR=""`` with no ``allowed_signers`` configured), the contract
#    does not define which reason code wins; not tested.
# 5. ``MEMFW_APP=" "``: "非空" is read literally (a one-space string is not
#    empty) and asserted as an override, matching the existing mx15 test.  If
#    the contract meant "non-blank", that assertion would be wrong; flagged
#    here as a literal-reading judgement.
