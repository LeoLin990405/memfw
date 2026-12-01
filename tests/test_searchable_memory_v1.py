"""Contract tests for searchable-memory-v1 (§§1–6 black-box acceptance).

Everything here runs offline on synthetic vaults and temporary directories
under a throwaway HOME. No real vaults or ~/.local/share directories are read
or modified.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import re
import socket
import subprocess
import unicodedata
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.errors import MemfwError
from memfw.core.models import EventKind, Layer, MemoryDocument, Tier
from memfw.core.repository import Repository
from memfw.index import MemoryIndex, readonly
from memfw.mcp.server import Gateway
from memfw.notes import HashEmbeddingProvider
from memfw.ontology.model import Concept, Label, save_concept
from memfw.ports import RecallBudget
from memfw.ports.testing import tree_digest
from memfw.projection import ChangeEventMarker as ProjectionChangeEventMarker
from memfw.projection import ProjectionPolicy, export_projection
from memfw.projection import is_change_event as projection_is_change_event
from memfw.recall.boundary import RecallBoundary
from memfw.recall.builtin import FtsProvider, default_resolvers
from memfw.recall.kernel import RecallKernel
from memfw.retrieval import VaultRetriever, health
from memfw.runtime import build_runtime

pytest.importorskip("bm25s")
pytest.importorskip("jieba")

from memfw_adapter_bm25s import Bm25sProvider  # noqa: E402
from memfw_adapter_bm25s import store as bm25s_store  # noqa: E402
from memfw_adapter_bm25s.cli import main as bm25s_cli_main  # noqa: E402
from memfw_adapter_bm25s.provider import Settings as Bm25sSettings  # noqa: E402
from memfw_adapter_bm25s.provider import factory as bm25s_factory  # noqa: E402
from memfw_adapter_qdrant import factory as qdrant_factory  # noqa: E402
from memfw_adapter_qdrant import sync as qdrant_sync_mod  # noqa: E402
from memfw_adapter_qdrant.fake import FakeQdrant  # noqa: E402
from memfw_adapter_qdrant.http import QdrantError  # noqa: E402
from memfw_adapter_qdrant.sync import sync as qdrant_sync  # noqa: E402

TERM = "zxqsearchable"
BASE_CLOCK = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

MEMORY_IDS = frozenset({"mem-01", "mem-02", "mem-03"})
NEAR_MISS_IDS = frozenset({"nm-title", "nm-midtag", "nm-type"})
EXACT_SECTION6_MEMORY_IDS = MEMORY_IDS | frozenset({"nm-title", "nm-midtag"})
ALL_MEMORY_IDS = MEMORY_IDS | NEAR_MISS_IDS
PUBLIC_EVENT_IDS = frozenset({"evt-01", "evt-02"})
PRIVATE_EVENT_ID = "evt-priv"

TERMINAL_ENV = {
    "NO_COLOR": "1",
    "FORCE_COLOR": None,
    "TERM": "dumb",
    "COLUMNS": "200",
    "_TYPER_FORCE_DISABLE_TERMINAL": "1",
}
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
PANEL_RE = re.compile(r"[│╭╮╰╯─]")
WORD_RE = re.compile(r"\w+")

_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_GETADDRINFO = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate HOME, XDG dirs, proxies, and MEMFW_* env vars per test."""

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "MEMFW_APP",
        "MEMFW_TENANT",
        "MEMFW_ALLOWED_SOURCES",
        "MEMFW_ENTITY_ENABLED",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_USAGE_SIGNAL",
        "MEMFW_RECORD_ACCESS",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_EMBEDDING_MODEL",
        "MEMFW_EMBEDDING_DIMENSION",
        "MEMFW_EMBEDDING_TIMEOUT",
        "MEMFW_EMBEDDING_BATCH_SIZE",
        "MEMFW_EMBEDDING_ALLOW_REMOTE",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture
def fake_qdrant(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeQdrant]:
    """Run a loopback-only FakeQdrant while keeping non-loopback sockets blocked."""

    del disable_network

    def host_of(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def guard(real: Any, address_index: int) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if host_of(args[address_index]) not in _LOOPBACK:
                raise AssertionError("Tests must not open non-loopback network sockets")
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(socket.socket, "connect", guard(_REAL_CONNECT, 1))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(_REAL_CONNECT_EX, 1))
    monkeypatch.setattr(socket, "create_connection", guard(_REAL_CREATE_CONNECTION, 0))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: guard(_REAL_GETADDRINFO, 0)(host, *a, **k)
    )
    with FakeQdrant() as server:
        yield server


class WordsEmbedder:
    """Deterministic 16-d bag-of-words embedder for offline Qdrant tests."""

    dimension = 16
    fingerprint = "words-16-searchable-v1"

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dimension
            for word in WORD_RE.findall(text.lower()):
                bucket = int(hashlib.sha256(word.encode("utf-8")).hexdigest(), 16) % self.dimension
                vec[bucket] += 1.0
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            vectors.append([v / norm if any(vec) else 0.25 for v in vec])
        return vectors


def _plain(text: str) -> str:
    return " ".join(PANEL_RE.sub(" ", ANSI_RE.sub("", text)).split())


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _write_meta_index(root: Path, paths_privacy: Sequence[tuple[str, str | None]]) -> Path:
    items = [
        {
            "path": rel,
            "lifecycle": "active",
            "privacy": privacy,
            "valid_until": None,
            "scope": "personal" if privacy == "local-private" else "fleet",
            "sensitivity": "fleet",
        }
        for rel, privacy in paths_privacy
    ]
    meta_path = root / "status" / "memory-meta-index.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        json.dumps(
            {
                "generated_at": BASE_CLOCK.isoformat().replace("+00:00", "Z"),
                "root": "/synthetic/files",
                "stats": {"items": len(items)},
                "items": items,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return meta_path


def _build_v1_vault(
    tmp_path: Path,
    *,
    name: str = "vault",
    include_nm_type: bool = True,
    with_git: bool = True,
) -> tuple[Repository, Path]:
    """Build the Contract §6 synthetic vault with optional initial git commit."""

    vault_dir = tmp_path / name
    repository = Repository(vault_dir, clock=lambda: BASE_CLOCK)
    repository.init()
    config_path = repository.root / "vault.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )

    add = repository.add
    add(
        "Ordinary memory 01",
        f"First ordinary memory about {TERM} deployment checklist.",
        memory_id="mem-01",
        tags=["ops"],
        privacy="public",
    )
    add(
        "Ordinary memory 02",
        f"Second ordinary memory about {TERM} configuration tuning.",
        memory_id="mem-02",
        tags=["ops"],
        privacy="public",
    )
    add(
        "Ordinary memory 03",
        f"Third ordinary memory about {TERM} backup verification.",
        memory_id="mem-03",
        tags=["ops"],
        privacy="public",
    )
    add(
        "Fleet change event 01",
        f"Change event audit record one for {TERM} rollout.",
        memory_id="evt-01",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-20261122-01"],
        privacy="public",
    )
    add(
        "Fleet change event 02",
        f"Change event audit record two for {TERM} rollout.",
        memory_id="evt-02",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-20261122-02"],
        privacy="public",
    )
    add(
        "Fleet change event x",
        f"Near-miss title-only document discussing {TERM}.",
        memory_id="nm-title",
        tags=["ops"],
        privacy="public",
    )
    add(
        "Near-miss mid-string tag",
        f"Near-miss mid-string tag document discussing {TERM}.",
        memory_id="nm-midtag",
        tags=["note:fleet_path:feedback-change-event-x"],
        privacy="public",
    )
    if include_nm_type:
        add(
            "Near-miss type without tag",
            f"Near-miss type change-event without tag discussing {TERM}.",
            memory_id="nm-type",
            memory_type="change-event",
            tags=["ops"],
            privacy="public",
        )
    add(
        "Private change event",
        f"Private change event audit record for {TERM} secret.",
        memory_id=PRIVATE_EVENT_ID,
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-priv", "sensitivity:private"],
        privacy="local-private",
    )

    _write_meta_index(
        repository.root,
        [
            ("feedback-change-event-20261122-01", None),
            ("feedback-change-event-20261122-02", None),
            ("feedback-change-event-priv", "local-private"),
        ],
    )
    MemoryIndex(repository.index_path).rebuild(repository)

    if with_git:
        (repository.root / ".gitignore").write_text(
            "index.sqlite3\nindex.sqlite3*\n.memfw.lock\n"
            ".memory-hybrid.sqlite*\n.memory-hybrid.manifest.json\n.memfw-related.sqlite*\n",
            encoding="utf-8",
        )
        _git(repository.root, "init")
        _git(repository.root, "add", "-A")
        _git(
            repository.root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial synthetic vault",
        )
    return repository, repository.root


def _build_seven_event_vault(tmp_path: Path) -> tuple[Repository, Path]:
    """Build a vault with 3 ordinary memories and 7 non-private change events."""

    repository = Repository(tmp_path / "vault-7", clock=lambda: BASE_CLOCK)
    repository.init()
    config_path = repository.root / "vault.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    for idx in range(1, 4):
        repository.add(
            f"Memory {idx}",
            f"Ordinary memory {idx} mentioning {TERM} progress.",
            memory_id=f"mem-{idx:02d}",
            tags=["ops"],
            privacy="public",
        )
    meta_entries: list[tuple[str, str | None]] = []
    for idx in range(1, 8):
        rel = f"feedback-change-event-20261122-{idx:02d}"
        repository.add(
            f"Change event {idx}",
            f"Change event {idx} recording {TERM} progress.",
            memory_id=f"evt-{idx:02d}",
            memory_type="change-event",
            tags=[f"fleet_path:{rel}"],
            privacy="public",
        )
        meta_entries.append((rel, None))
    _write_meta_index(repository.root, meta_entries)
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository, repository.root


def _snapshot_vault(root: Path) -> dict[str, Any]:
    return {
        "memories": tree_digest(root / "memories"),
        "vault_yaml": (root / "vault.yaml").read_bytes(),
        "events_jsonl": (root / "events.jsonl").read_bytes(),
        "head": _git(root, "rev-parse", "HEAD"),
        "tree": _git(root, "rev-parse", "HEAD^{tree}"),
    }


def _tamper_accounting_calls(monkeypatch: pytest.MonkeyPatch, *modules: Any) -> None:
    """Wrap verify_searchable_accounting wherever bound to inject a +1 mismatch."""

    import importlib

    import memfw.searchable as searchable

    patched = 0
    targets: list[Any] = [searchable, *modules]
    for mod_name in (
        "memfw.index",
        "memfw.index.readonly",
        "memfw.ports",
        "memfw.ports.searchable",
        "memfw_adapter_bm25s.provider",
        "memfw_adapter_bm25s._ports",
        "memfw_adapter_qdrant.vault",
        "memfw_adapter_qdrant._ports",
    ):
        try:
            targets.append(importlib.import_module(mod_name))
        except ImportError:
            pass

    seen_ids: set[int] = set()
    for mod in targets:
        if mod is None or id(mod) in seen_ids:
            continue
        seen_ids.add(id(mod))
        real_fn = getattr(mod, "verify_searchable_accounting", None)
        if not callable(real_fn):
            continue

        def _make_wrapper(fn: Any) -> Any:
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                if "change_event_documents" in kwargs:
                    kwargs["change_event_documents"] = kwargs["change_event_documents"] + 1
                elif len(args) >= 2 and isinstance(args[1], int):
                    args = (args[0], args[1] + 1, *args[2:])
                return fn(*args, **kwargs)

            return _wrapped

        monkeypatch.setattr(mod, "verify_searchable_accounting", _make_wrapper(real_fn))
        patched += 1

    assert patched > 0, "verify_searchable_accounting was not found to tamper"


# ---------------------------------------------------------------------------
# §1 Single predicate and fail-open rules
# ---------------------------------------------------------------------------


def test_single_predicate_and_fail_open_rules(tmp_path: Path) -> None:
    from memfw.searchable import ChangeEventMarker, is_change_event

    assert ProjectionChangeEventMarker is ChangeEventMarker
    prefix = ChangeEventMarker.tag_prefix
    assert prefix == "fleet_path:feedback-change-event-"

    def doc(
        memory_id: str,
        *,
        title: str = "Normal title",
        tags: Any = (),
        memory_type: str | None = None,
    ) -> MemoryDocument:
        return MemoryDocument(
            id=memory_id,
            title=title,
            body=f"Body about {TERM}",
            tags=list(tags),
            type=memory_type,
            created_at=BASE_CLOCK,
            updated_at=BASE_CLOCK,
        )

    # True iff tag starts with prefix after NFC normalization.
    exact_evt = doc("evt-exact", tags=[f"{prefix}20261122-01"])
    nfd_tag = unicodedata.normalize("NFD", f"{prefix}caf\u00e9-01")
    nfd_evt = doc("evt-nfd", tags=[nfd_tag])
    assert is_change_event(exact_evt) is True
    assert is_change_event(nfd_evt) is True
    assert projection_is_change_event(exact_evt, ProjectionPolicy()) is True

    # NFC-normalized custom prefix matches NFD tag via shared predicate in projection.
    custom_policy = ProjectionPolicy(
        change_event_marker=ChangeEventMarker(tag_prefix="fleet_path:caf\u00e9-")
    )
    assert (
        projection_is_change_event(
            doc("evt-custom-nfd", tags=["fleet_path:cafe\u0301-01"]),
            custom_policy,
        )
        is True
    )

    # Fail-open toward keeping (False):
    nm_title = doc("nm-title", title="Fleet change event x", tags=["ops"])
    nm_type = doc("nm-type", title="Some record", tags=["ops"], memory_type="change-event")
    nm_midtag = doc("nm-mid", tags=[f"note:{prefix}x"])
    nm_case = doc("nm-case", tags=["FLEET_PATH:feedback-change-event-x"])
    nm_traversal = doc("nm-trav", tags=[f"{prefix}../escape"])
    nm_leading_space = doc("nm-space", tags=[f" {prefix}x"])

    for candidate in (nm_title, nm_type, nm_midtag, nm_case, nm_traversal, nm_leading_space):
        assert is_change_event(candidate) is False, candidate.id
        assert projection_is_change_event(candidate, ProjectionPolicy()) is False, candidate.id

    # Malformed non-list/bytes/dict/non-str tags must fail open to False (never crash).
    for bad_tags in (
        f"{prefix}x",
        f"{prefix}x".encode(),
        {f"{prefix}x": True},
        123,
        None,
        [123, None, f"{prefix}x".encode()],
    ):
        constructed = MemoryDocument.model_construct(
            id="malformed",
            title="t",
            body="b",
            tags=bad_tags,
        )
        namespace = SimpleNamespace(title="t", type=None, tags=bad_tags)
        assert is_change_event(constructed) is False
        assert is_change_event(namespace) is False

    # export_projection uses the shared predicate and checks privacy/retired BEFORE change_event.
    proj_repo = Repository(tmp_path / "proj-vault", clock=lambda: BASE_CLOCK)
    proj_repo.init()
    proj_repo.add(
        "Active memory",
        "Ordinary active memory",
        memory_id="p-mem",
        tags=["fleet_path:p-mem.md"],
        privacy="public",
    )
    proj_repo.add(
        "Type only non-event",
        "Type change-event without marker tag",
        memory_id="p-type-only",
        memory_type="change-event",
        tags=["fleet_path:p-type-only.md"],
        privacy="public",
    )
    proj_repo.add(
        "Active change event",
        "Active change event body",
        memory_id="p-evt-active",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-active"],
        privacy="public",
    )
    proj_repo.add(
        "Private change event",
        "Private change event body",
        memory_id="p-evt-priv",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-priv", "sensitivity:private"],
        privacy="local-private",
    )
    proj_repo.add(
        "Retired change event",
        "Retired change event body",
        memory_id="p-evt-ret",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-ret"],
        privacy="public",
    )

    meta_file = tmp_path / "meta.json"
    meta_file.write_text(
        json.dumps(
            {
                "generated_at": BASE_CLOCK.isoformat().replace("+00:00", "Z"),
                "root": "/synthetic/files",
                "stats": {"items": 5},
                "items": [
                    {"path": "p-mem.md", "lifecycle": "active", "privacy": None, "scope": "fleet"},
                    {
                        "path": "p-type-only.md",
                        "lifecycle": "active",
                        "privacy": None,
                        "scope": "fleet",
                    },
                    {
                        "path": "feedback-change-event-active",
                        "lifecycle": "active",
                        "privacy": None,
                        "scope": "fleet",
                    },
                    {
                        "path": "feedback-change-event-priv",
                        "lifecycle": "active",
                        "privacy": "local-private",
                        "scope": "personal",
                    },
                    {
                        "path": "feedback-change-event-ret",
                        "lifecycle": "retired",
                        "privacy": None,
                        "scope": "fleet",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    result = export_projection(
        proj_repo.root,
        tmp_path / "proj-out",
        policy=ProjectionPolicy(skip_privacy=("local-private", "unknown")),
        lifecycle_source=meta_file,
        now=BASE_CLOCK,
    )
    counts = result["counts"]
    assert counts["projected"] == 2
    assert counts["skipped"]["privacy"] == 1
    assert counts["skipped"]["retired"] == 1
    assert counts["skipped"]["change_event"] == 1


# ---------------------------------------------------------------------------
# §2 & §6 Default search excludes change events, keeps near-misses
# ---------------------------------------------------------------------------


def test_default_search_excludes_change_events_keeps_near_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, root = _build_v1_vault(tmp_path, name="vault-full", include_nm_type=True)

    ro = readonly.search_vault(root, TERM, limit=20, clearance="public,shared")
    assert {item["id"] for item in ro["results"]} == ALL_MEMORY_IDS

    # Gateway across fts, hybrid, multihop, and two_stage (compat_fts & strict)
    gateway = Gateway(root, embedder=HashEmbeddingProvider(8), clearance="public,shared")
    for mode in ("fts", "hybrid", "multihop"):
        payload = gateway.search(TERM, limit=20, mode=mode)
        assert {item["id"] for item in payload["results"]} == ALL_MEMORY_IDS, mode

    for policy in ("compat_fts", "strict"):
        payload = gateway.search(TERM, limit=20, mode="two_stage", policy=policy)
        assert {item["id"] for item in payload["results"]} == ALL_MEMORY_IDS, policy

    # Also test hybrid without an embedder (internal FTS path)
    gateway_no_emb = Gateway(root, clearance="public,shared")
    assert {
        item["id"] for item in gateway_no_emb.search(TERM, limit=20, mode="hybrid")["results"]
    } == ALL_MEMORY_IDS

    # CLI memfw search
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    runner = CliRunner(env=TERMINAL_ENV)
    cli_res = runner.invoke(app, ["search", TERM, "--root", str(root), "--json"])
    assert cli_res.exit_code == 0, cli_res.output
    cli_payload = json.loads(cli_res.stdout)
    assert {item["id"] for item in cli_payload["results"]} == ALL_MEMORY_IDS

    # Exact §6 8-doc subset (without nm-type): 3 memories + 2 near-misses, 0 events.
    _, exact_root = _build_v1_vault(tmp_path, name="vault-exact-s6", include_nm_type=False)
    ro_exact = readonly.search_vault(exact_root, TERM, limit=20, clearance="public,shared")
    assert {item["id"] for item in ro_exact["results"]} == EXACT_SECTION6_MEMORY_IDS


# ---------------------------------------------------------------------------
# §2, §3 & §6 scope="events" and include_change_events=True + privacy first
# ---------------------------------------------------------------------------


def test_scope_events_and_include_change_events(tmp_path: Path) -> None:
    _, root = _build_v1_vault(tmp_path)

    ro_events = readonly.search_vault(
        root, TERM, limit=20, scope="events", clearance="public,shared"
    )
    assert {item["id"] for item in ro_events["results"]} == PUBLIC_EVENT_IDS
    assert all(item["kind"] == "change-event" for item in ro_events["results"])
    assert PRIVATE_EVENT_ID not in {item["id"] for item in ro_events["results"]}

    ro_inc = readonly.search_vault(
        root, TERM, limit=20, include_change_events=True, clearance="public,shared"
    )
    assert {item["id"] for item in ro_inc["results"]} == ALL_MEMORY_IDS | PUBLIC_EVENT_IDS
    assert PRIVATE_EVENT_ID not in {item["id"] for item in ro_inc["results"]}

    gateway = Gateway(root, embedder=HashEmbeddingProvider(8), clearance="public,shared")
    for mode in ("fts", "hybrid", "two_stage"):
        payload = gateway.search(TERM, limit=20, mode=mode, scope="events")
        assert {item["id"] for item in payload["results"]} == PUBLIC_EVENT_IDS, mode
        assert all(item["kind"] == "change-event" for item in payload["results"]), mode

    # Strict policy enforces privacy BEFORE change-event exclusion.
    strict_events = gateway.search(
        TERM, limit=20, mode="two_stage", policy="strict", scope="events"
    )
    assert {item["id"] for item in strict_events["results"]} == PUBLIC_EVENT_IDS
    assert all(item["kind"] == "change-event" for item in strict_events["results"])
    assert PRIVATE_EVENT_ID not in {item["id"] for item in strict_events["results"]}

    strict_memories = gateway.search(
        TERM, limit=20, mode="two_stage", policy="strict", scope="memories"
    )
    assert {item["id"] for item in strict_memories["results"]} == ALL_MEMORY_IDS
    assert PRIVATE_EVENT_ID not in {item["id"] for item in strict_memories["results"]}


# ---------------------------------------------------------------------------
# §3 & §6 scope="all" returns separate disjoint lists
# ---------------------------------------------------------------------------


def test_scope_all_returns_separate_disjoint_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, root = _build_v1_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")

    def _assert_all_payload(payload: dict[str, Any]) -> None:
        r_ids = [row["id"] for row in payload["results"]]
        e_ids = [row["id"] for row in payload["events"]]
        assert set(r_ids) == ALL_MEMORY_IDS
        assert set(e_ids) == PUBLIC_EVENT_IDS
        assert all(row["kind"] == "change-event" for row in payload["events"])
        assert all(row.get("kind") != "change-event" for row in payload["results"])
        assert set(r_ids).isdisjoint(set(e_ids))

    ro_all = readonly.search_vault(root, TERM, limit=20, scope="all", clearance="public,shared")
    _assert_all_payload(ro_all)

    runtime = build_runtime(
        root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    _assert_all_payload(runtime.search(TERM, limit=20, mode="fts", scope="all"))
    _assert_all_payload(runtime.recall_query(TERM, limit=20, scope="all"))

    runner = CliRunner(env=TERMINAL_ENV)
    for cmd in ("search", "recall"):
        res = runner.invoke(app, [cmd, TERM, "--root", str(root), "--scope", "all", "--json"])
        assert res.exit_code == 0, res.output
        _assert_all_payload(json.loads(res.stdout))


# ---------------------------------------------------------------------------
# §2, §3 & §6 RecallKernel, Runtime.recall_query, Gateway.recall, CLI recall
# ---------------------------------------------------------------------------


def test_recall_kernel_scope_and_intent_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, root = _build_seven_event_vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    expected_memories = {"mem-01", "mem-02", "mem-03"}
    expected_events = {f"evt-{i:02d}" for i in range(1, 8)}

    kernel = RecallKernel([FtsProvider(root)], resolvers=default_resolvers(root))

    out_mem = kernel.search(
        TERM, RecallBoundary(tier="fast", limit=20, sources=("fts",), scope="memories")
    )
    assert set(out_mem.ids) == expected_memories
    assert out_mem.events == ()

    out_evt = kernel.search(
        TERM, RecallBoundary(tier="fast", limit=20, sources=("fts",), scope="events")
    )
    assert set(out_evt.ids) == expected_events
    assert all(hit.extra.get("kind") == "change-event" for hit in out_evt.hits)

    out_all = kernel.search(
        TERM, RecallBoundary(tier="fast", limit=20, sources=("fts",), scope="all")
    )
    assert set(out_all.ids) == expected_memories
    all_event_ids = {ev.memory_id for ev in out_all.events}
    assert all_event_ids == expected_events
    assert all(ev.extra.get("kind") == "change-event" for ev in out_all.events)
    assert set(out_all.ids).isdisjoint(all_event_ids)

    out_prog = kernel.search(
        TERM, RecallBoundary(tier="fast", limit=20, sources=("fts",), intent="progress")
    )
    assert set(out_prog.ids) == expected_memories
    assert 1 <= len(out_prog.events) <= 5
    prog_event_ids = {ev.memory_id for ev in out_prog.events}
    assert prog_event_ids <= expected_events
    assert all(ev.extra.get("kind") == "change-event" for ev in out_prog.events)
    assert set(out_prog.ids).isdisjoint(prog_event_ids)

    out_fact = kernel.search(
        TERM, RecallBoundary(tier="fast", limit=20, sources=("fts",), intent="fact")
    )
    assert set(out_fact.ids) == expected_memories
    assert out_fact.events == ()

    def _check_payload_surface(call: Any) -> None:
        p_mem = call(scope="memories")
        assert {r["id"] for r in p_mem["results"]} == expected_memories
        assert not p_mem.get("events")

        p_evt = call(scope="events")
        assert {r["id"] for r in p_evt["results"]} == expected_events
        assert all(r["kind"] == "change-event" for r in p_evt["results"])

        p_all = call(scope="all")
        r_ids = {r["id"] for r in p_all["results"]}
        e_ids = {e["id"] for e in p_all["events"]}
        assert r_ids == expected_memories
        assert e_ids == expected_events
        assert all(e["kind"] == "change-event" for e in p_all["events"])
        assert r_ids.isdisjoint(e_ids)

        p_prog = call(intent="progress")
        assert {r["id"] for r in p_prog["results"]} == expected_memories
        assert 1 <= len(p_prog["events"]) <= 5
        assert {e["id"] for e in p_prog["events"]} <= expected_events
        assert all(e["kind"] == "change-event" for e in p_prog["events"])
        assert {r["id"] for r in p_prog["results"]}.isdisjoint(
            {e["id"] for e in p_prog["events"]}
        )

        p_fact = call(intent="fact")
        assert {r["id"] for r in p_fact["results"]} == expected_memories
        assert not p_fact.get("events")

    runtime = build_runtime(root, clearance=frozenset({"public", "shared"}), record_access=False)
    _check_payload_surface(lambda **kw: runtime.recall_query(TERM, limit=20, **kw))

    gateway = Gateway(root, clearance="public,shared")
    _check_payload_surface(lambda **kw: gateway.recall(TERM, limit=20, **kw))

    runner = CliRunner(env=TERMINAL_ENV)

    def _cli_recall(**kw: str) -> dict[str, Any]:
        args = ["recall", TERM, "--root", str(root), "--json"]
        if "scope" in kw:
            args.extend(["--scope", kw["scope"]])
        if "intent" in kw:
            args.extend(["--intent", kw["intent"]])
        res = runner.invoke(app, args)
        assert res.exit_code == 0, res.output
        return json.loads(res.stdout)

    _check_payload_surface(_cli_recall)


# ---------------------------------------------------------------------------
# §3 & §6 Invalid scope rejection
# ---------------------------------------------------------------------------


def test_invalid_scope_rejected_with_invalid_scope_reason(tmp_path: Path) -> None:
    from memfw.searchable import InvalidScopeError, validate_searchable_scope

    _, root = _build_v1_vault(tmp_path)

    with pytest.raises(InvalidScopeError) as exc_info:
        validate_searchable_scope("bogus")
    assert exc_info.value.reason == "invalid_scope"
    assert "invalid_scope" in str(exc_info.value)

    kernel = RecallKernel([FtsProvider(root)], resolvers=default_resolvers(root))
    with pytest.raises(InvalidScopeError) as exc_info:
        boundary = RecallBoundary(tier="fast", scope="bogus")
        kernel.search(TERM, boundary)
    assert exc_info.value.reason == "invalid_scope"
    assert "invalid_scope" in str(exc_info.value)

    runtime = build_runtime(root, clearance=frozenset({"public", "shared"}), record_access=False)
    with pytest.raises(InvalidScopeError) as exc_info:
        runtime.search(TERM, mode="fts", search_scope="bogus")
    assert exc_info.value.reason == "invalid_scope"
    assert "invalid_scope" in str(exc_info.value)

    with pytest.raises(InvalidScopeError) as exc_info:
        runtime.recall_query(TERM, scope="bogus")
    assert exc_info.value.reason == "invalid_scope"
    assert "invalid_scope" in str(exc_info.value)

    runner = CliRunner(env=TERMINAL_ENV)
    for cmd in ("search", "recall"):
        res = runner.invoke(app, [cmd, "q", "--root", str(root), "--scope", "bogus"])
        assert res.exit_code == 2
        assert "invalid_scope" in _plain(res.output)


# ---------------------------------------------------------------------------
# §2, §4 & §6 bm25s adapter exclusion, opt-in, and accounting
# ---------------------------------------------------------------------------


def test_bm25s_adapter_exclusion_opt_in_and_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, root = _build_v1_vault(tmp_path)
    data_dir = tmp_path / "bm"

    provider = Bm25sProvider(Bm25sSettings(vault=root, data_dir=data_dir))
    st = provider.status()
    assert st["skipped"]["change_event"] == 2
    assert st["skipped"]["privacy"] == 1
    assert st["memory_documents"] == 6
    assert st["change_event_documents"] == 2
    assert st["vault_documents_considered"] == 8
    assert st["documents"] == 6

    hits = provider.search(TERM, limit=20, budget=RecallBudget(), tenant="", as_of=None)
    assert {c.ref for c in hits} == ALL_MEMORY_IDS

    # Opt-in include_change_events=True via Settings / factory
    opt_in = bm25s_factory(
        {
            "vault": str(root),
            "data_dir": str(tmp_path / "bm-opt"),
            "include_change_events": True,
        }
    )
    st_inc = opt_in.status()
    assert st_inc["skipped"]["change_event"] == 0
    assert st_inc["skipped"]["privacy"] == 1
    assert st_inc["memory_documents"] == 6
    assert st_inc["change_event_documents"] == 2
    assert st_inc["vault_documents_considered"] == 8
    assert st_inc["documents"] == 8
    hits_inc = opt_in.search(TERM, limit=20, budget=RecallBudget(), tenant="", as_of=None)
    assert {c.ref for c in hits_inc} == ALL_MEMORY_IDS | PUBLIC_EVENT_IDS
    assert PRIVATE_EVENT_ID not in {c.ref for c in hits_inc}

    # CLI memfw-adapter-bm25s build (default and --include-change-events)
    assert (
        bm25s_cli_main(["build", "--vault", str(root), "--data-dir", str(tmp_path / "bm-c1")])
        == 0
    )
    cli_default = json.loads(capsys.readouterr().out)
    assert cli_default["skipped"]["change_event"] == 2
    assert cli_default["skipped"]["privacy"] == 1
    assert cli_default["memory_documents"] == 6
    assert cli_default["change_event_documents"] == 2
    assert cli_default["vault_documents_considered"] == 8

    assert (
        bm25s_cli_main(
            [
                "build",
                "--vault",
                str(root),
                "--data-dir",
                str(tmp_path / "bm-c2"),
                "--include-change-events",
            ]
        )
        == 0
    )
    cli_inc = json.loads(capsys.readouterr().out)
    assert cli_inc["skipped"]["change_event"] == 0
    assert cli_inc["skipped"]["privacy"] == 1

    # Tampered accounting fails rebuild with searchable_accounting_mismatch and preserves idx-<fp>
    idx_dir = provider.index_dir()
    prev_dirs = sorted(p.name for p in idx_dir.glob("idx-*"))
    assert len(prev_dirs) == 1
    prev_files = {
        p.relative_to(idx_dir).as_posix(): p.read_bytes()
        for p in sorted((idx_dir / prev_dirs[0]).rglob("*"))
        if p.is_file()
    }

    _tamper_accounting_calls(monkeypatch, bm25s_store)
    rebuilder = Bm25sProvider(Bm25sSettings(vault=root, data_dir=data_dir, k1=1.7))
    with pytest.raises(
        (ValueError, bm25s_store.StoreError, MemfwError),
        match="searchable_accounting_mismatch",
    ):
        rebuilder.refresh()

    after_dirs = sorted(p.name for p in idx_dir.glob("idx-*"))
    assert after_dirs == prev_dirs
    after_files = {
        p.relative_to(idx_dir).as_posix(): p.read_bytes()
        for p in sorted((idx_dir / prev_dirs[0]).rglob("*"))
        if p.is_file()
    }
    assert after_files == prev_files
    # Previous provider still searches old documents cleanly
    prev_hits = provider.search(TERM, limit=20, budget=RecallBudget(), tenant="", as_of=None)
    assert {c.ref for c in prev_hits} == ALL_MEMORY_IDS


# ---------------------------------------------------------------------------
# §2, §4 & §6 Qdrant adapter exclusion, opt-in, and accounting
# ---------------------------------------------------------------------------


def test_qdrant_adapter_exclusion_opt_in_and_accounting(
    tmp_path: Path, fake_qdrant: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, root = _build_v1_vault(tmp_path)

    provider = qdrant_factory(
        {
            "vault": str(root),
            "url": fake_qdrant.url,
            "embedder": WordsEmbedder(),
        }
    )
    report = qdrant_sync(provider)
    assert report.skipped["change_event"] == 2
    assert report.skipped["privacy"] == 1
    assert report.memory_documents == 6
    assert report.change_event_documents == 2
    assert report.vault_documents_considered == 8
    assert report.upserted == 6

    stored_ids = {
        point["payload"]["memory_id"]
        for point in fake_qdrant.collections["memfw"]["points"].values()
    }
    assert stored_ids == ALL_MEMORY_IDS

    # Opt-in include_change_events=True into separate collection
    opt_in = qdrant_factory(
        {
            "vault": str(root),
            "url": fake_qdrant.url,
            "collection": "memfw-events",
            "include_change_events": True,
            "embedder": WordsEmbedder(),
        }
    )
    report_inc = qdrant_sync(opt_in)
    assert report_inc.skipped["change_event"] == 0
    assert report_inc.skipped["privacy"] == 1
    assert report_inc.memory_documents == 6
    assert report_inc.change_event_documents == 2
    assert report_inc.vault_documents_considered == 8
    assert report_inc.upserted == 8

    stored_inc_ids = {
        point["payload"]["memory_id"]
        for point in fake_qdrant.collections["memfw-events"]["points"].values()
    }
    assert stored_inc_ids == ALL_MEMORY_IDS | PUBLIC_EVENT_IDS
    assert PRIVATE_EVENT_ID not in stored_inc_ids

    # Tampered accounting before second sync raises QdrantError("searchable_accounting_mismatch")
    # AND leaves previously synced points in FakeQdrant 100% untouched.
    before_points = copy.deepcopy(fake_qdrant.collections["memfw"]["points"])
    repo.update("mem-03", privacy="local-private")
    _tamper_accounting_calls(monkeypatch, qdrant_sync_mod)
    with pytest.raises(QdrantError, match="searchable_accounting_mismatch"):
        qdrant_sync(provider)
    assert fake_qdrant.collections["memfw"]["points"] == before_points


# ---------------------------------------------------------------------------
# §4, §5 & §6 Accounting, retrieval_health, status, and vault immutability
# ---------------------------------------------------------------------------


def test_accounting_health_status_and_vault_immutability(
    tmp_path: Path, fake_qdrant: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, root = _build_v1_vault(tmp_path)
    monkeypatch.setenv("MEMFW_RECORD_ACCESS", "0")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    before = _snapshot_vault(root)

    runtime = build_runtime(
        root,
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    search_fts = runtime.search(TERM, limit=20, mode="fts")
    search_2s = runtime.search(TERM, limit=20, mode="two_stage")
    for payload in (search_fts, search_2s):
        rh = payload["retrieval_health"]
        assert rh["memory_documents"] == 6
        assert rh["change_event_documents"] >= 2
        assert (
            rh["memory_documents"] + rh["change_event_documents"]
            == rh["vault_documents_considered"]
        )

    rt_status = runtime.status(repo)
    assert rt_status["memory_documents"] == 6
    assert rt_status["change_event_documents"] >= 2
    assert (
        rt_status["memory_documents"] + rt_status["change_event_documents"]
        == rt_status["vault_documents_considered"]
    )

    runner = CliRunner(env=TERMINAL_ENV)
    status_res = runner.invoke(app, ["status", "--root", str(root), "--json"])
    assert status_res.exit_code == 0, status_res.output
    cli_status = json.loads(status_res.stdout)
    assert cli_status["memory_documents"] == 6
    assert cli_status["change_event_documents"] >= 2
    assert (
        cli_status["memory_documents"] + cli_status["change_event_documents"]
        == cli_status["vault_documents_considered"]
    )

    # Also exercise readonly search, recall_query, bm25s, and Qdrant before immutability assertion.
    readonly.search_vault(root, TERM, limit=20, clearance="public,shared")
    readonly.search_vault(root, TERM, limit=20, scope="all", clearance="public,shared")
    runtime.recall_query(TERM, limit=20, scope="all")
    bm = Bm25sProvider(Bm25sSettings(vault=root, data_dir=tmp_path / "bm-imm"))
    bm.search(TERM, limit=20, budget=RecallBudget(), tenant="", as_of=None)
    qp = qdrant_factory({"vault": str(root), "url": fake_qdrant.url, "embedder": WordsEmbedder()})
    qdrant_sync(qp)
    qp.search(TERM, limit=20, budget=RecallBudget(), tenant="", as_of=None)

    # Vault files and git tree/HEAD must be byte-for-byte unchanged.
    assert _snapshot_vault(root) == before
    assert _git(root, "status", "--porcelain") == ""

    # Tampered accounting in health.derive fails with searchable_accounting_mismatch.
    with pytest.raises(ValueError, match="searchable_accounting_mismatch"):
        health.derive(
            result_count=1,
            memory_documents=6,
            change_event_documents=3,
            vault_documents_considered=8,
        )

    # Tampered accounting in MemoryIndex.rebuild fails and preserves previous index.sqlite3.
    prev_index_bytes = repo.index_path.read_bytes()
    _tamper_accounting_calls(monkeypatch)
    with pytest.raises((ValueError, MemfwError), match="searchable_accounting_mismatch"):
        MemoryIndex(repo.index_path).rebuild(repo)
    assert repo.index_path.read_bytes() == prev_index_bytes
    assert _snapshot_vault(root) == before


# ---------------------------------------------------------------------------
# Wave 5B regression tests: starvation, quoting/CRLF, alias fusion, adapters,
# and auxiliary retrieval / context / HTTP v3 parity paths
# ---------------------------------------------------------------------------


def _init_public_legacy_vault(tmp_path: Path, name: str) -> tuple[Repository, Path]:
    vault_dir = tmp_path / name
    repository = Repository(vault_dir, clock=lambda: BASE_CLOCK)
    repository.init()
    config_path = repository.root / "vault.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    return repository, repository.root


def test_starvation_resistance_on_event_heavy_and_memory_heavy_vaults(tmp_path: Path) -> None:
    # Event-heavy vault: 60 non-private change events + 2 ordinary memories.
    eh_repo, eh_root = _init_public_legacy_vault(tmp_path, "event-heavy")
    for idx in range(1, 61):
        eh_repo.add(
            f"Heavy event {idx:02d}",
            f"Audit change event {idx:02d} mentioning {TERM}.",
            memory_id=f"evt-{idx:02d}",
            memory_type="change-event",
            tags=[f"fleet_path:feedback-change-event-heavy-{idx:02d}"],
            privacy="public",
        )
    eh_repo.add(
        "Ordinary A",
        f"Ordinary memory A mentioning {TERM}.",
        memory_id="mem-a",
        tags=["ops"],
        privacy="public",
    )
    eh_repo.add(
        "Ordinary B",
        f"Ordinary memory B mentioning {TERM}.",
        memory_id="mem-b",
        tags=["ops"],
        privacy="public",
    )
    MemoryIndex(eh_repo.index_path).rebuild(eh_repo)

    ro_eh = readonly.search_vault(eh_root, TERM, limit=2, clearance="public,shared")
    assert ro_eh["results"] != []
    assert {item["id"] for item in ro_eh["results"]} == {"mem-a", "mem-b"}
    assert all(item.get("kind") != "change-event" for item in ro_eh["results"])

    gw_eh = Gateway(eh_root, embedder=HashEmbeddingProvider(8), clearance="public,shared")
    for mode in ("fts", "hybrid", "multihop", "two_stage"):
        payload = gw_eh.search(TERM, limit=2, mode=mode)
        assert payload["results"] != [], mode
        assert {item["id"] for item in payload["results"]} == {"mem-a", "mem-b"}, mode
        assert all(item.get("kind") != "change-event" for item in payload["results"]), mode

    rt_eh = build_runtime(
        eh_root,
        embedder=HashEmbeddingProvider(8),
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rq_eh = rt_eh.recall_query(TERM, limit=2)
    assert rq_eh["results"] != []
    assert {item["id"] for item in rq_eh["results"]} == {"mem-a", "mem-b"}
    assert all(item.get("kind") != "change-event" for item in rq_eh["results"])

    rk_eh = RecallKernel([FtsProvider(eh_root)], resolvers=default_resolvers(eh_root)).search(
        TERM, RecallBoundary(tier="fast", limit=2, sources=("fts",), scope="memories")
    )
    assert rk_eh.hits != ()
    assert set(rk_eh.ids) == {"mem-a", "mem-b"}
    assert rk_eh.events == ()

    # Memory-heavy vault: 60 ordinary memories + 2 non-private change events.
    mh_repo, mh_root = _init_public_legacy_vault(tmp_path, "memory-heavy")
    for idx in range(1, 61):
        mh_repo.add(
            f"Heavy memory {idx:02d}",
            f"Ordinary memory {idx:02d} mentioning {TERM}.",
            memory_id=f"mem-{idx:02d}",
            tags=["ops"],
            privacy="public",
        )
    mh_repo.add(
        "Event X",
        f"Change event X mentioning {TERM}.",
        memory_id="evt-x",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-x"],
        privacy="public",
    )
    mh_repo.add(
        "Event Y",
        f"Change event Y mentioning {TERM}.",
        memory_id="evt-y",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-y"],
        privacy="public",
    )
    MemoryIndex(mh_repo.index_path).rebuild(mh_repo)

    ro_mh = readonly.search_vault(
        mh_root, TERM, limit=2, scope="events", clearance="public,shared"
    )
    assert {item["id"] for item in ro_mh["results"]} == {"evt-x", "evt-y"}
    assert all(item["kind"] == "change-event" for item in ro_mh["results"])

    gw_mh = Gateway(mh_root, embedder=HashEmbeddingProvider(8), clearance="public,shared")
    for mode in ("fts", "hybrid", "two_stage"):
        payload = gw_mh.search(TERM, limit=2, mode=mode, scope="events")
        assert {item["id"] for item in payload["results"]} == {"evt-x", "evt-y"}, mode
        assert all(item["kind"] == "change-event" for item in payload["results"]), mode

    rt_mh = build_runtime(
        mh_root,
        embedder=HashEmbeddingProvider(8),
        clearance=frozenset({"public", "shared"}),
        record_access=False,
    )
    rq_mh = rt_mh.recall_query(TERM, limit=2, scope="events")
    assert {item["id"] for item in rq_mh["results"]} == {"evt-x", "evt-y"}
    assert all(item["kind"] == "change-event" for item in rq_mh["results"])

    rk_mh = RecallKernel([FtsProvider(mh_root)], resolvers=default_resolvers(mh_root)).search(
        TERM, RecallBoundary(tier="fast", limit=2, sources=("fts",), scope="events")
    )
    assert set(rk_mh.ids) == {"evt-x", "evt-y"}
    assert all(hit.extra.get("kind") == "change-event" for hit in rk_mh.hits)


def test_quoted_comma_and_crlf_tags_fail_open_toward_memories(tmp_path: Path) -> None:
    from memfw.runtime.search import _frontmatter_tags

    repo, root = _init_public_legacy_vault(tmp_path, "quoted-crlf")
    repo.add("DQ memory", f"Double-quoted tag {TERM}.", memory_id="mem-dq", privacy="public")
    repo.add("SQ memory", f"Single-quoted tag {TERM}.", memory_id="mem-sq", privacy="public")
    repo.add("CRLF memory", f"CRLF frontmatter {TERM}.", memory_id="mem-crlf", privacy="public")
    repo.add(
        "CRLF event",
        f"CRLF change event {TERM}.",
        memory_id="evt-crlf",
        memory_type="change-event",
        privacy="public",
    )

    patches = {
        "mem-dq": ('tags: ["note,fleet_path:feedback-change-event-x"] # comment', False),
        "mem-sq": ("tags: ['note,fleet_path:feedback-change-event-y']", False),
        "mem-crlf": ('tags: ["ops"]', True),
        "evt-crlf": ('tags: ["fleet_path:feedback-change-event-crlf"]', True),
    }
    for memory_id, (tag_line, use_crlf) in patches.items():
        md_path = root / "memories" / f"{memory_id}.md"
        text = md_path.read_text(encoding="utf-8")
        assert "tags: []" in text
        updated = text.replace("tags: []", tag_line, 1)
        if use_crlf:
            md_path.write_bytes(updated.replace("\n", "\r\n").encode("utf-8"))
        else:
            md_path.write_text(updated, encoding="utf-8")

    MemoryIndex(repo.index_path).rebuild(repo)

    assert (
        _frontmatter_tags(
            b'---\r\ntags: ["note,fleet_path:feedback-change-event-x"] # comment\r\n---\r\n'
        )
        == ["note,fleet_path:feedback-change-event-x"]
    )
    assert (
        _frontmatter_tags(
            b"---\r\ntags: ['note,fleet_path:feedback-change-event-y']\r\n---\r\n"
        )
        == ["note,fleet_path:feedback-change-event-y"]
    )
    assert _frontmatter_tags((root / "memories" / "mem-dq.md").read_bytes()) == [
        "note,fleet_path:feedback-change-event-x"
    ]
    assert _frontmatter_tags((root / "memories" / "mem-crlf.md").read_bytes()) == ["ops"]
    assert _frontmatter_tags((root / "memories" / "evt-crlf.md").read_bytes()) == [
        "fleet_path:feedback-change-event-crlf"
    ]

    expected = {"mem-dq", "mem-sq", "mem-crlf"}
    gateway = Gateway(root)
    for mode in ("fts", "multihop", "two_stage"):
        payload = gateway.search(TERM, limit=20, mode=mode)
        ids = {item["id"] for item in payload["results"]}
        assert ids == expected, mode
        assert "evt-crlf" not in ids, mode

    kernel_out = RecallKernel([FtsProvider(root)], resolvers=default_resolvers(root)).search(
        TERM, RecallBoundary(tier="fast", limit=20, sources=("fts",), scope="memories")
    )
    assert set(kernel_out.ids) == expected
    assert "evt-crlf" not in kernel_out.ids


def test_alias_fusion_does_not_truncate_valid_memories(tmp_path: Path) -> None:
    repo, root = _init_public_legacy_vault(tmp_path, "alias-fusion")

    repo.add(
        "Private alias record",
        "Private zxqalias payload.",
        memory_id="aaa-priv",
        about=["concept:topic:alpha"],
        privacy="local-private",
    )
    repo.add(
        "Change event alias record",
        "Change event zxqalias payload.",
        memory_id="evt-alias",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-alias"],
        about=["concept:topic:alpha"],
        privacy="public",
    )
    repo.add(
        "Ordinary alpha A",
        "First ordinary memory without literal query token.",
        memory_id="mem-a",
        about=["concept:topic:alpha"],
        privacy="public",
    )
    repo.add(
        "Ordinary alpha B",
        "Second ordinary memory without literal query token.",
        memory_id="mem-b",
        about=["concept:topic:alpha"],
        privacy="public",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    save_concept(
        root,
        Concept(
            oid="concept:topic:alpha",
            class_name="Concept",
            pref_label="Alpha Topic",
            alt_labels=(Label("zxqalias"),),
            status="active",
        ),
        apply=True,
    )
    assert (root / "concepts" / "Concept" / "alpha.md").is_file()

    gateway = Gateway(root, embedder=HashEmbeddingProvider(8), clearance="public,shared")
    for mode in ("hybrid", "multihop"):
        payload = gateway.search("zxqalias", limit=2, mode=mode)
        ids = {item["id"] for item in payload["results"]}
        assert ids == {"mem-a", "mem-b"}, mode
        assert "aaa-priv" not in ids, mode
        assert "evt-alias" not in ids, mode
        assert all(
            item["why"] == "alias(zxqalias→concept:topic:alpha)"
            for item in payload["results"]
        ), mode


def test_adapters_private_event_only_vault_emits_zero_change_event_skipped(
    tmp_path: Path, fake_qdrant: FakeQdrant
) -> None:
    repo, root = _init_public_legacy_vault(tmp_path, "private-event-only")
    repo.add(
        "Public ordinary memory",
        f"Public memory about {TERM}.",
        memory_id="mem-pub",
        tags=["ops"],
        privacy="public",
    )
    repo.add(
        "Private change event",
        f"Private change event about {TERM}.",
        memory_id="evt-priv",
        memory_type="change-event",
        tags=["fleet_path:feedback-change-event-priv", "sensitivity:private"],
        privacy="local-private",
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    bm = Bm25sProvider(Bm25sSettings(vault=root, data_dir=tmp_path / "bm"))
    st = bm.status()
    assert st["skipped"]["privacy"] == 1
    assert st["skipped"]["change_event"] == 0
    assert st["memory_documents"] == 1
    assert st["change_event_documents"] == 0
    assert st["vault_documents_considered"] == 1
    bm_hits = bm.search(TERM, limit=20, budget=RecallBudget(), tenant="", as_of=None)
    assert {c.ref for c in bm_hits} == {"mem-pub"}

    qp = qdrant_factory({"vault": str(root), "url": fake_qdrant.url, "embedder": WordsEmbedder()})
    report = qdrant_sync(qp)
    assert report.skipped["privacy"] == 1
    assert report.skipped["change_event"] == 0
    assert report.memory_documents == 1
    assert report.change_event_documents == 0
    assert report.vault_documents_considered == 1
    stored_ids = {
        point["payload"]["memory_id"]
        for point in fake_qdrant.collections["memfw"]["points"].values()
    }
    assert stored_ids == {"mem-pub"}


def test_auxiliary_paths_index_search_context_and_http_v3_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    repo, root = _init_public_legacy_vault(tmp_path, "aux-paths")
    repo.add(
        "Hot ordinary memory",
        f"Hot anchor memory matching {TERM}.",
        memory_id="mem-hot",
        layer=Layer.ANCHOR,
        tags=["ops"],
        privacy="public",
    )
    repo.add(
        "Cold change event",
        f"Cold procedural change event matching {TERM}.",
        memory_id="evt-cold",
        layer=Layer.CURRENT,
        tier=Tier.COLD,
        memory_type="procedural",
        tags=["fleet_path:feedback-change-event-cold"],
        privacy="public",
    )
    assert repo.get("evt-cold").tier == Tier.COLD

    index = MemoryIndex(repo.index_path)
    index.rebuild(repo)
    assert {row[0] for row in index.search(TERM, limit=20)} == {"mem-hot", "evt-cold"}

    retrieved = VaultRetriever(repo, record_access=True, autowarm=True).retrieve(TERM, limit=20)
    assert retrieved == ["mem-hot"]
    assert repo.get("evt-cold").tier.value == "cold"
    assert not any(
        ev.kind == EventKind.MEMORY_ACCESS and ev.details.get("memory_id") == "evt-cold"
        for ev in repo.events()
    )

    runner = CliRunner(env=TERMINAL_ENV)
    dry_res = runner.invoke(
        app, ["index", "search", TERM, "--root", str(root), "--dry-run", "--json"]
    )
    assert dry_res.exit_code == 0, dry_res.output
    dry_payload = json.loads(dry_res.stdout)
    assert [row[0] for row in dry_payload["results"]] == ["mem-hot"]

    live_res = runner.invoke(app, ["index", "search", TERM, "--root", str(root), "--json"])
    assert live_res.exit_code == 0, live_res.output
    live_payload = json.loads(live_res.stdout)
    assert [row["id"] for row in live_payload["results"]] == ["mem-hot"]
    assert repo.get("evt-cold").tier.value == "cold"
    assert not any(
        ev.kind == EventKind.MEMORY_ACCESS and ev.details.get("memory_id") == "evt-cold"
        for ev in repo.events()
    )
    access_lines = [
        json.loads(line)
        for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert not any(
        entry.get("kind") == "memory_access"
        and entry.get("details", {}).get("memory_id") == "evt-cold"
        for entry in access_lines
    )

    runtime = build_runtime(root, clearance=frozenset({"public", "shared"}), record_access=False)
    ctx_v1 = runtime.context_v1(repo, limit_tokens=4000)
    assert [entry["id"] for entry in ctx_v1["entries"]] == ["mem-hot"]
    keep = runtime.context_keep("compat_fts", now=BASE_CLOCK)
    assert keep(repo.get("mem-hot")) is True
    assert keep(repo.get("evt-cold")) is False

    rt_status = runtime.status(repo)
    assert rt_status["memory_documents"] == 1
    assert rt_status["change_event_documents"] == 1
    assert rt_status["vault_documents_considered"] == 2

    readonly_service = importlib.import_module("scripts.memfw_readonly_service")
    v3_payload = readonly_service.search_vault_v3(
        root, TERM, limit=20, scope="all", clearance="public,shared"
    )
    assert v3_payload["contract"] == "memfw-http/3"
    assert [item["id"] for item in v3_payload["results"]] == ["mem-hot"]
    assert [item["id"] for item in v3_payload["events"]] == ["evt-cold"]
    assert all(item["kind"] == "change-event" for item in v3_payload["events"])
    assert all(
        "recorded_at" in item and item["recorded_at"] is not None
        for item in v3_payload["results"]
    )
    assert all(
        "recorded_at" in item and item["recorded_at"] is not None
        for item in v3_payload["events"]
    )


def _multisection_5kb_body(label: str, *, term_repeats: int = 24) -> str:
    sections: list[str] = []
    for sec_idx in range(1, 4):
        term_cluster = " ".join([TERM] * term_repeats)
        paragraph = (
            f"Section {sec_idx} rollout audit for {label} tracking configuration drift, "
            "snapshot verification, checkpoint latency, and operational readiness. "
        ) * 11
        sections.append(f"## Section {sec_idx}\n\n{term_cluster}\n\n{paragraph}")
    body = "\n\n".join(sections)
    assert len(body) > 4500
    return body


def test_multisection_5kb_change_events_do_not_starve_hybrid_or_vector(tmp_path: Path) -> None:
    import sqlite3

    from memfw.notes import NotesIndex
    from memfw.recall.builtin import HybridProvider

    pytest.importorskip("sqlite_vec")

    # Event-heavy vault: 60 ~5 KB multi-section change events + 2 ordinary memories.
    eh_repo, eh_root = _init_public_legacy_vault(tmp_path, "multisection-event-heavy")
    eh_docs: list[dict[str, Any]] = [
        {
            "title": f"Multi-section event {idx:02d}",
            "body": _multisection_5kb_body(f"event-{idx:02d}"),
            "memory_id": f"evt-{idx:02d}",
            "memory_type": "change-event",
            "tags": [f"fleet_path:feedback-change-event-multi-{idx:02d}"],
            "privacy": "public",
        }
        for idx in range(1, 61)
    ] + [
        {
            "title": "Ordinary A",
            "body": (
                f"Ordinary memory A noting {TERM} baseline. "
                + (
                    "General engineering context covering architecture, deployment, "
                    "monitoring, backups, and testing procedures. "
                )
                * 6
            ),
            "memory_id": "mem-a",
            "tags": ["ops"],
            "privacy": "public",
        },
        {
            "title": "Ordinary B",
            "body": (
                f"Ordinary memory B noting {TERM} baseline. "
                + (
                    "General engineering context covering architecture, deployment, "
                    "monitoring, backups, and testing procedures. "
                )
                * 6
            ),
            "memory_id": "mem-b",
            "tags": ["ops"],
            "privacy": "public",
        },
    ]
    eh_repo.add_many(eh_docs)
    MemoryIndex(eh_repo.index_path).rebuild(eh_repo)

    gw_eh = Gateway(eh_root, embedder=WordsEmbedder(), clearance="public,shared")
    for mode in ("hybrid", "vector"):
        payload = gw_eh.search(TERM, limit=2, mode=mode)
        assert {item["id"] for item in payload["results"]} == {"mem-a", "mem-b"}, mode
        assert payload["mode"] == mode, mode
        assert payload["degraded"] is False, mode
        assert all(item.get("kind") != "change-event" for item in payload["results"]), mode

    two_stage_eh = gw_eh.search(TERM, limit=2, mode="two_stage")
    assert {item["id"] for item in two_stage_eh["results"]} == {"mem-a", "mem-b"}
    assert two_stage_eh["degraded"] is False
    assert all(item.get("kind") != "change-event" for item in two_stage_eh["results"])

    rk_eh = RecallKernel(
        [FtsProvider(eh_root), HybridProvider(eh_root, embedder=WordsEmbedder())],
        resolvers=default_resolvers(eh_root),
    ).search(
        TERM,
        RecallBoundary(tier="fast", limit=2, sources=("fts", "hybrid"), scope="memories"),
    )
    assert set(rk_eh.ids) == {"mem-a", "mem-b"}
    assert rk_eh.partial is False
    eh_scopes = {row.source: row for row in rk_eh.scope}
    assert eh_scopes["hybrid"].status == "ok"

    # Direct NotesIndex check with vec_sections and candidates=5000 (above sqlite-vec 4096 k cap).
    db_path = eh_root / ".memory-hybrid.sqlite"
    with sqlite3.connect(db_path) as conn:
        assert (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name='vec_sections'").fetchone()
            is not None
        )
        section_count = int(conn.execute("SELECT count(*) FROM sections").fetchone()[0])
        assert section_count >= 182
    vec_hits = NotesIndex(db_path, embedder=WordsEmbedder()).search(
        TERM, candidates=5000, mode="vector", change_event_mode="exclude"
    )
    assert {Path(hit.path).stem for hit in vec_hits} == {"mem-a", "mem-b"}

    # Reverse vault: 60 ~5 KB multi-section ordinary memories + 2 change events.
    mh_repo, mh_root = _init_public_legacy_vault(tmp_path, "multisection-memory-heavy")
    mh_docs: list[dict[str, Any]] = [
        {
            "title": f"Multi-section memory {idx:02d}",
            "body": _multisection_5kb_body(f"memory-{idx:02d}"),
            "memory_id": f"mem-{idx:02d}",
            "tags": ["ops"],
            "privacy": "public",
        }
        for idx in range(1, 61)
    ] + [
        {
            "title": "Event X",
            "body": (
                f"Change event X noting {TERM} baseline. "
                + (
                    "General operational audit covering rollout progress, "
                    "checkpoint status, timing, and verification notes. "
                )
                * 6
            ),
            "memory_id": "evt-x",
            "memory_type": "change-event",
            "tags": ["fleet_path:feedback-change-event-x"],
            "privacy": "public",
        },
        {
            "title": "Event Y",
            "body": (
                f"Change event Y noting {TERM} baseline. "
                + (
                    "General operational audit covering rollout progress, "
                    "checkpoint status, timing, and verification notes. "
                )
                * 6
            ),
            "memory_id": "evt-y",
            "memory_type": "change-event",
            "tags": ["fleet_path:feedback-change-event-y"],
            "privacy": "public",
        },
    ]
    mh_repo.add_many(mh_docs)
    MemoryIndex(mh_repo.index_path).rebuild(mh_repo)

    gw_mh = Gateway(mh_root, embedder=WordsEmbedder(), clearance="public,shared")
    for mode in ("hybrid", "vector", "two_stage"):
        payload = gw_mh.search(TERM, limit=2, mode=mode, scope="events")
        assert {item["id"] for item in payload["results"]} == {"evt-x", "evt-y"}, mode
        if mode in {"hybrid", "vector"}:
            assert payload["mode"] == mode, mode
        assert payload["degraded"] is False, mode
        assert all(item.get("kind") == "change-event" for item in payload["results"]), mode

    rk_mh = RecallKernel(
        [FtsProvider(mh_root), HybridProvider(mh_root, embedder=WordsEmbedder())],
        resolvers=default_resolvers(mh_root),
    ).search(
        TERM,
        RecallBoundary(tier="fast", limit=2, sources=("fts", "hybrid"), scope="events"),
    )
    assert set(rk_mh.ids) == {"evt-x", "evt-y"}
    assert rk_mh.partial is False
    mh_scopes = {row.source: row for row in rk_mh.scope}
    assert mh_scopes["hybrid"].status == "ok"
    assert all(hit.extra.get("kind") == "change-event" for hit in rk_mh.hits)


def test_index_search_dry_run_no_starvation_above_1000_events(tmp_path: Path) -> None:
    repo, root = _init_public_legacy_vault(tmp_path, "over-1000-events")
    docs: list[dict[str, Any]] = [
        {
            "title": f"Event {idx:04d}",
            "body": f"Audit change event {idx:04d} matching {TERM} and {TERM}.",
            "memory_id": f"evt-{idx:04d}",
            "memory_type": "change-event",
            "tags": [f"fleet_path:feedback-change-event-{idx:04d}"],
            "privacy": "public",
        }
        for idx in range(1, 1051)
    ] + [
        {
            "title": "Ordinary A",
            "body": f"Ordinary memory A context matching {TERM}.",
            "memory_id": "mem-a",
            "tags": ["ops"],
            "privacy": "public",
        },
        {
            "title": "Ordinary B",
            "body": f"Ordinary memory B context matching {TERM}.",
            "memory_id": "mem-b",
            "tags": ["ops"],
            "privacy": "public",
        },
    ]
    repo.add_many(docs)
    MemoryIndex(repo.index_path).rebuild(repo)

    retrieved = VaultRetriever(repo).retrieve(TERM, limit=2)
    assert set(retrieved) == {"mem-a", "mem-b"}

    runner = CliRunner(env=TERMINAL_ENV)
    dry_res = runner.invoke(
        app, ["index", "search", TERM, "--root", str(root), "--dry-run", "--json"]
    )
    assert dry_res.exit_code == 0, dry_res.output
    dry_payload = json.loads(dry_res.stdout)
    assert dry_payload["writes"] is False
    dry_ids = [row[0] for row in dry_payload["results"]]
    assert set(dry_ids) == {"mem-a", "mem-b"}
    assert all(not memory_id.startswith("evt-") for memory_id in dry_ids)
