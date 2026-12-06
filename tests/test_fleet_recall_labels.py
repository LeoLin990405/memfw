"""add-fleet-recall-labels: Fleet ``recall`` fills ``recall_labels`` on memory rows.

Developer unit tests (the acceptance suite is written separately from the
spec). Synthetic vaults only; every server runs with ``fleet_compat=True``.
"""

from __future__ import annotations

import contextlib
import io
import json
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


def _vault(tmp_path: Path, *, question_privacy: str = "public") -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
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


def _set_switch(repository: Repository, value: str) -> None:
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + f"mcp:\n  fleet_recall_labels: {value}\n",
        encoding="utf-8",
    )


def _recall_raw(root: Path, **arguments: Any) -> str:
    """The Fleet ``recall`` text payload, byte for byte, with ``elapsed_ms`` zeroed."""

    gateway = Gateway(root, fleet_compat=True, app="probe")
    out = io.StringIO()
    args = {"query": QUERY, "limit": 20, **arguments}
    with contextlib.redirect_stdout(out):
        gateway.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "probe"}},
        })
        gateway.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "recall", "arguments": args},
        })
    response = json.loads(out.getvalue().strip().splitlines()[-1])
    assert response["result"]["isError"] is False, response
    payload = json.loads(response["result"]["content"][0]["text"])
    payload["elapsed_ms"] = 0
    return json.dumps(payload, ensure_ascii=False, sort_keys=False)


def _recall(root: Path, **arguments: Any) -> dict[str, Any]:
    return json.loads(_recall_raw(root, **arguments))  # type: ignore[no-any-return]


def _labels(payload: dict[str, Any]) -> dict[str, list[str]]:
    return {
        row["id"]: row["recall_labels"]
        for row in payload["results"]
        if row["source"] == "memory"
    }


def _open_labels(labels: list[str]) -> list[str]:
    return [item for item in labels if item.startswith("open_question:") or item == CONFLICTED]


# --- default on ------------------------------------------------------------------


def test_conflicting_pair_labelled_by_default(tmp_path: Path) -> None:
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
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "fleet_recall_labels: false", "fleet_recall_labels: true",
        ),
        encoding="utf-8",
    )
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
    assert enabled(snap(None)) is True
    assert enabled(snap({"mcp": None})) is True
    assert enabled(snap({"mcp": {}})) is True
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
    path = repository.root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "fleet_recall_labels: false", "fleet_recall_labels: true",
        ),
        encoding="utf-8",
    )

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
