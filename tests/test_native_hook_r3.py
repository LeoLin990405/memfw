"""Regressions for add-native-hooks r3. Each one fails on f8950cf4."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memfw.context.writeback import WRITEBACK_SCHEMA
from memfw.core.repository import Repository
from memfw.hook_context import _render_closing, _render_start
from memfw.hook_runtime import _bounded_emit

BIN = Path(sys.executable).with_name("memfw")
PACK = "a" * 64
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


def test_emit_writes_when_the_slack_clock_has_already_passed() -> None:
    """A finished result is still written when ``timeout + 0.93`` is already past."""

    buffer = io.StringIO()
    assert _bounded_emit(buffer, "hello\n", time.monotonic() - 5) is None
    assert buffer.getvalue() == "hello\n"


def test_closing_continuation_indent_and_blank_text() -> None:
    """Q30: continuation lines use four spaces, and a blank text emits no text line."""

    rendered = _closing(
        [
            _suggestion(hint="first synthetic hint line\nsecond line", text="   \n  "),
            _suggestion(hint="only", text=None),
        ]
    )
    assert "  hint: first synthetic hint line\n    second line\n" in rendered
    assert "text:" not in rendered


def test_byte_tiers_are_the_longest_whole_entry_prefix() -> None:
    """Q17/Q32: 2048, 4096 and 65536 keep a prefix of the same rendered entries."""

    entries = [{"id": f"m-{index:04d}", "text": "x" * 500} for index in range(30)]
    payload = {"pack_version": PACK, "slots": [{"name": "core", "entries": entries}]}
    full = _render_start(payload, 65536)
    full_ids = [entry["id"] for entry in entries if entry["id"] in full]
    for limit in (2048, 4096, 65536):
        rendered = _render_start(payload, limit)
        assert len(rendered.encode("utf-8")) <= limit
        kept = [entry["id"] for entry in entries if f"[{entry['id']}]" in rendered]
        assert kept == full_ids[: len(kept)]
        assert "x" * 500 in rendered or not kept
        if len(kept) < len(full_ids):
            assert f"items={len(full_ids) - len(kept)}" in rendered
            longer = _render_start(payload, limit + 800)
            longer_kept = [entry["id"] for entry in entries if f"[{entry['id']}]" in longer]
            assert len(longer_kept) >= len(kept)


def test_engine_truncated_ids_are_not_part_of_the_byte_count() -> None:
    """Q32: ids the context engine already withheld are not rendered and not counted."""

    payload = {
        "pack_version": PACK,
        "slots": [
            {
                "name": "core",
                "entries": [
                    {"id": "m-0001", "text": "visible"},
                    {"id": "m-0002", "text": "partial"},
                ],
                "truncated_ids": ["m-0002", "m-0003"],
            }
        ],
    }
    rendered = _render_start(payload, 65536)
    assert "- [m-0001] visible\n" in rendered
    assert "m-0002" not in rendered
    assert "m-0003" not in rendered
    assert "memfw:truncated" not in rendered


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
    tmp_path: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    (tmp_path / "tmp").mkdir(exist_ok=True)
    (tmp_path / "home").mkdir(exist_ok=True)
    return subprocess.run(
        [BIN, "hook", *args],
        cwd=tmp_path / "cwd",
        env=env or _clean_env(tmp_path),
        capture_output=True,
        check=False,
        timeout=8,
    )


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_state_dir_writes_nowhere(tmp_path: Path, value: str) -> None:
    """Q19: an explicit empty or whitespace --state-dir is bad_args and creates nothing."""

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env_state = tmp_path / "env-state"
    result = _hook(
        tmp_path,
        "session-start",
        "--root",
        str(tmp_path / "missing-vault"),
        "--agent",
        "test-agent",
        "--state-dir",
        value,
        env=_clean_env(tmp_path, MEMFW_HOOK_STATE_DIR=str(env_state)),
    )
    assert result.returncode == 0
    assert result.stderr == b"memfw-hook: degraded bad_args\n"
    assert not env_state.exists()
    assert not (tmp_path / "xdg").exists()
    assert list(cwd.iterdir()) == []


def test_context_import_uses_the_timeout_budget(tmp_path: Path) -> None:
    """A context import slower than 0.86s still succeeds when it finishes inside --timeout."""

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    config = repo.read_config()
    config["runtime"] = {"context": {"extended": True}}
    repo.configure(config)
    finder = tmp_path / "finder"
    finder.mkdir()
    (finder / "sitecustomize.py").write_text(
        "import sys, time\n"
        "class _Delay:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'memfw.hook_context':\n"
        "            time.sleep(1.2)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Delay())\n",
        encoding="utf-8",
    )
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env = _clean_env(tmp_path, PYTHONPATH=str(finder))
    result = _hook(
        tmp_path,
        "session-start",
        "--root",
        str(vault),
        "--agent",
        "test-agent",
        "--timeout",
        "5",
        env=env,
    )
    assert result.returncode == 0
    assert result.stderr == b"", result.stderr
    assert result.stdout.endswith(b"<!-- memfw:end -->\n")
