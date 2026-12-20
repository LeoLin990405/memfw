"""Fleet ``recall`` keeps its memory slot honest when the index is locked or slow.

A request that waits on an externally held vault lock (or a slow rebuild) must
end at its own deadline with ``source_timeout:memory``. The worker it spawned
must not keep a ``max_inflight`` slot afterwards, so the next request is not
poisoned with ``source_busy:memory``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from filelock import FileLock

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.recall.kernel import RecallKernel
from memfw.runtime.runtime import Runtime
from memfw.storage.transactions import bounded_lock_wait
from tests.test_wire_fleet_notes_gateway import _call_tool

# The same budget covers both lock contention and the first unlocked cold rebuild.
# Allow for cold I/O on CI. An event keeps the slow build pending until return.
MEMORY_DEADLINE = 0.60
#: Generous bound for "returned at its own deadline" on a loaded CI machine.
RETURN_BOUND = 1.5


def _vault(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repository(root)
    repo.init()
    repo.add(
        "Calibration Memory Anchor",
        "Synthetic calibration checklist for memory recall verification.",
        memory_id="mem-cal-01",
        privacy="public",
    )
    config: dict[str, Any] = {
        "legacy_privacy_default": "public",
        "mcp": {"fleet_compat": True},
        # One slot in total: a leaked slot starves the very next request.
        "runtime": {"recall": {"source_timeouts": {"memory": MEMORY_DEADLINE}, "max_inflight": 1}},
    }
    (root / "vault.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    # The vault starts with no search index, so the first recall must rebuild it.
    assert not (root / "index.sqlite3").exists()
    return root


def _gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Gateway, Path]:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    vault = _vault(tmp_path / "vault")
    return Gateway(vault), vault


def _timed(
    timings: list[tuple[str, float]], label: str, function: Callable[..., Any]
) -> Callable[..., Any]:
    def timed(*args: Any, **kwargs: Any) -> Any:
        began = time.monotonic()
        try:
            return function(*args, **kwargs)
        finally:
            timings.append((label, time.monotonic() - began))

    return timed


def _recall(gateway: Gateway, capsys: pytest.CaptureFixture[str]) -> tuple[dict[str, Any], float]:
    began = time.monotonic()
    payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed
    return payload, time.monotonic() - began


def _assert_recovered(gateway: Gateway, capsys: pytest.CaptureFixture[str]) -> None:
    # Trace only the recovery request. A worker can finish after the response,
    # so keep the probes active until it releases its slot. Timings are inclusive.
    timings: list[tuple[str, float]] = []
    with pytest.MonkeyPatch.context() as probes:
        for target, name in (
            (Runtime, "fleet_recall_config"),
            (Runtime, "ensure_index"),
            (MemoryIndex, "rebuild"),
            (Runtime, "build_recall_kernel"),
            (RecallKernel, "search"),
        ):
            probes.setattr(target, name, _timed(timings, name, getattr(target, name)))
        recovered, elapsed = _recall(gateway, capsys)
        free = _wait_for_free_slots(gateway)
    phases = ", ".join(f"{name}={duration * 1000:.1f}ms" for name, duration in timings)
    report = f"elapsed={elapsed * 1000:.1f}ms degraded={recovered['degraded']} phases=[{phases}]"
    assert free, (gateway.runtime.recall_inflight.counts, report)
    assert recovered["degraded"] == {}, report
    assert _memory_ids(recovered) == ["mem-cal-01"], report


def _wait_for_free_slots(gateway: Gateway, within: float = 2.0) -> bool:
    registry = gateway.runtime.recall_inflight
    end = time.monotonic() + within
    while time.monotonic() < end:
        with registry.lock:
            if sum(registry.counts.values()) == 0:
                return True
        time.sleep(0.01)
    return False


def _memory_ids(payload: dict[str, Any]) -> list[str]:
    return [row["id"] for row in payload["results"] if row["source"] == "memory"]


def test_externally_locked_index_times_out_cleanly_and_next_request_recovers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway, vault = _gateway(tmp_path, monkeypatch)
    outside = FileLock(str(vault / ".memfw.lock"))  # another process' exclusive lock
    outside.acquire()
    try:
        # 1) The first request ends at its deadline with a clear status.
        payload, elapsed = _recall(gateway, capsys)
        assert MEMORY_DEADLINE - 0.05 <= elapsed < RETURN_BOUND
        assert payload["degraded"]["memory"] == "source_timeout:memory"
        assert _memory_ids(payload) == []

        # 2) Its worker gave the slot back although the lock is still held.
        assert _wait_for_free_slots(gateway), gateway.runtime.recall_inflight.counts

        # 3) So a further request is judged on its own deadline, not "busy".
        again, elapsed = _recall(gateway, capsys)
        assert MEMORY_DEADLINE - 0.05 <= elapsed < RETURN_BOUND
        assert again["degraded"]["memory"] == "source_timeout:memory"
        assert _memory_ids(again) == []
        assert _wait_for_free_slots(gateway)
        assert not (vault / "index.sqlite3").exists()
    finally:
        outside.release()

    # 4) Lock released: the very next request rebuilds the index and returns rows.
    _assert_recovered(gateway, capsys)
    assert (vault / "index.sqlite3").is_file()


def test_slow_index_build_times_out_then_next_request_returns_memory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway, _vault_root = _gateway(tmp_path, monkeypatch)
    original = MemoryIndex.rebuild
    calls: list[int] = []
    resume = threading.Event()

    def slow_rebuild(self: MemoryIndex, repository: Repository, *a: Any, **k: Any) -> int:
        calls.append(1)
        if not resume.wait(timeout=5.0):
            raise AssertionError("recall did not return while the rebuild was blocked")
        return original(self, repository, *a, **k)

    monkeypatch.setattr(MemoryIndex, "rebuild", slow_rebuild)
    try:
        payload, elapsed = _recall(gateway, capsys)
        assert MEMORY_DEADLINE - 0.05 <= elapsed < RETURN_BOUND
        assert payload["degraded"]["memory"] == "source_timeout:memory"
        assert _memory_ids(payload) == []
        assert len(calls) == 1  # the rebuild really started before the timeout
        registry = gateway.runtime.recall_inflight
        with registry.lock:
            assert registry.counts.get("source:memory_setup") == 1
    finally:
        resume.set()

    # The build is finite work: once it ends, its slot is released on its own.
    assert _wait_for_free_slots(gateway, within=5.0)
    _assert_recovered(gateway, capsys)
    assert len(calls) == 1  # the second request reused the finished index


def test_bounded_lock_wait_raises_at_deadline_and_keeps_reentry(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    outside = FileLock(str(repo.root / ".memfw.lock"))
    outside.acquire()
    try:
        began = time.monotonic()
        with pytest.raises(TimeoutError), bounded_lock_wait(began + 0.15), repo._locked():
            pytest.fail("must not enter while another holder has the lock")
        assert 0.1 <= time.monotonic() - began < RETURN_BOUND
        # A timed-out wait leaves nothing held by this thread.
        assert repo._thread_lock.acquire(blocking=False)
        repo._thread_lock.release()
    finally:
        outside.release()

    # Free lock: entered, and re-entering inside it never times out.
    with bounded_lock_wait(time.monotonic() + 0.5), repo._locked(), repo._locked():
        pass
    # An already-expired deadline still succeeds on a free lock (no spurious failure).
    with bounded_lock_wait(time.monotonic() - 1.0), repo._locked():
        pass
    # Outside the context the historic unbounded behaviour is untouched.
    holder_done = threading.Event()
    with repo._locked():
        holder_done.set()
    assert holder_done.is_set()
