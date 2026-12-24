"""PageIndex walk and the location metadata shared with legacy search modes."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_pageindex import (
    PageIndexProvider,
    Settings,
    SettingsError,
    build_markdown_tree,
    factory,
    import_pageindex_tree,
    write_tree,
)
from memfw_adapter_pageindex.cli import main
from memfw_adapter_pageindex.walk import ModelScorer, TitleScorer, WalkHit, walk_tree

from memfw.ports import Candidate, ModelReply, ProviderUnavailable, RecallBudget

NOTE = "# Handbook\nBody marker\n## Sensors\n\n### Thermal drift\n"


def note(root: Path, text: str = NOTE, name: str = "guide.md", **options: str) -> dict[str, Any]:
    (root / name).write_text(text, encoding="utf-8")
    tree = build_markdown_tree(root, f"kh:{name}", **options)
    write_tree(root / "index", tree)
    return tree


def provider(root: Path, backend: Any = None, **options: Any) -> PageIndexProvider:
    settings = Settings(index_dir=str(root / "index"), **{"mode": "walk", **options})
    return PageIndexProvider(settings, backend=backend)


def search(p: PageIndexProvider, query: str = "drift") -> Sequence[Candidate]:
    return p.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)


class Backend:
    name = "fake"
    tasks = ("pageindex_tree_walk", "pageindex_tree_search")

    def __init__(self, *, local: bool = True) -> None:
        self.local = local
        self.calls: list[dict[str, Any]] = []

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
        self.calls.append(data)
        if task == "pageindex_tree_search":
            return ModelReply(text='{"node_ids": ["d1:0002", "d1:0003"]}')
        assert task == "pageindex_tree_walk"
        assert max_tokens == 256
        scores = {n["id"]: (data["depth"] + 1) / 10 for n in data["nodes"]}
        return ModelReply(text=json.dumps({"scores": scores}), tokens_in=7, tokens_out=3)


@pytest.mark.parametrize(
    ("mode", "why", "order"),
    [("titles", "title_match", [3, 2]), ("reasoning", "tree_search", [2, 3])],
)
def test_legacy_order_and_markdown_locators(
    tmp_path: Path, mode: str, why: str, order: list[int]
) -> None:
    note(tmp_path)
    assert Settings(index_dir=str(tmp_path)).mode == "reasoning"
    hits = search(provider(tmp_path, Backend(), mode=mode), "thermal drift sensors")
    titles = {2: "Sensors", 3: "Thermal%20drift"}
    locations = {2: "n0002@L3", 3: "n0003@L5"}
    assert [h.ref for h in hits] == [f"kh:guide.md#{titles[i]}" for i in order]
    assert [(h.rank, h.score) for h in hits] == [(1, 1.0), (2, 0.5)]
    assert [h.extra for h in hits] == [
        {"kind": "section", "why": why, "locator": locations[i]} for i in order
    ]


def test_third_level_through_unmatched_ancestors(tmp_path: Path) -> None:
    tree = note(tmp_path)
    assert walk_tree(tree, "drift", TitleScorer()) == [
        WalkHit(
            "0003",
            "kh:guide.md#Thermal%20drift",
            ("Handbook", "Sensors", "Thermal drift"),
            1.0,
            5,
            None,
        )
    ]
    (hit,) = search(provider(tmp_path))
    assert hit.ref_kind == "path" and hit.ref == "kh:guide.md#Thermal%20drift"
    assert hit.extra == {"kind": "section", "why": "walk", "locator": "n0003@L5"}
    assert search(provider(tmp_path, walk_max_depth=2)) == []
    assert search(provider(tmp_path), "absent") == []


def test_lower_children_stop_but_equal_scores_descend(tmp_path: Path) -> None:
    tree = note(tmp_path, "# Drift checks\n## Drift\n### Drift checks detail\n")
    (hit,) = walk_tree(tree, "drift checks", TitleScorer())
    assert hit.node_id == "0001"
    (hit,) = walk_tree(tree, "drift", TitleScorer())
    assert hit.node_id == "0003"
    assert walk_tree(tree, "drift", TitleScorer(), min_score=2) == []


class CountingScorer:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def score(
        self,
        query: str,
        siblings: Sequence[Mapping[str, Any]],
        *,
        depth: int,
        path: tuple[str, ...],
    ) -> list[tuple[str, float]]:
        assert depth == len(path)
        self.seen.extend(n["node_id"] for n in siblings)
        return [(n["node_id"], 1.0) for n in siblings]


def test_beam_is_global_and_budget_caps_inputs(tmp_path: Path) -> None:
    tree = note(tmp_path, "# A\n## A1\n## A2\n# B\n## B1\n## B2\n# C\n## C1\n")
    scorer = CountingScorer()
    hits = walk_tree(tree, "term", scorer, beam=2)
    assert scorer.seen == ["0001", "0004", "0007", "0002", "0003", "0005", "0006"]
    assert [h.node_id for h in hits] == ["0002", "0003"]
    scorer = CountingScorer()
    walk_tree(tree, "term", scorer, beam=2, max_scored=4)
    assert scorer.seen == ["0001", "0004", "0007", "0002"]
    assert walk_tree(tree, "term", scorer, max_scored=0) == []
    assert len(scorer.seen) == 4


def test_documents_ranked_after_tenant_and_producer_checks(tmp_path: Path) -> None:
    note(tmp_path, "# Drift\n")
    note(tmp_path, "# Drift sensor\n", "best.md")
    note(tmp_path, "# Drift sensor checks\n", "other.md", tenant="other")
    tree = note(tmp_path, "# Drift sensor checks\n", "third.md")
    tree["producer"]["tool"] = "external"
    write_tree(tmp_path / "index", tree)
    (hit,) = search(provider(tmp_path, max_documents=1), "sensor drift checks")
    assert hit.ref == "kh:best.md#Drift%20sensor"


def test_pdf_keeps_page_and_walk_requires_explicit_producer(tmp_path: Path) -> None:
    tree = import_pageindex_tree(
        {"structure": [{"title": "Drift", "start_index": 3, "end_index": 5}]},
        "kh:p.pdf",
        pages=5,
        source_sha256="ab" * 32,
    )
    write_tree(tmp_path / "index", tree)
    assert search(provider(tmp_path)) == []
    assert walk_tree(tree, "drift", TitleScorer())[0].page_range == (3, 5)
    for p in (
        provider(tmp_path, mode="titles"),
        provider(tmp_path, accept_producers=["pageindex"]),
    ):
        (hit,) = search(p)
        assert hit.ref == "kh:p.pdf#page=3"
        assert hit.extra["page"] == 3 and "locator" not in hit.extra


def test_private_tree_never_reaches_remote_even_with_cloud(tmp_path: Path) -> None:
    tree = note(tmp_path)
    remote = Backend(local=False)
    p = provider(tmp_path, remote, walk_scorer="model", cloud=True, max_documents=1)
    assert p.available().available
    assert search(p) == []
    assert walk_tree(tree, "drift", ModelScorer(remote, cloud=True)) == []
    assert len(remote.calls) == p.calls == 0
    note(tmp_path, "# Public\n", "public.md", privacy="shared")
    (hit,) = search(p)
    assert hit.ref == "kh:public.md#Public"
    assert len(remote.calls) == p.calls == 1
    assert "Handbook" not in json.dumps(remote.calls)


def test_model_batches_each_level_and_accounts_usage(tmp_path: Path) -> None:
    note(tmp_path, "# One\n## First\n# Two\n## Second\nBody marker\n")
    backend = Backend()
    p = provider(tmp_path, backend, walk_scorer="model")
    assert [h.ref for h in search(p)] == ["kh:guide.md#First", "kh:guide.md#Second"]
    assert [c["depth"] for c in backend.calls] == [0, 1]
    assert [n["path"] for n in backend.calls[1]["nodes"]] == [("One",), ("Two",)]
    assert "First" not in json.dumps(backend.calls[0])
    assert "Body marker" not in json.dumps(backend.calls)
    assert p.usage() == {"calls": 2, "tokens": 20, "stopped": ""}


def test_budget_falls_back_to_titles_and_never_overspends(tmp_path: Path) -> None:
    note(tmp_path)
    backend = Backend()
    p = provider(tmp_path, backend, walk_scorer="model", max_calls=1)
    for _ in range(2):
        assert search(p)[0].ref == "kh:guide.md#Thermal%20drift"
    assert len(backend.calls) == 1 and p.usage()["stopped"] == "calls"
    assert p.usage()["degraded"] == "budget_spent"
    tiny = provider(tmp_path, backend, walk_scorer="model", max_run_tokens=1)
    assert search(tiny) and tiny.calls == 0 and tiny.stopped == "tokens"


def test_walk_factory_and_model_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    note(tmp_path)
    remote = Backend(local=False)
    monkeypatch.setattr("memfw_adapter_pageindex.provider.load_backend", lambda *_: remote)
    p = factory(
        dict(
            index_dir=str(tmp_path / "index"),
            mode="walk",
            walk_scorer="model",
            backend="example:factory",
        )
    )
    assert p.available().reason == "cloud_not_allowed"
    remote.local = True
    remote.tasks = ("pageindex_tree_search",)
    with pytest.raises(ProviderUnavailable, match="backend_task_unsupported"):
        search(p)
    assert not remote.calls


@pytest.mark.parametrize(
    "bad",
    [
        {"walk_beam": True},
        {"walk_max_depth": 0},
        {"walk_scorer": "bad"},
        {"accept_producers": "pageindex"},
        {"accept_producers": [None]},
    ],
)
def test_invalid_walk_settings(tmp_path: Path, bad: dict[str, Any]) -> None:
    with pytest.raises(SettingsError):
        provider(tmp_path, **bad)


def test_debug_cli_prints_walk_hits(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    note(tmp_path)
    args = ["walk", "drift", "--index-dir", str(tmp_path / "index"), "--beam", "1", "--json"]
    assert main(args) == 0
    (hit,) = json.loads(capsys.readouterr().out)
    assert hit["heading_path"] == ["Handbook", "Sensors", "Thermal drift"]
    assert hit["line_num"] == 5 and hit["page_range"] is None


def test_ranked_reply_ignores_unknown_ids_and_repeats(tmp_path: Path) -> None:
    tree = note(tmp_path, "# One\n# Two\n")
    backend = Backend()
    scorer = ModelScorer(backend, run=lambda *_: '{"node_ids":["9999","0002","0002","0001"]}')
    hits = walk_tree(tree, "example", scorer, beam=1)
    assert [h.node_id for h in hits] == ["0002"]


@pytest.mark.parametrize("reply", ["bad", '{"scores":{"0001":true}}', '{"scores":{"0001":NaN}}'])
def test_invalid_scores_fail_closed(tmp_path: Path, reply: str) -> None:
    tree = note(tmp_path)
    with pytest.raises(ProviderUnavailable, match="bad_reply"):
        walk_tree(tree, "drift", ModelScorer(Backend(), run=lambda *_: reply))


def test_oversized_locator_does_not_truncate_the_line_or_drop_hit(tmp_path: Path) -> None:
    tree = note(tmp_path, "# Drift\n")
    tree["structure"][0]["line_num"] = 10**64
    write_tree(tmp_path / "index", tree)
    (hit,) = search(provider(tmp_path))
    assert hit.ref == "kh:guide.md#Drift" and "locator" not in hit.extra
