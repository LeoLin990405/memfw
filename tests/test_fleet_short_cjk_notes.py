from __future__ import annotations

from pathlib import Path

import pytest

from memfw.mcp.server import Gateway
from memfw.notes.index import NotesIndex
from tests.test_wire_fleet_notes_gateway import _call_tool, _init_vault


@pytest.mark.parametrize("tool", ["recall", "notes_search"])
@pytest.mark.parametrize("query", ["迁移", "迁移 Calibrator"])
def test_local_fleet_notes_admit_cjk_corpus_before_rank_and_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tool: str, query: str,
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    index_path = tmp_path / "notes.sqlite3"
    vault = _init_vault(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_allow_local": True},
        "runtime": {"recall": {"notes": {"root": str(notes), "index": str(index_path)}}},
    })
    gateway = Gateway(vault, app="codex", fleet_compat=True, clearance="public")

    def write_note(name: str, privacy: str) -> None:
        (notes / name).write_text(
            f"---\nprivacy: {privacy}\n---\n# 迁移 Calibrator\n\n迁移 Calibrator.\n",
            encoding="utf-8",
        )

    def page() -> list[tuple[str, float]]:
        index_path.unlink(missing_ok=True)
        NotesIndex(index_path).index(notes)
        args = {"query": query}
        if tool == "notes_search":
            args.update({"source": "local", "mode": "fts"})
        payload, failed = _call_tool(gateway, tool, args, capsys=capsys)
        assert not failed
        return [(row["path"], row["score"]) for row in payload["results"]]

    write_note("z-public.md", "public")
    before = page()
    assert [path for path, _ in before] == ["z-public.md"]
    for index in range(52):
        write_note(f"a-{index:03d}.md", "local-private")
    assert page() == before
