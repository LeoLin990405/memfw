"""Regression tests for 0.8.1 integration HOLD fixes (gemini-4 rev5).

Covers:
- BLOCKER-1: okf.importer._imported_privacy fail-closed on blank/empty collections
  and strictest-wins across privacy and sensitivity keys (catalog-v1 §4 / N46).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.okf.importer import _imported_privacy, import_okf
from memfw.okf.lint import OkfLintInputError, lint_concept_text, lint_okf
from memfw.okf.normalize import normalize_concept_text
from memfw.storage.candidate_files import read_candidate


def _write_min_bundle(bundle: Path, concept_text: str) -> None:
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "manifest.json").write_text(
        json.dumps(
            {
                "okf_version": "0.3",
                "bundle_id": "test-holdfix-bundle",
                "name": "holdfix",
            }
        ),
        encoding="utf-8",
    )
    (bundle / "index.md").write_text(
        "---\ntype: index\ntitle: Index\ndescription: Index\n---\n\n- [c](c.md)\n",
        encoding="utf-8",
    )
    (bundle / "log.md").write_text("# Log\n", encoding="utf-8")
    (bundle / "c.md").write_text(concept_text, encoding="utf-8")


@pytest.mark.parametrize(
    ("raw_memfw", "front", "expected"),
    [
        # Absent everywhere -> None (vault default applies on candidate-apply)
        (None, {}, None),
        ({}, {}, None),
        # Blank, empty, null, empty-collection privacy keys must fail closed -> local-private
        (None, {"x-memfw-privacy": "   "}, "local-private"),
        (None, {"x-memfw-privacy": ""}, "local-private"),
        (None, {"x-memfw-privacy": []}, "local-private"),
        (None, {"x-memfw-privacy": {}}, "local-private"),
        (None, {"x-memfw-privacy": None}, "local-private"),
        (None, {"privacy": "   "}, "local-private"),
        (None, {"privacy": ""}, "local-private"),
        (None, {"privacy": []}, "local-private"),
        (None, {"privacy": None}, "local-private"),
        ({"privacy": "   "}, {}, "local-private"),
        # Downgrade bypass: blank/empty x-memfw-privacy cannot be loosened by privacy: public
        (None, {"x-memfw-privacy": "   ", "privacy": "public"}, "local-private"),
        ({"privacy": "public"}, {"x-memfw-privacy": []}, "local-private"),
        (None, {"x-memfw-privacy": "public", "privacy": "   "}, "local-private"),
        (None, {"x-memfw-privacy": "public", "privacy": ""}, "local-private"),
        # Sensitivity participates and strictest wins
        (
            None,
            {"x-memfw-privacy": "public", "x-memfw-sensitivity": "local-private"},
            "local-private",
        ),
        (
            None,
            {"x-memfw-privacy": "public", "sensitivity": "private"},
            "local-private",
        ),
        (
            None,
            {"x-memfw-privacy": "public", "x-memfw-sensitivity": "shared"},
            "shared",
        ),
        (
            None,
            {"x-memfw-privacy": "public", "x-memfw-sensitivity": "fleet"},
            "shared",
        ),
        (
            None,
            {"x-memfw-privacy": "shared", "x-memfw-sensitivity": "public"},
            "shared",
        ),
        (None, {"x-memfw-sensitivity": "private"}, "local-private"),
        (None, {"sensitivity": "shared"}, "shared"),
        (
            {"sensitivity": "private"},
            {"x-memfw-privacy": "public"},
            "local-private",
        ),
        # Blank / empty / null / unrecognized sensitivity fails closed -> local-private
        (None, {"x-memfw-privacy": "public", "x-memfw-sensitivity": "   "}, "local-private"),
        (None, {"x-memfw-privacy": "public", "x-memfw-sensitivity": ""}, "local-private"),
        (None, {"x-memfw-privacy": "public", "x-memfw-sensitivity": []}, "local-private"),
        (None, {"x-memfw-privacy": "public", "x-memfw-sensitivity": {}}, "local-private"),
        (None, {"x-memfw-privacy": "public", "x-memfw-sensitivity": None}, "local-private"),
        (None, {"x-memfw-sensitivity": "   "}, "local-private"),
        (
            None,
            {"x-memfw-privacy": "public", "x-memfw-sensitivity": ["public", "private"]},
            "local-private",
        ),
        (
            None,
            {"x-memfw-privacy": "public", "x-memfw-sensitivity": ["public", "   "]},
            "local-private",
        ),
        (
            None,
            {"x-memfw-privacy": "public", "x-memfw-sensitivity": ["public", "shared"]},
            "shared",
        ),
    ],
)
def test_blocker1_imported_privacy_fail_closed_and_sensitivity(
    raw_memfw: Any, front: dict[str, Any], expected: str | None
) -> None:
    assert _imported_privacy(raw_memfw, front) == expected


def test_blocker1_import_okf_stages_local_private_on_blank_or_sensitive(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    Repository(vault).init()

    bundle_blank = tmp_path / "bundle-blank"
    _write_min_bundle(
        bundle_blank,
        "---\n"
        "type: note\n"
        "title: Blank Privacy\n"
        "description: Blank privacy test\n"
        "x-memfw-privacy: \"   \"\n"
        "privacy: public\n"
        "---\n\n"
        "Body for blank privacy downgrade test.\n",
    )
    res_blank = import_okf(bundle_blank, vault, dry_run=False)
    assert len(res_blank.items) == 1
    assert res_blank.items[0].status == "staged"
    assert res_blank.items[0].candidate is not None
    assert read_candidate(Path(res_blank.items[0].candidate)).privacy == "local-private"

    bundle_sens = tmp_path / "bundle-sens"
    _write_min_bundle(
        bundle_sens,
        "---\n"
        "type: note\n"
        "title: Sensitive Note\n"
        "description: Sensitivity test\n"
        "x-memfw-privacy: public\n"
        "x-memfw-sensitivity: private\n"
        "---\n\n"
        "Body for sensitivity escalation test.\n",
    )
    res_sens = import_okf(bundle_sens, vault, dry_run=False)
    assert len(res_sens.items) == 1
    assert res_sens.items[0].status == "staged"
    assert res_sens.items[0].candidate is not None
    assert read_candidate(Path(res_sens.items[0].candidate)).privacy == "local-private"


@pytest.mark.parametrize(
    "frontmatter_lines",
    [
        'privacy: "   "',
        'x-memfw-privacy: "   "',
        'x-memfw-privacy: "   "\nprivacy: public',
        'x-memfw-privacy: public\nprivacy: "   "',
        'privacy: ""',
        'x-memfw-privacy: ""\nprivacy: public',
        "x-memfw-privacy: []\nprivacy: public",
        "x-memfw-privacy: null\nprivacy: public",
    ],
)
def test_concern1_blank_privacy_reports_conflict_and_never_drops_or_rewrites(
    frontmatter_lines: str,
) -> None:
    text = (
        "---\n"
        "type: note\n"
        "title: Blank Privacy\n"
        "description: Blank privacy conflict check\n"
        "status: stable\n"
        f"{frontmatter_lines}\n"
        "---\n\n"
        "Body.\n"
    )
    rendered, item, norm_errors = normalize_concept_text("c.md", text)
    assert rendered is None
    assert item is None
    assert "c.md: okf_key_conflict:privacy" in norm_errors

    lint_errors, _ = lint_concept_text("c.md", text)
    assert any(err.code == "okf_key_conflict:privacy" for err in lint_errors)


def test_concern2_lint_file_list_rejects_in_bundle_symlinks_without_resolve_fallback(
    tmp_path: Path,
) -> None:
    real_parent = tmp_path / "real_parent"
    bundle = real_parent / "bundle"
    sub = bundle / "sub"
    sub.mkdir(parents=True)
    valid_concept = (
        "---\n"
        "type: note\n"
        "title: Valid\n"
        "description: Valid concept\n"
        "status: stable\n"
        "---\n\n"
        "Body.\n"
    )
    (bundle / "real.md").write_text(valid_concept, encoding="utf-8")
    (sub / "nested.md").write_text(valid_concept, encoding="utf-8")
    (bundle / "link.md").symlink_to(bundle / "real.md")
    (bundle / "sublink").symlink_to(sub)

    # Ancestor symlink mimicking macOS /tmp -> /private/tmp so item_path != resolved_root
    alias_parent = tmp_path / "alias_parent"
    alias_parent.symlink_to(real_parent)
    alias_bundle = alias_parent / "bundle"

    outside_link = tmp_path / "outside_link.md"
    outside_link.symlink_to(bundle / "real.md")

    # Regular file reached through an ancestor symlink above bundle_root is allowed.
    ok_res = lint_okf([alias_bundle / "real.md"], bundle_root=bundle)
    assert ok_res.ok
    assert ok_res.files_checked == 1

    # Symlink file inside bundle MUST be rejected even when alias triggers relative_to mismatch.
    with pytest.raises(OkfLintInputError):
        lint_okf([alias_bundle / "link.md"], bundle_root=bundle)

    with pytest.raises(OkfLintInputError):
        lint_okf([alias_bundle / "link.md"], bundle_root=alias_bundle)

    # Multi-file list mode (bypasses single-target lstat) MUST still reject symlinks.
    with pytest.raises(OkfLintInputError):
        lint_okf([alias_bundle / "real.md", alias_bundle / "link.md"], bundle_root=bundle)

    with pytest.raises(OkfLintInputError):
        lint_okf([alias_bundle / "real.md", outside_link], bundle_root=bundle)

    # Symlink directory inside bundle MUST be rejected.
    with pytest.raises(OkfLintInputError):
        lint_okf([alias_bundle / "sublink" / "nested.md"], bundle_root=bundle)

    # Outside symlink pointing into bundle MUST be rejected.
    with pytest.raises(OkfLintInputError):
        lint_okf([outside_link], bundle_root=bundle)

    # Traversal component inside bundle pointing to symlink MUST be rejected.
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / "sub" / ".." / "link.md"], bundle_root=bundle)
