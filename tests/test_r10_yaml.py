"""A malformed YAML constructor and a legal merge pass through the real entry points."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from memfw.core.repository import Repository
from memfw.core.vault_yaml import read_vault_yaml
from memfw.index import MemoryIndex
from tests.test_mcp_vault_yaml_snapshot import _stdio_search

_BAD = b"extra: !!bool synthetic_bad_value\n"
_MERGE = b"defaults: &defaults {history_keep: 7}\n<<: *defaults\n"
_DUPLICATE = b"history_keep: 7\n"
_CALLS = {
    "on": {"name": "recall", "arguments": {"query": "Calibration"}},
    "off": {"name": "memory_search", "arguments": {"mode": "fts", "query": "Calibration"}},
}


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repository:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("Calibration", "Synthetic calibration.", memory_id="fixture", privacy="public")
    MemoryIndex(repo.index_path).rebuild(repo)
    return repo


@pytest.mark.parametrize("tag", ["bool", "timestamp", "int"])
def test_bad_scalar_constructor_has_one_internal_diagnostic(tmp_path: Path, tag: str) -> None:
    (tmp_path / "vault.yaml").write_text(f"extra: !!{tag} synthetic_bad_value\n", encoding="utf-8")
    snapshot = read_vault_yaml(tmp_path)
    assert snapshot.config is None
    assert snapshot.error_code == "config_unreadable"


def test_any_constructor_failure_is_confined_to_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "vault.yaml").write_bytes(b"ok: true\n")

    def broken(*args: object, **kwargs: object) -> object:
        raise RuntimeError("synthetic_constructor_detail")

    monkeypatch.setattr(yaml, "load", broken)
    assert read_vault_yaml(tmp_path).error_code == "config_unreadable"


def test_explicit_overrides_and_first_base_wins(tmp_path: Path) -> None:
    (tmp_path / "vault.yaml").write_text(
        "base: &base {history_keep: 7, left: 1}\n"
        "other: &other {history_keep: 4, right: 2}\n"
        "derived: &derived {<<: [*base, *other]}\n"
        "history_keep: 2\n<<: *derived\n",
        encoding="utf-8",
    )
    cfg = read_vault_yaml(tmp_path).checked_config()
    assert cfg is not None
    assert (cfg["history_keep"], cfg["left"], cfg["right"]) == (2, 1, 2)
    assert cfg["derived"] == {"history_keep": 7, "left": 1, "right": 2}


@pytest.mark.parametrize("document", [
    b"<<: {nested: 1, nested: 2}\n",
    b"defaults: &defaults {x: 1}\n<<: *defaults\nx: 2\nx: 3\n",
])
def test_explicit_duplicates_inside_or_beside_merges_are_rejected(
    tmp_path: Path, document: bytes,
) -> None:
    (tmp_path / "vault.yaml").write_bytes(document)
    assert read_vault_yaml(tmp_path).error_code == "config_unreadable"


@pytest.mark.parametrize("suffix", [_BAD, _MERGE, _DUPLICATE], ids=["bad-tag", "merge", "dup"])
def test_fts_cli_yaml(repository: Repository, suffix: bytes) -> None:
    config = repository.config_path
    config.write_bytes(config.read_bytes() + suffix)
    result = subprocess.run(
        [str(Path(sys.executable).with_name("memfw")), "search", "Calibration",
         "--mode", "fts", "--json", "--root", str(repository.root)],
        capture_output=True, timeout=15, check=False,
    )
    if suffix == _MERGE:
        assert result.returncode == 0 and b"fixture" in result.stdout
    else:
        assert result.returncode == 2 and b"config_error" in result.stderr
        assert not result.stdout
    assert b"synthetic_bad_value" not in result.stderr and b"Traceback" not in result.stderr


def _assert_response(result: dict, mode: str, *, invalid: bool) -> None:
    content = result["content"][0]["text"]
    if mode == "off" and invalid:
        assert result == {"isError": True, "content": [{"type": "text", "text": "config_error"}]}
        return
    assert not result["isError"]
    body = json.loads(content)
    if mode == "on":
        assert (body["degraded"].get("memory") == "config_error") == invalid
        if invalid:
            assert body["degraded"] == {"memory": "config_error", "notes": "config_error"}
    else:
        assert [hit["id"] for hit in body["results"]] == ["fixture"]


@pytest.mark.parametrize("mode", ["on", "off"], ids=["fleet", "native"])
@pytest.mark.parametrize("suffix", [_BAD, _MERGE, _DUPLICATE], ids=["bad-tag", "merge", "dup"])
def test_stdio_starts_with_typed_scalar_or_merge(
    repository: Repository, mode: str, suffix: bytes,
) -> None:
    config = repository.config_path
    config.write_bytes(config.read_bytes() + suffix)
    reply = _stdio_search(config, selection=mode, call=_CALLS[mode])
    _assert_response(reply["result"], mode, invalid=suffix != _MERGE)


@pytest.mark.parametrize("mode", ["on", "off"], ids=["fleet", "native"])
def test_stdio_survives_bad_constructor_between_calls(repository: Repository, mode: str) -> None:
    config = repository.config_path
    original = config.read_bytes()
    env = {**os.environ, "MEMFW_MCP_FLEET_COMPAT": "1" if mode == "on" else "0"}
    with subprocess.Popen(
        [str(Path(sys.executable).with_name("memfw-mcp")), "--root", str(repository.root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    ) as proc:
        assert proc.stdin and proc.stdout and proc.stderr
        try:
            for index, suffix in enumerate((b"", _BAD, _MERGE)):
                replacement = config.with_suffix(".next")
                replacement.write_bytes(original + suffix)
                replacement.replace(config)
                request = {"jsonrpc": "2.0", "id": index, "method": "tools/call",
                           "params": _CALLS[mode]}
                proc.stdin.write(json.dumps(request).encode() + b"\n")
                proc.stdin.flush()
                assert select.select([proc.stdout], [], [], 15)[0]
                reply = json.loads(proc.stdout.readline())
                _assert_response(reply["result"], mode, invalid=suffix == _BAD)
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
            assert proc.stderr.read() == b"memfw MCP server ready\n"
        finally:
            if proc.poll() is None:
                proc.kill()
