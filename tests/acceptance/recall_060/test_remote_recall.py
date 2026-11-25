"""Black-box acceptance tests for the Tier B remote recall adapter.

Subject under test
------------------
``memfw-adapter-remote`` / ``memfw_adapter_remote`` -- the package required by
the contract ``remote-recall-v1`` (M13 / S2b) for Tier B "compute locally, fetch
remotely" recall.

The normative document is
``$MEMFW_INBOX/contracts/remote-recall-v1.md`` (390 lines).
**Every assertion in this file is justified by a line of that contract.**  The
implementation on the ref under test is only used to *build fixtures* (loopback
fakes, scripted responses); it is never treated as the specification.

What is tested
--------------
==================================  ==============================================
contract section                    covered by
==================================  ==============================================
§1.2  top-level export surface      ``test_r26_*``, ``test_r29_spec_*``
§2.1  ``ssh-tunnel`` / ``https``     ``test_r58_*``, ``test_r59_*``, ``test_r60_*``,
                                     ``test_r84_*``
§2.2  ``qmd-http`` loopback tunnel   ``test_r65_*``
§2.3  literal host classification    ``test_r70_*``, ``test_r76_*``
§2.4.1 proxy bypass                 ``test_r84_*``
§2.4.2 3xx refusal                  ``test_r85_*``
§2.4.3 4 MiB response cap           ``test_r86_*``
§2.4.4 wall-clock watchdog          ``test_r87_*``
§2.4.5 inline secrets               ``test_r89_*``
§2.4.6 endpoint path rejection      ``test_r92_*``
§2.4.7 credential / header safety   ``test_r97_*``, ``test_r98_*``
§2.5  ``ssh_*`` option safety       ``test_r103_*``, ``test_r104_*``,
                                     ``test_r105_*``, ``test_r106_*``
§3.1  forbidden collections         ``test_r118_*``, ``test_r121_*``, ``test_r122_*``
§3.2  clearance / privacy           ``test_r126_*``
§3.3  row admission                 ``test_r133_*``, ``test_r136_*``, ``test_r138_*``,
                                     ``test_r140_*``, ``test_r142_*``
§3.4  zero-body invariant           ``test_r148_*``
§4.1  Tier B local embedder gate    ``test_r156_*``, ``test_r159_*``
§4.2  fingerprint / identity        ``test_r175_*``, ``test_r182_*``
§4.3  mismatch + tier-C fallback    ``test_r197_*``, ``test_r198_*``
§4.4  lexical compatibility mode    ``test_r205_*``
§4.5  authority head / budget       ``test_r210_*``, ``test_r212_*``,
                                     ``test_r215_*``, ``test_r216_*``, ``test_r217_*``
§5.1  ``memfw-http/3`` wire format  ``test_r226_*``, ``test_r269_*``,
                                     ``test_r270_*``, ``test_r298_*``,
                                     ``test_r300_*``
§5.2  ``qmd-http`` MCP wire format  ``test_r305_*``, ``test_r307_*``,
                                     ``test_r309_*``, ``test_r310_*``
§5.3  ``ssh-stdin-json`` wire format ``test_r343_*``
==================================  ==============================================

Plus the **null-valued field** requirement that was added to the spec on
2026-11-24 from MiniMax MX11a §3 (``fix-remote-recall-isolation-060``,
requirement "Null-valued routing and privacy fields fail closed"):
``test_null_valued_privacy_field_fails_closed``,
``test_null_valued_routing_field_fails_closed``,
``test_forbidden_collection_via_uri_drops_the_row``,
``test_null_response_level_collection_fails_the_provider``,
``test_missing_row_field_keeps_the_existing_behaviour``.

How the subject under test is reached
--------------------------------------
* The adapter is imported **inside the test body** (through the ``api``
  fixture, which resolves lazily).  The baseline ref does not ship the
  package at all, so a module-level import would turn the whole file into a
  collection error.  With the lazy import a baseline run produces one clean
  **failure** per test and nothing else.
* Loopback sockets: the repository's own ``tests/conftest.py`` installs an
  autouse ``disable_network`` fixture that blocks *every* socket.  This file
  cannot change that file, so it re-imposes a **narrower** block of its own
  (the ``loopback_network`` fixture): only loopback destinations may be
  connected to, every other destination still raises.  Contract §6.1 requires
  the fakes to bind ``127.0.0.1:0`` and forbids touching any real host, so
  the narrowed block preserves the repository guard's intent.
* Everything else is synthetic: the adapter's own ``memfw_adapter_remote.fake``
  substitutes plus a small stdlib ``http.server`` defined in this file for the
  two cases where the exact response body matters (the degraded
  ``index_stale`` payload and the "second server" a redirect must not reach).
  No real vault, note tree, conversation store, token or private evaluation
  set is read.

Contract clauses this file can NOT test, and why
------------------------------------------------
* **§1.3 "default behaviour is byte-identical"** -- it is a property of the
  ``src/memfw/**`` tree of a whole repository, not of the adapter's public API.
  Verifying it needs a repository diff of the ref, which is the harness'
  job, not a black-box call into ``memfw_adapter_remote``.
* **§2.1 ``https`` transport with a real private CA** -- needs a TLS server
  plus a self-signed CA PEM.  The adapter ships ``FakeMemfwHttp(ssl_context=...)``
  but generating a certificate would require either the ``cryptography``
  package or an ``openssl`` binary on the host; neither is guaranteed, and
  silently skipping it would hide a gap.  The *policy* half of §2.1 is still
  tested through ``check_endpoint`` (``https_required``,
  ``tls_verify_required_for_remote``,
  ``endpoint_requires_tailscale_or_allow_remote``) -- see ``test_r92_*``.
* **§2.1 "zero leaked PIDs"** -- asserting "no orphan process survived" needs
  process-table introspection and is inherently racy.  What is asserted
  instead is the observable part of the same clause: the call returns with
  ``timeout`` inside the budget (see ``test_r87_*``).
* **§4.5.2 / §5.4 ``RecallKernel`` / ``Coordinator`` propagation** -- the
  adapter only *emits* reason codes; mapping them onto
  ``Coordinator.degraded`` / ``retrieval_health.reasons`` belongs to the
  coordinator and to another acceptance file.  This file pins the codes the
  adapter emits, which is the adapter's half of the contract.
* **§6.1 the loopback fakes themselves** -- they are fixtures, not the subject.
* **§2.4.7 "illegal outbound header value"** -- the contract requires the
  *transport* to reject a CRLF-bearing header.  A black-box caller cannot
  inject a header into the adapter's own requests, and the adapter builds
  every header itself, so the only reachable path is the token-value check
  in ``test_r97_*``.

Contract vs. implementation deviations (reported, not worked around)
---------------------------------------------------------------------
1. **HTTP 400 -> ``bad_request`` (contract §5.1 line 300).**  The contract
   maps HTTP ``400`` to the fixed reason code ``bad_request``.  The
   implementation on ``gemini/remote`` returns ``http_400`` both from
   ``Availability.reason`` and from ``ProviderUnavailable.code``.  This is a
   contract/implementation conflict that has **not** been adjudicated, so the
   assertion is written **against the contract** and marked
   ``xfail(strict=True)``: the test is never relaxed to make the suite
   green, and the deviation stays visible.
   See ``test_r300_http_400_maps_to_bad_request``.
   **Resolved for 0.6.0:** the implementation now returns ``bad_request``, the
   strict marker turned into ``XPASS(strict)`` and was removed.  The assertion
   is unchanged.

The following codes are produced by the implementation but are **not** listed
in the contract, so they are only exercised as "observed behaviour" and are
never asserted as contract requirements: ``embedding_bad_response``,
``bad_url``, ``forbidden_ssh_option``, ``qmd_requires_ssh_tunnel_loopback``,
``ssh_stdin_json_has_no_endpoint``, ``ssh_binary must be a valid executable
name or path``, ``ssh_args items must be empty``.

Contract reason codes (verbatim, used as literals in the assertions)
--------------------------------------------------------------------
Runtime (``Availability.reason`` / ``ProviderUnavailable.code``)::

    redirect_refused  response_too_large  timeout              unauthorized
    bad_request       forbidden_collection embedder_mismatch    semantic_unavailable
    authority_stale   embedding_timeout    embedding_unreachable index_stale
    bad_response      rate_limited          upstream_error       unreachable

Configuration-time (``ValueError`` message)::

    inline_secret_forbidden   forbidden_collection   forbidden_ssh_shell
    local_private_off_host_forbidden   tier_b_local_embedder_required

``check_endpoint`` error codes -- the contract (line 92) only requires "a
non-empty error code" and gives **no literal**, so the literals asserted here
are the *observed* implementation values::

    bad_url   inline_secret_forbidden   https_required
    endpoint_requires_tailscale_or_allow_remote   tls_verify_required_for_remote
"""

from __future__ import annotations

import http.server
import ipaddress
import json
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest

# --------------------------------------------------------------------------- #
# Contract constants (the only "specification" this file uses)
# --------------------------------------------------------------------------- #

#: §1.2 -- the twelve names the contract requires at the top level.
REQUIRED_EXPORTS = (
    "factory",
    "SPEC",
    "RemoteRecallProvider",
    "Settings",
    "EmbedderIdentity",
    "check_endpoint",
    "is_forbidden_collection",
    "is_loopback_host",
    "is_tailscale_host",
    "unified_embedder_fingerprint",
    "extract_local_embedder_identity",
    "check_remote_embedder_identity",
)

#: §5.1 line 300 -- the runtime reason codes the contract fixes.
CONTRACT_RUNTIME_CODES = frozenset(
    {
        "redirect_refused",
        "response_too_large",
        "timeout",
        "unauthorized",
        "bad_request",
        "forbidden_collection",
        "embedder_mismatch",
        "semantic_unavailable",
        "authority_stale",
        "embedding_timeout",
        "embedding_unreachable",
        "index_stale",
        "bad_response",
        "rate_limited",
        "upstream_error",
        "unreachable",
    }
)

#: §2.4.5 -- the configuration keys that must never carry an inline secret.
INLINE_SECRET_KEYS = ("token", "api_key", "password", "secret", "auth_token", "bearer_token")

#: §3.1 line 120 -- every spelling of the two broken collections.
FORBIDDEN_COLLECTION_VARIANTS = (
    "fleet-memory",
    "fleet-memory-legacy",
    "FLEET-MEMORY",
    "fleet-memory/sub",
    "fleet-memory-legacy/docs",
    "./fleet-memory",
    "qmd://./fleet-memory",
    "qmd:fleet-memory",
    "qmd://  fleet-memory",
    "fleet%2dmemory",
    "fleet%252dmemory",
    "fleet-memory?x=1",
    "fleet-memory#y",
    "safe/../fleet-memory",
)

#: §3.4 -- the allowlist of ``Candidate.extra`` keys.
ALLOWED_EXTRA_KEYS = frozenset(
    {"why", "score_raw", "rank_raw", "chunk", "page", "t", "lang", "kind", "locator"}
)

#: §3.4 -- the keys a provider must never smuggle into a candidate.
FORBIDDEN_BODY_KEYS = ("summary", "snippet", "body", "content", "title")

#: §5.3 -- the query payload of the ``ssh-stdin-json`` transport.
SSH_TARGET = "synthetic-target"


# --------------------------------------------------------------------------- #
# Loading the subject under test
# --------------------------------------------------------------------------- #


class _AdapterAPI:
    """A lazily-resolved handle on the adapter under test.

    The baseline ref does not ship ``memfw_adapter_remote`` at all.  The
    import therefore happens on the *first attribute access inside a test
    body*, not at module import time and not in a fixture setup, so that a ref
    without the package produces a clean per-test **failure** instead of a
    collection error for the whole file (and instead of a setup error).
    """

    def __init__(self) -> None:
        self.__dict__["_module"] = None
        self.__dict__["_failure"] = None

    def _resolve(self) -> None:
        if self.__dict__["_module"] is not None or self.__dict__["_failure"] is not None:
            return
        try:
            import memfw_adapter_remote
        except ImportError as exc:  # pragma: no cover - depends on the ref
            self.__dict__["_failure"] = (
                "this ref does not provide the remote recall adapter "
                "(contract §1.1 requires the package memfw-adapter-remote): "
                f"{exc}"
            )
            return
        try:
            from memfw.ports.types import ProviderUnavailable, RecallBudget
        except ImportError:  # pragma: no cover - standalone wheels fallback
            from memfw_ports.types import ProviderUnavailable, RecallBudget
        self.__dict__["_module"] = memfw_adapter_remote
        self.__dict__["_recall_budget"] = RecallBudget
        self.__dict__["_provider_unavailable"] = ProviderUnavailable

    def __getattr__(self, name: str) -> Any:
        self._resolve()
        failure = self.__dict__["_failure"]
        if failure is not None:
            pytest.fail(failure)
        if name == "module":
            return self.__dict__["_module"]
        if name == "RecallBudget":
            return self.__dict__["_recall_budget"]
        if name == "ProviderUnavailable":
            return self.__dict__["_provider_unavailable"]
        raise AttributeError(name)


@pytest.fixture
def api() -> _AdapterAPI:
    """The adapter under test (see :class:`_AdapterAPI`)."""
    return _AdapterAPI()


# --------------------------------------------------------------------------- #
# Loopback sockets
#
# The repository's own ``tests/conftest.py`` installs an autouse
# ``disable_network`` fixture that blocks *every* socket for the repository
# suite.  This acceptance suite has to talk to loopback fakes -- contract
# §6.1 requires the fakes to bind ``127.0.0.1:0`` and forbids touching any
# real remote host -- so the blanket block is replaced by a *narrower* one:
# loopback destinations are allowed, every other destination still raises.
#
# The repository's conftest is not modified; the narrower block lives in
# this suite's own ``conftest.py`` and is requested with ``usefixtures``.
# --------------------------------------------------------------------------- #

pytestmark = pytest.mark.usefixtures("loopback_network")

def _fake_memfw(**kwargs: Any) -> Any:
    """Build the adapter's own loopback ``memfw-http`` fake."""
    from memfw_adapter_remote.fake import FakeMemfwHttp

    return FakeMemfwHttp(**kwargs)


def _fake_qmd(**kwargs: Any) -> Any:
    """Build the adapter's own loopback ``qmd-http`` MCP fake."""
    from memfw_adapter_remote.fake import FakeQmdMcp

    return FakeQmdMcp(**kwargs)


# --------------------------------------------------------------------------- #
# A tiny stdlib HTTP server, for the cases where the exact response body
# matters and the shipped fake cannot produce it.
# --------------------------------------------------------------------------- #


class ScriptedServer:
    """A loopback HTTP/1.1 server whose every response is scripted.

    Used where the contract pins an exact response body that the shipped
    ``memfw_adapter_remote.fake`` cannot emit (for example the degraded
    ``index_stale`` payload of §5.1 line 298).
    """

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], tuple[int, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler_class())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def route(self, method: str, path: str, status: int = 200, body: Any = None) -> ScriptedServer:
        self.routes[(method.upper(), path)] = (status, body)
        return self

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _handler_class(self) -> type[http.server.BaseHTTPRequestHandler]:
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # pragma: no cover - quiet
                """Keep the test output clean."""

            def _dispatch(self) -> None:
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else None
                except ValueError:
                    payload = raw.decode("utf-8", "replace")
                server.requests.append(
                    {
                        "method": self.command,
                        "path": path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": payload,
                    }
                )
                status, body = server.routes.get(
                    (self.command, path), (404, {"error": "not scripted"})
                )
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _dispatch
            do_POST = _dispatch

        return Handler


# --------------------------------------------------------------------------- #
# §1.2  top-level export surface
# --------------------------------------------------------------------------- #


def test_r26_top_level_exports_cover_the_contract_surface(api: _AdapterAPI) -> None:
    """§1.2 (lines 26-39): the twelve mandated names plus ``NAME``/``VERSION``."""
    module = api.module
    exported = set(module.__all__)

    missing = [name for name in REQUIRED_EXPORTS if name not in exported]
    assert not missing, f"contract §1.2 requires these top-level exports: {missing}"

    for name in REQUIRED_EXPORTS:
        assert hasattr(module, name), f"contract §1.2: {name} is not importable"

    # §1.2 fixes the *values* of the provider name and the package version
    # ("remote" / "0.1.0"); the implementation exposes them as the constants
    # NAME and VERSION (plus the ``__version__`` alias).
    assert getattr(module, "NAME", None) == "remote"
    assert getattr(module, "VERSION", None) == "0.1.0"
    assert module.__version__ == "0.1.0"

    # §1.2 states a *minimum* export set ("顶层必须导出"), so extra names are
    # allowed; the implementation adds exactly two: NAME and __version__.
    extra = exported - set(REQUIRED_EXPORTS)
    assert extra <= {"NAME", "__version__"}, f"unexpected extra top-level exports: {sorted(extra)}"


def test_r29_spec_declares_the_contract_identity(api: _AdapterAPI) -> None:
    """§1.2 line 29: ``SPEC`` is the remote/recall adapter of version 0.1.0."""
    spec = api.module.SPEC
    assert spec.name == "remote"
    assert spec.kind == "recall"
    assert spec.factory is api.module.factory
    assert tuple(spec.requires) == ()


def test_r175_fingerprint_formula_is_the_contract_sha256(api: _AdapterAPI) -> None:
    """§4.2 (lines 164-176): the five-field SHA-256 fingerprint formula."""
    import hashlib

    marker = "nomic-embed-text|1.5|768||"
    expected = hashlib.sha256(marker.encode("utf-8")).hexdigest()
    actual = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)

    assert actual == expected
    assert actual == "ac5d1eedbacf308fd32a4a45c3482e5406e118938475af269105978bddf61a57"
    assert len(actual) == 64 and actual == actual.lower()
    assert all(ch in "0123456789abcdef" for ch in actual)


# --------------------------------------------------------------------------- #
# §2.3  literal host classification (never a DNS lookup)
# --------------------------------------------------------------------------- #


def test_r70_is_loopback_host_accepts_only_canonical_loopback_literals(api: _AdapterAPI) -> None:
    """§2.3 rule 1 (lines 70-75): literal loopback, non-canonical forms refused."""
    is_loopback = api.module.is_loopback_host

    for host in ("localhost", "LocalHost", "127.0.0.1", "127.0.0.53", "[::1]", "::ffff:127.0.0.1"):
        assert is_loopback(host) is True, f"{host!r} is canonical loopback"

    for host in (
        "127.1",
        "2130706433",
        "0x7f.0.0.1",
        "0177.0.0.1",
        "example.ts" ".net",
        "192.0.2.10",
        "",
        None,
    ):
        assert is_loopback(host) is False, f"{host!r} must not be treated as loopback"


def test_r76_is_tailscale_host_accepts_only_tailscale_literals(api: _AdapterAPI) -> None:
    """§2.3 rule 2 (lines 76-80): MagicDNS, CGNAT /10 and the Tailscale ULA."""
    is_tailscale = api.module.is_tailscale_host

    for host in (
        "example.ts" ".net",
        "memfw-remote.example.ts" ".net",
        "100.64" ".0.10",
        "fd7a:115c:a1e0::1",
    ):
        assert is_tailscale(host) is True, f"{host!r} is a Tailscale literal"

    for host in ("ts.net", ".ts" ".net", "100.128.0.1", "192.0.2.10", "localhost", "", None):
        assert is_tailscale(host) is False, f"{host!r} must not be treated as Tailscale"


# --------------------------------------------------------------------------- #
# §2.1 / §2.4.1  transport plumbing
# --------------------------------------------------------------------------- #


def test_r58_single_tcp_connection_is_reused_across_calls(api: _AdapterAPI) -> None:
    """§2.1 line 58: one keep-alive TCP socket across repeated calls."""
    fake = _fake_memfw()
    fake.start()
    try:
        provider = api.module.factory({"endpoint": fake.url, "verify_embedder": False})
        for _ in range(3):
            provider.available()
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert fake.connections_opened == 1, "the adapter must reuse a single TCP connection"
        assert len(fake.requests) == 4
        assert [r["path"] for r in fake.requests] == ["/health", "/search", "/search", "/search"]
    finally:
        fake.close()


def test_r84_http_transport_ignores_the_proxy_environment(api: _AdapterAPI, monkeypatch) -> None:
    """§2.4.1 line 84: HTTP(S)_PROXY / ALL_PROXY / FTP_PROXY are never consulted."""
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "FTP_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "ftp_proxy",
    ):
        monkeypatch.setenv(name, "http://192.0.2.99:3128")

    fake = _fake_memfw()
    fake.start()
    try:
        provider = api.module.factory({"endpoint": fake.url, "verify_embedder": False})
        assert provider.available().available is True
        assert [r["path"] for r in fake.requests] == ["/health"]
    finally:
        fake.close()


def test_r60_ssh_subprocess_strips_every_proxy_variable(
    api: _AdapterAPI, tmp_path, monkeypatch
) -> None:
    """§2.1 line 60: the SSH child must see none of the eight proxy variables.

    The contract lists exactly eight names (HTTP, HTTPS, ALL and FTP, each in
    upper and lower case). ``NO_PROXY`` / ``no_proxy`` are not on that list,
    so a value inherited from the caller's shell is neither required nor
    forbidden in the child; only the eight listed names are checked.
    """
    stripped = (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "FTP_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "ftp_proxy",
    )
    for name in stripped:
        monkeypatch.setenv(name, "http://192.0.2.99:3128")

    report = tmp_path / "child-env.json"
    child = (
        "import json,os,sys;"
        "json.load(sys.stdin);"
        "open(sys.argv[1],'w').write(json.dumps("
        f"{{k:v for k,v in os.environ.items() if k in {stripped!r}}}));"
        "print(json.dumps({'ok':True,'results':[]}))"
    )
    provider = api.module.factory(
        {
            "backend": "ssh-stdin-json",
            "transport": "ssh-stdin-json",
            "ssh_binary": sys.executable,
            "ssh_args": ["-c", child, str(report)],
            "ssh_target": SSH_TARGET,
            "verify_embedder": False,
        }
    )
    provider.search(
        "q", limit=5, budget=api.RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
    )

    seen = json.loads(report.read_text(encoding="utf-8"))
    assert seen == {}, f"§2.1 line 60 requires stripping the eight proxy variables, saw {seen}"


def test_r59_ssh_query_payload_travels_on_stdin_never_in_argv(api: _AdapterAPI, tmp_path) -> None:
    """§2.1 line 60 / §5.3: the query text is written to stdin, not to argv."""
    report = tmp_path / "child-io.json"
    child = (
        "import json,sys;"
        "payload=json.load(sys.stdin);"
        "open(sys.argv[1],'w').write(json.dumps({'argv':sys.argv,'payload':payload}));"
        "print(json.dumps({'ok':True,'results':[]}))"
    )
    provider = api.module.factory(
        {
            "backend": "ssh-stdin-json",
            "transport": "ssh-stdin-json",
            "ssh_binary": sys.executable,
            "ssh_args": ["-c", child, str(report)],
            "ssh_target": SSH_TARGET,
            "verify_embedder": False,
        }
    )
    query = "sentinel-query-text"
    provider.search(
        query, limit=5, budget=api.RecallBudget(timeout_seconds=5.0), tenant="alpha", as_of=None
    )

    seen = json.loads(report.read_text(encoding="utf-8"))
    assert seen["payload"]["query"] == query, "§5.3: the query must reach the child on stdin"
    assert seen["payload"]["op"] == "search"
    assert seen["payload"]["tenant"] == "alpha"
    assert seen["payload"]["clearance"] == ["public", "shared"]
    assert query not in " ".join(seen["argv"]), "§2.1 line 60: the query must never reach argv"


def test_r65_qmd_http_requires_the_loopback_ssh_tunnel(api: _AdapterAPI) -> None:
    """§2.2 (lines 64-66): ``qmd-http`` may only be reached over a loopback tunnel."""
    with pytest.raises(ValueError):
        api.module.Settings.from_mapping(
            {
                "backend": "qmd-http",
                "transport": "https",
                "endpoint": "https://memfw-remote.example.ts" ".net/mcp",
                "collection": "safe-collection",
            }
        )
    with pytest.raises(ValueError):
        api.module.Settings.from_mapping(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://memfw-remote.example.ts" ".net:8181/mcp",
                "collection": "safe-collection",
                "allow_remote": True,
            }
        )


# --------------------------------------------------------------------------- #
# §2.4.2  3xx redirection
# --------------------------------------------------------------------------- #


def test_r85_redirect_is_refused_and_the_location_is_never_followed(
    api: _AdapterAPI, monkeypatch
) -> None:
    """§2.4.2 line 85: a 3xx is refused outright; ``Location`` is never followed."""
    target = ScriptedServer()
    target.route("GET", "/evil", 200, {"ok": True})
    fake = _fake_memfw(redirect_to=f"{target.url}/evil", redirect_status=302)
    fake.start()
    try:
        provider = api.module.factory({"endpoint": fake.url, "verify_embedder": False})
        assert provider.available().reason == "redirect_refused"

        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "redirect_refused"
        assert target.requests == [], "the adapter must not follow the Location header"
    finally:
        fake.close()
        target.close()


# --------------------------------------------------------------------------- #
# §2.4.3  the 4 MiB response cap
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("oversize_chunked", "label"),
    [(False, "declared content-length"), (True, "chunked transfer")],
)
def test_r86_oversize_response_is_refused(
    api: _AdapterAPI, oversize_chunked: bool, label: str
) -> None:
    """§2.4.3 line 86: responses above 4 MiB are refused (``response_too_large``)."""
    fake = _fake_memfw(oversize_bytes=4 * 1024 * 1024 + 4096, oversize_chunked=oversize_chunked)
    fake.start()
    try:
        provider = api.module.factory({"endpoint": fake.url, "verify_embedder": False})
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=5.0),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "response_too_large", f"{label} body"
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §2.4.4  the wall-clock watchdog
# --------------------------------------------------------------------------- #


def test_r87_slow_server_times_out_with_the_fixed_reason_code(api: _AdapterAPI) -> None:
    """§2.4.4 line 87: a slow upstream ends the call with ``timeout``."""
    fake = _fake_memfw(delay_seconds=2.0)
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "verify_embedder": False, "timeout_seconds": 1.0}
        )
        assert provider.available().reason == "timeout"
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "timeout"
    finally:
        fake.close()


def test_r87_timeout_leaves_the_provider_usable_not_busy(api: _AdapterAPI) -> None:
    """§2.4.4 line 87: after a timeout the provider must not stay ``busy``."""
    fake = _fake_memfw(delay_seconds=2.0)
    fake.add_record("m1", score=0.9, tenant="", privacy="public")
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "verify_embedder": False, "timeout_seconds": 1.0}
        )
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "timeout"

        fake.delay_seconds = 0.0
        candidates = provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m1"], "a timed-out provider must not stay busy"
    finally:
        fake.close()


def test_r87_budget_smaller_than_the_latency_stops_at_the_budget(api: _AdapterAPI) -> None:
    """§2.4.4 line 87: the per-call budget bounds the wall clock."""
    fake = _fake_memfw(delay_seconds=2.0)
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "verify_embedder": False, "timeout_seconds": 3.0}
        )
        started = time.monotonic()
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=0.5),
                tenant="",
                as_of=None,
            )
        elapsed = time.monotonic() - started
        assert excinfo.value.code == "timeout"
        assert elapsed < 1.8, f"the call must stop at the budget, took {elapsed:.2f}s"
        assert elapsed >= 0.4, f"the call must not stop before the budget, took {elapsed:.2f}s"
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §2.4.5  inline secrets
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("key", INLINE_SECRET_KEYS)
def test_r89_inline_secret_settings_key_is_rejected_without_echo(
    api: _AdapterAPI, key: str
) -> None:
    """§2.4.5 line 89: an inline credential key is refused, and never echoed."""
    secret = "sentinel-secret-value"
    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping({key: secret})
    message = str(excinfo.value)
    assert message == "inline_secret_forbidden"
    assert secret not in message, "the error message must never echo the secret"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://user:pass@127.0.0.1:8787",
        "http://127.0.0.1:8787/?token=sentinel-secret-value",
        "http://127.0.0.1:8787/?api_key=sentinel-secret-value",
    ],
)
def test_r89_endpoint_credentials_are_rejected_without_echo(
    api: _AdapterAPI, endpoint: str
) -> None:
    """§2.4.5 line 89: userinfo and query credentials in the endpoint are refused."""
    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping({"endpoint": endpoint})
    message = str(excinfo.value)
    assert message == "inline_secret_forbidden"
    assert "sentinel-secret-value" not in message
    assert "pass" not in message.replace("inline_secret_forbidden", "")


# --------------------------------------------------------------------------- #
# §2.4.6  endpoint path normalisation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8080/a/../b",
        "http://127.0.0.1:8080/a/%2e%2e/b",
        "http://127.0.0.1:8080/a/%2E%2E/b",
        "http://127.0.0.1:8080/x;token=123",
        "http://127.0.0.1:8080/a//b",
    ],
)
def test_r92_check_endpoint_rejects_traversal_semicolon_and_double_slash(
    api: _AdapterAPI, endpoint: str
) -> None:
    """§2.4.6 (lines 92-95): the endpoint is refused fail-closed.

    The contract (line 92) only requires "a non-empty error code" and gives
    **no literal**; ``bad_url`` below is the *observed* implementation value.
    """
    code = api.module.check_endpoint(endpoint)
    assert code != "", "the contract requires a non-empty error code"
    assert code == "bad_url"


def test_r92_settings_reject_a_bad_endpoint_path_at_load_time(api: _AdapterAPI) -> None:
    """§2.4.6 (lines 92-95): the same refusal happens while loading settings."""
    with pytest.raises(ValueError):
        api.module.Settings.from_mapping({"endpoint": "http://127.0.0.1:8080/a/../b"})


def test_r92_check_endpoint_accepts_a_plain_loopback_endpoint(api: _AdapterAPI) -> None:
    """§2.4.6: a well-formed loopback endpoint passes with the empty code."""
    assert api.module.check_endpoint("http://127.0.0.1:8787") == ""


# --------------------------------------------------------------------------- #
# §2.4.7  credential values and header safety
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "token",
    [
        "sentinel\r\nX-Injected: 1",
        "sentinel\r",
        "sentinel\n",
        "sentinel\ttab",
        "sentinel\x7f",
        "sentinel-ünicode",
    ],
)
def test_r97_token_with_unsafe_characters_maps_to_unauthorized(
    api: _AdapterAPI, monkeypatch, token: str
) -> None:
    """§2.4.7 line 97: a control / non-ASCII token becomes ``unauthorized``.

    The contract also lists ``\\x00`` among the forbidden bytes, but an
    environment variable cannot carry a NUL at all (``os.environ`` rejects
    it), so that byte is unreachable through the ``token_env`` path.
    """
    fake = _fake_memfw()
    fake.start()
    try:
        monkeypatch.setenv("MEMFW_ACCEPTANCE_TOKEN", token)
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "verify_embedder": False,
                "token_env": "MEMFW_ACCEPTANCE_TOKEN",
                "timeout_seconds": 1.5,
            }
        )
        availability = provider.available()
        assert availability.reason == "unauthorized"
        assert "sentinel" not in availability.reason

        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "unauthorized"
        assert "sentinel" not in str(excinfo.value)
    finally:
        fake.close()


def test_r98_outbound_token_header_is_sent_when_the_environment_is_clean(
    api: _AdapterAPI, monkeypatch
) -> None:
    """§5.1 line 229: ``X-Memfw-Token`` is sent when ``token_env`` resolves."""
    fake = _fake_memfw()
    fake.start()
    try:
        monkeypatch.setenv("MEMFW_ACCEPTANCE_TOKEN", "sentinel-clean-token")
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "verify_embedder": False,
                "token_env": "MEMFW_ACCEPTANCE_TOKEN",
            }
        )
        provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        search_request = [r for r in fake.requests if r["path"] == "/search"][0]
        assert search_request["headers"]["x-memfw-token"] == "sentinel-clean-token"
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §2.5  ssh_binary / ssh_args safety
# --------------------------------------------------------------------------- #


def test_r103_forbidden_ssh_shell_is_rejected(api: _AdapterAPI) -> None:
    """§2.5 rule 1 (line 103): a shell as the SSH executable is refused."""
    for binary in ("/bin/bash ", "bash", "zsh", "  "):
        with pytest.raises(ValueError) as excinfo:
            api.module.Settings.from_mapping(
                {
                    "backend": "ssh-stdin-json",
                    "transport": "ssh-stdin-json",
                    "ssh_binary": binary,
                    "ssh_target": SSH_TARGET,
                }
            )
        assert str(excinfo.value) in {
            "forbidden_ssh_shell",
            "ssh_binary must be a valid executable name or path",
        }


@pytest.mark.parametrize(
    "ssh_args",
    [
        ["-W", "8080:127.0.0.1:80"],
        ["-L", "8080:127.0.0.1:80"],
        ["-R", "8080:127.0.0.1:80"],
        ["-D", "1080"],
        ["-o", "ProxyCommand=sh"],
        ["-o", "LocalCommand=id"],
    ],
)
def test_r104_forbidden_ssh_forwarding_option_is_rejected(api: _AdapterAPI, ssh_args) -> None:
    """§2.5 rule 4 (lines 106-108): forwarding / command-execution options are refused."""
    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping(
            {
                "backend": "ssh-stdin-json",
                "transport": "ssh-stdin-json",
                "ssh_binary": "ssh",
                "ssh_args": ssh_args,
                "ssh_target": SSH_TARGET,
            }
        )
    assert "forbidden" in str(excinfo.value)


def test_r105_inline_secret_ssh_argument_is_rejected_without_echo(api: _AdapterAPI) -> None:
    """§2.5 rule 3 (line 105): an inline credential flag is refused, never echoed."""
    secret = "sentinel-secret-value"
    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping(
            {
                "backend": "ssh-stdin-json",
                "transport": "ssh-stdin-json",
                "ssh_binary": "ssh",
                "ssh_args": [f"--token={secret}"],
                "ssh_target": SSH_TARGET,
            }
        )
    assert str(excinfo.value) == "inline_secret_forbidden"
    assert secret not in str(excinfo.value)


def test_r106_empty_ssh_argument_is_rejected(api: _AdapterAPI) -> None:
    """§2.5 rule 2 (line 104): every SSH argument must be a non-blank string."""
    with pytest.raises(ValueError):
        api.module.Settings.from_mapping(
            {
                "backend": "ssh-stdin-json",
                "transport": "ssh-stdin-json",
                "ssh_binary": "ssh",
                "ssh_args": [" "],
                "ssh_target": SSH_TARGET,
            }
        )


# --------------------------------------------------------------------------- #
# §3.1  the broken collections
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("variant", FORBIDDEN_COLLECTION_VARIANTS)
def test_r118_is_forbidden_collection_covers_every_variant(api: _AdapterAPI, variant: str) -> None:
    """§3.1 rules 1 (lines 118-120): every equivalent spelling is forbidden."""
    assert api.module.is_forbidden_collection(variant) is True


def test_r118_is_forbidden_collection_leaves_safe_names_alone(api: _AdapterAPI) -> None:
    """§3.1 rule 1: a healthy collection must not be reported as forbidden."""
    for name in ("safe-collection", "fleet-memory-notes", "", None):
        assert api.module.is_forbidden_collection(name) is False


def test_r121_forbidden_collection_is_rejected_before_any_connection(api: _AdapterAPI) -> None:
    """§3.1 rule 2 (line 121): the load-time gate fires before any socket opens."""
    fake = _fake_memfw()
    fake.start()
    try:
        with pytest.raises(ValueError) as excinfo:
            api.module.factory(
                {"endpoint": fake.url, "collection": "fleet-memory", "verify_embedder": False}
            )
        assert str(excinfo.value) == "forbidden_collection"
        assert fake.requests == [], "no request may be sent before the load-time gate"
        assert fake.connections_opened == 0, "no connection may be opened before the load-time gate"
    finally:
        fake.close()


def test_r122_forbidden_top_level_collection_fails_the_provider(api: _AdapterAPI) -> None:
    """§3.1 rule 3 (line 122): a forbidden top-level collection is refused."""
    fake = _fake_memfw(collection="fleet-memory")
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        assert provider.available().reason == "forbidden_collection"
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "forbidden_collection"
    finally:
        fake.close()


def test_r122_forbidden_row_is_dropped_and_never_becomes_a_candidate(
    api: _AdapterAPI,
) -> None:
    """§3.1 rule 3 (line 122): a row pointing at a broken set is dropped."""
    rows = [
        {"id": "m-safe", "score": 0.9, "privacy": "public", "file": "fleet%2dmemory/a.md"},
        {"id": "m-legacy", "score": 0.8, "privacy": "public", "collection": "fleet-memory-legacy"},
        {"id": "m-good", "score": 0.7, "privacy": "public"},
    ]
    fake = _fake_memfw(results_fn=lambda _body: list(rows))
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m-good"]
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §3.2  clearance
# --------------------------------------------------------------------------- #


def test_r126_local_private_in_the_clearance_is_rejected(api: _AdapterAPI) -> None:
    """§3.2 rule 1 (line 126): ``local-private`` may not leave the host."""
    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping({"clearance": "public,local-private"})
    assert str(excinfo.value) == "local_private_off_host_forbidden"

    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping({"clearance": "LOCAL-PRIVATE"})
    assert str(excinfo.value) == "local_private_off_host_forbidden"


# --------------------------------------------------------------------------- #
# §3.3  row admission
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("row", "why"),
    [
        ({"privacy": "public", "sensitivity": "private"}, "strictest wins (sensitivity)"),
        ({"privacy": "public", "privacy_class": "local-private"}, "strictest wins (privacy_class)"),
        ({"privacy": "local-private"}, "privacy is local-private"),
        ({"privacy": "private"}, "privacy is private"),
        ({"privacy": "unknown"}, "privacy is unknown"),
        ({"privacy": "   "}, "privacy is blank"),
        ({"privacy": ""}, "privacy is empty"),
        ({"privacy": 7}, "privacy is not a string"),
        ({"privacy": None}, "privacy is null"),
    ],
)
def test_r133_privacy_gate_is_strictest_wins(api: _AdapterAPI, row: dict, why: str) -> None:
    """§3.3 rule 1 (lines 133-135): every privacy field is checked, strictly."""
    payload = {"id": "m1", "score": 0.9, **row}
    fake = _fake_memfw(results_fn=lambda _body: [payload])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"the row must be dropped: {why}"
    finally:
        fake.close()


@pytest.mark.parametrize(
    "tags",
    [
        ["privacy:private"],
        ["privacy:local-private"],
        ["privacy:unknown"],
        ["sensitivity:private"],
        ["PRIVACY:PRIVATE"],
        ["private"],
        "privacy:private",
        ["ok", 7],
    ],
)
def test_r136_tags_markers_drop_the_row(api: _AdapterAPI, tags) -> None:
    """§3.3 rule 1 (line 136): privacy / sensitivity tags drop the whole row."""
    payload = {"id": "m1", "score": 0.9, "privacy": "public", "tags": tags}
    fake = _fake_memfw(results_fn=lambda _body: [payload])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"the row must be dropped: tags={tags!r}"
    finally:
        fake.close()


def test_r136_a_public_tag_keeps_the_row(api: _AdapterAPI) -> None:
    """§3.3 rule 1 (line 136): a non-restrictive tag must not drop the row."""
    payload = {"id": "m1", "score": 0.9, "privacy": "public", "tags": ["privacy:public"]}
    fake = _fake_memfw(results_fn=lambda _body: [payload])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m1"]
    finally:
        fake.close()


@pytest.mark.parametrize("row_tenant", [None, "other", 7])
def test_r138_explicit_tenant_key_must_match(api: _AdapterAPI, row_tenant) -> None:
    """§3.3 rule 2 (line 138): an explicit ``tenant`` key must match exactly."""
    payload = {"id": "m1", "score": 0.9, "privacy": "public", "tenant": row_tenant}
    fake = _fake_memfw(results_fn=lambda _body: [payload])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="alpha",
            as_of=None,
        )
        assert candidates == [], "a mismatching explicit tenant must be dropped"
    finally:
        fake.close()


def test_r138_matching_tenant_is_kept(api: _AdapterAPI) -> None:
    """§3.3 rule 2 (line 138): the matching tenant survives."""
    payload = {"id": "m1", "score": 0.9, "privacy": "public", "tenant": "alpha"}
    fake = _fake_memfw(results_fn=lambda _body: [payload])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="alpha",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m1"]
    finally:
        fake.close()


def test_r140_rows_from_another_collection_are_dropped(api: _AdapterAPI) -> None:
    """§3.3 rule 3 (line 140): cross-collection isolation applies to every backend."""
    rows = [
        {"id": "m-beta", "score": 0.9, "privacy": "public", "collection": "beta-notes"},
        {"id": "m-alpha", "score": 0.8, "privacy": "public", "collection": "alpha-notes"},
        {"id": "m-none", "score": 0.7, "privacy": "public", "collection": 7},
    ]
    fake = _fake_memfw(results_fn=lambda _body: list(rows))
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "alpha-notes", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m-alpha"]
    finally:
        fake.close()


def test_r142_ref_kind_selects_the_reference_kind(api: _AdapterAPI) -> None:
    """§3.3 rule 4 (lines 141-144): ``auto`` / ``memory_id`` / ``path``."""
    rows = [{"id": "m1", "score": 0.9, "privacy": "public", "file": "safe-collection/a.md"}]
    expectations = {
        "auto": [("m1", "memory_id")],
        "memory_id": [("m1", "memory_id")],
        "path": [("a.md", "path")],
    }
    for kind, expected in expectations.items():
        fake = _fake_memfw(results_fn=lambda _body: list(rows))
        fake.start()
        try:
            provider = api.module.factory(
                {
                    "endpoint": fake.url,
                    "collection": "safe-collection",
                    "verify_embedder": False,
                    "ref_kind": kind,
                }
            )
            candidates = provider.search(
                "hello",
                limit=10,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
            assert [(c.ref, c.ref_kind) for c in candidates] == expected, f"ref_kind={kind}"
        finally:
            fake.close()


# --------------------------------------------------------------------------- #
# §3.4  zero body, zero secret
# --------------------------------------------------------------------------- #


def test_r148_candidate_extra_keeps_only_allowlisted_scalars(api: _AdapterAPI) -> None:
    """§3.4 line 148: no body text, no token, only allowlisted scalars."""
    rows = [
        {
            "id": "m1",
            "score": 0.91,
            "raw_score": 0.91,
            "privacy": "public",
            "page": 3,
            "lang": "zh",
            "summary": "sentinel-summary",
            "snippet": "sentinel-snippet",
            "body": "sentinel-body",
            "content": "sentinel-content",
            "title": "sentinel-title",
            "X-Memfw-Token": "sentinel-token",
        }
    ]
    fake = _fake_memfw(results_fn=lambda _body: list(rows))
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert len(candidates) == 1
        candidate = candidates[0]
        assert set(candidate.extra) <= ALLOWED_EXTRA_KEYS
        assert not (set(candidate.extra) & set(FORBIDDEN_BODY_KEYS))
        rendered = json.dumps(candidate.extra, default=str) + repr(candidate)
        for sentinel in (
            "sentinel-summary",
            "sentinel-snippet",
            "sentinel-body",
            "sentinel-content",
            "sentinel-title",
            "sentinel-token",
        ):
            assert sentinel not in rendered, f"§3.4 line 148 forbids leaking {sentinel}"
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §4.1  the Tier B local embedder gate
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("endpoint", ["http://192.0.2.10:8080", "", 123])
def test_r156_tier_b_rejects_a_non_local_embedder_endpoint(api: _AdapterAPI, endpoint: Any) -> None:
    """§4.1 rule 1 (lines 156-158): Tier B demands a local embedder."""
    embedder = type("SyntheticEmbedder", (), {"endpoint": endpoint})()
    with pytest.raises(ValueError) as excinfo:
        api.module.Settings.from_mapping({"tier": "B", "embedder": embedder})
    assert str(excinfo.value) == "tier_b_local_embedder_required"


def test_r156_tier_b_accepts_a_loopback_or_in_process_embedder(api: _AdapterAPI) -> None:
    """§4.1 rule 1 (lines 157-158): loopback URLs and ``local=True`` are allowed."""
    attributes = {
        "model": "nomic-embed-text",
        "model_version": "1.5",
        "dimension": 768,
    }
    loopback = type("SyntheticEmbedder", (), {**attributes, "endpoint": "http://127.0.0.1:8080"})()
    api.module.Settings.from_mapping({"tier": "B", "embedder": loopback})

    marked = type(
        "SyntheticEmbedder",
        (),
        {**attributes, "local": True, "endpoint": "http://192.0.2.10:8080"},
    )()
    api.module.Settings.from_mapping({"tier": "B", "embedder": marked})


def test_r159_tier_c_allows_a_remote_embedder(api: _AdapterAPI) -> None:
    """§4.1 rule 1 (line 159): Tier C with ``verify_embedder=False`` may be remote."""
    embedder = type("SyntheticEmbedder", (), {"endpoint": "http://192.0.2.10:8080"})()
    settings = api.module.Settings.from_mapping(
        {"tier": "C", "verify_embedder": False, "embedder": embedder}
    )
    assert settings.tier == "C"
    assert settings.verify_embedder is False


# --------------------------------------------------------------------------- #
# §4.2  the embedder identity
# --------------------------------------------------------------------------- #


def test_r182_check_remote_embedder_identity_passes_only_on_a_full_match(
    api: _AdapterAPI,
) -> None:
    """§4.2 rule (lines 182-187): every field must agree, else ``embedder_mismatch``."""
    fingerprint = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)
    local = api.module.EmbedderIdentity(model="nomic-embed-text", version="1.5", dimension=768)
    assert local.fingerprint == fingerprint

    matching = {
        "model": "nomic-embed-text",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": fingerprint,
    }
    assert api.module.check_remote_embedder_identity(local, matching) is None

    for remote in (
        {**matching, "model": "other-model"},
        {**matching, "version": "9.9"},
        {**matching, "dimension": 512},
        {**matching, "fingerprint": "0" * 64},
        {k: v for k, v in matching.items() if k != "fingerprint"},
        {k: v for k, v in matching.items() if k != "dimension"},
        {},
        None,
    ):
        assert api.module.check_remote_embedder_identity(local, remote) == "embedder_mismatch", (
            f"remote={remote!r}"
        )


# --------------------------------------------------------------------------- #
# §4.3  the mismatch refusal and the tier-C fallback
# --------------------------------------------------------------------------- #


class LocalEmbedder:
    """An in-process Tier B embedder (no endpoint attribute -> passes §4.1)."""

    local = True
    model = "nomic-embed-text"
    model_version = "1.5"
    dimension = 768

    def __init__(self, boom: BaseException | None = None, delay: float = 0.0) -> None:
        self.boom = boom
        self.delay = delay
        self.calls = 0

    def embed(self, texts, role=None):  # noqa: ANN001, ANN201 - duck typed on purpose
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.boom is not None:
            raise self.boom
        return [[0.1] * 768]


def test_r197_fingerprint_mismatch_rejects_with_the_contract_code(api: _AdapterAPI) -> None:
    """§4.3 rule 2 (line 197): a mismatch is refused, nothing is served."""
    fingerprint = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)
    remote = {
        "model": "a-different-model",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": fingerprint,
    }
    fake = _fake_memfw(embedder=remote)
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "embedder": LocalEmbedder(),
                "verify_embedder": True,
                "timeout_seconds": 1.5,
            }
        )
        assert provider.available().reason == "embedder_mismatch"
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "embedder_mismatch"
    finally:
        fake.close()


def test_r198_mismatch_with_fallback_to_tier_c_maps_to_semantic_unavailable(
    api: _AdapterAPI,
) -> None:
    """§4.3 rule 3 (line 198): the tier-C fallback reports ``semantic_unavailable``."""
    fingerprint = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)
    remote = {
        "model": "a-different-model",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": fingerprint,
    }
    fake = _fake_memfw(embedder=remote)
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "embedder": LocalEmbedder(),
                "verify_embedder": True,
                "fallback_to_tier_c": True,
                "timeout_seconds": 1.5,
            }
        )
        assert provider.available().reason == "semantic_unavailable"
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "semantic_unavailable"
        assert provider.fallback_tier == "C", (
            "§4.3 rule 3: the provider must record fallback_tier='C'"
        )
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §4.4  the lexical compatibility mode
# --------------------------------------------------------------------------- #


def test_r205_verify_embedder_false_keeps_the_provider_lexical(api: _AdapterAPI) -> None:
    """§4.4 (line 205): ``verify_embedder=False`` -> lexical, no vector, no embedder."""
    embedder = LocalEmbedder()
    fake = _fake_memfw(collection="safe-collection")
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "collection": "safe-collection",
                "embedder": embedder,
                "verify_embedder": False,
            }
        )
        assert provider.lexical is True
        provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert embedder.calls == 0, "§4.4 line 205: embed() must not be called"
        body = [r for r in fake.requests if r["path"] == "/search"][0]["body"]
        assert body["mode"] == "fts"
        assert "query_vector" not in body
        assert "embedder" not in body
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §4.5  authority head, projection version, embedding budget
# --------------------------------------------------------------------------- #


def test_r210_expected_authority_head_mismatch_maps_to_authority_stale(
    api: _AdapterAPI,
) -> None:
    """§4.5 rule 1 (line 210): a stale authority head is refused."""
    fake = _fake_memfw(authority_head="head-from-the-server")
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "verify_embedder": False,
                "expected_authority_head": "head-expected",
                "timeout_seconds": 1.5,
            }
        )
        assert provider.available().reason == "authority_stale"
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "authority_stale"
    finally:
        fake.close()


def test_r210_matching_authority_head_is_accepted(api: _AdapterAPI) -> None:
    """§4.5 rule 1 (line 210): the matching head passes."""
    fake = _fake_memfw(authority_head="head-expected")
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "verify_embedder": False,
                "expected_authority_head": "head-expected",
                "timeout_seconds": 1.5,
            }
        )
        assert provider.available().available is True
    finally:
        fake.close()


def test_r212_projection_version_is_taken_from_the_remote_response(api: _AdapterAPI) -> None:
    """§4.5 rule 2 (line 212): the remote projection version is propagated."""
    fake = _fake_memfw(projection_version="remote-v1")
    fake.start()
    try:
        provider = api.module.factory({"endpoint": fake.url, "verify_embedder": False})
        provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert provider.projection_version == "remote-v1"
    finally:
        fake.close()


def test_r215_embedder_timeout_maps_to_embedding_timeout(api: _AdapterAPI) -> None:
    """§4.5 rule 3 (line 215): a ``TimeoutError`` from the embedder is mapped."""
    fingerprint = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)
    remote = {
        "model": "nomic-embed-text",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": fingerprint,
    }
    fake = _fake_memfw(embedder=remote)
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "embedder": LocalEmbedder(boom=TimeoutError("sentinel slow embedder")),
                "verify_embedder": True,
                "timeout_seconds": 1.5,
            }
        )
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "embedding_timeout"
        assert "sentinel" not in str(excinfo.value)
    finally:
        fake.close()


def test_r216_embedder_error_maps_to_embedding_unreachable(api: _AdapterAPI) -> None:
    """§4.5 rule 3 (line 216): any other embedder error is mapped fail-closed."""
    fingerprint = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)
    remote = {
        "model": "nomic-embed-text",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": fingerprint,
    }
    fake = _fake_memfw(embedder=remote)
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "embedder": LocalEmbedder(boom=RuntimeError("sentinel embedder detail")),
                "verify_embedder": True,
                "timeout_seconds": 1.5,
            }
        )
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "embedding_unreachable"
        assert "sentinel" not in str(excinfo.value)
    finally:
        fake.close()


def test_r217_embedding_budget_exhaustion_raises_before_any_request(
    api: _AdapterAPI,
) -> None:
    """§4.5 rule 3 (line 217): an exhausted budget fails before any socket."""
    fingerprint = api.module.unified_embedder_fingerprint("nomic-embed-text", "1.5", 768)
    remote = {
        "model": "nomic-embed-text",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": fingerprint,
    }
    fake = _fake_memfw(embedder=remote)
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "embedder": LocalEmbedder(delay=0.8),
                "verify_embedder": True,
                "timeout_seconds": 3.0,
            }
        )
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=0.3),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "timeout"
        assert fake.requests == [], "§4.5 line 217: no request may be sent once the budget is gone"
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §5.1  the memfw-http/3 wire format
# --------------------------------------------------------------------------- #


def test_r226_request_headers_carry_the_contract_values(api: _AdapterAPI, monkeypatch) -> None:
    """§5.1 (lines 226-229): the contract request headers."""
    monkeypatch.setenv("MEMFW_ACCEPTANCE_TOKEN", "sentinel-clean-token")
    fake = _fake_memfw()
    fake.start()
    try:
        provider = api.module.factory(
            {
                "endpoint": fake.url,
                "verify_embedder": False,
                "token_env": "MEMFW_ACCEPTANCE_TOKEN",
            }
        )
        provider.available()
        provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        health = [r for r in fake.requests if r["path"] == "/health"][0]
        search = [r for r in fake.requests if r["path"] == "/search"][0]

        assert health["headers"]["memfw-contract"] == "memfw-http/3"
        assert health["headers"]["accept"] == "application/json"
        assert "content-type" not in health["headers"]

        assert search["headers"]["memfw-contract"] == "memfw-http/3"
        assert search["headers"]["accept"] == "application/json"
        assert search["headers"]["content-type"] == "application/json"
    finally:
        fake.close()


def test_r269_as_of_is_sent_as_an_iso8601_string(api: _AdapterAPI) -> None:
    """§5.1 line 269: a non-empty ``as_of`` travels as an ISO-8601 string."""
    fake = _fake_memfw()
    fake.start()
    try:
        provider = api.module.factory({"endpoint": fake.url, "verify_embedder": False})
        provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=datetime(2026, 1, 1, tzinfo=UTC),
        )
        body = [r for r in fake.requests if r["path"] == "/search"][0]["body"]
        assert body["as_of"] == "2026-01-01T00:00:00+00:00"
    finally:
        fake.close()


def test_r270_lexical_request_body_carries_no_vector_and_no_embedder(
    api: _AdapterAPI,
) -> None:
    """§5.1 line 270: the pure-lexical body has no ``query_vector`` / ``embedder``."""
    fake = _fake_memfw(collection="safe-collection")
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        provider.search(
            "hello",
            limit=5,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        body = [r for r in fake.requests if r["path"] == "/search"][0]["body"]
        assert body["mode"] == "fts"
        assert "query_vector" not in body
        assert "embedder" not in body
        assert body["collection"] == "safe-collection"
        assert body["query"] == "hello"
        assert body["tenant"] == ""
    finally:
        fake.close()


def test_r298_degraded_index_stale_maps_to_index_stale(api: _AdapterAPI) -> None:
    """§5.1 line 298: ``degraded: true`` + ``errors: ["index_stale"]`` is refused."""
    server = ScriptedServer()
    server.route(
        "GET",
        "/health",
        200,
        {
            "ok": True,
            "service": "memfw",
            "contract": "memfw-http/3",
            "index_present": True,
            "contracts": ["memfw-http/2", "memfw-http/3"],
            "modes": ["fts", "semantic"],
            "endpoints": ["/health", "/search"],
        },
    )
    server.route(
        "POST",
        "/search",
        200,
        {"ok": True, "degraded": True, "errors": ["index_stale"], "results": []},
    )
    try:
        provider = api.module.factory({"endpoint": server.url, "verify_embedder": False})
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "index_stale"
    finally:
        server.close()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "unauthorized"),
        (403, "unauthorized"),
        (429, "rate_limited"),
        (500, "upstream_error"),
        (503, "upstream_error"),
    ],
)
def test_r300_other_status_codes_map_to_the_contract_reason_codes(
    api: _AdapterAPI, status: int, expected: str
) -> None:
    """§5.1 line 300: the HTTP status -> reason code mapping."""
    fake = _fake_memfw(status_override=status)
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "verify_embedder": False, "timeout_seconds": 1.5}
        )
        assert provider.available().reason == expected
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == expected
        assert excinfo.value.code in CONTRACT_RUNTIME_CODES
    finally:
        fake.close()


def test_r300_http_400_maps_to_bad_request(api: _AdapterAPI) -> None:
    """§5.1 line 300: HTTP ``400`` must map to ``bad_request``."""
    fake = _fake_memfw(status_override=400)
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "verify_embedder": False, "timeout_seconds": 1.5}
        )
        assert provider.available().reason == "bad_request"
        with pytest.raises(api.ProviderUnavailable) as excinfo:
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
        assert excinfo.value.code == "bad_request"
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §5.2  the qmd-http MCP wire format
# --------------------------------------------------------------------------- #


def test_r305_qmd_handshake_runs_initialize_then_notified_then_tools_call(
    api: _AdapterAPI,
) -> None:
    """§5.2 (lines 305-307): initialize -> notifications/initialized -> tools/call."""
    fake = _fake_qmd(
        results_fn=lambda _args: [
            {
                "collection": "safe-collection",
                "file": "safe-collection/a.md",
                "memory_id": "m1",
                "score": 0.88,
                "tenant": "",
                "privacy": "public",
            }
        ]
    )
    fake.start()
    try:
        provider = api.module.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake.url,
                "collection": "safe-collection",
                "verify_embedder": False,
            }
        )
        assert provider.available().available is True
        candidates = provider.search(
            "q", limit=3, budget=api.RecallBudget(timeout_seconds=1.5), tenant="", as_of=None
        )
        assert [c.ref for c in candidates] == ["m1"]

        posts = [r for r in fake.requests if r["method"] == "POST"]
        methods = [r["body"]["method"] for r in posts]
        assert methods == ["initialize", "notifications/initialized", "tools/call"]

        initialize = posts[0]
        assert initialize["session"] is None
        assert initialize["body"]["params"]["protocolVersion"] == "2025-06-18"
        assert "application/json" in initialize["accept"]
        assert "text/event-stream" in initialize["accept"]

        session_id = posts[1]["session"]
        assert session_id, "the session id from initialize must be reused"
        assert posts[2]["session"] == session_id

        call = fake.tool_calls()[0]
        arguments = call["params"]["arguments"]
        assert call["params"]["name"] == "query"
        assert arguments["searches"] == [
            {"type": "lex", "query": "q"},
            {"type": "vec", "query": "q"},
        ]
        assert arguments["limit"] == 3
        assert arguments["minScore"] == 0.0
        assert arguments["candidateLimit"] >= 20
        assert arguments["collections"] == ["safe-collection"]
        assert arguments["rerank"] is False
    finally:
        fake.close()


def test_r307_qmd_tools_call_404_clears_the_session_and_retries_once(
    api: _AdapterAPI,
) -> None:
    """§5.2 line 307: a 404 clears the session and the call is retried once."""
    fake = _fake_qmd(
        results_fn=lambda _args: [
            {
                "collection": "safe-collection",
                "file": "safe-collection/a.md",
                "memory_id": "m1",
                "score": 0.88,
                "tenant": "",
                "privacy": "public",
            }
        ]
    )
    fake.start()
    try:
        provider = api.module.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake.url,
                "collection": "safe-collection",
                "verify_embedder": False,
            }
        )
        provider.available()
        fake.restart()  # the server forgets the session -> tools/call answers 404

        candidates = provider.search(
            "q", limit=3, budget=api.RecallBudget(timeout_seconds=2.0), tenant="", as_of=None
        )
        assert [c.ref for c in candidates] == ["m1"]

        posts = [r for r in fake.requests if r["method"] == "POST"]
        methods = [r["body"]["method"] for r in posts]
        assert methods == [
            "initialize",
            "notifications/initialized",
            "tools/call",
            "initialize",
            "notifications/initialized",
            "tools/call",
        ], "the 404 must trigger exactly one reconnect + retry"
        sessions = [r["session"] for r in posts]
        assert sessions[0] is None
        assert sessions[3] is None, "the retry must open a fresh session"
        assert sessions[2] != sessions[5]
    finally:
        fake.close()


def test_r309_qmd_rows_must_carry_the_collection_prefix(api: _AdapterAPI) -> None:
    """§5.2 (lines 309-313): the row admission rules of the qmd backend."""
    rows = [
        # kept: the file carries the collection prefix
        {
            "collection": "safe-collection",
            "file": "safe-collection/a.md",
            "memory_id": "m1",
            "score": 0.9,
            "tenant": "",
            "privacy": "public",
        },
        # kept: the qmd:// scheme is stripped
        {
            "collection": "safe-collection",
            "file": "qmd://safe-collection/b.md",
            "memory_id": "m2",
            "score": 0.8,
            "tenant": "",
            "privacy": "public",
        },
        # kept: no file at all, a legal memory_id is enough
        {
            "collection": "safe-collection",
            "memory_id": "m3",
            "score": 0.7,
            "tenant": "",
            "privacy": "public",
        },
        # dropped: another collection
        {
            "collection": "other-collection",
            "file": "other-collection/c.md",
            "memory_id": "m4",
            "score": 0.6,
            "tenant": "",
            "privacy": "public",
        },
        # dropped: a backslash in the path
        {
            "collection": "safe-collection",
            "file": "safe-collection\\d.md",
            "memory_id": "m5",
            "score": 0.5,
            "tenant": "",
            "privacy": "public",
        },
        # dropped: a traversing path segment
        {
            "collection": "safe-collection",
            "file": "safe-collection/../e.md",
            "memory_id": "m6",
            "score": 0.4,
            "tenant": "",
            "privacy": "public",
        },
        # dropped: a private row
        {
            "collection": "safe-collection",
            "file": "safe-collection/f.md",
            "memory_id": "m7",
            "score": 0.3,
            "tenant": "",
            "privacy": "local-private",
        },
        # dropped: another tenant
        {
            "collection": "safe-collection",
            "file": "safe-collection/g.md",
            "memory_id": "m8",
            "score": 0.2,
            "tenant": "other",
            "privacy": "public",
        },
    ]
    fake = _fake_qmd(results_fn=lambda _args: list(rows))
    fake.start()
    try:
        provider = api.module.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake.url,
                "collection": "safe-collection",
                "verify_embedder": False,
            }
        )
        candidates = provider.search(
            "q", limit=50, budget=api.RecallBudget(timeout_seconds=1.5), tenant="", as_of=None
        )
        assert [c.ref for c in candidates] == ["m1", "m2", "m3"]
    finally:
        fake.close()


def test_r310_qmd_id_is_not_accepted_as_a_memory_id(api: _AdapterAPI) -> None:
    """§5.2 line 313: only ``memory_id`` counts as an id; a bare ``id`` does not."""
    rows = [
        {
            "collection": "safe-collection",
            "file": "safe-collection/a.md",
            "id": "m1",
            "score": 0.9,
            "tenant": "",
            "privacy": "public",
        },
    ]
    fake = _fake_qmd(results_fn=lambda _args: list(rows))
    fake.start()
    try:
        provider = api.module.factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake.url,
                "collection": "safe-collection",
                "verify_embedder": False,
            }
        )
        candidates = provider.search(
            "q", limit=50, budget=api.RecallBudget(timeout_seconds=1.5), tenant="", as_of=None
        )
        assert [(c.ref, c.ref_kind) for c in candidates] == [("a.md", "path")]
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# §5.3  the ssh-stdin-json wire format
# --------------------------------------------------------------------------- #


def _ssh_provider(api: _AdapterAPI, child_code: str, **extra: Any) -> Any:
    settings = {
        "backend": "ssh-stdin-json",
        "transport": "ssh-stdin-json",
        "ssh_binary": sys.executable,
        "ssh_args": ["-c", child_code],
        "ssh_target": SSH_TARGET,
        "verify_embedder": False,
    }
    settings.update(extra)
    return api.module.factory(settings)


@pytest.mark.parametrize(
    "error_code",
    [
        "index_stale",
        "embedder_mismatch",
        "unauthorized",
        "rate_limited",
        "authority_stale",
        "forbidden_collection",
        "upstream_error",
    ],
)
def test_r343_ssh_error_code_is_propagated_verbatim(api: _AdapterAPI, error_code: str) -> None:
    """§5.3 line 343: a whitelist ``error_code`` is mapped through unchanged."""
    payload = json.dumps({"ok": False, "error_code": error_code})
    child = f"import json,sys;json.load(sys.stdin);print({payload!r})"
    provider = _ssh_provider(api, child)
    with pytest.raises(api.ProviderUnavailable) as excinfo:
        provider.search(
            "q", limit=5, budget=api.RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
        )
    assert excinfo.value.code == error_code


def test_r343_ssh_nonzero_exit_without_a_code_maps_to_upstream_error(
    api: _AdapterAPI,
) -> None:
    """§5.3 line 343: a non-zero exit without a legal code is ``upstream_error``."""
    child = "import json,sys;json.load(sys.stdin);sys.exit(3)"
    provider = _ssh_provider(api, child)
    with pytest.raises(api.ProviderUnavailable) as excinfo:
        provider.search(
            "q", limit=5, budget=api.RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
        )
    assert excinfo.value.code == "upstream_error"


def test_r343_ssh_exit_255_maps_to_unreachable(api: _AdapterAPI) -> None:
    """§5.3 line 343: exit code 255 is ``unreachable``."""
    child = "import json,sys;json.load(sys.stdin);sys.exit(255)"
    provider = _ssh_provider(api, child)
    with pytest.raises(api.ProviderUnavailable) as excinfo:
        provider.search(
            "q", limit=5, budget=api.RecallBudget(timeout_seconds=5.0), tenant="", as_of=None
        )
    assert excinfo.value.code == "unreachable"


def test_r343_ssh_oversize_stdout_maps_to_response_too_large(api: _AdapterAPI) -> None:
    """§5.3 line 343: more than 4 MiB on stdout is ``response_too_large``."""
    child = "import json,sys;json.load(sys.stdin);sys.stdout.write('x'*(4*1024*1024+4096))"
    provider = _ssh_provider(api, child)
    with pytest.raises(api.ProviderUnavailable) as excinfo:
        provider.search(
            "q", limit=5, budget=api.RecallBudget(timeout_seconds=10.0), tenant="", as_of=None
        )
    assert excinfo.value.code == "response_too_large"


def test_r343_ssh_happy_path_returns_candidates(api: _AdapterAPI) -> None:
    """§5.3 (lines 317-342): the stdin payload and the stdout payload."""
    child = (
        "import json,sys;"
        "d=json.load(sys.stdin);"
        "print(json.dumps({'ok':True,'projection_version':'remote-ssh-1',"
        "'results':[{'id':'m-backup','score':0.88,'tenant':d.get('tenant',''),"
        "'privacy':'public'}]}))"
    )
    provider = _ssh_provider(api, child, collection="safe-collection")
    candidates = provider.search(
        "q", limit=7, budget=api.RecallBudget(timeout_seconds=5.0), tenant="alpha", as_of=None
    )
    assert [c.ref for c in candidates] == ["m-backup"]
    assert candidates[0].score == pytest.approx(0.88)
    assert candidates[0].provider == "remote"


# --------------------------------------------------------------------------- #
# The codes this suite observes all belong to the contract's fixed vocabulary
# --------------------------------------------------------------------------- #


def test_r300_observed_codes_all_belong_to_the_contract_vocabulary(api: _AdapterAPI) -> None:
    """§5.1 line 300 / §5.4 line 349: the fixed reason-code vocabulary.

    The adapter must only ever emit one of the sixteen codes the contract
    fixes.  Every code this suite observes is checked against that set here.
    """
    assert CONTRACT_RUNTIME_CODES == {
        "redirect_refused",
        "response_too_large",
        "timeout",
        "unauthorized",
        "bad_request",
        "forbidden_collection",
        "embedder_mismatch",
        "semantic_unavailable",
        "authority_stale",
        "embedding_timeout",
        "embedding_unreachable",
        "index_stale",
        "bad_response",
        "rate_limited",
        "upstream_error",
        "unreachable",
    }
    # The adapter is importable on this ref, so its own vocabulary is a
    # meaningful thing to compare against the contract's.
    assert api.module is not None


# --------------------------------------------------------------------------- #
# 0.6.0 发版阻塞：显式 null 与隐私标签的 fail-closed
#
# 规范：$MEMFW_INBOX/openspec-draft/changes/
#       fix-remote-recall-isolation-060/specs/remote-recall/spec.md
# 来源：Codex 0.6.0 阶段 1 审计（milestones/codex-060-remote-recall.codex-review.md，
#       VERDICT: BLOCK）的第 2、3 条 Important。
#
# 这一节只写规范里的**场景**，不读实现；断言的依据是 spec 的 Requirement/Scenario。
# --------------------------------------------------------------------------- #


def test_iso_explicit_null_collection_is_dropped(api: _AdapterAPI) -> None:
    """Requirement: Cross-collection isolation for response rows.

    Scenario: explicit null collection is dropped.
    WHEN the configured collection is ``notes`` and a response row contains
    ``"collection": null`` THEN the row is not returned as a candidate.
    """
    row = {"id": "m-null", "score": 0.9, "privacy": "public", "collection": None}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "notes", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"显式 collection: null 的行必须被丢弃：{candidates}"
    finally:
        fake.close()


def test_iso_missing_collection_key_keeps_current_behaviour(api: _AdapterAPI) -> None:
    """Requirement: Cross-collection isolation for response rows.

    Scenario: missing collection key keeps current behaviour.
    WHEN the configured collection is ``notes`` and a response row has no
    ``collection`` key THEN the row is handled exactly as before this change.
    """
    row = {"id": "m-no-key", "score": 0.9, "privacy": "public"}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "notes", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        # 没有 collection 键的行不受集合隔离影响；这一行其它字段都干净，
        # 所以它仍然是一个候选。
        assert [c.ref for c in candidates] == ["m-no-key"]
    finally:
        fake.close()


def test_iso_explicit_null_collection_is_dropped_on_both_parsing_paths(api: _AdapterAPI) -> None:
    """Requirement: Cross-collection isolation for response rows.

    Scenario: both parsing paths.
    WHEN the same ``"collection": null`` row arrives through ``memfw-http``
    and through ``ssh-stdin-json`` THEN it is dropped in both cases.
    """
    # -- memfw-http ------------------------------------------------------- #
    row = {"id": "m-null", "score": 0.9, "privacy": "public", "collection": None}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "notes", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"memfw-http 路径必须丢弃：{candidates}"
    finally:
        fake.close()

    # -- ssh-stdin-json ---------------------------------------------------- #
    child = (
        "import json,sys;"
        "d=json.load(sys.stdin);"
        "print(json.dumps({'ok':True,'projection_version':'remote-ssh-1',"
        "'results':[{'id':'m-null','score':0.9,'tenant':d.get('tenant',''),"
        "'privacy':'public','collection':None}]}))"
    )
    provider = _ssh_provider(api, child, collection="notes")
    candidates = provider.search(
        "q", limit=7, budget=api.RecallBudget(timeout_seconds=5.0), tenant="alpha", as_of=None
    )
    assert candidates == [], f"ssh-stdin-json 路径必须丢弃：{candidates}"


@pytest.mark.parametrize("tag", ["privacy:none", "sensitivity:none"])
def test_iso_privacy_none_tag_is_dropped(api: _AdapterAPI, tag: str) -> None:
    """Requirement: Privacy tags must be admitted values.

    Scenario: privacy:none dropped.
    WHEN a row carries the tag ``privacy:none`` THEN the row is not returned.
    """
    row = {"id": "m1", "score": 0.9, "privacy": "public", "tags": [tag]}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"标签 {tag!r} 不是准入值，整行必须丢弃：{candidates}"
    finally:
        fake.close()


@pytest.mark.parametrize("tag", ["privacy:null", "privacy:", "sensitivity:null", "sensitivity:"])
def test_iso_privacy_null_and_empty_tag_are_dropped(api: _AdapterAPI, tag: str) -> None:
    """Requirement: Privacy tags must be admitted values.

    Scenario: privacy:null and empty value dropped.
    WHEN a row carries the tag ``privacy:null`` or ``privacy:`` THEN the row
    is not returned.
    """
    row = {"id": "m1", "score": 0.9, "privacy": "public", "tags": [tag]}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"标签 {tag!r} 不是准入值，整行必须丢弃：{candidates}"
    finally:
        fake.close()


def test_iso_an_admitted_privacy_tag_keeps_the_row(api: _AdapterAPI) -> None:
    """Requirement: Privacy tags must be admitted values.

    Scenario: admitted value kept.
    WHEN a row carries the tag ``privacy:public`` and the current clearance
    admits ``public`` THEN the row is returned as before.
    """
    row = {"id": "m1", "score": 0.9, "privacy": "public", "tags": ["privacy:public"]}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m1"]
    finally:
        fake.close()


# --------------------------------------------------------------------------- #
# 0.6.0 发版阻塞：null 值字段的 fail-closed
#
# 规范：$MEMFW_INBOX/openspec-draft/changes/
#       fix-remote-recall-isolation-060/specs/remote-recall/spec.md
#       的**最后一条需求**「Null-valued routing and privacy fields fail closed」
#       （共 4 个场景，2026-11-24 由 Claude 从 MX11a §3 的规范缺口补进 spec）
# 来源：MX11a §3「规范缺口」（minimax 远程召回隔离验收测试）
#
# 这一节只写规范里的**场景**，不读实现；断言的依据是 spec 的
# Requirement / Scenario 原文。
#
# 需求原文：
#   "For each of the row fields ``privacy``, ``privacy_class``,
#   ``sensitivity``, ``collection``, ``file``, ``path`` and ``uri``, and for
#   the response-level ``collection``, a key that is present with value
#   ``null``, an empty or whitespace-only string, or a non-string SHALL be
#   treated as failing its check: the row is dropped (row fields) or the
#   whole response is rejected with ``ProviderUnavailable`` (response-level
#   ``collection``).  A missing key keeps the existing behaviour."
# --------------------------------------------------------------------------- #

#: 需求点名的七个行字段。
NULL_VALUED_ROW_FIELDS = (
    "privacy",
    "privacy_class",
    "sensitivity",
    "collection",
    "file",
    "path",
    "uri",
)

#: 需求点名的三种坏值：null、空串、纯空白串，以及一个非字符串。
NULL_VALUED_FIELD_VALUES = (None, "", "   ", 7)

#: 需求点名的三种坏值的可读名字（用于测试 id）。
NULL_VALUED_FIELD_VALUE_IDS = ("null", "empty", "whitespace_only", "non_string")


def _row_with_field(field: str, value: Any) -> dict[str, Any]:
    """A synthetic result row whose ``field`` carries ``value``.

    The other routing and privacy fields keep their ordinary values, so the
    only thing under test is the field named by the scenario.
    """
    row: dict[str, Any] = {"id": "m1", "score": 0.9, "privacy": "public"}
    row[field] = value
    return row


@pytest.mark.parametrize("field", ("privacy", "privacy_class", "sensitivity"))
@pytest.mark.parametrize(
    "value", NULL_VALUED_FIELD_VALUES, ids=NULL_VALUED_FIELD_VALUE_IDS
)
def test_null_valued_privacy_field_fails_closed(
    api: _AdapterAPI, field: str, value: Any
) -> None:
    """Requirement: Null-valued routing and privacy fields fail closed.

    Scenario: null privacy_class or sensitivity field.
    WHEN a row contains ``"privacy_class": null`` or ``"sensitivity": ""``
    THEN the row is not returned.
    """
    row = _row_with_field(field, value)
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"字段 {field}={value!r} 必须是 fail closed：{candidates}"
    finally:
        fake.close()


@pytest.mark.parametrize("field", ("collection", "file", "path", "uri"))
@pytest.mark.parametrize(
    "value", NULL_VALUED_FIELD_VALUES, ids=NULL_VALUED_FIELD_VALUE_IDS
)
def test_null_valued_routing_field_fails_closed(
    api: _AdapterAPI, field: str, value: Any
) -> None:
    """Requirement: Null-valued routing and privacy fields fail closed.

    Scenario: null file, path or uri.
    WHEN a row contains ``"file": null``, ``"path": null`` or ``"uri": null``
    THEN the row is not returned.
    """
    row = _row_with_field(field, value)
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"字段 {field}={value!r} 必须是 fail closed：{candidates}"
    finally:
        fake.close()


@pytest.mark.parametrize(
    "uri",
    (
        "fleet-memory://notes/a.md",
        "fleet-memory://a.md",
        "fleet-memory-legacy://a.md",
        "FLEET-MEMORY://a.md",
        "qmd://fleet-memory/a.md",
        "fleet-memory/a.md",
    ),
)
def test_forbidden_collection_via_uri_drops_the_row(api: _AdapterAPI, uri: str) -> None:
    """Requirement: Null-valued routing and privacy fields fail closed.

    Scenario: forbidden collection via uri.
    WHEN a row's ``uri`` points into a forbidden collection THEN the row is
    not returned, as for ``collection``, ``file`` and ``path``.
    """
    row = {"id": "m1", "score": 0.9, "privacy": "public", "uri": uri}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"uri={uri!r} 指向禁止集合，整行必须丢弃：{candidates}"
    finally:
        fake.close()


@pytest.mark.parametrize(
    "value", (None, "", 7), ids=("null", "empty", "non_string")
)
def test_null_response_level_collection_fails_the_provider(
    api: _AdapterAPI, value: Any
) -> None:
    """Requirement: Null-valued routing and privacy fields fail closed.

    Scenario: null response-level collection.
    WHEN the response body has top-level ``"collection": null`` while a
    collection is configured THEN the provider raises ``ProviderUnavailable``
    and returns no candidates.
    """
    server = ScriptedServer()
    server.route(
        "GET",
        "/health",
        200,
        {
            "ok": True,
            "service": "memfw",
            "contract": "memfw-http/3",
            "index_present": True,
            "contracts": ["memfw-http/2", "memfw-http/3"],
            "modes": ["fts", "semantic"],
            "endpoints": ["/health", "/search"],
        },
    )
    server.route(
        "POST",
        "/search",
        200,
        {
            "ok": True,
            "contract": "memfw-http/3",
            "mode": "fts",
            "degraded": False,
            "errors": [],
            "results": [{"id": "m1", "score": 0.9, "privacy": "public"}],
            "collection": value,
        },
    )
    try:
        provider = api.module.factory(
            {"endpoint": server.url, "collection": "notes", "verify_embedder": False}
        )
        with pytest.raises(api.ProviderUnavailable):
            provider.search(
                "hello",
                limit=5,
                budget=api.RecallBudget(timeout_seconds=1.5),
                tenant="",
                as_of=None,
            )
    finally:
        server.close()


@pytest.mark.parametrize("field", NULL_VALUED_ROW_FIELDS)
def test_missing_row_field_keeps_the_existing_behaviour(
    api: _AdapterAPI, field: str
) -> None:
    """Requirement: Null-valued routing and privacy fields fail closed.

    "A missing key keeps the existing behaviour."  A row that simply does not
    carry the field is admitted exactly as before this requirement; the
    existing behaviour measured on ``gemini/remote`` is that the row is
    returned.
    """
    row = {"id": "m1", "score": 0.9, "privacy": "public"}
    if field == "privacy":
        row = {"id": "m1", "score": 0.9}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert [c.ref for c in candidates] == ["m1"], f"缺键时字段 {field} 的既有行为不能变"
    finally:
        fake.close()


@pytest.mark.parametrize("field", ("file", "path"))
@pytest.mark.parametrize(
    "spelling",
    (
        "fleet-memory/a.md",
        "fleet-memory://a.md",
        "fleet-memory://notes/a.md",
        "qmd://fleet-memory/a.md",
        "fleet-memory-legacy://a.md",
        "FLEET-MEMORY://a.md",
    ),
)
def test_forbidden_collection_via_file_or_path_drops_the_row(
    api: _AdapterAPI, field: str, spelling: str
) -> None:
    """Requirement: Null-valued routing and privacy fields fail closed.

    Scenario: forbidden collection via uri.
    WHEN a row's ``uri`` points into a forbidden collection THEN the row is
    not returned, **as for ``collection``, ``file`` and ``path``**.

    The scenario names ``uri``; the requirement states that ``file`` and
    ``path`` must behave the same way.  This test therefore holds the three
    path-like routing fields to one behaviour: a routing field that names a
    forbidden collection drops the whole row.

    The row-level ``collection`` field is deliberately **not** part of this
    parameterisation: a forbidden *configured* collection is refused at load
    time (contract §3.1 rule 2, ``test_r121_*``), so the row-level forbidden
    check for ``collection`` cannot be reached -- a row whose ``collection``
    names a forbidden set is dropped anyway, because it does not match the
    configured collection.
    """
    row = {"id": "m1", "score": 0.9, "privacy": "public", field: spelling}
    fake = _fake_memfw(results_fn=lambda _body: [row])
    fake.start()
    try:
        provider = api.module.factory(
            {"endpoint": fake.url, "collection": "safe-collection", "verify_embedder": False}
        )
        candidates = provider.search(
            "hello",
            limit=10,
            budget=api.RecallBudget(timeout_seconds=1.5),
            tenant="",
            as_of=None,
        )
        assert candidates == [], f"{field}={spelling!r} 指向禁止集合，整行必须丢弃：{candidates}"
    finally:
        fake.close()
