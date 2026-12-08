from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.notes.index import HashEmbeddingProvider


class _AdmissionEmbedder(HashEmbeddingProvider):
    def __init__(self) -> None:
        super().__init__(dimension=3)

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        return [
            [1.0, 0.0, 0.0] if role == "query" or "hidden marker" in text
            else [0.8, 0.6, 0.0] if "first marker" in text
            else [0.6, 0.0, 0.8] if "second marker" in text
            else [0.0, 1.0, 0.0]
            for text in texts
        ]


@pytest.mark.parametrize("hidden_kind", ["retired", "unconfirmed", "private"])
@pytest.mark.parametrize("query", ["迁移", "Calibrator Telescope 迁移"])
@pytest.mark.parametrize("mode", ["fallback", "entity", "hybrid", "vector"])
def test_short_cjk_hybrid_scores_use_only_admitted_memories(
    tmp_path: Path, hidden_kind: str, query: str, mode: str,
) -> None:
    def search(root: Path, *, with_hidden: bool) -> list[tuple[str, float]]:
        vault = Repository(root)
        vault.init()
        for memory_id, body in (
            ("visible-a", "Calibrator 迁移 first marker"),
            ("visible-b", "Telescope 迁移 second marker extra text"),
            ("other-a", "synthetic neutral text"),
            ("other-b", "synthetic neutral text"),
            ("other-c", "synthetic neutral text"),
        ):
            vault.add(memory_id, body, memory_id=memory_id, privacy="public",
                      tags=["status:confirmed"])
        if with_hidden:
            tags = {
                "retired": ["lifecycle:retired", "status:confirmed"],
                "unconfirmed": ["status:unconfirmed"],
                "private": ["status:confirmed"],
            }[hidden_kind]
            for number in range(7):
                memory_id = f"hidden-{number}"
                vault.add(
                    memory_id, "Calibrator 迁移 hidden marker", memory_id=memory_id,
                    privacy="local-private" if hidden_kind == "private" else "public", tags=tags,
                )

        def admit(memory_id: str) -> bool:
            document = vault.get(memory_id)
            return document.privacy == "public" and not {
                "lifecycle:retired", "status:unconfirmed",
            }.intersection(document.tags)

        retriever = MemoryHybridRetriever(
            vault, embedder=_AdmissionEmbedder() if mode in {"hybrid", "vector"} else None,
            entity_enabled=mode == "entity", candidates=2 if mode == "entity" else 50,
            record_access=False, autowarm=False,
        )
        retriever.rebuild()
        result = retriever.search(
            query, mode="vector" if mode == "vector" else "hybrid", limit=10, cjk_admit=admit,
        )
        expected_mode = "fts" if mode in {"fallback", "entity"} else mode
        assert result["mode"] == expected_mode, result["errors"]
        assert all(admit(item["id"]) for item in result["results"])
        return [(item["id"], item["score"]) for item in result["results"]]

    clean = search(tmp_path / "clean", with_hidden=False)
    assert {name for name, _ in clean} >= {"visible-a", "visible-b"}
    assert search(tmp_path / "extra", with_hidden=True) == clean


def test_short_cjk_candidate_depth_uses_only_admitted_note_count(tmp_path: Path) -> None:
    def search(root: Path, *, with_hidden: bool) -> list[tuple[str, float]]:
        vault = Repository(root)
        vault.init()
        headings = "\n\n".join(f"## Section {index}\n\n迁移" for index in range(12))
        vault.add("A", headings, memory_id="visible-a", privacy="public")
        vault.add("B", "迁移", memory_id="visible-b", privacy="public")
        if with_hidden:
            for index in range(16):
                vault.add("Hidden", "迁移", memory_id=f"hidden-{index}", privacy="local-private")
        retriever = MemoryHybridRetriever(vault, candidates=2, record_access=False, autowarm=False)
        retriever.rebuild()
        result = retriever.search(
            "迁移", limit=2, cjk_admit=lambda memory_id: vault.get(memory_id).privacy == "public",
        )
        return [(item["id"], item["score"]) for item in result["results"]]

    clean = search(tmp_path / "clean", with_hidden=False)
    assert [item[0] for item in clean] == ["visible-a"]
    assert search(tmp_path / "extra", with_hidden=True) == clean
