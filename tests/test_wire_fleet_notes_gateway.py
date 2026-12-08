"""Canon TDD unit tests for wire-fleet-notes-gateway (D2–D4)."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway, main, serve

_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_CREATE = socket.create_connection
_GETADDRINFO = socket.getaddrinfo
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


@pytest.fixture(autouse=True)
def _loopback_only(disable_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Narrow the suite's no-network guard to loopback fakes only."""

    del disable_network

    def host_of(address: Any) -> str:
        return str(address[0]) if isinstance(address, tuple) and address else str(address)

    def guard(real: Any, address_index: int) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if host_of(args[address_index]) not in _LOOPBACK:
                raise AssertionError("Tests must not open network sockets")
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(socket.socket, "connect", guard(_CONNECT, 1))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(_CONNECT_EX, 1))
    monkeypatch.setattr(socket, "create_connection", guard(_CREATE, 0))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, *a, **k: guard(_GETADDRINFO, 0)(host, *a, **k)
    )

# ---------------------------------------------------------------------------
# Synthetic test factories (imported via ``module:callable`` from vault.yaml)
# ---------------------------------------------------------------------------

_FACTORY_CALL_LOG: list[dict[str, Any]] = []
_CLOSED_GATEWAYS: list[str] = []


class _SyntheticNotesGateway:
    """In-memory notes gateway conforming to the pinned D2 protocol."""

    def __init__(self, options: Mapping[str, Any]) -> None:
        self.options = dict(options)
        self.closed = False
        self._notes: dict[str, dict[str, Any]] = {
            "guides/alpha-notes.md": {
                "path": "guides/alpha-notes.md",
                "title": "Alpha Synthetic Guide",
                "score": 0.92,
                "snippet": "Alpha synthetic snippet about calibration.",
                "privacy": "public",
                "body": (
                    "# Alpha Calibration\n\n"
                    "Summary linking to [[guides/beta-notes]].\n\n"
                    "## Step One\n\n"
                    "Inspect the synthetic gauge.\n"
                ),
            },
            "guides/beta-notes.md": {
                "path": "guides/beta-notes.md",
                "title": "Beta Synthetic Reference",
                "score": 0.81,
                "snippet": "Beta synthetic snippet about alignment.",
                "privacy": "shared",
                "body": (
                    "# Beta Alignment\n\n"
                    "Cross-reference [[guides/gamma-notes]].\n\n"
                    "## Details\n\n"
                    "Alignment notes.\n"
                ),
            },
            "guides/gamma-notes.md": {
                "path": "guides/gamma-notes.md",
                "title": "Gamma Synthetic Checklist",
                "score": 0.74,
                "snippet": "Gamma synthetic snippet about verification.",
                "privacy": "public",
                "body": "# Gamma Checklist\n\nVerify [[guides/alpha-notes]].\n",
            },
            "private/secret-journal.md": {
                "path": "private/secret-journal.md",
                "title": "Private Synthetic Journal",
                "score": 0.99,
                "snippet": "Must never appear under default clearance.",
                "privacy": "local-private",
                "body": "# Secret\n\nPrivate content.\n",
            },
            "legacy/unmarked-note.md": {
                "path": "legacy/unmarked-note.md",
                "title": "Unmarked Legacy Note",
                "score": 0.95,
                "snippet": "Has no privacy key; defaults to local-private.",
                "body": "# Legacy\n\nUnmarked note.\n",
            },
        }

    def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        del query
        mode = str(self.options.get("mode") or "two_public")
        if mode == "two_public":
            keys = ["guides/alpha-notes.md", "guides/beta-notes.md"]
        elif mode == "three_with_second_fail":
            keys = [
                "guides/alpha-notes.md",
                "guides/beta-notes.md",
                "guides/gamma-notes.md",
            ]
        elif mode == "mixed_privacy":
            keys = [
                "guides/alpha-notes.md",
                "guides/beta-notes.md",
                "private/secret-journal.md",
                "legacy/unmarked-note.md",
            ]
        elif mode == "oversized_and_ok":
            keys = ["guides/alpha-notes.md", "guides/oversized.md"]
        elif mode == "frontmatter_private_on_read":
            keys = ["guides/alpha-notes.md", "guides/sneaky-private.md"]
        else:
            keys = ["guides/alpha-notes.md"]

        out: list[dict[str, Any]] = []
        for key in keys[:limit]:
            if key == "guides/oversized.md":
                out.append(
                    {
                        "path": key,
                        "title": "Oversized Synthetic Note",
                        "score": 0.85,
                        "snippet": "Large note snippet.",
                        "privacy": "public",
                    }
                )
                continue
            if key == "guides/sneaky-private.md":
                out.append(
                    {
                        "path": key,
                        "title": "Sneaky Note",
                        "score": 0.88,
                        "snippet": "Claims public in search.",
                        "privacy": "public",
                    }
                )
                continue
            row = self._notes[key]
            hit: dict[str, Any] = {
                "path": row["path"],
                "title": row["title"],
                "score": row["score"],
                "snippet": row["snippet"],
            }
            if "privacy" in row:
                hit["privacy"] = row["privacy"]
            out.append(hit)
        return out

    def read(self, path: str) -> str:
        mode = str(self.options.get("mode") or "two_public")
        if mode == "three_with_second_fail" and path == "guides/beta-notes.md":
            raise RuntimeError("simulated remote read failure")
        if path == "guides/oversized.md":
            return "# Oversized\n\n" + ("x" * (301 * 1024))
        if path == "guides/sneaky-private.md":
            return "---\nprivacy: local-private\n---\n# Secret\n\nShould be blocked.\n"
        if path not in self._notes:
            raise FileNotFoundError(path)
        return str(self._notes[path]["body"])

    def close(self) -> None:
        self.closed = True
        _CLOSED_GATEWAYS.append(str(self.options.get("tag") or "default"))


def make_synthetic_gateway(options: Mapping[str, Any]) -> _SyntheticNotesGateway:
    """Factory taking exactly one Mapping argument ``factory(options)``."""

    if not isinstance(options, Mapping):
        raise TypeError("options must be a Mapping")
    _FACTORY_CALL_LOG.append(dict(options))
    return _SyntheticNotesGateway(options)


def make_raising_gateway(options: Mapping[str, Any]) -> Any:
    """Factory that raises an error mentioning an option value (must never leak)."""

    secret_val = str(options.get("canary_secret_option") or "")
    raise RuntimeError(f"boom with option={secret_val}")


def make_invalid_object_gateway(options: Mapping[str, Any]) -> Any:
    """Factory that returns an object without ``search``."""

    del options
    return {"not": "a gateway"}


NOT_CALLABLE_FACTORY = "plain-string"


class _SlowOrErrorNotesGateway:
    """Synthetic gateway for D3 timeout, error, and parallelism tests."""

    def __init__(self, options: Mapping[str, Any]) -> None:
        self.options = dict(options)
        self.started_event = threading.Event()

    def search(self, query: str, limit: int) -> list[dict[str, Any]]:
        del query, limit
        self.started_event.set()
        mode = str(self.options.get("mode") or "sleep")
        if mode == "sleep":
            delay = float(self.options.get("delay_seconds", 2.0))
            time.sleep(delay)
            return [
                {
                    "path": "guides/late-note.md",
                    "title": "Late Synthetic Note",
                    "score": 0.9,
                    "snippet": "Arrived too late.",
                    "privacy": "public",
                }
            ]
        if mode == "error":
            raise RuntimeError(str(self.options.get("error_msg") or "gateway boom"))
        return [
            {
                "path": "guides/parallel-note.md",
                "title": "Parallel Synthetic Note",
                "score": 0.91,
                "snippet": "Returned in parallel with memory.",
                "privacy": "public",
            }
        ]

    def read(self, path: str) -> str:
        raise FileNotFoundError(path)


def make_slow_or_error_gateway(options: Mapping[str, Any]) -> _SlowOrErrorNotesGateway:
    return _SlowOrErrorNotesGateway(options)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _init_vault(root: Path, vault_cfg: dict[str, Any] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    Repository(root).init()
    if vault_cfg is not None:
        (root / "vault.yaml").write_text(
            yaml.safe_dump(vault_cfg, sort_keys=False), encoding="utf-8"
        )
    return root


def _rpc(
    gw: Gateway,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    capsys: pytest.CaptureFixture[str],
    req_id: int = 1,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    gw.handle(msg)
    out = capsys.readouterr().out.strip().splitlines()[-1]
    return dict(json.loads(out))


def _call_tool(
    gw: Gateway,
    name: str,
    arguments: dict[str, Any],
    *,
    capsys: pytest.CaptureFixture[str],
    req_id: int = 2,
) -> tuple[dict[str, Any], bool]:
    resp = _rpc(
        gw,
        "tools/call",
        {"name": name, "arguments": arguments},
        capsys=capsys,
        req_id=req_id,
    )
    assert "result" in resp, f"unexpected JSON-RPC error: {resp}"
    result = resp["result"]
    is_error = bool(result.get("isError", False))
    text = result["content"][0]["text"]
    return dict(json.loads(text)), is_error


# ---------------------------------------------------------------------------
# D2: Startup construction + notes_search + notes_explore
# ---------------------------------------------------------------------------


def test_d2_configured_gateway_serves_notes_search_qmd_and_auto(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    _FACTORY_CALL_LOG.clear()

    vault = _init_vault(
        tmp_path / "vault",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "two_public"},
                    "timeout_seconds": 5.0,
                },
            }
        },
    )

    gw = Gateway(vault)
    assert len(_FACTORY_CALL_LOG) == 1
    assert _FACTORY_CALL_LOG[0]["clearance"] == "public,shared"

    for source in ("qmd", "auto"):
        payload, is_error = _call_tool(
            gw, "notes_search", {"query": "calibration", "source": source}, capsys=capsys
        )
        assert is_error is False
        assert payload["ok"] is True
        assert payload["sources"] == ["qmd"]
        assert "retrieval_health" in payload
        assert payload["retrieval_health"]["schema"] == "retrieval-health/1"
        assert len(payload["results"]) == 2
        for row in payload["results"]:
            assert row["source"] == "qmd"
            assert {"source", "path", "title", "score", "snippet"} <= set(row)
        assert [r["path"] for r in payload["results"]] == [
            "guides/alpha-notes.md",
            "guides/beta-notes.md",
        ]


def test_d2_no_notes_gateway_key_is_unchanged_and_fleet_compat_false_byte_identical(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    _FACTORY_CALL_LOG.clear()

    # 1) Without mcp.notes_gateway under fleet_compat=True
    vault_no_key = _init_vault(tmp_path / "vault-nokey", {"mcp": {"fleet_compat": True}})
    gw_no_key = Gateway(vault_no_key)
    payload, is_error = _call_tool(
        gw_no_key, "notes_search", {"query": "calibration", "source": "qmd"}, capsys=capsys
    )
    assert is_error is True
    assert payload["ok"] is False
    assert payload["reason_code"] == "not_supported"
    assert payload["error"] == "notes source 'qmd' is not configured"
    assert "source_unavailable:qmd" in payload["retrieval_health"]["reasons"]

    # 2) fleet_compat=False must be byte-identical even if mcp.notes_gateway is configured
    vault_off_plain = _init_vault(tmp_path / "vault-off-plain")
    vault_off_with_ng = _init_vault(
        tmp_path / "vault-off-ng",
        {
            "mcp": {
                "fleet_compat": False,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "two_public"},
                },
            }
        },
    )
    gw_off_plain = Gateway(vault_off_plain)
    gw_off_ng = Gateway(vault_off_with_ng)
    assert _FACTORY_CALL_LOG == []

    gw_off_plain.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    out_plain = capsys.readouterr().out
    gw_off_ng.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    out_ng = capsys.readouterr().out
    assert out_plain == out_ng


@pytest.mark.parametrize(
    "ng_cfg,canary",
    [
        (
            {
                "factory": "nonexistent_pkg_xyz_999.mod:make_gw",
                "options": {"secret_host": "CANARY_SECRET_HOST_1234"},
            },
            "CANARY_SECRET_HOST_1234",
        ),
        (
            {
                "factory": f"{__name__}:missing_callable_xyz",
                "options": {"secret_token": "CANARY_TOKEN_5678"},
            },
            "CANARY_TOKEN_5678",
        ),
        (
            {
                "factory": f"{__name__}:NOT_CALLABLE_FACTORY",
                "options": {"secret_opt": "CANARY_NONCALL_999"},
            },
            "CANARY_NONCALL_999",
        ),
        (
            {
                "factory": f"{__name__}:make_synthetic_gateway",
                "options": ["CANARY_LIST_OPTION"],
            },
            "CANARY_LIST_OPTION",
        ),
        (
            {
                "factory": f"{__name__}:make_synthetic_gateway",
                "options": None,
            },
            "should_not_leak",
        ),
        (
            {
                "factory": f"{__name__}:make_raising_gateway",
                "options": {"canary_secret_option": "CANARY_FACTORY_BOOM_42"},
            },
            "CANARY_FACTORY_BOOM_42",
        ),
        (
            {
                "factory": f"{__name__}:make_invalid_object_gateway",
                "options": {"secret_x": "CANARY_BAD_OBJ_77"},
            },
            "CANARY_BAD_OBJ_77",
        ),
        (
            {
                "factory": f"{__name__}:make_synthetic_gateway",
                "options": {"mode": "two_public"},
                "timeout_seconds": -1,
            },
            "two_public",
        ),
        (
            {
                "factory": f"{__name__}:make_synthetic_gateway",
                "options": {"mode": "two_public"},
                "unknown_extra_key": "CANARY_UNKNOWN_KEY",
            },
            "CANARY_UNKNOWN_KEY",
        ),
        (
            "CANARY_SCALAR_GATEWAY_CFG",
            "CANARY_SCALAR_GATEWAY_CFG",
        ),
    ],
)
def test_d2_bad_config_fails_closed_without_leaking_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    ng_cfg: Any,
    canary: str,
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    vault = _init_vault(
        tmp_path / "vault-bad",
        {"mcp": {"fleet_compat": True, "notes_gateway": ng_cfg}},
    )
    # Server MUST start without raising
    gw = Gateway(vault)
    for tool_name in ("notes_search", "notes_explore"):
        payload, is_error = _call_tool(
            gw, tool_name, {"query": "calibration", "source": "qmd"}, capsys=capsys
        )
        assert is_error is True
        assert payload["ok"] is False
        assert payload["reason_code"] == "config_error"
        serialized = json.dumps(payload)
        assert canary not in serialized
        assert str(tmp_path) not in serialized


def test_d2_privacy_double_filtering_and_default_local_private(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    _FACTORY_CALL_LOG.clear()

    # Default clearance (public,shared) + default legacy_privacy (local-private):
    # factory deliberately returns private + unmarked notes, memfw-mcp MUST still filter them!
    vault = _init_vault(
        tmp_path / "vault-priv",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "mixed_privacy"},
                },
            }
        },
    )
    gw = Gateway(vault)
    assert _FACTORY_CALL_LOG[-1]["clearance"] == "public,shared"

    payload, is_error = _call_tool(
        gw, "notes_search", {"query": "synthetic", "source": "qmd", "limit": 10}, capsys=capsys
    )
    assert is_error is False
    assert payload["ok"] is True
    paths = [r["path"] for r in payload["results"]]
    assert paths == ["guides/alpha-notes.md", "guides/beta-notes.md"]
    assert "withheld:privacy:2" in payload["retrieval_health"]["reasons"]

    # Explicit options.clearance="public" MUST further exclude "shared" notes
    vault_pub = _init_vault(
        tmp_path / "vault-pub-only",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "mixed_privacy", "clearance": "public"},
                },
            }
        },
    )
    gw_pub = Gateway(vault_pub)
    payload_pub, is_error_pub = _call_tool(
        gw_pub, "notes_search", {"query": "synthetic", "source": "qmd", "limit": 10}, capsys=capsys
    )
    assert is_error_pub is False
    assert [r["path"] for r in payload_pub["results"]] == ["guides/alpha-notes.md"]
    assert "withheld:privacy:3" in payload_pub["retrieval_health"]["reasons"]

    # Explicit options.legacy_privacy="public" admits unmarked note
    vault_leg = _init_vault(
        tmp_path / "vault-leg-pub",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "mixed_privacy", "legacy_privacy": "public"},
                },
            }
        },
    )
    gw_leg = Gateway(vault_leg)
    payload_leg, _ = _call_tool(
        gw_leg, "notes_search", {"query": "synthetic", "source": "qmd", "limit": 10}, capsys=capsys
    )
    assert [r["path"] for r in payload_leg["results"]] == [
        "guides/alpha-notes.md",
        "guides/beta-notes.md",
        "legacy/unmarked-note.md",
    ]


def test_d2_notes_explore_reads_via_gateway_and_handles_partial_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault(
        tmp_path / "vault-explore",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "three_with_second_fail"},
                },
            }
        },
    )
    gw = Gateway(vault)
    payload, is_error = _call_tool(
        gw,
        "notes_explore",
        {"query": "calibration", "source": "qmd", "limit": 3},
        capsys=capsys,
    )
    assert is_error is False
    assert payload["ok"] is True
    results = payload["results"]
    assert len(results) == 3

    # Item 1 & 3 succeed with headings/sections/links
    for idx in (0, 2):
        assert "read_error" not in results[idx]
        assert results[idx]["headings"]
        assert results[idx]["sections"]
        assert results[idx]["links"]
        assert results[idx]["content_chars"] > 0

    # Item 2 has per-item read_error directly (no "result" wrapper)
    assert "result" not in results[1]
    assert "read_error" in results[1]
    assert "source_error:notes_get" in payload["retrieval_health"]["reasons"]


def test_d2_notes_explore_caps_300kib_and_rechecks_read_frontmatter_privacy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    # 1) > 300 KiB yields read_error + source_error:notes_get without aborting item 1
    vault_big = _init_vault(
        tmp_path / "vault-big",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "oversized_and_ok"},
                },
            }
        },
    )
    gw_big = Gateway(vault_big)
    payload_big, is_error_big = _call_tool(
        gw_big,
        "notes_explore",
        {"query": "calibration", "source": "auto", "limit": 3},
        capsys=capsys,
    )
    assert is_error_big is False
    assert payload_big["ok"] is True
    assert "headings" in payload_big["results"][0]
    assert "read_error" in payload_big["results"][1]
    assert "source_error:notes_get" in payload_big["retrieval_health"]["reasons"]

    # 2) Frontmatter privacy: local-private on read() is rejected fail-closed
    vault_sneaky = _init_vault(
        tmp_path / "vault-sneaky",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "frontmatter_private_on_read"},
                },
            }
        },
    )
    gw_sneaky = Gateway(vault_sneaky)
    payload_sn, is_error_sn = _call_tool(
        gw_sneaky,
        "notes_explore",
        {"query": "calibration", "source": "qmd", "limit": 3},
        capsys=capsys,
    )
    assert is_error_sn is False
    assert "headings" in payload_sn["results"][0]
    assert "read_error" in payload_sn["results"][1]
    assert "Secret" not in json.dumps(payload_sn)
    assert "source_error:notes_get" in payload_sn["retrieval_health"]["reasons"]


def test_d2_serve_and_main_wire_gateway_and_close_on_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    _CLOSED_GATEWAYS.clear()

    vault = _init_vault(
        tmp_path / "vault-cli",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "two_public", "tag": "cli-close-check"},
                },
            }
        },
    )
    req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "notes_search",
                "arguments": {"query": "calibration", "source": "qmd"},
            },
        }
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(req + "\n"))
    rc = main(["--root", str(vault)])
    assert rc == 0
    lines = [ln for ln in capsys.readouterr().out.strip().splitlines() if ln.strip()]
    resp = json.loads(lines[-1])
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert len(payload["results"]) == 2
    assert "cli-close-check" in _CLOSED_GATEWAYS

    # Also test serve() directly
    _CLOSED_GATEWAYS.clear()
    monkeypatch.setattr("sys.stdin", io.StringIO(req + "\n"))
    rc2 = serve(vault)
    assert rc2 == 0
    assert "cli-close-check" in _CLOSED_GATEWAYS


# ---------------------------------------------------------------------------
# D3: recall notes source (parallel, bounded timeout, privacy, degradation)
# ---------------------------------------------------------------------------


def _init_vault_with_memory(root: Path, vault_cfg: dict[str, Any]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repository(root)
    repo.init()
    repo.add(
        "Calibration Memory Anchor",
        "Synthetic calibration checklist for memory recall verification.",
        memory_id="mem-cal-01",
        privacy="public",
    )
    (root / "vault.yaml").write_text(
        yaml.safe_dump(vault_cfg, sort_keys=False), encoding="utf-8"
    )
    return root


def test_d3_recall_includes_notes_gateway_results_and_filters_privacy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault_with_memory(
        tmp_path / "vault-recall-ok",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "mixed_privacy"},
                    "timeout_seconds": 5.0,
                },
            }
        },
    )
    gw = Gateway(vault)
    payload, is_error = _call_tool(
        gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    assert is_error is False
    assert payload["ok"] is True
    sources = {row["source"] for row in payload["results"]}
    assert "memory" in sources
    assert "notes" in sources
    note_paths = [row["path"] for row in payload["results"] if row["source"] == "notes"]
    assert set(note_paths) == {"guides/alpha-notes.md", "guides/beta-notes.md"}
    assert "private/secret-journal.md" not in note_paths
    assert "legacy/unmarked-note.md" not in note_paths
    assert "withheld:privacy:2" in payload["retrieval_health"]["reasons"]
    assert payload["degraded"] == {}
    assert "notes" in payload["sources"]
    assert payload["retrieval_health"]["by_source"]["notes"]["status"] == "ok"


def test_d3_recall_degrades_on_notes_gateway_timeout_without_blocking_memory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault_with_memory(
        tmp_path / "vault-recall-timeout",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_slow_or_error_gateway",
                    "options": {"mode": "sleep", "delay_seconds": 3.0},
                    "timeout_seconds": 0.15,
                },
            }
        },
    )
    gw = Gateway(vault)
    t0 = time.monotonic()
    payload, is_error = _call_tool(
        gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f"recall blocked past notes timeout: {elapsed:.2f}s"
    assert is_error is False
    assert payload["ok"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert not any(row["source"] == "notes" for row in payload["results"])
    assert payload["degraded"].get("notes") == "source_timeout:notes"
    assert "source_timeout:notes" in payload["retrieval_health"]["reasons"]


def test_d3_recall_degrades_on_notes_gateway_error_and_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    # 1) Runtime gateway error
    vault_err = _init_vault_with_memory(
        tmp_path / "vault-recall-err",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_slow_or_error_gateway",
                    "options": {"mode": "error", "error_msg": "CANARY_RUNTIME_SECRET_88"},
                    "timeout_seconds": 2.0,
                },
            }
        },
    )
    gw_err = Gateway(vault_err)
    payload_err, is_error_err = _call_tool(
        gw_err, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    assert is_error_err is False
    assert payload_err["ok"] is True
    assert any(row["source"] == "memory" for row in payload_err["results"])
    assert payload_err["degraded"].get("notes") == "source_error:notes"
    assert "source_error:notes" in payload_err["retrieval_health"]["reasons"]
    assert "CANARY_RUNTIME_SECRET_88" not in json.dumps(payload_err)

    # 2) Bad config -> recall still serves memory and degrades notes
    vault_cfg = _init_vault_with_memory(
        tmp_path / "vault-recall-cfgerr",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": "missing_module_recall_999:make",
                    "options": {"secret": "CANARY_RECALL_CFG_77"},
                },
            }
        },
    )
    gw_cfg = Gateway(vault_cfg)
    payload_cfg, is_error_cfg = _call_tool(
        gw_cfg, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    assert is_error_cfg is False
    assert payload_cfg["ok"] is True
    assert any(row["source"] == "memory" for row in payload_cfg["results"])
    assert payload_cfg["degraded"].get("notes") == "source_error:notes"
    assert "source_error:notes" in payload_cfg["retrieval_health"]["reasons"]
    assert "CANARY_RECALL_CFG_77" not in json.dumps(payload_cfg)


def test_d3_recall_runs_notes_gateway_in_parallel_with_memory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault_with_memory(
        tmp_path / "vault-recall-parallel",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_slow_or_error_gateway",
                    "options": {"mode": "parallel"},
                    "timeout_seconds": 3.0,
                },
            }
        },
    )
    gw = Gateway(vault)
    notes_gw = gw._notes_gateway
    assert isinstance(notes_gw, _SlowOrErrorNotesGateway)

    observed_started_during_memory = {"yes": False}
    orig_build_kernel = gw.runtime.build_recall_kernel

    def _wrapped_build_kernel(*args: Any, **kwargs: Any) -> Any:
        # Wait briefly for the background notes thread to signal it has already started
        if notes_gw.started_event.wait(timeout=1.0):
            observed_started_during_memory["yes"] = True
        return orig_build_kernel(*args, **kwargs)

    monkeypatch.setattr(gw.runtime, "build_recall_kernel", _wrapped_build_kernel)
    payload, is_error = _call_tool(
        gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    assert is_error is False
    assert payload["ok"] is True
    assert observed_started_during_memory["yes"] is True
    assert any(row["source"] == "notes" for row in payload["results"])
    assert any(row["source"] == "memory" for row in payload["results"])


# ---------------------------------------------------------------------------
# D4: SSH-reachable QMD factory (memfw_adapter_remote:notes_gateway_factory)
# ---------------------------------------------------------------------------


def test_d4_qmd_http_over_ssh_tunnel_end_to_end_notes_search_explore_recall(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw_adapter_remote.fake import FakeQmdMcp

    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    fake_rows = [
        {
            "file": "qmd://notes-col/guides/pump-overview.md",
            "title": "Pump Overview",
            "score": 0.94,
            "snippet": "Synthetic pump overview via loopback QMD.",
            "privacy": "public",
            "collection": "notes-col",
        },
        {
            "file": "qmd://notes-col/guides/valve-specs.md",
            "title": "Valve Specs",
            "score": 0.82,
            "snippet": "Synthetic valve specs via loopback QMD.",
            "privacy": "shared",
            "collection": "notes-col",
        },
        {
            "file": "qmd://notes-col/private/local-only.md",
            "title": "Private Note",
            "score": 0.99,
            "snippet": "Must be filtered by clearance.",
            "privacy": "local-private",
            "collection": "notes-col",
        },
        {
            "file": "qmd://notes-col/legacy/no-privacy.md",
            "title": "Unmarked Legacy Note",
            "score": 0.91,
            "snippet": "Missing privacy defaults to local-private.",
            "collection": "notes-col",
        },
        {
            "file": "qmd://fleet-memory/poison.md",
            "title": "Forbidden Collection",
            "score": 0.98,
            "snippet": "Forbidden collection must never pass.",
            "privacy": "public",
            "collection": "fleet-memory",
        },
    ]
    fake_docs = {
        "qmd://notes-col/guides/pump-overview.md": (
            "# Pump Overview\n\nDetails linking to [[guides/valve-specs]].\n\n"
            "## Maintenance\n\nInspect seals.\n"
        ),
    }

    with FakeQmdMcp(results=fake_rows, documents=fake_docs) as fake_qmd:
        vault = _init_vault_with_memory(
            tmp_path / "vault-d4-qmd",
            {
                "mcp": {
                    "fleet_compat": True,
                    "notes_gateway": {
                        "factory": "memfw_adapter_remote.notes_gateway:notes_gateway_factory",
                        "options": {
                            "backend": "qmd-http",
                            "transport": "ssh-tunnel",
                            "endpoint": fake_qmd.url,
                            "collection": "notes-col",
                        },
                        "timeout_seconds": 5.0,
                    },
                }
            },
        )
        gw = Gateway(vault)
        try:
            # 1) notes_search via source="qmd" and source="auto"
            s_payload, s_err = _call_tool(
                gw, "notes_search", {"query": "pump", "source": "qmd"}, capsys=capsys
            )
            assert s_err is False
            assert s_payload["ok"] is True
            assert [r["path"] for r in s_payload["results"]] == [
                "guides/pump-overview.md",
                "guides/valve-specs.md",
            ]
            assert s_payload["results"][0]["title"] == "Pump Overview"
            assert "Synthetic pump overview" in s_payload["results"][0]["snippet"]

            # 2) notes_explore: item 1 has doc, item 2 missing -> partial read_error, not isError
            e_payload, e_err = _call_tool(
                gw, "notes_explore", {"query": "pump", "source": "auto", "limit": 2}, capsys=capsys
            )
            assert e_err is False
            assert e_payload["ok"] is True
            assert e_payload["results"][0]["headings"]
            assert e_payload["results"][0]["links"] == ["guides/valve-specs"]
            assert "read_error" in e_payload["results"][1]
            assert "source_error:notes_get" in e_payload["retrieval_health"]["reasons"]

            # 3) recall includes source="notes" alongside memory
            r_payload, r_err = _call_tool(
                gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
            )
            assert r_err is False
            assert r_payload["ok"] is True
            assert any(row["source"] == "memory" for row in r_payload["results"])
            assert any(
                row["source"] == "notes" and row["path"] == "guides/pump-overview.md"
                for row in r_payload["results"]
            )
        finally:
            gw.close_notes_gateway()


def test_d4_ssh_stdin_json_notes_gateway_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    stub_script = tmp_path / "fake_ssh_notes.py"
    stub_script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "op = req.get('op')\n"
        "if op == 'notes_search':\n"
        "    print(json.dumps({\n"
        "        'ok': True,\n"
        "        'collection': 'notes-col',\n"
        "        'results': [\n"
        "            {\n"
        "                'path': 'guides/ssh-note.md',\n"
        "                'title': 'SSH Synthetic Note',\n"
        "                'score': 0.88,\n"
        "                'snippet': 'Found over ssh-stdin-json.',\n"
        "                'privacy': 'public',\n"
        "                'collection': 'notes-col',\n"
        "            },\n"
        "            {\n"
        "                'path': 'private/hidden.md',\n"
        "                'title': 'Hidden',\n"
        "                'score': 0.99,\n"
        "                'snippet': 'Secret.',\n"
        "                'privacy': 'local-private',\n"
        "                'collection': 'notes-col',\n"
        "            },\n"
        "        ],\n"
        "    }))\n"
        "elif op == 'notes_read':\n"
        "    if req.get('path') == 'guides/ssh-note.md':\n"
        "        print(json.dumps({\n"
        "            'ok': True,\n"
        "            'path': 'guides/ssh-note.md',\n"
        "            'content': '# SSH Heading\\n\\nLink [[other]].',\n"
        "        }))\n"
        "    else:\n"
        "        print(json.dumps({'ok': False, 'error_code': 'not_found'}))\n",
        encoding="utf-8",
    )

    vault = _init_vault_with_memory(
        tmp_path / "vault-d4-ssh",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": "memfw_adapter_remote.notes_gateway:notes_gateway_factory",
                    "options": {
                        "backend": "ssh-stdin-json",
                        "transport": "ssh-stdin-json",
                        "ssh_command": [sys.executable, str(stub_script)],
                        "collection": "notes-col",
                    },
                    "timeout_seconds": 5.0,
                },
            }
        },
    )
    gw = Gateway(vault)
    s_payload, s_err = _call_tool(
        gw, "notes_search", {"query": "ssh", "source": "qmd"}, capsys=capsys
    )
    assert s_err is False
    assert [r["path"] for r in s_payload["results"]] == ["guides/ssh-note.md"]

    e_payload, e_err = _call_tool(
        gw, "notes_explore", {"query": "ssh", "source": "qmd", "limit": 2}, capsys=capsys
    )
    assert e_err is False
    assert e_payload["results"][0]["headings"][0]["text"] == "SSH Heading"
    assert e_payload["results"][0]["links"] == ["other"]


@pytest.mark.parametrize(
    "bad_opts,canary",
    [
        (
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://192.0.2.10:8181/mcp",
                "collection": "notes-col",
            },
            "192.0.2.10",
        ),
        (
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://127.0.0.1:8181/mcp",
                "collection": "fleet-memory",
            },
            "fleet-memory",
        ),
        (
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://127.0.0.1:8181/mcp",
                "collection": "notes-col",
                "clearance": "public,local-private",
            },
            "local-private",
        ),
    ],
)
def test_d4_remote_notes_factory_rejects_unsafe_options_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    bad_opts: dict[str, Any],
    canary: str,
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    vault = _init_vault(
        tmp_path / "vault-d4-bad",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": "memfw_adapter_remote.notes_gateway:notes_gateway_factory",
                    "options": bad_opts,
                },
            }
        },
    )
    gw = Gateway(vault)
    payload, is_error = _call_tool(
        gw, "notes_search", {"query": "pump", "source": "qmd"}, capsys=capsys
    )
    assert is_error is True
    assert payload["ok"] is False
    assert payload["reason_code"] == "config_error"
    assert canary not in json.dumps(payload)


def test_d4_remote_notes_factory_direct_validation_and_read_guards(
    tmp_path: Path,
) -> None:
    from memfw_adapter_remote.fake import FakeQmdMcp
    from memfw_adapter_remote.notes_gateway import notes_gateway_factory

    del tmp_path
    with pytest.raises(ValueError):
        notes_gateway_factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://192.0.2.10:8181/mcp",
            }
        )
    with pytest.raises(ValueError):
        notes_gateway_factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://127.0.0.1:8181/mcp",
                "collection": "fleet-memory",
            }
        )
    with pytest.raises(ValueError):
        notes_gateway_factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": "http://127.0.0.1:8181/mcp",
                "clearance": "public,local-private",
            }
        )

    fake_docs = {
        "qmd://notes-col/guides/ok.md": "# Ok\n\nBody.",
        "qmd://notes-col/guides/huge.md": "a" * (301 * 1024),
    }
    with FakeQmdMcp(results=[], documents=fake_docs) as fake_qmd:
        gw = notes_gateway_factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake_qmd.url,
                "collection": "notes-col",
            }
        )
        try:
            assert gw.read("guides/ok.md") == "# Ok\n\nBody."
            # Restart server -> 404 triggers automatic session re-handshake
            fake_qmd.restart()
            assert gw.read("guides/ok.md") == "# Ok\n\nBody."
            # Over 300 KiB rejected
            with pytest.raises(ValueError, match="maximum size"):
                gw.read("guides/huge.md")
            # Path traversal and forbidden collection rejected before network
            with pytest.raises(ValueError):
                gw.read("../etc/passwd")
            with pytest.raises(ValueError):
                gw.read("fleet-memory/secret.md")
            with pytest.raises(ValueError):
                gw.read("%2e%2e/%2e%2e/etc/passwd")
            with pytest.raises(ValueError):
                gw.read("fleet-memory:secret.md")
            with pytest.raises(ValueError):
                gw.read("guides/ok.md?x=1#frag")
            with pytest.raises(ValueError):
                gw.read("guides/ok.md;p=1")
        finally:
            gw.close()


# ---------------------------------------------------------------------------
# D5 Adversarial Review Hardening Regressions (C1, C2, I1–I4, Minors)
# ---------------------------------------------------------------------------


class _HostileGateway:
    """Adversarial gateway exercising C1, C2, I1, I2, I4 edge cases."""

    def __init__(self, options: Mapping[str, Any]) -> None:
        self.options = dict(options)

    def search(self, query: str, limit: int) -> Any:
        del query, limit
        mode = str(self.options.get("mode") or "")
        if mode == "raise_timeout":
            raise TimeoutError("internal gateway timeout")
        if mode == "bad_results_int":
            return {"ok": True, "results": 42}
        if mode == "bad_results_str":
            return {"ok": True, "results": "abcdef"}
        if mode == "spoof_and_unserializable":
            return [
                {
                    "path": "guides/safe.md",
                    "title": "Safe Title",
                    "score": float("nan"),
                    "snippet": "Safe snippet",
                    "privacy": "public",
                    "bad_obj": object(),
                    "extra_nan": float("nan"),
                    "read_error": "spoofed error",
                    "headings": [{"level": 1, "text": "spoofed"}],
                }
            ]
        if mode == "hostile_reads":
            return [
                {
                    "path": f"guides/{name}.md",
                    "title": name,
                    "score": 0.9,
                    "snippet": "s",
                    "privacy": "public",
                }
                for name in (
                    "indented-dash",
                    "bom-private",
                    "alias-bomb",
                    "bad-tags",
                    "oversized-private",
                    "braces-ok",
                )
            ]
        return []

    def read(self, path: str) -> str:
        if path == "guides/safe.md":
            return "# Real Heading\n\nBody text.\n"
        if path == "guides/indented-dash.md":
            return "---\nsummary: |\n  ---\nprivacy: local-private\n---\n# Secret Indented\n"
        if path == "guides/bom-private.md":
            return "\ufeff---\nprivacy: local-private\n---\n# Secret BOM\n"
        if path == "guides/alias-bomb.md":
            return "---\na: &x [1, 2]\nb: *x\n---\n# Alias\n"
        if path == "guides/bad-tags.md":
            return "---\ntags: 123\n---\n# Bad Tags\n"
        if path == "guides/oversized-private.md":
            return "---\nprivacy: local-private\n---\n" + ("S" * (301 * 1024))
        if path == "guides/braces-ok.md":
            return '---\ntitle: "Set {a, b}"\nprivacy: public\n---\n# Braces OK\n\nValid body.\n'
        raise FileNotFoundError(path)


def make_hostile_gateway(options: Mapping[str, Any]) -> _HostileGateway:
    return _HostileGateway(options)


def test_d5_c1_i4_frontmatter_hardening_and_no_oversize_private_oracle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault(
        tmp_path / "vault-c1",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_hostile_gateway",
                    "options": {"mode": "hostile_reads"},
                },
            }
        },
    )
    gw = Gateway(vault)
    payload, is_error = _call_tool(
        gw, "notes_explore", {"query": "test", "source": "qmd", "limit": 10}, capsys=capsys
    )
    assert is_error is False
    by_path = {row["path"]: row for row in payload["results"]}

    # C1: indented ---, BOM private, YAML alias, non-iterable tags all fail closed
    for blocked in (
        "guides/indented-dash.md",
        "guides/bom-private.md",
        "guides/alias-bomb.md",
        "guides/bad-tags.md",
    ):
        assert by_path[blocked]["read_error"] == "not found"
        assert "headings" not in by_path[blocked]

    # I4: oversized private note returns "not found", NOT "file exceeds maximum size"
    assert by_path["guides/oversized-private.md"]["read_error"] == "not found"

    # Valid note with quoted "{a, b}" in YAML scalar passes cleanly
    assert "read_error" not in by_path["guides/braces-ok.md"]
    assert by_path["guides/braces-ok.md"]["headings"][0]["text"] == "Braces OK"

    serialized = json.dumps(payload)
    assert "Secret Indented" not in serialized
    assert "Secret BOM" not in serialized
    assert "exceeds maximum size" not in serialized


def test_d5_c2_recall_classifies_gateway_raised_timeout_as_source_timeout_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault_with_memory(
        tmp_path / "vault-c2",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_hostile_gateway",
                    "options": {"mode": "raise_timeout"},
                    "timeout_seconds": 5.0,
                },
            }
        },
    )
    gw = Gateway(vault)
    payload, is_error = _call_tool(
        gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    assert is_error is False
    assert payload["ok"] is True
    assert any(row["source"] == "memory" for row in payload["results"])
    assert payload["degraded"].get("notes") == "source_timeout:notes"
    assert "source_timeout:notes" in payload["retrieval_health"]["reasons"]


@pytest.mark.parametrize("bad_mode", ["bad_results_int", "bad_results_str"])
def test_d5_i1_non_list_results_never_crash_notes_search_or_recall(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    bad_mode: str,
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault_with_memory(
        tmp_path / f"vault-i1-{bad_mode}",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_hostile_gateway",
                    "options": {"mode": bad_mode},
                },
            }
        },
    )
    gw = Gateway(vault)
    s_payload, s_err = _call_tool(
        gw, "notes_search", {"query": "calibration", "source": "qmd"}, capsys=capsys
    )
    assert s_err is True
    assert s_payload["ok"] is False
    assert "source_error:qmd" in s_payload["retrieval_health"]["reasons"]

    r_payload, r_err = _call_tool(
        gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys
    )
    assert r_err is False
    assert r_payload["ok"] is True
    assert any(row["source"] == "memory" for row in r_payload["results"])
    assert r_payload["degraded"].get("notes") == "source_error:notes"


def test_d5_i2_allowlist_strips_unserializable_and_spoofed_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)

    vault = _init_vault(
        tmp_path / "vault-i2",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_hostile_gateway",
                    "options": {"mode": "spoof_and_unserializable"},
                },
            }
        },
    )
    gw = Gateway(vault)
    s_payload, s_err = _call_tool(
        gw, "notes_search", {"query": "safe", "source": "qmd"}, capsys=capsys
    )
    assert s_err is False
    row = s_payload["results"][0]
    assert row["score"] == 0.0
    assert "bad_obj" not in row
    assert "extra_nan" not in row
    assert "read_error" not in row
    assert "headings" not in row

    e_payload, e_err = _call_tool(
        gw, "notes_explore", {"query": "safe", "source": "qmd"}, capsys=capsys
    )
    assert e_err is False
    erow = e_payload["results"][0]
    assert "read_error" not in erow
    assert erow["headings"][0]["text"] == "Real Heading"


def test_d5_minors_fleet_clearance_normalized_and_local_private_only_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    _FACTORY_CALL_LOG.clear()

    # Minor 2: "public,fleet" normalized to "public,shared" before calling factory
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    vault_fleet = _init_vault(
        tmp_path / "vault-m2",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "two_public", "clearance": "public,fleet"},
                },
            }
        },
    )
    Gateway(vault_fleet)
    assert _FACTORY_CALL_LOG[-1]["clearance"] == "public,shared"

    # Minor 1: MEMFW_MCP_CLEARANCE="local-private" without options.clearance fails closed
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "local-private")
    vault_lp = _init_vault(
        tmp_path / "vault-m1",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "two_public"},
                },
            }
        },
    )
    gw_lp = Gateway(vault_lp)
    payload_lp, is_err_lp = _call_tool(
        gw_lp, "notes_search", {"query": "calibration", "source": "qmd"}, capsys=capsys
    )
    assert is_err_lp is True
    assert payload_lp["reason_code"] == "config_error"


def test_d5_i3_i4_remote_notes_gateway_oversize_private_and_response_collection(
    tmp_path: Path,
) -> None:
    from memfw_adapter_remote.fake import FakeQmdMcp
    from memfw_adapter_remote.notes_gateway import notes_gateway_factory

    del tmp_path
    fake_docs = {
        "qmd://notes-col/guides/big-priv.md": (
            "---\nprivacy: local-private\n---\n" + ("P" * (301 * 1024))
        ),
        "qmd://notes-col/guides/dup-priv.md": (
            "---\nprivacy: local-private\nprivacy: public\n---\n# Secret Dup\n"
        ),
        "qmd://notes-col/guides/dup-big-priv.md": (
            "---\nprivacy: local-private\nprivacy: public\n---\n" + ("D" * (301 * 1024))
        ),
        "qmd://notes-col/guides/cr-priv.md": (
            "---\rprivacy: local-private\r---\r# Secret CR\r"
        ),
        "qmd://notes-col/guides/bom2-priv.md": (
            "\ufeff\ufeff---\nprivacy: local-private\n---\n# Secret BOM2\n"
        ),
        "qmd://notes-col/guides/ls-priv.md": (
            "---\u2028privacy: local-private\u2028---\u2028# Secret LS\n"
        ),
    }
    with FakeQmdMcp(results=[], documents=fake_docs) as fake_qmd:
        gw = notes_gateway_factory(
            {
                "backend": "qmd-http",
                "transport": "ssh-tunnel",
                "endpoint": fake_qmd.url,
                "collection": "notes-col",
            }
        )
        try:
            for rel in (
                "guides/big-priv.md",
                "guides/dup-priv.md",
                "guides/dup-big-priv.md",
                "guides/cr-priv.md",
                "guides/bom2-priv.md",
                "guides/ls-priv.md",
            ):
                with pytest.raises(FileNotFoundError, match="not found"):
                    gw.read(rel)
        finally:
            gw.close()


def test_d5_r2_cross_collection_read_malformed_tags_and_clearance_narrowing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw_adapter_remote.notes_gateway import notes_gateway_factory

    # 1) Cross-collection response `file` on ssh-stdin-json read() fails closed
    cross_script = tmp_path / "cross_col_read.py"
    cross_script.write_text(
        "import json, sys\n"
        "_ = json.loads(sys.stdin.read())\n"
        "print(json.dumps({\n"
        "    'ok': True,\n"
        "    'file': 'qmd://other-collection/secret.md',\n"
        "    'content': '# Wrong Collection\\n',\n"
        "}))\n",
        encoding="utf-8",
    )
    gw_cross = notes_gateway_factory(
        {
            "backend": "ssh-stdin-json",
            "transport": "ssh-stdin-json",
            "ssh_command": [sys.executable, str(cross_script)],
            "collection": "notes-col",
        }
    )
    with pytest.raises(RuntimeError, match="collection_mismatch"):
        gw_cross.read("guides/ok.md")

    # 2) Malformed non-list/non-string tags (dict/int) in search hit fail closed
    class _MalformedTagsGw:
        def search(self, query: str, limit: int) -> list[dict[str, Any]]:
            del query, limit
            return [
                {
                    "path": "guides/dict-tags.md",
                    "title": "Dict Tags",
                    "score": 0.9,
                    "snippet": "s",
                    "privacy": "public",
                    "tags": {"privacy:local-private": True},
                },
                {
                    "path": "guides/int-tags.md",
                    "title": "Int Tags",
                    "score": 0.8,
                    "snippet": "s",
                    "privacy": "public",
                    "tags": 123,
                },
                {
                    "path": "guides/clean.md",
                    "title": "Clean",
                    "score": 0.7,
                    "snippet": "s",
                    "privacy": "public",
                    "tags": ["topic:ok"],
                },
            ]

    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_MCP_FLEET_COMPAT", raising=False)
    vault_mt = _init_vault(tmp_path / "vault-mt", {"mcp": {"fleet_compat": True}})
    gw_mt = Gateway(vault_mt, notes_gateway=_MalformedTagsGw())
    s_payload, s_err = _call_tool(
        gw_mt, "notes_search", {"query": "test", "source": "qmd"}, capsys=capsys
    )
    assert s_err is False
    assert [r["path"] for r in s_payload["results"]] == ["guides/clean.md"]
    assert "withheld:privacy:2" in s_payload["retrieval_health"]["reasons"]

    # 3) Explicit options.clearance narrowed by MEMFW_MCP_CLEARANCE before calling factory
    _FACTORY_CALL_LOG.clear()
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public")
    vault_narrow = _init_vault(
        tmp_path / "vault-narrow",
        {
            "mcp": {
                "fleet_compat": True,
                "notes_gateway": {
                    "factory": f"{__name__}:make_synthetic_gateway",
                    "options": {"mode": "two_public", "clearance": "public,shared"},
                },
            }
        },
    )
    Gateway(vault_narrow)
    assert _FACTORY_CALL_LOG[-1]["clearance"] == "public"


class _DualProtocolGateway(_SyntheticNotesGateway):
    def call(self, *args: Any) -> None:
        raise AssertionError("configured gateway must use search")


def make_dual_protocol_gateway(options: Mapping[str, Any]) -> _DualProtocolGateway:
    return _DualProtocolGateway(options)


@pytest.mark.parametrize("timeout", [31, 300, 301, 10**400, float("inf"), 0, -1])
def test_gateway_timeout_limits(tmp_path: Path, capsys: pytest.CaptureFixture[str], timeout: Any):
    root = _init_vault(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_dual_protocol_gateway",
            "timeout_seconds": timeout,
        }},
    })
    payload, _ = _call_tool(
        Gateway(root), "notes_search", {"query": "calibration", "source": "qmd"}, capsys=capsys,
    )
    accepted = 0 < timeout <= 300
    assert payload["ok"] == accepted
    if not accepted:
        assert payload["reason_code"] == "config_error"


def test_qmd_query_coverage(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _init_vault(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_dual_protocol_gateway",
        }},
    })
    gateway = Gateway(root)
    for threshold, expected in ((0.5, 1), (1.0, 0)):
        payload, is_error = _call_tool(
            gateway, "notes_search", {
                "query": "calibration nonexistent", "source": "qmd",
                "min_query_coverage": threshold,
            }, capsys=capsys,
        )
        assert not is_error
        assert len(payload["results"]) == expected


def test_gateway_worker_completion_is_checked_at_collection() -> None:
    from memfw.runtime.notes_gateway_loader import BoundedGatewayRunner

    runner = BoundedGatewayRunner()
    pending = runner.submit(lambda: time.sleep(0.03))
    deadline = pending.started_monotonic + 0.01
    assert pending._done.wait(1)
    assert pending.wait(deadline)[0] == "timeout"


def test_fleet_recall_discards_notes_finished_late_before_collection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime.runtime import Runtime

    vault = _init_vault_with_memory(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_slow_or_error_gateway",
            "options": {"mode": "sleep", "delay_seconds": 0.12},
            "timeout_seconds": 0.03,
        }},
    })
    gw = Gateway(vault)
    build_kernel = Runtime.build_recall_kernel

    def delayed_kernel(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.25)
        return build_kernel(*args, **kwargs)

    monkeypatch.setattr(Runtime, "build_recall_kernel", delayed_kernel)
    payload, is_error = _call_tool(
        gw, "recall", {"query": "calibration", "limit": 10}, capsys=capsys,
    )
    assert not is_error
    assert any(row["source"] == "memory" for row in payload["results"])
    assert not any(row["source"] == "notes" for row in payload["results"])
    assert payload["degraded"]["notes"] == "source_timeout:notes"


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("mapping", "source_error:qmd"),
        ("tuple", "source_error:qmd"),
        ("missing-hit-fields", "source_error:qmd"),
        ("invalid-hit-types", "source_error:qmd"),
        ("factory", "config_error"),
        ("factory-exit", "config_error"),
        ("search-property", "config_error"),
        ("read-property", "config_error"),
        ("close-property", "config_error"),
        ("close-call", None),
    ],
)
def test_configured_gateway_failure_keeps_stdio_ready(
    tmp_path: Path, mode: str, reason: str | None,
) -> None:
    (tmp_path / "synthetic_gateway.py").write_text(
        """
def factory(options):
    marker = options["marker"]
    mode = options["mode"]
    if mode == "factory":
        raise RuntimeError(marker)
    if mode == "factory-exit":
        raise SystemExit(marker)

    class Gateway:
        def __getattribute__(self, name):
            if mode == name + "-property":
                raise RuntimeError(marker)
            return object.__getattribute__(self, name)

        def search(self, query, limit):
            if mode == "mapping":
                return {"ok": False, "error": marker, "errors": [marker], "reason_code": marker}
            if mode == "missing-hit-fields":
                return [{"path": "synthetic.md", "privacy": "public", "reason_code": marker}]
            if mode == "invalid-hit-types":
                return [{
                    "path": "synthetic.md", "title": marker, "score": "bad", "snippet": "",
                    "privacy": "public",
                }]
            return () if mode == "tuple" else []

        def read(self, path):
            return ""

        def close(self):
            if mode == "close-call":
                raise RuntimeError(marker)

    return Gateway()
""",
        encoding="utf-8",
    )
    marker = "SYNTHETIC_GATEWAY_TEST_VALUE"
    vault = _init_vault(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": "synthetic_gateway:factory",
            "options": {"mode": mode, "marker": marker},
        }},
    })
    requests = [
        {"id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "synthetic-client", "version": "1"},
        }},
        {"id": 1, "method": "tools/call", "params": {"name": "notes_search", "arguments": {
            "query": "synthetic", "source": "qmd",
        }}},
        {"id": 2, "method": "tools/call", "params": {"name": "memory_search", "arguments": {
            "query": "synthetic",
        }}},
        {"id": 3, "method": "tools/list"},
        {"id": 4, "method": "tools/call", "params": {"name": "recall", "arguments": {
            "query": "synthetic",
        }}},
    ]
    run = subprocess.run(
        [str(Path(sys.executable).parent / "memfw-mcp"), "--root", str(vault)],
        input="".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests),
        env={**os.environ, "PYTHONPATH": str(tmp_path), "MEMFW_MCP_FLEET_COMPAT": "1"},
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 0
    assert marker not in run.stdout + run.stderr
    assert "Traceback" not in run.stderr
    assert "memfw MCP server ready" in run.stderr
    responses = {row["id"]: row["result"] for row in map(json.loads, run.stdout.splitlines())}
    assert "serverInfo" in responses[0]
    notes = json.loads(responses[1]["content"][0]["text"])
    assert responses[1]["isError"] == (reason is not None)
    assert notes.get("reason_code") == reason
    assert responses[2]["isError"] is False
    assert "memory_search" in {tool["name"] for tool in responses[3]["tools"]}
    recall = json.loads(responses[4]["content"][0]["text"])
    assert responses[4]["isError"] is False
    if reason is not None:
        assert recall["degraded"]["notes"] == "source_error:notes"


def test_legacy_injected_search_envelope_is_preserved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    class Injected:
        def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
            assert tool == "notes_search"
            return {"ok": False, "reason_code": "legacy_reason", "error": "legacy error"}

    vault = _init_vault(tmp_path / "vault", {"mcp": {"fleet_compat": True}})
    payload, failed = _call_tool(
        Gateway(vault, notes_gateway=Injected()),
        "notes_search",
        {"query": "synthetic", "source": "qmd"},
        capsys=capsys,
    )
    assert failed
    assert payload["reason_code"] == "legacy_reason"


def test_fleet_config_consumes_decoded_yaml_keys(tmp_path: Path) -> None:
    from memfw.runtime.fleet_compat import load_compat_app_aliases, load_compat_legacy_path_prefixes

    vault = _init_vault(tmp_path / "vault")
    (vault / "vault.yaml").write_text(
        r'''
schema_version: 1
mcp:
  "fleet_\u0063ompat": true
  "app_\u0061liases":
    synthetic-agent: synthetic-app
  "legacy_path_\u0070refixes":
    - synthetic-path
  "notes_\u0067ateway":
    factory: ''' + __name__ + ''':make_synthetic_gateway
''',
        encoding="utf-8",
    )
    gateway = Gateway(vault)
    assert gateway._fleet_compat
    assert gateway._notes_gateway_state.status == "ready"
    assert load_compat_app_aliases(vault)["synthetic-agent"] == "synthetic-app"
    assert "synthetic-path/" in load_compat_legacy_path_prefixes(vault)


@pytest.mark.parametrize(
    ("total", "source", "gateway_timeout", "memory_may_timeout"),
    [
        (0.075, 0.03, 0.75, True),
        (0.05, 0.75, 0.75, True),
        (2.0, 0.03, 0.75, False),
        (2.0, 0.75, 0.05, False),
        (None, None, 0.05, False),
    ],
)
def test_fleet_recall_gateway_observes_source_and_total_limits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    total: float | None,
    source: float | None,
    gateway_timeout: float,
    memory_may_timeout: bool,
) -> None:
    wiring: dict[str, Any] = {}
    if total is not None:
        wiring["total_timeout_seconds"] = total
    if source is not None:
        wiring["source_timeouts"] = {"notes": source}
    vault = _init_vault_with_memory(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_slow_or_error_gateway",
            "options": {"mode": "sleep", "delay_seconds": 0.3},
            "timeout_seconds": gateway_timeout,
        }},
        "runtime": {"recall": wiring},
    })
    gateway = Gateway(vault)
    gateway.runtime.ensure_index(Repository(vault))
    payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed
    assert "source_timeout:notes" == payload["degraded"]["notes"]
    assert not any(row["source"] == "notes" for row in payload["results"])
    has_memory = any(row["source"] == "memory" for row in payload["results"])
    if memory_may_timeout and not has_memory:
        degraded_sources = payload["retrieval_health"]["by_source"]["memory"]["degraded_sources"]
        assert any(
            payload["degraded"].get(name) in {"timeout", "deadline", "source_timeout:memory"}
            for name in degraded_sources
        ), payload
    else:
        assert has_memory


@pytest.mark.parametrize("slot_frees", [False, True])
def test_fleet_recall_gateway_shares_waiting_worker_reservations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], slot_frees: bool,
) -> None:
    from memfw.recall.coordinator import Coordinator

    vault = _init_vault_with_memory(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_slow_or_error_gateway",
            "options": {"mode": "parallel"},
            "timeout_seconds": 0.12,
        }},
        "runtime": {"recall": {"max_inflight": 1}},
    })
    gateway = Gateway(vault)
    running = threading.Event()
    release = threading.Event()
    coordinator = Coordinator([], resolvers={}, inflight=gateway.runtime.recall_inflight)
    slot = coordinator._spawn("provider:fts", 1, lambda: (running.set(), release.wait(3)))
    assert slot is not None
    assert running.wait(1)
    timer = threading.Timer(0.025, release.set)
    if slot_frees:
        timer.start()
    try:
        payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
        assert not failed
        assert gateway._notes_gateway.started_event.is_set() == slot_frees
        if slot_frees:
            assert any(row["source"] == "notes" for row in payload["results"])
        else:
            assert "source_timeout:notes" == payload["degraded"]["notes"]
    finally:
        timer.cancel()
        release.set()
        assert slot.done.wait(1)


@pytest.mark.parametrize("value", [10**400, 1e40], ids=["oversize-int", "oversize-float"])
@pytest.mark.parametrize(
    ("field", "code"),
    [
        ("provider_timeout_seconds", "bad_provider_timeout"),
        ("total_timeout_seconds", "bad_total_timeout"),
        ("source_timeouts", "bad_source_timeouts"),
    ],
)
def test_recall_timeout_range_before_float_conversion(
    tmp_path: Path, field: str, code: str, value: int | float,
) -> None:
    from memfw.runtime import build_runtime
    from memfw.runtime.recall_adapters import RecallAdapterError

    setting = {"notes": value} if field == "source_timeouts" else value
    vault = _init_vault_with_memory(
        tmp_path / "vault", {"runtime": {"recall": {field: setting}}},
    )
    with pytest.raises(RecallAdapterError) as caught:
        build_runtime(vault).recall_wiring()
    assert caught.value.code == code


@pytest.mark.parametrize("recall_config", [{"adapter_mode": "shadow"}, {
    "adapter_mode": "shadow", "shadow_log": None,
}], ids=["missing", "null"])
def test_shadow_requires_log_during_config_load(
    tmp_path: Path, recall_config: dict[str, Any],
) -> None:
    from memfw.runtime import build_runtime
    from memfw.runtime.recall_adapters import RecallAdapterError

    vault = _init_vault(tmp_path / "vault", {"runtime": {"recall": recall_config}})
    with pytest.raises(RecallAdapterError) as caught:
        build_runtime(vault).recall_wiring()
    assert caught.value.code == "bad_shadow_log"


@pytest.mark.parametrize("mode", ["off", "on"])
def test_off_and_on_recall_still_allow_no_shadow_log(tmp_path: Path, mode: str) -> None:
    from memfw.runtime import build_runtime

    vault = _init_vault(tmp_path / "vault", {"runtime": {"recall": {"adapter_mode": mode}}})
    wiring = build_runtime(vault).recall_wiring()
    assert wiring.adapter_mode == mode
    assert wiring.shadow_log is None
    assert wiring.adapters_in_primary == (mode == "on")


@pytest.mark.parametrize(
    "entry", ["recall", "search", "native-mcp", "fleet-mcp", "fleet-search-mcp"],
)
@pytest.mark.parametrize(
    ("recall_config", "value", "diagnostic"),
    [
        ({"provider_timeout_seconds": 10**400}, str(10**400), "bad_provider_timeout"),
        ({"total_timeout_seconds": 1e40}, "1.0e+40", "bad_total_timeout"),
        ({"source_timeouts": {"notes": 10**400}}, str(10**400), "bad_source_timeouts"),
        (
            {"adapters": [{"factory": "synthetic:factory", "timeout_seconds": 31}]},
            "synthetic:factory", "bad_timeout",
        ),
        (
            {"adapters": [{"factory": "synthetic:factory", "timeout_seconds": 10**399}]},
            str(10**399), "bad_timeout",
        ),
        (
            {"adapter_mode": "shadow", "adapters": [
                {"factory": "synthetic:factory", "timeout_seconds": 31},
            ]},
            "synthetic:factory", "bad_timeout",
        ),
        (
            {"adapter_mode": "shadow", "adapters": [
                {"factory": "synthetic:factory", "timeout_seconds": 10**399},
            ]},
            str(10**399), "bad_timeout",
        ),
        ({"adapter_mode": "shadow"}, "SYNTHETIC_ADAPTER_CONFIG_VALUE", "bad_shadow_log"),
        (
            {"notes": {"root": "~synthetic_r7_absent_2074b9", "index": "index.sqlite"}},
            "~synthetic_r7_absent_2074b9", "bad_notes",
        ),
        (
            {"lifecycle_source": "~synthetic_r7_absent_2074b9"},
            "~synthetic_r7_absent_2074b9", "bad_lifecycle_source",
        ),
    ],
    ids=[
        "provider-int", "total-float", "source-int", "adapter-over-cap", "adapter-400-digits",
        "shadow-over-cap", "shadow-400-digits",
        "shadow-missing-path",
        "notes-absent-home", "lifecycle-absent-home",
    ],
)
def test_public_recall_configuration_error(
    tmp_path: Path, entry: str, recall_config: dict[str, Any], value: str, diagnostic: str,
) -> None:
    if recall_config.get("adapter_mode") == "shadow" and "adapters" in recall_config:
        recall_config = {**recall_config, "shadow_log": str(tmp_path / "recall.jsonl")}
    vault = _init_vault_with_memory(tmp_path / "vault", {"runtime": {"recall": {
        "adapters": [{"factory": "synthetic:factory", "options": {
            "setting": "SYNTHETIC_ADAPTER_CONFIG_VALUE",
        }}], **recall_config,
    }}})
    home = tmp_path / "home"
    scratch = tmp_path / "tmp"
    home.mkdir()
    scratch.mkdir()
    env = {
        "HOME": str(home), "PATH": os.defpath, "TMPDIR": str(scratch),
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    request = None
    if entry.endswith("-mcp"):
        argv = [str(Path(sys.executable).with_name("memfw-mcp")), "--root", str(vault)]
        arguments = {"query": "calibration"}
        if entry.startswith("fleet-"):
            argv.append("--fleet-compat")
        if entry == "fleet-mcp":
            tool = "recall"
        else:
            tool = "memory_search"
            arguments["mode"] = "two_stage"
        requests = [
            {"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "codex"}}},
            {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
            {"id": 2, "method": "tools/list"},
        ]
        request = "".join(json.dumps({"jsonrpc": "2.0", **item}) + "\n" for item in requests)
    else:
        argv = [str(Path(sys.executable).with_name("memfw")), entry, "calibration",
                "--root", str(vault), "--json"]
        if entry == "search":
            argv.extend(["--mode", "two_stage"])
    process = subprocess.run(
        argv, input=request, env=env, capture_output=True, text=True, timeout=10, check=False,
    )
    assert value not in process.stdout + process.stderr
    if not entry.endswith("-mcp"):
        assert process.returncode == 2
        assert process.stdout == ""
        assert process.stderr == "error: config_error\n"
        return
    assert process.returncode == 0
    assert diagnostic not in process.stdout
    assert "Traceback" not in process.stderr
    responses = {row["id"]: row["result"] for row in map(json.loads, process.stdout.splitlines())}
    assert responses[0]["serverInfo"]["version"] == "0.8.1"
    assert responses[2]["tools"]
    result = responses[1]
    message = result["content"][0]["text"]
    if entry in {"native-mcp", "fleet-search-mcp"}:
        assert result["isError"] is True
        assert message == "config_error"
    else:
        assert result["isError"] is False
        payload = json.loads(message)
        assert payload["ok"] is True
        assert payload["results"] == []
        assert payload["degraded"]["memory"] == "config_error"


@pytest.mark.parametrize(
    "recall_config",
    [
        {"total_timeout_seconds": 0.20},
        {"source_timeouts": {"memory": 0.20}},
        {"total_timeout_seconds": 0.90, "source_timeouts": {"memory": 0.20}},
    ],
    ids=["total", "memory-only", "memory-before-total"],
)
def test_fleet_recall_deadline_bounds_index_preparation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    recall_config: dict[str, Any],
) -> None:
    vault = _init_vault_with_memory(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_slow_or_error_gateway",
            "options": {"mode": "parallel"},
        }},
        "runtime": {"recall": recall_config},
    })
    gateway = Gateway(vault)
    started = threading.Event()
    release = threading.Event()

    def blocked_index(_repository: Repository) -> None:
        started.set()
        release.wait(0.65)

    monkeypatch.setattr(gateway.runtime, "ensure_index", blocked_index)
    began = time.monotonic()
    try:
        payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
        assert not failed and started.is_set()
        assert time.monotonic() - began < 0.55
        assert payload["degraded"]["memory"] == "source_timeout:memory"
        assert any(row["source"] == "notes" for row in payload["results"])
    finally:
        release.set()


def test_fleet_recall_memory_deadline_is_shared_by_both_kernel_searches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.recall.boundary import RecallBoundary
    from memfw.runtime import fleet_compat

    vault = _init_vault_with_memory(tmp_path / "vault", {
        "legacy_privacy_default": "public",
        "mcp": {"fleet_compat": True},
        "runtime": {"recall": {"source_timeouts": {"memory": 0.6, "fts": 1.0}}},
    })
    gateway = Gateway(vault)
    gateway.runtime.ensure_index(Repository(vault))
    real_build = gateway.runtime.build_recall_kernel
    boundaries: list[RecallBoundary] = []

    def build_kernel(*args: Any, **kwargs: Any) -> Any:
        kernel = real_build(*args, **kwargs)
        search = kernel.search

        def capture(query: str, boundary: RecallBoundary) -> Any:
            boundaries.append(boundary)
            return search(query, boundary)

        kernel.search = capture
        return kernel

    monkeypatch.setattr(gateway.runtime, "build_recall_kernel", build_kernel)
    monkeypatch.setattr(
        fleet_compat, "_expand_ontology_terms",
        lambda *_: {"expanded": ["pump"], "matched_oids": []},
    )
    began = time.monotonic()
    payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed and [item["id"] for item in payload["results"]] == ["mem-cal-01"]
    assert len(boundaries) == 2
    deadline = boundaries[0].deadline_monotonic
    assert deadline is not None
    assert began + 0.60 <= deadline <= time.monotonic() + 0.60
    for boundary in boundaries:
        assert boundary.deadline_monotonic == deadline
        assert dict(boundary.source_deadlines)["fts"] > deadline


def test_fleet_recall_gateway_timeout_starts_at_its_first_slot_attempt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _init_vault_with_memory(tmp_path / "vault", {
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_slow_or_error_gateway",
            "options": {"mode": "parallel"},
            "timeout_seconds": 0.035,
        }},
        "runtime": {"recall": {
            "total_timeout_seconds": 0.6,
            "source_timeouts": {"notes": 0.5},
            "max_inflight": 1,
        }},
    })
    gateway = Gateway(vault)
    ensure_index = gateway.runtime.ensure_index

    def slow_index(repository: Repository) -> None:
        time.sleep(0.09)
        ensure_index(repository)

    monkeypatch.setattr(gateway.runtime, "ensure_index", slow_index)
    payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
    assert not failed
    assert {item["source"] for item in payload["results"]} == {"memory", "notes"}
    assert payload["degraded"] == {}


@pytest.mark.parametrize(
    ("stage", "sources", "timeout_source"),
    [
        ("memory", {"notes"}, "memory"),
        ("progress", {"notes"}, "memory"),
        ("notes", {"memory"}, "notes"),
        ("config", {"memory", "notes"}, "conversations"),
        ("memory_metadata", {"memory", "notes"}, "memory_metadata"),
    ],
)
def test_fleet_recall_deadline_covers_live_processing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    sources: set[str],
    timeout_source: str,
) -> None:
    from memfw.runtime import fleet_compat

    recall_config: dict[str, Any] = {"total_timeout_seconds": 0.20, "max_inflight": 2}
    if stage == "memory_metadata":
        recall_config = {"source_timeouts": {"memory": 0.20}, "max_inflight": 2}
    vault = _init_vault_with_memory(tmp_path / "vault", {
        "legacy_privacy_default": "public",
        "mcp": {"fleet_compat": True, "notes_gateway": {
            "factory": f"{__name__}:make_slow_or_error_gateway",
            "options": {"mode": "parallel"},
        }},
        "runtime": {"recall": recall_config},
    })
    gateway = Gateway(vault)
    gateway.runtime.ensure_index(Repository(vault))
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()

    def stall(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            release.wait(1)
            try:
                return original(*args, **kwargs)
            finally:
                returned.set()

        return wrapped

    arguments = {"query": "calibration"}
    if stage == "progress":
        from types import SimpleNamespace

        event = SimpleNamespace(memory_id="mem-cal-01")
        kernel = SimpleNamespace(
            providers={"fts": None},
            search=lambda *_args: SimpleNamespace(
                scope=(), hits=(), events=(event,), _admission_rejections=(),
            ),
        )
        monkeypatch.setattr(gateway.runtime, "build_recall_kernel", lambda *_a, **_kw: kernel)
        arguments["intent"] = "progress"

    if stage in {"memory", "progress"}:
        name = "_inspect_live_memory_file"
        monkeypatch.setattr(fleet_compat, name, stall(getattr(fleet_compat, name)))
    elif stage == "memory_metadata":
        name = "_collect_visible_concept_latest"
        monkeypatch.setattr(fleet_compat, name, stall(getattr(fleet_compat, name)))
    elif stage == "notes":
        name = "_normalize_gateway_hit"
        monkeypatch.setattr(
            fleet_compat.FleetCompatEngine, name,
            stall(getattr(fleet_compat.FleetCompatEngine, name)),
        )
    else:
        name = "_read_vault_yaml_safe"
        monkeypatch.setattr(fleet_compat, name, stall(getattr(fleet_compat, name)))

    try:
        payload, failed = _call_tool(gateway, "recall", arguments, capsys=capsys)
        assert not failed
        assert entered.is_set() and not returned.is_set()
        registry = gateway.runtime.recall_inflight
        with registry.lock:
            assert registry.counts[f"source:{timeout_source}"] == 1
        assert {item["source"] for item in payload["results"]} == sources
        assert payload["degraded"][timeout_source] == f"source_timeout:{timeout_source}"
        assert payload["output_meta"]["withheld"] == {
            "privacy": 0, "tenant": 0, "retired": 0, "other": 0,
        }
        if stage == "progress":
            assert payload["events"] == []
    finally:
        release.set()
        assert returned.wait(2)


def test_fleet_recall_total_deadline_prevents_late_on_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw.runtime import recall_shadow

    log = tmp_path.resolve() / "outside" / "recall.jsonl"
    vault = _init_vault_with_memory(tmp_path / "vault", {
        "legacy_privacy_default": "public",
        "mcp": {"fleet_compat": True},
        "runtime": {"recall": {
            "adapter_mode": "on", "shadow_log": str(log), "total_timeout_seconds": 0.20,
            "max_inflight": 1,
        }},
    })
    gateway = Gateway(vault)
    gateway.runtime.ensure_index(Repository(vault))
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    append = recall_shadow.append_recall_shadow

    def blocked_append(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(1)
        try:
            return append(*args, **kwargs)
        finally:
            returned.set()

    monkeypatch.setattr(recall_shadow, "append_recall_shadow", blocked_append)
    try:
        started = time.monotonic()
        payload, failed = _call_tool(gateway, "recall", {"query": "calibration"}, capsys=capsys)
        assert not failed and time.monotonic() - started < 0.15
        assert entered.wait(2) and not returned.is_set()
        assert [item["id"] for item in payload["results"]] == ["mem-cal-01"]
        remaining = 0.25 - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
    finally:
        release.set()
        assert returned.wait(2)
    assert not log.exists() or log.read_bytes() == b""
