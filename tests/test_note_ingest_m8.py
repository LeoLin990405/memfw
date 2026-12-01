"""Tests for M8 deterministic note path mapping and read-only chunking dry-run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_qmd.paths import handelize as adapter_handelize
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.notes.index import NotesIndex
from memfw.notes.mcp import NotesGateway
from memfw.notes.path_map import NotePathMap, handelize
from memfw.retrieval.note_chunk_dry_run import DRY_RUN_SCHEMA, dry_run_note_chunks

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "qmd_contract" / "qmd-2.5.3.json"

CANARY_BODY = "CANARY_NOTE_BODY_7711_SECRET"
CANARY_TITLE = "CANARY_NOTE_TITLE_8822_SECRET"
CANARY_HEADING = "CANARY_NOTE_HEADING_9933_SECRET"
CANARY_FILENAME = "CANARY_NOTE_FILE_6644"
CANARY_PRIVACY = "CANARY_PRIVACY_VALUE_3344"


def test_handelize_parity_with_qmd_adapter() -> None:
    samples = [
        "",
        "   ",
        "---.md",
        ".hidden",
        "Week 1 notes.md",
        "subdir/C# Guide (v2).md",
        "sub___dir___file name.md",
        "汉字 笔记 (草稿).md",
        "notes/🚀\ufe0f launch checklist!.MD",
        "folder/two   spaces & symbols.markdown",
        "pure_dollar/$budget$ 2026.md",
        "a+b.md",
        "a b.md",
        "a-b.md",
        "plain",
    ]
    for sample in samples:
        assert handelize(sample) == adapter_handelize(sample), sample

    if FIXTURE_PATH.is_file():
        recorded = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        for raw, expected in recorded.get("handelize_cases", {}).items():
            assert handelize(raw) == expected == adapter_handelize(raw), raw


def test_note_path_map_strict_exact_handelized_case_and_collision(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    (root / "subdir").mkdir(parents=True)
    (root / ".obsidian").mkdir()
    (root / ".obsidian" / "secret.md").write_text("# Hidden\n", encoding="utf-8")
    (root / "notes.sqlite").write_text("not markdown", encoding="utf-8")

    (root / "Week 1 notes.md").write_text("# W1\n\nBody.\n", encoding="utf-8")
    (root / "subdir" / "C# Guide (v2).md").write_text("# C#\n\nBody.\n", encoding="utf-8")
    (root / "汉字 笔记.md").write_text("# 中文\n\n正文。\n", encoding="utf-8")

    # Collision without exact handle present: both -> foo-bar.md -> ambiguous.
    (root / "foo bar.md").write_text("# Foo1\n", encoding="utf-8")
    (root / "foo+bar.md").write_text("# Foo2\n", encoding="utf-8")

    # Collision where exact handle literally exists on disk alongside non-exact file.
    (root / "exact-pair.md").write_text("# Exact\n", encoding="utf-8")
    (root / "exact pair.md").write_text("# Spaced\n", encoding="utf-8")

    path_map = NotePathMap.from_root(root)

    assert path_map.resolve("Week 1 notes.md").status == "exact"
    assert path_map.resolve("Week-1-notes.md").status == "handelized"
    assert path_map.resolve("Week-1-notes.md").resolved == "Week 1 notes.md"

    # Strict case sensitivity and no fuzzy reverse-handelize guessing.
    assert path_map.resolve("week-1-notes.md").status == "not_found"
    assert path_map.resolve("WEEK 1 NOTES.md").status == "not_found"
    assert path_map.resolve("Week_1_notes.md").status == "not_found"

    res_sub = path_map.resolve("subdir/C-Guide-v2.md")
    assert res_sub.status == "handelized"
    assert res_sub.resolved == "subdir/C# Guide (v2).md"

    res_cjk = path_map.resolve("汉字-笔记.md")
    assert res_cjk.status == "handelized"
    assert res_cjk.resolved == "汉字 笔记.md"

    # Colliding non-exact handles fail closed.
    res_coll = path_map.resolve("foo-bar.md")
    assert res_coll.status == "ambiguous"
    assert res_coll.resolved is None
    assert path_map.colliding_files >= 2

    # Literal exact filenames resolve unambiguously while exact/spaced remain distinct.
    assert path_map.resolve("exact-pair.md").status == "exact"
    assert path_map.resolve("exact pair.md").status == "exact"

    # Hidden, non-markdown, and unsafe paths never resolve.
    assert path_map.resolve(".obsidian/secret.md").status == "not_found"
    assert path_map.resolve("notes.sqlite").status == "not_found"
    for bad in (
        "",
        "../outside.md",
        "sub/../Week 1 notes.md",
        "./Week 1 notes.md",
        "sub//file.md",
        "C:foo.md",
        "sub\\file.md",
        "a\x00b.md",
    ):
        assert path_map.resolve(bad).status == "unsafe"
        assert path_map.resolve(bad).resolved is None


def test_notes_get_deterministic_handelized_and_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "Week 1 notes.md").write_text(
        "---\nprivacy: public\n---\n# W1\n\nPUBLIC_CONTENT_OK\n", encoding="utf-8"
    )
    (root / "Secret Note.md").write_text(
        "---\nprivacy: local-private\n---\n# Secret\n\nSECRET_CONTENT_DENIED\n", encoding="utf-8"
    )
    (root / "dup a.md").write_text("---\nprivacy: public\n---\n# D1\n", encoding="utf-8")
    (root / "dup+a.md").write_text("---\nprivacy: public\n---\n# D2\n", encoding="utf-8")

    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    (root / "link.md").symlink_to(outside)

    db = tmp_path / "notes.sqlite"
    NotesIndex(db).index(root)
    gateway = NotesGateway(root, db, clearance="public")

    got = gateway.call("notes_get", {"path": "Week-1-notes.md"})
    assert got["path"] == "Week 1 notes.md"
    assert "PUBLIC_CONTENT_OK" in got["content"]

    # Wrong case fails closed even on case-insensitive APFS filesystems.
    with pytest.raises(FileNotFoundError) as exc_case:
        gateway.call("notes_get", {"path": "WEEK-1-NOTES.md"})
    assert str(exc_case.value) == "WEEK-1-NOTES.md"

    with pytest.raises(FileNotFoundError):
        gateway.call("notes_get", {"path": "week 1 notes.md"})

    # Ambiguous handle fails closed identically to missing note.
    with pytest.raises(FileNotFoundError) as exc_dup:
        gateway.call("notes_get", {"path": "dup-a.md"})
    assert str(exc_dup.value) == "dup-a.md"

    # Un-admitted handelized path fails closed with caller's requested path (no existence leak).
    with pytest.raises(FileNotFoundError) as exc_priv:
        gateway.call("notes_get", {"path": "Secret-Note.md"})
    assert str(exc_priv.value) == "Secret-Note.md"
    assert "Secret Note.md" not in str(exc_priv.value)

    # Symlink and traversal rejections preserved.
    with pytest.raises(FileNotFoundError):
        gateway.call("notes_get", {"path": "link.md"})
    with pytest.raises(ValueError, match="unsafe note path"):
        gateway.call("notes_get", {"path": "../outside.md"})


def test_dry_run_note_chunks_and_cli_zero_leak(tmp_path: Path) -> None:
    root_dir = tmp_path / "CANARY_NOTE_ROOT_5500"
    (root_dir / "sub").mkdir(parents=True)
    (root_dir / ".git").mkdir()
    (root_dir / ".git" / "ignored.md").write_text("# Git\n\nIgnored.\n", encoding="utf-8")

    # Valid multi-section long note (> 4000 chars to exercise PageIndex + section splitting).
    long_para = (
        f"Detailed paragraph discussing {CANARY_BODY} and indexing invariants. " * 45
    ).strip()
    long_note = (
        f"---\nprivacy: public\ntitle: {CANARY_TITLE}\n---\n"
        f"# {CANARY_HEADING}\n\n{long_para}\n\n"
        f"## Nested {CANARY_HEADING}\n\n{long_para}\n"
    )
    (root_dir / f"{CANARY_FILENAME}.md").write_text(long_note, encoding="utf-8")

    # Custom/untrusted privacy string normalized cleanly (zero leak).
    (root_dir / "sub" / "custom privacy.md").write_text(
        f"---\nprivacy: {CANARY_PRIVACY}\n---\n# S1\n\n{'Substantive text block. ' * 4}\n",
        encoding="utf-8",
    )

    # Colliding handelized pair.
    (root_dir / "alpha one.md").write_text("# A1\n\n" + ("word " * 15), encoding="utf-8")
    (root_dir / "alpha+one.md").write_text("# A2\n\n" + ("word " * 15), encoding="utf-8")

    # Empty note, non-markdown, oversized, symlink file, symlink dir.
    (root_dir / "empty.md").write_text("---\nprivacy: shared\n---\n   \n", encoding="utf-8")
    (root_dir / "asset.png").write_bytes(b"\x89PNG\r\n")
    (root_dir / "huge.md").write_text("# Huge\n\n" + ("X" * 20_000), encoding="utf-8")

    outside_file = tmp_path / "outside.md"
    outside_file.write_text("# Outside\n\nSecret.", encoding="utf-8")
    (root_dir / "sym.md").symlink_to(outside_file)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (root_dir / "symdir").symlink_to(outside_dir, target_is_directory=True)

    report = dry_run_note_chunks(root_dir, max_file_bytes=16_384)
    assert report["schema"] == DRY_RUN_SCHEMA
    assert report["files"]["scanned"] == 6  # valid 4 + empty 1 + huge 1
    assert report["files"]["chunked"] == 4
    assert report["files"]["empty"] == 1
    assert report["files"]["errors"] == 0
    assert report["files"]["truncated"] is False

    chunks = report["chunks"]
    assert chunks["total"] > 0
    assert 0 < chunks["min_chars"] <= chunks["median_chars"]
    assert chunks["median_chars"] <= chunks["p95_chars"] <= chunks["max_chars"]
    assert chunks["by_privacy"]["public"] > 0
    assert chunks["by_privacy"]["other"] > 0
    assert report["exports"]["qmd_inputs"] == chunks["total"]
    assert report["exports"]["bm25_inputs"] == chunks["total"]
    assert report["exports"]["qdrant_inputs"] == chunks["total"]
    assert report["exports"]["pageindex_notes"] == 1
    assert report["exports"]["pageindex_nodes"] >= 1
    assert report["collisions"] == {"ambiguous_handles": 1, "colliding_files": 2}
    for code in (
        "empty_note",
        "hidden_skipped",
        "non_markdown",
        "path_collision",
        "symlink_dir_skipped",
        "symlink_skipped",
        "too_large",
    ):
        assert report["reason_codes"][code] >= 1

    # Zero-leak canary check and read-only invariant.
    assert not (root_dir / ".memfw-notes.sqlite").exists()
    runner = CliRunner()
    cli_dry = runner.invoke(
        cli_app,
        ["notes", "chunk-dry-run", "--root", str(root_dir), "--max-bytes", "16384"],
    )
    assert cli_dry.exit_code == 0, cli_dry.output
    for payload_text in (json.dumps(report, ensure_ascii=False), cli_dry.output):
        for canary in (
            CANARY_BODY,
            CANARY_TITLE,
            CANARY_HEADING,
            CANARY_FILENAME,
            CANARY_PRIVACY,
            "CANARY_NOTE_ROOT_5500",
            "custom privacy",
            "alpha one",
            str(root_dir),
        ):
            assert canary not in payload_text

    # CLI resolve-path parity: unique handelized -> 0; ambiguous / bad case / unsafe -> 2.
    ok_cli = runner.invoke(
        cli_app,
        ["notes", "resolve-path", "--root", str(root_dir), "sub/custom-privacy.md"],
    )
    assert ok_cli.exit_code == 0, ok_cli.output
    assert json.loads(ok_cli.output) == {
        "status": "handelized",
        "resolved": "sub/custom privacy.md",
    }

    amb_cli = runner.invoke(
        cli_app,
        ["notes", "resolve-path", "--root", str(root_dir), "alpha-one.md"],
    )
    assert amb_cli.exit_code == 2
    assert json.loads(amb_cli.output) == {"status": "ambiguous", "resolved": None}

    bad_cli = runner.invoke(
        cli_app,
        ["notes", "resolve-path", "--root", str(root_dir), "../outside.md"],
    )
    assert bad_cli.exit_code == 2
    assert json.loads(bad_cli.output) == {"status": "unsafe", "resolved": None}

    # Verify max_files truncation flag and symlink root refusal.
    capped = dry_run_note_chunks(root_dir, max_files=2, max_file_bytes=16_384)
    assert capped["files"]["scanned"] == 2
    assert capped["files"]["truncated"] is True

    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(root_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="plain directory"):
        dry_run_note_chunks(sym_root)
    cli_sym = runner.invoke(cli_app, ["notes", "chunk-dry-run", "--root", str(sym_root)])
    assert cli_sym.exit_code == 2
    assert CANARY_BODY not in cli_sym.output


def test_resolve_path_handles_nested_subdir(tmp_path: Path) -> None:
    root = tmp_path / "notes"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "custom privacy.md").write_text("# H\n\nbody\n", encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        ["notes", "resolve-path", "--root", str(root), "sub/custom-privacy.md"],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == {
        "status": "handelized",
        "resolved": "sub/custom privacy.md",
    }
    miss = runner.invoke(
        cli_app,
        ["notes", "resolve-path", "--root", str(root), "custom-privacy.md"],
    )
    assert miss.exit_code == 2
    assert json.loads(miss.output) == {"status": "not_found", "resolved": None}


def test_edge_cases_zero_max_files_and_walk_onerror(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    (root / "a.md").write_text(
        "# A\n\nBody text long enough to chunk properly.\n", encoding="utf-8"
    )

    empty_map = NotePathMap.from_root(root, max_files=0)
    assert empty_map.exact_files == frozenset()
    assert empty_map.resolve("a.md").status == "not_found"

    import os as std_os

    real_walk = std_os.walk

    def walk_with_error(top: Any, **kwargs: Any) -> Any:
        onerror = kwargs.get("onerror")
        if callable(onerror):
            onerror(PermissionError(13, "denied"))
        yield from real_walk(top, **kwargs)

    monkeypatch.setattr(std_os, "walk", walk_with_error)
    report = dry_run_note_chunks(root)
    assert report["schema"] == DRY_RUN_SCHEMA
    assert report["files"]["errors"] == 1
    assert report["reason_codes"]["unreadable"] == 1
