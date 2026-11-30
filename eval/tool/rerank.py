"""HTTP rerank for one eval arm, written to ``contracts/rerank-http-v1.md``.

The product client (``memfw.notes.retrieval.HttpRerankerProvider``) is not on
this branch's ``src/``, so this module follows the same wire format and the
same rules: rerank the first ``candidates`` fused hits, keep the rest in
place, and fall back to the fused order on any timeout, error, or invalid
response. Failures carry only the fixed codes ``reranker_error`` and
``reranker_invalid``; no query, document, or response text is kept.

Requests go to a loopback endpoint only, never through a proxy, and never
follow a redirect. ``timeout_seconds`` is a hard wall-clock bound on each
HTTP attempt; a question makes at most ``ceil(candidates / batch_size) *
(retries + 1)`` attempts. A question is marked as timed out when any of its
attempts timed out.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import threading
import unicodedata
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from math import isfinite
from typing import Any
from urllib.parse import urlsplit

BACKENDS = ("llama.cpp", "tei")
# rerank-http-v1 section 1 item 3 / eval-tool-v1 section 2 (EVT-1): a block
# without ``backend`` uses llama.cpp. The normalised block always names it, so
# the manifest is the same whether or not the arm file wrote it.
DEFAULT_BACKEND = "llama.cpp"
REQUIRED = ("endpoint", "model", "timeout_seconds", "candidates")
OPTIONAL = {"backend": DEFAULT_BACKEND, "batch_size": 20, "retries": 1}
MAX_TIMEOUT = 600.0

Opener = Callable[[urllib.request.Request, float], bytes]


class RerankInvalid(Exception):
    """A response that parsed but breaks the contract (section 3.1)."""


class RerankError(Exception):
    """Transport, HTTP status, or JSON failure (section 3.2)."""

    def __init__(self, timeout: bool) -> None:
        super().__init__("reranker_error")
        self.timeout = timeout


def validate_rerank_config(raw: Any) -> dict[str, Any]:
    """Return the normalised ``rerank_backend`` block or raise ``ValueError``."""

    if not isinstance(raw, dict):
        raise ValueError("rerank_config_invalid")
    unknown = sorted(str(key) for key in raw if key not in REQUIRED and key not in OPTIONAL)
    if unknown:
        raise ValueError(f"rerank_config_unknown:{unknown[0]}")
    for key in REQUIRED:
        if key not in raw:
            raise ValueError(f"rerank_config_missing:{key}")
    endpoint = raw["endpoint"]
    if not endpoint_ok(endpoint):
        raise ValueError("rerank_config_invalid:endpoint")
    # Only a missing key takes the default. An explicit JSON null is a value,
    # and like any other non-string it is rejected.
    backend = raw["backend"] if "backend" in raw else DEFAULT_BACKEND
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise ValueError("rerank_config_invalid:backend")
    model = raw["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError("rerank_config_invalid:model")
    timeout = raw["timeout_seconds"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("rerank_config_invalid:timeout_seconds")
    try:
        timeout_value = float(timeout)
    except OverflowError:
        raise ValueError("rerank_config_invalid:timeout_seconds") from None
    if not isfinite(timeout_value) or not 0 < timeout_value <= MAX_TIMEOUT:
        raise ValueError("rerank_config_invalid:timeout_seconds")
    # eval-tool-v1 §2: any positive int, with no upper bound, stored as that int.
    candidates = _positive_int(raw["candidates"], "candidates")
    batch_size = _int_in(raw.get("batch_size", OPTIONAL["batch_size"]), 1, 32, "batch_size")
    retries = _int_in(raw.get("retries", OPTIONAL["retries"]), 0, 3, "retries")
    return {
        "endpoint": endpoint,
        "backend": backend,
        "model": model,
        "timeout_seconds": timeout_value,
        "candidates": candidates,
        "batch_size": batch_size,
        "retries": retries,
    }


def _positive_int(value: Any, key: str) -> int:
    """A JSON integer greater than 0. Bools, floats, and strings are rejected."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"rerank_config_invalid:{key}")
    return value


def _int_in(value: Any, low: int, high: int, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"rerank_config_invalid:{key}")
    return value


def endpoint_ok(endpoint: Any) -> bool:
    """True when ``endpoint`` is a usable loopback URL, exactly as written.

    The endpoint is whitespace sensitive (EVT-4/5): any whitespace or control
    character, at either end or inside, rejects it. ``urlsplit`` drops
    surrounding spaces and inner tabs and newlines, and urllib strips the ends
    again, so without this check the string checked here and the address
    requested could differ. Nothing is stripped; the checked string is the one
    sent.
    """

    if not isinstance(endpoint, str) or not endpoint or not endpoint.isascii():
        # Non-ASCII text passes urlsplit but fails at every request, which
        # would silently turn the whole arm into the fused order.
        return False
    if any(ch.isspace() or unicodedata.category(ch)[0] in "CZ" for ch in endpoint):
        return False
    return _loopback_url(endpoint)


def _loopback_url(url: str) -> bool:
    if "#" in url:
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or not host or port == 0:
        return False
    # Any userinfo, even an empty one ("http://@127.0.0.1/"), and any percent
    # sign in the authority (an IPv6 zone id) make urllib request a host
    # string other than the one checked here, so both are rejected.
    if "@" in parts.netloc or "%" in parts.netloc:
        return False
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 4 and host.count(".") != 3:
        return False
    return address.is_loopback


class _AttemptSocket:
    """Own the active request socket until the attempt finishes or expires."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._cancelled = False

    def register(self, sock: socket.socket) -> None:
        with self._lock:
            self._socket = sock
            cancelled = self._cancelled
        if cancelled:
            self._close(sock)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            sock = self._socket
            self._socket = None
        if sock is not None:
            self._close(sock)

    def release(self) -> None:
        with self._lock:
            self._socket = None

    @staticmethod
    def _close(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _open(request: urllib.request.Request, timeout: float) -> bytes:
    """One request with a hard wall-clock bound of ``timeout`` seconds.

    The worker keeps the socket registered from connection completion through
    response reading. On deadline the caller closes that socket to interrupt
    an in-flight request. Name lookup occurs inside ``connect`` before a
    socket exists, so the daemon worker can outlive the caller if the platform
    resolver itself stalls.
    """

    box: dict[str, Any] = {}
    attempt = _AttemptSocket()

    def work() -> None:
        try:
            box["body"] = _open_once(request, timeout, attempt=attempt)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            box["error"] = exc

    worker = threading.Thread(target=work, name="eval-rerank-http", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        attempt.cancel()
        raise TimeoutError("reranker_error")
    attempt.release()
    if "error" in box:
        raise box["error"]
    return bytes(box["body"])


def _open_once(
    request: urllib.request.Request,
    timeout: float,
    *,
    attempt: _AttemptSocket | None = None,
) -> bytes:
    if attempt is None:
        attempt = _AttemptSocket()
    parts = urlsplit(request.full_url)
    if parts.scheme not in {"http", "https"} or parts.hostname is None:
        raise ValueError("reranker_error")
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    raw_socket = socket.create_connection((parts.hostname, port), timeout=timeout)
    attempt.register(raw_socket)
    request_socket = raw_socket
    connection: http.client.HTTPConnection | None = None
    try:
        if parts.scheme == "https":
            tls_socket = ssl.create_default_context().wrap_socket(
                raw_socket,
                server_hostname=parts.hostname,
                do_handshake_on_connect=False,
            )
            request_socket = tls_socket
            attempt.register(tls_socket)
            tls_socket.do_handshake()
        connection = http.client.HTTPConnection(parts.hostname, port, timeout=timeout)
        connection.sock = request_socket
        headers = dict(request.header_items())
        headers.setdefault("Connection", "close")
        connection.request(
            request.get_method(),
            request.selector,
            body=request.data,
            headers=headers,
        )
        with connection.getresponse() as response:
            # rerank-http-v1 section 3.1 item 1 (MX18-5): only 200 is success.
            # 201, 204 and every other status are reranker_error (section 3.2).
            if response.status != 200:
                raise OSError("reranker_error")
            return bytes(response.read())
    finally:
        if connection is None:
            request_socket.close()
        else:
            connection.close()


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout))


class HttpRerank:
    """One configured endpoint. ``rerank`` returns a new order or raises."""

    def __init__(self, config: Mapping[str, Any], *, opener: Opener | None = None) -> None:
        # Re-validate, so a block that skipped ``validate_rerank_config`` gets
        # the same default backend and the same rejections. A normalised
        # block comes back unchanged.
        self.config = validate_rerank_config(dict(config))
        self._open = opener or _open

    def order(self, query: str, documents: Sequence[str]) -> list[int]:
        """Return head positions, best first. Raises ``RerankInvalid``/``RerankError``."""

        size = int(self.config["batch_size"])
        scored: list[tuple[float, int]] = []
        for start in range(0, len(documents), size):
            batch = list(documents[start : start + size])
            for score, index in self._batch(query, batch):
                scored.append((score, start + index))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [index for _score, index in scored]

    def _batch(self, query: str, documents: list[str]) -> list[tuple[float, int]]:
        tei = self.config["backend"] == "tei"
        if tei:
            body: dict[str, Any] = {"query": query, "texts": documents}
        else:
            body = {
                "model": self.config["model"],
                "query": query,
                "documents": documents,
                "top_n": len(documents),
            }
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        timed_out = False
        for _attempt in range(int(self.config["retries"]) + 1):
            request = urllib.request.Request(
                str(self.config["endpoint"]),
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                raw = self._open(request, float(self.config["timeout_seconds"]))
                parsed = json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - degrade boundary, no text kept
                timed_out = timed_out or _is_timeout(exc)
                continue
            return _rows(parsed, len(documents), tei)
        raise RerankError(timeout=timed_out) from None


def _rows(parsed: Any, n: int, tei: bool) -> list[tuple[float, int]]:
    rows = parsed if tei else (parsed.get("results") if isinstance(parsed, dict) else None)
    if not isinstance(rows, list) or len(rows) != n:
        raise RerankInvalid("reranker_invalid")
    seen: set[int] = set()
    out: list[tuple[float, int]] = []
    key = "score" if tei else "relevance_score"
    for row in rows:
        if not isinstance(row, dict):
            raise RerankInvalid("reranker_invalid")
        index = row.get("index")
        score = row.get(key)
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < n
            or index in seen
            or isinstance(score, bool)
            or not isinstance(score, (int, float))
        ):
            raise RerankInvalid("reranker_invalid")
        try:
            value = float(score)
        except (OverflowError, ValueError):
            raise RerankInvalid("reranker_invalid") from None
        if not isfinite(value):
            raise RerankInvalid("reranker_invalid")
        seen.add(index)
        out.append((value, index))
    if seen != set(range(n)):
        raise RerankInvalid("reranker_invalid")
    return out


def rerank_hits(
    client: HttpRerank,
    query: str,
    wide: Sequence[dict[str, str]],
    texts: Mapping[str, str],
    k: int,
) -> tuple[list[dict[str, str]], str, bool]:
    """Rerank the head of ``wide``. Returns ``(hits[:k], outcome, timed_out)``.

    ``outcome`` is ``applied``, ``empty``, ``reranker_error``, or
    ``reranker_invalid``. On a failure the hits are ``wide[:k]`` unchanged.
    """

    head = list(wide[: int(client.config["candidates"])])
    if not head:
        return list(wide[:k]), "empty", False
    documents = []
    for hit in head:
        text = texts.get(hit["id"])
        if not isinstance(text, str):
            raise ValueError("rerank_text")
        documents.append(text)
    try:
        positions = client.order(query, documents)
    except RerankInvalid:
        return list(wide[:k]), "reranker_invalid", False
    except RerankError as exc:
        return list(wide[:k]), "reranker_error", exc.timeout
    reordered = [head[index] for index in positions] + list(wide[len(head) :])
    return reordered[:k], "applied", False


__all__ = [
    "BACKENDS",
    "HttpRerank",
    "RerankError",
    "RerankInvalid",
    "DEFAULT_BACKEND",
    "endpoint_ok",
    "rerank_hits",
    "validate_rerank_config",
]
