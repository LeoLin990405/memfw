"""add-fleet-recall-labels: Fleet ``recall`` fills ``recall_labels`` on memory rows.

Developer unit tests (the acceptance suite is written separately from the
spec). Synthetic vaults only; every server runs with ``fleet_compat=True``.
"""

from __future__ import annotations

import contextlib
import io
import json
import random
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pytest

import memfw.runtime.fleet_compat as fleet_compat
from memfw.core.epistemic import OPEN_QUESTION_TYPE
from memfw.core.models import Layer
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.notes import NotesIndex
from memfw.recall import FilterPolicy
from memfw.recall.builtin import open_question_labels_for
from tests.conversation_fixtures import turn, write_store

PORT = "concept:zorbix-port"
QUESTION = "q-zorbix"
OPEN = f"open_question:{QUESTION}"
CONFLICTED = "conflicted"
QUERY = "zorbix"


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


def _vault(
    tmp_path: Path, *, question_privacy: str = "public", labels: bool = True,
) -> Repository:
    """The synthetic vault; ``labels`` writes ``mcp.fleet_recall_labels: true`` (default off)."""

    repository = Repository(tmp_path / "vault")
    repository.init()
    if labels:
        _set_switch(repository, "true")
    add = repository.add
    add("Zorbix A", "the zorbix service port is 8080", memory_id="m-a", about=[PORT],
        privacy="public")
    add("Zorbix B", "the zorbix service port is 9090", memory_id="m-b", about=[PORT],
        privacy="public")
    add("Zorbix runbook", "zorbix runbook notes", memory_id="m-run", about=[PORT],
        privacy="public")
    add("Zorbix other", "zorbix backup notes", memory_id="m-other",
        about=["concept:zorbix-backup"], privacy="public")
    add(
        "Zorbix port unknown",
        "two zorbix memories disagree on the port",
        memory_id=QUESTION,
        about=[PORT],
        privacy=question_privacy,
        memory_type=OPEN_QUESTION_TYPE,
        open_question={"question": "which zorbix port", "conflicts": ["m-a", "m-b"]},
    )
    return repository


def _indexed(repository: Repository) -> Repository:
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


_SWITCH_BLOCK = re.compile(r"mcp:\n  fleet_recall_labels: .*\n\Z")


def _clear_switch(repository: Repository) -> None:
    path = repository.root / "vault.yaml"
    path.write_text(_SWITCH_BLOCK.sub("", path.read_text(encoding="utf-8")), encoding="utf-8")


def _set_switch(repository: Repository, value: str) -> None:
    """Set ``mcp.fleet_recall_labels`` to the YAML text ``value`` (replacing any)."""

    _clear_switch(repository)
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + f"mcp:\n  fleet_recall_labels: {value}\n",
        encoding="utf-8",
    )


def _fleet(root: Path, **kwargs: Any) -> Gateway:
    gateway = Gateway(root, fleet_compat=True, app="probe", **kwargs)
    with contextlib.redirect_stdout(io.StringIO()):
        gateway.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "probe"}},
        })
    return gateway


def _recall_raw(root: Path, *, gateway: Gateway | None = None, **arguments: Any) -> str:
    """The Fleet ``recall`` text payload, byte for byte, with ``elapsed_ms`` zeroed."""

    gateway = gateway if gateway is not None else _fleet(root)
    out = io.StringIO()
    args = {"query": QUERY, "limit": 20, **arguments}
    with contextlib.redirect_stdout(out):
        gateway.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "recall", "arguments": args},
        })
    response = json.loads(out.getvalue().strip().splitlines()[-1])
    assert response["result"]["isError"] is False, response
    payload = json.loads(response["result"]["content"][0]["text"])
    payload["elapsed_ms"] = 0
    return json.dumps(payload, ensure_ascii=False, sort_keys=False)


def _recall(root: Path, *, gateway: Gateway | None = None, **arguments: Any) -> dict[str, Any]:
    return json.loads(_recall_raw(root, gateway=gateway, **arguments))  # type: ignore[no-any-return]


def _labels(payload: dict[str, Any]) -> dict[str, list[str]]:
    return {
        row["id"]: row["recall_labels"]
        for row in payload["results"]
        if row["source"] == "memory"
    }


def _open_labels(labels: list[str]) -> list[str]:
    return [item for item in labels if item.startswith("open_question:") or item == CONFLICTED]


# --- switched on ------------------------------------------------------------------


def test_default_is_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _indexed(_vault(tmp_path, labels=False))

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("labels computed with the key absent")

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", boom)
    payload = _recall(repository.root)
    assert all(labels == [] for labels in _labels(payload).values())
    assert payload["degraded"] == {}
    assert fleet_compat.FLEET_RECALL_LABELS_DEFAULT is False


def test_conflicting_pair_labelled_when_on(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path))
    payload = _recall(repository.root)
    labels = _labels(payload)
    assert labels["m-a"] == [OPEN, CONFLICTED]
    assert labels["m-b"] == [OPEN, CONFLICTED]
    assert labels["m-run"] == [OPEN]  # about-match only
    assert labels["m-other"] == []
    assert labels[QUESTION] == []  # a question never labels itself
    assert payload["degraded"] == {}
    assert "memory_labels" not in payload["sources"]


def test_labels_match_native_memory_search(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path))
    fleet = _labels(_recall(repository.root))
    native = Gateway(
        repository.root, tenant="", entity_enabled=False, allowed_sources=(),
    ).search(QUERY, limit=20, mode="fts", labels=True)
    native_labels = {row["id"]: row["recall_labels"] for row in native["results"]}
    assert set(fleet) <= set(native_labels)
    for memory_id, labels in fleet.items():
        assert _open_labels(labels) == native_labels[memory_id], memory_id


def test_policy_labels_stay_first(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add(
        "Zorbix rule", "always check the zorbix port", memory_id="a-rule",
        layer=Layer.ANCHOR, about=[PORT], privacy="public",
    )
    _indexed(repository)
    _set_switch(repository, "false")
    off = _labels(_recall(repository.root))["a-rule"]
    _set_switch(repository, "true")
    on = _labels(_recall(repository.root))["a-rule"]
    assert on == [*off, OPEN]


# --- the switch ------------------------------------------------------------------


@pytest.mark.parametrize("value", ["false", "'yes'", "1", "null", "[]", "'true'"])
def test_switch_off_or_not_boolean_matches_unlabelled_output(tmp_path: Path, value: str) -> None:
    repository = _indexed(_vault(tmp_path))
    on = _recall(repository.root)
    _set_switch(repository, value)
    off_raw = _recall_raw(repository.root)
    off = json.loads(off_raw)
    assert all(labels == [] for labels in _labels(off).values())
    # Same bytes as the labelled reply once the added labels are taken out again.
    for row in on["results"]:
        if row["source"] == "memory":
            added = set(_open_labels(row["recall_labels"]))
            row["recall_labels"] = [item for item in row["recall_labels"] if item not in added]
    assert json.dumps(on, ensure_ascii=False) == off_raw


def test_switch_true_is_on(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path))
    _set_switch(repository, "true")
    assert _labels(_recall(repository.root))["m-a"] == [OPEN, CONFLICTED]


def test_switch_off_never_reads_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _indexed(_vault(tmp_path))
    _set_switch(repository, "false")

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("labels computed while switched off")

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", boom)
    payload = _recall(repository.root)
    assert payload["degraded"] == {}


def test_enabled_helper_values() -> None:
    from memfw.runtime.vault_yaml import VaultYamlSnapshot

    def snap(config: Any, error: Literal["", "config_unreadable"] = "") -> VaultYamlSnapshot:
        return VaultYamlSnapshot(config=config, error_code=error)

    enabled = fleet_compat._fleet_recall_labels_enabled
    assert enabled(None) is False
    assert enabled(snap({}, "config_unreadable")) is False
    assert enabled(snap(None)) is False
    assert enabled(snap({"mcp": None})) is False
    assert enabled(snap({"mcp": {}})) is False
    assert enabled(snap({"mcp": {"fleet_recall_labels": True}})) is True
    bad_values: tuple[object, ...] = (False, None, "true", 1, 0, [], {})
    for bad in bad_values:
        assert enabled(snap({"mcp": {"fleet_recall_labels": bad}})) is False, bad


# --- visibility of the question ----------------------------------------------------


def test_private_question_gives_no_label(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path, question_privacy="local-private"))
    payload = _recall(repository.root)
    dumped = json.dumps(payload)
    assert QUESTION not in dumped
    assert all(_open_labels(labels) == [] for labels in _labels(payload).values())


def test_private_question_labels_with_local_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared,local-private")
    repository = _indexed(_vault(tmp_path, question_privacy="local-private"))
    assert _labels(_recall(repository.root))["m-a"] == [OPEN, CONFLICTED]


def test_resolved_question_gives_no_label(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    path = repository.root / "memories" / f"{QUESTION}.md"
    text = path.read_text(encoding="utf-8")
    assert "conflicts:" in text
    path.write_text(
        text.replace("conflicts:", "resolved_by: m-a\n  conflicts:", 1), encoding="utf-8",
    )
    _indexed(repository)
    assert all(
        _open_labels(labels) == [] for labels in _labels(_recall(repository.root)).values()
    )


def test_question_with_valid_to_gives_no_label(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    path = repository.root / "memories" / f"{QUESTION}.md"
    text = path.read_text(encoding="utf-8")
    assert "\nprivacy: public\n" in text
    path.write_text(
        text.replace(
            "\nprivacy: public\n", "\nvalid_to: '2026-01-01T00:00:00Z'\nprivacy: public\n", 1,
        ),
        encoding="utf-8",
    )
    _indexed(repository)
    assert all(
        _open_labels(labels) == [] for labels in _labels(_recall(repository.root)).values()
    )


def test_other_tenant_question_gives_no_label(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    path = repository.root / "memories" / f"{QUESTION}.md"
    text = path.read_text(encoding="utf-8")
    assert "\nprivacy: public\n" in text
    path.write_text(
        text.replace("\nprivacy: public\n", "\ntenant: other\nprivacy: public\n", 1),
        encoding="utf-8",
    )
    _indexed(repository)
    assert all(
        _open_labels(labels) == [] for labels in _labels(_recall(repository.root)).values()
    )


def test_since_does_not_hide_the_question(tmp_path: Path) -> None:
    old = datetime(2026, 1, 1, tzinfo=UTC)
    new = datetime(2026, 11, 1, tzinfo=UTC)
    root = tmp_path / "vault"
    late = Repository(root, clock=lambda: new)
    late.init()
    _set_switch(late, "true")
    late.add("Zorbix A", "the zorbix service port is 8080", memory_id="m-a", about=[PORT],
             privacy="public")
    early = Repository(root, clock=lambda: old)
    early.add(
        "Zorbix port unknown", "two zorbix memories disagree on the port",
        memory_id=QUESTION, about=[PORT], privacy="public", memory_type=OPEN_QUESTION_TYPE,
        open_question={"question": "which zorbix port", "conflicts": ["m-a"]},
    )
    _indexed(late)
    payload = _recall(root, since="2026-06-01T00:00:00+00:00")
    labels = _labels(payload)
    assert QUESTION not in labels  # ``since`` filters the question as a row
    assert labels["m-a"] == [OPEN, CONFLICTED]  # but not as a label source


# --- failure ---------------------------------------------------------------------


def test_label_failure_keeps_rows_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _indexed(_vault(tmp_path))
    _set_switch(repository, "false")
    off = _recall(repository.root)
    _set_switch(repository, "true")

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("synthetic label failure")

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", broken)
    failed = _recall(repository.root)
    assert failed["results"] == off["results"]
    assert failed["degraded"] == {"memory_labels": "source_error:memory_labels"}
    assert failed["sources"] == [*off["sources"], "memory_labels"]
    assert "source_error:memory_labels" in failed["retrieval_health"]["reasons"]
    assert failed["retrieval_health"]["mode"] == "degraded"
    assert "synthetic label failure" not in json.dumps(failed)


def test_no_memory_rows_no_label_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _indexed(_vault(tmp_path))

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("labels computed without memory rows")

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", boom)
    payload = _recall(repository.root, query="nothingmatchesthisquery")
    assert payload["results"] == []
    assert payload["degraded"] == {}


# --- the rest of the reply ---------------------------------------------------------


def _strip_open(payload: dict[str, Any]) -> dict[str, Any]:
    for row in payload["results"]:
        if row["source"] == "memory":
            added = set(_open_labels(row["recall_labels"]))
            row["recall_labels"] = [item for item in row["recall_labels"] if item not in added]
    return payload


@pytest.mark.parametrize(("limit", "intent"), [(1, "any"), (3, "fact"), (20, "progress")])
def test_order_scores_and_envelope_unchanged(tmp_path: Path, limit: int, intent: str) -> None:
    repository = _indexed(_vault(tmp_path))
    _set_switch(repository, "false")
    off_raw = _recall_raw(repository.root, limit=limit, intent=intent)
    _set_switch(repository, "true")
    on = _recall(repository.root, limit=limit, intent=intent)
    assert len(on["results"]) == min(limit, 5)
    assert json.dumps(_strip_open(on), ensure_ascii=False) == off_raw


def test_switch_is_read_per_request(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path))
    gateway = _fleet(repository.root)
    first = _labels(_recall(repository.root, gateway=gateway))
    assert first["m-a"] == [OPEN, CONFLICTED]
    _set_switch(repository, "false")
    second = _labels(_recall(repository.root, gateway=gateway))
    assert second["m-a"] == []


def test_notes_and_conversation_rows_unchanged(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    (notes_root / "zorbix.md").write_text(
        "---\ntitle: Zorbix Note\nprivacy: public\n---\n\n# Zorbix\n\nzorbix note body.\n",
        encoding="utf-8",
    )
    notes_db = tmp_path / "notes.sqlite"
    NotesIndex(notes_db).index(notes_root)
    conv_db = tmp_path / "data" / "conversations.sqlite"
    write_store(conv_db, [
        turn("probe", "s-1", 0, "user", "zorbix port question", "2026-06-10T10:00:00Z"),
    ])
    config = repository.read_config()
    config.update({
        "conversation_store": {"path": str(conv_db)},
        "conversation_share": {"enabled": True},
        "runtime": {"recall": {"notes": {
            "root": str(notes_root), "index": str(notes_db),
            "legacy_privacy": "local-private", "tenant": "",
        }}},
    })
    repository.configure(config)
    _indexed(repository)

    def others(payload: dict[str, Any]) -> list[dict[str, Any]]:
        return [row for row in payload["results"] if row["source"] != "memory"]

    on = _recall(repository.root)
    config["mcp"] = {"fleet_recall_labels": False}
    repository.configure(config)
    off = _recall(repository.root)
    assert {row["source"] for row in others(on)} == {"notes", "conversations"}
    assert others(on) == others(off)
    assert all("recall_labels" not in row for row in others(on))
    assert _labels(on)["m-a"] == [OPEN, CONFLICTED]


# --- bounds and the shared worker slot (review I-1, I-2) ------------------------------


def _rpc_raw(gateway: Gateway, method: str, msg_id: int = 9) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gateway.handle({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": {}})
    return out.getvalue().strip().splitlines()[-1]


def test_tools_list_ignores_the_switch(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path))
    absent = _rpc_raw(_fleet(repository.root), "tools/list")
    for value in ("false", "true"):
        path = repository.root / "vault.yaml"
        text = path.read_text(encoding="utf-8").split("mcp:\n")[0]
        path.write_text(text, encoding="utf-8")
        _set_switch(repository, value)
        assert _rpc_raw(_fleet(repository.root), "tools/list") == absent
    names = [tool["name"] for tool in json.loads(absent)["result"]["tools"]]
    assert "recall" in names
    native = json.loads(_rpc_raw(Gateway(repository.root, app="probe"), "tools/list"))
    assert "recall" not in [tool["name"] for tool in native["result"]["tools"]]


def test_label_budget_spent_reports_timeout_and_keeps_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _indexed(_vault(tmp_path))
    monkeypatch.setattr(fleet_compat, "FLEET_RECALL_LABELS_BUDGET_SECONDS", 0.0)
    payload = _recall(repository.root)
    assert payload["degraded"] == {"memory_labels": "source_timeout:memory_labels"}
    assert "source_timeout:memory_labels" in payload["retrieval_health"]["reasons"]
    assert {row["id"] for row in payload["results"]} >= {"m-a", "m-b", QUESTION}
    assert all(_open_labels(labels) == [] for labels in _labels(payload).values())


def test_slow_label_scan_frees_the_worker_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import memfw.recall.builtin as builtin

    repository = _vault(tmp_path)
    for index in range(30):
        repository.add(
            f"Zorbix extra question {index}", "another zorbix port question",
            memory_id=f"q-extra-{index}", about=[PORT], privacy="public",
            memory_type=OPEN_QUESTION_TYPE,
            open_question={"question": f"zorbix {index}", "conflicts": []},
        )
    config = repository.read_config()
    config["runtime"] = {"recall": {"max_inflight": 1}}
    repository.configure(config)
    _indexed(repository)
    real_is_open = builtin._is_open

    def slow_is_open(*args: Any, **kwargs: Any) -> bool:
        time.sleep(0.05)
        return real_is_open(*args, **kwargs)

    monkeypatch.setattr(builtin, "_is_open", slow_is_open)
    monkeypatch.setattr(fleet_compat, "FLEET_RECALL_LABELS_BUDGET_SECONDS", 0.2)
    gateway = _fleet(repository.root)
    first = _recall(repository.root, gateway=gateway, limit=5)
    assert first["degraded"] == {"memory_labels": "source_timeout:memory_labels"}
    # A scan that ignored the deadline would hold the only slot for ~1.5 s more.
    time.sleep(0.3)
    second = _recall(repository.root, gateway=gateway, limit=5)
    assert "memory" not in second["degraded"], second["degraded"]
    assert any(row["source"] == "memory" for row in second["results"])


def test_deadline_stops_the_question_scan(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path))
    policy = FilterPolicy(tenant="")
    with pytest.raises(TimeoutError):
        open_question_labels_for(
            repository, ["m-a"], policy, now=datetime.now(UTC),
            deadline=time.monotonic() - 1.0,
        )
    with pytest.raises(TimeoutError):
        open_question_labels_for(
            repository, ["m-a"], policy, now=datetime.now(UTC),
            deadline=time.monotonic() - 1.0, relevant_only=True,
        )


def test_relevant_only_gives_the_same_labels(tmp_path: Path) -> None:
    rng = random.Random(20261206)
    repository = Repository(tmp_path / "vault")
    repository.init()
    concepts = [f"concept:c{index}" for index in range(6)]
    memories = [f"m-{index}" for index in range(25)]
    for memory_id in memories:
        repository.add(
            memory_id, f"body {memory_id}", memory_id=memory_id,
            about=rng.sample(concepts, rng.randint(0, 2)), privacy="public",
        )
    for index in range(15):
        repository.add(
            f"question {index}", "open", memory_id=f"q-{index}",
            about=rng.sample(concepts, rng.randint(0, 2)), privacy="public",
            memory_type=OPEN_QUESTION_TYPE,
            open_question={"question": f"q {index}", "conflicts": rng.sample(memories, 2)},
        )
    _indexed(repository)
    policy = FilterPolicy(tenant="")
    now = datetime.now(UTC)
    for _ in range(20):
        hits = rng.sample(memories + [f"q-{index}" for index in range(15)], 6)
        full = open_question_labels_for(repository, hits, policy, now=now)
        narrowed = open_question_labels_for(
            repository, hits, policy, now=now, relevant_only=True,
        )
        assert narrowed == full


def test_allowed_sources_hide_other_source_questions(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    path = repository.root / "memories" / f"{QUESTION}.md"
    text = path.read_text(encoding="utf-8")
    assert "\nsource: manual\n" in text
    path.write_text(text.replace("\nsource: manual\n", "\nsource: imported\n", 1),
                    encoding="utf-8")
    _indexed(repository)
    gateway = _fleet(repository.root, allowed_sources=("manual",))
    payload = _recall(repository.root, gateway=gateway)
    assert QUESTION not in json.dumps(payload)
    assert _labels(payload)["m-a"] == []


def test_archived_question_gives_no_label(tmp_path: Path) -> None:
    """Fleet drops archived (cold or stub) rows, so an archived question labels nothing.

    Native ``labels: true`` (``compat_fts``) still counts it: Fleet is stricter here.
    """

    repository = _vault(tmp_path)
    path = repository.root / "memories" / f"{QUESTION}.md"
    text = path.read_text(encoding="utf-8")
    assert "\ntier: hot\n" in text
    path.write_text(text.replace("\ntier: hot\n", "\ntier: cold\n", 1), encoding="utf-8")
    _indexed(repository)
    assert _labels(_recall(repository.root))["m-a"] == []


def test_relevant_only_parses_only_matching_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _vault(tmp_path)
    for index in range(40):
        repository.add(
            f"Unrelated question {index}", "unrelated", memory_id=f"q-other-{index}",
            about=[f"concept:other-{index}"], privacy="public", memory_type=OPEN_QUESTION_TYPE,
            open_question={"question": f"other {index}", "conflicts": []},
        )
    _indexed(repository)
    parsed: list[str] = []
    real_get = Repository.get

    def counting_get(self: Repository, memory_id: str) -> Any:
        parsed.append(memory_id)
        return real_get(self, memory_id)

    monkeypatch.setattr(Repository, "get", counting_get)
    labels = open_question_labels_for(
        repository, ["m-a", "m-b"], FilterPolicy(tenant=""), now=datetime.now(UTC),
        relevant_only=True,
    )
    assert labels == {"m-a": (OPEN, CONFLICTED), "m-b": (OPEN, CONFLICTED)}
    assert not [memory_id for memory_id in parsed if memory_id.startswith("q-other-")]


def test_non_ascii_concepts_fall_back_to_parsing(tmp_path: Path) -> None:
    concept = "concept:端口"
    repository = Repository(tmp_path / "vault")
    repository.init()
    _set_switch(repository, "true")
    repository.add("A", "zorbix a", memory_id="m-a", about=[concept], privacy="public")
    repository.add(
        "Q", "zorbix q", memory_id=QUESTION, about=[concept], privacy="public",
        memory_type=OPEN_QUESTION_TYPE, open_question={"question": "which", "conflicts": []},
    )
    _indexed(repository)
    assert _labels(_recall(repository.root))["m-a"] == [OPEN]


def test_relevant_only_with_keep_matches_full(tmp_path: Path) -> None:
    repository = _indexed(_vault(tmp_path, question_privacy="local-private"))
    repository.add(
        "Public question", "zorbix public question", memory_id="q-public", about=[PORT],
        privacy="public", memory_type=OPEN_QUESTION_TYPE,
        open_question={"question": "public", "conflicts": ["m-run"]},
    )
    _indexed(repository)

    def keep(document: Any) -> bool:
        return str(document.privacy) == "public"

    now = datetime.now(UTC)
    hits = ["m-a", "m-b", "m-run", "m-other"]
    full = open_question_labels_for(repository, hits, FilterPolicy(tenant=""), now=now, keep=keep)
    narrowed = open_question_labels_for(
        repository, hits, FilterPolicy(tenant=""), now=now, keep=keep, relevant_only=True,
    )
    assert narrowed == full
    assert full["m-run"] == ("open_question:q-public", CONFLICTED)
    assert all(QUESTION not in " ".join(labels) for labels in full.values())


def test_non_ascii_concepts_are_prefiltered_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    concept = "concept:端口"
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("A", "a", memory_id="m-a", about=[concept], privacy="public")
    repository.add(
        "Q", "q", memory_id=QUESTION, about=[concept], privacy="public",
        memory_type=OPEN_QUESTION_TYPE, open_question={"question": "which", "conflicts": []},
    )
    for index in range(20):
        repository.add(
            f"Other {index}", "other", memory_id=f"q-other-{index}",
            about=[f"concept:其他-{index}"], privacy="public", memory_type=OPEN_QUESTION_TYPE,
            open_question={"question": f"other {index}", "conflicts": []},
        )
    _indexed(repository)
    parsed: list[str] = []
    real_get = Repository.get

    def counting_get(self: Repository, memory_id: str) -> Any:
        parsed.append(memory_id)
        return real_get(self, memory_id)

    monkeypatch.setattr(Repository, "get", counting_get)
    labels = open_question_labels_for(
        repository, ["m-a"], FilterPolicy(tenant=""), now=datetime.now(UTC), relevant_only=True,
    )
    assert labels == {"m-a": (OPEN,)}
    assert not [memory_id for memory_id in parsed if memory_id.startswith("q-other-")]


def test_escaped_question_file_is_still_parsed(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    path = repository.root / "memories" / f"{QUESTION}.md"
    text = path.read_text(encoding="utf-8")
    assert "- concept:zorbix-port\n" in text and "  - m-a\n  - m-b\n" in text
    text = text.replace("- concept:zorbix-port\n", '- "concept:zorbix\\x2dport"\n')
    text = text.replace("  - m-a\n  - m-b\n", '  - "m\\x2da"\n  - "m\\x2db"\n')
    path.write_text(text, encoding="utf-8")
    _indexed(repository)
    labels = open_question_labels_for(
        repository, ["m-a", "m-b"], FilterPolicy(tenant=""), now=datetime.now(UTC),
        relevant_only=True,
    )
    assert labels == {"m-a": (OPEN, CONFLICTED), "m-b": (OPEN, CONFLICTED)}


# --- memory_status shows the switch (planner ruling Q3) ------------------------------


def _status_info(root: Path) -> list[str]:
    gateway = _fleet(root)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        gateway.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "memory_status", "arguments": {}},
        })
    response = json.loads(out.getvalue().strip().splitlines()[-1])
    payload = json.loads(response["result"]["content"][0]["text"])
    return list(payload["info"])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, []),
        ("true", ["fleet_recall_labels:on"]),
        ("false", ["fleet_recall_labels:off"]),
        ("'true'", ["fleet_recall_labels:off", "fleet_recall_labels_not_boolean"]),
        ("1", ["fleet_recall_labels:off", "fleet_recall_labels_not_boolean"]),
        # YAML 1.1 reads bare ``yes`` / ``on`` as booleans (documented, M5).
        ("yes", ["fleet_recall_labels:on"]),
        ("on", ["fleet_recall_labels:on"]),
    ],
)
def test_memory_status_reports_the_effective_switch(
    tmp_path: Path, value: str | None, expected: list[str],
) -> None:
    repository = _indexed(_vault(tmp_path, labels=False))
    absent = _status_info(repository.root)
    if value is not None:
        _set_switch(repository, value)
    info = _status_info(repository.root)
    assert [item for item in info if item.startswith("fleet_recall_labels")] == expected
    assert [item for item in info if not item.startswith("fleet_recall_labels")] == absent


# --- r2: audit I1, I2, M2, M3 ------------------------------------------------------


@pytest.mark.parametrize(
    ("concept", "quoted"),
    [("#concept:O'Brien", "'#concept:O''Brien'"), ("@team:o'neil", "'@team:o''neil'")],
)
def test_single_quoted_concept_labels_match_native(
    tmp_path: Path, concept: str, quoted: str,
) -> None:
    """I1: memfw's writer single-quotes these concepts and doubles the apostrophe."""

    repository = Repository(tmp_path / "vault")
    repository.init()
    _set_switch(repository, "true")
    repository.add("Quorbel hit", "the quorbel memory", memory_id="m-hit", about=[concept],
                   privacy="public")
    repository.add(
        "Unrelated item", "plain words only", memory_id="q-apos", about=[concept],
        privacy="public", memory_type=OPEN_QUESTION_TYPE,
        open_question={"question": "unknown", "conflicts": []},
    )
    _indexed(repository)
    text = (repository.root / "memories" / "q-apos.md").read_text(encoding="utf-8")
    assert f"- {quoted}\n" in text and concept not in text  # the needle is not verbatim
    payload = _recall(repository.root, query="quorbel")
    # The question is not a row itself, so its own id cannot match its file.
    assert [row["id"] for row in payload["results"] if row["source"] == "memory"] == ["m-hit"]
    native = Gateway(
        repository.root, tenant="", entity_enabled=False, allowed_sources=(),
    ).search("quorbel", limit=20, mode="fts", labels=True)
    native_labels = {row["id"]: row["recall_labels"] for row in native["results"]}
    assert native_labels["m-hit"] == ["open_question:q-apos"]
    assert _open_labels(_labels(payload)["m-hit"]) == native_labels["m-hit"]
    assert payload["degraded"] == {}


@pytest.mark.load_sensitive  # audit M3: at load1 >= 100 old and new both fail
def test_memory_labels_timeout_frees_the_slot_for_the_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I2: ``source_timeouts.memory_labels`` is also the worker's deadline."""

    import threading

    import memfw.recall.builtin as builtin

    repository = _vault(tmp_path)
    for index in range(150):
        repository.add(
            f"Zorbix extra question {index}", "another zorbix port question",
            memory_id=f"q-extra-{index}", about=[PORT], privacy="public",
            memory_type=OPEN_QUESTION_TYPE,
            open_question={"question": f"zorbix {index}", "conflicts": []},
        )
    config = repository.read_config()
    config["runtime"] = {
        "recall": {"max_inflight": 1, "source_timeouts": {"memory_labels": 1.5}},
    }
    repository.configure(config)
    _indexed(repository)
    real_is_open = builtin._is_open

    def slow_is_open(*args: Any, **kwargs: Any) -> bool:
        time.sleep(0.02)
        return real_is_open(*args, **kwargs)

    monkeypatch.setattr(builtin, "_is_open", slow_is_open)
    # Without the fix the worker would scan the whole ~3 s instead of the 1.5 s cutoff.
    monkeypatch.setattr(fleet_compat, "FLEET_RECALL_LABELS_BUDGET_SECONDS", 30.0)
    started = threading.Event()
    ended = threading.Event()
    real_labels_for = open_question_labels_for

    def tracked(*args: Any, **kwargs: Any) -> Any:
        started.set()
        try:
            return real_labels_for(*args, **kwargs)
        finally:
            ended.set()

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", tracked)
    gateway = _fleet(repository.root)
    first = _recall(repository.root, gateway=gateway, limit=5)
    assert first["degraded"] == {"memory_labels": "source_timeout:memory_labels"}
    assert started.is_set(), "label worker never started; cutoff passed before the step"
    # The worker stops at the same instant the caller stopped waiting (one file late at most).
    assert ended.wait(0.5), "label worker kept running after the caller timed out"
    monkeypatch.setattr(fleet_compat, "open_question_labels_for", real_labels_for)
    monkeypatch.setattr(builtin, "_is_open", real_is_open)
    second = _recall(repository.root, gateway=gateway, limit=5)
    assert "memory" not in second["degraded"], second["degraded"]
    assert any(row["source"] == "memory" for row in second["results"])


def test_pending_transaction_reports_label_error_and_keeps_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2: a write that starts during the label step fails it instead of hiding labels."""

    repository = _indexed(_vault(tmp_path))
    _set_switch(repository, "false")
    off = _recall(repository.root)
    _set_switch(repository, "true")
    pending = repository.root / ".pending.json"
    real_labels_for = open_question_labels_for

    def concurrent_write(*args: Any, **kwargs: Any) -> Any:
        # Another process's write transaction holds ``.pending.json`` meanwhile.
        pending.write_text("{}", encoding="utf-8")
        try:
            return real_labels_for(*args, **kwargs)
        finally:
            pending.unlink()

    monkeypatch.setattr(fleet_compat, "open_question_labels_for", concurrent_write)
    failed = _recall(repository.root)
    assert failed["results"] == off["results"]
    assert failed["degraded"] == {"memory_labels": "source_error:memory_labels"}
    assert failed["sources"] == [*off["sources"], "memory_labels"]
    assert "source_error:memory_labels" in failed["retrieval_health"]["reasons"]
    assert "pending" not in json.dumps(failed)
    # Once the write is over the next request has its labels again.
    monkeypatch.setattr(fleet_compat, "open_question_labels_for", real_labels_for)
    healed = _recall(repository.root)
    assert healed["degraded"] == {}
    assert _labels(healed)["m-a"] == [OPEN, CONFLICTED]


def test_raise_pending_is_opt_in(tmp_path: Path) -> None:
    from memfw.core.errors import IntegrityError

    repository = _indexed(_vault(tmp_path))
    (repository.root / ".pending.json").write_text("{}", encoding="utf-8")
    policy = FilterPolicy(tenant="")
    now = datetime.now(UTC)
    assert open_question_labels_for(repository, ["m-a"], policy, now=now) == {}
    assert open_question_labels_for(repository, ["m-a"], policy, now=now,
                                    relevant_only=True) == {}
    with pytest.raises(IntegrityError):
        open_question_labels_for(repository, ["m-a"], policy, now=now,
                                 relevant_only=True, raise_pending=True)


def test_unparsable_file_is_skipped_not_raised_without_pending(tmp_path: Path) -> None:
    """Only a pending write fails the Fleet step; a broken file is skipped as natively."""

    repository = _indexed(_vault(tmp_path))
    (repository.root / "memories" / "z-other.md").write_text(
        "---\nid: z-other\ntenant: other\nbogus: [\n---\n\n"
        "notes on open-question handling for concept:zorbix-port\n",
        encoding="utf-8",
    )
    repository.index_path.unlink()  # the fallback scan lists the broken file too
    policy = FilterPolicy(tenant="")
    now = datetime.now(UTC)
    native = open_question_labels_for(repository, ["m-a", "m-run"], policy, now=now)
    assert native == {"m-a": (OPEN, CONFLICTED), "m-run": (OPEN,)}
    fleet = open_question_labels_for(
        repository, ["m-a", "m-run"], policy, now=now, relevant_only=True,
        raise_pending=True, deadline=time.monotonic() + 30,
    )
    assert fleet == native


def test_tagged_yaml_question_file_is_still_parsed(tmp_path: Path) -> None:
    import base64

    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Quorbel hit", "the quorbel memory", memory_id="m-hit",
                   about=["concept:flow"], privacy="public")
    repository.add(
        "Unrelated item", "plain words only", memory_id="q-bin", about=["concept:flow"],
        privacy="public", memory_type=OPEN_QUESTION_TYPE,
        open_question={"question": "unknown", "conflicts": []},
    )
    path = repository.root / "memories" / "q-bin.md"
    text = path.read_text(encoding="utf-8")
    encoded = base64.b64encode(b"concept:flow").decode("ascii")
    assert "- concept:flow\n" in text
    path.write_text(text.replace("- concept:flow\n", f"- !!binary {encoded}\n"),
                    encoding="utf-8")
    _indexed(repository)
    policy = FilterPolicy(tenant="")
    now = datetime.now(UTC)
    full = open_question_labels_for(repository, ["m-hit"], policy, now=now)
    assert full == {"m-hit": ("open_question:q-bin",)}
    assert open_question_labels_for(
        repository, ["m-hit"], policy, now=now, relevant_only=True,
    ) == full


def test_lone_surrogate_concept_turns_the_prefilter_off(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    path = repository.root / "memories" / "m-run.md"
    text = path.read_text(encoding="utf-8")
    patched = text.replace(f"- {PORT}\n", f'- {PORT}\n- "x\\ud800"\n', 1)
    assert patched != text
    path.write_text(patched, encoding="utf-8")
    _indexed(repository)
    policy = FilterPolicy(tenant="")
    now = datetime.now(UTC)
    full = open_question_labels_for(repository, ["m-a", "m-run"], policy, now=now)
    assert full == {"m-a": (OPEN, CONFLICTED), "m-run": (OPEN,)}
    assert open_question_labels_for(
        repository, ["m-a", "m-run"], policy, now=now, relevant_only=True,
    ) == full


def test_locked_index_wait_is_bounded_by_the_deadline(tmp_path: Path) -> None:
    """M3: SQLite's busy wait on a locked index stops at the label deadline."""

    import sqlite3

    from memfw.recall.builtin import _indexed_question_ids

    repository = _indexed(_vault(tmp_path))
    assert _indexed_question_ids(repository, "") == [QUESTION]
    locker = sqlite3.connect(repository.index_path, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        # 0.8.2 integration: since extend-memory-context a reader opens an index
        # with no hot journal or WAL as immutable (no lock wait at all), so the
        # locked index must also be mid-write: the change leaves a hot journal.
        locker.execute("UPDATE memory_access SET id = id")
        began = time.monotonic()
        assert _indexed_question_ids(repository, "", time.monotonic() + 0.2) is None
        assert time.monotonic() - began < 2.0  # 5 s before the fix
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            open_question_labels_for(
                repository, ["m-a"], FilterPolicy(tenant=""), now=datetime.now(UTC),
                deadline=time.monotonic() + 0.2,
            )
        assert time.monotonic() - began < 2.0
    finally:
        locker.rollback()
        locker.close()
