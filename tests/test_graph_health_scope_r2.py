"""End-to-end regressions for graph health's CLI scope and error boundary."""

from __future__ import annotations

import json
from pathlib import Path

from memfw.core.repository import Repository
from memfw.ports.fts import FTS_TERM_FALLBACK_ENV
from tests.test_graph_health_cli import _build_both_projections, _invoke, _run_subprocess


def test_health_matches_search_caller_scope(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add(
        "scopefixture",
        "alpha",
        memory_id="m-a",
        tenant="team",
        source="source-allowed",
        privacy="public",
    )
    repo.add(
        "scopefixture",
        "beta",
        memory_id="m-b",
        tenant="team",
        source="source-excluded",
        privacy="public",
        related=["m-a"],
        evidence=["m-a"],
    )
    repo.add(
        "scopefixture",
        "private",
        memory_id="m-private",
        tenant="team",
        source="source-allowed",
        privacy="local-private",
    )
    repo.add(
        "scopefixture",
        "other tenant",
        memory_id="m-other-tenant",
        tenant="different-team",
        source="source-allowed",
        privacy="public",
    )
    root_args = ["--root", str(repo.root)]
    related_db = tmp_path / "related.db"
    _build_both_projections(repo.root, related_db, home=home)
    health_args = ["graph", "health", "--json", *root_args, "--related-db", str(related_db)]
    env = {"MEMFW_TENANT": "team", "MEMFW_MCP_CLEARANCE": " PUBLIC ", "MEMFW_APP": ""}
    unrestricted = _invoke(health_args, home=home, env={**env, "MEMFW_ALLOWED_SOURCES": " , "})
    assert unrestricted.exit_code == 0, unrestricted.output
    broader_graphs = json.loads(unrestricted.stdout)["graphs"]
    for graph in broader_graphs.values():
        assert graph["nodes"] == 2
        assert graph["edges"] > 0

    restricted_env = {**env, "MEMFW_ALLOWED_SOURCES": " source-allowed, , SOURCE-EXCLUDED "}
    search = _invoke(
        ["search", "scopefixture", "--json", *root_args], home=home, env=restricted_env
    )
    assert search.exit_code == 0, search.output
    search_ids = {row["id"] for row in json.loads(search.stdout)["results"]}
    assert search_ids == {"m-a"}
    report = _invoke(health_args, home=home, env=restricted_env)
    assert report.exit_code == 0, report.output
    payload = json.loads(report.stdout)
    assert payload["scope"] == {"tenant": "team", "clearance": ["public"]}
    for graph in payload["graphs"].values():
        assert graph["nodes"] == len(search_ids)
        assert graph["edges"] == 0
        assert graph["top_in_degree"] == []
    for excluded in ("m-b", "m-private", "m-other-tenant", "source-allowed", "SOURCE-EXCLUDED"):
        assert excluded not in report.output


def test_health_ignores_unrelated_runtime_settings(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = Repository(tmp_path / "vault")
    repo.init()
    _build_both_projections(repo.root, tmp_path / "related.db", home=home)
    result = _invoke(
        ["graph", "health", "--root", str(repo.root), "--related-db", str(tmp_path / "related.db")],
        home=home,
        env={FTS_TERM_FALLBACK_ENV: "invalid-for-search", "MEMFW_ALLOWED_SOURCES": ""},
    )
    assert result.exit_code == 0, result.output
    assert result.stderr == ""


def test_health_looped_vault_root_is_redacted_in_subprocess(tmp_path: Path) -> None:
    loop = tmp_path / "graph-health-path-marker"
    loop.symlink_to(loop.name)
    proc = _run_subprocess(
        ["graph", "health", "--json", "--root", str(loop)],
        home=tmp_path / "home",
        cwd=tmp_path,
    )
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr == "error: graph_health_failed\n"
