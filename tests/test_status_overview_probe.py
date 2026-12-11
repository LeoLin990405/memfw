"""Synthetic retrieval diagnostics, including their write and privacy boundaries."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime import Runtime
from memfw.runtime.status_overview_probe import collect_retrieval
from tests._status_budget import ROOMY_BUDGET, ROOMY_DEADLINE_MS

CANARY = "status-private-canary"
QUERY = "memfw-status-probe-synthetic"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    for key in (
        "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS", "MEMFW_CATALOG_ADMIT_RECALL",
        "MEMFW_EMBEDDING_URL", "MEMFW_MCP_CLEARANCE", "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES", "MEMFW_ENTITY_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


_ADAPTERS = Path(__file__).resolve().parents[1] / "packages" / "adapters"


def _register_bundled_adapter(tmp_path, monkeypatch, distribution, category):
    """Give a source-tree adapter the installed registration the probe requires.

    The probe imports a bundled adapter only when an installed
    ``memfw.adapters`` registration belongs to its distribution (fail closed,
    ``_verified_probe_packages``). ``conftest`` puts the adapters' source trees
    on ``sys.path``, but CI installs only ``.[dev]`` and the catalog packages,
    so there the adapter has no dist-info and the probe holds it back without
    calling it. When that registration is missing, write the dist-info an
    install would create, with the entry points from the package's own
    ``pyproject.toml``. An installed, intact registration is used as is.
    """

    import tomllib

    from memfw.runtime import recall_adapters

    if category in recall_adapters._verified_probe_packages():
        return
    project = tomllib.loads(
        (_ADAPTERS / distribution / "pyproject.toml").read_text(encoding="utf-8"),
    )["project"]
    site = tmp_path / "adapter-site"
    info = site / f"{distribution.replace('-', '_')}-{project['version']}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n",
        encoding="utf-8",
    )
    points = project["entry-points"]["memfw.adapters"]
    (info / "entry_points.txt").write_text(
        "[memfw.adapters]\n" + "".join(f"{key} = {value}\n" for key, value in points.items()),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(site))
    assert category in recall_adapters._verified_probe_packages()


def _snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes())
        for path in root.rglob("*") if path.is_file()
    }


def test_uses_public_recall_once_and_publishes_only_safe_health(vault, monkeypatch, capsys):
    calls = []

    def recall(self, query, *, limit, **kwargs):
        calls.append((query, limit))
        assert self.record_access() is False
        assert self.usage_enabled() is False
        return {
            "results": [{"id": CANARY, "title": CANARY}],
            "retrieval_health": {
                "mode": "fallback",
                "reasons": [f"source_error:notes-{CANARY}", "route_fallback", CANARY],
                "note": CANARY,
            },
            "recall_metrics": {
                "providers": [
                    {"name": f"notes-{CANARY}", "status": "error", "latency_ms": 7},
                    {"name": CANARY, "status": "ok", "latency_ms": 2, "kept": 1},
                ],
            },
        }

    monkeypatch.setattr(Runtime, "recall_query", recall)
    report = collect_retrieval(vault.root)
    assert calls == [(QUERY, 1)]
    assert report == {
        "state": "degraded",
        "mode": "fallback",
        "reasons": ["source_degraded:notes"],
        "health_reasons": ["route_fallback", "source_error"],
        "elapsed_ms": report["elapsed_ms"],
        "by_provider": report["by_source"],
        "by_source": {
            "notes": {
                "mode": "empty", "reasons": ["all_sources_failed", "source_error"], "elapsed_ms": 7,
            },
            "other": {"mode": "full", "reasons": [], "elapsed_ms": 2},
        },
        "semantic": "none",
    }
    assert isinstance(report["elapsed_ms"], (int, float))
    assert report["elapsed_ms"] >= 0
    assert CANARY not in json.dumps(report)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("mode", "reasons", "state"),
    [
        ("empty", ["no_match"], "ok"),
        ("empty", ["empty_degraded", f"source_timeout:{CANARY}"], "degraded"),
        ("empty", ["all_sources_failed"], "degraded"),
    ],
)
def test_distinguishes_empty_health(vault, monkeypatch, mode, reasons, state):
    monkeypatch.setattr(
        Runtime, "recall_query",
        lambda *a, **kw: {"retrieval_health": {"mode": mode, "reasons": reasons}},
    )
    assert collect_retrieval(vault.root)["state"] == state


def test_exception_and_unusable_health_have_fixed_reason(vault, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise RuntimeError(CANARY)

    for recall in (fail, lambda *a, **kw: {"retrieval_health": {"mode": CANARY}}):
        monkeypatch.setattr(Runtime, "recall_query", recall)
        report = collect_retrieval(vault.root)
        assert report["state"] == "degraded"
        assert report["reasons"] == ["probe_failed"]
        assert CANARY not in json.dumps(report)
    assert capsys.readouterr() == ("", "")


def test_missing_projection_is_unavailable_and_does_not_trigger_writes(vault, monkeypatch):
    def unexpected(*a, **kw):
        pytest.fail("probe attempted a recall write")

    monkeypatch.setattr(Runtime, "ensure_index", unexpected)
    monkeypatch.setattr(Runtime, "record_recall_shadow", unexpected)
    monkeypatch.setattr(Runtime, "usage_sink", unexpected)
    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert report["state"] == "degraded"
    assert report["reasons"] == ["source_degraded:fts"]
    assert "source_unavailable" in report["health_reasons"]
    assert _snapshot(vault.root) == before


def test_fts_wal_cannot_create_sidecars_or_report_unsafe_snapshot(vault):
    MemoryIndex(vault.index_path).rebuild(vault)
    with sqlite3.connect(vault.index_path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    connection.close()
    before = _snapshot(vault.root)
    assert not Path(f"{vault.index_path}-shm").exists()
    assert "memory" in collect_retrieval(vault.root)["by_source"]
    assert _snapshot(vault.root) == before


def test_configured_safe_notes_source_is_called_and_failure_is_sanitized(
    vault, tmp_path, monkeypatch, capsys,
):
    from memfw_adapter_qmd.mcp import McpHttpClient

    calls = []

    def fail(self, name, arguments, **kwargs):
        calls.append((name, arguments))
        raise RuntimeError(CANARY)

    monkeypatch.setattr(McpHttpClient, "call_tool", fail)
    _register_bundled_adapter(tmp_path, monkeypatch, "memfw-adapter-qmd", "qmd")
    vault.config_path.write_text(vault.config_path.read_text() + (
        "runtime:\n"
        "  recall:\n"
        "    adapter_mode: on\n"
        "    adapters:\n"
        "      - factory: memfw_adapter_qmd:notes_factory\n"
        "        options:\n"
        "          endpoint: http://127.0.0.1:9/mcp\n"
        f"          notes_root: {vault.root}\n"
    ).replace("adapter_mode: on", 'adapter_mode: "on"'))
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert len(calls) == 1
    assert calls[0][0] == "query"
    assert QUERY in json.dumps(calls[0][1])
    assert report["state"] == "degraded"
    assert report["reasons"] == ["source_degraded:qmd-notes"]
    assert report["by_source"]["notes"]["reasons"] == ["all_sources_failed", "source_error"]
    assert CANARY not in json.dumps(report)
    assert capsys.readouterr() == ("", "")
    assert _snapshot(vault.root) == before


def test_identifies_each_configured_source_without_exposing_secret_labels(
    vault, tmp_path, monkeypatch,
):
    import yaml
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    from memfw.notes.index import HashEmbeddingProvider
    from memfw.runtime.settings import resolve_settings

    key_style = "-".join(("sk", "syntheticadaptersource0123456789"))
    names = ("audit-lexical", "audit-semantic", key_style)
    config = vault.read_config()
    config["runtime"] = {"recall": {
        "adapter_mode": "on",
        "adapters": [
            {
                "factory": "memfw_adapter_qdrant:factory",
                "options": {"name": name, "url": "http://127.0.0.1:9"},
            }
            for name in names
        ],
    }}
    vault.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    MemoryIndex(vault.index_path).rebuild(vault)
    requests = []

    def fail(_client, method, path, **_kwargs):
        requests.append((method, path))
        raise QdrantError("unavailable")

    monkeypatch.setattr(QdrantClient, "call", fail)
    _register_bundled_adapter(tmp_path, monkeypatch, "memfw-adapter-qdrant", "qdrant")
    monkeypatch.setattr(
        "memfw.runtime.status_overview_probe.resolve_settings",
        lambda **kwargs: resolve_settings(embedder=HashEmbeddingProvider(), **kwargs),
    )
    report = collect_retrieval(vault.root)
    assert requests == [("GET", "/")] * len(names)
    assert report["state"] == "degraded"
    for name in ("audit-lexical", "audit-semantic", "other"):
        assert f"source_degraded:{name}" in report["reasons"]
        assert report["by_provider"][name]["mode"] == "empty"
    assert key_style not in json.dumps(report)


def test_write_path_adapters_are_held_back_without_importing(vault, monkeypatch):
    from memfw.runtime import recall_adapters

    def unexpected(*args, **kwargs):
        pytest.fail("probe imported an adapter whose lookup can write")

    monkeypatch.setattr(recall_adapters, "import_factory", unexpected)
    vault.config_path.write_text(vault.config_path.read_text() + (
        "runtime:\n"
        "  recall:\n"
        "    adapters:\n"
        "      - factory: memfw_adapter_bm25s:factory\n"
    ))
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert report["reasons"] == ["source_degraded:bm25s"]
    assert report["by_provider"]["bm25s"]["reasons"] == ["all_sources_failed", "source_unavailable"]
    assert report["state"] == "degraded"
    assert "error" not in report
    assert _snapshot(vault.root) == before


def _write_adapter_module(directory: Path, module: str, provider_name: str) -> Path:
    """A local ``module:factory`` adapter that records each search query."""

    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{module}.py").write_text(
        "from memfw.ports import Availability\n"
        "\n"
        "class _Counting:\n"
        f"    name = {provider_name!r}\n"
        "\n"
        "    def __init__(self, counter):\n"
        "        self._counter = counter\n"
        "\n"
        "    def available(self):\n"
        "        return Availability.ok()\n"
        "\n"
        "    def search(self, query, *, limit, budget, tenant, as_of):\n"
        "        with open(self._counter, 'a', encoding='utf-8') as stream:\n"
        "            stream.write(query + '\\n')\n"
        "        return []\n"
        "\n"
        "def factory(options):\n"
        "    return _Counting(options['counter'])\n",
        encoding="utf-8",
    )
    return directory


def _configure_adapter(vault, factory: str, counter: Path) -> None:
    import yaml

    config = vault.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "on", "adapters": [
        {"factory": factory, "options": {"counter": str(counter)}, "timeout_seconds": 30.0},
    ]}}
    vault.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")


def test_operator_module_factory_is_loaded_like_two_stage_and_queried_once(
    vault, tmp_path, monkeypatch,
):
    """Ruling Q-probe-adapter (a): the probe imports ``module:factory`` as two_stage does."""

    module = "status_probe_local_adapter_r4"
    adapters = _write_adapter_module(tmp_path / "adapters", module, "local-counting")
    monkeypatch.syspath_prepend(str(adapters))
    monkeypatch.delitem(sys.modules, module, raising=False)
    counter = tmp_path / "counter.txt"
    _configure_adapter(vault, f"{module}:factory", counter)
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert counter.read_text(encoding="utf-8").splitlines() == [QUERY]
    assert report["by_provider"]["local-counting"] == {
        "mode": "empty", "reasons": ["no_match"],
        "elapsed_ms": report["by_provider"]["local-counting"]["elapsed_ms"],
    }
    assert not any(code.startswith("source_degraded:") for code in report["reasons"])
    assert "error" not in report
    assert _snapshot(vault.root) == before


@pytest.mark.parametrize("factory", [
    "status_probe_missing_module_r4:factory",
    "status_probe_present_module_r4:no_such_factory",
])
def test_unloadable_factory_is_a_config_error_not_a_source(
    vault, tmp_path, monkeypatch, factory,
):
    """An unimportable module or a missing factory is told apart from a healthy source."""

    module = "status_probe_present_module_r4"
    adapters = _write_adapter_module(tmp_path / "adapters", module, "present")
    monkeypatch.syspath_prepend(str(adapters))
    monkeypatch.delitem(sys.modules, module, raising=False)
    counter = tmp_path / "counter.txt"
    _configure_adapter(vault, factory, counter)
    MemoryIndex(vault.index_path).rebuild(vault)

    report = collect_retrieval(vault.root)
    assert report["state"] == "degraded"
    assert report["reasons"] == ["probe_failed"]
    assert report["error"] == "config_error"
    assert report["by_provider"] == {} and report["by_source"] == {}
    assert "other" not in json.dumps(report)
    assert not counter.exists()


@pytest.mark.parametrize(
    "raised", ["SystemExit(3)", "SystemExit('memfw 0.8.1')", "GeneratorExit()"],
)
def test_factory_raising_system_exit_is_a_config_error_end_to_end(
    vault, isolated_home, tmp_path, raised,
):
    """Audit r5 M-3: a factory that raises SystemExit (``memfw.cli:app`` as a
    factory) is a configuration error, not a deadline."""

    import os
    import subprocess

    adapters = tmp_path / "adapters"
    adapters.mkdir()
    (adapters / "status_probe_sysexit_r6.py").write_text(
        f"def factory(options):\n    raise {raised}\n", encoding="utf-8",
    )
    _adapters_yaml(vault, [{"factory": "status_probe_sysexit_r6:factory"}])
    MemoryIndex(vault.index_path).rebuild(vault)
    env = {
        key: value for key, value in os.environ.items()
        if "proxy" not in key.lower() and not key.startswith("MEMFW_")
    }
    env.update(
        HOME=str(isolated_home), TMPDIR=str(tmp_path), PYTHONWARNINGS="ignore",
        PYTHONPATH=str(adapters),
    )
    result = subprocess.run(
        [sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
         "status", "--full", "--probe", "--json", *ROOMY_BUDGET, "--root", str(vault.root)],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stderr
    assert result.stderr == ""
    retrieval = json.loads(result.stdout)["segments"]["retrieval"]
    assert retrieval["reasons"] == ["probe_failed"]
    assert retrieval["data"]["error"] == "config_error"


def test_existing_semantic_projection_runs_without_index_or_repository_writes(vault, monkeypatch):
    from memfw.memory_hybrid import MemoryHybridRetriever
    from memfw.notes.index import HashEmbeddingProvider
    from memfw.runtime.settings import resolve_settings

    pytest.importorskip("sqlite_vec")
    calls = []
    fail = False

    class Embedder(HashEmbeddingProvider):
        def embed(self, texts, *, role="document"):
            calls.extend((text, role) for text in texts)
            if fail:
                raise RuntimeError(CANARY)
            return super().embed(texts, role=role)

    embedder = Embedder()
    vault.add(QUERY, f"{QUERY} {CANARY}", memory_id="synthetic-memory")
    MemoryIndex(vault.index_path).rebuild(vault)
    MemoryHybridRetriever(vault, embedder=embedder).rebuild()
    calls.clear()
    monkeypatch.setattr(
        "memfw.runtime.status_overview_probe.resolve_settings",
        lambda **kwargs: resolve_settings(embedder=embedder, **kwargs),
    )

    def unexpected(*args, **kwargs):
        pytest.fail("probe attempted a repository or projection write")

    monkeypatch.setattr(Runtime, "ensure_index", unexpected)
    monkeypatch.setattr(Runtime, "record_recall_shadow", unexpected)
    monkeypatch.setattr(Repository, "init", unexpected)
    monkeypatch.setattr(Repository, "capture_event", unexpected)
    monkeypatch.setattr(MemoryHybridRetriever, "rebuild", unexpected)
    before = _snapshot(vault.root)
    report = collect_retrieval(vault.root)
    assert report["state"] == "ok"
    assert report["by_source"]["memory"]["mode"] == "full"
    assert calls == [(QUERY, "query")]
    assert CANARY not in json.dumps(report)

    fail = True
    calls.clear()
    report = collect_retrieval(vault.root)
    assert report["state"] == "degraded"
    assert "source_unavailable" in report["by_source"]["memory"]["reasons"]
    assert calls == [(QUERY, "query")]
    assert CANARY not in json.dumps(report)
    assert _snapshot(vault.root) == before


def test_uncheckpointed_fts_reports_unavailable_and_never_touches_wal(vault):
    MemoryIndex(vault.index_path).rebuild(vault)
    connection = sqlite3.connect(vault.index_path)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("CREATE TABLE pending_wal_sample(value INTEGER)")
        connection.commit()
        assert Path(f"{vault.index_path}-wal").stat().st_size > 0
        before = _snapshot(vault.root)
        report = collect_retrieval(vault.root)
        assert report["state"] == "degraded"
        assert report["by_source"]["memory"]["reasons"] == [
            "all_sources_failed", "source_unavailable",
        ]
        assert _snapshot(vault.root) == before
    finally:
        connection.close()


def test_healthy_lexical_source_reports_an_empty_synthetic_lookup(vault):
    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    assert report["mode"] == "empty"
    # Ruling Q-probe-healthy: with no semantic source configured, the missing
    # embedder is information (semantic: none), not a degradation. The FTS
    # source itself answered the query successfully with no matches.
    assert "semantic_unavailable" not in report["health_reasons"]
    assert report["semantic"] == "none"
    assert report["state"] == "ok"
    assert report["by_source"]["memory"]["mode"] == "empty"
    assert report["by_source"]["memory"]["reasons"] == ["no_match"]


@pytest.mark.parametrize("metadata_case", ["malformed", "redirected", "unreadable"])
def test_probe_never_uses_unverifiable_adapter_metadata(tmp_path, monkeypatch, metadata_case):
    """Unverifiable metadata neither names a category nor hides a load failure."""

    from importlib.metadata import EntryPoint
    from types import SimpleNamespace

    from memfw.runtime import recall_adapters

    value = "not a valid entry point" if metadata_case == "malformed" else (
        "synthetic_unverified:adapter_spec"
    )
    point = EntryPoint("qdrant", value, "memfw.adapters")
    point._for(SimpleNamespace(name="memfw-adapter-qdrant"))

    def discover(**_kwargs):
        if metadata_case == "unreadable":
            raise OSError(CANARY)
        return (point,)

    imported = []

    def refuse(spec):
        imported.append(spec)
        raise recall_adapters.RecallAdapterError("not_importable")

    monkeypatch.setattr(recall_adapters, "entry_points", discover)
    monkeypatch.setattr(recall_adapters, "import_factory", refuse)
    with pytest.raises(recall_adapters.RecallAdapterError) as caught:
        recall_adapters.load_diagnostic_adapters(
            (recall_adapters.AdapterEntry("synthetic_unverified:factory"),),
            root=tmp_path, embedder=None, taken=(),
        )
    assert caught.value.code == "not_importable"
    # The operator's spec goes through the two_stage loader, never the metadata's.
    assert imported == ["synthetic_unverified:factory"]


# --- r5: I-1 (package-level hold, fail closed), M2, Q-probe-healthy -------------


def _home_and_vault_snapshot(home: Path, root: Path) -> dict:
    """Every file under the isolated HOME adapters store and the vault."""

    store = home / ".local" / "share" / "memfw" / "adapters"
    return {
        "adapters": {
            str(path.relative_to(store)): path.read_bytes()
            for path in store.rglob("*") if path.is_file()
        } if store.exists() else None,
        "store_dirs": sorted(
            str(path.relative_to(store)) for path in store.rglob("*")
        ) if store.exists() else None,
        "vault": _snapshot(root),
    }


def _adapters_yaml(vault, entries: list[dict]) -> None:
    import yaml

    config = vault.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "on", "adapters": entries}}
    vault.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for key in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "MEMFW_ADAPTER_HOME"):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.mark.parametrize(
    "factory",
    [
        "memfw_adapter_bm25s:factory",
        "memfw_adapter_bm25s.provider:factory",
        "memfw_adapter_bm25s.provider:BM25SProvider",
        # Audit r5 M-1: with PYTHONCASEOK on a case-insensitive file system
        # these import the bundled package, so they are held the same way.
        "MEMFW_ADAPTER_BM25S:factory",
        "Memfw_Adapter_Bm25s.provider:factory",
    ],
)
def test_bm25s_is_held_by_package_whatever_the_spec_spelling(
    vault, isolated_home, monkeypatch, factory,
):
    """I-1: an alias spec of a bundled write-path package is never imported."""

    from memfw.runtime import recall_adapters

    for module in [name for name in sys.modules if name.startswith("memfw_adapter_bm25s")]:
        monkeypatch.delitem(sys.modules, module)
    imported: list[str] = []
    real_import = recall_adapters.import_factory

    def tracking(spec):
        imported.append(spec)
        return real_import(spec)

    monkeypatch.setattr(recall_adapters, "import_factory", tracking)
    _adapters_yaml(vault, [{"factory": factory}])
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _home_and_vault_snapshot(isolated_home, vault.root)
    report = collect_retrieval(vault.root)
    assert imported == []
    assert not any(name.startswith("memfw_adapter_bm25s") for name in sys.modules)
    assert report["reasons"] == ["source_degraded:bm25s"]
    assert report["by_provider"]["bm25s"]["reasons"] == ["all_sources_failed", "source_unavailable"]
    assert "error" not in report
    assert _home_and_vault_snapshot(isolated_home, vault.root) == before


@pytest.mark.parametrize("failure", ["raises", "skipped", "foreign"])
@pytest.mark.parametrize(
    ("factory", "options", "public"),
    [
        ("memfw_adapter_bm25s:factory", {}, "bm25s"),
        ("memfw_adapter_pageindex:factory", {"mode": "titles"}, "pageindex"),
        ("memfw_adapter_qmd:notes_factory", {"endpoint": "http://127.0.0.1:9/mcp"}, "qmd-notes"),
    ],
)
def test_unverifiable_registrations_fail_closed(
    vault, isolated_home, monkeypatch, failure, factory, options, public,
):
    """I-1: unreadable or skipped adapter metadata holds every bundled package back."""

    from importlib.metadata import EntryPoint

    from memfw.runtime import recall_adapters

    if failure == "raises":
        def points(**_kwargs):
            raise OSError("metadata unreadable")
    elif failure == "skipped":
        def points(**_kwargs):
            return []
    else:
        def points(**_kwargs):
            # Registered under the bundled names by some other distribution.
            return [
                EntryPoint(name=name, value=f"elsewhere_{name.replace('-', '_')}:SPEC",
                           group="memfw.adapters")
                for name in recall_adapters._PROBE_REGISTRATIONS
            ]

    def unexpected(*_args, **_kwargs):
        pytest.fail("probe imported a bundled package it could not verify")

    monkeypatch.setattr(recall_adapters, "entry_points", points)
    monkeypatch.setattr(recall_adapters, "import_factory", unexpected)
    _adapters_yaml(vault, [{"factory": factory, "options": options}])
    MemoryIndex(vault.index_path).rebuild(vault)

    before = _home_and_vault_snapshot(isolated_home, vault.root)
    report = collect_retrieval(vault.root)
    assert report["reasons"] == [f"source_degraded:{public}"]
    assert report["state"] == "degraded"
    assert _home_and_vault_snapshot(isolated_home, vault.root) == before


def test_bm25s_probe_writes_nothing_under_home_end_to_end(vault, isolated_home, tmp_path):
    """I-1 through the CLI: neither the adapters store nor the vault changes."""

    import os
    import subprocess

    _adapters_yaml(vault, [
        {"factory": "memfw_adapter_bm25s.provider:factory"},
        {"factory": "memfw_adapter_bm25s:factory", "options": {"name": "bm25s-two"}},
    ])
    MemoryIndex(vault.index_path).rebuild(vault)
    env = {
        key: value for key, value in os.environ.items()
        if "proxy" not in key.lower() and not key.startswith("MEMFW_")
    }
    env.update(HOME=str(isolated_home), TMPDIR=str(tmp_path), PYTHONWARNINGS="ignore")
    before = _home_and_vault_snapshot(isolated_home, vault.root)
    result = subprocess.run(
        [sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
         "status", "--full", "--probe", "--json", *ROOMY_BUDGET, "--root", str(vault.root)],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stderr
    payload = json.loads(result.stdout)
    retrieval = payload["segments"]["retrieval"]
    assert retrieval["reasons"] == ["source_degraded:bm25s", "source_degraded:bm25s-two"]
    assert _home_and_vault_snapshot(isolated_home, vault.root) == before


def test_upper_case_spec_under_pythoncaseok_writes_nothing_end_to_end(
    vault, isolated_home, tmp_path,
):
    """M-1 through the CLI: PYTHONCASEOK=1 with an upper-case bundled spec."""

    import os
    import subprocess

    _adapters_yaml(vault, [{"factory": "MEMFW_ADAPTER_BM25S:factory"}])
    MemoryIndex(vault.index_path).rebuild(vault)
    env = {
        key: value for key, value in os.environ.items()
        if "proxy" not in key.lower() and not key.startswith("MEMFW_")
    }
    env.update(
        HOME=str(isolated_home), TMPDIR=str(tmp_path), PYTHONWARNINGS="ignore", PYTHONCASEOK="1",
    )
    before = _home_and_vault_snapshot(isolated_home, vault.root)
    result = subprocess.run(
        [sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
         "status", "--full", "--probe", "--json", *ROOMY_BUDGET, "--root", str(vault.root)],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stderr
    retrieval = json.loads(result.stdout)["segments"]["retrieval"]
    assert retrieval["reasons"] == ["source_degraded:bm25s"]
    assert _home_and_vault_snapshot(isolated_home, vault.root) == before


@pytest.mark.parametrize(
    ("entries", "code"),
    [
        (
            [{"factory": "memfw_adapter_bm25s:factory"},
             {"factory": "memfw_adapter_bm25s.provider:factory"}],
            "duplicate_name",
        ),
        (
            [{"factory": "memfw_adapter_bm25s:factory", "options": {"name": "Bad Name"}}],
            "factory_error",
        ),
        (
            [{"factory": "memfw_adapter_bm25s:factory", "options": {"name": 7}}],
            "factory_error",
        ),
    ],
)
def test_held_entries_keep_two_stage_config_errors(vault, monkeypatch, entries, code):
    """M2: a held entry still fails closed where two_stage would, without importing it."""

    from memfw.runtime import recall_adapters

    def unexpected(*_args, **_kwargs):
        pytest.fail("probe imported a held adapter")

    monkeypatch.setattr(recall_adapters, "import_factory", unexpected)
    _adapters_yaml(vault, entries)
    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    assert report["reasons"] == ["probe_failed"]
    assert report["error"] == "config_error"
    assert report["state"] == "degraded"
    assert code  # the public token is config_error; the code is the loader's


@pytest.mark.parametrize(
    "entry",
    [
        {"factory": "memfw_adapter_bm25s:no_such_factory"},
        {"factory": "memfw_adapter_bm25s:factory", "options": {"no_such_key": 1}},
        {"factory": "memfw_adapter_pageindex:factory"},
    ],
)
def test_held_entries_document_their_unchecked_config(vault, monkeypatch, entry):
    """Audit r5 M-2 (documented, docs/status-overview.md): a held entry is not
    imported, so what only the adapter can check reads ``source_degraded``,
    not ``config_error``; state and exit code match two_stage's degradation."""

    from memfw.runtime import recall_adapters

    def unexpected(*_args, **_kwargs):
        pytest.fail("probe imported a held adapter")

    monkeypatch.setattr(recall_adapters, "import_factory", unexpected)
    _adapters_yaml(vault, [entry])
    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    public = entry["factory"].split("_")[2].partition(":")[0]
    assert report["reasons"] == [f"source_degraded:{public}"]
    assert report["state"] == "degraded"
    assert "error" not in report


def test_held_placeholder_names_are_never_other(vault, monkeypatch):
    """M2: placeholders carry the name two_stage would use, never a renamed ``other``."""

    from memfw.runtime import recall_adapters

    monkeypatch.setattr(
        recall_adapters, "import_factory",
        lambda *_a, **_k: pytest.fail("probe imported a held adapter"),
    )
    _adapters_yaml(vault, [
        {"factory": "memfw_adapter_bm25s:factory"},
        {"factory": "memfw_adapter_bm25s:factory", "options": {"name": "bm25s-notes"}},
    ])
    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    assert sorted(report["by_provider"]) == ["bm25s", "bm25s-notes", "fts"]
    assert "source_degraded:other" not in report["reasons"]


def test_fts_without_any_semantic_source_is_healthy(vault):
    """Q-probe-healthy: FTS answers and nothing semantic is configured -> ok, semantic none."""

    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    assert report["state"] == "ok"
    assert report["reasons"] == []
    assert report["semantic"] == "none"
    assert report["mode"] == "empty"
    assert "semantic_unavailable" not in report["health_reasons"]
    assert "empty_degraded" not in report["health_reasons"]
    assert report["by_provider"]["fts"]["reasons"] == ["no_match"]


def test_no_fts_index_stays_degraded_with_semantic_none(vault):
    """Q-probe-exit is unchanged: no FTS index is degraded even without semantic sources."""

    report = collect_retrieval(vault.root)
    assert report["state"] == "degraded"
    assert report["reasons"] == ["source_degraded:fts"]
    assert report["semantic"] == "none"


def test_configured_semantic_source_keeps_its_degradation(vault, monkeypatch):
    """Q-probe-healthy applies only when no semantic source is configured."""

    from memfw.notes.index import HashEmbeddingProvider
    from memfw.runtime.settings import resolve_settings

    monkeypatch.setattr(
        "memfw.runtime.status_overview_probe.resolve_settings",
        lambda **kwargs: resolve_settings(embedder=HashEmbeddingProvider(), **kwargs),
    )
    MemoryIndex(vault.index_path).rebuild(vault)
    report = collect_retrieval(vault.root)
    assert "semantic" not in report


def test_fts_hit_without_semantic_source_is_full():
    """A reply with hits and no other degrading reason is ``full``, not ``degraded``."""

    from memfw.runtime.status_overview_probe import _without_semantic_source

    assert _without_semantic_source("degraded", ["semantic_unavailable", "keyword_only"]) == (
        "full", ["keyword_only"],
    )
    assert _without_semantic_source(
        "empty", ["empty_degraded", "semantic_unavailable", "source_timeout:x"],
    ) == ("empty", ["empty_degraded", "source_timeout:x"])


def test_watch_probe_does_not_pile_up_hung_adapter_searches(vault, tmp_path, monkeypatch):
    """Audit r5 M-5: an adapter whose search never returns outlives the probe
    (the coordinator gives up on it at the deadline), so the loop's guard
    treats the probe as in flight until those searches end; later frames do
    not start one more hung search each."""

    import threading
    import time

    import yaml

    from memfw.runtime import status_overview

    module = "status_probe_hung_search_r6"
    adapters = tmp_path / "adapters"
    adapters.mkdir()
    (adapters / f"{module}.py").write_text(
        "import threading\n"
        "from memfw.ports import Availability\n"
        "RELEASE = threading.Event()\n"
        "CALLS = []\n"
        "class _Hung:\n"
        "    name = 'hung-search'\n"
        "    def available(self):\n"
        "        return Availability.ok()\n"
        "    def search(self, query, *, limit, budget, tenant, as_of):\n"
        "        CALLS.append(query)\n"
        "        RELEASE.wait(30)\n"
        "        return []\n"
        "def factory(options):\n"
        "    return _Hung()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(adapters))
    monkeypatch.delitem(sys.modules, module, raising=False)
    config = vault.read_config()
    config["runtime"] = {"recall": {"adapter_mode": "on", "adapters": [
        {"factory": f"{module}:factory", "timeout_seconds": 0.2},
    ]}}
    vault.config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    MemoryIndex(vault.index_path).rebuild(vault)

    def hung() -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name.startswith("memfw-recall-provider:hung")]

    guard = status_overview.ProbeGuard()
    try:
        # The first and the last frame must reach the adapter, so they get the
        # roomy budget; the guarded frames keep their short one.
        first, _code = status_overview.collect_overview(
            vault.root, probe=True, deadline_ms=ROOMY_DEADLINE_MS, probe_guard=guard,
        )
        assert first["segments"]["retrieval"]["state"] == "degraded"
        calls = sys.modules[module].CALLS
        assert len(calls) == 1
        for _frame in range(3):
            frame, _code = status_overview.collect_overview(
                vault.root, probe=True, deadline_ms=1000, probe_guard=guard,
            )
            assert frame["segments"]["retrieval"] == {"state": "degraded", "reasons": ["deadline"]}
        assert len(calls) == 1
        assert len(hung()) == 1
        assert guard.skipped == 3
    finally:
        sys.modules[module].RELEASE.set()
    waited = time.monotonic() + 10
    while (guard.in_flight() or hung()) and time.monotonic() < waited:
        time.sleep(0.02)
    assert not guard.in_flight()
    again, _code = status_overview.collect_overview(
        vault.root, probe=True, deadline_ms=ROOMY_DEADLINE_MS, probe_guard=guard,
    )
    assert len(sys.modules[module].CALLS) == 2
    assert again["segments"]["retrieval"]["reasons"] != ["deadline"]


@pytest.mark.parametrize(
    "module_text",
    [
        "def factory(options):\n    raise KeyboardInterrupt\n",
        "raise KeyboardInterrupt\n\ndef factory(options):\n    return None\n",
    ],
    ids=["factory_call", "module_import"],
)
def test_adapter_keyboard_interrupt_is_a_config_error_without_traceback(
    vault, isolated_home, tmp_path, module_text,
):
    """int082b status M-5: KeyboardInterrupt raised by adapter code in the probe
    thread is not the operator's Ctrl-C. It reads as a configuration error and
    no traceback (with source paths) reaches stderr."""

    import os
    import subprocess

    adapters = tmp_path / "adapters"
    adapters.mkdir()
    (adapters / "status_probe_kbi_int082b.py").write_text(module_text, encoding="utf-8")
    _adapters_yaml(vault, [{"factory": "status_probe_kbi_int082b:factory"}])
    MemoryIndex(vault.index_path).rebuild(vault)
    env = {
        key: value for key, value in os.environ.items()
        if "proxy" not in key.lower() and not key.startswith("MEMFW_")
    }
    env.update(
        HOME=str(isolated_home), TMPDIR=str(tmp_path), PYTHONWARNINGS="ignore",
        PYTHONPATH=str(adapters),
    )
    result = subprocess.run(
        [sys.executable, "-c", "from memfw.cli import app; app(prog_name='memfw')",
         "status", "--full", "--probe", "--json", *ROOMY_BUDGET, "--root", str(vault.root)],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stderr
    assert result.stderr == ""
    retrieval = json.loads(result.stdout)["segments"]["retrieval"]
    assert retrieval["reasons"] == ["probe_failed"]
    assert retrieval["data"]["error"] == "config_error"


def test_keyboard_interrupt_on_the_main_thread_still_propagates(tmp_path, monkeypatch):
    """The conversion is only for non-main threads: two_stage and a real Ctrl-C keep it."""

    from memfw.runtime.recall_adapters import AdapterEntry, load_adapters

    adapters = tmp_path / "adapters"
    adapters.mkdir()
    (adapters / "status_probe_kbi_main_int082b.py").write_text(
        "def factory(options):\n    raise KeyboardInterrupt\n", encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(adapters))
    entry = AdapterEntry(factory="status_probe_kbi_main_int082b:factory")
    for diagnostic in (False, True):
        with pytest.raises(KeyboardInterrupt):
            load_adapters([entry], root=tmp_path, embedder=None, diagnostic=diagnostic)
