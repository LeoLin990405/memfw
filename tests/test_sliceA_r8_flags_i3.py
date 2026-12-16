"""Slice A r8 regressions for switch-off null handling (I3) and config_flag literals."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.mcp.server import Gateway
from memfw.ports.privacy import config_flag
from memfw.runtime.runtime import build_runtime


def _write_privacy_line(repo: Repository, memory_id: str, line: str | None) -> None:
    path = repo.memories_dir / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    if line is None:
        text = text.replace("privacy: public\n", "", 1)
    else:
        text = text.replace("privacy: public", line, 1)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("clearance", "legacy", "expected_ids"),
    [
        ("local-private", None, {"n-null", "n-tilde", "n-empty-val", "n-missing", "n-local"}),
        (
            "public,shared,local-private",
            None,
            {"n-null", "n-tilde", "n-empty-val", "n-missing", "n-local"},
        ),
        (
            "public,shared",
            "public",
            {"n-null", "n-tilde", "n-empty-val", "n-missing"},
        ),
    ],
)
def test_r8_i3_switch_off_null_tilde_blank_follow_legacy_across_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clearance: str,
    legacy: str | None,
    expected_ids: set[str],
) -> None:
    """I3: With switches off, YAML null/~ /empty-value privacy reads like missing (legacy)."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["privacy"] = {"missing_default_unified": False}
    cfg["write"] = {"tombstone_check": False}
    if legacy is not None:
        cfg["legacy_privacy_default"] = legacy
    repo.configure(cfg)

    variants = {
        "n-null": "privacy: null",
        "n-tilde": "privacy: ~",
        "n-empty-val": "privacy:",
        "n-missing": None,
        "n-local": "privacy: local-private",
    }
    for mid, line in variants.items():
        repo.add(
            f"Title {mid}",
            f"SYNTH_I3_SHARED_NEEDLE {mid}",
            memory_id=mid,
            privacy="public",
        )
        _write_privacy_line(repo, mid, line)

    rt = build_runtime(vault)
    rt.ensure_index(repo)

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", clearance)
    rt_cleared = build_runtime(vault, clearance=frozenset(clearance.split(",")))
    fts_ids = {
        row["id"] for row in rt_cleared.search("SYNTH_I3_SHARED_NEEDLE", mode="fts")["results"]
    }
    two_stage_ids = {
        row["id"]
        for row in rt_cleared.search("SYNTH_I3_SHARED_NEEDLE", mode="two_stage")["results"]
    }
    recall_ids = {row["id"] for row in rt_cleared.recall_query("SYNTH_I3_SHARED_NEEDLE")["results"]}
    assert fts_ids == expected_ids
    assert two_stage_ids == expected_ids
    assert recall_ids == expected_ids

    gw = Gateway(vault, clearance=frozenset(clearance.split(",")))
    handlers = gw.handlers()
    mcp_fts = {
        row["id"]
        for row in handlers["memory_search"]({"query": "SYNTH_I3_SHARED_NEEDLE", "mode": "fts"})[
            "results"
        ]
    }
    mcp_2s = {
        row["id"]
        for row in handlers["memory_search"](
            {"query": "SYNTH_I3_SHARED_NEEDLE", "mode": "two_stage"}
        )["results"]
    }
    assert mcp_fts == expected_ids
    assert mcp_2s == expected_ids
    for mid in expected_ids:
        got = handlers["memory_get"]({"memory_id": mid})
        assert got["id"] == mid


@pytest.mark.parametrize(
    ("raw_yaml", "expected"),
    [
        ("{}", True),
        ("privacy: not-a-mapping", True),
        ("privacy: {}", True),
        ("privacy:\n  missing_default_unified: true", True),
        ("privacy:\n  missing_default_unified: yes", True),
        ("privacy:\n  missing_default_unified: on", True),
        ("privacy:\n  missing_default_unified: false", False),
        ("privacy:\n  missing_default_unified: no", False),
        ("privacy:\n  missing_default_unified: off", False),
    ],
)
def test_r8_config_flag_valid_booleans_and_defaults(raw_yaml: str, expected: bool) -> None:
    cfg = yaml.safe_load(raw_yaml)
    assert config_flag(cfg, "privacy", "missing_default_unified", default=True) is expected


@pytest.mark.parametrize(
    "bad_literal",
    ['"false"', "0", "1", "null", '"y"', "[false]", "{a: 1}"],
)
def test_r8_config_flag_non_bool_raises_config_error(bad_literal: str) -> None:
    cfg = yaml.safe_load(f"privacy:\n  missing_default_unified: {bad_literal}\n")
    with pytest.raises(ValueError, match=r"^config_error$"):
        config_flag(cfg, "privacy", "missing_default_unified", default=True)


def _cli_env(tmp_path: Path) -> dict[str, str]:
    import os

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if "proxy" not in k.lower() and not k.startswith("MEMFW_")
    }
    env.update(
        {
            "HOME": str(home),
            "TMPDIR": str(tmp),
            "NO_PROXY": "*",
            "TERM": "dumb",
            "COLUMNS": "200",
            "NO_COLOR": "1",
        }
    )
    return env


@pytest.mark.parametrize("bad_literal", ['"false"', "0", "null", '"y"', "[false]"])
def test_r8_config_error_cli_search_add_and_audit(tmp_path: Path, bad_literal: str) -> None:
    """Ruling :91-93 + Q2: non-bool switches report single-line `error: config_error` rc=2."""

    env = _cli_env(tmp_path)
    # 1. privacy.missing_default_unified -> search & privacy audit
    v_priv = tmp_path / "v_priv"
    r_priv = Repository(v_priv)
    r_priv.init()
    r_priv.add("Pub", "SYNTH_CFG_BODY", memory_id="m-pub", privacy="public")
    r_priv.config_path.write_text(
        f"privacy:\n  missing_default_unified: {bad_literal}\n", encoding="utf-8"
    )
    for argv in (
        ["search", "SYNTH_CFG_BODY", "-r", str(v_priv)],
        ["privacy", "audit", "--json", "-r", str(v_priv)],
    ):
        proc = subprocess.run(
            [sys.executable, "-c", "from memfw.entrypoint import main; main()", *argv],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert proc.returncode == 2, (argv, proc.stdout, proc.stderr)
        assert proc.stderr.splitlines() == ["error: config_error"], (argv, proc.stderr)

    # 2. write.tombstone_check -> add --apply (no files written)
    v_write = tmp_path / "v_write"
    r_write = Repository(v_write)
    r_write.init()
    r_write.config_path.write_text(f"write:\n  tombstone_check: {bad_literal}\n", encoding="utf-8")
    before_events = r_write.events_path.read_bytes()
    proc_add = subprocess.run(
        [
            sys.executable,
            "-c",
            "from memfw.entrypoint import main; main()",
            "add",
            "--title",
            "BadCfg",
            "--body",
            "Should not write",
            "-r",
            str(v_write),
            "--apply",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc_add.returncode == 2, (proc_add.stdout, proc_add.stderr)
    assert proc_add.stderr.splitlines() == ["error: config_error"], proc_add.stderr
    assert r_write.events_path.read_bytes() == before_events
    assert list(r_write.memories_dir.glob("*.md")) == []


def test_r8_config_error_native_mcp_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Native MCP memory_search surfaces ValueError('config_error') envelope."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add("Pub", "SYNTH_MCP_CFG", memory_id="m-pub", privacy="public")
    repo.config_path.write_text('privacy:\n  missing_default_unified: "false"\n', encoding="utf-8")
    gw = Gateway(vault)
    req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "memory_search", "arguments": {"query": "SYNTH_MCP_CFG"}},
    }
    reply: list[dict[str, Any]] = []
    gw.respond = reply.append  # type: ignore[method-assign]
    gw.handle(req)
    assert len(reply) == 1
    protocol_text = json.dumps(reply[0])
    assert "config_error" in protocol_text


def test_r8_config_error_all_remaining_cli_and_mcp_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q2: Every CLI and MCP entry reading either switch fails with config_error and zero writes."""

    env = _cli_env(tmp_path)

    # Privacy switch vault (with valid memory, projection meta, and staged OKF bundle/candidate).
    v_priv = tmp_path / "v_all_priv"
    r_priv = Repository(v_priv)
    r_priv.init()
    r_priv.add("Pub", "SYNTH_ALL_BODY", memory_id="m-pub", privacy="public")
    from memfw.index import MemoryIndex

    MemoryIndex(r_priv.index_path).rebuild(r_priv)
    meta = tmp_path / "meta.json"
    meta.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-11T00:00:00Z",
                "root": "/synthetic/files",
                "stats": {"items": 1},
                "items": [{"path": "pub.md", "lifecycle": "active", "privacy": "public"}],
            }
        ),
        encoding="utf-8",
    )
    r_priv.config_path.write_text(
        'privacy:\n  missing_default_unified: "false"\n', encoding="utf-8"
    )

    exp_draft = tmp_path / "exp-draft.json"
    exp_draft.write_text(
        json.dumps(
            {
                "task": "synthetic task",
                "conditions": ["a synthetic vault"],
                "actions": ["record the outcome"],
                "evidence": ["mem:m-pub"],
                "review": {"reviewer": "synthetic-reviewer", "verdict": "accepted"},
            }
        ),
        encoding="utf-8",
    )

    priv_cli_cases = [
        ["recall", "SYNTH_ALL_BODY", "-r", str(v_priv)],
        ["okf", "export", str(tmp_path / "okf-out"), "-r", str(v_priv)],
        [
            "projection",
            "export",
            "-r",
            str(v_priv),
            "--out",
            str(tmp_path / "proj-out"),
            "--lifecycle-source",
            str(meta),
        ],
        ["project", "obsidian", "-r", str(v_priv), "--out", str(tmp_path / "obs-out")],
        ["dream", "run", "-r", str(v_priv), "--dry-run"],
        ["dream", "skills", "-r", str(v_priv), "--dry-run"],
        ["experience", "draft", "--from", str(exp_draft), "--dry-run", "-r", str(v_priv)],
        ["handoff", "codex", "s1", "-r", str(v_priv)],
    ]
    for argv in priv_cli_cases:
        proc = subprocess.run(
            [sys.executable, "-c", "from memfw.entrypoint import main; main()", *argv],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert proc.returncode == 2, (argv, proc.stdout, proc.stderr)
        assert proc.stderr.splitlines() == ["error: config_error"], (argv, proc.stderr)
    assert not (tmp_path / "okf-out").exists()
    assert not (tmp_path / "proj-out").exists()
    assert not (tmp_path / "obs-out").exists()

    # Write switch vault
    v_write = tmp_path / "v_all_write"
    r_write = Repository(v_write)
    r_write.init()
    r_write.add("PubW", "SYNTH_WRITE_BODY", memory_id="m-w", privacy="public")
    cand = tmp_path / "cand.md"
    cand.write_text("---\ntitle: C\nproposal_id: p1\n---\n\nBody\n", encoding="utf-8")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    r_write.config_path.write_text('write:\n  tombstone_check: "false"\n', encoding="utf-8")
    before_events = r_write.events_path.read_bytes()

    write_cli_cases = [
        ["delete", "m-w", "-r", str(v_write), "--apply"],
        ["delete", "m-w", "-r", str(v_write), "--dry-run"],
        ["candidate-apply", str(cand), "-r", str(v_write), "--apply"],
        ["forget", "run", "-r", str(v_write), "--policy", "fifo", "--apply"],
        ["okf", "import", str(bundle), "-r", str(v_write), "--apply"],
        ["dream", "run", "-r", str(v_write), "--dry-run"],
        ["dream", "skills", "-r", str(v_write), "--dry-run"],
        ["conversations", "worker", "-r", str(v_write)],
    ]
    for argv in write_cli_cases:
        proc = subprocess.run(
            [sys.executable, "-c", "from memfw.entrypoint import main; main()", *argv],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert proc.returncode == 2, (argv, proc.stdout, proc.stderr)
        assert proc.stderr.splitlines() == ["error: config_error"], (argv, proc.stderr)
    assert r_write.events_path.read_bytes() == before_events
    assert (r_write.memories_dir / "m-w.md").exists()

    # MCP entries (native memory_context + two_stage + Fleet recall & memory_search)
    monkeypatch.setenv("HOME", str(tmp_path / "mcp-home"))
    (tmp_path / "mcp-home").mkdir(exist_ok=True)
    for gw in (Gateway(v_priv), Gateway(v_priv, fleet_compat=True)):
        for tool_name, args in (
            ("memory_search", {"query": "SYNTH_ALL_BODY", "mode": "two_stage"}),
            ("memory_get", {"memory_id": "m-pub"}),
            ("recall", {"query": "SYNTH_ALL_BODY"}),
            ("memory_context", {"query": "SYNTH_ALL_BODY"}),
        ):
            if not gw.fleet_compat_enabled() and tool_name == "recall":
                continue
            if gw.fleet_compat_enabled() and tool_name == "memory_context":
                continue
            reply: list[dict[str, Any]] = []
            gw.respond = reply.append  # type: ignore[method-assign]
            gw.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                }
            )
            assert len(reply) == 1
            assert "config_error" in json.dumps(reply[0]), (
                gw.fleet_compat_enabled(),
                tool_name,
                reply[0],
            )

    from memfw.index.readonly import ServiceError, search_vault

    with pytest.raises(ServiceError, match="config_error"):
        search_vault(v_priv, "SYNTH_ALL_BODY")
