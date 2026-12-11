# ruff: noqa: E501
"""The request matrix used by the byte-identity tests.

The matrix is fixed by the spec scenario "off 态金样":
memory_search (limit 1/5/10/50), memory_explore, recall (5 intents), over
queries covering pure English, pure Chinese, mixed, 2-character Chinese and
quoted phrases, in native and Fleet compatibility mode.

The request set is **asymmetric on purpose**.  `tools/list` on v0.8.0
(`9f8ecc93`), on the 0.8.1 baseline (`16160df2`) and on the r5 delivery
(`eebb0684`) exposes `memory_explore` and `recall` on the Fleet
compatibility surface only: the native surface answers `tools/list` with 15
tools and neither of them (the Fleet surface with 27, identical on all three
refs).  The off-state requirement therefore compares the native
`memory_search` requests against v0.8.0 and every Fleet request against
0.8.1 (design「minimax r3 验收 REJECT 的裁定」Q5).  The r5 ruling R5-Q1
narrows the native entry to `memory_search` plus whatever the native mode
really exposes; `test_off_v080.py::test_the_native_scope_is_what_the_native_entry_exposes`
pins that scope against `tools/list` of the ref under test.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

import _cjk_env as cjk_env
import _cjk_surface as surface
from _cjk_queries import NON_CJK_PARITY_QUERIES
from _cjk_vault import GOLDEN_QUERIES

RECALL_INTENTS: tuple[str, ...] = ("any", "fact", "decision", "progress", "knowledge")
SEARCH_LIMITS: tuple[int, ...] = (1, 5, 10, 50)
PARITY_LIMITS: tuple[int, ...] = (10, 50)


def env_key() -> str:
    """The environment the golden was recorded in (sqlite + python version)."""
    return f"sqlite{sqlite3.sqlite_version}+py{sys.version_info.major}.{sys.version_info.minor}"


#: Set to ``1`` to make a missing golden environment fail instead of skip.
GOLDEN_STRICT_ENV = "MEMFW_CJK_GOLDEN_STRICT"


def golden_strict() -> bool:
    """True when ``MEMFW_CJK_GOLDEN_STRICT=1`` (the local acceptance mode)."""
    return os.environ.get(GOLDEN_STRICT_ENV, "").strip() == "1"


def arms_for_this_env(table: dict[str, Any], *, what: str, recorder: str) -> Any:
    """The recorded arms of ``table`` for :func:`env_key`, or skip / fail.

    Response bytes depend on the sqlite build and the interpreter, so the
    goldens are recorded per environment key (README A4).  When this
    environment has no recording the golden comparison cannot run:

    * by default the test is **skipped**, with the missing environment key in
      the reason (0.8.2 release audit I-5: CI runners have other sqlite builds);
    * with ``MEMFW_CJK_GOLDEN_STRICT=1`` it **fails** with the original
      message, so local acceptance in a recorded environment stays loud.

    Only the environment lookup is soft; a recorded environment with a
    missing arm still fails in the callers.
    """
    environment = env_key()
    arms = table.get(environment)
    if arms is None:
        recorded = sorted(table)
        if golden_strict():
            raise AssertionError(
                f"本环境 {environment} 没有录制{what}（已录制: {recorded}）；用 {recorder} 在基线上补录"
            )
        pytest.skip(
            f"缺少环境键 {environment} 的{what}（已录制: {recorded}）；"
            f"设 {GOLDEN_STRICT_ENV}=1 时改为失败，或用 {recorder} 在基线上补录"
        )
    return arms


def requests_for(query: str) -> list[tuple[str, str, str, dict[str, Any]]]:
    """(request_id, surface, tool, arguments) for one query."""
    rows: list[tuple[str, str, str, dict[str, Any]]] = []
    for limit in SEARCH_LIMITS:
        rows.append(
            (
                f"native.memory_search.limit{limit}",
                "native",
                "memory_search",
                {"query": query, "limit": limit, "mode": "hybrid"},
            )
        )
    rows.append(
        (
            "fleet.memory_search.limit10",
            "fleet",
            "memory_search",
            {"query": query, "limit": 10, "mode": "hybrid"},
        )
    )
    rows.append(
        (
            "fleet.memory_explore",
            "fleet",
            "memory_explore",
            {"query": query, "top": 2, "max_lines": 40},
        )
    )
    for intent in RECALL_INTENTS:
        rows.append(
            (
                f"fleet.recall.{intent}",
                "fleet",
                "recall",
                {"query": query, "intent": intent, "limit": 5},
            )
        )
    return rows


def parity_requests() -> list[tuple[str, str, str, dict[str, Any]]]:
    """The 14-query non-CJK parity set, at two limits (spec scenario
    "14 条非 CJK 基线不变")."""
    rows: list[tuple[str, str, str, dict[str, Any]]] = []
    for index, query in enumerate(NON_CJK_PARITY_QUERIES):
        for limit in PARITY_LIMITS:
            rows.append(
                (
                    f"parity{index}:limit{limit}",
                    "native",
                    "memory_search",
                    {"query": query, "limit": limit, "mode": "hybrid"},
                )
            )
    return rows


def all_requests() -> list[tuple[str, str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, str, dict[str, Any]]] = []
    for index, query in enumerate(GOLDEN_QUERIES):
        for request_id, surface_name, tool, arguments in requests_for(query):
            rows.append((f"q{index}:{request_id}", surface_name, tool, arguments))
    return rows


def extract_ids(tool: str, payload: Any) -> list[str]:
    """The memory ids of a payload, whichever shape the tool answers with."""
    if tool == "memory_explore":
        search = payload.get("search") or {}
        rows = search.get("results") or []
    else:
        rows = payload.get("results") or []
    return [str(row.get("id")) for row in rows]


def run_matrix(vault: Path, *, clearance: str | None = None) -> dict[str, dict[str, Any]]:
    """Run every request of the golden matrix once and return the digests."""
    return _run_requests(vault, all_requests(), clearance=clearance)


def run_parity(vault: Path, *, clearance: str | None = None) -> dict[str, dict[str, Any]]:
    """Run the 14-query non-CJK parity set once and return the digests."""
    return _run_requests(vault, parity_requests(), clearance=clearance)


def _run_requests(
    vault: Path,
    requests: list[tuple[str, str, str, dict[str, Any]]],
    *,
    clearance: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Run `requests` once and return the digests.

    The caller is responsible for the environment (setting / cap); this
    function only reads it.
    """
    native = surface.gateway(vault, clearance=clearance)
    fleet = surface.gateway(vault, fleet_compat=True)
    # Warm up: the first hybrid search builds the notes index.
    surface.call_tool(
        native, "memory_search", {"query": GOLDEN_QUERIES[0], "limit": 1, "mode": "hybrid"}
    )
    results: dict[str, dict[str, Any]] = {}
    vault_text = str(vault)
    for request_id, surface_name, tool, arguments in requests:
        instance = native if surface_name == "native" else fleet
        call = surface.call_tool(instance, tool, arguments)
        text, timing_seen = surface.normalise_timing(call.text)
        assert vault_text not in text, f"{request_id} 的回应里出现了 vault 路径"
        assert not call.is_error, f"{request_id} 返回了错误: {call.text[:400]!r}"
        payload = call.json()
        if tool == "recall":
            assert timing_seen, f"{request_id} 的 recall 回应里没有 elapsed_ms 字段"
        results[request_id] = {
            "sha256": surface.digest(text),
            "bytes": len(text.encode("utf-8")),
            "ids": extract_ids(tool, payload),
            "errors": [str(item) for item in payload.get("errors") or []],
        }
    return results


def compare(recorded: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Human-readable differences between a recorded and an actual matrix."""
    problems: list[str] = []
    for request_id, expected in sorted(recorded.items()):
        got = actual.get(request_id)
        if got is None:
            problems.append(f"{request_id}: 实际矩阵缺少该请求")
            continue
        if expected.get("sha256") != got.get("sha256"):
            problems.append(
                f"{request_id}: sha256 不同（记录 {expected.get('sha256')} / 实际 {got.get('sha256')}）"
                f"；记录 ids={expected.get('ids')} 实际 ids={got.get('ids')}"
            )
        elif expected.get("bytes") != got.get("bytes"):
            problems.append(f"{request_id}: 字节数不同（{expected.get('bytes')} / {got.get('bytes')}）")
    extra = sorted(set(actual) - set(recorded))
    if extra:
        problems.append(f"实际矩阵多出请求: {extra}")
    return problems


def search_text(
    vault: Path,
    query: str,
    *,
    setting: str | None,
    limit: int = 10,
    mode: str = "hybrid",
    clearance: str | None = None,
    fleet_compat: bool = False,
) -> surface.ToolCall:
    """One memory_search under an explicit setting value (None = unset)."""
    with cjk_env.setting_env(**{cjk_env.SETTING_ENV: setting}):
        instance = surface.gateway(vault, clearance=clearance, fleet_compat=fleet_compat)
        return surface.call_tool(
            instance, "memory_search", {"query": query, "limit": limit, "mode": mode}
        )


def assert_trigram_after_search(
    vault: Path, query: str, *, setting: str | None = "off", clearance: str | None = None
) -> surface.ToolCall:
    """Run one search (which builds the notes index) and assert it is trigram."""
    call = search_text(vault, query, setting=setting, clearance=clearance)
    assert not call.is_error, f"预热检索报错: {call.text[:300]!r}"
    surface.assert_trigram_index(vault)
    return call


def assert_switch_is_live(
    vault: Path,
    query: str,
    *,
    limit: int = 10,
    clearance: str | None = None,
    fleet_compat: bool = False,
) -> None:
    """Fail unless turning the setting on actually changes the answer.

    Every "unchanged under bm25" assertion in this suite is guarded by this, so
    a ref where the setting does nothing cannot pass them vacuously.
    """
    off = search_text(
        vault, query, setting="off", limit=limit, clearance=clearance, fleet_compat=fleet_compat
    )
    on = search_text(
        vault, query, setting="bm25", limit=limit, clearance=clearance, fleet_compat=fleet_compat
    )
    assert not off.is_error and not on.is_error, (
        f"开关探针出错: {off.text[:200]!r} / {on.text[:200]!r}"
    )
    assert off.text != on.text, (
        f"打开开关后 {query!r} 的回应没有变化：开关可能根本没接上，"
        f"下面的「不变」断言会变成空断言。off ids={off.ids} bm25 ids={on.ids}"
    )
