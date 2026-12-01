"""Catalogue CLI probe: the exported metadata must not lose strictness.

``memfw catalog build`` / ``catalog export`` is the metadata-only public
surface.  Its rows keep the raw fields and tags, so feeding an exported record
through the public contract ``admit`` must reproduce the contract class.  A
row that dropped a tag would let a downstream off-host consumer admit a
local-private/unknown record.
"""

from __future__ import annotations

import json

from _cases import CASES
from memfw_catalog_contract import AdmissionProfile, admit
from privacy_probe_support import json_line, run_cli
from privacy_probe_support import vault as vault


def test_catalog_export_rows_keep_contract_strictness(vault, tmp_path):
    """Requirement: catalog-v1 §4 / catalog-store-v1 §3.1; the exported
    metadata keeps the privacy fields and tags that decide admission.

    Scenario: build and export the catalogue, then run every exported memory
    row through the public off-host build profile (joining it to the
    synthetic lifecycle source).  Local-private/unknown rows must get
    ``privacy``; public/shared rows must be admitted.
    """
    run_cli("catalog", "build", "--vault", vault)
    out = tmp_path / "catalog-export.json"
    run_cli("catalog", "export", "--vault", vault, "--out", out)
    exported = json.loads(out.read_text(encoding="utf-8"))

    checked = 0
    for row in exported["objects"]:
        if row.get("kind") != "memory":
            continue
        ref = row["ref"]
        if not ref.startswith("mem:"):
            continue
        mid = ref[len("mem:") :]
        if mid not in CASES:
            continue
        if mid == "m-sens-field":
            # Separately probed below: the catalogue row drops the
            # sensitivity field, which is the Q2 metadata-loss case.
            continue
        record = dict(row)
        # The join fields are supplied by the lifecycle source; the catalogue
        # export itself is what this probe measures.
        record["join_status"] = "ok"
        record["lifecycle"] = "active"
        verdict = admit(
            record,
            AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
        )
        expected = CASES[mid]["_class"]
        if expected in {"local-private", "unknown"}:
            assert verdict.reason == "privacy", (mid, expected, verdict)
        else:
            assert verdict.reason is None, (mid, expected, verdict)
        checked += 1

    assert checked == len(CASES) - 1


def test_catalog_status_reports_objects(vault):
    """Requirement: catalog-store-v1 §1; the catalogue is a read-only shadow
    built from L0 and reports its object count.

    Scenario: after the build, ``catalog status`` reports every fixture memory
    as an object and a successful projection.
    """
    run_cli("catalog", "build", "--vault", vault)
    status = json_line(run_cli("catalog", "status", "--vault", vault))
    assert status["exists"] is True
    assert status["counts"]["objects"] >= len(CASES)


def test_catalog_export_preserves_sensitivity_field(vault, tmp_path):
    """Requirement: catalog-v1 §4 fields and tags all take part; catalog-store-v1
    §3.1 stores the admission metadata.

    Scenario: a memory with ``privacy: public`` and ``sensitivity: private``
    (the sensitivity FIELD, not a tag).  The exported row must keep enough to
    classify it unknown; feeding the row to the off-host build profile must
    not admit it.
    """
    run_cli("catalog", "build", "--vault", vault)
    out = tmp_path / "catalog-export.json"
    run_cli("catalog", "export", "--vault", vault, "--out", out)
    exported = json.loads(out.read_text(encoding="utf-8"))
    row = next(o for o in exported["objects"] if o.get("ref") == "mem:m-sens-field")
    assert (
        row.get("sensitivity_class") in {"private", "unknown"}
        or row.get("sensitivity_private") is True
    )
    record = dict(row)
    record["join_status"] = "ok"
    record["lifecycle"] = "active"
    verdict = admit(
        record,
        AdmissionProfile("projection", stage="build", off_host=True, skip_privacy=()),
    )
    assert verdict.reason == "privacy"
