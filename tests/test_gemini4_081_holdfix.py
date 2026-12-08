"""Regression tests for 0.8.1 integration HOLD fixes (gemini-4 rev5).

Covers:
- BLOCKER-1: okf.importer._imported_privacy fail-closed on blank/empty collections
  and strictest-wins across privacy and sensitivity keys (catalog-v1 §4 / N46).
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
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
        '---\nokf_version: "0.3"\ntype: index\ntitle: Index\ndescription: Index\n---\n'
        "\n- [c](c.md)\n",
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


class _RejectMemfwFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: Any = None,
    ) -> Any:
        if fullname == "memfw" or fullname.startswith("memfw."):
            raise ModuleNotFoundError(f"No module named '{fullname}'")
        return None


def test_blocker3_standalone_readonly_search_vault_works_without_memfw_package(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add(
        title="Standalone Probe",
        body="Body containing standaloneprobe98765 token.",
        privacy="local-private",
    )
    MemoryIndex(vault / "index.sqlite3").rebuild(repo)

    readonly_src = Path(__file__).resolve().parents[1] / "src" / "memfw" / "index" / "readonly.py"
    spec = importlib.util.spec_from_file_location("standalone_readonly_blocker3", readonly_src)
    assert spec is not None and spec.loader is not None
    standalone_mod = importlib.util.module_from_spec(spec)

    saved_memfw = {
        k: sys.modules.pop(k)
        for k in list(sys.modules)
        if k == "memfw" or k.startswith("memfw.")
    }
    finder = _RejectMemfwFinder()
    sys.meta_path.insert(0, finder)
    try:
        spec.loader.exec_module(standalone_mod)
        # 1. Without concepts/ directory
        res_plain = standalone_mod.search_vault(
            vault, "standaloneprobe98765", clearance="local-private"
        )
        assert res_plain["degraded"] is False
        assert len(res_plain["results"]) == 1
        assert res_plain["results"][0]["title"] == "Standalone Probe"

        # 2. With concepts/ directory present -> degrades alias expansion cleanly
        (vault / "concepts").mkdir()
        res_with_concepts = standalone_mod.search_vault(
            vault, "standaloneprobe98765", clearance="local-private"
        )
        assert len(res_with_concepts["results"]) == 1
        assert res_with_concepts["results"][0]["title"] == "Standalone Probe"
    finally:
        sys.meta_path.remove(finder)
        sys.modules.pop("standalone_readonly_blocker3", None)
        sys.modules.pop("memfw_read_path", None)
        sys.modules.update(saved_memfw)


def test_concern5_fractional_backlog_min_days_triggers_accurately(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    MemoryIndex(vault / "index.sqlite3").rebuild(repo)

    cand = vault / "_candidates" / "remember" / "pending-fractional.md"
    cand.parent.mkdir(parents=True, exist_ok=True)
    cand.write_text("# pending candidate\n", encoding="utf-8")

    gateway = Gateway(vault, fleet_compat=True)

    def _call_status() -> dict[str, Any]:
        gateway.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_status", "arguments": {}},
            }
        )
        raw_out = capsys.readouterr().out.strip().splitlines()[-1]
        resp = json.loads(raw_out)
        return json.loads(resp["result"]["content"][0]["text"])

    def _set_backlog_min_days(days: float) -> None:
        cfg = yaml.safe_load(repo.config_path.read_text(encoding="utf-8")) or {}
        cfg["runtime"] = {"status": {"backlog_min_days": days}}
        repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    # Threshold 0.5d (12h): 0.25d (6h) does not trigger, 0.75d (18h) DOES trigger.
    _set_backlog_min_days(0.5)
    t_6h = time.time() - (0.25 * 86400)
    os.utime(cand, (t_6h, t_6h))
    st_6h = _call_status()
    assert not any(i.startswith("candidates_backlog:") for i in st_6h["issues"])
    assert type(st_6h["candidates"]["oldest_pending_days"]) is int
    assert st_6h["candidates"]["oldest_pending_days"] == 0

    t_18h = time.time() - (0.75 * 86400)
    os.utime(cand, (t_18h, t_18h))
    st_18h = _call_status()
    assert any(i.startswith("candidates_backlog:") for i in st_18h["issues"])
    assert type(st_18h["candidates"]["oldest_pending_days"]) is int
    assert st_18h["candidates"]["oldest_pending_days"] == 0

    # Threshold 1.5d (36h): 1.25d (30h) does not trigger, 1.75d (42h) DOES trigger.
    _set_backlog_min_days(1.5)
    t_30h = time.time() - (1.25 * 86400)
    os.utime(cand, (t_30h, t_30h))
    st_30h = _call_status()
    assert not any(i.startswith("candidates_backlog:") for i in st_30h["issues"])

    t_42h = time.time() - (1.75 * 86400)
    os.utime(cand, (t_42h, t_42h))
    st_42h = _call_status()
    assert any(i.startswith("candidates_backlog:") for i in st_42h["issues"])
    assert st_42h["candidates"]["oldest_pending_days"] == 1


def test_adversarial_concern2_dotdot_and_reserved_or_ignored_symlinks_rejected(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle"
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
    outside = tmp_path / "outside.md"
    outside.write_text(valid_concept, encoding="utf-8")
    (bundle / "real.md").write_text(valid_concept, encoding="utf-8")
    (bundle / "link.md").symlink_to(bundle / "real.md")
    (bundle / "sublink").symlink_to(sub)
    index_text = (
        "---\n"
        "type: index\n"
        "title: Idx\n"
        "description: Idx\n"
        "x-memfw-lint-ignore:\n"
        "  - 'ignored-*'\n"
        "---\n"
    )
    (bundle / "index_target.md").write_text(index_text, encoding="utf-8")
    (bundle / "index.md").write_text(index_text, encoding="utf-8")
    (sub / "index.md").write_text(
        "---\ntype: index\ntitle: Sub\ndescription: Sub\n---\n",
        encoding="utf-8",
    )
    (bundle / "ignored-link.md").symlink_to(bundle / "real.md")

    # Critical #1: .. traversal must raise OkfLintInputError, never silently skip via _is_dot_path
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / ".." / "outside.md"], bundle_root=bundle)
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / "real.md", bundle / ".." / "outside.md"], bundle_root=bundle)
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / "real.md", bundle / "sub" / ".." / "link.md"], bundle_root=bundle)

    # Important #2: symlinks on reserved/ignored names or symlinked subdirs must be rejected
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / "sublink" / "index.md"], bundle_root=bundle)
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / "real.md", bundle / "ignored-link.md"], bundle_root=bundle)

    # Symlinked index.md in multi-file list mode must also be rejected
    (bundle / "index.md").unlink()
    (bundle / "index.md").symlink_to(bundle / "index_target.md")
    with pytest.raises(OkfLintInputError):
        lint_okf([bundle / "real.md", bundle / "index.md"], bundle_root=bundle)


@pytest.mark.parametrize(
    "frontmatter_lines",
    [
        'sensitivity: "   "',
        'x-memfw-sensitivity: "   "',
        'x-memfw-sensitivity: "   "\nsensitivity: public',
        'x-memfw-sensitivity: []\nprivacy: public',
        'x-memfw-sensitivity: null\nsensitivity: public',
    ],
)
def test_adversarial_concern1_blank_sensitivity_reports_conflict_and_never_downgrades(
    frontmatter_lines: str,
) -> None:
    text = (
        "---\n"
        "type: note\n"
        "title: Blank Sensitivity\n"
        "description: Blank sensitivity conflict check\n"
        "status: stable\n"
        f"{frontmatter_lines}\n"
        "---\n\n"
        "Body.\n"
    )
    rendered, item, norm_errors = normalize_concept_text("c.md", text)
    assert rendered is None
    assert item is None
    assert "c.md: okf_key_conflict:sensitivity" in norm_errors

    lint_errors, _ = lint_concept_text("c.md", text)
    assert any(err.code == "okf_key_conflict:sensitivity" for err in lint_errors)


@pytest.mark.parametrize(
    ("front", "expected"),
    [
        ({"x-memfw-privacy": "public", "tags": ["privacy:local-private"]}, "local-private"),
        ({"x-memfw-privacy": "public", "tags": ["sensitivity:private"]}, "local-private"),
        ({"x-memfw-privacy": "public", "tags": ["privacy:shared"]}, "shared"),
        ({"x-memfw-privacy": "public", "tags": ["privacy:"]}, "local-private"),
        ({"x-memfw-privacy": "public", "tags": ["privacy:PUBLIC"]}, "local-private"),
        ({"x-memfw-privacy": "public", "tags": ["privacy: public"]}, "local-private"),
        ({"tags": "sensitivity:private"}, "local-private"),
        ({"tags": ["type:note", "topic:general"]}, None),
    ],
)
def test_adversarial_blocker1_imported_privacy_folds_privacy_and_sensitivity_tags(
    front: dict[str, Any], expected: str | None
) -> None:
    assert _imported_privacy(None, front) == expected
