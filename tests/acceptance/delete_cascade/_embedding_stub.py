"""A deterministic loopback embedding stub, started as a separate process.

``memfw memory-related-build --embedding-url`` POSTs
``{"model": ..., "input": [text, ...]}`` and accepts an OpenAI-shaped
``{"data": [{"embedding": [...]}, ...]}`` answer whose length matches the
requested dimension.  The vector for a text is derived from its SHA-256, so
two runs produce byte-identical vectors.

It runs as its own process on purpose: the repository conftest disables
network sockets inside the pytest process, and a subprocess keeps the test
process free of any listening socket.  It binds port 0 and prints the port it
got, so there is no port conflict and no startup race.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

#: Small enough to keep the build fast, large enough to be a real vec0 table.
DIMENSION = int(os.environ.get("MEMFW_STUB_DIM", "32"))


def _vector(text: str, dimension: int) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values: list[float] = []
    while len(values) < dimension:
        digest = hashlib.sha256(digest).digest()
        values.extend((byte - 128) / 128.0 for byte in digest)
    return values[:dimension]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:  # keep stderr quiet
        return

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        request = json.loads(raw)
        texts = request["input"]
        payload = {
            "data": [
                {"object": "embedding", "index": index, "embedding": _vector(text, DIMENSION)}
                for index, text in enumerate(texts)
            ],
            "model": request.get("model", "embedding-model"),
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    sys.stdout.write(str(server.server_address[1]) + "\n")
    sys.stdout.flush()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
