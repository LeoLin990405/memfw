"""Regressions for add-native-hooks r4 (N1 wall clock, N2 blank env, N3 controls).

Each assertion below fails on b785d500. N1's import that finishes inside its own
cap still pushes assembly past timeout + 1.0s. N2 creates a whitespace-named
directory in the working directory. N3 emits a text/hint line whose body is empty
once control characters are removed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memfw.context.writeback import WRITEBACK_SCHEMA
from memfw.core.repository import Repository
from memfw.hook_context import _render_closing

BIN = Path(sys.executable).with_name("memfw")
SRC = Path(__file__).resolve().parents[1] / "src"


def _suggestion(**fields: object) -> dict[str, object]:
    suggestion: dict[str, object] = {
        "kind": "fact",
        "tool": "memory_remember",
        "evidence": [],
    }
    suggestion.update(fields)
    return suggestion


def _closing(suggestions: list[dict[str, object]]) -> str:
    return _render_closing(
        {
            "writeback": {
                "schema": WRITEBACK_SCHEMA,
                "advisory": True,
                "generator": "free",
                "suggestions": suggestions,
            }
        },
        8192,
    )


def test_control_only_hint_and_text_emit_no_line() -> None:
    """N3: delete control characters before the emptiness check."""

    rendered = _closing(
        [
            _suggestion(hint="\x07\x08", text="\x07\x08"),
            _suggestion(hint=" \x07 ", text=" \x07 "),
            _suggestion(hint="\u200b", text="keep\x07"),
        ]
    )
    assert "hint:" not in rendered
    assert "  text: keep\n" in rendered
    assert "text: \n" not in rendered
    assert "text:  " not in rendered


def _clean_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    pythonpath = extra.pop("PYTHONPATH", "")
    parts = [str(SRC)]
    if pythonpath:
        parts.append(pythonpath)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "PYTHONPATH": os.pathsep.join(parts),
    }
    env.update(extra)
    return env


def _hook(
    tmp_path: Path, *args: str, env: dict[str, str] | None = None, limit: float = 12
) -> tuple[subprocess.CompletedProcess[bytes], float]:
    (tmp_path / "tmp").mkdir(exist_ok=True)
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "cwd").mkdir(exist_ok=True)
    started = time.monotonic()
    result = subprocess.run(
        [BIN, "hook", *args],
        cwd=tmp_path / "cwd",
        env=env or _clean_env(tmp_path),
        capture_output=True,
        check=False,
        timeout=limit,
    )
    return result, time.monotonic() - started


@pytest.mark.parametrize("value", ["   ", "\t \n"])
@pytest.mark.parametrize("command", ["session-start", "closing", "ingest-conversation"])
def test_blank_state_env_falls_back(tmp_path: Path, value: str, command: str) -> None:
    """N2: a whitespace MEMFW_HOOK_STATE_DIR is unset and must not mkdir in cwd."""

    cwd = tmp_path / "cwd"
    extra = ["--session-ref", "synthetic-session-1"] if command == "ingest-conversation" else []
    result, _elapsed = _hook(
        tmp_path,
        command,
        "--root",
        str(tmp_path / "missing-vault"),
        "--agent",
        "test-agent",
        *extra,
        env=_clean_env(tmp_path, MEMFW_HOOK_STATE_DIR=value),
    )
    assert result.returncode == 0
    assert list(cwd.iterdir()) == []
    state = tmp_path / "xdg" / "memfw" / "hooks"
    if command == "ingest-conversation":
        assert result.stderr == b"", result.stderr
        assert any(state.glob("ingest-queue/*.json"))
    else:
        assert result.stderr == b"memfw-hook: degraded no_vault\n"
        assert (state / "degraded.jsonl").is_file()


def _slow_import(finder: Path, delay: str) -> None:
    finder.mkdir()
    (finder / "sitecustomize.py").write_text(
        "import os, sys, time\n"
        "class _Delay:\n"
        "    done = False\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'memfw.hook_context' and not _Delay.done:\n"
        "            _Delay.done = True\n"
        f"            time.sleep({delay})\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Delay())\n",
        encoding="utf-8",
    )


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"context": {"extended": True}}
    repo.configure(config)
    return vault


@pytest.mark.parametrize("command", ["session-start", "closing"])
def test_slow_import_plus_slow_assembly_stays_inside_the_wall(
    tmp_path: Path, command: str
) -> None:
    """N1: import time is outside the assembly budget but inside timeout + 1.0s."""

    vault = _vault(tmp_path)
    finder = tmp_path / "finder"
    _slow_import(finder, "1.5")
    env = _clean_env(
        tmp_path,
        PYTHONPATH=str(finder),
        MEMFW_TESTING="1",
        MEMFW_TEST_HOOK_DELAY_MS="60000",
    )
    result, elapsed = _hook(
        tmp_path,
        command,
        "--root",
        str(vault),
        "--agent",
        "test-agent",
        "--timeout",
        "2",
        env=env,
    )
    assert result.returncode == 0
    assert result.stderr == b"memfw-hook: degraded timeout\n"
    assert elapsed <= 3.0, elapsed
