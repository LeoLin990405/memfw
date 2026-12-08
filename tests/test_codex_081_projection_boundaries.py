"""Filesystem boundary regressions for rebuildable vault projections."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memfw.conversations.policy import SharePolicy
from memfw.core.local_data import DATA_ROOT
from memfw.core.ops_config import PathInsideVaultError
from memfw.core.repository import Repository
from memfw.corroboration import CorroborationError
from memfw.corroboration import rebuild as rebuild_corroboration
from memfw.edges import EdgeError, SqliteProjectionStore
from memfw.index.proxies import ProxyIndex
from memfw.meta.staging import StagingError
from memfw.meta.wiring import append_shadow_event
from memfw.ports.usage import UsageSignal
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, UsageStoreError


def test_usage_kind_does_not_write_or_chmod_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path.resolve() / "cache"
    cache.mkdir()
    root = cache / "Usage"
    repository = Repository(root)
    repository.init()
    if not (cache / "usage").exists():
        pytest.skip("filesystem is case-sensitive")
    assert (cache / "usage").samefile(root)
    repository.add("Cache probe", "Synthetic usage", memory_id="cache-probe", privacy="public")
    config = repository.read_config()
    config["runtime"] = {"usage": {"enabled": True}}
    repository.configure(config)
    monkeypatch.setenv("MEMFW_CACHE_DIR", str(cache))
    monkeypatch.setenv("MEMFW_USAGE_ENABLED", "1")
    root.chmod(0o755)
    original_files = set(root.rglob("*"))

    assert build_runtime(root).memory_used(["cache-probe"], "synthetic-session", app="codex") == {
        "ok": True
    }
    assert set(root.rglob("*")) == original_files
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


@pytest.mark.parametrize("kind", ["usage", "edges", "corroboration", "proxy", "write-gate"])
def test_writers_refuse_to_create_parents_below_a_vault_alias(tmp_path: Path, kind: str) -> None:
    root = tmp_path.resolve() / "CaseVault"
    repository = Repository(root)
    repository.init()
    alias = root.with_name("casevault")
    if not alias.exists():
        pytest.skip("filesystem is case-sensitive")
    assert alias.samefile(root)
    root.chmod(0o755)
    target = alias / "missing" / "nested" / "projection"
    if kind == "usage":
        signal = UsageSignal(
            memory_ids=("synthetic",), session_ref="synthetic", app="codex", at=datetime.now(UTC)
        )
        with pytest.raises(UsageStoreError, match="inside the vault"):
            SqliteUsageSink(target, vault_root=root).record(signal)
    elif kind == "edges":
        with pytest.raises(EdgeError, match="inside the vault"):
            SqliteProjectionStore(target, forbid=root).rebuild([])
    elif kind == "corroboration":
        with pytest.raises(CorroborationError, match="inside the vault"):
            rebuild_corroboration(repository, SharePolicy(), path=target)
    elif kind == "proxy":
        with pytest.raises(PathInsideVaultError):
            ProxyIndex(target).rebuild(repository, today=datetime.now(UTC).date())
    else:
        with pytest.raises(StagingError, match="inside the vault"):
            append_shadow_event(target, {}, vault=root)
    assert not (root / "missing").exists()
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


@pytest.mark.parametrize(
    "layout", ["physical", "home-alias", "external-link", "vault-link", "explicit-link"]
)
def test_graph_rebuild_default_cache_layouts(tmp_path: Path, layout: str) -> None:
    base = tmp_path.resolve()
    root = base / "vault"
    Repository(root).init()
    home = base / "home"
    home.mkdir()
    physical_home = home
    default_cache = home / DATA_ROOT
    expected_cache = default_cache
    env = {"PATH": os.defpath}
    if layout == "home-alias":
        system_tmp = Path("/tmp")
        if system_tmp.is_symlink() and home.is_relative_to(system_tmp.resolve()):
            home = system_tmp / home.relative_to(system_tmp.resolve())
        else:
            home = base / "home-alias"
            home.symlink_to(physical_home, target_is_directory=True)
        assert home.samefile(physical_home)
    elif layout in {"external-link", "vault-link", "explicit-link"}:
        expected_cache = root if layout == "vault-link" else base / "external-cache"
        expected_cache.mkdir(exist_ok=True)
        default_cache.parent.mkdir(parents=True)
        default_cache.symlink_to(expected_cache, target_is_directory=True)
        if layout == "explicit-link":
            env["MEMFW_CACHE_DIR"] = str(default_cache)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(physical_home / ".config")
    env["XDG_DATA_HOME"] = str(physical_home / ".local" / "share")
    env["XDG_CACHE_HOME"] = str(physical_home / ".cache")
    env["XDG_STATE_HOME"] = str(physical_home / ".local" / "state")

    completed = subprocess.run(
        [str(Path(sys.executable).with_name("memfw")), "graph", "rebuild", "-r", str(root)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if layout in {"vault-link", "explicit-link"}:
        expected_error = (
            "inside the vault" if layout == "vault-link" else "must not traverse a symlink"
        )
        assert completed.returncode == 2, completed
        assert expected_error in completed.stderr
        assert not (expected_cache / "edges").exists()
    else:
        assert completed.returncode == 0, completed
        projection = Path(json.loads(completed.stdout)["path"])
        assert projection.is_file()
        assert projection.parent.samefile(expected_cache / "edges")
