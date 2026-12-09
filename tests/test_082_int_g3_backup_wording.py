"""int082b 2b, audit g3-r6 M-1 / M-2: wording for registries of another vault
key kept aside as ``<key>.json.corrupt-*``.

M-1: such a backup that cannot be read was reported with the generic "make it
readable" remedy; it was set aside because it could not be read, so the way
out is in the vault that owns it. M-2: a store listed by such a backup was
reported with ``detail: "vault key <key>"`` only, while the cleanup steps
point at ``derived/<key>.json``, which may not exist; ``detail`` now names
the backup. Behaviour (fail closed, never changed) is the same.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from memfw.curation import residue as residue_module
from memfw.storage import cascade
from tests.test_delete_cascade_r5 import _vault
from tests.test_delete_cascade_r6 import (
    BACKUP_KEY,
    _backup_name,
    _delete_and_residue,
    _other_key,
    _register_outside,
    home,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions enforced for a non-root user",
)


def test_unreadable_backup_under_another_key_gets_the_backup_remedy(
    tmp_path: Path, home: Path  # noqa: F811
) -> None:
    vault = _vault(tmp_path)
    directory = cascade.registry_path(vault.root).parent
    directory.mkdir(parents=True, exist_ok=True)
    backup = directory / _backup_name()
    backup.write_text("{not json")

    _deleted, residue = _delete_and_residue(home, vault.root)
    assert residue.returncode == 1
    other = _other_key(json.loads(residue.stdout))
    assert {c["store"] for c in other} == {"related", "catalog"}, other
    for check in other:
        assert (check["error"], check["reason"]) == ("unverified", "parse_error"), check
        assert check["detail"] == f"vault key {BACKUP_KEY}, registry backup {backup.name}"
        assert check["remedy"] == residue_module.OTHER_KEY_REGISTRY_BACKUP_REMEDY
        assert "make it readable" not in check["remedy"]
        assert "remove the backup" in check["remedy"]
    assert backup.read_text() == "{not json"


def test_unreadable_store_listed_by_a_backup_names_the_backup(
    tmp_path: Path, home: Path  # noqa: F811
) -> None:
    vault = _vault(tmp_path)
    related, catalog = _register_outside(tmp_path, home, vault.root, "kept")
    registry = cascade.registry_path(vault.root)
    backup = registry.with_name(_backup_name())
    registry.rename(backup)
    catalog.unlink()
    related.chmod(0)
    try:
        _deleted, residue = _delete_and_residue(home, vault.root)
    finally:
        related.chmod(0o600)
    assert residue.returncode == 1
    (check,) = _other_key(json.loads(residue.stdout))
    assert (check["store"], check["error"], check["reason"]) == (
        "related", "unverified", "permission_denied",
    ), check
    assert check["detail"] == f"vault key {BACKUP_KEY}, listed in registry backup {backup.name}"
    # A readable store whose backup listed it keeps the generic remedy.
    assert check["remedy"] == residue_module.OTHER_KEY_UNVERIFIED_REMEDY
    assert str(tmp_path) not in residue.stdout + residue.stderr
