from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex


@pytest.mark.parametrize(
    ("query", "degraded"),
    [("迁", True), ("迁移", True), ("迁移 Calibrator", True), ("Calibrator", False)],
)
def test_real_cli_search_when_jieba_cannot_import(
    tmp_path: Path, query: str, degraded: bool,
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibrator", "迁移 Calibrator", memory_id="calibration", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home), "PATH": os.defpath, "TMPDIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    cli = """
import importlib.abc
import sys

class BlockJieba(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "jieba" or fullname.startswith("jieba."):
            raise ModuleNotFoundError("synthetic missing jieba", name=fullname)

sys.meta_path.insert(0, BlockJieba())
sys.argv[0] = "memfw"
from memfw.cli import app
app()
"""
    result = subprocess.run(
        [sys.executable, "-c", cli, "search", query, "--mode", "fts", "--json",
         "--root", str(repo.root)],
        env=env, capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["degraded"] is degraded
    assert any("jieba" in error for error in payload["errors"]) is degraded
    assert [item["id"] for item in payload["results"]] == ["calibration"]
