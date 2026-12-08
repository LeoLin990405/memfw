"""fix-cjk-short-term-scoring: CJK short terms join one BM25 score on a trigram notes index.

Developer regressions (the acceptance suite is written separately). Every
vault and note here is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import fts_terms, readonly
from memfw.mcp.server import Gateway
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes import NotesIndex, cjk_scoring
from memfw.notes import index as notes_index_module
from memfw.runtime import build_runtime, resolve_settings
from tests.test_wire_fleet_notes_gateway import _call_tool, _rpc

FILLER = "synthetic filler words describe nothing relevant at all here"
QUERY = "备份迁移 scheduler"


def _write_notes(root: Path, notes: dict[str, str]) -> None:
    for name, body in notes.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Note {path.stem}\n\n{body}\n", encoding="utf-8")


def _scenario_notes() -> dict[str, str]:
    notes = {
        "a.md": f"迁移 计划 迁移 步骤 迁移 备份 {FILLER}",
        "b.md": f"scheduler {FILLER} extra padding text",
    }
    for number in range(6):
        notes[f"c{number}.md"] = f"备份 {FILLER} padding {number}"
    notes["zz.md"] = f"{FILLER} unrelated"
    return notes


def _index(tmp_path: Path, notes: dict[str, str], *, scoring: str, name: str = "idx") -> NotesIndex:
    vault = tmp_path / f"{name}-vault"
    if not vault.exists():
        vault.mkdir()
        _write_notes(vault, notes)
    built = NotesIndex(tmp_path / f"{name}.sqlite", cjk_short_scoring=scoring)
    if not (tmp_path / f"{name}.sqlite").exists():
        built.index(vault)
    if built.fts_tokenizer != "trigram":
        pytest.skip("SQLite FTS5 trigram unavailable")
    return built


def _paths(index: NotesIndex, query: str, **kwargs: Any) -> list[tuple[str, float]]:
    return [(hit.path, hit.score) for hit in index.search(query, mode="fts", **kwargs)]


# --- the setting -----------------------------------------------------------


@pytest.mark.parametrize("value", ["off", "bm25"])
def test_setting_accepts_the_two_values(value: str) -> None:
    assert cjk_scoring.validate_cjk_short_scoring(value) == value


@pytest.mark.parametrize("value", [True, False, "BM25x", "BM25", " bm25", "", 1, None, {}, []])
def test_setting_rejects_anything_else(value: object) -> None:
    with pytest.raises(ValueError, match=r"search\.fts\.cjk_short_scoring must be 'off' or 'bm25'"):
        cjk_scoring.validate_cjk_short_scoring(value)


def test_config_reader_walks_search_fts() -> None:
    read = cjk_scoring.config_cjk_short_scoring
    assert read(None) is None
    assert read({}) is None
    assert read({"search": {}}) is None
    assert read({"search": {"fts": {}}}) is None
    assert read({"search": {"fts": {"cjk_short_scoring": "bm25"}}}) == "bm25"
    for bad in ({"search": []}, {"search": {"fts": "x"}},
                {"search": {"fts": {"cjk_short_scoring": None}}}):
        with pytest.raises(ValueError):
            read(bad)


def test_env_reader() -> None:
    env = cjk_scoring.env_cjk_short_scoring
    assert env({}) is None
    assert env({cjk_scoring.CJK_SHORT_SCORING_ENV: ""}) is None
    assert env({cjk_scoring.CJK_SHORT_SCORING_ENV: "bm25"}) == "bm25"
    with pytest.raises(ValueError):
        env({cjk_scoring.CJK_SHORT_SCORING_ENV: "on"})


def test_notes_index_rejects_bad_value(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        NotesIndex(tmp_path / "x.sqlite", cjk_short_scoring="yes")


def test_has_cjk_matches_readonly() -> None:
    for text in ("迁移", "AI", "ä", "数据 AI", "かな", "한국", "㐀", "豈", ""):
        assert fts_terms.has_cjk(text) == readonly.has_cjk(text)


# --- ranking ----------------------------------------------------------------


def test_short_only_memory_ranks_first_with_bm25(tmp_path: Path) -> None:
    off = _index(tmp_path, _scenario_notes(), scoring="off")
    on = _index(tmp_path, _scenario_notes(), scoring="bm25")
    off_paths = [path for path, _ in _paths(off, QUERY, limit=20)]
    on_paths = [path for path, _ in _paths(on, QUERY, limit=20)]
    assert off_paths.index("b.md") < off_paths.index("a.md")
    assert on_paths[0] == "a.md"
    # Same candidates, different order.
    assert set(off_paths) == set(on_paths)
    assert "zz.md" not in on_paths


def test_ties_are_broken_by_section_id_and_repeatable(tmp_path: Path) -> None:
    notes = {"m1.md": f"备份 {FILLER}", "m2.md": f"备份 {FILLER}", "m3.md": f"备份 {FILLER}"}
    on = _index(tmp_path, notes, scoring="bm25")
    with on._connect() as connection:
        first = on._fts_search(connection, "备份", 10)
        second = on._fts_search(connection, "备份", 10)
    assert first == second
    assert [section for section, _ in first] == sorted(section for section, _ in first)
    assert len({score for _, score in first}) == 1


@pytest.mark.parametrize(
    "query",
    [
        "AI tooling",
        "scheduler AI",
        "café résumé",
        "scheduler AND padding",
        "schedul*",
        "NOT scheduler",
        '"scheduler"',
        "scheduler, padding!",
        "机器学习模型",  # only long Chinese terms after jieba
        '"备份"',  # quoted phrase: never the joint path
        "备份迁移",  # long run; its short pieces have CJK -> joint (control below)
    ],
)
def test_non_cjk_short_queries_are_unchanged(tmp_path: Path, query: str) -> None:
    notes = _scenario_notes() | {
        "ai.md": "New AI tooling for the scheduler",
        "ml.md": "机器学习模型 训练 记录",
        "fr.md": "café résumé notes",
    }
    off = _index(tmp_path, notes, scoring="off")
    on = _index(tmp_path, notes, scoring="bm25")
    with off._connect() as connection:
        expected = off._fts_search(connection, query, 50)
    with on._connect() as connection:
        actual = on._fts_search(connection, query, 50)
    terms = on._fts_terms(query)
    _, short = fts_terms.split_short_terms(terms, "trigram")
    quoted = query.startswith('"') and query.endswith('"')
    if quoted or not any(fts_terms.has_cjk(term) for term in short):
        assert actual == expected
    else:
        assert {row for row, _ in actual} == {row for row, _ in expected}


def test_unicode61_index_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notes_index_module, "_supports_trigram", lambda: False)
    vault = tmp_path / "vault"
    vault.mkdir()
    _write_notes(vault, _scenario_notes())
    off = NotesIndex(tmp_path / "u.sqlite", cjk_short_scoring="off")
    off.index(vault)
    assert off.fts_tokenizer == "unicode61"
    on = NotesIndex(tmp_path / "u.sqlite", cjk_short_scoring="bm25")
    assert _paths(on, QUERY, limit=20) == _paths(off, QUERY, limit=20)


def test_hidden_sections_do_not_change_visible_scores(tmp_path: Path) -> None:
    visible = {f"vis/{name}": body for name, body in _scenario_notes().items()}
    hidden = {f"hid/h{number}.md": f"迁移 备份 scheduler {FILLER}" for number in range(9)}
    alone = _index(tmp_path, visible, scoring="bm25", name="alone")
    mixed = _index(tmp_path, visible | hidden, scoring="bm25", name="mixed")

    def raw(index: NotesIndex) -> list[tuple[str, float]]:
        with index._connect() as connection:
            filters = index._filters(connection, path_prefix="vis/")
            rows = index._fts_search(connection, QUERY, 50, filters)
            paths = {
                int(row[0]): str(row[1])
                for row in connection.execute(
                    "SELECT s.id, n.path FROM sections s JOIN notes n ON n.id=s.note_id"
                )
            }
        return [(paths[section], score) for section, score in rows]

    assert raw(alone) == raw(mixed)
    assert _paths(alone, QUERY, limit=20, path_admit=lambda p: p.startswith("vis/")) == _paths(
        mixed, QUERY, limit=20, path_admit=lambda p: p.startswith("vis/")
    )


def test_database_error_falls_back_and_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    off = _index(tmp_path, _scenario_notes(), scoring="off")
    on = _index(tmp_path, _scenario_notes(), scoring="bm25")
    expected = _paths(off, QUERY, limit=20)

    def broken(*_args: Any, **_kwargs: Any) -> list[tuple[int, float]]:
        raise sqlite3.OperationalError("injected")

    monkeypatch.setattr(cjk_scoring, "joint_search", broken)
    assert _paths(on, QUERY, limit=20) == expected
    assert on.cjk_short_scoring_failed is True


def test_index_file_is_not_written(tmp_path: Path) -> None:
    on = _index(tmp_path, _scenario_notes(), scoring="bm25")
    digest = hashlib.sha256(on.db_path.read_bytes()).hexdigest()
    for _ in range(5):
        _paths(on, QUERY, limit=10)
    assert hashlib.sha256(on.db_path.read_bytes()).hexdigest() == digest


def test_bm25_rank_formula() -> None:
    rows = [(1, "", "迁移迁移", ""), (2, "", "AI ai 迁移", "")]
    ranked = cjk_scoring.bm25_rank(rows, ["迁移", "AI"], total=4, average_length=6.0, limit=5)
    import math

    def part(tf: int, df: int, dl: int) -> float:
        idf = math.log(1 + (4 - df + 0.5) / (df + 0.5))
        return idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * dl / 6.0))

    score_1 = part(2, 2, 4 + 2)
    score_2 = part(1, 2, 8 + 2) + part(2, 1, 8 + 2)
    assert ranked == sorted([(1, -score_1), (2, -score_2)], key=lambda item: (item[1], item[0]))


# --- runtime / MCP ------------------------------------------------------------


def _vault(tmp_path: Path) -> Repository:
    repo = Repository(tmp_path.resolve() / "vault")
    repo.init()
    for memory_id, body in _scenario_notes().items():
        repo.add(f"Memory {memory_id[:-3]}", body, memory_id=memory_id[:-3], privacy="public")
    return repo


def _configure(repo: Repository, value: object) -> None:
    config = repo.read_config()
    config["search"] = {"fts": {"cjk_short_scoring": value}}
    repo.configure(config)


def _search(gateway: Gateway, capsys: pytest.CaptureFixture[str]) -> tuple[dict[str, Any], bool]:
    return _call_tool(gateway, "memory_search", {"query": QUERY, "limit": 20}, capsys=capsys)


@pytest.fixture(autouse=True)
def _no_setting_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cjk_scoring.CJK_SHORT_SCORING_ENV, raising=False)
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)


def test_mcp_env_enables_joint_scoring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _vault(tmp_path)
    off_page, off_error = _search(Gateway(repo.root), capsys)
    assert not off_error, off_page
    off_ids = [row["id"] for row in off_page["results"]]
    assert off_ids.index("b") < off_ids.index("a")
    monkeypatch.setenv(cjk_scoring.CJK_SHORT_SCORING_ENV, "bm25")
    on_page, on_error = _search(Gateway(repo.root), capsys)
    assert not on_error, on_page
    on_ids = [row["id"] for row in on_page["results"]]
    assert on_ids[0] == "a"
    assert set(on_ids) == set(off_ids)


def test_mcp_vault_yaml_matches_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _vault(tmp_path)
    _configure(repo, "bm25")
    from_yaml = _search(Gateway(repo.root), capsys)
    _configure(repo, "off")
    monkeypatch.setenv(cjk_scoring.CJK_SHORT_SCORING_ENV, "bm25")
    from_env = _search(Gateway(repo.root), capsys)
    assert json.dumps(from_yaml, sort_keys=True) == json.dumps(from_env, sort_keys=True)
    assert from_yaml[0]["results"][0]["id"] == "a"


def test_mcp_unset_equals_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _vault(tmp_path)
    unset = _search(Gateway(repo.root), capsys)
    _configure(repo, "off")
    explicit_off = _search(Gateway(repo.root), capsys)
    assert json.dumps(unset, sort_keys=True) == json.dumps(explicit_off, sort_keys=True)


@pytest.mark.parametrize("mode", ["hybrid", "fts"])
@pytest.mark.parametrize("value", [True, "BM25x"])
def test_mcp_bad_vault_yaml_value_is_a_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: object, mode: str,
) -> None:
    repo = _vault(tmp_path)
    _configure(repo, value)
    response = _rpc(Gateway(repo.root), "tools/call", {
        "name": "memory_search", "arguments": {"query": QUERY, "limit": 20, "mode": mode},
    }, capsys=capsys)
    result = response["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "search.fts.cjk_short_scoring must be 'off' or 'bm25'" in text
    assert '"results"' not in text


def test_bad_env_fails_at_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv(cjk_scoring.CJK_SHORT_SCORING_ENV, "true")
    with pytest.raises(ValueError, match="cjk_short_scoring"):
        resolve_settings()
    with pytest.raises(ValueError, match="cjk_short_scoring"):
        build_runtime(repo.root)


def test_runtime_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _vault(tmp_path)
    assert build_runtime(repo.root).cjk_short_scoring(repo) == "off"
    _configure(repo, "bm25")
    assert build_runtime(repo.root).cjk_short_scoring(repo) == "bm25"
    monkeypatch.setenv(cjk_scoring.CJK_SHORT_SCORING_ENV, "off")
    assert build_runtime(repo.root).cjk_short_scoring(repo) == "off"
    assert build_runtime(repo.root, cjk_short_scoring="bm25").cjk_short_scoring(repo) == "bm25"


def test_retriever_reports_failure_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _vault(tmp_path)
    expected = MemoryHybridRetriever(repo, cjk_short_scoring="off").search(QUERY, limit=20)

    def broken(*_args: Any, **_kwargs: Any) -> list[tuple[int, float]]:
        raise sqlite3.OperationalError("injected")

    monkeypatch.setattr(cjk_scoring, "joint_search", broken)
    result = MemoryHybridRetriever(repo, cjk_short_scoring="bm25").search(QUERY, limit=20)
    assert [row["id"] for row in result["results"]] == [
        row["id"] for row in expected["results"]
    ]
    assert result["errors"] == [*expected["errors"], cjk_scoring.CJK_SHORT_SCORING_FAILED]
