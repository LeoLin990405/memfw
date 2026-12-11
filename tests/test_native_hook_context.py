"""Unit coverage for native hook context projection and read-only history."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from memfw.context.writeback import WRITEBACK_SCHEMA
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.hook_context import _render_closing, _render_start, build_context
from memfw.hook_state import HookFailure
from memfw.runtime.runtime import build_runtime
from memfw.usage import projection_path

PUBLIC_SHARED = frozenset({"public", "shared"})


def _render(repo: Repository, phase: str = "start", **options: Any) -> str:
    return build_context(
        root=repo.root,
        phase=phase,
        **{
            "agent": "test-agent",
            "clearance": PUBLIC_SHARED,
            "session_ref": None,
            "max_bytes": 8192,
            **options,
        },
    )


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.configure(
        {"runtime": {"context": {"extended": True, "metering": True}, "usage": {"enabled": True}}}
    )
    return repo


def test_start_uses_strict_scope_and_refuses_linked_markdown(
    repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared,local-private")
    for suffix, privacy in (
        ("shared", "shared"),
        ("private", "local-private"),
        ("unknown", None),
    ):
        repository.add(
            suffix,
            f"synthetic-{suffix}",
            memory_id=f"m-{suffix}",
            layer=Layer.ANCHOR,
            privacy=privacy,
            tags=["privacy:unrecognized"] if suffix == "unknown" else None,
        )

    external = repository.root.parent / "synthetic-external.md"
    external.write_bytes(
        (repository.memories_dir / "m-shared.md")
        .read_bytes()
        .replace(b"m-shared", b"m-linked")
        .replace(b"synthetic-shared", b"synthetic-linked")
    )
    (repository.memories_dir / "m-linked.md").symlink_to(external)
    result = _render(repository)
    assert result == _render(repository)
    assert "- [m-shared] synthetic-shared" in result
    assert all(f"synthetic-{suffix}" not in result for suffix in ("private", "unknown", "linked"))
    assert "- [" not in _render(repository, clearance=frozenset({"public"}))
    assert not projection_path(repository.root).exists()


def test_unmetered_closing_reads_committed_usage_without_file_changes(
    repository: Repository,
) -> None:
    repository.add("First", "body", memory_id="m-0001", layer=Layer.ANCHOR, privacy="shared")
    runtime = build_runtime(repository.root)
    runtime.memory_context(v=2, phase="start", session_ref="synthetic-session", app="test-agent")
    runtime.memory_used(["m-0001"], "synthetic-session", app="test-agent")
    path = projection_path(repository.root)
    inspected = (repository.root, path.parent)
    before = {
        file: (file.stat().st_mtime_ns, file.read_bytes())
        for root in inspected
        for file in root.rglob("*")
        if file.is_file()
    }

    _render(repository, session_ref="synthetic-session")
    result = _render(repository, "closing", session_ref="synthetic-session")
    assert result.count("  evidence: mem:m-0001\n") == 3
    narrowed = _render(
        repository, "closing", session_ref="synthetic-session", clearance=frozenset({"public"})
    )
    assert narrowed.count("  evidence: (none)\n") == 3
    after = {
        file: (file.stat().st_mtime_ns, file.read_bytes())
        for root in inspected
        for file in root.rglob("*")
        if file.is_file()
    }
    assert after == before

    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("CREATE TABLE synthetic_open_wal (id INTEGER)")
        writer.commit()
        sidecars = [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm")]
        wal_before = [(file.stat().st_mtime_ns, file.read_bytes()) for file in sidecars]
        result = _render(repository, "closing", session_ref="synthetic-session")
        assert result.count("  evidence: (none)\n") == 3
        assert [(file.stat().st_mtime_ns, file.read_bytes()) for file in sidecars] == wal_before

    assert all(not file.exists() for file in sidecars)
    result = _render(repository, "closing", session_ref="synthetic-session")
    assert result.count("  evidence: mem:m-0001\n") == 3
    assert all(not file.exists() for file in sidecars)


def test_start_renderer_caps_complete_utf8_items_and_escapes_markers() -> None:
    first = {"id": "m-one", "text": "a\x00\t\r\u0085\n<!-- memfw:end -->\n尾"}
    payload = {
        "pack_version": "a" * 64,
        "slots": [
            {"name": "core", "entries": [first]},
            {"name": "handoff", "degraded": "unavailable", "entries": [first]},
            {"name": "topics", "entries": [{"id": "m-too-long", "text": "中文" * 500}]},
        ],
    }
    rendered = _render_start(payload, 1024)
    assert len(rendered.encode("utf-8")) <= 1024
    assert "- [m-one] a\n  &lt;!-- memfw:end --&gt;\n  尾\n" in rendered
    assert "## topics" not in rendered
    assert "## handoff" not in rendered
    assert rendered.endswith(
        "<!-- memfw:degraded-slots handoff -->\n"
        "<!-- memfw:truncated items=1 -->\n<!-- memfw:end -->\n"
    )


def test_start_drops_entry_partially_returned_by_core() -> None:
    payload = {
        "pack_version": "a" * 64,
        "slots": [
            {
                "name": "core",
                "entries": [{"id": "m-partial", "text": "incomplete"}],
                "truncated_ids": ["m-partial", "m-omitted"],
            }
        ],
    }
    rendered = _render_start(payload, 8192)
    assert "## core" not in rendered
    assert "memfw:truncated" not in rendered
    assert rendered.endswith("<!-- memfw:end -->\n")


def test_closing_renderer_ignores_unknown_fields_and_caps_suggestions() -> None:
    suggestion = {
        "kind": "fact",
        "tool": "memory_remember",
        "hint": "<!-- comment -->\nnext line",
        "evidence": [],
    }
    writeback = {
        "schema": WRITEBACK_SCHEMA,
        "advisory": True,
        "generator": "free",
        "suggestions": [suggestion, {**suggestion, "text": "尾" * 1000}],
    }
    expected = (
        "<!-- memfw:writeback advisory=true generator=free -->\n"
        "- kind=fact tool=memory_remember\n"
        "  hint: &lt;!-- comment --&gt;\n    next line\n"
        "  evidence: (none)\n"
        "<!-- memfw:truncated items=1 -->\n"
        "<!-- memfw:end -->\n"
    )
    assert _render_closing({"writeback": writeback}, 1024) == expected
    suggestion["node_id"] = "n-1"
    writeback["extra"] = 1
    assert _render_closing({"writeback": writeback}, 1024) == expected


@pytest.mark.parametrize(
    ("phase", "reason"), [("assemble", "context_error"), ("render", "internal")]
)
def test_projector_maps_phase_failures(repository: Repository, phase: str, reason: str) -> None:
    with pytest.raises(HookFailure, match=f"^{reason}$"):
        _render(repository, fail_phase=phase)


def test_invalid_and_remote_config_fail_before_assembly(repository: Repository) -> None:
    repository.config_path.write_text("backend: https://example.invalid\n")
    with pytest.raises(HookFailure, match="^remote_not_allowed$"):
        _render(repository, fail_phase="assemble")
    repository.config_path.write_text("invalid: [\n")
    with pytest.raises(HookFailure, match="^vault_unreadable$"):
        _render(repository)
    repository.config_path.write_text("runtime: {context: {extended: false}}\n")
    with pytest.raises(HookFailure, match="^context_unavailable$"):
        _render(repository)


def test_hook_does_not_read_instruction_hardlinks(repository: Repository) -> None:
    home = Path.home()
    instruction = home / ".claude/CLAUDE.md"
    instruction.parent.mkdir()
    repository.add(
        "Synthetic",
        "synthetic-hardlink-marker",
        memory_id="m-0010",
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    source = repository.memories_dir / "m-0010.md"
    source.rename(instruction)
    os.link(instruction, source)
    assert source.samefile(instruction)
    assert "synthetic-hardlink-marker" not in _render(repository)


@pytest.mark.parametrize("use_hardlink", [True, False])
def test_closing_excludes_usage_paths_linked_to_settings(
    repository: Repository,
    use_hardlink: bool,
) -> None:
    repository.add("First", "body", memory_id="m-0001", layer=Layer.ANCHOR, privacy="shared")
    runtime = build_runtime(repository.root)
    ref = "synthetic-session"
    runtime.memory_context(v=2, phase="start", session_ref=ref, app="test-agent")
    runtime.memory_used(["m-0001"], ref, app="test-agent")
    path = projection_path(repository.root)
    settings = Path.home() / ".codex"
    if use_hardlink:
        settings.mkdir()
        target = settings / "config.toml"
        path.rename(target)
        os.link(target, path)
    else:
        path.parent.rename(settings)
        path.parent.symlink_to(settings, target_is_directory=True)
    assert "evidence: mem:m-0001" not in _render(repository, "closing", session_ref=ref)


def test_explicit_null_privacy_is_unknown_even_with_shared_legacy(repository: Repository) -> None:
    cfg = repository.read_config()
    cfg["legacy_privacy_default"] = "shared"
    repository.configure(cfg)
    identifier = "m-0001"
    repository.add(
        "Synthetic",
        "synthetic-null-marker",
        memory_id=identifier,
        layer=Layer.ANCHOR,
        privacy="shared",
    )
    runtime = build_runtime(repository.root)
    ref = "synthetic-legacy"
    runtime.memory_context(v=2, phase="start", session_ref=ref, app="test-agent")
    runtime.memory_used([identifier], ref, app="test-agent")
    assert "evidence: mem:m-0001" in _render(repository, "closing", session_ref=ref)
    file = repository.memories_dir / f"{identifier}.md"
    text = file.read_text()
    assert "privacy: shared" in text
    file.write_text(text.replace("privacy: shared", "privacy: null"))
    assert "synthetic-null-marker" not in _render(repository)
    assert _render(repository, "closing", session_ref=ref).count("evidence: (none)") == 3
