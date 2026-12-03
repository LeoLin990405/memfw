"""End-to-end CLI tests for ``memfw graph health --json`` (D4)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.edges import projection_path

TERMINAL_ENV = {
    "NO_COLOR": "1",
    "FORCE_COLOR": None,
    "TERM": "dumb",
    "COLUMNS": "200",
    "_TYPER_FORCE_DISABLE_TERMINAL": "1",
}


def _clean_env(
    home: Path,
    *,
    extra: dict[str, str | None] | None = None,
) -> dict[str, str | None]:
    env: dict[str, str | None] = {
        **TERMINAL_ENV,
        "HOME": str(home),
        "MEMFW_TENANT": None,
        "MEMFW_MCP_CLEARANCE": None,
    }
    if extra:
        env.update(extra)
    return env


def _invoke(
    args: list[str],
    *,
    home: Path,
    env: dict[str, str | None] | None = None,
) -> Any:
    runner = CliRunner(env=_clean_env(home, extra=env))
    return runner.invoke(app, args)


def _run_subprocess(
    args: list[str],
    *,
    home: Path,
    cwd: Path,
    env: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    memfw_bin = Path(sys.executable).parent / "memfw"
    proc_env = dict(os.environ)
    # Silence third-party SyntaxWarning (jieba on Python 3.14) so stderr assertions
    # isolate memfw's own output cleanly.
    proc_env["PYTHONWARNINGS"] = "ignore::SyntaxWarning"
    for key, value in _clean_env(home, extra=env).items():
        if value is None:
            proc_env.pop(key, None)
        else:
            proc_env[key] = value
    return subprocess.run(
        [str(memfw_bin), *args],
        cwd=str(cwd),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _utc_iso_from_mtime(path: Path) -> str:
    return (
        datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _snapshot_dir(root: Path) -> dict[str, tuple[str, int, int]]:
    """Return relative-path -> (sha256_or_dir, mode, mtime_ns) for every entry."""
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, int, int]] = {}
    for current, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        cur_path = Path(current)
        rel_dir = cur_path.relative_to(root).as_posix()
        st_dir = cur_path.lstat()
        snap[f"dir:{rel_dir}"] = ("<dir>", st_dir.st_mode, st_dir.st_mtime_ns)
        for name in files:
            fpath = cur_path / name
            rel = fpath.relative_to(root).as_posix()
            st = fpath.lstat()
            digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
            snap[f"file:{rel}"] = (digest, st.st_mode, st.st_mtime_ns)
    return snap


def _build_known_answer_vault(
    root: Path,
    *,
    privacy_by_id: dict[str, str] | None = None,
    title_overrides: dict[str, str] | None = None,
    body_overrides: dict[str, str] | None = None,
    extra_related_on_a: list[str] | None = None,
) -> Repository:
    """Create synthetic vault ``m-a..m-f`` with disjoint tokens so ``related`` has 0 memory edges.

    Typed edges (via ``evidence``):
        m-a -> m-b, m-a -> m-c, m-b -> m-c, m-d -> m-e
    Types:
        m-a, m-b: ``lesson``; m-c..m-f: none.
    """
    repo = Repository(root)
    repo.init()
    priv = privacy_by_id or {}
    titles = title_overrides or {}
    bodies = body_overrides or {}

    specs: list[tuple[str, str | None, list[str], list[str]]] = [
        ("m-a", "lesson", ["m-b", "m-c"], list(extra_related_on_a or [])),
        ("m-b", "lesson", ["m-c"], []),
        ("m-c", None, [], []),
        ("m-d", None, ["m-e"], []),
        ("m-e", None, [], []),
        ("m-f", None, [], []),
    ]
    # Disjoint single-token titles and bodies guarantee 0 lexical/entity/tag edges.
    words = {
        "m-a": ("alphaone", "zxqvaaa"),
        "m-b": ("betatwo", "zxqvbbb"),
        "m-c": ("gammathree", "zxqvccc"),
        "m-d": ("deltafour", "zxqvddd"),
        "m-e": ("epsilonfive", "zxqveee"),
        "m-f": ("zetasix", "zxqvfff"),
    }
    for mid, mem_type, ev, rel in specs:
        default_title, default_body = words[mid]
        kwargs: dict[str, Any] = {
            "memory_id": mid,
            "memory_type": mem_type,
            "evidence": ev or None,
            "related": rel or None,
        }
        if mid in priv:
            kwargs["privacy"] = priv[mid]
        repo.add(titles.get(mid, default_title), bodies.get(mid, default_body), **kwargs)
    return repo


def _build_both_projections(
    vault: Path,
    related_db: Path,
    *,
    home: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    rel_res = _invoke(
        ["memory-related-build", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
    )
    assert rel_res.exit_code == 0, rel_res.output
    typed_res = _invoke(["graph", "rebuild", "--root", str(vault)], home=home)
    assert typed_res.exit_code == 0, typed_res.output
    return json.loads(rel_res.stdout), json.loads(typed_res.stdout)


EXPECTED_KNOWN_ANSWER_MERGED: dict[str, Any] = {
    "nodes": 6,
    "edges": 4,
    "isolated": {"count": 1, "ratio": 0.166667},
    "in_degree": {
        "p50": 0,
        "p90": 2,
        "p99": 2,
        "max": 2,
        "histogram": {
            "0": 3,
            "1": 2,
            "2": 1,
            "3-4": 0,
            "5-8": 0,
            "9-16": 0,
            "17-32": 0,
            "33+": 0,
        },
    },
    "out_degree": {
        "p50": 0,
        "p90": 2,
        "p99": 2,
        "max": 2,
        "histogram": {
            "0": 3,
            "1": 2,
            "2": 1,
            "3-4": 0,
            "5-8": 0,
            "9-16": 0,
            "17-32": 0,
            "33+": 0,
        },
    },
    "top_in_degree": [
        {"id": "m-c", "in_degree": 2},
        {"id": "m-b", "in_degree": 1},
        {"id": "m-e", "in_degree": 1},
    ],
    "components": {"count": 3, "largest": 3, "largest_ratio": 0.5},
    "type_coverage": [
        {"type": "(none)", "nodes": 4, "with_edges": 3, "ratio": 0.75},
        {"type": "lesson", "nodes": 2, "with_edges": 2, "ratio": 1.0},
    ],
}

EXPECTED_KNOWN_ANSWER_OBSERVATIONAL: dict[str, Any] = {
    "note": "observation only, not an optimization target",
    "degree_entropy_I": 0.9206,
    "complexity_4I1mI": 0.2923,
}


# 1. Known-answer synthetic graph + observational metrics
def test_known_answer_synthetic_graph(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    _build_known_answer_vault(vault)

    rel_build, _ = _build_both_projections(vault, related_db, home=home)
    assert rel_build["edges"] == 0

    typed_db = projection_path(vault, home=home)
    res = _invoke(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
    )
    assert res.exit_code == 0, res.stderr
    assert res.stderr == ""
    payload = json.loads(res.stdout)

    assert payload["schema"] == "memfw-graph-health/1"
    assert payload["scope"] == {"tenant": "", "clearance": None}
    assert payload["projections"]["related"] == {
        "status": "ok",
        "projected_at": _utc_iso_from_mtime(related_db),
        "reason": None,
    }
    assert payload["projections"]["typed"] == {
        "status": "ok",
        "projected_at": _utc_iso_from_mtime(typed_db),
        "reason": None,
    }
    assert payload["graphs"]["related"]["nodes"] == 6
    assert payload["graphs"]["related"]["edges"] == 0
    assert payload["graphs"]["typed"] == EXPECTED_KNOWN_ANSWER_MERGED
    assert payload["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED
    assert payload["observational"] == EXPECTED_KNOWN_ANSWER_OBSERVATIONAL

    # Default output without explicit --json emits the same JSON object.
    res_default = _invoke(
        ["graph", "health", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
    )
    assert res_default.exit_code == 0
    assert json.loads(res_default.stdout) == payload


# 2. Multiple edges across related + two typed relations counted once
def test_multiple_edges_same_pair_counted_once(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    _build_known_answer_vault(vault, extra_related_on_a=["m-b"])

    rel_build, _ = _build_both_projections(vault, related_db, home=home)
    assert rel_build["edges"] == 1

    # Confirm the typed projection stores two distinct relations for (m-a, m-b).
    typed_db = projection_path(vault, home=home)
    with sqlite3.connect(typed_db) as conn:
        rels = {
            row[0]
            for row in conn.execute(
                "SELECT relation FROM edges WHERE source = 'm-a' AND target = 'm-b'"
            ).fetchall()
        }
    assert rels == {"evidence", "related"}

    res = _invoke(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
    )
    assert res.exit_code == 0, res.stderr
    assert res.stderr == ""
    payload = json.loads(res.stdout)

    assert payload["graphs"]["related"]["edges"] == 1
    assert payload["graphs"]["typed"]["edges"] == 4
    assert payload["graphs"]["merged"]["edges"] == 4
    in_deg_by_id = {
        row["id"]: row["in_degree"]
        for row in payload["graphs"]["merged"]["top_in_degree"]
    }
    assert in_deg_by_id["m-b"] == 1
    assert payload["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED


# 3. --top 1 truncation
def test_top_n_truncation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    repo = Repository(vault)
    repo.init()

    repo.add("hubnode", "hubbodyunique", memory_id="m-hub")
    repo.add("otherhub", "otherbodyunique", memory_id="m-x")
    for idx in range(1, 13):
        repo.add(
            f"srcalpha{idx:02d}",
            f"bodyalpha{idx:02d}",
            memory_id=f"m-s{idx:02d}",
            evidence=["m-hub"],
        )
    for idx in range(1, 4):
        repo.add(
            f"srcbeta{idx:02d}",
            f"bodybeta{idx:02d}",
            memory_id=f"m-t{idx:02d}",
            evidence=["m-x"],
        )

    _build_both_projections(vault, related_db, home=home)
    res = _invoke(
        [
            "graph",
            "health",
            "--json",
            "--root",
            str(vault),
            "--related-db",
            str(related_db),
            "--top",
            "1",
        ],
        home=home,
    )
    assert res.exit_code == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["graphs"]["merged"]["top_in_degree"] == [{"id": "m-hub", "in_degree": 12}]


# 4a & 4b. Read-only directory fingerprint (normal AND pre-existing -wal sidecars)
@pytest.mark.parametrize("with_preexisting_wal", [False, True])
def test_read_only_directory_fingerprint(tmp_path: Path, with_preexisting_wal: bool) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    rel_dir = tmp_path / "rel"
    rel_dir.mkdir(parents=True)
    related_db = rel_dir / "related.sqlite"
    _build_known_answer_vault(vault)
    _build_both_projections(vault, related_db, home=home)

    typed_db = projection_path(vault, home=home)
    edges_dir = typed_db.parent

    # Remove lock left by setup writes so we prove graph health does not recreate it.
    (vault / ".memfw.lock").unlink(missing_ok=True)

    if with_preexisting_wal:
        Path(f"{related_db}-wal").write_bytes(b"synthetic-wal-placeholder-rel")
        Path(f"{typed_db}-wal").write_bytes(b"synthetic-wal-placeholder-typed")

    before_vault = _snapshot_dir(vault)
    before_rel = _snapshot_dir(rel_dir)
    before_edges = _snapshot_dir(edges_dir)

    proc = _run_subprocess(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    payload = json.loads(proc.stdout)
    assert payload["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED

    assert _snapshot_dir(vault) == before_vault
    assert _snapshot_dir(rel_dir) == before_rel
    assert _snapshot_dir(edges_dir) == before_edges
    assert not (vault / ".memfw.lock").exists()
    assert not Path(f"{related_db}-shm").exists()
    assert not Path(f"{typed_db}-shm").exists()
    assert not Path(f"{related_db}-journal").exists()
    assert not Path(f"{typed_db}-journal").exists()


# 5. No-leak test (normal run AND corrupted projection runs)
def test_no_leak_in_normal_and_corrupted_runs(tmp_path: Path) -> None:
    home = tmp_path / "home_canary_dir"
    vault = tmp_path / "vault_canary_dir"
    rel_dir = tmp_path / "rel_canary_dir"
    rel_dir.mkdir(parents=True)
    related_db = rel_dir / "rel_canary_file.sqlite"

    canary_title = "CANARYTITLEQ9X"
    canary_body = "CANARYBODYZ4M"
    _build_known_answer_vault(
        vault,
        title_overrides={"m-a": canary_title},
        body_overrides={"m-a": canary_body},
    )
    _build_both_projections(vault, related_db, home=home)
    typed_db = projection_path(vault, home=home)

    forbidden = [
        canary_title,
        canary_body,
        str(vault),
        str(related_db),
        str(typed_db),
        "vault_canary_dir",
        "rel_canary_dir",
        "rel_canary_file.sqlite",
        "home_canary_dir",
        typed_db.name,
    ]
    sqlite_leak_tokens = [
        "file is not a database",
        "database disk image",
        "OperationalError",
        "DatabaseError",
        "sqlite3",
    ]

    # Normal run via subprocess for true stdout/stderr isolation.
    proc_ok = _run_subprocess(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
        cwd=tmp_path,
    )
    assert proc_ok.returncode == 0
    assert proc_ok.stderr == ""
    combined_ok = proc_ok.stdout + "\n" + proc_ok.stderr
    for token in forbidden:
        assert token not in combined_ok, f"leaked {token!r} in normal run"

    # Corrupted typed projection (related still valid -> exit 0).
    typed_db.write_bytes(b"corrupted-not-sqlite-bytes-0000")
    proc_corrupt_one = _run_subprocess(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
        cwd=tmp_path,
    )
    assert proc_corrupt_one.returncode == 0
    assert proc_corrupt_one.stderr == ""
    combined_one = proc_corrupt_one.stdout + "\n" + proc_corrupt_one.stderr
    for token in forbidden + sqlite_leak_tokens:
        assert token not in combined_one, f"leaked {token!r} in single-corrupt run"

    # Both corrupted -> exit 4, still zero leaks on stdout or stderr.
    related_db.write_bytes(b"corrupted-related-bytes-9999")
    proc_corrupt_both = _run_subprocess(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
        cwd=tmp_path,
    )
    assert proc_corrupt_both.returncode == 4
    assert proc_corrupt_both.stderr == ""
    assert json.loads(proc_corrupt_both.stdout) == {
        "status": "unavailable",
        "reason": "graph_projections_unreadable",
    }
    combined_both = proc_corrupt_both.stdout + "\n" + proc_corrupt_both.stderr
    for token in forbidden + sqlite_leak_tokens:
        assert token not in combined_both, f"leaked {token!r} in both-corrupt run"


# 6. Privacy filtering (public,shared / unset / blank / malformed)
def test_privacy_filtering_and_clearance_variants(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)

    privacy_map = {
        "m-a": "shared",
        "m-b": "shared",
        "m-c": "local-private",
        "m-d": "shared",
        "m-e": "shared",
        "m-f": "shared",
    }
    _build_known_answer_vault(vault, privacy_by_id=privacy_map)
    _build_both_projections(vault, related_db, home=home)

    base_args = [
        "graph",
        "health",
        "--json",
        "--root",
        str(vault),
        "--related-db",
        str(related_db),
    ]

    # MEMFW_MCP_CLEARANCE=public,shared excludes m-c and its incident edges.
    res_filtered = _invoke(
        base_args,
        home=home,
        env={"MEMFW_MCP_CLEARANCE": "public,shared"},
    )
    assert res_filtered.exit_code == 0, res_filtered.stderr
    assert "m-c" not in res_filtered.stdout
    payload_filtered = json.loads(res_filtered.stdout)
    assert payload_filtered["scope"] == {"tenant": "", "clearance": ["public", "shared"]}
    assert payload_filtered["graphs"]["merged"]["nodes"] == 5
    assert payload_filtered["graphs"]["merged"]["edges"] == 2
    assert payload_filtered["graphs"]["merged"]["top_in_degree"] == [
        {"id": "m-b", "in_degree": 1},
        {"id": "m-e", "in_degree": 1},
    ]

    # Unset MEMFW_MCP_CLEARANCE -> unfiltered, matches known-answer graph.
    res_unset = _invoke(base_args, home=home, env={"MEMFW_MCP_CLEARANCE": None})
    assert res_unset.exit_code == 0, res_unset.stderr
    payload_unset = json.loads(res_unset.stdout)
    assert payload_unset["scope"] == {"tenant": "", "clearance": None}
    assert payload_unset["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED
    assert payload_unset["observational"] == EXPECTED_KNOWN_ANSWER_OBSERVATIONAL

    # Empty and whitespace clearance match memfw search (resolve_settings -> None, unfiltered).
    for blank in ("", "   "):
        res_blank = _invoke(base_args, home=home, env={"MEMFW_MCP_CLEARANCE": blank})
        assert res_blank.exit_code == 0, res_blank.stderr
        payload_blank = json.loads(res_blank.stdout)
        assert payload_blank["scope"] == {"tenant": "", "clearance": None}
        assert payload_blank["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED

    # Malformed values (unknown level, alias 'fleet', punctuation-only) narrow to ['public'].
    for malformed in ("bogus", "fleet", ",", "shared,typo"):
        res_bad = _invoke(base_args, home=home, env={"MEMFW_MCP_CLEARANCE": malformed})
        assert res_bad.exit_code == 0, res_bad.stderr
        payload_bad = json.loads(res_bad.stdout)
        assert payload_bad["scope"] == {"tenant": "", "clearance": ["public"]}
        assert payload_bad["graphs"]["merged"]["nodes"] == 0
        assert payload_bad["graphs"]["merged"]["edges"] == 0
        assert payload_bad["observational"] == {
            "note": "observation only, not an optimization target",
            "degree_entropy_I": None,
            "complexity_4I1mI": None,
        }


# 7. Tenant filtering
def test_tenant_filtering(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    repo = _build_known_answer_vault(vault)

    # Tenant t2 memory pointing to m-a (creates cross-tenant edge in related_edges).
    repo.add(
        "tenanttwoonly",
        "zxqvtenanttwo",
        memory_id="m-t2",
        tenant="t2",
        evidence=["m-a"],
        related=["m-a"],
    )
    _build_both_projections(vault, related_db, home=home)

    base_args = [
        "graph",
        "health",
        "--json",
        "--root",
        str(vault),
        "--related-db",
        str(related_db),
    ]

    # Default (MEMFW_TENANT unset -> "") excludes m-t2; m-a in_degree remains 0.
    res_default = _invoke(base_args, home=home, env={"MEMFW_TENANT": None})
    assert res_default.exit_code == 0, res_default.stderr
    assert "m-t2" not in res_default.stdout
    payload_default = json.loads(res_default.stdout)
    assert payload_default["scope"] == {"tenant": "", "clearance": None}
    assert payload_default["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED
    top_ids = {row["id"] for row in payload_default["graphs"]["merged"]["top_in_degree"]}
    assert "m-a" not in top_ids

    # MEMFW_TENANT=t2 includes only m-t2 (edge to m-a excluded because m-a is out of scope).
    res_t2 = _invoke(base_args, home=home, env={"MEMFW_TENANT": "t2"})
    assert res_t2.exit_code == 0, res_t2.stderr
    payload_t2 = json.loads(res_t2.stdout)
    assert payload_t2["scope"] == {"tenant": "t2", "clearance": None}
    assert payload_t2["graphs"]["merged"]["nodes"] == 1
    assert payload_t2["graphs"]["merged"]["edges"] == 0
    assert payload_t2["graphs"]["merged"]["isolated"] == {"count": 1, "ratio": 1.0}
    assert payload_t2["graphs"]["merged"]["top_in_degree"] == []


# 8. One projection missing
def test_one_projection_missing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    missing_related = tmp_path / "rel" / "does-not-exist.sqlite"
    _build_known_answer_vault(vault)

    typed_res = _invoke(["graph", "rebuild", "--root", str(vault)], home=home)
    assert typed_res.exit_code == 0, typed_res.output
    assert not missing_related.exists()

    res = _invoke(
        [
            "graph",
            "health",
            "--json",
            "--root",
            str(vault),
            "--related-db",
            str(missing_related),
        ],
        home=home,
    )
    assert res.exit_code == 0, res.stderr
    assert res.stderr == ""
    payload = json.loads(res.stdout)
    assert payload["projections"]["related"] == {
        "status": "unavailable",
        "projected_at": None,
        "reason": "related_projection_missing",
    }
    assert payload["projections"]["typed"]["status"] == "ok"
    assert payload["graphs"]["related"] is None
    assert payload["graphs"]["merged"] == payload["graphs"]["typed"]
    assert payload["graphs"]["merged"] == EXPECTED_KNOWN_ANSWER_MERGED
    assert not missing_related.exists()
    assert not missing_related.parent.exists()


# 9. Both projections missing -> exit 4, exact 2-key JSON, empty stderr, no new files
def test_both_projections_missing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    missing_related = tmp_path / "rel" / "missing.sqlite"
    _build_known_answer_vault(vault)

    before_vault = _snapshot_dir(vault)
    typed_db = projection_path(vault, home=home)

    proc = _run_subprocess(
        [
            "graph",
            "health",
            "--json",
            "--root",
            str(vault),
            "--related-db",
            str(missing_related),
        ],
        home=home,
        cwd=tmp_path,
    )
    assert proc.returncode == 4
    assert proc.stderr == ""
    payload = json.loads(proc.stdout)
    assert payload == {"status": "unavailable", "reason": "graph_projections_missing"}
    assert set(payload.keys()) == {"status", "reason"}

    assert _snapshot_dir(vault) == before_vault
    assert not missing_related.exists()
    assert not missing_related.parent.exists()
    assert not typed_db.exists()
    assert not home.exists()


# 10. Stale projections after adding an isolated memory
def test_stale_projections_after_adding_isolated_memory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    repo = _build_known_answer_vault(vault)
    _build_both_projections(vault, related_db, home=home)

    typed_db = projection_path(vault, home=home)
    # Set projection mtimes slightly in the past so the subsequent memory write is strictly newer.
    older = related_db.stat().st_mtime - 10.0
    os.utime(related_db, (older, older))
    os.utime(typed_db, (older, older))
    expected_rel_ts = _utc_iso_from_mtime(related_db)
    expected_typed_ts = _utc_iso_from_mtime(typed_db)

    repo.add("etaseven", "zxqvggg", memory_id="m-g")

    res = _invoke(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
    )
    assert res.exit_code == 0, res.stderr
    assert res.stderr == ""
    payload = json.loads(res.stdout)

    assert payload["projections"]["related"] == {
        "status": "stale",
        "projected_at": expected_rel_ts,
        "reason": None,
    }
    assert payload["projections"]["typed"] == {
        "status": "stale",
        "projected_at": expected_typed_ts,
        "reason": None,
    }
    assert payload["graphs"]["merged"]["nodes"] == 7
    assert payload["graphs"]["merged"]["edges"] == 4
    assert payload["graphs"]["merged"]["isolated"]["count"] == 2


# 11. Corrupted typed projection (with related ok -> exit 0; with related missing -> exit 4)
def test_corrupted_typed_projection(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    _build_known_answer_vault(vault)
    _build_both_projections(vault, related_db, home=home)

    typed_db = projection_path(vault, home=home)
    typed_db.write_bytes(b"arbitrary-non-sqlite-bytes-1234567890")

    # Related still available -> exit 0, typed unavailable/unreadable.
    proc_ok = _run_subprocess(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
        cwd=tmp_path,
    )
    assert proc_ok.returncode == 0
    assert proc_ok.stderr == ""
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["projections"]["typed"] == {
        "status": "unavailable",
        "projected_at": None,
        "reason": "typed_projection_unreadable",
    }
    assert payload_ok["projections"]["related"]["status"] == "ok"
    assert payload_ok["graphs"]["typed"] is None
    assert payload_ok["graphs"]["merged"] == payload_ok["graphs"]["related"]

    # Related missing + typed corrupted -> exit 4, graph_projections_unreadable, clean stderr.
    missing_related = tmp_path / "rel" / "absent.sqlite"
    proc_fail = _run_subprocess(
        [
            "graph",
            "health",
            "--json",
            "--root",
            str(vault),
            "--related-db",
            str(missing_related),
        ],
        home=home,
        cwd=tmp_path,
    )
    assert proc_fail.returncode == 4
    assert proc_fail.stderr == ""
    payload_fail = json.loads(proc_fail.stdout)
    assert payload_fail == {"status": "unavailable", "reason": "graph_projections_unreadable"}
    assert set(payload_fail.keys()) == {"status", "reason"}


# 12. Uniform total degree -> degree_entropy_I == 0 and complexity_4I1mI == 0
def test_uniform_degree_observational_zero(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "rel" / "related.sqlite"
    related_db.parent.mkdir(parents=True)
    repo = Repository(vault)
    repo.init()

    repo.add("paironea", "zxqvonea", memory_id="m-1", evidence=["m-2"])
    repo.add("paironeb", "zxqvoneb", memory_id="m-2")
    repo.add("pairtwoa", "zxqvtwoa", memory_id="m-3", evidence=["m-4"])
    repo.add("pairtwob", "zxqvtwob", memory_id="m-4")

    _build_both_projections(vault, related_db, home=home)
    res = _invoke(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(related_db)],
        home=home,
    )
    assert res.exit_code == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["graphs"]["merged"]["nodes"] == 4
    assert payload["graphs"]["merged"]["edges"] == 2
    assert payload["observational"] == {
        "note": "observation only, not an optimization target",
        "degree_entropy_I": 0.0,
        "complexity_4I1mI": 0.0,
    }


# 13. Invalid --top bounds -> exit 2
@pytest.mark.parametrize("bad_top", ["0", "101", "-1"])
def test_invalid_top_exits_2(tmp_path: Path, bad_top: str) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    _build_known_answer_vault(vault)

    res = _invoke(
        ["graph", "health", "--json", "--root", str(vault), "--top", bad_top],
        home=home,
    )
    assert res.exit_code == 2


# 14. Invalid --root leaks no vault path on stderr; unrelated env vars do not crash
def test_invalid_root_does_not_leak_path_on_stderr(tmp_path: Path) -> None:
    home = tmp_path / "home"
    missing_vault = tmp_path / "nonexistent-secret-vault-name"

    res = _invoke(
        ["graph", "health", "--json", "--root", str(missing_vault)],
        home=home,
    )
    assert res.exit_code == 2
    assert "nonexistent-secret-vault-name" not in res.stdout
    assert "nonexistent-secret-vault-name" not in res.stderr
    assert str(missing_vault) not in res.stderr


def test_unrelated_malformed_env_var_does_not_crash_graph_health(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    related_db = tmp_path / "related.sqlite"
    _build_known_answer_vault(vault)
    _build_both_projections(vault, related_db, home=home)

    res = _invoke(
        [
            "graph",
            "health",
            "--json",
            "--root",
            str(vault),
            "--related-db",
            str(related_db),
        ],
        home=home,
        env={"MEMFW_EMBEDDING_DIMENSION": "not-an-int"},
    )
    assert res.exit_code == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["graphs"]["merged"]["nodes"] == 6


def test_type_coverage_reads_exact_stored_frontmatter(tmp_path: Path) -> None:
    home = tmp_path / "home"
    vault = tmp_path / "vault"
    repo = _build_known_answer_vault(vault)
    # Newly written defaults omit the type key. Model existing files which
    # explicitly stored YAML null or an empty string.
    for memory_id, type_line in (("m-c", "type: null\n"), ("m-f", "type: ''\n")):
        path = repo.memories_dir / f"{memory_id}.md"
        markdown = path.read_text(encoding="utf-8")
        assert "\ntype:" not in markdown
        path.write_text(markdown.replace("---\n", f"---\n{type_line}", 1), encoding="utf-8")
    path = repo.memories_dir / "m-b.md"
    markdown = path.read_text(encoding="utf-8")
    assert "\ntype: lesson\n" in markdown
    padded = markdown.replace("\ntype: lesson\n", "\ntype: ' lesson '\n", 1)
    path.write_text(padded, encoding="utf-8")

    rebuilt = _invoke(["graph", "rebuild", "--root", str(vault)], home=home)
    assert rebuilt.exit_code == 0, rebuilt.output
    missing_related = tmp_path / "absent.sqlite"
    result = _invoke(
        ["graph", "health", "--json", "--root", str(vault), "--related-db", str(missing_related)],
        home=home,
    )
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert json.loads(result.stdout)["graphs"]["merged"]["type_coverage"] == [
        {"type": None, "nodes": 1, "with_edges": 1, "ratio": 1.0},
        {"type": "", "nodes": 1, "with_edges": 0, "ratio": 0.0},
        {"type": " lesson ", "nodes": 1, "with_edges": 1, "ratio": 1.0},
        {"type": "(none)", "nodes": 2, "with_edges": 2, "ratio": 1.0},
        {"type": "lesson", "nodes": 1, "with_edges": 1, "ratio": 1.0},
    ]
