"""Comprehensive TDD tests for okf-profile-v1 (Tasks 1.1-1.4).

Uses synthetic fixtures only. Never touches real user data or ~/.local/share.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.okf import (
    OKF_SPEC_COMMIT,
    OKF_V03_VERSION,
    convert_wikilinks,
    export_okf,
    lint_concept_text,
    lint_okf,
    normalize_concept_text,
    normalize_okf,
    resolve_okf_path,
    validate_okf_bundle,
)
from memfw.okf.importer import (
    OkfImportError,
    _imported_privacy,
    format_bundle_key,
    import_okf,
    normalize_bundle_key,
)

FROZEN_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
EXPECTED_SPEC_COMMIT = "527e81aff55992be21507e97004286789126f88c"


def _write_md(path: Path, front: dict[str, object] | None, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if front is None:
        path.write_text(body, encoding="utf-8")
    else:
        header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip()
        path.write_text(f"---\n{header}\n---\n\n{body}\n", encoding="utf-8")
    return path


def _valid_concept(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "type": "note",
        "title": "Synthetic Concept",
        "description": "One sentence synthetic description.",
        "tags": ["topic:synthetic"],
        "status": "stable",
        "x-memfw-class": "knowledge",
        "x-memfw-created": "2026-11-27T10:00:00+00:00",
        "x-memfw-updated": "2026-11-27T11:00:00Z",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Task 1.1: OKF v0.3 export/import, root index.md, relative paths, empty-as-absent,
# timestamps with offset, O_NOFOLLOW safety, docs/okf.md commit pin
# ---------------------------------------------------------------------------


def test_okf_v03_spec_pin_and_docs_record() -> None:
    assert OKF_V03_VERSION == "0.3"
    assert OKF_SPEC_COMMIT == EXPECTED_SPEC_COMMIT
    docs_text = (Path(__file__).resolve().parent.parent / "docs" / "okf.md").read_text(
        encoding="utf-8"
    )
    assert EXPECTED_SPEC_COMMIT in docs_text


def test_okf_v03_root_index_metadata_and_private_omits_license(tmp_path: Path) -> None:
    vault = Repository(tmp_path / "vault")
    vault.init()
    vault.add(
        title="Sensor reading",
        body="The greenhouse sensor reports 18 degrees.",
        tags=["type:note", "topic:greenhouse"],
    )

    # Private export (default: license omitted)
    priv_bundle = tmp_path / "bundle-private"
    res_priv = export_okf(
        vault.root,
        priv_bundle,
        okf_version="0.3",
        bundle_title="Synthetic Private Bundle",
        bundle_description="Synthetic private export description.",
        now=FROZEN_NOW,
    )
    assert res_priv.valid
    index_text = (priv_bundle / "index.md").read_text(encoding="utf-8")
    index_front = yaml.safe_load(index_text.split("---\n", 2)[1])
    assert index_front["okf_version"] == "0.3"
    assert index_front["title"] == "Synthetic Private Bundle"
    assert index_front["description"] == "Synthetic private export description."
    assert "license" not in index_front
    # Relative links in index.md: no leading '/' (OKF v0.3 §6)
    assert "](/" not in index_text
    assert ".md)" in index_text

    # Public export with explicit license
    pub_bundle = tmp_path / "bundle-public"
    res_pub = export_okf(
        vault.root,
        pub_bundle,
        okf_version="0.3",
        bundle_title="Synthetic Public Bundle",
        bundle_description="Synthetic public export description.",
        license="Apache-2.0",
        now=FROZEN_NOW,
    )
    assert res_pub.valid
    pub_front = yaml.safe_load(
        (pub_bundle / "index.md").read_text(encoding="utf-8").split("---\n", 2)[1]
    )
    assert pub_front["license"] == "Apache-2.0"

    # validate_okf_bundle accepts v0.3 cleanly with 0 warnings
    val = validate_okf_bundle(pub_bundle)
    assert val.valid
    assert val.warnings == []

    # Exported v0.3 concepts pass lint_okf with 0 errors
    lint_res = lint_okf(priv_bundle)
    assert lint_res.ok, lint_res.errors


def test_okf_v03_relative_path_resolution_no_v02_root_fallback() -> None:
    # Unprefixed relative path resolves from containing file's directory, NOT bundle root.
    assert resolve_okf_path("notes/sub/a.md", "b.md") == "notes/sub/b.md"
    assert resolve_okf_path("notes/sub/a.md", "../c.md") == "notes/c.md"
    assert resolve_okf_path("notes/sub/a.md", "/root.md") == "root.md"
    # Traversal above bundle root is rejected (None).
    assert resolve_okf_path("notes/a.md", "../../escape.md") is None
    assert resolve_okf_path("a.md", "../escape.md") is None


def test_okf_v03_import_supports_prefixed_keys_empty_as_absent_and_bundle_key(
    tmp_path: Path,
) -> None:
    src_vault = Repository(tmp_path / "src")
    src_vault.init()
    src_vault.add(
        title="Prefixed Concept",
        body="Synthetic body for v0.3 import.",
        tags=["type:reference", "topic:okf"],
        privacy="shared",
    )
    bundle = tmp_path / "v03-bundle"
    export_okf(src_vault.root, bundle, okf_version="0.3", now=FROZEN_NOW)

    # Empty values / nulls / empty lists count as absent (§2.1) and must not break import.
    _write_md(
        bundle / "extra.md",
        _valid_concept(
            title="Extra Concept",
            tags=[],
            resource="",
            stale_after=None,
            **{"x-memfw-privacy": "local-private", "x-memfw-id": "mem-extra-1"},
        ),
        "Extra concept body text.",
    )
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["concept_count"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    dst_vault = Repository(tmp_path / "dst")
    dst_vault.init()
    imp = import_okf(bundle, dst_vault.root, dry_run=False)
    assert imp.counts == {"staged": 2}
    # Inherited gemini4/okf-bundle-key format (okf:<hex8>:<hex8>)
    key = format_bundle_key("bundle_id:synthetic-seed")
    assert key.startswith("okf:") and key.count(":") == 2
    assert normalize_bundle_key("0123456789abcdef") == "okf:01234567:89abcdef"

    # Naive datetime without offset in x-memfw-created is refused on import
    bad_bundle = tmp_path / "bad-dt"
    bad_bundle.mkdir()
    _write_md(
        bad_bundle / "index.md",
        {"okf_version": "0.3", "title": "Bad", "description": "Bad"},
        "# Bad",
    )
    _write_md(
        bad_bundle / "naive.md",
        _valid_concept(**{"x-memfw-created": "2026-11-27T10:00:00"}),
        "Body with naive timestamp.",
    )
    with pytest.raises(OkfImportError) as exc_info:
        import_okf(bad_bundle, dst_vault.root, dry_run=True)
    assert any("okf_datetime_no_offset:x-memfw-created" in e for e in exc_info.value.errors)


# ---------------------------------------------------------------------------
# Task 1.2: memfw okf lint (all §8 errors & warnings, reserved/ignore,
# JSON output, exit codes 0/1/2, ZERO file content in report)
# ---------------------------------------------------------------------------


def test_okf_lint_all_error_codes_and_zero_content_leak(tmp_path: Path) -> None:
    bundle = tmp_path / "lint-errors"
    bundle.mkdir()
    secret_sentinel = "SYNTHETIC_PRIVATE_BODY_MARKER_9911"
    _write_md(
        bundle / "index.md",
        {
            "okf_version": "0.3",
            "title": "Lint Errors Bundle",
            "description": "Synthetic error cases.",
            "x-memfw-lint-ignore": ["ignored/readme.md", "ignored/data.txt"],
        },
        "# Index",
    )
    (bundle / "log.md").write_text("# Log\n", encoding="utf-8")
    (bundle / ".hidden.md").write_text("hidden dotfile\n", encoding="utf-8")
    (bundle / "ignored").mkdir()
    (bundle / "ignored" / "readme.md").write_text("no frontmatter but ignored\n", encoding="utf-8")
    (bundle / "ignored" / "data.txt").write_text("non-md ignored\n", encoding="utf-8")

    # 1. okf_no_frontmatter (md without frontmatter + non-md unignored file)
    _write_md(bundle / "no_fm.md", None, f"Plain body {secret_sentinel}\n")
    (bundle / "stray.txt").write_text(f"stray {secret_sentinel}\n", encoding="utf-8")

    # 2. okf_no_type (empty string counts as absent)
    _write_md(bundle / "no_type.md", _valid_concept(type="   "), secret_sentinel)

    # 3. okf_type_unknown
    _write_md(bundle / "bad_type.md", _valid_concept(type="bogus-type"), secret_sentinel)

    # 4. okf_title_missing & okf_description_missing (empty/null)
    _write_md(bundle / "no_td.md", _valid_concept(title="", description=None), secret_sentinel)

    # 5. okf_status_invalid (and unmapped warning)
    _write_md(bundle / "bad_status.md", _valid_concept(status="totally-custom"), secret_sentinel)

    # 6. okf_key_conflict:<k>
    _write_md(
        bundle / "conflict.md",
        _valid_concept(**{"x-memfw-privacy": "local-private", "privacy": "public"}),
        secret_sentinel,
    )

    # 7. okf_datetime_no_offset:<k> (naive datetime, while pure date is allowed)
    _write_md(
        bundle / "naive_dt.md",
        _valid_concept(
            **{
                "x-memfw-created": "2026-11-27",
                "x-memfw-updated": "2026-11-27T14:30:00",
            }
        ),
        secret_sentinel,
    )

    # 8. okf_reserved_prefix:<k>
    _write_md(
        bundle / "reserved.md",
        _valid_concept(**{"x-memfw-custom-domain": "nope"}),
        secret_sentinel,
    )

    # 9. okf_generated_missing (malformed generated block)
    _write_md(
        bundle / "bad_gen.md",
        _valid_concept(generated={"by": "deepseek/chat"}),
        secret_sentinel,
    )

    res = lint_okf(bundle)
    assert not res.ok
    error_codes = {item.code for item in res.errors}
    expected_errors = {
        "okf_no_frontmatter",
        "okf_no_type",
        "okf_type_unknown",
        "okf_title_missing",
        "okf_description_missing",
        "okf_status_invalid",
        "okf_key_conflict:privacy",
        "okf_datetime_no_offset:x-memfw-updated",
        "okf_reserved_prefix:x-memfw-custom-domain",
        "okf_generated_missing",
    }
    assert expected_errors.issubset(error_codes), error_codes
    # Ignored and reserved files must NOT appear in errors
    error_files = {item.file for item in res.errors}
    assert "index.md" not in error_files
    assert "log.md" not in error_files
    assert ".hidden.md" not in error_files
    assert "ignored/readme.md" not in error_files
    assert "ignored/data.txt" not in error_files
    assert "stray.txt" in error_files

    # CLI JSON output: exit code 1, zero file content, bundle-relative paths only
    runner = CliRunner()
    cli_res = runner.invoke(app, ["okf", "lint", str(bundle)])
    assert cli_res.exit_code == 1
    assert secret_sentinel not in cli_res.output
    assert str(tmp_path) not in cli_res.output
    payload = json.loads(cli_res.output)
    assert payload["error_counts"]["okf_key_conflict:privacy"] == 1
    assert payload["warning_counts"]["okf_status_unmapped"] == 1
    for entry in payload["errors"] + payload["warnings"]:
        assert not entry["file"].startswith("/")


def test_okf_lint_all_warning_codes_and_exit_codes_0_and_2(tmp_path: Path) -> None:
    bundle = tmp_path / "lint-warnings"
    bundle.mkdir()
    _write_md(
        bundle / "index.md",
        {"okf_version": "0.3", "title": "Warnings", "description": "Warning-only bundle."},
        "# Index",
    )
    _write_md(
        bundle / "warn.md",
        _valid_concept(
            type="wrapper",
            status="deprecated",
            tags=[],
            **{
                "x-memfw-status-original": "weird-legacy-state",
                "privacy": "shared",
            },
        ),
        "See [[Other Note]] for details.",
    )
    res = lint_okf(bundle)
    assert res.ok, res.errors
    warning_codes = {item.code for item in res.warnings}
    assert {
        "okf_status_unmapped",
        "okf_tags_missing",
        "okf_wikilink_only",
        "okf_unprefixed_memfw_key:privacy",
        "okf_superseded_by_missing",
    }.issubset(warning_codes), warning_codes

    runner = CliRunner()
    # Warnings only -> exit code 0
    ok_res = runner.invoke(app, ["okf", "lint", str(bundle)])
    assert ok_res.exit_code == 0, ok_res.output
    # Missing / unreadable input -> exit code 2
    missing_res = runner.invoke(app, ["okf", "lint", str(tmp_path / "does-not-exist")])
    assert missing_res.exit_code == 2

    # Symlink escaping bundle -> exit code 2
    outside = tmp_path / "outside.md"
    outside.write_text("---\ntype: note\n---\n\noutside\n", encoding="utf-8")
    sym_bundle = tmp_path / "sym-bundle"
    sym_bundle.mkdir()
    os.symlink(outside, sym_bundle / "leak.md")
    sym_res = runner.invoke(app, ["okf", "lint", str(sym_bundle)])
    assert sym_res.exit_code == 2


# ---------------------------------------------------------------------------
# Task 1.3: memfw okf normalize (§2.2 prefixing, §2.3 domain keys preserved,
# §3 full type map + unclassified, §4 full status map, NEVER overwrite original,
# reversible unified diff)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_type", "expected_type", "expected_extra"),
    [
        ("reference", "reference", {}),
        ("architecture-guide", "reference", {}),
        ("design", "reference", {}),
        ("feedback", "feedback", {}),
        ("project", "project", {}),
        ("index", "index", {}),
        ("user", "user", {}),
        ("user-model", "user", {}),
        ("redirect-note", "wrapper", {"status": "deprecated"}),
        ("memory-bridge", "wrapper", {"status": "deprecated"}),
        ("wrapper", "wrapper", {"status": "deprecated"}),
        ("legacy-wrapper", "wrapper", {"status": "deprecated"}),
        ("academic-course-wrapper", "wrapper", {"status": "deprecated"}),
        ("lesson", "lesson", {}),
        ("agent-memory-daily", "activity-log", {"x-memfw-class": "experience"}),
        ("academic-course-note", "course-note", {}),
        ("academic-book-chapter-note", "book-note", {}),
        ("academic-note", "note", {}),
        ("auxiliary-note", "note", {}),
        ("concept", "concept", {}),
        ("canonical", "unclassified", {"status": "stable"}),
        ("totally-unknown-type", "unclassified", {"status": "draft"}),
    ],
)
def test_okf_normalize_type_mapping_table(
    tmp_path: Path,
    raw_type: str,
    expected_type: str,
    expected_extra: dict[str, str],
) -> None:
    src = tmp_path / "src"
    _write_md(
        src / "doc.md",
        {
            "type": raw_type,
            "title": "Type Map Test",
            "description": "Synthetic description.",
            "course": "SYNTH101",  # domain key (§2.3) must stay untouched
        },
        "Body text.",
    )
    out = tmp_path / "out"
    res = normalize_okf(src, output=out)
    assert res.errors == []
    normalized_front = yaml.safe_load(
        (out / "doc.md").read_text(encoding="utf-8").split("---\n", 2)[1]
    )
    assert normalized_front["type"] == expected_type
    assert normalized_front["course"] == "SYNTH101"
    for k, v in expected_extra.items():
        assert normalized_front[k] == v


@pytest.mark.parametrize(
    ("raw_status", "expected_status", "expected_progress", "expect_unmapped"),
    [
        ("active", "stable", None, False),
        ("canonical", "stable", None, False),
        ("current", "stable", None, False),
        ("stable", "stable", None, False),
        ("complete", "stable", None, False),
        ("completed", "stable", None, False),
        ("upgraded", "stable", None, False),
        ("migrated", "stable", None, False),
        ("recorded", "stable", None, False),
        ("已读", "stable", "read", False),
        ("candidate", "draft", None, False),
        ("partial", "draft", None, False),
        ("draft", "draft", None, False),
        ("not-started", "draft", "unread", False),
        ("retired", "deprecated", None, False),
        ("archived", "deprecated", None, False),
        ("compatibility-shim", "deprecated", None, False),
        ("migrated-wrapper", "deprecated", None, False),
        ("deprecated", "deprecated", None, False),
        ("custom-unmapped-status", "draft", None, True),
    ],
)
def test_okf_normalize_status_mapping_table(
    tmp_path: Path,
    raw_status: str,
    expected_status: str,
    expected_progress: str | None,
    expect_unmapped: bool,
) -> None:
    src = tmp_path / "src"
    _write_md(
        src / "doc.md",
        {
            "type": "note",
            "title": "Status Map Test",
            "description": "Synthetic description.",
            "status": raw_status,
        },
        "Body text.",
    )
    out = tmp_path / "out"
    res = normalize_okf(src, output=out)
    assert res.errors == []
    front = yaml.safe_load((out / "doc.md").read_text(encoding="utf-8").split("---\n", 2)[1])
    assert front["status"] == expected_status
    if raw_status != expected_status:
        assert front["x-memfw-status-original"] == raw_status
    if expected_progress is not None:
        assert front["x-memfw-progress"] == expected_progress
    assert res.items[0].unmapped_status is expect_unmapped


def test_okf_normalize_prefixes_keys_never_overwrites_and_produces_reversible_diff(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    orig_file = _write_md(
        src / "note.md",
        {
            "memory_type": "lesson",
            "title": "Lesson Learned",
            "description": "Synthetic lesson description.",
            "status": "active",
            "tags": "single-tag",
            "privacy": "shared",
            "sensitivity": "public",
            "tenant": "",
            "scope": "team",
            "created_at": "2026-11-27T10:00:00Z",
            "modified_at": "2026-11-27T11:00:00+00:00",
            "oid": "oid-42",
            "week": 3,
        },
        "Original body stays verbatim.\n\nSecond paragraph.",
    )
    before_bytes = orig_file.read_bytes()

    # Refuses overwriting source in place
    with pytest.raises(ValueError):
        normalize_okf(src, output=src)

    out = tmp_path / "normalized"
    res = normalize_okf(src, output=out)
    assert res.errors == []
    # Original file MUST be byte-for-byte untouched
    assert orig_file.read_bytes() == before_bytes
    assert (out / "note.md").is_file()
    assert (out / "normalize.diff").is_file()

    front = yaml.safe_load((out / "note.md").read_text(encoding="utf-8").split("---\n", 2)[1])
    assert front["type"] == "lesson"
    assert front["status"] == "stable"
    assert front["x-memfw-status-original"] == "active"
    assert front["tags"] == ["single-tag"]
    assert front["x-memfw-privacy"] == "shared"
    assert front["x-memfw-sensitivity"] == "public"
    assert "x-memfw-tenant" not in front  # empty string treated as absent (§2.1)
    assert front["x-memfw-scope"] == "team"
    assert front["x-memfw-created"] == "2026-11-27T10:00:00Z"
    assert front["x-memfw-updated"] == "2026-11-27T11:00:00+00:00"
    assert front["x-memfw-id"] == "oid-42"
    assert front["week"] == 3  # domain key preserved verbatim
    for unprefixed in ("privacy", "sensitivity", "scope", "created_at", "modified_at", "oid"):
        assert unprefixed not in front

    # Diff is a valid unified diff showing old -> new and reversible
    diff_text = (out / "normalize.diff").read_text(encoding="utf-8")
    assert "--- a/note.md" in diff_text
    assert "+++ b/note.md" in diff_text
    assert "-privacy: shared" in diff_text
    assert "+x-memfw-privacy: shared" in diff_text

    # Normalized output passes lint with 0 errors
    assert lint_okf(out / "note.md").ok

    # Rejects illegal x-memfw-* domain key (fail closed)
    bad_src = tmp_path / "bad-src"
    _write_md(
        bad_src / "illegal.md",
        _valid_concept(**{"x-memfw-illegal": "boom"}),
        "Body.",
    )
    bad_res = normalize_okf(bad_src, output=tmp_path / "bad-out")
    assert any("okf_reserved_prefix:x-memfw-illegal" in e for e in bad_res.errors)
    assert not (tmp_path / "bad-out" / "illegal.md").exists()

    # CLI test: normalize refuses in-place output with exit code 2
    runner = CliRunner()
    bad_cli = runner.invoke(app, ["okf", "normalize", str(src), "--out", str(src)])
    assert bad_cli.exit_code == 2
    ok_cli = runner.invoke(
        app, ["okf", "normalize", str(src), "--out", str(tmp_path / "cli-out"), "--json"]
    )
    assert ok_cli.exit_code == 0, ok_cli.output
    assert orig_file.read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# Task 1.4: memfw okf export wikilinks conversion & exact counts
# ---------------------------------------------------------------------------


def test_okf_export_converts_unique_wikilinks_and_counts_unresolved_and_ambiguous(
    tmp_path: Path,
) -> None:
    vault = Repository(tmp_path / "vault")
    vault.init()
    vault.add(
        memory_id="alpha-target",
        title="Alpha Target",
        body="Target concept body.",
        tags=["type:concept"],
    )
    vault.add(
        memory_id="dup-1",
        title="Shared Name",
        body="First duplicate title.",
        tags=["type:note"],
    )
    vault.add(
        memory_id="dup-2",
        title="Shared Name",
        body="Second duplicate title.",
        tags=["type:note"],
    )
    vault.add(
        memory_id="linker",
        title="Linker Note",
        body=(
            "Unique by id: [[alpha-target]].\n"
            "Unique with alias: [[Alpha Target|Custom Alpha]].\n"
            "Ambiguous title: [[Shared Name]].\n"
            "Missing target: [[Does Not Exist]].\n"
            "Code sample stays untouched: `[[alpha-target]]`.\n"
        ),
        tags=["type:note"],
    )

    bundle = tmp_path / "okf-links"
    result = export_okf(vault.root, bundle, okf_version="0.3", now=FROZEN_NOW)
    assert result.valid
    assert result.wikilinks_resolved == 2
    assert result.wikilinks_unresolved == 1
    assert result.wikilinks_ambiguous == 1

    linker_text = (bundle / "linker.md").read_text(encoding="utf-8")
    assert "[alpha-target](alpha-target.md)" in linker_text
    assert "[Custom Alpha](alpha-target.md)" in linker_text
    assert "[[Shared Name]]" in linker_text
    assert "[[Does Not Exist]]" in linker_text
    assert "`[[alpha-target]]`" in linker_text

    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["wikilinks"] == {
        "resolved": 2,
        "unresolved": 1,
        "ambiguous": 1,
    }


# ---------------------------------------------------------------------------
# Adversarial self-review regression tests (C1-C4, I1-I5, M1-M3)
# ---------------------------------------------------------------------------


def test_adversarial_c1_normalize_never_overwrites_case_alias_or_symlink_subdir(
    tmp_path: Path,
) -> None:
    src = tmp_path / "Notes"
    orig = _write_md(src / "doc.md", {"type": "design", "title": "T", "description": "D"}, "Body.")
    before = orig.read_bytes()

    # Case-insensitive overlap on macOS (single-file -> parent dir alias, or dir -> subdir alias)
    with pytest.raises(ValueError):
        normalize_okf(orig, output=tmp_path / "NOTES")
    with pytest.raises(ValueError):
        normalize_okf(src, output=tmp_path / "NOTES" / "sub")
    assert orig.read_bytes() == before

    # Pre-existing non-empty output directory containing symlinked subdir or normalize.diff
    out_poison = tmp_path / "poison_out"
    out_poison.mkdir()
    os.symlink(src, out_poison / "sub")
    with pytest.raises(ValueError):
        normalize_okf(src, output=out_poison)
    assert orig.read_bytes() == before


def test_adversarial_c2_reversible_unified_diff_no_trailing_newline_and_patch_reverse(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    # Missing trailing newline + trailing space on body line
    orig_text = (
        "---\ntype: design\ntitle: T\ndescription: D\nstatus: active\nprivacy: shared\n"
        "---\n\nBody no newline  "
    )
    (src / "sub" / "a.md").write_text(orig_text, encoding="utf-8")
    (src / "b.md").write_text(
        "---\ntype: user-model\ntitle: U\ndescription: DU\nstatus: retired\n---\n\nSecond body\n",
        encoding="utf-8",
    )

    out = tmp_path / "out"
    res = normalize_okf(src, output=out)
    assert res.ok
    diff_text = (out / "normalize.diff").read_text(encoding="utf-8")
    assert "\\ No newline at end of file\n" in diff_text

    # Actually reverse-apply normalize.diff onto a copy of `out` using `patch -p1 -R`
    patch_bin = shutil.which("patch")
    if patch_bin is not None:
        reverted = tmp_path / "reverted"
        shutil.copytree(out, reverted)
        proc = subprocess.run(
            [patch_bin, "-p1", "-R", "-i", str(out / "normalize.diff")],
            cwd=reverted,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"patch -R failed: {proc.stdout}\n{proc.stderr}"
        assert (reverted / "sub" / "a.md").read_text(encoding="utf-8") == orig_text
        assert (reverted / "b.md").read_text(encoding="utf-8") == (
            src / "b.md"
        ).read_text(encoding="utf-8")


def test_adversarial_c3_c4_i1_i2_lint_yaml_errors_paths_and_edge_cases(
    tmp_path: Path,
) -> None:
    # C3: Invalid unquoted date & non-string YAML key must NOT crash lint or normalize
    bad_yaml_text = (
        "---\n"
        "type: note\n"
        "title: T\n"
        "description: D\n"
        "status: stable\n"
        "x-memfw-created: 2026-02-30\n"
        "x-memfw-updated: 2026-11-27T10:00:00+99:99\n"
        "123: numeric_key\n"
        "---\n\nBody.\n"
    )
    errs, _ = lint_concept_text("bad.md", bad_yaml_text)
    codes = {e.code for e in errs}
    assert "okf_datetime_no_offset:x-memfw-created" in codes
    assert "okf_datetime_no_offset:x-memfw-updated" in codes

    # I2: generated: null counts as absent; bool vs int conflicts; Z == +00:00 no false conflict;
    # case-insensitive status map consistency; non-string title/description rejected.
    clean_null_gen = (
        "---\n"
        "type: note\n"
        "title: Good Title\n"
        "description: Good desc.\n"
        "status: stable\n"
        "generated: null\n"
        "x-memfw-created: 2026-11-27T10:00:00Z\n"
        'created: "2026-11-27T10:00:00+00:00"\n'
        "x-memfw-status-original: Active\n"
        "tags: [a]\n"
        "---\n\nBody.\n"
    )
    errs2, warns2 = lint_concept_text("clean.md", clean_null_gen)
    assert errs2 == [], errs2
    assert "okf_status_unmapped" not in {w.code for w in warns2}

    bool_conflict = (
        "---\n"
        "type: note\n"
        "title: true\n"
        "description: [1]\n"
        "status: stable\n"
        "x-memfw-id: true\n"
        "id: 1\n"
        "---\n\nBody.\n"
    )
    errs3, _ = lint_concept_text("bool.md", bool_conflict)
    codes3 = {e.code for e in errs3}
    assert {"okf_title_missing", "okf_description_missing", "okf_key_conflict:id"}.issubset(codes3)

    # C4: Unreadable file / symlink parent escape must exit 2 WITHOUT leaking host absolute path
    secret_dir = tmp_path / "super_secret_host_dir"
    secret_dir.mkdir()
    outside = secret_dir / "outside.md"
    outside.write_text("---\ntype: note\n---\n\nsecret\n", encoding="utf-8")
    bundle = tmp_path / "b"
    bundle.mkdir()
    os.symlink(secret_dir, bundle / "escape_sub")
    runner = CliRunner()
    res_esc = runner.invoke(
        app,
        [
            "okf",
            "lint",
            str(bundle / "escape_sub" / "outside.md"),
            "--bundle-root",
            str(bundle),
        ],
    )
    assert res_esc.exit_code == 2
    assert "super_secret_host_dir" not in res_esc.output

    # I1: validate_okf_bundle refuses symlinks (no O_NOFOLLOW bypass)
    val_sym = validate_okf_bundle(bundle)
    assert not val_sym.valid

    # M2: x-memfw-lint-ignore with trailing slash and ./ prefix
    ign_bundle = tmp_path / "ign"
    _write_md(
        ign_bundle / "index.md",
        {
            "okf_version": "0.3",
            "title": "Ign",
            "description": "Ign",
            "x-memfw-lint-ignore": ["drafts/", "./misc.txt"],
        },
        "# Index",
    )
    (ign_bundle / "drafts").mkdir()
    (ign_bundle / "drafts" / "wip.md").write_text("no fm\n", encoding="utf-8")
    (ign_bundle / "misc.txt").write_text("not md\n", encoding="utf-8")
    assert lint_okf(ign_bundle).ok


def test_adversarial_i3_i4_i5_m1_m3_normalize_import_wikilinks_and_paths(
    tmp_path: Path,
) -> None:
    # I3: unknown type forces draft even if old status was active; canonical forces stable
    # even if draft; wrapper overriding status: stable preserves x-memfw-status-original: stable
    _, item_u, errs_u = normalize_concept_text(
        "u.md", "---\ntype: unknown-xyz\ntitle: T\ndescription: D\nstatus: active\n---\n\nB\n"
    )
    assert errs_u == [] and item_u is not None
    assert item_u.type_after == "unclassified" and item_u.status_after == "draft"

    rendered_c, item_c, errs_c = normalize_concept_text(
        "c.md", "---\ntype: canonical\ntitle: T\ndescription: D\nstatus: draft\n---\n\nB\n"
    )
    assert errs_c == [] and item_c is not None and rendered_c is not None
    assert item_c.type_after == "unclassified" and item_c.status_after == "stable"
    assert "x-memfw-status-original: draft" in rendered_c

    rendered_w, item_w, errs_w = normalize_concept_text(
        "w.md", "---\ntype: redirect-note\ntitle: T\ndescription: D\nstatus: stable\n---\n\nB\n"
    )
    assert errs_w == [] and item_w is not None and rendered_w is not None
    assert item_w.type_after == "wrapper" and item_w.status_after == "deprecated"
    assert "x-memfw-status-original: stable" in rendered_w

    # I4: _imported_privacy takes stricter level across x-memfw-privacy, privacy, memfw.privacy
    assert _imported_privacy(None, {"privacy": "shared"}) == "shared"
    assert (
        _imported_privacy(
            {"privacy": "local-private"},
            {"x-memfw-privacy": "public"},
        )
        == "local-private"
    )
    assert (
        _imported_privacy(None, {"x-memfw-privacy": "public", "privacy": "shared"}) == "shared"
    )

    # I5: nested subdirs, spaces URL-encoded, double-backtick inline code, nested fences,
    # self-anchor [[#Intro]], relative [[../parent]], escaped \[[d/e]], and ![[embed]]
    body = (
        "Nested: [[d/e]].\n"
        "Spaced heading: [[d/e#My Section|Alias]].\n"
        "Spaced file: [[My Note.md]].\n"
        "Self anchor: [[#Intro]].\n"
        "Relative: [[../sib]].\n"
        "Escaped: \\[[d/e]].\n"
        "Embed: ![[diagram.png]].\n"
        "Double backtick: ``[[d/e]] ` inside`` end.\n"
        "```markdown\n```python\n[[d/e]]\n```\n```\n"
    )
    converted, stats = convert_wikilinks(
        body,
        "a/b/c.md",
        ["a/b/c.md", "a/sib.md", "d/e.md", "sub/My Note.md"],
    )
    assert stats.resolved == 5
    assert stats.unresolved == 0
    assert stats.ambiguous == 0
    assert "[d/e](../../d/e.md)" in converted
    assert "[Alias](../../d/e.md#My%20Section)" in converted
    assert "[My Note.md](../../sub/My%20Note.md)" in converted
    assert "[#Intro](#Intro)" in converted
    assert "[../sib](../sib.md)" in converted
    assert "\\[[d/e]]" in converted
    assert "![[diagram.png]]" in converted
    assert "``[[d/e]] ` inside``" in converted
    assert "```python\n[[d/e]]\n```" in converted

    # M3: resolve_okf_path rejects URI schemes
    assert resolve_okf_path("notes/a.md", "https://example.com/b.md") is None
    assert resolve_okf_path("notes/a.md", "urn:memfw:123") is None



@pytest.mark.parametrize("index_front", [None, {"okf_version": "0.3"}])
def test_bundle_entry_points_report_missing_root_fields(tmp_path: Path, index_front) -> None:
    bundle = tmp_path / "bundle"
    _write_md(bundle / "note.md", _valid_concept(), "body")
    if index_front is not None:
        _write_md(bundle / "index.md", index_front, "index")
    assert not lint_okf(bundle).ok
    assert not validate_okf_bundle(bundle).valid
    assert any("index.md" in error for error in normalize_okf(bundle, dry_run=True).warnings)


def test_reimport_reports_pending_classification_change(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    bundle = tmp_path / "bundle"
    note = bundle / "note.md"
    _write_md(note, _valid_concept(**{"x-memfw-privacy": "public"}), "body")
    original = import_okf(bundle, repository.root, dry_run=False)
    assert original.items[0].status == "staged"
    _write_md(note, _valid_concept(**{"x-memfw-privacy": "local-private"}), "body")
    reimport = import_okf(bundle, repository.root)
    assert reimport.items[0].status == "classification_changed"


def test_markdown_multiline_code_and_indented_code_are_preserved() -> None:
    body = "`start\n[[target]] end`\n\n    [[target]]\n\n[[target]]\n"
    converted, stats = convert_wikilinks(body, "note.md", ["note.md", "target.md"])
    assert converted == body.removesuffix("[[target]]\n") + "[target](target.md)\n"
    assert stats.resolved == 1


def test_normalize_keeps_exact_original_status() -> None:
    text = "---\ntype: note\nstatus: '  Active  '\n---\nBody\n"
    rendered, _, errors = normalize_concept_text("note.md", text)
    assert not errors
    assert rendered is not None
    assert yaml.safe_load(rendered.split("---")[1])["x-memfw-status-original"] == "  Active  "


def test_default_export_retains_v02_bytes(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("One", "[[two]]", memory_id="one")
    repository.add("Two", "body", memory_id="two")
    out = tmp_path / "export"
    export_okf(repository.root, out, now=FROZEN_NOW)
    assert "(/one.md)" in (out / "index.md").read_text()
    assert "[[two]]" in (out / "one.md").read_text()
    assert "wikilinks" not in json.loads((out / "manifest.json").read_text())
