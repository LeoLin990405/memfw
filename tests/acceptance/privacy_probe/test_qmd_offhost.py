"""Off-host QMD projection probe (``memfw projection export``).

The QMD projection is the remote recall backend: its bodies leave the machine.
catalog-v1 §6.3 and admit-everywhere-v1 §5 require that with
``MEMFW_CATALOG_ADMIT_QMD=1`` the export is contract admission with
``off_host=True``: only public/shared may be written, local-private and unknown
are rejected regardless of skip_privacy.
"""

from __future__ import annotations

from _cases import BODY_TOKEN, LOCAL_OR_UNKNOWN_TENANT_EMPTY
from privacy_probe_support import meta_qmd as meta_qmd
from privacy_probe_support import qmd_export
from privacy_probe_support import vault as vault


def test_qmd_offhost_keeps_public_and_shared(vault, meta_qmd, tmp_path):
    """Requirement: catalog-v1 §6.3; off-host admits public and shared.

    Scenario: the opt-in QMD export contains the public record and the shared
    field (``m-shared``) and the ``fleet`` spelling (``m-fleet`` -> shared).
    """
    exported = qmd_export(vault, tmp_path / "qmd-control", meta_qmd, tmp_path)
    assert {"m-public", "m-shared", "m-fleet"} <= set(exported)
    assert BODY_TOKEN in exported["m-public"]


def test_qmd_offhost_rejects_local_private_and_unknown_field(vault, meta_qmd, tmp_path):
    """Requirement: catalog-v1 §6.3 off-host rejects local-private and unknown.

    Scenario: a lifecycle source with no privacy opinion, a policy that
    explicitly sets ``skip_privacy: []`` and the QMD admission switch on.  No
    projected body may belong to a record whose vault privacy field makes it
    local-private or unknown.  The switch must not let callers widen this.
    """
    exported = qmd_export(vault, tmp_path / "qmd-offhost", meta_qmd, tmp_path)
    leaked = sorted(set(exported) & LOCAL_OR_UNKNOWN_TENANT_EMPTY)
    assert leaked == [], f"off-host QMD export contains local/unknown ids: {leaked}"
