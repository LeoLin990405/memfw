"""Slice A round 6: handoff citations, withheld bodies, and the size cap."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.handoff.lineage import annotate_pack
from memfw.handoff.pack import HandoffError, build_pack
from memfw.handoff.schema import DEFAULT_BYTES, EXIT_USAGE, MIN_BYTES, SCHEMA
from memfw.history.conversations import ConversationStore
from memfw.history.redact import has_secret
from memfw.history.sources.base import StoreRoot
from memfw.history.transcripts import WITHHELD
from tests.handoff_fixtures import ListReader, record

runner = CliRunner()
TOKEN = "".join(("s", "k", "-", "a1b2c3d4e5f6g7h8i9j0"))
EMAIL = "synth.user@example.com"
HOME = "".join(("/", "home", "/", "synthuser", "/notes"))
PUBLIC_BODY = "public-visible-body-ok"
PRIVATE_MARK = "Q" * 80


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _vault(path: Path) -> Repository:
    repository = Repository(path)
    repository.init()
    return repository


def _switch(repository: Repository, enabled: bool) -> None:
    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": enabled}
    repository.configure(config)


def _store(tmp: Path, rows: list[Any], *, origin: str = "worker", session: str = "s1") -> Path:
    db = tmp / "data" / "conversations.sqlite"
    root = tmp / "roots"
    root.mkdir(parents=True, exist_ok=True)
    ConversationStore(db).ingest(
        ListReader("claude", {session: rows}), [StoreRoot(root, origin)]
    )
    return db


def _invoke(root: Path, db: Path, *args: str, session: str = "s1") -> Any:
    return runner.invoke(
        app,
        [
            "handoff",
            "claude",
            session,
            "--root",
            str(root),
            "--store",
            str(db),
            "--no-git",
            *args,
        ],
    )


def _pack(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    loaded = json.loads(result.stdout)
    assert isinstance(loaded, dict)
    return loaded


def _windows(body: str, size: int = 16) -> list[str]:
    text = body.strip()
    if len(text) < size:
        return []
    return [text[index : index + size] for index in range(0, len(text) - size + 1, size)]


def test_truncated_private_fragment_is_gone_from_json_and_markdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path / "vault")
    private = "PRIV" + ("Q" * 1800)
    repository.add("Public", PUBLIC_BODY, memory_id="pub1", privacy="public")
    repository.add("Private", private, memory_id="priv1", privacy="local-private")
    preamble = "PREAMBLE " * 40
    turn = f"mem:pub1 mem:priv1 {PUBLIC_BODY} {preamble}{private}"
    db = _store(
        tmp_path / "store",
        [
            record("claude", "s1", 0, "user", "start"),
            record("claude", "s1", 1, "assistant", turn),
        ],
    )
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    common = ("--no-save", "--max-bytes", str(MIN_BYTES))
    json_result = _invoke(repository.root, db, "--format", "json", *common)
    md_result = _invoke(repository.root, db, "--format", "md", *common)
    pack = _pack(json_result)
    assert pack["privacy"] == "local-private"
    assert PUBLIC_BODY in json_result.stdout
    assert PUBLIC_BODY in md_result.stdout
    leaked = [window for window in _windows(private) if window in json_result.stdout]
    leaked += [window for window in _windows(private) if window in md_result.stdout]
    assert leaked == []
    assert pack["privacy"] != "public" or leaked == []


def test_citation_in_a_turn_dropped_by_recent_still_scrubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path / "vault")
    private = "DROPPEDBODY" + ("Z" * 40)
    repository.add("Private", private, memory_id="priv1", privacy="local-private")
    db = _store(
        tmp_path / "store",
        [
            record("claude", "s1", 0, "user", "earlier mem:priv1"),
            record("claude", "s1", 1, "assistant", "working"),
            record("claude", "s1", 2, "user", f"quote {private} later"),
        ],
    )
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    result = _invoke(
        repository.root, db, "--format", "json", "--no-save", "--recent", "1"
    )
    pack = _pack(result)
    assert pack["privacy"] == "local-private"
    assert private not in result.stdout
    assert "Z" * 16 not in result.stdout
    assert [item["id"] for item in pack["memories"]] == []
    md = _invoke(repository.root, db, "--format", "md", "--no-save", "--recent", "1")
    assert md.exit_code == 0, md.output
    assert private not in md.stdout
    assert "Z" * 16 not in md.stdout


def test_mem_token_in_the_task_is_not_a_citation(tmp_path: Path) -> None:
    repository = _vault(tmp_path / "vault")
    repository.add("Public", PUBLIC_BODY, memory_id="pub1", privacy="public")
    repository.add("Private", "task-only-private-body", memory_id="priv1", privacy="local-private")
    db = _store(tmp_path / "store", [record("claude", "s1", 0, "user", "please read mem:pub1")])
    task = tmp_path / "task.txt"
    task.write_text("continue mem:priv1 now", encoding="utf-8")
    result = _invoke(
        repository.root,
        db,
        "--format",
        "json",
        "--no-save",
        "--task-file",
        str(task),
    )
    pack = _pack(result)
    assert [item["id"] for item in pack["memories"]] == ["pub1"]
    assert pack["privacy"] == "public"
    assert "task-only-private-body" not in result.stdout
    assert PUBLIC_BODY in result.stdout
    assert pack["system"]["goal_source"] == "task_file"
    assert "mem:priv1" in pack["system"]["goal"]


def test_public_and_private_memories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _vault(tmp_path / "vault")
    private = "PRIVATEBODY" + PRIVATE_MARK
    repository.add("Public", PUBLIC_BODY, memory_id="pub1", privacy="public")
    repository.add("Private", private, memory_id="priv1", privacy="local-private")
    db = _store(
        tmp_path / "store",
        [record("claude", "s1", 0, "user", f"mem:pub1 mem:priv1 {PUBLIC_BODY} {private}")],
    )
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,shared")
    result = _invoke(repository.root, db, "--format", "json", "--no-save")
    pack = _pack(result)
    md = _invoke(repository.root, db, "--format", "md", "--no-save")
    assert pack["privacy"] == "public"
    assert PUBLIC_BODY in result.stdout
    assert PUBLIC_BODY in md.stdout
    assert private not in result.stdout
    assert private not in md.stdout
    assert [item["id"] for item in pack["memories"]] == ["pub1"]
    assert pack["memories"][0]["body"] == PUBLIC_BODY


def test_safe_text_redacts_a_public_memory_without_changing_privacy(tmp_path: Path) -> None:
    repository = _vault(tmp_path / "vault")
    body = f"Mail {EMAIL} lives at {HOME} token {TOKEN}"
    assert has_secret(body)
    repository.add("Public contact", body, memory_id="pub1", privacy="public")
    db = _store(tmp_path / "store", [record("claude", "s1", 0, "user", "see mem:pub1")])
    result = _invoke(repository.root, db, "--format", "json")
    pack = _pack(result)
    saved = db.parent / "handoffs" / pack["saved_as"]
    saved_text = saved.read_text(encoding="utf-8")
    md = _invoke(repository.root, db, "--format", "md", "--no-save")
    assert md.exit_code == 0, md.output
    assert pack["privacy"] == "public"
    assert pack["memories"][0]["body"] == WITHHELD
    for text in (result.stdout, saved_text, md.stdout):
        assert EMAIL not in text
        assert "synthuser" not in text
        assert TOKEN not in text
        assert HOME not in text


def test_max_bytes_keeps_privacy_and_memories(tmp_path: Path) -> None:
    repository = _vault(tmp_path / "vault")
    repository.add("Big", "B" * 20000, memory_id="big1", privacy="public")
    db = _store(tmp_path / "store", [record("claude", "s1", 0, "user", "mem:big1")])
    for cap in (MIN_BYTES, MIN_BYTES + 1, 2304, 2560, 3072):
        result = _invoke(
            repository.root,
            db,
            "--format",
            "json",
            "--no-save",
            "--max-bytes",
            str(cap),
        )
        pack = _pack(result)
        assert "privacy" in pack and "memories" in pack
        assert len(result.stdout.encode()) <= cap
        assert pack["memories"] == []
        assert pack["privacy"] == "local-private"
    roomy = _invoke(
        repository.root, db, "--format", "json", "--no-save", "--max-bytes", "65536"
    )
    wide = _pack(roomy)
    assert wide["privacy"] == "public"
    assert wide["memories"][0]["body"] == "B" * 20000


def test_cap_that_cannot_hold_lineage_keys_is_pack_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _vault(tmp_path / "vault")
    db = _store(
        tmp_path / "store",
        [record("claude", "s1", 0, "user", "hi"), record("claude", "s1", 1, "assistant", "ok")],
    )
    from memfw.handoff.pack import json_size

    real = json_size

    def inflated(pack: dict[str, Any]) -> int:
        return real(pack) + 900

    monkeypatch.setattr("memfw.handoff.cli.json_size", inflated)
    tight = _invoke(
        repository.root, db, "--format", "json", "--no-save", "--max-bytes", str(MIN_BYTES)
    )
    assert tight.exit_code == EXIT_USAGE
    assert json.loads(tight.stdout) == {
        "schema": SCHEMA,
        "status": "unavailable",
        "reason": "pack_too_large",
    }
    monkeypatch.setattr("memfw.handoff.cli.json_size", real)
    roomy = _invoke(
        repository.root, db, "--format", "json", "--no-save", "--max-bytes", "4096"
    )
    pack = _pack(roomy)
    assert "privacy" in pack and "memories" in pack
    assert pack["memories"] == []
    assert pack["privacy"] == "local-private"
    oversized = {
        "notice": "n" * 4000,
        "max_bytes": MIN_BYTES,
        "system": {"goal": "", "recent_turns": []},
    }
    with pytest.raises(HandoffError) as error:
        annotate_pack(oversized, repository.root)
    assert error.value.code == EXIT_USAGE
    assert error.value.reason == "pack_too_large"
    assert "memories" in oversized and oversized["privacy"] == "local-private"


def test_switch_off_matches_build_pack(tmp_path: Path) -> None:
    repository = _vault(tmp_path / "vault")
    _switch(repository, False)
    private = "private-body-off-switch"
    repository.add("Private", private, memory_id="priv1", privacy="local-private")
    db = _store(
        tmp_path / "store",
        [record("claude", "s1", 0, "user", f"mem:priv1 {private}")],
    )
    result = _invoke(repository.root, db, "--format", "json", "--no-save")
    pack = _pack(result)
    direct = build_pack(
        db, "claude", "s1", git=False, max_bytes=DEFAULT_BYTES, saved_as=None
    )
    assert pack == direct
    assert "privacy" not in pack and "memories" not in pack
    assert private in result.stdout


def test_non_string_privacy_is_not_read_as_its_string_form(tmp_path: Path) -> None:
    repository = _vault(tmp_path / "vault")
    repository.add("Num", "numeric-privacy-body", memory_id="num1", privacy="public")
    repository.add("Public", PUBLIC_BODY, memory_id="pub1", privacy="public")
    path = repository.memories_dir / "num1.md"
    text = path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(text.split("---", 2)[1])
    assert isinstance(loaded, dict)
    loaded["privacy"] = 1
    body = text.split("---", 2)[2]
    path.write_text(
        "---\n" + yaml.safe_dump(loaded, sort_keys=False) + "---" + body,
        encoding="utf-8",
    )
    db = _store(
        tmp_path / "store",
        [record("claude", "s1", 0, "user", "mem:num1 mem:pub1")],
    )
    pack = _pack(_invoke(repository.root, db, "--format", "json", "--no-save"))
    by_id = {item["id"]: item for item in pack["memories"]}
    assert by_id["num1"]["privacy"] == "local-private"
    assert "numeric-privacy-body" in by_id["num1"]["body"]
    assert pack["privacy"] == "local-private"
