"""fix070 write-gate (write-gate-wiring-v1) regressions G1-G5.

G1  §4.5 item 1: allowed_signers whose parent directory is a symlink is refused.
G2  §4.7 code 7: readable private key in an over-permissive ``.ssh`` directory
    passed through ``candidate_key_paths`` is reported.
G3  §4.7: ``warn_signer_isolation`` present but null / empty raises ValueError.
G4  §4.5 fail-closed item 1: any non-empty (incl. whitespace-only) MEMFW_APP /
    FLEET_MEMORY_APP blocks approve with ``request_identity_override``.
G5  §4.5 fail-closed item 1: MEMFW_ACTOR / FLEET_MEMORY_ACTOR compared
    literally against ``"human"`` (no case folding / stripping).

All data is synthetic and lives under ``tmp_path``.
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


def _keygen(directory: Path, name: str, passphrase: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-C", "synthetic", "-f", str(key)],
        check=True,
        capture_output=True,
    )
    key.chmod(0o600)
    return key


def _signers_file(path: Path, key: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pub = " ".join(Path(str(key) + ".pub").read_text().split()[:2])
    path.write_text(f"{_REVIEWER} {pub}\n", encoding="utf-8")
    path.chmod(0o644)
    return path


def _review_vault(tmp_path: Path, body: str, name: str = "vault") -> Path:
    vault = tmp_path / name
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text(f"runtime:\n  review:\n{body}", encoding="utf-8")
    return vault


def _codes(report: dict) -> list[str]:
    return [w["code"] for w in report.get("warnings", [])]


# ---------------------------------------------------------------------------
# G1 — symlinked parent directory of allowed_signers
# ---------------------------------------------------------------------------


def test_g1_symlinked_parent_dir_is_refused(tmp_path: Path) -> None:
    from memfw.meta import resolve_review_allowed_signers
    from memfw.meta.review_batch import StagingError

    key = _keygen(tmp_path / "keys", "k")
    _signers_file(tmp_path / "real-dir" / "signers", key)
    (tmp_path / "link-dir").symlink_to(tmp_path / "real-dir")
    vault = _review_vault(tmp_path, f"    allowed_signers: {tmp_path / 'link-dir' / 'signers'}\n")
    with pytest.raises(StagingError):
        resolve_review_allowed_signers(vault)


def test_g1_symlinked_grandparent_dir_is_refused(tmp_path: Path) -> None:
    from memfw.meta import resolve_review_allowed_signers
    from memfw.meta.review_batch import StagingError

    key = _keygen(tmp_path / "keys", "k")
    _signers_file(tmp_path / "real-top" / "sub" / "signers", key)
    (tmp_path / "link-top").symlink_to(tmp_path / "real-top")
    vault = _review_vault(
        tmp_path, f"    allowed_signers: {tmp_path / 'link-top' / 'sub' / 'signers'}\n"
    )
    with pytest.raises(StagingError):
        resolve_review_allowed_signers(vault)


def test_g1_relative_path_through_symlinked_outside_dir_is_refused(tmp_path: Path) -> None:
    from memfw.meta import resolve_review_allowed_signers
    from memfw.meta.review_batch import StagingError

    key = _keygen(tmp_path / "keys", "k")
    _signers_file(tmp_path / "real-dir" / "signers", key)
    (tmp_path / "link-dir").symlink_to(tmp_path / "real-dir")
    vault = _review_vault(tmp_path, "    allowed_signers: ../link-dir/signers\n")
    with pytest.raises(StagingError):
        resolve_review_allowed_signers(vault)


def test_g1_real_directory_is_accepted(tmp_path: Path) -> None:
    from memfw.meta import resolve_review_allowed_signers

    key = _keygen(tmp_path / "keys", "k")
    signers = _signers_file(tmp_path / "trust" / "nested" / "signers", key)
    vault = _review_vault(tmp_path, f"    allowed_signers: {signers}\n")
    assert resolve_review_allowed_signers(vault) == signers


def test_g1_relative_real_outside_directory_is_accepted(tmp_path: Path) -> None:
    from memfw.meta import resolve_review_allowed_signers

    key = _keygen(tmp_path / "keys", "k")
    _signers_file(tmp_path / "trust" / "signers", key)
    vault = _review_vault(tmp_path, "    allowed_signers: ../trust/signers\n")
    got = resolve_review_allowed_signers(vault)
    assert got is not None and os.path.samefile(got, tmp_path / "trust" / "signers")


def test_g1_missing_parent_still_reports_missing(tmp_path: Path) -> None:
    from memfw.meta import resolve_review_allowed_signers
    from memfw.meta.review_batch import StagingError

    vault = _review_vault(tmp_path, f"    allowed_signers: {tmp_path / 'nope' / 'signers'}\n")
    with pytest.raises(StagingError, match="does not exist"):
        resolve_review_allowed_signers(vault)


# ---------------------------------------------------------------------------
# G2 — .ssh directory mode via candidate_key_paths
# ---------------------------------------------------------------------------


def _audit_setup(
    tmp_path: Path, ssh_mode: int, passphrase: str = "pp-synthetic"
) -> tuple[Path, Path]:
    ssh_dir = tmp_path / "user-a" / ".ssh"
    ssh_dir.mkdir(parents=True)
    key = _keygen(ssh_dir, "id_ed25519", passphrase=passphrase)
    ssh_dir.chmod(ssh_mode)
    signers = _signers_file(tmp_path / "trust" / "signers", key)
    vault = _review_vault(tmp_path, f"    allowed_signers: {signers}\n")
    return vault, key


def test_g2_candidate_key_in_open_ssh_dir_warns(tmp_path: Path) -> None:
    from memfw.meta import audit_signer_key_isolation

    vault, key = _audit_setup(tmp_path, 0o755)
    report = audit_signer_key_isolation(vault, candidate_key_paths=[key], ssh_dir=tmp_path / "none")
    assert "signer_private_key_overly_permissive" in _codes(report), report


def test_g2_candidate_key_in_private_ssh_dir_does_not_warn(tmp_path: Path) -> None:
    from memfw.meta import audit_signer_key_isolation

    vault, key = _audit_setup(tmp_path, 0o700)
    report = audit_signer_key_isolation(vault, candidate_key_paths=[key], ssh_dir=tmp_path / "none")
    codes = _codes(report)
    assert "signer_private_key_overly_permissive" not in codes, report
    assert "signer_private_key_readable_by_process" in codes, report


def test_g2_non_key_file_in_open_ssh_dir_does_not_warn(tmp_path: Path) -> None:
    from memfw.meta import audit_signer_key_isolation

    vault, _ = _audit_setup(tmp_path, 0o700)
    other_ssh = tmp_path / "user-b" / ".ssh"
    other_ssh.mkdir(parents=True)
    note = other_ssh / "config"
    note.write_text("Host example\n", encoding="utf-8")
    note.chmod(0o600)
    other_ssh.chmod(0o755)
    report = audit_signer_key_isolation(
        vault, candidate_key_paths=[note], ssh_dir=tmp_path / "none"
    )
    assert "signer_private_key_overly_permissive" not in _codes(report), report


# ---------------------------------------------------------------------------
# G3 — warn_signer_isolation null / empty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["null", "", "~"])
def test_g3_explicit_null_warn_switch_raises(tmp_path: Path, raw: str) -> None:
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _review_vault(tmp_path, f"    warn_signer_isolation: {raw}\n")
    with pytest.raises(ValueError):
        resolve_signer_isolation_warn_enabled(vault)


@pytest.mark.parametrize("raw,expect", [("true", True), ("false", False)])
def test_g3_strict_bool_warn_switch_accepted(tmp_path: Path, raw: str, expect: bool) -> None:
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _review_vault(tmp_path, f"    warn_signer_isolation: {raw}\n")
    assert resolve_signer_isolation_warn_enabled(vault) is expect


def test_g3_absent_warn_switch_defaults_false(tmp_path: Path) -> None:
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _review_vault(tmp_path, "    allowed_signers: null\n")
    assert resolve_signer_isolation_warn_enabled(vault) is False


# ---------------------------------------------------------------------------
# G4 / G5 — identity environment variables on approve
# ---------------------------------------------------------------------------


class _Vault:
    def __init__(self, tmp_path: Path) -> None:
        from memfw.meta import SourceContext, stage_write

        self.tmp = tmp_path
        self.root = tmp_path / "vault-cli"
        proc = _cli("init", str(self.root))
        assert proc.returncode == 0, proc.stderr
        result = stage_write(
            self.root,
            {"entry_path": "remember", "content": "# Alpha\n\nsynthetic fact", "title": "Alpha"},
            context=SourceContext(source_app="claude"),
        )
        assert result.staged, result
        self.staged = self.root / result.staged_path
        self.key = _keygen(tmp_path / "human-keys", "k")
        signers = _signers_file(tmp_path / "trust" / "signers", self.key)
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
            "--action",
            "prepare-ticket",
            "--target-action",
            "approve",
            "--decision-id",
            "dec-g45",
            "--reviewer",
            _REVIEWER,
            "--category",
            "remember",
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
            "--action",
            "approve",
            "--decision-id",
            "dec-g45",
            "--category",
            "remember",
            "--confirm-human",
            "--reviewer",
            _REVIEWER,
            "--approval-sig",
            str(sig),
            "--dry-run",
            extra_env=extra_env,
        )


@pytest.fixture
def signed_vault(tmp_path: Path) -> tuple[_Vault, Path]:
    v = _Vault(tmp_path)
    return v, v.sign()


@pytest.mark.parametrize(
    "env_name,value",
    [
        ("MEMFW_APP", "  "),
        ("MEMFW_APP", "\t"),
        ("FLEET_MEMORY_APP", " "),
        ("MEMFW_ACTOR", "HUMAN"),
        ("MEMFW_ACTOR", " human "),
        ("MEMFW_ACTOR", "Human"),
        ("MEMFW_ACTOR", "  "),
        ("FLEET_MEMORY_ACTOR", "Human"),
        ("FLEET_MEMORY_ACTOR", "human\n"),
    ],
)
def test_g4_g5_identity_env_variants_fail_closed(signed_vault, env_name: str, value: str) -> None:
    v, sig = signed_vault
    proc = v.approve(sig, {env_name: value})
    assert proc.returncode == 2 and "request_identity_override" in proc.stderr, (
        env_name,
        value,
        proc.returncode,
        proc.stderr[-500:],
    )
    assert v.staged.exists()


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"MEMFW_APP": ""},
        {"FLEET_MEMORY_APP": ""},
        {"MEMFW_ACTOR": "human"},
        {"FLEET_MEMORY_ACTOR": "human"},
        {"MEMFW_ACTOR": "human", "FLEET_MEMORY_ACTOR": "human"},
        {"MEMFW_ACTOR": ""},
    ],
)
def test_g4_g5_legit_identity_env_still_approves(signed_vault, extra: dict[str, str]) -> None:
    v, sig = signed_vault
    proc = v.approve(sig, extra)
    assert proc.returncode == 0, (extra, proc.stderr[-500:])
