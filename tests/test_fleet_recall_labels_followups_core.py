"""Follow-up regression and spec-scenario tests for Fleet recall open-question labels."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import math
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import memfw.recall.builtin as builtin
import memfw.runtime.fleet_compat as fleet_compat
from memfw.core.epistemic import OPEN_QUESTION_TYPE
from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.recall import FilterPolicy
from memfw.recall.builtin import open_question_labels_for

CONCEPT = "c-topic"
QUERY = "alpha"


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "MEMFW_MCP_FLEET_COMPAT",
        "MEMFW_MCP_CLEARANCE",
        "MEMFW_APP",
        "MEMFW_SESSION_ID",
        "FLEET_MEMORY_APP",
        "MEMFW_ROOT",
        "MEMFW_EMBEDDING_URL",
        "MEMFW_USAGE_SIGNAL",
        "MEMFW_RECORD_ACCESS",
        "MEMFW_TENANT",
    ):
        monkeypatch.delenv(var, raising=False)


def _write_md(
    memories_dir: Path,
    mem_id: str,
    title: str,
    body: str,
    *,
    about: list[str] | None = None,
    tags: list[str] | None = None,
    mem_type: str = "fact",
    conflicts: list[str] | None = None,
    extra_fm: str = "",
) -> Path:
    about_yaml = "".join(f"  - {c}\n" for c in (about or []))
    tags_yaml = "".join(f"  - {t}\n" for t in (tags or []))
    oq_yaml = ""
    if mem_type == OPEN_QUESTION_TYPE:
        conf_yaml = "".join(f"    - {c}\n" for c in (conflicts or []))
        oq_yaml = f"open_question:\n  question: {title}?\n" + (
            f"  conflicts:\n{conf_yaml}" if conf_yaml else "  conflicts: []\n"
        )
    text = (
        "---\n"
        f"id: {mem_id}\n"
        f"title: {title}\n"
        f"type: {mem_type}\n"
        "privacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\n"
        "updated_at: 2026-12-01T00:00:00Z\n"
        + (f"tags:\n{tags_yaml}" if tags_yaml else "")
        + (f"about:\n{about_yaml}" if about_yaml else "")
        + oq_yaml
        + extra_fm
        + "---\n\n"
        + body
        + "\n"
    )
    path = memories_dir / f"{mem_id}.md"
    path.write_text(text, encoding="utf-8")
    return path


def _gateway(root: Path, *, fleet_compat_mode: bool = True) -> Gateway:
    gw = Gateway(root, fleet_compat=fleet_compat_mode, app="probe")
    with contextlib.redirect_stdout(io.StringIO()):
        gw.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "probe"}},
            }
        )
    return gw


def _call(gw: Gateway, tool: str, arguments: dict[str, Any], req_id: int = 2) -> dict[str, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gw.handle(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
    resp = json.loads(out.getvalue().strip().splitlines()[-1])
    assert resp["result"]["isError"] is False, resp
    return json.loads(resp["result"]["content"][0]["text"])  # type: ignore[no-any-return]


def _is_busy(payload: dict[str, Any]) -> bool:
    degraded = payload.get("degraded") or {}
    if isinstance(degraded, dict) and any(
        isinstance(v, str) and v.startswith("source_busy:") for v in degraded.values()
    ):
        return True
    reasons = (payload.get("retrieval_health") or {}).get("reasons") or []
    return any(isinstance(r, str) and r.startswith("source_busy:") for r in reasons)


def _open_labels(labels: list[str]) -> list[str]:
    return [item for item in labels if item.startswith("open_question:") or item == "conflicted"]


# --- D2: PendingTransactionError --------------------------------------------------


def test_assert_no_pending_raises_typed_error_with_unchanged_message(tmp_path: Path) -> None:
    from memfw.core.errors import PendingTransactionError

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.pending_path.write_text("{}", encoding="utf-8")
    with pytest.raises(PendingTransactionError) as exc_info:
        repo.assert_no_pending()
    assert isinstance(exc_info.value, IntegrityError)
    assert str(exc_info.value) == "A pending transaction needs explicit `memfw recover`"


# --- R2: Parity on Fleet-visible vs Fleet-invisible questions ---------------------


def test_fleet_and_native_match_on_visible_and_anchor_only_in_native(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    _write_md(repo.memories_dir, "m-row2", "Row Two", "alpha signal peer", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-vis",
        "Visible Question",
        "unrelated body",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
        conflicts=["m-row1"],
    )
    # Anchor/alias question: native PyYAML accepts it, Fleet strict parser rejects it.
    (repo.memories_dir / "q-anchor.md").write_text(
        "---\n"
        "id: q-anchor\n"
        "title: Anchor Question\n"
        "type: open-question\n"
        "privacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\n"
        "updated_at: 2026-12-01T00:00:00Z\n"
        "about:\n"
        f"  - &c {CONCEPT}\n"
        "tags:\n"
        "  - *c\n"
        "open_question:\n"
        "  question: anchor?\n"
        "  conflicts: []\n"
        "---\n\nunrelated body\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    repo.configure(cfg)

    fleet_res = _call(_gateway(repo.root, fleet_compat_mode=True), "recall", {"query": QUERY})
    native_res = _call(
        _gateway(repo.root, fleet_compat_mode=False),
        "memory_search",
        {"query": QUERY, "mode": "fts", "labels": True, "limit": 50},
    )
    assert fleet_res["degraded"] == {}
    fleet_by_id = {
        row["id"]: _open_labels(row["recall_labels"])
        for row in fleet_res["results"]
        if row["source"] == "memory"
    }
    native_by_id = {row["id"]: _open_labels(row["recall_labels"]) for row in native_res["results"]}
    assert "open_question:q-anchor" in native_by_id["m-row1"]
    assert "open_question:q-anchor" not in fleet_by_id["m-row1"]
    assert fleet_by_id["m-row1"] == ["open_question:q-vis", "conflicted"]
    assert fleet_by_id["m-row2"] == ["open_question:q-vis"]


# --- M1: 2 MB size cap before reading ---------------------------------------------


@pytest.mark.load_sensitive
def test_m1_60mb_question_file_does_not_overrun_or_busy(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-norm",
        "Normal Question",
        "unrelated body",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    big_comment = "# " + ("x" * 99998 + "\n# ") * 100 + "\n"
    big_body = (" " * 4095 + "\n") * 12800
    huge_path = _write_md(
        repo.memories_dir,
        "q-huge",
        "Huge Question",
        big_body,
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
        extra_fm=big_comment,
    )
    assert huge_path.stat().st_size > 50 * 1024 * 1024
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    cfg["runtime"] = {"recall": {"max_inflight": 1, "source_timeouts": {"memory_labels": 0.3}}}
    repo.configure(cfg)

    gw = _gateway(repo.root)
    busy = 0
    for i in range(5):
        res = _call(gw, "recall", {"query": QUERY}, req_id=10 + i)
        if _is_busy(res):
            busy += 1
        row1 = next(r for r in res["results"] if r["id"] == "m-row1")
        assert "open_question:q-huge" not in row1["recall_labels"]
        assert "open_question:q-norm" in row1["recall_labels"]
    assert busy == 0


def test_m1_exact_2mb_is_processed_and_over_2mb_or_symlink_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])

    prefix = (
        "---\n"
        "id: q-edge\n"
        "title: Edge Question\n"
        "type: open-question\n"
        "privacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\n"
        "updated_at: 2026-12-01T00:00:00Z\n"
        "about:\n"
        f"  - {CONCEPT}\n"
        "open_question:\n"
        "  question: edge?\n"
        "  conflicts: []\n"
        "---\n\n"
    ).encode()
    exact_bytes = 2 * 1024 * 1024
    edge_path = repo.memories_dir / "q-edge.md"
    edge_path.write_bytes(prefix + b"x" * (exact_bytes - len(prefix)))
    assert edge_path.stat().st_size == exact_bytes

    over_prefix = prefix.replace(b"id: q-edge", b"id: q-over")
    over_path = repo.memories_dir / "q-over.md"
    over_path.write_bytes(over_prefix + b"x" * (exact_bytes + 1 - len(over_prefix)))
    assert over_path.stat().st_size == exact_bytes + 1

    # Also test symlink question is skipped without calling get()
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nid: q-link\ntitle: L\ntype: open-question\nprivacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\nupdated_at: 2026-12-01T00:00:00Z\n"
        f"about: [{CONCEPT}]\nopen_question:\n  question: l?\n---\n\nbody\n",
        encoding="utf-8",
    )
    (repo.memories_dir / "q-link.md").symlink_to(outside)

    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    repo.configure(cfg)

    seen_gets: list[str] = []
    orig_get = Repository.get

    def spy_get(self: Repository, memory_id: str) -> Any:
        seen_gets.append(memory_id)
        return orig_get(self, memory_id)

    monkeypatch.setattr(Repository, "get", spy_get)
    res = _call(_gateway(repo.root), "recall", {"query": QUERY})
    assert res["degraded"] == {}
    row1 = next(r for r in res["results"] if r["id"] == "m-row1")
    assert "open_question:q-edge" in row1["recall_labels"]
    assert "open_question:q-over" not in row1["recall_labels"]
    assert "open_question:q-link" not in row1["recall_labels"]
    assert "q-edge" in seen_gets
    assert "q-over" not in seen_gets
    assert "q-link" not in seen_gets


def test_m1_oversized_hit_file_is_not_read_by_fleet_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(
        repo.memories_dir,
        "q-vis",
        "Visible Question",
        "unrelated body",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    huge_hit = repo.memories_dir / "m-huge.md"
    huge_hit.write_bytes(b"---\nid: m-huge\n---\n\n" + b"a" * (2 * 1024 * 1024 + 10))
    seen_gets: list[str] = []
    orig_get = Repository.get

    def spy_get(self: Repository, memory_id: str) -> Any:
        seen_gets.append(memory_id)
        return orig_get(self, memory_id)

    monkeypatch.setattr(Repository, "get", spy_get)
    labels = open_question_labels_for(
        repo,
        ["m-huge"],
        FilterPolicy(tenant=""),
        now=datetime.now(UTC),
        relevant_only=True,
        max_bytes=fleet_compat._MAX_MEMORY_FILE_BYTES,
    )
    assert labels == {}
    assert "m-huge" not in seen_gets


# --- M2: Post-get deadline check, 0.1s grace wait, immediate retry no busy --------


def test_m2_post_get_deadline_check_stops_before_next_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-one",
        "Question One",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    orig_get = Repository.get
    clock = [100.0]
    monkeypatch.setattr(builtin.time, "monotonic", lambda: clock[0])

    def advancing_get(self: Repository, memory_id: str) -> Any:
        doc = orig_get(self, memory_id)
        if memory_id == "q-one":
            clock[0] = 105.0
        return doc

    monkeypatch.setattr(Repository, "get", advancing_get)
    with pytest.raises(TimeoutError):
        builtin.open_questions(
            repo,
            FilterPolicy(tenant=""),
            now=datetime.now(UTC),
            deadline=101.0,
        )


@pytest.mark.load_sensitive
def test_m2_immediate_retry_not_busy_and_response_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    for idx in range(15):
        _write_md(
            repo.memories_dir,
            f"q-{idx:04d}",
            f"Q {idx}",
            "unrelated",
            about=[CONCEPT],
            mem_type=OPEN_QUESTION_TYPE,
        )
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    cfg["runtime"] = {"recall": {"max_inflight": 1, "source_timeouts": {"memory_labels": 0.3}}}
    repo.configure(cfg)

    # Inject realistic ~45ms per-question parse latency (< 0.1s grace, > call gap)
    orig_get = Repository.get

    def slow_get(self: Repository, memory_id: str) -> Any:
        if memory_id.startswith("q-"):
            time.sleep(0.045)
        return orig_get(self, memory_id)

    monkeypatch.setattr(Repository, "get", slow_get)
    gw = _gateway(repo.root)

    t0 = time.monotonic()
    first = _call(gw, "recall", {"query": QUERY}, req_id=2)
    first_elapsed = time.monotonic() - t0
    assert first["degraded"].get("memory_labels") == "source_timeout:memory_labels"
    assert first_elapsed <= 0.3 + 0.1 + 0.2

    busy = 0
    for i in range(20):
        res = _call(gw, "recall", {"query": QUERY}, req_id=10 + i)
        if _is_busy(res):
            busy += 1
        assert res["degraded"].get("memory_labels") == "source_timeout:memory_labels"
        assert any(r["source"] == "memory" for r in res["results"])
    assert busy == 0


@pytest.mark.load_sensitive
def test_grace_wait_discards_late_result_and_respects_recall_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Worker finishing within 0.1s grace releases slot before return, result discarded."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-one",
        "Question One",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    cfg["runtime"] = {
        "recall": {
            "max_inflight": 1,
            "total_timeout_seconds": 0.3,
            "source_timeouts": {"memory_labels": 0.15},
        }
    }
    repo.configure(cfg)

    def slow_labels(*_args: Any, **_kwargs: Any) -> dict[str, tuple[str, ...]]:
        time.sleep(0.20)  # exceeds 0.15 cutoff by ~50ms (< 0.1s grace)
        return {"m-row1": ("open_question:q-one",)}

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", slow_labels)
    gw = _gateway(repo.root)
    t0 = time.monotonic()
    res = _call(gw, "recall", {"query": QUERY}, req_id=2)
    elapsed = time.monotonic() - t0
    # Result discarded despite finishing during grace wait; slot already released.
    assert res["degraded"] == {"memory_labels": "source_timeout:memory_labels"}
    row1 = next(r for r in res["results"] if r["id"] == "m-row1")
    assert "open_question:q-one" not in row1["recall_labels"]
    assert gw.runtime.recall_inflight.counts.get("source:memory_labels", 0) == 0
    assert elapsed <= 0.4 + 0.1


@pytest.mark.load_sensitive
def test_grace_wait_never_applies_to_non_grace_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grace wait applies ONLY to memory_labels and memory_metadata (not notes/memory)."""
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["runtime"] = {
        "recall": {
            "max_inflight": 1,
            "source_timeouts": {"memory": 0.08},
        }
    }
    repo.configure(cfg)

    release = threading.Event()
    orig_inspect = fleet_compat._inspect_live_memory_file

    def blocked_inspect(*args: Any, **kwargs: Any) -> Any:
        release.wait(1.0)
        return orig_inspect(*args, **kwargs)

    gw = _gateway(repo.root)
    monkeypatch.setattr(fleet_compat, "_inspect_live_memory_file", blocked_inspect)
    t0 = time.monotonic()
    try:
        res = _call(gw, "recall", {"query": QUERY}, req_id=2)
        elapsed = time.monotonic() - t0
        # Should NOT wait an extra 0.1s grace for "memory" source.
        assert res["degraded"].get("memory") == "source_timeout:memory"
        assert elapsed < 0.16
        # Slot still held because memory worker did not get grace wait and hasn't exited.
        assert sum(gw.runtime.recall_inflight.counts.values()) == 1
    finally:
        release.set()
        time.sleep(0.05)


# --- M5: PendingTransactionError bubbles regardless of cleanup timing -----------


def test_m5_pending_race_reports_source_error_even_if_pending_cleared_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-a", "Row Alpha", "alpha signal target", about=[CONCEPT])
    _write_md(repo.memories_dir, "m-b", "Row Beta", "alpha signal peer", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-alpha",
        "Question One",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
        conflicts=["m-a", "m-b"],
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    repo.configure(cfg)

    orig_get = Repository.get
    seen = {"done": False}

    def hooked_get(self: Repository, memory_id: str) -> Any:
        if memory_id == "q-alpha" and not seen["done"]:
            seen["done"] = True
            self.pending_path.write_text("{}", encoding="utf-8")
            try:
                return orig_get(self, memory_id)
            finally:
                self.pending_path.unlink(missing_ok=True)
        return orig_get(self, memory_id)

    monkeypatch.setattr(Repository, "get", hooked_get)
    res = _call(_gateway(repo.root), "recall", {"query": QUERY})
    assert res["degraded"] == {"memory_labels": "source_error:memory_labels"}
    assert res["retrieval_health"]["mode"] == "degraded"
    assert "source_error:memory_labels" in res["retrieval_health"]["reasons"]
    assert "pending" not in json.dumps(res).lower()
    for row in res["results"]:
        if row["source"] == "memory":
            assert _open_labels(row["recall_labels"]) == []


def test_unreadable_question_without_pending_skips_silently(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-a", "Row Alpha", "alpha signal target", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-ok",
        "Question OK",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    q_bad = _write_md(
        repo.memories_dir,
        "q-alpha",
        "Question Unreadable",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    repo.configure(cfg)
    MemoryIndex(repo.index_path).rebuild(repo)
    q_bad.chmod(0o000)
    try:
        res = _call(_gateway(repo.root), "recall", {"query": QUERY})
        assert res["degraded"] == {}
        assert str(tmp_path) not in json.dumps(res)
        row_a = next(r for r in res["results"] if r["id"] == "m-a")
        assert row_a["recall_labels"] == ["open_question:q-ok"]
    finally:
        q_bad.chmod(0o644)


# --- %TAG directive in byte prefilter ---------------------------------------------


def test_tag_directive_question_reaches_full_parse_and_matches_native(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    b64 = base64.b64encode(CONCEPT.encode("ascii")).decode("ascii")
    (repo.memories_dir / "q-tag.md").write_text(
        "---\n"
        "%TAG !e! tag:yaml.org,2002:\n"
        "--- \n"
        "id: q-tag\n"
        "title: Tag Question\n"
        "type: !e!str open-question\n"
        "privacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\n"
        "updated_at: 2026-12-01T00:00:00Z\n"
        "about:\n"
        f"  - !e!binary {b64}\n"
        "open_question:\n"
        "  question: tag?\n"
        "  conflicts: []\n"
        "---\n\nunrelated body\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    repo.configure(cfg)

    fleet_res = _call(_gateway(repo.root, fleet_compat_mode=True), "recall", {"query": QUERY})
    native_res = _call(
        _gateway(repo.root, fleet_compat_mode=False),
        "memory_search",
        {"query": QUERY, "mode": "fts", "labels": True, "limit": 50},
    )
    fleet_row = next(r for r in fleet_res["results"] if r["id"] == "m-row1")
    native_row = next(r for r in native_res["results"] if r["id"] == "m-row1")
    assert "open_question:q-tag" in fleet_row["recall_labels"]
    assert "open_question:q-tag" in native_row["recall_labels"]


def test_bad_tag_directive_question_skipped_silently(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-ok",
        "Question OK",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    (repo.memories_dir / "q-badtag.md").write_text(
        "---\n"
        "%TAG !e! tag:example.invalid,2026:\n"
        "--- \n"
        "id: q-badtag\n"
        "title: Bad Tag\n"
        "type: !e!str open-question\n"
        "privacy: public\n"
        "created_at: 2026-12-01T00:00:00Z\n"
        "updated_at: 2026-12-01T00:00:00Z\n"
        f"about: [{CONCEPT}]\n"
        "open_question:\n"
        "  question: bad?\n"
        "---\n\nunrelated\n",
        encoding="utf-8",
    )
    MemoryIndex(repo.index_path).rebuild(repo)
    cfg = repo.read_config()
    cfg["mcp"] = {"fleet_recall_labels": True}
    repo.configure(cfg)

    res = _call(_gateway(repo.root), "recall", {"query": QUERY})
    assert res["degraded"] == {}
    row1 = next(r for r in res["results"] if r["id"] == "m-row1")
    assert row1["recall_labels"] == ["open_question:q-ok"]


def test_fallback_scan_and_lstat_skip_non_regular_and_oversized(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(
        repo.memories_dir,
        "q-ok",
        "Question OK",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    (repo.memories_dir / "q-dir.md").mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("type: open-question\n", encoding="utf-8")
    (repo.memories_dir / "q-link.md").symlink_to(outside)
    (repo.memories_dir / "q-big.md").write_bytes(
        b"type: open-question\n" + b"x" * (2 * 1024 * 1024 + 1)
    )
    assert not repo.index_path.exists()
    found = builtin._scanned_question_ids(
        repo,
        deadline=math.inf,
        max_bytes=fleet_compat._MAX_MEMORY_FILE_BYTES,
    )
    assert found == ["q-ok"]


def test_read_hits_post_get_deadline_and_math_inf_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    _write_md(repo.memories_dir, "m-row1", "Row One", "alpha signal target", about=[CONCEPT])
    _write_md(
        repo.memories_dir,
        "q-one",
        "Question One",
        "unrelated",
        about=[CONCEPT],
        mem_type=OPEN_QUESTION_TYPE,
    )
    MemoryIndex(repo.index_path).rebuild(repo)

    # math.inf deadline succeeds normally
    assert open_question_labels_for(
        repo,
        ["m-row1"],
        FilterPolicy(tenant=""),
        now=datetime.now(UTC),
        deadline=math.inf,
        relevant_only=True,
        max_bytes=fleet_compat._MAX_MEMORY_FILE_BYTES,
    ) == {"m-row1": ("open_question:q-one",)}

    # Post-get deadline inside read_hits stops before open_question_index runs
    orig_get = Repository.get
    clock = [10.0]
    monkeypatch.setattr(builtin.time, "monotonic", lambda: clock[0])

    def advancing_get(self: Repository, memory_id: str) -> Any:
        doc = orig_get(self, memory_id)
        if memory_id == "m-row1":
            clock[0] = 20.0
        return doc

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("open_question_index should not run after read_hits deadline")

    monkeypatch.setattr(Repository, "get", advancing_get)
    monkeypatch.setattr(builtin, "open_question_index", fail_if_called)
    with pytest.raises(TimeoutError):
        open_question_labels_for(
            repo,
            ["m-row1"],
            FilterPolicy(tenant=""),
            now=datetime.now(UTC),
            deadline=15.0,
            relevant_only=True,
            max_bytes=fleet_compat._MAX_MEMORY_FILE_BYTES,
        )
