"""int082b M-B: the agent-native skip guard of the hooks suite finds the
interpreter of the ``memfw`` under test, never the runner's own one.

2b M7: asserted through behaviour only. Each case loads a fresh copy of the
suite's ``anh_support`` with ``MEMFW_BIN`` set the way the shared runner sets
it, calls the public ``agent_native_adapter_missing()`` and checks which fake
interpreter actually ran (each one leaves a marker file) and what the guard
answered. No helper or cache of the module is named.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

SUITE = Path(__file__).resolve().parent / "acceptance" / "add-native-hooks"


@pytest.fixture
def load_guard(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], ModuleType]:
    monkeypatch.syspath_prepend(str(SUITE))

    def load(memfw_bin: Path) -> ModuleType:
        monkeypatch.setenv("MEMFW_BIN", str(memfw_bin))
        spec = importlib.util.spec_from_file_location(
            f"anh_support_guard_{abs(hash(str(memfw_bin)))}", SUITE / "anh_support.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)  # dataclasses look it up
        spec.loader.exec_module(module)
        return module

    return load


def _fake_python(directory: Path, *, wheel: bool) -> tuple[Path, Path]:
    """A ``python`` that records being run and reports the wheel (exit 0) or not (exit 3)."""
    directory.mkdir(parents=True, exist_ok=True)
    python = directory / "python"
    marker = directory / "ran"
    python.write_text(f"#!/bin/sh\n: > '{marker}'\nexit {0 if wheel else 3}\n", encoding="utf-8")
    python.chmod(0o755)
    return python, marker


def _memfw(directory: Path, shebang: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    memfw = directory / "memfw"
    memfw.write_text(f"#!{shebang}\n", encoding="utf-8")
    memfw.chmod(0o755)
    return memfw


@pytest.mark.parametrize("wheel", [True, False])
def test_symlinked_memfw_asks_the_target_venv_interpreter(load_guard, tmp_path, wheel):
    python, marker = _fake_python(tmp_path / "venv" / "bin", wheel=wheel)
    memfw = _memfw(tmp_path / "venv" / "bin", str(python))
    link = tmp_path / "elsewhere" / "memfw"
    link.parent.mkdir()
    link.symlink_to(memfw)

    guard = load_guard(link)
    assert guard.agent_native_adapter_missing() is (not wheel)
    assert marker.exists()


@pytest.mark.parametrize("wheel", [True, False])
def test_memfw_without_a_sibling_python_asks_its_shebang(load_guard, tmp_path, wheel):
    python, marker = _fake_python(tmp_path / "venv" / "bin", wheel=wheel)
    copy = _memfw(tmp_path / "bin-copy", str(python))

    guard = load_guard(copy)
    assert guard.agent_native_adapter_missing() is (not wheel)
    assert marker.exists()


def test_missing_memfw_bin_is_a_configuration_error(load_guard, tmp_path):
    guard = load_guard(tmp_path / "no-such" / "memfw")
    with pytest.raises(RuntimeError, match="MEMFW_BIN"):
        guard.agent_native_adapter_missing()


def test_unlocatable_interpreter_is_an_error_not_the_runner(load_guard, tmp_path):
    memfw = _memfw(tmp_path / "bin", "/no/such/python3")
    guard = load_guard(memfw)
    with pytest.raises(RuntimeError, match="interpreter"):
        guard.agent_native_adapter_missing()
