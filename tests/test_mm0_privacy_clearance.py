"""MM0: the ``privacy`` field and clearance filtering on the vault's exits.

Leak tests: under a ``public,shared`` clearance no ``local-private`` (or
unknown) memory or note reaches the HTTP read-only service, an OKF bundle,
the notes MCP server or the memfw MCP server. Each local-private document
carries a marker word; the leak count is the number of times a marker shows
up in what an exit returns, and must be 0. Without a clearance every exit
returns what it returned before MM0.
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

import scripts.memfw_readonly_service as service
from memfw.cli import app
from memfw.core.errors import IntegrityError, NotFoundError
from memfw.core.markdown_parse import parse_memory_markdown
from memfw.core.models import EventKind, MemoryDocument
from memfw.core.repository import Repository
from memfw.index import MemoryIndex, read_path
from memfw.index.readonly import search_vault
from memfw.mcp.server import Gateway
from memfw.notes.feedback import FeedbackStore
from memfw.notes.index import NotesIndex
from memfw.notes.mcp import NotesGateway
from memfw.okf import export_okf
from memfw.ports import privacy
from memfw.ports.reference import _vault as reference
from memfw.related import RelatedIndex
from memfw.storage.markdown import MarkdownStorageMixin
from scripts.memfw_readonly_service import ServiceError, related_vault

BASE = datetime(2026, 11, 6, tzinfo=UTC)
REMOTE = "public,shared"
#: Words that appear only in documents a ``public,shared`` clearance withholds.
MARKERS = ("zebracorn", "quokkalith", "narwhaline", "axolotlite", "pangolium")


def _doc(memory_id: str, body: str, *, privacy_value: str | None = None, tags=()) -> MemoryDocument:
    return MemoryDocument(
        id=memory_id,
        title=f"corpus {memory_id}",
        body=body,
        tags=list(tags),
        privacy=privacy_value,
        created_at=BASE,
        updated_at=BASE,
    )


#: (document, admitted under public,shared with no legacy default set)
CASES: list[tuple[MemoryDocument, bool]] = [
    (_doc("m-public", "corpus keyword public text", privacy_value="public"), True),
    (_doc("m-shared", "corpus keyword shared text", privacy_value="Shared"), True),
    (_doc("m-private", "corpus keyword zebracorn", privacy_value="local-private"), False),
    # No field: the legacy default, local-private unless the vault sets one.
    (_doc("m-legacy", "corpus keyword quokkalith"), False),
    # Unrecognised value: unknown, never admitted.
    (_doc("m-unknown", "corpus keyword narwhaline", privacy_value="secret"), False),
    # Tags only ever make it stricter.
    (
        _doc(
            "m-tagged",
            "corpus keyword axolotlite",
            privacy_value="public",
            tags=("Sensitivity:Private",),
        ),
        False,
    ),
    (
        _doc(
            "m-ptag",
            "corpus keyword pangolium",
            privacy_value="shared",
            tags=("privacy:LOCAL-PRIVATE",),
        ),
        False,
    ),
]
ADMITTED = {document.id for document, admitted in CASES if admitted}
WITHHELD = {document.id for document, admitted in CASES if not admitted}


def _leaks(payload: object) -> int:
    text = json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload
    return sum(text.count(marker) for marker in MARKERS)


def _vault(root: Path, *, legacy: str | None = None) -> Path:
    repository = Repository(root)
    repository.init()
    if legacy is not None:
        config = repository.read_config()
        config[privacy.LEGACY_PRIVACY_KEY] = legacy
        repository.configure(config)
    (root / "memories").mkdir(exist_ok=True)
    for document, _admitted in CASES:
        path = root / "memories" / f"{document.id}.md"
        path.write_bytes(MarkdownStorageMixin.render(document).encode("utf-8"))
    MemoryIndex(repository.index_path).rebuild(repository)
    return root


# ---------------------------------------------------------------------------
# The classification and its stdlib copy
# ---------------------------------------------------------------------------

FIELD_VALUES = [None, "public", "PUBLIC", " shared ", "local-private", "Local-Private", "x", ""]
TAG_SETS = [
    (),
    ("privacy:public",),
    ("privacy:fleet",),
    ("privacy:none",),
    ("privacy:local-private",),
    ("privacy:weird",),
    ("sensitivity:private",),
    ("SENSITIVITY:secret",),
    ("privacy:none", "privacy:LOCAL-PRIVATE"),
]
LEGACIES = ["public", "shared", "local-private", "bogus", None]
CLEARANCES = [
    None,
    "",
    "public",
    "public,shared",
    "PUBLIC, Shared",
    "shared,bogus",
    ",",
    ["shared"],
]


def test_stdlib_copy_matches_the_ports_module() -> None:
    for value, tags, legacy in itertools.product(FIELD_VALUES, TAG_SETS, LEGACIES):
        expected = privacy.effective_level(value, tags, legacy=legacy)  # type: ignore[arg-type]
        assert read_path.effective_level(value, tags, legacy=legacy) == expected
        metadata = {"privacy": value, "tags": list(tags)}
        assert read_path.metadata_level(metadata, legacy) == privacy.metadata_level(
            metadata,
            legacy,  # type: ignore[arg-type]
        )
        assert read_path.legacy_default(legacy) == privacy.legacy_default(legacy)
    for clearance in CLEARANCES:
        parsed = privacy.parse_clearance(clearance)
        assert read_path.parse_clearance(clearance) == parsed
        assert read_path.clearance_is_valid(clearance) == privacy.clearance_is_valid(clearance)
        for level in (*privacy.PRIVACY_LEVELS, "unknown"):
            assert read_path.admits(parsed, level) == privacy.admits(parsed, level)
    assert read_path.PRIVACY_LEVELS == privacy.PRIVACY_LEVELS
    assert read_path.LEGACY_PRIVACY_KEY == privacy.LEGACY_PRIVACY_KEY


def test_strictest_wins_and_unknown_is_never_admitted() -> None:
    assert privacy.effective_level("public", ["sensitivity:private"]) == "local-private"
    assert privacy.effective_level("local-private", ["privacy:public"]) == "local-private"
    assert privacy.effective_level(None, [], legacy="shared") == "shared"
    assert privacy.effective_level(None, []) == "local-private"
    assert privacy.effective_level("Top-Secret", []) == "unknown"
    assert privacy.effective_level("shared", ["sensitivity:secret"]) == "unknown"
    every = frozenset(privacy.PRIVACY_LEVELS)
    assert not privacy.admits(every, "unknown")
    assert privacy.admits(None, "unknown")  # no clearance configured: no filtering
    assert privacy.parse_clearance("shared,typo") == frozenset({"public"})
    assert privacy.parse_clearance(None) is None


# ---------------------------------------------------------------------------
# The field: old files byte-identical, write rules
# ---------------------------------------------------------------------------


def test_files_without_privacy_keep_their_bytes(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    document = repository.add("plain", "a memory from before MM0", memory_id="old")
    raw = (repository.memories_dir / "old.md").read_text(encoding="utf-8")
    assert "privacy" not in raw
    parsed = repository.parse(raw, expected_id="old")
    assert parsed.privacy is None
    assert repository.render(parsed) == raw
    assert "privacy" not in document.model_dump()
    updated = repository.update("old", body="edited body")
    assert "privacy" not in (repository.memories_dir / "old.md").read_text(encoding="utf-8")
    assert updated.privacy is None


def test_privacy_is_written_only_when_set(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("set", "body", memory_id="set", privacy=" Shared ")
    raw = (repository.memories_dir / "set.md").read_text(encoding="utf-8")
    assert "\nprivacy: shared\n" in raw
    parsed = repository.get("set")
    assert parsed.privacy == "shared"
    assert repository.render(parsed) == raw
    with pytest.raises(IntegrityError):
        repository.add("bad", "body", privacy="secret")


def test_unrecognised_privacy_in_a_file_stays_readable_and_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "memories" / "odd.md"
    path.parent.mkdir(exist_ok=True)
    text = MarkdownStorageMixin.render(_doc("odd", "body")).replace(
        "\n---\n\nbody", "\nprivacy:\n- a\n- b\n---\n\nbody"
    )
    path.write_text(text, encoding="utf-8")
    document = Repository(root).get("odd")
    assert privacy.effective_level(document.privacy, document.tags) == "unknown"


def test_only_a_human_may_loosen_privacy(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("x", "body", memory_id="x", privacy="local-private")
    with pytest.raises(IntegrityError, match="loosen"):
        repository.update("x", actor="mechanism", privacy="public")
    repository.update("x", actor="human", privacy="public")
    repository.update("x", actor="mechanism", privacy="local-private")
    assert repository.get("x").privacy == "local-private"
    with pytest.raises(IntegrityError):
        repository.update("x", privacy="secret")


def test_legacy_default_is_validated_and_set_with_one_config_change(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    assert repository.legacy_privacy_default() == "local-private"
    with pytest.raises(IntegrityError):
        repository.configure({**repository.read_config(), "legacy_privacy_default": "open"})
    before = sum(1 for event in repository.events() if event.kind == EventKind.CONFIG_CHANGE)
    runner = CliRunner()
    shown = runner.invoke(app, ["privacy", "legacy-default", "--root", str(root)])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output) == {
        "legacy_privacy_default": "local-private",
        "configured": False,
    }
    changed = runner.invoke(app, ["privacy", "legacy-default", "SHARED", "--root", str(root)])
    assert changed.exit_code == 0, changed.output
    assert Repository(root).legacy_privacy_default() == "shared"
    after = sum(1 for event in Repository(root).events() if event.kind == EventKind.CONFIG_CHANGE)
    assert after == before + 1
    bad = runner.invoke(app, ["privacy", "legacy-default", "open", "--root", str(root)])
    assert bad.exit_code != 0


def test_cli_add_takes_privacy(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["add", "--title", "t", "--body", "b", "--privacy", "public", "--root", str(root)],
    )
    assert result.exit_code == 0, result.output
    assert Repository(root).get(result.output.strip()).privacy == "public"
    refused = runner.invoke(
        app, ["add", "--title", "t", "--body", "b", "--privacy", "open", "--root", str(root)]
    )
    assert refused.exit_code != 0


# ---------------------------------------------------------------------------
# Exit 1: HTTP read-only service
# ---------------------------------------------------------------------------


def test_http_search_leaks_nothing_under_remote_clearance(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    result = search_vault(root, "corpus keyword", limit=50, clearance=REMOTE)
    assert {item["id"] for item in result["results"]} == ADMITTED
    assert _leaks(result) == 0
    # The script's copy of the library behaves the same.
    scripted = service.search_vault(root, "corpus keyword", limit=50, clearance=REMOTE)
    assert {item["id"] for item in scripted["results"]} == ADMITTED


def test_http_search_without_clearance_is_unchanged(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    result = search_vault(root, "corpus keyword", limit=50)
    assert {item["id"] for item in result["results"]} == ADMITTED | WITHHELD
    assert all("privacy" not in item for item in result["results"])


def test_http_legacy_default_shared_keeps_old_memories_served(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault", legacy="shared")
    result = search_vault(root, "corpus keyword", limit=50, clearance=REMOTE)
    assert {item["id"] for item in result["results"]} == ADMITTED | {"m-legacy"}


def test_http_short_query_branch_is_filtered_too(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    result = search_vault(root, "co", limit=50, clearance=REMOTE)
    assert result["results"]
    assert {item["id"] for item in result["results"]} <= ADMITTED
    assert _leaks(result) == 0


@pytest.mark.parametrize("edges", [False, True])
def test_http_related_leaks_nothing_under_remote_clearance(tmp_path: Path, edges: bool) -> None:
    root = _vault(tmp_path / "vault")
    related_db = None
    if edges:
        related_db = root / "related.sqlite3"
        RelatedIndex(related_db).rebuild_memory(Repository(root))
    result = related_vault(root, "m-public", limit=50, related_db=related_db, clearance=REMOTE)
    assert not {item["id"] for item in result["results"]} & WITHHELD
    assert _leaks(result) == 0
    for withheld in WITHHELD:
        with pytest.raises(ServiceError) as caught:
            related_vault(root, withheld, limit=10, related_db=related_db, clearance=REMOTE)
        assert caught.value.status == 404
    # Without a clearance the source memory is still served.
    assert related_vault(root, "m-private", limit=10, related_db=related_db)["memory_id"]


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the suite-wide socket guard (conftest.py): this test talks to a loopback server."""

    monkeypatch.undo()


def test_http_service_reads_the_clearance_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loopback: None
) -> None:
    from tests.test_readonly_service import READ_TOKEN, _post

    root = _vault(tmp_path / "vault")
    monkeypatch.setenv("MEMFW_READONLY_ROOT", str(root))
    monkeypatch.setenv("MEMFW_READONLY_CLEARANCE", REMOTE)
    monkeypatch.setenv("MEMFW_READONLY_TOKEN", READ_TOKEN)
    monkeypatch.delenv("MEMFW_WRITE_TOKEN", raising=False)
    monkeypatch.delenv("MEMFW_RELATED_DB", raising=False)
    monkeypatch.delenv("MEMFW_TENANT", raising=False)
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), service.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, body = _post(base, "/search", {"query": "corpus keyword", "limit": 50})
        assert status == 200
        assert {item["id"] for item in body["results"]} == ADMITTED
        assert _leaks(body) == 0
        status, body = _post(base, "/related", {"memory_id": "m-private"})
        assert status == 404
        assert _leaks(body) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_service_refuses_to_start_with_a_malformed_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path / "vault")
    monkeypatch.setenv("MEMFW_READONLY_TOKEN", "read-token")
    monkeypatch.delenv("MEMFW_READONLY_CLEARANCE", raising=False)
    with pytest.raises(SystemExit, match="clearance"):
        service.main(["--root", str(root), "--clearance", "public,everyone"])
    monkeypatch.setenv("MEMFW_READONLY_CLEARANCE", "x")
    assert service.configured_clearance() == frozenset({"public"})


# ---------------------------------------------------------------------------
# Exit 2: OKF export
# ---------------------------------------------------------------------------


def _bundle_text(bundle: Path) -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(bundle.rglob("*.*")))


def test_okf_export_leaks_nothing_under_remote_clearance(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    result = export_okf(root, tmp_path / "bundle", clearance=REMOTE)
    assert result.valid
    assert result.concepts == len(ADMITTED)
    text = _bundle_text(tmp_path / "bundle")
    assert _leaks(text) == 0
    for withheld in WITHHELD:
        assert withheld not in text
    manifest = json.loads((tmp_path / "bundle" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["privacy"] == {"clearance": ["public", "shared"], "withheld_count": 5}
    front = yaml.safe_load(
        (tmp_path / "bundle" / "m-shared.md").read_text(encoding="utf-8").split("---\n")[1]
    )
    assert front["memfw"]["privacy"] == "Shared"


def test_okf_export_without_clearance_is_unchanged(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    result = export_okf(root, tmp_path / "bundle")
    assert result.concepts == len(CASES)
    manifest = json.loads((tmp_path / "bundle" / "manifest.json").read_text(encoding="utf-8"))
    assert "privacy" not in manifest
    front = yaml.safe_load(
        (tmp_path / "bundle" / "m-legacy.md").read_text(encoding="utf-8").split("---\n")[1]
    )
    assert "privacy" not in front["memfw"]


def test_okf_cli_clearance(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    runner = CliRunner()
    result = runner.invoke(
        app, ["okf", "export", str(tmp_path / "out"), "--root", str(root), "--clearance", REMOTE]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["concepts"] == len(ADMITTED)
    refused = runner.invoke(
        app, ["okf", "export", str(tmp_path / "o2"), "--root", str(root), "--clearance", "all"]
    )
    assert refused.exit_code != 0
    assert not (tmp_path / "o2").exists()


# ---------------------------------------------------------------------------
# Exit 3a: notes MCP
# ---------------------------------------------------------------------------


def _notes(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "notes"
    root.mkdir()
    notes = {
        "pub.md": "---\nprivacy: public\n---\n# Corpus\n\ncorpus keyword public note\n",
        "shr.md": "---\nprivacy: SHARED\n---\n# Corpus\n\ncorpus keyword shared note\n",
        "prv.md": "---\nprivacy: local-private\n---\n# Corpus\n\ncorpus keyword zebracorn\n",
        "old.md": "# Corpus\n\ncorpus keyword quokkalith\n",
        "tag.md": (
            "---\nprivacy: public\ntags: [sensitivity:private]\n---\n# Corpus\n\n"
            "corpus keyword axolotlite\n"
        ),
    }
    for name, text in notes.items():
        (root / name).write_text(text, encoding="utf-8")
    db = tmp_path / "notes.sqlite"
    NotesIndex(db).index(root)
    return root, db


def _call(gateway: NotesGateway, name: str, arguments: dict) -> dict:
    from memfw.notes.mcp import handle_request

    response = handle_request(
        gateway,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response is not None
    return response["result"]


def test_notes_mcp_leaks_nothing_under_remote_clearance(tmp_path: Path) -> None:
    root, db = _notes(tmp_path)
    related_db = tmp_path / "related.sqlite"
    RelatedIndex(related_db).rebuild_notes(db)
    feedback = FeedbackStore(tmp_path / "feedback.sqlite")
    gateway = NotesGateway(
        root, db, clearance=REMOTE, related_db=related_db, feedback_store=feedback
    )
    found = _call(
        gateway,
        "notes_search",
        {"query": "corpus keyword", "mode": "fts", "limit": 50, "task_id": "t1"},
    )
    payload = json.loads(found["content"][0]["text"])
    assert {hit["path"] for hit in payload["results"]} == {"pub.md", "shr.md"}
    assert _leaks(payload) == 0
    trace = _call(gateway, "retrieval_trace", {"trace_id": payload["trace_id"]})
    trace_payload = json.loads(trace["content"][0]["text"])
    assert {c["path"] for c in trace_payload["candidates"]} <= {"pub.md", "shr.md"}
    for path in ("prv.md", "old.md", "tag.md"):
        got = _call(gateway, "notes_get", {"path": path})
        assert got["isError"] is True
        assert _leaks(got) == 0
        related = _call(gateway, "notes_related", {"path": path})
        assert related["isError"] is True
    related = _call(gateway, "notes_related", {"path": "pub.md", "limit": 50})
    related_payload = json.loads(related["content"][0]["text"])
    assert {item["id"] for item in related_payload["related"]} <= {"shr.md"}
    assert _leaks(related_payload) == 0
    assert json.loads(_call(gateway, "notes_get", {"path": "pub.md"})["content"][0]["text"])


def test_notes_mcp_without_clearance_is_unchanged(tmp_path: Path) -> None:
    root, db = _notes(tmp_path)
    gateway = NotesGateway(root, db)
    found = _call(gateway, "notes_search", {"query": "corpus keyword", "mode": "fts", "limit": 50})
    payload = json.loads(found["content"][0]["text"])
    assert {hit["path"] for hit in payload["results"]} == {
        "pub.md",
        "shr.md",
        "prv.md",
        "old.md",
        "tag.md",
    }
    assert _call(gateway, "notes_get", {"path": "prv.md"})["isError"] is False


def test_notes_legacy_default_admits_old_notes(tmp_path: Path) -> None:
    root, db = _notes(tmp_path)
    gateway = NotesGateway(root, db, clearance=REMOTE, legacy_privacy_default="shared")
    found = _call(gateway, "notes_search", {"query": "corpus keyword", "mode": "fts", "limit": 50})
    payload = json.loads(found["content"][0]["text"])
    assert {hit["path"] for hit in payload["results"]} == {"pub.md", "shr.md", "old.md"}


# ---------------------------------------------------------------------------
# Exit 3b: memfw MCP
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["fts", "hybrid", "multihop", "two_stage"])
def test_memfw_mcp_search_leaks_nothing_under_remote_clearance(tmp_path: Path, mode: str) -> None:
    root = _vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance=REMOTE)
    found = gateway.search("corpus keyword", limit=50, mode=mode)
    assert found["results"]
    assert {row["id"] for row in found["results"]} <= ADMITTED
    assert _leaks(found) == 0


@pytest.mark.parametrize("mode", ["fts", "hybrid", "multihop", "two_stage"])
def test_memfw_mcp_search_without_clearance_is_unchanged(tmp_path: Path, mode: str) -> None:
    root = _vault(tmp_path / "vault")
    found = Gateway(root, entity_enabled=False).search("corpus keyword", limit=50, mode=mode)
    assert {row["id"] for row in found["results"]} & WITHHELD


def test_memfw_mcp_get_related_context_status_leak_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _vault(tmp_path / "vault")
    RelatedIndex(root / ".memfw-related.sqlite").rebuild_memory(Repository(root))
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    gateway = Gateway(root, entity_enabled=False)
    for withheld in WITHHELD:
        # The same error as a missing memory: existence is not revealed.
        with pytest.raises(NotFoundError) as caught:
            gateway.get(withheld)
        missing = pytest.raises(NotFoundError)
        with missing as absent:
            gateway.get("no-such-memory")
        assert str(caught.value).replace(withheld, "X") == str(absent.value).replace(
            "no-such-memory", "X"
        )
        with pytest.raises(NotFoundError):
            gateway.related(withheld)
    assert gateway.get("m-public")["id"] == "m-public"
    related = gateway.related("m-public", limit=50)
    assert not {row["id"] for row in related["related"]} & WITHHELD
    assert _leaks(related) == 0
    for v, policy in ((1, None), (2, "compat_fts"), (2, "strict")):
        context = gateway.context(4000, v=v, policy=policy)
        assert _leaks(context) == 0
    status = gateway.status()
    assert sum(status["layers"].values()) == len(ADMITTED)


def test_memfw_mcp_without_clearance_serves_private_memories(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False)
    assert gateway.get("m-private")["id"] == "m-private"
    assert sum(gateway.status()["layers"].values()) == len(CASES)


# ---------------------------------------------------------------------------
# Review fixes (PR #62 round 2)
# ---------------------------------------------------------------------------


def _private_vault(tmp_path: Path, *, legacy: str = "shared") -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    config = repository.read_config()
    config[privacy.LEGACY_PRIVACY_KEY] = legacy
    repository.configure(config)
    return repository


def test_supersede_keeps_privacy(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("secret", "zebracorn plan", memory_id="old", privacy="local-private")
    new = repository.supersede("old", "secret v2", "zebracorn plan v2", memory_id_new="new")
    assert new.privacy == "local-private"
    MemoryIndex(repository.index_path).rebuild(repository)
    found = search_vault(repository.root, "zebracorn", limit=50, clearance=REMOTE)
    assert _leaks(found) == 0
    # An unset predecessor stays unset, never stamped with a looser new default.
    repository.add("legacy", "plain", memory_id="legacy")
    config = repository.read_config()
    config[privacy.NEW_PRIVACY_KEY] = "public"
    repository.configure(config)
    successor = repository.supersede("legacy", "legacy v2", "plain v2", memory_id_new="legacy2")
    assert successor.privacy is None
    # A human may override it explicitly.
    override = repository.supersede(
        "new", "v3", "zebracorn v3", memory_id_new="v3", overrides={"privacy": "shared"}
    )
    assert override.privacy == "shared"


@pytest.mark.parametrize(
    ("start", "change"),
    [
        ({"privacy": "local-private"}, {"privacy": "public"}),
        ({"tags": ["sensitivity:private"], "privacy": "public"}, {"tags": []}),
        ({"tags": ["privacy:local-private"]}, {"tags": ["other"]}),
        ({"privacy": "local-private"}, {"privacy": None}),  # legacy is shared here
        ({"privacy": "public", "tags": ["sensitivity:secret"]}, {"tags": []}),
    ],
)
def test_non_human_writes_cannot_loosen_field_or_tags(
    tmp_path: Path, start: dict, change: dict
) -> None:
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x", **start)
    with pytest.raises(IntegrityError, match="loosen|clear"):
        repository.update("x", actor="mechanism", **change)
    repository.update("x", actor="human", **change)


def test_non_human_writes_may_tighten(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x", privacy="public")
    repository.update("x", actor="mechanism", tags=["sensitivity:private"])
    repository.update("x", actor="mechanism", privacy="local-private", tags=[])
    assert repository.get("x").privacy == "local-private"


def test_rollback_restores_unset_privacy(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x")
    repository.update("x", privacy="local-private")
    update = next(event for event in repository.events() if event.kind == EventKind.UPDATE)
    repository.rollback(update.event_id)
    assert repository.get("x").privacy is None
    assert "privacy" not in (repository.memories_dir / "x.md").read_text(encoding="utf-8")


def test_recall_strict_reads_the_privacy_field(tmp_path: Path) -> None:
    from memfw.recall import FilterPolicy, evaluate
    from memfw.recall.builtin import meta_from_document

    rules = FilterPolicy()
    for document, _admitted in CASES:
        verdict = evaluate(meta_from_document(document), rules, now=BASE)
        expected = privacy.effective_level(document.privacy, document.tags, legacy="public")
        assert verdict.kept == (expected in {"public", "shared"}), document.id
    root = _vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False)
    found = gateway.search("corpus keyword", limit=50, mode="two_stage", policy="strict")
    assert "m-private" not in {row["id"] for row in found["results"]}
    assert "m-unknown" not in {row["id"] for row in found["results"]}
    assert _leaks(gateway.context(4000, v=2, policy="strict")) == 0


def test_recall_parity_with_ports_for_the_strict_table() -> None:
    """The third classification table (recall) agrees with ports (legacy = public)."""

    from memfw.recall.builtin import meta_from_document

    to_recall = {"public": "none", "shared": "none", "local-private": "local-private"}
    for value, tags in itertools.product(FIELD_VALUES, TAG_SETS):
        if value == "":
            continue  # blank field: recall's "no restriction", ports' unknown
        document = _doc("p", "b", privacy_value=value, tags=tags)
        recall_class, _mismatch = meta_from_document(document).privacy_class()
        level = privacy.effective_level(value, tags, legacy="public")
        assert recall_class == to_recall.get(level, "unknown"), (value, tags)


def test_open_question_labels_respect_the_field(tmp_path: Path) -> None:
    root = _vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False)
    repository = Repository(root)
    ids = [document.id for document, _ in CASES]
    labels = gateway.runtime.open_question_labels(
        repository,
        ids,
        policy_name="strict",
        source="",
        include_history=False,
        as_of=None,
        scope="",
    )
    # Strict drops what the field (or a tag) makes local-private or unknown.
    assert not set(labels) & {"m-private", "m-unknown", "m-tagged", "m-ptag"}


@pytest.mark.parametrize(
    "text",
    [
        "---\r\nprivacy: public\r\nid: bad\r\n---\r\n\r\ncorpus keyword zebracorn\r\n",
        "---\n- not\n- a mapping\n---\n\ncorpus keyword zebracorn\n",
        "---\nprivacy: [unclosed\n---\n\ncorpus keyword zebracorn\n",
        "corpus keyword zebracorn without frontmatter\n",
    ],
)
def test_unreadable_headers_are_unknown(tmp_path: Path, text: str) -> None:
    from memfw.index.readonly import document_payload

    root = _vault(tmp_path / "vault", legacy="shared")
    (root / "memories" / "bad.md").write_text(text, encoding="utf-8", newline="")
    payload = document_payload(root, "bad")
    assert payload is not None and payload["privacy"] == "unknown"
    with pytest.raises(ServiceError) as caught:
        related_vault(root, "bad", clearance=REMOTE)
    assert caught.value.status == 404


def test_http_related_ids_in_search_results_are_filtered(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    (root / "memories").mkdir(exist_ok=True)
    linked = MemoryDocument(
        id="m-link",
        title="corpus link",
        body="corpus keyword linked",
        privacy="public",
        related=["m-public", "m-private", "m-missing"],
        created_at=BASE,
        updated_at=BASE,
    )
    for document in (linked, *(case for case, _ in CASES)):
        (root / "memories" / f"{document.id}.md").write_bytes(
            MarkdownStorageMixin.render(document).encode("utf-8")
        )
    MemoryIndex(repository.index_path).rebuild(repository)
    found = search_vault(root, "corpus link", limit=50, clearance=REMOTE)
    row = next(item for item in found["results"] if item["id"] == "m-link")
    assert row["related"] == ["m-public"]
    plain = search_vault(root, "corpus link", limit=50)
    row = next(item for item in plain["results"] if item["id"] == "m-link")
    assert row["related"] == ["m-public", "m-private", "m-missing"]


def test_new_privacy_default_is_stamped_only_when_set(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    assert repository.add("a", "b", memory_id="a").privacy is None
    with pytest.raises(IntegrityError):
        repository.configure({**repository.read_config(), "new_privacy_default": "open"})
    runner = CliRunner()
    changed = runner.invoke(app, ["privacy", "new-default", "local-private", "--root", str(root)])
    assert changed.exit_code == 0, changed.output
    assert Repository(root).new_privacy_default() == "local-private"
    assert Repository(root).add("c", "d", memory_id="c").privacy == "local-private"
    assert Repository(root).add("e", "f", memory_id="e", privacy="public").privacy == "public"
    shown = runner.invoke(app, ["privacy", "new-default", "--root", str(root)])
    assert json.loads(shown.output) == {"new_privacy_default": "local-private", "configured": True}


def _apply(root: Path, candidate: Path) -> str:
    runner = CliRunner()
    result = runner.invoke(app, ["candidate-apply", str(candidate), "--root", str(root), "--apply"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["memory_id"]


def test_memory_remember_carries_privacy_to_the_memory(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    gateway = Gateway(root, entity_enabled=False)
    staged = gateway.remember("zebracorn note", "secret", privacy="Local-Private")
    candidate = root / staged["staged_candidate"]
    assert 'privacy: "local-private"' in candidate.read_text(encoding="utf-8")
    memory_id = _apply(root, candidate)
    assert Repository(root).get(memory_id).privacy == "local-private"
    with pytest.raises(ValueError):
        gateway.remember("x", "y", privacy="open")
    plain = gateway.remember("plain note", "plain")
    assert "privacy" not in (root / plain["staged_candidate"]).read_text(encoding="utf-8")


def test_http_stage_carries_privacy(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    result = service.stage_candidate(
        root,
        {"proposal_id": "p1", "title": "t", "content": "zebracorn", "privacy": "local-private"},
    )
    memory_id = _apply(root, root / result["path"])
    assert Repository(root).get(memory_id).privacy == "local-private"
    with pytest.raises(ServiceError) as caught:
        service.stage_candidate(
            root, {"proposal_id": "p2", "title": "t", "content": "x", "privacy": "open"}
        )
    assert caught.value.status == 400


def test_unknown_candidate_privacy_fails_closed(tmp_path: Path) -> None:
    from memfw.storage.candidate_files import read_candidate
    from memfw.storage.candidate_staging import candidate_document

    path = tmp_path / "c.md"
    path.write_text(
        candidate_document(
            title="t",
            text="b",
            proposal_id="p",
            tenant="",
            tags=[],
            related=[],
            suggestions=[],
            privacy="secret",
        ),
        encoding="utf-8",
    )
    assert read_candidate(path).privacy == "local-private"


def test_okf_round_trip_keeps_local_private(tmp_path: Path) -> None:
    from memfw.okf.importer import import_okf

    source = tmp_path / "source"
    repository = Repository(source)
    repository.init()
    repository.add("secret", "zebracorn round trip", memory_id="s", privacy="local-private")
    repository.add("open", "public round trip", memory_id="p", privacy="public")
    export_okf(source, tmp_path / "bundle")
    target = tmp_path / "target"
    Repository(target).init()
    import_okf(tmp_path / "bundle", target, dry_run=False)
    applied = {}
    for candidate in sorted((target / "_candidates" / "remember").glob("*.md")):
        memory_id = _apply(target, candidate)
        document = Repository(target).get(memory_id)
        applied[document.body.strip()] = document.privacy
    assert applied["zebracorn round trip"] == "local-private"
    assert applied["public round trip"] == "public"


def test_okf_import_unknown_privacy_becomes_local_private(tmp_path: Path) -> None:
    from memfw.okf.importer import _imported_privacy

    assert _imported_privacy({"privacy": "Everyone"}) == "local-private"
    assert _imported_privacy({"privacy": None}) == "local-private"
    assert _imported_privacy({"privacy": "SHARED"}) == "shared"
    assert _imported_privacy({}) is None


def test_notes_status_and_abstention_follow_the_clearance(tmp_path: Path) -> None:
    root, db = _notes(tmp_path)
    gateway = NotesGateway(root, db, clearance=REMOTE)
    status = json.loads(_call(gateway, "notes_status", {})["content"][0]["text"])
    assert status["notes"] == 2
    assert NotesGateway(root, db).call("notes_status", {})["notes"] == 5

    class _Result:
        def __init__(self, hits: list) -> None:
            self.hits = hits
            self.candidate_hits = hits

    from memfw.notes.index import NoteHit

    private_hit = NoteHit("prv.md", "Corpus", "Corpus", "corpus keyword zebracorn", 1.0, 1, "fts")
    public_hit = NoteHit("pub.md", "Other", "Other", "unrelated words", 0.5, 2, "fts")
    hits, count, abstained, reason = gateway._cleared_hits(
        "corpus keyword", _Result([private_hit, public_hit]), 10, 0.5
    )
    # Coverage is judged on the top *visible* hit, not the withheld one.
    assert abstained and hits == [] and count == 1
    assert "zebracorn" not in reason
    none_left = gateway._cleared_hits("corpus keyword", _Result([private_hit]), 10, 0.5)
    assert none_left == ([], 0, True, "no candidates")
    assert gateway._cleared_hits("q", _Result([private_hit]), 10, None) == ([], 0, False, "")


# ---------------------------------------------------------------------------
# Review fixes (PR #62 round 3)
# ---------------------------------------------------------------------------


def test_explicit_privacy_is_never_cleared_without_a_human(tmp_path: Path) -> None:
    # legacy_privacy_default local-private: clearing looks unchanged today,
    # but a later legacy change would loosen it, so it is refused anyway.
    repository = _private_vault(tmp_path, legacy="local-private")
    repository.add("x", "body", memory_id="x", privacy="local-private")
    with pytest.raises(IntegrityError, match="clear privacy"):
        repository.update("x", actor="mechanism", privacy=None)
    repository.update("x", actor="human", privacy=None)
    assert repository.get("x").privacy is None


def _conflict_vault(tmp_path: Path, old_privacy: str | None, new_privacy: str | None) -> Repository:
    repository = _private_vault(tmp_path)
    concept = "concept:svc:retry"
    repository.add(
        "Retry policy",
        "Retry Count: 3\nowner = team red",
        memory_id="m-old",
        about=[concept],
        epistemic="fact",
        privacy=old_privacy,
    )
    repository.add(
        "Retry policy",
        "retry-count: 5\nOwner = team red",
        memory_id="m-new",
        about=[concept],
        epistemic="inference",
        privacy=new_privacy,
    )
    return repository


def _open_questions(repository: Repository, dream_id: str | None = None) -> list:
    from memfw.dream import DreamOptions, run_dream
    from memfw.dream.questions import ACTION

    result = run_dream(
        repository.root,
        now=datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
        dry_run=dream_id is None,
        options=DreamOptions(dream_id=dream_id),
    )
    return [item for item in result.candidates if item.action == ACTION]


@pytest.mark.parametrize("private", ["local-private", "LOCAL-PRIVATE", "secret"])
def test_open_question_never_names_a_private_field_memory(tmp_path: Path, private: str) -> None:
    from memfw.dream.questions import is_private

    repository = _conflict_vault(tmp_path, "public", None)
    path = repository.memories_dir / "m-new.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("\n---\n", f"\nprivacy: {private}\n---\n", 1),
        encoding="utf-8",
    )
    assert is_private(repository.get("m-new"))
    assert _open_questions(repository) == []


def test_open_question_carries_the_stricter_level(tmp_path: Path) -> None:
    from memfw.dream.questions import accept_question

    repository = _conflict_vault(tmp_path, "public", "shared")
    (question,) = _open_questions(repository, "dream-a")
    assert question.changes["new_memory"]["privacy"] == "shared"
    accepted = accept_question(repository, "dream-a", ["m-old", "m-new"], dry_run=False)
    assert repository.get(accepted["memory_id"]).privacy == "shared"


def test_open_question_without_fields_stamps_nothing(tmp_path: Path) -> None:
    from memfw.dream.questions import accept_question

    repository = _conflict_vault(tmp_path, None, None)
    (question,) = _open_questions(repository, "dream-a")
    assert "privacy" not in question.changes["new_memory"]
    accepted = accept_question(repository, "dream-a", ["m-old", "m-new"], dry_run=False)
    assert repository.get(accepted["memory_id"]).privacy is None


def test_open_question_mixed_field_uses_the_legacy_level(tmp_path: Path) -> None:
    repository = _conflict_vault(tmp_path, "public", None)  # legacy is shared
    (question,) = _open_questions(repository)
    assert question.changes["new_memory"]["privacy"] == "shared"


def test_conversation_claims_propose_local_private(tmp_path: Path) -> None:
    from memfw.dream.claims import DreamClaimStager
    from memfw.ports.claims import ClaimEvidence, StagedClaim

    repository = Repository(tmp_path / "vault")
    repository.init()
    claim = StagedClaim(
        claim="the retry count is five",
        oid="concept:svc:retry",
        evidence=(ClaimEvidence(ref="h:1", session_id="s1", timestamp=None),),
    )
    assert DreamClaimStager().stage_claims(
        repository.root, "batch-1", [claim], {}, created_at="2026-11-16T00:00:00+00:00"
    )
    staged = list((repository.root / "_candidates" / "dream" / "batch-1").rglob("*"))
    texts = [path.read_text(encoding="utf-8") for path in staged if path.is_file()]
    with_claim = [text for text in texts if "the retry count is five" in text]
    assert with_claim
    assert all("local-private" in text for text in with_claim)


def test_session_capture_is_local_private(tmp_path: Path) -> None:
    from memfw.capture import CaptureSession, TimedSignal
    from memfw.capture.confirm import confirm_candidates
    from memfw.core.models import CaptureState

    repository = _private_vault(tmp_path)
    session = CaptureSession(
        repository=repository, session_id="s", initial_state=CaptureState.DORMANT
    )
    session.feed(
        TimedSignal(
            timestamp=repository._now(),
            source="human",
            action="remember",
            text="[research] zebracorn capture.",
            source_id="captured",
        )
    )
    candidate_id = session.items()[0].candidate_id
    confirm_candidates(repository, [f"{candidate_id}=keep"])
    assert repository.get("captured").privacy == "local-private"


# ---------------------------------------------------------------------------
# Review fixes (PR #62 round 4): recall labels and the review queue
# ---------------------------------------------------------------------------

LABEL_CONCEPT = "concept:svc:retry"


def _question_vault(tmp_path: Path) -> Repository:
    repository = _private_vault(tmp_path)
    for memory_id, level in (("hit", "public"), ("peer", "public"), ("other", "public")):
        repository.add(
            "Retry policy",
            f"corpus keyword retry {memory_id}",
            memory_id=memory_id,
            about=[LABEL_CONCEPT],
            privacy=level,
        )
    for question_id, level, conflicts in (
        ("q-private", "local-private", ["hit", "peer"]),
        ("q-shared", "shared", ["peer", "other"]),
    ):
        repository.add(
            f"Open question {question_id}",
            "which retry count holds",
            memory_id=question_id,
            memory_type="open-question",
            about=[LABEL_CONCEPT],
            open_question={
                "question": "Which retry count holds?",
                "conflicts": conflicts,
                "missing": "a measurement",
                "resolved_by": None,
            },
            privacy=level,
        )
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository


def _labels(found: dict) -> dict[str, list[str]]:
    return {row["id"]: list(row.get("recall_labels") or []) for row in found["results"]}


@pytest.mark.parametrize(
    ("clearance", "visible_questions"),
    [(None, {"q-private", "q-shared"}), (REMOTE, {"q-shared"}), ("public", set())],
)
@pytest.mark.parametrize("mode", ["fts", "two_stage"])
def test_open_question_labels_follow_the_clearance(
    tmp_path: Path, clearance: str | None, visible_questions: set[str], mode: str
) -> None:
    repository = _question_vault(tmp_path)
    gateway = Gateway(repository.root, entity_enabled=False, clearance=clearance)
    found = gateway.search("corpus keyword retry", limit=50, mode=mode, labels=True)
    labels = _labels(found)
    assert {"hit", "peer", "other"} <= set(labels)
    named = {
        label.split(":", 1)[1]
        for row_labels in labels.values()
        for label in row_labels
        if label.startswith("open_question:")
    }
    assert named == visible_questions
    # ``conflicted`` only from a question the caller may see.
    assert ("conflicted" in labels["hit"]) == ("q-private" in visible_questions)
    assert ("conflicted" in labels["other"]) == ("q-shared" in visible_questions)
    if clearance is not None:
        assert not set(labels) & {"q-private"}


def test_review_queue_honours_field_and_clearance(tmp_path: Path) -> None:
    repository = _question_vault(tmp_path)
    repository.update("peer", privacy="local-private")
    plain = Gateway(repository.root, entity_enabled=False).runtime.open_question_queue(
        repository, app=None, allow_operator=True
    )
    # Strict reads the field: the local-private question is never queued.
    assert [row["id"] for row in plain["questions"]] == ["q-shared"]
    cleared = Gateway(repository.root, entity_enabled=False, clearance=REMOTE)
    queue = cleared.runtime.open_question_queue(repository, app=None, allow_operator=True)
    assert [row["id"] for row in queue["questions"]] == ["q-shared"]
    assert queue["questions"][0]["conflicts"] == ["other"]
    public = Gateway(repository.root, entity_enabled=False, clearance="public")
    assert (
        public.runtime.open_question_queue(repository, app=None, allow_operator=True)["questions"]
        == []
    )


# ---------------------------------------------------------------------------
# Top-level ``sensitivity`` key: one rule for every exit (v0.3.0 §11 item 1)
# ---------------------------------------------------------------------------

_REF_RANK = {"none": 0, "local-private": 1, "unknown": 2}
#: ``privacy`` lines as a hand edit writes them (absent first).
KEY_FIELDS = [
    "",
    "privacy: public\n",
    "privacy: PUBLIC\n",
    'privacy: " shared "\n',
    "privacy: local-private\n",
    "privacy: Local-Private\n",
    "privacy: x\n",
]
KEY_PRIVACY_TAGS = [
    None,
    "privacy:public",
    "privacy:fleet",
    "privacy:none",
    "privacy:local-private",
    "privacy:weird",
]
KEY_SENSITIVITY_TAGS = [None, "sensitivity:private", "SENSITIVITY:Private", "sensitivity:secret"]
#: Top-level ``sensitivity`` forms -> the level the key alone imposes
#: (``None``: nothing). Case, quoting, null spellings, lists and non-strings.
KEY_FORMS: list[tuple[str, str | None]] = [
    ("", None),
    ("sensitivity:\n", None),
    ("sensitivity: null\n", None),
    ("sensitivity: ~\n", None),
    ('sensitivity: ""\n', None),
    ("sensitivity: []\n", None),
    ("sensitivity: {}\n", None),
    ("Sensitivity: private\n", None),  # another key: neither reader acts on it
    ("sensitivity: private\n", "local-private"),
    ("sensitivity: Private\n", "local-private"),
    ("sensitivity: PRIVATE\n", "local-private"),
    ('sensitivity: " private "\n', "local-private"),
    ("sensitivity: 'private'\n", "local-private"),
    ("sensitivity: private # hand edit\n", "local-private"),
    ('sensitivity: "  "\n', "unknown"),
    ("sensitivity: secret\n", "unknown"),
    ("sensitivity: local-private\n", "local-private"),
    ("sensitivity: public\n", "public"),
    ("sensitivity: none\n", "unknown"),
    ("sensitivity: true\n", "unknown"),
    ("sensitivity: 1\n", "unknown"),
    ("sensitivity: 0.5\n", "unknown"),
    ("sensitivity: 2026-01-01\n", "unknown"),
    ("sensitivity:\n- private\n", "local-private"),
    ("sensitivity:\n- Private\n- PRIVATE\n", "local-private"),
    ("sensitivity:\n- private\n- secret\n", "unknown"),
    ("sensitivity:\n- null\n", "unknown"),
    ("sensitivity:\n- 1\n", "unknown"),
    # YAML's other null spellings (the reference reader follows SafeLoader).
    ("sensitivity: Null\n", None),
    ("sensitivity: NULL\n", None),
    ("sensitivity:\n- Null\n", "unknown"),
    ("sensitivity:\n- NULL\n- private\n", "unknown"),
]


def _key_file(field: str, ptag: str | None, stag: str | None, form: str) -> str:
    tags = [tag for tag in (ptag, stag) if tag]
    block = "tags:\n" + "".join(f"- {tag}\n" for tag in tags) if tags else ""
    return (
        "---\nid: m-key\ntitle: key\n"
        "created_at: 2026-11-06T00:00:00Z\nupdated_at: 2026-11-06T00:00:00Z\n"
        f"{field}{block}{form}---\nbody\n"
    )


def _as_reference_class(level: str) -> str:
    return {"public": "none", "shared": "none"}.get(level, level)


def test_sensitivity_key_alone_reads_the_same_in_all_three_readers() -> None:
    for form, expected in KEY_FORMS:
        text = _key_file("privacy: public\n", None, None, form)
        metadata = yaml.safe_load(text.split("---\n")[1])
        key_value = metadata.get(privacy.SENSITIVITY_KEY)
        assert privacy.sensitivity_key_levels(key_value) == read_path.sensitivity_key_levels(
            key_value
        )
        level = privacy.metadata_level(metadata)
        assert level == (expected or "public"), form
        memory = reference.parse_memory("m-key", text.encode("utf-8"))
        assert memory is not None, form
        assert memory.privacy_class() == _as_reference_class(level), form


def test_sensitivity_key_parity_on_the_exhaustive_matrix() -> None:
    """ports, its stdlib copy, the parsed-document path and the reference reader agree."""

    checked = 0
    for field, ptag, stag, (form, _key) in itertools.product(
        KEY_FIELDS, KEY_PRIVACY_TAGS, KEY_SENSITIVITY_TAGS, KEY_FORMS
    ):
        text = _key_file(field, ptag, stag, form)
        metadata = yaml.safe_load(text.split("---\n")[1])
        document = parse_memory_markdown(text, expected_id="m-key")
        memory = reference.parse_memory("m-key", text.encode("utf-8"))
        assert memory is not None, text
        file_class = memory.privacy_class()
        for legacy in LEGACIES:
            level = privacy.metadata_level(metadata, legacy)  # type: ignore[arg-type]
            assert read_path.metadata_level(metadata, legacy) == level, (text, legacy)
            assert (
                privacy.effective_level(
                    document.privacy,
                    document.tags,
                    legacy=legacy,  # type: ignore[arg-type]
                    sensitivity=document.top_level_sensitivity,
                )
                == level
            ), (text, legacy)
            # The reference reader has no legacy default: a missing field adds
            # the vault's level on top of what the file itself says.
            legacy_class = (
                _as_reference_class(privacy.legacy_default(legacy)) if not field else "none"
            )
            expected = max(file_class, legacy_class, key=_REF_RANK.__getitem__)
            assert _as_reference_class(level) == expected, (text, legacy)
            for clearance in (REMOTE, "public", None):
                parsed = privacy.parse_clearance(clearance)
                assert read_path.admits(parsed, level) == privacy.admits(parsed, level)
            checked += 1
    assert checked == len(KEY_FIELDS) * 6 * 4 * len(KEY_FORMS) * len(LEGACIES)


SENSITIVE_MARKER = "okapinox"
SENSITIVE_ID = "m-sens-key"


def _sensitive_vault(root: Path) -> Path:
    """The MM0 corpus plus one ``privacy: public`` memory with ``sensitivity: private``."""

    _vault(root)
    text = (
        f"---\nid: {SENSITIVE_ID}\ntitle: corpus {SENSITIVE_ID}\nprivacy: public\n"
        "sensitivity: private\n"
        "created_at: 2026-11-06T00:00:00Z\nupdated_at: 2026-11-06T00:00:00Z\n"
        f"---\ncorpus keyword {SENSITIVE_MARKER}\n"
    )
    (root / "memories" / f"{SENSITIVE_ID}.md").write_text(text, encoding="utf-8")
    repository = Repository(root)
    MemoryIndex(repository.index_path).rebuild(repository)
    assert repository.get(SENSITIVE_ID).top_level_sensitivity == "private"
    return root


def test_http_search_withholds_a_sensitivity_key_memory(tmp_path: Path) -> None:
    root = _sensitive_vault(tmp_path / "vault")
    for search in (search_vault, service.search_vault):
        result = search(root, "corpus keyword", limit=50, clearance=REMOTE)
        assert {item["id"] for item in result["results"]} == ADMITTED
        assert SENSITIVE_MARKER not in json.dumps(result)
        # Default (no clearance): served as before.
        open_result = search(root, "corpus keyword", limit=50)
        assert SENSITIVE_ID in {item["id"] for item in open_result["results"]}


def test_okf_export_withholds_a_sensitivity_key_memory(tmp_path: Path) -> None:
    root = _sensitive_vault(tmp_path / "vault")
    result = export_okf(root, tmp_path / "bundle", clearance=REMOTE)
    assert result.concepts == len(ADMITTED)
    text = _bundle_text(tmp_path / "bundle")
    assert SENSITIVE_MARKER not in text and SENSITIVE_ID not in text
    open_result = export_okf(root, tmp_path / "open")
    assert open_result.concepts == len(CASES) + 1
    assert SENSITIVE_MARKER in _bundle_text(tmp_path / "open")


@pytest.mark.parametrize("mode", ["fts", "hybrid", "multihop", "two_stage"])
def test_memfw_mcp_withholds_a_sensitivity_key_memory(tmp_path: Path, mode: str) -> None:
    root = _sensitive_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False, clearance=REMOTE)
    found = gateway.search("corpus keyword", limit=50, mode=mode)
    assert found["results"]
    assert SENSITIVE_ID not in {row["id"] for row in found["results"]}
    assert SENSITIVE_MARKER not in json.dumps(found)
    with pytest.raises(NotFoundError):
        gateway.get(SENSITIVE_ID)
    assert SENSITIVE_MARKER not in json.dumps(gateway.context(4000))
    open_gateway = Gateway(root, entity_enabled=False)
    assert open_gateway.get(SENSITIVE_ID)["id"] == SENSITIVE_ID


def test_dream_reads_the_sensitivity_key_as_private() -> None:
    from memfw.dream.questions import is_private, pair_privacy

    text = _key_file("privacy: public\n", None, None, "sensitivity: private\n")
    keyed = parse_memory_markdown(text, expected_id="m-key")
    plain = parse_memory_markdown(
        _key_file("privacy: public\n", None, None, ""), expected_id="m-key"
    )
    assert is_private(keyed) and not is_private(plain)
    assert pair_privacy(keyed, plain) == "local-private"
    assert pair_privacy(plain, plain) == "public"


# ---------------------------------------------------------------------------
# Write side: a rewrite keeps a hand-added ``sensitivity`` key (tighten-only)
# ---------------------------------------------------------------------------


def _hand_add_key(
    repository: Repository, memory_id: str, line: str = "sensitivity: Private"
) -> None:
    path = repository.memories_dir / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("\n---\n", f"\n{line}\n---\n", 1), encoding="utf-8")


def _file(repository: Repository, memory_id: str) -> str:
    return (repository.memories_dir / f"{memory_id}.md").read_text(encoding="utf-8")


def test_rewrite_without_the_key_keeps_its_bytes(tmp_path: Path) -> None:
    for document, _admitted in CASES:
        rendered = MarkdownStorageMixin.render(document)
        reparsed = parse_memory_markdown(rendered, expected_id=document.id)
        assert not reparsed.has_top_level_sensitivity
        assert MarkdownStorageMixin.render(reparsed) == rendered
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x", privacy="public")
    repository.update("x", body="new body")
    assert "sensitivity" not in _file(repository, "x")


def test_update_keeps_the_key_and_it_is_not_reported_as_ignored(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x", privacy="public")
    _hand_add_key(repository, "x")
    assert repository.get("x").ignored_keys == ()
    repository.update("x", actor="mechanism", body="agent edit")
    repository.update("x", actor="human", tags=["other"])
    document = repository.get("x")
    assert document.top_level_sensitivity == "Private"
    assert "sensitivity: Private" in _file(repository, "x")
    assert (
        privacy.effective_level(
            document.privacy, document.tags, sensitivity=document.top_level_sensitivity
        )
        == "local-private"
    )


@pytest.mark.parametrize("change", [None, ""])
def test_non_human_writes_cannot_remove_or_loosen_the_key(tmp_path: Path, change) -> None:
    repository = _private_vault(tmp_path)
    # The field already says local-private: the key itself is still protected.
    repository.add("x", "body", memory_id="x", privacy="local-private")
    _hand_add_key(repository, "x")
    with pytest.raises(IntegrityError, match="loosen"):
        repository.update("x", actor="mechanism", sensitivity=change)
    assert repository.get("x").top_level_sensitivity == "Private"
    repository.update("x", actor="human", sensitivity=change)
    assert repository.get("x").has_top_level_sensitivity == (change is not None)


def test_non_human_writes_may_add_or_tighten_the_key(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x", privacy="public")
    repository.update("x", actor="mechanism", sensitivity="private")
    assert "sensitivity: private" in _file(repository, "x")
    repository.update("x", actor="mechanism", sensitivity="secret")
    assert repository.get("x").top_level_sensitivity == "secret"
    with pytest.raises(IntegrityError, match="loosen"):
        repository.update("x", actor="mechanism", sensitivity="private")


def test_supersede_keeps_the_key(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("old", "body", memory_id="old", privacy="public")
    _hand_add_key(repository, "old")
    new = repository.supersede("old", "new", "new body", memory_id_new="new")
    assert new.top_level_sensitivity == "Private"
    assert "sensitivity: Private" in _file(repository, "new")
    assert repository.get("old").top_level_sensitivity == "Private"
    assert repository.get("old").superseded_by == "new"


def test_rollback_restores_the_key_and_only_a_human_may_drop_it(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    config = repository.read_config()
    config["history_keep"] = 10
    repository.configure(config)
    repository.add("x", "body", memory_id="x", privacy="public")
    repository.update("x", body="second")
    first = [event for event in repository.events() if event.kind == EventKind.UPDATE][-1]
    _hand_add_key(repository, "x")
    repository.update("x", body="third")  # a recorded version with the key
    # Restoring the version without the key would loosen it.
    with pytest.raises(IntegrityError, match="loosen"):
        repository.rollback(first.event_id, actor="mechanism")
    assert repository.get("x").top_level_sensitivity == "Private"
    repository.update("x", actor="human", sensitivity=None)
    removal = [event for event in repository.events() if event.kind == EventKind.UPDATE][-1]
    # Rolling the removal back restores the key, by any actor (it tightens).
    repository.rollback(removal.event_id, actor="mechanism")
    assert repository.get("x").top_level_sensitivity == "Private"
    assert "sensitivity: Private" in _file(repository, "x")
    repository.rollback(first.event_id, actor="human")
    assert not repository.get("x").has_top_level_sensitivity


def _merge_proposal(output: dict) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        proposal_id="p-merge",
        output=output,
        target_ids=(output["representative_id"], *output["duplicate_ids"]),
    )


def test_merge_keeps_the_key_and_refuses_a_stricter_duplicate(tmp_path: Path) -> None:
    from memfw.curation.review import _apply_merge, _validate_merge

    repository = _private_vault(tmp_path)
    repository.add("rep", "rep body", memory_id="rep", privacy="public")
    repository.add("dup", "dup body", memory_id="dup", privacy="public")
    retain = {"representative_id": "rep", "duplicate_ids": ["dup"], "disposition": "retain"}
    _hand_add_key(repository, "dup")
    with pytest.raises(IntegrityError, match="more private"):
        _validate_merge(repository, _merge_proposal(retain))  # type: ignore[arg-type]
    _hand_add_key(repository, "rep")
    merged = _apply_merge(repository, _merge_proposal(retain))  # type: ignore[arg-type]
    assert merged.top_level_sensitivity == "Private"
    assert "dup body" in merged.body
    assert "sensitivity: Private" in _file(repository, "rep")


# ---------------------------------------------------------------------------
# Review fixes (PR #69): recall, OKF round trip, duplicate keys, merges, proposals
# ---------------------------------------------------------------------------

_TO_RECALL = {"public": "none", "shared": "none", "local-private": "local-private"}


def _levels_seen(text: str) -> tuple[str, str, str]:
    """(ports, read_path, reference) for one file, with legacy ``public``."""

    metadata = yaml.safe_load(text.split("---\n")[1])
    memory = reference.parse_memory("m-key", text.encode("utf-8"))
    assert memory is not None, text
    return (
        _as_reference_class(privacy.metadata_level(metadata, "public")),
        _as_reference_class(read_path.metadata_level(metadata, "public")),
        memory.privacy_class(),
    )


def test_a_rewrite_never_loosens_what_any_reader_sees() -> None:
    for form, _expected in KEY_FORMS:
        text = _key_file("privacy: public\n", None, None, form)
        document = parse_memory_markdown(text, expected_id="m-key")
        rewritten = MarkdownStorageMixin.render(document)
        before, after = _levels_seen(text), _levels_seen(rewritten)
        assert before == after, (form, rewritten)
        again = parse_memory_markdown(rewritten, expected_id="m-key")
        assert MarkdownStorageMixin.render(again) == rewritten


def test_recall_strict_reads_the_sensitivity_key(tmp_path: Path) -> None:
    from memfw.recall.builtin import meta_from_document

    for form, _expected in KEY_FORMS:
        text = _key_file("privacy: public\n", None, None, form)
        document = parse_memory_markdown(text, expected_id="m-key")
        recall_class, _mismatch = meta_from_document(document).privacy_class()
        level = privacy.effective_level(
            document.privacy,
            document.tags,
            legacy="public",
            sensitivity=document.top_level_sensitivity,
        )
        assert recall_class == _TO_RECALL.get(level, "unknown"), form
    root = _sensitive_vault(tmp_path / "vault")
    gateway = Gateway(root, entity_enabled=False)
    found = gateway.search("corpus keyword", limit=50, mode="two_stage", policy="strict")
    assert found["results"]
    assert SENSITIVE_ID not in {row["id"] for row in found["results"]}
    assert SENSITIVE_MARKER not in json.dumps(gateway.context(4000, v=2, policy="strict"))


@pytest.mark.parametrize("clearance", [None, "public,shared,local-private"])
def test_okf_round_trip_keeps_the_key_private(tmp_path: Path, clearance: str | None) -> None:
    from memfw.okf.importer import import_okf

    source = _private_vault(tmp_path / "s")
    source.add("keyed", "okapinox round trip", memory_id="k", privacy="public")
    _hand_add_key(source, "k")
    source.add("open", "public round trip", memory_id="p", privacy="public")
    export_okf(source.root, tmp_path / "bundle", clearance=clearance)
    front = yaml.safe_load(
        (tmp_path / "bundle" / "k.md").read_text(encoding="utf-8").split("---\n")[1]
    )
    assert front["memfw"]["privacy"] == "local-private"
    target = tmp_path / "target"
    Repository(target).init()
    import_okf(tmp_path / "bundle", target, dry_run=False)
    applied = {}
    for candidate in sorted((target / "_candidates" / "remember").glob("*.md")):
        document = Repository(target).get(_apply(target, candidate))
        applied[document.body.strip()] = document.privacy
    assert applied == {"okapinox round trip": "local-private", "public round trip": "public"}


@pytest.mark.parametrize(
    "header",
    [
        "privacy: local-private\nprivacy: public\n",
        "privacy: public\nsensitivity: private\nsensitivity: ''\n",
        "privacy: public\ntags:\n- sensitivity:private\ntags: []\n",
    ],
)
def test_http_duplicate_keys_are_unknown(header: str) -> None:
    from memfw.index import readonly

    raw = f"---\nid: d\ntitle: d\n{header}---\nbody\n"
    for library in (readonly, service._library):
        assert not library.header_is_mapping(raw)
        assert library.metadata_privacy(raw, library._metadata_from_text(raw), "public") == (
            "unknown"
        )
    # Without duplicates the same reader still reads the file.
    single = "---\nid: d\ntitle: d\nprivacy: public\n---\nbody\n"
    assert readonly.metadata_privacy(single, readonly._metadata_from_text(single), "public") == (
        "public"
    )


def test_merge_refuses_only_text_copies_from_a_stricter_duplicate(tmp_path: Path) -> None:
    from memfw.curation.review import _validate_merge

    repository = _private_vault(tmp_path)
    repository.add("rep", "rep body", memory_id="rep", privacy="public")
    repository.add("dup", "dup body", memory_id="dup", privacy="public")
    _hand_add_key(repository, "dup")
    base = {"representative_id": "rep", "duplicate_ids": ["dup"]}
    _validate_merge(repository, _merge_proposal({**base, "disposition": "delete"}))  # type: ignore[arg-type]
    for output in (
        {**base, "disposition": "retain"},
        {**base, "disposition": "delete", "merged_body": "dup body"},
    ):
        with pytest.raises(IntegrityError, match="more private"):
            _validate_merge(repository, _merge_proposal(output))  # type: ignore[arg-type]


def test_merge_candidates_keep_the_most_private_member() -> None:
    from memfw.agents import DeterministicJudge, _privacy_oriented

    public = _doc("a-public", "the same near duplicate body text", privacy_value="public")
    keyed = public.model_copy(update={"id": "b-keyed"})
    keyed._sensitivity_key = ("private",)
    judge = DeterministicJudge()
    # Without the vault's legacy level the judge keeps its order (as on main).
    (pair,) = judge.find_near_duplicates([public, keyed])
    assert pair.representative_id == "a-public"
    judge.legacy_privacy = "shared"
    (pair,) = judge.find_near_duplicates([public, keyed])
    assert pair.representative_id == "b-keyed" and pair.duplicate_ids == ("a-public",)
    assert pair.proposal.target_ids == ("b-keyed", "a-public")
    plain = _doc("c-public", "other", privacy_value="public")
    known = {doc.id: doc for doc in (public, keyed, plain)}
    assert _privacy_oriented("a-public", ["c-public", "b-keyed"], known, "public") == (
        "b-keyed",
        ["a-public", "c-public"],
    )
    assert _privacy_oriented("a-public", ["c-public"], known, "public") == (
        "a-public",
        ["c-public"],
    )
    assert _privacy_oriented("a-public", ["b-keyed"], known, None) == ("a-public", ["b-keyed"])


@pytest.mark.parametrize(
    ("legacy", "a_privacy", "b_privacy", "representative"),
    [
        ("public", None, "shared", "b"),  # unset reads public: b is stricter
        ("public", "shared", None, "a"),  # a is stricter: kept as is
        ("shared", None, "local-private", "b"),
        ("shared", "shared", None, "a"),  # tie (unset reads shared): judge's order
        ("local-private", None, None, "a"),  # same level: an ordinary merge
    ],
)
def test_consolidation_orients_with_the_vaults_legacy_level(
    tmp_path: Path, legacy: str, a_privacy: str | None, b_privacy: str | None, representative: str
) -> None:
    from memfw.agents import DeterministicJudge
    from memfw.curation.review import _validate_merge

    repository = _private_vault(tmp_path, legacy=legacy)
    body = "the same near duplicate body text for a consolidation pair"
    repository.add("dup", body, memory_id="a", privacy=a_privacy)
    repository.add("dup", body, memory_id="b", privacy=b_privacy)
    judge = DeterministicJudge()
    judge.legacy_privacy = repository.legacy_privacy_default()
    (pair,) = judge.find_near_duplicates(repository.list())
    assert pair.representative_id == representative
    # Review reads the same levels, so the oriented pair passes, text copy included.
    output = dict(pair.proposal.output)
    _validate_merge(repository, _merge_proposal(output))  # type: ignore[arg-type]


def test_consolidation_review_passes_the_legacy_level_to_the_judge(tmp_path: Path) -> None:
    from memfw.curation.engine import _record_consolidation_review

    repository = _private_vault(tmp_path, legacy="public")
    body = "the same near duplicate body text for a consolidation pair"
    repository.add("dup", body, memory_id="a")
    repository.add("dup", body, memory_id="b", privacy="shared")
    (proposal_id,) = _record_consolidation_review(repository, repository.list(), BASE)
    (proposal,) = [
        item for item in repository.list_proposals(status=None) if item.proposal_id == proposal_id
    ]
    assert proposal.output["representative_id"] == "b"
    assert proposal.target_ids == ("b", "a")


def test_an_approved_proposal_may_remove_the_key(tmp_path: Path) -> None:
    repository = _private_vault(tmp_path)
    repository.add("x", "body", memory_id="x", privacy="public")
    _hand_add_key(repository, "x")
    changes = {"sensitivity": None}
    proposal = repository.record_proposal(
        memory_id="x",
        operation="update",
        changes=changes,
        rationale="the key was a mistake",
        agent_id="planner",
        signature="mock:planner",
    )
    result = repository.decide_proposal(
        proposal.event_id,
        payload={"memory_id": "x", "operation": "update", "changes": changes},
    )
    assert result is not None and not result.has_top_level_sensitivity
    assert "sensitivity" not in _file(repository, "x")
