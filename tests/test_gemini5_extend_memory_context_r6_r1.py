"""TDD tests for rev6 D19-R1: shared unbuffered read-only auth-meta interface across 3 paths."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.runtime import build_runtime
from memfw.runtime.auth_meta import (
    MemoryAuthMeta,
    is_memory_auth_visible,
    read_memory_auth_meta,
)
from memfw.usage import projection_path

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
TITLE_MARKER = "ZQX-title-marker-r1"
BODY_MARKER = "ZQX-body-marker-r1"


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    for var in (
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_APP",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path / "vault", clock=lambda: NOW)
    repo.init()
    cfg = repo.read_config()
    cfg["runtime"] = {
        "record_access": False,
        "usage": {"enabled": True},
        "context": {
            "extended": True,
            "metering": True,
        },
    }
    repo.configure(cfg)
    return repo


def _track_os_reads(
    monkeypatch: pytest.MonkeyPatch, target_dir: Path
) -> dict[Path, list[bytes]]:
    """Spy on raw os.open / os.read for files under ``target_dir``."""

    resolved_dir = target_dir.resolve()
    fd_to_path: dict[int, Path] = {}
    reads_by_path: dict[Path, list[bytes]] = {}
    real_open = os.open
    real_read = os.read
    real_close = os.close

    def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        try:
            p = Path(path).resolve()
            if p.parent == resolved_dir:
                fd_to_path[fd] = p
                reads_by_path.setdefault(p, [])
        except OSError:
            pass
        return fd

    def _spy_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        if fd in fd_to_path and data:
            reads_by_path[fd_to_path[fd]].append(data)
        return data

    def _spy_close(fd: int) -> None:
        fd_to_path.pop(fd, None)
        real_close(fd)

    monkeypatch.setattr(os, "open", _spy_open)
    monkeypatch.setattr(os, "read", _spy_read)
    monkeypatch.setattr(os, "close", _spy_close)
    return reads_by_path


def test_r1_unbuffered_reader_reads_zero_body_bytes_and_drops_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    repo.add(
        f"Secret {TITLE_MARKER}",
        f"Large body {BODY_MARKER} " + ("X" * 4096),
        memory_id="m-ok-1",
        privacy="shared",
        layer=Layer.ANCHOR,
    )
    mem_path = repo.memories_dir / "m-ok-1.md"
    raw = mem_path.read_bytes()
    closing_idx = raw.index(b"\n---\n") + len(b"\n---\n")
    assert BODY_MARKER.encode("utf-8") in raw[closing_idx:]

    reads = _track_os_reads(monkeypatch, repo.memories_dir)
    meta = read_memory_auth_meta(mem_path, expected_id="m-ok-1")
    assert isinstance(meta, MemoryAuthMeta)
    assert meta.memory_id == "m-ok-1"
    assert meta.privacy == "shared"
    assert meta.tenant == ""
    assert meta.source == "manual"
    assert not hasattr(meta, "title")
    assert not hasattr(meta, "body")
    assert TITLE_MARKER not in repr(meta)
    assert BODY_MARKER not in repr(meta)

    resolved = mem_path.resolve()
    total_read = b"".join(reads[resolved])
    assert len(total_read) == closing_idx
    assert BODY_MARKER.encode("utf-8") not in total_read


def test_r1_fail_closed_on_invalid_privacy_duplicate_key_symlink_and_deleted(
    tmp_path: Path,
) -> None:
    repo = _make_vault(tmp_path)
    memories = repo.memories_dir

    # 1. Invalid privacy value fails closed even when clearance is None.
    bad_priv = memories / "m-bad-priv.md"
    bad_priv.write_text(
        "---\nid: m-bad-priv\ntitle: Bad\nprivacy: bogus-level\n---\n\nbody\n",
        encoding="utf-8",
    )
    meta_bad = read_memory_auth_meta(bad_priv, expected_id="m-bad-priv")
    assert meta_bad is not None
    assert (
        is_memory_auth_visible(
            meta_bad,
            tenant="",
            allowed_sources=(),
            clearance=None,
            legacy_privacy="local-private",
        )
        is False
    )

    # 2. Duplicate YAML frontmatter key fails closed.
    dup = memories / "m-dup.md"
    dup.write_text(
        "---\nid: m-dup\nprivacy: local-private\nprivacy: shared\n---\n\nbody\n",
        encoding="utf-8",
    )
    assert read_memory_auth_meta(dup, expected_id="m-dup") is None

    # 3. Symlink fails closed.
    target = tmp_path / "outside.md"
    target.write_text("---\nid: m-sym\nprivacy: shared\n---\n\nbody\n", encoding="utf-8")
    sym = memories / "m-sym.md"
    sym.symlink_to(target)
    assert read_memory_auth_meta(sym, expected_id="m-sym") is None

    # 4. Mismatched id fails closed.
    mismatch = memories / "m-mismatch.md"
    mismatch.write_text("---\nid: m-other\nprivacy: shared\n---\n\nbody\n", encoding="utf-8")
    assert read_memory_auth_meta(mismatch, expected_id="m-mismatch") is None

    # 5. Deleted marker fails closed.
    deleted = memories / "m-deleted.md"
    deleted.write_text(
        "---\nid: m-deleted\nprivacy: shared\ndeleted: true\n---\n\nbody\n",
        encoding="utf-8",
    )
    meta_del = read_memory_auth_meta(deleted, expected_id="m-deleted")
    assert meta_del is None or not is_memory_auth_visible(
        meta_del,
        tenant="",
        allowed_sources=(),
        clearance=None,
        legacy_privacy="local-private",
    )

    # 6. Missing closing delimiter fails closed.
    unclosed = memories / "m-unclosed.md"
    unclosed.write_text("---\nid: m-unclosed\nprivacy: shared\nbody\n", encoding="utf-8")
    assert read_memory_auth_meta(unclosed, expected_id="m-unclosed") is None

    # 7. Unhashable YAML mapping key fails closed without raising TypeError.
    unhashable = memories / "m-unhashable.md"
    unhashable.write_text(
        "---\nid: m-unhashable\nprivacy: shared\n[a, b]: c\n---\n\nbody\n",
        encoding="utf-8",
    )
    assert read_memory_auth_meta(unhashable, expected_id="m-unhashable") is None


def test_r1_old_format_missing_optional_fields_uses_defaults(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    old_path = repo.memories_dir / "m-old-1.md"
    old_path.write_text(
        "---\n"
        "id: m-old-1\n"
        "title: Old Format\n"
        "privacy: shared\n"
        "created_at: '2026-01-01T00:00:00+00:00'\n"
        "updated_at: '2026-01-01T00:00:00+00:00'\n"
        "---\n\n"
        f"{BODY_MARKER}\n",
        encoding="utf-8",
    )
    meta = read_memory_auth_meta(old_path, expected_id="m-old-1")
    assert meta is not None
    assert meta.tenant == ""
    assert meta.source == "manual"
    assert meta.status == "unconfirmed"
    assert meta.tier == "hot"
    assert meta.layer == "current"
    assert meta.is_stub is False
    assert is_memory_auth_visible(
        meta,
        tenant="",
        allowed_sources=(),
        clearance=frozenset({"public", "shared"}),
        legacy_privacy="local-private",
        policy_name="strict",
        now=NOW,
    )


def test_r1_all_three_paths_share_unbuffered_reader_and_never_read_body_or_call_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_vault(tmp_path)
    repo.add(
        f"Title {TITLE_MARKER}",
        f"Body {BODY_MARKER} " + ("Y" * 2048),
        memory_id="m-ok-1",
        privacy="shared",
        layer=Layer.ANCHOR,
    )
    repo.add(
        "Bad Mem",
        "Body bad",
        memory_id="m-bad-1",
        privacy="shared",
        layer=Layer.ANCHOR,
    )
    # Old-format file missing lifecycle/validity fields.
    (repo.memories_dir / "m-old-1.md").write_text(
        "---\n"
        "id: m-old-1\n"
        "title: Legacy Anchor\n"
        "layer: anchor\n"
        "privacy: shared\n"
        "created_at: '2026-01-01T00:00:00+00:00'\n"
        "updated_at: '2026-01-01T00:00:00+00:00'\n"
        "---\n\n"
        "legacy body\n",
        encoding="utf-8",
    )

    recent = datetime.now(UTC) - timedelta(minutes=5)
    rt = build_runtime(
        repo.root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rt.usage_clock = lambda: recent

    start_pack = rt.memory_context(
        v=2,
        phase="start",
        slots=["core"],
        session_ref="synthetic-session-5",
        app="alpha",
        now=recent,
    )
    returned = [e["id"] for s in start_pack["slots"] for e in s["entries"]]
    assert set(returned) == {"m-ok-1", "m-old-1", "m-bad-1"}

    # Mutate m-bad-1 to invalid privacy after start.
    bad_path = repo.memories_dir / "m-bad-1.md"
    bad_path.write_text(
        bad_path.read_text(encoding="utf-8").replace("privacy: shared", "privacy: invalid-level"),
        encoding="utf-8",
    )

    # Forbid Repository.get on all 3 paths (memory_used, context_closing, CLI eval context-usage).
    def _forbid_get(self: Repository, memory_id: str) -> Any:
        raise AssertionError(f"Repository.get({memory_id!r}) must not be called")

    monkeypatch.setattr(Repository, "get", _forbid_get)

    # 1. memory_used: reads zero body bytes, drops m-bad-1.
    reads_used = _track_os_reads(monkeypatch, repo.memories_dir)
    rt.memory_used(["m-ok-1", "m-old-1", "m-bad-1"], "synthetic-session-5", app="alpha")
    for path, chunks in reads_used.items():
        assert BODY_MARKER.encode("utf-8") not in b"".join(chunks), f"body read on {path}"

    # 2. context_closing: reads zero body bytes, reads each memory AT MOST ONCE, drops m-bad-1.
    open_counts: dict[Path, int] = {}
    real_open = os.open
    resolved_dir = repo.memories_dir.resolve()

    def _count_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        try:
            p = Path(path).resolve()
            if p.parent == resolved_dir:
                open_counts[p] = open_counts.get(p, 0) + 1
        except OSError:
            pass
        return fd

    monkeypatch.setattr(os, "open", _count_open)
    reads_closing = _track_os_reads(monkeypatch, repo.memories_dir)
    closing = rt.memory_context(
        v=2,
        phase="closing",
        session_ref="synthetic-session-5",
        app="alpha",
        now=recent + timedelta(seconds=30),
    )
    for path, chunks in reads_closing.items():
        assert BODY_MARKER.encode("utf-8") not in b"".join(chunks), f"body read on {path}"
    # r22 C1 (planner ruling): closing re-reads authorization metadata in the
    # output phase after the generator returns, so each memory is opened at most
    # once per phase (history + output). Zero body bytes is asserted above; the
    # revoke-between-phases case is tests/test_claude_ctx_r22_c1.py.
    for path, count in open_counts.items():
        assert count <= 2, f"closing opened {path.name} {count} times (expected <= 2)"

    wb = closing["writeback"]
    assert set(wb["cited_ids"]) == {"m-ok-1", "m-old-1"}
    assert "m-bad-1" not in wb["cited_ids"]
    closing_json = json.dumps(closing, ensure_ascii=False)
    assert TITLE_MARKER not in closing_json
    assert BODY_MARKER not in closing_json

    # 3. CLI eval context-usage: reads zero body bytes, drops m-bad-1 even without clearance env.
    reads_cli = _track_os_reads(monkeypatch, repo.memories_dir)
    runner = CliRunner()
    cli_res = runner.invoke(
        cli_app, ["eval", "context-usage", "--vault", str(repo.root), "--days", "7", "--json"]
    )
    assert cli_res.exit_code == 0, cli_res.output
    for path, chunks in reads_cli.items():
        assert BODY_MARKER.encode("utf-8") not in b"".join(chunks), f"body read on {path}"
    summary = json.loads(cli_res.stdout)
    assert summary["returned_items"] == 2
    assert summary["reported_items"] == 2
    assert TITLE_MARKER not in cli_res.stdout
    assert BODY_MARKER not in cli_res.stdout

    # Neither stderr nor usage store contains title/body markers.
    captured = capsys.readouterr()
    assert TITLE_MARKER not in captured.err
    assert BODY_MARKER not in captured.err
    store_bytes = projection_path(repo.root).read_bytes()
    assert TITLE_MARKER.encode("utf-8") not in store_bytes
    assert BODY_MARKER.encode("utf-8") not in store_bytes


def test_r1_strict_policy_lifecycle_and_expiry_work_without_body(tmp_path: Path) -> None:
    repo = _make_vault(tmp_path)
    repo.add(
        "Active Shared",
        "body active",
        memory_id="m-active",
        privacy="shared",
        layer=Layer.ANCHOR,
    )
    repo.add(
        "Retired Shared",
        "body retired",
        memory_id="m-retired",
        privacy="shared",
        layer=Layer.ANCHOR,
        tags=["lifecycle:retired"],
    )
    repo.add(
        "Expired Shared",
        "body expired",
        memory_id="m-expired",
        privacy="shared",
        layer=Layer.ANCHOR,
    )
    exp_path = repo.memories_dir / "m-expired.md"
    exp_path.write_text(
        exp_path.read_text(encoding="utf-8").replace(
            "privacy: shared\n",
            "privacy: shared\nvalid_to: '2026-01-01T00:00:00+00:00'\n",
        ),
        encoding="utf-8",
    )

    m_active = read_memory_auth_meta(repo.memories_dir / "m-active.md", expected_id="m-active")
    m_retired = read_memory_auth_meta(repo.memories_dir / "m-retired.md", expected_id="m-retired")
    m_expired = read_memory_auth_meta(repo.memories_dir / "m-expired.md", expected_id="m-expired")
    assert m_active is not None and m_retired is not None and m_expired is not None

    kwargs = {
        "tenant": "",
        "allowed_sources": (),
        "clearance": frozenset({"public", "shared"}),
        "legacy_privacy": "local-private",
        "policy_name": "strict",
        "now": NOW,
    }
    assert is_memory_auth_visible(m_active, **kwargs) is True
    assert is_memory_auth_visible(m_retired, **kwargs) is False
    assert is_memory_auth_visible(m_expired, **kwargs) is False
