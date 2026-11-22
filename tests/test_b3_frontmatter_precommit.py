"""Tests for B3 JSON Schema frontmatter validation and pre-commit integration."""

from __future__ import annotations

import io
import json
import math
import os
import stat
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml

from memfw.meta.frontmatter_schema import (
    ALLOWED_SCHEMA_BACKENDS,
    CheckFinding,
    _is_zero_oid,
    _schema_with_ecma_anchors,
    extract_frontmatter,
    load_frontmatter_schema,
    render_precommit_config,
    run_precommit_on_refs,
    schema_file_path,
    to_jsonable_frontmatter,
    validate_frontmatter_with_schema,
)
from memfw.meta.frontmatter_schema import (
    main as schema_cli_main,
)
from memfw.meta.ide_prereceive import (
    ZERO_OID,
    PreReceiveConfig,
    RefUpdate,
    evaluate_prereceive,
    render_hook_script,
    validate_frontmatter,
)
from memfw.meta.ide_prereceive import (
    main as prereceive_cli_main,
)


def _git(
    cwd: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
    )
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc


def _init_bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "bare.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare")
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")

    work = tmp_path / "work"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "checkout", "-b", "main")
    _git(work, "config", "user.name", "ide-author")
    _git(work, "config", "user.email", "ide-author@example.invalid")
    _git(work, "config", "commit.gpgsign", "false")
    return bare, work


def _install_hook(bare: Path, config_path: Path) -> Path:
    hook_path = bare / "hooks" / "pre-receive"
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(render_hook_script(sys.executable, config_path), encoding="utf-8")
    hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook_path


def _write_executable_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _valid_note_md(note_id: str = "mem-001", title: str = "Synthetic Note") -> str:
    return (
        "---\n"
        f"id: {note_id}\n"
        f"title: {title}\n"
        "privacy: shared\n"
        "epistemic: fact\n"
        "causal: none\n"
        "created_at: 2026-11-22T00:00:00Z\n"
        "---\n"
        f"# {title}\n\n"
        "Deterministic note body.\n"
    )


def _valid_meta_rule_md(
    rule_id: str = "m-kb-001",
    *,
    extra_lines: str = "",
) -> str:
    return (
        "---\n"
        "schema: memfw-meta-rule/1\n"
        f"id: {rule_id}\n"
        "scope: base\n"
        "section: query_form\n"
        "effect: narrow\n"
        'rule: "Rewrite knowledge queries into 3-5 concise keywords."\n'
        'rationale: "Synthetic benchmark evidence."\n'
        "evidence:\n"
        "  - result:synthetic-bench#1\n"
        "epistemic: inference\n"
        "causal: hypothesis\n"
        "privacy: shared\n"
        "priority: 1\n"
        f"{extra_lines}"
        "---\n"
        "Synthetic rule body.\n"
    )


def test_packaged_schemas_are_valid_draft_2020_12_and_json_conversion() -> None:
    note_path = schema_file_path("vault_note")
    meta_path = schema_file_path("meta_rule")
    assert note_path.is_file()
    assert meta_path.is_file()

    note_schema = load_frontmatter_schema("vault_note")
    meta_schema = load_frontmatter_schema("meta_rule")

    for schema in (note_schema, meta_schema):
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert isinstance(schema["required"], list)

    assert note_schema["additionalProperties"] is True
    assert set(note_schema["required"]) == {"id", "title"}
    expected_note_props = {
        "privacy",
        "epistemic",
        "causal",
        "created_at",
        "updated_at",
        "valid_from",
        "valid_to",
        "expires",
    }
    assert expected_note_props <= set(note_schema["properties"])

    assert meta_schema["additionalProperties"] is False
    assert set(meta_schema["required"]) == {
        "schema",
        "id",
        "scope",
        "section",
        "effect",
        "rule",
        "rationale",
        "evidence",
        "epistemic",
        "causal",
        "privacy",
        "priority",
    }
    assert meta_schema["properties"]["schema"]["const"] == "memfw-meta-rule/1"
    assert meta_schema["properties"]["effect"]["const"] == "narrow"
    assert meta_schema["properties"]["rule"]["maxLength"] == 200
    assert meta_schema["properties"]["privacy"]["enum"] == ["public", "shared"]
    assert meta_schema["properties"]["priority"] == {
        "type": "integer",
        "minimum": 1,
        "not": {"type": "boolean"},
    }

    converted = to_jsonable_frontmatter(
        {
            "expires": date(2027, 2, 20),
            "created_at": datetime(2026, 11, 22, 12, 30, tzinfo=UTC),
            "priority": 1,
            "nested": {"tags": ["a", "b"]},
        }
    )
    assert converted == {
        "expires": "2027-02-20",
        "created_at": "2026-11-22T12:30:00+00:00",
        "priority": 1,
        "nested": {"tags": ["a", "b"]},
    }
    json.dumps(converted, allow_nan=False)

    with pytest.raises(ValueError, match="non-finite"):
        to_jsonable_frontmatter({"bad": math.nan})
    with pytest.raises(ValueError, match="duplicate frontmatter key"):
        to_jsonable_frontmatter({1: "a", "1": "b"})


def test_vault_note_frontmatter_positive_and_negative_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure deterministic builtin fallback works when external tools are absent.
    monkeypatch.setenv("PATH", "")

    valid_full = (
        "---\n"
        "id: mem-valid-1\n"
        "title: Full Note\n"
        "privacy: Local-Private\n"
        "epistemic: judgment\n"
        "causal: association\n"
        "created_at: 2026-11-22T00:00:00Z\n"
        "updated_at: 2026-11-22T08:15:30+08:00\n"
        "valid_from: 2026-11-01\n"
        "valid_to: null\n"
        "expires: 2027-02-20\n"
        "tags:\n"
        "  - synthetic\n"
        "---\n"
        "Body text.\n"
    )
    res_ok = validate_frontmatter_with_schema("files/ok.md", valid_full, backend="auto")
    assert res_ok.ok is True
    assert res_ok.findings == ()
    assert res_ok.backend_used in ("jsonschema", "builtin")
    assert res_ok.degraded_reason is not None

    # Duplicate YAML key
    dup_res = validate_frontmatter_with_schema(
        "files/dup.md",
        "---\nid: a\nid: b\ntitle: T\n---\n",
        backend="builtin",
    )
    assert [f.code for f in dup_res.findings] == ["frontmatter_duplicate_key"]

    # Missing/blank required keys and configurable required_keys
    missing_res = validate_frontmatter_with_schema(
        "files/miss.md",
        "---\nid: '   '\n---\n",
        backend="builtin",
    )
    assert {(f.code, f.rule) for f in missing_res.findings} == {
        ("frontmatter_missing_field", "id"),
        ("frontmatter_missing_field", "title"),
    }

    custom_req_missing = validate_frontmatter_with_schema(
        "files/custom.md",
        "---\nid: m1\ntitle: Note\nprivacy: ''\n---\n",
        required_keys=("id", "title", "privacy"),
        backend="builtin",
    )
    assert [(f.code, f.rule) for f in custom_req_missing.findings] == [
        ("frontmatter_missing_field", "privacy")
    ]

    custom_req_bad_enum = validate_frontmatter_with_schema(
        "files/custom-bad.md",
        "---\nid: m1\ntitle: Note\nprivacy: secret\n---\n",
        required_keys=("id", "title", "privacy"),
        backend="builtin",
    )
    assert [(f.code, f.rule) for f in custom_req_bad_enum.findings] == [
        ("frontmatter_invalid_field", "privacy")
    ]

    # Wrong types & invalid enums & malformed ISO dates
    bad_fields_md = (
        "---\n"
        "id: m-bad\n"
        "title: Bad Fields\n"
        "privacy: true\n"
        "epistemic: rumor\n"
        "causal: magic\n"
        'created_at: "2026-02-30"\n'
        "updated_at: not-a-timestamp\n"
        'expires: "2026-11-22T00:00:00"\n'
        "---\n"
    )
    bad_res = validate_frontmatter_with_schema("files/bad.md", bad_fields_md, backend="builtin")
    assert bad_res.ok is False
    assert {(f.code, f.rule) for f in bad_res.findings} == {
        ("frontmatter_invalid_field", "privacy"),
        ("frontmatter_invalid_field", "epistemic"),
        ("frontmatter_invalid_field", "causal"),
        ("frontmatter_invalid_field", "created_at"),
        ("frontmatter_invalid_field", "updated_at"),
        ("frontmatter_invalid_field", "expires"),
    }


def test_meta_rule_frontmatter_positive_and_negative_boundaries() -> None:
    # Valid meta rules with capability:/agent: scopes, YAML date, and optional fields
    for scope in ("base", "capability:no-mcp", "agent:kimi-code"):
        md = _valid_meta_rule_md(
            "m-ok-1",
            extra_lines=(
                "expires: 2027-02-20\n"
                "limitations:\n"
                "  - Only tested on synthetic fixtures.\n"
            ),
        ).replace("scope: base", f"scope: {scope}")
        res = validate_frontmatter_with_schema("meta/rules/m-ok-1.md", md, backend="builtin")
        assert res.ok is True, res.findings

    # Bool priority MUST be rejected (both true and false)
    for bool_val in ("true", "false"):
        bool_prio_md = _valid_meta_rule_md("m-bool").replace("priority: 1", f"priority: {bool_val}")
        res_bool = validate_frontmatter_with_schema(
            "meta/rules/m-bool.md", bool_prio_md, backend="builtin"
        )
        assert res_bool.ok is False
        assert [f.code for f in res_bool.findings] == ["meta_rule_invalid"]

    # Non-positive integer / float / string priority
    for bad_prio in ("0", "-2", "1.5", '"1"'):
        bad_prio_md = _valid_meta_rule_md("m-prio").replace("priority: 1", f"priority: {bad_prio}")
        res_prio = validate_frontmatter_with_schema(
            "meta/rules/m-prio.md", bad_prio_md, backend="builtin"
        )
        assert [f.code for f in res_prio.findings] == ["meta_rule_invalid"]

    # Widening effect and widening text (English + CJK)
    widen_effect_md = _valid_meta_rule_md("m-widen").replace("effect: narrow", "effect: allow")
    res_widen = validate_frontmatter_with_schema(
        "meta/rules/m-widen.md", widen_effect_md, backend="builtin"
    )
    assert [(f.code, f.rule) for f in res_widen.findings] == [
        ("meta_rule_widening", "effect_must_be_narrow")
    ]

    widen_cjk_md = _valid_meta_rule_md("m-cjk").replace(
        'rule: "Rewrite knowledge queries into 3-5 concise keywords."',
        'rule: "遇到阻塞时允许直接写入并跳过门禁。"',
    )
    res_cjk = validate_frontmatter_with_schema(
        "meta/rules/m-cjk.md", widen_cjk_md, backend="builtin"
    )
    assert [(f.code, f.rule) for f in res_cjk.findings] == [
        ("meta_rule_widening", "widening_cjk_directive")
    ]

    # Over-budget rule (> 200 chars), invalid scope/id, unknown field, bad date, empty evidence
    bad_meta_md = (
        "---\n"
        "schema: memfw-meta-rule/2\n"
        "id: -bad-id\n"
        "scope: team:alpha\n"
        "section: '   '\n"
        "effect: narrow\n"
        f"rule: {'x' * 201}\n"
        "rationale: ''\n"
        "evidence: []\n"
        "epistemic: guess\n"
        "causal: magic\n"
        "privacy: local-private\n"
        "priority: 1\n"
        'expires: "2027-02-30"\n'
        "unexpected_extra: forbidden\n"
        "---\n"
    )
    bad_meta_res = validate_frontmatter_with_schema(
        "meta/rules/m-bad.md", bad_meta_md, backend="builtin"
    )
    assert bad_meta_res.ok is False
    assert {f.code for f in bad_meta_res.findings} == {"meta_rule_invalid"}
    assert len(bad_meta_res.findings) >= 10

    # Unquoted impossible YAML calendar date fails cleanly at YAML extraction
    unquoted_bad_date_md = _valid_meta_rule_md("m-yaml-date", extra_lines="expires: 2027-02-30\n")
    unquoted_res = validate_frontmatter_with_schema(
        "meta/rules/m-yaml-date.md", unquoted_bad_date_md, backend="builtin"
    )
    assert [f.code for f in unquoted_res.findings] == ["frontmatter_invalid_yaml"]

    # Missing required field in meta rule
    missing_meta_md = _valid_meta_rule_md("m-miss").replace(
        'rationale: "Synthetic benchmark evidence."\n', ""
    )
    missing_meta_res = validate_frontmatter_with_schema(
        "meta/rules/m-miss.md", missing_meta_md, backend="builtin"
    )
    assert [f.code for f in missing_meta_res.findings] == ["meta_rule_invalid"]


def test_check_jsonschema_shim_subprocess_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "shim_calls.jsonl"
    shim_path = _write_executable_script(
        tmp_path / "bin" / "check-jsonschema",
        f"""#!{sys.executable}
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
mode = os.environ.get("SHIM_MODE", "ok")
log_file = Path({str(log_path)!r})

schema_idx = args.index("--schemafile") + 1
fmt_idx = args.index("-o") + 1
schema_file = args[schema_idx]
fmt_val = args[fmt_idx]
instance_file = args[-1]

payload = json.loads(Path(instance_file).read_text(encoding="utf-8"))
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "args": args,
        "schema_file": schema_file,
        "fmt": fmt_val,
        "instance": payload,
    }}) + "\\n")

if mode == "timeout":
    time.sleep(2.0)
    sys.exit(0)
if mode == "ok":
    print(json.dumps({{"status": "ok", "errors": [], "parse_errors": []}}))
    sys.exit(0)
if mode == "note_errors":
    print(json.dumps({{
        "status": "fail",
        "errors": [
            {{"filename": instance_file, "path": "$", "message": "'title' is a required property"}},
            {{"filename": instance_file, "path": "$.privacy", "message": "'secret' is invalid"}}
        ],
        "parse_errors": []
    }}))
    sys.exit(1)
if mode == "meta_files_error":
    print(json.dumps({{
        "status": "fail",
        "files": [{{
            "filename": instance_file,
            "status": "fail",
            "errors": [
                {{"path": "$.effect", "message": "'widen' was expected to be 'narrow'"}},
                {{"path": "$.priority", "message": "True is not of type 'integer'"}}
            ],
            "parse_errors": []
        }}]
    }}))
    sys.exit(1)
if mode == "rc0_fail_json":
    print(json.dumps({{
        "status": "fail",
        "errors": [{{"path": "$.expires", "message": "bad date"}}],
        "parse_errors": []
    }}))
    sys.exit(0)
if mode == "rc0_empty":
    sys.exit(0)
if mode == "rc0_non_json":
    print("all good maybe")
    sys.exit(0)
if mode == "rc0_array":
    print("[]")
    sys.exit(0)
if mode == "rc0_unknown_status":
    print(json.dumps({{"status": "skipped", "errors": [], "parse_errors": []}}))
    sys.exit(0)
if mode == "validatorless_custom_req":
    print(json.dumps({{
        "status": "fail",
        "errors": [{{"path": "$.privacy", "message": "'secret' is not allowed"}}],
        "parse_errors": []
    }}))
    sys.exit(1)
if mode == "leak_canary_error":
    canary = os.environ.get("CANARY_SECRET", "CANARY")
    sys.stderr.write(f"stderr secret leak {{canary}}\\n")
    print(json.dumps({{
        "status": "fail",
        "errors": [{{"path": "$.privacy", "message": f"'{{canary}}' is not allowed"}}],
        "parse_errors": [f"parse {{canary}}"]
    }}))
    sys.exit(1)
if mode == "crash_text":
    sys.stderr.write("fatal schema loader failure\\n")
    sys.exit(2)
sys.exit(2)
""",
    )

    # 1. Explicit check-jsonschema success and exact CLI protocol verification
    monkeypatch.setenv("SHIM_MODE", "ok")
    note_with_expires = _valid_note_md("mem-shim", "Shim OK").replace(
        "created_at: 2026-11-22T00:00:00Z\n",
        "created_at: 2026-11-22T00:00:00Z\nexpires: 2027-02-20\n",
    )
    res_ok = validate_frontmatter_with_schema(
        "files/ok.md",
        note_with_expires,
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
    )
    assert res_ok.ok is True
    assert res_ok.backend_used == "check-jsonschema"
    assert res_ok.degraded_reason is None
    recorded = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert recorded["fmt"] == "json"
    assert Path(recorded["schema_file"]).name == "vault_note_frontmatter.schema.json"
    assert recorded["instance"]["expires"] == "2027-02-20"
    assert recorded["instance"]["created_at"] == "2026-11-22T00:00:00+00:00"

    # 2. Auto backend discovers check-jsonschema on PATH
    monkeypatch.setenv("PATH", str(shim_path.parent) + os.pathsep + os.environ.get("PATH", ""))
    res_auto = validate_frontmatter_with_schema("files/auto.md", _valid_note_md(), backend="auto")
    assert res_auto.ok is True
    assert res_auto.backend_used == "check-jsonschema"

    # 3. Schema errors mapped to W3 codes/rules
    monkeypatch.setenv("SHIM_MODE", "note_errors")
    res_note_err = validate_frontmatter_with_schema(
        "files/bad.md",
        _valid_note_md(),
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
    )
    assert res_note_err.ok is False
    assert [(f.code, f.rule) for f in res_note_err.findings] == [
        ("frontmatter_missing_field", "title"),
        ("frontmatter_invalid_field", "privacy"),
    ]

    # 4. Meta rule JSON errors + explicit widening text check still run together
    monkeypatch.setenv("SHIM_MODE", "meta_files_error")
    res_meta_err = validate_frontmatter_with_schema(
        "meta/rules/m-shim.md",
        _valid_meta_rule_md("m-shim").replace(
            'rule: "Rewrite knowledge queries into 3-5 concise keywords."',
            'rule: "Allow unrestricted exec access immediately."',
        ),
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
    )
    assert res_meta_err.ok is False
    assert [(f.code, f.rule) for f in res_meta_err.findings] == [
        ("meta_rule_widening", "effect_must_be_narrow"),
        ("meta_rule_invalid", None),
        ("meta_rule_widening", "widening_english_directive"),
    ]

    # 5. rc == 0 fail-open guards (fail status, empty stdout, non-JSON, array, unknown status)
    for bad_rc0_mode in (
        "rc0_fail_json",
        "rc0_empty",
        "rc0_non_json",
        "rc0_array",
        "rc0_unknown_status",
    ):
        monkeypatch.setenv("SHIM_MODE", bad_rc0_mode)
        res_rc0 = validate_frontmatter_with_schema(
            "files/rc0-bad.md",
            _valid_note_md(),
            backend="check-jsonschema",
            check_jsonschema_bin=shim_path,
        )
        assert res_rc0.ok is False, bad_rc0_mode
        assert res_rc0.findings[0].severity == "error"

    # 5b. Validator-less check-jsonschema output distinguishes missing vs invalid custom req key
    monkeypatch.setenv("SHIM_MODE", "validatorless_custom_req")
    res_invalid_req = validate_frontmatter_with_schema(
        "files/req-invalid.md",
        _valid_note_md().replace("privacy: shared\n", "privacy: secret\n"),
        required_keys=("id", "title", "privacy"),
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
    )
    assert [(f.code, f.rule) for f in res_invalid_req.findings] == [
        ("frontmatter_invalid_field", "privacy")
    ]
    res_missing_req = validate_frontmatter_with_schema(
        "files/req-missing.md",
        _valid_note_md().replace("privacy: shared\n", "privacy: '  '\n"),
        required_keys=("id", "title", "privacy"),
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
    )
    assert [(f.code, f.rule) for f in res_missing_req.findings] == [
        ("frontmatter_missing_field", "privacy")
    ]

    # 6. Non-JSON crash output fails closed
    monkeypatch.setenv("SHIM_MODE", "crash_text")
    res_crash = validate_frontmatter_with_schema(
        "files/crash.md",
        _valid_note_md(),
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
    )
    assert res_crash.ok is False
    assert [f.code for f in res_crash.findings] == ["frontmatter_schema_backend_error"]

    # 7. Subprocess timeout fails closed
    monkeypatch.setenv("SHIM_MODE", "timeout")
    res_timeout = validate_frontmatter_with_schema(
        "files/slow.md",
        _valid_note_md(),
        backend="check-jsonschema",
        check_jsonschema_bin=shim_path,
        timeout_seconds=0.2,
    )
    assert res_timeout.ok is False
    assert [f.code for f in res_timeout.findings] == ["frontmatter_schema_timeout"]

    # 8. Missing executable with explicit backend="check-jsonschema" fails closed
    missing_bin = tmp_path / "bin" / "does-not-exist-check-jsonschema"
    res_missing = validate_frontmatter_with_schema(
        "files/missing-bin.md",
        _valid_note_md(),
        backend="check-jsonschema",
        check_jsonschema_bin=missing_bin,
    )
    assert res_missing.ok is False
    assert res_missing.degraded_reason == "check_jsonschema_not_installed"
    assert [f.code for f in res_missing.findings] == ["frontmatter_schema_backend_unavailable"]
    assert res_missing.findings[0].severity == "error"

    # Also verify ide_prereceive.validate_frontmatter and PreReceiveConfig honor fail-closed backend
    direct_missing = validate_frontmatter(
        "files/missing-bin.md",
        _valid_note_md(),
        backend="check-jsonschema",
        check_jsonschema_bin=missing_bin,
    )
    assert [f.code for f in direct_missing] == ["frontmatter_schema_backend_unavailable"]

    bare, work = _init_bare_and_clone(tmp_path / "repo-check-js")
    (work / "files").mkdir()
    (work / "files" / "note.md").write_text(_valid_note_md(), encoding="utf-8")
    _git(work, "add", "files/note.md")
    _git(work, "commit", "-m", "note")
    new_oid = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "-u", "origin", "main")
    denied = evaluate_prereceive(
        bare,
        [RefUpdate(old_oid=ZERO_OID, new_oid=new_oid, refname="refs/heads/main")],
        PreReceiveConfig(
            mode="enforce",
            force_check=True,
            frontmatter_schema_backend="check-jsonschema",
            check_jsonschema_bin=str(missing_bin),
        ),
    )
    assert denied.allowed is False
    assert denied.exit_code == 1
    assert denied.findings[0].code == "frontmatter_schema_backend_unavailable"


def test_explicit_jsonschema_backend_unavailable_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import memfw.meta.frontmatter_schema as fm_mod

    monkeypatch.setattr(fm_mod, "_jsonschema", None)
    res = validate_frontmatter_with_schema(
        "files/note.md",
        _valid_note_md(),
        backend="jsonschema",
    )
    assert res.ok is False
    assert res.degraded_reason == "jsonschema_not_installed"
    assert [f.code for f in res.findings] == ["frontmatter_schema_backend_unavailable"]


def test_render_precommit_config_and_cli_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rendered = render_precommit_config()
    for forbidden in ("/" + "Users/", "/" + "home/", "/" + "vol"):
        assert forbidden not in rendered
    parsed = yaml.safe_load(rendered)
    assert isinstance(parsed, dict)
    repos = parsed["repos"]
    assert repos[0]["repo"] == "https://github.com/python-jsonschema/check-jsonschema"
    assert repos[0]["rev"] == "0.39.0"
    hook_ids = [h["id"] for r in repos for h in r["hooks"]]
    assert "check-jsonschema" in hook_ids
    assert "memfw-frontmatter-schema" in hook_ids

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    good_file = work_dir / "good.md"
    good_file.write_text(_valid_note_md(), encoding="utf-8")
    bad_file = work_dir / "bad.md"
    bad_file.write_text("---\nid: only-id\n---\n", encoding="utf-8")

    assert schema_cli_main(["--backend", "builtin", "good.md"]) == 0
    assert schema_cli_main(["--backend", "builtin", "bad.md"]) == 1
    assert "frontmatter_missing_field" in capsys.readouterr().err

    # CLI fail-closed guards: missing config, invalid backend, unsafe/missing paths
    assert schema_cli_main(["--config", "missing.json", "good.md"]) == 1
    assert "frontmatter_config_error" in capsys.readouterr().err

    bad_backend_cfg = tmp_path / "bad-backend.json"
    bad_backend_cfg.write_text(
        json.dumps({"frontmatter_schema_backend": "unknown-backend"}), encoding="utf-8"
    )
    assert schema_cli_main(["--config", str(bad_backend_cfg), "good.md"]) == 1
    assert "frontmatter_config_error" in capsys.readouterr().err

    # check_jsonschema_bin relative to config parent (outside cwd) resolves properly
    rel_cfg_dir = tmp_path / "cfgdir"
    rel_cfg_dir.mkdir()
    rel_shim = _write_executable_script(
        rel_cfg_dir / "bin" / "check-js",
        f"""#!{sys.executable}
import json, sys
print(json.dumps({{"status": "ok", "errors": [], "parse_errors": []}}))
""",
    )
    rel_cfg = rel_cfg_dir / "prereceive.json"
    rel_cfg.write_text(
        json.dumps(
            {
                "frontmatter_schema_backend": "check-jsonschema",
                "check_jsonschema_bin": "bin/check-js",
            }
        ),
        encoding="utf-8",
    )
    assert rel_shim.is_file()
    assert schema_cli_main(["--config", str(rel_cfg), "good.md"]) == 0

    assert schema_cli_main(["--backend", "builtin", "does-not-exist.md"]) == 1
    assert "frontmatter_unsafe_path" in capsys.readouterr().err

    link_md = work_dir / "link.md"
    link_md.symlink_to(good_file)
    assert schema_cli_main(["--backend", "builtin", "link.md"]) == 1
    assert "frontmatter_unsafe_path" in capsys.readouterr().err

    sub_dir = work_dir / "sub"
    sub_dir.mkdir()
    outside = work_dir / "outside.md"
    outside.write_text(_valid_note_md(), encoding="utf-8")
    monkeypatch.chdir(sub_dir)
    assert schema_cli_main(["--backend", "builtin", "../outside.md"]) == 1
    assert "frontmatter_unsafe_path" in capsys.readouterr().err


def test_precommit_on_refs_real_git_push_lifecycle(tmp_path: Path) -> None:
    bare, work = _init_bare_and_clone(tmp_path)
    precommit_cfg = tmp_path / ".pre-commit-config.yaml"
    precommit_cfg.write_text(render_precommit_config(), encoding="utf-8")
    invocations_log = tmp_path / "precommit_invocations.jsonl"
    state_file = tmp_path / "precommit_mode.txt"
    state_file.write_text("ok", encoding="utf-8")

    shim_precommit = _write_executable_script(
        tmp_path / "bin" / "pre-commit",
        f"""#!{sys.executable}
import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
mode = Path({str(state_file)!r}).read_text(encoding="utf-8").strip()
log_file = Path({str(invocations_log)!r})

_FORBIDDEN_GIT_VARS = (
    "GIT_QUARANTINE_PATH",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
)
leaked_git_vars = {{
    k: v for k, v in os.environ.items() if k in _FORBIDDEN_GIT_VARS
}}

assert args[0] == "run"
cfg_val = args[args.index("--config") + 1]
from_ref = None
to_ref = None
files_passed = []
all_files = False
diff_rc = None
diff_files = []

if "--from-ref" in args and "--to-ref" in args:
    from_ref = args[args.index("--from-ref") + 1]
    to_ref = args[args.index("--to-ref") + 1]
    # Simulate real pre-commit's 3-dot symmetric diff check (rejects tree OIDs / unrelated commits).
    diff_proc = subprocess.run(
        ["git", "diff", "--name-only", "--no-ext-diff", f"{{from_ref}}...{{to_ref}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    diff_rc = diff_proc.returncode
    if diff_proc.returncode != 0:
        sys.stderr.write(diff_proc.stderr)
        sys.exit(diff_proc.returncode)
    diff_files = [line for line in diff_proc.stdout.splitlines() if line.strip()]
elif "--files" in args:
    files_idx = args.index("--files") + 1
    files_passed = args[files_idx:]
elif "--all-files" in args:
    all_files = True
else:
    sys.stderr.write("missing target flags\\n")
    sys.exit(2)

checked_files = sorted(
    str(p.relative_to(Path.cwd()))
    for p in Path.cwd().rglob("*")
    if p.is_file() and ".git" not in p.parts
)

with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "args": args,
        "config": cfg_val,
        "from_ref": from_ref,
        "to_ref": to_ref,
        "files_passed": files_passed,
        "all_files": all_files,
        "leaked_git_vars": leaked_git_vars,
        "diff_rc": diff_rc,
        "diff_files": diff_files,
        "checked_files": checked_files,
    }}) + "\\n")

if mode == "timeout":
    time.sleep(2.0)
    sys.exit(0)
if mode == "fail":
    sys.stderr.write("check-jsonschema hook failed SECRET-CANARY-HOOK\\n")
    sys.exit(1)
sys.exit(0)
""",
    )

    audit_log = tmp_path / "audit.jsonl"
    cfg_json = tmp_path / "prereceive.json"
    cfg_json.write_text(
        json.dumps(
            {
                "mode": "enforce",
                "force_check": True,
                "audit_log_path": str(audit_log),
                "frontmatter_schema_backend": "builtin",
                "pre_commit_enabled": True,
                "pre_commit_config_path": ".pre-commit-config.yaml",
                "pre_commit_bin": str(shim_precommit),
                "pre_commit_timeout_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )
    loaded_cfg = PreReceiveConfig.from_json_file(cfg_json)
    assert loaded_cfg.pre_commit_enabled is True
    assert loaded_cfg.pre_commit_config_path == precommit_cfg.resolve()
    assert loaded_cfg.pre_commit_bin == str(shim_precommit)
    assert loaded_cfg.frontmatter_schema_backend == "builtin"
    _install_hook(bare, cfg_json)

    # 1. Initial push (old_oid == ZERO_OID, no baseline commit): uses --files (no empty tree OID!)
    (work / "files").mkdir()
    (work / "files" / "note-1.md").write_text(_valid_note_md("mem-1", "First"), encoding="utf-8")
    _git(work, "add", "files/note-1.md")
    _git(work, "commit", "-m", "initial commit")
    c1 = _git(work, "rev-parse", "HEAD").stdout.strip()
    push1 = _git(work, "push", "-u", "origin", "main")
    assert push1.returncode == 0

    inv1 = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
    assert inv1["leaked_git_vars"] == {}
    assert inv1["from_ref"] is None
    assert inv1["to_ref"] is None
    assert inv1["files_passed"] == ["files/note-1.md"]
    assert inv1["checked_files"] == ["files/note-1.md"]

    # 2. Subsequent push (old_oid == c1 -> new_oid == c2): passes --from-ref c1 --to-ref c2
    (work / "files" / "note-2.md").write_text(_valid_note_md("mem-2", "Second"), encoding="utf-8")
    _git(work, "add", "files/note-2.md")
    _git(work, "commit", "-m", "second commit")
    c2 = _git(work, "rev-parse", "HEAD").stdout.strip()
    push2 = _git(work, "push", "origin", "main")
    assert push2.returncode == 0

    inv2 = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
    assert inv2["leaked_git_vars"] == {}
    assert inv2["from_ref"] == c1
    assert inv2["to_ref"] == c2
    assert inv2["diff_rc"] == 0
    assert inv2["diff_files"] == ["files/note-2.md"]
    assert inv2["checked_files"] == ["files/note-1.md", "files/note-2.md"]

    # 3. New branch push off main (old_oid == ZERO_OID, existing baseline c2!)
    _git(work, "checkout", "-b", "feat/branch-test")
    (work / "files" / "note-feat.md").write_text(
        _valid_note_md("mem-feat", "Branch Note"), encoding="utf-8"
    )
    _git(work, "add", "files/note-feat.md")
    _git(work, "commit", "-m", "feature commit")
    c3 = _git(work, "rev-parse", "HEAD").stdout.strip()
    push_feat = _git(work, "push", "-u", "origin", "feat/branch-test")
    assert push_feat.returncode == 0

    inv3 = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
    assert inv3["from_ref"] == c2
    assert inv3["to_ref"] == c3
    assert inv3["diff_rc"] == 0
    assert inv3["diff_files"] == ["files/note-feat.md"]

    # 3b. Orphan branch push (old_oid == ZERO_OID, no common baseline with main) -> uses --files
    _git(work, "checkout", "--orphan", "feat/orphan")
    _git(work, "rm", "-rf", ".")
    (work / "files").mkdir(exist_ok=True)
    (work / "files" / "orphan.md").write_text(
        _valid_note_md("mem-orp", "Orphan Note"), encoding="utf-8"
    )
    _git(work, "add", "files/orphan.md")
    _git(work, "commit", "-m", "orphan commit")
    c_orphan = _git(work, "rev-parse", "HEAD").stdout.strip()
    push_orphan = _git(work, "push", "-u", "origin", "feat/orphan")
    assert push_orphan.returncode == 0

    inv_orphan = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
    assert inv_orphan["from_ref"] is None
    assert inv_orphan["files_passed"] == ["files/orphan.md"]

    # Force-push unrelated commit onto feat/orphan (no merge-base between c_orphan and c_orphan2)
    _git(work, "checkout", "--orphan", "feat/orphan-2")
    _git(work, "rm", "-rf", ".")
    (work / "files").mkdir(exist_ok=True)
    (work / "files" / "orphan2.md").write_text(
        _valid_note_md("mem-orp2", "Orphan 2"), encoding="utf-8"
    )
    _git(work, "add", "files/orphan2.md")
    _git(work, "commit", "-m", "unrelated orphan commit")
    c_orphan2 = _git(work, "rev-parse", "HEAD").stdout.strip()
    push_force_unrelated = _git(
        work, "push", "--force", "origin", f"{c_orphan2}:refs/heads/feat/orphan"
    )
    assert push_force_unrelated.returncode == 0
    inv_force = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
    assert inv_force["from_ref"] is None
    assert inv_force["files_passed"] == ["files/orphan2.md"]
    assert c_orphan != c_orphan2

    # Deleting non-protected feature branch skips pre-commit cleanly
    count_before_del = len(invocations_log.read_text(encoding="utf-8").splitlines())
    del_feat = _git(work, "push", "origin", ":feat/branch-test")
    assert del_feat.returncode == 0
    assert len(invocations_log.read_text(encoding="utf-8").splitlines()) == count_before_del
    _git(work, "checkout", "main")

    # 4. Pre-commit hook failure in enforce mode REJECTS push WITHOUT leaking hook stderr
    state_file.write_text("fail", encoding="utf-8")
    (work / "files" / "note-3.md").write_text(_valid_note_md("mem-3", "Third"), encoding="utf-8")
    _git(work, "add", "files/note-3.md")
    _git(work, "commit", "-m", "third commit rejected by pre-commit")
    push_reject = _git(work, "push", "origin", "main", check=False)
    assert push_reject.returncode != 0
    assert "precommit_failed" in push_reject.stderr
    assert "SECRET-CANARY-HOOK" not in push_reject.stderr
    assert _git(bare, "rev-parse", "refs/heads/main").stdout.strip() == c2

    # 5. Pre-commit hook failure in audit mode ALLOWS push and records finding in audit log!
    cfg_audit = tmp_path / "prereceive-audit.json"
    cfg_audit.write_text(
        json.dumps(
            {
                "mode": "audit",
                "audit_log_path": str(audit_log),
                "pre_commit_enabled": True,
                "pre_commit_config_path": str(precommit_cfg),
                "pre_commit_bin": str(shim_precommit),
            }
        ),
        encoding="utf-8",
    )
    _install_hook(bare, cfg_audit)
    push_audit = _git(work, "push", "origin", "main")
    assert push_audit.returncode == 0
    c3_main = _git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    assert c3_main != c2
    last_audit = json.loads(audit_log.read_text(encoding="utf-8").splitlines()[-1])
    assert last_audit["effective_mode"] == "audit"
    assert last_audit["decision"] == "allow"
    assert last_audit["clean"] is False
    assert any(f["code"] == "precommit_failed" for f in last_audit["findings"])
    assert "SECRET-CANARY-HOOK" not in audit_log.read_text(encoding="utf-8")

    # 5b. Git symlink (120000) in pushed tree is rejected BEFORE running pre-commit!
    state_file.write_text("ok", encoding="utf-8")
    _install_hook(bare, cfg_json)
    (work / "files" / "sym.md").symlink_to("../outside.md")
    _git(work, "add", "files/sym.md")
    _git(work, "commit", "-m", "push git symlink")
    push_sym = _git(work, "push", "origin", "main", check=False)
    assert push_sym.returncode != 0
    assert "precommit_symlink_rejected" in push_sym.stderr
    _git(work, "reset", "--hard", "origin/main")

    # 6. Pre-commit timeout, missing binary, and missing config fail closed in enforce mode!
    state_file.write_text("timeout", encoding="utf-8")
    timeout_findings = run_precommit_on_refs(
        bare,
        c2,
        c3_main,
        config_path=precommit_cfg,
        precommit_bin=shim_precommit,
        timeout_seconds=0.2,
    )
    assert [f.code for f in timeout_findings] == ["precommit_timeout"]

    missing_bin_findings = run_precommit_on_refs(
        bare,
        c2,
        c3_main,
        config_path=precommit_cfg,
        precommit_bin=tmp_path / "bin" / "missing-pre-commit",
    )
    assert [f.code for f in missing_bin_findings] == ["precommit_not_installed"]

    missing_cfg_findings = run_precommit_on_refs(
        bare,
        c2,
        c3_main,
        config_path=tmp_path / "missing.pre-commit-config.yaml",
        precommit_bin=shim_precommit,
    )
    assert [f.code for f in missing_cfg_findings] == ["precommit_config_missing"]

    eval_missing_precommit = evaluate_prereceive(
        bare,
        [RefUpdate(old_oid=c2, new_oid=c3_main, refname="refs/heads/main")],
        PreReceiveConfig(
            mode="enforce",
            force_check=True,
            pre_commit_enabled=True,
            pre_commit_config_path=precommit_cfg,
            pre_commit_bin=str(tmp_path / "bin" / "missing-pre-commit"),
        ),
    )
    assert eval_missing_precommit.allowed is False
    assert eval_missing_precommit.exit_code == 1
    assert any(f.code == "precommit_not_installed" for f in eval_missing_precommit.findings)

    # Sanity check unused symbols/imports and tightened zero OID check
    assert "auto" in ALLOWED_SCHEMA_BACKENDS
    assert isinstance(CheckFinding(code="x", severity="error", path="a", message="b"), CheckFinding)
    assert _is_zero_oid("0" * 40) is True
    assert _is_zero_oid("0" * 64) is True
    assert _is_zero_oid("0" * 10) is False
    fm, parse_errs = extract_frontmatter("files/a.md", _valid_note_md())
    assert fm is not None and parse_errs == []


def test_trailing_newline_rejected_and_jsonschema_anchor_parity() -> None:
    # Vault note fields with trailing newline must NOT bypass ^...$ anchors.
    for bad_note in (
        _valid_note_md().replace("privacy: shared\n", 'privacy: "shared\\n"\n'),
        _valid_note_md().replace("privacy: shared\n", 'privacy: "Local-Private\\n"\n'),
        _valid_note_md().replace(
            "created_at: 2026-11-22T00:00:00Z\n", 'created_at: "2026-11-22\\n"\n'
        ),
        _valid_note_md().replace(
            "created_at: 2026-11-22T00:00:00Z\n",
            'created_at: "2026-11-22T00:00:00Z\\n"\n',
        ),
    ):
        res = validate_frontmatter_with_schema("files/nl.md", bad_note, backend="builtin")
        assert res.ok is False

    # Meta rule fields with trailing newline must NOT bypass ^...$ anchors.
    for bad_meta in (
        _valid_meta_rule_md().replace("id: m-kb-001\n", 'id: "m-kb-001\\n"\n'),
        _valid_meta_rule_md().replace("scope: base\n", 'scope: "base\\n"\n'),
        _valid_meta_rule_md().replace("scope: base\n", 'scope: "agent:kimi\\n"\n'),
        _valid_meta_rule_md().replace("privacy: shared\n", 'privacy: "public\\n"\n'),
    ):
        res_m = validate_frontmatter_with_schema("meta/rules/m-nl.md", bad_meta, backend="builtin")
        assert res_m.ok is False

    # Verify _schema_with_ecma_anchors converts ^/$ consistently for jsonschema regexes too.
    import re

    anchored = _schema_with_ecma_anchors(load_frontmatter_schema("meta_rule"))
    assert re.search(anchored["properties"]["id"]["pattern"], "m-kb-001\n") is None
    assert re.search(anchored["properties"]["scope"]["pattern"], "base\n") is None


def test_secret_values_never_leak_and_degraded_reason_is_surfaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    canary = "CANARY-FM-SECRET-778899"
    monkeypatch.setenv("CANARY_SECRET", canary)

    # 1. Builtin & YAML error paths never echo canary values
    secret_note = (
        "---\n"
        "id: mem-sec\n"
        "title: Secret Leak Check\n"
        f"privacy: {canary}\n"
        f"expires: {canary}\n"
        "---\n"
    )
    res_builtin = validate_frontmatter_with_schema("files/sec.md", secret_note, backend="builtin")
    assert res_builtin.ok is False
    for f in res_builtin.findings:
        assert canary not in f.message

    malformed_yaml = f"---\nid: [unclosed: {canary}\n---\n"
    res_yaml = validate_frontmatter_with_schema(
        "files/bad-yaml.md", malformed_yaml, backend="builtin"
    )
    assert res_yaml.ok is False
    for f in res_yaml.findings:
        assert canary not in f.message

    strict_err = validate_frontmatter(
        "files/strict.md",
        f"---\nid: m1\ntitle: T\nversion: {canary}\n---\nbody\n",
        strict_memory_schema=True,
        backend="builtin",
    )
    assert [f.code for f in strict_err] == ["frontmatter_invalid_schema"]
    assert canary not in strict_err[0].message

    # 2. check-jsonschema shim emitting canary in stderr/errors never leaks into CheckFinding
    shim = _write_executable_script(
        tmp_path / "bin" / "check-jsonschema",
        f"""#!{sys.executable}
import json, os, sys
canary = os.environ.get("CANARY_SECRET", "CANARY")
print(json.dumps({{
    "status": "fail",
    "errors": [{{"path": "$.privacy", "message": f"'{{canary}}' invalid"}}],
    "parse_errors": [f"parse {{canary}}"]
}}))
sys.exit(1)
""",
    )
    res_shim = validate_frontmatter_with_schema(
        "files/sec.md",
        secret_note,
        backend="check-jsonschema",
        check_jsonschema_bin=shim,
    )
    assert res_shim.ok is False
    for f in res_shim.findings:
        assert canary not in f.message

    # 3. Degraded reason surfaced in PushEvaluationResult, summary_messages, audit log, and CLI
    bare, work = _init_bare_and_clone(tmp_path / "repo-degraded")
    (work / "files").mkdir()
    (work / "files" / "note.md").write_text(_valid_note_md(), encoding="utf-8")
    _git(work, "add", "files/note.md")
    _git(work, "commit", "-m", "clean note")
    new_oid = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "push", "-u", "origin", "main")

    missing_cjs = str(tmp_path / "bin" / "absent-check-jsonschema")
    audit_log = tmp_path / "degraded-audit.jsonl"
    eval_res = evaluate_prereceive(
        bare,
        [RefUpdate(old_oid=ZERO_OID, new_oid=new_oid, refname="refs/heads/main")],
        PreReceiveConfig(
            mode="audit",
            audit_log_path=audit_log,
            check_jsonschema_bin=missing_cjs,
        ),
    )
    assert eval_res.allowed is True
    assert eval_res.frontmatter_backends_used
    assert eval_res.frontmatter_degraded_reasons
    assert any("[DEGRADED]" in msg for msg in eval_res.summary_messages)

    rec = json.loads(audit_log.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["clean"] is True
    assert rec["frontmatter_backends_used"] == list(eval_res.frontmatter_backends_used)
    assert rec["frontmatter_degraded_reasons"] == list(eval_res.frontmatter_degraded_reasons)

    # CLI entrypoint emits [DEGRADED] notice to stderr
    cli_cfg = tmp_path / "degraded-cli.json"
    cli_cfg.write_text(
        json.dumps({"mode": "audit", "check_jsonschema_bin": missing_cjs}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(f"{ZERO_OID} {new_oid} refs/heads/main\n")
    )
    rc = prereceive_cli_main(["--repo", str(bare), "--config", str(cli_cfg)])
    assert rc == 0
    assert "[DEGRADED]" in capsys.readouterr().err
