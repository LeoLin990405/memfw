"""Bounded, level-by-level search of one validated PageIndex tree."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ._ports import ProviderUnavailable, render_tag_data
from .prompt import parse_tree_search_reply
from .tree import node_ref, parse_source

WALK_TASK = "pageindex_tree_walk"
Node = Mapping[str, Any]


class NodeScorer(Protocol):
    def score(
        self, query: str, siblings: Sequence[Node], *, depth: int, path: tuple[str, ...]
    ) -> Sequence[tuple[str, float]]: ...


class TitleScorer:
    def score(
        self, query: str, siblings: Sequence[Node], *, depth: int, path: tuple[str, ...]
    ) -> list[tuple[str, float]]:
        from .provider import _node_score, terms

        wanted = terms(query)
        return [(node["node_id"], _node_score(wanted, node)) for node in siblings]


def can_send(backend: Any, tree: Node) -> bool:
    return getattr(backend, "local", False) is True or tree.get("privacy") in ("shared", "public")


class ModelScorer:
    """One request per level. Only the current headings and optional summaries leave.

    The backend returns {"scores": {"0001": 0.8, ...}} with scores in [0, 1]
    comparable across levels. Ranked node_ids replies also work, using reciprocal rank.
    The provider supplies its shared, budgeted runner.
    """

    def __init__(
        self,
        backend: Any,
        *,
        cloud: bool = False,
        max_prompt_tokens: int = 8000,
        max_tokens: int = 256,
        run: Callable[[str, dict[str, Any], int], str] | None = None,
    ) -> None:
        self.backend = backend
        self.cloud = cloud
        self.max_prompt_tokens = max_prompt_tokens
        self.max_tokens = max_tokens
        self.run = run

    def score(
        self, query: str, siblings: Sequence[Node], *, depth: int, path: tuple[str, ...]
    ) -> list[tuple[str, float]]:
        from .provider import estimate_tokens

        if getattr(self.backend, "local", False) is not True and not self.cloud:
            raise ProviderUnavailable("cloud_not_allowed")
        nodes = [
            {
                "id": node["node_id"],
                "title": node["title"],
                "path": node.get("path", path),
                **({"summary": node["summary"]} if "summary" in node else {}),
            }
            for node in siblings
        ]
        data = {"query": query, "depth": depth, "nodes": nodes}
        tokens = estimate_tokens(render_tag_data(data))
        if tokens > self.max_prompt_tokens:
            raise ProviderUnavailable("prompt_too_large")
        if self.run is None:
            reply = self.backend.run(WALK_TASK, data, max_tokens=self.max_tokens)
            text = getattr(reply, "text", None)
        else:
            text = self.run(WALK_TASK, data, tokens)
        try:
            value = json.loads(text)
        except (TypeError, ValueError, RecursionError):
            raise ProviderUnavailable("bad_reply") from None
        known = [node["id"] for node in nodes]
        if isinstance(value, dict) and set(value) == {"scores"}:
            scores = value["scores"]
            if not isinstance(scores, dict) or any(
                type(v) not in (int, float) or not 0 <= v <= 1 for v in scores.values()
            ):
                raise ProviderUnavailable("bad_reply")
            return [(key, float(scores[key])) for key in known if key in scores]
        ids = parse_tree_search_reply(text, known, limit=len(known))
        if ids is None:
            raise ProviderUnavailable("bad_reply")
        return [(key, 1.0 / rank) for rank, key in enumerate(ids, 1)]


@dataclass(frozen=True)
class WalkHit:
    node_id: str
    ref: str
    heading_path: tuple[str, ...]
    score: float
    line_num: int | None
    page_range: tuple[int, int] | None


@dataclass(frozen=True)
class _Branch:
    node: Node
    path: tuple[str, ...]
    score: float


def walk_tree(
    tree: Node,
    query: str,
    scorer: NodeScorer,
    *,
    beam: int = 3,
    max_depth: int = 6,
    max_scored: int = 200,
    min_score: float = 0.0,
) -> list[WalkHit]:
    """Search at most max_depth levels, counting roots as the first level.

    Zero overlap may lead to a matching descendant, but is not itself a hit.
    Ties preserve tree order. A spent node budget stops at the last scored node.
    """
    if min(beam, max_depth, max_scored) < 1 or not query.strip():
        return []
    source = parse_source(tree["source"])
    hits: list[WalkHit] = []

    def emit(branch: _Branch) -> None:
        if branch.score <= 0 or branch.score < min_score:
            return
        node = branch.node
        ref = node_ref(source, node)
        if ref is None:
            return
        pages = None
        if source.media == "pdf":
            pages = (node["start_index"], node["end_index"])
        hits.append(
            WalkHit(node["node_id"], ref, branch.path, branch.score, node.get("line_num"), pages)
        )

    # A synthetic parent makes the roots compete in the same beam as later levels.
    parents = [_Branch({"nodes": tree["structure"]}, (), -math.inf)]
    remaining = max_scored
    for depth in range(max_depth):
        groups: list[tuple[_Branch, Sequence[Node]]] = []
        for parent in parents:
            children = parent.node.get("nodes", ())[:remaining]
            if not children:
                emit(parent)
                continue
            remaining -= len(children)
            groups.append((parent, children))
        if not groups:
            break

        scores: dict[str, float] = {}
        if isinstance(scorer, ModelScorer):
            if not can_send(scorer.backend, tree):
                return []
            # Keep each parent path when batching several sibling groups in one call.
            level = [dict(node, path=p.path) for p, nodes in groups for node in nodes]
            scores.update(scorer.score(query, level, depth=depth, path=()))
        else:
            for parent, children in groups:
                scores.update(scorer.score(query, children, depth=depth, path=parent.path))

        candidates: list[_Branch] = []
        for parent, children in groups:
            branches = [
                _Branch(node, (*parent.path, node["title"]), scores[node["node_id"]])
                for node in children
                if node["node_id"] in scores and math.isfinite(scores[node["node_id"]])
            ]
            if not branches or max(child.score for child in branches) < parent.score:
                emit(parent)
            else:
                candidates.extend(child for child in branches if child.score >= min_score)
        parents = sorted(candidates, key=lambda branch: -branch.score)[:beam]
        if not parents:
            break
        if not remaining or depth + 1 == max_depth:
            for parent in parents:
                emit(parent)
            break
    return sorted(hits, key=lambda hit: -hit.score)
