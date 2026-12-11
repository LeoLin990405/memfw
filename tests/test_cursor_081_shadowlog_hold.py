"""cursor rev32: BLOCKER-2/4 and CONCERN-3/4 for recall shadow log (0.8.1 HOLD)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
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
    tmp_path = tmp_path.resolve()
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
    metrics = payload["recall_metrics"]
    assert metrics["returned"] == metrics["resolved"] == 0
    assert all(report["kept"] == 0 for report in metrics["providers"])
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


@pytest.mark.parametrize("missing_subdir", [False, True])
def test_blocker4_refuses_existing_dir_reached_via_symlink(
    tmp_path: Path, missing_subdir: bool
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    real_root = tmp_path / "private-var"
    real_root.mkdir()
    existing = real_root / "tmp"
    existing.mkdir(mode=0o755)
    var_link = tmp_path / "var"
    var_link.symlink_to(real_root)
    parent = var_link / "tmp"
    if missing_subdir:
        parent /= "missing"
    with pytest.raises(RecallAdapterError, match="bad_shadow_log"):
        append_recall_shadow(
            parent / "shadow.jsonl",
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
    assert list(existing.iterdir()) == []
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755


def test_blocker4_does_not_chmod_existing_parent(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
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

    nested = parent / "new" / "nested" / "shadow.jsonl"
    append_recall_shadow(
        nested,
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
    assert stat.S_IMODE(parent.stat().st_mode) == before
    assert stat.S_IMODE(nested.parent.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested.stat().st_mode) == 0o600


def test_blocker4_fifo_is_rejected_without_hanging(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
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


@pytest.mark.parametrize("location", ["canonical", "case-alias", "outside"])
def test_cli_shadow_path_respects_vault_directory_identity(
    tmp_path: Path, location: str,
) -> None:
    tmp_path = tmp_path.resolve()
    repository = Repository(tmp_path / "CaseVault")
    repository.init()
    repository.add(TITLE, QUERY, memory_id="m-ok")
    MemoryIndex(repository.index_path).rebuild(repository)
    alias = tmp_path / "casevault"
    if location == "case-alias" and not alias.exists():
        pytest.skip("filesystem is case-sensitive")
    if location == "case-alias":
        assert alias.samefile(repository.root)
    locations = {
        "canonical": repository.root,
        "case-alias": alias,
        "outside": tmp_path / "CaseVault-outside",
    }
    log = locations[location] / "new-dir" / "shadow.jsonl"
    _write_recall(repository, {"adapter_mode": "shadow", "shadow_log": str(log)})
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        [str(Path(sys.executable).with_name("memfw")), "search", QUERY, "--mode",
         "two_stage", "--json", "--root", str(repository.root)],
        env={"HOME": str(home), "PATH": os.defpath, "TMPDIR": str(tmp_path),
             **{f"XDG_{kind}_HOME": str(home / kind.lower())
                for kind in ("CACHE", "CONFIG", "DATA", "STATE")}},
        capture_output=True, text=True, timeout=15, check=False,
    )
    if location == "outside":
        assert proc.returncode == 0, proc.stderr
        assert not proc.stderr
        assert [row["id"] for row in json.loads(proc.stdout)["results"]] == ["m-ok"]
        assert json.loads(log.read_text(encoding="utf-8"))["ids"] == ["m-ok"]
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
    else:
        assert proc.returncode == 2, proc.stderr
        assert proc.stdout == ""
        assert proc.stderr == "error: config_error\n"
        with pytest.raises(RecallAdapterError, match="bad_shadow_log"):
            parse_wiring(repository.read_config(), root=repository.root)
        assert not log.parent.exists()


def test_shadow_log_checks_opened_ancestor_before_mkdir(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
    vault = tmp_path / "vault"
    vault.mkdir()
    moved = tmp_path / "outside"

    def move_vault_after_validation() -> bool:
        if vault.exists():
            vault.rename(moved)
        return True

    with pytest.raises(RecallAdapterError, match="bad_shadow_log"):
        append_recall_shadow(
            moved / "missing" / "shadow.jsonl", vault=vault, query_sha256=DIGEST,
            mode="shadow", adapter="", source="memory", ids=(), elapsed_ms=1,
            degraded=False, reason="", may_append=move_vault_after_validation,
        )
    assert list(moved.iterdir()) == []


def test_shadow_log_refuses_system_symlink_before_mkdir(tmp_path: Path) -> None:
    if not Path("/tmp").is_symlink():
        pytest.skip("system temporary path is not a symlink")
    vault = _base_vault(tmp_path.resolve()).root
    with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
        alias = Path(temporary)
        physical = alias.resolve()
        assert alias.samefile(physical)
        data = dict(vault=vault, query_sha256=DIGEST, mode="shadow", adapter="",
                    source="memory", ids=(), elapsed_ms=1, degraded=False, reason="")
        with pytest.raises(RecallAdapterError, match="bad_shadow_log"):
            append_recall_shadow(alias / "alias-dir" / "shadow.jsonl", **data)
        assert not (physical / "alias-dir").exists()
        log = physical / "real-dir" / "shadow.jsonl"
        append_recall_shadow(log, **data)
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("unsafe_component", ["ancestor_symlink", "leaf_symlink", "file"])
def test_blocker4_log_path_failure_preserves_search(
    tmp_path: Path, unsafe_component: str
) -> None:
    tmp_path = tmp_path.resolve()
    repository = _base_vault(tmp_path)
    repository.add(TITLE, QUERY, memory_id="m-ok")
    MemoryIndex(repository.index_path).rebuild(repository)
    outside = tmp_path / "outside"
    existing = outside / "existing"
    existing.mkdir(parents=True)
    blocked = tmp_path / "blocked"
    if unsafe_component == "ancestor_symlink":
        blocked.symlink_to(outside, target_is_directory=True)
        log = blocked / "existing" / "missing" / "recall.jsonl"
    elif unsafe_component == "leaf_symlink":
        blocked.symlink_to(existing / "recall.jsonl")
        log = blocked
    else:
        blocked.write_text("sentinel", encoding="utf-8")
        log = blocked / "missing" / "recall.jsonl"
    _write_recall(repository, {"adapter_mode": "shadow", "shadow_log": str(log)})

    payload = build_runtime(repository.root, record_access=False).search(
        QUERY, limit=2, mode="two_stage"
    )

    assert [row["id"] for row in payload["results"]] == ["m-ok"]
    assert payload["degraded"] is False
    assert "shadow_log_failed" not in payload["errors"]
    assert list(existing.iterdir()) == []
    if unsafe_component == "file":
        assert blocked.read_text(encoding="utf-8") == "sentinel"


@pytest.mark.parametrize("adapter_count", [2, 24])
def test_concern3_shadow_matches_off_results_and_logs_adapter_hits(
    tmp_path: Path, adapter_count: int
) -> None:
    tmp_path = tmp_path.resolve()
    repository = _base_vault(tmp_path)
    original_config = repository.config_path.read_text(encoding="utf-8")
    for index in range(4):
        repository.add(
            f"{TITLE}-{index}",
            f"{BODY} {QUERY} primary-{index}",
            memory_id=f"m-primary-{index}",
        )
    adapter_ids = [f"m-adapter-{index:02}" for index in range(adapter_count)]
    for index, memory_id in enumerate(adapter_ids):
        repository.add(f"adapter-only-{index}", "unrelated adapter payload", memory_id=memory_id)
    MemoryIndex(repository.index_path).rebuild(repository)
    log = tmp_path / "outside" / "recall.jsonl"
    adapter = {"factory": ONLY_IDS, "weight": 50.0, "options": {"ids": adapter_ids}}
    limit = 2
    _write_recall(repository, {"adapter_mode": "off", "adapters": [adapter]})
    off_payload = build_runtime(repository.root, record_access=False).search(
        QUERY, limit=limit, mode="two_stage"
    )
    repository.config_path.write_text(original_config, encoding="utf-8")
    _write_recall(
        repository, {"adapter_mode": "shadow", "shadow_log": str(log), "adapters": [adapter]}
    )
    shadow_payload = build_runtime(repository.root, record_access=False).search(
        QUERY, limit=limit, mode="two_stage"
    )

    assert len(off_payload["results"]) == limit
    assert shadow_payload["results"] == off_payload["results"]
    assert all(row["id"].startswith("m-primary-") for row in off_payload["results"])
    assert shadow_payload["recall"] == off_payload["recall"]
    row = _read_shadow_row(log)
    assert set(adapter_ids[:18]) <= set(row["ids"])
    assert {hit["id"] for hit in off_payload["results"]} <= set(row["ids"])


def test_concern3_shadow_factory_failure_is_logged_without_affecting_primary(
    tmp_path: Path,
) -> None:
    tmp_path = tmp_path.resolve()
    repository = _base_vault(tmp_path)
    repository.add(TITLE, QUERY, memory_id="m-ok")
    MemoryIndex(repository.index_path).rebuild(repository)
    before = build_runtime(repository.root, record_access=False).search(
        QUERY, limit=2, mode="two_stage"
    )
    log = tmp_path / "recall.jsonl"
    _write_recall(
        repository,
        {"adapter_mode": "shadow", "shadow_log": str(log), "adapters": [{"factory": ONLY_IDS}]},
    )

    shadow = build_runtime(repository.root, record_access=False).search(
        QUERY, limit=2, mode="two_stage"
    )

    assert before["results"] and shadow["results"] == before["results"]
    assert shadow["recall"] == before["recall"]
    assert shadow["errors"] == before["errors"]
    row = _read_shadow_row(log)
    assert row["degraded"] is True
    assert row["reason"] == "shadow_adapter_error"


def test_concern4_reason_keeps_colon_code(tmp_path: Path) -> None:
    tmp_path = tmp_path.resolve()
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
    tmp_path = tmp_path.resolve()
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
    runtime._write_recall_shadow(  # noqa: SLF001
        runtime.recall_wiring(repository),
        repository,
        QUERY,
        "",
        [hit.memory_id for hit in (*hits, bogus)],
        outcome.result.labels.degraded,
        time.monotonic(),
        None,
    )
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert rows
    row = rows[-1]
    assert long_id not in row["ids"]
    assert "m-ok" in row["ids"]
    assert row["count"] == len(row["ids"])


def test_shadow_log_rejects_hard_link_without_mutating_inode(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    vault.mkdir()
    victim = root / "untouched.md"
    victim.write_text("sentinel", encoding="utf-8")
    victim.chmod(0o644)
    link = root / "shadow.jsonl"
    link.hardlink_to(victim)
    with pytest.raises(RecallAdapterError, match="bad_shadow_log"):
        append_recall_shadow(
            link, vault=vault, query_sha256=DIGEST, mode="shadow", adapter="",
            source="", ids=(), elapsed_ms=0, degraded=False, reason="",
        )
    assert victim.read_text(encoding="utf-8") == "sentinel"
    assert victim.stat().st_mode & 0o777 == 0o644


_FLEET_ADAPTER_CALLED = threading.Event()
_FLEET_ADAPTER_RELEASE = threading.Event()


class _FleetOnlyIdsProvider(OnlyIdsProvider):
    def search(self, query: str, *, limit: int, **kwargs: Any) -> list[Candidate]:
        _FLEET_ADAPTER_CALLED.set()
        if not _FLEET_ADAPTER_RELEASE.wait(1):
            raise RuntimeError("test adapter not released")
        return super().search(query, limit=limit, **kwargs)


def fleet_adapter_factory(options: Mapping[str, Any]) -> OnlyIdsProvider:
    return _FleetOnlyIdsProvider("only-ids", ["m-adapter"])


@pytest.mark.parametrize("mode", ["off", "shadow", "on", None])
def test_fleet_rpc_uses_configured_adapter_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str | None
) -> None:
    from memfw.mcp.server import Gateway

    root = tmp_path.resolve()
    repo = _base_vault(root)
    repo.add(TITLE, QUERY, memory_id="m-primary", privacy="public")
    repo.add("adapter-only", "unrelated material", memory_id="m-adapter", privacy="public")
    log = root / "shadow.jsonl"
    recall = {"shadow_log": str(log), "adapters": [{
        "factory": f"{__name__}:fleet_adapter_factory", "weight": 50,
    }]}
    if mode is not None:
        recall["adapter_mode"] = mode
    _write_recall(repo, recall)
    gw = Gateway(repo.root, fleet_compat=True)
    _FLEET_ADAPTER_CALLED.clear()
    _FLEET_ADAPTER_RELEASE.clear()
    if mode != "shadow":
        _FLEET_ADAPTER_RELEASE.set()
    try:
        gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "recall", "arguments": {"query": QUERY, "limit": 2},
        }})
        response = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert not response["result"].get("isError")
        payload = json.loads(response["result"]["content"][0]["text"])
        ids = {row["id"] for row in payload["results"] if row["source"] == "memory"}
        assert "m-primary" in ids
        assert ("m-adapter" in ids) is (mode in ("on", None))
        if mode == "off":
            assert not _FLEET_ADAPTER_CALLED.is_set()
        else:
            assert _FLEET_ADAPTER_CALLED.wait(1)
        if mode == "shadow":
            assert not log.exists(), "main result must precede the blocked shadow provider"
    finally:
        _FLEET_ADAPTER_RELEASE.set()
    if mode in ("on", "shadow"):
        row = _read_shadow_row(log)
        assert set(row["ids"]) == {"m-primary", "m-adapter"}
    else:
        assert not log.exists()


def _read_shadow_row(log: Path) -> dict[str, Any]:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if log.is_file():
            raw = log.read_text(encoding="utf-8")
            if raw.endswith("\n"):
                return json.loads(raw.splitlines()[-1])
        time.sleep(0.005)
    pytest.fail("shadow log row was not published")


def test_shadow_factory_that_hangs_is_abandoned_at_background_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime.runtime import Runtime

    root = tmp_path.resolve()
    repo = _base_vault(root)
    repo.add(TITLE, QUERY, memory_id="m-primary")
    log = root / "shadow.jsonl"
    _write_recall(repo, {
        "adapter_mode": "shadow", "shadow_log": str(log), "total_timeout_seconds": 0.2,
    })
    entered = threading.Event()
    release = threading.Event()

    def blocked_factory(*args: Any, **kwargs: Any) -> list[Any]:
        entered.set()
        assert release.wait(4)
        return []

    from memfw.runtime import recall_shadow

    monkeypatch.setattr(Runtime, "recall_adapters", blocked_factory)
    monkeypatch.setattr(recall_shadow, "_warned_reasons", set())
    runtime = build_runtime(repo.root, record_access=False)
    try:
        payload = runtime.search(QUERY, limit=2, mode="two_stage")
        assert entered.wait(1)
        assert [row["id"] for row in payload["results"]] == ["m-primary"]
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "timeout" not in recall_shadow._warned_reasons:
            time.sleep(0.02)
        assert "timeout" in recall_shadow._warned_reasons
        assert not log.exists() or log.read_text(encoding="utf-8").strip() == ""
    finally:
        release.set()


@pytest.mark.load_sensitive  # 0.35 s primary-path budget; G3 r6 review: IO contention in full runs
def test_fleet_recall_uses_configured_total_timeout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from memfw.mcp.server import Gateway

    root = tmp_path.resolve()
    repo = _base_vault(root)
    repo.add(TITLE, QUERY, memory_id="m-primary", privacy="public")
    repo.add("adapter-only", "unrelated material", memory_id="m-adapter", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    _write_recall(repo, {
        "adapter_mode": "on", "total_timeout_seconds": 0.35,
        "adapters": [{"factory": f"{__name__}:fleet_adapter_factory"}],
    })
    gw = Gateway(repo.root, fleet_compat=True)
    _FLEET_ADAPTER_CALLED.clear()
    _FLEET_ADAPTER_RELEASE.clear()
    release = threading.Timer(0.85, _FLEET_ADAPTER_RELEASE.set)
    release.start()
    try:
        gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "recall", "arguments": {"query": QUERY},
        }})
        response = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        payload = json.loads(response["result"]["content"][0]["text"])
        assert _FLEET_ADAPTER_CALLED.is_set()
        assert payload["degraded"]["only-ids"] == "timeout"
        assert any(row.get("id") == "m-primary" for row in payload["results"])
        assert not any(row.get("id") == "m-adapter" for row in payload["results"])
    finally:
        release.cancel()
        _FLEET_ADAPTER_RELEASE.set()
