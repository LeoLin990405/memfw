"""TDD tests for M9 signer isolation precondition, warn-only probe, and checklist (rev 27)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.meta import (
    StagingError,
    audit_signer_key_isolation,
    resolve_review_allowed_signers,
    resolve_signer_isolation_warn_enabled,
)
from memfw.runtime.memories import stage_remember

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "contracts" / "write-gate-wiring-v1.md"

_ENV_VARS_TO_CLEAR = (
    "MEMFW_ACTOR",
    "FLEET_MEMORY_ACTOR",
    "MEMFW_APP",
    "FLEET_MEMORY_APP",
    "MEMFW_WRITE_GATE_MODE",
    "MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION",
    "SSH_AUTH_SOCK",
)


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    for name in _ENV_VARS_TO_CLEAR:
        monkeypatch.delenv(name, raising=False)
    return home


def _init_vault(root: Path) -> Repository:
    repo = Repository(root)
    repo.init()
    return repo


def _set_review_config(
    repo: Repository,
    *,
    allowed_signers: Path | None = None,
    warn_signer_isolation: Any = ...,
) -> None:
    cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
    runtime_sec = cfg.setdefault("runtime", {})
    review_sec = runtime_sec.setdefault("review", {})
    if allowed_signers is not None:
        review_sec["allowed_signers"] = str(allowed_signers)
    if warn_signer_isolation is not ...:
        review_sec["warn_signer_isolation"] = warn_signer_isolation
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


def _generate_ssh_keypair(
    priv_path: Path,
    *,
    passphrase: str = "",
    principal: str = "operator-leo",
) -> tuple[Path, Path, str]:
    ssh_keygen = shutil.which("ssh-keygen")
    assert ssh_keygen is not None, "ssh-keygen required for signer precondition tests"
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ssh_keygen,
            "-q",
            "-t",
            "ed25519",
            "-N",
            passphrase,
            "-C",
            principal,
            "-f",
            str(priv_path),
        ],
        check=True,
    )
    pub_path = Path(f"{priv_path}.pub")
    pub_line = pub_path.read_text(encoding="utf-8").strip()
    return priv_path, pub_path, pub_line


def _synthetic_sk_pubkey_line(*, label: str = "test-sk") -> str:
    def _wire_bytes(payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + payload

    key_type = b"sk-ssh-ed25519@openssh.com"
    pubkey_digest = hashlib.sha256(f"synthetic:{label}".encode()).digest()
    blob = _wire_bytes(key_type) + _wire_bytes(pubkey_digest) + _wire_bytes(b"ssh:")
    encoded = base64.b64encode(blob).decode("ascii")
    return f"sk-ssh-ed25519@openssh.com {encoded} {label}"


def _write_allowed_signers(path: Path, content: str, *, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _warning_codes(report: Mapping[str, Any]) -> list[str]:
    codes: list[str] = []
    for item in report["warnings"]:
        if isinstance(item, str):
            codes.append(item.split(":", 1)[0].strip())
        elif isinstance(item, Mapping) and isinstance(item.get("code"), str):
            codes.append(item["code"])
        else:
            raise AssertionError(f"unexpected warning entry: {item!r}")
    return codes


def _assert_no_private_key_leak(serialized: str, priv_path: Path) -> None:
    assert "BEGIN OPENSSH PRIVATE KEY" not in serialized
    assert "BEGIN RSA PRIVATE KEY" not in serialized
    assert "BEGIN EC PRIVATE KEY" not in serialized
    assert "BEGIN PRIVATE KEY" not in serialized
    body_lines = [
        line.strip()
        for line in priv_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    assert body_lines, "expected base64 body lines in generated private key"
    for body_line in body_lines:
        assert body_line not in serialized


def _sign_ticket(
    tmp_path: Path, priv_key: Path, ticket_bytes: bytes, *, name: str = "ticket"
) -> Path:
    ssh_keygen = shutil.which("ssh-keygen")
    assert ssh_keygen is not None, "ssh-keygen required for ticket signing"
    payload_path = tmp_path / f"{name}.json"
    payload_path.write_bytes(ticket_bytes)
    subprocess.run(
        [
            ssh_keygen,
            "-q",
            "-Y",
            "sign",
            "-f",
            str(priv_key),
            "-n",
            "memfw-candidate-review",
            str(payload_path),
        ],
        check=True,
    )
    return Path(f"{payload_path}.sig")


def _prepare_and_approve(
    runner: CliRunner,
    vault_root: Path,
    priv_key: Path,
    tmp_path: Path,
    *,
    cid: str,
    decision_id: str,
    reviewer: str = "operator-leo",
    tag: str = "run",
) -> Any:
    prep = runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(vault_root),
            "--action",
            "prepare-ticket",
            "--target-action",
            "approve",
            "--candidate-id",
            cid,
            "--decision-id",
            decision_id,
            "--reviewer",
            reviewer,
        ],
    )
    assert prep.exit_code == 0, prep.output
    sig_file = _sign_ticket(tmp_path, priv_key, prep.stdout.encode("utf-8"), name=tag)
    return runner.invoke(
        app,
        [
            "candidates-review",
            "-r",
            str(vault_root),
            "--action",
            "approve",
            "--candidate-id",
            cid,
            "--decision-id",
            decision_id,
            "--reviewer",
            reviewer,
            "--confirm-human",
            "--approval-sig",
            str(sig_file),
        ],
    )


def _resolve_warn_enabled(vault: Path | str) -> bool:
    from memfw.meta import resolve_signer_isolation_warn_enabled

    return resolve_signer_isolation_warn_enabled(vault)


def _audit_isolation(
    vault: Path | str,
    *,
    ssh_dir: Path | str | None = None,
    candidate_key_paths: Sequence[Path | str] | None = None,
    check_ssh_agent: bool = False,
) -> dict[str, Any]:
    from memfw.meta import audit_signer_key_isolation

    return audit_signer_key_isolation(
        vault,
        ssh_dir=ssh_dir,
        candidate_key_paths=candidate_key_paths,
        check_ssh_agent=check_ssh_agent,
    )


# ---------------------------------------------------------------------------
# 1. Contract & checklist verification
# ---------------------------------------------------------------------------


def test_contract_documents_signer_precondition_and_rollout_checklist() -> None:
    text = CONTRACT_PATH.read_text(encoding="utf-8")

    required_tokens = (
        "allowed_signers",
        "SSH_AUTH_SOCK",
        "no-touch-required",
        "prepare-ticket",
        "check-signer-isolation",
        "warn_signer_isolation",
        "MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION",
        "test ! -r",
        "ssh-add -L",
        "signer-isolation-audit/1",
        "resolve_signer_isolation_warn_enabled",
        "audit_signer_key_isolation",
        "身份边界",
        "伪造",
        "allowed_signers_not_configured",
        "allowed_signers_empty",
        "allowed_signers_writable_by_others",
        "signer_sk_no_touch_required",
        "signer_unencrypted_private_key_readable",
        "signer_private_key_readable_by_process",
        "signer_private_key_overly_permissive",
        "signer_key_exposed_in_ssh_agent",
    )
    for token in required_tokens:
        assert token in text, f"missing contract token: {token}"

    assert re.search(r"shadow[`'\s]*(?:->|→)[`'\s]*enforce", text), (
        "contract rollout checklist must describe shadow -> enforce progression"
    )


# ---------------------------------------------------------------------------
# 2. resolve_signer_isolation_warn_enabled (default-off & fail-closed)
# ---------------------------------------------------------------------------


def test_resolve_signer_isolation_warn_enabled_defaults_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    repo = _init_vault(tmp_path / "vault")

    assert _resolve_warn_enabled(repo.root) is False

    _set_review_config(repo, warn_signer_isolation=True)
    assert _resolve_warn_enabled(repo.root) is True

    _set_review_config(repo, warn_signer_isolation=False)
    assert _resolve_warn_enabled(repo.root) is False

    for truthy in ("1", "true", "yes", " True "):
        monkeypatch.setenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", truthy)
        assert _resolve_warn_enabled(repo.root) is True

    for falsy in ("0", "false", "no", "", "   "):
        monkeypatch.setenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", falsy)
        assert _resolve_warn_enabled(repo.root) is False


def test_resolve_signer_isolation_warn_enabled_fails_closed_on_invalid_or_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)

    for bad_yaml_val in ("yes", 1):
        repo = _init_vault(tmp_path / f"vault-bad-{type(bad_yaml_val).__name__}")
        _set_review_config(repo, warn_signer_isolation=bad_yaml_val)
        with pytest.raises(ValueError):
            _resolve_warn_enabled(repo.root)

    clean_repo = _init_vault(tmp_path / "vault-clean-env")
    monkeypatch.setenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", "strict")
    with pytest.raises(ValueError):
        _resolve_warn_enabled(clean_repo.root)

    _set_review_config(clean_repo, warn_signer_isolation=True)
    with pytest.raises(ValueError):
        _resolve_warn_enabled(clean_repo.root)

    monkeypatch.delenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", raising=False)
    sym_repo = _init_vault(tmp_path / "vault-sym")
    real_cfg = tmp_path / "real_vault.yaml"
    real_cfg.write_text("runtime:\n  review:\n    warn_signer_isolation: true\n", encoding="utf-8")
    sym_repo.config_path.unlink()
    sym_repo.config_path.symlink_to(real_cfg)
    with pytest.raises(StagingError):
        _resolve_warn_enabled(sym_repo.root)


# ---------------------------------------------------------------------------
# 3. audit_signer_key_isolation (synthetic tmp_path keys & mocked agent)
# ---------------------------------------------------------------------------


def test_audit_signer_key_isolation_clean_isolated_and_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    repo_unconf = _init_vault(tmp_path / "vault-unconf")
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    unconf = _audit_isolation(repo_unconf.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    assert unconf["schema"] == "signer-isolation-audit/1"
    assert unconf["ok"] is False
    assert unconf["configured"] is False
    assert "allowed_signers_not_configured" in _warning_codes(unconf)
    assert "details" in unconf

    # Clean isolated setup: trusted key generated in separate staging dir and private half removed
    _priv, _pub, trusted_pub_line = _generate_ssh_keypair(tmp_path / "ephemeral" / "signer_key")
    shutil.rmtree(tmp_path / "ephemeral")
    trust_dir = tmp_path / "trust"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    allowed_signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {trusted_pub_line}\n", mode=0o600
    )

    repo_clean = _init_vault(tmp_path / "vault-clean")
    _set_review_config(repo_clean, allowed_signers=allowed_signers)

    clean_empty = _audit_isolation(
        repo_clean.root, ssh_dir=ssh_empty, check_ssh_agent=False
    )
    assert clean_empty["schema"] == "signer-isolation-audit/1"
    assert clean_empty["ok"] is True
    assert clean_empty["warnings"] == []
    assert clean_empty["configured"] is True
    assert "details" in clean_empty

    # ssh_dir with an unrelated non-matching keypair remains clean
    ssh_unrelated = tmp_path / "ssh-unrelated"
    ssh_unrelated.mkdir(mode=0o700)
    os.chmod(ssh_unrelated, 0o700)
    unrel_priv, _unrel_pub, _ = _generate_ssh_keypair(
        ssh_unrelated / "id_ed25519_unrelated", principal="other-key"
    )
    os.chmod(unrel_priv, 0o600)

    clean_non_match = _audit_isolation(
        repo_clean.root, ssh_dir=ssh_unrelated, check_ssh_agent=False
    )
    assert clean_non_match["schema"] == "signer-isolation-audit/1"
    assert clean_non_match["ok"] is True
    assert clean_non_match["warnings"] == []
    assert clean_non_match["configured"] is True


def test_audit_signer_key_isolation_allowed_signers_content_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    trust_dir = tmp_path / "trust"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)

    # Empty and comment-only allowed_signers
    for label, text in (("empty", ""), ("comments", "# header comment\n\n  # indented comment\n")):
        signers_file = _write_allowed_signers(
            trust_dir / f"allowed_{label}", text, mode=0o600
        )
        repo = _init_vault(tmp_path / f"vault-{label}")
        _set_review_config(repo, allowed_signers=signers_file)
        report = _audit_isolation(repo.root, ssh_dir=ssh_empty, check_ssh_agent=False)
        assert report["configured"] is True
        assert "allowed_signers_empty" in _warning_codes(report)

    # Group/world-writable allowed_signers vs 0o644 / 0o600
    _priv, _pub, pub_line = _generate_ssh_keypair(tmp_path / "ephemeral" / "perm_key")
    shutil.rmtree(tmp_path / "ephemeral")
    perm_signers = _write_allowed_signers(
        trust_dir / "allowed_perm", f"operator-leo {pub_line}\n", mode=0o600
    )
    repo_perm = _init_vault(tmp_path / "vault-perm")
    _set_review_config(repo_perm, allowed_signers=perm_signers)

    for bad_mode in (0o666, 0o664):
        os.chmod(perm_signers, bad_mode)
        bad_report = _audit_isolation(
            repo_perm.root, ssh_dir=ssh_empty, check_ssh_agent=False
        )
        assert "allowed_signers_writable_by_others" in _warning_codes(bad_report)

    for safe_mode in (0o644, 0o600):
        os.chmod(perm_signers, safe_mode)
        safe_report = _audit_isolation(
            repo_perm.root, ssh_dir=ssh_empty, check_ssh_agent=False
        )
        assert safe_report["ok"] is True
        assert "allowed_signers_writable_by_others" not in _warning_codes(safe_report)

    # sk-* key with vs without no-touch-required
    sk_pub = _synthetic_sk_pubkey_line()
    sk_signers = _write_allowed_signers(
        trust_dir / "allowed_sk",
        f"operator-leo no-touch-required {sk_pub}\n",
        mode=0o600,
    )
    repo_sk = _init_vault(tmp_path / "vault-sk")
    _set_review_config(repo_sk, allowed_signers=sk_signers)
    sk_bad = _audit_isolation(repo_sk.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    assert sk_bad["ok"] is False
    assert "signer_sk_no_touch_required" in _warning_codes(sk_bad)

    _write_allowed_signers(sk_signers, f"operator-leo {sk_pub}\n", mode=0o600)
    sk_ok = _audit_isolation(repo_sk.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    assert sk_ok["ok"] is True
    assert sk_ok["warnings"] == []


def test_audit_signer_key_isolation_detects_colocated_and_ssh_dir_unencrypted_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    # Case A: unencrypted private key co-located in allowed_signers.parent
    coloc_dir = tmp_path / "colocated_trust"
    coloc_dir.mkdir(mode=0o700)
    os.chmod(coloc_dir, 0o700)
    coloc_priv, _coloc_pub, coloc_pub_line = _generate_ssh_keypair(coloc_dir / "id_ed25519")
    coloc_signers = _write_allowed_signers(
        coloc_dir / "allowed_signers", f"operator-leo {coloc_pub_line}\n", mode=0o600
    )
    repo_coloc = _init_vault(tmp_path / "vault-coloc")
    _set_review_config(repo_coloc, allowed_signers=coloc_signers)

    os.chmod(coloc_priv, 0o600)
    rep_600 = _audit_isolation(repo_coloc.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    codes_600 = _warning_codes(rep_600)
    assert rep_600["ok"] is False
    assert "signer_unencrypted_private_key_readable" in codes_600
    assert "signer_private_key_overly_permissive" not in codes_600
    _assert_no_private_key_leak(json.dumps(rep_600), coloc_priv)

    os.chmod(coloc_priv, 0o644)
    rep_644 = _audit_isolation(repo_coloc.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    codes_644 = _warning_codes(rep_644)
    assert rep_644["ok"] is False
    assert "signer_unencrypted_private_key_readable" in codes_644
    assert "signer_private_key_overly_permissive" in codes_644
    _assert_no_private_key_leak(json.dumps(rep_644), coloc_priv)

    # Case B: unencrypted private key matched via .pub in ssh_dir
    ssh_dir = tmp_path / "ssh-dir"
    ssh_dir.mkdir(mode=0o700)
    os.chmod(ssh_dir, 0o700)
    ssh_priv, _ssh_pub, ssh_pub_line = _generate_ssh_keypair(ssh_dir / "custom_reviewer_key")
    sep_trust = tmp_path / "sep_trust"
    sep_trust.mkdir(mode=0o700)
    os.chmod(sep_trust, 0o700)
    sep_signers = _write_allowed_signers(
        sep_trust / "allowed_signers", f"operator-leo {ssh_pub_line}\n", mode=0o600
    )
    repo_ssh = _init_vault(tmp_path / "vault-ssh")
    _set_review_config(repo_ssh, allowed_signers=sep_signers)

    os.chmod(ssh_priv, 0o600)
    rep_ssh_600 = _audit_isolation(repo_ssh.root, ssh_dir=ssh_dir, check_ssh_agent=False)
    codes_ssh_600 = _warning_codes(rep_ssh_600)
    assert rep_ssh_600["ok"] is False
    assert "signer_unencrypted_private_key_readable" in codes_ssh_600
    assert "signer_private_key_overly_permissive" not in codes_ssh_600
    _assert_no_private_key_leak(json.dumps(rep_ssh_600), ssh_priv)

    os.chmod(ssh_priv, 0o644)
    rep_ssh_644 = _audit_isolation(repo_ssh.root, ssh_dir=ssh_dir, check_ssh_agent=False)
    codes_ssh_644 = _warning_codes(rep_ssh_644)
    assert rep_ssh_644["ok"] is False
    assert "signer_unencrypted_private_key_readable" in codes_ssh_644
    assert "signer_private_key_overly_permissive" in codes_ssh_644
    _assert_no_private_key_leak(json.dumps(rep_ssh_644), ssh_priv)


def test_audit_signer_key_isolation_passphrase_protected_readable_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_dir = tmp_path / "ssh-enc"
    ssh_dir.mkdir(mode=0o700)
    os.chmod(ssh_dir, 0o700)

    enc_priv, _enc_pub, enc_pub_line = _generate_ssh_keypair(
        ssh_dir / "id_ed25519_enc", passphrase="passphrase-test"
    )
    os.chmod(enc_priv, 0o600)

    trust_dir = tmp_path / "trust-enc"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {enc_pub_line}\n", mode=0o600
    )

    repo = _init_vault(tmp_path / "vault-enc")
    _set_review_config(repo, allowed_signers=signers)

    report = _audit_isolation(repo.root, ssh_dir=ssh_dir, check_ssh_agent=False)
    codes = _warning_codes(report)
    assert report["ok"] is False
    assert "signer_private_key_readable_by_process" in codes
    assert "signer_unencrypted_private_key_readable" not in codes
    _assert_no_private_key_leak(json.dumps(report), enc_priv)


def test_audit_signer_key_isolation_explicit_candidate_paths_and_unreadable_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    custom_dir = tmp_path / "custom-keys"
    custom_dir.mkdir(mode=0o700)
    os.chmod(custom_dir, 0o700)
    priv_key, _pub_key, pub_line = _generate_ssh_keypair(custom_dir / "custom_signer")
    os.chmod(priv_key, 0o600)

    trust_dir = tmp_path / "trust-explicit"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )
    repo = _init_vault(tmp_path / "vault-explicit")
    _set_review_config(repo, allowed_signers=signers)

    found = _audit_isolation(
        repo.root,
        ssh_dir=ssh_empty,
        candidate_key_paths=[priv_key],
        check_ssh_agent=False,
    )
    assert found["ok"] is False
    assert "signer_unencrypted_private_key_readable" in _warning_codes(found)
    _assert_no_private_key_leak(json.dumps(found), priv_key)

    if os.geteuid() == 0:
        pytest.skip("root bypasses 0o000 file permissions")

    # 0o000 unreadable key in ssh_dir (with readable .pub) & explicit candidate_key_paths
    ssh_perm = tmp_path / "ssh-perm"
    ssh_perm.mkdir(mode=0o700)
    os.chmod(ssh_perm, 0o700)
    ssh_priv, ssh_pub, ssh_pub_line = _generate_ssh_keypair(ssh_perm / "isolated_key")
    _write_allowed_signers(signers, f"operator-leo {ssh_pub_line}\n", mode=0o600)
    os.chmod(ssh_pub, 0o644)
    os.chmod(ssh_priv, 0o000)
    try:
        unreadable = _audit_isolation(
            repo.root,
            ssh_dir=ssh_perm,
            candidate_key_paths=[ssh_priv],
            check_ssh_agent=False,
        )
        assert unreadable["ok"] is True
        assert unreadable["warnings"] == []
    finally:
        os.chmod(ssh_priv, 0o600)


def test_audit_signer_key_isolation_ignores_symlinks_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    os.chmod(outside_dir, 0o700)
    outside_priv, outside_pub, pub_line = _generate_ssh_keypair(outside_dir / "id_ed25519")
    os.chmod(outside_priv, 0o600)
    outside_signers = _write_allowed_signers(
        outside_dir / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )

    # 1. Symlinked private key & symlinked .pub inside ssh_dir pointing outside
    ssh_dir = tmp_path / "ssh-symlinks"
    ssh_dir.mkdir(mode=0o700)
    os.chmod(ssh_dir, 0o700)
    (ssh_dir / "id_ed25519").symlink_to(outside_priv)
    (ssh_dir / "alias.pub").symlink_to(outside_pub)

    real_trust = tmp_path / "real_trust"
    real_trust.mkdir(mode=0o700)
    os.chmod(real_trust, 0o700)
    real_signers = _write_allowed_signers(
        real_trust / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )
    repo_ssh_sym = _init_vault(tmp_path / "vault-ssh-sym")
    _set_review_config(repo_ssh_sym, allowed_signers=real_signers)

    rep_ssh_sym = _audit_isolation(
        repo_ssh_sym.root, ssh_dir=ssh_dir, check_ssh_agent=False
    )
    assert rep_ssh_sym["schema"] == "signer-isolation-audit/1"
    assert rep_ssh_sym["ok"] is True
    assert rep_ssh_sym["warnings"] == []

    # 2. Symlinked allowed_signers.parent pointing outside (where outside_priv resides).
    #    write-gate-wiring-v1 §4.5 Option A item 1 (line 161): the trust root must
    #    never be resolved through a symlink or a symlinked parent; §4.7 (line 213)
    #    treats a symlinked trust root as fail-closed.  So the audit must not
    #    certify this configuration as ok: it either refuses (raises) or reports
    #    ok is False with at least one warning.  The contract does not fix which.
    sym_trust_parent = tmp_path / "sym_trust_parent"
    sym_trust_parent.symlink_to(outside_dir)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)
    repo_parent_sym = _init_vault(tmp_path / "vault-parent-sym")
    _set_review_config(repo_parent_sym, allowed_signers=sym_trust_parent / "allowed_signers")

    try:
        rep_parent_sym = _audit_isolation(
            repo_parent_sym.root,
            ssh_dir=ssh_empty,
            candidate_key_paths=[ssh_dir / "id_ed25519"],
            check_ssh_agent=False,
        )
    except (TypeError, AttributeError, NameError, KeyError):
        raise
    except Exception:
        pass
    else:
        assert rep_parent_sym["schema"] == "signer-isolation-audit/1"
        assert rep_parent_sym["ok"] is False
        assert rep_parent_sym["warnings"] != []
    assert outside_signers.is_file()


def test_audit_signer_key_isolation_ssh_agent_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    _priv, _pub, ed_pub_line = _generate_ssh_keypair(tmp_path / "ephemeral" / "agent_key")
    shutil.rmtree(tmp_path / "ephemeral")
    trust_dir = tmp_path / "trust-agent"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {ed_pub_line}\n", mode=0o600
    )
    repo = _init_vault(tmp_path / "vault-agent")
    _set_review_config(repo, allowed_signers=signers)

    real_run = subprocess.run
    agent_outputs: list[str] = [f"{ed_pub_line}\n"]
    ssh_add_calls: list[list[str]] = []

    def _fake_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if isinstance(cmd, (list, tuple)) and cmd and Path(str(cmd[0])).name == "ssh-add":
            ssh_add_calls.append([str(part) for part in cmd])
            stdout_text = agent_outputs[0]
            use_text = bool(
                kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding")
            )
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=stdout_text if use_text else stdout_text.encode("utf-8"),
                stderr="" if use_text else b"",
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/fake-agent.sock")
    monkeypatch.setattr(subprocess, "run", _fake_run)

    # check_ssh_agent=False must not invoke ssh-add
    no_agent = _audit_isolation(repo.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    assert no_agent["ok"] is True
    assert ssh_add_calls == []

    # Matching software ssh-ed25519 key in ssh-agent warns
    exposed = _audit_isolation(repo.root, ssh_dir=ssh_empty, check_ssh_agent=True)
    assert len(ssh_add_calls) == 1
    assert exposed["ok"] is False
    assert "signer_key_exposed_in_ssh_agent" in _warning_codes(exposed)

    # Hardware sk-ssh-ed25519@openssh.com key (without no-touch-required) does NOT warn
    sk_pub_line = _synthetic_sk_pubkey_line(label="hw-token")
    _write_allowed_signers(signers, f"operator-leo {sk_pub_line}\n", mode=0o600)
    agent_outputs[0] = f"{sk_pub_line}\n"
    hw_ok = _audit_isolation(repo.root, ssh_dir=ssh_empty, check_ssh_agent=True)
    assert hw_ok["ok"] is True
    assert "signer_key_exposed_in_ssh_agent" not in _warning_codes(hw_ok)
    assert hw_ok["warnings"] == []


# ---------------------------------------------------------------------------
# 4. CLI memfw candidates-review behavior
# ---------------------------------------------------------------------------


def test_cli_candidates_review_default_is_byte_identical_even_with_colocated_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    runner = CliRunner()

    # Vault 1: isolated private key (outside allowed_signers.parent and outside ~/.ssh)
    iso_repo = _init_vault(tmp_path / "vault-iso")
    iso_priv, _iso_pub, iso_pub_line = _generate_ssh_keypair(tmp_path / "iso-keys" / "signer")
    iso_trust = tmp_path / "iso-trust"
    iso_trust.mkdir(mode=0o700)
    os.chmod(iso_trust, 0o700)
    iso_signers = _write_allowed_signers(
        iso_trust / "allowed_signers", f"operator-leo {iso_pub_line}\n", mode=0o600
    )
    _set_review_config(iso_repo, allowed_signers=iso_signers)
    iso_staged = stage_remember(
        iso_repo.root,
        iso_repo,
        "synthetic default invariant body",
        "Default Invariant Title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    iso_cid = Path(iso_staged["staged_candidate"]).stem
    res_iso = _prepare_and_approve(
        runner,
        iso_repo.root,
        iso_priv,
        tmp_path,
        cid=iso_cid,
        decision_id="dec-default-cmp",
        tag="iso",
    )
    assert res_iso.exit_code == 0, (res_iso.stdout, res_iso.stderr)

    # Vault 2: unencrypted private key co-located in allowed_signers.parent (default warn off)
    coloc_repo = _init_vault(tmp_path / "vault-coloc")
    coloc_trust = tmp_path / "coloc-trust"
    coloc_trust.mkdir(mode=0o700)
    os.chmod(coloc_trust, 0o700)
    coloc_priv, _coloc_pub, coloc_pub_line = _generate_ssh_keypair(coloc_trust / "id_ed25519")
    os.chmod(coloc_priv, 0o600)
    coloc_signers = _write_allowed_signers(
        coloc_trust / "allowed_signers", f"operator-leo {coloc_pub_line}\n", mode=0o600
    )
    _set_review_config(coloc_repo, allowed_signers=coloc_signers)
    coloc_staged = stage_remember(
        coloc_repo.root,
        coloc_repo,
        "synthetic default invariant body",
        "Default Invariant Title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    coloc_cid = Path(coloc_staged["staged_candidate"]).stem
    res_coloc = _prepare_and_approve(
        runner,
        coloc_repo.root,
        coloc_priv,
        tmp_path,
        cid=coloc_cid,
        decision_id="dec-default-cmp",
        tag="coloc",
    )
    assert res_coloc.exit_code == 0, (res_coloc.stdout, res_coloc.stderr)

    assert res_coloc.stderr == res_iso.stderr == ""
    assert "signer_" not in res_coloc.stderr
    assert "signer_unencrypted_private_key_readable" not in res_coloc.stdout
    assert "signer_private_key_" not in res_coloc.stdout

    iso_json = json.loads(res_iso.stdout)
    coloc_json = json.loads(res_coloc.stdout)
    assert set(coloc_json.keys()) == set(iso_json.keys())
    assert coloc_json["schema"] == iso_json["schema"] == "candidate-review-decision/1"
    assert coloc_json["action"] == iso_json["action"] == "approve"
    assert coloc_json["count"] == iso_json["count"] == 1
    assert coloc_json["authority"] is False
    assert coloc_json["dry_run"] is False
    assert len(coloc_json["processed"]) == len(iso_json["processed"]) == 1
    assert set(coloc_json["processed"][0].keys()) == set(iso_json["processed"][0].keys())
    assert coloc_json["processed"][0]["proof_kind"] == iso_json["processed"][0]["proof_kind"]
    assert (
        coloc_json["processed"][0]["signer_principal"]
        == iso_json["processed"][0]["signer_principal"]
        == "operator-leo"
    )


@pytest.mark.parametrize("via", ("yaml", "env"))
def test_cli_candidates_review_opt_in_warns_on_stderr_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    runner = CliRunner()

    repo = _init_vault(tmp_path / f"vault-{via}")
    trust_dir = tmp_path / f"trust-{via}"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    priv_key, _pub_key, pub_line = _generate_ssh_keypair(trust_dir / "id_ed25519")
    os.chmod(priv_key, 0o600)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )

    if via == "yaml":
        _set_review_config(repo, allowed_signers=signers, warn_signer_isolation=True)
    else:
        _set_review_config(repo, allowed_signers=signers)
        monkeypatch.setenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", "1")

    staged = stage_remember(
        repo.root,
        repo,
        "synthetic opt-in warn body",
        "Opt-in Warn Title",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    orig_path = repo.root / staged["staged_candidate"]
    cid = orig_path.stem

    res = _prepare_and_approve(
        runner,
        repo.root,
        priv_key,
        tmp_path,
        cid=cid,
        decision_id=f"dec-warn-{via}",
        tag=f"warn-{via}",
    )
    assert res.exit_code == 0, (res.stdout, res.stderr)

    payload = json.loads(res.stdout)
    assert payload["schema"] == "candidate-review-decision/1"
    assert payload["count"] == 1
    assert payload["authority"] is False
    dest_path = repo.root / payload["processed"][0]["dest_path"]
    assert dest_path.is_file()
    assert not orig_path.exists()

    assert "signer_unencrypted_private_key_readable" in res.stderr
    _assert_no_private_key_leak(res.stdout, priv_key)
    _assert_no_private_key_leak(res.stderr, priv_key)


def test_cli_candidates_review_check_signer_isolation_readonly_under_agent_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    runner = CliRunner()

    # Clean vault with staged candidate
    repo = _init_vault(tmp_path / "vault-check")
    staged = stage_remember(
        repo.root,
        repo,
        "synthetic staged candidate must remain untouched",
        "Untouched Candidate",
        tenant="",
        embedder=None,
        tags=None,
        related=None,
    )
    cand_path = repo.root / staged["staged_candidate"]
    cand_bytes_before = cand_path.read_bytes()

    trust_dir = tmp_path / "trust-check"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    _priv, _pub, pub_line = _generate_ssh_keypair(tmp_path / "ephemeral-check" / "signer")
    shutil.rmtree(tmp_path / "ephemeral-check")
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )
    _set_review_config(repo, allowed_signers=signers)

    monkeypatch.setenv("MEMFW_ACTOR", "agent")
    monkeypatch.setenv("MEMFW_APP", "codex")

    clean_res = runner.invoke(
        app,
        ["candidates-review", "-r", str(repo.root), "--action", "check-signer-isolation"],
    )
    assert clean_res.exit_code == 0, (clean_res.stdout, clean_res.stderr)
    clean_data = json.loads(clean_res.stdout)
    assert clean_data["schema"] == "signer-isolation-audit/1"
    assert clean_data["ok"] is True
    assert clean_data["warnings"] == []
    assert "details" in clean_data
    assert cand_path.read_bytes() == cand_bytes_before
    assert not (repo.root / "_candidates" / "approved").exists()
    assert not (repo.root / "_candidates" / "rejected").exists()
    assert not (repo.root / "_candidates" / "review-audit.jsonl").exists()

    # Co-located unencrypted key still exits 0 and emits audit JSON without touching candidates
    exposed_priv, _exposed_pub, exposed_pub_line = _generate_ssh_keypair(trust_dir / "id_ed25519")
    os.chmod(exposed_priv, 0o600)
    _write_allowed_signers(signers, f"operator-leo {exposed_pub_line}\n", mode=0o600)

    warn_res = runner.invoke(
        app,
        ["candidates-review", "-r", str(repo.root), "--action", "check-signer-isolation"],
    )
    assert warn_res.exit_code == 0, (warn_res.stdout, warn_res.stderr)
    warn_data = json.loads(warn_res.stdout)
    assert warn_data["schema"] == "signer-isolation-audit/1"
    assert warn_data["ok"] is False
    assert "signer_unencrypted_private_key_readable" in _warning_codes(warn_data)
    assert "details" in warn_data
    _assert_no_private_key_leak(warn_res.stdout, exposed_priv)
    _assert_no_private_key_leak(warn_res.stderr, exposed_priv)
    assert cand_path.read_bytes() == cand_bytes_before
    assert not (repo.root / "_candidates" / "approved").exists()
    assert not (repo.root / "_candidates" / "rejected").exists()
    assert not (repo.root / "_candidates" / "review-audit.jsonl").exists()


# ---------------------------------------------------------------------------
# 5. Adversarial regression tests for parent perms, FIFOs, symlinks, quoting
# ---------------------------------------------------------------------------


def test_audit_signer_key_isolation_parent_and_ssh_dir_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    _priv, _pub, pub_line = _generate_ssh_keypair(tmp_path / "ephemeral-perm" / "signer")
    shutil.rmtree(tmp_path / "ephemeral-perm")

    trust_dir = tmp_path / "trust-parent-perm"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )
    repo = _init_vault(tmp_path / "vault-parent-perm")
    _set_review_config(repo, allowed_signers=signers)

    os.chmod(trust_dir, 0o777)
    try:
        bad_parent = _audit_isolation(repo.root, ssh_dir=ssh_empty, check_ssh_agent=False)
        assert bad_parent["ok"] is False
        assert "allowed_signers_writable_by_others" in _warning_codes(bad_parent)
    finally:
        os.chmod(trust_dir, 0o700)

    restored = _audit_isolation(repo.root, ssh_dir=ssh_empty, check_ssh_agent=False)
    assert restored["ok"] is True
    assert restored["warnings"] == []

    ssh_perm_dir = tmp_path / "ssh-permissive"
    ssh_perm_dir.mkdir(mode=0o755)
    os.chmod(ssh_perm_dir, 0o755)
    ssh_priv, _ssh_pub, ssh_pub_line = _generate_ssh_keypair(ssh_perm_dir / "id_ed25519")
    os.chmod(ssh_priv, 0o600)
    _write_allowed_signers(signers, f"operator-leo {ssh_pub_line}\n", mode=0o600)

    bad_ssh_dir = _audit_isolation(repo.root, ssh_dir=ssh_perm_dir, check_ssh_agent=False)
    assert bad_ssh_dir["ok"] is False
    assert "signer_private_key_overly_permissive" in _warning_codes(bad_ssh_dir)
    _assert_no_private_key_leak(json.dumps(bad_ssh_dir), ssh_priv)

    os.chmod(ssh_perm_dir, 0o700)
    fixed_ssh_dir = _audit_isolation(repo.root, ssh_dir=ssh_perm_dir, check_ssh_agent=False)
    assert fixed_ssh_dir["ok"] is False
    assert "signer_unencrypted_private_key_readable" in _warning_codes(fixed_ssh_dir)
    assert "signer_private_key_overly_permissive" not in _warning_codes(fixed_ssh_dir)


def test_audit_and_warn_enabled_reject_fifos_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo is required for FIFO regression tests")
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    # 1. FIFO at vault.yaml -> resolve_signer_isolation_warn_enabled fails closed immediately
    repo_cfg_fifo = _init_vault(tmp_path / "vault-cfg-fifo")
    repo_cfg_fifo.config_path.unlink()
    os.mkfifo(repo_cfg_fifo.config_path)
    t0 = time.monotonic()
    with pytest.raises(StagingError):
        resolve_signer_isolation_warn_enabled(repo_cfg_fifo.root)
    assert time.monotonic() - t0 < 1.0

    # 2. FIFO at allowed_signers -> resolve_review_allowed_signers & audit_signer_key_isolation fail
    trust_fifo = tmp_path / "trust-fifo"
    trust_fifo.mkdir(mode=0o700)
    os.chmod(trust_fifo, 0o700)
    signers_fifo = trust_fifo / "allowed_signers"
    os.mkfifo(signers_fifo)
    repo_signers_fifo = _init_vault(tmp_path / "vault-signers-fifo")
    _set_review_config(repo_signers_fifo, allowed_signers=signers_fifo)

    t0 = time.monotonic()
    with pytest.raises(StagingError):
        resolve_review_allowed_signers(repo_signers_fifo.root)
    assert time.monotonic() - t0 < 1.0

    t0 = time.monotonic()
    with pytest.raises(StagingError):
        audit_signer_key_isolation(
            repo_signers_fifo.root, ssh_dir=ssh_empty, check_ssh_agent=False
        )
    assert time.monotonic() - t0 < 1.0

    # 3. FIFOs at candidate_key_paths and inside allowed_signers.parent / ssh_dir are ignored
    _priv, _pub, pub_line = _generate_ssh_keypair(tmp_path / "ephemeral-fifo" / "signer")
    shutil.rmtree(tmp_path / "ephemeral-fifo")
    clean_trust = tmp_path / "trust-clean-fifo"
    clean_trust.mkdir(mode=0o700)
    os.chmod(clean_trust, 0o700)
    clean_signers = _write_allowed_signers(
        clean_trust / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )
    os.mkfifo(clean_trust / "coloc_fifo")

    ssh_fifo_dir = tmp_path / "ssh-fifo"
    ssh_fifo_dir.mkdir(mode=0o700)
    os.chmod(ssh_fifo_dir, 0o700)
    os.mkfifo(ssh_fifo_dir / "pub_fifo.pub")
    matched_pub = ssh_fifo_dir / "matched_fifo.pub"
    matched_pub.write_text(f"{pub_line}\n", encoding="utf-8")
    os.chmod(matched_pub, 0o600)
    os.mkfifo(ssh_fifo_dir / "matched_fifo")

    cand_fifo_dir = tmp_path / "cand-fifo-dir"
    cand_fifo_dir.mkdir(mode=0o700)
    os.chmod(cand_fifo_dir, 0o700)
    cand_fifo = cand_fifo_dir / "id_ed25519_fifo"
    os.mkfifo(cand_fifo)

    repo_clean = _init_vault(tmp_path / "vault-fifo-ignored")
    _set_review_config(repo_clean, allowed_signers=clean_signers)

    t0 = time.monotonic()
    fifo_report = audit_signer_key_isolation(
        repo_clean.root,
        ssh_dir=ssh_fifo_dir,
        candidate_key_paths=[cand_fifo],
        check_ssh_agent=False,
    )
    assert time.monotonic() - t0 < 1.0
    assert fifo_report["schema"] == "signer-isolation-audit/1"
    assert fifo_report["ok"] is True
    assert fifo_report["warnings"] == []
    assert fifo_report["details"]["inspected_key_files"] == 0


def test_audit_signer_key_isolation_rejects_grandparent_symlinks_and_dotdot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    outside_dir = tmp_path / "outside"
    outside_sub = outside_dir / "sub"
    outside_sub.mkdir(parents=True, mode=0o700)
    os.chmod(outside_dir, 0o700)
    os.chmod(outside_sub, 0o700)
    outside_priv, _outside_pub, pub_line = _generate_ssh_keypair(outside_sub / "id_ed25519")
    os.chmod(outside_priv, 0o600)

    trust_dir = tmp_path / "trust-gp-dotdot"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers", f"operator-leo {pub_line}\n", mode=0o600
    )
    repo = _init_vault(tmp_path / "vault-gp-dotdot")
    _set_review_config(repo, allowed_signers=signers)

    # Sanity check: real direct path does trigger unencrypted readable warning
    direct = _audit_isolation(
        repo.root,
        ssh_dir=outside_sub,
        candidate_key_paths=[outside_priv],
        check_ssh_agent=False,
    )
    assert direct["ok"] is False
    assert "signer_unencrypted_private_key_readable" in _warning_codes(direct)

    # 1. Grandparent symlink gp_sym -> outside_dir
    gp_sym = tmp_path / "gp_sym"
    gp_sym.symlink_to(outside_dir)
    gp_ssh_dir = gp_sym / "sub"
    gp_key_path = gp_ssh_dir / "id_ed25519"
    assert not gp_ssh_dir.is_symlink()
    assert not gp_key_path.parent.is_symlink()
    assert gp_key_path.exists()

    gp_cases: tuple[tuple[Path, list[Path] | None], ...] = (
        (ssh_empty, [gp_key_path]),
        (gp_ssh_dir, None),
        (gp_ssh_dir, [gp_key_path]),
    )
    for test_ssh_dir, test_cand_paths in gp_cases:
        gp_report = _audit_isolation(
            repo.root,
            ssh_dir=test_ssh_dir,
            candidate_key_paths=test_cand_paths,
            check_ssh_agent=False,
        )
        assert gp_report["schema"] == "signer-isolation-audit/1"
        assert gp_report["ok"] is True
        assert gp_report["warnings"] == []
        assert gp_report["details"]["inspected_key_files"] == 0

    # 2. Traversal via '..' after a symlink: holder/link/../outside/sub/id_ed25519
    other_dir = tmp_path / "other"
    other_dir.mkdir(mode=0o700)
    os.chmod(other_dir, 0o700)
    holder = tmp_path / "holder"
    holder.mkdir(mode=0o700)
    os.chmod(holder, 0o700)
    (holder / "link").symlink_to(other_dir)

    dd_ssh_dir = holder / "link" / ".." / "outside" / "sub"
    dd_key_path = dd_ssh_dir / "id_ed25519"
    assert dd_key_path.exists()

    dd_cases: tuple[tuple[Path, list[Path] | None], ...] = (
        (ssh_empty, [dd_key_path]),
        (dd_ssh_dir, None),
        (dd_ssh_dir, [dd_key_path]),
    )
    for test_ssh_dir, test_cand_paths in dd_cases:
        dd_report = _audit_isolation(
            repo.root,
            ssh_dir=test_ssh_dir,
            candidate_key_paths=test_cand_paths,
            check_ssh_agent=False,
        )
        assert dd_report["schema"] == "signer-isolation-audit/1"
        assert dd_report["ok"] is True
        assert dd_report["warnings"] == []
        assert dd_report["details"]["inspected_key_files"] == 0


def test_audit_signer_key_isolation_unknown_tilde_and_quoted_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    sk_pub = _synthetic_sk_pubkey_line(label="quoted-opt-sk")
    trust_dir = tmp_path / "trust-tilde-quoted"
    trust_dir.mkdir(mode=0o700)
    os.chmod(trust_dir, 0o700)
    signers = _write_allowed_signers(
        trust_dir / "allowed_signers",
        f'operator-leo namespaces="foo,no-touch-required" {sk_pub}\n',
        mode=0o600,
    )
    repo = _init_vault(tmp_path / "vault-tilde-quoted")
    _set_review_config(repo, allowed_signers=signers)

    tilde_report = _audit_isolation(
        repo.root,
        ssh_dir=ssh_empty,
        candidate_key_paths=["~nonexistent_user_check_999/k"],
        check_ssh_agent=False,
    )
    assert tilde_report["schema"] == "signer-isolation-audit/1"
    assert tilde_report["ok"] is True
    assert tilde_report["warnings"] == []
    assert "signer_sk_no_touch_required" not in _warning_codes(tilde_report)

    _write_allowed_signers(
        signers,
        f'operator-leo namespaces="foo",no-touch-required {sk_pub}\n',
        mode=0o600,
    )
    unquoted_report = _audit_isolation(
        repo.root,
        ssh_dir=ssh_empty,
        check_ssh_agent=False,
    )
    assert unquoted_report["schema"] == "signer-isolation-audit/1"
    assert unquoted_report["ok"] is False
    assert "signer_sk_no_touch_required" in _warning_codes(unquoted_report)


def test_audit_signer_key_isolation_non_symlink_dotdot_and_nul_basename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    ssh_empty = tmp_path / "ssh-empty"
    ssh_empty.mkdir(mode=0o700)
    os.chmod(ssh_empty, 0o700)

    # 1. vault.yaml with relative '../trust_rel/allowed_signers' on a 0o777 dir with co-located key
    trust_rel = tmp_path / "trust_rel"
    trust_rel.mkdir(mode=0o700)
    priv_rel, _pub_rel, pub_line_rel = _generate_ssh_keypair(trust_rel / "id_ed25519")
    os.chmod(priv_rel, 0o600)
    signers_rel = _write_allowed_signers(
        trust_rel / "allowed_signers", f"operator-leo {pub_line_rel}\n", mode=0o600
    )
    assert signers_rel.is_file()
    os.chmod(trust_rel, 0o777)

    vault_rel = _init_vault(tmp_path / "vault_rel")
    _set_review_config(vault_rel, allowed_signers="../trust_rel/allowed_signers")

    try:
        rel_report = _audit_isolation(vault_rel.root, ssh_dir=ssh_empty, check_ssh_agent=False)
        rel_codes = _warning_codes(rel_report)
        assert rel_report["ok"] is False
        assert "allowed_signers_writable_by_others" in rel_codes
        assert "signer_unencrypted_private_key_readable" in rel_codes
        _assert_no_private_key_leak(json.dumps(rel_report), priv_rel)

        # CLI --action check-signer-isolation must catch it identically too
        cli_runner = CliRunner()
        cli_rel = cli_runner.invoke(
            app,
            ["candidates-review", "-r", str(vault_rel.root), "--action", "check-signer-isolation"],
        )
        assert cli_rel.exit_code == 0, (cli_rel.stdout, cli_rel.stderr)
        cli_data = json.loads(cli_rel.stdout)
        assert cli_data["ok"] is False
        assert "allowed_signers_writable_by_others" in _warning_codes(cli_data)
        assert "signer_unencrypted_private_key_readable" in _warning_codes(cli_data)
    finally:
        os.chmod(trust_rel, 0o700)

    # 2. Sibling cwd with '../myvault' in Python API also audits allowed_signers.parent safely
    sibling_dir = tmp_path / "sibling_cwd"
    sibling_dir.mkdir(mode=0o700)
    os.chmod(sibling_dir, 0o700)
    vault_sib = _init_vault(tmp_path / "myvault")
    sib_trust = vault_sib.root / "trust"
    sib_trust.mkdir(mode=0o700)
    priv_sib, _pub_sib, pub_line_sib = _generate_ssh_keypair(sib_trust / "id_ed25519")
    os.chmod(priv_sib, 0o600)
    _write_allowed_signers(
        sib_trust / "allowed_signers", f"operator-leo {pub_line_sib}\n", mode=0o600
    )
    _set_review_config(vault_sib, allowed_signers="trust/allowed_signers")
    os.chmod(sib_trust, 0o777)
    try:
        monkeypatch.chdir(sibling_dir)
        sib_report = _audit_isolation(Path("../myvault"), ssh_dir=ssh_empty, check_ssh_agent=False)
        sib_codes = _warning_codes(sib_report)
        assert sib_report["ok"] is False
        assert "allowed_signers_writable_by_others" in sib_codes
        assert "signer_unencrypted_private_key_readable" in sib_codes
    finally:
        os.chmod(sib_trust, 0o700)

    # 3. Embedded NUL in candidate_key_paths basename must skip cleanly without ValueError
    nul_report = _audit_isolation(
        vault_sib.root,
        ssh_dir=ssh_empty,
        candidate_key_paths=[str(trust_rel / "k\x00bad")],
        check_ssh_agent=False,
    )
    assert isinstance(nul_report["ok"], bool)
    assert "allowed_signers_writable_by_others" not in _warning_codes(nul_report)


