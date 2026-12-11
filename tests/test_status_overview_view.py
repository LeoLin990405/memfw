"""The human overview renders the collected frame without revisiting its sources."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.runtime import status_overview
from tests._status_budget import ROOMY_BUDGET


def _section(state: str = "ok", reasons: tuple[str, ...] = (), **data: Any) -> dict[str, Any]:
    return {"state": state, "reasons": list(reasons), "data": data}


@pytest.fixture(autouse=True)
def _isolated_user_dirs(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the worker state default (``~/.local/share/memfw``) off the real home.

    Without it the conversations and cost segments open the operator's real
    worker database, which ``tests/real_home_guard.py`` (0.8.1) refuses. The
    home sits outside ``tmp_path``, which some tests use as the vault itself.
    """

    home = tmp_path_factory.mktemp("isolated-home")
    monkeypatch.setenv("HOME", str(home))
    for key in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def frame() -> dict[str, Any]:
    return {
        "schema": "status-overview/1",
        "generated_at": "2026-12-04T12:00:00+00:00",
        "overall": {"state": "ok", "reasons": []},
        "segments": {
            "memories": _section(
                memories=271, changed_7d={"added": 13, "updated": 14, "retired": 15},
                conflicts_open=16,
            ),
            "conversations": _section(
                backends=[{
                    "id": "test-backend",
                    "queue": {"pending": 17, "running": 18, "failed": 19},
                    "runs": {"n": 20, "done": 21, "issues": 22, "success_rate": 0.4883720930232558},
                    "last_run": {"finished_at": "2026-11-01T05:01:02+00:00", "state": "degraded"},
                }],
                summary_failed=0, issue_rates={"truncated": {"share": 0.04}},
            ),
            "notes": _section(index={
                "notes": 23, "sections": 24, "last_indexed_at": "2026-11-02T01:02:03+00:00",
                "pending_embeddings": 25,
            }),
            "tiers": _section(hot_count=28, cold_count=29),
            "catalog": _section(counts={"objects": 30}),
            "candidates": _section(pending_count=0, oldest_age_days=27),
            "retrieval": _section(mode="full", elapsed_ms=9998765, by_source={}),
            "cost": _section(
                by_backend={"metered-backend": {
                    "today": {"tokens_in": 12345678901234567890123456789012345678901234567890,
                              "tokens_out": 32, "cost_usd": 0.000125},
                    "last_7d": {"tokens_in": 33, "tokens_out": 34, "cost_usd": 0.03},
                }},
            ),
        },
    }


@pytest.mark.parametrize("width", ["40", "200"])
def test_view_fields_are_unmodified_and_in_the_right_block(
    frame: dict[str, Any], width: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, dict[str, Any]]] = []

    def collect(root: Path, **kwargs: Any) -> tuple[dict[str, Any], int]:
        calls.append((root, kwargs))
        return frame, 0

    monkeypatch.setattr(status_overview, "collect_overview", collect)
    result = CliRunner().invoke(app, ["status", "--full", "--probe"], env={
        "COLUMNS": width, "NO_COLOR": None, "FORCE_COLOR": "1", "TERM": "xterm-256color",
    })
    assert result.exit_code == 0
    assert calls == [(Path("."), {"probe": True, "deadline_ms": 5000, "runs": 20, "now": None})]
    assert result.stderr == ""
    assert all(char == "\n" or char.isprintable() for char in result.stdout)
    assert not any("\u2500" <= char <= "\u257f" for char in result.stdout)
    lines = result.stdout.splitlines()
    assert lines[0] == "总体：ok"
    labels = ("记忆", "知识库", "模型处理", "需要你处理")
    indexes = [lines.index(label) for label in labels]
    assert indexes == sorted(indexes)
    memory, knowledge, models = [
        "\n".join(lines[start + 1:end]) for start, end in zip(indexes, indexes[1:], strict=False)
    ]
    for token in ("13", "14", "15", "16", "27", "28", "29", "full"):
        assert token in memory
    for token in ("23", "24", "25", "30", "2026-11-02T01:02:03+00:00"):
        assert token in knowledge
    for token in ("test-backend", "17", "18", "19", "20", "21", "22", "0.4883720930232558",
                  "2026-11-01T05:01:02+00:00", "degraded", "metered-backend", "0.000125",
                  "12345678901234567890123456789012345678901234567890", "32", "33", "34", "0.03"):
        assert token in models
    assert "9998765" not in result.stdout
    assert lines[indexes[-1] + 1:] == ["（无）"]


def test_view_actions_order_placeholders_and_nondefault_root(
    frame: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame["overall"] = {
        "state": "error",
        "reasons": ["notes:corrupt", "retrieval:source_degraded:qmd-notes"],
    }
    segments = frame["segments"]
    segments["notes"] = _section("error", ("corrupt",))
    segments["catalog"] = _section("absent")
    segments["cost"] = _section("unknown")
    segments["retrieval"] = _section("degraded", ("source_degraded:qmd-notes",), mode="empty")
    segments["candidates"] = _section(pending_count=3, oldest_age_days=10)
    segments["conversations"]["data"].update(
        summary_failed=2, issue_rates={"truncated": {"share": 0.05}},
    )
    monkeypatch.setattr(status_overview, "collect_overview", lambda *_a, **_kw: (frame, 2))
    runner = CliRunner()
    options = ["status", "--full", "--probe", "--root", "/synthetic/private-status-root"]
    view = runner.invoke(app, options)
    machine = runner.invoke(app, [*options, "--json"])
    assert view.exit_code == machine.exit_code == 2
    assert json.loads(machine.stdout) == frame
    assert view.stderr == machine.stderr == ""
    lines = view.stdout.splitlines()
    assert lines[0] == "总体：error notes:corrupt retrieval:source_degraded:qmd-notes"
    placeholders = ("（无数据）", "（未知）", "出错：corrupt", "降级：source_degraded:qmd-notes")
    for placeholder in placeholders:
        assert placeholder in view.stdout
    assert "/synthetic/private-status-root" not in view.stdout
    assert lines[lines.index("需要你处理") + 1:] == [
        "notes 出错：corrupt → memfw status --full --json --root <root>",
        "候选 3 条待审，最旧 10 天 → memfw candidates-review --root <root>",
        "会话摘要 2 个失败 → memfw conversations status --root <root>",
        "摘要截断率 0.05 → memfw conversations status --root <root>",
        "检索降级：source_degraded:qmd-notes → memfw status --full --probe --root <root>",
    ]


def test_empty_vault_unprobed_view_uses_placeholder(tmp_path: Path) -> None:
    from memfw.core.repository import Repository

    Repository(tmp_path).init()
    result = CliRunner().invoke(
        app, ["status", "--root", str(tmp_path), "--full", *ROOMY_BUDGET],
    )
    assert result.exit_code == 0
    assert "（未探测，加 --probe）" in result.stdout
    assert "（无数据）" in result.stdout
    assert "（未知）" in result.stdout


def test_view_treats_an_absolute_working_directory_as_the_default_root(
    tmp_path: Path, frame: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    frame["segments"]["candidates"] = _section(pending_count=1, oldest_age_days=10)
    monkeypatch.setattr(status_overview, "collect_overview", lambda *_a, **_kw: (frame, 0))
    result = CliRunner().invoke(app, ["status", "--full", "--root", str(tmp_path)])
    assert result.exit_code == 0
    assert result.stdout.splitlines()[-1] == "候选 1 条待审，最旧 10 天 → memfw candidates-review"


def _render(frame: dict[str, Any], *, custom_root: bool) -> str:
    import io

    from memfw.runtime.status_overview_view import render_overview

    stream = io.StringIO()
    render_overview(frame, stream=stream, custom_root=custom_root)
    return stream.getvalue()


def test_view_names_a_retrieval_config_error(frame: dict[str, Any]) -> None:
    """M11: an adapter entry that cannot be loaded reads as a configuration error."""
    frame["overall"] = {"state": "degraded", "reasons": ["retrieval:probe_failed"]}
    frame["segments"]["retrieval"] = _section(
        "degraded", ("probe_failed",), mode="empty", error="config_error",
        health_reasons=["probe_failed"], elapsed_ms=7, by_source={}, by_provider={},
    )
    text = _render(frame, custom_root=False)
    assert all(char == "\n" or char.isprintable() for char in text)
    lines = text.splitlines()
    assert lines[0] == "总体：degraded retrieval:probe_failed"
    assert "检索 降级：probe_failed（配置错误）" in lines
    assert lines[lines.index("需要你处理") + 1:] == [
        "检索降级：probe_failed（配置错误） → memfw status --full --probe",
    ]
    assert "config_error" not in text

    # Without the marker the plain reason code stays unchanged.
    del frame["segments"]["retrieval"]["data"]["error"]
    plain = _render(frame, custom_root=False)
    assert "配置错误" not in plain
    assert "检索 降级：probe_failed" in plain.splitlines()


def test_view_adds_root_only_for_a_nondefault_root(frame: dict[str, Any]) -> None:
    """M5: the action command carries ``--root <root>`` only for a non-default root."""
    frame["segments"]["candidates"] = _section(pending_count=1, oldest_age_days=10)
    action = "候选 1 条待审，最旧 10 天 → memfw candidates-review"
    assert _render(frame, custom_root=False).splitlines()[-1] == action
    assert _render(frame, custom_root=True).splitlines()[-1] == f"{action} --root <root>"


@pytest.mark.parametrize(
    ("root_args", "expected_suffix"),
    [((), ""), (("--root", "."), ""), (("--root", "elsewhere"), " --root <root>")],
)
def test_cli_root_default_detection(
    tmp_path: Path, frame: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    root_args: tuple[str, ...], expected_suffix: str,
) -> None:
    """M5: no ``--root`` or ``--root`` equal to cwd is the default root."""
    monkeypatch.chdir(tmp_path)
    frame["segments"]["candidates"] = _section(pending_count=1, oldest_age_days=10)
    monkeypatch.setattr(status_overview, "collect_overview", lambda *_a, **_kw: (frame, 0))
    result = CliRunner().invoke(app, ["status", "--full", *root_args])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == (
        f"候选 1 条待审，最旧 10 天 → memfw candidates-review{expected_suffix}"
    )


def test_cli_root_through_a_symlink_to_cwd_is_the_default(
    tmp_path: Path, frame: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M5: ``--root`` naming the cwd through a symlink (``/tmp`` on macOS) adds no ``--root``."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.chdir(real)
    frame["segments"]["candidates"] = _section(pending_count=1, oldest_age_days=10)
    monkeypatch.setattr(status_overview, "collect_overview", lambda *_a, **_kw: (frame, 0))
    result = CliRunner().invoke(app, ["status", "--full", "--root", str(link)])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == "候选 1 条待审，最旧 10 天 → memfw candidates-review"
