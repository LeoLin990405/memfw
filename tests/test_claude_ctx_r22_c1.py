"""r22 C1: closing re-confirms authorization AFTER the generator returns.

Codex re-audit #3 C1: ``context_closing`` cached each history id's visibility
before calling the writeback generator and reused that cache for the final
``cited_ids`` / ``evidence``. A memory revoked or deleted while the generator
ran therefore still appeared in the response. Planner ruling: the output phase
re-reads authorization metadata and policy state; a cache is reused only inside
one phase.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from memfw.context.writeback import (
    WRITEBACK_GENERATORS,
    FreeWritebackGenerator,
    WritebackContext,
)
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime

BODY_MARKER = "ZQX-r22-c1-body"


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for var in ("MEMFW_MCP_CLEARANCE", "MEMFW_TENANT", "MEMFW_ALLOWED_SOURCES", "MEMFW_APP"):
        monkeypatch.delenv(var, raising=False)


def _make_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault")
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {
        "record_access": False,
        "usage": {"enabled": True},
        "context": {"extended": True, "metering": True},
    }
    repo.configure(cfg)
    repo.add(
        "Keep", f"keep {BODY_MARKER}", memory_id="m-keep", privacy="shared", layer=Layer.ANCHOR
    )
    repo.add(
        "Gone", f"gone {BODY_MARKER}", memory_id="m-gone", privacy="shared", layer=Layer.ANCHOR
    )
    return repo


def _revoke(repo: Repository, memory_id: str, how: str) -> None:
    path = repo.memories_dir / f"{memory_id}.md"
    if how == "delete":
        path.unlink()
        return
    text = path.read_text(encoding="utf-8")
    assert "privacy: shared" in text
    path.write_text(text.replace("privacy: shared", "privacy: local-private"), encoding="utf-8")


class _RevokingGenerator:
    """Revokes ``m-gone`` while generating, then emits the free suggestions."""

    def __init__(self, repo: Repository, how: str) -> None:
        self.repo = repo
        self.how = how
        self.calls = 0

    def applicable(self, ctx: WritebackContext) -> bool:
        return ctx.session_ref == "sess-c1"

    def generate(self, ctx: WritebackContext) -> Sequence[Mapping[str, Any]]:
        self.calls += 1
        # The history phase already confirmed both ids before this call.
        assert "m-gone" in ctx.cited_ids
        _revoke(self.repo, "m-gone", self.how)
        suggestions = [dict(item) for item in FreeWritebackGenerator().generate(ctx)]
        suggestions.append(
            {"kind": "fact", "evidence": ["mem:m-gone", "mem:m-keep"], "tool": "memory_remember"}
        )
        return suggestions


@pytest.mark.parametrize("how", ["privacy", "delete"])
def test_c1_id_revoked_during_generation_never_reaches_output(tmp_path: Path, how: str) -> None:
    repo = _make_vault(tmp_path)
    generator = _RevokingGenerator(repo, how)
    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
        writeback_generators={"revoke": generator, **WRITEBACK_GENERATORS},
    )
    rt.usage_clock = lambda: recent
    pack = rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="sess-c1", app="alpha", now=recent
    )
    returned = {e["id"] for s in pack["slots"] for e in s["entries"]}
    assert {"m-keep", "m-gone"} <= returned
    rt.memory_used(["m-keep", "m-gone"], "sess-c1", app="alpha")

    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-c1",
        app="alpha",
        now=recent + timedelta(seconds=30),
    )
    assert generator.calls == 1
    wb = closing["writeback"]
    assert wb["generator"] == "revoke"
    # Positive control: the still-visible memory survives both phases.
    assert "m-keep" in wb["cited_ids"]
    assert any("mem:m-keep" in s["evidence"] for s in wb["suggestions"])
    # The id revoked between the history phase and the output phase is gone everywhere.
    assert "m-gone" not in wb["cited_ids"]
    for suggestion in wb["suggestions"]:
        assert "mem:m-gone" not in suggestion["evidence"]
    assert "m-gone" not in json.dumps(closing, ensure_ascii=False)


def test_c1_each_phase_reads_metadata_without_body_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-reading in the output phase still reads zero body bytes, at most once per phase."""

    repo = _make_vault(tmp_path)
    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = build_runtime(repo.root, clearance=frozenset({"public", "shared"}), record_access=False)
    rt.usage_clock = lambda: recent
    rt.memory_context(
        v=2, phase="start", slots=["core"], session_ref="sess-c1b", app="alpha", now=recent
    )
    rt.memory_used(["m-keep", "m-gone"], "sess-c1b", app="alpha")

    resolved_dir = repo.memories_dir.resolve()
    fd_paths: dict[int, Path] = {}
    reads: dict[Path, list[bytes]] = {}
    opens: dict[Path, int] = {}
    real_open, real_read, real_close = os.open, os.read, os.close

    def _open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        try:
            p = Path(path).resolve()
        except OSError:
            return fd
        if p.parent == resolved_dir:
            fd_paths[fd] = p
            opens[p] = opens.get(p, 0) + 1
        return fd

    def _read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if fd in fd_paths and data:
            reads.setdefault(fd_paths[fd], []).append(data)
        return data

    def _close(fd: int) -> None:
        fd_paths.pop(fd, None)
        real_close(fd)

    monkeypatch.setattr(os, "open", _open)
    monkeypatch.setattr(os, "read", _read)
    monkeypatch.setattr(os, "close", _close)
    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="sess-c1b",
        app="alpha",
        now=recent + timedelta(seconds=30),
    )
    assert set(closing["writeback"]["cited_ids"]) == {"m-keep", "m-gone"}
    for path, chunks in reads.items():
        assert BODY_MARKER.encode() not in b"".join(chunks), path
    # One read in the history phase and one in the output phase.
    assert opens
    for path, count in opens.items():
        assert count <= 2, f"{path.name} opened {count} times"
