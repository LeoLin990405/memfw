"""Unit tests for A219-4 boolean error wording on ``recall.fts.term_fallback``.

Covers:
- Unquoted YAML booleans (``off``, ``on``, ``yes``, ``no``, ``true``, ``false``) in
  ``vault.yaml`` raising ``RecallAdapterError("bad_fts_term_fallback")`` / ``ValueError``
  with a path-free message stating the value must be a quoted string, before any FTS
  ``MATCH`` executes, and CLI exit code 2.
- Direct Python ``bool`` values (``False``, ``True``) across all public entry points.
- Non-boolean invalid values (strings including quoted ``"true"``/``"false"``, ints
  including ``0`` and ``1``, containers, and non-mapping config sections) preserving the
  exact ``FTS_TERM_FALLBACK_ERROR`` wording without ``"quoted string"``.
- Valid quoted ``"off"`` and ``"or"`` in ``vault.yaml`` and SQL statement counts.
- ``FTS_TERM_FALLBACK_BOOL_ERROR`` constant exports in ``memfw.ports.fts`` and
  ``memfw.recall._ports``.

All fixtures, notes, vaults, and queries are 100% synthetic under ``tmp_path``.
"""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports.fts import (
    FTS_TERM_FALLBACK_ENV,
    FTS_TERM_FALLBACK_ERROR,
    resolve_fts_term_fallback,
    validate_fts_term_fallback,
)
from memfw.ports.types import Candidate, RecallBudget
from memfw.recall.builtin import FtsProvider
from memfw.recall.kernel import RecallKernel
from memfw.recall.policy import MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.simple_fts import SimpleFtsProvider, SimpleUnavailable
from memfw.runtime import Runtime, build_runtime, resolve_settings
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
    "doc_noise": "quiet obsidian lantern",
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
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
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


def _metas_for(docs: Mapping[str, str]) -> dict[str, MemoryMeta]:
    return {
        doc_id: MemoryMeta(memory_id=doc_id, tenant="", status="current", source="vault")
        for doc_id in docs
    }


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
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


def _make_unicode61_provider(
    docs: Mapping[str, str] = _SYNTH_DOCS,
    *,
    term_fallback: Any = None,
) -> tuple[sqlite3.Connection, SimpleFtsProvider]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    provider = SimpleFtsProvider(
        conn,
        loader=_refuse_simple,
        segment=lambda _t: "",
        term_fallback=term_fallback,
    )
    for doc_id, body in docs.items():
        provider.index(doc_id, body)
    return conn, provider


def _trace_simple_search(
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


def _trace_sqlite_connect(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    statements: list[str] = []
    real_connect = sqlite3.connect

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _traced_connect)
    return statements


def _assert_bool_error_message(message: str, *, forbidden: Sequence[str] = ()) -> None:
    assert "recall.fts.term_fallback" in message, message
    assert re.search(r"\boff\b", message), message
    assert re.search(r"\bor\b", message), message
    lowered = message.lower()
    assert "quoted string" in lowered, message
    assert "quot" in lowered, message
    for token in (
        "/fake/secret/path",
        "vault.yaml",
        "~",
        ".py",
        "Traceback",
        "/",
        "\\",
        "True",
        "False",
        "yes",
        "no",
        "on",
        *forbidden,
    ):
        if token:
            assert token not in message, f"Unexpected {token!r} leaked in: {message!r}"


def _assert_non_bool_error_message(
    message: str, *, exact: bool = True, forbidden: Sequence[str] = ()
) -> None:
    lowered = message.lower()
    assert "quoted string" not in lowered, message
    assert "quot" not in lowered, message
    expected = "recall.fts.term_fallback must be 'off' or 'or'"
    if exact:
        assert message == expected, message
    else:
        assert expected in message, message
    for token in (
        "/fake/secret/path",
        "secret",
        "vault.yaml",
        "~",
        ".py",
        "Traceback",
        "/",
        "\\",
        *forbidden,
    ):
        if token:
            assert token not in message, f"Unexpected {token!r} leaked in: {message!r}"


# ---------------------------------------------------------------------------
# 1. vault.yaml bare YAML booleans (A219-4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bare_literal", ["off", "on", "yes", "no", "true", "false"])
def test_vault_yaml_bare_booleans_raise_quoted_string_error(
    tmp_path: Path, bare_literal: str
) -> None:
    """Bare YAML booleans in ``vault.yaml`` raise ``bad_fts_term_fallback`` with quote hint."""
    repo = _build_synthetic_vault(
        tmp_path, extra_yaml=f"recall:\n  fts:\n    term_fallback: {bare_literal}\n"
    )
    parsed = yaml.safe_load((repo.root / "vault.yaml").read_text(encoding="utf-8"))
    assert type(parsed["recall"]["fts"]["term_fallback"]) is bool
    forbidden = (str(tmp_path), str(repo.root))

    with pytest.raises(RecallAdapterError) as exc_wiring:
        parse_wiring(parsed, root=repo.root)
    assert isinstance(exc_wiring.value, ValueError)
    assert exc_wiring.value.code == "bad_fts_term_fallback"
    _assert_bool_error_message(str(exc_wiring.value), forbidden=forbidden)

    runtime = build_runtime(repo.root)

    with pytest.raises(RecallAdapterError) as exc_fallback:
        runtime.fts_term_fallback()
    assert exc_fallback.value.code == "bad_fts_term_fallback"
    _assert_bool_error_message(str(exc_fallback.value), forbidden=forbidden)

    with pytest.raises(RecallAdapterError) as exc_kernel:
        runtime.build_recall_kernel(repo)
    assert exc_kernel.value.code == "bad_fts_term_fallback"
    _assert_bool_error_message(str(exc_kernel.value), forbidden=forbidden)

    with pytest.raises(RecallAdapterError) as exc_query:
        runtime.recall_query("filaments")
    assert exc_query.value.code == "bad_fts_term_fallback"
    _assert_bool_error_message(str(exc_query.value), forbidden=forbidden)


@pytest.mark.parametrize("bare_literal", ["off", "on", "yes", "no", "true", "false"])
def test_vault_yaml_bare_booleans_abort_before_any_fts_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bare_literal: str
) -> None:
    """Bare YAML booleans fail closed before any SQLite FTS ``MATCH`` runs."""
    repo = _build_synthetic_vault(
        tmp_path, extra_yaml=f"recall:\n  fts:\n    term_fallback: {bare_literal}\n"
    )
    statements = _trace_sqlite_connect(monkeypatch)
    runtime = build_runtime(repo.root)

    with pytest.raises(RecallAdapterError) as exc_query:
        runtime.recall_query("filaments")
    assert exc_query.value.code == "bad_fts_term_fallback"
    _assert_bool_error_message(str(exc_query.value), forbidden=(str(tmp_path), str(repo.root)))
    assert not any("MATCH" in stmt.upper() for stmt in statements), statements


@pytest.mark.parametrize("bare_literal", ["off", "on", "yes", "no", "true", "false"])
def test_cli_vault_yaml_bare_booleans_exit_2_with_quoted_string_hint(
    tmp_path: Path, bare_literal: str
) -> None:
    """CLI ``memfw recall`` and ``memfw search --mode two_stage`` exit 2 on bare booleans."""
    repo = _build_synthetic_vault(
        tmp_path, extra_yaml=f"recall:\n  fts:\n    term_fallback: {bare_literal}\n"
    )
    runner = CliRunner(env=TERMINAL_ENV)
    forbidden = (str(tmp_path), str(repo.root))

    for args in (
        ["recall", "filaments", "--root", str(repo.root), "--json"],
        ["search", "filaments", "--root", str(repo.root), "--mode", "two_stage", "--json"],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == 2, (args, result.output)
        assert result.exception is None or isinstance(result.exception, SystemExit)
        _assert_bool_error_message(result.output, forbidden=forbidden)


# ---------------------------------------------------------------------------
# 2. Direct Python bool across every entry point
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bool_val", [False, True])
def test_direct_python_bool_rejected_with_quoted_string_hint_across_entrypoints(
    tmp_path: Path, bool_val: bool
) -> None:
    """Direct ``False`` / ``True`` raises ``ValueError`` with quoted-string hint everywhere."""
    repo = _build_synthetic_vault(tmp_path)
    forbidden = (str(tmp_path), str(repo.root))

    with pytest.raises(ValueError) as exc_validate:
        validate_fts_term_fallback(bool_val)
    _assert_bool_error_message(str(exc_validate.value))

    with pytest.raises(ValueError) as exc_resolve_explicit:
        resolve_fts_term_fallback(explicit=bool_val, environ={}, config={})
    _assert_bool_error_message(str(exc_resolve_explicit.value))

    with pytest.raises(ValueError) as exc_resolve_config:
        resolve_fts_term_fallback(
            environ={}, config={"recall": {"fts": {"term_fallback": bool_val}}}
        )
    _assert_bool_error_message(str(exc_resolve_config.value))

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        init_statements: list[str] = []
        conn.set_trace_callback(init_statements.append)
        try:
            with pytest.raises(ValueError) as exc_provider:
                SimpleFtsProvider(
                    conn,
                    loader=_refuse_simple,
                    segment=lambda _t: "",
                    term_fallback=bool_val,  # type: ignore[arg-type]
                )
        finally:
            conn.set_trace_callback(None)
        _assert_bool_error_message(str(exc_provider.value))
        assert init_statements == []

        base_provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
        with_statements: list[str] = []
        conn.set_trace_callback(with_statements.append)
        try:
            with pytest.raises(ValueError) as exc_with:
                base_provider.with_term_fallback(bool_val)  # type: ignore[arg-type]
        finally:
            conn.set_trace_callback(None)
        _assert_bool_error_message(str(exc_with.value))
        assert with_statements == []

        with pytest.raises(ValueError) as exc_kernel:
            RecallKernel(
                [base_provider],
                resolvers={"memory_id": _MemoryResolver({})},
                fts_term_fallback=bool_val,  # type: ignore[arg-type]
            )
        _assert_bool_error_message(str(exc_kernel.value))
    finally:
        conn.close()

    with pytest.raises(ValueError) as exc_builtin:
        FtsProvider(repo.root, term_fallback=bool_val)  # type: ignore[arg-type]
    _assert_bool_error_message(str(exc_builtin.value), forbidden=forbidden)

    with pytest.raises(ValueError) as exc_runtime_cls:
        Runtime(
            repo.root,
            tenant="",
            allowed_sources=(),
            embedder=None,
            entity_enabled=False,
            fts_term_fallback=bool_val,  # type: ignore[arg-type]
        )
    _assert_bool_error_message(str(exc_runtime_cls.value), forbidden=forbidden)

    with pytest.raises(ValueError) as exc_build_rt:
        build_runtime(
            repo.root,
            fts_term_fallback=bool_val,  # type: ignore[arg-type]
        )
    _assert_bool_error_message(str(exc_build_rt.value), forbidden=forbidden)

    with pytest.raises(ValueError) as exc_settings:
        resolve_settings(
            fts_term_fallback=bool_val,  # type: ignore[arg-type]
            environ={},
        )
    _assert_bool_error_message(str(exc_settings.value))


# ---------------------------------------------------------------------------
# 3. Non-boolean invalid values preserve exact non-bool error behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_value", "forbidden"),
    [
        ("maybe", ("maybe",)),
        ("OR", ("OR",)),
        ("Off", ("Off",)),
        ("", ()),
        (" ", ()),
        (" or ", ()),
        ("/fake/secret/path", ("/fake/secret/path", "secret")),
        ("true", ("true",)),
        ("false", ("false",)),
        (0, ("0",)),
        (1, ("1",)),
        (123, ("123",)),
        (["or"], ()),
    ],
)
def test_non_bool_invalid_values_keep_exact_non_bool_error_across_entrypoints(
    tmp_path: Path, bad_value: Any, forbidden: tuple[str, ...]
) -> None:
    """Non-bool invalid values (including ``0``, ``1``, ``'true'``, ``'false'``) omit quote hint."""
    repo = _build_synthetic_vault(tmp_path)
    extra_forbidden = (*forbidden, str(tmp_path), str(repo.root))

    with pytest.raises(ValueError) as exc_validate:
        validate_fts_term_fallback(bad_value)
    _assert_non_bool_error_message(str(exc_validate.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_resolve_explicit:
        resolve_fts_term_fallback(explicit=bad_value, environ={}, config={})
    _assert_non_bool_error_message(str(exc_resolve_explicit.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_resolve_config:
        resolve_fts_term_fallback(
            environ={}, config={"recall": {"fts": {"term_fallback": bad_value}}}
        )
    _assert_non_bool_error_message(str(exc_resolve_config.value), forbidden=extra_forbidden)

    if isinstance(bad_value, str) and bad_value != "":
        with pytest.raises(ValueError) as exc_resolve_env:
            resolve_fts_term_fallback(
                environ={FTS_TERM_FALLBACK_ENV: bad_value}, config={}
            )
        _assert_non_bool_error_message(str(exc_resolve_env.value), forbidden=extra_forbidden)

        with pytest.raises(ValueError) as exc_settings_env:
            resolve_settings(environ={FTS_TERM_FALLBACK_ENV: bad_value})
        _assert_non_bool_error_message(str(exc_settings_env.value), forbidden=extra_forbidden)

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            with pytest.raises(ValueError) as exc_provider:
                SimpleFtsProvider(
                    conn,
                    loader=_refuse_simple,
                    segment=lambda _t: "",
                    term_fallback=bad_value,
                )
        finally:
            conn.set_trace_callback(None)
        _assert_non_bool_error_message(str(exc_provider.value), forbidden=extra_forbidden)
        assert statements == []

        base_provider = SimpleFtsProvider(conn, loader=_refuse_simple, segment=lambda _t: "")
        with pytest.raises(ValueError) as exc_with:
            base_provider.with_term_fallback(bad_value)
        _assert_non_bool_error_message(str(exc_with.value), forbidden=extra_forbidden)

        with pytest.raises(ValueError) as exc_kernel:
            RecallKernel(
                [base_provider],
                resolvers={"memory_id": _MemoryResolver({})},
                fts_term_fallback=bad_value,
            )
        _assert_non_bool_error_message(str(exc_kernel.value), forbidden=extra_forbidden)
    finally:
        conn.close()

    with pytest.raises(ValueError) as exc_builtin:
        FtsProvider(repo.root, term_fallback=bad_value)
    _assert_non_bool_error_message(str(exc_builtin.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_runtime_cls:
        Runtime(
            repo.root,
            tenant="",
            allowed_sources=(),
            embedder=None,
            entity_enabled=False,
            fts_term_fallback=bad_value,
        )
    _assert_non_bool_error_message(str(exc_runtime_cls.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_build_rt:
        build_runtime(repo.root, fts_term_fallback=bad_value)
    _assert_non_bool_error_message(str(exc_build_rt.value), forbidden=extra_forbidden)

    with pytest.raises(ValueError) as exc_settings:
        resolve_settings(fts_term_fallback=bad_value, environ={})
    _assert_non_bool_error_message(str(exc_settings.value), forbidden=extra_forbidden)


@pytest.mark.parametrize(
    ("yaml_snippet", "forbidden"),
    [
        ('recall:\n  fts:\n    term_fallback: "maybe"\n', ("maybe",)),
        ('recall:\n  fts:\n    term_fallback: "OR"\n', ("OR",)),
        ('recall:\n  fts:\n    term_fallback: "Off"\n', ("Off",)),
        ('recall:\n  fts:\n    term_fallback: ""\n', ()),
        ('recall:\n  fts:\n    term_fallback: " "\n', ()),
        ('recall:\n  fts:\n    term_fallback: " or "\n', ()),
        (
            'recall:\n  fts:\n    term_fallback: "/fake/secret/path"\n',
            ("/fake/secret/path", "secret"),
        ),
        ('recall:\n  fts:\n    term_fallback: "true"\n', ("true",)),
        ('recall:\n  fts:\n    term_fallback: "false"\n', ("false",)),
        ("recall:\n  fts:\n    term_fallback: 0\n", ("0",)),
        ("recall:\n  fts:\n    term_fallback: 1\n", ("1",)),
        ("recall:\n  fts:\n    term_fallback: 123\n", ("123",)),
        ('recall:\n  fts:\n    term_fallback: ["or"]\n', ()),
        ("recall: bad\n", ("bad",)),
        ("recall:\n  fts: bad\n", ("bad",)),
    ],
)
def test_non_bool_invalid_vault_yaml_and_sections_keep_exact_error(
    tmp_path: Path, yaml_snippet: str, forbidden: tuple[str, ...]
) -> None:
    """Quoted invalid strings, ints, lists, and non-mapping sections keep non-bool message."""
    repo = _build_synthetic_vault(tmp_path, extra_yaml=yaml_snippet)
    parsed = yaml.safe_load((repo.root / "vault.yaml").read_text(encoding="utf-8"))
    extra_forbidden = (*forbidden, str(tmp_path), str(repo.root))

    with pytest.raises(RecallAdapterError) as exc_wiring:
        parse_wiring(parsed, root=repo.root)
    assert exc_wiring.value.code == "bad_fts_term_fallback"
    _assert_non_bool_error_message(str(exc_wiring.value), forbidden=extra_forbidden)

    runtime = build_runtime(repo.root)
    with pytest.raises(RecallAdapterError) as exc_rt:
        runtime.fts_term_fallback()
    assert exc_rt.value.code == "bad_fts_term_fallback"
    _assert_non_bool_error_message(str(exc_rt.value), forbidden=extra_forbidden)

    with pytest.raises(RecallAdapterError) as exc_kernel:
        runtime.build_recall_kernel(repo)
    assert exc_kernel.value.code == "bad_fts_term_fallback"
    _assert_non_bool_error_message(str(exc_kernel.value), forbidden=extra_forbidden)

    with pytest.raises(RecallAdapterError) as exc_query:
        runtime.recall_query("filaments")
    assert exc_query.value.code == "bad_fts_term_fallback"
    _assert_non_bool_error_message(str(exc_query.value), forbidden=extra_forbidden)


def test_non_mapping_sections_in_resolve_fts_term_fallback_and_cli(tmp_path: Path) -> None:
    """Non-mapping sections fail with exact non-bool error in ports resolver and CLI."""
    for bad_config in ({"recall": "bad"}, {"recall": {"fts": "bad"}}):
        with pytest.raises(ValueError) as exc:
            resolve_fts_term_fallback(environ={}, config=bad_config)
        _assert_non_bool_error_message(str(exc.value))

    runner = CliRunner(env=TERMINAL_ENV)
    for idx, (yaml_snippet, forbidden) in enumerate(
        (
            ('recall:\n  fts:\n    term_fallback: "false"\n', ("false",)),
            ("recall:\n  fts:\n    term_fallback: 0\n", ("0",)),
            ("recall: bad\n", ("bad",)),
            ("recall:\n  fts: bad\n", ("bad",)),
        )
    ):
        repo = _build_synthetic_vault(tmp_path / f"case_{idx}", extra_yaml=yaml_snippet)
        extra_forbidden = (*forbidden, str(tmp_path), str(repo.root))
        for args in (
            ["recall", "filaments", "--root", str(repo.root), "--json"],
            ["search", "filaments", "--root", str(repo.root), "--mode", "two_stage", "--json"],
        ):
            result = runner.invoke(app, args)
            assert result.exit_code == 2, (args, result.output)
            _assert_non_bool_error_message(
                result.output, exact=False, forbidden=extra_forbidden
            )


# ---------------------------------------------------------------------------
# 4. Valid quoted values ("off", "or") in vault.yaml & SQL statement counts
# ---------------------------------------------------------------------------


def test_valid_quoted_vault_yaml_values_and_sql_statement_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid quoted ``'off'`` and ``'or'`` in ``vault.yaml`` work with expected SQL counts."""
    repo_off = _build_synthetic_vault(
        tmp_path / "vault_off",
        extra_yaml='recall:\n  fts:\n    term_fallback: "off"\n',
    )
    repo_or = _build_synthetic_vault(
        tmp_path / "vault_or",
        extra_yaml='recall:\n  fts:\n    term_fallback: "or"\n',
    )

    parsed_off = yaml.safe_load((repo_off.root / "vault.yaml").read_text(encoding="utf-8"))
    parsed_or = yaml.safe_load((repo_or.root / "vault.yaml").read_text(encoding="utf-8"))
    assert parse_wiring(parsed_off, root=repo_off.root) == RecallWiring(fts_term_fallback="off")
    assert parse_wiring(parsed_or, root=repo_or.root) == RecallWiring(fts_term_fallback="or")

    rt_off = build_runtime(repo_off.root)
    rt_or = build_runtime(repo_or.root)
    assert rt_off.fts_term_fallback() == "off"
    assert rt_or.fts_term_fallback() == "or"
    assert rt_off.build_recall_kernel(repo_off).fts_term_fallback == "off"
    assert rt_or.build_recall_kernel(repo_or).fts_term_fallback == "or"

    # Runtime recall_query succeeds and runs matching FTS statements for both valid modes
    off_statements = _trace_sqlite_connect(monkeypatch)
    off_payload = rt_off.recall_query("filaments")
    off_matches = [stmt for stmt in off_statements if "MATCH" in stmt.upper()]

    or_statements = _trace_sqlite_connect(monkeypatch)
    or_payload = rt_or.recall_query("filaments")
    or_matches = [stmt for stmt in or_statements if "MATCH" in stmt.upper()]

    assert "doc-filaments" in {row["id"] for row in off_payload["results"]}
    assert "doc-filaments" in {row["id"] for row in or_payload["results"]}
    assert len(or_matches) == len(off_matches) >= 1

    # SimpleFtsProvider driven by vault.yaml resolved mode: single-term vs multi-term SQL counts
    conn_off, prov_off = _make_unicode61_provider(term_fallback=rt_off.fts_term_fallback())
    conn_or, prov_or = _make_unicode61_provider(term_fallback=rt_or.fts_term_fallback())
    try:
        # Single-term miss: "or" runs the exact same 1 MATCH statement as "off"
        single_off_cands, single_off_matches, _ = _trace_simple_search(
            conn_off, prov_off, "nonexistent"
        )
        single_or_cands, single_or_matches, _ = _trace_simple_search(
            conn_or, prov_or, "nonexistent"
        )
        assert single_off_cands == [] and single_or_cands == []
        assert len(single_off_matches) == 1
        assert len(single_or_matches) == len(single_off_matches)

        # Multi-term all-terms hit: "or" short-circuits with 1 MATCH statement (same as "off")
        hit_off_cands, hit_off_matches, _ = _trace_simple_search(
            conn_off, prov_off, "Moss Ladder filaments"
        )
        hit_or_cands, hit_or_matches, _ = _trace_simple_search(
            conn_or, prov_or, "Moss Ladder filaments"
        )
        assert [c.ref for c in hit_off_cands] == ["doc_all", "doc_all_two"]
        assert [c.ref for c in hit_or_cands] == ["doc_all", "doc_all_two"]
        assert len(hit_off_matches) == 1
        assert len(hit_or_matches) == len(hit_off_matches)

        # Multi-term miss: "or" adds 1 OR fallback MATCH statement (2 total <= 3)
        rank_docs = {
            "doc_river_sketch": _SYNTH_DOCS["doc_river_sketch"],
            "doc_filaments_only": _SYNTH_DOCS["doc_filaments_only"],
            "doc_noise": _SYNTH_DOCS["doc_noise"],
        }
        conn_rank_off, prov_rank_off = _make_unicode61_provider(
            rank_docs, term_fallback=rt_off.fts_term_fallback()
        )
        conn_rank_or, prov_rank_or = _make_unicode61_provider(
            rank_docs, term_fallback=rt_or.fts_term_fallback()
        )
        try:
            # Clean multi-term miss: 1 MATCH for "off", 2 MATCH (off + 1) for "or"
            clean_off_cands, clean_off_matches, _ = _trace_simple_search(
                conn_rank_off, prov_rank_off, "missing_alpha missing_beta"
            )
            clean_or_cands, clean_or_matches, _ = _trace_simple_search(
                conn_rank_or, prov_rank_or, "missing_alpha missing_beta"
            )
            assert clean_off_cands == [] and clean_or_cands == []
            assert len(clean_off_matches) == 1
            assert len(clean_or_matches) == len(clean_off_matches) + 1 == 2

            # NL question with '?': Step 1 runs raw + sanitized (2 MATCH), "or" adds 1 (3 <= 3)
            nl_question = "How many filaments does the river sketch use?"
            miss_off_cands, miss_off_matches, _ = _trace_simple_search(
                conn_rank_off, prov_rank_off, nl_question
            )
            miss_or_cands, miss_or_matches, _ = _trace_simple_search(
                conn_rank_or, prov_rank_or, nl_question
            )
            assert miss_off_cands == []
            assert [c.ref for c in miss_or_cands] == ["doc_river_sketch", "doc_filaments_only"]
            assert len(miss_off_matches) == 2
            assert len(miss_or_matches) == len(miss_off_matches) + 1 == 3
        finally:
            conn_rank_off.close()
            conn_rank_or.close()
    finally:
        conn_off.close()
        conn_or.close()

    # CLI recall and two_stage search succeed cleanly on both quoted settings
    runner = CliRunner(env=TERMINAL_ENV)
    for repo in (repo_off, repo_or):
        res_recall = runner.invoke(
            app, ["recall", "filaments", "--root", str(repo.root), "--json"]
        )
        assert res_recall.exit_code == 0, res_recall.output
        assert "doc-filaments" in {
            row["id"] for row in json.loads(res_recall.stdout)["results"]
        }

        res_search = runner.invoke(
            app,
            ["search", "filaments", "--root", str(repo.root), "--mode", "two_stage", "--json"],
        )
        assert res_search.exit_code == 0, res_search.output
        assert "doc-filaments" in {
            row["id"] for row in json.loads(res_search.stdout)["results"]
        }


# ---------------------------------------------------------------------------
# 5. Constant export checks
# ---------------------------------------------------------------------------


def test_fts_term_fallback_bool_error_constant_exports() -> None:
    """``FTS_TERM_FALLBACK_BOOL_ERROR`` is exported in ``memfw.ports.fts`` and ``_ports``."""
    import memfw.ports.fts as ports_fts
    import memfw.recall._ports as recall_ports

    assert hasattr(ports_fts, "FTS_TERM_FALLBACK_BOOL_ERROR")
    assert "FTS_TERM_FALLBACK_BOOL_ERROR" in ports_fts.__all__
    bool_msg = ports_fts.FTS_TERM_FALLBACK_BOOL_ERROR
    assert isinstance(bool_msg, str)
    assert "quoted string" in bool_msg.lower()
    _assert_bool_error_message(bool_msg)

    assert hasattr(recall_ports, "FTS_TERM_FALLBACK_BOOL_ERROR")
    assert recall_ports.FTS_TERM_FALLBACK_BOOL_ERROR == bool_msg

    assert FTS_TERM_FALLBACK_ERROR == "recall.fts.term_fallback must be 'off' or 'or'"
    assert ports_fts.FTS_TERM_FALLBACK_ERROR == "recall.fts.term_fallback must be 'off' or 'or'"
    assert recall_ports.FTS_TERM_FALLBACK_ERROR == ports_fts.FTS_TERM_FALLBACK_ERROR
