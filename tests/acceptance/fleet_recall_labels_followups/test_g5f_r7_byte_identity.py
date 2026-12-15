"""Requirement: 关闭态与默认态的字节一致性 (ADDED).

With both switches off the Fleet `recall` answer is byte-identical to v0.8.2;
native `memory_search` (also with `labels: true`) is byte-identical to v0.8.2;
the pending-transaction error of the CLI and of native `memory_get` keeps its
v0.8.2 bytes.  The v0.8.2 side is the golden recorded with the same requests
on the v0.8.2 commit (`_g5f_goldens.py`).
"""

from __future__ import annotations

import json
import stat
from typing import Any

import pytest
from _g5f_support import (
    TAG_MARKER,
    TOKEN,
    closed_state_library,
    configure,
    contradiction_library,
    digest,
    memory_rows,
    normalize_elapsed,
    padded_question,
    payload,
    row_labels,
    run_cli,
    tag_question,
    tool_text,
)

HUGE_BYTES = 60 * 1024 * 1024


def test_s7_1_both_switches_off_answer_as_v082(make_vault: Any, mcp: Any, golden: Any) -> None:
    """Requirement: 关闭态与默认态的字节一致性
    Scenario: 双关闭金样
    """
    vault = make_vault(closed_state_library())
    configure(vault, labels=False, metadata_deadline=False)
    with mcp(vault) as session:
        texts = {
            (intent, limit): tool_text(
                session.call("recall", {"query": TOKEN, "intent": intent, "limit": limit})
            )
            for intent in ("any", "progress")
            for limit in (1, 20)
        }

    # Not an empty comparison: the rows the switches would label are there.
    widest = json.loads(texts[("any", 20)])
    rows = memory_rows(widest)
    assert {"m-row1", "m-row2", "m-layer", "q-hit"} <= set(rows), sorted(rows)
    assert all(row_labels(row) == [] for row in rows.values()), rows
    for (intent, limit), text in texts.items():
        golden(
            "s7_1/recall/" + intent + "/" + str(limit) + "/normalized_sha256",
            digest(normalize_elapsed(text)),
        )


def test_s7_2_native_search_answers_as_v082(make_vault: Any, mcp: Any, golden: Any) -> None:
    """Requirement: 关闭态与默认态的字节一致性
    Scenario: 原生入口不变
    """
    documents = contradiction_library()
    documents["q-tag"] = tag_question("q-tag", marker=TAG_MARKER)
    documents["q-huge"] = padded_question("q-huge", HUGE_BYTES)
    documents["q-locked"] = padded_question("q-locked", 4096)
    vault = make_vault(documents)
    locked = vault / "memories" / "q-locked.md"
    locked.chmod(0)
    try:
        with mcp(vault, compat=False) as session:
            raw = session.call(
                "memory_search", {"query": TOKEN, "mode": "fts", "labels": True, "limit": 50}
            )
    finally:
        locked.chmod(stat.S_IRUSR | stat.S_IWUSR)

    text = tool_text(raw)
    value = payload(raw)
    assert value.get("results"), text[:2000]
    golden("s7_2/native_memory_search/normalized_sha256", digest(normalize_elapsed(text)))


@pytest.fixture
def pending_vault(make_vault: Any) -> Any:
    vault = make_vault(contradiction_library())
    (vault / ".pending.json").write_text("{}", encoding="utf-8")
    return vault


#: Pinned terminal geometry for the CLI's error box, the same on every ref.
CLI_ENV = {"COLUMNS": "80", "LINES": "24", "TERM": "dumb"}


def test_s7_3_pending_transaction_errors_keep_their_v082_bytes(
    pending_vault: Any, mcp: Any, home: Any, golden: Any
) -> None:
    """Requirement: 关闭态与默认态的字节一致性
    Scenario: 写事务异常的消息不变
    """
    proc = run_cli("show", "m-row1", "-r", pending_vault, home=home, env=CLI_ENV, check=False)
    assert proc.returncode != 0, proc.stdout
    golden(
        "s7_3/cli_show",
        {
            "rc": proc.returncode,
            "stdout_lines": proc.stdout.splitlines(keepends=True),
            "stderr_lines": proc.stderr.splitlines(keepends=True),
        },
    )

    with mcp(pending_vault, compat=False) as session:
        raw = session.call("memory_get", {"memory_id": "m-row1"})
    golden("s7_3/native_memory_get", raw)
    assert (pending_vault / ".pending.json").exists()


def test_supplementary_closed_state_surfaces_answer_as_v082(
    make_vault: Any, mcp: Any, golden: Any
) -> None:
    """Not a scenario of its own (no spec-trace marker): the requirement text
    names tools/list and initialize as byte-identical to v0.8.2, and tasks T2
    asks for a v0.8.2 golden of the Fleet ``memory_status``.  Compat and native
    servers, default configuration.  ``serverInfo.version`` is masked: it is
    the release number."""
    vault = make_vault(contradiction_library())
    for compat in (True, False):
        with mcp(vault, compat=compat) as session:
            listed = session.tools_list()
            initialize = json.loads(session.initialize_raw)
            status = session.call("memory_status", {}) if compat else ""
        info = initialize["result"]["serverInfo"]
        assert isinstance(info.get("version"), str) and info["version"], info
        masked = session.initialize_raw.replace(
            '"version": ' + json.dumps(info["version"]), '"version": "<release>"', 1
        )
        name = "compat" if compat else "native"
        golden("supp/tools_list/" + name + "/sha256", digest(listed))
        golden("supp/initialize/" + name + "/masked_sha256", digest(masked))
        if compat:
            golden("supp/memory_status/compat/sha256", digest(tool_text(status)))
