"""TDD tests for rev6 D19 R5 (phase='query' recall_disabled & unknown-slot phase_mismatch)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from memfw.context import (
    OPTIONAL_SLOT_SPECS,
    RECALL_SLOT,
    SLOT_NAMES,
    TASK_SLOT,
    OptionalSlotSpec,
    slots_request,
)
from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.runtime import build_runtime
from memfw.runtime.context_validation import validate_context_call

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _rpc(gateway: Gateway, method: str, params: Any = None) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []

    def _capture(payload: dict[str, Any]) -> None:
        sent.append(payload)

    gateway.respond = _capture  # type: ignore[method-assign]
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    gateway.handle(msg)
    assert len(sent) == 1
    return sent[0]


def _make_vault(
    tmp_path: Path,
    *,
    extended: bool = True,
    recall: bool = False,
    task_file: Path | None = None,
) -> Path:
    vault = tmp_path / "vault"
    repo = Repository(vault, clock=lambda: NOW)
    repo.init()
    cfg = repo.read_config()
    ctx: dict[str, Any] = {}
    if extended:
        ctx["extended"] = True
    if recall:
        ctx["recall"] = True
    if task_file is not None:
        ctx["task"] = {"view_file": str(task_file), "privacy": "shared"}
    if ctx:
        cfg["runtime"] = {"context": ctx}
    repo.configure(cfg)
    return vault


# --- 1. phase="query" with recall disabled: recall_disabled takes precedence ---


@pytest.mark.parametrize(
    "slots",
    [
        None,
        ["task"],
        ["core"],
        ["bogus"],
        ["unknown-synthetic-slot"],
        ["recall"],
        ["recall", "bogus"],
        ["recall", "task"],
        [],
        "recall",
    ],
)
def test_r5_query_phase_recall_disabled_takes_precedence_over_slots(slots: Any) -> None:
    known_without_recall = (*SLOT_NAMES, TASK_SLOT)
    with pytest.raises(ValueError) as exc:
        validate_context_call(
            v=2,
            policy=None,
            slots=slots,
            if_version=None,
            slot_budgets=None,
            phase="query",
            query="find something",
            session_ref=None,
            extended=True,
            known_slots=known_without_recall,
        )
    assert str(exc.value) == "invalid_argument:phase:recall_disabled"


# --- 2. phase="query" with recall enabled: any non-query/unknown slot -> phase_mismatch ---


@pytest.mark.parametrize(
    "slots",
    [
        ["task"],
        ["core"],
        ["handoff"],
        ["topics"],
        ["bogus"],
        ["unknown-synthetic-slot"],
        ["recall", "bogus"],
        ["recall", "unknown-synthetic-slot"],
        ["recall", "task"],
        ["recall", "core"],
        ["meta"],
        [],
        ["recall", "recall"],
        "recall",
        [123],
    ],
)
def test_r5_query_phase_recall_enabled_rejects_disallowed_or_unknown_slots_with_phase_mismatch(
    slots: Any,
) -> None:
    known_with_recall = (*SLOT_NAMES, TASK_SLOT, RECALL_SLOT)
    with pytest.raises(ValueError) as exc:
        validate_context_call(
            v=2,
            policy=None,
            slots=slots,
            if_version=None,
            slot_budgets=None,
            phase="query",
            query="find something",
            session_ref=None,
            extended=True,
            known_slots=known_with_recall,
        )
    msg = str(exc.value)
    assert msg == "invalid_argument:slots:phase_mismatch"
    assert "bogus" not in msg
    assert "unknown-synthetic-slot" not in msg
    assert "unknown slot" not in msg


def test_r5_query_phase_recall_enabled_rejects_disabled_custom_query_slot_with_phase_mismatch() -> (
    None
):
    specs = dict(OPTIONAL_SLOT_SPECS)
    specs["qprobe"] = OptionalSlotSpec(
        name="qprobe", phases=("query",), timeout_s=1.0, enabled=lambda _o: False
    )
    known_with_recall = (*SLOT_NAMES, RECALL_SLOT)
    with pytest.raises(ValueError) as exc:
        validate_context_call(
            v=2,
            policy=None,
            slots=["qprobe"],
            if_version=None,
            slot_budgets=None,
            phase="query",
            query="find something",
            session_ref=None,
            extended=True,
            known_slots=known_with_recall,
            optional_slot_specs=specs,
        )
    assert str(exc.value) == "invalid_argument:slots:phase_mismatch"


@pytest.mark.parametrize("slots", [None, ["recall"]])
def test_r5_query_phase_recall_enabled_accepts_none_or_recall(slots: Any) -> None:
    known_with_recall = (*SLOT_NAMES, TASK_SLOT, RECALL_SLOT)
    req = validate_context_call(
        v=2,
        policy=None,
        slots=slots,
        if_version=None,
        slot_budgets=None,
        phase="query",
        query="  find something  ",
        session_ref=None,
        extended=True,
        known_slots=known_with_recall,
    )
    assert req.phase == "query"
    assert req.slots == (RECALL_SLOT,)
    assert req.query == "find something"


# --- 3. Byte-identical regressions: start, phase=None, closed mode, closing ---


def test_r5_regression_start_and_no_phase_and_closed_mode_preserve_unknown_slot_text() -> None:
    known_extended = (*SLOT_NAMES, RECALL_SLOT)
    with pytest.raises(ValueError) as baseline_ext:
        slots_request(2, ["unknown-synthetic-slot"], known_extended)
    expected_ext = str(baseline_ext.value)
    assert expected_ext == "unknown slot (known: core, handoff, topics, recall)"

    # phase="start" preserves legacy unknown-slot error text byte-identically
    with pytest.raises(ValueError) as start_exc:
        validate_context_call(
            v=2,
            policy=None,
            slots=["unknown-synthetic-slot"],
            if_version=None,
            slot_budgets=None,
            phase="start",
            query=None,
            session_ref=None,
            extended=True,
            known_slots=known_extended,
        )
    assert str(start_exc.value) == expected_ext

    # phase=None and phase="" preserve legacy unknown-slot error text byte-identically
    for absent_phase in (None, ""):
        with pytest.raises(ValueError) as none_exc:
            validate_context_call(
                v=2,
                policy=None,
                slots=["unknown-synthetic-slot"],
                if_version=None,
                slot_budgets=None,
                phase=absent_phase,
                query=None,
                session_ref=None,
                extended=True,
                known_slots=known_extended,
            )
        assert str(none_exc.value) == expected_ext

    # Disabled recall is query-only. L3 start rejects it as phase_mismatch
    # before the unknown-slot text. A disabled working slot is different:
    # working is legal in start, so that name stays an unknown slot.
    with pytest.raises(ValueError) as disabled_recall:
        validate_context_call(
            v=2,
            policy=None,
            slots=["recall"],
            if_version=None,
            slot_budgets=None,
            phase="start",
            query=None,
            session_ref=None,
            extended=True,
            known_slots=SLOT_NAMES,
        )
    assert str(disabled_recall.value) == "invalid_argument:slots:phase_mismatch"

    # Closed mode (extended=False) preserves legacy unknown-slot error text even if phase="query"
    with pytest.raises(ValueError) as baseline_closed:
        slots_request(2, ["unknown-synthetic-slot"], SLOT_NAMES)
    expected_closed = str(baseline_closed.value)
    assert expected_closed == "unknown slot (known: core, handoff, topics)"

    for closed_phase in (None, "query", "start", "closing"):
        with pytest.raises(ValueError) as closed_exc:
            validate_context_call(
                v=2,
                policy=None,
                slots=["unknown-synthetic-slot"],
                if_version=None,
                slot_budgets=None,
                phase=closed_phase,
                query="foo" if closed_phase == "query" else None,
                session_ref=None,
                extended=False,
                known_slots=SLOT_NAMES,
            )
        assert str(closed_exc.value) == expected_closed


def test_r5_regression_closing_phase_errors_unchanged() -> None:
    known = (*SLOT_NAMES, RECALL_SLOT)
    with pytest.raises(ValueError) as exc_ifv:
        validate_context_call(
            v=2,
            policy=None,
            slots=None,
            if_version="",
            slot_budgets=None,
            phase="closing",
            query=None,
            session_ref=None,
            extended=True,
            known_slots=known,
        )
    assert str(exc_ifv.value) == "invalid_argument:if_version:not_allowed"

    with pytest.raises(ValueError) as exc_slots:
        validate_context_call(
            v=2,
            policy=None,
            slots=["core"],
            if_version=None,
            slot_budgets=None,
            phase="closing",
            query=None,
            session_ref=None,
            extended=True,
            known_slots=known,
        )
    assert str(exc_slots.value) == "invalid_argument:slots:phase_mismatch"

    with pytest.raises(ValueError) as exc_query:
        validate_context_call(
            v=2,
            policy=None,
            slots=None,
            if_version=None,
            slot_budgets=None,
            phase="closing",
            query="x",
            session_ref=None,
            extended=True,
            known_slots=known,
        )
    assert str(exc_query.value) == "invalid_argument:query:not_allowed"

    with pytest.raises(ValueError) as exc_budgets:
        validate_context_call(
            v=2,
            policy=None,
            slots=None,
            if_version=None,
            slot_budgets={"core": 10},
            phase="closing",
            query=None,
            session_ref=None,
            extended=True,
            known_slots=known,
        )
    assert str(exc_budgets.value) == "invalid_argument:slot_budgets:not_allowed"


# --- 4. Runtime + MCP Gateway (native & fleet-compat) end-to-end checks ---


@pytest.mark.parametrize("fleet_compat", [False, True])
def test_r5_mcp_query_unknown_slot_and_recall_disabled_precedence(
    tmp_path: Path, fleet_compat: bool
) -> None:
    # recall=True: unknown slot in phase="query" -> phase_mismatch (no echo)
    vault_on = _make_vault(tmp_path / "on", extended=True, recall=True)
    gw_on = Gateway(vault_on, app="alpha", fleet_compat=fleet_compat)
    resp_on = _rpc(
        gw_on,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {
                "v": 2,
                "phase": "query",
                "slots": ["unknown-synthetic-slot"],
                "query": "foo",
            },
        },
    )
    assert resp_on["result"]["isError"] is True
    err_on = resp_on["result"]["content"][0]["text"]
    assert "invalid_argument:slots:phase_mismatch" in err_on
    assert "unknown-synthetic-slot" not in err_on

    # recall=True, phase="start": unknown slot keeps legacy wording byte-identical to phase=None
    resp_start = _rpc(
        gw_on,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "phase": "start", "slots": ["unknown-synthetic-slot"]},
        },
    )
    resp_none = _rpc(
        gw_on,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "slots": ["unknown-synthetic-slot"]},
        },
    )
    assert resp_start["result"]["isError"] is True
    assert resp_none["result"]["isError"] is True
    assert resp_start["result"]["content"][0]["text"] == resp_none["result"]["content"][0]["text"]
    assert (
        "unknown slot (known: core, handoff, topics, recall)"
        in (resp_start["result"]["content"][0]["text"])
    )

    # recall=False: recall_disabled takes precedence over unknown/disallowed slots
    vault_off = _make_vault(tmp_path / "off", extended=True, recall=False)
    gw_off = Gateway(vault_off, app="alpha", fleet_compat=fleet_compat)
    for bad_slots in (["unknown-synthetic-slot"], ["task"], ["core"], ["recall"]):
        resp_off = _rpc(
            gw_off,
            "tools/call",
            {
                "name": "memory_context",
                "arguments": {
                    "v": 2,
                    "phase": "query",
                    "slots": bad_slots,
                    "query": "foo",
                },
            },
        )
        assert resp_off["result"]["isError"] is True
        assert "invalid_argument:phase:recall_disabled" in resp_off["result"]["content"][0]["text"]

    # extended=False (closed mode): ignores phase/query, returns legacy wording byte-identical
    vault_closed = _make_vault(tmp_path / "closed", extended=False, recall=False)
    gw_closed = Gateway(vault_closed, app="alpha", fleet_compat=fleet_compat)
    resp_closed_q = _rpc(
        gw_closed,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {
                "v": 2,
                "phase": "query",
                "slots": ["unknown-synthetic-slot"],
                "query": "foo",
            },
        },
    )
    resp_closed_base = _rpc(
        gw_closed,
        "tools/call",
        {
            "name": "memory_context",
            "arguments": {"v": 2, "slots": ["unknown-synthetic-slot"]},
        },
    )
    assert resp_closed_q["result"]["isError"] is True
    assert (
        resp_closed_q["result"]["content"][0]["text"]
        == (resp_closed_base["result"]["content"][0]["text"])
    )
    assert (
        "unknown slot (known: core, handoff, topics)"
        in (resp_closed_q["result"]["content"][0]["text"])
    )


def test_r5_runtime_query_unknown_slot_fails_before_vault_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = _make_vault(tmp_path, extended=True, recall=True)
    rt = build_runtime(vault)
    reads = 0

    def spy_open() -> Repository:
        nonlocal reads
        reads += 1
        return Repository(vault)

    monkeypatch.setattr(rt, "open_repository", spy_open)
    with pytest.raises(ValueError) as exc:
        rt.memory_context(v=2, phase="query", slots=["unknown-synthetic-slot"], query="foo")
    assert str(exc.value) == "invalid_argument:slots:phase_mismatch"
    assert reads == 0
