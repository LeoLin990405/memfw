"""Architecture guard: only the catalog contract defines admission judgments."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("src/memfw", "packages/*/src", "packages/adapters/*/src")
BASELINE_CANDIDATES = (
    ROOT / "contracts" / "admit-everywhere-v1-baseline.txt",
    ROOT / "tests" / "acceptance" / "catalog" / "admit-everywhere-v1-baseline.txt",
)
JUDGMENT_NAMES = frozenset(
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
DEF_RE = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(", re.MULTILINE
)


def _tracked_files(root: Path) -> set[str] | None:
    """Return repo-relative tracked POSIX paths when git is available, else None."""
    if not (root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return {name for name in proc.stdout.decode("utf-8", "replace").split("\0") if name}


def _scan_files(root: Path) -> list[Path]:
    """Collect Python files under SCAN_ROOTS, excluding memfw_catalog_contract."""
    files: dict[str, Path] = {}
    for pattern in SCAN_ROOTS:
        for scan_root in sorted(root.glob(pattern)):
            if not scan_root.is_dir():
                continue
            for path in sorted(scan_root.rglob("*.py")):
                rel = path.relative_to(root)
                if "memfw_catalog_contract" in rel.parts:
                    continue
                files.setdefault(rel.as_posix(), path)
    tracked = _tracked_files(root)
    if tracked is not None:
        files = {rel: path for rel, path in files.items() if rel in tracked}
    return [files[rel] for rel in sorted(files)]


def _extract_qualified_hits(path: Path, rel: str) -> set[str]:
    """Extract ``<rel>::<qualname>`` definitions using AST, falling back to DEF_RE."""
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {
            f"{rel}::{match.group(1)}"
            for match in DEF_RE.finditer(text)
            if match.group(1) in JUDGMENT_NAMES
        }

    hits: set[str] = set()

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                qual = f"{prefix}{child.name}"
                if child.name in JUDGMENT_NAMES:
                    hits.add(f"{rel}::{qual}")
                walk(child, f"{qual}.<locals>.")
            elif isinstance(child, ast.ClassDef):
                walk(child, f"{prefix}{child.name}.")
            else:
                walk(child, prefix)

    walk(tree, "")
    return hits


def _qualified_judgment_definitions(root: Path) -> list[str]:
    hits: set[str] = set()
    for path in _scan_files(root):
        rel = path.relative_to(root).as_posix()
        hits.update(_extract_qualified_hits(path, rel))
    return sorted(hits)


def _load_baseline() -> tuple[Path, set[str]]:
    for candidate in BASELINE_CANDIDATES:
        if candidate.is_file():
            lines = candidate.read_text(encoding="utf-8").splitlines()
            return candidate, {line.strip() for line in lines if line.strip()}
    checked = "\n".join(f"  {path.relative_to(ROOT).as_posix()}" for path in BASELINE_CANDIDATES)
    raise AssertionError("missing admit-everywhere-v1 baseline file; checked:\n" + checked)


def test_no_independent_privacy_or_lifecycle_judgment_definitions() -> None:
    baseline_path, baseline = _load_baseline()
    baseline_rel = baseline_path.relative_to(ROOT).as_posix()
    hits = _qualified_judgment_definitions(ROOT)
    unexpected = sorted(set(hits) - baseline)
    assert not unexpected, (
        f"independent admission judgments outside baseline ({baseline_rel}):\n"
        + "\n".join(unexpected)
    )
