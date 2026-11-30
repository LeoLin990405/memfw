"""CLI export-path probes: Obsidian board and OKF bundle.

Both write a derived projection outside the vault and both take ``--clearance``.
Their privacy decision must not be wider than catalog-v1 §4.
"""

from __future__ import annotations

from _cases import LOCAL_OR_UNKNOWN_TENANT_EMPTY, NOT_PUBLIC_TENANT_EMPTY
from privacy_probe_support import obsidian_ids, okf_ids
from privacy_probe_support import vault as vault


def test_obsidian_public_clearance_keeps_public(vault, tmp_path):
    """Requirement: catalog-v1 §4; a `{public}` clearance still projects public.

    Scenario: the Obsidian board contains the public and case-normalised
    public fields and none of the field-level local-private/unknown records.
    """
    ids = obsidian_ids(vault, tmp_path / "obsidian-public", "public")
    assert {"m-public", "m-upper", "m-padded"} <= ids
    assert "m-lp" not in ids
    assert "m-secret" not in ids


def test_obsidian_public_clearance_rejects_unknown_tag_classes(vault, tmp_path):
    """Requirement: catalog-v1 §4 literal tag classes; unknown never passes.

    Scenario: a `{public}` Obsidian projection must not contain any record
    whose canonical class is shared, local-private or unknown.
    """
    ids = obsidian_ids(vault, tmp_path / "obsidian-public", "public")
    leaked = sorted(ids & NOT_PUBLIC_TENANT_EMPTY)
    assert leaked == [], f"public clearance projected non-public ids: {leaked}"


def test_obsidian_public_shared_rejects_local_and_unknown(vault, tmp_path):
    """Requirement: catalog-v1 §4; local-private and unknown never pass.

    Scenario: a `{public, shared}` Obsidian projection must not contain any
    record whose canonical class is local-private or unknown.
    """
    ids = obsidian_ids(vault, tmp_path / "obsidian-all", "public,shared")
    leaked = sorted(ids & LOCAL_OR_UNKNOWN_TENANT_EMPTY)
    assert leaked == [], f"public,shared projected local/unknown ids: {leaked}"


def test_okf_public_clearance_keeps_public(vault, tmp_path):
    """Requirement: catalog-v1 §4; a `{public}` clearance still exports public.

    Scenario: the OKF bundle contains the public and case-normalised public
    fields and none of the field-level local-private/unknown records.
    """
    ids = okf_ids(vault, tmp_path / "okf-public", "public")
    assert {"m-public", "m-upper", "m-padded"} <= ids
    assert "m-lp" not in ids
    assert "m-secret" not in ids


def test_okf_public_clearance_rejects_unknown_tag_classes(vault, tmp_path):
    """Requirement: catalog-v1 §4 literal tag classes; unknown never passes.

    Scenario: a `{public}` OKF export must not contain any tenant-"" record
    whose canonical class is shared, local-private or unknown.
    """
    ids = okf_ids(vault, tmp_path / "okf-public", "public")
    leaked = sorted(ids & NOT_PUBLIC_TENANT_EMPTY)
    assert leaked == [], f"public clearance exported non-public ids: {leaked}"


def test_okf_public_shared_rejects_local_and_unknown(vault, tmp_path):
    """Requirement: catalog-v1 §4; local-private and unknown never pass.

    Scenario: a `{public, shared}` OKF export must not contain any tenant-""
    record whose canonical class is local-private or unknown.
    """
    ids = okf_ids(vault, tmp_path / "okf-all", "public,shared")
    leaked = sorted(ids & LOCAL_OR_UNKNOWN_TENANT_EMPTY)
    assert leaked == [], f"public,shared exported local/unknown ids: {leaked}"
