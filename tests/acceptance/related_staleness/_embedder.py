"""A loopback OpenAI-shaped ``/v1/embeddings`` stand-in for the semantic fixture.

Only the ruling-Q1 fixture uses it, and only while ``memory-related-build``
runs with ``--embedding-url``: it answers on 127.0.0.1 with fixed vectors chosen
from marker words in the text, so the semantic scores - and with them the
neighbour order - are known in advance.  No text leaves the machine.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIMENSION = 8
MODEL = "synthetic-embed"

#: marker word -> vector; the subject carries vechub.
VECTORS = {
    "vechub": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    "vecnear": [0.9, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    "vecmid": [0.5, 0.0, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0],
    "vecfar": [0.2, 0.0, 0.0, 0.9, 0.0, 0.0, 0.0, 0.0],
}
FALLBACK = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]


def vector_for(text: str) -> list[float]:
    for marker, vector in VECTORS.items():
        if marker in text:
            return vector
    return FALLBACK


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        inputs = body.get("input", [])
        if isinstance(inputs, str):
            inputs = [inputs]
        payload = json.dumps(
            {
                "object": "list",
                "model": body.get("model"),
                "data": [
                    {"object": "embedding", "index": i, "embedding": vector_for(str(text))}
                    for i, text in enumerate(inputs)
                ],
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.server.requests += 1  # type: ignore[attr-defined]

    def log_message(self, *_args: object) -> None:
        return


@contextmanager
def loopback_embedder() -> Iterator[tuple[str, ThreadingHTTPServer]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = 0  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1/embeddings", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def query_env(url: str) -> dict[str, str]:
    """The embedder configuration the read side compares fingerprints against."""

    return {
        "MEMFW_CATALOG_EMBEDDER_RELATED": "1",
        "MEMFW_EMBEDDING_URL": url,
        "MEMFW_EMBEDDING_MODEL": MODEL,
        "MEMFW_EMBEDDING_DIMENSION": str(DIMENSION),
    }
