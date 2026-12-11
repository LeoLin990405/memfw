"""Canon TDD regression tests for D18 N2 & N9 (CLI context-usage & no_session_ref)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime
from memfw.usage import SqliteUsageSink, UsageSignal, projection_path

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _make_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    config = repo.read_config()
    runtime_cfg = dict(config.get("runtime", {}))
    runtime_cfg["usage"] = {"enabled": True}
    runtime_cfg["context"] = {"extended": True, "metering": True}
    runtime_cfg["search"] = {"record_access": False}
    config["runtime"] = runtime_cfg
    repo.config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return repo


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir(exist_ok=True)
    xdg.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))


def test_d18_n2_deleted_memory_excluded_from_cli_summary_and_closing_store_untouched(
    tmp_path: Path,
) -> None:
    """Scenario: 已删除的条目不计入汇总 (spec.md:537-540)."""

    repo = _make_vault(tmp_path)
    repo.add(
        "Alpha One", "synthetic body one", memory_id="m-del-1", privacy="shared", layer=Layer.ANCHOR
    )
    repo.add(
        "Alpha Two", "synthetic body two", memory_id="m-del-2", privacy="shared", layer=Layer.ANCHOR
    )
    repo.add(
        "Alpha Three",
        "synthetic body three",
        memory_id="m-del-3",
        privacy="local-private",
        layer=Layer.ANCHOR,
    )

    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared", "local-private"}),
        record_access=False,
    )
    rt.usage_clock = lambda: recent

    start_pack = rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="sess-n2-del",
        app="alpha",
        now=recent,
    )
    returned_ids = [e["id"] for s in start_pack["slots"] for e in s["entries"]]
    assert set(returned_ids) == {"m-del-1", "m-del-2", "m-del-3"}
    rt.memory_used(["m-del-1", "m-del-2", "m-del-3"], "sess-n2-del", app="alpha")

    # Delete one memory from the vault.
    (repo.memories_dir / "m-del-2.md").unlink()

    store_path = projection_path(repo.root)
    before_bytes = store_path.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()
    before_mtime = os.stat(store_path).st_mtime_ns
    assert not repo.index_path.exists()

    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["returned_items"] == 2
    assert data["reported_items"] == 2
    assert data["use_rate"] == pytest.approx(1.0)
    # No ids, session_ref, or app names in output.
    for secret in ("m-del-1", "m-del-2", "m-del-3", "sess-n2-del", "alpha"):
        assert secret not in result.stdout

    # Usage store content and mtime unchanged; no index created.
    assert hashlib.sha256(store_path.read_bytes()).hexdigest() == before_sha
    assert os.stat(store_path).st_mtime_ns == before_mtime
    assert not repo.index_path.exists()

    # Closing for the same session also returns only the 2 surviving ids.
    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-n2-del",
        app="alpha",
        now=recent + timedelta(seconds=30),
    )
    assert set(closing["writeback"]["cited_ids"]) == {"m-del-1", "m-del-3"}


def test_d18_n2_n9_cli_counts_closing_in_no_session_ref_and_drops_unverifiable_ids(
    tmp_path: Path,
) -> None:
    """Scenario: 没有 session_ref 的调用单独计 (spec.md:532-535) + unverifiable ids dropped."""

    repo = _make_vault(tmp_path)
    for i in range(1, 11):
        repo.add(f"Mem {i}", f"synthetic body {i}", memory_id=f"m-sum-{i:02d}", privacy="shared")

    store_path = projection_path(repo.root)
    sink = SqliteUsageSink(store_path)
    recent = datetime.now(UTC) - timedelta(hours=1)

    # Session A: 10 real vault memories + 2 unverifiable ids (task:* and kh:*);
    # 4 real + 1 task reported.
    sink.record_context_assembly(
        at=recent,
        app="alpha",
        session_ref="sess-a",
        phase="start",
        pack_version="a" * 64,
        call_id="c-a1",
        slots=[
            (
                "core",
                120,
                0,
                "",
                2000,
                tuple(f"m-sum-{i:02d}" for i in range(1, 11)),
            ),
            ("task", 30, 0, "", 2000, ("task:t-1", "m-missing-99")),
        ],
    )
    sink.record(
        UsageSignal(
            tuple(f"m-sum-{i:02d}" for i in range(1, 5)),
            "sess-a",
            "alpha",
            recent,
        )
    )
    sink.record_used_items(("task:t-1",), session_ref="sess-a", app="alpha", at=recent)

    # 3 calls without session_ref: 2 start calls (6 ids total) + 1 closing call.
    sink.record_context_assembly(
        at=recent,
        app="alpha",
        session_ref="",
        phase="start",
        pack_version="b" * 64,
        call_id="c-nosess-1",
        slots=[("core", 40, 0, "", 2000, ("m-sum-01", "m-sum-02", "m-sum-03"))],
    )
    sink.record_context_assembly(
        at=recent,
        app="alpha",
        session_ref="",
        phase="start",
        pack_version="c" * 64,
        call_id="c-nosess-2",
        slots=[("core", 40, 0, "", 2000, ("m-sum-04", "m-sum-05", "m-sum-06"))],
    )
    sink.record_context_closing(
        at=recent,
        app="alpha",
        session_ref="",
        call_id="c-nosess-3",
        cited_count=0,
        suggestion_count=3,
    )

    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["returned_items"] == 10
    assert data["reported_items"] == 4
    assert data["use_rate"] == pytest.approx(0.4)
    assert data["no_session_ref"] == 3
    assert data["closing"] == {"calls": 1, "suggestions": 3}


def test_d18_n2_cli_reverification_never_reads_memory_body(tmp_path: Path) -> None:
    """Minimal-metadata check in eval context-usage succeeds even if body has invalid UTF-8."""

    repo = _make_vault(tmp_path)
    repo.add("Body Guard", "placeholder", memory_id="m-binbody", privacy="shared")
    mem_path = repo.memories_dir / "m-binbody.md"
    raw = mem_path.read_bytes()
    head, sep, _body = raw.partition(b"\n---\n")
    assert sep == b"\n---\n"
    mem_path.write_bytes(head + sep + b"\xff\xfe\xfd invalid utf8 body")

    store_path = projection_path(repo.root)
    sink = SqliteUsageSink(store_path)
    recent = datetime.now(UTC) - timedelta(minutes=10)
    sink.record_context_assembly(
        at=recent,
        app="alpha",
        session_ref="sess-bin",
        phase="start",
        pack_version="d" * 64,
        call_id="c-bin",
        slots=[("core", 20, 0, "", 2000, ("m-binbody",))],
    )
    sink.record(UsageSignal(("m-binbody",), "sess-bin", "alpha", recent))

    runner = CliRunner()
    result = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["returned_items"] == 1
    assert data["reported_items"] == 1
    assert data["use_rate"] == pytest.approx(1.0)
