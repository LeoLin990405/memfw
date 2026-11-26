"""Eval tool rerank arms against a loopback fake rerank server.

Tests-first for ``rerank`` / ``rerank_backend`` in eval arms
(``eval/tool/arms.py``, ``eval/tool/runner.py``). Wire format follows
``contracts/rerank-http-v1.md`` sections 2-5. The only server is a
``ThreadingHTTPServer`` on 127.0.0.1 started by the ``fake`` fixture. No model
is loaded and nothing is downloaded. All banks and questions are synthetic.

The final order of a rerank arm is not written to any output. The tests read
it back through hit@k: for each k they ask one question per candidate id and
see which gold ids land in the top k.
"""

from __future__ import annotations

import http.server
import itertools
import json
import math
import re
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from eval.banks.split import split_of
from eval.tool.arms import validate_arm
from eval.tool.runner import run_questions

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_SCORE = re.compile(r"\[score=(-?[0-9.]+)\]")
_SECRET_QUERY = "SECRETQUERY"
_SECRET_DOC = "SECRETDOC"

# Captured at import time, before conftest's autouse guard patches them.
_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = {"127.0.0.1", "localhost"}


# --------------------------------------------------------------------------- fake server


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    delay: float = 0.0
    drop: bool = False
    drip: float = 0.0


def scored_payload(body: dict[str, Any]) -> Any:
    """A valid answer. Scores come from ``[score=x]`` in each text; rows reversed."""

    if "documents" in body:
        texts = body["documents"]
        rows = [{"index": i, "relevance_score": _score_of(t)} for i, t in enumerate(texts)]
        return {"model": "synthetic", "results": rows[::-1]}
    texts = body["texts"]
    rows = [{"index": i, "score": _score_of(t)} for i, t in enumerate(texts)]
    return rows[::-1]


def scored(_n: int, body: Any, _path: str) -> Reply:
    return Reply(body=json.dumps(scored_payload(body)).encode())


def _score_of(text: str) -> float:
    found = _SCORE.search(text)
    assert found is not None, "fake server got a text without a score marker"
    return float(found.group(1))


class FakeRerank:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.script: Callable[[int, Any, str], Reply] = scored
        self._lock = threading.Lock()
        self.port = 0

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def bodies(self) -> list[Any]:
        return [row["body"] for row in self.requests]


def _handler(state: FakeRerank) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body: Any = json.loads(raw)
            except ValueError:
                body = None
            with state._lock:
                n = len(state.requests)
                state.requests.append(
                    {
                        "path": self.path,
                        "content_type": self.headers.get("Content-Type"),
                        "raw": raw,
                        "body": body,
                    }
                )
            reply = state.script(n, body, self.path)
            if reply.delay:
                time.sleep(reply.delay)
            if reply.drop:
                self.close_connection = True
                return
            try:
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                if reply.drip:
                    for byte in reply.body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(reply.drip)
                else:
                    self.wfile.write(reply.body)
            except OSError:
                return

        def log_message(self, *args: Any) -> None:
            del args

    return Handler


@pytest.fixture
def loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Narrow the suite's no-network guard to 127.0.0.1 / localhost."""

    def host_of(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def guard(real: Any, address_index: int) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if host_of(args[address_index]) not in _LOOPBACK:
                raise AssertionError("Tests must not open network sockets")
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(socket.socket, "connect", guard(_CONNECT, 1))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(_CONNECT_EX, 1))
    monkeypatch.setattr(socket, "create_connection", guard(_CREATE, 0))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: guard(_GETADDRINFO, 0)(host, *a, **k)
    )


@pytest.fixture
def fake(loopback_only: None, monkeypatch: pytest.MonkeyPatch) -> Any:
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    state = FakeRerank()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    server.daemon_threads = True
    state.port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


# --------------------------------------------------------------------------- synthetic bank


def _doc_id(index: int) -> str:
    return f"mem:rr-d{index}"


def _text(index: int, score: float) -> str:
    return f"Synthetic lantern moss card {index} {_SECRET_DOC}-{index:02d} [score={score}]"


class _Bank:
    """Backend with ``.docs`` (the bank doc texts) and scripted memory hits."""

    def __init__(
        self,
        scores: list[float],
        *,
        order: list[int] | None = None,
        per_question: dict[str, list[int]] | None = None,
    ) -> None:
        self.docs = [
            {"id": _doc_id(i), "status": "current", "text": _text(i, s)}
            for i, s in enumerate(scores)
        ]
        self.order = list(range(len(scores))) if order is None else order
        self.per_question = per_question or {}
        self.queried: list[str] = []

    def text(self, index: int) -> str:
        return self.docs[index]["text"]

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        self.queried.append(str(question["id"]))
        ids = self.per_question.get(str(question["id"]), self.order)
        return [{"name": "memory", "hits": [{"id": _doc_id(i), "status": "current"} for i in ids]}]


class _NoText:
    """Backend with hits but no doc text source."""

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"name": "memory", "hits": [{"id": _doc_id(0), "status": "current"}]}]


def _question(question_id: str, gold: int) -> dict[str, Any]:
    return {
        "id": question_id,
        "category": "ordinary",
        "intent": "lookup",
        "query": f"{_SECRET_QUERY}-{question_id} which lantern moss card?",
        "gt_memory": [_doc_id(gold)],
        "gt_notes": [],
        "gt_conversations": [],
        "gt_old": [],
        "tags": ["ordinary"],
    }


def _ids_in(bucket: str, count: int) -> list[str]:
    found: list[str] = []
    for number in range(10000):
        item = f"ordinary-{number:04d}"
        if split_of(item) == bucket:
            found.append(item)
            if len(found) == count:
                return found
    raise AssertionError(bucket)


_BASE_ARM = {
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
}


def _off(name: str = "base", *, omit: bool = False) -> dict[str, Any]:
    arm = {"name": name, **_BASE_ARM}
    if not omit:
        arm["rerank"] = False
    return arm


def _cfg(endpoint: str, **extra: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "endpoint": endpoint,
        "backend": "llama.cpp",
        "model": "synthetic-reranker",
        "timeout_seconds": 5,
        "candidates": 4,
    }
    cfg.update(extra)
    return cfg


def _on(name: str = "rr", **cfg: Any) -> dict[str, Any]:
    return {"name": name, **_BASE_ARM, "rerank": True, "rerank_backend": cfg}


def _endpoint(fake: FakeRerank, backend: str) -> str:
    return fake.url("/v1/rerank" if backend == "llama.cpp" else "/rerank")


def _run(
    out: Path,
    questions: list[dict[str, Any]],
    arms: list[dict[str, Any]],
    bank: Any,
    *,
    k: int,
    split: str = "all",
    clock: Callable[[], float] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    summary = run_questions(questions, arms, bank, split=split, k=k, results_dir=out, clock=clock)
    lines = (out / "items.jsonl").read_text(encoding="utf-8").splitlines()
    return summary, [json.loads(line) for line in lines if line]


def _final_order(
    tmp_path: Path, bank: _Bank, arm: dict[str, Any], universe: list[int]
) -> list[int]:
    """Read the arm's final ranked list through hit@k for k = 1..len(universe)."""

    gold_of = {f"ordinary-{j:04d}": doc for j, doc in enumerate(universe)}
    questions = [_question(qid, doc) for qid, doc in gold_of.items()]
    order: list[int] = []
    seen: set[int] = set()
    for k in range(1, len(universe) + 1):
        _summary, items = _run(tmp_path / f"order-k{k}", questions, [arm], bank, k=k)
        top = {
            gold_of[row["id"]] for row in items if row["arm"] == arm["name"] and row["hit_at_10"]
        }
        new = top - seen
        assert len(new) == 1 and seen <= top, (k, sorted(top))
        order.append(new.pop())
        seen = top
    return order


def _assert_no_text(root: Path, *extra_errors: str) -> None:
    for path in sorted(root.rglob("*")):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert _SECRET_QUERY not in text, path.name
            assert _SECRET_DOC not in text, path.name
            assert "lantern moss" not in text, path.name
    for message in extra_errors:
        assert _SECRET_QUERY not in message
        assert _SECRET_DOC not in message


# --------------------------------------------------------------------------- arm config


def _arm_with(cfg: Any, *, rerank: Any = True) -> dict[str, Any]:
    arm: dict[str, Any] = {"name": "rr", **_BASE_ARM, "rerank": rerank}
    if cfg is not _MISSING:
        arm["rerank_backend"] = cfg
    return arm


_MISSING = object()
_GOOD_ENDPOINT = "http://127.0.0.1:8099/v1/rerank"


def _reject(arm: dict[str, Any], code: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(code)}$"):
        validate_arm(arm)


def test_rerank_true_without_backend_block_is_missing() -> None:
    _reject(_arm_with(_MISSING), "rerank_config_missing")


@pytest.mark.parametrize("value", [[], "http://127.0.0.1:8099/v1/rerank", 3, ["endpoint"]])
def test_backend_block_that_is_not_a_dict_is_invalid(value: Any) -> None:
    _reject(_arm_with(value), "rerank_config_invalid")


@pytest.mark.parametrize("key", ["endpoint", "backend", "model", "timeout_seconds", "candidates"])
def test_each_required_key_is_reported_missing(key: str) -> None:
    cfg = _cfg(_GOOD_ENDPOINT)
    del cfg[key]
    if key == "backend":
        assert validate_arm(_arm_with(cfg))["rerank_backend"]["backend"] == "llama.cpp"
    else:
        _reject(_arm_with(cfg), f"rerank_config_missing:{key}")


def test_first_missing_key_follows_the_spec_order() -> None:
    cfg = _cfg(_GOOD_ENDPOINT)
    for key in ("candidates", "model", "backend"):
        del cfg[key]
    _reject(_arm_with(cfg), "rerank_config_missing:model")


def test_unknown_keys_report_the_first_sorted() -> None:
    _reject(_arm_with(_cfg(_GOOD_ENDPOINT, zeta=1, alpha=2)), "rerank_config_unknown:alpha")
    _reject(_arm_with(_cfg(_GOOD_ENDPOINT, top_n=4)), "rerank_config_unknown:top_n")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("endpoint", "http://10.0.0.5:8099/v1/rerank"),
        ("endpoint", "http://192.168.1.20:8099/v1/rerank"),
        ("endpoint", "http://rerank.example.com/v1/rerank"),
        ("endpoint", "http://127.0.0.1.example.com/v1/rerank"),
        ("endpoint", "http://localhost.example.com/v1/rerank"),
        ("endpoint", "http://0.0.0.0:8099/v1/rerank"),
        ("endpoint", "http://[::2]:8099/v1/rerank"),
        ("endpoint", "http://127.1/v1/rerank"),
        ("endpoint", "ftp://127.0.0.1/v1/rerank"),
        ("endpoint", "127.0.0.1:8099/v1/rerank"),
        ("endpoint", ""),
        ("endpoint", 8099),
        ("backend", "TEI"),
        ("backend", "jina"),
        ("backend", " tei"),
        ("backend", ""),
        ("backend", None),
        ("model", ""),
        ("model", 7),
        ("timeout_seconds", True),
        ("timeout_seconds", 0),
        ("timeout_seconds", -1),
        ("timeout_seconds", 600.5),
        ("timeout_seconds", float("nan")),
        ("timeout_seconds", float("inf")),
        ("timeout_seconds", "5"),
        ("candidates", 0),
        ("candidates", 201),
        ("candidates", True),
        ("candidates", 4.0),
        ("batch_size", 0),
        ("batch_size", 33),
        ("batch_size", True),
        ("retries", -1),
        ("retries", 4),
        ("retries", True),
    ],
)
def test_bad_values_are_invalid_per_key(key: str, value: Any) -> None:
    cfg = _cfg(_GOOD_ENDPOINT)
    cfg[key] = value
    _reject(_arm_with(cfg), f"rerank_config_invalid:{key}")


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8099/v1/rerank",
        "https://127.0.0.1/rerank",
        "http://127.8.9.10:1/custom/path",
        "http://localhost:8099/v1/rerank",
        "http://[::1]:8099/v1/rerank",
    ],
)
def test_loopback_endpoints_are_kept_verbatim(endpoint: str) -> None:
    arm = validate_arm(_arm_with(_cfg(endpoint)))
    assert arm["rerank_backend"]["endpoint"] == endpoint


def test_value_edges_are_accepted() -> None:
    for extra in (
        {"timeout_seconds": 600},
        {"timeout_seconds": 0.2},
        {"candidates": 1},
        {"candidates": 200},
        {"batch_size": 1},
        {"batch_size": 32},
        {"retries": 0},
        {"retries": 3},
        {"backend": "tei"},
    ):
        validate_arm(_arm_with(_cfg(_GOOD_ENDPOINT, **extra)))


def test_backend_block_without_rerank_true_is_unused() -> None:
    _reject(_arm_with(_cfg(_GOOD_ENDPOINT), rerank=False), "rerank_config_unused")
    arm = _arm_with(_cfg(_GOOD_ENDPOINT))
    del arm["rerank"]
    _reject(arm, "rerank_config_unused")


def test_non_bool_rerank_is_still_invalid_arm() -> None:
    _reject(_arm_with(_MISSING, rerank="yes"), "invalid_arm")
    _reject(_arm_with(_MISSING, rerank=1), "invalid_arm")


def test_normalised_arm_off_keeps_the_previous_shape() -> None:
    previous = {
        "name": "base",
        "memory": True,
        "bm25s": False,
        "qdrant": False,
        "multihop": False,
        "fusion": "fill",
        "weights": {},
        "rerank": False,
    }
    assert validate_arm(_off()) == previous
    assert validate_arm(_off(omit=True)) == previous
    assert list(validate_arm(_off(omit=True))) == list(validate_arm(_off()))


def test_normalised_arm_on_carries_the_full_backend_block() -> None:
    arm = validate_arm(_arm_with(_cfg(_GOOD_ENDPOINT, timeout_seconds=5)))
    assert arm["rerank"] is True
    assert arm["rerank_backend"] == {
        "endpoint": _GOOD_ENDPOINT,
        "backend": "llama.cpp",
        "model": "synthetic-reranker",
        "timeout_seconds": 5.0,
        "candidates": 4,
        "batch_size": 20,
        "retries": 1,
    }
    assert isinstance(arm["rerank_backend"]["timeout_seconds"], float)
    custom = validate_arm(_arm_with(_cfg(_GOOD_ENDPOINT, batch_size=7, retries=0, backend="tei")))
    assert custom["rerank_backend"]["batch_size"] == 7
    assert custom["rerank_backend"]["retries"] == 0
    assert custom["rerank_backend"]["backend"] == "tei"


# --------------------------------------------------------------------------- rerank off


def test_rerank_off_sends_nothing_and_writes_identical_bytes(
    tmp_path: Path, fake: FakeRerank
) -> None:
    bank = _Bank([0.1, 0.9, 0.5, 0.3])
    questions = [_question(qid, 1) for qid in ("ordinary-0001", "ordinary-0002")]
    outputs = []
    for label, omit in (("explicit", False), ("omitted", True)):
        out = tmp_path / label
        ticks = itertools.count()  # same scripted clock, so timing bytes match too
        summary, items = _run(
            out,
            questions,
            [_off(omit=omit), _off("base-two", omit=omit)],
            bank,
            k=2,
            clock=lambda ticks=ticks: next(ticks) * 0.001,
        )
        assert "rerank" not in summary["arms"]["base"]
        assert all("rerank" not in row and "rerank_timeout" not in row for row in items)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        assert all("rerank_backend" not in arm for arm in manifest["arms"])
        outputs.append(
            {
                name: (out / name).read_bytes()
                for name in ("summary.json", "items.jsonl", "manifest.json")
            }
        )
    assert outputs[0] == outputs[1]
    assert fake.requests == []


# --------------------------------------------------------------------------- wire format


def test_llamacpp_request_body_is_exact(tmp_path: Path, fake: FakeRerank) -> None:
    bank = _Bank([0.1, 0.2, 0.3, 0.4, 0.5], order=[4, 1, 3, 0, 2])
    endpoint = fake.url("/v1/rerank")
    arm = _on(**_cfg(endpoint, candidates=3))
    question = _question("ordinary-0003", 0)
    _run(tmp_path / "out", [question], [arm], bank, k=2)
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request["path"] == "/v1/rerank"
    assert (request["content_type"] or "").split(";")[0].strip() == "application/json"
    assert request["body"] == {
        "model": "synthetic-reranker",
        "query": question["query"],
        "documents": [bank.text(4), bank.text(1), bank.text(3)],
        "top_n": 3,
    }


def test_tei_request_body_is_exact(tmp_path: Path, fake: FakeRerank) -> None:
    bank = _Bank([0.1, 0.2, 0.3, 0.4, 0.5], order=[2, 0, 4, 1, 3])
    arm = _on(**_cfg(fake.url("/rerank"), backend="tei", candidates=4))
    question = _question("ordinary-0004", 0)
    _run(tmp_path / "out", [question], [arm], bank, k=2)
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert request["path"] == "/rerank"
    assert request["body"] == {
        "query": question["query"],
        "texts": [bank.text(2), bank.text(0), bank.text(4), bank.text(1)],
    }


def test_endpoint_path_is_used_verbatim(tmp_path: Path, fake: FakeRerank) -> None:
    bank = _Bank([0.1, 0.2])
    arm = _on(**_cfg(fake.url("/custom/score-here"), candidates=2))
    _run(tmp_path / "out", [_question("ordinary-0005", 0)], [arm], bank, k=1)
    assert [row["path"] for row in fake.requests] == ["/custom/score-here"]


# --------------------------------------------------------------------------- success


@pytest.mark.parametrize("backend", ["llama.cpp", "tei"])
def test_rerank_changes_the_order_and_hit_at_k(
    tmp_path: Path, fake: FakeRerank, backend: str
) -> None:
    # Rows come back reversed; mapping by array position would put d1 first, not d3.
    bank = _Bank([0.1, 0.2, 0.3, 0.9, 0.4])
    arm = _on(**_cfg(_endpoint(fake, backend), backend=backend, candidates=5))
    questions = [_question("ordinary-0006", 3)]
    summary, items = _run(tmp_path / "out", questions, [_off(), arm], bank, k=1)
    assert summary["arms"]["base"]["hit_at_10"] == 0
    assert summary["arms"]["rr"]["hit_at_10"] == 1
    overall = next(row for row in summary["pairs"] if row["source"] == "overall")
    assert (overall["candidate"], overall["plus"], overall["minus"]) == ("rr", 1, 0)
    row = next(item for item in items if item["arm"] == "rr")
    assert row["rerank"] == "applied"
    assert row["rerank_timeout"] is False
    assert len(fake.requests) == 1


def test_out_of_order_rows_map_by_index(tmp_path: Path, fake: FakeRerank) -> None:
    def shuffled(_n: int, body: Any, _path: str) -> Reply:
        rows = scored_payload(body)["results"]
        rows.sort(key=lambda row: (row["index"] * 7) % 5)
        return Reply(body=json.dumps({"results": rows}).encode())

    fake.script = shuffled
    bank = _Bank([0.4, 0.1, 0.8, 0.3, 0.6])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=5))
    assert _final_order(tmp_path, bank, arm, [0, 1, 2, 3, 4]) == [2, 4, 0, 3, 1]


def test_ties_are_stable_and_the_tail_is_kept(tmp_path: Path, fake: FakeRerank) -> None:
    # Head = first 4 fused hits. d4 has the highest score but sits in the tail,
    # so it is not sent and stays after the head.
    bank = _Bank([0.5, 0.9, 0.5, 0.9, 0.99, 0.0])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    assert _final_order(tmp_path, bank, arm, [0, 1, 2, 3, 4, 5]) == [1, 3, 0, 2, 4, 5]
    for body in fake.bodies():
        assert body["documents"] == [bank.text(i) for i in range(4)]


def test_all_equal_scores_keep_the_fused_order(tmp_path: Path, fake: FakeRerank) -> None:
    bank = _Bank([0.5, 0.5, 0.5, 0.5], order=[2, 0, 3, 1])
    arm = _on(**_cfg(fake.url("/rerank"), backend="tei", candidates=4))
    assert _final_order(tmp_path, bank, arm, [0, 1, 2, 3]) == [2, 0, 3, 1]


def test_batches_use_local_indices_and_a_global_stable_sort(
    tmp_path: Path, fake: FakeRerank
) -> None:
    bank = _Bank([0.1, 0.3, 0.3, 0.8, 0.3])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=5, batch_size=2))
    _run(tmp_path / "one", [_question("ordinary-0007", 3)], [arm], bank, k=1)
    batches = sorted(
        (
            [
                bank.docs.index(next(d for d in bank.docs if d["text"] == t))
                for t in body["documents"]
            ],
            body["top_n"],
        )
        for body in fake.bodies()
    )
    assert batches == [([0, 1], 2), ([2, 3], 2), ([4], 1)]
    assert {body["query"] for body in fake.bodies()} == {_question("ordinary-0007", 3)["query"]}
    assert _final_order(tmp_path, bank, arm, [0, 1, 2, 3, 4]) == [3, 1, 2, 4, 0]


@pytest.mark.parametrize("failure", ["invalid", "http_500"])
def test_one_failed_batch_falls_back_for_the_whole_head(
    tmp_path: Path, fake: FakeRerank, failure: str
) -> None:
    bank = _Bank([0.1, 0.3, 0.2, 0.8, 0.9])

    def second_batch_fails(_n: int, body: Any, _path: str) -> Reply:
        if body["documents"][0] == bank.text(2):
            if failure == "invalid":
                return Reply(
                    body=json.dumps({"results": [{"index": 0, "relevance_score": 0.5}]}).encode()
                )
            return Reply(status=500, body=f"boom {_SECRET_DOC}".encode())
        return scored(_n, body, _path)

    fake.script = second_batch_fails
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=5, batch_size=2, retries=0))
    assert _final_order(tmp_path, bank, arm, [0, 1, 2, 3, 4]) == [0, 1, 2, 3, 4]
    summary, items = _run(tmp_path / "one", [_question("ordinary-0008", 0)], [arm], bank, k=1)
    code = "reranker_invalid" if failure == "invalid" else "reranker_error"
    assert items[0]["rerank"] == code
    block = summary["arms"]["rr"]["rerank"]
    assert (block["applied"], block["fallback"]) == (0, 1)
    assert block["reasons"] == {code: 1}
    assert any(body["documents"][0] == bank.text(2) for body in fake.bodies())
    _assert_no_text(tmp_path)


# --------------------------------------------------------------------------- invalid answers


_NAN = float("nan")
_INF = float("inf")


def _mutate(kind: str, body: Any) -> Reply:
    llama = "documents" in body
    n = len(body["documents"] if llama else body["texts"])
    key = "relevance_score" if llama else "score"
    # Valid scores here would reverse the head (the last candidate scores highest).
    rows: list[Any] = [{"index": i, key: 0.1 * (i + 1)} for i in range(n)]
    wrap: Callable[[Any], Any] = (lambda r: {"results": r}) if llama else (lambda r: r)
    if kind == "missing":
        rows = rows[:-1]
    elif kind == "empty":
        rows = []
    elif kind == "duplicate":
        rows[1]["index"] = 0
    elif kind == "out_of_range":
        rows[-1]["index"] = n
    elif kind == "negative":
        rows[0]["index"] = -1
    elif kind == "index_bool":
        rows[0]["index"] = False
    elif kind == "index_str":
        rows[0]["index"] = "0"
    elif kind == "index_float":
        rows[0]["index"] = 0.0
    elif kind == "extra_row":
        rows.append({"index": n, key: 0.0})
    elif kind == "score_nan":
        rows[0][key] = _NAN
    elif kind == "score_inf":
        rows[0][key] = _INF
    elif kind == "score_neg_inf":
        rows[0][key] = -_INF
    elif kind == "score_str":
        rows[0][key] = "0.9"
    elif kind == "score_null":
        rows[0][key] = None
    elif kind == "score_bool":
        rows[0][key] = True
    elif kind == "score_missing":
        del rows[0][key]
    elif kind == "row_not_object":
        rows[0] = [0, 0.1]
    elif kind == "rows_not_list":
        rows = {"0": rows[0]}  # type: ignore[assignment]
    elif kind == "wrong_shape":
        wrap = (lambda r: r) if llama else (lambda r: {"results": r})
    elif kind == "wrong_score_key":
        other = "score" if llama else "relevance_score"
        rows = [{"index": row["index"], other: row[key]} for row in rows]
    else:
        raise AssertionError(kind)
    return Reply(body=json.dumps(wrap(rows)).encode())


_INVALID_KINDS = [
    "missing",
    "empty",
    "duplicate",
    "out_of_range",
    "negative",
    "index_bool",
    "index_str",
    "index_float",
    "extra_row",
    "score_nan",
    "score_inf",
    "score_neg_inf",
    "score_str",
    "score_null",
    "score_bool",
    "score_missing",
    "row_not_object",
    "rows_not_list",
    "wrong_shape",
    "wrong_score_key",
]


@pytest.mark.parametrize("backend", ["llama.cpp", "tei"])
@pytest.mark.parametrize("kind", _INVALID_KINDS)
def test_invalid_answers_fall_back_and_are_not_retried(
    tmp_path: Path, fake: FakeRerank, backend: str, kind: str
) -> None:
    fake.script = lambda _n, body, _path: _mutate(kind, body)
    bank = _Bank([0.1, 0.2, 0.3, 0.4])
    arm = _on(**_cfg(_endpoint(fake, backend), backend=backend, candidates=4, retries=1))
    questions = [_question("ordinary-0010", 0), _question("ordinary-0011", 3)]
    summary, items = _run(tmp_path / "out", questions, [_off(), arm], bank, k=1)
    rr = {row["id"]: row for row in items if row["arm"] == "rr"}
    # Fallback order == the rerank-off order: d0 first, d3 not in the top 1.
    assert rr["ordinary-0010"]["hit_at_10"] == 1
    assert rr["ordinary-0011"]["hit_at_10"] == 0
    assert {row["rerank"] for row in rr.values()} == {"reranker_invalid"}
    assert {row["rerank_timeout"] for row in rr.values()} == {False}
    block = summary["arms"]["rr"]["rerank"]
    assert (block["n"], block["applied"], block["fallback"], block["timeout"]) == (2, 0, 2, 0)
    assert block["reasons"] == {"reranker_invalid": 2}
    assert len(fake.requests) == 2  # one per question, no retry on an invalid answer
    _assert_no_text(tmp_path)


# --------------------------------------------------------------------------- transport errors


@pytest.mark.parametrize(
    "reply",
    [
        Reply(status=500, body=f'{{"error": "{_SECRET_DOC} leaked"}}'.encode()),
        Reply(status=404, body=b"{}"),
        Reply(body=b"{not json " + _SECRET_DOC.encode()),
        Reply(body=b""),
    ],
    ids=["http_500", "http_404", "bad_json", "empty_body"],
)
def test_http_and_json_errors_are_reranker_error(
    tmp_path: Path, fake: FakeRerank, reply: Reply
) -> None:
    fake.script = lambda _n, _body, _path: reply
    bank = _Bank([0.1, 0.2, 0.3, 0.4])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    questions = [_question("ordinary-0012", 0), _question("ordinary-0013", 3)]
    summary, items = _run(tmp_path / "out", questions, [arm], bank, k=1)
    by_id = {row["id"]: row for row in items}
    assert by_id["ordinary-0012"]["hit_at_10"] == 1
    assert by_id["ordinary-0013"]["hit_at_10"] == 0
    assert {row["rerank"] for row in items} == {"reranker_error"}
    assert {row["rerank_timeout"] for row in items} == {False}
    block = summary["arms"]["rr"]["rerank"]
    assert (block["applied"], block["fallback"], block["timeout"]) == (0, 2, 0)
    assert block["reasons"] == {"reranker_error": 2}
    _assert_no_text(tmp_path)


@pytest.mark.parametrize("retries", [0, 1])
def test_timeout_is_reranker_error_with_the_timeout_flag(
    tmp_path: Path, fake: FakeRerank, retries: int
) -> None:
    def slow(_n: int, body: Any, _path: str) -> Reply:
        return Reply(body=json.dumps(scored_payload(body)).encode(), delay=0.8)

    fake.script = slow
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4, timeout_seconds=0.2, retries=retries))
    started = time.monotonic()
    summary, items = _run(tmp_path / "out", [_question("ordinary-0014", 0)], [arm], bank, k=1)
    assert time.monotonic() - started < 0.2 * (retries + 1) + 1.5
    assert items[0]["rerank"] == "reranker_error"
    assert items[0]["rerank_timeout"] is True
    assert items[0]["hit_at_10"] == 1  # fallback: d0 stays first
    block = summary["arms"]["rr"]["rerank"]
    assert (block["fallback"], block["timeout"]) == (1, 1)
    assert block["reasons"] == {"reranker_error": 1}
    assert len(fake.requests) == retries + 1


@pytest.mark.parametrize("retries", [0, 1, 2, 3])
def test_dropped_connections_are_retried_up_to_retries(
    tmp_path: Path, fake: FakeRerank, retries: int
) -> None:
    fake.script = lambda _n, _body, _path: Reply(drop=True)
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4, retries=retries))
    summary, items = _run(tmp_path / "out", [_question("ordinary-0015", 0)], [arm], bank, k=1)
    assert len(fake.requests) == retries + 1
    assert items[0]["rerank"] == "reranker_error"
    assert items[0]["rerank_timeout"] is False
    assert summary["arms"]["rr"]["rerank"]["timeout"] == 0


def test_a_retry_that_succeeds_is_applied(tmp_path: Path, fake: FakeRerank) -> None:
    fake.script = lambda n, body, path: Reply(drop=True) if n == 0 else scored(n, body, path)
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4, retries=1))
    summary, items = _run(tmp_path / "out", [_question("ordinary-0016", 3)], [arm], bank, k=1)
    assert len(fake.requests) == 2
    assert fake.requests[0]["body"] == fake.requests[1]["body"]
    assert items[0]["rerank"] == "applied"
    assert items[0]["hit_at_10"] == 1
    assert summary["arms"]["rr"]["rerank"]["applied"] == 1


def test_empty_head_sends_nothing(tmp_path: Path, fake: FakeRerank) -> None:
    bank = _Bank([0.1, 0.2], per_question={"ordinary-0017": []})
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    summary, items = _run(tmp_path / "out", [_question("ordinary-0017", 0)], [arm], bank, k=1)
    assert fake.requests == []
    assert items[0]["rerank"] == "empty"
    assert items[0]["rerank_timeout"] is False
    block = summary["arms"]["rr"]["rerank"]
    assert (block["n"], block["applied"], block["fallback"], block["timeout"], block["empty"]) == (
        1,
        0,
        0,
        0,
        1,
    )
    assert block["reasons"] == {}


def test_backend_without_doc_texts_is_rerank_text(tmp_path: Path, fake: FakeRerank) -> None:
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    with pytest.raises(ValueError, match="^rerank_text$") as caught:
        run_questions([_question("ordinary-0018", 0)], [arm], _NoText(), split="all", k=1)
    _assert_no_text(tmp_path, str(caught.value))
    assert fake.requests == []


# --------------------------------------------------------------------------- outputs


def test_summary_items_and_manifest_carry_the_rerank_block(
    tmp_path: Path, fake: FakeRerank
) -> None:
    applied, invalid, empty = "ordinary-0020", "ordinary-0021", "ordinary-0022"

    def script(n: int, body: Any, path: str) -> Reply:
        if invalid in body["query"]:
            return _mutate("duplicate", body)
        return scored(n, body, path)

    fake.script = script
    bank = _Bank([0.1, 0.2, 0.3, 0.9], per_question={empty: []})
    endpoint = fake.url("/v1/rerank")
    arm = _on(**_cfg(endpoint, candidates=4))
    questions = [_question(applied, 3), _question(invalid, 3), _question(empty, 3)]
    out = tmp_path / "out"
    summary, items = _run(out, questions, [_off(), arm], bank, k=1)
    config = {
        "endpoint": endpoint,
        "backend": "llama.cpp",
        "model": "synthetic-reranker",
        "timeout_seconds": 5.0,
        "candidates": 4,
        "batch_size": 20,
        "retries": 1,
    }
    assert summary["arms"]["rr"]["rerank"] == {
        "config": config,
        "complete": False,
        "n": 3,
        "applied": 1,
        "fallback": 1,
        "timeout": 0,
        "empty": 1,
        "reasons": {"reranker_invalid": 1},
    }
    assert "rerank" not in summary["arms"]["base"]
    rr = {row["id"]: row for row in items if row["arm"] == "rr"}
    assert {qid: (row["rerank"], row["rerank_timeout"]) for qid, row in rr.items()} == {
        applied: ("applied", False),
        invalid: ("reranker_invalid", False),
        empty: ("empty", False),
    }
    assert rr[applied]["hit_at_10"] == 1
    assert rr[invalid]["hit_at_10"] == 0
    for row in items:
        if row["arm"] == "base":
            assert "rerank" not in row and "rerank_timeout" not in row
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    by_name = {arm_row["name"]: arm_row for arm_row in manifest["arms"]}
    assert by_name["rr"]["rerank"] is True
    assert by_name["rr"]["rerank_backend"] == config
    assert by_name["base"]["rerank"] is False
    assert "rerank_backend" not in by_name["base"]
    assert len(fake.requests) == 2
    _assert_no_text(tmp_path)


def test_rerank_timing_uses_the_clock(tmp_path: Path, fake: FakeRerank) -> None:
    ticks = itertools.count()
    clock = lambda: next(ticks) * 0.01  # noqa: E731
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    summary, _items = _run(
        tmp_path / "out", [_question("ordinary-0023", 3)], [_off(), arm], bank, k=1, clock=clock
    )
    assert summary["arms"]["rr"]["timing_ms"]["rerank"]["p50"] > 0
    assert summary["arms"]["base"]["timing_ms"]["rerank"]["p50"] == 0
    total = summary["arms"]["rr"]["timing_ms"]["total"]["p50"]
    assert math.isfinite(total) and total >= summary["arms"]["rr"]["timing_ms"]["rerank"]["p50"]


# --------------------------------------------------------------------------- held-out


def test_a_dev_run_never_sends_held_out_queries(tmp_path: Path, fake: FakeRerank) -> None:
    dev = _ids_in("dev", 3)
    held = _ids_in("held-out", 3)
    questions = [_question(qid, 3) for qid in [*dev, *held]]
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    out = tmp_path / "out"
    summary = run_questions(questions, [_off(), arm], bank, split="dev", k=1, results_dir=out)
    assert summary["n"] == 3
    queries = [body["query"] for body in fake.bodies()]
    assert sorted(queries) == sorted(_question(qid, 3)["query"] for qid in dev)
    raw = b"".join(row["raw"] for row in fake.requests)
    for qid in held:
        assert qid.encode() not in raw
    assert set(bank.queried) == set(dev)
    _assert_no_text(tmp_path)
    for qid in held:
        for path in out.iterdir():
            assert qid not in path.read_text(encoding="utf-8")


# --------------------------------------------------------------- review fixes


def test_a_dripping_server_hits_the_hard_deadline(tmp_path: Path, fake: FakeRerank) -> None:
    """Each byte arrives well inside the socket timeout; the whole answer does not."""

    def drip(_n: int, body: Any, _path: str) -> Reply:
        return Reply(body=json.dumps(scored_payload(body)).encode(), drip=0.05)

    fake.script = drip
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4, timeout_seconds=0.5, retries=0))
    started = time.monotonic()
    summary, items = _run(tmp_path / "out", [_question("ordinary-0030", 0)], [arm], bank, k=1)
    assert time.monotonic() - started < 2.0
    assert (items[0]["rerank"], items[0]["rerank_timeout"]) == ("reranker_error", True)
    assert items[0]["hit_at_10"] == 1  # fused order kept
    block = summary["arms"]["rr"]["rerank"]
    assert (block["fallback"], block["timeout"], block["complete"]) == (1, 1, False)


def test_a_timeout_on_any_attempt_sets_the_flag(tmp_path: Path, fake: FakeRerank) -> None:
    def script(n: int, body: Any, _path: str) -> Reply:
        if n == 0:
            return Reply(body=json.dumps(scored_payload(body)).encode(), delay=0.8)
        return Reply(drop=True)

    fake.script = script
    bank = _Bank([0.1, 0.2, 0.3, 0.9])
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4, timeout_seconds=0.2, retries=1))
    summary, items = _run(tmp_path / "out", [_question("ordinary-0031", 0)], [arm], bank, k=1)
    assert len(fake.requests) == 2
    assert (items[0]["rerank"], items[0]["rerank_timeout"]) == ("reranker_error", True)
    assert summary["arms"]["rr"]["rerank"]["timeout"] == 1


def test_rerank_with_a_memory_floor_is_refused() -> None:
    arm = {**_on(**_cfg("http://127.0.0.1:9/v1/rerank")), "memory_floor": 2}
    _reject(arm, "rerank_floor")
    off = {**_off(), "memory_floor": 2}
    assert validate_arm(off)["memory_floor"] == 2


def test_complete_is_true_only_without_fallbacks(tmp_path: Path, fake: FakeRerank) -> None:
    bank = _Bank([0.1, 0.2, 0.3, 0.9], per_question={"ordinary-0033": []})
    arm = _on(**_cfg(fake.url("/v1/rerank"), candidates=4))
    questions = [_question("ordinary-0032", 3), _question("ordinary-0033", 3)]
    summary, _items = _run(tmp_path / "out", questions, [arm], bank, k=1)
    block = summary["arms"]["rr"]["rerank"]
    assert (block["applied"], block["empty"], block["fallback"]) == (1, 1, 0)
    assert block["complete"] is True
