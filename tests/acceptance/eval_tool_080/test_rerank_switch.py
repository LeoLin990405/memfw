"""Acceptance tests: eval tool 0.8.0 -- the rerank switch.

Written from the contracts only, black box, using only the public CLI
(``python -m eval.tool run``), a local loopback HTTP stub, and the contract
outputs (``manifest.json``, ``summary.json``, ``items.jsonl``, stdout, stderr):

* ``contracts/rerank-http-v1.md`` (default ``llama.cpp`` and ``model`` §1,
  wire formats §2, fail-closed validation and failure classes §3, ordering §4,
  batching 1..32 §5, privacy & loopback §6, fake-service coverage §7, RR-1/RR-3);
* ``contracts/rerank-v1.md`` (id conservation, original order on failure);
* ``contracts/eval-tool-v1.md`` §2 (``rerank`` / ``rerank_backend``, EVT-1,
  EVT-2, EVT-4/5), §5 (``rerank`` timing segment, EVT-3), §7 (strict
  ``items.jsonl`` key whitelist, manifest/summary rules, dev-by-default), §8 (CLI).

Every HTTP call goes to a loopback stub started here (127.0.0.1, port 0).
No model, no real service; proxy variables are cleared in-process and in
every subprocess (one test deliberately points them at a second loopback stub).
"""

from __future__ import annotations

import difflib
import json
import math
import socket
import threading
import time
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import _synthbank as sb
import pytest

# --------------------------------------------------------------------------
# loopback stub
# --------------------------------------------------------------------------

Reply = Callable[[Any, str, int], tuple]  # (body, path, nth) -> (status, payload, delay[, headers])


class Stub:
    """A recording HTTP server on 127.0.0.1:<ephemeral>."""

    def __init__(self, reply: Reply | None = None) -> None:
        self.log: list[dict[str, Any]] = []
        self.reply: Reply = reply or (lambda body, path, nth: (200, {"results": []}, 0))
        self._lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body: Any = json.loads(raw)
                except Exception:  # noqa: BLE001
                    body = raw
                with stub._lock:
                    nth = len(stub.log)
                    stub.log.append(
                        {
                            "method": self.command,
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "raw": raw,
                            "body": body,
                        }
                    )
                out = stub.reply(body, self.path, nth)
                status, payload, delay = out[0], out[1], out[2]
                headers = out[3] if len(out) > 3 else {}
                if delay:
                    time.sleep(delay)
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                except Exception:  # noqa: BLE001 - client may have gone (timeout)
                    pass

            do_POST = _handle
            do_GET = _handle
            do_PUT = _handle
            do_CONNECT = _handle

            def log_message(self, *args: Any) -> None:  # silence
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self._t = threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._t.start()

    def url(self, path: str = "/v1/rerank") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stub():
    made: list[Stub] = []

    def make(reply: Reply | None = None) -> Stub:
        s = Stub(reply)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


@pytest.fixture
def disable_network(monkeypatch):
    """Overrides the repository-wide autouse ``disable_network`` fixture of the same
    name (it also blocks loopback, and this suite needs its own loopback stubs).
    Replacement guard: in-process sockets may connect to loopback only."""
    orig_connect, orig_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def _check(address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"acceptance suite: non-loopback connect blocked ({host!r})")

    def connect(self, address):
        _check(address)
        return orig_connect(self, address)

    def connect_ex(self, address):
        _check(address)
        return orig_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    yield


@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch, tmp_path, disable_network):
    for var in sb.PROXY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))


def closed_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# --------------------------------------------------------------------------
# reply builders
# --------------------------------------------------------------------------


def jina_by_tag(scores: dict[str, float], *, reverse: bool = False) -> Reply:
    """Score each document if any key substring matches; rows optionally reversed."""

    def reply(body, path, nth):
        rows = []
        for i, doc in enumerate(body["documents"]):
            sc = next((val for key, val in scores.items() if key in doc), 0.0)
            rows.append({"index": i, "relevance_score": sc})
        if reverse:
            rows.reverse()
        return 200, {"model": "fake", "results": rows, "usage": {"x": 1}}, 0

    return reply


def tei_by_tag(scores: dict[str, float], *, reverse: bool = False) -> Reply:
    def reply(body, path, nth):
        rows = []
        for i, txt in enumerate(body["texts"]):
            sc = next((val for key, val in scores.items() if key in txt), 0.0)
            rows.append({"index": i, "score": sc})
        if reverse:
            rows.reverse()
        return 200, rows, 0

    return reply


def jina_keyword(word: str) -> Reply:
    def reply(body, path, nth):
        rows = [
            {"index": i, "relevance_score": 1.0 if word in d else 0.0}
            for i, d in enumerate(body["documents"])
        ]
        return 200, {"results": rows}, 0

    return reply


def tei_keyword(word: str) -> Reply:
    def reply(body, path, nth):
        rows = [
            {"index": i, "score": 1.0 if word in t else 0.0}
            for i, t in enumerate(body["texts"])
        ]
        return 200, rows, 0

    return reply


# --------------------------------------------------------------------------
# config / CLI / bank helpers
# --------------------------------------------------------------------------

DEFAULT_MODEL = "bge-reranker-v2-m3-Q8_0"

CONTRACT_ITEM_KEYS = {
    "id",
    "arm",
    "hit_at_10",
    "memory",
    "notes",
    "conversations",
    "remember_correct",
}

BASE_ARM = {
    "name": "a",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
}


def raw_cfg(endpoint: str = "http://127.0.0.1:9/v1/rerank", **kw: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "endpoint": endpoint,
        "backend": "llama.cpp",
        "model": DEFAULT_MODEL,
        "timeout_seconds": 5,
        "candidates": 20,
    }
    cfg.update(kw)
    return cfg


def arm(name: str, **kw: Any) -> dict[str, Any]:
    a = dict(BASE_ARM, name=name)
    a.update(kw)
    return a


def rr_arm(name: str, endpoint: str, **cfg: Any) -> dict[str, Any]:
    c = raw_cfg(endpoint)
    c.update(cfg)
    return arm(name, rerank=True, rerank_backend=c)


def run_cli(
    tmp: Path,
    bank: Path,
    arms: list[dict[str, Any]],
    *,
    out: str = "out",
    backend: str = "lexical",
    extra: Sequence[str] = (),
    extra_env: dict[str, str] | None = None,
):
    arms_path = sb.write_arms(tmp / f"{out}-arms.json", arms)
    out_dir = tmp / out
    proc = sb.run_module(
        "eval.tool",
        [
            "run",
            "--bank",
            str(bank),
            "--arms",
            str(arms_path),
            "--backend",
            backend,
            *extra,
            "--out",
            str(out_dir),
        ],
        home=tmp,
        extra_env=extra_env,
    )
    return proc, out_dir


def assert_sanitized_stderr(stderr: str, forbidden: Sequence[str] = ()) -> str:
    """eval-tool-v1 §8 + rerank-http-v1 §6: stderr is a single sanitized reason code."""
    code = stderr.strip()
    assert code, f"empty stderr: {stderr!r}"
    assert len(code.splitlines()) == 1, f"multi-line stderr: {stderr!r}"
    assert " " not in code and "\t" not in code, f"unexpected whitespace in code: {code!r}"
    assert "Traceback" not in stderr and "File " not in stderr, stderr
    assert "/" not in code and "\\" not in code, f"path/url leaked in stderr: {code!r}"
    for val in forbidden:
        assert val not in stderr, f"input value {val!r} leaked in stderr: {stderr!r}"
    return code


CONTRACT_MANIFEST_RB_KEYS = (
    "backend",
    "endpoint",
    "model",
    "batch_size",
    "timeout_seconds",
    "candidates",
)


def assert_manifest_rb(got: dict[str, Any], expected: dict[str, Any]) -> None:
    """Compare only contract-defined rerank_backend manifest fields."""
    assert set(expected) == set(CONTRACT_MANIFEST_RB_KEYS), expected
    for key in CONTRACT_MANIFEST_RB_KEYS:
        assert got.get(key) == expected[key], (key, got, expected)
    assert type(got.get("candidates")) is int, (
        f"manifest rerank_backend['candidates'] must be int, "
        f"got {type(got.get('candidates')).__name__}: {got!r}"
    )


def _collect_strings(obj: Any) -> set[str]:
    """Collect all string keys and string values recursively from a JSON value."""
    out: set[str] = set()
    if isinstance(obj, str):
        out.add(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                out.add(k)
            out.update(_collect_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.update(_collect_strings(item))
    return out


def _assert_timing_non_negative(arm_summary: dict[str, Any]) -> None:
    """eval-tool-v1 §5: all recorded timing segments are >= 0."""
    t = arm_summary["timing_ms"]
    for seg in ("encode", "retrieve", "fuse", "rerank", "total"):
        assert t[seg]["p50"] >= 0, (seg, t)
        if "p90" in t[seg]:
            assert t[seg]["p90"] >= 0, (seg, t)


def order_bank(root: Path) -> dict[str, Any]:
    """Two dev questions where lexical order puts the gold memory third and a
    'teapot' keyword reranker puts it first; one dev question that matches
    nothing (empty head); one held-out question."""
    dev = sb.pick_ids("ordinary", 3, "dev")
    ho = sb.pick_ids("ordinary", 1, "held-out")
    qs = [
        sb.question(dev[0], "ordinary", "amber kettle balcony", gt_memory=["mem:gold-one"]),
        sb.question(dev[1], "ordinary", "violet harbor ferry", gt_memory=["mem:gold-two"]),
        sb.question(dev[2], "ordinary", "xylophone quokka", gt_memory=["mem:gold-one"]),
        sb.question(ho[0], "ordinary", "granite owl archive", gt_memory=["mem:gold-three"]),
    ]
    mem = {
        "mem:gold-one": (
            "amber kettle balcony beside the old teapot in the long quiet hallway of the house"
        ),
        "mem:decoy-a": "amber kettle balcony amber kettle balcony",
        "mem:decoy-b": "amber kettle balcony amber kettle",
        "mem:gold-two": (
            "violet harbor ferry passes the old teapot shop near the long quiet pier of the town"
        ),
        "mem:decoy-c": "violet harbor ferry violet harbor ferry",
        "mem:decoy-d": "violet harbor ferry violet harbor",
        "mem:gold-three": "granite owl archive keeps folded maps",
    }
    sb.write_bank(root, qs, memories=mem)
    return {"root": root, "questions": qs, "dev": dev, "held_out": ho, "memories": mem}


def pair_bank(root: Path) -> dict[str, Any]:
    """Two dev questions: ``q_keep`` has gold ranked 1st lexically (no 'teapot');
    ``q_move`` has gold ranked 3rd lexically (with 'teapot')."""
    dev = sb.pick_ids("ordinary", 2, "dev")
    qs = [
        sb.question(dev[0], "ordinary", "saffron loom banner", gt_memory=["mem:a-keep-gold"]),
        sb.question(dev[1], "ordinary", "amber kettle balcony", gt_memory=["mem:gold-one"]),
    ]
    mem = {
        "mem:a-keep-gold": "saffron loom banner",
        "mem:b-keep-decoy": "saffron alpha beta gamma delta",
        "mem:c-keep-decoy": "saffron epsilon zeta eta theta",
        "mem:gold-one": (
            "amber kettle balcony beside the old teapot in the long quiet hallway of the house"
        ),
        "mem:decoy-a": "amber kettle balcony amber kettle balcony",
        "mem:decoy-b": "amber kettle balcony amber kettle",
    }
    sb.write_bank(root, qs, memories=mem)
    return {"root": root, "q_keep": dev[0], "q_move": dev[1], "memories": mem}


def empty_bank(root: Path) -> dict[str, Any]:
    """One dev question matching no candidate (empty retrieved head)."""
    dev = sb.pick_ids("ordinary", 1, "dev")
    qs = [sb.question(dev[0], "ordinary", "xylophone quokka", gt_memory=["mem:missing"])]
    mem = {"mem:unrelated": "copper kettle brews amber tea"}
    sb.write_bank(root, qs, memories=mem)
    return {"root": root, "qid": dev[0]}


def single_hit_bank(root: Path) -> dict[str, Any]:
    """One dev question where gold is 3rd lexically and carries 'teapot'."""
    dev = sb.pick_ids("ordinary", 1, "dev")
    qs = [sb.question(dev[0], "ordinary", "amber kettle balcony", gt_memory=["mem:gold-one"])]
    mem = {
        "mem:gold-one": (
            "amber kettle balcony beside the old teapot in the long quiet hallway of the house"
        ),
        "mem:decoy-a": "amber kettle balcony amber kettle balcony",
        "mem:decoy-b": "amber kettle balcony amber kettle",
    }
    sb.write_bank(root, qs, memories=mem)
    return {"root": root, "qid": dev[0], "memories": mem}


def ranked_bank(root: Path, n_docs: int, *, gold_indices: Sequence[int]) -> dict[str, Any]:
    """Create ``n_docs`` (<= 8) memories with deterministic lexical order DOC0..DOC(n-1).

    Each doc ``i`` matches ``n_docs - i`` query words and adds ``i * 4`` padding
    words, so every standard lexical scorer ranks ``DOC0`` highest through ``DOC(n-1)``.
    Each ``gold_idx`` creates a separate dev question with the same query and
    ``gt_memory=[f"mem:doc-{gold_idx}"]``.
    """
    assert 1 <= n_docs <= 8
    words = ["amber", "birch", "cedar", "driftwood", "ember", "falcon", "granite", "harbor"]
    query = " ".join(words[:n_docs])
    mem: dict[str, str] = {}
    for i in range(n_docs):
        matched = " ".join(words[: n_docs - i])
        pad = " ".join(f"filler{i}_{p}" for p in range(i * 4))
        mem[f"mem:doc-{i}"] = f"DOC{i} {matched} {pad}".strip()
    dev = sb.pick_ids("ordinary", len(gold_indices), "dev")
    qs = [
        sb.question(qid, "ordinary", query, gt_memory=[f"mem:doc-{gi}"])
        for qid, gi in zip(dev, gold_indices, strict=True)
    ]
    sb.write_bank(root, qs, memories=mem)
    return {"root": root, "qids": dev, "query": query, "memories": mem}


def _diff(old: bytes, new: bytes) -> str:
    return "".join(
        difflib.unified_diff(
            old.decode().splitlines(True), new.decode().splitlines(True), "previous", "tip", n=1
        )
    )[:3000]


def _strip_additive_080(obj: Any) -> Any:
    """Strip sibling additive 0.8.0 summary fields when comparing against PREVIOUS_TOOL."""
    if isinstance(obj, dict):
        return {
            k: _strip_additive_080(v)
            for k, v in obj.items()
            if k not in ("by_source", "query_shape")
        }
    if isinstance(obj, list):
        return [_strip_additive_080(x) for x in obj]
    return obj


# ==========================================================================
# 1. Wire format, defaults, disabled unchanged, and rerank timing
# ==========================================================================


def test_scenario_llamacpp_jina_wire_format_and_default_model(tmp_path, stub):
    """rerank-http-v1.md §1, §2.1, §2.3, §8 (RR-1/RR-3): Jina body
    {model, query, documents, top_n=len(batch)} POSTed to endpoint verbatim,
    default example model ``bge-reranker-v2-m3-Q8_0`` sent verbatim."""
    s = stub(jina_keyword("teapot"))
    b = single_hit_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url("/v1/rerank"))],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert len(s.log) == 1, s.log
    req = s.log[0]
    assert req["method"] == "POST", req
    assert req["path"] == "/v1/rerank", req["path"]
    assert req["headers"].get("content-type", "").split(";")[0].strip() == "application/json"
    docs = req["body"]["documents"]
    assert len(docs) == 3, docs
    assert req["body"] == {
        "model": DEFAULT_MODEL,
        "query": "amber kettle balcony",
        "documents": docs,
        "top_n": 3,
    }, req["body"]
    rows = {(r["arm"], r["id"]): r for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["qid"])]["hit_at_10"] == 0
    assert rows[("rr", b["qid"])]["hit_at_10"] == 1


def test_endpoint_path_used_verbatim(tmp_path, stub):
    """rerank-http-v1.md §1.6: configured URL is the request address verbatim."""
    s = stub(jina_keyword("teapot"))
    b = single_hit_bank(tmp_path / "bank")
    proc, _ = run_cli(
        tmp_path, b["root"], [rr_arm("rr", s.url("/deep/custom/rank?tag=7"))]
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert [r["path"] for r in s.log] == ["/deep/custom/rank?tag=7"], [r["path"] for r in s.log]


def test_cli_manifest_same_for_omitted_and_explicit_llamacpp_backend(tmp_path, stub):
    """eval-tool-v1.md §2 rerank_backend (EVT-1); rerank-http-v1 §1.3, §5.1:
    omitting backend defaults to llama.cpp, normalized block in manifest.json
    writes backend explicitly and matches explicit ``backend='llama.cpp'``."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    explicit = rr_arm("rr", s.url())
    assert explicit["rerank_backend"]["backend"] == "llama.cpp"
    omitted = rr_arm("rr", s.url())
    del omitted["rerank_backend"]["backend"]

    p1, o1 = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), omitted],
        out="omitted",
        extra=["--k", "1"],
    )
    n1 = len(s.log)
    p2, o2 = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), explicit],
        out="explicit",
        extra=["--k", "1"],
    )
    assert p1.returncode == p2.returncode == 0, (p1.stderr, p2.stderr)

    m1_bytes, m2_bytes = (o1 / "manifest.json").read_bytes(), (o2 / "manifest.json").read_bytes()
    assert m1_bytes == m2_bytes, _diff(m2_bytes, m1_bytes)
    marms = {a["name"]: a for a in json.loads(m1_bytes)["arms"]}
    assert marms["base"]["rerank"] is False and "rerank_backend" not in marms["base"]
    assert marms["rr"]["rerank"] is True
    assert_manifest_rb(
        marms["rr"]["rerank_backend"],
        {
            "endpoint": s.url(),
            "backend": "llama.cpp",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 5.0,
            "batch_size": 20,
            "candidates": 20,
        },
    )
    assert n1 == 2 and len(s.log) == 4, (n1, len(s.log))
    assert all(set(r["body"]) == {"model", "query", "documents", "top_n"} for r in s.log)
    assert [r["path"] for r in s.log[:n1]] == [r["path"] for r in s.log[n1:]]
    s1 = sb.strip_timing(json.loads((o1 / "summary.json").read_text()))
    s2 = sb.strip_timing(json.loads((o2 / "summary.json").read_text()))
    assert s1 == s2, (s1, s2)


def test_scenario_explicit_tei_wire_format_and_echo_ignored(tmp_path, stub):
    """rerank-http-v1.md §2.1.5, §2.2, §6.4: explicit TEI sends exactly
    {query, texts} (no model/documents/top_n), maps bare list by index, and
    ignores optional echoed ``text``."""

    def reply(body, path, nth):
        assert set(body) == {"query", "texts"}, body
        # Swap echoed texts deliberately while ranking the 'teapot' doc highest by index
        rows = [
            {
                "index": i,
                "score": 0.9 if "teapot" in txt else 0.1,
                "text": "ECHOED_SECRET_WRONG_TEXT",
            }
            for i, txt in enumerate(body["texts"])
        ]
        rows.reverse()
        return 200, rows, 0

    s = stub(reply)
    b = single_hit_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url("/rerank"), backend="tei")],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert len(s.log) == 1, s.log
    req = s.log[0]
    assert req["method"] == "POST" and req["path"] == "/rerank", req
    assert req["headers"].get("content-type", "").split(";")[0].strip() == "application/json"
    assert req["body"] == {"query": "amber kettle balcony", "texts": req["body"]["texts"]}
    assert len(req["body"]["texts"]) == 3
    rows = {(r["arm"], r["id"]): r for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["qid"])]["hit_at_10"] == 0
    assert rows[("rr", b["qid"])]["hit_at_10"] == 1
    for p in out.iterdir():
        if p.is_file():
            assert "ECHOED_SECRET_WRONG_TEXT" not in p.read_text()


@pytest.fixture(scope="module")
def prev_tree(tmp_path_factory):
    return sb.export_ref(sb.PREVIOUS_TOOL, tmp_path_factory.mktemp("prev-tool"))


@pytest.fixture(scope="module")
def tip_tree(tmp_path_factory):
    """The ref under test exported the same way as the previous tool, so both trees lack
    ``.git`` (the kernel manifest records git_commit/git_branch of the source tree)."""
    return sb.export_ref("HEAD", tmp_path_factory.mktemp("tip-tool"))


@pytest.mark.parametrize("backend", ["lexical", "kernel"])
@pytest.mark.parametrize("variant", ["rerank_false", "rerank_missing"])
def test_scenario_disabled_unchanged_vs_previous_tool(
    tmp_path, stub, prev_tree, tip_tree, backend, variant
):
    """rerank-http-v1.md §1.1, §7.1; eval-tool-v1.md §5 (timing may differ), §7.
    Rerank off (key false or missing): zero HTTP requests even with proxy env
    set, and manifest.json, items.jsonl, summary.json and stdout (timing
    stripped) match the previous tool version."""
    trap = stub(lambda body, path, nth: (500, b"{}", 0))
    proxy_env = {
        v: trap.url("")
        for v in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        )
    }
    bank = sb.default_bank(tmp_path / "bank")
    new_arms = [
        arm("base"),
        arm("wide", bm25s=True, fusion="rrf", weights={"memory": 2, "bm25s": 1}),
    ]
    for a in new_arms:
        if variant == "rerank_false":
            a["rerank"] = False
    old_arms = [dict(a, rerank=False) for a in new_arms]

    new_arms_path = sb.write_arms(tmp_path / "new-arms.json", new_arms)
    out_new = tmp_path / "new"
    proc = sb.run_module_at(
        tip_tree,
        "eval.tool",
        [
            "run",
            "--bank",
            str(bank["root"]),
            "--arms",
            str(new_arms_path),
            "--backend",
            backend,
            "--out",
            str(out_new),
        ],
        home=tmp_path,
        extra_env=proxy_env,
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    old_arms_path = sb.write_arms(tmp_path / "old-arms.json", old_arms)
    out_old = tmp_path / "old"
    old = sb.run_module_at(
        prev_tree,
        "eval.tool",
        [
            "run",
            "--bank",
            str(bank["root"]),
            "--arms",
            str(old_arms_path),
            "--backend",
            backend,
            "--out",
            str(out_old),
        ],
        home=tmp_path,
        extra_env=proxy_env,
    )
    assert old.returncode == 0, (old.returncode, old.stderr[-800:])
    assert trap.log == [], f"HTTP requests made with rerank off: {trap.log}"

    new_files, old_files = sb.file_bytes(out_new), sb.file_bytes(out_old)
    assert sorted(new_files) == sorted(old_files), (sorted(new_files), sorted(old_files))
    # eval-tool-v1.md §2 (Leo 2026-11-27): query_shape is a recorded arm switch,
    # default "raw".  PREVIOUS_TOOL predates the field, so the only permitted
    # manifest difference is that additive key; pin its value and compare the rest.
    nman = json.loads(new_files["manifest.json"])
    oman = json.loads(old_files["manifest.json"])
    for new_arm, old_arm in zip(nman["arms"], oman["arms"], strict=True):
        assert new_arm["name"] == old_arm["name"], (new_arm, old_arm)
        assert set(old_arm) - set(new_arm) == set(), (new_arm, old_arm)
        assert set(new_arm) - set(old_arm) <= {"query_shape"}, (new_arm, old_arm)
        if "query_shape" in new_arm:
            assert new_arm.pop("query_shape") == "raw", new_arm
    assert nman == oman, (nman, oman)
    assert new_files["items.jsonl"] == old_files["items.jsonl"], (
        "items.jsonl differs:\n" + _diff(old_files["items.jsonl"], new_files["items.jsonl"])
    )
    s_new = _strip_additive_080(sb.strip_timing(json.loads(new_files["summary.json"])))
    s_old = _strip_additive_080(sb.strip_timing(json.loads(old_files["summary.json"])))
    assert s_new == s_old, (s_new, s_old)
    assert _strip_additive_080(sb.strip_timing(json.loads(proc.stdout))) == _strip_additive_080(
        sb.strip_timing(json.loads(old.stdout))
    )
    for name, a in json.loads(new_files["summary.json"])["arms"].items():
        diag = _collect_strings(a)
        assert "reranker_error" not in diag and "reranker_invalid" not in diag, (name, a)
        t = a["timing_ms"]["rerank"]
        assert t["p50"] == 0 and t.get("p90", 0) == 0, (name, t)


@pytest.mark.parametrize(
    "arm_extra", [{"rerank": False}, {}], ids=["rerank_false", "rerank_missing"]
)
def test_rerank_timing_segment_zero_when_off(tmp_path, arm_extra):
    """eval-tool-v1.md §5: rerank segment is 0 when rerank is disabled and total
    equals the sum of all four segments."""
    b = single_hit_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [arm("a", **arm_extra)])
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    manifest = json.loads((out / "manifest.json").read_text())
    marm = {a["name"]: a for a in manifest["arms"]}["a"]
    assert marm["rerank"] is False and "rerank_backend" not in marm, marm
    t = json.loads((out / "summary.json").read_text())["arms"]["a"]["timing_ms"]
    assert t["rerank"]["p50"] == 0 and t["rerank"].get("p90", 0) == 0, t
    assert t["total"]["p50"] == pytest.approx(
        t["encode"]["p50"] + t["retrieve"]["p50"] + t["fuse"]["p50"], abs=1e-3
    ), t


def test_rerank_timing_zero_for_empty_head(tmp_path, stub):
    """eval-tool-v1.md §5: empty head -> zero HTTP requests, rerank segment is 0."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [rr_arm("a", s.url())])
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert s.log == [], s.log
    t = json.loads((out / "summary.json").read_text())["arms"]["a"]["timing_ms"]["rerank"]
    assert t["p50"] == 0 and t.get("p90", 0) == 0, t


def test_rerank_timing_measured_when_run(tmp_path, stub):
    """eval-tool-v1.md §5: an applied rerank is timed and included in total."""

    def slow_ok(body, path, nth):
        rows = [
            {"index": i, "relevance_score": 1.0 if "teapot" in d else 0.0}
            for i, d in enumerate(body["documents"])
        ]
        return 200, {"results": rows}, 0.05

    s = stub(slow_ok)
    b = single_hit_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [rr_arm("a", s.url())])
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert len(s.log) == 1, s.log
    t = json.loads((out / "summary.json").read_text())["arms"]["a"]["timing_ms"]
    assert t["rerank"]["p50"] >= 40.0, t
    assert t["total"]["p50"] == pytest.approx(
        sum(t[x]["p50"] for x in ("encode", "retrieve", "fuse", "rerank")), abs=1e-2
    ), t


# ==========================================================================
# 2. Config validation via public CLI (EVT-1, EVT-2, EVT-4/5, rerank-http-v1)
# ==========================================================================


def test_rerank_true_without_backend_block_rejected_exit_2(tmp_path, stub):
    """eval-tool-v1.md §2 (EVT-2), §8: rerank=True without rerank_backend ->
    exit 2, stderr exactly 'rerank_config_missing', zero HTTP requests."""
    trap = stub(lambda body, path, nth: (500, b"{}", 0))
    proxy_env = {v: trap.url("") for v in ("HTTP_PROXY", "http_proxy", "ALL_PROXY")}
    b = empty_bank(tmp_path / "bank")
    proc, _ = run_cli(tmp_path, b["root"], [arm("a", rerank=True)], extra_env=proxy_env)
    assert proc.returncode == 2, (proc.returncode, proc.stderr, proc.stdout[:300])
    assert proc.stderr.strip() == "rerank_config_missing", proc.stderr
    assert trap.log == [], trap.log


@pytest.mark.parametrize(
    "extra",
    [
        {"rerank": False, "rerank_backend": raw_cfg()},
        {"rerank_backend": raw_cfg()},
        {"rerank": False, "rerank_backend": None},
        {"rerank": False, "rerank_backend": {}},
    ],
    ids=["unused_when_false", "unused_when_missing", "unused_null_when_false", "unused_empty"],
)
def test_rerank_config_unused_rejected_exit_2(tmp_path, stub, extra):
    """eval-tool-v1.md §2 (EVT-2), §8: rerank false/omitted with rerank_backend ->
    exit 2, stderr exactly 'rerank_config_unused', zero HTTP requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    if isinstance(extra.get("rerank_backend"), dict) and "endpoint" in extra["rerank_backend"]:
        extra = dict(extra, rerank_backend=raw_cfg(s.url()))
    proc, _ = run_cli(tmp_path, b["root"], [arm("a", **extra)])
    assert proc.returncode == 2, (proc.returncode, proc.stderr)
    assert proc.stderr.strip() == "rerank_config_unused", proc.stderr
    assert s.log == [], s.log


@pytest.mark.parametrize(
    "ep",
    [
        " http://127.0.0.1:9/v1/rerank",
        "http://127.0.0.1:9/v1/rerank ",
        "\thttp://127.0.0.1:9/v1/rerank",
        "http://127.0.0.1:9/v1/rerank\n",
    ],
    ids=["leading_space", "trailing_space", "leading_tab", "trailing_newline"],
)
def test_endpoint_with_surrounding_whitespace_rejected(tmp_path, stub, ep):
    """eval-tool-v1.md §2 + rerank-http-v1.md §1.6 (EVT-4/5): endpoint is
    whitespace-sensitive -> exit 2, stderr 'rerank_config_invalid:endpoint', zero requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    proc, _ = run_cli(tmp_path, b["root"], [arm("a", rerank=True, rerank_backend=raw_cfg(ep))])
    assert proc.returncode == 2, (repr(ep), proc.returncode, proc.stderr)
    assert proc.stderr.strip() == "rerank_config_invalid:endpoint", (repr(ep), proc.stderr)
    assert s.log == [], s.log


INVALID_ENDPOINTS = [
    None,
    "",
    "   ",
    8099,
    True,
    ["http://127.0.0.1:9/x"],
    "ftp://127.0.0.1:9/v1/rerank",
    "127.0.0.1:9/v1/rerank",
    "file:///v1/rerank",
    "http://rerank.example.invalid:9/v1/rerank",
    "http://10.1.2.3:9/v1/rerank",
    "http://192.168.7.7:9/v1/rerank",
    "http://0.0.0.0:9/v1/rerank",
    "http://0x7f000001:9/v1/rerank",
    "http://127.1:9/v1/rerank",
    "http://::1:9/v1/rerank",
    "http://localhost.example.invalid:9/v1/rerank",
]


@pytest.mark.parametrize("ep", INVALID_ENDPOINTS, ids=[f"{ep!r}" for ep in INVALID_ENDPOINTS])
def test_invalid_or_non_loopback_endpoint_rejected_exit_2(tmp_path, stub, ep):
    """rerank-http-v1.md §1.6, §6.5, §7; eval-tool-v1.md §2, §8: invalid or
    non-loopback endpoint -> exit 2, stderr 'rerank_config_invalid:endpoint', zero requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    proc, _ = run_cli(tmp_path, b["root"], [arm("a", rerank=True, rerank_backend=raw_cfg(ep))])
    assert proc.returncode == 2, (ep, proc.returncode, proc.stderr)
    assert proc.stderr.strip() == "rerank_config_invalid:endpoint", (ep, proc.stderr)
    assert s.log == [], s.log


OTHER_INVALID_INPUTS = [
    # non-bool rerank (eval-tool-v1 §2)
    ("rerank_str", {"rerank": "true"}, ("true",)),
    ("rerank_int1", {"rerank": 1}, ()),
    ("rerank_int0", {"rerank": 0}, ()),
    ("rerank_null", {"rerank": None}, ()),
    ("rerank_empty", {"rerank": ""}, ()),
    # non-mapping / empty rerank_backend
    ("rb_list", {"rerank": True, "rerank_backend": []}, ()),
    ("rb_str", {"rerank": True, "rerank_backend": "http://127.0.0.1:9/v1/rerank"}, ("127.0.0.1",)),
    ("rb_null", {"rerank": True, "rerank_backend": None}, ()),
    ("rb_int", {"rerank": True, "rerank_backend": 3}, ()),
    ("rb_bool", {"rerank": True, "rerank_backend": True}, ()),
    ("rb_empty", {"rerank": True, "rerank_backend": {}}, ()),
    # missing required keys inside rerank_backend
    (
        "missing_endpoint",
        {"rerank": True, "rerank_backend": {k: v for k, v in raw_cfg().items() if k != "endpoint"}},
        (),
    ),
    # bad backend (rerank-http-v1 §1.4: exact 'llama.cpp' or 'tei')
    ("backend_empty", {"rerank": True, "rerank_backend": raw_cfg(backend="")}, ()),
    ("backend_spaces", {"rerank": True, "rerank_backend": raw_cfg(backend="   ")}, ()),
    ("backend_int", {"rerank": True, "rerank_backend": raw_cfg(backend=1)}, ()),
    ("backend_bool", {"rerank": True, "rerank_backend": raw_cfg(backend=True)}, ()),
    (
        "backend_upper_llama",
        {"rerank": True, "rerank_backend": raw_cfg(backend="LLAMA.CPP")},
        ("LLAMA.CPP",),
    ),
    ("backend_case_tei", {"rerank": True, "rerank_backend": raw_cfg(backend="Tei")}, ("Tei",)),
    ("backend_lead_space", {"rerank": True, "rerank_backend": raw_cfg(backend=" tei")}, ()),
    ("backend_trail_space", {"rerank": True, "rerank_backend": raw_cfg(backend="tei ")}, ()),
    ("backend_jina", {"rerank": True, "rerank_backend": raw_cfg(backend="jina")}, ("jina",)),
    (
        "backend_llamacpp",
        {"rerank": True, "rerank_backend": raw_cfg(backend="llamacpp")},
        ("llamacpp",),
    ),
    # bad batch_size (rerank-http-v1 §5.1: int 1..32, bool excluded)
    ("batch_none", {"rerank": True, "rerank_backend": raw_cfg(batch_size=None)}, ()),
    ("batch_empty", {"rerank": True, "rerank_backend": raw_cfg(batch_size="")}, ()),
    ("batch_str", {"rerank": True, "rerank_backend": raw_cfg(batch_size="20")}, ("20",)),
    ("batch_bool_true", {"rerank": True, "rerank_backend": raw_cfg(batch_size=True)}, ()),
    ("batch_bool_false", {"rerank": True, "rerank_backend": raw_cfg(batch_size=False)}, ()),
    ("batch_0", {"rerank": True, "rerank_backend": raw_cfg(batch_size=0)}, ()),
    ("batch_33", {"rerank": True, "rerank_backend": raw_cfg(batch_size=33)}, ("33",)),
    ("batch_float", {"rerank": True, "rerank_backend": raw_cfg(batch_size=20.0)}, ("20.0",)),
    ("batch_neg", {"rerank": True, "rerank_backend": raw_cfg(batch_size=-1)}, ("-1",)),
    # bad model
    ("model_none", {"rerank": True, "rerank_backend": raw_cfg(model=None)}, ()),
    ("model_empty", {"rerank": True, "rerank_backend": raw_cfg(model="")}, ()),
    ("model_spaces", {"rerank": True, "rerank_backend": raw_cfg(model="   ")}, ()),
    ("model_int", {"rerank": True, "rerank_backend": raw_cfg(model=3)}, ()),
    ("model_bool", {"rerank": True, "rerank_backend": raw_cfg(model=True)}, ()),
    (
        "model_list",
        {"rerank": True, "rerank_backend": raw_cfg(model=["SECRETMODEL"])},
        ("SECRETMODEL",),
    ),
    # bad timeout_seconds (rerank-http-v1 §2.1.3: bounded positive finite)
    ("timeout_none", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=None)}, ()),
    ("timeout_empty", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds="")}, ()),
    ("timeout_str", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds="5")}, ()),
    ("timeout_bool_true", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=True)}, ()),
    ("timeout_bool_false", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=False)}, ()),
    ("timeout_0", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=0)}, ()),
    ("timeout_0_0", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=0.0)}, ()),
    ("timeout_neg", {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=-1)}, ()),
    (
        "timeout_inf",
        {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=math.inf)},
        ("Infinity",),
    ),
    (
        "timeout_ninf",
        {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=-math.inf)},
        ("Infinity",),
    ),
    (
        "timeout_nan",
        {"rerank": True, "rerank_backend": raw_cfg(timeout_seconds=math.nan)},
        ("NaN",),
    ),
]


@pytest.mark.parametrize(
    "label,extra,forbidden",
    OTHER_INVALID_INPUTS,
    ids=[c[0] for c in OTHER_INVALID_INPUTS],
)
def test_cli_rejects_other_invalid_rerank_inputs_exit_2(
    tmp_path, stub, label, extra, forbidden
):
    """eval-tool-v1.md §2, §8; rerank-http-v1.md §1.4, §2.1.3, §5.1: invalid
    rerank arm inputs exit 2 with sanitized stderr reason code and zero HTTP requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    arm_cfg = arm("a", **extra)
    if isinstance(arm_cfg.get("rerank_backend"), dict) and "endpoint" in arm_cfg["rerank_backend"]:
        arm_cfg["rerank_backend"] = dict(arm_cfg["rerank_backend"], endpoint=s.url())
    proc, _ = run_cli(tmp_path, b["root"], [arm("base", rerank=False), arm_cfg])
    assert proc.returncode == 2, (label, proc.returncode, proc.stderr, proc.stdout[:300])
    assert_sanitized_stderr(proc.stderr, forbidden=forbidden)
    assert s.log == [], (label, s.log)


def test_candidates_missing_rejected_exit_2(tmp_path, stub):
    """eval-tool-v1.md §2 (A1 HOLD-1), §8: omitting 'candidates' from
    rerank_backend exits 2 with stderr 'rerank_config_missing:candidates' and
    zero HTTP requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    cfg = raw_cfg(s.url())
    del cfg["candidates"]
    proc, _ = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), arm("rr", rerank=True, rerank_backend=cfg)],
    )
    assert proc.returncode == 2, (
        f"missing candidates: rc={proc.returncode} "
        f"stderr={proc.stderr!r} stdout={proc.stdout[:300]!r}"
    )
    code = assert_sanitized_stderr(proc.stderr)
    assert code == "rerank_config_missing:candidates", (
        f"unexpected reason code: got={code!r} want='rerank_config_missing:candidates'"
    )
    assert s.log == [], f"expected zero HTTP requests, got {s.log}"


INVALID_CANDIDATES_CASES = [
    pytest.param("none", None, (), id="none"),
    pytest.param("zero", 0, (), id="zero"),
    pytest.param("neg_1", -1, (), id="neg_1"),
    pytest.param("neg_100", -100, ("-100",), id="neg_100"),
    pytest.param("bool_true", True, (), id="bool_true"),
    pytest.param("bool_false", False, (), id="bool_false"),
    pytest.param("float_1_0", 1.0, ("1.0",), id="float_1_0"),
    pytest.param("float_2_5", 2.5, ("2.5",), id="float_2_5"),
    pytest.param("str_empty", "", (), id="str_empty"),
    pytest.param("str_spaces", "   ", (), id="str_spaces"),
    pytest.param("str_20", "20", ("20",), id="str_20"),
    pytest.param("str_twenty", "twenty", ("twenty",), id="str_twenty"),
    pytest.param("list_empty", [], (), id="list_empty"),
    pytest.param("dict_empty", {}, (), id="dict_empty"),
]


@pytest.mark.parametrize("label,value,forbidden", INVALID_CANDIDATES_CASES)
def test_candidates_invalid_rejected_exit_2(tmp_path, stub, label, value, forbidden):
    """eval-tool-v1.md §2 (A1 HOLD-1), §8: non-positive or wrong-type
    candidates exits 2 with stderr 'rerank_config_invalid:candidates' and zero
    HTTP requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    proc, _ = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url(), candidates=value)],
    )
    assert proc.returncode == 2, (
        f"[{label}] value={value!r}: rc={proc.returncode} "
        f"stderr={proc.stderr!r} stdout={proc.stdout[:300]!r}"
    )
    code = assert_sanitized_stderr(proc.stderr, forbidden=forbidden)
    assert code == "rerank_config_invalid:candidates", (
        f"[{label}] value={value!r}: got={code!r} want='rerank_config_invalid:candidates'"
    )
    assert s.log == [], f"[{label}] expected zero HTTP requests, got {s.log}"


NONFINITE_JSON_CASES = [
    pytest.param("NaN", id="nan"),
    pytest.param("Infinity", id="pos_inf"),
    pytest.param("-Infinity", id="neg_inf"),
]


@pytest.mark.parametrize("token", NONFINITE_JSON_CASES)
def test_nonstandard_json_constant_rejected_config_invalid_json(tmp_path, stub, token):
    """eval-tool-v1.md §2 (A1r2-I3), §8: the arms file must be strict RFC 8259
    JSON; ``NaN``/``Infinity``/``-Infinity`` reject the whole file before any
    field validation -> exit 2, stderr exactly ``config_invalid_json``, zero
    HTTP requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    arms = [arm("base", rerank=False), rr_arm("rr", s.url(), candidates="__NONFINITE__")]
    text = json.dumps(arms)
    needle = '"__NONFINITE__"'
    assert needle in text, text
    arms_path = tmp_path / "arms-nonfinite.json"
    arms_path.write_text(text.replace(needle, token) + "\n", encoding="utf-8")
    out = tmp_path / "out"
    proc = sb.run_module(
        "eval.tool",
        [
            "run", "--bank", str(b["root"]), "--arms", str(arms_path),
            "--backend", "lexical", "--out", str(out),
        ],
        home=tmp_path,
    )
    assert proc.returncode == 2, (token, proc.returncode, proc.stderr[-400:])
    assert proc.stderr.strip() == "config_invalid_json", (token, proc.stderr)
    assert s.log == [], (token, s.log)


VALID_BOUNDARY_CASES = [
    ("endpoint", "http://127.0.0.1:9/v1/rerank"),
    ("endpoint", "https://127.0.0.1:9/rerank"),
    ("endpoint", "http://127.9.8.7:9/v1/rerank"),
    ("endpoint", "http://localhost:9/v1/rerank"),
    ("endpoint", "http://[::1]:9/v1/rerank"),
    ("backend", "llama.cpp"),
    ("backend", "tei"),
    ("model", "custom-rerank-tag"),
    ("timeout_seconds", 0.001),
    ("timeout_seconds", 1),
    ("timeout_seconds", 60),
    ("batch_size", 1),
    ("batch_size", 20),
    ("batch_size", 32),
]


@pytest.mark.parametrize(
    "key,value", VALID_BOUNDARY_CASES, ids=[f"{k}={v!r}" for k, v in VALID_BOUNDARY_CASES]
)
def test_valid_boundary_value_per_key_in_manifest(tmp_path, key, value):
    """rerank-http-v1.md §1.4, §1.6, §5.1, §8; eval-tool-v1.md §2: valid
    boundary values succeed and appear normalized in manifest.json."""
    b = empty_bank(tmp_path / "bank")
    cfg = raw_cfg(**{key: value})
    proc, out = run_cli(tmp_path, b["root"], [arm("a", rerank=True, rerank_backend=cfg)])
    assert proc.returncode == 0, (key, value, proc.returncode, proc.stderr)
    manifest = json.loads((out / "manifest.json").read_text())
    marm = {a["name"]: a for a in manifest["arms"]}["a"]
    want = float(value) if key == "timeout_seconds" else value
    assert marm["rerank"] is True
    assert marm["rerank_backend"][key] == want, (key, marm["rerank_backend"])


VALID_CANDIDATES_CASES = [
    pytest.param(1, id="1"),
    pytest.param(5, id="5"),
    pytest.param(20, id="20"),
    pytest.param(100, id="100"),
    pytest.param(10**9, id="1e9"),
    pytest.param(10**18, id="1e18"),
]


@pytest.mark.parametrize("value", VALID_CANDIDATES_CASES)
def test_candidates_valid_positive_int_in_manifest(tmp_path, stub, value):
    """eval-tool-v1.md §2 (A1 HOLD-1): valid positive integer candidates
    (including huge integers) succeed and appear verbatim as int in
    manifest.json."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url(), candidates=value)],
    )
    assert proc.returncode == 0, (
        f"value={value!r}: rc={proc.returncode} "
        f"stderr={proc.stderr!r} stdout={proc.stdout[:300]!r}"
    )
    manifest = json.loads((out / "manifest.json").read_text())
    marm = {a["name"]: a for a in manifest["arms"]}["rr"]
    assert marm["rerank"] is True, marm
    rb = marm["rerank_backend"]
    got = rb.get("candidates")
    assert type(got) is int, (
        f"expected int for candidates, got {type(got).__name__}: {got!r} in {rb}"
    )
    assert got == value, f"manifest candidates mismatch: got={got!r} want={value!r} rb={rb}"
    assert_manifest_rb(
        rb,
        {
            "endpoint": s.url(),
            "backend": "llama.cpp",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 5.0,
            "batch_size": 20,
            "candidates": value,
        },
    )
    assert s.log == [], f"expected zero HTTP requests on empty bank, got {s.log}"


# ==========================================================================
# 3. Ordering, batching, empty head (via public CLI)
# ==========================================================================


def test_cli_k_smaller_than_head_sorts_before_truncating(tmp_path, stub):
    """rerank-http-v1.md §4.2: cutting to k happens after sorting the entire head."""
    s = stub(jina_by_tag({"DOC4": 0.9, "DOC3": 0.8}))
    b = ranked_bank(tmp_path / "bank", 5, gold_indices=[4])
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url())],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["qids"][0])] == 0
    assert rows[("rr", b["qids"][0])] == 1


def test_candidates_head_bound_and_tail_conservation(tmp_path, stub):
    """eval-tool-v1.md §2 + rerank-http-v1.md §4.2, §4.4, §7.3, §7.10:
    candidates=4 on a 7-doc bank sends only DOC0..DOC3 (zero mem:doc- IDs) to
    the stub, reorders the 4-doc head under --k 1/3/4, and conserves tail DOC4
    at rank 5 under --k 5."""
    scores = {
        "DOC0": 0.1,
        "DOC1": 0.5,
        "DOC2": 0.7,
        "DOC3": 0.9,
        "DOC4": 1.0,
        "DOC5": 1.0,
        "DOC6": 1.0,
    }
    s = stub(jina_by_tag(scores, reverse=True))
    b = ranked_bank(tmp_path / "bank", 7, gold_indices=[3, 2, 1, 0, 4])
    arms = [arm("base", rerank=False), rr_arm("rr", s.url(), candidates=4)]
    expected_hits = {
        1: {"base": [0, 0, 0, 1, 0], "rr": [1, 0, 0, 0, 0]},
        3: {"base": [0, 1, 1, 1, 0], "rr": [1, 1, 1, 0, 0]},
        4: {"base": [1, 1, 1, 1, 0], "rr": [1, 1, 1, 1, 0]},
        5: {"base": [1, 1, 1, 1, 1], "rr": [1, 1, 1, 1, 1]},
    }
    seen_so_far = 0
    for k, want in expected_hits.items():
        proc, out = run_cli(tmp_path, b["root"], arms, out=f"k{k}", extra=["--k", str(k)])
        assert proc.returncode == 0, (
            f"k={k}: rc={proc.returncode} stderr={proc.stderr!r} stdout={proc.stdout[:300]!r}"
        )
        new_reqs = s.log[seen_so_far:]
        seen_so_far = len(s.log)
        assert len(new_reqs) == len(b["qids"]), (
            f"k={k}: expected {len(b['qids'])} stub requests, got {len(new_reqs)}: {new_reqs}"
        )
        for idx, req in enumerate(new_reqs):
            docs = req["body"]["documents"]
            tags = [d.split()[0] for d in docs]
            assert len(docs) == 4, f"k={k} req={idx}: len(docs)={len(docs)} docs={docs}"
            assert req["body"]["top_n"] == 4, f"k={k} req={idx}: body={req['body']}"
            assert tags == ["DOC0", "DOC1", "DOC2", "DOC3"], (
                f"k={k} req={idx}: expected DOC0..DOC3, got {tags}"
            )
            assert all("mem:doc-" not in d for d in docs), (
                f"k={k} req={idx}: document ID leaked in docs={docs}"
            )
        manifest = json.loads((out / "manifest.json").read_text())
        marm = {a["name"]: a for a in manifest["arms"]}["rr"]
        rb = marm["rerank_backend"]
        assert type(rb.get("candidates")) is int and rb.get("candidates") == 4, (
            f"k={k}: unexpected manifest candidates in {rb}"
        )
        hits = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
        for arm_name, want_list in want.items():
            got_list = [hits[(arm_name, qid)] for qid in b["qids"]]
            assert got_list == want_list, (
                f"k={k} arm={arm_name}: got={got_list} want={want_list} "
                f"qids={b['qids']} hits={hits}"
            )


@pytest.mark.parametrize("backend", ["llama.cpp", "tei"])
def test_out_of_order_rows_mapped_by_index(tmp_path, stub, backend):
    """rerank-http-v1.md §2.2, §2.3, §4.1, §7.3: reversed response rows map by
    ``index``, not array position."""
    scores = {"DOC0": 0.2, "DOC1": 0.1, "DOC2": 0.8, "DOC3": 0.1}
    reply = (
        jina_by_tag(scores, reverse=True)
        if backend == "llama.cpp"
        else tei_by_tag(scores, reverse=True)
    )
    s = stub(reply)
    b = ranked_bank(tmp_path / "bank", 4, gold_indices=[2])
    ep = s.url("/v1/rerank") if backend == "llama.cpp" else s.url("/rerank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", ep, backend=backend)],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (backend, proc.returncode, proc.stderr)
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["qids"][0])] == 0
    assert rows[("rr", b["qids"][0])] == 1


@pytest.mark.parametrize("batch_size", [2, 4, 20])
def test_ties_are_stable_within_and_across_batches(tmp_path, stub, batch_size):
    """rerank-http-v1.md §4.2, §5.5, §7.4, §7.9: equal scores keep original
    input order both within a batch and across batches."""
    scores = {"DOC0": 0.5, "DOC1": 0.9, "DOC2": 0.5, "DOC3": 0.9, "DOC4": 0.5, "DOC5": 0.1}
    s = stub(jina_by_tag(scores))
    # q0: DOC1 (first 0.9 -> rank 1); q1: DOC3 (second 0.9 -> rank 2)
    b = ranked_bank(tmp_path / "bank", 6, gold_indices=[1, 3])
    arms = [arm("base", rerank=False), rr_arm("rr", s.url(), batch_size=batch_size)]

    p1, o1 = run_cli(tmp_path, b["root"], arms, out="k1", extra=["--k", "1"])
    p2, o2 = run_cli(tmp_path, b["root"], arms, out="k2", extra=["--k", "2"])
    assert p1.returncode == p2.returncode == 0, (p1.stderr, p2.stderr)

    h1 = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(o1 / "items.jsonl")}
    h2 = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(o2 / "items.jsonl")}
    assert h1[("rr", b["qids"][0])] == 1, (batch_size, "DOC1 did not stay rank 1 over tied DOC3")
    assert h1[("rr", b["qids"][1])] == 0, (batch_size, "DOC3 wrongly overtook tied DOC1")
    assert h2[("rr", b["qids"][1])] == 1, (batch_size, "DOC3 not rank 2")


def test_all_equal_scores_keep_order_and_do_not_filter(tmp_path, stub):
    """rerank-http-v1.md §4.2, §4.3: equal 0.0 scores preserve original order
    and never act as a threshold to drop candidates."""
    s = stub(jina_by_tag({}))  # every score 0.0
    b = ranked_bank(tmp_path / "bank", 5, gold_indices=[0, 4])
    arms = [arm("base", rerank=False), rr_arm("rr", s.url(), batch_size=2)]

    p1, o1 = run_cli(tmp_path, b["root"], arms, out="k1", extra=["--k", "1"])
    p4, o4 = run_cli(tmp_path, b["root"], arms, out="k4", extra=["--k", "4"])
    p5, o5 = run_cli(tmp_path, b["root"], arms, out="k5", extra=["--k", "5"])
    assert p1.returncode == p4.returncode == p5.returncode == 0

    h1 = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(o1 / "items.jsonl")}
    h4 = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(o4 / "items.jsonl")}
    h5 = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(o5 / "items.jsonl")}
    assert h1[("rr", b["qids"][0])] == 1
    assert h4[("rr", b["qids"][1])] == 0
    assert h5[("rr", b["qids"][1])] == 1


@pytest.mark.parametrize("backend", ["llama.cpp", "tei"])
def test_batching_local_indices_and_top_n(tmp_path, stub, backend):
    """rerank-http-v1.md §2.1.1, §2.1.4, §5.2, §5.3: consecutive batches of
    ``batch_size``, local indices from 0, Jina ``top_n == len(batch)``, TEI no ``top_n``."""
    scores = {f"DOC{i}": float(i) / 10 for i in range(7)}
    reply = jina_by_tag(scores) if backend == "llama.cpp" else tei_by_tag(scores)
    s = stub(reply)
    b = ranked_bank(tmp_path / "bank", 7, gold_indices=[6])
    ep = s.url("/v1/rerank") if backend == "llama.cpp" else s.url("/rerank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", ep, backend=backend, batch_size=3)],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (backend, proc.returncode, proc.stderr)
    key = "documents" if backend == "llama.cpp" else "texts"
    lengths = [len(r["body"][key]) for r in s.log]
    assert lengths == [3, 3, 1], (backend, lengths)
    flat_tags = [doc.split()[0] for r in s.log for doc in r["body"][key]]
    assert flat_tags == [f"DOC{i}" for i in range(7)], flat_tags
    for r in s.log:
        if backend == "llama.cpp":
            assert set(r["body"]) == {"model", "query", "documents", "top_n"}, r["body"]
            assert r["body"]["top_n"] == len(r["body"]["documents"]), r["body"]
        else:
            assert set(r["body"]) == {"query", "texts"}, r["body"]
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["qids"][0])] == 0
    assert rows[("rr", b["qids"][0])] == 1


def test_default_batch_size_20(tmp_path, stub):
    """rerank-http-v1.md §5.1, §7.9: omitting batch_size defaults to 20
    (20 docs go in one batch [20] with manifest batch_size=20, while
    batch_size=19 splits the same 20 docs into [19, 1] and still maps
    batch 1's item to rank 1)."""
    s20 = stub(jina_keyword("targetteapot"))
    s19 = stub(jina_keyword("targetteapot"))
    dev = sb.pick_ids("ordinary", 1, "dev")
    qs = [sb.question(dev[0], "ordinary", "copper kettle lantern", gt_memory=["mem:gold-last"])]
    mem = {
        f"mem:decoy-{i:02d}": f"copper kettle lantern copper kettle lantern decoy{i:02d}"
        for i in range(19)
    }
    pad = " ".join(f"pad{p}" for p in range(30))
    mem["mem:gold-last"] = f"copper kettle {pad} targetteapot"
    sb.write_bank(tmp_path / "bank", qs, memories=mem)

    cfg20 = raw_cfg(s20.url())
    cfg19 = raw_cfg(s19.url(), batch_size=19)
    proc, out = run_cli(
        tmp_path,
        tmp_path / "bank",
        [
            arm("base", rerank=False),
            arm("rr20", rerank=True, rerank_backend=cfg20),
            arm("rr19", rerank=True, rerank_backend=cfg19),
        ],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert [len(r["body"]["documents"]) for r in s20.log] == [20]
    assert [r["body"]["top_n"] for r in s20.log] == [20]
    assert [len(r["body"]["documents"]) for r in s19.log] == [19, 1]
    assert [r["body"]["top_n"] for r in s19.log] == [19, 1]
    manifest = json.loads((out / "manifest.json").read_text())
    marms = {a["name"]: a for a in manifest["arms"]}
    assert marms["rr20"]["rerank_backend"]["batch_size"] == 20
    assert marms["rr19"]["rerank_backend"]["batch_size"] == 19
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", dev[0])] == 0
    assert rows[("rr20", dev[0])] == 1
    assert rows[("rr19", dev[0])] == 1


def test_empty_head_zero_requests(tmp_path, stub):
    """rerank-http-v1.md §2.1.3, §4.5, §7.1: empty candidate head sends zero requests."""
    s = stub(jina_by_tag({}))
    b = empty_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [rr_arm("rr", s.url())])
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert s.log == [], s.log
    rows = sb.read_jsonl(out / "items.jsonl")
    assert len(rows) == 1 and rows[0]["hit_at_10"] == 0, rows


# ==========================================================================
# 4. Failure classes (rerank-http-v1 §3, §5.4, §6, §7.5-7.8)
# ==========================================================================


def _rows(n: int, key: str = "relevance_score") -> list[dict[str, Any]]:
    return [{"index": i, key: 0.5} for i in range(n)]


JINA_INVALID: list[tuple[str, Callable[[int], Any]]] = [
    ("top_level_list", lambda n: _rows(n)),
    ("top_level_string", lambda n: "ok"),
    ("top_level_null", lambda n: None),
    ("results_not_list", lambda n: {"results": {str(i): 0.5 for i in range(n)}}),
    ("results_missing", lambda n: {"data": _rows(n)}),
    ("row_not_object", lambda n: {"results": [0.5] * n}),
    (
        "index_bool",
        lambda n: {
            "results": [
                {"index": False, "relevance_score": 0.5},
                {"index": True, "relevance_score": 0.4},
                {"index": 2, "relevance_score": 0.3},
            ]
        },
    ),
    (
        "index_string",
        lambda n: {"results": [{"index": str(i), "relevance_score": 0.5} for i in range(n)]},
    ),
    (
        "index_float",
        lambda n: {"results": [{"index": float(i), "relevance_score": 0.5} for i in range(n)]},
    ),
    ("index_null", lambda n: {"results": [{"index": None, "relevance_score": 0.5}] + _rows(n)[1:]}),
    ("index_missing", lambda n: {"results": [{"relevance_score": 0.5}] + _rows(n)[1:]}),
    (
        "index_negative",
        lambda n: {"results": [{"index": -1, "relevance_score": 0.5}] + _rows(n)[1:]},
    ),
    (
        "index_out_of_range",
        lambda n: {"results": _rows(n)[:-1] + [{"index": n, "relevance_score": 0.5}]},
    ),
    (
        "index_duplicate",
        lambda n: {"results": _rows(n)[:-1] + [{"index": 0, "relevance_score": 0.5}]},
    ),
    ("rows_fewer", lambda n: {"results": _rows(n)[:-1]}),
    ("rows_empty", lambda n: {"results": []}),
    ("rows_extra", lambda n: {"results": _rows(n) + [{"index": 0, "relevance_score": 0.1}]}),
    ("score_bool", lambda n: {"results": [dict(r, relevance_score=True) for r in _rows(n)]}),
    ("score_string", lambda n: {"results": [dict(r, relevance_score="0.5") for r in _rows(n)]}),
    ("score_null", lambda n: {"results": [dict(r, relevance_score=None) for r in _rows(n)]}),
    ("score_missing", lambda n: {"results": [{"index": i} for i in range(n)]}),
    ("score_tei_key", lambda n: {"results": _rows(n, "score")}),
    (
        "score_nan",
        lambda n: (
            b'{"results":[{"index":0,"relevance_score":NaN},'
            b'{"index":1,"relevance_score":0.1},{"index":2,"relevance_score":0.2}]}'
        ),
    ),
    (
        "score_inf",
        lambda n: (
            b'{"results":[{"index":0,"relevance_score":Infinity},'
            b'{"index":1,"relevance_score":0.1},{"index":2,"relevance_score":0.2}]}'
        ),
    ),
    (
        "score_neg_inf",
        lambda n: (
            b'{"results":[{"index":0,"relevance_score":-Infinity},'
            b'{"index":1,"relevance_score":0.1},{"index":2,"relevance_score":0.2}]}'
        ),
    ),
    (
        "mixed_valid_invalid_rows",
        lambda n: {
            "results": [
                {"index": 0, "relevance_score": 0.1},
                {"index": 1, "relevance_score": "x"},
                {"index": 2, "relevance_score": 0.9},
            ]
        },
    ),
]

TEI_INVALID: list[tuple[str, Callable[[int], Any]]] = [
    ("top_level_object", lambda n: {"results": _rows(n, "score")}),
    ("row_not_object", lambda n: [[i, 0.5] for i in range(n)]),
    (
        "index_bool",
        lambda n: [
            {"index": True, "score": 0.5},
            {"index": 0, "score": 0.5},
            {"index": 2, "score": 0.5},
        ],
    ),
    ("index_out_of_range", lambda n: _rows(n - 1, "score") + [{"index": n, "score": 0.5}]),
    ("index_duplicate", lambda n: _rows(n - 1, "score") + [{"index": 1, "score": 0.5}]),
    ("rows_fewer", lambda n: _rows(n - 1, "score")),
    ("score_jina_key", lambda n: _rows(n)),
    ("score_string", lambda n: [dict(r, score="1") for r in _rows(n, "score")]),
    ("score_bool", lambda n: [dict(r, score=False) for r in _rows(n, "score")]),
    (
        "score_nan",
        lambda n: b'[{"index":0,"score":NaN},{"index":1,"score":0.1},{"index":2,"score":0.2}]',
    ),
    (
        "score_inf",
        lambda n: b'[{"index":0,"score":Infinity},{"index":1,"score":0.1},{"index":2,"score":0.2}]',
    ),
]

INVALID_CASES = [("llama.cpp", n, f) for n, f in JINA_INVALID] + [
    ("tei", n, f) for n, f in TEI_INVALID
]


@pytest.mark.parametrize(
    "backend,label,make", INVALID_CASES, ids=[f"{b}-{n}" for b, n, _ in INVALID_CASES]
)
def test_invalid_response_is_reranker_invalid_original_order(tmp_path, stub, backend, label, make):
    """rerank-http-v1.md §3.1 (all checks), §3.2 (valid JSON with invalid shape),
    §7.5, §7.7: reranker_invalid recorded in summary, single pass, original order kept."""
    s = stub(lambda body, path, nth: (200, make(3), 0))
    b = pair_bank(tmp_path / "bank")
    ep = s.url("/v1/rerank") if backend == "llama.cpp" else s.url("/rerank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", ep, backend=backend)],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (label, proc.returncode, proc.stderr)
    assert len(s.log) == 2, (label, len(s.log))
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["q_keep"])] == 1 and rows[("base", b["q_move"])] == 0, (label, rows)
    assert rows[("rr", b["q_keep"])] == 1 and rows[("rr", b["q_move"])] == 0, (label, rows)
    arm_summary = json.loads((out / "summary.json").read_text())["arms"]["rr"]
    _assert_timing_non_negative(arm_summary)
    diag = _collect_strings(arm_summary)
    assert "reranker_invalid" in diag, (label, arm_summary)
    assert "reranker_error" not in diag, (label, arm_summary)


TRANSPORT_CASES = [
    ("http_204", lambda body, path, nth: (204, b"", 0)),
    ("http_201", lambda body, path, nth: (201, {"results": _rows(3)}, 0)),
    ("http_500", lambda body, path, nth: (500, {"error": "boom"}, 0)),
    ("http_503", lambda body, path, nth: (503, b"busy", 0)),
    ("http_404", lambda body, path, nth: (404, b"not here", 0)),
    ("http_400", lambda body, path, nth: (400, {"error": "bad"}, 0)),
    ("bad_json", lambda body, path, nth: (200, b"{bad json", 0)),
    ("empty_body", lambda body, path, nth: (200, b"", 0)),
    ("non_utf8", lambda body, path, nth: (200, b"\xff\xfe\x00{", 0)),
    ("truncated_json", lambda body, path, nth: (200, b'{"results":[{"index":0,', 0)),
]


@pytest.mark.parametrize("label,reply", TRANSPORT_CASES, ids=[c[0] for c in TRANSPORT_CASES])
def test_transport_and_non200_is_reranker_error_original_order(tmp_path, stub, label, reply):
    """rerank-http-v1.md §3.1.1 (200-only), §3.2, §7.6: non-200 HTTP (incl.
    201/204) and bad JSON record reranker_error and keep original order."""
    s = stub(reply)
    b = pair_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url())],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (label, proc.returncode, proc.stderr)
    assert 2 <= len(s.log) <= 4, (label, len(s.log))
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["q_keep"])] == 1 and rows[("base", b["q_move"])] == 0, (label, rows)
    assert rows[("rr", b["q_keep"])] == 1 and rows[("rr", b["q_move"])] == 0, (label, rows)
    arm_summary = json.loads((out / "summary.json").read_text())["arms"]["rr"]
    _assert_timing_non_negative(arm_summary)
    diag = _collect_strings(arm_summary)
    assert "reranker_error" in diag, (label, arm_summary)
    assert "reranker_invalid" not in diag, (label, arm_summary)


def test_connection_refused_is_reranker_error(tmp_path):
    """rerank-http-v1.md §3.2, §7.6: connection failure -> reranker_error, original order."""
    b = pair_bank(tmp_path / "bank")
    ep = f"http://127.0.0.1:{closed_port()}/v1/rerank"
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", ep)],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["q_keep"])] == 1 and rows[("base", b["q_move"])] == 0, rows
    assert rows[("rr", b["q_keep"])] == 1 and rows[("rr", b["q_move"])] == 0, rows
    arm_summary = json.loads((out / "summary.json").read_text())["arms"]["rr"]
    _assert_timing_non_negative(arm_summary)
    diag = _collect_strings(arm_summary)
    assert "reranker_error" in diag, arm_summary
    assert "reranker_invalid" not in diag, arm_summary


def test_timeout_is_reranker_error_and_bounded(tmp_path, stub):
    """rerank-http-v1.md §2.1.3, §3.2, §7.6: timeout -> reranker_error,
    original order, and timeout_seconds is honoured."""
    s = stub(lambda body, path, nth: (200, {"results": _rows(3)}, 4.0))
    b = pair_bank(tmp_path / "bank")
    t0 = time.monotonic()
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url(), timeout_seconds=0.25)],
        extra=["--k", "1"],
    )
    took = time.monotonic() - t0
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert 2 <= len(s.log) <= 4, len(s.log)
    assert took < len(s.log) * 3.0, (
        f"timeout_seconds not honoured: {took:.2f}s for {len(s.log)} reqs"
    )
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["q_keep"])] == 1 and rows[("base", b["q_move"])] == 0, rows
    assert rows[("rr", b["q_keep"])] == 1 and rows[("rr", b["q_move"])] == 0, rows
    arm_summary = json.loads((out / "summary.json").read_text())["arms"]["rr"]
    _assert_timing_non_negative(arm_summary)
    diag = _collect_strings(arm_summary)
    assert "reranker_error" in diag, arm_summary
    assert "reranker_invalid" not in diag, arm_summary


@pytest.mark.parametrize("bad", ["invalid", "error"])
@pytest.mark.parametrize("failing_batch", [0, 1, 2])
def test_partial_batch_failure_applies_nothing(tmp_path, stub, bad, failing_batch):
    """rerank-http-v1.md §3.3, §5.4, §7.7: failure in any batch discards all
    other batches and restores the entire original order."""
    scores = {f"DOC{i}": float(i) for i in range(6)}
    ok = jina_by_tag(scores)

    def reply(body, path, nth):
        first_tag = body["documents"][0].split()[0]
        batch_no = {"DOC0": 0, "DOC2": 1, "DOC4": 2}[first_tag]
        if batch_no == failing_batch:
            if bad == "invalid":
                return (
                    200,
                    {"results": [{"index": 0, "relevance_score": 1.0}] * len(body["documents"])},
                    0,
                )
            return 500, b"{}", 0
        return ok(body, path, nth)

    s = stub(reply)
    # q0: gold DOC0 (rank 1); q1: gold DOC5 (rank 6 -> jumps to rank 1 if partial applied)
    b = ranked_bank(tmp_path / "bank", 6, gold_indices=[0, 5])
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url(), batch_size=2)],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert 2 <= len(s.log) <= 12, len(s.log)
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["qids"][0])] == 1 and rows[("base", b["qids"][1])] == 0, rows
    assert rows[("rr", b["qids"][0])] == 1 and rows[("rr", b["qids"][1])] == 0, rows
    arm_summary = json.loads((out / "summary.json").read_text())["arms"]["rr"]
    _assert_timing_non_negative(arm_summary)
    diag = _collect_strings(arm_summary)
    want_code = "reranker_invalid" if bad == "invalid" else "reranker_error"
    other_code = "reranker_error" if bad == "invalid" else "reranker_invalid"
    assert want_code in diag and other_code not in diag, arm_summary


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirect_not_followed(tmp_path, stub, status):
    """rerank-http-v1.md §3.2, §6.5: 3xx redirects are reranker_error,
    original order is preserved, and the Location target is never contacted."""
    target = stub(jina_keyword("teapot"))
    s = stub(lambda body, path, nth: (status, b"{}", 0, {"Location": target.url("/elsewhere")}))
    b = pair_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url())],
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert target.log == [], f"redirect followed: {target.log}"
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    assert rows[("base", b["q_keep"])] == 1 and rows[("base", b["q_move"])] == 0, rows
    assert rows[("rr", b["q_keep"])] == 1 and rows[("rr", b["q_move"])] == 0, rows
    arm_summary = json.loads((out / "summary.json").read_text())["arms"]["rr"]
    _assert_timing_non_negative(arm_summary)
    diag = _collect_strings(arm_summary)
    assert "reranker_error" in diag and "reranker_invalid" not in diag, arm_summary


def test_errors_carry_no_text(tmp_path, stub):
    """rerank-http-v1.md §6.1-§6.3, §7.8: failures record only fixed short codes,
    never query text, document text, or HTTP response bodies."""
    secret_q = "QSECRETlantern"
    secret_d = "DSECRETharbor"
    secret_body = "BODYSECRETecho"
    dev = sb.pick_ids("ordinary", 1, "dev")
    qs = [sb.question(dev[0], "ordinary", secret_q, gt_memory=["mem:doc"])]
    mem = {"mem:doc": f"{secret_q} {secret_d}"}
    sb.write_bank(tmp_path / "bank", qs, memories=mem)

    s_err = stub(lambda body, path, nth: (500, {"error": secret_body, "q": body.get("query")}, 0))
    s_inv = stub(
        lambda body, path, nth: (
            200,
            {"results": [{"index": 0, "relevance_score": secret_body}]},
            0,
        )
    )
    s_bad = stub(lambda body, path, nth: (200, (secret_body + " not json").encode(), 0))
    arms = [
        arm("base", rerank=False),
        rr_arm("err", s_err.url()),
        rr_arm("inv", s_inv.url()),
        rr_arm("badjson", s_bad.url()),
    ]
    proc, out = run_cli(tmp_path, tmp_path / "bank", arms)
    assert proc.returncode == 0, (proc.returncode, proc.stderr)

    blobs = {p.name: p.read_text() for p in out.iterdir() if p.is_file()}
    blobs["stdout"], blobs["stderr"] = proc.stdout, proc.stderr
    for name, text in blobs.items():
        for secret in (secret_q, secret_d, secret_body):
            assert secret not in text, (name, secret)

    summary = json.loads((out / "summary.json").read_text())
    err_diag = _collect_strings(summary["arms"]["err"])
    inv_diag = _collect_strings(summary["arms"]["inv"])
    bad_diag = _collect_strings(summary["arms"]["badjson"])
    assert "reranker_error" in err_diag and "reranker_invalid" not in err_diag, (
        summary["arms"]["err"]
    )
    assert "reranker_invalid" in inv_diag and "reranker_error" not in inv_diag, (
        summary["arms"]["inv"]
    )
    assert "reranker_error" in bad_diag and "reranker_invalid" not in bad_diag, (
        summary["arms"]["badjson"]
    )


# ==========================================================================
# 5. CLI end-to-end (items / summary / manifest / privacy / held-out / proxy)
# ==========================================================================


@pytest.mark.parametrize("backend", ["lexical", "kernel"])
def test_cli_rerank_changes_hits(tmp_path, stub, backend):
    """rerank-http-v1.md §7.10: with k=1 the base arm misses and the rerank arm
    moves the gold memory to the top for both lexical and kernel backends."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url())],
        backend=backend,
        extra=["--k", "1"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    rows = {(r["arm"], r["id"]): r for r in sb.read_jsonl(out / "items.jsonl")}
    for qid in b["dev"][:2]:
        assert rows[("base", qid)]["hit_at_10"] == 0, rows[("base", qid)]
        assert rows[("rr", qid)]["hit_at_10"] == 1, rows[("rr", qid)]
    assert len(s.log) == 2, [r["body"]["query"] for r in s.log]
    for r in s.log:
        assert set(r["body"]) == {"model", "query", "documents", "top_n"}, r["body"]
        assert any("teapot" in d for d in r["body"]["documents"]), r["body"]


def test_cli_items_jsonl_key_whitelist(tmp_path, stub):
    """eval-tool-v1.md §7: items.jsonl rows for both disabled and enabled rerank
    arms must contain ONLY the contract-whitelisted 7 keys."""
    good = stub(jina_keyword("teapot"))
    bad = stub(
        lambda body, path, nth: (200, {"results": [{"index": 0, "relevance_score": "x"}]}, 0)
    )
    err = stub(lambda body, path, nth: (500, b"{}", 0))
    tei_good = stub(tei_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    arms = [
        arm("base", rerank=False),
        rr_arm("ok", good.url()),
        rr_arm("bad", bad.url()),
        rr_arm("err", err.url()),
        rr_arm("tei", tei_good.url("/rerank"), backend="tei"),
    ]
    proc, out = run_cli(tmp_path, b["root"], arms)
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    rows = sb.read_jsonl(out / "items.jsonl")
    expected_arms = {"base", "ok", "bad", "err", "tei"}
    assert rows, "items.jsonl is empty"
    assert {r["arm"] for r in rows} == expected_arms, {r["arm"] for r in rows}
    assert len(rows) == len(b["dev"]) * len(expected_arms), (len(rows), b["dev"])
    for r in rows:
        assert set(r.keys()) == CONTRACT_ITEM_KEYS, r


def test_cli_outputs_counts_manifest_privacy_and_held_out(tmp_path, stub):
    """eval-tool-v1.md §2, §5, §7; rerank-http-v1.md §1, §5.1, §6: observable
    fixed short codes via structure-agnostic summary scan, contract-derived
    manifest normalization, hit_at_10 parity/improvement, privacy, and
    dev-only held-out isolation."""
    good = stub(jina_keyword("teapot"))
    tei_good = stub(tei_keyword("teapot"))
    bad = stub(
        lambda body, path, nth: (
            200,
            {"results": [{"index": 0, "relevance_score": "BODYSECRET"}]},
            0,
        )
    )
    err = stub(
        lambda body, path, nth: (500, {"error": "BODYSECRET " + str(body.get("query"))}, 0)
    )
    slow = stub(lambda body, path, nth: (200, {"results": []}, 1.0))
    b = order_bank(tmp_path / "bank")
    arms = [
        arm("base", rerank=False),
        rr_arm("ok", good.url()),
        rr_arm("bad", bad.url()),
        rr_arm("err", err.url()),
        rr_arm("slow", slow.url(), timeout_seconds=0.2),
        rr_arm("tei", tei_good.url("/rerank"), backend="tei"),
    ]
    proc, out = run_cli(tmp_path, b["root"], arms, extra=["--k", "1"])
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])

    items = sb.read_jsonl(out / "items.jsonl")
    dev = set(b["dev"])
    arms_expected = {"base", "ok", "bad", "err", "slow", "tei"}
    assert items, "items.jsonl is empty"
    assert {r["id"] for r in items} == dev, {r["id"] for r in items}
    assert {r["arm"] for r in items} == arms_expected, {r["arm"] for r in items}
    assert len(items) == len(dev) * len(arms_expected), (len(items), dev, arms_expected)
    for r in items:
        # §7 applies to every arm, including the timeout arm 'slow'.
        assert set(r.keys()) == CONTRACT_ITEM_KEYS, r
        assert r["hit_at_10"] in (0, 1, None), r

    hits_map = {(r["arm"], r["id"]): r["hit_at_10"] for r in items}
    for qid in b["dev"][:2]:
        assert hits_map[("base", qid)] == 0
        assert hits_map[("ok", qid)] == 1
        assert hits_map[("tei", qid)] == 1
        for fb_arm in ("bad", "err", "slow"):
            assert hits_map[(fb_arm, qid)] == 0, (fb_arm, qid)

    summary = json.loads((out / "summary.json").read_text())
    manifest = json.loads((out / "manifest.json").read_text())
    for name in ("base", "ok", "bad", "err", "slow", "tei"):
        _assert_timing_non_negative(summary["arms"][name])

    for clean_arm in ("base", "ok", "tei"):
        diag = _collect_strings(summary["arms"][clean_arm])
        assert "reranker_error" not in diag and "reranker_invalid" not in diag, (
            clean_arm,
            summary["arms"][clean_arm],
        )
    bad_diag = _collect_strings(summary["arms"]["bad"])
    assert "reranker_invalid" in bad_diag and "reranker_error" not in bad_diag, bad_diag
    for err_arm in ("err", "slow"):
        err_diag = _collect_strings(summary["arms"][err_arm])
        assert "reranker_error" in err_diag and "reranker_invalid" not in err_diag, (
            err_arm,
            err_diag,
        )

    expected_manifest_rb = {
        "ok": {
            "endpoint": good.url(),
            "backend": "llama.cpp",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 5.0,
            "batch_size": 20,
            "candidates": 20,
        },
        "bad": {
            "endpoint": bad.url(),
            "backend": "llama.cpp",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 5.0,
            "batch_size": 20,
            "candidates": 20,
        },
        "err": {
            "endpoint": err.url(),
            "backend": "llama.cpp",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 5.0,
            "batch_size": 20,
            "candidates": 20,
        },
        "slow": {
            "endpoint": slow.url(),
            "backend": "llama.cpp",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 0.2,
            "batch_size": 20,
            "candidates": 20,
        },
        "tei": {
            "endpoint": tei_good.url("/rerank"),
            "backend": "tei",
            "model": DEFAULT_MODEL,
            "timeout_seconds": 5.0,
            "batch_size": 20,
            "candidates": 20,
        },
    }
    marms = {a["name"]: a for a in manifest["arms"]}
    assert "rerank_backend" not in marms["base"] and marms["base"]["rerank"] is False, marms["base"]
    for name, exp_rb in expected_manifest_rb.items():
        assert marms[name]["rerank"] is True, marms[name]
        assert_manifest_rb(marms[name]["rerank_backend"], exp_rb)
    assert json.loads(proc.stdout) == summary, "stdout differs from summary.json"

    # privacy: no query / document text / response body anywhere in outputs or stderr
    blobs = {p.name: p.read_text() for p in out.iterdir() if p.is_file()}
    blobs["stdout"], blobs["stderr"] = proc.stdout, proc.stderr
    secrets = (
        [q["query"] for q in b["questions"]]
        + list(b["memories"].values())
        + ["BODYSECRET", "teapot"]
    )
    for name, text in blobs.items():
        for secret in secrets:
            assert secret not in text, (name, secret)

    # held-out never sent in a dev run; every non-empty dev query is sent
    ho_queries = {q["query"] for q in b["questions"] if q["id"] in b["held_out"]}
    dev_queries = {q["query"] for q in b["questions"] if q["id"] in b["dev"][:2]}
    for st in (good, tei_good, bad, err, slow):
        sent = {r["body"]["query"] for r in st.log}
        assert not (sent & ho_queries), ("held-out query sent", sent & ho_queries)
        assert sent == dev_queries, sent


def test_cli_held_out_split_positive_control(tmp_path, stub):
    """eval-tool-v1.md §7: explicit --split held-out runs only the held-out query."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    proc, _ = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url())],
        extra=["--split", "held-out"],
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    ho_queries = {q["query"] for q in b["questions"] if q["id"] in b["held_out"]}
    assert {r["body"]["query"] for r in s.log} == ho_queries, [r["body"]["query"] for r in s.log]


def test_cli_proxy_env_not_used(tmp_path, stub):
    """rerank-http-v1.md: subprocess proxy vars pointing at a second loopback
    stub receive zero requests while the rerank endpoint is hit directly."""
    s = stub(jina_keyword("teapot"))
    proxy = stub(lambda body, path, nth: (200, {"results": []}, 0))
    env = {
        v: proxy.url("")
        for v in (
            "HTTP_PROXY",
            "http_proxy",
            "HTTPS_PROXY",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        )
    }
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(
        tmp_path,
        b["root"],
        [arm("base", rerank=False), rr_arm("rr", s.url())],
        extra=["--k", "1"],
        extra_env=env,
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    assert proxy.log == [], f"proxy contacted: {[(r['method'], r['path']) for r in proxy.log]}"
    assert len(s.log) == 2, len(s.log)
    rows = {(r["arm"], r["id"]): r["hit_at_10"] for r in sb.read_jsonl(out / "items.jsonl")}
    for qid in b["dev"][:2]:
        assert rows[("base", qid)] == 0 and rows[("rr", qid)] == 1, (qid, rows)


def test_cli_same_config_twice_same_manifest_and_summary(tmp_path, stub):
    """eval-tool-v1.md §5: same config run twice -> identical manifest;
    summary equal except timing."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    arms = [arm("base", rerank=False), rr_arm("rr", s.url())]
    p1, o1 = run_cli(tmp_path, b["root"], arms, out="one")
    p2, o2 = run_cli(tmp_path, b["root"], arms, out="two")
    assert p1.returncode == p2.returncode == 0, (p1.stderr, p2.stderr)
    assert (o1 / "manifest.json").read_bytes() == (o2 / "manifest.json").read_bytes()
    s1 = sb.strip_timing(json.loads((o1 / "summary.json").read_text()))
    s2 = sb.strip_timing(json.loads((o2 / "summary.json").read_text()))
    assert s1 == s2, (s1, s2)
