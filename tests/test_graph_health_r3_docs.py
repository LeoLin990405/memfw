"""Doc checks for the graph-health r3 leftovers. No behavior change."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_design_records_mtime_limit_and_related_without_vault_identity() -> None:
    design = ROOT / "openspec/changes/add-graph-health-report/design.md"
    section = design.read_text(encoding="utf-8").split("## 偏离", 1)[1]
    assert "mtime 检查是近似" in section
    assert "没有 vault 身份" in section
    assert "换库时不要沿用旧的 related 文件" in section
    assert "另立一项" in section


def test_ontology_exit_code_2_names_path_resolution_failure() -> None:
    text = (ROOT / "docs/ontology.md").read_text(encoding="utf-8")
    bullet = next(line for line in text.splitlines() if line.strip().startswith("- `2`:"))
    assert "path resolution failure" in bullet
    assert "--top" in bullet
