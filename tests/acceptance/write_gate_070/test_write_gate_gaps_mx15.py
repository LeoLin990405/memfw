"""MX15 gap-filling acceptance tests for the 0.7.0 write gate (black box).

Companion to ``test_write_gate_shadow.py`` in the same directory, which is not
modified.  This file only covers what that suite leaves out:

* ``write-gate-wiring-v1.md`` §1 (line 16, lines 24-29): the resolution of
  every spelling of ``off`` (bare YAML word, quoted string, case and
  whitespace variants, YAML booleans, null, empty) to one of the three fixed
  modes, and the tighten-only rule for those spellings.  The bare word ``off``
  is asserted as a hard requirement here (the old suite keeps it as
  ``xfail(strict=True)``).
* §4.5 "人的身份来源" item 1: ``runtime.review.allowed_signers`` is only taken
  from ``vault.yaml``, never through a symlink or a symlinked parent, never
  inside ``_candidates/``, and the field itself is checked for missing / null
  / "" / whitespace / non-string.
* §4.5 "已确认 Fail-Closed 边界" items 1-3 and the I-1 hard precondition: the
  signer identity (``--reviewer`` / ``principal``) and the agent identity
  environment variables are checked for missing / "" / whitespace /
  non-string; approval needs a detached signature from a key in
  ``allowed_signers`` whose principal is the reviewer.
* §4.7: ``resolve_signer_isolation_warn_enabled`` value parsing,
  ``audit_signer_key_isolation`` warning codes that can be produced with
  synthetic keys (private key path, permission and ownership checks, a key the
  agent process can read, an ``ssh-agent`` that exposes a trusted key), zero
  private-key bytes in the output, the ``check-signer-isolation`` CLI exit
  codes, and "warn only, stdout unchanged" on ``approve``.

What cannot be tested with synthetic data (and is therefore not tested):
OS-user isolation between a human and an agent account (I-1 (a)), a host
without private keys (I-1 (b)), Secure Enclave / FIDO2 touch prompts
(I-1 (c)).  The in-process probe is documented as warn-only (§4.5 last
bullet), so these tests only check that the probe reports what it can see.

All data is synthetic and lives under ``tmp_path``.  ``HOME`` is redirected
there, ``MEMFW_*`` / ``FLEET_MEMORY_*`` / ``SSH_AUTH_SOCK`` are removed, and
keys are generated locally with ``ssh-keygen``.  Every import of the code
under test happens inside a test or helper body so that a ref without the
write gate fails test by test instead of at collection time.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------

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
)

_REVIEWER = "operator-a"
_NAMESPACE = "memfw-candidate-review"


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
    """Run the public ``memfw`` CLI of the ref under test in a subprocess."""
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
# Synthetic keys and vaults
# ---------------------------------------------------------------------------


def _ssh_keygen() -> str:
    exe = shutil.which("ssh-keygen")
    assert exe, "ssh-keygen (OpenSSH) is required by contract §4.5 Option A and was not found"
    return exe


def _keygen(directory: Path, name: str, passphrase: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / name
    subprocess.run(
        [_ssh_keygen(), "-q", "-t", "ed25519", "-N", passphrase, "-C", "synthetic", "-f", str(key)],
        check=True,
        capture_output=True,
        env=_base_env(),
    )
    key.chmod(0o600)
    return key


def _pub_tokens(key: Path) -> str:
    return " ".join(Path(str(key) + ".pub").read_text().split()[:2])


def _private_body_lines(key: Path) -> list[str]:
    """Base64 body lines of a private key file (to prove they are never echoed)."""
    return [
        line.strip()
        for line in key.read_text().splitlines()
        if line.strip() and not line.startswith("-----")
    ]


def _signers_file(path: Path, key: Path, principal: str = _REVIEWER, options: str = "") -> Path:
    prefix = f"{principal} {options} " if options else f"{principal} "
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prefix + _pub_tokens(key) + "\n", encoding="utf-8")
    path.chmod(0o644)
    return path


def _plain_vault(tmp_path: Path, name: str, yaml_text: str | None) -> Path:
    vault = tmp_path / name
    vault.mkdir(parents=True, exist_ok=True)
    if yaml_text is not None:
        (vault / "vault.yaml").write_text(yaml_text, encoding="utf-8")
    return vault


def _mode_vault(tmp_path: Path, raw_value: str, name: str = "vault-mode") -> Path:
    return _plain_vault(
        tmp_path, name, f"runtime:\n  write_gate:\n    mode: {raw_value}\n"
    )


def _review_vault(tmp_path: Path, raw_value: str, name: str = "vault-review") -> Path:
    return _plain_vault(
        tmp_path, name, f"runtime:\n  review:\n    allowed_signers: {raw_value}\n"
    )


class _CliVault:
    """An initialised vault with one staged ``remember`` candidate."""

    def __init__(self, tmp_path: Path, name: str = "vault-cli") -> None:
        from memfw.meta import SourceContext, stage_write

        self.root = tmp_path / name
        proc = _cli("init", str(self.root))
        assert proc.returncode == 0, _show(proc)
        self.base_yaml = (self.root / "vault.yaml").read_text(encoding="utf-8")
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
        self.tmp = tmp_path

    def configure(self, signers: Path | None, *, extra: str = "") -> None:
        text = self.base_yaml
        if signers is not None or extra:
            text += "runtime:\n  review:\n"
            if signers is not None:
                text += f"    allowed_signers: {signers}\n"
            text += extra
        (self.root / "vault.yaml").write_text(text, encoding="utf-8")

    def review(self, *args: str, extra_env: dict[str, str] | None = None):
        return _cli("candidates-review", "-r", str(self.root), *args, extra_env=extra_env)

    def sign_ticket(self, key: Path, *, reviewer: str = _REVIEWER, decision_id: str = "dec-mx15-01") -> Path:
        proc = self.review(
            "--action", "prepare-ticket", "--target-action", "approve",
            "--decision-id", decision_id, "--reviewer", reviewer, "--category", "remember",
        )
        assert proc.returncode == 0, _show(proc)
        ticket = self.tmp / f"ticket-{decision_id}-{key.name}"
        ticket.write_text(proc.stdout, encoding="utf-8")
        subprocess.run(
            [_ssh_keygen(), "-q", "-Y", "sign", "-f", str(key), "-n", _NAMESPACE, str(ticket)],
            check=True,
            capture_output=True,
            env=_base_env(),
        )
        return Path(str(ticket) + ".sig")

    def approve(self, sig: Path | None, *, reviewer: str | None = _REVIEWER,
                decision_id: str = "dec-mx15-01", dry_run: bool = False,
                extra_env: dict[str, str] | None = None):
        args = ["--action", "approve", "--decision-id", decision_id, "--category", "remember",
                "--confirm-human"]
        if reviewer is not None:
            args += ["--reviewer", reviewer]
        if sig is not None:
            args += ["--approval-sig", str(sig)]
        if dry_run:
            args.append("--dry-run")
        return self.review(*args, extra_env=extra_env)

    def assert_untouched(self, proc) -> None:
        audit = self.root / "_candidates" / "review-audit.jsonl"
        approved = self.root / "_candidates" / "approved"
        assert self.staged_path.exists(), f"candidate moved despite refusal\n{_show(proc)}"
        assert not audit.exists() or audit.read_text().strip() == "", (
            f"audit written despite refusal: {audit.read_text()!r}\n{_show(proc)}"
        )
        assert not approved.exists() or not any(approved.rglob("*.md")), (
            f"approved/ populated despite refusal\n{_show(proc)}"
        )


def _codes(report: dict) -> list[str]:
    return [w["code"] for w in report.get("warnings", [])]


def _assert_raises(exc, fn, label: str) -> None:
    """Like ``pytest.raises`` but a missing exception is a plain ``AssertionError``.

    Used by the ``xfail(strict=True, raises=AssertionError)`` tests, so that a
    ref without the module (``ModuleNotFoundError``) is a clean *failed*, not
    an *xfailed*.
    """
    try:
        got = fn()
    except exc:
        return
    raise AssertionError(f"{label}: expected {exc!r}, got {got!r}")


# ---------------------------------------------------------------------------
# §1 — every spelling of "off" and its neighbours
# ---------------------------------------------------------------------------


def _resolve_both(vault: Path, **kw):
    from memfw.meta.wiring import resolve_write_gate_mode
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    return (
        detect_configured_write_gate_mode(vault, **kw),
        resolve_write_gate_mode(vault, **kw),
    )


@pytest.mark.parametrize("raw", ["off", "Off", "OFF", "false", "False", "no", "No"])
def test_mode_bare_yaml_off_and_false_like_words_resolve_to_off(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §1 line 16 (three fixed modes, default off).

    Hard assertion: the bare YAML word ``off`` (which YAML 1.1 reads as the
    boolean False, as do ``false`` / ``no``) resolves to the mode ``off``.
    """
    vault = _mode_vault(tmp_path, raw)
    got = _resolve_both(vault, environ={})
    assert got == ("off", "off"), f"vault.yaml mode: {raw} -> {got!r}"


@pytest.mark.parametrize("raw", ['"off"', "'off'", '"OFF"', '" off "', '"Off"'])
def test_mode_quoted_off_with_case_and_whitespace_variants_resolve_to_off(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §1 line 16 — the string ``off`` is a fixed mode."""
    vault = _mode_vault(tmp_path, raw)
    got = _resolve_both(vault, environ={})
    assert got == ("off", "off"), f"vault.yaml mode: {raw} -> {got!r}"


@pytest.mark.parametrize("raw", ["yes", "true", "on", "True", "0", "1", "[off]", "{}"])
def test_mode_true_like_bools_numbers_and_containers_fail_closed(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §1 line 29 — a non-string / unknown mode raises ValueError.

    A YAML True (``yes`` / ``on``) must never be read as a mode silently.
    """
    vault = _mode_vault(tmp_path, raw)
    with pytest.raises(ValueError):
        got = _resolve_both(vault, environ={})
        print(f"vault.yaml mode: {raw} -> {got!r}")


@pytest.mark.parametrize("raw", ['"false"', '"no"', '"strict"', '"of f"', "n"])
def test_mode_quoted_false_and_no_are_unknown_strings_and_fail_closed(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §1 line 29 — a non-empty unknown string raises ValueError."""
    vault = _mode_vault(tmp_path, raw)
    with pytest.raises(ValueError):
        got = _resolve_both(vault, environ={})
        print(f"vault.yaml mode: {raw} -> {got!r}")


def test_mode_absent_key_or_null_block_defaults_to_off(tmp_path: Path):
    """write-gate-wiring-v1.md §1 lines 16, 26 — a missing source is ``off``."""
    cases = {
        "no-yaml": None,
        "no-runtime": "schema_version: 1\n",
        "no-write-gate": "runtime: {}\n",
        "write-gate-null": "runtime:\n  write_gate:\n",
        "write-gate-empty-map": "runtime:\n  write_gate: {}\n",
    }
    for name, text in cases.items():
        vault = _plain_vault(tmp_path, f"vault-{name}", text)
        got = _resolve_both(vault, environ={})
        assert got == ("off", "off"), f"{name}: {text!r} -> {got!r}"


@pytest.mark.parametrize("raw", ["null", "~", "", '""', '"  "'])
def test_mode_null_and_empty_value_never_resolve_to_anything_but_off_or_error(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §1 lines 26, 29 — null / empty mode value.

    The contract says the default is ``off`` and only *non-empty* unknown
    strings must raise; it does not say whether an explicit null / empty
    value is "absent" (-> ``off``) or "non-string" (-> ``ValueError``).  Both
    are accepted here (see the spec-gap list); any other result is a failure.
    """
    vault = _mode_vault(tmp_path, raw)
    try:
        got = _resolve_both(vault, environ={})
    except ValueError:
        return
    assert got == ("off", "off"), f"vault.yaml mode: {raw!r} -> {got!r}"


@pytest.mark.parametrize("value", ["off", "OFF", " off ", ""])
def test_mode_env_off_spellings_resolve_to_off(tmp_path: Path, value: str):
    """write-gate-wiring-v1.md §1 lines 25-26 — env ``MEMFW_WRITE_GATE_MODE``."""
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _plain_vault(tmp_path, "vault-env", None)
    got = detect_configured_write_gate_mode(vault, environ={"MEMFW_WRITE_GATE_MODE": value})
    assert got == "off", f"MEMFW_WRITE_GATE_MODE={value!r} -> {got!r}"


@pytest.mark.parametrize("value", ["false", "no", "0", "1", "strict"])
def test_mode_env_false_like_strings_fail_closed(tmp_path: Path, value: str):
    """write-gate-wiring-v1.md §1 line 29 — env strings are not YAML; unknown -> ValueError."""
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _plain_vault(tmp_path, "vault-env", None)
    with pytest.raises(ValueError):
        got = detect_configured_write_gate_mode(vault, environ={"MEMFW_WRITE_GATE_MODE": value})
        print(f"MEMFW_WRITE_GATE_MODE={value!r} -> {got!r}")


@pytest.mark.parametrize("value", [None, "off", "OFF", " off "])
def test_mode_argument_off_spellings_resolve_to_off(tmp_path: Path, value):
    """write-gate-wiring-v1.md §1 lines 25-26 — the explicit ``mode`` argument."""
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _plain_vault(tmp_path, "vault-arg", None)
    got = detect_configured_write_gate_mode(vault, mode=value, environ={})
    assert got == "off", f"mode={value!r} -> {got!r}"


@pytest.mark.parametrize("value", [0, 1, 2.0, ["off"], "strict"])
def test_mode_argument_non_string_or_unknown_fails_closed(tmp_path: Path, value):
    """write-gate-wiring-v1.md §1 line 29 — non-string / unknown argument -> ValueError."""
    from memfw.ports.write_gate import detect_configured_write_gate_mode

    vault = _plain_vault(tmp_path, "vault-arg", None)
    with pytest.raises(ValueError):
        got = detect_configured_write_gate_mode(vault, mode=value, environ={})
        print(f"mode={value!r} -> {got!r}")


def test_mode_bare_off_is_tightened_by_env_and_argument_but_never_loosens_shadow(tmp_path: Path):
    """write-gate-wiring-v1.md §1 lines 24-27 — tighten-only for every ``off`` spelling."""
    from memfw.ports.write_gate import detect_configured_write_gate_mode as detect

    bare_off = _mode_vault(tmp_path, "off", name="vault-bare-off")
    shadow = _mode_vault(tmp_path, "shadow", name="vault-shadow")
    enforce = _mode_vault(tmp_path, "enforce", name="vault-enforce")

    observed = {
        "bare-off+env-shadow": detect(bare_off, environ={"MEMFW_WRITE_GATE_MODE": "shadow"}),
        "bare-off+arg-enforce": detect(bare_off, mode="enforce", environ={}),
        "shadow+env-OFF": detect(shadow, environ={"MEMFW_WRITE_GATE_MODE": " OFF "}),
        "shadow+arg-off": detect(shadow, mode="off", environ={}),
        "enforce+env-off+arg-off": detect(
            enforce, mode="off", environ={"MEMFW_WRITE_GATE_MODE": "off"}
        ),
    }
    expected = {
        "bare-off+env-shadow": "shadow",
        "bare-off+arg-enforce": "enforce",
        "shadow+env-OFF": "shadow",
        "shadow+arg-off": "shadow",
        "enforce+env-off+arg-off": "enforce",
    }
    assert observed == expected, f"observed={observed!r}"

    # an illegal env value is never ignored, even on top of a bare-off vault
    with pytest.raises(ValueError):
        detect(bare_off, environ={"MEMFW_WRITE_GATE_MODE": "false"})


# ---------------------------------------------------------------------------
# §4.5 item 1 — where the trust root may come from
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ['""', '"   "', "123", "true", "[a]", "{}"])
def test_allowed_signers_value_empty_blank_or_non_string_fails_closed(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §4.5 item 1 + §4.7 CLI exit 2 — invalid trust-root value.

    The field is a path: "", whitespace and non-strings must not resolve to a
    path, and the read-only check must exit 2.
    """
    from memfw.meta import resolve_review_allowed_signers

    vault = _review_vault(tmp_path, raw)
    with pytest.raises(Exception) as info:
        got = resolve_review_allowed_signers(vault)
        print(f"allowed_signers: {raw} -> {got!r}")
    assert not isinstance(info.value, AssertionError)


@pytest.mark.parametrize("text", [
    "runtime:\n  review: {}\n",
    "runtime:\n  review:\n    allowed_signers:\n",
    "runtime:\n  review:\n    allowed_signers: null\n",
])
def test_allowed_signers_missing_or_null_is_not_configured(tmp_path: Path, text: str):
    """write-gate-wiring-v1.md §4.5 fail-closed item 3, §4.7 code 1."""
    from memfw.meta import audit_signer_key_isolation, resolve_review_allowed_signers

    vault = _plain_vault(tmp_path, "vault-null", text)
    got = resolve_review_allowed_signers(vault)
    assert got is None, f"{text!r} -> {got!r}"
    report = audit_signer_key_isolation(vault)
    assert report["schema"] == "signer-isolation-audit/1", report
    assert report["ok"] is False and "allowed_signers_not_configured" in _codes(report), report


def test_allowed_signers_symlink_file_is_refused(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 item 1 — no symlink resolution of the trust root."""
    from memfw.meta import audit_signer_key_isolation, resolve_review_allowed_signers

    key = _keygen(tmp_path / "keys", "k")
    real = _signers_file(tmp_path / "real" / "signers", key)
    link = tmp_path / "signers-link"
    link.symlink_to(real)
    vault = _review_vault(tmp_path, str(link))
    with pytest.raises(Exception):
        print("resolved:", resolve_review_allowed_signers(vault))
    with pytest.raises(Exception):
        print("audit:", audit_signer_key_isolation(vault))


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：write-gate-wiring-v1.md §4.5 item 1 says allowed_signers is refused when it "
        "resolves through a symlinked parent directory; at 56422e7e a path <link-dir>/signers "
        "whose parent is a symlink is accepted and returned as the trust root."
    ),
)
def test_allowed_signers_under_symlinked_parent_directory_is_refused(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 item 1 — parent-directory symlink refused."""
    from memfw.meta import resolve_review_allowed_signers

    key = _keygen(tmp_path / "keys", "k")
    _signers_file(tmp_path / "real-dir" / "signers", key)
    (tmp_path / "link-dir").symlink_to(tmp_path / "real-dir")
    vault = _review_vault(tmp_path, str(tmp_path / "link-dir" / "signers"))
    _assert_raises(Exception, lambda: resolve_review_allowed_signers(vault), "symlinked parent")


def test_allowed_signers_inside_candidates_is_refused(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 item 1 — the trust root may not live in ``_candidates/``."""
    from memfw.meta import resolve_review_allowed_signers

    key = _keygen(tmp_path / "keys", "k")
    vault = tmp_path / "vault-cand"
    inside = _signers_file(vault / "_candidates" / "signers", key)
    (vault / "vault.yaml").write_text(
        f"runtime:\n  review:\n    allowed_signers: {inside}\n", encoding="utf-8"
    )
    with pytest.raises(Exception):
        print("resolved:", resolve_review_allowed_signers(vault))


def test_allowed_signers_cannot_be_supplied_by_environment(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 item 1 — no CLI / environment override of the trust root.

    The contract names no override variable, so plausible names are tried; a
    vault without the setting must stay "not configured" and approve exits 2.
    """
    from memfw.meta import resolve_review_allowed_signers

    key = _keygen(tmp_path / "keys", "k")
    signers = _signers_file(tmp_path / "signers", key)
    v = _CliVault(tmp_path)
    v.configure(None)
    env = {
        name: str(signers)
        for name in (
            "MEMFW_REVIEW_ALLOWED_SIGNERS",
            "MEMFW_ALLOWED_SIGNERS",
            "FLEET_MEMORY_ALLOWED_SIGNERS",
            "MEMFW_RUNTIME_REVIEW_ALLOWED_SIGNERS",
        )
    }
    for name, value in env.items():
        os.environ[name] = value
    try:
        assert resolve_review_allowed_signers(v.root) is None
    finally:
        for name in env:
            os.environ.pop(name, None)
    sig = tmp_path / "unused.sig"
    sig.write_text("")
    proc = v.approve(sig, extra_env=env)
    assert proc.returncode == 2 and "allowed_signers_not_configured" in proc.stderr, _show(proc)
    v.assert_untouched(proc)


# ---------------------------------------------------------------------------
# §4.7 — the read-only isolation probe with synthetic keys
# ---------------------------------------------------------------------------


def _audit_vault(tmp_path: Path, signer_key: Path, *, options: str = "", mode: int = 0o644) -> tuple[Path, Path]:
    signers = _signers_file(tmp_path / "trust" / "signers", signer_key, options=options)
    signers.chmod(mode)
    vault = _review_vault(tmp_path, str(signers), name="vault-audit")
    return vault, signers


def test_audit_clean_setup_is_ok(tmp_path: Path):
    """write-gate-wiring-v1.md §4.7 — no warnings -> ``ok == True``; schema fixed."""
    from memfw.meta import audit_signer_key_isolation

    key = _keygen(tmp_path / "elsewhere", "k")
    vault, _ = _audit_vault(tmp_path, key)
    report = audit_signer_key_isolation(vault)
    assert report["schema"] == "signer-isolation-audit/1", report
    assert report["warnings"] == [] and report["ok"] is True, report


def test_audit_empty_allowed_signers(tmp_path: Path):
    """write-gate-wiring-v1.md §4.7 code 2 ``allowed_signers_empty``."""
    from memfw.meta import audit_signer_key_isolation

    signers = tmp_path / "trust" / "signers"
    signers.parent.mkdir(parents=True)
    signers.write_text("# no keys\n\n")
    signers.chmod(0o644)
    vault = _review_vault(tmp_path, str(signers))
    report = audit_signer_key_isolation(vault)
    assert report["ok"] is False and "allowed_signers_empty" in _codes(report), report


@pytest.mark.parametrize("mode,expect", [(0o666, True), (0o664, True), (0o646, True), (0o644, False), (0o600, False)])
def test_audit_allowed_signers_writable_by_others(tmp_path: Path, mode: int, expect: bool):
    """write-gate-wiring-v1.md §4.7 code 3 — ``mode & 0o022 != 0``."""
    from memfw.meta import audit_signer_key_isolation

    key = _keygen(tmp_path / "elsewhere", "k")
    vault, _ = _audit_vault(tmp_path, key, mode=mode)
    report = audit_signer_key_isolation(vault)
    got = "allowed_signers_writable_by_others" in _codes(report)
    assert got is expect, f"mode={oct(mode)} report={report!r}"


@pytest.mark.parametrize("options,expect", [("no-touch-required", True), ("", False)])
def test_audit_sk_key_with_no_touch_required(tmp_path: Path, options: str, expect: bool):
    """write-gate-wiring-v1.md §4.5 I-1 (c), §4.7 code 4 ``signer_sk_no_touch_required``."""
    from memfw.meta import audit_signer_key_isolation

    key = _keygen(tmp_path / "elsewhere", "k")
    blob = _pub_tokens(key).split()[1]
    signers = tmp_path / "trust" / "signers"
    signers.parent.mkdir(parents=True)
    opt = f"{options} " if options else ""
    signers.write_text(f"{_REVIEWER} {opt}sk-ssh-ed25519@openssh.com {blob}\n")
    signers.chmod(0o644)
    vault = _review_vault(tmp_path, str(signers))
    report = audit_signer_key_isolation(vault)
    got = "signer_sk_no_touch_required" in _codes(report)
    assert got is expect, f"options={options!r} report={report!r}"


def test_audit_unencrypted_readable_private_key_is_reported_without_key_bytes(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 I-1, §4.7 code 5 and "零秘密回显"."""
    from memfw.meta import audit_signer_key_isolation

    keydir = tmp_path / "keys"
    keydir.mkdir(mode=0o700)
    key = _keygen(keydir, "signer")
    vault, _ = _audit_vault(tmp_path, key)
    report = audit_signer_key_isolation(vault, candidate_key_paths=[key])
    assert report["ok"] is False, report
    assert "signer_unencrypted_private_key_readable" in _codes(report), report
    dumped = json.dumps(report)
    leaked = [line for line in _private_body_lines(key) if line in dumped]
    assert leaked == [], f"private key bytes in report: {leaked!r}"


def test_audit_encrypted_but_readable_private_key_is_reported(tmp_path: Path):
    """write-gate-wiring-v1.md §4.7 code 6 ``signer_private_key_readable_by_process``."""
    from memfw.meta import audit_signer_key_isolation

    keydir = tmp_path / "keys"
    keydir.mkdir(mode=0o700)
    key = _keygen(keydir, "signer", passphrase="synthetic-pass-phrase")
    vault, _ = _audit_vault(tmp_path, key)
    report = audit_signer_key_isolation(vault, candidate_key_paths=[key])
    codes = _codes(report)
    assert report["ok"] is False, report
    assert "signer_private_key_readable_by_process" in codes, report
    assert "signer_unencrypted_private_key_readable" not in codes, report
    assert "synthetic-pass-phrase" not in json.dumps(report)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_audit_overly_permissive_private_key_file(tmp_path: Path, mode: int):
    """write-gate-wiring-v1.md §4.5 I-1 (a) ``0o600``, §4.7 code 7 (file mode)."""
    from memfw.meta import audit_signer_key_isolation

    keydir = tmp_path / "keys"
    keydir.mkdir(mode=0o700)
    key = _keygen(keydir, "signer")
    key.chmod(mode)
    vault, _ = _audit_vault(tmp_path, key)
    report = audit_signer_key_isolation(vault, candidate_key_paths=[key])
    assert "signer_private_key_overly_permissive" in _codes(report), f"{oct(mode)} {report!r}"


def test_audit_private_key_in_world_readable_ssh_dir_via_ssh_dir(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 I-1 (a) dir ``0o700``, §4.7 code 7 (``.ssh`` dir mode)."""
    from memfw.meta import audit_signer_key_isolation

    ssh_dir = tmp_path / "user-a" / ".ssh"
    ssh_dir.mkdir(parents=True)
    key = _keygen(ssh_dir, "id_ed25519")
    ssh_dir.chmod(0o755)
    vault, _ = _audit_vault(tmp_path, key)
    report = audit_signer_key_isolation(vault, ssh_dir=ssh_dir)
    assert "signer_private_key_overly_permissive" in _codes(report), report


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：write-gate-wiring-v1.md §4.7 code 7 covers a readable key whose .ssh directory is "
        "too open (mode & 0o077); at 56422e7e the same key passed via candidate_key_paths (not "
        "ssh_dir) in a 0o755 .ssh directory yields no signer_private_key_overly_permissive."
    ),
)
def test_audit_private_key_in_world_readable_ssh_dir_via_candidate_path(tmp_path: Path):
    """write-gate-wiring-v1.md §4.7 code 7 — the same check through ``candidate_key_paths``."""
    from memfw.meta import audit_signer_key_isolation

    ssh_dir = tmp_path / "user-a" / ".ssh"
    ssh_dir.mkdir(parents=True)
    key = _keygen(ssh_dir, "id_ed25519", passphrase="synthetic-pass-phrase")
    ssh_dir.chmod(0o755)
    vault, _ = _audit_vault(tmp_path, key)
    report = audit_signer_key_isolation(vault, candidate_key_paths=[key])
    assert "signer_private_key_overly_permissive" in _codes(report), report


def test_audit_home_ssh_key_found_by_cli_check(tmp_path: Path, _isolated_environment: Path):
    """write-gate-wiring-v1.md §4.7 CLI ``check-signer-isolation`` + §5 item 2.

    An unencrypted trusted signer key in the (redirected) ``~/.ssh`` of the
    process is reported; exit code stays 0; no key bytes on stdout/stderr.
    """
    home = _isolated_environment
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    key = _keygen(ssh_dir, "id_ed25519")
    signers = _signers_file(tmp_path / "trust" / "signers", key)
    v = _CliVault(tmp_path)
    v.configure(signers)
    proc = v.review("--action", "check-signer-isolation", extra_env={"HOME": str(home)})
    assert proc.returncode == 0, _show(proc)
    report = json.loads(proc.stdout)
    assert report["ok"] is False and "signer_unencrypted_private_key_readable" in _codes(report), report
    leaked = [l for l in _private_body_lines(key) if l in proc.stdout or l in proc.stderr]
    assert leaked == [], f"private key bytes printed: {leaked!r}"


def _start_agent() -> tuple[subprocess.Popen, Path]:
    exe = shutil.which("ssh-agent")
    assert exe, "ssh-agent is required to exercise §4.7 code 8"
    sock_dir = Path(tempfile.mkdtemp(prefix="mx15sa"))
    if len(str(sock_dir)) > 80:  # AF_UNIX path length limit
        sock_dir = Path(tempfile.mkdtemp(prefix="mx15sa", dir="/tmp"))
    sock = sock_dir / "s"
    agent = subprocess.Popen([exe, "-D", "-a", str(sock)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=_base_env())
    for _ in range(100):
        if sock.exists():
            break
        time.sleep(0.05)
    assert sock.exists(), "synthetic ssh-agent did not start"
    return agent, sock


def test_audit_trusted_software_key_in_ssh_agent_is_reported(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 I-1 (shared SSH_AUTH_SOCK), §4.7 code 8.

    A throwaway local ``ssh-agent`` holding the trusted (software) key is
    exposed through ``SSH_AUTH_SOCK``; with ``check_ssh_agent=False`` the
    agent is not consulted.
    """
    from memfw.meta import audit_signer_key_isolation

    key = _keygen(tmp_path / "elsewhere", "k")
    vault, _ = _audit_vault(tmp_path, key)
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust2" / "signers", key))
    agent, sock = _start_agent()
    try:
        env = dict(_base_env(), SSH_AUTH_SOCK=str(sock))
        add = subprocess.run(["ssh-add", str(key)], env=env, capture_output=True, text=True)
        assert add.returncode == 0, add
        os.environ["SSH_AUTH_SOCK"] = str(sock)
        try:
            with_agent = audit_signer_key_isolation(vault, check_ssh_agent=True)
            without = audit_signer_key_isolation(vault, check_ssh_agent=False)
        finally:
            os.environ.pop("SSH_AUTH_SOCK", None)
        proc = v.review("--action", "check-signer-isolation", extra_env={"SSH_AUTH_SOCK": str(sock)})
    finally:
        agent.terminate()
        agent.wait(timeout=10)
    assert "signer_key_exposed_in_ssh_agent" in _codes(with_agent), with_agent
    assert with_agent["ok"] is False, with_agent
    assert "signer_key_exposed_in_ssh_agent" not in _codes(without), without
    assert proc.returncode == 0, _show(proc)
    assert "signer_key_exposed_in_ssh_agent" in _codes(json.loads(proc.stdout)), _show(proc)


@pytest.mark.parametrize("env_name,value", [
    ("MEMFW_ACTOR", "agent"),
    ("FLEET_MEMORY_ACTOR", "agent"),
    ("MEMFW_APP", "claude"),
    ("FLEET_MEMORY_APP", "codex"),
])
def test_cli_check_signer_isolation_is_not_blocked_by_agent_identity(tmp_path: Path, env_name: str, value: str):
    """write-gate-wiring-v1.md §4.7 — the read-only check ignores the identity gate; exit 0."""
    v = _CliVault(tmp_path)
    v.configure(None)
    proc = v.review("--action", "check-signer-isolation", extra_env={env_name: value})
    assert proc.returncode == 0, _show(proc)
    report = json.loads(proc.stdout)
    assert report["schema"] == "signer-isolation-audit/1", report
    assert "allowed_signers_not_configured" in _codes(report), report


@pytest.mark.parametrize("breakage", ["signers-missing", "signers-symlink", "signers-dir", "yaml-symlink", "yaml-unparsable"])
def test_cli_check_signer_isolation_fails_closed_with_exit_2(tmp_path: Path, breakage: str):
    """write-gate-wiring-v1.md §4.7 CLI — broken ``vault.yaml`` / ``allowed_signers`` exit 2."""
    key = _keygen(tmp_path / "keys", "k")
    real = _signers_file(tmp_path / "trust" / "signers", key)
    v = _CliVault(tmp_path)
    if breakage == "signers-missing":
        v.configure(tmp_path / "trust" / "absent")
    elif breakage == "signers-symlink":
        link = tmp_path / "trust-link"
        link.symlink_to(real)
        v.configure(link)
    elif breakage == "signers-dir":
        v.configure(tmp_path / "trust")
    elif breakage == "yaml-symlink":
        v.configure(real)
        other = tmp_path / "other.yaml"
        other.write_text((v.root / "vault.yaml").read_text())
        (v.root / "vault.yaml").unlink()
        (v.root / "vault.yaml").symlink_to(other)
    else:
        (v.root / "vault.yaml").write_text("runtime: [unclosed\n")
    proc = v.review("--action", "check-signer-isolation")
    assert proc.returncode == 2, f"{breakage}\n{_show(proc)}"


# ---------------------------------------------------------------------------
# §4.7 — the warn switch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expect", [("true", True), ("false", False), ("yes", True), ("no", False)])
def test_warn_switch_yaml_strict_bool(tmp_path: Path, raw: str, expect: bool):
    """write-gate-wiring-v1.md §4.7 — ``runtime.review.warn_signer_isolation`` strict bool."""
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _plain_vault(tmp_path, "vault-warn", f"runtime:\n  review:\n    warn_signer_isolation: {raw}\n")
    got = resolve_signer_isolation_warn_enabled(vault)
    assert got is expect, f"{raw!r} -> {got!r}"


@pytest.mark.parametrize("raw", ['"true"', '"false"', "1", "0", '""', '"  "', "[true]"])
def test_warn_switch_yaml_non_bool_fails_closed(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §4.7 — present but not a strict bool -> ValueError."""
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _plain_vault(tmp_path, "vault-warn", f"runtime:\n  review:\n    warn_signer_isolation: {raw}\n")
    with pytest.raises(ValueError):
        got = resolve_signer_isolation_warn_enabled(vault)
        print(f"{raw!r} -> {got!r}")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：write-gate-wiring-v1.md §4.7 says warn_signer_isolation, if present and not a strict "
        "bool, raises ValueError; at 56422e7e an explicit null (`warn_signer_isolation: null` or an "
        "empty value) is silently read as False."
    ),
)
@pytest.mark.parametrize("raw", ["null", ""])
def test_warn_switch_yaml_explicit_null_fails_closed(tmp_path: Path, raw: str):
    """write-gate-wiring-v1.md §4.7 — an explicit null is present and not a bool."""
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _plain_vault(tmp_path, "vault-warn", f"runtime:\n  review:\n    warn_signer_isolation: {raw}\n")
    _assert_raises(ValueError, lambda: resolve_signer_isolation_warn_enabled(vault), f"warn_signer_isolation: {raw!r}")


def test_warn_switch_defaults_off(tmp_path: Path):
    """write-gate-wiring-v1.md §4.7 — default ``false`` (no vault.yaml, no review block)."""
    from memfw.meta import resolve_signer_isolation_warn_enabled

    for name, text in {"none": None, "no-review": "runtime: {}\n", "no-key": "runtime:\n  review: {}\n"}.items():
        vault = _plain_vault(tmp_path, f"vault-{name}", text)
        got = resolve_signer_isolation_warn_enabled(vault)
        assert got is False, f"{name} -> {got!r}"


@pytest.mark.parametrize("value,expect", [
    ("", False), ("  ", False), ("0", False), ("false", False), ("no", False), (" FALSE ", False),
    ("1", True), ("true", True), ("yes", True), (" Yes ", True), ("TRUE", True),
])
def test_warn_switch_env_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, expect: bool):
    """write-gate-wiring-v1.md §4.7 — ``MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION`` strip+lower."""
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _plain_vault(tmp_path, "vault-warn-env", None)
    monkeypatch.setenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", value)
    got = resolve_signer_isolation_warn_enabled(vault)
    assert got is expect, f"{value!r} -> {got!r}"


@pytest.mark.parametrize("value", ["2", "on", "off", "y", "enabled", "truee"])
def test_warn_switch_env_unknown_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str):
    """write-gate-wiring-v1.md §4.7 — any other env value -> ValueError."""
    from memfw.meta import resolve_signer_isolation_warn_enabled

    vault = _plain_vault(tmp_path, "vault-warn-env", None)
    monkeypatch.setenv("MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION", value)
    with pytest.raises(ValueError):
        got = resolve_signer_isolation_warn_enabled(vault)
        print(f"{value!r} -> {got!r}")


def _strip_times(payload: dict) -> dict:
    payload = dict(payload)
    payload.pop("decided_at", None)
    payload["processed"] = [
        {k: v for k, v in item.items() if k != "decided_at"} for item in payload.get("processed", [])
    ]
    return payload


def test_warn_on_approve_only_prints_to_stderr_and_never_blocks(tmp_path: Path, _isolated_environment: Path):
    """write-gate-wiring-v1.md §4.7 "默认关闭、逐字节不变" — warn-only on approve.

    With an unencrypted trusted key readable in ``~/.ssh``: switch off -> no
    stderr warning; switch on (env or vault.yaml) -> same stdout JSON (apart
    from the timestamp), exit 0, warning code on stderr, no key bytes.
    """
    home = _isolated_environment
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    key = _keygen(ssh_dir, "id_ed25519")
    signers = _signers_file(tmp_path / "trust" / "signers", key)
    v = _CliVault(tmp_path)
    v.configure(signers)
    sig = v.sign_ticket(key)

    off = v.approve(sig, dry_run=True, extra_env={"HOME": str(home)})
    on_env = v.approve(sig, dry_run=True, extra_env={"HOME": str(home), "MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION": "1"})
    v.configure(signers, extra="    warn_signer_isolation: true\n")
    on_yaml = v.approve(sig, dry_run=True, extra_env={"HOME": str(home)})

    for label, proc in (("off", off), ("env", on_env), ("yaml", on_yaml)):
        assert proc.returncode == 0, f"{label}\n{_show(proc)}"
    assert "signer_unencrypted_private_key_readable" not in off.stderr, _show(off)
    for label, proc in (("env", on_env), ("yaml", on_yaml)):
        assert "signer_unencrypted_private_key_readable" in proc.stderr, f"{label}\n{_show(proc)}"
        assert _strip_times(json.loads(proc.stdout)) == _strip_times(json.loads(off.stdout)), (
            f"{label}: stdout changed\noff={off.stdout!r}\non={proc.stdout!r}"
        )
        leaked = [l for l in _private_body_lines(key) if l in proc.stdout or l in proc.stderr]
        assert leaked == [], f"{label}: key bytes printed {leaked!r}"


# ---------------------------------------------------------------------------
# §4.5 — the signer identity and the approval signature
# ---------------------------------------------------------------------------


def test_approve_without_allowed_signers_fails_closed(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 fail-closed item 3 — exit 2 ``allowed_signers_not_configured``."""
    v = _CliVault(tmp_path)
    v.configure(None)
    proc = v.approve(None)
    assert proc.returncode == 2 and "allowed_signers_not_configured" in proc.stderr, _show(proc)
    v.assert_untouched(proc)


def test_approve_requires_a_valid_signature_when_signers_are_configured(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 fail-closed item 2 — ``--approval-sig`` mandatory and verified."""
    key = _keygen(tmp_path / "human-keys", "k")
    stranger = _keygen(tmp_path / "agent-keys", "stranger")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))

    no_sig = v.approve(None)
    empty = tmp_path / "empty.sig"
    empty.write_text("")
    empty_sig = v.approve(empty)
    forged = v.approve(v.sign_ticket(stranger, decision_id="dec-mx15-01"))
    for label, proc in (("no-sig", no_sig), ("empty-sig", empty_sig), ("untrusted-key", forged)):
        assert proc.returncode == 2, f"{label}\n{_show(proc)}"
        v.assert_untouched(proc)


def test_approve_with_trusted_signature_records_signer_principal(tmp_path: Path):
    """write-gate-wiring-v1.md §4.3 audit record, §4.5 item 4 — the happy path."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    proc = v.approve(v.sign_ticket(key))
    assert proc.returncode == 0, _show(proc)
    lines = (v.root / "_candidates" / "review-audit.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1, lines
    record = json.loads(lines[0])
    want = {
        "schema": "candidate-review-decision/1",
        "actor": "human",
        "reviewer": _REVIEWER,
        "signer_principal": _REVIEWER,
        "proof_kind": "ssh-sig",
        "authority": False,
    }
    assert {k: record.get(k) for k in want} == want, record
    assert str(record.get("ticket_sha256", "")).startswith("sha256:"), record
    assert not v.staged_path.exists() and (v.root / record["dest_path"]).exists(), record


def test_approve_reviewer_must_match_signer_principal(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 item 4 + fail-closed item 2 — reviewer == principal."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    sig = v.sign_ticket(key)
    proc = v.approve(sig, reviewer="operator-b")
    assert proc.returncode == 2, _show(proc)
    v.assert_untouched(proc)


@pytest.mark.parametrize("reviewer", [None, "", "   ", "\t", "operator-a/..", "a\nb"])
def test_approve_reviewer_missing_empty_blank_or_unsafe_fails_closed(tmp_path: Path, reviewer):
    """write-gate-wiring-v1.md §4.2 item 2 (reviewer non-empty safe id), §4.5 — exit 2."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    sig = v.sign_ticket(key)
    proc = v.approve(sig, reviewer=reviewer)
    assert proc.returncode == 2, f"reviewer={reviewer!r}\n{_show(proc)}"
    v.assert_untouched(proc)


@pytest.mark.parametrize("env_name,value", [
    ("MEMFW_ACTOR", "agent"),
    ("MEMFW_ACTOR", "codex"),
    ("FLEET_MEMORY_ACTOR", "agent"),
    ("MEMFW_APP", "claude"),
    ("MEMFW_APP", "human"),
    ("FLEET_MEMORY_APP", "codex"),
])
def test_approve_agent_identity_env_fails_closed_even_with_valid_signature(tmp_path: Path, env_name: str, value: str):
    """write-gate-wiring-v1.md §4.5 fail-closed item 1 — exit 2 ``request_identity_override``."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    sig = v.sign_ticket(key)
    proc = v.approve(sig, extra_env={env_name: value})
    assert proc.returncode == 2 and "request_identity_override" in proc.stderr, f"{env_name}={value!r}\n{_show(proc)}"
    v.assert_untouched(proc)


@pytest.mark.parametrize("env_name", ["MEMFW_APP", "FLEET_MEMORY_APP"])
def test_approve_empty_app_env_is_not_an_override(tmp_path: Path, env_name: str):
    """write-gate-wiring-v1.md §4.5 fail-closed item 1 — only a *non-empty* app value blocks."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    sig = v.sign_ticket(key)
    proc = v.approve(sig, dry_run=True, extra_env={env_name: ""})
    assert proc.returncode == 0, f"{env_name}=''\n{_show(proc)}"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：write-gate-wiring-v1.md §4.5 fail-closed item 1 — any non-empty MEMFW_APP / "
        "FLEET_MEMORY_APP must exit 2 (request_identity_override); at 56422e7e a whitespace-only "
        "value ('  ') is treated as unset and a signed approve succeeds."
    ),
)
@pytest.mark.parametrize("env_name", ["MEMFW_APP", "FLEET_MEMORY_APP"])
def test_approve_whitespace_app_env_is_an_override(tmp_path: Path, env_name: str):
    """write-gate-wiring-v1.md §4.5 fail-closed item 1 — whitespace is a non-empty value."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    sig = v.sign_ticket(key)
    proc = v.approve(sig, dry_run=True, extra_env={env_name: "  "})
    assert proc.returncode == 2 and "request_identity_override" in proc.stderr, _show(proc)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "缺陷：write-gate-wiring-v1.md §4.5 fail-closed item 1 — MEMFW_ACTOR / FLEET_MEMORY_ACTOR "
        "!= \"human\" must exit 2; at 56422e7e 'HUMAN', ' human ' and 'Human' are normalised to "
        "human and a signed approve succeeds."
    ),
)
@pytest.mark.parametrize("env_name,value", [
    ("MEMFW_ACTOR", "HUMAN"),
    ("MEMFW_ACTOR", " human "),
    ("FLEET_MEMORY_ACTOR", "Human"),
])
def test_approve_actor_env_must_be_exactly_human(tmp_path: Path, env_name: str, value: str):
    """write-gate-wiring-v1.md §4.5 fail-closed item 1 — literal ``!= "human"`` comparison."""
    key = _keygen(tmp_path / "human-keys", "k")
    v = _CliVault(tmp_path)
    v.configure(_signers_file(tmp_path / "trust" / "signers", key))
    sig = v.sign_ticket(key)
    proc = v.approve(sig, dry_run=True, extra_env={env_name: value})
    assert proc.returncode == 2 and "request_identity_override" in proc.stderr, f"{env_name}={value!r}\n{_show(proc)}"


def test_verify_signature_api_principal_field(tmp_path: Path):
    """write-gate-wiring-v1.md §4.5 item 4 — ``verify_ssh_approval_signature`` principal.

    Missing value / "" / whitespace / non-string / control chars are refused
    (``ValueError``); a wrong principal or a tampered ticket raises a
    permission error; only the trusted principal verifies.
    """
    from memfw.meta import verify_ssh_approval_signature

    key = _keygen(tmp_path / "human-keys", "k")
    signers = _signers_file(tmp_path / "trust" / "signers", key)
    v = _CliVault(tmp_path)
    v.configure(signers)
    sig = v.sign_ticket(key)
    payload = Path(str(sig)[: -len(".sig")]).read_bytes()

    ok = verify_ssh_approval_signature(signers, principal=_REVIEWER, payload_bytes=payload, signature_path=sig)
    assert ok.get("signer_principal") == _REVIEWER and ok.get("proof_kind") == "ssh-sig", ok

    for bad in (None, "", "   ", 123, b"operator-a", "operator-a\n", "*"):
        with pytest.raises(ValueError):
            got = verify_ssh_approval_signature(signers, principal=bad, payload_bytes=payload, signature_path=sig)
            print(f"principal={bad!r} -> {got!r}")
    with pytest.raises(PermissionError):
        verify_ssh_approval_signature(signers, principal="operator-b", payload_bytes=payload, signature_path=sig)
    with pytest.raises(PermissionError):
        verify_ssh_approval_signature(signers, principal=_REVIEWER, payload_bytes=payload + b" ", signature_path=sig)


def test_batch_review_api_reviewer_field_and_human_context(tmp_path: Path):
    """write-gate-wiring-v1.md §4.1 (human-only SourceContext), §4.2 item 2 (reviewer)."""
    from memfw.meta import HumanApprovalRequiredError, SourceContext, batch_review_candidates

    v = _CliVault(tmp_path)
    human = SourceContext(actor="human", human_decision=True, source_app="operator")
    base = dict(action="approve", decision_id="dec-mx15-02", category="remember", dry_run=True)

    for bad in (None, "", "   ", 123, "a/b", "a\nb", "x" * 300):
        with pytest.raises(ValueError):
            got = batch_review_candidates(v.root, context=human, reviewer=bad, **base)
            print(f"reviewer={bad!r} -> {got!r}")

    for ctx in (
        SourceContext(actor="agent", human_decision=True, source_app="claude"),
        SourceContext(actor="human", human_decision=False, source_app="operator"),
        {"actor": "human", "human_decision": True},
        None,
    ):
        with pytest.raises(HumanApprovalRequiredError):
            got = batch_review_candidates(v.root, context=ctx, reviewer=_REVIEWER, **base)
            print(f"context={ctx!r} -> {got!r}")
    assert issubclass(HumanApprovalRequiredError, PermissionError)
    assert v.staged_path.exists()
