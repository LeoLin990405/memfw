"""Canon TDD unit tests for wire-fleet-notes-gateway (D2–D4)."""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway, main, serve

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
