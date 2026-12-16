"""O1a: the read-only Obsidian projection (``memfw.projections.obsidian``)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.ports import FixedClock, ProjectionPolicy, Projector
from memfw.ports.testing import check_projector, tree_digest
from memfw.projections import MANIFEST_PATH, ObsidianProjector, parse_clearance
from memfw.projections.obsidian import (
    PROTECTED_ENV,
    TMP_DIR,
    privacy_level,
    protected_reason,
    safe_name,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
LOCK = (".memfw.lock",)


@pytest.fixture(autouse=True)
def _home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Out-of-vault projections live under the home directory: give every test its own."""

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    return home


#: Markers that only hidden memories carry (id, title, body, concept); none may
#: appear anywhere in a default-clearance board.
HIDDEN_MARKERS = (
    "m-priv",
    "m-upper",
    "m-ptag",
    "m-pkey",
    "m-secret",
    "m-restricted",
    "m-mixed",
    "m-alpha",
    "ZEBRAPRIVATE",
    "QUOKKAALPHA",
    "concept:hidden:only",
    "concept-hidden-only",
)


def _raw(vault: Path, memory_id: str, front: str, body: str) -> None:
    text = (
        f"---\nid: {memory_id}\ntitle: {memory_id} title\n"
        "created_at: '2026-01-01T00:00:00Z'\nupdated_at: '2026-01-01T00:00:00Z'\n"
        f"{front}---\n\n{body}\n"
    )
    (vault / "memories" / f"{memory_id}.md").write_text(text, encoding="utf-8")


def _vault(tmp_path: Path, *, legacy: str | None = "shared", clock: Any = None) -> Repository:
    repository = (
        Repository(tmp_path / "vault")
        if clock is None
        else Repository(tmp_path / "vault", clock=clock)
    )
    repository.init()
    if legacy is not None:
        # Memories without a privacy field follow legacy_privacy_default (MM0).
        repository.configure({**repository.read_config(), "legacy_privacy_default": legacy})
    add = repository.add
    add(
        "Backup",
        "nightly backup to the NAS",
        memory_id="m-pub",
        tags=["privacy:public", "ops:backup", "fleet_path:x/y.md"],
        about=["concept:demo:backup", "concept:hidden:shared"],
        epistemic="fact",
        privacy="public",
    )
    add("Shared note", "shared default note", memory_id="m-shared", about=["concept:demo:backup"])
    add(
        "Private",
        "ZEBRAPRIVATE keys",
        memory_id="m-priv",
        tags=["sensitivity:private"],
        about=["concept:hidden:only", "concept:hidden:shared"],
    )
    add("Upper", "ZEBRAPRIVATE upper", memory_id="m-upper", tags=["SENSITIVITY:Private"])
    add("Ptag", "ZEBRAPRIVATE ptag", memory_id="m-ptag", tags=["privacy:LOCAL-PRIVATE"])
    add("Secret", "ZEBRAPRIVATE secret", memory_id="m-secret", tags=["sensitivity:secret"])
    add("Restricted", "ZEBRAPRIVATE r", memory_id="m-restricted", tags=["privacy:restricted"])
    add(
        "Mixed",
        "ZEBRAPRIVATE mixed",
        memory_id="m-mixed",
        tags=["privacy:public", "sensitivity:private"],
    )
    add("Alpha", "QUOKKAALPHA tenant", memory_id="m-alpha", tenant="alpha")
    # A top-level privacy key core ignores but the strict reader honours.
    _raw(repository.root, "m-pkey", "privacy: local-private\n", "ZEBRAPRIVATE key")
    # Links from visible memories to hidden ones must not be written.
    _raw(repository.root, "m-old", "superseded_by: m-priv\n", "old public note")
    add(
        "Which backup?",
        "open question body",
        memory_id="q-1",
        memory_type="open-question",
        open_question={
            "question": "Which backup target?",
            "conflicts": ["m-pub", "m-priv"],
            "resolved_by": None,
        },
    )
    repository.supersede(
        "m-shared", "Shared note v2", "shared default note v2", memory_id_new="m-new"
    )
    return repository


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _blob(root: Path) -> str:
    return "\n".join(f"{name}\n{data.decode('utf-8')}" for name, data in _tree(root).items())


# --- contract -----------------------------------------------------------------


def test_obsidian_projector_passes_the_projector_contract(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    projector = ObsidianProjector(clock=FixedClock(T0))
    assert isinstance(projector, Projector)
    manifest = check_projector(
        projector,
        vault=repository.root,
        out=tmp_path / "out",
        policy=ProjectionPolicy("obsidian-v1"),
        vault_exclude=LOCK,
    )
    assert manifest.projector == "obsidian"
    assert manifest.projected == 5  # m-pub, m-shared, m-new, m-old, q-1
    assert "memories/m-pub.md" in manifest.files and "questions/q-1.md" in manifest.files


# --- privacy ------------------------------------------------------------------


def test_default_clearance_leaks_no_local_private_or_unknown(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    blob = _blob(out)
    for marker in HIDDEN_MARKERS:
        assert marker not in blob, marker
    names = set(_tree(out))
    assert {
        "memories/m-pub.md",
        "memories/m-shared.md",
        "memories/m-new.md",
        "memories/m-old.md",
        "questions/q-1.md",
    } <= names
    concept = next(name for name in names if name.startswith("concepts/concept-demo-backup"))
    front = yaml.safe_load(_tree(out)[concept].decode().split("---\n")[1])
    assert front["memory_count"] == 3  # m-pub, m-shared and its successor m-new
    shared = next(name for name in names if name.startswith("concepts/concept-hidden-shared"))
    # used by m-pub and m-priv: the page exists, but counts and links only m-pub
    shared_front = yaml.safe_load(_tree(out)[shared].decode().split("---\n")[1])
    assert shared_front["memory_count"] == 1
    assert shared_front["memories"] == ["[[memories/m-pub]]"]
    old = (out / "memories" / "m-old.md").read_text(encoding="utf-8")
    assert "superseded_by: null" in old
    question = (out / "questions" / "q-1.md").read_text(encoding="utf-8")
    assert "[[memories/m-pub]]" in question and "m-priv" not in question


def test_clearance_levels(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    public = tmp_path / "public"
    ObsidianProjector(clearance="PUBLIC").build(repository.root, public)
    assert sorted(n for n in _tree(public) if n.startswith("memories/")) == ["memories/m-pub.md"]
    private = tmp_path / "private"
    ObsidianProjector(clearance="public,shared,local-private").build(repository.root, private)
    names = set(_tree(private))
    for memory_id in ("m-priv", "m-pkey", "m-mixed"):
        assert f"memories/{memory_id}.md" in names
    # ``SENSITIVITY:Private`` and ``privacy:LOCAL-PRIVATE`` have non-literal tag
    # classes (catalog-v1 §4), so both classify as ``unknown``.
    assert "memories/m-upper.md" not in names
    assert "memories/m-ptag.md" not in names
    blob = _blob(private)
    # unknown privacy is never projected, whatever the clearance
    assert "m-secret" not in blob and "m-restricted" not in blob
    assert "privacy: local-private" in (private / "memories" / "m-priv.md").read_text()


@pytest.mark.parametrize("bad", ["", "unknown", "public,secret", "none", " , "])
def test_bad_clearance_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_clearance(bad)


def test_privacy_strictest_wins(tmp_path: Path) -> None:
    from memfw.core.markdown_parse import parse_memory_markdown
    from memfw.ports.reference._vault import parse_memory

    repository = _vault(tmp_path)
    for memory_id, expected in {
        "m-pub": "public",
        "m-shared": "shared",
        "m-priv": "local-private",
        "m-upper": "unknown",
        "m-ptag": "unknown",
        "m-pkey": "local-private",
        "m-mixed": "local-private",
        "m-secret": "unknown",
        "m-restricted": "unknown",
    }.items():
        raw = (repository.memories_dir / f"{memory_id}.md").read_bytes()
        document = parse_memory_markdown(raw.decode(), expected_id=memory_id)
        memory = parse_memory(memory_id, raw)
        assert memory is not None
        assert privacy_level(document, memory, "shared") == expected, memory_id
    # Without a field, the level is the vault's legacy default (MM0).
    raw = (repository.memories_dir / "m-shared.md").read_bytes()
    document = parse_memory_markdown(raw.decode(), expected_id="m-shared")
    memory = parse_memory("m-shared", raw)
    assert memory is not None
    assert privacy_level(document, memory) == "local-private"
    assert privacy_level(document, memory, "public") == "public"


def test_memories_without_a_field_follow_legacy_privacy_default(tmp_path: Path) -> None:
    """Unset legacy default → local-private → not exported under public,shared."""

    repository = _vault(tmp_path, legacy=None)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    pages = sorted(n for n in _tree(out) if n.startswith(("memories/", "questions/")))
    assert pages == ["memories/m-pub.md"]
    blob = _blob(out)
    for hidden in ("m-shared", "m-new", "m-old", "q-1"):
        assert hidden not in blob
    # Setting the vault's legacy default brings them back.
    repository.configure({**repository.read_config(), "legacy_privacy_default": "shared"})
    ObsidianProjector().build(repository.root, out)
    names = set(_tree(out))
    assert {"memories/m-new.md", "memories/m-old.md", "questions/q-1.md"} <= names


# --- tenant -------------------------------------------------------------------


def test_tenants_never_mix(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "alpha"
    result = ObsidianProjector(tenant="alpha").build(repository.root, out)
    pages = sorted(n for n in _tree(out) if n.startswith(("memories/", "questions/", "concepts/")))
    assert pages == ["memories/m-alpha.md"]
    assert result.manifest.projected == 1
    blob = _blob(out)
    assert "m-pub" not in blob and "q-1" not in blob
    default = tmp_path / "default"
    ObsidianProjector().build(repository.root, default)
    assert "QUOKKAALPHA" not in _blob(default)


# --- determinism ----------------------------------------------------------------


def test_byte_identical_across_runs_and_clocks(tmp_path: Path) -> None:
    repository = _vault(tmp_path, clock=lambda: T0)
    first = ObsidianProjector(clock=FixedClock(T0)).build(repository.root, tmp_path / "a")
    later = FixedClock(T0 + timedelta(days=400))
    second = ObsidianProjector(clock=later).build(repository.root, tmp_path / "b")
    assert _tree(tmp_path / "a") == _tree(tmp_path / "b")
    assert first.manifest.content_sha256 == second.manifest.content_sha256
    assert "2027" not in _blob(tmp_path / "b")  # no run timestamp anywhere
    manifest = json.loads((tmp_path / "a" / MANIFEST_PATH).read_text())
    assert list(manifest["files"]) == sorted(manifest["files"])


def test_rebuild_without_changes_writes_nothing(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    stamps = {p: p.stat().st_mtime_ns for p in out.rglob("*") if p.is_file()}
    before = _tree(out)
    result = ObsidianProjector().build(repository.root, out)
    assert result.written == () and result.deleted == () and result.edited == ()
    assert _tree(out) == before
    assert {p: p.stat().st_mtime_ns for p in out.rglob("*") if p.is_file()} == stamps


# --- rebuild --------------------------------------------------------------------


def test_rebuild_deletes_only_manifest_files(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    (out / "memories" / "mine.md").write_text("my own note\n")
    (out / "notes.md").write_text("top level\n")
    (out / ".obsidian").mkdir()
    (out / ".obsidian" / "app.json").write_text("{}\n")
    (repository.memories_dir / "m-pub.md").unlink()
    result = ObsidianProjector().build(repository.root, out)
    assert "memories/m-pub.md" in result.deleted
    assert not (out / "memories" / "m-pub.md").exists()
    # the concept only m-pub used for hidden-shared never existed; demo-backup lost a member
    assert (out / "memories" / "mine.md").read_text() == "my own note\n"
    assert (out / "notes.md").exists() and (out / ".obsidian" / "app.json").exists()
    manifest = json.loads((out / MANIFEST_PATH).read_text())
    assert "memories/m-pub.md" not in manifest["files"]
    assert "m-pub" not in _blob(out / "concepts")


def test_memory_made_private_disappears_on_rebuild(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    path = repository.memories_dir / "m-shared.md"
    path.write_text(
        path.read_text()
        .replace("tags: []\n", "")
        .replace("---\n\n", "tags:\n- sensitivity:private\n---\n\n", 1)
    )
    ObsidianProjector().build(repository.root, out)
    assert not (out / "memories" / "m-shared.md").exists()
    assert "m-shared" not in _blob(out)


def test_hand_edits_are_reported_then_overwritten(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    page = out / "memories" / "m-pub.md"
    original = page.read_bytes()
    page.write_text("edited by hand\n")
    result = ObsidianProjector().build(repository.root, out)
    assert result.edited == ("memories/m-pub.md",)
    assert page.read_bytes() == original


def test_cli_warns_about_hand_edits(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    runner = CliRunner()
    args = ["project", "obsidian", "--root", str(repository.root), "--out", str(out)]
    assert runner.invoke(app, args).exit_code == 0
    (out / "questions" / "q-1.md").write_text("x\n")
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    assert "hand-edited" in result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1])["edited"] == ["questions/q-1.md"]


def test_unlisted_file_at_a_generated_path_is_refused(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    (out / "memories").mkdir(parents=True)
    (out / "memories" / "m-pub.md").write_text("someone else's file\n")
    with pytest.raises(ValueError, match="not in the previous manifest"):
        ObsidianProjector().build(repository.root, out)
    assert (out / "memories" / "m-pub.md").read_text() == "someone else's file\n"
    assert not (out / MANIFEST_PATH).exists()


# --- path safety ----------------------------------------------------------------


def test_out_inside_containing_or_equal_to_vault_is_refused(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    for out in (repository.root, repository.root / "board", repository.root / "memories", tmp_path):
        with pytest.raises(ValueError, match="vault"):
            ObsidianProjector().build(repository.root, out)


def test_symlinked_out_or_folder_is_refused(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        ObsidianProjector().build(repository.root, link)
    out = tmp_path / "board"
    out.mkdir()
    (out / "memories").symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        ObsidianProjector().build(repository.root, out)
    assert list(real.iterdir()) == []


def test_escaping_concept_ids_stay_inside(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    repository.add(
        "Escape", "x", memory_id="m-esc", about=["../../etc/passwd", "..", "a/b\\c", "ok-name"]
    )
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    concepts = sorted(p.name for p in (out / "concepts").iterdir())
    assert all(
        p.resolve().parent == (out / "concepts").resolve() for p in (out / "concepts").iterdir()
    )
    assert "ok-name.md" in concepts
    assert not any(".." in name.removesuffix(".md") for name in concepts)
    assert not (tmp_path / "etc").exists()
    assert safe_name("..") != safe_name(".") and safe_name("a:b") != safe_name("a/b")


def test_manifest_with_unsafe_path_is_refused(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    victim = tmp_path / "victim.md"
    victim.write_text("keep me\n")
    manifest = json.loads((out / MANIFEST_PATH).read_text())
    manifest["files"]["../victim.md"] = "0" * 64
    (out / MANIFEST_PATH).write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="unsafe path"):
        ObsidianProjector().build(repository.root, out)
    assert victim.read_text() == "keep me\n"


def test_symlinked_memory_files_are_not_followed(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nid: m-link\ntitle: t\ncreated_at: '2026-01-01T00:00:00Z'\n"
        "updated_at: '2026-01-01T00:00:00Z'\n---\n\nOUTSIDEVAULT\n"
    )
    os.symlink(outside, repository.memories_dir / "m-link.md")
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    assert "OUTSIDEVAULT" not in _blob(out)


# --- the vault is only read -------------------------------------------------------


def test_never_writes_the_vault(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    before = tree_digest(repository.root)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    (out / "memories" / "m-pub.md").write_text("edit\n")
    ObsidianProjector(clearance="local-private").build(repository.root, out)
    runner = CliRunner()
    result = runner.invoke(
        app, ["project", "obsidian", "--root", str(repository.root), "--out", str(out)]
    )
    assert result.exit_code == 0, result.output
    assert tree_digest(repository.root) == before


# --- corroboration ----------------------------------------------------------------


def test_corroboration_count_only_with_a_projection(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    plain = tmp_path / "plain"
    ObsidianProjector().build(repository.root, plain)
    assert "corroboration" not in _blob(plain)
    seen: list[list[str]] = []

    def lookup(ids: object) -> dict[str, int]:
        seen.append(list(ids))  # type: ignore[call-overload]
        return {"m-pub": 3}

    counted = tmp_path / "counted"
    ObsidianProjector(corroboration=lookup).build(repository.root, counted)
    front = yaml.safe_load((counted / "memories" / "m-pub.md").read_text().split("---\n")[1])
    assert front["corroboration"] == {"count": 3}
    assert "m-priv" not in seen[0]  # only exported ids are looked up


def test_cli_reads_the_u4_projection_when_present(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    runner = CliRunner()
    assert (
        runner.invoke(app, ["corroboration", "rebuild", "--root", str(repository.root)]).exit_code
        == 0
    )
    out = tmp_path / "board"
    result = runner.invoke(
        app, ["project", "obsidian", "--root", str(repository.root), "--out", str(out)]
    )
    assert result.exit_code == 0, result.output
    front = yaml.safe_load((out / "memories" / "m-pub.md").read_text().split("---\n")[1])
    assert front["corroboration"] == {"count": 0}


# --- shape ------------------------------------------------------------------------


def test_pages_and_bases_shape(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    text = (out / "memories" / "m-pub.md").read_text()
    front = yaml.safe_load(text.split("---\n")[1])
    assert front["generated"] == "memfw-projection"
    for key in (
        "id",
        "type",
        "epistemic",
        "status",
        "privacy",
        "tenant",
        "valid_from",
        "valid_to",
        "tags",
    ):
        assert key in front
    assert front["privacy"] == "public" and front["epistemic"] == "fact"
    assert front["tags"] == ["ops/backup"]  # join and privacy markers left out
    assert "will be overwritten" in text and "nightly backup to the NAS" in text
    new = yaml.safe_load((out / "memories" / "m-new.md").read_text().split("---\n")[1])
    old = yaml.safe_load((out / "memories" / "m-shared.md").read_text().split("---\n")[1])
    assert new["supersedes"] == ["[[memories/m-shared]]"]
    assert old["superseded_by"] == "[[memories/m-new]]"
    question = yaml.safe_load((out / "questions" / "q-1.md").read_text().split("---\n")[1])
    assert question["open"] is True and question["conflicts"] == ["[[memories/m-pub]]"]
    for name in ("memories", "questions", "disputed"):
        raw = (out / "memfw-views" / f"{name}.base").read_text()
        assert raw.startswith("# generated: memfw-projection")
        base = yaml.safe_load(raw)
        assert set(base) == {"filters", "views"}
        assert all(view["type"] == "table" for view in base["views"])


# --- default off --------------------------------------------------------------------


def test_default_off(tmp_path: Path) -> None:
    from memfw.ports import default_registry
    from memfw.ports.reference import reference_specs

    assert "obsidian" not in {spec.name for spec in reference_specs()}
    assert default_registry().get("obsidian") is None
    result = CliRunner().invoke(
        app, ["project", "obsidian", "--out", str(tmp_path / "o"), "--clearance", "nope"]
    )
    assert result.exit_code == 2
    assert not (tmp_path / "o").exists()


# --- review round 1 ---------------------------------------------------------------


def _other_generator(out: Path, cycle: int) -> dict[str, bytes]:
    """A stand-in for another board generator sharing the folder (O0-like).

    It owns ``00 overview.md``, ``boards/``, ``agents/``, ``.memfw-obsidian/manifest.json``
    and ``.memfw-obsidian/tmp/``, deletes files its own manifest lists that it no
    longer produces, and never overwrites a file it did not create.
    """

    marker = "generated: memfw-obsidian"
    files = {
        "00 overview.md": f"---\n{marker}\n---\n\ncycle {cycle}\n",
        "agents/a.md": f"---\n{marker}\n---\n\nagent\n",
        "boards/agents.base": f"# {marker}\nfilters: 'file.inFolder(\"agents\")'\nviews: []\n",
    }
    if cycle % 2 == 0:
        files["boards/extra.base"] = f"# {marker}\nviews: []\n"
    manifest_path = out / ".memfw-obsidian" / "manifest.json"
    previous: dict[str, str] = {}
    if manifest_path.is_file():
        previous = json.loads(manifest_path.read_text()).get("files", {})
    for rel, text in files.items():
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and rel not in previous and marker not in target.read_text()[:400]:
            continue
        target.write_text(text)
    for rel in set(previous) - set(files):
        (out / rel).unlink(missing_ok=True)
    (out / ".memfw-obsidian" / "tmp").mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "generator": "memfw-obsidian",
                "version": 1,
                "files": {
                    rel: hashlib.sha256(text.encode()).hexdigest() for rel, text in files.items()
                },
            }
        )
    )
    return {rel: text.encode() for rel, text in files.items()}


def test_coexists_with_another_generator_in_the_same_folder(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    out = tmp_path / "board"
    reference = tmp_path / "alone"
    ObsidianProjector().build(repository.root, reference)
    ours = {name: data for name, data in _tree(reference).items()}
    for cycle in range(4):
        theirs = _other_generator(out, cycle)
        result = ObsidianProjector().build(repository.root, out)
        assert result.edited == () and result.deleted == ()
        tree = _tree(out)
        for name, data in ours.items():
            assert tree[name] == data, name
        for name, data in theirs.items():
            assert tree[name] == data, name
        theirs = _other_generator(out, cycle + 1)
        tree = _tree(out)
        for name, data in ours.items():
            assert tree[name] == data, name
    assert json.loads((out / MANIFEST_PATH).read_text())["generator"] == "memfw-projection"
    other = json.loads((out / ".memfw-obsidian" / "manifest.json").read_text())
    assert other["generator"] == "memfw-obsidian"
    assert not any(name.startswith(("memories/", "concepts/")) for name in other["files"])


def test_temp_files_live_outside_page_folders_and_stale_ones_are_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memfw.projections import obsidian

    repository = _vault(tmp_path)
    out = tmp_path / "board"
    seen: list[Path] = []
    real_replace = os.replace

    def spy(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        seen.append(Path(source))
        real_replace(source, target)

    monkeypatch.setattr(obsidian.os, "replace", spy)
    ObsidianProjector().build(repository.root, out)
    assert seen and all(path.parent == out / TMP_DIR for path in seen)
    monkeypatch.undo()
    stale_tmp = out / TMP_DIR / "0123456789ab.0123456789abcdef.tmp"
    stale_tmp.write_text("ZEBRAPRIVATE half-written\n")
    legacy = out / "memories" / ".m-pub.md.0123456789abcdef.tmp"
    legacy.write_text("ZEBRAPRIVATE legacy\n")
    mine = out / "memories" / "keep.0123456789abcdef.tmp"  # not a hidden temp name
    mine.write_text("mine\n")
    other_tmp = out / ".memfw-obsidian" / "tmp" / "x.tmp-1"
    other_tmp.parent.mkdir()
    other_tmp.write_text("other generator\n")
    result = ObsidianProjector().build(repository.root, out)
    assert len(result.stale_tmp) == 2
    assert not stale_tmp.exists() and not legacy.exists()
    assert mine.exists() and other_tmp.exists()
    assert "ZEBRAPRIVATE" not in _blob(out / "memories")
    assert list((out / TMP_DIR).iterdir()) == []


def test_question_answered_by_hidden_memory_stays_open(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    _raw(
        repository.root,
        "q-hidden",
        "type: open-question\nvalid_to: '2026-02-01T00:00:00Z'\n"
        "open_question:\n  question: Where are the keys?\n  resolved_by: m-priv\n",
        "question answered privately",
    )
    _raw(
        repository.root,
        "q-public",
        "type: open-question\nvalid_to: '2026-02-01T00:00:00Z'\n"
        "open_question:\n  question: Which NAS?\n  resolved_by: m-pub\n",
        "question answered publicly",
    )
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    hidden = yaml.safe_load((out / "questions" / "q-hidden.md").read_text().split("---\n")[1])
    assert hidden["open"] is True and hidden["resolved_by"] is None
    assert hidden["valid_to"] is None
    assert "m-priv" not in (out / "questions" / "q-hidden.md").read_text()
    public = yaml.safe_load((out / "questions" / "q-public.md").read_text().split("---\n")[1])
    assert public["open"] is False and public["resolved_by"] == "[[memories/m-pub]]"
    assert public["valid_to"] == "2026-02-01T00:00:00Z"


def test_protected_outputs_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    extra = tmp_path / "synced"
    monkeypatch.setenv(PROTECTED_ENV, os.pathsep.join([str(extra), ""]))
    repository = _vault(tmp_path)
    assert protected_reason(Path("/")) == "filesystem root"
    for out in (
        home,
        home / "Documents",
        home / "Documents" / "board",
        home / "Library" / "Mobile Documents" / "x" / "board",
        tmp_path / "Knowledge-Hub" / "board",
        extra,
        extra / "board",
    ):
        with pytest.raises(ValueError, match="protected"):
            ObsidianProjector().build(repository.root, out)
        assert not out.exists() or out in (home, home / "Documents")
    assert protected_reason(home / "memfw-board") is None
    ObsidianProjector().build(repository.root, home / "memfw-board")
    result = CliRunner().invoke(
        app, ["project", "obsidian", "--root", str(repository.root), "--out", str(home)]
    )
    assert result.exit_code == 2 and "protected" in result.stderr


def test_concept_pages_link_broader_and_narrower(tmp_path: Path) -> None:
    repository = _vault(tmp_path)
    concepts = repository.root / "concepts" / "Concept"
    concepts.mkdir(parents=True)
    (concepts / "backup.md").write_text(
        "---\noid: concept:demo:backup\nclass: Concept\npref_label: Backup\n"
        "status: active\nbroader:\n- concept:demo:ops\n---\n"
    )
    (concepts / "ops.md").write_text(
        "---\noid: concept:demo:ops\nclass: Concept\npref_label: Ops\nstatus: active\n---\n"
    )
    (concepts / "only.md").write_text(
        "---\noid: concept:hidden:only\nclass: Concept\npref_label: Hiddenonly\n"
        "status: active\nbroader:\n- concept:demo:ops\n---\n"
    )
    repository.add("Ops", "ops note", memory_id="m-ops", about=["concept:demo:ops"])
    out = tmp_path / "board"
    ObsidianProjector().build(repository.root, out)
    pages = {p.name: p.read_text() for p in (out / "concepts").iterdir()}
    backup = next(text for name, text in pages.items() if name.startswith("concept-demo-backup"))
    ops_name = next(name for name in pages if name.startswith("concept-demo-ops"))
    ops = pages[ops_name]
    assert yaml.safe_load(backup.split("---\n")[1])["broader"] == [
        f"[[concepts/{ops_name.removesuffix('.md')}]]"
    ]
    narrower = yaml.safe_load(ops.split("---\n")[1])["narrower"]
    assert len(narrower) == 1 and "concept-demo-backup" in narrower[0]
    assert "hidden" not in ops.lower()
