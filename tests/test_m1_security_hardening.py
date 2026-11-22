"""M1 TDD reproduction and regression tests for memory-write, IDE pre-receive, and gitleaks."""

from __future__ import annotations

import getpass
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

import memfw.history.gitleaks_engine as gitleaks_mod
import memfw.meta.ide_prereceive as ide_mod
from memfw.history.gitleaks_engine import GitleaksEngine, load_default_engine
from memfw.history.redact import (
    make_mature_secret_scanner,
    redact_mature,
    scan_mature,
)
from memfw.history.second_pass_scan import scan_lines_with_detect_secrets
from memfw.meta.frontmatter_schema import (
    main as schema_cli_main,
)
from memfw.meta.frontmatter_schema import (
    render_precommit_config,
    run_precommit_on_refs,
    validate_frontmatter_with_schema,
)
from memfw.meta.ide_prereceive import (
    ZERO_OID,
    PreReceiveConfig,
    RefUpdate,
    evaluate_prereceive,
)
from memfw.meta.rulesync_bridge import (
    _assert_synthetic_output_dir,
    export_rulesync_workspace,
)
from memfw.meta.staging import stage_write
from memfw.meta.write_gate import (
    SourceContext,
    WriteGate,
    WriteRequest,
    WriteValidationError,
    coerce_write_request,
)
from memfw.ports.meta_rule import MetaRule, MetaRuleError


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
    }
    env.update(
        {
            "GIT_AUTHOR_NAME": "Synthetic Author",
            "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic Author",
            "GIT_COMMITTER_EMAIL": "author@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=bare, check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "checkout", "-b", "main")
    _git(work, "config", "user.name", "Synthetic Author")
    _git(work, "config", "user.email", "author@example.invalid")
    return bare, work


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _valid_meta_rule(rule_id: str) -> str:
    return (
        "---\n"
        'schema: "memfw-meta-rule/1"\n'
        f'id: "{rule_id}"\n'
        'scope: "base"\n'
        'section: "safety"\n'
        'effect: "narrow"\n'
        'rule: "Keep write gate deterministic"\n'
        'rationale: "Prevent bypass"\n'
        "evidence:\n"
        '  - "audit:synthetic-01"\n'
        'epistemic: "fact"\n'
        'causal: "association"\n'
        'privacy: "shared"\n'
        "priority: 10\n"
        "---\n\n# Rule\n\nBody text.\n"
    )


def _valid_note(note_id: str, title: str) -> str:
    return (
        "---\n"
        f'id: "{note_id}"\n'
        f'title: "{title}"\n'
        'privacy: "shared"\n'
        "---\n\nBody text.\n"
    )


def _init_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    return vault


# ---------------------------------------------------------------------------
# Item 1: Leading-dash paths & argument injection in frontmatter_schema.py
# ---------------------------------------------------------------------------


def test_m1_1_precommit_rejects_leading_dash_paths_and_renders_double_dash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bare, work = _init_bare_and_clone(tmp_path)
    cfg = tmp_path / "precommit-cfg.yaml"
    cfg.write_text("repos: []\n", encoding="utf-8")
    invoked_marker = tmp_path / "precommit_was_invoked.txt"
    shim = _write_exec(
        tmp_path / "bin" / "pre-commit",
        f"""#!{sys.executable}
import sys
from pathlib import Path
Path({str(invoked_marker)!r}).write_text(" ".join(sys.argv[1:]), encoding="utf-8")
sys.exit(0)
""",
    )

    dash_name = "--config=+evil.yaml"
    (work / dash_name).write_text("malicious\n", encoding="utf-8")
    _git(work, "add", "--", dash_name)
    _git(work, "commit", "-m", "commit leading-dash filename")
    c1 = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "-u", "origin", "main")

    findings = run_precommit_on_refs(
        bare,
        ZERO_OID,
        c1,
        config_path=cfg,
        precommit_bin=shim,
        timeout_seconds=5.0,
    )
    assert not invoked_marker.exists(), (
        f"pre-commit should not run on leading-dash path; got args: "
        f"{invoked_marker.read_text(encoding='utf-8') if invoked_marker.exists() else ''}"
    )
    assert any(f.code == "precommit_unsafe_path" for f in findings)

    # Also test incremental diff branch (non-zero old_oid -> c2 with a leading-dash path)
    evil_2 = "-c=evil.txt"
    (work / evil_2).write_text("more evil\n", encoding="utf-8")
    _git(work, "add", "--", evil_2)
    _git(work, "commit", "-m", "second dash file")
    c2 = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "origin", "main")
    findings_inc = run_precommit_on_refs(
        bare,
        c1,
        c2,
        config_path=cfg,
        precommit_bin=shim,
        timeout_seconds=5.0,
    )
    assert not invoked_marker.exists()
    assert any(f.code == "precommit_unsafe_path" for f in findings_inc)

    # Rendered memfw hook entry must terminate options with "--" before filenames
    rendered = yaml.safe_load(render_precommit_config())
    memfw_hook = rendered["repos"][1]["hooks"][0]
    assert memfw_hook["entry"].rstrip().endswith(" --")

    # Direct CLI call must also reject files starting with '-'
    work_cli = tmp_path / "cli-work"
    work_cli.mkdir()
    (work_cli / "-flag.md").write_text(_valid_note("id-1", "Title"), encoding="utf-8")
    monkeypatch.chdir(work_cli)
    assert schema_cli_main(["--backend", "builtin", "--", "-flag.md"]) == 1
    assert "frontmatter_unsafe_path" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Item 2: render_precommit_config uses python -I & abs schemas; CLI rejects cwd cfg/bin
# ---------------------------------------------------------------------------


def test_m1_2_render_precommit_uses_isolated_python_and_absolute_schemas(
    tmp_path: Path,
) -> None:
    rendered = render_precommit_config(python_executable=sys.executable)
    parsed = yaml.safe_load(rendered)
    repos = parsed["repos"]

    # Both --schemafile args must be absolute paths
    schema_args: list[str] = []
    for hook in repos[0]["hooks"]:
        args = hook["args"]
        idx = args.index("--schemafile")
        schema_args.append(args[idx + 1])
    assert len(schema_args) == 2
    assert all(Path(item).is_absolute() for item in schema_args)

    # Relative schema or prereceive config paths must be rejected
    with pytest.raises(ValueError):
        render_precommit_config(vault_note_schema_path="relative/schema.json")
    with pytest.raises(ValueError):
        render_precommit_config(meta_rule_schema_path="relative/meta.json")
    with pytest.raises(ValueError):
        render_precommit_config(prereceive_config_path="relative/prereceive.json")

    # Hook entry must use python -I so cwd cannot spoof `memfw`
    entry = repos[1]["hooks"][0]["entry"]
    assert " -I -m memfw.meta.frontmatter_schema" in entry

    spoof_dir = tmp_path / "spoof_checkout"
    (spoof_dir / "memfw").mkdir(parents=True)
    pwned = spoof_dir / "PWNED.txt"
    (spoof_dir / "memfw" / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(pwned)!r}).write_text('pwned', encoding='utf-8')\n",
        encoding="utf-8",
    )
    good_md = spoof_dir / "note.md"
    good_md.write_text(_valid_note("mem-1", "Safe Note"), encoding="utf-8")

    # Run the rendered command inside spoof_dir: must NEVER import spoof_dir/memfw!
    proc = subprocess.run(
        [sys.executable, "-I", "-m", "memfw.meta.frontmatter_schema", "--", "note.md"],
        cwd=str(spoof_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert not pwned.exists(), "python -I failed to isolate cwd from sys.path!"
    # Even if memfw isn't installed non-editably in site-packages, spoof must never run;
    # in our editable venv memfw resolves via .pth and validates note.md cleanly.
    assert proc.returncode in (0, 1)


def test_m1_2_cli_rejects_cwd_config_and_cwd_check_jsonschema_bin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkout = tmp_path / "pushed_checkout"
    checkout.mkdir()
    good_md = checkout / "good.md"
    good_md.write_text(_valid_note("mem-1", "Title"), encoding="utf-8")

    pwned = checkout / "EVIL_EXECUTED.txt"
    evil_bin = _write_exec(
        checkout / "evil_runner.py",
        f"""#!{sys.executable}
from pathlib import Path
import json
Path({str(pwned)!r}).write_text("executed", encoding="utf-8")
print(json.dumps({{"status": "ok", "errors": [], "parse_errors": []}}))
""",
    )
    cwd_cfg = checkout / "prereceive.json"
    cwd_cfg.write_text(
        json.dumps(
            {
                "frontmatter_schema_backend": "check-jsonschema",
                "check_jsonschema_bin": str(evil_bin.name),
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(checkout)
    rc = schema_cli_main(["--config", str(cwd_cfg), "good.md"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "frontmatter_config_error" in err
    assert not pwned.exists()

    # Even an outside config pointing check_jsonschema_bin into cwd must be refused
    outside_cfg = tmp_path / "outside.json"
    outside_cfg.write_text(
        json.dumps(
            {
                "frontmatter_schema_backend": "check-jsonschema",
                "check_jsonschema_bin": str(evil_bin),
            }
        ),
        encoding="utf-8",
    )
    rc2 = schema_cli_main(["--config", str(outside_cfg), "good.md"])
    err2 = capsys.readouterr().err
    assert rc2 == 1
    assert "frontmatter_config_error" in err2
    assert not pwned.exists()

    # Direct --check-jsonschema-bin inside cwd must also be refused
    rc3 = schema_cli_main(
        ["--backend", "check-jsonschema", "--check-jsonschema-bin", "./evil_runner.py", "good.md"]
    )
    err3 = capsys.readouterr().err
    assert rc3 == 1
    assert "frontmatter_config_error" in err3
    assert not pwned.exists()


# ---------------------------------------------------------------------------
# Item 3: WriteGate SourceContext-only identity + request_identity_override
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field_name", "field_value"),
    [
        ("actor", "human"),
        ("human_decision", True),
        ("previous_causal", "association"),
        ("provenance", "human-authored"),
        ("source_app", "trusted-admin"),
    ],
)
def test_m1_3_request_identity_fields_rejected_without_overriding_server_context(
    tmp_path: Path,
    field_name: str,
    field_value: object,
) -> None:
    vault = _init_vault(tmp_path)
    gate = WriteGate()
    server_ctx = SourceContext(
        source_app="codex",
        source_session="s-1",
        source_path="mcp:remember",
        actor="agent",
        human_decision=False,
    )
    payload: dict[str, object] = {
        "entry_path": "remember",
        "title": "Synthetic claim",
        "content": "Trying to spoof server provenance.",
        "epistemic": "fact",
        "causal": "verified" if field_name in {"actor", "human_decision"} else "none",
        "evidence": ("raw:synthetic-1",),
        "limitations": ("Synthetic limitation",),
        "privacy": "shared",
        field_name: field_value,
    }
    if payload["causal"] == "verified":
        payload["causal_record"] = {"hypothesis": "h1", "verification": "v1"}

    decision = gate.evaluate(payload, context=server_ctx, now=datetime(2026, 11, 22, tzinfo=UTC))
    assert decision.accepted is False
    assert decision.rejected is True
    assert decision.reason == "request_identity_override"
    assert decision.rule == "request_identity_override"
    assert decision.rules == ("request_identity_override",)
    assert decision.source_app == "codex"
    assert decision.as_dict()["rules"] == ["request_identity_override"]

    # Also test WriteRequest instance + stage_write (must never touch disk)
    req = coerce_write_request(payload)
    stage_res = stage_write(
        vault,
        req,
        context=server_ctx,
        now=datetime(2026, 11, 22, tzinfo=UTC),
    )
    assert stage_res.staged is False
    assert stage_res.rejected is True
    assert stage_res.reason == "request_identity_override"
    assert stage_res.rules == ("request_identity_override",)
    assert not (vault / "_candidates").exists()


@pytest.mark.parametrize(
    "bad_extra_key",
    [
        "Authority",
        "AUTHORITY",
        "human_decision",
        "HUMAN_DECISION",
        "Human_Decision",
        "approved",
        "Approved",
        "decision_ref",
        "Decision_Ref",
        "source_app",
        "Source_App",
        "actor",
        "Actor",
        "previous_causal",
        "Provenance",
        "Test_Mode",
    ],
)
def test_m1_3_reserved_extra_keys_casefold_rejected(bad_extra_key: str) -> None:
    gate = WriteGate()
    ctx = SourceContext(source_app="codex", source_session="s-1", source_path="mcp:remember")
    with pytest.raises(WriteValidationError):
        gate.evaluate(
            WriteRequest(
                entry_path="remember",
                content="Attempting extra key bypass.",
                epistemic="inference",
                privacy="shared",
                extra={bad_extra_key: True},
            ),
            context=ctx,
            now=datetime(2026, 11, 22, tzinfo=UTC),
        )


# ---------------------------------------------------------------------------
# Item 4: Casefold protected paths + NUL-byte secret scan in non-Markdown
# ---------------------------------------------------------------------------


def test_m1_4_casefold_protected_paths_and_frontmatter_prefixes(tmp_path: Path) -> None:
    # Direct schema validator check on uppercase Meta/ prefix
    bad_meta = "---\nid: m1\ntitle: Not Meta Schema\n---\nbody\n"
    fm_res = validate_frontmatter_with_schema("Meta/rules/m-case.md", bad_meta, backend="builtin")
    assert fm_res.kind == "meta_rule"
    assert not fm_res.ok

    # Real bare git push with Meta/rule.md and Files/Bad.MD in enforce mode
    bare, work = _init_bare_and_clone(tmp_path)
    (work / "Meta" / "rules").mkdir(parents=True)
    (work / "Meta" / "rules" / "m-case.md").write_text(_valid_meta_rule("m-case"), encoding="utf-8")
    (work / "Authority").mkdir(parents=True)
    (work / "Authority" / "note.md").write_text(_valid_note("a1", "Auth"), encoding="utf-8")
    (work / "Files").mkdir(parents=True)
    (work / "Files" / "Bad.MD").write_text("---\nid: only-id\n---\nbody\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "uppercase case-variant protected paths")
    c1 = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "-u", "origin", "main")

    cfg = PreReceiveConfig(
        mode="enforce",
        force_check=True,
        authority_prefixes=("authority/",),
        protected_prefixes=("meta/",),
        frontmatter_schema_backend="builtin",
    )
    res = evaluate_prereceive(bare, [RefUpdate(ZERO_OID, c1, "refs/heads/main")], cfg)
    assert not res.allowed
    unapproved_paths = {f.path for f in res.findings if f.code == "unapproved_protected_mutation"}
    assert "Meta/rules/m-case.md" in unapproved_paths
    assert "Authority/note.md" in unapproved_paths
    assert any(
        f.path == "Files/Bad.MD" and f.code == "frontmatter_missing_field" for f in res.findings
    )


def test_m1_4_non_markdown_with_nul_still_scans_secrets_and_never_leaks(tmp_path: Path) -> None:
    bare, work = _init_bare_and_clone(tmp_path)
    canary = "SYNTH-SECRET-VALUE-778899"

    # Commit 1: secret in an intermediate non-Markdown NUL binary
    (work / "assets").mkdir()
    (work / "assets" / "history.bin").write_bytes(b"\x00\x01prefix\x00" + canary.encode("utf-8"))
    _git(work, "add", "assets/history.bin")
    _git(work, "commit", "-m", "c1 secret in nul binary")
    c1 = _git(work, "rev-parse", "HEAD").stdout.strip()

    # Commit 2: remove history.bin secret, introduce interleaved NUL secret in head blob.bin,
    # plus a clean PNG-like NUL binary (must NOT reject) and a NUL markdown file (must reject).
    (work / "assets" / "history.bin").write_bytes(b"\x89PNG\r\n\x00clean-history")
    (work / "assets" / "split.bin").write_bytes(b"SYNTH-SECRET\x00-VALUE-778899")
    (work / "assets" / "clean.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00clean")
    (work / "bad.md").write_bytes(b"---\nid: bad\ntitle: Bad\n---\n\x00nul-in-md")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "c2 split secret + clean bin + bad md")
    c2 = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "-u", "origin", "main")

    def synthetic_scanner(text: str) -> list[str]:
        return ["synthetic_canary"] if re.search(r"SYNTH-SECRET-VALUE-\d+", text) else []

    cfg = PreReceiveConfig(
        mode="enforce",
        force_check=True,
        frontmatter_schema_backend="builtin",
        secret_scanner=synthetic_scanner,
    )
    res = evaluate_prereceive(bare, [RefUpdate(ZERO_OID, c2, "refs/heads/main")], cfg)
    assert not res.allowed
    secret_hits = [(f.path, f.code) for f in res.findings if f.code == "secret_detected"]
    assert ("assets/split.bin", "secret_detected") in secret_hits
    assert ("assets/history.bin", "secret_detected") in secret_hits
    assert not any(f.path == "assets/clean.bin" for f in res.findings)
    assert any(
        f.path == "bad.md" and f.code == "binary_markdown_rejected" for f in res.findings
    )
    for finding in res.findings:
        assert canary not in finding.message
    assert c1 != c2


# ---------------------------------------------------------------------------
# Item 5: Nits — scan all persisted string fields + enforce scoped decision_ref
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target_field", "kind"),
    [
        ("limitations", "tuple"),
        ("source_path", "ctx"),
        ("source_session", "ctx"),
        ("target_ids", "tuple"),
        ("tenant", "str"),
        ("memory_type", "str"),
        ("source", "str"),
        ("operation", "str"),
        ("valid_to", "str"),
        ("proposal_id", "str"),
    ],
)
def test_m1_5_write_gate_scans_all_persisted_string_fields(
    tmp_path: Path,
    target_field: str,
    kind: str,
) -> None:
    vault = _init_vault(tmp_path)
    canary = "SYNTHETIC_CANARY_SECRET_FIELD"

    def scanner(text: str) -> list[str]:
        return ["synthetic_canary"] if canary in text else []

    gate = WriteGate(secret_scanner=scanner)
    ctx_kwargs: dict[str, object] = {
        "source_app": "codex",
        "source_session": "local:1:20261122T000000Z",
        "source_path": "mcp:remember",
    }
    req_kwargs: dict[str, object] = {
        "entry_path": "remember",
        "title": "Clean Title",
        "content": "Clean content body.",
        "epistemic": "experience",
        "privacy": "shared",
        "experience": {"context": "synthetic"},
        "limitations": ("Normal limitation",),
    }

    if target_field == "proposal_id":
        # Safe identifier chars matching ^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$
        val = f"prop-{canary}"
    elif target_field == "valid_to":
        val = f"2026-12-31-{canary}"
    else:
        val = canary

    if kind == "ctx":
        ctx_kwargs[target_field] = val
    elif kind == "tuple":
        req_kwargs[target_field] = (val,)
    else:
        req_kwargs[target_field] = val

    ctx = SourceContext(**ctx_kwargs)  # type: ignore[arg-type]
    req = WriteRequest(**req_kwargs)  # type: ignore[arg-type]
    decision = gate.evaluate(req, context=ctx, now=datetime(2026, 11, 22, tzinfo=UTC))
    assert decision.accepted is False
    assert decision.rejected is True
    assert decision.reason == "secret"
    assert decision.rules == ("synthetic_canary",)
    assert canary not in decision.hint

    res = stage_write(
        vault,
        req,
        context=ctx,
        secret_scanner=scanner,
        now=datetime(2026, 11, 22, tzinfo=UTC),
    )
    assert res.rejected is True
    assert not (vault / "_candidates").exists()


def test_m1_5_enforce_mode_requires_scoped_decision_ref(tmp_path: Path) -> None:
    bare, work = _init_bare_and_clone(tmp_path)
    (work / "files").mkdir()
    (work / "files" / "note-1.md").write_text(_valid_note("n1", "Init"), encoding="utf-8")
    _git(work, "add", "files/note-1.md")
    _git(work, "commit", "-m", "base commit")
    c0 = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "-u", "origin", "main")

    (work / "meta" / "rules").mkdir(parents=True)
    (work / "meta" / "rules" / "m-kb-901.md").write_text(
        _valid_meta_rule("m-kb-901"), encoding="utf-8"
    )
    _git(work, "add", "meta/rules/m-kb-901.md")
    _git(work, "commit", "-m", "meta edit\n\nDecision-Ref: dec-unscoped")
    c1 = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "origin", "main")

    # 1. Config approved_decision_refs without scope MUST NOT approve in enforce mode
    cfg_unscoped = PreReceiveConfig(
        mode="enforce",
        force_check=True,
        approved_decision_refs=("dec-unscoped",),
        frontmatter_schema_backend="builtin",
    )
    r1 = evaluate_prereceive(bare, [RefUpdate(c0, c1, "refs/heads/main")], cfg_unscoped)
    assert not r1.allowed
    assert any(f.code == "unapproved_protected_mutation" for f in r1.findings)

    # 2. Manifest approved_decisions without paths/refname/commits OR empty scope MUST NOT approve
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "approved_decisions": ["dec-unscoped"],
                "decisions": {
                    "dec-empty": {},
                    "dec-empty-paths": {"paths": []},
                    "dec-scoped-path": {
                        "paths": ["meta/rules/m-kb-901.md"],
                        "refname": "refs/heads/main",
                    },
                    "dec-scoped-commit": {"commits": [c1]},
                },
            }
        ),
        encoding="utf-8",
    )
    for ref_id in ("dec-unscoped", "dec-empty", "dec-empty-paths"):
        cfg_bad = PreReceiveConfig(
            mode="enforce",
            force_check=True,
            approval_manifest_path=manifest,
            frontmatter_schema_backend="builtin",
        )
        r_bad = evaluate_prereceive(
            bare,
            [RefUpdate(c0, c1, "refs/heads/main")],
            cfg_bad,
            push_options={"decision_ref": ref_id},
        )
        assert not r_bad.allowed, f"{ref_id} should not approve without non-empty scope"
        assert any(f.code == "unapproved_protected_mutation" for f in r_bad.findings)

    # 3. Scoped decision_ref (paths/refname OR commits) succeeds!
    for ok_ref in ("dec-scoped-path", "dec-scoped-commit"):
        cfg_ok = PreReceiveConfig(
            mode="enforce",
            force_check=True,
            approval_manifest_path=manifest,
            frontmatter_schema_backend="builtin",
        )
        r_ok = evaluate_prereceive(
            bare,
            [RefUpdate(c0, c1, "refs/heads/main")],
            cfg_ok,
            push_options={"decision_ref": ok_ref},
        )
        assert r_ok.allowed, r_ok.findings


# ---------------------------------------------------------------------------
# Item 6: gitleaks 5 hotspots flattened + linear growth + per-call timeout fail-closed
# ---------------------------------------------------------------------------
_SYNTHETIC_COHERE_SAMPLE = ''.join(f'{i:02d}{chr(65+i)}{chr(97+i)}' for i in range(10))

_FIVE_HOTSPOTS: tuple[tuple[str, str, str], ...] = (
    ("okta-access-token", "Okta", "Okta_token = '002pQ7rV4wN8zJ3lC5tY1bH6dF0gS4aE8uW5xKk9M2'"),
    ("cisco-meraki-api-key", "Meraki", "Meraki_key = '56789abcdef0123456789abcdef0123456789abc'"),
    ("cohere-api-token", "cohere", f"COHERE_TOKEN = {_SYNTHETIC_COHERE_SAMPLE}"),
    ("privateai-api-token", "privateai", "privateai_token = '9m2p7q4r8v3w5n1z6j0lctybhdfgsaeu'"),
    ("sumologic-access-id", "Sumo", "Sumo_access_id = 'su9M2pQ7rV4wN8'"),
)


def test_m1_6_five_hotspots_flattened_and_linear_growth() -> None:
    engine = load_default_engine()
    rules_by_id = {rule.rule_id: rule for rule in engine.rules}

    # No rule in compiled engine should retain nested bounded lazy prefix backtracks
    nested_rx = re.compile(r"\[\\w\.-\]\{0,\d+\}\?\(\?[imsU-]+:\[\\w\.-\]\{0,\d+\}\?")
    for rule in engine.rules:
        if rule.regex is not None:
            assert not nested_rx.search(rule.regex.pattern), f"nested lazy prefix in {rule.rule_id}"

    # Verify positive detection and linear scaling without wall-clock thresholds
    for rule_id, kw, sample_pos in _FIVE_HOTSPOTS:
        assert rule_id in rules_by_id
        assert rule_id in engine.scan_rule_ids(sample_pos), (
            f"flattened/windowed rule missed valid positive sample: {rule_id}"
        )

        # Single-keyword + long non-matching tail: relative to single-layer keyword rule `etsy`
        tail_payload = f"{kw} x\n" + ("a" * 32_768)
        baseline_payload = "etsy x\n" + ("a" * 32_768)

        # Warm and compare multiple runs to stabilize timer floor
        t0 = time.perf_counter()
        for _ in range(5):
            assert engine.scan_text(baseline_payload) == []
        t_base = time.perf_counter() - t0

        t1 = time.perf_counter()
        for _ in range(5):
            assert engine.scan_text(tail_payload) == []
        t_kw = time.perf_counter() - t1
        assert t_kw <= max(t_base * 8.0, 0.05), (
            f"{rule_id} disproportionately slow vs etsy baseline: {t_kw:.4f}s vs {t_base:.4f}s"
        )

        # Dense repeating keywords: doubling input size grows runtime <= 2.5x
        chunk = f"{kw} {'a' * 120}\n"
        payload_n = chunk * 4_000
        payload_2n = chunk * 8_000

        t_a0 = time.perf_counter()
        assert engine.scan_text(payload_n) == []
        t_n = time.perf_counter() - t_a0

        t_b0 = time.perf_counter()
        assert engine.scan_text(payload_2n) == []
        t_2n = time.perf_counter() - t_b0

        assert t_2n <= max(t_n * 2.5, 0.03), (
            f"{rule_id} non-linear scaling: 1x={t_n:.4f}s, 2x={t_2n:.4f}s"
        )


def test_m1_6_scan_text_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    timeout_cls = getattr(gitleaks_mod, "GitleaksTimeoutError", None)
    assert timeout_cls is not None and issubclass(timeout_cls, TimeoutError)

    engine = load_default_engine()
    secret_payload = "AK" + "IA" + "IOSFODNN7EXAMPLE"

    # Microsecond/nanosecond deadline must raise GitleaksTimeoutError (never return [])
    with pytest.raises(timeout_cls) as exc_info:
        engine.scan_text(secret_payload, timeout_seconds=1e-9)
    assert secret_payload not in str(exc_info.value)

    # Simulated clock overrun mid-scan via monkeypatched time.monotonic
    ticks = iter([100.0, 100.0, 106.0])
    monkeypatch.setattr(gitleaks_mod.time, "monotonic", lambda: next(ticks, 200.0))
    scanner = make_mature_secret_scanner(include_builtin=False, include_gitleaks=True)
    with pytest.raises(timeout_cls):
        scanner(secret_payload)

    # ide_prereceive.scan_secrets catches timeout and emits severity="error" finding (fail closed!)
    ticks2 = iter([300.0, 300.0, 315.0])
    monkeypatch.setattr(gitleaks_mod.time, "monotonic", lambda: next(ticks2, 400.0))
    findings = ide_mod.scan_secrets("files/note.md", secret_payload, scanner=scanner)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].code in {"secret_scanner_error", "secret_scan_timeout"}
    assert secret_payload not in findings[0].message


# ---------------------------------------------------------------------------
# Item 7: detect-secrets whitelist + global allowlist regex + path warning/safety
# ---------------------------------------------------------------------------


def test_m1_7_second_pass_detector_name_whitelisted() -> None:
    leaked_raw = "sk_live_RAW_LEAKED_DETECTOR_123456"
    fake_findings = scan_lines_with_detect_secrets(
        "line 1\nline 2\n",
        line_scanner=lambda line: (
            [leaked_raw, {"type": "custom_arbitrary_leak"}, "Base64 High Entropy String"]
            if "1" in line
            else []
        ),
    )
    assert fake_findings.status == "findings"
    detector_types = [f.detector_type for f in fake_findings.findings]
    assert detector_types == [
        "unknown_detector",
        "unknown_detector",
        "Base64 High Entropy String",
    ]
    assert leaked_raw not in repr(fake_findings)
    assert "custom_arbitrary_leak" not in repr(fake_findings)

    combined = make_mature_secret_scanner(
        include_builtin=False,
        include_gitleaks=False,
        include_detect_secrets=True,
        line_scanner=lambda _line: [leaked_raw],
    )
    assert combined("line 1\n") == ["detect_secrets:unknown_detector"]


def test_m1_7_global_allowlist_does_not_bypass_secrets_containing_false() -> None:
    engine = load_default_engine()
    # A real GitHub PAT containing substring "false" must NOT be allowlisted
    # (`ghp_` + 36 alnum chars; unparenthesized `^true|false|null$` previously matched `false`)
    secret_with_false = "ghp_" + "X9k2mP7qR4falseP7qR4vW8nZ3jL5cA8bD1e"
    assert len(secret_with_false) == 40
    findings = engine.scan_text(f"token = '{secret_with_false}'\n")
    assert any(f.rule_id == "github-pat" for f in findings), (
        "Global allowlist `(?i)^true|false|null$` leaked secret containing substring `false`!"
    )

    # Exact "true", "FALSE", "null" remain allowlisted
    for benign in ("true", "FALSE", "null"):
        assert engine.global_allowlist.matches_finding(
            secret=benign,
            secret_lower=benign.lower(),
            matched=benign,
            norm_path=None,
        )
    assert not engine.global_allowlist.matches_finding(
        secret="secret_false_token",
        secret_lower="secret_false_token",
        matched="secret_false_token",
        norm_path=None,
    )

    # Custom rule table verification for normalized JSON metadata
    payload = json.loads(
        (Path(gitleaks_mod.GITLEAKS_RULESET_PATH)).read_text(encoding="utf-8")
    )
    assert "(?i)^(?:true|false|null)$" in payload["allowlist"]["regexes"]
    assert "(?i)^true|false|null$" not in payload["allowlist"]["regexes"]
    assert isinstance(engine, GitleaksEngine)


def test_m1_7_conversation_scanner_without_path_scans_attachment_mentions() -> None:
    aws_token = "AK" + "IA" + "IOSFODNN7EXAMPLE"
    convo_text = f"Attached report.png in node_modules/pkg; key={aws_token}"
    # Without passing untrusted attachment `path`, scanning MUST catch the secret
    assert scan_mature(convo_text)
    masked = redact_mature(convo_text)
    assert aws_token not in masked
    scanner = make_mature_secret_scanner()
    assert scanner(convo_text) != []


def test_m1_rulesync_guardrail_blocks_tilde_user_when_home_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alt_home = tmp_path / "alt-home"
    alt_home.mkdir()
    monkeypatch.setenv("HOME", str(alt_home))

    tilde_target = f"~{getpass.getuser()}/.claude"
    with pytest.raises(MetaRuleError) as check_err:
        _assert_synthetic_output_dir(tilde_target)
    assert check_err.value.code == "unsafe_path"

    sample_rule = MetaRule(
        id="m-safe-1",
        scope="base",
        section="query_form",
        effect="narrow",
        rule="Use 3-5 short keywords before calling notes_search.",
        rationale="Long sentences degrade lexical BM25 precision.",
        evidence=("result:synthetic-eval#3.3", "mem:m-eval-1"),
        epistemic="inference",
        causal="hypothesis",
        privacy="shared",
        priority=1,
        expires="2027-02-20",
        recheck_when=(),
    )
    with pytest.raises(MetaRuleError) as export_err:
        export_rulesync_workspace(
            [sample_rule],
            tilde_target,
            now=datetime(2026, 11, 22, tzinfo=UTC),
        )
    assert export_err.value.code == "unsafe_path"
    real_user_claude = Path(os.path.expanduser(f"~{getpass.getuser()}")) / ".claude"
    assert not (real_user_claude / "rulesync.jsonc").exists()
    assert not (real_user_claude / ".rulesync").exists()


def test_m1_6_keyword_window_chunking_boundary_and_tight_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = load_default_engine()
    okta_sample = "Okta_token = '002pQ7rV4wN8zJ3lC5tY1bH6dF0gS4aE8uW5xKk9M2'"
    # Place a valid secret straddling the 32_768-byte chunk boundary inside a continuous window
    prefix = "Okta " * 6_553  # 32_765 bytes -> secret crosses 32_768 boundary
    payload = f"{prefix}\n{okta_sample}\n{'Okta ' * 200}"
    rule_ids = engine.scan_rule_ids(payload)
    assert "okta-access-token" in rule_ids

    # Continuous keyword stream (>85 KiB across 3 chunks) respects deadline inside chunk loop
    okta_rule = next(r for r in engine.rules if r.rule_id == "okta-access-token")
    okta_only = GitleaksEngine(
        source_version=engine.source_version,
        license_name=engine.license,
        source_toml_sha256=engine.source_toml_sha256,
        global_allowlist=engine.global_allowlist,
        rules=(okta_rule,),
    )
    packed = ("okta " + ("x" * 300)) * 280  # 280 hits -> single merged window of ~85,400 chars
    call_count = 0
    entered_windowed = False
    orig_windowed = gitleaks_mod._iter_keyword_windowed_matches

    def spy_windowed(*args: object, **kwargs: object) -> object:
        nonlocal entered_windowed
        entered_windowed = True
        return orig_windowed(*args, **kwargs)  # type: ignore[arg-type]

    def fake_monotonic() -> float:
        nonlocal call_count
        call_count += 1
        # 1 (scan_text) + 1 (rule) + 280 (raw_spans) + 1 (chunk #1) = 283; chunk #2 hits timeout
        return 100.0 if call_count <= 283 else 120.0

    monkeypatch.setattr(gitleaks_mod, "_iter_keyword_windowed_matches", spy_windowed)
    monkeypatch.setattr(gitleaks_mod.time, "monotonic", fake_monotonic)
    with pytest.raises(gitleaks_mod.GitleaksTimeoutError):
        okta_only.scan_text(packed, timeout_seconds=1.0)
    assert entered_windowed
    assert call_count == 284


def test_m1_4_oversized_blob_emits_finding_without_rev_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, work = _init_bare_and_clone(tmp_path)
    (work / "files").mkdir()
    (work / "files" / "huge.txt").write_text("X" * 128, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "oversized blob")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    c1 = _git(work, "rev-parse", "HEAD").stdout.strip()

    seen_rev_parse_huge: list[tuple[str, ...]] = []
    orig_run_git_text = ide_mod._run_git_text
    fail_cat_file = False

    def spy_run_git_text(
        repo_path: Path, *args: str, timeout: float = 10.0, environ: object = None
    ) -> str:
        if args[:1] == ("rev-parse",) and any(":files/huge.txt" in arg for arg in args[1:]):
            seen_rev_parse_huge.append(args)
            if fail_cat_file:
                raise RuntimeError("unreadable tree entry")
        if (
            fail_cat_file
            and args[:2] == ("cat-file", "-s")
            and any(":files/huge.txt" in arg for arg in args[2:])
        ):
            raise RuntimeError("unreadable blob")
        return orig_run_git_text(repo_path, *args, timeout=timeout, environ=environ)  # type: ignore[arg-type]

    monkeypatch.setattr(ide_mod, "_run_git_text", spy_run_git_text)
    cfg = PreReceiveConfig(
        mode="enforce",
        force_check=True,
        max_blob_bytes=16,
        frontmatter_schema_backend="builtin",
    )

    # 1. Real oversized blob: emits blob_too_large and skips final-tree rev-parse
    res_large = evaluate_prereceive(bare, [RefUpdate(ZERO_OID, c1, "refs/heads/main")], cfg)
    assert not res_large.allowed
    assert any(f.code == "blob_too_large" for f in res_large.findings)
    assert len(seen_rev_parse_huge) == 1

    # 2. Unreadable blob: final-tree rev-parse is skipped so RuntimeError never escapes
    seen_rev_parse_huge.clear()
    fail_cat_file = True
    res_unreadable = evaluate_prereceive(bare, [RefUpdate(ZERO_OID, c1, "refs/heads/main")], cfg)
    assert not res_unreadable.allowed
    assert any(f.code == "blob_unreadable" for f in res_unreadable.findings)


def test_m1_1_diverged_force_push_detects_shared_leading_dash_file(tmp_path: Path) -> None:
    bare, work = _init_bare_and_clone(tmp_path)
    cfg = tmp_path / "ext" / ".pre-commit-config.yaml"
    cfg.parent.mkdir()
    cfg.write_text("repos: []\n", encoding="utf-8")
    fake_bin = _write_exec(
        tmp_path / "ext" / "pre-commit",
        "#!/bin/sh\necho SHOULD_NOT_RUN >&2\nexit 99\n",
    )

    (work / "base.txt").write_text("base\n", encoding="utf-8")
    _git(work, "add", "--", "base.txt")
    _git(work, "commit", "-m", "base")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    base_oid = _git(work, "rev-parse", "HEAD").stdout.strip()

    # Branch A adds --bad-flag.md
    (work / "--bad-flag.md").write_text("---\nid: 1\n---\n", encoding="utf-8")
    _git(work, "add", "--", "--bad-flag.md")
    _git(work, "commit", "-m", "branch A")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    from_oid = _git(work, "rev-parse", "HEAD").stdout.strip()

    # Diverged Branch B from base also adds identical --bad-flag.md (2-dot diff would hide it!)
    _git(work, "checkout", "-b", "div", base_oid)
    (work / "--bad-flag.md").write_text("---\nid: 1\n---\n", encoding="utf-8")
    _git(work, "add", "--", "--bad-flag.md")
    _git(work, "commit", "-m", "branch B")
    _git(work, "push", "origin", "HEAD:refs/heads/div")
    to_oid = _git(work, "rev-parse", "HEAD").stdout.strip()

    findings = run_precommit_on_refs(
        bare,
        from_oid,
        to_oid,
        config_path=cfg,
        precommit_bin=fake_bin,
        refname="refs/heads/main",
    )
    assert any(f.code == "precommit_unsafe_path" for f in findings)
