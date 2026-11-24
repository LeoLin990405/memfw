"""Black-box acceptance tests for M12 (Qdrant recall, contract ``qdrant-recall-v1``).

Subject under test
------------------
``memfw-adapter-qdrant`` (the semantic recall adapter) together with the
coordination layer it plugs into (``memfw.recall``) and the health signals it
feeds (``memfw.retrieval.health``).  The development branch is ``gemini/qdrant``
at ``bc7ed773``; the baseline is ``feat/recall-kernel`` at ``b068e6bf``.

Normative document
------------------
``/Users/leo/conductor-wt/inbox/contracts/qdrant-recall-v1.md`` (194 lines).
Every assertion below is anchored to a line of that contract; the line number
is in the test name (``test_contract_lNN_...``).  Measured values (a fingerprint
length, a cosine score) are only used to *build* fixtures and to spell out
reason codes -- they are never the assertion.

Contract sections and the tests that cover them
----------------------------------------------
====  ==================================  ==========================================
§     Contract lines                      Tests
====  ==================================  ==========================================
3.1   :40, :48, :50                       ``test_contract_l40_...``,
                                          ``test_contract_l48_...``,
                                          ``test_contract_l50_a_missing_code_...``,
                                          ``test_contract_l50_an_illegal_code_...``
3.2   :55, :56, :57                       ``test_contract_l55_...``,
                                          ``test_contract_l56_a_refused_...``,
                                          ``test_contract_l56_a_malformed_...``,
                                          ``test_contract_l56_a_redirect_is_refused``,
                                          ``test_contract_l57_...``
3.3   :62-:92                             ``test_contract_l62_...`` ... ``test_contract_l92_...``
                                          (one test per numbered step of the
                                          contract's ordered list)
3.4   :96-:115                            ``test_contract_l96_...`` ... ``test_contract_l115_...``
3.5   :120, :121                          ``test_contract_l120_...``, ``test_contract_l121_...``
3.6   :126, :129                          ``test_contract_l126_...``, ``test_contract_l129_...``
3.7   :136-:146                           ``test_contract_l136_...`` ... ``test_contract_l146_...``
4     :152-:159                           ``test_contract_l153_...`` ... ``test_contract_l159_...``
5     :171, :172, :174, :175               ``test_contract_l171_...`` ... ``test_contract_l175_...``
====  ==================================  ==========================================

The three traps this file is written around
-------------------------------------------
1. **Response shape.**  ``QdrantClient.call(..., envelope=True)`` requires the
   body to carry ``status == "ok"`` *and* a ``result`` key, and the points of a
   query live in ``result.points`` -- **not** in ``result``.  A body of the
   wrong shape does not raise: the adapter silently returns **zero**
   candidates, so a test written against the wrong shape passes for the wrong
   reason.  Every fixture here is therefore built by
   :func:`_qdrant_bodies`, which computes the answers with the adapter
   package's own stand-in (``FakeQdrant.route``, a pure function), and
   ``test_fixture_shape_...`` asserts the shape of the answer the adapter
   actually receives.
2. **``FakeQdrant`` is not used as an HTTP server.**  Its stand-in thread is
   only started by ``__enter__``; the file uses ``route()`` as a pure
   response factory and lets the HTTP part of the suite be the shared
   ``fake_http`` fixture (and, where the shared fixture cannot express the
   answer, :class:`_LoopbackServer`).
3. **``RecallBoundary.tier`` accepts only ``"fast"``.**  Every kernel call
   below passes ``sources=("qdrant",)`` so that the Qdrant provider is the
   only source that is asked.

What is *not* covered, and why
------------------------------
* **:55, second branch** (``URLError`` whose ``reason`` is a ``TimeoutError``)
  is not triggered separately.  A *connect* timeout needs a black-holed
  address, i.e. traffic that leaves the machine; the *read* timeout of the
  same contract line is covered and lands in the same ``QdrantError("timeout")``.
* **:67, the 30 s TTL expiry** is not waited out.  The contract's observable
  part -- a successful check is reused, and a changed embedder invalidates the
  cache -- is covered; the expiry itself would make the suite sleep for half a
  minute.
* **:130-132 (``Runtime.build_recall_kernel``)** is not covered: it is an
  opt-in factory on a runtime that would have to be built from a real vault
  configuration, and this suite is forbidden from reading a real vault.
* **:160 (``memfw.recall.escalate``)** is not covered: the escalation module
  is outside the acceptance scope of this file, and the kernel-level
  ``projection_version`` plumbing it relies on is covered directly (:157,
  :159).
* **:186-194 (``compare_sparse_hybrid``)** is not covered: it belongs to the
  paired-comparison experiment of the milestone, not to the recall contract
  this file measures, and it would need a ``bm25s`` arm.
* **:138-141 (the derived docs/JSON files)** are not covered: this suite
  measures behaviour of the shipped packages, not the repository's documents.

Contract vs. implementation deviations seen while writing this file
-------------------------------------------------------------------
* The contract says at :175 that a versioned provider fingerprint "includes
  ``self.embedder_version``" but does not give the formula.  The shipped code
  uses ``sha256(f"{base}|{version}")[:16]``.  The test therefore asserts the
  *contract's* observable consequences (the version changes the fingerprint,
  an embedder that already carries the version is left alone, the injected
  embedder is not modified) and not the unpublished formula.
* The contract at :91 lists the codes that a ``QdrantError`` may carry
  (``timeout`` / ``unreachable`` / ``unauthorized`` / ``redirect_refused`` /
  ``bad_response`` / ``response_too_large``).  The shipped code adds one more
  shape: every other non-2xx status becomes ``http_<status>``
  (``http_404`` / ``http_429`` / ``http_500``).  The tests assert both.
* The contract at :48 describes the ``Coordinator``; the shipped kernel
  (:129) passes the same reason code through into ``SourceScope.reason``.
  Both are covered.

Baseline behaviour this file expects to fail
--------------------------------------------
On ``feat/recall-kernel`` at ``b068e6bf`` the modules import fine -- the gap
is *behaviour*, not importability -- so every assertion here must fail with a
**failed** test (never a collection error) on that ref:

1. reason codes are not passed through: ``labels.degraded["qdrant"]`` is
   ``"unavailable"`` instead of ``"unavailable:<code>"``;
2. a timeout is classified ``unreachable`` instead of ``timeout``;
3. the fingerprint switches do not exist (``Settings.verify_embedder_fingerprint``,
   ``expected_embedder_fingerprint``, ``embedder_version``);
4. the new API is missing (``ProviderUnavailable(code=...)``,
   ``RecallOutcome.projection_versions``, ``SourceScope.projection_version``,
   the health code ``embedder_mismatch:<name>``).

Because a missing attribute would raise inside a test body (a failed test) but
an import at module level would raise during collection (a collection error),
**nothing that is under test is imported at module level here**: every import
happens inside a test function or inside a helper called from one.
"""

from __future__ import annotations

import hashlib
import http.server
import ipaddress
import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

#: The collection the adapter is pointed at in every test.
COLLECTION = "memfw"

#: Every call the adapter can make against a Qdrant service (contract :70-107).
QDRANT_CALLS: tuple[tuple[str, str], ...] = (
    ("GET", "/"),
    ("GET", f"/collections/{COLLECTION}/exists"),
    ("GET", f"/collections/{COLLECTION}"),
    ("POST", f"/collections/{COLLECTION}/points/scroll"),
    ("POST", f"/collections/{COLLECTION}/points/query"),
)

#: The reason codes of the contract (:62-115) and of the ports (:48-50).
#: A non-2xx status that is not one of the named ones has the shape
#: ``http_<status>`` (see :func:`_is_provider_reason`).
PROVIDER_REASON_CODES: frozenset[str] = frozenset(
    {
        "no_vault",
        "no_embedder",
        "bad_dimension",
        "embedder_mismatch",
        "unsupported_version",
        "no_collection",
        "bad_response",
        "timeout",
        "unreachable",
        "unauthorized",
        "redirect_refused",
        "response_too_large",
    }
)

#: The codes the embedder itself uses (contract :57, :102).
EMBEDDER_REASON_CODES: frozenset[str] = frozenset(
    {
        "embedding_rejected",
        "embedding_refused",
        "embedding_unreachable",
        "embedding_bad_response",
        "embedding_response_too_large",
        "embedding_timeout",
    }
)

#: The whole reason-code table of ``memfw.retrieval.health`` (contract :136-146).
EXPECTED_REASON_CODES: frozenset[str] = frozenset(
    {
        "access_not_recorded",
        "adapters_busy",
        "adapters_shadow",
        "adapters_timeout",
        "all_sources_failed",
        "embedder_mismatch:<name>",
        "empty_degraded",
        "expansion_empty",
        "fallback_forced:<name>",
        "fts_fallback",
        "grep_fallback",
        "keyword_only",
        "meta_index_stale",
        "no_match",
        "page_empty",
        "qmd_live_read_errors:<n>",
        "resolver_error:<name>",
        "route_fallback",
        "semantic_empty",
        "semantic_off",
        "semantic_partial",
        "semantic_unavailable",
        "source_busy:<name>",
        "source_error:<name>",
        "source_fallback:<name>",
        "source_skipped:<name>",
        "source_timeout:<name>",
        "source_unavailable:<name>",
        "summaries_unavailable",
        "vectors_partial",
        "withheld:<category>:<n>",
        "withheld_only",
    }
)


# ---------------------------------------------------------------------------
# loopback sockets
# ---------------------------------------------------------------------------
#
# The repository's own ``tests/conftest.py`` installs an autouse
# ``disable_network`` fixture that blocks *every* socket.  This acceptance
# suite has to talk to its loopback fakes (the adapter speaks HTTP to a
# Qdrant service), so the blanket block is replaced by a **narrower** one:
# loopback destinations are allowed, every other destination still raises.
# The repository's conftest is not modified -- the narrower block lives in
# this suite's own ``conftest.py`` and is requested with ``usefixtures``.

pytestmark = pytest.mark.usefixtures("loopback_network")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def embedder() -> _StubEmbedder:
    """The synthetic embedder every provider of this file is built with."""
    return _StubEmbedder()


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    """A throwaway vault directory.

    A directory is a vault only when it holds a ``vault.yaml`` (contract :62),
    so the file is written here; without it every availability check would
    stop at ``no_vault`` and the rest of the file would measure nothing.
    """
    vault = tmp_path / "vault"
    (vault / "memories").mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text("name: acceptance-vault\n", encoding="utf-8")
    return vault


class _StubEmbedder:
    """A synthetic embedder: no model, no network, a fixed dimension.

    ``fingerprint_of`` reads ``embedder.fingerprint`` when it is set, so the
    fingerprint of every stub in this file is
    ``sha256("acceptance-fingerprint")[:16]``.
    """

    def __init__(self, dimension: int = 4, fingerprint: str = "acceptance-fingerprint") -> None:
        self.dimension = dimension
        self._fingerprint = fingerprint
        self.calls: list[tuple[str, str]] = []

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def embed(self, texts: Any, *, role: str = "document") -> list[list[float]]:
        self.calls.append((role, ",".join(texts)))
        return [[0.1] * int(self.dimension) for _ in texts]


class _FailingEmbedder(_StubEmbedder):
    """An embedder whose every call raises the given error."""

    def __init__(self, error: BaseException, dimension: int = 4) -> None:
        super().__init__(dimension=dimension)
        self.error = error

    def embed(self, texts: Any, *, role: str = "document") -> list[list[float]]:
        raise self.error


class _SlowEmbedder(_StubEmbedder):
    """An embedder that takes its time (the budget of contract :107)."""

    def __init__(self, seconds: float, dimension: int = 4) -> None:
        super().__init__(dimension=dimension)
        self.seconds = seconds

    def embed(self, texts: Any, *, role: str = "document") -> list[list[float]]:
        time.sleep(self.seconds)
        return [[0.1] * int(self.dimension) for _ in texts]


class _RaisingProvider:
    """A recall provider whose search always raises the given error."""

    lexical = False

    def __init__(self, name: str, error: BaseException) -> None:
        self.name = name
        self.error = error
        self.projection_version = ""

    def available(self) -> Any:
        from memfw.ports.types import Availability

        return Availability.ok()

    def search(self, query: str, *, limit: int, budget: Any, tenant: str, as_of: Any) -> Any:
        raise self.error


class _StubResolver:
    """A resolver that turns every ref into a resolution with no metadata."""

    def resolve(self, refs: Any) -> Any:
        from memfw.recall.resolve import Resolution

        return {ref: Resolution(memory_id=ref, meta=None) for ref in refs}


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    """Answers with exactly what the owning server was told to answer."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:
        """Keep the test output clean."""

    def do_GET(self) -> None:  # noqa: N802 - the stdlib's spelling
        owner = self.server.owner  # type: ignore[attr-defined]
        owner.requests.append(self.path)
        if owner.delay_seconds:
            time.sleep(owner.delay_seconds)
        try:
            if owner.raw is not None:
                self.wfile.write(owner.raw)
                self.wfile.flush()
                self.close_connection = True
                return
            self.send_response(owner.status)
            for key, value in owner.headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(owner.body)))
            self.end_headers()
            self.wfile.write(owner.body)
        except OSError:
            pass  # the client gave up: that is what these tests are about

    do_POST = do_GET


class _LoopbackServer:
    """A loopback HTTP server that answers with exactly what the test says.

    The shared ``fake_http`` fixture covers the scripted-answer cases.  This
    one covers the three it cannot express: a status with a ``Location``
    header (the redirect the adapter must refuse), a body that is not HTTP at
    all, and an answer that arrives after the client has already given up.
    """

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        headers: tuple[tuple[str, str], ...] = (),
        delay_seconds: float = 0.0,
        raw: bytes | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.headers = headers
        self.delay_seconds = delay_seconds
        self.raw = raw
        self.requests: list[str] = []
        handler = type("_OwnedLoopbackHandler", (_LoopbackHandler,), {"owner": self})
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.owner = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> _LoopbackServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"


@pytest.fixture
def loopback_server() -> Iterator[_LoopbackServer]:
    """A loopback server the test answers by hand."""
    server = _LoopbackServer().start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _closed_port() -> int:
    """A loopback port that nothing listens on (a refused connection)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _make_provider(vault: Path, url: str, embedder: Any, **options: Any) -> Any:
    """A provider built from the public settings mapping.

    ``Settings.from_mapping`` is the documented entry point (contract :26-27
    list its keys), so the switches under test are passed as options.
    """
    from memfw_adapter_qdrant.provider import QdrantProvider, Settings

    settings = Settings.from_mapping(
        {"vault": vault, "url": url, "collection": COLLECTION, **options}
    )
    return QdrantProvider(settings, embedder=embedder)


def _budget(timeout_seconds: float = 1.5, max_candidates: int = 50) -> Any:
    from memfw.ports import RecallBudget

    return RecallBudget(timeout_seconds=timeout_seconds, max_candidates=max_candidates)


def _fingerprint(embedder: Any) -> str:
    """The fingerprint the provider computes for this embedder (contract :175)."""
    from memfw_adapter_qdrant.embed import fingerprint_of

    return fingerprint_of(embedder)


def _is_provider_reason(code: str) -> bool:
    """A fixed provider code, or the ``http_<status>`` shape of contract :91."""
    return code in PROVIDER_REASON_CODES or bool(re.fullmatch(r"http_\d{3}", code))


def _stored_point(
    memory_id: str,
    *,
    vault: str,
    embedder: str,
    tenant: str = "",
    dimension: int = 4,
) -> dict[str, Any]:
    """One point as a Qdrant service would hold it."""
    return {
        "id": memory_id,
        "vector": [0.1] * dimension,
        "payload": {
            "memory_id": memory_id,
            "tenant": tenant,
            "vault": vault,
            "embedder": embedder,
        },
    }


def _scroll_body(vault: str, embedder: str) -> dict[str, Any]:
    """The scroll body of contract :77-86, verbatim."""
    return {
        "limit": 1,
        "filter": {
            "must": [{"key": "vault", "match": {"value": vault}}],
            "must_not": [{"key": "embedder", "match": {"value": embedder}}],
        },
        "with_payload": False,
        "with_vector": False,
    }


def _query_body(vault: str, embedder: str, tenant: str = "", dimension: int = 4) -> dict[str, Any]:
    """The query body the adapter sends (contract :111-115 read backwards)."""
    return {
        "query": [0.1] * dimension,
        "limit": 5,
        "filter": {
            "must": [
                {"key": "vault", "match": {"value": vault}},
                {"key": "embedder", "match": {"value": embedder}},
                {"key": "tenant", "match": {"value": tenant}},
            ]
        },
        "with_payload": ["memory_id", "tenant", "vault", "embedder"],
        "with_vector": False,
    }


def _qdrant_bodies(
    *,
    vault: str,
    embedder: str,
    dimension: int = 4,
    points: tuple[dict[str, Any], ...] = (),
    version: str = "1.20.2",
) -> dict[str, Any]:
    """The answers of a healthy Qdrant v1.20, in the recorded envelopes.

    The bodies are computed with the adapter package's own stand-in
    (``FakeQdrant.route``), which is a **pure function**: it answers from the
    stand-in's state and never touches the network.  That is deliberate -- the
    envelope (``status``/``result``) and the place of the points
    (``result.points``) are then the ones the adapter package itself uses, and
    not a guess written in this file.

    The ``with`` block only exists so that the stand-in's loopback socket is
    closed again; the adapter under test never talks to it.
    """
    from memfw_adapter_qdrant.fake import FakeQdrant

    with FakeQdrant(version=version) as fake:
        fake.route(
            "PUT",
            f"/collections/{COLLECTION}",
            {"vectors": {"size": dimension, "distance": "Cosine"}},
        )
        if points:
            fake.route(
                "PUT",
                f"/collections/{COLLECTION}/points",
                {"points": [dict(point) for point in points]},
            )
        bodies = {
            "root": fake.route("GET", "/", None)[1],
            "exists": fake.route("GET", f"/collections/{COLLECTION}/exists", None)[1],
            "collection": fake.route("GET", f"/collections/{COLLECTION}", None)[1],
            "scroll": fake.route(
                "POST",
                f"/collections/{COLLECTION}/points/scroll",
                _scroll_body(vault, embedder),
            )[1],
            "query": fake.route(
                "POST",
                f"/collections/{COLLECTION}/points/query",
                _query_body(vault, embedder, dimension=dimension),
            )[1],
        }
    return bodies


def _script_qdrant(fake_http: Any, bodies: dict[str, Any]) -> None:
    """Answer every call of the adapter with the recorded envelopes."""
    fake_http.route("GET", "/", answer=bodies["root"])
    fake_http.route("GET", f"/collections/{COLLECTION}/exists", answer=bodies["exists"])
    fake_http.route("GET", f"/collections/{COLLECTION}", answer=bodies["collection"])
    fake_http.route(
        "POST", f"/collections/{COLLECTION}/points/scroll", answer=bodies["scroll"]
    )
    fake_http.route("POST", f"/collections/{COLLECTION}/points/query", answer=bodies["query"])


def _healthy_world(
    fake_http: Any, provider: Any, *, points: tuple[dict[str, Any], ...] = ()
) -> dict[str, Any]:
    """Script a healthy Qdrant v1.20 for this provider and return the answers."""
    bodies = _qdrant_bodies(
        vault=provider.vault_key,
        embedder=provider.embedder_fingerprint(),
        points=points,
    )
    _script_qdrant(fake_http, bodies)
    return bodies


def _record_every_call(fake_http: Any) -> None:
    """Record every call the adapter can make.

    ``conftest.FakeHTTP.record`` only records the ``(method, path)`` pairs it
    is given, so all five are recorded: "the adapter sent no request at all"
    is then a checkable statement.
    """
    for method, path in QDRANT_CALLS:
        fake_http.record(method, path)


def _unavailable_with_code(code: str) -> BaseException:
    """``ProviderUnavailable`` carrying ``code``, on a ref without the keyword.

    The baseline's ``ProviderUnavailable`` has no ``code`` keyword at all
    (contract :40 is new in this milestone), so the fallback keeps the test
    *failing on the assertion* at the baseline instead of dying on a
    ``TypeError``: the difference the contract describes is then visible in the
    diff ("unavailable" instead of "unavailable:<code>").
    """
    from memfw.ports import ProviderUnavailable

    try:
        return ProviderUnavailable(code, code=code)
    except TypeError:
        return ProviderUnavailable(code)


# ---------------------------------------------------------------------------
# 3.1  ProviderUnavailable and the Coordinator (:40, :48, :50)
# ---------------------------------------------------------------------------


def test_contract_l40_provider_unavailable_carries_an_optional_code() -> None:
    """Contract :40 -- ``ProviderUnavailable(*args, code=None)``, ``.code`` readable."""
    from memfw.ports import ProviderUnavailable

    error = ProviderUnavailable("embedder_mismatch", code="embedder_mismatch")
    assert error.code == "embedder_mismatch"
    assert str(error) == "embedder_mismatch"

    without_code = ProviderUnavailable("fell_back_to_fts")
    assert without_code.code is None


def test_contract_l48_the_coordinator_reports_unavailable_with_the_provider_code() -> None:
    """Contract :48 -- the code, not the message text, is what reaches the labels."""
    from memfw.recall.coordinator import Coordinator, FilterPolicy

    provider = _RaisingProvider("qdrant", _unavailable_with_code("embedder_mismatch"))
    coordinator = Coordinator([provider], resolvers={})

    result = coordinator.search("合成查询", limit=5, policy=FilterPolicy())

    assert result.labels.degraded["qdrant"] == "unavailable:embedder_mismatch", (
        "契约 :48 要求标签带上原因码；实测为 "
        f"{result.labels.degraded.get('qdrant')!r}"
    )


def test_contract_l50_a_missing_code_falls_back_to_unavailable() -> None:
    """Contract :50 -- a ``ProviderUnavailable`` without a code stays ``unavailable``."""
    from memfw.ports import ProviderUnavailable
    from memfw.recall.coordinator import Coordinator, FilterPolicy

    provider = _RaisingProvider("qdrant", ProviderUnavailable("fell_back_to_fts"))
    coordinator = Coordinator([provider], resolvers={})

    result = coordinator.search("合成查询", limit=5, policy=FilterPolicy())

    assert result.labels.degraded["qdrant"] == "unavailable"


def test_contract_l50_an_illegal_code_falls_back_to_unavailable() -> None:
    """Contract :50 -- a code outside ``^[A-Za-z0-9_-]{1,64}$`` is refused."""
    from memfw.recall.coordinator import Coordinator, FilterPolicy

    provider = _RaisingProvider("qdrant", _unavailable_with_code("not a legal code!"))
    coordinator = Coordinator([provider], resolvers={})

    result = coordinator.search("合成查询", limit=5, policy=FilterPolicy())

    assert result.labels.degraded["qdrant"] == "unavailable"


# ---------------------------------------------------------------------------
# 3.2  transport codes (:55, :56, :57)
# ---------------------------------------------------------------------------


def test_contract_l55_a_timeout_maps_to_the_timeout_code() -> None:
    """Contract :55 -- a ``TimeoutError`` becomes ``QdrantError("timeout")``."""
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    server = _LoopbackServer(
        delay_seconds=2.0,
        body=json.dumps({"title": "qdrant", "version": "1.20.2"}).encode("utf-8"),
    ).start()
    try:
        client = QdrantClient(server.base_url, timeout=0.2)
        with pytest.raises(QdrantError) as caught:
            client.call("GET", "/", envelope=False)
    finally:
        server.stop()

    assert caught.value.code == "timeout"
    assert caught.value.code != "unreachable"


def test_contract_l56_a_refused_connection_maps_to_unreachable() -> None:
    """Contract :56 -- every other transport error becomes ``unreachable``."""
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    client = QdrantClient(f"http://127.0.0.1:{_closed_port()}", timeout=1.0)
    with pytest.raises(QdrantError) as caught:
        client.call("GET", "/", envelope=False)

    assert caught.value.code == "unreachable"


def test_contract_l56_a_malformed_answer_maps_to_unreachable() -> None:
    """Contract :56 -- an ``HTTPException`` (a broken answer) is ``unreachable``."""
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    server = _LoopbackServer(raw=b"this is not an http answer\r\n\r\n").start()
    try:
        client = QdrantClient(server.base_url, timeout=2.0)
        with pytest.raises(QdrantError) as caught:
            client.call("GET", "/", envelope=False)
    finally:
        server.stop()

    assert caught.value.code == "unreachable"


def test_contract_l56_a_redirect_is_refused() -> None:
    """Contract :56 and :91 -- a 3xx answer is ``redirect_refused``, not followed."""
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    server = _LoopbackServer(
        status=302,
        headers=(("Location", "http://127.0.0.1:1/elsewhere"),),
        body=b"",
    ).start()
    try:
        client = QdrantClient(server.base_url, timeout=2.0)
        with pytest.raises(QdrantError) as caught:
            client.call("GET", "/", envelope=False)
    finally:
        server.stop()

    assert caught.value.code == "redirect_refused"


def test_contract_l57_the_embedder_keeps_the_embedding_unreachable_code() -> None:
    """Contract :57 -- the embedder's transport failures stay ``embedding_unreachable``."""
    from memfw_adapter_qdrant.embed import EmbedderError, EnvEmbedder

    embedder = EnvEmbedder(
        f"http://127.0.0.1:{_closed_port()}/v1/embeddings", model="m", dimension=8
    )
    with pytest.raises(EmbedderError) as caught:
        embedder.embed(["合成文本"])

    assert caught.value.code == "embedding_unreachable"
    assert caught.value.code != "timeout"


# ---------------------------------------------------------------------------
# 3.3  availability (:62-:92)
# ---------------------------------------------------------------------------


def test_contract_l62_a_directory_without_a_vault_yaml_is_not_a_vault(
    tmp_path: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :62 -- a directory without ``vault.yaml`` is ``no_vault``."""
    empty = tmp_path / "not-a-vault"
    empty.mkdir()
    provider = _make_provider(empty, fake_http.base_url, embedder)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "no_vault"
    assert fake_http.requests == []


def test_contract_l63_a_provider_without_an_embedder_is_unavailable(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :63 -- no embedder is ``no_embedder`` and no projection version."""
    provider = _make_provider(vault_dir, fake_http.base_url, None)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "no_embedder"
    assert provider.projection_version == ""
    assert fake_http.requests == []


def test_contract_l64_an_illegal_dimension_is_reported(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :64 -- a dimension that is not a number is ``bad_dimension``."""
    provider = _make_provider(vault_dir, fake_http.base_url, _StubEmbedder(dimension="four"))  # type: ignore[arg-type]
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "bad_dimension"
    assert provider.projection_version == ""
    assert fake_http.requests == []


def test_contract_l66_a_fingerprint_mismatch_sends_no_http_request(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :65-66 -- a fingerprint mismatch is decided **before** any request."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint="0000000000000000",
    )
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "embedder_mismatch"
    assert fake_http.requests == [], (
        "契约 :66 要求指纹不符时一个请求都不发；实测发了 "
        f"{[f'{method} {path}' for method, path, _ in fake_http.requests]}"
    )


def test_contract_l67_a_successful_check_is_cached_for_thirty_seconds(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :67-68 and :92 -- a successful check is reused for 30 seconds."""
    from memfw_adapter_qdrant.provider import AVAILABILITY_TTL

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    first = provider.available()
    assert first.available is True
    assert first.reason == ""
    calls = len(fake_http.requests)
    assert calls > 0

    second = provider.available()

    assert second.available is True
    assert second.reason == ""
    assert len(fake_http.requests) == calls, "第二次检查命中了 TTL 缓存，不该再发请求"
    assert AVAILABILITY_TTL == 30.0


def test_contract_l69_a_changed_embedder_invalidates_the_cache(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :69 -- the cache is keyed by the fingerprint *and* the dimension."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    assert provider.available().available is True
    calls = len(fake_http.requests)

    # same fingerprint, other dimension: only the dimension key changes
    provider.embedder = _StubEmbedder(dimension=8, fingerprint=embedder.fingerprint)

    assert provider.available().available is True
    assert len(fake_http.requests) > calls, "换了嵌入器之后缓存必须失效并重新校验"


def test_contract_l70_the_server_check_uses_at_most_one_second(
    vault_dir: Path, embedder: Any
) -> None:
    """Contract :70 -- the server check runs with ``min(timeout, 1.0)`` seconds.

    The answer arrives after 1.5 s.  With the cap of one second the client
    gives up first (``timeout``); without it (2 s) the answer would be taken.
    """
    server = _LoopbackServer(
        delay_seconds=1.5,
        body=json.dumps({"title": "qdrant", "version": "1.20.2"}).encode("utf-8"),
    ).start()
    try:
        provider = _make_provider(vault_dir, server.base_url, embedder, timeout_seconds=2.0)
        started = time.monotonic()
        availability = provider.available()
        elapsed = time.monotonic() - started
    finally:
        server.stop()

    assert availability.available is False
    assert availability.reason == "timeout"
    assert elapsed < 1.5, f"检查用了 {elapsed:.2f}s，说明没有用 1 秒上限"


def test_contract_l71_an_unsupported_server_version_is_reported(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :71 -- a server outside the 1.20 line is ``unsupported_version``."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fake_http.route(
        "GET", "/", answer={"title": "qdrant", "version": "1.19.0", "commit": "0" * 40}
    )
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "unsupported_version"


def test_contract_l72_a_missing_collection_is_reported(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :72 -- without the check, the collection is asked for with ``/exists``."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fake_http.route("GET", "/", answer={"title": "qdrant", "version": "1.20.2"})
    fake_http.route(
        "GET",
        f"/collections/{COLLECTION}/exists",
        answer={"status": "ok", "result": {"exists": False}},
    )
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "no_collection"
    assert ("GET", f"/collections/{COLLECTION}/exists") in [
        (method, path) for method, path, _ in fake_http.requests
    ]


def test_contract_l74_a_missing_collection_info_is_reported(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :74 -- with the check, a 404 on the collection is ``no_collection``."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    fake_http.route("GET", "/", answer={"title": "qdrant", "version": "1.20.2"})
    fake_http.route("GET", f"/collections/{COLLECTION}", status=404, answer={"status": "error"})
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "no_collection"


def test_contract_l75_a_collection_of_another_dimension_is_a_mismatch(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :75 -- the collection's vector size must equal the embedder's."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    bodies = _qdrant_bodies(
        vault=provider.vault_key, embedder=provider.embedder_fingerprint(), dimension=8
    )
    _script_qdrant(fake_http, bodies)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "embedder_mismatch"


def test_contract_l77_the_scroll_request_has_the_contract_shape(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :76-87 -- the ``must_not`` scroll is asked with this exact body."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    assert provider.available().available is True

    scrolls = [body for method, path, body in fake_http.requests if path.endswith("/scroll")]
    assert len(scrolls) == 1, "契约 :76 要求恰好一次 must_not scroll"
    assert scrolls[0] == {
        "limit": 1,
        "filter": {
            "must": [{"key": "vault", "match": {"value": provider.vault_key}}],
            "must_not": [
                {"key": "embedder", "match": {"value": provider.embedder_fingerprint()}}
            ],
        },
        "with_payload": False,
        "with_vector": False,
    }


def test_contract_l88_an_illegal_scroll_answer_is_a_bad_response(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :88 -- a scroll answer without a list of points is ``bad_response``."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    _healthy_world(fake_http, provider)
    fake_http.route(
        "POST",
        f"/collections/{COLLECTION}/points/scroll",
        answer={"status": "ok", "result": {"points": "not a list"}},
    )
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "bad_response"


def test_contract_l89_a_stale_point_in_this_vault_is_a_mismatch(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :89 -- a point of this vault with another embedder is a mismatch."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    stale = _stored_point(
        "m-stale",
        vault=provider.vault_key,
        embedder="a-stale-fingerprint",
    )
    bodies = _qdrant_bodies(
        vault=provider.vault_key, embedder=provider.embedder_fingerprint(), points=(stale,)
    )
    _script_qdrant(fake_http, bodies)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == "embedder_mismatch"


def test_contract_l90_an_empty_collection_passes_the_check(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :90 -- an empty collection (or none of this vault) is allowed."""
    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is True
    assert availability.reason == ""


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "unauthorized"),
        (403, "unauthorized"),
        (404, "http_404"),
        (429, "http_429"),
        (500, "http_500"),
    ],
)
def test_contract_l91_the_transport_code_becomes_the_availability_reason(
    status: int, expected: str, vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :91 -- a failing call reports the code of its ``QdrantError``."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fake_http.route("GET", "/", status=status, answer={"status": "error"})
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is False
    assert availability.reason == expected
    assert _is_provider_reason(availability.reason)


def test_contract_l92_a_successful_check_is_recorded_for_the_next_call(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :92 -- after the checks, the cache is written and the provider is ok."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    availability = provider.available()

    assert availability.available is True
    assert availability.reason == ""
    assert provider.projection_version == f"qdrant-{provider.embedder_fingerprint()}"


# ---------------------------------------------------------------------------
# 3.4  search (:96-:115)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("query", [123, None, "x" * 513])
def test_contract_l96_the_query_is_a_string_of_at_most_512_characters(
    query: Any, vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :96 -- the query is checked before anything else happens."""
    from memfw_adapter_qdrant.provider import MAX_QUERY_CHARS

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)

    with pytest.raises(ValueError):
        provider.search(query, limit=5, budget=_budget(), tenant="", as_of=None)

    assert MAX_QUERY_CHARS == 512


def test_contract_l96_an_empty_query_returns_no_candidate(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :96 and :154 -- an empty query returns nothing and keeps the version."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    candidates = provider.search("   ", limit=5, budget=_budget(), tenant="", as_of=None)

    assert list(candidates) == []
    assert provider.projection_version == f"qdrant-{provider.embedder_fingerprint()}"


def test_contract_l97_a_search_without_an_embedder_is_unavailable(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :97 -- no embedder at search time is ``ProviderUnavailable``."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(vault_dir, fake_http.base_url, None)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "no_embedder"


def test_contract_l100_a_mismatching_fingerprint_stops_the_search(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :99-100 -- a fingerprint mismatch stops the search before the request."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint="0000000000000000",
    )
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "embedder_mismatch"
    assert fake_http.requests == [], "契约 :99 要求指纹不符时一个请求都不发"


@pytest.mark.parametrize(
    "code",
    [
        "embedding_rejected",
        "embedding_refused",
        "embedding_unreachable",
        "embedding_bad_response",
        "embedding_response_too_large",
    ],
)
def test_contract_l102_an_embedder_error_keeps_its_code(
    code: str, vault_dir: Path, fake_http: Any
) -> None:
    """Contract :102 -- the embedder's own code is carried into the failure."""
    from memfw_adapter_qdrant.embed import EmbedderError

    from memfw.ports import ProviderUnavailable

    embedder = _FailingEmbedder(EmbedderError(code))
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == code
    assert caught.value.code in EMBEDDER_REASON_CODES


def test_contract_l103_an_embedder_timeout_is_embedding_timeout(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :103 -- an embedder timeout is ``embedding_timeout``, not ``timeout``."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(vault_dir, fake_http.base_url, _FailingEmbedder(TimeoutError()))

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "embedding_timeout"
    assert caught.value.code != "timeout"


def test_contract_l104_an_embedder_runtime_error_is_embedding_unreachable(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :104 -- a broken embedder endpoint is ``embedding_unreachable``."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(vault_dir, fake_http.base_url, _FailingEmbedder(RuntimeError("boom")))

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "embedding_unreachable"


def test_contract_l105_a_vector_of_the_wrong_length_is_a_bad_response(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :105 -- a vector that does not match the dimension is refused."""
    from memfw.ports import ProviderUnavailable

    class _ShortEmbedder(_StubEmbedder):
        def embed(self, texts: Any, *, role: str = "document") -> list[list[float]]:
            return [[0.1, 0.2] for _ in texts]

    provider = _make_provider(vault_dir, fake_http.base_url, _ShortEmbedder())

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "embedding_bad_response"


def test_contract_l107_an_exhausted_budget_stops_before_the_http_call(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :106-107 -- the embedding time is deducted from the budget."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        _SlowEmbedder(0.2),
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint="",
    )
    _healthy_world(fake_http, provider)
    _record_every_call(fake_http)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search(
            "合成查询", limit=5, budget=_budget(timeout_seconds=0.05), tenant="", as_of=None
        )

    assert caught.value.code == "timeout"
    assert fake_http.requests == [], "契约 :107 要求预算耗尽时先于 HTTP 调用抛出"


def test_contract_l109_the_transport_code_is_carried_by_the_search(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :109-110 -- a failing query keeps the code of its ``QdrantError``."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    _healthy_world(fake_http, provider)
    fake_http.route(
        "POST",
        f"/collections/{COLLECTION}/points/query",
        status=500,
        answer={"status": "error"},
    )
    _record_every_call(fake_http)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "http_500"
    assert _is_provider_reason(caught.value.code)


def test_contract_l113_a_point_of_another_embedder_stops_the_search(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :111-113 -- a foreign embedder in this vault is an error, not a filter."""
    from memfw.ports import ProviderUnavailable

    provider = _make_provider(
        vault_dir,
        fake_http.base_url,
        embedder,
        verify_embedder_fingerprint=True,
        expected_embedder_fingerprint=_fingerprint(embedder),
    )
    bodies = _qdrant_bodies(
        vault=provider.vault_key, embedder=provider.embedder_fingerprint()
    )
    bodies["query"]["result"]["points"] = [
        {
            "id": "m-stale",
            "version": 1,
            "score": 0.5,
            "payload": {
                "memory_id": "m-stale",
                "tenant": "",
                "vault": provider.vault_key,
                "embedder": "a-stale-fingerprint",
            },
        }
    ]
    _script_qdrant(fake_http, bodies)
    _record_every_call(fake_http)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert caught.value.code == "embedder_mismatch"


def test_contract_l114_without_the_check_a_foreign_point_is_only_ignored(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :114 -- without the check the old behaviour (ignore) is kept."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    bodies = _qdrant_bodies(
        vault=provider.vault_key, embedder=provider.embedder_fingerprint()
    )
    bodies["query"]["result"]["points"] = [
        {
            "id": "m-stale",
            "version": 1,
            "score": 0.5,
            "payload": {
                "memory_id": "m-stale",
                "tenant": "",
                "vault": provider.vault_key,
                "embedder": "a-stale-fingerprint",
            },
        }
    ]
    _script_qdrant(fake_http, bodies)
    _record_every_call(fake_http)

    candidates = provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert list(candidates) == []


def test_contract_l115_foreign_tenants_and_vaults_are_filtered(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :115 -- points of another tenant or vault never become candidates."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fingerprint = provider.embedder_fingerprint()
    bodies = _qdrant_bodies(
        vault=provider.vault_key, embedder=fingerprint, points=(
            _stored_point("m-mine", vault=provider.vault_key, embedder=fingerprint),
        )
    )
    bodies["query"]["result"]["points"] = [
        {
            "id": "m-mine",
            "version": 1,
            "score": 0.9,
            "payload": {
                "memory_id": "m-mine",
                "tenant": "",
                "vault": provider.vault_key,
                "embedder": fingerprint,
            },
        },
        {
            "id": "m-other-tenant",
            "version": 1,
            "score": 0.8,
            "payload": {
                "memory_id": "m-other-tenant",
                "tenant": "someone-else",
                "vault": provider.vault_key,
                "embedder": fingerprint,
            },
        },
        {
            "id": "m-other-vault",
            "version": 1,
            "score": 0.7,
            "payload": {
                "memory_id": "m-other-vault",
                "tenant": "",
                "vault": "another-vault-key",
                "embedder": fingerprint,
            },
        },
    ]
    _script_qdrant(fake_http, bodies)
    _record_every_call(fake_http)

    candidates = provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert [candidate.ref for candidate in candidates] == ["m-mine"]


def test_search_returns_the_ranked_candidates_of_the_answer(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """The happy path -- and the guard against a silently empty answer.

    Contract :96-:115 says what the adapter does with the points of the
    answer.  A body of the wrong shape would make the adapter return **no**
    candidate at all, and the test would pass for the wrong reason; so the
    answer is checked here first (``result.points``) and then the candidates
    are checked.
    """
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fingerprint = provider.embedder_fingerprint()
    bodies = _healthy_world(
        fake_http,
        provider,
        points=(
            _stored_point("m-alpha", vault=provider.vault_key, embedder=fingerprint),
            _stored_point("m-beta", vault=provider.vault_key, embedder=fingerprint),
        ),
    )
    _record_every_call(fake_http)

    # the fixture must carry the points under ``result`` (contract :111-115)
    answer = bodies["query"]
    assert answer["status"] == "ok"
    assert "result" in answer
    assert isinstance(answer["result"]["points"], list)
    assert len(answer["result"]["points"]) == 2

    candidates = provider.search("合成查询", limit=5, budget=_budget(), tenant="", as_of=None)

    assert sorted(candidate.ref for candidate in candidates) == ["m-alpha", "m-beta"]
    assert [candidate.rank for candidate in candidates] == [1, 2]
    assert all(candidate.ref_kind == "memory_id" for candidate in candidates)
    assert all(candidate.provider == "qdrant" for candidate in candidates)
    assert all(candidate.extra["why"] == "semantic" for candidate in candidates)
    scores = [candidate.score for candidate in candidates]
    assert scores == sorted(scores, reverse=True)


# ---------------------------------------------------------------------------
# 3.5  the test double (:120, :121)
# ---------------------------------------------------------------------------


def test_contract_l120_the_fake_can_delay_its_answer() -> None:
    """Contract :120 -- the stand-in takes a delay and answers ``GET /``."""
    from memfw_adapter_qdrant.fake import FakeQdrant

    with FakeQdrant(delay_seconds=0.25) as fake:
        assert fake.delay_seconds == 0.25
        status, body = fake.route("GET", "/", None)

    assert status == 200
    assert body["version"] == "1.20.2"


def test_contract_l121_the_fake_matches_must_not() -> None:
    """Contract :121 -- ``must_not`` keeps the points whose value differs."""
    from memfw_adapter_qdrant.fake import FakeQdrant

    with FakeQdrant() as fake:
        fake.route(
            "PUT",
            f"/collections/{COLLECTION}",
            {"vectors": {"size": 2, "distance": "Cosine"}},
        )
        fake.route(
            "PUT",
            f"/collections/{COLLECTION}/points",
            {
                "points": [
                    {
                        "id": "1",
                        "vector": [0.1, 0.2],
                        "payload": {"vault": "vk", "embedder": "fp"},
                    },
                    {
                        "id": "2",
                        "vector": [0.3, 0.4],
                        "payload": {"vault": "vk", "embedder": "stale"},
                    },
                ]
            },
        )
        status, body = fake.route(
            "POST",
            f"/collections/{COLLECTION}/points/scroll",
            _scroll_body("vk", "fp"),
        )

    assert status == 200
    points = body["result"]["points"]
    assert [point["id"] for point in points] == ["2"], (
        "must_not 之后应该只剩 embedder 不同的那个点"
    )


# ---------------------------------------------------------------------------
# 3.6  the kernel (:126, :129)
# ---------------------------------------------------------------------------


def test_contract_l126_the_kernel_refuses_a_config_for_an_unknown_provider(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :126 -- a provider config for a provider that is not there is refused."""
    from memfw.recall.kernel import RecallKernel

    from memfw.recall.coordinator import ProviderConfig

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)

    with pytest.raises(ValueError, match="unknown provider"):
        RecallKernel(
            [provider],
            resolvers={},
            provider_configs={"another-provider": ProviderConfig()},
        )


def test_contract_l129_the_kernel_passes_the_reason_code_into_the_scope(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :129 -- the kernel keeps the fixed reason code in the scope row."""
    from memfw.recall.kernel import RecallBoundary, RecallKernel

    provider = _RaisingProvider("qdrant", _unavailable_with_code("embedder_mismatch"))
    kernel = RecallKernel([provider], resolvers={})

    outcome = kernel.search(
        "合成查询", RecallBoundary(tier="fast", sources=("qdrant",), timeout_seconds=1.5)
    )

    row = next(row for row in outcome.scope if row.source == "qdrant")
    assert row.status == "unavailable"
    assert row.reason == "embedder_mismatch"


# ---------------------------------------------------------------------------
# 3.7  the health signals (:136-:146)
# ---------------------------------------------------------------------------


def test_contract_l136_the_reason_code_table_carries_the_contract_entries() -> None:
    """Contract :136-141 -- the table has exactly the contract's codes."""
    from memfw.retrieval.health import REASON_CODES

    assert set(REASON_CODES) == EXPECTED_REASON_CODES
    assert len(REASON_CODES) == 32
    assert all(
        reason.affects_mode in {"yes", "no", "fallback", "empty"}
        for reason in REASON_CODES.values()
    )


def test_contract_l143_the_degraded_label_emits_the_embedder_mismatch() -> None:
    """Contract :143 -- ``unavailable:embedder_mismatch`` also emits its own code."""
    from memfw.retrieval.health import from_recall

    labels = {
        "degraded": {"qdrant": "unavailable:embedder_mismatch"},
        "providers": [],
        "resolvers_degraded": {},
        "fail_closed": False,
        "fallback_reason": "",
    }

    health = from_recall(labels, result_count=0)

    assert "source_unavailable:qdrant" in health["reasons"]
    assert "embedder_mismatch:qdrant" in health["reasons"]
    assert health["mode"] == "empty"
    assert "empty_degraded" in health["reasons"]


def test_contract_l144_the_scope_row_emits_the_embedder_mismatch() -> None:
    """Contract :144 -- the same codes come out of an outcome's scope."""
    from memfw.recall.kernel import RecallOutcome, SourceScope
    from memfw.retrieval.health import health_for_outcome

    outcome = RecallOutcome(
        found=False,
        hits=(),
        partial=True,
        scope=(SourceScope("qdrant", "unavailable", "embedder_mismatch", 0, 0),),
    )

    health = health_for_outcome(outcome)

    assert "source_unavailable:qdrant" in health["reasons"]
    assert "embedder_mismatch:qdrant" in health["reasons"]


def test_contract_l145_an_empty_answer_of_a_failed_source_is_all_sources_failed() -> None:
    """Contract :145 -- with ``fail_closed`` the empty answer is ``all_sources_failed``."""
    from memfw.retrieval.health import from_recall

    labels = {
        "degraded": {"qdrant": "unavailable:embedder_mismatch"},
        "providers": [],
        "resolvers_degraded": {},
        "fail_closed": True,
        "fallback_reason": "",
    }

    health = from_recall(labels, result_count=0)

    assert health["mode"] == "empty"
    assert "all_sources_failed" in health["reasons"]


def test_contract_l146_the_embedder_mismatch_code_is_known() -> None:
    """Contract :146 -- the new code is a real code and it moves the mode."""
    from memfw.retrieval.health import affects_mode, check_reason

    assert check_reason("embedder_mismatch:qdrant") == "embedder_mismatch:qdrant"
    assert affects_mode("embedder_mismatch:qdrant") == "yes"


# ---------------------------------------------------------------------------
# 4  the projection version (:152-:159)
# ---------------------------------------------------------------------------


def test_contract_l153_the_projection_version_is_known_at_construction(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :152-153 -- the version is set when the provider is built."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)

    assert provider.projection_version == f"qdrant-{provider.embedder_fingerprint()}"
    assert provider.projection_version.startswith("qdrant-")


def test_contract_l154_an_empty_query_keeps_the_projection_version(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :154 -- an early return keeps the projection version."""
    provider = _make_provider(vault_dir, fake_http.base_url, embedder)

    provider.search("   ", limit=5, budget=_budget(), tenant="", as_of=None)

    assert provider.projection_version == f"qdrant-{provider.embedder_fingerprint()}"


def test_contract_l156_source_scope_keeps_its_positional_arguments() -> None:
    """Contract :155-156 -- the 5- and 6-argument calls still work."""
    from memfw.recall.kernel import SourceScope

    five = SourceScope("qdrant", "ok", "", 0, 0)
    six = SourceScope("qdrant", "ok", "", 0, 0, 3)

    assert five.hit_count == 0
    assert six.hit_count == 3
    assert five.projection_version == ""
    assert six.projection_version == ""


def test_contract_l157_the_kernel_writes_the_projection_version_into_the_scope(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :157 -- the ok row of the scope carries the projection version."""
    from memfw.recall.kernel import RecallBoundary, RecallKernel

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fingerprint = provider.embedder_fingerprint()
    _script_qdrant(
        fake_http,
        _qdrant_bodies(
            vault=provider.vault_key,
            embedder=fingerprint,
            points=(
                _stored_point("m-alpha", vault=provider.vault_key, embedder=fingerprint),
            ),
        ),
    )

    kernel = RecallKernel([provider], resolvers={"memory_id": _StubResolver()})

    outcome = kernel.search(
        "合成查询", RecallBoundary(tier="fast", sources=("qdrant",), timeout_seconds=1.5)
    )

    row = next(row for row in outcome.scope if row.source == "qdrant")
    assert row.status == "ok"
    assert row.projection_version == f"qdrant-{fingerprint}"


def test_contract_l159_the_outcome_exposes_the_projection_versions(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :158-159 -- the outcome maps the ok rows to their versions."""
    from memfw.recall.kernel import RecallBoundary, RecallKernel

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fingerprint = provider.embedder_fingerprint()
    _script_qdrant(
        fake_http,
        _qdrant_bodies(
            vault=provider.vault_key,
            embedder=fingerprint,
            points=(
                _stored_point("m-alpha", vault=provider.vault_key, embedder=fingerprint),
            ),
        ),
    )

    kernel = RecallKernel([provider], resolvers={"memory_id": _StubResolver()})

    outcome = kernel.search(
        "合成查询", RecallBoundary(tier="fast", sources=("qdrant",), timeout_seconds=1.5)
    )

    assert outcome.projection_versions == {"qdrant": f"qdrant-{fingerprint}"}


# ---------------------------------------------------------------------------
# 5  the embedder fingerprint (:171, :172, :174, :175)
# ---------------------------------------------------------------------------


def test_contract_l171_the_unified_fingerprint_is_the_five_field_sha256() -> None:
    """Contract :171 -- ``sha256(model|version|dimension|query|document)``, 64 hex."""
    from memfw_adapter_qdrant.embed import unified_embedder_fingerprint

    expected = hashlib.sha256(b"bge-m3|1|1024||").hexdigest()

    assert unified_embedder_fingerprint("bge-m3", "1", 1024) == expected
    assert len(expected) == 64
    assert expected == expected.lower()
    assert all(character in "0123456789abcdef" for character in expected)


def test_contract_l172_the_fingerprint_check_only_accepts_equal_non_empty() -> None:
    """Contract :172 -- only two equal, non-empty fingerprints agree."""
    from memfw_adapter_qdrant.embed import check_embedder_fingerprint

    assert check_embedder_fingerprint("abc", "abc") is None
    assert check_embedder_fingerprint("abc", "xyz") == "embedder_mismatch"
    assert check_embedder_fingerprint("", "") == "embedder_mismatch"
    assert check_embedder_fingerprint("abc", "") == "embedder_mismatch"
    assert check_embedder_fingerprint("", "abc") == "embedder_mismatch"


def test_contract_l174_the_default_embedder_fingerprint_is_the_four_field_prefix() -> None:
    """Contract :174 -- without a version the fingerprint stays the 4-field one."""
    from memfw_adapter_qdrant.embed import EnvEmbedder

    embedder = EnvEmbedder(
        f"http://127.0.0.1:{_closed_port()}/v1/embeddings", model="bge-m3", dimension=1024
    )

    expected = hashlib.sha256(b"bge-m3|1024||").hexdigest()[:16]
    assert embedder.fingerprint == expected
    assert len(embedder.fingerprint) == 16


def test_contract_l175_a_versioned_embedder_uses_the_version_formula() -> None:
    """Contract :175 -- a non-empty version changes the embedder's fingerprint."""
    from memfw_adapter_qdrant.embed import EnvEmbedder

    without = EnvEmbedder(
        f"http://127.0.0.1:{_closed_port()}/v1/embeddings", model="bge-m3", dimension=1024
    )
    with_version = EnvEmbedder(
        f"http://127.0.0.1:{_closed_port()}/v1/embeddings",
        model="bge-m3",
        dimension=1024,
        model_version="2026-11",
    )

    expected = hashlib.sha256(b"bge-m3|2026-11|1024||").hexdigest()[:16]
    assert with_version.fingerprint == expected
    assert with_version.fingerprint != without.fingerprint


def test_contract_l175_the_provider_mixes_its_own_version_into_the_fingerprint(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """Contract :175 -- the provider adds its version, without touching the embedder."""
    from memfw_adapter_qdrant.embed import fingerprint_of

    plain = _make_provider(vault_dir, fake_http.base_url, embedder)
    versioned = _make_provider(vault_dir, fake_http.base_url, embedder, embedder_version="v1")

    assert versioned.embedder_fingerprint() != plain.embedder_fingerprint()
    assert plain.embedder_fingerprint() == fingerprint_of(embedder)
    assert not hasattr(embedder, "model_version"), "注入的嵌入器不能被改写"


def test_contract_l175_an_embedder_that_already_has_the_version_is_left_alone(
    vault_dir: Path, fake_http: Any
) -> None:
    """Contract :175 -- an embedder that carries the version is not mixed again."""
    from memfw_adapter_qdrant.embed import fingerprint_of

    embedder = _StubEmbedder()
    embedder.model_version = "v1"  # type: ignore[attr-defined]

    provider = _make_provider(vault_dir, fake_http.base_url, embedder, embedder_version="v1")

    assert provider.embedder_fingerprint() == fingerprint_of(embedder)


# ---------------------------------------------------------------------------
# the guard against a silently empty answer
# ---------------------------------------------------------------------------


def test_fixture_shape_the_answer_carries_the_points_under_result(
    vault_dir: Path, fake_http: Any, embedder: Any
) -> None:
    """The shape the adapter is fed must be the recorded Qdrant envelope.

    ``QdrantClient.call(..., envelope=True)`` needs ``status == "ok"`` and a
    ``result`` key, and the points of a query live in ``result.points``.  An
    answer of the wrong shape does not raise -- the adapter would return zero
    candidates and every test above would pass for the wrong reason.  This
    test is therefore about the *fixtures*, not about the adapter.
    """
    from memfw_adapter_qdrant.http import QdrantClient, QdrantError

    provider = _make_provider(vault_dir, fake_http.base_url, embedder)
    fingerprint = provider.embedder_fingerprint()
    bodies = _qdrant_bodies(
        vault=provider.vault_key,
        embedder=fingerprint,
        points=(
            _stored_point("m-alpha", vault=provider.vault_key, embedder=fingerprint),
        ),
    )

    answer = bodies["query"]
    assert answer["status"] == "ok"
    assert "result" in answer
    assert isinstance(answer["result"]["points"], list)
    assert answer["result"]["points"][0]["payload"]["memory_id"] == "m-alpha"

    # and the client accepts it: the envelope is right
    client = QdrantClient(fake_http.base_url, timeout=2.0)
    _script_qdrant(fake_http, bodies)
    result = client.call("POST", f"/collections/{COLLECTION}/points/query", {"query": [0.1] * 4})
    assert isinstance(result, dict)
    assert isinstance(result["points"], list)
    assert result["points"][0]["payload"]["memory_id"] == "m-alpha"

    # an answer without the envelope is refused -- this is what the adapter
    # would see if a fixture had the wrong shape
    fake_http.route(
        "POST",
        f"/collections/{COLLECTION}/points/query",
        answer={"points": bodies["query"]["result"]["points"]},
    )
    with pytest.raises(QdrantError) as caught:
        client.call("POST", f"/collections/{COLLECTION}/points/query", {"query": [0.1] * 4})
    assert caught.value.code == "bad_response"
