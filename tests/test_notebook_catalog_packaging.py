"""Packaging, architecture isolation, and hygiene tests for memfw-adapter-notebook-catalog."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "packages" / "adapters" / "memfw-adapter-notebook-catalog"
ADAPTER_SRC = ADAPTER / "src"
CORE_SRC = ROOT / "src" / "memfw"

BANNED_ADMIT_JUDGMENT_NAMES: frozenset[str] = frozenset(
    {
        "classify_privacy",
        "normalize_privacy",
        "tag_privacy_class",
        "tags_privacy_class",
        "metadata_privacy",
        "privacy_level",
        "legacy_privacy",
        "vault_legacy_privacy",
        "forced_privacy",
        "privacy_value",
        "evaluate",
        "filter_decision",
        "_skip_reason",
        "is_change_event",
        "join_lifecycle",
        "_strict_lifecycle",
        "_visible",
        "_row_visible",
        "temporally_visible",
        "edge_visible",
        "visible_related",
        "_strongest_lifecycle",
        "_strictest_privacy",
        "load_lifecycle",
        "lifecycle_source_state",
    }
)


def _is_allowed_adapter_import(module_name: str, stdlib: frozenset[str]) -> bool:
    if not module_name:
        return False
    top = module_name.split(".")[0]
    if top in stdlib:
        return True
    if top in {"memfw_adapter_notebook_catalog", "memfw_ports"}:
        return True
    return module_name == "memfw.ports" or module_name.startswith("memfw.ports.")


def test_pyproject_pins_metadata_scripts_and_entry_points() -> None:
    pyproject_path = ADAPTER / "pyproject.toml"
    assert pyproject_path.is_file(), f"missing {pyproject_path}"

    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    build_system = data["build-system"]
    assert build_system["requires"] == ["hatchling==1.33.0"]
    assert build_system["build-backend"] == "hatchling.build"

    project = data["project"]
    assert project["name"] == "memfw-adapter-notebook-catalog"
    assert project["dependencies"] == ["memfw-ports==0.5.0"]
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE", "NOTICE"]

    scripts = project["scripts"]
    assert "memfw-notebook-sync" in scripts
    sync_target = scripts["memfw-notebook-sync"]
    assert isinstance(sync_target, str)
    assert sync_target.startswith("memfw_adapter_notebook_catalog.")
    assert ":" in sync_target

    entry_points = project["entry-points"]["memfw.adapters"]
    assert entry_points == {"notebooks": "memfw_adapter_notebook_catalog:SPEC"}


def test_license_and_notice_symlinks_resolve_to_repo_root() -> None:
    for filename in ("LICENSE", "NOTICE"):
        link = ADAPTER / filename
        root_target = ROOT / filename
        assert link.is_symlink(), f"{link} must be a symlink to repo root {filename}"
        assert link.resolve() == root_target.resolve()
        assert link.is_file()


def test_readme_documents_config_sync_launchd_and_readonly_relay() -> None:
    readme = ADAPTER / "README.md"
    assert readme.is_file(), f"missing {readme}"
    text = readme.read_text(encoding="utf-8")

    assert "runtime.recall.adapters" in text
    assert "memfw-notebook-sync" in text
    assert "21600" in text
    assert "只读" in text


def test_readme_documents_degraded_codes_upgrade_note_and_readonly_allowlist() -> None:
    readme = ADAPTER / "README.md"
    assert readme.is_file(), f"missing {readme}"
    text = readme.read_text(encoding="utf-8")

    # Degraded code table (D9)
    assert "adapter_<index>" in text
    assert "adapter_0" in text
    assert "index_stale" in text
    assert "source_timeout:notebooks" in text
    assert "source_error:notebooks" in text
    assert "source_unavailable:notebooks" in text

    # Upgrade note for Core Change (b) (D9)
    assert "升级说明" in text
    assert "Core Change" in text or "核心改动 (b)" in text
    assert "degraded" in text
    assert "memory" in text

    # Strict read-only allowlist & timeout_s config
    assert "list_notebooks" in text
    assert "list_sources" in text
    assert "timeout_s" in text


def test_changelog_documents_core_change_b_upgrade_note() -> None:
    changelog = ROOT / "CHANGELOG.md"
    assert changelog.is_file(), f"missing {changelog}"
    text = changelog.read_text(encoding="utf-8")

    unreleased_marker = "## [0.8.2]"
    assert unreleased_marker in text
    start = text.index(unreleased_marker)
    next_heading = text.find("\n## [", start + len(unreleased_marker))
    unreleased_section = text[start:] if next_heading == -1 else text[start:next_heading]

    assert "add-notebook-catalog-source" in unreleased_section
    assert "runtime.recall.adapters" in unreleased_section
    assert "degraded" in unreleased_section
    assert "memory" in unreleased_section
    assert "adapter_<index>" in unreleased_section


def test_standalone_wheel_build_does_not_use_root_workspace(tmp_path: Path) -> None:
    """M1: build the package by path. Do not require ``--package`` to fail.

    The object under test is uv's own workspace handling: the adapter declares
    ``memfw-ports = { workspace = true }`` and is not a workspace member, and
    the documented command is ``uv build`` from the repo root. ``pip wheel`` or
    ``python -m build`` ignore ``[tool.uv.sources]``, so they cannot stand in.
    The CI ``checks`` job installs no uv; there the test skips, and
    ``MEMFW_REQUIRE_UV=1`` turns the skip into a failure.
    """

    uv = shutil.which("uv")
    if uv is None:
        if os.environ.get("MEMFW_REQUIRE_UV") == "1":
            pytest.fail("MEMFW_REQUIRE_UV=1 but uv is not on PATH")
        pytest.skip("uv is not on PATH; this checks uv's workspace semantics (MEMFW_REQUIRE_UV=1)")
    out = tmp_path / "wheel"
    built = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(out), str(ADAPTER)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    assert list(out.glob("*.whl"))


def test_adapter_src_ast_import_isolation() -> None:
    py_files = sorted(ADAPTER_SRC.rglob("*.py"))
    assert py_files, f"expected .py files under {ADAPTER_SRC}"

    stdlib = frozenset(sys.stdlib_module_names) | frozenset({"__future__"})
    violations: list[tuple[str, int, str]] = []

    for path in py_files:
        rel = path.relative_to(ROOT).as_posix()
        rel_to_src = path.relative_to(ADAPTER_SRC)
        # Depth of containing package segments below ADAPTER_SRC.
        pkg_depth = len(rel_to_src.parts) - 1
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if not _is_allowed_adapter_import(alias.name, stdlib):
                        violations.append((rel, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    if node.level > pkg_depth:
                        rel_target = "." * node.level + (node.module or "")
                        violations.append((rel, node.lineno, rel_target))
                    continue
                mod = node.module or ""
                if not _is_allowed_adapter_import(mod, stdlib):
                    violations.append((rel, node.lineno, mod))

    assert violations == [], f"disallowed imports in adapter src: {violations}"


def test_core_src_never_mentions_notebook_catalog_adapter() -> None:
    py_files = sorted(CORE_SRC.rglob("*.py"))
    assert py_files, f"expected .py files under {CORE_SRC}"

    # The source id ``notebooks`` is ``SPEC.source_name``. Core must still not
    # name this adapter package.
    forbidden_tokens = (
        "memfw_adapter_notebook_catalog",
        "memfw-adapter-notebook-catalog",
    )
    hits: list[tuple[str, str]] = []
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT).as_posix()
        for token in forbidden_tokens:
            if token in text:
                hits.append((rel, token))

    assert hits == [], f"core src must not reference notebook catalog adapter: {hits}"


def test_adapter_defines_no_admit_everywhere_banned_functions() -> None:
    py_files = sorted(ADAPTER.rglob("*.py"))
    assert py_files, f"expected .py files under {ADAPTER}"

    violations: list[tuple[str, int, str]] = []
    for path in py_files:
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name in BANNED_ADMIT_JUDGMENT_NAMES:
                    violations.append((rel, node.lineno, node.name))

    assert violations == [], f"banned admit-everywhere function definitions found: {violations}"
