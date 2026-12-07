"""Audit Minor 10: versionless OKF bundles keep stale_after in unknown_fields.

A bundle with no okf_version used to drop stale_after. v0.8.0 kept that key
in unknown_fields. A bundle that declares okf_version still stores it as
ordinary okf_import provenance.
"""

from __future__ import annotations

import json
from pathlib import Path

from memfw.capture.review import read_candidate
from memfw.okf.importer import import_okf
from tests.test_okf_import import _bundle, _concept, _vault


def test_versionless_bundle_keeps_stale_after_in_unknown_fields(tmp_path: Path) -> None:
    """A bundle with no okf_version keeps stale_after bytes on the candidate."""

    bundle = tmp_path / "legacy"
    bundle.mkdir()
    (bundle / "concept.md").write_text(
        "---\n"
        "type: Memory\n"
        "title: old concept\n"
        'stale_after: "2020-01-01"\n'
        "memfw:\n"
        "  id: legacy-stale\n"
        "  privacy: public\n"
        "---\n"
        "\n"
        "old concept body\n",
        encoding="utf-8",
    )
    (bundle / "manifest.json").write_text(
        json.dumps({"concept_count": 1, "generator": "synthetic"}),
        encoding="utf-8",
    )
    result = import_okf(bundle, _vault(tmp_path / "vault").root, dry_run=False)
    item = next(row for row in result.items if row.concept == "concept.md")
    assert item.status == "staged"
    assert item.unknown_fields == ["stale_after"]
    extra = read_candidate(str(item.candidate)).frontmatter["okf_import"]
    assert extra["unknown_fields"]["stale_after"] == "2020-01-01"
    assert "stale_after" not in extra

    versioned = _bundle(tmp_path / "versioned")
    _concept(
        versioned,
        "checked.md",
        'type: Note\ntitle: Checked\nstale_after: "2020-01-01"',
        "A versioned concept keeps stale_after as a standard field.",
    )
    checked_result = import_okf(
        versioned, _vault(tmp_path / "versioned-vault").root, dry_run=False,
    )
    checked = next(row for row in checked_result.items if row.concept == "checked.md")
    assert checked.status == "staged"
    assert "stale_after" not in checked.unknown_fields
    checked_extra = read_candidate(str(checked.candidate)).frontmatter["okf_import"]
    assert checked_extra["stale_after"] == "2020-01-01"
