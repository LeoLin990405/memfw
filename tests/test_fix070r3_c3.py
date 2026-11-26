"""fix070r3 C3: explicit null tenant + N09 reject path.

Part 1 (memory-write-v1 §2.2, ``tenant: str = ""``): a mapping request that
*explicitly* sets ``tenant`` to ``None`` (JSON null) must be rejected with
``WriteValidationError`` and write nothing. A missing key still defaults to
``""``; valid strings are kept verbatim. The ``WriteRequest`` object entry
already rejects ``tenant=None``; both entries are pinned here to stay aligned.

Part 2 (write-gate-wiring-v1 §4.5 item 1, 070-N09): the actor-variable check
in ``candidates-review`` runs before the approve/reject split, so a set but
empty ``MEMFW_ACTOR`` also blocks ``--action reject`` (exit 2,
``request_identity_override``). All data is synthetic and lives under tmp_path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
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
_STRIP_PREFIXES = ("MEMFW_", "FLEET_MEMORY_", "XDG_")
_STRIP_KEYS = ("SSH_AUTH_SOCK", "SSH_AGENT_PID")
_REVIEWER = "operator-a"
_NAMESPACE = "memfw-candidate-review"


@pytest.fixture(autouse=True)
def _iso_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in list(os.environ):
        if key.startswith(_STRIP_PREFIXES) or key in _STRIP_KEYS:
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


# ------------------------------------------------------------ part 1: tenant


def _context() -> SourceContext:
    return SourceContext(
        source_app="fix070r3-test",
        source_session="fix070r3-session",
        source_path="synthetic:fix070r3",
    )


def _request(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "entry_path": "remember",
        "title": "Synthetic fix070r3 observation",
        "content": "A reusable synthetic observation for fix070r3 tests.",
        "epistemic": "inference",
        "causal": "none",
        "evidence": ("kh:synthetic/fix070r3",),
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


def _staged_frontmatter(vault: Path, request: Any) -> dict:
    result = stage_write(vault, request, context=_context(), now=NOW)
    assert result.staged and result.staged_path
    return dict(read_staged_candidate(vault / result.staged_path, vault=vault, now=NOW).frontmatter)


def test_c3_mapping_explicit_null_tenant_rejected_by_coerce() -> None:
    with pytest.raises(WriteValidationError, match="tenant"):
        coerce_write_request(_request(tenant=None))


def test_c3_mapping_explicit_null_tenant_rejected_by_evaluate() -> None:
    with pytest.raises(WriteValidationError, match="tenant"):
        evaluate_write(_request(tenant=None), context=_context(), now=NOW)


def test_c3_mapping_explicit_null_tenant_writes_nothing(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seeded = stage_write(vault, _request(proposal_id="fix070r3-seed"), context=_context(), now=NOW)
    assert seeded.staged
    before = _tree(vault)
    with pytest.raises(WriteValidationError, match="tenant"):
        stage_write(vault, _request(tenant=None), context=_context(), now=NOW)
    assert _tree(vault) == before


def test_c3_object_entry_null_tenant_rejected_too() -> None:
    request = WriteRequest(entry_path="remember", content="synthetic", tenant=None)  # type: ignore[arg-type]
    with pytest.raises(WriteValidationError, match="tenant"):
        coerce_write_request(request)


def test_c3_missing_tenant_key_still_defaults_to_empty(tmp_path: Path) -> None:
    assert coerce_write_request(_request(tenant=MISSING)).tenant == ""
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(vault, _request(tenant=MISSING))
    assert fm.get("tenant", "") == ""


@pytest.mark.parametrize("value", ["", "tenant-a", "   "])
def test_c3_string_tenant_kept_verbatim(tmp_path: Path, value: str) -> None:
    assert coerce_write_request(_request(tenant=value)).tenant == value
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = _staged_frontmatter(vault, _request(tenant=value))
    assert fm.get("tenant", "") == value


# ------------------------------------------------------ part 2: N09 reject


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONWARNINGS"] = "ignore"
    env.update(extra or {})
    return env


def _cli(*args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-W", "ignore", "-c", "from memfw.cli import app; app()", *args],
        capture_output=True,
        text=True,
        env=_env(extra_env),
        timeout=120,
    )


class _Vault:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "vault-c3"
        proc = _cli("init", str(self.root))
        assert proc.returncode == 0, proc.stderr
        result = stage_write(
            self.root,
            {"entry_path": "remember", "content": "# Alpha\n\nsynthetic fact", "title": "Alpha"},
            context=SourceContext(source_app="claude"),
        )
        assert result.staged, result
        self.staged = self.root / result.staged_path
        keys = tmp_path / "human-keys"
        keys.mkdir()
        self.key = keys / "k"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "synthetic", "-f", str(self.key)],
            check=True,
            capture_output=True,
        )
        self.key.chmod(0o600)
        signers = tmp_path / "trust" / "signers"
        signers.parent.mkdir(parents=True)
        pub = " ".join(Path(str(self.key) + ".pub").read_text().split()[:2])
        signers.write_text(f"{_REVIEWER} {pub}\n", encoding="utf-8")
        signers.chmod(0o644)
        yaml_path = self.root / "vault.yaml"
        yaml_path.write_text(
            yaml_path.read_text(encoding="utf-8")
            + f"runtime:\n  review:\n    allowed_signers: {signers}\n",
            encoding="utf-8",
        )

    def _review(self, *args: str, extra_env: dict[str, str] | None = None):
        return _cli("candidates-review", "-r", str(self.root), *args, extra_env=extra_env)

    def sign_reject(self) -> Path:
        proc = self._review(
            "--action", "prepare-ticket", "--target-action", "reject",
            "--decision-id", "dec-c3", "--reviewer", _REVIEWER, "--category", "remember",
        )
        assert proc.returncode == 0, proc.stderr
        ticket = self.tmp / "ticket"
        ticket.write_text(proc.stdout, encoding="utf-8")
        subprocess.run(
            ["ssh-keygen", "-q", "-Y", "sign", "-f", str(self.key), "-n", _NAMESPACE, str(ticket)],
            check=True,
            capture_output=True,
        )
        return Path(str(ticket) + ".sig")

    def reject(self, sig: Path, extra_env: dict[str, str]):
        return self._review(
            "--action", "reject", "--decision-id", "dec-c3", "--category", "remember",
            "--confirm-human", "--reviewer", _REVIEWER, "--approval-sig", str(sig), "--dry-run",
            extra_env=extra_env,
        )


_needs_ssh = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen missing")


@_needs_ssh
@pytest.mark.parametrize(
    "extra",
    [{"MEMFW_ACTOR": ""}, {"FLEET_MEMORY_ACTOR": ""}],
)
def test_c3_n09_empty_actor_blocks_reject(tmp_path: Path, extra: dict[str, str]) -> None:
    v = _Vault(tmp_path)
    sig = v.sign_reject()
    proc = v.reject(sig, extra)
    assert proc.returncode == 2, (extra, proc.returncode, proc.stderr[-500:])
    assert "request_identity_override" in proc.stderr, (extra, proc.stderr[-500:])
    assert v.staged.exists()


@_needs_ssh
@pytest.mark.parametrize("extra", [{}, {"MEMFW_ACTOR": "human"}])
def test_c3_n09_unset_or_human_actor_reject_not_blocked(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    v = _Vault(tmp_path)
    sig = v.sign_reject()
    proc = v.reject(sig, extra)
    assert proc.returncode == 0, (extra, proc.returncode, proc.stderr[-500:])
    assert "request_identity_override" not in proc.stderr
