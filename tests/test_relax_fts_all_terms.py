"""TDD suite for A2.19 ``relax-fts-all-terms`` (``recall.fts.term_fallback``).

Covers:
- Requirement: ``FTS term fallback setting`` (default ``off``, precedence
  ``explicit > MEMFW_RECALL_FTS_TERM_FALLBACK > vault.yaml recall.fts.term_fallback > off``,
  top-level ``recall`` wiring without ``runtime:``, fail-closed validation with path-free errors).
- Requirement: ``Off keeps current behaviour`` (byte-identical results and zero extra queries).
- Requirement: ``Non-CJK all-terms-then-any fallback`` (all-terms hit unchanged, NL question
  fallback to any-term with FTS5 rank ordering and status ``ok``, single/duplicate/punct-only
  never double-query, CJK paths untouched).

Every test uses 100% synthetic documents, queries, and temporary vaults under ``tmp_path``.
"""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.ports.types import Candidate, ProviderUnavailable, RecallBudget
from memfw.recall.boundary import RecallBoundary
from memfw.recall.builtin import FtsProvider
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import FilterPolicy, MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.simple_fts import SimpleFtsProvider, SimpleUnavailable
from memfw.runtime import build_runtime, resolve_settings
from memfw.runtime.recall_adapters import RecallAdapterError
from memfw.runtime.recall_wiring import RecallWiring, parse_wiring

TERMINAL_ENV = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}
_FIXED_NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)

_SYNTH_DOCS: dict[str, str] = {
    "doc_all": "Moss Ladder filaments trail marker",
    "doc_all_two": "Moss Ladder filaments river sketch marker",
    "doc_river_sketch": "A river sketch showing three filaments",
    "doc_filaments_only": "Cedar frame with four filaments",
    "doc_moss_only": "Green moss grows beside stone",
    "doc_phrase": "north star over the harbor",
    "doc_split": "north one star apart here",
    "doc_cjk_1": "城北渡口把潮汐表钉在木牌上",
    "doc_cjk_2": "南门木牌写着停航",
    "doc_cjk_mix": "BM25 算法用来给文档打分",
    "doc_noise": "quiet obsidian lantern",
}

_CJK_DOCS: dict[str, str] = {
    "m1": "北京 天气",
    "m2": "北京 地铁",
    "m3": "上海 天气",
    "m4": "BM25 算法用来给文档打分",
}

_VAULT_YAML_HEADER = """schema_version: 1
content_format: markdown-frontmatter
default_layer: current
default_tier: hot
permissions: propose_then_confirm
history_keep: 2
archive_keep_history: 1
log_keep_recent: 100
budget_level: 10MB
budget_mode: body
budget_scope: hot
anchor_always_hot: true
keyness_enabled: false
keyness_window: 20
keyness_top_k: 5
knowledge_protection_boost: 1.0
auto_enforce_on_write: false
"""


class _MemoryResolver:
    def __init__(self, metas: Mapping[str, MemoryMeta]) -> None:
        self._metas = dict(metas)

    def resolve(self, refs: Sequence[str]) -> Mapping[str, Resolution]:
        return {ref: Resolution(ref, self._metas[ref]) for ref in refs if ref in self._metas}


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("MEMFW_RECORD_ACCESS", "0")
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "MEMFW_APP",
        "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_EMBEDDING_MODEL",
        "MEMFW_RECALL_FTS_TERM_FALLBACK",
        "MEMFW_SIMPLE_PATH",
    ):
        monkeypatch.delenv(name, raising=False)


def _refuse_simple(_conn: sqlite3.Connection) -> None:
    raise SimpleUnavailable()


def _make_unicode61_provider(
    docs: Mapping[str, str] = _SYNTH_DOCS,
    **kwargs: Any,
) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "", **kwargs)
    for doc_id, body in docs.items():
        provider.index(doc_id, body)
    return conn, provider


def _make_simple_mock_provider(
    docs: Mapping[str, str] = _SYNTH_DOCS,
    *,
    segment: Callable[[str], str] | None = None,
    **kwargs: Any,
) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    chosen_segment = (lambda text: text) if segment is None else segment
    provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=chosen_segment, **kwargs)
    for doc_id, body in docs.items():
        provider.index(doc_id, body)
    provider.tokenizer = "simple"
    provider.tokenizer_reason = ""
    return conn, provider


def _structured_and_segment(query: str) -> str:
    from memfw.ports.fts import fts_safe_tokens

    tokens = fts_safe_tokens(query)
    if not tokens:
        return query
    return " AND ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _metas_for(docs: Mapping[str, str]) -> dict[str, MemoryMeta]:
    return {
        doc_id: MemoryMeta(memory_id=doc_id, tenant="", status="current", source="vault")
        for doc_id in docs
    }


def _trace_search(
    conn: sqlite3.Connection,
    provider: SimpleFtsProvider,
    query: str,
    *,
    limit: int = 10,
) -> tuple[list[Candidate], list[str], list[str]]:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        candidates = list(
            provider.search(query, limit=limit, budget=RecallBudget(), tenant="", as_of=None)
        )
    finally:
        conn.set_trace_callback(None)
    matches = [stmt for stmt in statements if "MATCH" in stmt.upper()]
    return candidates, matches, statements


def _candidate_shape(candidates: Sequence[Candidate]) -> list[tuple[Any, ...]]:
    return [
        (c.ref, c.ref_kind, c.score, c.provider, c.rank, dict(c.extra))
        for c in candidates
    ]


def _native_ids(conn: sqlite3.Connection, match_expr: str, limit: int = 10) -> list[str]:
    rows = conn.execute(
        "SELECT memory_id FROM memfw_boundary_fts WHERE memfw_boundary_fts MATCH ? "
        "ORDER BY rank LIMIT ?",
        (match_expr, limit),
    ).fetchall()
    return [str(row[0]) for row in rows if row[0]]


def _build_synthetic_vault(tmp_path: Path, *, extra_yaml: str = "") -> Repository:
    counter = itertools.count(1)
    repo = Repository(
        tmp_path / "vault",
        clock=lambda: _FIXED_NOW,
        id_factory=lambda: f"ev-{next(counter):04d}",
    )
    repo.init()
    (repo.root / "vault.yaml").write_text(_VAULT_YAML_HEADER + extra_yaml, encoding="utf-8")
    repo.add("All terms note", _SYNTH_DOCS["doc_all"], memory_id="doc-all")
    repo.add("River sketch", _SYNTH_DOCS["doc_river_sketch"], memory_id="doc-river-sketch")
    repo.add("Filaments only", _SYNTH_DOCS["doc_filaments_only"], memory_id="doc-filaments")
    repo.add("Moss only", _SYNTH_DOCS["doc_moss_only"], memory_id="doc-moss")
    repo.add("CJK note", _SYNTH_DOCS["doc_cjk_1"], memory_id="doc-cjk")
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _assert_safe_config_error(message: str, *, forbidden: Sequence[str] = ()) -> None:
    assert "recall.fts.term_fallback" in message, message
    assert re.search(r"\boff\b", message), message
    assert re.search(r"\bor\b", message), message
    for token in (
        "/fake/secret/path",
        "secret",
        "vault.yaml",
        "~",
        ".py",
        "Traceback",
        *forbidden,
    ):
        if token:
            assert token not in message, f"Unexpected {token!r} leaked in: {message!r}"


def _kernel_boundary(limit: int = 10) -> RecallBoundary:
    return RecallBoundary(
        tier="fast",
        sources=("fts",),
        limit=limit,
        filters=FilterPolicy.compat_fts(tenant="", include_history=True),
    )


# ---------------------------------------------------------------------------
# 1. Configuration precedence & validation
# ---------------------------------------------------------------------------


def test_ports_fts_contract_and_precedence() -> None:
    """Requirement: FTS term fallback setting (constants, resolution order, quoted OR helper)."""
    from memfw.ports.fts import (
        DEFAULT_FTS_TERM_FALLBACK,
        FTS_TERM_FALLBACK_ENV,
        FTS_TERM_FALLBACK_SETTING,
        FTS_TERM_FALLBACK_VALUES,
        quoted_or_fts_query,
        resolve_fts_term_fallback,
        validate_fts_term_fallback,
    )

    assert FTS_TERM_FALLBACK_SETTING == "recall.fts.term_fallback"
    assert FTS_TERM_FALLBACK_ENV == "MEMFW_RECALL_FTS_TERM_FALLBACK"
    assert FTS_TERM_FALLBACK_VALUES == ("off", "or")
    assert DEFAULT_FTS_TERM_FALLBACK == "off"
    assert validate_fts_term_fallback("off") == "off"
    assert validate_fts_term_fallback("or") == "or"

    cfg_or = {"recall": {"fts": {"term_fallback": "or"}}}
    cfg_off = {"recall": {"fts": {"term_fallback": "off"}}}
    assert resolve_fts_term_fallback(environ={}, config={}) == "off"
    assert resolve_fts_term_fallback(environ={}, config=cfg_or) == "or"
    assert resolve_fts_term_fallback(environ={FTS_TERM_FALLBACK_ENV: ""}, config=cfg_or) == "or"
    assert resolve_fts_term_fallback(environ={FTS_TERM_FALLBACK_ENV: "off"}, config=cfg_or) == "off"
    assert resolve_fts_term_fallback(environ={FTS_TERM_FALLBACK_ENV: "or"}, config=cfg_off) == "or"
    assert (
        resolve_fts_term_fallback(
            explicit="off",
            environ={FTS_TERM_FALLBACK_ENV: "or"},
            config=cfg_or,
        )
        == "off"
    )
    assert (
        resolve_fts_term_fallback(
            explicit="or",
            environ={FTS_TERM_FALLBACK_ENV: "off"},
            config=cfg_off,
        )
        == "or"
    )
    assert (
        resolve_fts_term_fallback(
            explicit=None,
            environ={FTS_TERM_FALLBACK_ENV: "or"},
            config=cfg_off,
        )
        == "or"
    )

    assert quoted_or_fts_query("How many filaments?") == '"How" OR "many" OR "filaments"'
    assert quoted_or_fts_query("Word word") == '"Word"'
    assert quoted_or_fts_query("???") is None


def test_default_is_off_across_components(tmp_path: Path) -> None:
    """Scenario: default is off across SimpleFtsProvider, RecallKernel, settings, and Runtime."""
    repo = _build_synthetic_vault(tmp_path)
    conn, provider = _make_unicode61_provider()
    try:
        assert provider.term_fallback == "off"
        resolvers = {"memory_id": _MemoryResolver(_metas_for(_SYNTH_DOCS))}
        kernel = RecallKernel([provider], resolvers=resolvers)
        assert kernel.fts_term_fallback == "off"

        settings = resolve_settings(environ={})
        assert settings.fts_term_fallback is None

        runtime = build_runtime(repo.root, fts_term_fallback=settings.fts_term_fallback)
        assert runtime.fts_term_fallback() == "off"
        assert build_runtime(tmp_path / "missing-vault").fts_term_fallback() == "off"
        built_kernel = runtime.build_recall_kernel(repo)
        assert built_kernel.fts_term_fallback == "off"
    finally:
        conn.close()


def test_precedence_across_provider_kernel_settings_and_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement: FTS term fallback setting — explicit > env > vault.yaml > off."""
    repo_or = _build_synthetic_vault(
        tmp_path / "yaml_or",
        extra_yaml='recall:\n  fts:\n    term_fallback: "or"\n',
    )
    repo_off = _build_synthetic_vault(
        tmp_path / "yaml_off",
        extra_yaml='recall:\n  fts:\n    term_fallback: "off"\n',
    )

    # vault.yaml alone
    assert build_runtime(repo_or.root).fts_term_fallback() == "or"
    assert build_runtime(repo_or.root).build_recall_kernel(repo_or).fts_term_fallback == "or"
    assert Gateway(repo_or.root).runtime.fts_term_fallback() == "or"
    assert build_runtime(repo_off.root).fts_term_fallback() == "off"

    # Empty env does not override vault.yaml
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "")
    assert build_runtime(repo_or.root).fts_term_fallback() == "or"

    # Env overrides vault.yaml
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "off")
    assert build_runtime(repo_or.root).fts_term_fallback() == "off"
    assert resolve_settings().fts_term_fallback == "off"

    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "or")
    assert build_runtime(repo_off.root).fts_term_fallback() == "or"
    assert Gateway(repo_off.root).runtime.fts_term_fallback() == "or"
    assert resolve_settings().fts_term_fallback == "or"

    conn_env, prov_env = _make_unicode61_provider()
    try:
        assert prov_env.term_fallback == "or"
        kernel_env = RecallKernel(
            [prov_env], resolvers={"memory_id": _MemoryResolver(_metas_for(_SYNTH_DOCS))}
        )
        assert kernel_env.fts_term_fallback == "or"
    finally:
        conn_env.close()

    # Explicit overrides env and vault.yaml
    assert resolve_settings(fts_term_fallback="off").fts_term_fallback == "off"
    assert build_runtime(repo_or.root, fts_term_fallback="off").fts_term_fallback() == "off"
    assert (
        build_runtime(repo_or.root, fts_term_fallback="off")
        .build_recall_kernel(repo_or)
        .fts_term_fallback
        == "off"
    )

    conn_exp, prov_exp = _make_unicode61_provider(term_fallback="off")
    try:
        assert prov_exp.term_fallback == "off"
        kernel_exp = RecallKernel(
            [prov_exp],
            resolvers={"memory_id": _MemoryResolver(_metas_for(_SYNTH_DOCS))},
            fts_term_fallback="off",
        )
        assert kernel_exp.fts_term_fallback == "off"
    finally:
        conn_exp.close()

    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "off")
    assert resolve_settings(fts_term_fallback="or").fts_term_fallback == "or"
    assert build_runtime(repo_off.root, fts_term_fallback="or").fts_term_fallback() == "or"


def test_parse_wiring_and_runtime_support_top_level_recall_without_runtime_section(
    tmp_path: Path,
) -> None:
    """Top-level ``recall.fts.term_fallback`` works with no/empty ``runtime:`` sections."""
    root = tmp_path / "w"
    assert parse_wiring({}, root=root) == RecallWiring()
    assert parse_wiring({"recall": None}, root=root) == RecallWiring()
    assert parse_wiring({"recall": {"fts": None}}, root=root) == RecallWiring()
    assert parse_wiring({"recall": {"fts": {"term_fallback": None}}}, root=root) == RecallWiring()

    for config in (
        {"recall": {"fts": {"term_fallback": "or"}}},
        {"runtime": None, "recall": {"fts": {"term_fallback": "or"}}},
        {"runtime": {}, "recall": {"fts": {"term_fallback": "or"}}},
        {"runtime": {"recall": None}, "recall": {"fts": {"term_fallback": "or"}}},
        {"runtime": {"recall": {}}, "recall": {"fts": {"term_fallback": "or"}}},
    ):
        assert parse_wiring(config, root=root) == RecallWiring(fts_term_fallback="or"), config

    for label, extra in (
        ("no_runtime", 'recall:\n  fts:\n    term_fallback: "or"\n'),
        ("empty_runtime", 'runtime: {}\nrecall:\n  fts:\n    term_fallback: "or"\n'),
        (
            "empty_runtime_recall",
            'runtime:\n  recall: {}\nrecall:\n  fts:\n    term_fallback: "or"\n',
        ),
    ):
        repo = _build_synthetic_vault(tmp_path / label, extra_yaml=extra)
        assert build_runtime(repo.root).fts_term_fallback() == "or", label


@pytest.mark.parametrize(
    ("bad_value", "forbidden"),
    [
        ("maybe", ("maybe",)),
        ("", ()),
        (" ", ()),
        (" or ", ()),
        ("OR", ("OR",)),
        (False, ()),
        (True, ()),
        (123, ("123",)),
        (["or"], ()),
        ("/fake/secret/path", ("/fake/secret/path", "secret")),
    ],
)
def test_invalid_explicit_values_rejected_across_all_entrypoints(
    tmp_path: Path, bad_value: Any, forbidden: tuple[str, ...]
) -> None:
    """Scenario: invalid value rejected — explicit argument checks fail closed without paths."""
    from memfw.ports.fts import validate_fts_term_fallback

    repo = _build_synthetic_vault(tmp_path)
    extra_forbidden = (*forbidden, str(tmp_path))

    with pytest.raises(ValueError) as exc_ports:
        validate_fts_term_fallback(bad_value)
    _assert_safe_config_error(str(exc_ports.value), forbidden=extra_forbidden)

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        with pytest.raises(ValueError) as exc_prov:
            SimpleFtsProvider(
                conn, loader=_refuse_simple, segment=lambda _t: "", term_fallback=bad_value
            )
        _assert_safe_config_error(str(exc_prov.value), forbidden=extra_forbidden)

        base_prov = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
        with pytest.raises(ValueError) as exc_with:
            base_prov.with_term_fallback(bad_value)
        _assert_safe_config_error(str(exc_with.value), forbidden=extra_forbidden)

        with pytest.raises(ValueError) as exc_kern:
            RecallKernel(
                [base_prov],
                resolvers={"memory_id": _MemoryResolver({})},
                fts_term_fallback=bad_value,
            )
        _assert_safe_config_error(str(exc_kern.value), forbidden=extra_forbidden)
    finally:
        conn.close()

    with pytest.raises(ValueError) as exc_settings:
        resolve_settings(fts_term_fallback=bad_value, environ={})
    _assert_safe_config_error(str(exc_settings.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_rt:
        build_runtime(repo.root, fts_term_fallback=bad_value)
    _assert_safe_config_error(str(exc_rt.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_builtin:
        FtsProvider(repo.root, term_fallback=bad_value)
    _assert_safe_config_error(str(exc_builtin.value), forbidden=extra_forbidden)


@pytest.mark.parametrize(
    ("bad_env", "forbidden"),
    [
        ("maybe", ("maybe",)),
        (" ", ()),
        (" or ", ()),
        ("OR", ("OR",)),
        ("/fake/secret/path", ("/fake/secret/path", "secret")),
    ],
)
def test_invalid_env_rejected_fail_closed_across_all_setup_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_env: str, forbidden: tuple[str, ...]
) -> None:
    """Scenario: invalid value rejected — bad ``MEMFW_RECALL_FTS_TERM_FALLBACK`` fails closed."""
    repo = _build_synthetic_vault(tmp_path)
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", bad_env)
    extra_forbidden = (*forbidden, str(tmp_path))

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        with pytest.raises(ValueError) as exc_prov:
            SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
        _assert_safe_config_error(str(exc_prov.value), forbidden=extra_forbidden)

        monkeypatch.delenv("MEMFW_RECALL_FTS_TERM_FALLBACK")
        clean_prov = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
        monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", bad_env)

        with pytest.raises(ValueError) as exc_kern:
            RecallKernel([clean_prov], resolvers={"memory_id": _MemoryResolver({})})
        _assert_safe_config_error(str(exc_kern.value), forbidden=extra_forbidden)
    finally:
        conn.close()

    with pytest.raises(ValueError) as exc_settings:
        resolve_settings()
    _assert_safe_config_error(str(exc_settings.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_rt:
        build_runtime(repo.root)
    _assert_safe_config_error(str(exc_rt.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_gw:
        Gateway(repo.root)
    _assert_safe_config_error(str(exc_gw.value), forbidden=extra_forbidden)


@pytest.mark.parametrize(
    ("yaml_snippet", "forbidden"),
    [
        ('recall:\n  fts:\n    term_fallback: "maybe"\n', ("maybe",)),
        ('recall:\n  fts:\n    term_fallback: ""\n', ()),
        ('recall:\n  fts:\n    term_fallback: " "\n', ()),
        ('recall:\n  fts:\n    term_fallback: " or "\n', ()),
        ('recall:\n  fts:\n    term_fallback: "OR"\n', ("OR",)),
        ("recall:\n  fts:\n    term_fallback: off\n", ()),  # PyYAML 1.1 bool False
        ("recall:\n  fts:\n    term_fallback: on\n", ()),  # PyYAML 1.1 bool True
        (
            'recall:\n  fts:\n    term_fallback: "/fake/secret/path"\n',
            ("/fake/secret/path", "secret"),
        ),
        ("recall: bad\n", ()),
        ("recall:\n  fts: bad\n", ()),
    ],
)
def test_invalid_vault_yaml_rejected_fail_closed(
    tmp_path: Path, yaml_snippet: str, forbidden: tuple[str, ...]
) -> None:
    """Invalid ``vault.yaml`` values (unquoted YAML ``off``, non-mappings) fail closed."""
    repo = _build_synthetic_vault(tmp_path, extra_yaml=yaml_snippet)
    parsed = yaml.safe_load((repo.root / "vault.yaml").read_text(encoding="utf-8"))
    extra_forbidden = (*forbidden, str(tmp_path))

    with pytest.raises(RecallAdapterError) as exc_wiring:
        parse_wiring(parsed, root=repo.root)
    assert isinstance(exc_wiring.value, ValueError)
    _assert_safe_config_error(str(exc_wiring.value), forbidden=extra_forbidden)

    runtime = build_runtime(repo.root)
    with pytest.raises(RecallAdapterError) as exc_rt:
        runtime.fts_term_fallback()
    _assert_safe_config_error(str(exc_rt.value), forbidden=extra_forbidden)

    with pytest.raises(RecallAdapterError) as exc_kernel:
        runtime.build_recall_kernel(repo)
    _assert_safe_config_error(str(exc_kernel.value), forbidden=extra_forbidden)

    with pytest.raises(RecallAdapterError) as exc_query:
        runtime.recall_query("filaments")
    _assert_safe_config_error(str(exc_query.value), forbidden=extra_forbidden)


@pytest.mark.parametrize(
    ("bad_env", "forbidden"),
    [
        ("maybe", ("maybe",)),
        (" ", ()),
        (" or ", ()),
        ("OR", ("OR",)),
        ("/fake/secret/path", ("/fake/secret/path", "secret")),
    ],
)
def test_cli_invalid_env_exits_2_without_stack_or_path_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_env: str, forbidden: tuple[str, ...]
) -> None:
    """CLI ``memfw recall`` and ``memfw search`` exit 2 with path-free error on bad env."""
    repo = _build_synthetic_vault(tmp_path)
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", bad_env)
    runner = CliRunner(env=TERMINAL_ENV)
    extra_forbidden = (*forbidden, str(tmp_path), str(repo.root))

    for subcommand in ("recall", "search"):
        result = runner.invoke(app, [subcommand, "filaments", "--root", str(repo.root), "--json"])
        assert result.exit_code == 2, (subcommand, result.output)
        assert result.exception is None or isinstance(result.exception, SystemExit)
        _assert_safe_config_error(result.output, forbidden=extra_forbidden)


@pytest.mark.parametrize(
    ("yaml_snippet", "forbidden"),
    [
        ('recall:\n  fts:\n    term_fallback: "maybe"\n', ("maybe",)),
        ("recall:\n  fts:\n    term_fallback: off\n", ()),
        ("recall: bad\n", ()),
        ("recall:\n  fts: bad\n", ()),
        (
            'recall:\n  fts:\n    term_fallback: "/fake/secret/path"\n',
            ("/fake/secret/path", "secret"),
        ),
    ],
)
def test_cli_invalid_vault_yaml_exits_2_without_stack_or_path_leaks(
    tmp_path: Path, yaml_snippet: str, forbidden: tuple[str, ...]
) -> None:
    """CLI ``memfw recall`` / ``memfw search --mode two_stage`` exit 2 on bad ``vault.yaml``."""
    repo = _build_synthetic_vault(tmp_path, extra_yaml=yaml_snippet)
    runner = CliRunner(env=TERMINAL_ENV)
    extra_forbidden = (*forbidden, str(tmp_path), str(repo.root))

    for args in (
        ["recall", "filaments", "--root", str(repo.root), "--json"],
        ["search", "filaments", "--root", str(repo.root), "--mode", "two_stage", "--json"],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 2, (args, result.output)
        assert result.exception is None or isinstance(result.exception, SystemExit)
        _assert_safe_config_error(result.output, forbidden=extra_forbidden)


def test_cli_valid_term_fallback_settings_succeed(tmp_path: Path) -> None:
    """CLI ``memfw recall`` / ``memfw search --mode two_stage`` succeed on ``or`` / ``off``."""
    runner = CliRunner(env=TERMINAL_ENV)
    for mode_val in ("off", "or"):
        repo = _build_synthetic_vault(
            tmp_path / mode_val,
            extra_yaml=f'recall:\n  fts:\n    term_fallback: "{mode_val}"\n',
        )
        res_recall = runner.invoke(app, ["recall", "filaments", "--root", str(repo.root), "--json"])
        assert res_recall.exit_code == 0, res_recall.output
        assert "doc-filaments" in {row["id"] for row in json.loads(res_recall.stdout)["results"]}

        res_search = runner.invoke(
            app, ["search", "filaments", "--root", str(repo.root), "--mode", "two_stage", "--json"]
        )
        assert res_search.exit_code == 0, res_search.output
        assert "doc-filaments" in {row["id"] for row in json.loads(res_search.stdout)["results"]}


# ---------------------------------------------------------------------------
# 2. Off keeps current behavior byte-identical
# ---------------------------------------------------------------------------


_PARITY_QUERIES: tuple[str, ...] = (
    "filaments",
    "nonexistent",
    "Moss Ladder filaments",
    "Moss nonexistent_term",
    "How many filaments does the river sketch use?",
    "Moss Ladder filaments?",
    'river "sketch',
    "NEAR(north star)",
    "col:river",
    "???",
    '"north star"',
    "moss OR missing_token",
    "moss NOT ladder",
    "Moss Ladder filaments trail marker",
    "木牌潮汐",
    "BM25 算法？",
)


def test_baseline_invariance_unconfigured_simple_fts_and_cjk() -> None:
    """Baseline invariance (pre-switch): default ``SimpleFtsProvider`` all-terms & CJK behaviour."""
    conn, provider = _make_unicode61_provider()
    try:
        hits, matches, _ = _trace_search(conn, provider, "Moss Ladder filaments")
        assert [c.ref for c in hits] == ["doc_all", "doc_all_two"]
        assert [c.ref for c in hits] == _native_ids(conn, "Moss Ladder filaments")
        assert len(matches) == 1

        nl_hits, _, _ = _trace_search(
            conn, provider, "How many filaments does the river sketch use?"
        )
        assert nl_hits == []

        miss_hits, miss_matches, _ = _trace_search(conn, provider, "nonexistent")
        assert miss_hits == []
        assert len(miss_matches) == 1

        cjk_hits, cjk_matches, _ = _trace_search(conn, provider, "木牌潮汐")
        assert [c.ref for c in cjk_hits] == ["doc_cjk_1"]
        assert len(cjk_matches) == 1 and " AND " in cjk_matches[0]
    finally:
        conn.close()


def test_baseline_invariance_builtin_fts_and_mode_fts(tmp_path: Path) -> None:
    """Baseline invariance (pre-switch): ``FtsProvider`` matches ``runtime.search(mode='fts')``."""
    repo = _build_synthetic_vault(tmp_path)
    runtime = build_runtime(repo.root)
    provider = FtsProvider(repo.root)
    for query in (
        "filaments",
        "Moss Ladder filaments",
        "How many filaments does the river sketch use?",
    ):
        fts_payload = runtime.search(query, limit=10, mode="fts")
        cands = list(provider.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None))
        assert [c.ref for c in cands] == [row["id"] for row in fts_payload["results"]]


@pytest.mark.parametrize("backend", ["unicode61", "simple_echo", "simple_structured"])
def test_off_is_byte_identical_to_baseline_simple_fts_provider(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: byte-identical results when off — candidates, order, scores, SQL match count."""

    def _build(**kwargs: Any) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
        if backend == "unicode61":
            return _make_unicode61_provider(**kwargs)
        if backend == "simple_echo":
            return _make_simple_mock_provider(**kwargs)
        return _make_simple_mock_provider(segment=_structured_and_segment, **kwargs)

    conn_default, prov_default = _build()
    conn_explicit, prov_explicit = _build(term_fallback="off")
    conn_switched, prov_switched = _build(term_fallback="or")
    prov_switched = prov_switched.with_term_fallback("off")
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "off")
    conn_env, prov_env = _build()

    try:
        for query in _PARITY_QUERIES:
            base_cands, base_matches, _ = _trace_search(conn_default, prov_default, query)
            exp_cands, exp_matches, _ = _trace_search(conn_explicit, prov_explicit, query)
            env_cands, env_matches, _ = _trace_search(conn_env, prov_env, query)
            sw_cands, sw_matches, _ = _trace_search(conn_switched, prov_switched, query)

            base_shape = _candidate_shape(base_cands)
            assert _candidate_shape(exp_cands) == base_shape, (backend, query)
            assert _candidate_shape(env_cands) == base_shape, (backend, query)
            assert _candidate_shape(sw_cands) == base_shape, (backend, query)

            for index, cand in enumerate(exp_cands):
                assert cand.score == pytest.approx(1.0 / (index + 1))
                assert cand.rank == index + 1

            assert exp_matches == base_matches, (backend, query)
            assert env_matches == base_matches, (backend, query)
            assert sw_matches == base_matches, (backend, query)
    finally:
        conn_default.close()
        conn_explicit.close()
        conn_switched.close()
        conn_env.close()


def test_quoted_yaml_off_matches_default_runtime_and_kernel(tmp_path: Path) -> None:
    """Requirement: Off keeps baseline when ``vault.yaml`` sets ``term_fallback: "off"``."""
    repo_default = _build_synthetic_vault(tmp_path / "default")
    repo_off = _build_synthetic_vault(
        tmp_path / "yaml_off",
        extra_yaml='recall:\n  fts:\n    term_fallback: "off"\n',
    )
    rt_default = build_runtime(repo_default.root)
    rt_off = build_runtime(repo_off.root)
    assert rt_off.fts_term_fallback() == "off"
    k_default = rt_default.build_recall_kernel(repo_default)
    k_off = rt_off.build_recall_kernel(repo_off)
    assert k_off.fts_term_fallback == "off"

    for query in (
        "filaments",
        "Moss Ladder filaments",
        "How many filaments does the river sketch use?",
    ):
        assert rt_off.search(query, limit=10, mode="two_stage")["results"] == rt_default.search(
            query, limit=10, mode="two_stage"
        )["results"]
        assert k_off.search(query, _kernel_boundary()).ids == k_default.search(
            query, _kernel_boundary()
        ).ids


def test_builtin_fts_provider_and_mode_fts_parity_unaffected_by_term_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``FtsProvider`` (``builtin.py``) and ``mode=fts`` stay identical under ``off`` and ``or``."""
    repo = _build_synthetic_vault(tmp_path)
    p_default = FtsProvider(repo.root)
    p_off = FtsProvider(repo.root, term_fallback="off")
    p_or = FtsProvider(repo.root, term_fallback="or")
    assert p_off.with_change_event_mode("include").term_fallback == "off"
    assert p_or.with_change_event_mode("include").term_fallback == "or"

    for query in (
        "filaments",
        "Moss Ladder filaments",
        "How many filaments does the river sketch use?",
    ):
        base = _candidate_shape(
            p_default.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
        )
        assert (
            _candidate_shape(
                p_off.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
            )
            == base
        )
        assert (
            _candidate_shape(
                p_or.search(query, limit=10, budget=RecallBudget(), tenant="", as_of=None)
            )
            == base
        )

    baseline_fts = build_runtime(repo.root).search(
        "How many filaments does the river sketch use?", limit=10, mode="fts"
    )["results"]
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "or")
    or_fts = build_runtime(repo.root).search(
        "How many filaments does the river sketch use?", limit=10, mode="fts"
    )["results"]
    assert or_fts == baseline_fts


# ---------------------------------------------------------------------------
# 3. Non-CJK all-terms-then-any fallback (term_fallback="or")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["unicode61", "simple_echo", "simple_structured"])
def test_or_all_terms_hit_is_unchanged_and_short_circuits(backend: str) -> None:
    """Scenario: all-terms hit is unchanged (same candidates, order, scores, and 1 MATCH query)."""

    def _build(mode: str) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
        if backend == "unicode61":
            return _make_unicode61_provider(term_fallback=mode)
        if backend == "simple_echo":
            return _make_simple_mock_provider(term_fallback=mode)
        return _make_simple_mock_provider(segment=_structured_and_segment, term_fallback=mode)

    conn_off, prov_off = _build("off")
    conn_or, prov_or = _build("or")
    queries = (
        ("Moss Ladder filaments", '"north star"')
        if backend == "simple_structured"
        else ("Moss Ladder filaments", '"north star"', "moss OR missing_token")
    )
    try:
        for query in queries:
            off_cands, off_matches, _ = _trace_search(conn_off, prov_off, query)
            or_cands, or_matches, _ = _trace_search(conn_or, prov_or, query)
            assert len(off_cands) >= 1
            assert _candidate_shape(or_cands) == _candidate_shape(off_cands), (backend, query)
            assert len(or_matches) == 1, (backend, query, or_matches)
            assert or_matches == off_matches, (backend, query)
            assert "doc_filaments_only" not in [c.ref for c in or_cands]
    finally:
        conn_off.close()
        conn_or.close()


@pytest.mark.parametrize("backend", ["unicode61", "simple_echo", "simple_structured"])
def test_or_falls_back_to_any_term_on_nl_question_with_bm25_order_and_ok_status(
    backend: str,
) -> None:
    """Scenario: falls back to any-term — NL question retrieves partial matches, status ok."""
    question = "How many filaments does the river sketch use?"
    single_match_docs = {
        "doc_filaments_only": _SYNTH_DOCS["doc_filaments_only"],
        "doc_noise": _SYNTH_DOCS["doc_noise"],
    }

    def _build(docs: Mapping[str, str], mode: str) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
        if backend == "unicode61":
            return _make_unicode61_provider(docs, term_fallback=mode)
        if backend == "simple_echo":
            return _make_simple_mock_provider(docs, term_fallback=mode)
        return _make_simple_mock_provider(docs, segment=_structured_and_segment, term_fallback=mode)

    # Single partial match: only doc_filaments_only contains "filaments"
    conn_off, prov_off = _build(single_match_docs, "off")
    conn_or, prov_or = _build(single_match_docs, "or")
    try:
        assert _trace_search(conn_off, prov_off, question)[0] == []
        assert prov_or.available().available is True
        cands, _matches, _ = _trace_search(conn_or, prov_or, question)
        assert [c.ref for c in cands] == ["doc_filaments_only"]

        kernel = RecallKernel(
            [prov_or], resolvers={"memory_id": _MemoryResolver(_metas_for(single_match_docs))}
        )
        outcome = kernel.search(question, _kernel_boundary())
        assert outcome.found is True
        assert outcome.partial is False
        assert outcome.ids == ["doc_filaments_only"]
        assert outcome.scope[0].source == "fts"
        assert outcome.scope[0].status == "ok"
        assert outcome.scope[0].reason == ""
    finally:
        conn_off.close()
        conn_or.close()

    # Multi-doc partial matches: check FTS5 BM25 rank ordering
    rank_docs = {
        "doc_river_sketch": _SYNTH_DOCS["doc_river_sketch"],
        "doc_filaments_only": _SYNTH_DOCS["doc_filaments_only"],
        "doc_noise": _SYNTH_DOCS["doc_noise"],
    }
    conn_rank, prov_rank = _build(rank_docs, "or")
    try:
        cands, _, _ = _trace_search(conn_rank, prov_rank, question)
        expected_ids = _native_ids(
            conn_rank,
            '"How" OR "many" OR "filaments" OR "does" OR "the" OR "river" OR "sketch" OR "use"',
        )
        assert expected_ids == ["doc_river_sketch", "doc_filaments_only"]
        assert [c.ref for c in cands] == expected_ids
        assert [c.score for c in cands] == [1.0, 0.5]
        assert [c.rank for c in cands] == [1, 2]
    finally:
        conn_rank.close()


def test_or_has_no_16_term_cap_on_long_non_cjk_question() -> None:
    """Requirement: Non-CJK all-terms-then-any fallback keeps terms beyond position 16."""
    long_question = (
        "alpha bravo charlie delta echo foxtrot golf hotel india juliet "
        "kilo lima mike november oscar papa quebec filaments sierra tango?"
    )
    docs = {
        "doc_filaments_only": _SYNTH_DOCS["doc_filaments_only"],
        "doc_noise": _SYNTH_DOCS["doc_noise"],
    }
    conn, provider = _make_unicode61_provider(docs, term_fallback="or")
    try:
        cands, _, _ = _trace_search(conn, provider, long_question)
        assert [c.ref for c in cands] == ["doc_filaments_only"]
    finally:
        conn.close()


@pytest.mark.parametrize("backend", ["unicode61", "simple_echo", "simple_structured"])
def test_or_multi_term_zero_hit_runs_at_most_one_extra_or_query(backend: str) -> None:
    """Multi-term 0-hit executes Step 1 + at most 1 extra ``OR`` query (<= 2 for clean query)."""

    def _build(mode: str) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
        if backend == "unicode61":
            return _make_unicode61_provider(term_fallback=mode)
        if backend == "simple_echo":
            return _make_simple_mock_provider(term_fallback=mode)
        return _make_simple_mock_provider(segment=_structured_and_segment, term_fallback=mode)

    conn_off, prov_off = _build("off")
    conn_or, prov_or = _build("or")
    try:
        clean_off, clean_off_matches, _ = _trace_search(
            conn_off, prov_off, "missing_alpha missing_beta"
        )
        clean_or, clean_or_matches, _ = _trace_search(
            conn_or, prov_or, "missing_alpha missing_beta"
        )
        assert clean_off == [] and clean_or == []
        assert len(clean_off_matches) == 1
        assert len(clean_or_matches) == 2, clean_or_matches
        assert '"missing_alpha" OR "missing_beta"' in clean_or_matches[1]

        _, punct_off_matches, _ = _trace_search(
            conn_off, prov_off, "missing_alpha missing_beta?"
        )
        punct_or, punct_or_matches, _ = _trace_search(
            conn_or, prov_or, "missing_alpha missing_beta?"
        )
        assert punct_or == []
        assert len(punct_or_matches) == len(punct_off_matches) + 1

        zero_lim, zero_lim_matches, _ = _trace_search(
            conn_or, prov_or, "missing_alpha missing_beta", limit=0
        )
        assert zero_lim == []
        assert len(zero_lim_matches) <= 1
        assert all(" OR " not in stmt for stmt in zero_lim_matches)
    finally:
        conn_off.close()
        conn_or.close()


@pytest.mark.parametrize("backend", ["unicode61", "simple_echo", "simple_structured"])
@pytest.mark.parametrize(
    ("query", "expected_match_count"),
    [
        ("nonexistent", 1),
        ("nonexistent?", None),  # Step 1 syntax retry may run 1 or 2; Step 2 must not run
        ("nonexistent nonexistent", 1),
        ("Word word", 1),
        ("???", 1),
        ("   ", 0),
    ],
)
def test_or_single_term_duplicate_and_punct_do_not_double_query(
    backend: str, query: str, expected_match_count: int | None
) -> None:
    """Scenario: single term does not double-query (single, duplicate, and punct-only queries)."""

    def _build(mode: str) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
        if backend == "unicode61":
            return _make_unicode61_provider(term_fallback=mode)
        if backend == "simple_echo":
            return _make_simple_mock_provider(term_fallback=mode)
        return _make_simple_mock_provider(segment=_structured_and_segment, term_fallback=mode)

    conn_off, prov_off = _build("off")
    conn_or, prov_or = _build("or")
    try:
        off_cands, off_matches, _ = _trace_search(conn_off, prov_off, query)
        or_cands, or_matches, _ = _trace_search(conn_or, prov_or, query)
        assert off_cands == [] and or_cands == []
        assert or_matches == off_matches, (backend, query, or_matches, off_matches)
        assert all(" OR " not in stmt for stmt in or_matches)
        if expected_match_count is not None:
            assert len(or_matches) == expected_match_count, (backend, query, or_matches)
    finally:
        conn_off.close()
        conn_or.close()


@pytest.mark.parametrize(
    "query",
    [
        "木牌潮汐",
        "北京...天气",
        "北京 天气 地铁",
        "北京",
        "BM25 算法？",
        "不存在的词",
        "BM25 不存在词",
    ],
)
def test_or_cjk_path_untouched_unicode61_fallback(query: str) -> None:
    """Scenario: CJK path untouched under ``unicode61`` fallback."""
    docs = {
        **_CJK_DOCS,
        "doc_cjk_1": _SYNTH_DOCS["doc_cjk_1"],
        "doc_cjk_2": _SYNTH_DOCS["doc_cjk_2"],
    }
    conn_off, prov_off = _make_unicode61_provider(docs, term_fallback="off")
    conn_or, prov_or = _make_unicode61_provider(docs, term_fallback="or")
    try:
        off_cands, off_matches, _ = _trace_search(conn_off, prov_off, query)
        or_cands, or_matches, _ = _trace_search(conn_or, prov_or, query)
        assert _candidate_shape(or_cands) == _candidate_shape(off_cands), query
        assert or_matches == off_matches, (query, or_matches, off_matches)
    finally:
        conn_off.close()
        conn_or.close()


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("query", ["木牌潮汐", "完全不存在的中文词", "BM25 不存在词"])
def test_or_cjk_path_untouched_simple_mock(structured: bool, query: str) -> None:
    """Scenario: CJK path untouched under ``simple`` (echo and structured segmenter)."""
    seg = _structured_and_segment if structured else (lambda text: text)
    conn_off, prov_off = _make_simple_mock_provider(_SYNTH_DOCS, segment=seg, term_fallback="off")
    conn_or, prov_or = _make_simple_mock_provider(_SYNTH_DOCS, segment=seg, term_fallback="or")
    try:
        off_cands, off_matches, _ = _trace_search(conn_off, prov_off, query)
        or_cands, or_matches, _ = _trace_search(conn_or, prov_or, query)
        assert _candidate_shape(or_cands) == _candidate_shape(off_cands), query
        assert or_matches == off_matches, (query, or_matches, off_matches)
    finally:
        conn_off.close()
        conn_or.close()


def test_with_term_fallback_skips_virtual_table_recreation_and_kernel_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``with_term_fallback`` never re-runs ``CREATE VIRTUAL TABLE``; kernel honours precedence."""
    question = "How many filaments does the river sketch use?"
    docs = {
        "doc_filaments_only": _SYNTH_DOCS["doc_filaments_only"],
        "doc_noise": _SYNTH_DOCS["doc_noise"],
    }
    resolvers = {"memory_id": _MemoryResolver(_metas_for(docs))}
    conn, base = _make_unicode61_provider(docs)
    try:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            as_or = base.with_term_fallback("or")
            as_off = as_or.with_term_fallback("off")
        finally:
            conn.set_trace_callback(None)
        assert not any("CREATE VIRTUAL TABLE" in s.upper() for s in statements), statements
        assert base.term_fallback == "off"
        assert as_or.term_fallback == "or"
        assert as_off.term_fallback == "off"
        or_cands = as_or.search(question, limit=10, budget=RecallBudget(), tenant="", as_of=None)
        assert [c.ref for c in or_cands] == ["doc_filaments_only"]
        assert as_off.search(question, limit=10, budget=RecallBudget(), tenant="", as_of=None) == []

        # 1) Unset provider + env="or" -> kernel adapts provider to "or"
        monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "or")
        k_env = RecallKernel([base], resolvers=resolvers)
        assert k_env.fts_term_fallback == "or"
        assert k_env.search(question, _kernel_boundary()).ids == ["doc_filaments_only"]

        # 2) Explicit provider "off" + env="or" (kernel unset) -> keeps provider's explicit "off"
        conn_exp, prov_exp_off = _make_unicode61_provider(docs, term_fallback="off")
        try:
            k_respect = RecallKernel([prov_exp_off], resolvers=resolvers)
            assert k_respect.search(question, _kernel_boundary()).ids == []

            # 3) Explicit kernel "or" overrides explicit provider "off"
            k_override_or = RecallKernel(
                [prov_exp_off], resolvers=resolvers, fts_term_fallback="or"
            )
            assert k_override_or.search(question, _kernel_boundary()).ids == ["doc_filaments_only"]
        finally:
            conn_exp.close()

        # 4) Explicit provider "or" + unset kernel & unset env -> keeps provider's explicit "or"
        monkeypatch.delenv("MEMFW_RECALL_FTS_TERM_FALLBACK")
        conn_exp_or, prov_exp_or = _make_unicode61_provider(docs, term_fallback="or")
        try:
            k_keep_or = RecallKernel([prov_exp_or], resolvers=resolvers)
            assert k_keep_or.search(question, _kernel_boundary()).ids == ["doc_filaments_only"]

            # 5) Explicit kernel "off" overrides explicit provider "or"
            k_override_off = RecallKernel(
                [prov_exp_or], resolvers=resolvers, fts_term_fallback="off"
            )
            assert k_override_off.search(question, _kernel_boundary()).ids == []
        finally:
            conn_exp_or.close()
    finally:
        conn.close()


def test_or_real_sqlite_error_still_raises_provider_unavailable() -> None:
    """Real SQLite engine errors under ``term_fallback='or'`` still fail closed."""
    conn, provider = _make_unicode61_provider(term_fallback="or")
    try:
        conn.execute("DROP TABLE memfw_boundary_fts")
        with pytest.raises(ProviderUnavailable):
            provider.search(
                "How many filaments does the river sketch use?",
                limit=10,
                budget=RecallBudget(),
                tenant="",
                as_of=None,
            )
    finally:
        conn.close()
