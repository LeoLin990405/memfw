"""Slice A round 6: one-read admit (C1), raw privacy class (I3), audit closer (M1)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.catalog_admit import admit_document_privacy
from memfw.core.errors import NotFoundError
from memfw.core.privacy_audit import REMOTE_ENTRANCES, audit_report, impact_count
from memfw.core.privacy_snapshot import source_digest
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.okf.export import export_okf
from memfw.projections.obsidian import ObsidianProjector
from memfw.runtime.runtime import build_runtime

RUNNER = CliRunner()
REMOTE = frozenset({"public", "shared"})
LOCAL = frozenset({"public", "shared", "local-private"})
FORMS = {
    "number": "privacy: 1",
    "listing": "privacy: [a]",
    "flag": "privacy: true",
    "mapping": "privacy: {kind: note}",
    "empty": 'privacy: ""',
    "blank": 'privacy: "   "',
}


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _vault(tmp_path: Path, *, legacy: str = "public") -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    config = repository.read_config()
    config["legacy_privacy_default"] = legacy
    repository.configure(config)
    return repository


def _rewrite(repository: Repository, memory_id: str, line: str | None) -> None:
    path = repository.root / "memories" / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    assert "privacy: public" in text
    if line is None:
        text = text.replace("privacy: public\n", "", 1)
    else:
        text = text.replace("privacy: public", line, 1)
    path.write_text(text, encoding="utf-8")


def _plant(
    repository: Repository, memory_id: str, body: str, line: str | None = "privacy: public"
) -> None:
    repository.add("Synthetic", body, memory_id=memory_id, privacy="public")
    if line != "privacy: public":
        _rewrite(repository, memory_id, line)


def _tree(root: Path) -> str:
    parts: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _mcp(
    gateway: Gateway,
    name: str,
    arguments: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> str:
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    return capsys.readouterr().out


def _runtime(root: Path, clearance: frozenset[str]):
    return build_runtime(
        root,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
        clearance=clearance,
        record_access=False,
    )


def test_indented_closer_hides_private_body_from_remote_get_and_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    repository = _vault(tmp_path)
    marker = "indented-closer-body-r6c1"
    _plant(repository, "mem-indent", f"synthetic batch {marker}")
    path = repository.root / "memories" / "mem-indent.md"
    text = path.read_text(encoding="utf-8")
    block = "note: |\n  keep\n  ---\n  tail\n"
    path.write_text(
        text.replace("privacy: public\n", block + "privacy: local-private\n", 1),
        encoding="utf-8",
    )
    MemoryIndex(repository.index_path).rebuild(repository)

    gateway = Gateway(repository.root, fleet_compat=True, clearance="public,shared")
    got = _mcp(gateway, "memory_get", {"memory_id": "mem-indent"}, capsys)
    found = _mcp(gateway, "memory_search", {"query": marker}, capsys)
    assert marker not in got
    assert marker not in found
    assert "mem-indent" not in found

    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    result = RUNNER.invoke(
        app, ["search", marker, "--root", str(repository.root), "--json", "--mode", "fts"]
    )
    assert result.exit_code == 0
    assert marker not in result.stdout
    assert "mem-indent" not in result.stdout


def test_explicit_privacy_present_overrides_the_bound_snapshot(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _plant(repository, "mem-explicit", "explicit-privacy-body", "privacy: local-private")
    document = repository.get("mem-explicit")
    assert not admit_document_privacy(
        document,
        clearance=REMOTE,
        legacy_privacy="public",
        unified=True,
    )
    assert admit_document_privacy(
        document,
        clearance=REMOTE,
        legacy_privacy="public",
        unified=True,
        privacy="public",
        present=True,
    )


@pytest.mark.parametrize("first_private", [True, False])
def test_get_body_and_admit_come_from_the_same_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_private: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_MCP_CLEARANCE", raising=False)
    repository = _vault(tmp_path)
    _plant(repository, "mem-race", "seed body")
    original = (repository.root / "memories" / "mem-race.md").read_text(encoding="utf-8")
    public = _retarget(original, "public", "public-body-r6c1")
    private = _retarget(original, "local-private", "private-body-r6c1")
    first, second = (private, public) if first_private else (public, private)
    runtime = _runtime(repository.root, REMOTE)
    gateway = Gateway(repository.root, fleet_compat=False, clearance="public,shared")
    state = {"n": 0}

    def _serve() -> str:
        state["n"] += 1
        return first if state["n"] == 1 else second

    original_bytes = Path.read_bytes
    original_text = Path.read_text

    def _target(self: Path) -> bool:
        return self.name == "mem-race.md"

    def read_bytes(self: Path, *args: object, **kwargs: object) -> bytes:
        if _target(self):
            return _serve().encode("utf-8")
        return original_bytes(self, *args, **kwargs)

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        if _target(self):
            return _serve()
        return original_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "read_text", read_text)

    document = repository.get("mem-race")
    admitted = runtime.privacy_admits(document)
    returned = document.body if admitted else ""
    assert "private-body-r6c1" not in returned
    if admitted:
        runtime.require_visible(document)
        assert returned == "public-body-r6c1"
        assert source_digest(document) == _digest(public)
    else:
        with pytest.raises(NotFoundError):
            runtime.require_visible(document)
    assert state["n"] == 1
    assert source_digest(document) == _digest(first)
    assert admitted is (not first_private)

    state["n"] = 0
    payload = _mcp(gateway, "memory_get", {"memory_id": "mem-race"}, capsys)
    assert "private-body-r6c1" not in payload
    if not first_private:
        assert "public-body-r6c1" in payload
        assert state["n"] == 1


def _retarget(text: str, privacy: str, body: str) -> str:
    head, _sep, _tail = text.partition("\n---\n")
    lines = []
    for line in head.split("\n"):
        lines.append(("privacy: " + privacy) if line.startswith("privacy:") else line)
    return "\n".join(lines) + f"\n---\n\n{body}\n"


def test_malformed_forms_hide_from_remote_and_show_for_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("MEMFW_MCP_CLEARANCE", "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_OBSIDIAN"):
        monkeypatch.delenv(name, raising=False)
    repository = _vault(tmp_path)
    markers = {name: f"form-{name}-marker-r6i3" for name in FORMS}
    for name, line in FORMS.items():
        _plant(repository, f"mem-{name}", f"synthetic batch {markers[name]}", line)
    _plant(repository, "mem-shown", "synthetic batch shown-marker-r6i3", "privacy: public")
    MemoryIndex(repository.index_path).rebuild(repository)

    hidden = list(markers.values())
    remote = Gateway(repository.root, fleet_compat=True, clearance="public,shared")
    local = Gateway(repository.root, fleet_compat=True, clearance="public,shared,local-private")
    remote_search = _mcp(remote, "memory_search", {"query": "synthetic"}, capsys)
    local_search = _mcp(local, "memory_search", {"query": "synthetic"}, capsys)
    for name, marker in markers.items():
        assert marker not in remote_search
        assert f"mem-{name}" not in remote_search
        assert f"mem-{name}" in local_search
        assert marker not in _mcp(remote, "memory_get", {"memory_id": f"mem-{name}"}, capsys)
        got = _mcp(local, "memory_get", {"memory_id": f"mem-{name}"}, capsys)
        assert marker in got
    assert "mem-shown" in remote_search

    home = str(tmp_path / "home")
    remote_env = os.environ.copy()
    remote_env["HOME"] = home
    remote_env["MEMFW_MCP_CLEARANCE"] = "public,shared"
    local_env = os.environ.copy()
    local_env["HOME"] = home
    local_env["MEMFW_MCP_CLEARANCE"] = "public,shared,local-private"
    remote_cli = RUNNER.invoke(
        app,
        ["search", "synthetic", "--root", str(repository.root), "--json", "--mode", "hybrid"],
        env=remote_env,
    )
    assert remote_cli.exit_code == 0
    local_cli = RUNNER.invoke(
        app,
        ["search", "synthetic", "--root", str(repository.root), "--json", "--mode", "hybrid"],
        env=local_env,
    )
    assert local_cli.exit_code == 0
    for name, marker in markers.items():
        assert marker not in remote_cli.stdout
        assert f"mem-{name}" not in remote_cli.stdout
        assert f"mem-{name}" in local_cli.stdout

    remote_bundle = tmp_path / "bundle-remote"
    local_bundle = tmp_path / "bundle-local"
    export_okf(repository.root, remote_bundle, clearance="public,shared")
    export_okf(repository.root, local_bundle, clearance="public,shared,local-private")
    remote_text = _tree(remote_bundle)
    local_text = _tree(local_bundle)
    for marker in hidden:
        assert marker not in remote_text
        assert marker in local_text
        assert "local-private" in _file_with(local_bundle, marker)
    assert "shown-marker-r6i3" in remote_text

    for enabled in ("0", "1"):
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", enabled)
        remote_board = tmp_path / f"board-remote-{enabled}"
        local_board = tmp_path / f"board-local-{enabled}"
        ObsidianProjector(clearance="public,shared").build(repository.root, remote_board)
        ObsidianProjector(clearance="public,shared,local-private").build(
            repository.root, local_board
        )
        remote_board_text = _tree(remote_board)
        local_board_text = _tree(local_board)
        for marker in hidden:
            assert marker not in remote_board_text
            assert marker in local_board_text


def _file_with(root: Path, marker: str) -> str:
    for path in sorted(root.rglob("*.md")):
        if path.name in {"index.md", "log.md"}:
            continue
        text = path.read_text(encoding="utf-8")
        if marker in text:
            return text
    raise AssertionError(marker)


def test_switch_off_keeps_stringified_number_and_exports_empty_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    repository = _vault(tmp_path)
    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": False}
    repository.configure(config)
    number = "switch-off-number-r6i3"
    blank = "switch-off-empty-r6i3"
    _plant(repository, "mem-number", number, "privacy: 1")
    _plant(repository, "mem-empty", blank, 'privacy: ""')
    opened = tmp_path / "bundle-off"
    export_okf(repository.root, opened, clearance=None)
    number_text = _file_with(opened, number)
    assert "local-private" not in number_text
    assert "1" in number_text
    remote = tmp_path / "bundle-off-remote"
    export_okf(repository.root, remote, clearance="public,shared")
    remote_text = _tree(remote)
    assert blank in remote_text
    assert number not in remote_text


def test_confidential_string_is_invisible_under_full_local_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)
    repository = _vault(tmp_path)
    marker = "confidential-string-r6i3"
    _plant(repository, "mem-secret", marker, "privacy: confidential")
    MemoryIndex(repository.index_path).rebuild(repository)
    local = Gateway(repository.root, fleet_compat=True, clearance="public,shared,local-private")
    denied = _mcp(local, "memory_get", {"memory_id": "mem-secret"}, capsys)
    assert marker not in denied
    searched = _mcp(local, "memory_search", {"query": "Synthetic"}, capsys)
    assert marker not in searched
    assert "mem-secret" not in searched
    result = RUNNER.invoke(
        app,
        ["search", "Synthetic", "--root", str(repository.root), "--json", "--mode", "hybrid"],
        env={
            **os.environ,
            "HOME": str(tmp_path / "home"),
            "MEMFW_MCP_CLEARANCE": "public,shared,local-private",
        },
    )
    assert result.exit_code == 0
    assert marker not in result.stdout
    assert "mem-secret" not in result.stdout
    bundle = tmp_path / "bundle"
    export_okf(repository.root, bundle, clearance="public,shared,local-private")
    assert marker not in _tree(bundle)
    board = tmp_path / "board"
    ObsidianProjector(clearance="public,shared,local-private").build(repository.root, board)
    assert marker not in _tree(board)
    document = repository.get("mem-secret")
    assert not admit_document_privacy(
        document, clearance=LOCAL, legacy_privacy="public", unified=True
    )


def test_audit_does_not_tighten_long_public_indented_public_or_parse_failures(
    tmp_path: Path,
) -> None:
    repository = _vault(tmp_path, legacy="local-private")
    _plant(repository, "mem-missing", "missing-key-body", None)
    _plant(repository, "mem-long", "long-frontmatter-body", "privacy: public")
    path = repository.root / "memories" / "mem-long.md"
    text = path.read_text(encoding="utf-8").replace("privacy: public\n", "", 1)
    head, _sep, tail = text.partition("\n---\n")
    pad = "".join(f"pad_{index:03d}: x\n" for index in range(230))
    path.write_text(f"{head}\n{pad}privacy: public\n---\n{tail}", encoding="utf-8")
    _plant(repository, "mem-indent", "indented-public-body", "privacy: public")
    indent = repository.root / "memories" / "mem-indent.md"
    indent.write_text(
        indent.read_text(encoding="utf-8").replace(
            "privacy: public\n",
            "note: |\n  keep\n  ---\n  tail\nprivacy: public\n",
            1,
        ),
        encoding="utf-8",
    )
    (repository.root / "memories" / "mem-broken.md").write_text(
        "---\n" + "".join(f"a_{index}: 1\n" for index in range(250)),
        encoding="utf-8",
    )
    (repository.root / "memories" / "mem-list.md").write_text(
        "---\n- not-a-mapping\n---\nbody\n",
        encoding="utf-8",
    )
    assert impact_count(repository.root, "local-private") == 1
    report = audit_report(repository.root, "local-private")
    assert set(report["entries"]) == set(REMOTE_ENTRANCES)
    assert set(report["entries"].values()) == {1}
