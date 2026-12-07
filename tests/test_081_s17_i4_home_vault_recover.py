"""0.8.1 step 17 I4: recover when the vault root is a dedicated HOME.

No attachment projection can legally live in that layout, so there is no
cleanup target. Dry-run and apply both match the step-13 JSON. An external
``MEMFW_CACHE_DIR`` is the control. A cache directory inside the vault is
still rejected and is not walked.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.ops_config import PathInsideVaultError
from memfw.core.repository import Repository

_RUNNER = CliRunner()
_DRY = {"pending": False, "writes": False}
_APPLY = {"reconciled_memory_ids": []}


def _invoke(root: Path, *args: str) -> object:
    return _RUNNER.invoke(app, [*args, "--root", str(root)])


def test_recover_treats_home_vault_as_having_no_projection_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEMFW_CACHE_DIR", raising=False)
    Repository(home).init()
    assert not (home / "attachments").exists()
    assert not (home / ".pending.json").exists()

    dry = _invoke(home, "recover", "--dry-run")
    assert dry.exit_code == 0, dry.stdout
    assert json.loads(dry.stdout) == _DRY
    applied = _invoke(home, "recover")
    assert applied.exit_code == 0, (applied.stdout, applied.exception)
    assert json.loads(applied.stdout) == _APPLY
    assert not (home / ".local" / "share" / "memfw").exists()

    external = tmp_path / "external-cache"
    external.mkdir()
    monkeypatch.setenv("MEMFW_CACHE_DIR", str(external))
    dry_external = _invoke(home, "recover", "--dry-run")
    assert dry_external.exit_code == 0, dry_external.stdout
    assert json.loads(dry_external.stdout) == _DRY
    applied_external = _invoke(home, "recover")
    assert applied_external.exit_code == 0, (applied_external.stdout, applied_external.exception)
    assert json.loads(applied_external.stdout) == _APPLY

    inside = home / "inside-cache"
    inside.mkdir()
    monkeypatch.setenv("MEMFW_CACHE_DIR", str(inside))
    rejected = _invoke(home, "recover")
    assert rejected.exit_code != 0
    assert isinstance(rejected.exception, PathInsideVaultError)
    assert not any(path.name == "proxy_index" for path in inside.rglob("*"))
