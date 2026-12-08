"""runtime.recall timeouts, fan-out cap, adapter_mode and zero-body shadow log."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports import RecallBudget
from memfw.recall import Coordinator, ProviderConfig
from memfw.runtime import (
    TWO_STAGE_PROVIDER_TIMEOUT,
    TWO_STAGE_TOTAL_TIMEOUT,
    build_runtime,
)
from memfw.runtime.recall_adapters import RecallAdapterError
from memfw.runtime.recall_shadow import append_recall_shadow, run_bounded_fanout
from memfw.runtime.recall_wiring import RecallWiring, parse_wiring

QUERY = "synthetic-query-token"
BODY = "synthetic-body-token"
TITLE = "synthetic-title-token"


def _positive_rejects(value: object) -> None:
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"provider_timeout_seconds": value}}},
            root=Path("vault-root"),
        )


def test_unset_recall_keeps_baseline_defaults(tmp_path: Path) -> None:
    wiring = parse_wiring({}, root=tmp_path)
    assert wiring == RecallWiring()
    assert wiring.provider_timeout_seconds == TWO_STAGE_PROVIDER_TIMEOUT == 3.0
    assert wiring.total_timeout_seconds == TWO_STAGE_TOTAL_TIMEOUT == 4.0
    assert wiring.source_timeouts == ()
    assert wiring.max_inflight == 1
    assert wiring.adapter_mode == "off"
    assert wiring.shadow_log is None
    assert wiring.provider_timeout_set is False
    assert wiring.total_timeout_set is False
    assert wiring.max_inflight_set is False
    empty = parse_wiring({"runtime": {"recall": {}}}, root=tmp_path)
    assert empty == RecallWiring()


def test_configured_limits_parse(tmp_path: Path) -> None:
    log = tmp_path / "outside" / "recall.jsonl"
    wiring = parse_wiring(
        {
            "runtime": {
                "recall": {
                    "provider_timeout_seconds": 1,
                    "total_timeout_seconds": 2.5,
                    "source_timeouts": {"memory": 0.4, "notes": 0.8, "conversations": 1.2},
                    "max_inflight": 2,
                    "adapter_mode": "shadow",
                    "shadow_log": str(log),
                }
            }
        },
        root=tmp_path / "vault",
    )
    assert wiring.provider_timeout_seconds == 1.0
    assert wiring.total_timeout_seconds == 2.5
    assert dict(wiring.source_timeouts) == {"memory": 0.4, "notes": 0.8, "conversations": 1.2}
    assert wiring.max_inflight == 2 and wiring.max_inflight_set is True
    assert wiring.adapter_mode == "shadow"
    assert wiring.shadow_log == log
    assert wiring.timeout_for("fts", 3.0) == 0.4
    assert wiring.timeout_for("hybrid", 3.0) == 0.4
    assert wiring.timeout_for("notes", 3.0) == 0.8
    assert wiring.timeout_for("other", 3.0) == 3.0


@pytest.mark.parametrize("value", [True, False, "1", 0, -1, math.nan, math.inf, -math.inf, None])
def test_timeout_rejects_bool_nan_and_non_positive(value: object) -> None:
    _positive_rejects(value)
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"total_timeout_seconds": value}}},
            root=Path("vault-root"),
        )


@pytest.mark.parametrize(
    "raw",
    [
        True,
        1.5,
        0,
        -3,
        "2",
        {"memory": True},
        {"memory": math.nan},
        {"memory": 0},
        {"memory": "0.2"},
        [],
        {1: 1.0},
        {"": 1.0},
    ],
)
def test_inflight_and_source_timeouts_fail_closed(raw: object) -> None:
    mapping = isinstance(raw, dict) or isinstance(raw, list)
    key = "source_timeouts" if mapping else "max_inflight"
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        key = "source_timeouts"
    with pytest.raises(RecallAdapterError):
        parse_wiring({"runtime": {"recall": {key: raw}}}, root=Path("vault-root"))


@pytest.mark.parametrize("mode", ["", "OFF", "Shadow", "yes", True, 1, None])
def test_adapter_mode_is_a_strict_enum(mode: object) -> None:
    with pytest.raises(RecallAdapterError):
        parse_wiring({"runtime": {"recall": {"adapter_mode": mode}}}, root=Path("vault-root"))


def test_shadow_log_inside_vault_is_rejected(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    inside = vault / "nested" / "recall.jsonl"
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"shadow_log": str(inside)}}},
            root=vault,
        )


def test_shadow_log_permissions_nofollow_and_zero_body(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
    vault = tmp_path / "vault"
    vault.mkdir()
    parent = tmp_path / "outside"
    path = parent / "recall.jsonl"
    digest = hashlib.sha256(QUERY.encode("utf-8")).hexdigest()
    append_recall_shadow(
        path,
        vault=vault,
        query_sha256=digest,
        mode="shadow",
        adapter="demo",
        source="memory",
        ids=("m-hold",),
        elapsed_ms=12,
        degraded=False,
        reason="",
        ts="2026-01-02T03:04:05Z",
    )
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    parent_mode = stat.S_IMODE(parent.stat().st_mode)
    assert parent_mode in (0o700, 0o750)
    text = path.read_text(encoding="utf-8")
    assert QUERY not in text
    assert BODY not in text
    assert TITLE not in text
    assert str(vault) not in text
    row = json.loads(text)
    assert row["query_sha256"] == digest
    assert row["ids"] == ["m-hold"]
    assert row["count"] == 1
    assert set(row) <= {
        "ts",
        "query_sha256",
        "mode",
        "adapter",
        "source",
        "ids",
        "count",
        "elapsed_ms",
        "degraded",
        "reason",
    }
    linked = tmp_path / "linked.jsonl"
    linked.symlink_to(path)
    with pytest.raises(RecallAdapterError):
        append_recall_shadow(
            linked,
            vault=vault,
            query_sha256=digest,
            mode="on",
            adapter="",
            source="notes",
            ids=(),
            elapsed_ms=1,
            degraded=True,
            reason="timeout",
        )
    with pytest.raises(RecallAdapterError):
        append_recall_shadow(
            vault / "inside.jsonl",
            vault=vault,
            query_sha256=digest,
            mode="on",
            adapter="",
            source="memory",
            ids=(),
            elapsed_ms=1,
            degraded=False,
            reason="",
        )


def test_bounded_fanout_timeout_does_not_drop_the_healthy_source() -> None:
    def slow() -> str:
        time.sleep(0.4)
        return "slow-secret"

    def fast() -> str:
        return "ok"

    started = time.monotonic()
    out = run_bounded_fanout(
        {"notes": slow, "memory": fast},
        max_inflight=2,
        timeouts={"notes": 0.05},
        default_timeout=1.0,
    )
    assert time.monotonic() - started < 0.35
    assert out["memory"].value == "ok" and out["memory"].degraded is False
    assert out["notes"].degraded is True and out["notes"].reason == "timeout"
    assert out["notes"].value is None


def test_max_inflight_bounds_overlap() -> None:
    state = {"current": 0, "max": 0}
    lock = threading.Lock()

    def work() -> str:
        with lock:
            state["current"] += 1
            state["max"] = max(state["max"], state["current"])
        time.sleep(0.08)
        with lock:
            state["current"] -= 1
        return "ok"

    jobs = {f"source-{index}": work for index in range(4)}
    out = run_bounded_fanout(jobs, max_inflight=1, timeouts={}, default_timeout=2.0)
    assert state["max"] == 1
    assert all(item.degraded is False and item.value == "ok" for item in out.values())


def _vault(tmp_path: Path, recall: dict[str, Any] | None) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add(TITLE, f"{BODY} {QUERY}", memory_id="m-hold", privacy="public")
    MemoryIndex(repository.index_path).rebuild(repository)
    if recall is not None:
        path = repository.root / "vault.yaml"
        path.write_text(
            path.read_text(encoding="utf-8") + "runtime:\n  recall: " + json.dumps(recall) + "\n",
            encoding="utf-8",
        )
    return repository


@pytest.fixture
def isolated_cli_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {
        "HOME": str(home),
        "PATH": os.defpath,
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
    }


def _cli_recall(repository: Repository) -> list[str]:
    return [str(Path(sys.executable).with_name("memfw")), "recall", QUERY,
            "--root", str(repository.root)]


def test_cli_recall_shadow_writes_one_line_per_process(
    tmp_path: Path, isolated_cli_env: dict[str, str],
) -> None:
    tmp_path = tmp_path.resolve()
    log = tmp_path / "outside" / "recall.jsonl"
    repository = _vault(tmp_path, {"adapter_mode": "shadow", "shadow_log": str(log)})
    argv = [*_cli_recall(repository), "--json"]
    increments = []
    previous = 0
    for _ in range(6):
        proc = subprocess.run(
            argv, env=isolated_cli_env, capture_output=True, timeout=15, check=True,
        )
        assert proc.stderr == b""
        assert [row["id"] for row in json.loads(proc.stdout)["results"]] == ["m-hold"]
        rows = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
        increments.append(len(rows) - previous)
        previous = len(rows)
    assert increments == [1] * 6
    for line in rows:
        row = json.loads(line)
        assert row["mode"] == "shadow"
        assert row["ids"] == ["m-hold"]


def _short_process_call(repository: Repository, entry: str) -> tuple[list[str], bytes | None]:
    if entry == "recall":
        return [*_cli_recall(repository), "--json"], None
    if entry == "search":
        return [str(Path(sys.executable).with_name("memfw")), "search", QUERY,
                "--mode", "two_stage", "--root", str(repository.root), "--json"], None
    argv = [str(Path(sys.executable).with_name("memfw-mcp")), "--root", str(repository.root)]
    arguments: dict[str, Any] = {"query": QUERY}
    if entry == "fleet-mcp":
        argv.append("--fleet-compat")
        tool = "recall"
    else:
        tool = "memory_search"
        arguments["mode"] = "two_stage"
    request = {"id": 1, "jsonrpc": "2.0", "method": "tools/call",
               "params": {"name": tool, "arguments": arguments}}
    return argv, (json.dumps(request) + "\n").encode()


def _short_process_response(entry: str, response: bytes) -> dict[str, Any]:
    payload = json.loads(response)
    if entry.endswith("mcp"):
        assert not payload["result"].get("isError")
        payload = json.loads(payload["result"]["content"][0]["text"])
    return payload


@pytest.mark.parametrize("entry", ["recall", "search", "native-mcp", "fleet-mcp"])
def test_short_process_drains_slow_shadow_adapter(
    tmp_path: Path, isolated_cli_env: dict[str, str], entry: str,
) -> None:
    tmp_path = tmp_path.resolve()
    (tmp_path / "r6_shadow_adapter.py").write_text(
        "import time\n"
        "from memfw.ports import Availability, Candidate\n"
        "class Adapter:\n"
        "    name = 'audit-adapter'\n"
        "    projection_version = ''\n"
        "    lexical = False\n"
        "    def available(self):\n"
        "        return Availability.ok()\n"
        "    def search(self, query, *, limit, **kwargs):\n"
        "        time.sleep(0.35)\n"
        "        return [Candidate(ref='m-adapter', ref_kind='memory_id', score=1,\n"
        "                          provider=self.name, rank=1)]\n"
        "def factory(options):\n"
        "    return Adapter()\n",
        encoding="utf-8",
    )
    isolated_cli_env["PYTHONPATH"] = os.pathsep.join(
        (str(tmp_path), isolated_cli_env["PYTHONPATH"]),
    )
    log = tmp_path / "outside" / "recall.jsonl"
    repository = _vault(tmp_path, {
        "adapter_mode": "shadow", "shadow_log": str(log),
        "adapters": [{"factory": "r6_shadow_adapter:factory"}],
    })
    repository.add("Adapter hit", "Other material", memory_id="m-adapter", privacy="public")
    MemoryIndex(repository.index_path).rebuild(repository)
    argv, request = _short_process_call(repository, entry)
    proc = subprocess.run(
        argv, input=request, env=isolated_cli_env, capture_output=True, timeout=15, check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    expected_stderr = b"memfw MCP server ready\n" if entry.endswith("mcp") else b""
    assert proc.stderr == expected_stderr
    payload = _short_process_response(entry, proc.stdout)
    assert [row["id"] for row in payload["results"]] == ["m-hold"]
    row = json.loads(log.read_text(encoding="utf-8"))
    assert row["ids"] == ["m-hold", "m-adapter"]
    assert row["count"] == 2


def test_on_shadow_log_caps_ids_without_truncating_recall(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
    log = tmp_path / "outside" / "recall.jsonl"
    repository = _vault(tmp_path, {"adapter_mode": "on", "shadow_log": str(log)})
    for number in range(27):
        repository.add(f"Public record {number}", QUERY, memory_id=f"m-row-{number:02d}")
    MemoryIndex(repository.index_path).rebuild(repository)
    response = build_runtime(repository.root, record_access=False).search(
        QUERY, limit=28, mode="two_stage",
    )
    ids = [row["id"] for row in response["results"]]
    assert len(ids) == 28
    raw = log.read_text(encoding="utf-8")
    assert QUERY not in raw
    row = json.loads(raw)
    assert row["ids"] == ids[:20]
    assert row["count"] == 20


@pytest.mark.parametrize(("timeout", "budget", "as_json"), [(0.75, 0.75, True), (5, 2, False)])
@pytest.mark.parametrize("entry", ["recall", "native-mcp", "fleet-mcp"])
def test_short_process_drops_blocked_shadow_log_after_response(
    tmp_path: Path, isolated_cli_env: dict[str, str], timeout: float, budget: float, as_json: bool,
    entry: str,
) -> None:
    tmp_path = tmp_path.resolve()
    log = tmp_path / "outside" / "recall.jsonl"
    repository = _vault(tmp_path, {
        "adapter_mode": "shadow", "shadow_log": str(log), "total_timeout_seconds": timeout,
    })
    stdout = tmp_path / "stdout"
    observed = tmp_path / "observed-stdout"
    waited = tmp_path / "waited-seconds"
    (tmp_path / "sitecustomize.py").write_text(
        "import atexit, threading, time\n"
        "from pathlib import Path\n"
        "from memfw.runtime import recall_shadow\n"
        "append = recall_shadow.append_recall_shadow\n"
        "release, finished = threading.Event(), threading.Event()\n"
        "def blocked_append(*args, **kwargs):\n"
        "    started = time.monotonic()\n"
        f"    Path({str(observed)!r}).write_bytes(Path({str(stdout)!r}).read_bytes())\n"
        "    release.wait(10)\n"
        f"    Path({str(waited)!r}).write_text(str(time.monotonic() - started))\n"
        "    try:\n"
        "        append(*args, **kwargs)\n"
        "    finally:\n"
        "        finished.set()\n"
        "@atexit.register\n"
        "def finish_after_cli_returns():\n"
        "    release.set()\n"
        "    finished.wait(1)\n"
        "recall_shadow.append_recall_shadow = blocked_append\n",
        encoding="utf-8",
    )
    isolated_cli_env["PYTHONPATH"] = os.pathsep.join(
        (str(tmp_path), isolated_cli_env["PYTHONPATH"]),
    )
    argv, request = _short_process_call(repository, entry)
    if entry == "recall" and not as_json:
        argv.remove("--json")
    with stdout.open("wb") as stream:
        proc = subprocess.run(
            argv, input=request, env=isolated_cli_env, stdout=stream, stderr=subprocess.PIPE,
            timeout=15, check=False,
        )
    assert proc.returncode == 0, proc.stderr.decode()
    ready = b"memfw MCP server ready\n" if entry.endswith("mcp") else b""
    assert proc.stderr == ready + b"shadow_log_failed\n"
    response = stdout.read_bytes()
    if entry == "recall":
        assert observed.read_bytes() == response
    if as_json or entry.endswith("mcp"):
        assert [row["id"] for row in _short_process_response(entry, response)["results"]] == [
            "m-hold",
        ]
    else:
        assert response == f"m-hold\t{TITLE}\n".encode()
    assert budget - 0.4 <= float(waited.read_text(encoding="utf-8")) < budget + 1.0
    assert not log.exists()


def test_unconfigured_runtime_keeps_coordinator_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    original = Coordinator.__init__

    def wrap(self: Coordinator, providers: Any, **kwargs: Any) -> None:
        seen["configs"] = kwargs.get("configs")
        seen["total_timeout"] = kwargs.get("total_timeout")
        seen["fanout_limit"] = kwargs.get("fanout_limit")
        original(self, providers, **kwargs)

    monkeypatch.setattr(Coordinator, "__init__", wrap)
    repository = _vault(tmp_path, None)
    runtime = build_runtime(repository.root)
    runtime.recall(
        repository,
        QUERY,
        limit=5,
        policy_name="compat_fts",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    assert seen["total_timeout"] == 4.0
    assert seen["fanout_limit"] is None
    fts = seen["configs"]["fts"]
    assert isinstance(fts, ProviderConfig)
    assert fts.budget == RecallBudget(timeout_seconds=3.0)
    assert fts.max_inflight == 1


def test_vault_recall_config_reaches_the_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path.resolve() / "outside" / "recall.jsonl"
    seen: dict[str, Any] = {}
    original = Coordinator.__init__

    def wrap(self: Coordinator, providers: Any, **kwargs: Any) -> None:
        seen["configs"] = kwargs.get("configs")
        seen["total_timeout"] = kwargs.get("total_timeout")
        seen["fanout_limit"] = kwargs.get("fanout_limit")
        original(self, providers, **kwargs)

    monkeypatch.setattr(Coordinator, "__init__", wrap)
    repository = _vault(
        tmp_path,
        {
            "provider_timeout_seconds": 1.5,
            "total_timeout_seconds": 2.5,
            "source_timeouts": {"memory": 0.7, "notes": 0.3},
            "max_inflight": 2,
            "adapter_mode": "on",
            "shadow_log": str(log),
        },
    )
    runtime = build_runtime(repository.root)
    outcome = runtime.recall(
        repository,
        QUERY,
        limit=5,
        policy_name="compat_fts",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    assert seen["total_timeout"] == 2.5
    assert seen["fanout_limit"] == 2
    fts = seen["configs"]["fts"]
    assert fts.budget.timeout_seconds == 0.7
    assert fts.max_inflight == 2
    assert log.is_file()
    text = log.read_text(encoding="utf-8")
    assert QUERY not in text and BODY not in text and TITLE not in text
    assert str(repository.root) not in text
    row = json.loads(text)
    assert row["query_sha256"] == hashlib.sha256(QUERY.encode("utf-8")).hexdigest()
    assert row["mode"] == "on"
    assert row["source"] == ""
    assert "m-hold" in row["ids"]
    assert outcome.result.ids == ["m-hold"] or "m-hold" in outcome.result.ids
    assert stat.S_IMODE(os.stat(log).st_mode) == 0o600


def _drop_timing(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _drop_timing(item)
            for key, item in value.items()
            if key not in {"total_ms", "latency_ms", "elapsed_ms"}
        }
    if isinstance(value, list):
        return [_drop_timing(item) for item in value]
    return value


def test_cli_finish_cap_discards_hung_shadow_without_a_log_line(
    tmp_path: Path, isolated_cli_env: dict[str, str],
) -> None:
    """A one-shot CLI drops a shadow job still running at the 2s finish cap.

    The adapter never returns and the shadow budget is 10s, so the cap is
    min(10, 2). That discard writes no shadow row and warns once.
    """

    tmp_path = tmp_path.resolve()
    (tmp_path / "r16_hung.py").write_text(
        "import threading\n"
        "from memfw.ports import Availability\n"
        "class Adapter:\n"
        "    name = 'adapter-hung'\n"
        "    projection_version = ''\n"
        "    lexical = False\n"
        "    def available(self):\n"
        "        return Availability.ok()\n"
        "    def search(self, query, *, limit, **kwargs):\n"
        "        threading.Event().wait()\n"
        "def factory(options):\n"
        "    return Adapter()\n",
        encoding="utf-8",
    )
    isolated_cli_env["PYTHONPATH"] = os.pathsep.join(
        (str(tmp_path), isolated_cli_env["PYTHONPATH"]),
    )
    log = tmp_path / "outside" / "shadow.jsonl"
    repository = _vault(tmp_path, None)
    config = repository.root / "vault.yaml"
    prefix = config.read_text(encoding="utf-8")
    recall = {
        "shadow_log": str(log),
        "total_timeout_seconds": 10,
        "adapters": [{"factory": "r16_hung:factory", "timeout_seconds": 10}],
    }

    def run(mode: str) -> subprocess.CompletedProcess[bytes]:
        config.write_text(
            prefix + "runtime:\n  recall: " + json.dumps({**recall, "adapter_mode": mode}) + "\n",
            encoding="utf-8",
        )
        argv, _request = _short_process_call(repository, "search")
        return subprocess.run(
            argv, env=isolated_cli_env, capture_output=True, timeout=20, check=False,
        )

    off = run("off")
    assert off.returncode == 0, off.stderr.decode()
    started = time.monotonic()
    shadow = run("shadow")
    elapsed = time.monotonic() - started
    assert shadow.returncode == 0, shadow.stderr.decode()
    assert elapsed < 8, elapsed
    assert _drop_timing(json.loads(shadow.stdout)) == _drop_timing(json.loads(off.stdout))
    rows = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    assert rows == [] and shadow.stderr.splitlines() == [b"shadow_log_failed"], (
        rows,
        shadow.stderr,
    )
