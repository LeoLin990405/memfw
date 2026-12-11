"""fix-cjk-short-term-scoring r5, minimax r3 Q10: the joint candidates are read in section-id order.

The candidate query of ``cjk_scoring.joint_search`` had no ``ORDER BY``: its
rows came in SQLite's scan order, so "ties go to the lower section id" rested
on the plan. It now orders by ``s.id``. ``PRAGMA reverse_unordered_selects``
reverses every unordered SELECT, which is how these tests show the order no
longer depends on the scan. Synthetic notes only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from memfw.notes import NotesIndex, cjk_scoring

FILLER = "synthetic filler words describe nothing relevant at all here"


def _index(tmp_path: Path) -> NotesIndex:
    vault = tmp_path / "vault"
    vault.mkdir()
    for number in range(1, 6):  # five identical sections: every score ties
        (vault / f"m{number}.md").write_text(
            f"# Note m\n\n备份 scheduler {FILLER}\n", encoding="utf-8"
        )
    (vault / "zz.md").write_text(f"# Note zz\n\n{FILLER} unrelated\n", encoding="utf-8")
    index = NotesIndex(tmp_path / "idx.sqlite", cjk_short_scoring="bm25")
    index.index(vault)
    if index.fts_tokenizer != "trigram":
        pytest.skip("SQLite FTS5 trigram unavailable")
    return index


@pytest.mark.parametrize("query", ["备份", "备份 scheduler"])  # short only; long OR short
def test_ties_go_to_the_lower_section_id_whatever_the_scan_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    index = _index(tmp_path)
    seen: list[list[int]] = []
    original = cjk_scoring.bm25_rank

    def spy(rows: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append([row[0] for row in rows])
        return original(rows, *args, **kwargs)

    monkeypatch.setattr(cjk_scoring, "bm25_rank", spy)
    results = []
    for reverse in ("OFF", "ON"):
        with index._connect() as connection:
            connection.execute(f"PRAGMA reverse_unordered_selects={reverse}")
            results.append(index._fts_search(connection, query, 10))

    plain, reversed_scan = results
    assert len(seen) == 2 and len(seen[0]) == 5
    for rows in seen:  # the candidates reach the ranking in section-id order
        assert rows == sorted(rows)
    assert seen[0] == seen[1]
    assert len({score for _, score in plain}) == 1  # a full tie
    assert [section for section, _ in plain] == sorted(seen[0])
    assert reversed_scan == plain  # identical ids, order and scores
