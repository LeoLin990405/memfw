"""Acceptance tests: eval tool 0.8.0 -- the rerank switch (grok/eval-rerank).

Written from the contracts only, black box:

* ``contracts/rerank-http-v1.md`` (wire formats §2, validation and failure
  classes §3, ordering §4, batching §5, privacy §6, fake-service list §7);
* ``contracts/rerank-v1.md`` (id conservation, original order on failure);
* OpenSpec ``changes/rerank-default-llamacpp/specs/rerank/spec.md``
  (Requirement: Default rerank backend, three scenarios);
* ``contracts/eval-tool-v1.md`` §2 (``rerank`` key), §5 (rerank timing
  segment), §7 (outputs), §8 (CLI);
* the planner's eval-tool rerank interface note (arm keys ``rerank`` /
  ``rerank_backend``, reason codes, runner steps, output fields).  Where it
  disagrees with a contract the contract wins and the test is a strict xfail.

Every HTTP call goes to a loopback stub started here (127.0.0.1, port 0).
No model, no real service; proxy variables are cleared in-process and in
every subprocess (one test deliberately points them at a second loopback stub).
"""

from __future__ import annotations

import json
import math
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

import _synthbank as sb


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
                    stub.log.append({
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "raw": raw,
                        "body": body,
                    })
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
        self._t = threading.Thread(target=self.srv.serve_forever, daemon=True)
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

def jina_by_text(scores: dict[str, float], *, reverse: bool = False) -> Reply:
    """Score each document by its text; rows optionally in reversed order."""
    def reply(body, path, nth):
        rows = [{"index": i, "relevance_score": scores.get(d, 0.0)} for i, d in enumerate(body["documents"])]
        if reverse:
            rows.reverse()
        return 200, {"model": "fake", "results": rows, "usage": {"x": 1}}, 0
    return reply


def tei_by_text(scores: dict[str, float], *, reverse: bool = False) -> Reply:
    def reply(body, path, nth):
        rows = [{"index": i, "score": scores.get(t, 0.0)} for i, t in enumerate(body["texts"])]
        if reverse:
            rows.reverse()
        return 200, rows, 0
    return reply


def jina_keyword(word: str) -> Reply:
    def reply(body, path, nth):
        return 200, {"results": [{"index": i, "relevance_score": 1.0 if word in d else 0.0}
                                 for i, d in enumerate(body["documents"])]}, 0
    return reply


# --------------------------------------------------------------------------
# config / hit helpers
# --------------------------------------------------------------------------

BASE_ARM = {"name": "a", "memory": True, "bm25s": False, "qdrant": False,
            "multihop": False, "fusion": "fill"}


def raw_cfg(endpoint: str = "http://127.0.0.1:9/v1/rerank", **kw: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {"endpoint": endpoint, "backend": "llama.cpp", "model": "fake-model",
                           "timeout_seconds": 5, "candidates": 5}
    cfg.update(kw)
    return cfg


def client(endpoint: str, **kw: Any):
    R = sb.require("eval.tool.rerank")
    return R.HttpRerank(R.validate_rerank_config(raw_cfg(endpoint, **kw)))


def hits(n: int) -> tuple[list[dict[str, str]], dict[str, str]]:
    wide = [{"id": f"mem:item-{i}", "source": "memory"} for i in range(n)]
    texts = {h["id"]: f"DOC{i}" for i, h in enumerate(wide)}
    return wide, texts


def ids(rows) -> list[str]:
    return [r["id"] for r in rows]


# --------------------------------------------------------------------------
# CLI helpers
# --------------------------------------------------------------------------

def arm(name: str, **kw: Any) -> dict[str, Any]:
    a = dict(BASE_ARM, name=name)
    a.update(kw)
    return a


def rr_arm(name: str, endpoint: str, **cfg: Any) -> dict[str, Any]:
    c = raw_cfg(endpoint, candidates=10)
    c.update(cfg)
    return arm(name, rerank=True, rerank_backend=c)


def run_cli(tmp: Path, bank: Path, arms: list[dict[str, Any]], *, out: str = "out",
            backend: str = "lexical", extra: list[str] = (), extra_env: dict[str, str] | None = None):
    arms_path = sb.write_arms(tmp / f"{out}-arms.json", arms)
    out_dir = tmp / out
    proc = sb.run_module("eval.tool", ["run", "--bank", str(bank), "--arms", str(arms_path),
                                       "--backend", backend, *extra, "--out", str(out_dir)],
                         home=tmp, extra_env=extra_env)
    return proc, out_dir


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
        "mem:gold-one": "amber kettle balcony beside the old teapot in the long quiet hallway of the house",
        "mem:decoy-a": "amber kettle balcony amber kettle balcony",
        "mem:decoy-b": "amber kettle balcony amber kettle",
        "mem:gold-two": "violet harbor ferry passes the old teapot shop near the long quiet pier of the town",
        "mem:decoy-c": "violet harbor ferry violet harbor ferry",
        "mem:decoy-d": "violet harbor ferry violet harbor",
        "mem:gold-three": "granite owl archive keeps folded maps",
    }
    sb.write_bank(root, qs, memories=mem)
    return {"root": root, "questions": qs, "dev": dev, "held_out": ho, "memories": mem}


CONTRACT_ITEM_KEYS = {"id", "arm", "hit_at_10", "memory", "notes", "conversations", "remember_correct"}


# ==========================================================================
# 1. Spec scenarios (OpenSpec rerank-default-llamacpp)
# ==========================================================================

def test_scenario_llamacpp_jina_wire_format(stub):
    """rerank-http-v1.md §2.1, §2.3, §1.6; spec.md Requirement: Default rerank backend /
    Scenario: enabled without backend (explicit llama.cpp half): Jina body
    {model, query, documents, top_n=len(batch)} POSTed to the endpoint path verbatim."""
    s = stub(jina_by_text({"DOC1": 0.9}))
    c = client(s.url("/v1/rerank"), backend="llama.cpp", model="fake-model")
    order = c.order("quiet query", ["DOC0", "DOC1", "DOC2"])
    assert len(s.log) == 1, s.log
    req = s.log[0]
    assert req["method"] == "POST", req
    assert req["path"] == "/v1/rerank", req["path"]
    assert req["headers"].get("content-type", "").split(";")[0].strip() == "application/json", req["headers"]
    assert req["body"] == {"model": "fake-model", "query": "quiet query",
                           "documents": ["DOC0", "DOC1", "DOC2"], "top_n": 3}, req["body"]
    assert order == [1, 0, 2], order


def test_endpoint_path_used_verbatim(stub):
    """rerank-http-v1.md §1.6: the configured URL is the request address, no path appended or rewritten."""
    s = stub(jina_by_text({}))
    c = client(s.url("/deep/custom/rank?tag=7"))
    c.order("q", ["DOC0"])
    assert [r["path"] for r in s.log] == ["/deep/custom/rank?tag=7"], [r["path"] for r in s.log]


def test_scenario_enabled_without_backend_defaults_to_llamacpp(stub):
    """spec.md Requirement: Default rerank backend / Scenario: enabled without backend;
    rerank-http-v1.md §1.3 (EVT-1, evaluation-tool arm named); eval-tool-v1.md §2 rerank_backend:
    no backend -> llama.cpp, Jina wire format at /v1/rerank."""
    arms = sb.require("eval.tool.arms")
    R = sb.require("eval.tool.rerank")
    s = stub(jina_by_text({}))
    cfg = raw_cfg(s.url("/v1/rerank"))
    del cfg["backend"]
    try:
        norm = arms.validate_arm(arm("a", rerank=True, rerank_backend=cfg))
    except ValueError as exc:
        assert False, f"arm without backend rejected: {exc}"
    assert norm["rerank_backend"]["backend"] == "llama.cpp", norm
    R.HttpRerank(norm["rerank_backend"]).order("q", ["DOC0", "DOC1"])
    assert s.log and set(s.log[0]["body"]) == {"model", "query", "documents", "top_n"}, s.log


def test_scenario_explicit_tei_wire_format(stub):
    """rerank-http-v1.md §2.1.5, §2.2; spec.md Requirement: Default rerank backend /
    Scenario: explicit tei kept: body exactly {query, texts}, no model/documents/top_n;
    response is a bare list of {index, score}."""
    s = stub(tei_by_text({"DOC2": 0.8, "DOC0": 0.1}))
    c = client(s.url("/rerank"), backend="tei")
    order = c.order("tei query", ["DOC0", "DOC1", "DOC2"])
    assert len(s.log) == 1, s.log
    req = s.log[0]
    assert req["method"] == "POST" and req["path"] == "/rerank", req
    assert req["headers"].get("content-type", "").split(";")[0].strip() == "application/json", req["headers"]
    assert req["body"] == {"query": "tei query", "texts": ["DOC0", "DOC1", "DOC2"]}, req["body"]
    assert order == [2, 0, 1], order


def test_tei_echo_text_is_ignored(stub):
    """rerank-http-v1.md §2.2, §6.4: the optional echoed ``text`` does not decide identity."""
    def reply(body, path, nth):
        return 200, [{"index": 0, "score": 0.1, "text": "SOMETHING ELSE"},
                     {"index": 1, "score": 0.9, "text": body["texts"][0]}], 0
    s = stub(reply)
    assert client(s.url("/rerank"), backend="tei").order("q", ["DOC0", "DOC1"]) == [1, 0]


def _diff(old: bytes, new: bytes) -> str:
    import difflib
    return "".join(difflib.unified_diff(old.decode().splitlines(True), new.decode().splitlines(True),
                                        "previous", "tip", n=1))[:3000]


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
def test_scenario_disabled_unchanged_vs_previous_tool(tmp_path, stub, prev_tree, tip_tree, backend, variant):
    """spec.md Requirement: Default rerank backend / Scenario: disabled unchanged;
    rerank-http-v1.md §1.1, §7.1; eval-tool-v1.md §5 (timing may differ), §7.
    Rerank off (key false or missing): no HTTP request (proxy vars point at a
    recording loopback stub) and manifest.json, items.jsonl, summary.json and
    stdout (timing stripped) are identical to the previous tool version."""
    trap = stub(lambda body, path, nth: (500, b"{}", 0))
    proxy_env = {v: trap.url("") for v in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")}
    bank = sb.default_bank(tmp_path / "bank")
    new_arms = [arm("base"), arm("wide", bm25s=True, fusion="rrf", weights={"memory": 2, "bm25s": 1})]
    for a in new_arms:
        if variant == "rerank_false":
            a["rerank"] = False
    old_arms = [dict(a, rerank=False) for a in new_arms]

    new_arms_path = sb.write_arms(tmp_path / "new-arms.json", new_arms)
    out_new = tmp_path / "new"
    proc = sb.run_module_at(tip_tree, "eval.tool",
                            ["run", "--bank", str(bank["root"]), "--arms", str(new_arms_path),
                             "--backend", backend, "--out", str(out_new)],
                            home=tmp_path, extra_env=proxy_env)
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    old_arms_path = sb.write_arms(tmp_path / "old-arms.json", old_arms)
    out_old = tmp_path / "old"
    old = sb.run_module_at(prev_tree, "eval.tool",
                           ["run", "--bank", str(bank["root"]), "--arms", str(old_arms_path),
                            "--backend", backend, "--out", str(out_old)],
                           home=tmp_path, extra_env=proxy_env)
    assert old.returncode == 0, (old.returncode, old.stderr[-800:])
    assert trap.log == [], f"HTTP requests made with rerank off: {trap.log}"

    new_files, old_files = sb.file_bytes(out_new), sb.file_bytes(out_old)
    assert sorted(new_files) == sorted(old_files), (sorted(new_files), sorted(old_files))
    for fname in ("manifest.json", "items.jsonl"):
        assert new_files[fname] == old_files[fname], fname + " differs:\n" + _diff(old_files[fname], new_files[fname])
    s_new = sb.strip_timing(json.loads(new_files["summary.json"]))
    s_old = sb.strip_timing(json.loads(old_files["summary.json"]))
    assert s_new == s_old, (s_new, s_old)
    assert sb.strip_timing(json.loads(proc.stdout)) == sb.strip_timing(json.loads(old.stdout)), (proc.stdout[:800], old.stdout[:800])
    for name, a in json.loads(new_files["summary.json"])["arms"].items():
        assert "rerank" not in a, (name, a.keys())
        t = a["timing_ms"]["rerank"]
        assert t["p50"] == 0 and t.get("p90", 0) == 0, (name, t)


@pytest.mark.parametrize("arm_extra", [{"rerank": False}, {}], ids=["rerank_false", "rerank_missing"])
def test_rerank_timing_segment_zero_when_off(tmp_path, arm_extra):
    """eval-tool-v1.md §5: the rerank segment is 0 when rerank does not run (no
    no-op time).  A counting clock makes every measured segment >= 1000 ms."""
    runner = sb.require("eval.tool.runner")
    lexical = sb.require("eval.tool.lexical")
    load = sb.require("eval.banks.load")
    b = order_bank(tmp_path / "bank")
    bank = load.load_bank(b["root"])
    q = [x for x in bank.questions if x["id"] == b["dev"][0]]
    tick = iter(float(i) for i in range(1, 10_000))
    res = runner.run_questions(q, [arm("a", **arm_extra)], lexical.LexicalIndex(b["root"]),
                               split="dev", k=10, clock=lambda: next(tick))
    t = res["arms"]["a"]["timing_ms"]
    assert t["rerank"]["p50"] == 0, t
    assert t["retrieve"]["p50"] > 0, t  # the clock is really used
    assert t["total"]["p50"] == pytest.approx(t["encode"]["p50"] + t["retrieve"]["p50"] + t["fuse"]["p50"]), t


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "待修：EVT-3 已裁定 A（改实现，eval-tool-v1 §5「这一段没有运行时也写 0，不记空操作耗时」）；"
    "fix080/evalrerank @ 854d184e 未做，head 为空（outcome empty，零请求）时仍按时钟记 rerank 段（计数时钟下 1000ms）。"
    "分类 2，裁定单允许留下一版；修好后本条会 XPASS(strict) 报红，届时摘标记。"))
def test_rerank_timing_zero_for_empty_head(tmp_path, stub):
    """eval-tool-v1.md §5; interface note runner step 6: empty head -> no request,
    outcome empty; the rerank segment of a no-op is written as 0."""
    runner = sb.require("eval.tool.runner")
    lexical = sb.require("eval.tool.lexical")
    load = sb.require("eval.banks.load")
    s = stub(jina_by_text({}))
    b = order_bank(tmp_path / "bank")
    bank = load.load_bank(b["root"])
    q = [x for x in bank.questions if x["id"] == b["dev"][2]]  # matches nothing
    tick = iter(float(i) for i in range(1, 10_000))
    res = runner.run_questions(q, [rr_arm("a", s.url())], lexical.LexicalIndex(b["root"]),
                               split="dev", k=10, clock=lambda: next(tick))
    a = res["arms"]["a"]
    assert s.log == [], s.log
    assert a["rerank"]["empty"] == 1, a["rerank"]
    assert a["timing_ms"]["rerank"]["p50"] == 0, a["timing_ms"]


def test_rerank_timing_measured_when_run(tmp_path, stub):
    """eval-tool-v1.md §5; interface note runner step 7: an applied rerank is timed."""
    runner = sb.require("eval.tool.runner")
    lexical = sb.require("eval.tool.lexical")
    load = sb.require("eval.banks.load")
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    bank = load.load_bank(b["root"])
    q = [x for x in bank.questions if x["id"] == b["dev"][0]]
    tick = iter(float(i) for i in range(1, 10_000))
    res = runner.run_questions(q, [rr_arm("a", s.url())], lexical.LexicalIndex(b["root"]),
                               split="dev", k=10, clock=lambda: next(tick))
    t = res["arms"]["a"]["timing_ms"]
    assert len(s.log) == 1, s.log
    assert t["rerank"]["p50"] > 0, t
    assert t["total"]["p50"] == pytest.approx(sum(t[x]["p50"] for x in ("encode", "retrieve", "fuse", "rerank"))), t


def test_rerank_true_without_backend_block_rejected_exit_2(tmp_path, stub):
    """eval-tool-v1.md §2 rerank row (Leo 2026-11-25, EVT-2, amended): rerank true without
    rerank_backend -> rejected, reason rerank_config_missing; §8: exit 2, stderr only the
    reason code; no request is made (not to a stub, not via a proxy)."""
    sb.require("eval.tool.rerank")  # baseline: clean failure
    trap = stub(lambda body, path, nth: (500, b"{}", 0))
    proxy_env = {v: trap.url("") for v in ("HTTP_PROXY", "http_proxy", "ALL_PROXY")}
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [arm("a", rerank=True)], extra_env=proxy_env)
    assert proc.returncode == 2, (proc.returncode, proc.stderr, proc.stdout[:300])
    assert proc.stderr.strip() == "rerank_config_missing", proc.stderr
    assert trap.log == [], trap.log


def test_cli_manifest_same_for_omitted_and_explicit_llamacpp_backend(tmp_path, stub):
    """eval-tool-v1.md §2 rerank_backend (Leo 2026-11-25, EVT-1): backend omitted -> llama.cpp per
    rerank-http-v1 §1.3; the normalised block (backend written out) goes into manifest.json, so
    omitting backend and writing "llama.cpp" explicitly give the same manifest."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    explicit = rr_arm("rr", s.url())
    assert explicit["rerank_backend"]["backend"] == "llama.cpp", explicit
    omitted = rr_arm("rr", s.url())
    del omitted["rerank_backend"]["backend"]
    p1, o1 = run_cli(tmp_path, b["root"], [arm("base", rerank=False), omitted], out="omitted")
    n1 = len(s.log)
    p2, o2 = run_cli(tmp_path, b["root"], [arm("base", rerank=False), explicit], out="explicit")
    assert p1.returncode == p2.returncode == 0, (p1.returncode, p1.stderr, p2.returncode, p2.stderr)
    m1, m2 = (o1 / "manifest.json").read_bytes(), (o2 / "manifest.json").read_bytes()
    assert m1 == m2, _diff(m2, m1)
    marm = {a["name"]: a for a in json.loads(m1)["arms"]}["rr"]
    assert marm["rerank_backend"]["backend"] == "llama.cpp", marm
    # same wire format on both runs (Jina body keys), same number of requests
    assert n1 > 0 and len(s.log) == 2 * n1, (n1, len(s.log))
    assert all(set(r["body"]) == {"model", "query", "documents", "top_n"} for r in s.log), \
        [sorted(r["body"]) for r in s.log]
    assert [r["path"] for r in s.log[:n1]] == [r["path"] for r in s.log[n1:]], [r["path"] for r in s.log]
    s1 = sb.strip_timing(json.loads((o1 / "summary.json").read_text()))
    s2 = sb.strip_timing(json.loads((o2 / "summary.json").read_text()))
    assert s1 == s2, (s1, s2)


# ==========================================================================
# 2. Arm validation (interface note; rerank-http-v1 §1.4, §5.1; eval-tool-v1 §2)
# ==========================================================================

def _validate(a: dict[str, Any]) -> Any:
    arms = sb.require("eval.tool.arms")
    try:
        return arms.validate_arm(a)
    except ValueError as exc:
        return f"ValueError:{exc}"


def test_rerank_false_and_missing_normalise_to_old_shape():
    """Interface note (normalised arm): rerank false/missing -> ``"rerank": False`` and no new key."""
    for a in (arm("a", rerank=False), arm("a")):
        got = _validate(a)
        assert isinstance(got, dict), got
        assert got.get("rerank") is False and "rerank_backend" not in got, got


def test_rerank_true_normalises_config_with_defaults():
    """Interface note (normalised arm); rerank-http-v1.md §5.1 (batch_size default 20)."""
    got = _validate(arm("a", rerank=True, rerank_backend=raw_cfg(timeout_seconds=7)))
    assert isinstance(got, dict), got
    assert got["rerank"] is True, got
    assert got["rerank_backend"] == {"endpoint": "http://127.0.0.1:9/v1/rerank", "backend": "llama.cpp",
                                     "model": "fake-model", "timeout_seconds": 7.0, "candidates": 5,
                                     "batch_size": 20, "retries": 1}, got
    assert isinstance(got["rerank_backend"]["timeout_seconds"], float), got


def test_validate_rerank_config_public_constants():
    """Interface note: backends, required keys and bounds exposed by eval.tool.rerank."""
    R = sb.require("eval.tool.rerank")
    assert tuple(R.BACKENDS) == ("llama.cpp", "tei"), R.BACKENDS
    assert R.MAX_CANDIDATES == 200 and R.MAX_TIMEOUT == 600.0, (R.MAX_CANDIDATES, R.MAX_TIMEOUT)


ARM_LEVEL_CASES = [
    # rerank itself (eval-tool-v1 §2: bool)
    ("rerank_str", {"rerank": "true"}, "invalid_arm"),
    ("rerank_int1", {"rerank": 1}, "invalid_arm"),
    ("rerank_int0", {"rerank": 0}, "invalid_arm"),
    ("rerank_null", {"rerank": None}, "invalid_arm"),
    ("rerank_empty", {"rerank": ""}, "invalid_arm"),
    # rerank_backend presence
    ("unused_when_false", {"rerank": False, "rerank_backend": raw_cfg()}, "rerank_config_unused"),
    ("unused_when_missing", {"rerank_backend": raw_cfg()}, "rerank_config_unused"),
    ("unused_null_when_false", {"rerank": False, "rerank_backend": None}, "rerank_config_unused"),
    ("unused_empty_when_false", {"rerank": False, "rerank_backend": {}}, "rerank_config_unused"),
    ("backend_obj_list", {"rerank": True, "rerank_backend": []}, "rerank_config_invalid"),
    ("backend_obj_str", {"rerank": True, "rerank_backend": "http://127.0.0.1:9/v1/rerank"}, "rerank_config_invalid"),
    ("backend_obj_null", {"rerank": True, "rerank_backend": None}, "rerank_config_invalid"),
    ("backend_obj_empty", {"rerank": True, "rerank_backend": {}}, "rerank_config_missing:endpoint"),
]


@pytest.mark.parametrize("label,extra,code", ARM_LEVEL_CASES, ids=[c[0] for c in ARM_LEVEL_CASES])
def test_arm_level_reason_codes(label, extra, code):
    """Interface note (arm config); eval-tool-v1.md §2 (rerank is bool)."""
    got = _validate(arm("a", **extra))
    assert got == f"ValueError:{code}", (label, got)


@pytest.mark.parametrize("key", ["endpoint", "model", "timeout_seconds", "candidates"])
def test_missing_required_key(key):
    """Interface note: missing required key -> rerank_config_missing:<key>."""
    cfg = raw_cfg()
    del cfg[key]
    got = _validate(arm("a", rerank=True, rerank_backend=cfg))
    assert got == f"ValueError:rerank_config_missing:{key}", got


def test_missing_keys_reported_in_required_order():
    """Interface note: the first missing key in order endpoint, backend, model, timeout_seconds, candidates."""
    cfg = raw_cfg()
    for k in ("candidates", "model", "timeout_seconds"):
        del cfg[k]
    got = _validate(arm("a", rerank=True, rerank_backend=cfg))
    assert got == "ValueError:rerank_config_missing:model", got


def test_unknown_key_sorted_first():
    """Interface note: unknown key -> rerank_config_unknown:<first in sorted order>."""
    got = _validate(arm("a", rerank=True, rerank_backend=raw_cfg(zeta=1, api_format="jina")))
    assert got == "ValueError:rerank_config_unknown:api_format", got


INVALID_VALUES = [
    ("endpoint", None), ("endpoint", ""), ("endpoint", "   "), ("endpoint", 8099), ("endpoint", True),
    ("endpoint", ["http://127.0.0.1:9/x"]),
    ("endpoint", "ftp://127.0.0.1:9/v1/rerank"), ("endpoint", "127.0.0.1:9/v1/rerank"),
    ("endpoint", "file:///v1/rerank"),
    ("endpoint", "http://rerank.example.invalid:9/v1/rerank"),
    ("endpoint", "http://10.1.2.3:9/v1/rerank"), ("endpoint", "http://192.168.7.7:9/v1/rerank"),
    ("endpoint", "http://0.0.0.0:9/v1/rerank"), ("endpoint", "http://0x7f000001:9/v1/rerank"),
    ("endpoint", "http://127.1:9/v1/rerank"), ("endpoint", "http://::1:9/v1/rerank"),
    ("endpoint", "http://localhost.example.invalid:9/v1/rerank"),
    ("backend", None), ("backend", ""), ("backend", "   "), ("backend", 1), ("backend", True),
    ("backend", "LLAMA.CPP"), ("backend", "Tei"), ("backend", " tei"), ("backend", "tei "),
    ("backend", "jina"), ("backend", "llamacpp"),
    ("model", None), ("model", ""), ("model", "   "), ("model", 3), ("model", True), ("model", ["m"]),
    ("timeout_seconds", None), ("timeout_seconds", ""), ("timeout_seconds", " "), ("timeout_seconds", "5"),
    ("timeout_seconds", True), ("timeout_seconds", False), ("timeout_seconds", 0), ("timeout_seconds", 0.0),
    ("timeout_seconds", -1), ("timeout_seconds", 600.1), ("timeout_seconds", 601),
    ("timeout_seconds", math.inf), ("timeout_seconds", -math.inf), ("timeout_seconds", math.nan),
    ("candidates", None), ("candidates", ""), ("candidates", " "), ("candidates", "5"), ("candidates", True),
    ("candidates", False), ("candidates", 0), ("candidates", -1), ("candidates", 201), ("candidates", 5.0),
    ("batch_size", None), ("batch_size", ""), ("batch_size", " "), ("batch_size", "20"), ("batch_size", True),
    ("batch_size", 0), ("batch_size", 33), ("batch_size", 20.0), ("batch_size", -1),
    ("retries", None), ("retries", ""), ("retries", " "), ("retries", "1"), ("retries", True), ("retries", False),
    ("retries", -1), ("retries", 4), ("retries", 1.0),
]


@pytest.mark.parametrize("key,value", INVALID_VALUES, ids=[f"{k}={v!r}" for k, v in INVALID_VALUES])
def test_invalid_value_per_key(key, value):
    """Interface note (bad value -> rerank_config_invalid:<key>); rerank-http-v1.md §1.4
    (backend exact, case/space sensitive), §5.1 (batch_size 1..32), §6.5 (loopback only)."""
    got = _validate(arm("a", rerank=True, rerank_backend=raw_cfg(**{key: value})))
    assert got == f"ValueError:rerank_config_invalid:{key}", (key, value, got)


VALID_VALUES = [
    ("endpoint", "http://127.0.0.1:9/v1/rerank"), ("endpoint", "https://127.0.0.1:9/rerank"),
    ("endpoint", "http://127.9.8.7:9/v1/rerank"), ("endpoint", "http://localhost:9/v1/rerank"),
    ("endpoint", "http://[::1]:9/v1/rerank"),
    ("backend", "llama.cpp"), ("backend", "tei"),
    ("timeout_seconds", 600), ("timeout_seconds", 600.0), ("timeout_seconds", 0.001), ("timeout_seconds", 1),
    ("candidates", 1), ("candidates", 200),
    ("batch_size", 1), ("batch_size", 32),
    ("retries", 0), ("retries", 3),
]


@pytest.mark.parametrize("key,value", VALID_VALUES, ids=[f"{k}={v!r}" for k, v in VALID_VALUES])
def test_valid_boundary_value_per_key(key, value):
    """Interface note (value ranges); rerank-http-v1.md §5.1 (1..32)."""
    got = _validate(arm("a", rerank=True, rerank_backend=raw_cfg(**{key: value})))
    assert isinstance(got, dict), (key, value, got)
    want = float(value) if key == "timeout_seconds" else value
    assert got["rerank_backend"][key] == want, (key, got["rerank_backend"])


@pytest.mark.parametrize("ep", [" http://127.0.0.1:9/v1/rerank", "http://127.0.0.1:9/v1/rerank ",
                                "\thttp://127.0.0.1:9/v1/rerank", "http://127.0.0.1:9/v1/rerank\n"],
                         ids=["leading_space", "trailing_space", "leading_tab", "trailing_newline"])
def test_endpoint_with_surrounding_whitespace_rejected(ep):
    """eval-tool-v1.md §2 rerank_backend + rerank-http-v1.md §1.6 (Leo 2026-11-25, EVT-4/5):
    endpoint is whitespace-sensitive; leading/trailing whitespace (incl. \t, \n) ->
    rerank_config_invalid:endpoint, not stripped. CONVENTIONS §6.1 whitespace."""
    got = _validate(arm("a", rerank=True, rerank_backend=raw_cfg(endpoint=ep)))
    assert got == "ValueError:rerank_config_invalid:endpoint", (repr(ep), got)


def test_validate_rerank_config_rejects_non_mapping():
    """Interface note: rerank_backend not a dict -> rerank_config_invalid (public validate_rerank_config)."""
    R = sb.require("eval.tool.rerank")
    for raw in (None, "x", [], 3, True):
        with pytest.raises(ValueError) as ei:
            R.validate_rerank_config(raw)
        assert str(ei.value) == "rerank_config_invalid", (raw, str(ei.value))


CLI_REJECTS = [
    ("unused", lambda ep: arm("a", rerank=False, rerank_backend=raw_cfg(ep)), "rerank_config_unused"),
    ("non_bool", lambda ep: arm("a", rerank="yes"), "invalid_arm"),
    ("missing_model", lambda ep: arm("a", rerank=True, rerank_backend={k: v for k, v in raw_cfg(ep).items() if k != "model"}),
     "rerank_config_missing:model"),
    ("bad_endpoint", lambda ep: arm("a", rerank=True, rerank_backend=raw_cfg("http://10.0.0.8:9/v1/rerank")),
     "rerank_config_invalid:endpoint"),
    ("bad_batch", lambda ep: arm("a", rerank=True, rerank_backend=raw_cfg(ep, batch_size=33)),
     "rerank_config_invalid:batch_size"),
    ("unknown", lambda ep: arm("a", rerank=True, rerank_backend=raw_cfg(ep, top_n=3)), "rerank_config_unknown:top_n"),
]


@pytest.mark.parametrize("label,make,code", CLI_REJECTS, ids=[c[0] for c in CLI_REJECTS])
def test_cli_rejects_bad_rerank_arm_exit_2(tmp_path, stub, label, make, code):
    """eval-tool-v1.md §8: exit 2 on bad parameters, stderr only the reason code;
    no request is made for a rejected arm set."""
    s = stub(jina_by_text({}))
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [arm("base", rerank=False), make(s.url())])
    assert proc.returncode == 2, (label, proc.returncode, proc.stderr, proc.stdout[:300])
    assert proc.stderr.strip() == code, (label, proc.stderr)
    assert s.log == [], s.log


# ==========================================================================
# 3. Runner: ordering, batching (rerank-http-v1 §4, §5; interface steps 1-6)
# ==========================================================================

def test_rerank_hits_applied_order_changes(stub):
    """rerank-http-v1.md §4.2, §7.3, §7.10; rerank-v1.md (only order changes);
    interface step 4: final = (sorted head + wide[candidates:])[:k]."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(7)
    s = stub(jina_by_text({"DOC0": 0.1, "DOC1": 0.4, "DOC2": 0.9, "DOC3": 0.7}))
    c = client(s.url(), candidates=4)
    final, outcome, timeout = R.rerank_hits(c, "q", wide, texts, 6)
    assert (outcome, timeout) == ("applied", False), (outcome, timeout)
    want = ["mem:item-2", "mem:item-3", "mem:item-1", "mem:item-0", "mem:item-4", "mem:item-5"]
    assert ids(final) == want, ids(final)
    assert ids(final) != ids(wide[:6]), "order did not change"
    assert final[0] == wide[2], final[0]  # same hit objects, not rebuilt ids
    assert len(s.log) == 1 and s.log[0]["body"]["documents"] == ["DOC0", "DOC1", "DOC2", "DOC3"], s.log


def test_rerank_hits_k_smaller_than_candidates(stub):
    """Interface step 4: the cut to k is applied after sorting the whole head."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(5)
    s = stub(jina_by_text({"DOC4": 0.9, "DOC3": 0.8}))
    final, outcome, _ = R.rerank_hits(client(s.url(), candidates=5), "q", wide, texts, 2)
    assert outcome == "applied" and ids(final) == ["mem:item-4", "mem:item-3"], (outcome, ids(final))


def test_out_of_order_rows_mapped_by_index(stub):
    """rerank-http-v1.md §2.2/§2.3 (array order has no meaning), §4.1, §7.3."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(4)
    for reply, backend in ((jina_by_text({"DOC0": 0.2, "DOC1": 0.8, "DOC2": 0.5, "DOC3": 0.1}, reverse=True), "llama.cpp"),
                           (tei_by_text({"DOC0": 0.2, "DOC1": 0.8, "DOC2": 0.5, "DOC3": 0.1}, reverse=True), "tei")):
        s = stub(reply)
        final, outcome, _ = R.rerank_hits(client(s.url(), backend=backend, candidates=4), "q", wide, texts, 4)
        assert outcome == "applied", (backend, outcome)
        assert ids(final) == ["mem:item-1", "mem:item-2", "mem:item-0", "mem:item-3"], (backend, ids(final))


def test_ties_are_stable_within_and_across_batches(stub):
    """rerank-http-v1.md §4.2, §5.5, §7.4, §7.9: equal scores keep the original input order,
    also across batches."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(6)
    scores = {"DOC0": 0.5, "DOC1": 0.9, "DOC2": 0.5, "DOC3": 0.9, "DOC4": 0.5, "DOC5": 0.1}
    for batch in (2, 4, 20):
        s = stub(jina_by_text(scores))
        final, outcome, _ = R.rerank_hits(client(s.url(), candidates=6, batch_size=batch), "q", wide, texts, 6)
        assert outcome == "applied", (batch, outcome)
        assert ids(final) == ["mem:item-1", "mem:item-3", "mem:item-0", "mem:item-2", "mem:item-4", "mem:item-5"], (batch, ids(final))


def test_all_equal_scores_keep_order(stub):
    """rerank-http-v1.md §4.2, §4.3 (scores not used as threshold)."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(5)
    s = stub(jina_by_text({}))  # every score 0.0
    final, outcome, _ = R.rerank_hits(client(s.url(), candidates=5, batch_size=2), "q", wide, texts, 5)
    assert outcome == "applied" and ids(final) == ids(wide), (outcome, ids(final))


@pytest.mark.parametrize("backend", ["llama.cpp", "tei"])
def test_batching_local_indices_and_top_n(stub, backend):
    """rerank-http-v1.md §2.1.1, §2.1.4, §5.2, §5.3; interface step 3: consecutive batches of
    batch_size, local indices from 0, Jina top_n == batch length, TEI has no top_n."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(9)
    scores = {f"DOC{i}": float(i) / 10 for i in range(9)}  # later docs score higher
    s = stub(jina_by_text(scores) if backend == "llama.cpp" else tei_by_text(scores))
    final, outcome, _ = R.rerank_hits(client(s.url(), backend=backend, candidates=7, batch_size=3), "q", wide, texts, 9)
    key = "documents" if backend == "llama.cpp" else "texts"
    sent = [r["body"][key] for r in s.log]
    assert sent == [["DOC0", "DOC1", "DOC2"], ["DOC3", "DOC4", "DOC5"], ["DOC6"]], sent
    for r in s.log:
        if backend == "llama.cpp":
            assert set(r["body"]) == {"model", "query", "documents", "top_n"}, r["body"]
            assert r["body"]["top_n"] == len(r["body"]["documents"]), r["body"]
        else:
            assert set(r["body"]) == {"query", "texts"}, r["body"]
    assert outcome == "applied", outcome
    assert ids(final) == [f"mem:item-{i}" for i in (6, 5, 4, 3, 2, 1, 0, 7, 8)], ids(final)


def test_default_batch_size_20(stub):
    """rerank-http-v1.md §5.1, §7.9: default batch size 20."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(45)
    s = stub(jina_by_text({}))
    final, outcome, _ = R.rerank_hits(client(s.url(), candidates=45), "q", wide, texts, 45)
    assert outcome == "applied", outcome
    assert [len(r["body"]["documents"]) for r in s.log] == [20, 20, 5], [len(r["body"]["documents"]) for r in s.log]


def test_candidates_bound_head_only(stub):
    """Interface step 1: only wide[:candidates] is sent."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(8)
    s = stub(jina_by_text({}))
    R.rerank_hits(client(s.url(), candidates=3), "q", wide, texts, 8)
    assert [r["body"]["documents"] for r in s.log] == [["DOC0", "DOC1", "DOC2"]], s.log


def test_empty_head_zero_requests(stub):
    """rerank-http-v1.md §2.1.3, §4.5, §7.1; interface step 6: empty -> no request, outcome empty."""
    R = sb.require("eval.tool.rerank")
    s = stub(jina_by_text({}))
    c = client(s.url())
    assert c.order("q", []) == [], "order([]) not empty"
    final, outcome, timeout = R.rerank_hits(c, "q", [], {}, 10)
    assert (final, outcome, timeout) == ([], "empty", False), (final, outcome, timeout)
    assert s.log == [], s.log


def test_missing_candidate_text_is_rerank_text(stub):
    """Interface step 2: no text for a candidate -> ValueError("rerank_text"); never an id instead of text
    (rerank-http-v1.md §2.1.2)."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(3)
    del texts["mem:item-1"]
    s = stub(jina_by_text({}))
    with pytest.raises(ValueError) as ei:
        R.rerank_hits(client(s.url(), candidates=3), "q", wide, texts, 3)
    assert str(ei.value) == "rerank_text", str(ei.value)
    assert all("mem:item" not in json.dumps(r["body"]) for r in s.log), s.log


# ==========================================================================
# 4. Failure classes (rerank-http-v1 §3) and retries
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
    ("index_bool", lambda n: {"results": [{"index": False, "relevance_score": 0.5}, {"index": True, "relevance_score": 0.4}, {"index": 2, "relevance_score": 0.3}]}),
    ("index_string", lambda n: {"results": [{"index": str(i), "relevance_score": 0.5} for i in range(n)]}),
    ("index_float", lambda n: {"results": [{"index": float(i), "relevance_score": 0.5} for i in range(n)]}),
    ("index_null", lambda n: {"results": [{"index": None, "relevance_score": 0.5}] + _rows(n)[1:]}),
    ("index_missing", lambda n: {"results": [{"relevance_score": 0.5}] + _rows(n)[1:]}),
    ("index_negative", lambda n: {"results": [{"index": -1, "relevance_score": 0.5}] + _rows(n)[1:]}),
    ("index_out_of_range", lambda n: {"results": _rows(n)[:-1] + [{"index": n, "relevance_score": 0.5}]}),
    ("index_duplicate", lambda n: {"results": _rows(n)[:-1] + [{"index": 0, "relevance_score": 0.5}]}),
    ("rows_fewer", lambda n: {"results": _rows(n)[:-1]}),
    ("rows_empty", lambda n: {"results": []}),
    ("rows_extra", lambda n: {"results": _rows(n) + [{"index": 0, "relevance_score": 0.1}]}),
    ("score_bool", lambda n: {"results": [dict(r, relevance_score=True) for r in _rows(n)]}),
    ("score_string", lambda n: {"results": [dict(r, relevance_score="0.5") for r in _rows(n)]}),
    ("score_null", lambda n: {"results": [dict(r, relevance_score=None) for r in _rows(n)]}),
    ("score_missing", lambda n: {"results": [{"index": i} for i in range(n)]}),
    ("score_tei_key", lambda n: {"results": _rows(n, "score")}),
    ("score_nan", lambda n: b'{"results":[{"index":0,"relevance_score":NaN},{"index":1,"relevance_score":0.1},{"index":2,"relevance_score":0.2}]}'),
    ("score_inf", lambda n: b'{"results":[{"index":0,"relevance_score":Infinity},{"index":1,"relevance_score":0.1},{"index":2,"relevance_score":0.2}]}'),
    ("score_neg_inf", lambda n: b'{"results":[{"index":0,"relevance_score":-Infinity},{"index":1,"relevance_score":0.1},{"index":2,"relevance_score":0.2}]}'),
    ("mixed_valid_invalid_rows", lambda n: {"results": [{"index": 0, "relevance_score": 0.9}, {"index": 1, "relevance_score": "x"}, {"index": 2, "relevance_score": 0.1}]}),
]

TEI_INVALID: list[tuple[str, Callable[[int], Any]]] = [
    ("top_level_object", lambda n: {"results": _rows(n, "score")}),
    ("row_not_object", lambda n: [[i, 0.5] for i in range(n)]),
    ("index_bool", lambda n: [{"index": True, "score": 0.5}, {"index": 0, "score": 0.5}, {"index": 2, "score": 0.5}]),
    ("index_out_of_range", lambda n: _rows(n - 1, "score") + [{"index": n, "score": 0.5}]),
    ("index_duplicate", lambda n: _rows(n - 1, "score") + [{"index": 1, "score": 0.5}]),
    ("rows_fewer", lambda n: _rows(n - 1, "score")),
    ("score_jina_key", lambda n: _rows(n)),
    ("score_string", lambda n: [dict(r, score="1") for r in _rows(n, "score")]),
    ("score_bool", lambda n: [dict(r, score=False) for r in _rows(n, "score")]),
    ("score_nan", lambda n: b'[{"index":0,"score":NaN},{"index":1,"score":0.1},{"index":2,"score":0.2}]'),
    ("score_inf", lambda n: b'[{"index":0,"score":Infinity},{"index":1,"score":0.1},{"index":2,"score":0.2}]'),
]

INVALID_CASES = [("llama.cpp", n, f) for n, f in JINA_INVALID] + [("tei", n, f) for n, f in TEI_INVALID]


@pytest.mark.parametrize("backend,label,make", INVALID_CASES, ids=[f"{b}-{n}" for b, n, _ in INVALID_CASES])
def test_invalid_response_is_reranker_invalid_original_order(stub, backend, label, make):
    """rerank-http-v1.md §3.1 (all checks), §3.2 (valid JSON but bad structure is invalid, not error),
    §7.5, §7.7; interface step 5: reranker_invalid, final = wide[:k], not retried."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(4)
    s = stub(lambda body, path, nth: (200, make(3), 0))
    final, outcome, timeout = R.rerank_hits(client(s.url(), backend=backend, candidates=3, retries=3), "q", wide, texts, 4)
    assert (outcome, timeout) == ("reranker_invalid", False), (label, outcome, timeout)
    assert ids(final) == ids(wide), (label, ids(final))
    assert len(s.log) == 1, f"{label}: invalid response retried {len(s.log)} requests"


def test_order_raises_rerank_invalid(stub):
    """rerank-http-v1.md §3.1; interface: RerankInvalid from HttpRerank.order."""
    R = sb.require("eval.tool.rerank")
    s = stub(lambda body, path, nth: (200, {"results": "nope"}, 0))
    with pytest.raises(R.RerankInvalid):
        client(s.url()).order("q", ["DOC0"])


TRANSPORT_CASES = [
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
def test_transport_error_is_reranker_error_and_retried(stub, label, reply):
    """rerank-http-v1.md §3.2, §7.6; interface steps 3, 5: reranker_error, original order,
    retried up to ``retries`` times on transport errors (retries=2 -> 3 requests)."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(4)
    s = stub(reply)
    final, outcome, timeout = R.rerank_hits(client(s.url(), candidates=3, retries=2), "q", wide, texts, 4)
    assert (outcome, timeout) == ("reranker_error", False), (label, outcome, timeout)
    assert ids(final) == ids(wide), (label, ids(final))
    assert len(s.log) == 3, (label, len(s.log))


@pytest.mark.parametrize("retries", [0, 1, 3])
def test_retry_count_on_http_error(stub, retries):
    """Interface step 3: retries up to ``retries`` on transport errors (requests == retries + 1)."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(2)
    s = stub(lambda body, path, nth: (500, b"{}", 0))
    _, outcome, _ = R.rerank_hits(client(s.url(), candidates=2, retries=retries), "q", wide, texts, 2)
    assert outcome == "reranker_error" and len(s.log) == retries + 1, (outcome, len(s.log))


def test_retry_recovers_after_transient_error(stub):
    """Interface step 3: a transport error followed by a valid answer within ``retries`` is applied."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(3)
    ok = jina_by_text({"DOC2": 0.9})

    def reply(body, path, nth):
        return (500, b"{}", 0) if nth == 0 else ok(body, path, nth)
    s = stub(reply)
    final, outcome, _ = R.rerank_hits(client(s.url(), candidates=3, retries=1), "q", wide, texts, 3)
    assert outcome == "applied" and ids(final)[0] == "mem:item-2", (outcome, ids(final), len(s.log))
    assert len(s.log) == 2, len(s.log)


def test_connection_refused_is_reranker_error():
    """rerank-http-v1.md §3.2 (connection failure), §7.6."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(3)
    c = client(f"http://127.0.0.1:{closed_port()}/v1/rerank", candidates=3, retries=1)
    final, outcome, timeout = R.rerank_hits(c, "q", wide, texts, 3)
    assert (outcome, timeout) == ("reranker_error", False), (outcome, timeout)
    assert ids(final) == ids(wide), ids(final)


@pytest.mark.parametrize("retries", [0, 1])
def test_timeout_is_reranker_error_with_timeout_flag(stub, retries):
    """rerank-http-v1.md §2.1.3 (bounded timeout), §3.2 (timeout), §7.6; interface step 5:
    timeout -> reranker_error + timeout flag; timeout_seconds is honoured."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(3)
    s = stub(lambda body, path, nth: (200, {"results": _rows(3)}, 2.0))
    c = client(s.url(), candidates=3, timeout_seconds=0.3, retries=retries)
    t0 = time.monotonic()
    final, outcome, timeout = R.rerank_hits(c, "q", wide, texts, 3)
    took = time.monotonic() - t0
    assert (outcome, timeout) == ("reranker_error", True), (outcome, timeout)
    assert ids(final) == ids(wide), ids(final)
    assert len(s.log) == retries + 1, len(s.log)
    assert took < 1.8 * (retries + 1), f"timeout_seconds not honoured: {took:.2f}s"


def test_order_raises_rerank_error_with_timeout_attr(stub):
    """Interface: RerankError(timeout) from HttpRerank.order; HTTP error -> timeout False."""
    R = sb.require("eval.tool.rerank")
    s = stub(lambda body, path, nth: (500, b"{}", 0))
    with pytest.raises(R.RerankError) as ei:
        client(s.url(), retries=0).order("q", ["DOC0"])
    assert ei.value.timeout is False, vars(ei.value)
    s2 = stub(lambda body, path, nth: (200, {"results": _rows(1)}, 1.5))
    with pytest.raises(R.RerankError) as ei2:
        client(s2.url(), retries=0, timeout_seconds=0.2).order("q", ["DOC0"])
    assert ei2.value.timeout is True, vars(ei2.value)


@pytest.mark.parametrize("bad", ["invalid", "error"])
@pytest.mark.parametrize("failing_batch", [0, 1, 2])
def test_partial_batch_failure_applies_nothing(stub, bad, failing_batch):
    """rerank-http-v1.md §3.3, §5.4, §7.7: any failing batch -> whole original order,
    no batch applied (outcome reranker_invalid / reranker_error)."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(7)
    ok = jina_by_text({f"DOC{i}": float(i) for i in range(7)})

    def reply(body, path, nth):
        first = body["documents"][0]
        batch_no = {"DOC0": 0, "DOC2": 1, "DOC4": 2}[first]
        if batch_no == failing_batch:
            return (200, {"results": [{"index": 0, "relevance_score": 1.0}] * len(body["documents"])}, 0) if bad == "invalid" \
                else (500, b"{}", 0)
        return ok(body, path, nth)
    s = stub(reply)
    final, outcome, timeout = R.rerank_hits(client(s.url(), candidates=6, batch_size=2, retries=0), "q", wide, texts, 7)
    assert outcome == ("reranker_invalid" if bad == "invalid" else "reranker_error"), (outcome, len(s.log))
    assert timeout is False, timeout
    assert ids(final) == ids(wide), ids(final)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirect_not_followed(stub, status):
    """Interface step 3 (no redirect follow); rerank-http-v1.md §3.2 (non-success status) and
    §6.5 (content only to the configured loopback endpoint): 3xx -> reranker_error,
    the Location target is never contacted."""
    R = sb.require("eval.tool.rerank")
    wide, texts = hits(3)
    target = stub(jina_by_text({"DOC2": 1.0}))
    s = stub(lambda body, path, nth: (status, b"{}", 0, {"Location": target.url("/elsewhere")}))
    final, outcome, _ = R.rerank_hits(client(s.url(), candidates=3, retries=0), "q", wide, texts, 3)
    assert outcome == "reranker_error", outcome
    assert ids(final) == ids(wide), ids(final)
    assert target.log == [], f"redirect followed: {target.log}"


def test_proxy_env_ignored_in_process(stub, monkeypatch):
    """Interface step 3 (no proxy): with proxy variables pointing at a second loopback stub,
    the request still goes straight to the endpoint and the proxy sees nothing."""
    s = stub(jina_by_text({"DOC1": 1.0}))
    proxy = stub(lambda body, path, nth: (200, {"results": _rows(2)}, 0))
    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(var, proxy.url(""))
    order = client(s.url()).order("q", ["DOC0", "DOC1"])
    assert proxy.log == [], f"proxy contacted: {proxy.log}"
    assert len(s.log) == 1 and order == [1, 0], (s.log, order)


def test_errors_carry_no_text(stub):
    """rerank-http-v1.md §6.1-§6.3: exceptions carry only the fixed short code, never
    query, document text or the response body."""
    R = sb.require("eval.tool.rerank")
    secret_q, secret_d, secret_body = "QSECRET-lantern", "DSECRET-harbor", "BODYSECRET-echo"
    cases = [
        (lambda body, path, nth: (500, {"error": secret_body, "q": body.get("query")}, 0), R.RerankError),
        (lambda body, path, nth: (200, {"results": [{"index": 0, "relevance_score": secret_body}]}, 0), R.RerankInvalid),
        (lambda body, path, nth: (200, (secret_body + " not json").encode(), 0), R.RerankError),
    ]
    for reply, exc_type in cases:
        s = stub(reply)
        with pytest.raises(exc_type) as ei:
            client(s.url(), retries=0).order(secret_q, [secret_d])
        blob = f"{ei.value!s} {ei.value!r} {ei.value.args!r}"
        for secret in (secret_q, secret_d, secret_body):
            assert secret not in blob, (exc_type.__name__, blob)
        assert str(ei.value) in ("reranker_error", "reranker_invalid"), blob


# ==========================================================================
# 5. CLI end-to-end (items / summary / manifest / privacy / held-out / proxy)
# ==========================================================================

@pytest.mark.parametrize("backend", ["lexical", "kernel"])
def test_cli_rerank_changes_hits(tmp_path, stub, backend):
    """rerank-http-v1.md §7.10 (order really changes); interface steps 1-4, output fields:
    with k=1 the base arm misses, the rerank arm moves the gold memory to the top."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [arm("base", rerank=False), rr_arm("rr", s.url())],
                        backend=backend, extra=["--k", "1"])
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    rows = {(r["arm"], r["id"]): r for r in sb.read_jsonl(out / "items.jsonl")}
    for qid in b["dev"][:2]:
        assert rows[("base", qid)]["hit_at_10"] == 0, rows[("base", qid)]
        assert rows[("rr", qid)]["hit_at_10"] == 1, rows[("rr", qid)]
        assert rows[("rr", qid)]["rerank"] == "applied", rows[("rr", qid)]
    assert len(s.log) == 2, [r["body"]["query"] for r in s.log]
    for r in s.log:
        assert set(r["body"]) == {"model", "query", "documents", "top_n"}, r["body"]
        assert any("teapot" in d for d in r["body"]["documents"]), r["body"]


def test_cli_outputs_counts_manifest_privacy_and_held_out(tmp_path, stub):
    """Interface output fields (items rerank / rerank_timeout only for rerank arms; summary
    arms[name]["rerank"] counts; manifest rerank_backend); eval-tool-v1.md §7 (no query text);
    rerank-http-v1.md §6 (no query/document text, only short codes); interface held-out note
    (a dev run sends no held-out query)."""
    good = stub(jina_keyword("teapot"))
    tei_good = stub(lambda body, path, nth: (200, [{"index": i, "score": 1.0 if "teapot" in t else 0.0}
                                                   for i, t in enumerate(body["texts"])], 0))
    bad = stub(lambda body, path, nth: (200, {"results": [{"index": 0, "relevance_score": "BODYSECRET"}]}, 0))
    err = stub(lambda body, path, nth: (500, {"error": "BODYSECRET " + str(body.get("query"))}, 0))
    slow = stub(lambda body, path, nth: (200, {"results": []}, 1.0))
    b = order_bank(tmp_path / "bank")
    arms = [arm("base", rerank=False), rr_arm("ok", good.url()), rr_arm("bad", bad.url(), retries=0),
            rr_arm("err", err.url(), retries=0), rr_arm("slow", slow.url(), retries=0, timeout_seconds=0.2),
            rr_arm("tei", tei_good.url("/rerank"), backend="tei")]
    proc, out = run_cli(tmp_path, b["root"], arms)
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])

    items = sb.read_jsonl(out / "items.jsonl")
    dev = set(b["dev"])
    assert {r["id"] for r in items} == dev, {r["id"] for r in items}
    empty_q = b["dev"][2]
    want = {"ok": ("applied", False), "bad": ("reranker_invalid", False), "err": ("reranker_error", False),
            "slow": ("reranker_error", True)}
    for r in items:
        if r["arm"] == "base":
            assert set(r) == CONTRACT_ITEM_KEYS, r
            continue
        assert set(r) == CONTRACT_ITEM_KEYS | {"rerank", "rerank_timeout"}, r
        if r["id"] == empty_q:
            assert (r["rerank"], r["rerank_timeout"]) == ("empty", False), r
        elif r["arm"] in want:
            assert (r["rerank"], r["rerank_timeout"]) == want[r["arm"]], r

    summary = json.loads((out / "summary.json").read_text())
    manifest = json.loads((out / "manifest.json").read_text())
    assert "rerank" not in summary["arms"]["base"], summary["arms"]["base"].keys()
    expect = {
        "ok": dict(applied=2, fallback=0, timeout=0, empty=1, reasons={}),
        "bad": dict(applied=0, fallback=2, timeout=0, empty=1, reasons={"reranker_invalid": 2}),
        "err": dict(applied=0, fallback=2, timeout=0, empty=1, reasons={"reranker_error": 2}),
        "slow": dict(applied=0, fallback=2, timeout=2, empty=1, reasons={"reranker_error": 2}),
    }
    marms = {a["name"]: a for a in manifest["arms"]}
    assert "rerank_backend" not in marms["base"] and marms["base"]["rerank"] is False, marms["base"]
    for name, exp in expect.items():
        got = summary["arms"][name]["rerank"]
        sub = {k: got.get(k) for k in ("n", *exp)}
        assert sub == dict(n=3, **exp), (name, got)
        norm = sb.require("eval.tool.arms").validate_arm(next(a for a in arms if a["name"] == name))
        assert got["config"] == norm["rerank_backend"], (name, got["config"])
        assert marms[name]["rerank_backend"] == norm["rerank_backend"], (name, marms[name])
    assert summary["arms"]["tei"]["rerank"]["applied"] == 2, summary["arms"]["tei"]["rerank"]
    assert json.loads(proc.stdout) == summary, "stdout differs from summary.json"

    # privacy: no query / document text / response body anywhere in the outputs or stderr
    blobs = {p.name: p.read_text() for p in out.iterdir() if p.is_file()}
    blobs["stdout"], blobs["stderr"] = proc.stdout, proc.stderr
    secrets = [q["query"] for q in b["questions"]] + list(b["memories"].values()) + ["BODYSECRET", "teapot"]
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
    """Interface held-out note (rerank only for split-selected questions); eval-tool-v1.md §7
    (held-out may be chosen explicitly): --split held-out sends exactly the held-out query."""
    s = stub(jina_keyword("teapot"))
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [arm("base", rerank=False), rr_arm("rr", s.url())],
                        extra=["--split", "held-out"])
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    ho_queries = {q["query"] for q in b["questions"] if q["id"] in b["held_out"]}
    assert {r["body"]["query"] for r in s.log} == ho_queries, [r["body"]["query"] for r in s.log]


def test_cli_proxy_env_not_used(tmp_path, stub):
    """Interface step 3 (no proxy): the subprocess gets HTTP(S)_PROXY / ALL_PROXY pointing at a
    second loopback stub (set deliberately by this test); it receives nothing and the rerank
    endpoint is hit directly."""
    s = stub(jina_keyword("teapot"))
    proxy = stub(lambda body, path, nth: (200, {"results": []}, 0))
    env = {v: proxy.url("") for v in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")}
    b = order_bank(tmp_path / "bank")
    proc, out = run_cli(tmp_path, b["root"], [arm("base", rerank=False), rr_arm("rr", s.url())], extra_env=env)
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-800:])
    assert proxy.log == [], f"proxy contacted: {[(r['method'], r['path']) for r in proxy.log]}"
    assert len(s.log) == 2, len(s.log)
    rr_rows = [r for r in sb.read_jsonl(out / "items.jsonl") if r["arm"] == "rr" and r["id"] != b["dev"][2]]
    assert rr_rows and all(r["rerank"] == "applied" for r in rr_rows), rr_rows


def test_cli_same_config_twice_same_manifest_and_summary(tmp_path, stub):
    """eval-tool-v1.md §5: same config run twice -> identical manifest; summary equal except timing."""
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
