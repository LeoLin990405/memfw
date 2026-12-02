"""cursor rev32: BLOCKER-2/4 and CONCERN-3/4 for recall shadow log (0.8.1 HOLD)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.ports import Availability, Candidate
from memfw.runtime import build_runtime
from memfw.runtime.recall_adapters import RecallAdapterError
from memfw.runtime.recall_shadow import append_recall_shadow
from memfw.runtime.recall_wiring import parse_wiring

QUERY = "synthetic-hold-token"
BODY = "synthetic-hold-body"
TITLE = "synthetic-hold-title"
DIGEST = hashlib.sha256(QUERY.encode("utf-8")).hexdigest()
ONLY_IDS = "tests.test_cursor_081_shadowlog_hold:only_ids_factory"


class OnlyIdsProvider:
    """Adapter that returns fixed memory ids (may be absent from FTS for the query)."""

    lexical = False
    projection_version = ""

    def __init__(self, name: str, ids: list[str]) -> None:
        self.name = name
        self.ids = ids

    def available(self) -> Availability:
        return Availability.ok()

    def search(self, query: str, *, limit: int, **kwargs: Any) -> list[Candidate]:
        return [
            Candidate(
                ref=memory_id,
                ref_kind="memory_id",
                score=1.0 / rank,
                provider=self.name,
                rank=rank,
            )
            for rank, memory_id in enumerate(self.ids[:limit], start=1)
        ]


def only_ids_factory(settings: Mapping[str, Any]) -> OnlyIdsProvider:
    ids = settings.get("ids")
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError("ids must be a list of strings")
    return OnlyIdsProvider(str(settings.get("name", "only-ids")), ids)


def _write_recall(repository: Repository, recall: dict[str, Any]) -> None:
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "runtime:\n  recall: " + json.dumps(recall) + "\n",
        encoding="utf-8",
    )


def _base_vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def test_blocker2_shadow_log_omits_clearance_withheld_ids(tmp_path: Path) -> None:
    repository = _base_vault(tmp_path)
    yaml_path = repository.root / "vault.yaml"
    yaml_path.write_text(
        yaml_path.read_text(encoding="utf-8") + "legacy_privacy_default: public\n",
        encoding="utf-8",
    )
    repository.add(
        TITLE,
        f"{BODY} {QUERY}",
        memory_id="mem-secret-medical-record",
        tags=["sensitivity:private"],
    )
    MemoryIndex(repository.index_path).rebuild(repository)
    log = tmp_path / "outside" / "recall.jsonl"
    _write_recall(
        repository,
        {"adapter_mode": "on", "shadow_log": str(log)},
    )
    runtime = build_runtime(
        repository.root,
        clearance=frozenset({"public"}),
        record_access=False,
    )
    payload = runtime.search(QUERY, limit=5, mode="two_stage")
    returned = [row["id"] for row in payload["results"]]
    assert "mem-secret-medical-record" not in returned
    assert log.is_file()
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert rows
    for row in rows:
        assert "mem-secret-medical-record" not in row["ids"]
        assert row["count"] == len(row["ids"])
        assert row["count"] == 0


def test_blocker4_refuses_ancestor_symlink_before_mkdir(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    real_target = tmp_path / "real-target"
    real_target.mkdir()
    link = tmp_path / "link-to-target"
    link.symlink_to(real_target)
    path = link / "sub" / "shadow.jsonl"
    with pytest.raises(RecallAdapterError):
        append_recall_shadow(
            path,
            vault=vault,
            query_sha256=DIGEST,
            mode="shadow",
            adapter="",
            source="memory",
            ids=(),
            elapsed_ms=1,
            degraded=False,
            reason="",
        )
    assert not (real_target / "sub").exists()
    assert not (real_target / "sub" / "shadow.jsonl").exists()


def test_blocker4_allows_write_under_existing_dir_reached_via_symlink(
    tmp_path: Path,
) -> None:
    """Darwin ``/var``→``/private/var`` style: existing real dir behind a symlink."""

    vault = tmp_path / "vault"
    vault.mkdir()
    real_root = tmp_path / "private-var"
    real_root.mkdir()
    existing = real_root / "tmp"
    existing.mkdir(mode=0o755)
    var_link = tmp_path / "var"
    var_link.symlink_to(real_root)
    path = var_link / "tmp" / "shadow.jsonl"
    append_recall_shadow(
        path,
        vault=vault,
        query_sha256=DIGEST,
        mode="on",
        adapter="",
        source="memory",
        ids=("m-ok",),
        elapsed_ms=1,
        degraded=False,
        reason="",
    )
    assert (existing / "shadow.jsonl").is_file()
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755


def test_blocker4_does_not_chmod_existing_parent(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    parent = tmp_path / "existing"
    parent.mkdir(mode=0o755)
    before = stat.S_IMODE(parent.stat().st_mode)
    assert before == 0o755
    path = parent / "shadow.jsonl"
    append_recall_shadow(
        path,
        vault=vault,
        query_sha256=DIGEST,
        mode="on",
        adapter="",
        source="memory",
        ids=("m-ok",),
        elapsed_ms=1,
        degraded=False,
        reason="",
    )
    after = stat.S_IMODE(parent.stat().st_mode)
    assert after == before == 0o755
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_blocker4_fifo_is_rejected_without_hanging(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    parent = tmp_path / "fifo-parent"
    parent.mkdir(mode=0o700)
    path = parent / "shadow.fifo"
    os.mkfifo(path, 0o600)
    caught: list[BaseException] = []

    def worker() -> None:
        try:
            append_recall_shadow(
                path,
                vault=vault,
                query_sha256=DIGEST,
                mode="shadow",
                adapter="",
                source="memory",
                ids=(),
                elapsed_ms=1,
                degraded=False,
                reason="",
            )
        except BaseException as exc:  # noqa: BLE001 - surface hang vs reject
            caught.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert caught and isinstance(caught[0], RecallAdapterError)


def test_blocker4_direct_api_rejects_relative_path(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    relative = Path("relative-shadow.jsonl")
    with pytest.raises(RecallAdapterError):
        append_recall_shadow(
            relative,
            vault=vault,
            query_sha256=DIGEST,
            mode="shadow",
            adapter="",
            source="memory",
            ids=(),
            elapsed_ms=1,
            degraded=False,
            reason="",
        )


def test_blocker4_wiring_still_rejects_relative_shadow_log(tmp_path: Path) -> None:
    with pytest.raises(RecallAdapterError):
        parse_wiring(
            {"runtime": {"recall": {"shadow_log": "relative.jsonl"}}},
            root=tmp_path / "vault",
        )


def test_concern3_shadow_return_count_and_logs_adapter_hits(tmp_path: Path) -> None:
    repository = _base_vault(tmp_path)
    for index in range(4):
        repository.add(
            f"{TITLE}-{index}",
            f"{BODY} {QUERY} primary-{index}",
            memory_id=f"m-primary-{index}",
        )
    repository.add("adapter-only-a", "unrelated adapter payload a", memory_id="m-adapter-a")
    repository.add("adapter-only-b", "unrelated adapter payload b", memory_id="m-adapter-b")
    MemoryIndex(repository.index_path).rebuild(repository)
    log = tmp_path / "outside" / "recall.jsonl"
    _write_recall(
        repository,
        {
            "adapter_mode": "shadow",
            "shadow_log": str(log),
            "adapters": [
                {
                    "factory": ONLY_IDS,
                    "weight": 50.0,
                    "options": {"ids": ["m-adapter-a", "m-adapter-b"]},
                }
            ],
        },
    )
    shadow_runtime = build_runtime(repository.root, record_access=False)
    # Compare against a sibling vault with adapter_mode=off and no shadow_log.
    off_repo = Repository(tmp_path / "vault-off")
    off_repo.init()
    for index in range(4):
        off_repo.add(
            f"{TITLE}-{index}",
            f"{BODY} {QUERY} primary-{index}",
            memory_id=f"m-primary-{index}",
        )
    off_repo.add("adapter-only-a", "unrelated adapter payload a", memory_id="m-adapter-a")
    off_repo.add("adapter-only-b", "unrelated adapter payload b", memory_id="m-adapter-b")
    MemoryIndex(off_repo.index_path).rebuild(off_repo)
    _write_recall(
        off_repo,
        {
            "adapter_mode": "off",
            "adapters": [
                {
                    "factory": ONLY_IDS,
                    "weight": 50.0,
                    "options": {"ids": ["m-adapter-a", "m-adapter-b"]},
                }
            ],
        },
    )
    limit = 2
    off_payload = build_runtime(off_repo.root, record_access=False).search(
        QUERY, limit=limit, mode="two_stage"
    )
    shadow_payload = shadow_runtime.search(QUERY, limit=limit, mode="two_stage")
    assert len(shadow_payload["results"]) >= len(off_payload["results"])
    assert len(shadow_payload["results"]) == limit
    for row in shadow_payload["results"]:
        providers = set(row.get("providers") or [])
        assert providers & {"fts", "hybrid"}
        assert row["id"].startswith("m-primary-")
    assert log.is_file()
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert rows
    logged_ids = set(rows[0]["ids"])
    assert {"m-adapter-a", "m-adapter-b"} <= logged_ids


def test_concern4_reason_keeps_colon_code(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    path = tmp_path / "outside" / "recall.jsonl"
    append_recall_shadow(
        path,
        vault=vault,
        query_sha256=DIGEST,
        mode="shadow",
        adapter="demo",
        source="memory",
        ids=("m-ok",),
        elapsed_ms=1.5,
        degraded=True,
        reason="unavailable:embedder_mismatch",
    )
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["reason"] == "unavailable:embedder_mismatch"
    assert row["degraded"] is True


def test_concern4_overlong_id_is_dropped_not_failing_the_row(tmp_path: Path) -> None:
    repository = _base_vault(tmp_path)
    repository.add(TITLE, f"{BODY} {QUERY}", memory_id="m-ok")
    MemoryIndex(repository.index_path).rebuild(repository)
    log = tmp_path / "outside" / "recall.jsonl"
    _write_recall(repository, {"adapter_mode": "on", "shadow_log": str(log)})
    runtime = build_runtime(repository.root, record_access=False)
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
    # Inject an overlong id into the hits the shadow writer sees.
    from dataclasses import replace

    long_id = "m-" + ("x" * 200)
    hits = list(outcome.result.hits)
    assert hits
    bogus = replace(hits[0], memory_id=long_id)
    outcome_with_bogus = replace(
        outcome,
        result=replace(outcome.result, hits=tuple([*hits, bogus])),
    )
    errors = runtime._append_recall_shadow(  # noqa: SLF001
        runtime.recall_wiring(repository),
        repository,
        QUERY,
        "",
        outcome_with_bogus.result,
        time.monotonic(),
        (),
    )
    assert "shadow_log_failed" not in errors
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert rows
    row = rows[-1]
    assert long_id not in row["ids"]
    assert "m-ok" in row["ids"]
    assert row["count"] == len(row["ids"])
