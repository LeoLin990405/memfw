"""M3 verification tests for the four approved optional external audit/comparison tools.

When running in the default ``.[dev]`` environment without optional extras or the
worktree-local ``.tools/rulesync-npm`` install, the real-CLI tests skip cleanly with
explicit reasons while unavailable-path and lockfile integrity checks always run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from memfw.history.redact import make_mature_secret_scanner
from memfw.history.second_pass_scan import (
    ALLOWED_DETECTOR_TYPES,
    detect_secrets_available,
    scan_lines_with_detect_secrets,
)
from memfw.meta.frontmatter_schema import (
    run_precommit_on_refs,
    validate_frontmatter_with_schema,
)
from memfw.meta.rulesync_bridge import compare_w1_vs_rulesync
from memfw.ports.meta_rule import MetaRule

REPO_ROOT = Path(__file__).resolve().parents[1]
RULESYNC_LOCAL_BIN = (
    REPO_ROOT / ".tools" / "rulesync-npm" / "node_modules" / ".bin" / "rulesync"
)
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _find_rulesync_bin() -> Path | None:
    if RULESYNC_LOCAL_BIN.is_file():
        return RULESYNC_LOCAL_BIN
    found = shutil.which("rulesync")
    return Path(found) if found else None


def _find_tool_bin(name: str) -> Path | None:
    sibling = Path(sys.executable).parent / name
    if sibling.is_file():
        return sibling
    found = shutil.which(name)
    return Path(found) if found else None


def _valid_meta_rule_obj(
    rule_id: str,
    *,
    scope: str = "base",
    section: str = "query_form",
    rule: str = "Keep retrieval queries concise (3-5 keywords).",
) -> MetaRule:
    return MetaRule(
        id=rule_id,
        scope=scope,
        section=section,
        effect="narrow",
        rule=rule,
        rationale="BM25 precision degrades on long natural-language prompts.",
        evidence=("result:synthetic-eval#3.1",),
        epistemic="inference",
        causal="hypothesis",
        privacy="shared",
        priority=1,
        expires="2027-02-20",
        recheck_when=(),
    )


def _valid_note_md() -> str:
    return (
        "---\n"
        'id: "note-synth-01"\n'
        'title: "Synthetic Architecture Note"\n'
        'privacy: "shared"\n'
        "---\n\nSynthetic note body.\n"
    )


def _valid_meta_md(rule_id: str = "m-kb-901") -> str:
    return (
        "---\n"
        'schema: "memfw-meta-rule/1"\n'
        f'id: "{rule_id}"\n'
        'scope: "base"\n'
        'section: "query_form"\n'
        'effect: "narrow"\n'
        'rule: "Keep retrieval queries concise."\n'
        'rationale: "BM25 favors short keywords."\n'
        "evidence:\n"
        '  - "result:synthetic#01"\n'
        'epistemic: "fact"\n'
        'causal: "association"\n'
        'privacy: "shared"\n'
        "priority: 10\n"
        "---\n\nKeep retrieval queries concise.\n"
    )


def _git(repo: Path, *args: str, env: dict[str, str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _isolated_env(home: Path) -> dict[str, str]:
    for sub in (".cache/pre-commit", ".config", ".local/share", ".local/state"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "XDG_"))
        and k not in {"http_proxy", "https_proxy", "all_proxy", "PRE_COMMIT_HOME"}
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "PRE_COMMIT_HOME": str(home / ".cache" / "pre-commit"),
            "GIT_AUTHOR_NAME": "Synthetic Author",
            "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic Author",
            "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


# ---------------------------------------------------------------------------
# 1. Packaging & Hash-Pinned Lockfile Hygiene
# ---------------------------------------------------------------------------


def test_m3_audit_tools_extra_and_lockfile_are_pinned_and_optional() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    core_deps = "\n".join(project["dependencies"])
    dev_deps = "\n".join(project["optional-dependencies"]["dev"])
    audit_deps = project["optional-dependencies"]["audit-tools"]

    for tool_name in ("detect-secrets", "check-jsonschema", "pre-commit"):
        assert tool_name not in core_deps
        assert tool_name not in dev_deps

    assert audit_deps == [
        "detect-secrets==1.5.0",
        "check-jsonschema==0.39.0",
        "pre-commit==4.7.0",
    ]

    lock_text = (REPO_ROOT / "requirements" / "audit-tools.txt").read_text(encoding="utf-8")
    for line in audit_deps:
        assert f"{line} " in lock_text or f"{line}\\" in lock_text
    assert "typing-extensions==" in lock_text

    # Every package stanza must use == pinning and carry >= 1 --hash=sha256: entry
    stanzas: list[str] = []
    buf: list[str] = []
    for raw_line in lock_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            if buf:
                stanzas.append("\n".join(buf))
                buf = []
            continue
        if not raw_line.startswith((" ", "\t")) and buf:
            stanzas.append("\n".join(buf))
            buf = []
        buf.append(raw_line)
    if buf:
        stanzas.append("\n".join(buf))

    assert len(stanzas) >= 26
    for stanza in stanzas:
        pkg_spec = stanza.splitlines()[0].rstrip("\\").strip()
        req_name = pkg_spec.split(";", 1)[0].strip()
        assert "==" in req_name, f"unpinned requirement in audit-tools.txt: {pkg_spec!r}"
        assert "--hash=sha256:" in stanza, f"missing sha256 hash in stanza: {pkg_spec!r}"

    for forbidden in ("/" + "Users/", "/" + "home/", "/" + "tmp/", "C:\\"):
        assert forbidden not in lock_text
    assert not re.search(r"(?:^|[\s/])tmp/", lock_text)


# ---------------------------------------------------------------------------
# 2. B1 Real rulesync@43.11.0 Comparison & Empirical Target Audit
# ---------------------------------------------------------------------------


def test_m3_b1_real_rulesync_43_11_0_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rs_bin = _find_rulesync_bin()
    if rs_bin is None:
        pytest.skip("optional rulesync@43.11.0 binary not installed in .tools/rulesync-npm")

    fake_home = tmp_path / "rs-home"
    rs_env = _isolated_env(fake_home)
    rs_env.update(
        {
            "CI": "1",
            "NO_UPDATE_NOTIFIER": "1",
            "npm_config_offline": "true",
            "RULESYNC_DISABLE_TELEMETRY": "1",
        }
    )
    for key in (
        "HOME",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
    ):
        monkeypatch.setenv(key, rs_env[key])

    ver = subprocess.run(
        [str(rs_bin), "--version"],
        env=rs_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert ver.stdout.strip() == "43.11.0"

    rules = [
        _valid_meta_rule_obj("m-kb-001"),
        _valid_meta_rule_obj(
            "m-cl-001",
            scope="agent:claudecode",
            section="failure_modes",
            rule="Validate frontmatter before staging writes.",
        ),
    ]

    # A. Six matching targets succeed end-to-end against real rulesync@43.11.0 in tmp_path
    cmp_ok = compare_w1_vs_rulesync(
        rules,
        tmp_path / "cmp-ok",
        agents=("claudecode", "codexcli", "cursor", "copilot", "opencode", "qwencode"),
        rulesync_bin=rs_bin,
        execute_rulesync=True,
        now=NOW,
    )
    assert cmp_ok.rulesync_cli_status == "ok"
    assert cmp_ok.rulesync_unavailable_reason is None
    assert cmp_ok.run_result is not None and cmp_ok.run_result.returncode == 0
    rs_dir = Path(cmp_ok.rulesync_dir)
    assert (rs_dir / "CLAUDE.md").is_file()
    assert (rs_dir / "AGENTS.md").is_file()
    assert (rs_dir / ".cursor" / "rules" / "memfw-meta-root.mdc").is_file()
    assert (rs_dir / ".github" / "copilot-instructions.md").is_file()
    assert (rs_dir / "QWEN.md").is_file()

    # B. Empirical v43.11.0 finding: `geminicli` and `antigravity` fail closed with rc=1
    cmp_div = compare_w1_vs_rulesync(
        rules,
        tmp_path / "cmp-div",
        agents=("geminicli", "antigravity"),
        rulesync_bin=rs_bin,
        execute_rulesync=True,
        now=NOW,
    )
    assert cmp_div.rulesync_cli_status == "error"
    assert cmp_div.run_result is not None and cmp_div.run_result.returncode != 0
    assert (Path(cmp_div.w1_dir) / "GEMINI.md").is_file()
    assert (Path(cmp_div.w1_dir) / ".agents" / "rules" / "memfw.md").is_file()

    # C. Direct execution of valid rulesync@43.11.0 target names (antigravity-ide, kimi-code,
    #    grokcli, agentsmd) produces the native files directly inside tmp_path
    direct = tmp_path / "rs-direct"
    (direct / ".rulesync" / "rules").mkdir(parents=True)
    (direct / ".rulesync" / "rules" / "root.md").write_text(
        "---\nroot: true\ntargets:\n  - '*'\n---\n\n# Root\nAlways verify.\n",
        encoding="utf-8",
    )
    (direct / "rulesync.jsonc").write_text(
        json.dumps(
            {
                "targets": ["antigravity-ide", "kimi-code", "grokcli", "agentsmd"],
                "features": ["rules"],
                "baseDirs": ["."],
                "delete": False,
                "verbose": False,
            }
        ),
        encoding="utf-8",
    )
    gen = subprocess.run(
        [str(rs_bin), "generate"],
        cwd=direct,
        env=rs_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert gen.returncode == 0, gen.stderr
    assert (direct / "AGENTS.md").is_file()
    assert (direct / ".kimi-code" / "AGENTS.md").is_file()

    # Verify fake_home had no rulesync config or output created outside tmp_path workspace
    assert not (fake_home / ".rulesync").exists()
    assert not (fake_home / "AGENTS.md").exists()


def test_m3_b1_missing_rulesync_still_reports_unavailable(tmp_path: Path) -> None:
    report = compare_w1_vs_rulesync(
        [_valid_meta_rule_obj("m-kb-001")],
        tmp_path / "cmp-missing",
        agents=("claudecode", "codexcli"),
        rulesync_bin=tmp_path / "nonexistent-rulesync",
        execute_rulesync=True,
        now=NOW,
    )
    assert report.rulesync_cli_status == "unavailable"
    assert report.rulesync_unavailable_reason is not None


# ---------------------------------------------------------------------------
# 3. B2 Real detect-secrets==1.5.0 Parity & Plugin Whitelist Audit
# ---------------------------------------------------------------------------


def test_m3_b2_real_detect_secrets_1_5_0_parity_and_plugin_whitelist() -> None:
    if not detect_secrets_available():
        pytest.skip("optional detect-secrets==1.5.0 extra not installed in current env")

    import importlib
    import importlib.metadata
    import inspect
    import pkgutil

    import detect_secrets.plugins as ds_plugins

    assert importlib.metadata.version("detect-secrets") == "1.5.0"

    # Every official detect-secrets==1.5.0 plugin secret_type must be in ALLOWED_DETECTOR_TYPES
    discovered_types: set[str] = set()
    for _, mod_name, _ in pkgutil.walk_packages(ds_plugins.__path__, ds_plugins.__name__ + "."):
        module = importlib.import_module(mod_name)
        for _, obj in inspect.getmembers(module, inspect.isclass):
            secret_type = getattr(obj, "secret_type", None)
            if isinstance(secret_type, str) and secret_type:
                discovered_types.add(secret_type)

    assert len(discovered_types) == 27
    assert ALLOWED_DETECTOR_TYPES == frozenset(discovered_types)

    aws_canary = "AK" + "IA" + "IOSFODNN7EXAMPLE"
    gh_canary = "ghp_" + ("X9k2mP7qR4vW8nZ3jL5cA8bD1eF2gH3iJ4kL")
    sample = f'aws_key = "{aws_canary}"\ngh_token = "{gh_canary}"\n'

    res = scan_lines_with_detect_secrets(sample)
    assert res.status == "findings"
    assert res.ok is False
    assert res.available is True
    detected = {f.detector_type for f in res.findings}
    assert "AWS Access Key" in detected
    assert "GitHub Token" in detected
    assert "unknown_detector" not in detected
    assert aws_canary not in repr(res)
    assert gh_canary not in repr(res)

    combined = make_mature_secret_scanner(
        include_builtin=False,
        include_gitleaks=False,
        include_detect_secrets=True,
    )
    rules = combined(sample)
    assert "detect_secrets:AWS Access Key" in rules
    assert aws_canary not in " ".join(rules)
    assert gh_canary not in " ".join(rules)


def test_m3_b2_unavailable_detect_secrets_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import memfw.history.second_pass_scan as sps_mod

    def raise_missing() -> object:
        raise ImportError("simulated missing detect_secrets")

    monkeypatch.setattr(sps_mod, "_resolve_builtin_scanner", raise_missing)
    res = scan_lines_with_detect_secrets('token = "AK' + 'IAIOSFODNN7EXAMPLE"\n')
    assert res.status == "unavailable"
    assert res.reason == "detect_secrets_not_installed"
    scanner = make_mature_secret_scanner(
        include_builtin=False,
        include_gitleaks=False,
        include_detect_secrets=True,
    )
    with pytest.raises(RuntimeError, match="detect_secrets_not_installed"):
        scanner("clean text\n")


# ---------------------------------------------------------------------------
# 4. B3 Real check-jsonschema==0.39.0 & pre-commit==4.7.0 Parity
# ---------------------------------------------------------------------------


def test_m3_b3_real_check_jsonschema_parity(tmp_path: Path) -> None:
    cj_bin = _find_tool_bin("check-jsonschema")
    pc_bin = _find_tool_bin("pre-commit")
    if cj_bin is None:
        if pc_bin is not None:
            pytest.fail("partial audit-tools install: pre-commit found without check-jsonschema")
        pytest.skip("optional check-jsonschema==0.39.0 not installed")

    cli_env = _isolated_env(tmp_path / "cj-home")
    cj_ver = subprocess.run(
        [str(cj_bin), "--version"],
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "0.39.0" in cj_ver.stdout

    # When check-jsonschema comes from the active Python env, jsonschema must also be importable
    same_venv_bin = cj_bin.parent.resolve() == Path(sys.executable).parent.resolve()
    has_jsonschema = importlib.util.find_spec("jsonschema") is not None
    if same_venv_bin:
        assert has_jsonschema, "jsonschema package missing in check-jsonschema environment"

    cases = [
        ("files/note.md", _valid_note_md(), True),
        ("files/bad.md", "---\nbad_only: 1\n---\nbody\n", False),
        ("meta/rules/m-kb-901.md", _valid_meta_md("m-kb-901"), True),
        ("meta/rules/m-bad-901.md", "---\nid: m-bad-901\nscope: base\n---\n", False),
    ]
    for path, content, expected_ok in cases:
        res_cli = validate_frontmatter_with_schema(
            path, content, backend="check-jsonschema", check_jsonschema_bin=cj_bin
        )
        res_bi = validate_frontmatter_with_schema(path, content, backend="builtin")
        assert res_cli.backend_used == "check-jsonschema"
        assert res_bi.backend_used == "builtin"
        assert res_cli.ok is expected_ok
        assert res_bi.ok is expected_ok
        if has_jsonschema:
            res_py = validate_frontmatter_with_schema(path, content, backend="jsonschema")
            assert res_py.backend_used == "jsonschema"
            assert res_py.ok is expected_ok


def test_m3_b3_real_precommit_4_7_0_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cj_bin = _find_tool_bin("check-jsonschema")
    pc_bin = _find_tool_bin("pre-commit")
    if pc_bin is None:
        if cj_bin is not None:
            pytest.fail("partial audit-tools install: check-jsonschema found without pre-commit")
        pytest.skip("optional pre-commit==4.7.0 not installed")
    assert cj_bin is not None, (
        "partial audit-tools install: pre-commit found without check-jsonschema"
    )

    env = _isolated_env(tmp_path / "pc-home")
    pc_ver = subprocess.run(
        [str(pc_bin), "--version"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "4.7.0" in pc_ver.stdout

    # Real pre-commit 4.7.0 hook execution via run_precommit_on_refs (temp HOME only)
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], env=env, check=True
    )
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], env=env, check=True)
    _git(work, "checkout", "-b", "main", env=env)

    hook_entry = (
        f"{shlex.quote(sys.executable)} -I -m memfw.meta.frontmatter_schema "
        f"--backend check-jsonschema --check-jsonschema-bin {shlex.quote(str(cj_bin))} --"
    )
    cfg = tmp_path / "ext" / ".pre-commit-config.yaml"
    cfg.parent.mkdir()
    cfg.write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {
                        "repo": "local",
                        "hooks": [
                            {
                                "id": "memfw-frontmatter-schema",
                                "name": "memfw-frontmatter-schema",
                                "language": "system",
                                "entry": hook_entry,
                                "files": r"^(meta|files)/.*\.md$",
                                "types": ["file"],
                            }
                        ],
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("XDG_CACHE_HOME", env["XDG_CACHE_HOME"])
    monkeypatch.setenv("PRE_COMMIT_HOME", env["PRE_COMMIT_HOME"])

    (work / "files").mkdir()
    (work / "files" / "ok.md").write_text(_valid_note_md(), encoding="utf-8")
    _git(work, "add", "--", "files/ok.md", env=env)
    _git(work, "commit", "-m", "valid note", env=env)
    _git(work, "push", "origin", "HEAD:refs/heads/main", env=env)
    c1 = _git(work, "rev-parse", "HEAD", env=env)

    findings_ok = run_precommit_on_refs(
        bare,
        "0" * 40,
        c1,
        config_path=cfg,
        precommit_bin=pc_bin,
        git_env=env,
        refname="refs/heads/main",
    )
    assert findings_ok == []

    # Invalid note push must be blocked fail-closed with precommit_failed
    (work / "files" / "bad.md").write_text("---\nbad_key: [1, 2]\n---\n", encoding="utf-8")
    _git(work, "add", "--", "files/bad.md", env=env)
    _git(work, "commit", "-m", "bad note", env=env)
    _git(work, "push", "origin", "HEAD:refs/heads/main", env=env)
    c2 = _git(work, "rev-parse", "HEAD", env=env)

    findings_bad = run_precommit_on_refs(
        bare,
        c1,
        c2,
        config_path=cfg,
        precommit_bin=pc_bin,
        git_env=env,
        refname="refs/heads/main",
    )
    assert len(findings_bad) == 1
    assert findings_bad[0].code == "precommit_failed"

    # Leading-dash path must be rejected BEFORE invoking pre-commit 4.7.0
    (work / "--evil.md").write_text(_valid_note_md(), encoding="utf-8")
    _git(work, "add", "--", "--evil.md", env=env)
    _git(work, "commit", "-m", "leading dash", env=env)
    _git(work, "push", "origin", "HEAD:refs/heads/main", env=env)
    c3 = _git(work, "rev-parse", "HEAD", env=env)

    findings_dash = run_precommit_on_refs(
        bare,
        c2,
        c3,
        config_path=cfg,
        precommit_bin=pc_bin,
        git_env=env,
        refname="refs/heads/main",
    )
    assert len(findings_dash) == 1
    assert findings_dash[0].code == "precommit_unsafe_path"


def test_m3_b3_missing_check_jsonschema_and_precommit_fail_closed(tmp_path: Path) -> None:
    res_cj = validate_frontmatter_with_schema(
        "files/note.md",
        _valid_note_md(),
        backend="check-jsonschema",
        check_jsonschema_bin=tmp_path / "missing-check-jsonschema",
    )
    assert res_cj.ok is False
    assert [f.code for f in res_cj.findings] == ["frontmatter_schema_backend_unavailable"]

    cfg = tmp_path / "ext" / ".pre-commit-config.yaml"
    cfg.parent.mkdir()
    cfg.write_text("repos: []\n", encoding="utf-8")
    findings_pc = run_precommit_on_refs(
        tmp_path,
        "0" * 40,
        "1" * 40,
        config_path=cfg,
        precommit_bin=tmp_path / "missing-pre-commit",
    )
    assert len(findings_pc) == 1
    assert findings_pc[0].code == "precommit_not_installed"
