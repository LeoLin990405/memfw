"""Tests for K3 P0-5: local-ops-config-separation (synthetic fixtures only).

Covers:
1. ``MEMFW_ACTOR`` (env override, empty/blank as unset, validation, RuntimeSettings wiring)
2. ``MEMFW_CACHE_DIR`` (cache override, safe path validation, local_data default preservation)
3. ``runtime.status.{pipeline_state_dir, stale_after_hours, backlog_min_days}``
   (parsing, strict positive finite validation, pipeline status summary reader,
   ``FleetCompatEngine._compat_memory_status`` integration)
4. ``runtime.ontology.concepts_dir`` (parsing, symlink/traversal defense, ontology/compat wiring)
5. ``capture.git.{author_name, author_email}`` (zero personal defaults, validation, git env builder)
6. Static privacy-hygiene guard ensuring zero personal defaults, hostnames, paths, or emails.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.local_data import DATA_ROOT, cache_root, projection_dir, projection_file
from memfw.core.ops_config import (
    ACTOR_ENV,
    CACHE_DIR_ENV,
    DEFAULT_BACKLOG_MIN_DAYS,
    DEFAULT_STALE_AFTER_HOURS,
    CaptureGitConfig,
    LocalOpsConfig,
    OntologyConfig,
    StatusConfig,
    capture_git_env,
    parse_capture_git_config,
    parse_local_ops_config,
    parse_ontology_config,
    parse_status_config,
    read_pipeline_state_summary,
    resolve_actor,
    resolve_cache_dir,
    resolve_concepts_dir,
)
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ontology.expand import matching_memories
from memfw.ontology.model import load_concepts
from memfw.runtime.fleet_compat import _expand_ontology_terms
from memfw.runtime.settings import RuntimeSettings, resolve_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for key in (ACTOR_ENV, CACHE_DIR_ENV, "MEMFW_APP", "MEMFW_MCP_CLEARANCE"):
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# 1. MEMFW_ACTOR
# ---------------------------------------------------------------------------


def test_resolve_actor_defaults_none_and_treats_blank_as_unset() -> None:
    assert resolve_actor(environ={}) is None
    assert resolve_actor(environ={ACTOR_ENV: ""}) is None
    assert resolve_actor(environ={ACTOR_ENV: "   \t\n "}) is None
    assert resolve_actor("", environ={ACTOR_ENV: "human:tester"}) == "human:tester"
    assert resolve_actor("   ", environ={}) is None


def test_resolve_actor_priority_and_validation() -> None:
    assert resolve_actor(environ={ACTOR_ENV: "  human:reviewer  "}) == "human:reviewer"
    assert (
        resolve_actor("human:explicit", environ={ACTOR_ENV: "human:from-env"}) == "human:explicit"
    )
    assert resolve_actor(environ={}, default="memfw") == "memfw"

    for bad in ("bad\x00actor", "bad\nactor", "bad\ractor", 123, ["a"]):
        with pytest.raises(ValueError):
            resolve_actor(bad, environ={})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        resolve_actor(environ={ACTOR_ENV: "line1\nline2"})


def test_runtime_settings_exposes_actor_from_env() -> None:
    default_settings = resolve_settings(environ={})
    assert isinstance(default_settings, RuntimeSettings)
    assert default_settings.actor is None

    env_settings = resolve_settings(environ={ACTOR_ENV: "human:operator"})
    assert env_settings.actor == "human:operator"

    explicit_settings = resolve_settings(actor="human:cli", environ={ACTOR_ENV: "human:operator"})
    assert explicit_settings.actor == "human:cli"


# ---------------------------------------------------------------------------
# 2. MEMFW_CACHE_DIR & local_data integration
# ---------------------------------------------------------------------------


def test_resolve_cache_dir_unset_and_blank_preserve_default(tmp_path: Path) -> None:
    assert resolve_cache_dir(environ={}) is None
    assert resolve_cache_dir(environ={CACHE_DIR_ENV: ""}) is None
    assert resolve_cache_dir(environ={CACHE_DIR_ENV: "   "}) is None

    vault = tmp_path / "vault"
    vault.mkdir()
    assert projection_dir("usage") == Path.home() / DATA_ROOT / "usage"
    assert cache_root() == Path.home() / DATA_ROOT


def test_memfw_cache_dir_overrides_local_data_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = tmp_path.resolve()
    cache_dir = tmp_path / "derived-cache"
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache_dir))

    assert resolve_cache_dir() == cache_dir
    assert cache_root(vault_root=vault) == cache_dir
    assert projection_dir("usage") == cache_dir / "usage"
    assert projection_file(vault, "usage").parent == cache_dir / "usage"
    # Explicit home=... continues to isolate callers that pin home directly.
    explicit_home = tmp_path / "pinned-home"
    assert projection_dir("usage", home=explicit_home) == explicit_home / DATA_ROOT / "usage"


def test_resolve_cache_dir_rejects_unsafe_paths(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
    vault = tmp_path / "vault"
    vault.mkdir()
    real_target = tmp_path / "real-target"
    real_target.mkdir()
    sym_cache = tmp_path / "sym-cache"
    sym_cache.symlink_to(real_target)

    bad_values: list[Any] = [
        "relative/cache",
        str(tmp_path / "a" / ".." / "b"),
        str(tmp_path / "bad\x00dir"),
        str(tmp_path / "bad\ndir"),
        str(sym_cache),
        str(vault),
        str(vault / "nested-cache"),
        "/" + ("x" * 5000),
    ]
    for bad in bad_values:
        with pytest.raises(ValueError):
            resolve_cache_dir(bad, vault_root=vault)


@pytest.mark.parametrize("location", ["canonical", "case-alias", "outside"])
@pytest.mark.parametrize("subdir", [Path(), Path("missing") / "cache"])
def test_cache_dir_respects_vault_directory_identity(
    tmp_path: Path, location: str, subdir: Path,
) -> None:
    tmp_path = tmp_path.resolve()
    vault = tmp_path / "CaseVault"
    vault.mkdir()
    alias = tmp_path / "casevault"
    if location == "case-alias" and not alias.exists():
        pytest.skip("filesystem is case-sensitive")
    if location == "case-alias":
        assert alias.samefile(vault)
    outside = tmp_path / "CaseVault-outside"
    locations = {"canonical": vault, "case-alias": alias, "outside": outside}
    candidate = locations[location] / subdir
    environ = {CACHE_DIR_ENV: str(candidate)}
    if location == "outside":
        assert cache_root(vault_root=vault, environ=environ) == candidate
    else:
        with pytest.raises(ValueError, match="must live outside the vault root"):
            cache_root(vault_root=vault, environ=environ)
    assert not outside.exists()
    assert list(vault.iterdir()) == []


def test_cache_dir_refuses_system_symlink(tmp_path: Path) -> None:
    if not Path("/tmp").is_symlink():
        pytest.skip("system temporary path is not a symlink")
    vault = tmp_path.resolve() / "vault"
    vault.mkdir()
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        alias = Path(temporary)
        physical = alias.resolve()
        assert alias.samefile(physical)
        with pytest.raises(ValueError, match="must not traverse a symlink"):
            cache_root(vault_root=vault, environ={CACHE_DIR_ENV: str(alias / "cache")})
        candidate = physical / "cache"
        assert cache_root(vault_root=vault, environ={CACHE_DIR_ENV: str(candidate)}) == candidate
        assert not candidate.exists()


@pytest.mark.parametrize("explicit_home", [False, True])
def test_default_cache_root_respects_vault_directory_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_home: bool,
) -> None:
    vault = tmp_path.resolve() / "CaseVault"
    vault.mkdir()
    alias = vault.with_name("casevault")
    home = alias if alias.exists() and alias.samefile(vault) else vault
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(ValueError, match="must live outside the vault root"):
        cache_root(home=home if explicit_home else None, environ={}, vault_root=vault)
    assert list(vault.iterdir()) == []


# ---------------------------------------------------------------------------
# 3. runtime.status.{pipeline_state_dir, stale_after_hours, backlog_min_days}
# ---------------------------------------------------------------------------


def test_parse_status_config_defaults_and_valid_values(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()

    default_cfg = parse_status_config({}, root=root)
    assert default_cfg == StatusConfig(
        pipeline_state_dir=None,
        stale_after_hours=DEFAULT_STALE_AFTER_HOURS,
        backlog_min_days=DEFAULT_BACKLOG_MIN_DAYS,
    )
    assert default_cfg.stale_after_hours == 24.0
    assert default_cfg.backlog_min_days == 7.0

    state_dir = tmp_path / "pipeline-state"
    state_dir.mkdir()
    parsed = parse_status_config(
        {
            "runtime": {
                "status": {
                    "pipeline_state_dir": str(state_dir),
                    "stale_after_hours": 12.5,
                    "backlog_min_days": 2,
                }
            }
        },
        root=root,
    )
    assert parsed.pipeline_state_dir == state_dir
    assert parsed.stale_after_hours == 12.5
    assert parsed.backlog_min_days == 2.0


@pytest.mark.parametrize(
    "bad_num",
    [True, False, 0, 0.0, -1, -0.5, math.nan, math.inf, -math.inf, "24", []],
    ids=["true", "false", "zero", "zero_f", "neg", "neg_f", "nan", "inf", "ninf", "str", "list"],
)
@pytest.mark.parametrize("field_name", ["stale_after_hours", "backlog_min_days"])
def test_parse_status_config_rejects_invalid_numbers(
    tmp_path: Path, field_name: str, bad_num: Any
) -> None:
    with pytest.raises(ValueError):
        parse_status_config({"runtime": {"status": {field_name: bad_num}}}, root=tmp_path)


def test_parse_status_config_rejects_bad_structure_and_paths(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    real_dir = tmp_path / "real-state"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym-state"
    sym_dir.symlink_to(real_dir)

    for bad_cfg in (
        {"runtime": "not-a-mapping"},
        {"runtime": {"status": "not-a-mapping"}},
        {"runtime": {"status": {"unknown_key": 1}}},
        {"runtime": {"status": {"pipeline_state_dir": ""}}},
        {"runtime": {"status": {"pipeline_state_dir": "   "}}},
        {"runtime": {"status": {"pipeline_state_dir": "../escape"}}},
        {"runtime": {"status": {"pipeline_state_dir": str(sym_dir)}}},
        {"runtime": {"status": {"pipeline_state_dir": 123}}},
    ):
        with pytest.raises(ValueError):
            parse_status_config(bad_cfg, root=root)


def test_read_pipeline_state_summary_reads_stage_json_safely(tmp_path: Path) -> None:
    state_dir = tmp_path / "pipeline-state"
    (state_dir / "admitted-view").mkdir(parents=True)
    (state_dir / "admitted-view" / "status.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "stage": "admitted-view",
                "kind": "admitted-view",
                "ok": True,
                "exit_code": 0,
                "finished_at": "2026-11-28T11:30:00Z",
                "counts": {"items": 42},
                "errors": [],
                "warnings": [],
                "secret_raw_path": "/should/not/be/copied",
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "bm25s-index").mkdir(parents=True)
    (state_dir / "bm25s-index" / "status.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "stage": "bm25s-index",
                "ok": False,
                "exit_code": 3,
                "errors": ["build_failed"],
            }
        ),
        encoding="utf-8",
    )
    # Symlinked stage dir must be skipped.
    outside = tmp_path / "outside-stage"
    outside.mkdir()
    (outside / "status.json").write_text('{"ok": true}', encoding="utf-8")
    (state_dir / "sym-stage").symlink_to(outside)

    summary = read_pipeline_state_summary(state_dir)
    assert summary["configured"] is True
    assert summary["available"] is True
    assert summary["stage_count"] == 2
    assert set(summary["stages"]) == {"admitted-view", "bm25s-index"}
    assert "sym-stage" not in summary["stages"]
    assert summary["unhealthy_stages"] == ["bm25s-index"]
    assert "secret_raw_path" not in summary["stages"]["admitted-view"]
    assert str(tmp_path) not in json.dumps(summary)


def test_memory_status_honors_status_config_thresholds_and_pipeline_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    MemoryIndex(repo.index_path).rebuild(repo)

    # Plant a 3-day-old pending candidate (below default 7d, above configured 2d).
    cand_dir = root / "_candidates" / "remember"
    cand_dir.mkdir(parents=True)
    cand_file = cand_dir / "20261125-000000-synthetic.md"
    cand_file.write_text("# synthetic candidate\n", encoding="utf-8")
    three_days_ago = (datetime.now(UTC) - timedelta(days=3)).timestamp()
    os.utime(cand_file, (three_days_ago, three_days_ago))

    # Plant a 3-hour-old meta-index (below default 24h, above configured 2h).
    meta_path = tmp_path / "memory-meta-index.json"
    three_hours_ago = (datetime.now(UTC) - timedelta(hours=3, minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    meta_path.write_text(
        json.dumps({"generated_at": three_hours_ago, "items": []}), encoding="utf-8"
    )

    # Default (no runtime.status): no backlog issue, no meta_index stale issue, no pipeline block.
    cfg = repo.read_config()
    cfg["runtime"] = {"recall": {"lifecycle_source": str(meta_path)}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    gateway = Gateway(root, fleet_compat=True)

    def _call_status() -> dict[str, Any]:
        gateway.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_status", "arguments": {}},
            }
        )
        raw_out = capsys.readouterr().out.strip().splitlines()[-1]
        resp = json.loads(raw_out)
        return json.loads(resp["result"]["content"][0]["text"])

    default_status = _call_status()
    assert "pipeline" not in default_status
    assert not any(i.startswith("candidates_backlog:") for i in default_status["issues"])
    assert not any(i.startswith("index_stale:meta_index:") for i in default_status["issues"])

    # Now configure runtime.status with tighter thresholds and a pipeline_state_dir.
    state_dir = tmp_path / "pipeline-state"
    (state_dir / "qmd-export").mkdir(parents=True)
    (state_dir / "qmd-export" / "status.json").write_text(
        json.dumps({"stage": "qmd-export", "ok": False, "exit_code": 3, "errors": ["io_error"]}),
        encoding="utf-8",
    )
    cfg["runtime"]["status"] = {
        "pipeline_state_dir": str(state_dir),
        "stale_after_hours": 2,
        "backlog_min_days": 2,
    }
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    configured_status = _call_status()
    assert configured_status["state"] == "degraded"
    assert any(i.startswith("candidates_backlog:") for i in configured_status["issues"])
    assert any(i.startswith("index_stale:meta_index:") for i in configured_status["issues"])
    assert "pipeline_stage_unhealthy:qmd-export" in configured_status["issues"]
    assert configured_status["pipeline"]["stage_count"] == 1


# ---------------------------------------------------------------------------
# 4. runtime.ontology.concepts_dir
# ---------------------------------------------------------------------------


def _write_concept(concepts_dir: Path, oid: str, pref: str, alt: str) -> None:
    cls_name, slug = oid.split(":", 1)
    target = concepts_dir / cls_name
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{slug}.md").write_text(
        f"---\noid: {oid}\nstatus: active\npref_label: {pref}\nalt_labels:\n  - {alt}\n---\n\n"
        "Synthetic.\n",
        encoding="utf-8",
    )


def test_parse_ontology_config_and_safe_path_validation(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    assert parse_ontology_config({}, root=root) == OntologyConfig(concepts_dir=None)
    assert resolve_concepts_dir(root) == root / "concepts"

    rel_cfg = parse_ontology_config({"runtime": {"ontology": {"concepts_dir": "vocab"}}}, root=root)
    assert rel_cfg.concepts_dir == root / "vocab"

    ext = tmp_path / "ext-concepts"
    ext.mkdir()
    sym = tmp_path / "sym-concepts"
    sym.symlink_to(ext)
    for bad_cfg in (
        {"runtime": {"ontology": "bad"}},
        {"runtime": {"ontology": {"extra": "x"}}},
        {"runtime": {"ontology": {"concepts_dir": ""}}},
        {"runtime": {"ontology": {"concepts_dir": "../escape"}}},
        {"runtime": {"ontology": {"concepts_dir": str(sym)}}},
    ):
        with pytest.raises(ValueError):
            parse_ontology_config(bad_cfg, root=root)


def test_ontology_and_fleet_compat_use_configured_concepts_dir(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    repo.add(
        "Synthetic note",
        "Synthetic body about storage.",
        about=["tool:widget"],
    )
    ext_concepts = tmp_path / "external-concepts"
    _write_concept(ext_concepts, "tool:widget", "Widget Engine", "gizmo")

    cfg = repo.read_config()
    cfg["runtime"] = {"ontology": {"concepts_dir": str(ext_concepts)}}
    repo.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    loaded = load_concepts(root)
    assert "tool:widget" in loaded
    hits, ambiguities = matching_memories(root, "gizmo")
    assert len(hits) == 1
    assert ambiguities == []

    expanded = _expand_ontology_terms(root.resolve(), "gizmo")
    assert "tool:widget" in expanded["matched_oids"]
    assert "Widget Engine" in expanded["expanded"]


# ---------------------------------------------------------------------------
# 5. capture.git.{author_name, author_email}
# ---------------------------------------------------------------------------


def test_parse_capture_git_config_zero_personal_defaults_and_env() -> None:
    empty = parse_capture_git_config({})
    assert empty == CaptureGitConfig(author_name=None, author_email=None)
    assert capture_git_env(empty) == {}

    blank = parse_capture_git_config(
        {
            "capture": {
                "high_threshold": 0.9,
                "git": {"author_name": "  ", "author_email": ""},
            }
        }
    )
    assert blank == CaptureGitConfig(author_name=None, author_email=None)
    assert capture_git_env(blank) == {}

    valid = parse_capture_git_config(
        {
            "capture": {
                "git": {
                    "author_name": "Memfw Bot",
                    "author_email": "memfw-bot@example.invalid",
                }
            }
        }
    )
    assert valid == CaptureGitConfig(
        author_name="Memfw Bot", author_email="memfw-bot@example.invalid"
    )
    assert capture_git_env(valid) == {
        "GIT_AUTHOR_NAME": "Memfw Bot",
        "GIT_COMMITTER_NAME": "Memfw Bot",
        "GIT_AUTHOR_EMAIL": "memfw-bot@example.invalid",
        "GIT_COMMITTER_EMAIL": "memfw-bot@example.invalid",
    }


def test_parse_capture_git_config_rejects_malformed_values() -> None:
    for bad_cfg in (
        {"capture": "bad"},
        {"capture": {"git": "bad"}},
        {"capture": {"git": {"unknown": "x"}}},
        {"capture": {"git": {"author_name": 123}}},
        {"capture": {"git": {"author_name": "Bad <Angle>"}}},
        {"capture": {"git": {"author_name": "Bad\nLine"}}},
        {"capture": {"git": {"author_email": "not-an-email"}}},
        {"capture": {"git": {"author_email": "user@localhost"}}},
        {"capture": {"git": {"author_email": "a b@example.invalid"}}},
    ):
        with pytest.raises(ValueError):
            parse_capture_git_config(bad_cfg)


def test_parse_local_ops_config_aggregates_all_sections(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    parsed = parse_local_ops_config({}, root=root, environ={})
    assert parsed == LocalOpsConfig(
        actor=None,
        cache_dir=None,
        status=StatusConfig(),
        ontology=OntologyConfig(),
        capture_git=CaptureGitConfig(),
    )


# ---------------------------------------------------------------------------
# 6. Static privacy-hygiene guard: zero personal defaults in public repo
# ---------------------------------------------------------------------------


def test_local_ops_defaults_and_docs_contain_no_personal_data() -> None:
    # 1. Dataclass defaults carry zero personal values.
    defaults = LocalOpsConfig()
    assert defaults.actor is None
    assert defaults.cache_dir is None
    assert defaults.status.pipeline_state_dir is None
    assert defaults.ontology.concepts_dir is None
    assert defaults.capture_git.author_name is None
    assert defaults.capture_git.author_email is None

    # 2. Static scan of new code + docs for personal paths, personal email domains,
    #    or hardcoded private IPv4 literals.
    ops_module = REPO_ROOT / "src" / "memfw" / "core" / "ops_config.py"
    local_data_module = REPO_ROOT / "src" / "memfw" / "core" / "local_data.py"
    settings_module = REPO_ROOT / "src" / "memfw" / "runtime" / "settings.py"
    ops_doc = REPO_ROOT / "docs" / "local-ops-config.md"
    pipeline_doc = REPO_ROOT / "docs" / "pipeline.md"
    assert ops_module.is_file()
    assert ops_doc.is_file()

    forbidden_patterns = (
        re.compile(r"/Users/[A-Za-z0-9._-]+"),
        re.compile(r"/home/[A-Za-z0-9._-]+"),
        re.compile(r"/Volumes/[A-Za-z0-9._-]+"),
        re.compile(r"@(?:gmail|icloud|qq|163|outlook|hotmail|protonmail)\.", re.IGNORECASE),
        re.compile(r"\b(?:192\.168|10\.\d+|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d+\.\d+\b"),
    )
    for path in (ops_module, local_data_module, settings_module, ops_doc, pipeline_doc):
        text = path.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert pat.search(text) is None, f"forbidden personal pattern {pat.pattern} in {path}"
    # Docs must explain the vault.yaml / MEMFW_* vs host ops.toml / pipeline.toml split.
    doc_text = ops_doc.read_text(encoding="utf-8")
    required_terms = ("vault.yaml", "MEMFW_ACTOR", "MEMFW_CACHE_DIR", "ops.toml", "pipeline.toml")
    for required_term in required_terms:
        assert required_term in doc_text, f"missing boundary term {required_term} in {ops_doc}"


# ---------------------------------------------------------------------------
# 7. Adversarial hardening regressions
# ---------------------------------------------------------------------------


def test_adversarial_symlink_intermediate_parent_and_cache_root_isolation(
    tmp_path: Path,
) -> None:
    tmp_path = tmp_path.resolve()
    vault = tmp_path / "vault"
    vault.mkdir()
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym-parent"
    sym_parent.symlink_to(real_parent)

    # Symlinked intermediate parent rejected for MEMFW_CACHE_DIR and concepts_dir.
    with pytest.raises(ValueError):
        resolve_cache_dir(str(sym_parent / "cache"), vault_root=vault)
    with pytest.raises(ValueError):
        parse_ontology_config(
            {"runtime": {"ontology": {"concepts_dir": str(sym_parent / "concepts")}}}, root=vault
        )
    # concepts_dir pointing to the vault root itself is rejected.
    with pytest.raises(ValueError):
        parse_ontology_config({"runtime": {"ontology": {"concepts_dir": "."}}}, root=vault)
    # Control-char-only MEMFW_CACHE_DIR is rejected fail-closed.
    with pytest.raises(ValueError):
        resolve_cache_dir(environ={CACHE_DIR_ENV: "\r\n\t"})
    # Blank explicit cache_dir does not override pinned home with env MEMFW_CACHE_DIR.
    pinned_home = tmp_path / "pinned-home"
    env_cache = tmp_path / "env-cache"
    assert (
        cache_root(
            cache_dir="   ",
            home=pinned_home,
            environ={CACHE_DIR_ENV: str(env_cache)},
        )
        == pinned_home / DATA_ROOT
    )


def test_adversarial_yaml_non_string_keys_huge_int_and_strict_email(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        parse_status_config({"runtime": {"status": {1: "a", "bad": "b"}}}, root=tmp_path)
    with pytest.raises(ValueError):
        parse_status_config({"runtime": {"status": {"stale_after_hours": 10**400}}}, root=tmp_path)
    with pytest.raises(ValueError):
        parse_ontology_config({"runtime": {"ontology": {1: "x"}}}, root=tmp_path)
    with pytest.raises(ValueError):
        parse_capture_git_config({"capture": {"git": {1: "x"}}})
    for bad_email in ("a@..c", "a@b..", "a@.b", "a@b.c,d@e.f"):
        with pytest.raises(ValueError):
            parse_capture_git_config({"capture": {"git": {"author_email": bad_email}}})


def test_adversarial_pipeline_summary_freshness_redacted_errors_and_fifo(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "pipeline-state"
    (state_dir / "stale-stage").mkdir(parents=True)
    (state_dir / "stale-stage" / "status.json").write_text(
        json.dumps(
            {
                "ok": True,
                "exit_code": 0,
                "freshness": {
                    "stale": True,
                    "lag_seconds": 900,
                    "source_as_of": "2026-11-28T10:00:00Z",
                },
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "redacted-err").mkdir(parents=True)
    (state_dir / "redacted-err" / "status.json").write_text(
        json.dumps(
            {
                "ok": True,
                "exit_code": 0,
                "errors": ["PermissionError: /secret/path/leak"],
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "result-fail").mkdir(parents=True)
    (state_dir / "result-fail" / "status.json").write_text(
        json.dumps({"result": "shrink_refused"}), encoding="utf-8"
    )
    (state_dir / "fifo-stage").mkdir(parents=True)
    os.mkfifo(state_dir / "fifo-stage" / "status.json")

    summary = read_pipeline_state_summary(state_dir)
    assert summary["available"] is True
    assert set(summary["unhealthy_stages"]) == {
        "stale-stage",
        "redacted-err",
        "result-fail",
        "fifo-stage",
    }
    assert summary["stages"]["redacted-err"]["errors"] == ["redacted_error"]
    assert "/secret/path/leak" not in json.dumps(summary)
    assert summary["stages"]["stale-stage"]["stale"] is True


@pytest.mark.parametrize("size", [262_144, 262_145, 1_048_576])
def test_search_vault_uses_configured_concepts_dir_when_default_missing(
    tmp_path: Path, size: int,
) -> None:
    from memfw.index.readonly import search_vault

    root = tmp_path / "vault"
    repo = Repository(root)
    repo.init()
    repo.add(
        "Synthetic storage note",
        "Plain body without alias token.",
        about=["tool:widget"],
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    ext_concepts = tmp_path / "ext-concepts"
    _write_concept(ext_concepts, "tool:widget", "Widget Engine", "gizmo")

    cfg = repo.read_config()
    cfg["runtime"] = {"ontology": {"concepts_dir": str(ext_concepts)}}
    raw = yaml.safe_dump(cfg, sort_keys=False).encode("utf-8")
    repo.config_path.write_bytes(raw + b"#" + b"x" * (size - len(raw) - 2) + b"\n")

    # Default <vault>/concepts does NOT exist; search_vault must still expand via concepts_dir.
    assert not (root / "concepts").exists()
    found = search_vault(root, "gizmo")
    assert len(found["results"]) == 1



@pytest.mark.parametrize("lag", [10**400, float("inf")], ids=["huge", "infinite"])
def test_pipeline_status_rejects_unbounded_values_and_unknown_codes(tmp_path: Path, lag):
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "status.json").write_text(json.dumps({
        "ok": True, "result": "published", "lag_seconds": lag,
        "counts": {"items": 2, "SYNTH_ARBITRARY_LABEL": 1},
        "warnings": ["extra_rejected", "SYNTH_ARBITRARY_LABEL"],
    }))
    summary = read_pipeline_state_summary(tmp_path)
    payload = summary["stages"]["stage"]
    assert payload["counts"] == {"items": 2}
    assert payload["warnings"] == ["extra_rejected", "redacted_warning"]
    assert "lag_seconds" not in payload
    assert summary["unhealthy_stages"] == ["stage"]
