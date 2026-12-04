"""The direct search console entry builds only the requested Typer command."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import typer.main

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex


@pytest.mark.parametrize(
    ("argv", "explicit", "completion", "lazy"),
    [
        (["search", "--help"], False, False, True),
        (["search", "--help"], True, False, False),
        (["--id-seed", "test", "search", "--help"], False, False, False),
        (["search"], False, True, False),
        (["index", "--help"], False, False, False),
        (["--help"], False, False, False),
    ],
    ids=["direct-search", "explicit-args", "root-option", "completion", "other", "root-help"],
)
def test_cli_search_command_builds(
    argv: list[str], explicit: bool, completion: bool, lazy: bool, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registered = tuple(app.registered_commands)
    groups = tuple(app.registered_groups)
    built = []
    original = typer.main.get_command_from_info

    def trace(**kwargs: Any) -> Any:
        name = kwargs["command_info"].name
        built.append(name)
        return original(**kwargs)

    monkeypatch.setattr(typer.main, "get_command_from_info", trace)
    monkeypatch.setattr(sys, "argv", ["memfw", *argv])
    monkeypatch.setattr(sys.modules["__main__"], "__package__", None)
    monkeypatch.delenv("_MEMFW_COMPLETE", raising=False)
    if completion:
        monkeypatch.setenv("_MEMFW_COMPLETE", "complete_bash")
        monkeypatch.setenv("COMP_WORDS", "memfw inde")
        monkeypatch.setenv("COMP_CWORD", "1")
    with pytest.raises(SystemExit) as exit_info:
        if explicit:
            app(args=argv)
        else:
            app()
    assert exit_info.value.code == 0
    if completion:
        assert capsys.readouterr().out.splitlines() == ["index"]
    if lazy:
        assert built == ["search"]
    else:
        assert "search" in built
        assert len(built) > len(registered)
    assert tuple(app.registered_commands) == registered
    assert tuple(app.registered_groups) == groups


@pytest.mark.parametrize(
    "args",
    [
        ["search", "calibration", "--json", "-n", "1", "--source", "manual"],
        ["search", "calibration", "-n", "1"],
        ["search", "--help"],
        ["search", "calibration", "--unknown-option"],
        ["--now", "2026-01-02T03:04:05Z", "search", "calibration", "--json"],
        ["--version"],
    ],
    ids=["json", "text", "search-help", "usage-error", "root-option", "version"],
)
def test_installed_search_console_matches_full_app(tmp_path: Path, args: list[str]) -> None:
    home = tmp_path / "home"
    home.mkdir()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    vault = Repository(tmp_path / "vault")
    vault.init()
    vault.add(
        "Synthetic memory", "calibration procedure", memory_id="calibration", privacy="public",
    )
    MemoryIndex(vault.index_path).rebuild(vault)
    env = {
        "HOME": str(home), "PATH": os.defpath, "TMPDIR": str(scratch),
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "LC_ALL": "en_US.UTF-8", "TERM": "dumb", "COLUMNS": "80",
    }
    console = Path(sys.executable).with_name("memfw")
    full = subprocess.run(
        [sys.executable, "-c", "import sys; from memfw.cli import app; "
         "app(args=sys.argv[1:], prog_name='memfw')", *args],
        cwd=vault.root, env=env, capture_output=True, timeout=10, check=False,
    )
    direct = subprocess.run(
        [str(console), *args], cwd=vault.root, env=env, capture_output=True,
        timeout=10, check=False,
    )
    assert full.returncode == (2 if "--unknown-option" in args else 0)
    assert (direct.returncode, direct.stdout, direct.stderr) == (
        full.returncode, full.stdout, full.stderr,
    )
