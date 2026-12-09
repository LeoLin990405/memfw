"""int082b M-B: the agent-native skip guard of the hooks suite finds the
interpreter of the ``memfw`` under test, never the runner's own one."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).resolve().parent / "acceptance" / "add-native-hooks"


@pytest.fixture
def anh(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(SUITE))
    module = importlib.import_module("anh_support")
    monkeypatch.setattr(module, "_AGENT_NATIVE_MISSING", None)
    return module


def _fake_venv(root: Path, *, wheel: bool) -> Path:
    """A ``bin/python`` that reports the wheel as present (exit 0) or not (exit 3)."""
    bin_dir = root / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(f"#!/bin/sh\nexit {0 if wheel else 3}\n", encoding="utf-8")
    python.chmod(0o755)
    memfw = bin_dir / "memfw"
    memfw.write_text(f"#!{python}\n", encoding="utf-8")
    memfw.chmod(0o755)
    return memfw


@pytest.mark.parametrize("wheel", [True, False])
def test_symlinked_memfw_uses_the_target_venv_interpreter(anh, tmp_path, monkeypatch, wheel):
    memfw = _fake_venv(tmp_path, wheel=wheel)
    link_dir = tmp_path / "elsewhere"
    link_dir.mkdir()
    link = link_dir / "memfw"
    link.symlink_to(memfw)
    monkeypatch.setattr(anh, "MEMFW_BIN", link)
    assert anh._memfw_interpreter(link) == memfw.with_name("python")
    assert anh.agent_native_adapter_missing() is (not wheel)


def test_shebang_names_the_interpreter_when_no_sibling(anh, tmp_path):
    memfw = _fake_venv(tmp_path, wheel=True)
    copy = tmp_path / "bin-copy" / "memfw"
    copy.parent.mkdir()
    copy.write_bytes(memfw.read_bytes())
    assert anh._memfw_interpreter(copy) == memfw.with_name("python")


def test_missing_memfw_bin_is_a_configuration_error(anh, tmp_path, monkeypatch):
    monkeypatch.setattr(anh, "MEMFW_BIN", tmp_path / "no-such" / "memfw")
    with pytest.raises(RuntimeError, match="MEMFW_BIN"):
        anh.agent_native_adapter_missing()


def test_unlocatable_interpreter_is_an_error_not_the_runner(anh, tmp_path):
    memfw = tmp_path / "memfw"
    memfw.write_text("#!/no/such/python3\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="interpreter"):
        anh._memfw_interpreter(memfw)
    assert Path(sys.executable) != memfw
