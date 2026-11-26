"""fix070r2 070-N09: an empty actor variable counts as present.

write-gate-wiring-v1 §4.5 fail-closed item 1 (Leo 2026-11-25, 070-N09):
``MEMFW_ACTOR`` / ``FLEET_MEMORY_ACTOR`` trigger on *presence*, not on a
non-empty value. Set-but-empty or any value other than exactly ``"human"``
fails closed with exit 2 (``request_identity_override``); only an unset
variable is exempt. ``MEMFW_APP`` / ``FLEET_MEMORY_APP`` keep the
"non-empty" rule. All data is synthetic and lives under tmp_path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REVIEWER = "operator-a"
_NAMESPACE = "memfw-candidate-review"
_STRIP_PREFIXES = ("MEMFW_", "FLEET_MEMORY_", "XDG_")
_STRIP_KEYS = ("SSH_AUTH_SOCK", "SSH_AGENT_PID")

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen missing")


@pytest.fixture(autouse=True)
def _iso_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(_STRIP_PREFIXES) or key in _STRIP_KEYS:
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    return home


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
        from memfw.meta import SourceContext, stage_write

        self.tmp = tmp_path
        self.root = tmp_path / "vault-n09"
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

    def sign(self) -> Path:
        proc = self._review(
            "--action", "prepare-ticket", "--target-action", "approve",
            "--decision-id", "dec-n09", "--reviewer", _REVIEWER, "--category", "remember",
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

    def approve(self, sig: Path, extra_env: dict[str, str]):
        return self._review(
            "--action", "approve", "--decision-id", "dec-n09", "--category", "remember",
            "--confirm-human", "--reviewer", _REVIEWER, "--approval-sig", str(sig), "--dry-run",
            extra_env=extra_env,
        )


@pytest.fixture
def signed_vault(tmp_path: Path) -> tuple[_Vault, Path]:
    v = _Vault(tmp_path)
    return v, v.sign()


@pytest.mark.parametrize(
    "extra",
    [
        {"MEMFW_ACTOR": ""},
        {"FLEET_MEMORY_ACTOR": ""},
        {"MEMFW_ACTOR": "agent"},
        {"FLEET_MEMORY_ACTOR": "agent"},
        {"MEMFW_ACTOR": " human "},
        {"MEMFW_ACTOR": "human", "FLEET_MEMORY_ACTOR": ""},
        {"MEMFW_ACTOR": "", "FLEET_MEMORY_ACTOR": "human"},
    ],
)
def test_n09_present_non_human_actor_fails_closed(signed_vault, extra: dict[str, str]) -> None:
    v, sig = signed_vault
    proc = v.approve(sig, extra)
    assert proc.returncode == 2, (extra, proc.returncode, proc.stderr[-500:])
    assert "request_identity_override" in proc.stderr, (extra, proc.stderr[-500:])
    assert v.staged.exists()


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"MEMFW_ACTOR": "human"},
        {"FLEET_MEMORY_ACTOR": "human"},
        {"MEMFW_APP": ""},
        {"FLEET_MEMORY_APP": ""},
        {"MEMFW_ACTOR": "human", "MEMFW_APP": ""},
    ],
)
def test_n09_unset_or_exact_human_not_rejected(signed_vault, extra: dict[str, str]) -> None:
    v, sig = signed_vault
    proc = v.approve(sig, extra)
    assert proc.returncode == 0, (extra, proc.stderr[-500:])
    assert "request_identity_override" not in proc.stderr
