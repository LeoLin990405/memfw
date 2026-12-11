"""Canon TDD tests for extend-memory-context rev5 I7 (task view path resolution failures)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.context import TASK_SLOT
from memfw.context.task import resolve_task_view_path
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _make_vault(tmp_path: Path, *, task_cfg: Any) -> Repository:
    vault = tmp_path / "vault"
    repo = Repository(vault, clock=lambda: NOW)
    repo.init()
    repo.add("Anchor One", "Synthetic anchor rule A. " * 10, memory_id="a-1", layer=Layer.ANCHOR)
    repo.add(
        "Proc One", "Synthetic procedure steps. " * 10, memory_id="p-1", memory_type="procedural"
    )
    cfg = repo.read_config()
    cfg["runtime"] = {"context": {"extended": True, "task": task_cfg}}
    repo.configure(cfg)
    return repo


def _assert_task_unavailable_and_core_unchanged(
    rt: Any,
    *,
    forbidden_substring: str | None = None,
    caplog: pytest.LogCaptureFixture | None = None,
) -> None:
    core_only = rt.memory_context(v=2, slots=["core"], now=NOW)
    both = rt.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    assert [s["name"] for s in both["slots"]] == ["core", "task"]
    assert both["slots"][0] == core_only["slots"][0]
    task_slot = both["slots"][1]
    assert task_slot["degraded"] == "unavailable"
    assert task_slot["entries"] == []
    if forbidden_substring is not None:
        assert forbidden_substring not in json.dumps(both)
        if caplog is not None:
            assert forbidden_substring not in caplog.text


# --- (a) view_file pointing to a directory ------------------------------------


def test_r5_i7_directory_view_file_degrades_task_unavailable_and_preserves_core(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    dir_path = tmp_path / "secret-task-dir"
    dir_path.mkdir()
    repo = _make_vault(tmp_path, task_cfg={"view_file": str(dir_path), "privacy": "shared"})
    rt = build_runtime(repo.root)
    with caplog.at_level(logging.WARNING):
        _assert_task_unavailable_and_core_unchanged(
            rt, forbidden_substring=str(dir_path), caplog=caplog
        )


# --- (b) view_file containing NUL character -----------------------------------


def test_r5_i7_nul_char_view_file_degrades_task_unavailable_and_preserves_core(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    nul_path = f"{tmp_path}/bad\x00tasks.json"
    repo = _make_vault(tmp_path, task_cfg={"view_file": nul_path, "privacy": "shared"})
    rt = build_runtime(repo.root)
    with caplog.at_level(logging.WARNING):
        _assert_task_unavailable_and_core_unchanged(
            rt, forbidden_substring="bad\x00tasks.json", caplog=caplog
        )


def test_r5_i7_resolve_task_view_path_rejects_nul_without_leaking_path(tmp_path: Path) -> None:
    bad = f"{tmp_path}/secret\x00tasks.json"
    with pytest.raises(ValueError) as exc:
        resolve_task_view_path(bad, tmp_path)
    assert "secret" not in str(exc.value)
    assert str(tmp_path) not in str(exc.value)


# --- (c) unresolvable ~nonexistent_user ---------------------------------------


def test_r5_i7_unresolvable_tilde_user_degrades_task_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tilde_path = "~nonexistent_user_for_memfw_r5_i7/tasks.json"
    repo = _make_vault(tmp_path, task_cfg={"view_file": tilde_path, "privacy": "shared"})
    rt = build_runtime(repo.root)
    with caplog.at_level(logging.WARNING):
        _assert_task_unavailable_and_core_unchanged(
            rt, forbidden_substring="nonexistent_user_for_memfw_r5_i7", caplog=caplog
        )


# --- (d) non-directory parent component (NotADirectoryError) ------------------


def test_r5_i7_non_directory_parent_degrades_task_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    regular_file = tmp_path / "not-a-directory"
    regular_file.write_text("plain file", encoding="utf-8")
    child_path = f"{regular_file}/tasks.json"
    repo = _make_vault(tmp_path, task_cfg={"view_file": child_path, "privacy": "shared"})
    rt = build_runtime(repo.root)
    with caplog.at_level(logging.WARNING):
        _assert_task_unavailable_and_core_unchanged(
            rt, forbidden_substring=str(regular_file), caplog=caplog
        )


# --- (e) symlink pointing to a directory --------------------------------------


def test_r5_i7_symlink_to_directory_degrades_task_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target_dir = tmp_path / "target-task-dir"
    target_dir.mkdir()
    link_path = tmp_path / "symlink-to-dir"
    link_path.symlink_to(target_dir, target_is_directory=True)
    repo = _make_vault(tmp_path, task_cfg={"view_file": str(link_path), "privacy": "shared"})
    rt = build_runtime(repo.root)
    with caplog.at_level(logging.WARNING):
        _assert_task_unavailable_and_core_unchanged(
            rt, forbidden_substring=str(link_path), caplog=caplog
        )


# --- (f) regressions: missing, bad schema, invalid UTF-8, incomplete configs --


def test_r5_i7_regression_missing_bad_schema_and_invalid_utf8(tmp_path: Path) -> None:
    missing = tmp_path / "missing-tasks.json"
    repo_missing = _make_vault(
        tmp_path / "v-missing", task_cfg={"view_file": str(missing), "privacy": "shared"}
    )
    rt_missing = build_runtime(repo_missing.root)
    _assert_task_unavailable_and_core_unchanged(rt_missing, forbidden_substring=str(missing))

    bad_schema = tmp_path / "bad-schema.json"
    bad_schema.write_text(json.dumps({"schema": "other/1"}), encoding="utf-8")
    repo_schema = _make_vault(
        tmp_path / "v-schema", task_cfg={"view_file": str(bad_schema), "privacy": "shared"}
    )
    rt_schema = build_runtime(repo_schema.root)
    res_schema = rt_schema.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    assert res_schema["slots"][1]["degraded"] == "error"
    assert res_schema["slots"][1]["entries"] == []
    assert str(bad_schema) not in json.dumps(res_schema)

    bad_utf8 = tmp_path / "bad-utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfa\xfb")
    repo_utf8 = _make_vault(
        tmp_path / "v-utf8", task_cfg={"view_file": str(bad_utf8), "privacy": "shared"}
    )
    rt_utf8 = build_runtime(repo_utf8.root)
    res_utf8 = rt_utf8.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    assert res_utf8["slots"][1]["degraded"] == "error"
    assert res_utf8["slots"][1]["entries"] == []
    assert str(bad_utf8) not in json.dumps(res_utf8)


@pytest.mark.parametrize(
    "incomplete_task",
    [
        True,
        {},
        {"view_file": ""},
        {"view_file": "   "},
        {"view_file": 5},
    ],
)
def test_r5_i7_regression_incomplete_task_configs_report_unknown_slot(
    tmp_path: Path, incomplete_task: Any
) -> None:
    repo = _make_vault(tmp_path, task_cfg=incomplete_task)
    rt = build_runtime(repo.root)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    assert "unknown slot" in str(exc.value).lower()


# --- (g) privacy fails closed before path resolution --------------------------


@pytest.mark.parametrize("kind", ["dir", "nul"])
def test_r5_i7_privacy_fails_closed_before_path_resolution(tmp_path: Path, kind: str) -> None:
    if kind == "dir":
        target = tmp_path / "private-dir"
        target.mkdir()
        view_file = str(target)
    else:
        view_file = f"{tmp_path}/private\x00tasks.json"
    # Omit privacy -> defaults to local-private; default clearance is public,shared.
    repo = _make_vault(tmp_path, task_cfg={"view_file": view_file})
    rt = build_runtime(repo.root)
    payload = rt.memory_context(v=2, slots=["core", TASK_SLOT], now=NOW)
    task_slot = payload["slots"][1]
    assert task_slot["name"] == "task"
    assert task_slot["entries"] == []
    assert "degraded" not in task_slot
