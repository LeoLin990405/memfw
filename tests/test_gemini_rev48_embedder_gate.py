"""Canon TDD regression tests for rev 48:

1. HOLD-1 / C1: Coordinator fail-closed embedder_mismatch is gated on
   ``fail_closed_on_embedder_mismatch`` (True only when the provider's
   ``MEMFW_CATALOG_EMBEDDER_*`` switch is enabled). Un-gated / legacy /
   remote / stub providers reporting ``embedder_mismatch`` degrade only
   themselves without wiping healthy siblings or skipping the fallback wave.
2. I1: Coordinator ``_VERSION_RE`` accepts 71-char canonical
   ``qdrant-<64hex>`` projection versions (up to 128 chars) while still
   rejecting >128 chars or unsafe characters.
3. Privacy boundary (``runtime/search.py``): non-fatal ``embedder_mismatch``
   from a sibling provider does not trigger the fatal early-return in
   ``memory_search`` before ``_withhold_private_events_in`` (no private
   change-event leak under ``policy="compat_fts"``) and does not wipe
   healthy results/events in ``scope="all"`` or ``intent="progress"``.
   Fatal mismatch (``recall.fail_closed=True`` &
   ``recall.fallback_reason="embedder_mismatch"``) still closes and wipes.
"""

from __future__ import annotations

import hashlib
import math
import re
import sys
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.core.models import Tier
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.memory_hybrid import MemoryHybridRetriever
from memfw.ports import Availability, Candidate, ProviderUnavailable, RecallBudget
from memfw.ports.searchable import CHANGE_EVENT_KIND
from memfw.recall import Coordinator, FilterPolicy, ProviderConfig
from memfw.recall.builtin import FtsProvider, HybridProvider, default_resolvers
from memfw.recall.policy import MemoryMeta
from memfw.recall.resolve import Resolution
from memfw.recall.routing import RouteDecision
from memfw.runtime import build_runtime
from memfw.runtime import search as runtime_search

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SRC = ROOT / "packages" / "adapters" / "memfw-adapter-qdrant" / "src"
if str(ADAPTER_SRC) not in sys.path:
    sys.path.insert(0, str(ADAPTER_SRC))

from memfw_adapter_qdrant import QdrantProvider  # noqa: E402
from memfw_adapter_qdrant import factory as qdrant_factory  # noqa: E402
from memfw_adapter_qdrant.fake import FakeQdrant  # noqa: E402
from memfw_adapter_qdrant.http import QdrantError  # noqa: E402
from memfw_adapter_qdrant.sync import sync as qdrant_sync  # noqa: E402

HYBRID_SWITCH = "MEMFW_CATALOG_EMBEDDER_HYBRID"
QDRANT_SWITCH = "MEMFW_CATALOG_EMBEDDER_QDRANT"
_WORD = re.compile(r"\w+")


class _LocalQdrantClient:
    """In-process FakeQdrant client (no TCP sockets required)."""

    def __init__(self, fake: FakeQdrant) -> None:
        self.fake = fake

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        allow_missing: bool = False,
        envelope: bool = True,
        **_kwargs: Any,
    ) -> Any:
        status, payload = self.fake.route(method, path.split("?", 1)[0], body)
        if status == 404 and allow_missing:
            return None
        if status != 200:
            raise QdrantError(f"http_{status}", status=status)
        if not envelope:
            return payload
        if payload.get("status") != "ok":
            raise QdrantError("bad_response", status=status)
        return payload["result"]


class _WordsEmbedder:
    dimension = 16
    model = "words-16"
    version = "v1"
    query_instruction = ""
    document_instruction = ""
    fingerprint = "words-16-test"

    def embed(self, texts: Sequence[str], *, role: str = "document") -> list[list[float]]:
        del role
        out: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dimension
            for word in _WORD.findall(text.lower()):
                vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % self.dimension] += 1
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            out.append([v / norm if any(vector) else 1.0 / 4 for v in vector])
        return out


class _OtherWordsEmbedder(_WordsEmbedder):
    version = "v2"
    fingerprint = "words-16-other"


class _StubGoodProvider:
    def __init__(
        self,
        name: str,
        memory_id: str,
        *,
        projection_version: str = "",
        lexical: bool = True,
    ) -> None:
        self.name = name
        self._memory_id = memory_id
        self.projection_version = projection_version
        self.lexical = lexical

    def available(self) -> Availability:
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del query, limit, budget, tenant, as_of
        return [
            Candidate(
                provider=self.name,
                ref=self._memory_id,
                ref_kind="memory_id",
                score=1.0,
                rank=1,
            )
        ]


class _StubMismatchProvider:
    """Stub provider that reports embedder_mismatch via exception or Availability."""

    def __init__(
        self,
        name: str,
        *,
        via: str = "raise",
        fail_closed: bool | None = None,
    ) -> None:
        self.name = name
        self._via = via
        if fail_closed is not None:
            self.fail_closed_on_embedder_mismatch = fail_closed

    def available(self) -> Availability:
        if self._via == "available":
            return Availability.missing("embedder_mismatch")
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        del query, limit, budget, tenant, as_of
        raise ProviderUnavailable("embedder_mismatch")


class _StaticResolver:
    def __init__(self, ids: Sequence[str]) -> None:
        self._ids = set(ids)

    def resolve(self, refs: Sequence[str]) -> dict[str, Resolution]:
        return {
            ref: Resolution(
                memory_id=ref,
                meta=MemoryMeta(memory_id=ref, tenant="", source="manual"),
            )
            for ref in refs
            if ref in self._ids
        }


class _AllRouter:
    """Routes every active provider into wave 1."""

    def route(
        self, query: str, providers: Sequence[str], *, lexical: frozenset[str]
    ) -> RouteDecision:
        del query, lexical
        return RouteDecision(kind="all", providers=tuple(providers))


class _FirstOnlyRouter:
    """Routes only the first active provider so remaining providers form wave 2."""

    def route(
        self, query: str, providers: Sequence[str], *, lexical: frozenset[str]
    ) -> RouteDecision:
        del query, lexical
        return RouteDecision(kind="first_only", providers=tuple(providers[:1]))


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        HYBRID_SWITCH,
        QDRANT_SWITCH,
        "MEMFW_CATALOG_EMBEDDER_NOTES",
        "MEMFW_CATALOG_EMBEDDER_RELATED",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


@pytest.fixture
def fake_qdrant() -> Iterator[FakeQdrant]:
    server = FakeQdrant()
    try:
        yield server
    finally:
        server._server.server_close()


def _make_qdrant_provider(
    fake_qdrant: FakeQdrant, settings: dict[str, Any]
) -> QdrantProvider:
    provider: QdrantProvider = qdrant_factory(settings)
    provider.client = _LocalQdrantClient(fake_qdrant)
    return provider


def _make_vault(tmp_path: Path, name: str = "vault") -> Repository:
    repo = Repository(tmp_path / name)
    repo.init()
    vault_yaml = repo.root / "vault.yaml"
    vault_yaml.write_text(
        vault_yaml.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repo.add("Homelab quartz", "homelab quartz public memory body", memory_id="m-pub")
    repo.add(
        "Public event",
        "homelab quartz public event body",
        memory_id="ev-pub",
        tags=["fleet_path:feedback-change-event-pub"],
    )
    repo.add(
        "Private event",
        "homelab quartz secret event body",
        memory_id="ev-priv",
        tags=["fleet_path:feedback-change-event-priv", "privacy:local-private"],
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


# ---------------------------------------------------------------------------
# 1. HOLD-1 / C1: Coordinator fail-closed gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("via", "fail_closed_attr"),
    [
        ("raise", None),
        ("available", None),
        ("raise", False),
        ("available", False),
    ],
)
def test_non_gated_provider_embedder_mismatch_degrades_without_wiping_sibling(
    via: str, fail_closed_attr: bool | None
) -> None:
    bad = _StubMismatchProvider("bad", via=via, fail_closed=fail_closed_attr)
    good = _StubGoodProvider("good", "m-1")
    coordinator = Coordinator(
        providers=[bad, good],
        resolvers={"memory_id": _StaticResolver(["m-1"])},
        router=_AllRouter(),
    )

    result = coordinator.search("quartz", limit=5, policy=FilterPolicy.compat_fts(tenant=""))

    assert result.labels.fail_closed is False
    assert result.labels.fallback_reason == ""
    assert result.labels.degraded == {"bad": "unavailable:embedder_mismatch"}
    assert result.labels.providers == ("good",)
    assert [hit.memory_id for hit in result.hits] == ["m-1"]


def test_non_gated_routed_embedder_mismatch_still_runs_fallback_wave() -> None:
    bad = _StubMismatchProvider("bad", via="raise", fail_closed=False)
    backup = _StubGoodProvider("backup", "m-backup")
    coordinator = Coordinator(
        providers=[bad, backup],
        resolvers={"memory_id": _StaticResolver(["m-backup"])},
        router=_FirstOnlyRouter(),
    )

    result = coordinator.search("quartz", limit=5, policy=FilterPolicy.compat_fts(tenant=""))

    assert result.labels.fail_closed is False
    assert result.labels.fallback_reason == "routed_providers_failed"
    assert result.labels.degraded == {"bad": "unavailable:embedder_mismatch"}
    assert result.labels.providers == ("backup",)
    assert [hit.memory_id for hit in result.hits] == ["m-backup"]


def test_gated_provider_embedder_mismatch_fails_closed_and_skips_fallback_wave() -> None:
    bad = _StubMismatchProvider("bad", via="raise", fail_closed=True)
    backup = _StubGoodProvider("backup", "m-backup")
    coordinator = Coordinator(
        providers=[bad, backup],
        resolvers={"memory_id": _StaticResolver(["m-backup"])},
        router=_FirstOnlyRouter(),
    )

    result = coordinator.search("quartz", limit=5, policy=FilterPolicy.compat_fts(tenant=""))

    assert result.labels.fail_closed is True
    assert result.labels.fallback_reason == "embedder_mismatch"
    assert result.labels.providers == ()
    assert result.labels.degraded == {"bad": "unavailable:embedder_mismatch"}
    assert result.hits == ()
    assert [report.name for report in result.metrics.providers] == ["bad"]


def test_hybrid_provider_fail_closed_gate_tracks_env_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Synthetic alpha", "synthetic alpha body", memory_id="m-alpha", tier=Tier.COLD)
    MemoryIndex(repo.index_path).rebuild(repo)

    monkeypatch.setenv(HYBRID_SWITCH, "1")
    MemoryHybridRetriever(repo, embedder=_WordsEmbedder()).rebuild()

    hybrid = HybridProvider(repo.root, embedder=_OtherWordsEmbedder())
    fts = FtsProvider(repo.root)

    # Switch ON -> gate True -> fail-closed wipes healthy FTS sibling.
    assert hybrid.fail_closed_on_embedder_mismatch is True
    coord_on = Coordinator(
        providers=[fts, hybrid],
        resolvers=default_resolvers(repo.root),
    )
    res_on = coord_on.search(
        "synthetic alpha body",
        limit=5,
        policy=FilterPolicy.compat_fts(tenant=""),
    )
    assert res_on.labels.fail_closed is True
    assert res_on.labels.fallback_reason == "embedder_mismatch"
    assert res_on.labels.degraded == {"hybrid": "unavailable:embedder_mismatch"}
    assert res_on.hits == ()

    # Switch OFF -> gate False dynamically -> even if HybridProvider raises
    # embedder_mismatch, healthy FTS sibling survives.
    monkeypatch.delenv(HYBRID_SWITCH, raising=False)
    assert hybrid.fail_closed_on_embedder_mismatch is False

    def _raise_mismatch(*_args: Any, **_kwargs: Any) -> Sequence[Candidate]:
        raise ProviderUnavailable("embedder_mismatch")

    monkeypatch.setattr(hybrid, "search", _raise_mismatch)
    coord_off = Coordinator(
        providers=[fts, hybrid],
        resolvers=default_resolvers(repo.root),
    )
    res_off = coord_off.search(
        "synthetic alpha body",
        limit=5,
        policy=FilterPolicy.compat_fts(tenant=""),
    )
    assert res_off.labels.fail_closed is False
    assert res_off.labels.degraded == {"hybrid": "unavailable:embedder_mismatch"}
    assert res_off.labels.providers == ("fts",)
    assert [hit.memory_id for hit in res_off.hits] == ["m-alpha"]


def test_qdrant_provider_fail_closed_gate_frozen_at_init(
    tmp_path: Path, fake_qdrant: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    fts = FtsProvider(repo.root)

    # Case A: switch OFF at init (even with legacy verify_embedder_fingerprint=True)
    monkeypatch.delenv(QDRANT_SWITCH, raising=False)
    sync_off = _make_qdrant_provider(
        fake_qdrant,
        {
            "vault": str(repo.root),
            "embedder": _WordsEmbedder(),
        },
    )
    qdrant_sync(sync_off)
    qdrant_off = _make_qdrant_provider(
        fake_qdrant,
        {
            "vault": str(repo.root),
            "embedder": _OtherWordsEmbedder(),
            "verify_embedder_fingerprint": True,
        },
    )
    assert qdrant_off.fail_closed_on_embedder_mismatch is False
    # Mutating env after init must not retroactively flip the frozen gate.
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    assert qdrant_off.fail_closed_on_embedder_mismatch is False

    coord_off = Coordinator(
        providers=[fts, qdrant_off],
        resolvers=default_resolvers(repo.root),
    )
    res_off = coord_off.search("homelab quartz", limit=5, policy=FilterPolicy.compat_fts(tenant=""))
    assert res_off.labels.fail_closed is False
    assert res_off.labels.degraded == {"qdrant": "unavailable:embedder_mismatch"}
    assert "fts" in res_off.labels.providers
    assert any(hit.memory_id == "m-pub" for hit in res_off.hits)

    # Case B: switch ON at init -> frozen True -> fail-closed wipes FTS sibling.
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    sync_on = _make_qdrant_provider(
        fake_qdrant,
        {
            "vault": str(repo.root),
            "embedder": _WordsEmbedder(),
        },
    )
    qdrant_sync(sync_on)
    qdrant_on = _make_qdrant_provider(
        fake_qdrant,
        {
            "vault": str(repo.root),
            "collection": sync_on.settings.collection,
            "embedder": _OtherWordsEmbedder(),
        },
    )
    assert qdrant_on.fail_closed_on_embedder_mismatch is True
    # Deleting env after init must not retroactively weaken the frozen gate.
    monkeypatch.delenv(QDRANT_SWITCH, raising=False)
    assert qdrant_on.fail_closed_on_embedder_mismatch is True

    coord_on = Coordinator(
        providers=[fts, qdrant_on],
        resolvers=default_resolvers(repo.root),
    )
    res_on = coord_on.search("homelab quartz", limit=5, policy=FilterPolicy.compat_fts(tenant=""))
    assert res_on.labels.fail_closed is True
    assert res_on.labels.fallback_reason == "embedder_mismatch"
    assert res_on.labels.degraded == {"qdrant": "unavailable:embedder_mismatch"}
    assert res_on.hits == ()


# ---------------------------------------------------------------------------
# 2. I1: 71-char canonical qdrant-<64hex> projection_version
# ---------------------------------------------------------------------------


def test_qdrant_canonical_projection_version_survives_coordinator_sanitization(
    tmp_path: Path, fake_qdrant: FakeQdrant, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    monkeypatch.setenv(QDRANT_SWITCH, "1")
    embedder = _WordsEmbedder()
    qdrant = _make_qdrant_provider(
        fake_qdrant,
        {
            "vault": str(repo.root),
            "embedder": embedder,
        },
    )
    qdrant_sync(qdrant)
    assert qdrant.projection_version.startswith("qdrant-")
    assert len(qdrant.projection_version) == 71

    coordinator = Coordinator(
        providers=[qdrant],
        resolvers=default_resolvers(repo.root),
    )
    result = coordinator.search(
        "homelab quartz",
        limit=5,
        policy=FilterPolicy.compat_fts(tenant=""),
    )

    assert result.labels.providers == ("qdrant",)
    assert result.labels.projection_versions.get("qdrant") == qdrant.projection_version


def test_coordinator_projection_version_length_and_charset_bounds() -> None:
    p_ok = _StubGoodProvider("ok128", "m-1", projection_version="v" * 128)
    p_long = _StubGoodProvider("long129", "m-1", projection_version="v" * 129)
    p_bad = _StubGoodProvider("badchar", "m-1", projection_version="qdrant bad/char")
    coordinator = Coordinator(
        providers=[p_ok, p_long, p_bad],
        resolvers={"memory_id": _StaticResolver(["m-1"])},
        router=_AllRouter(),
    )

    result = coordinator.search("quartz", limit=5, policy=FilterPolicy.compat_fts(tenant=""))

    assert result.labels.projection_versions == {"ok128": "v" * 128}


# ---------------------------------------------------------------------------
# 3. Privacy boundary in runtime/search.py (L1333 & L1355)
# ---------------------------------------------------------------------------


def _attach_stub_to_two_stage(
    runtime: Any,
    monkeypatch: pytest.MonkeyPatch,
    stub_factory: Any,
) -> None:
    original = runtime._two_stage_providers

    def wrapped(root: Path, **kwargs: Any) -> tuple[list[Any], dict[str, Any]]:
        providers, configs = original(root, **kwargs)
        stub = stub_factory(kwargs.get("change_event_mode", "exclude"))
        if stub is not None:
            providers = [*providers, stub]
            configs = {**configs, stub.name: ProviderConfig()}
        return providers, configs

    monkeypatch.setattr(runtime, "_two_stage_providers", wrapped)


def test_memory_search_non_fatal_mismatch_does_not_bypass_private_event_withholding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct Red/Green proof for runtime/search.py L1333 privacy boundary.

    Even when _search_two_stage returns a non-fatal payload containing
    ``"embedder_mismatch"`` in ``errors`` plus both public and ``local-private``
    change-event rows, ``memory_search`` MUST NOT early-return before
    ``_withhold_private_events_in``.
    """

    repo = _make_vault(tmp_path)
    runtime = build_runtime(repo.root, record_access=False)

    def fake_two_stage(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "query": "homelab quartz",
            "mode": "two_stage",
            "degraded": True,
            "errors": ["embedder_mismatch"],
            "results": [
                {"id": "ev-pub", "title": "Public event", "kind": CHANGE_EVENT_KIND},
                {"id": "ev-priv", "title": "Private event", "kind": CHANGE_EVENT_KIND},
            ],
            "recall": {
                "route": "all",
                "providers": ["fts"],
                "degraded": {"stub_mismatch": "unavailable:embedder_mismatch"},
                "projection_versions": {},
                "fail_closed": False,
                "fallback_reason": "",
                "resolvers_degraded": {},
            },
            "recall_metrics": {"returned": 2},
        }

    monkeypatch.setattr(runtime_search, "_search_two_stage", fake_two_stage)

    payload = runtime.search("homelab quartz", mode="two_stage", search_scope="events")

    result_ids = [row["id"] for row in payload["results"]]
    assert result_ids == ["ev-pub"]
    assert "ev-priv" not in result_ids
    assert "embedder_mismatch" in payload["errors"]


def test_runtime_two_stage_non_fatal_mismatch_withholds_private_events_in_events_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    runtime = build_runtime(repo.root, record_access=False)
    _attach_stub_to_two_stage(
        runtime,
        monkeypatch,
        lambda _mode: _StubMismatchProvider("stub_mismatch", via="raise", fail_closed=False),
    )

    payload = runtime.search("homelab quartz", mode="two_stage", search_scope="events")

    result_ids = [row["id"] for row in payload["results"]]
    assert "ev-pub" in result_ids
    assert "ev-priv" not in result_ids
    assert "embedder_mismatch" in payload["errors"]
    assert payload["recall"]["fail_closed"] is False


def test_runtime_two_stage_non_fatal_mismatch_preserves_scope_all_and_withholds_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)
    runtime = build_runtime(repo.root, record_access=False)
    _attach_stub_to_two_stage(
        runtime,
        monkeypatch,
        lambda _mode: _StubMismatchProvider("stub_mismatch", via="raise", fail_closed=False),
    )

    payload = runtime.search("homelab quartz", mode="two_stage", search_scope="all")

    result_ids = [row["id"] for row in payload["results"]]
    event_ids = [row["id"] for row in payload["events"]]
    assert "m-pub" in result_ids
    assert "ev-pub" in event_ids
    assert "ev-priv" not in result_ids
    assert "ev-priv" not in event_ids
    assert "embedder_mismatch" in payload["errors"]
    assert payload["recall"]["fail_closed"] is False


def test_runtime_two_stage_events_round_non_fatal_vs_fatal_mismatch_in_progress_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_vault(tmp_path)

    # Non-fatal mismatch ONLY on the events round -> healthy memories & public
    # events survive; private event is still withheld.
    runtime_nonfatal = build_runtime(repo.root, record_access=False)
    _attach_stub_to_two_stage(
        runtime_nonfatal,
        monkeypatch,
        lambda mode: (
            _StubMismatchProvider("stub_mismatch", via="raise", fail_closed=False)
            if mode == "only"
            else None
        ),
    )
    payload_nonfatal = runtime_nonfatal.search(
        "homelab quartz", mode="two_stage", search_scope="memories", intent="progress"
    )
    assert [row["id"] for row in payload_nonfatal["results"]] == ["m-pub"]
    assert [row["id"] for row in payload_nonfatal["events"]] == ["ev-pub"]
    assert "ev-priv" not in [row["id"] for row in payload_nonfatal["events"]]
    assert "embedder_mismatch" in payload_nonfatal["errors"]

    # Fatal mismatch ONLY on the events round -> closes & wipes both results and events.
    runtime_fatal = build_runtime(repo.root, record_access=False)
    _attach_stub_to_two_stage(
        runtime_fatal,
        monkeypatch,
        lambda mode: (
            _StubMismatchProvider("stub_mismatch", via="raise", fail_closed=True)
            if mode == "only"
            else None
        ),
    )
    payload_fatal = runtime_fatal.search(
        "homelab quartz", mode="two_stage", search_scope="memories", intent="progress"
    )
    assert payload_fatal["results"] == []
    assert payload_fatal["events"] == []
    assert payload_fatal["degraded"] is True
    assert "embedder_mismatch" in payload_fatal["errors"]
