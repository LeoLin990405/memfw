"""Tests for memfw-adapter-ocr-ingest D2 skeleton, config, slug, ledger, and CLI."""

from __future__ import annotations

import ast
import fcntl
import math
import os
import stat
import sys
import tomllib
import unicodedata
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _src in (
    _ROOT / "packages" / "memfw-mcp-stdio" / "src",
    _ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from memfw_adapter_ocr_ingest import (  # noqa: E402
    CANDIDATE_DIR_MODE,
    CANDIDATE_FILE_MODE,
    DEFAULT_PRIVACY,
    LEDGER_FILENAME,
    LOCK_FILENAME,
    MAX_CONFIG_BYTES,
    MAX_SLUG_LENGTH,
    IngestConfig,
    OcrIngestError,
    append_ledger,
    candidates_lock,
    check_queue_not_overlapping_notes,
    detect_media_kind,
    ensure_candidates_dir,
    latest_approved_for_path,
    latest_approved_for_source,
    load_config_file,
    main,
    make_slug,
    note_rel_path,
    parse_args,
    parse_frontmatter,
    read_ledger,
    require_canonical_privacy,
    validate_candidate_id,
    validate_dest_subdir,
)

from memfw.notes.path_map import handelize  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "packages" / "adapters" / "memfw-adapter-ocr-ingest"

FORBIDDEN_JUDGMENT_NAMES = frozenset(
    {
        "classify_privacy",
        "normalize_privacy",
        "tag_privacy_class",
        "tags_privacy_class",
        "metadata_privacy",
        "privacy_level",
        "legacy_privacy",
        "vault_legacy_privacy",
        "forced_privacy",
        "privacy_value",
        "evaluate",
        "filter_decision",
        "_skip_reason",
        "is_change_event",
        "join_lifecycle",
        "_strict_lifecycle",
        "_visible",
        "_row_visible",
        "temporally_visible",
        "edge_visible",
        "visible_related",
        "_strongest_lifecycle",
        "_strictest_privacy",
        "load_lifecycle",
        "lifecycle_source_state",
    }
)


def test_pyproject_and_package_metadata() -> None:
    pyproject_path = PKG_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    assert data["build-system"]["requires"] == ["hatchling==1.33.0"]
    assert data["build-system"]["build-backend"] == "hatchling.build"

    project = data["project"]
    assert project["name"] == "memfw-adapter-ocr-ingest"
    assert project["version"] == "0.1.0"
    assert project["requires-python"] == ">=3.11"
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    assert project["dependencies"] == ["memfw-mcp-stdio==0.1.0", "PyYAML==6.0.3"]
    assert project["scripts"] == {"memfw-ocr-ingest": "memfw_adapter_ocr_ingest.cli:main"}

    wheel = data["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["src/memfw_adapter_ocr_ingest"]

    for name in ("LICENSE", "NOTICE"):
        link = PKG_ROOT / name
        assert link.is_symlink()
        assert os.readlink(link) == f"../../../{name}"
        assert link.resolve() == (REPO_ROOT / name).resolve()

    assert (PKG_ROOT / "src" / "memfw_adapter_ocr_ingest" / "py.typed").is_file()


def test_no_forbidden_judgment_function_names() -> None:
    src_dir = PKG_ROOT / "src" / "memfw_adapter_ocr_ingest"
    defined: set[str] = set()
    for py_file in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                defined.add(node.name)
    assert defined.isdisjoint(FORBIDDEN_JUDGMENT_NAMES)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("doc.pdf", "pdf"),
        ("DOC.PDF", "pdf"),
        ("Scan.Pdf", "pdf"),
        ("page.png", "image"),
        ("PAGE.PNG", "image"),
        ("photo.jpg", "image"),
        ("PHOTO.JPG", "image"),
        ("photo.jpeg", "image"),
        ("PHOTO.JPEG", "image"),
        ("scan.tif", "image"),
        ("SCAN.TIF", "image"),
        ("scan.tiff", "image"),
        ("SCAN.TIFF", "image"),
        ("bitmap.bmp", "image"),
        ("BITMAP.BMP", "image"),
    ],
)
def test_detect_media_kind_supported(filename: str, expected: str) -> None:
    assert detect_media_kind(Path(filename)) == expected


@pytest.mark.parametrize(
    "filename",
    [
        "notes.docx",
        "readme.txt",
        "paper.md",
        "diagram.webp",
        "anim.gif",
        "noext",
        "archive.pdf.gz",
    ],
)
def test_detect_media_kind_unsupported(filename: str) -> None:
    with pytest.raises(OcrIngestError) as exc_info:
        detect_media_kind(Path(filename))
    assert exc_info.value.code == "unsupported_type"
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize("privacy", ["public", "shared", "local-private"])
def test_require_canonical_privacy_valid(privacy: str) -> None:
    assert require_canonical_privacy(privacy) == privacy


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        123,
        True,
        False,
        [],
        {},
        "unknown",
        "null",
        " local-private ",
        "local-private\n",
        "PUBLIC",
        "private",
    ],
)
def test_require_canonical_privacy_invalid(raw: object) -> None:
    with pytest.raises(OcrIngestError) as exc_info:
        require_canonical_privacy(raw)
    assert exc_info.value.code == "invalid_privacy"
    assert exc_info.value.exit_code == 2


def test_validate_candidate_id() -> None:
    assert validate_candidate_id("0123456789abcdef") == "0123456789abcdef"
    for bad in (
        None,
        1234567890123456,
        "",
        "0123456789abcde",
        "0123456789abcdef0",
        "0123456789ABCDEF",
        "0123456789abcdeg",
        "0123456789abcdef\n",
        " 0123456789abcdef",
    ):
        with pytest.raises(OcrIngestError) as exc_info:
            validate_candidate_id(bad)
        assert exc_info.value.code == "invalid_id"
        assert exc_info.value.exit_code == 2


@pytest.mark.parametrize(
    ("dest", "expected"),
    [
        ("inbox", ("inbox",)),
        ("courses/2026/week-01", ("courses", "2026", "week-01")),
        ("courses/2026/", ("courses", "2026")),
        ("cafe\u0301/notes", ("caf\u00e9", "notes")),
        ("研究/论文", ("研究", "论文")),
    ],
)
def test_validate_dest_subdir_valid(dest: str, expected: tuple[str, ...]) -> None:
    result = validate_dest_subdir(dest)
    assert result == expected
    assert all(unicodedata.is_normalized("NFC", seg) for seg in result)


@pytest.mark.parametrize(
    "bad_dest",
    [
        "",
        "   ",
        " inbox",
        "inbox ",
        "../outside",
        "a/../b",
        "/abs",
        "/",
        ".",
        "a/.",
        "a/./b",
        "a//b",
        "a/   /b",
        "a\\b",
        "C:foo",
        "c:bar/baz",
        "a\x00b",
        "a\nb",
        "a/\tb",
        None,
        123,
    ],
)
def test_validate_dest_subdir_invalid(bad_dest: object) -> None:
    with pytest.raises(OcrIngestError) as exc_info:
        validate_dest_subdir(bad_dest)
    assert exc_info.value.code == "unsafe_dest"
    assert exc_info.value.exit_code == 1


def test_ingest_config_validation_and_yaml_loading(tmp_path: Path) -> None:
    candidates_dir = tmp_path / "candidates"
    cfg = IngestConfig(
        candidates_dir=candidates_dir,
        server_command=("python3", "-m", "fake_ocr"),
    )
    assert cfg.async_pages == 50
    assert cfg.poll_seconds == 10.0
    assert cfg.job_timeout == 7200.0
    assert cfg.min_chars_per_page == 200
    assert cfg.privacy == DEFAULT_PRIVACY

    with pytest.raises(OcrIngestError) as exc_info:
        IngestConfig(candidates_dir=candidates_dir, server_command=())
    assert exc_info.value.code == "invalid_config"
    assert exc_info.value.exit_code == 2

    with pytest.raises(OcrIngestError) as exc_info:
        IngestConfig(candidates_dir=candidates_dir, server_command=("bin",), async_pages=0)
    assert exc_info.value.code == "invalid_config"

    with pytest.raises(OcrIngestError) as exc_info:
        IngestConfig(candidates_dir=candidates_dir, server_command=("bin",), async_pages=True)
    assert exc_info.value.code == "invalid_config"

    for bad_float in (0.0, -1.0, math.nan, math.inf, -math.inf):
        with pytest.raises(OcrIngestError) as exc_info:
            IngestConfig(
                candidates_dir=candidates_dir,
                server_command=("bin",),
                poll_seconds=bad_float,
            )
        assert exc_info.value.code == "invalid_config"

        with pytest.raises(OcrIngestError) as exc_info:
            IngestConfig(
                candidates_dir=candidates_dir,
                server_command=("bin",),
                job_timeout=bad_float,
            )
        assert exc_info.value.code == "invalid_config"

    with pytest.raises(OcrIngestError) as exc_info:
        IngestConfig(candidates_dir=candidates_dir, server_command=("bin",), min_chars_per_page=-1)
    assert exc_info.value.code == "invalid_config"

    with pytest.raises(OcrIngestError) as exc_info:
        IngestConfig(candidates_dir=candidates_dir, server_command=("bin",), privacy="secret")
    assert exc_info.value.code == "invalid_privacy"
    assert exc_info.value.exit_code == 2

    # Valid YAML config + from_mapping
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"candidates_dir: {candidates_dir}\n"
        "server_command:\n"
        "  - python3\n"
        "  - server.py\n"
        "async_pages: 25\n"
        "poll_seconds: 2.5\n"
        "job_timeout: 300\n"
        "min_chars_per_page: 0\n"
        "privacy: shared\n",
        encoding="utf-8",
    )
    loaded = load_config_file(cfg_file)
    built = IngestConfig.from_mapping(loaded)
    assert built.candidates_dir == candidates_dir
    assert built.server_command == ("python3", "server.py")
    assert built.async_pages == 25
    assert built.poll_seconds == 2.5
    assert built.job_timeout == 300.0
    assert built.min_chars_per_page == 0
    assert built.privacy == "shared"

    # Invalid YAML syntax
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("server_command: [unclosed\n", encoding="utf-8")
    with pytest.raises(OcrIngestError) as exc_info:
        load_config_file(bad_yaml)
    assert exc_info.value.code == "invalid_config"
    assert exc_info.value.exit_code == 2

    # Non-mapping YAML (list / empty)
    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- item1\n- item2\n", encoding="utf-8")
    with pytest.raises(OcrIngestError) as exc_info:
        load_config_file(list_yaml)
    assert exc_info.value.code == "invalid_config"

    empty_yaml = tmp_path / "empty.yaml"
    empty_yaml.write_text("", encoding="utf-8")
    with pytest.raises(OcrIngestError) as exc_info:
        load_config_file(empty_yaml)
    assert exc_info.value.code == "invalid_config"

    # Oversized > 1 MiB
    big_yaml = tmp_path / "big.yaml"
    big_yaml.write_bytes(b"a: " + b"x" * (MAX_CONFIG_BYTES + 16))
    with pytest.raises(OcrIngestError) as exc_info:
        load_config_file(big_yaml)
    assert exc_info.value.code == "invalid_config"

    # Symlink config rejected
    sym_yaml = tmp_path / "sym.yaml"
    sym_yaml.symlink_to(cfg_file)
    with pytest.raises(OcrIngestError) as exc_info:
        load_config_file(sym_yaml)
    assert exc_info.value.code == "invalid_config"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Hello World", "hello-world"),
        ("  Leading & Trailing!!!  ", "leading-trailing"),
        ("Week 01___Lecture/Notes.v2", "week-01-lecture-notes-v2"),
        ("语料库语言学 导论 (2026)", "语料库语言学-导论-2026"),
        ("Mixed 中英 Title: Part_3", "mixed-中英-title-part-3"),
        ("合成 Example：Ｔitle  v2", "合成-example-title-v2"),
        ("École", "école"),
        ("🚀 Launch ✨ Plan!", "launch-plan"),
        ("Cafe\u0301 Re\u0301sume\u0301", "caf\u00e9-r\u00e9sum\u00e9"),
        ("Caf\u00e9 R\u00e9sum\u00e9", "caf\u00e9-r\u00e9sum\u00e9"),
        ("!!! --- ___ 🚀✨", "note-01234567"),
        ("！！！", "note-01234567"),
        ("", "note-01234567"),
        ("a" * 79 + " b", "a" * 79),
        ("a" * 100, "a" * MAX_SLUG_LENGTH),
        ("word-" * 20, ("word-" * 20)[:MAX_SLUG_LENGTH].rstrip("-")),
    ],
)
def test_make_slug_and_handelize_fixed_point(title: str, expected: str) -> None:
    fallback_id = "0123456789abcdef"
    slug = make_slug(title, fallback_id)
    assert slug == expected
    assert len(slug) <= MAX_SLUG_LENGTH
    assert not slug.startswith("-")
    assert not slug.endswith("-")
    assert "--" not in slug
    assert unicodedata.is_normalized("NFC", slug)

    filename = f"{slug}.md"
    assert handelize(filename) == filename

    rel = note_rel_path(("inbox", "ocr"), slug)
    assert rel == f"inbox/ocr/{slug}.md"
    assert handelize(rel) == rel


def test_ensure_candidates_dir_sets_0700_on_every_new_ancestor_under_umask(
    tmp_path: Path,
) -> None:
    """I4: every newly created ancestor gets 0700 while pre-existing parents stay untouched."""

    existing_parent = tmp_path / "existing"
    existing_parent.mkdir()
    os.chmod(existing_parent, 0o755)
    nested = existing_parent / "new_lvl1" / "new_lvl2" / "candidates"

    old_umask = os.umask(0o022)
    try:
        ensure_candidates_dir(nested)
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(os.lstat(existing_parent).st_mode) == 0o755
    assert stat.S_IMODE(os.lstat(existing_parent / "new_lvl1").st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(existing_parent / "new_lvl1" / "new_lvl2").st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(nested).st_mode) == 0o700


def test_make_slug_nfc_nfd_identical() -> None:
    nfd = "A\u0301lgebra & e\u0301tude"
    nfc = unicodedata.normalize("NFC", nfd)
    assert make_slug(nfd, "0000000000000000") == make_slug(nfc, "0000000000000000")


def test_ledger_permissions_read_append_and_queries(tmp_path: Path) -> None:
    cdir = tmp_path / "candidates"
    assert read_ledger(cdir) == []

    ensure_candidates_dir(cdir)
    assert stat.S_IMODE(os.lstat(cdir).st_mode) == CANDIDATE_DIR_MODE

    # Loose mode gets tightened to 0700
    os.chmod(cdir, 0o755)
    ensure_candidates_dir(cdir)
    assert stat.S_IMODE(os.lstat(cdir).st_mode) == CANDIDATE_DIR_MODE

    rec1 = {
        "event": "approved",
        "id": "1111111111111111",
        "source_sha256": "aa" * 32,
        "path": "inbox/cafe\u0301.md",
        "note_sha256": "bb" * 32,
    }
    rec2 = {
        "event": "approved",
        "id": "2222222222222222",
        "source_sha256": "aa" * 32,
        "path": "inbox/caf\u00e9.md",
        "note_sha256": "cc" * 32,
    }
    rec3 = {
        "event": "rejected",
        "id": "3333333333333333",
        "source_sha256": "aa" * 32,
        "trash_dir": "3333333333333333-20261203T060000Z",
    }

    for rec in (rec1, rec2, rec3):
        append_ledger(cdir, rec)

    ledger_path = cdir / LEDGER_FILENAME
    assert stat.S_IMODE(os.lstat(ledger_path).st_mode) == CANDIDATE_FILE_MODE

    records = read_ledger(cdir)
    assert records == [rec1, rec2, rec3]

    latest_src = latest_approved_for_source(records, "AA" * 32)
    assert latest_src is not None
    assert latest_src["id"] == "2222222222222222"

    latest_path = latest_approved_for_path(records, "inbox/cafe\u0301.md")
    assert latest_path is not None
    assert latest_path["id"] == "2222222222222222"

    assert latest_approved_for_source(records, "ff" * 32) is None
    assert latest_approved_for_path(records, "inbox/missing.md") is None


def test_ledger_fail_closed_corruption_and_lock_timeout(tmp_path: Path) -> None:
    cdir = tmp_path / "candidates"
    ensure_candidates_dir(cdir)

    with candidates_lock(cdir, timeout=1.0):
        lock_file = cdir / LOCK_FILENAME
        assert stat.S_IMODE(os.lstat(lock_file).st_mode) == CANDIDATE_FILE_MODE

        # Hold flock from a second file descriptor to trigger timeout
        fd = os.open(lock_file, os.O_RDWR)
        try:
            with pytest.raises(OcrIngestError) as exc_info:
                with candidates_lock(cdir, timeout=0.05):
                    pass  # pragma: no cover
            assert exc_info.value.code == "lock_timeout"
            assert exc_info.value.exit_code == 1
        finally:
            os.close(fd)

    # Hold lock externally and confirm timeout
    lock_file = cdir / LOCK_FILENAME
    fd = os.open(lock_file, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(OcrIngestError) as exc_info:
            with candidates_lock(cdir, timeout=0.05):
                pass  # pragma: no cover
        assert exc_info.value.code == "lock_timeout"
        assert exc_info.value.exit_code == 1
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # Corrupted JSON line -> invalid_ledger
    ledger_path = cdir / LEDGER_FILENAME
    ledger_path.write_text("{not-json\n", encoding="utf-8")
    with pytest.raises(OcrIngestError) as exc_info:
        read_ledger(cdir)
    assert exc_info.value.code == "invalid_ledger"
    assert exc_info.value.exit_code == 1

    # Non-dict JSON line -> invalid_ledger
    ledger_path.write_text("[1, 2, 3]\n", encoding="utf-8")
    with pytest.raises(OcrIngestError) as exc_info:
        read_ledger(cdir)
    assert exc_info.value.code == "invalid_ledger"

    # Symlink candidates_dir rejected
    sym_dir = tmp_path / "sym-candidates"
    sym_dir.symlink_to(cdir)
    with pytest.raises(OcrIngestError) as exc_info:
        ensure_candidates_dir(sym_dir)
    assert exc_info.value.code == "invalid_config"
    assert exc_info.value.exit_code == 2


def test_parse_frontmatter_strict() -> None:
    raw_lf = b"---\ntitle: Sample\nprivacy: local-private\n---\n# Body\n\n---\nMore\n"
    meta, body = parse_frontmatter(raw_lf)
    assert meta == {"title": "Sample", "privacy": "local-private"}
    assert body == "# Body\n\n---\nMore\n"

    raw_crlf = b"---\r\ntitle: CRLF\r\n---\r\nLine 1\r\n"
    meta2, body2 = parse_frontmatter(raw_crlf)
    assert meta2 == {"title": "CRLF"}
    assert body2 == "Line 1\r\n"

    for bad_raw in (
        b"no frontmatter\n",
        b" ---\ntitle: leading space\n---\nbody\n",
        b"---\ntitle: unclosed\n",
        b"---\n---\nempty yaml\n",
        b"---\n- list\n- item\n---\nbody\n",
        b"---\njust a scalar\n---\nbody\n",
        b"---\ntitle: [broken\n---\nbody\n",
        b"---\n123: non-str-key\n---\nbody\n",
        b"\xff\xfe---\ntitle: bad utf8\n---\n",
    ):
        with pytest.raises(OcrIngestError) as exc_info:
            parse_frontmatter(bad_raw)
        assert exc_info.value.code == "invalid_candidate"
        assert exc_info.value.exit_code == 1


def test_cli_server_command_remainder_and_subcommand_flags(tmp_path: Path) -> None:
    cdir = str(tmp_path / "candidates")
    notes_a = str(tmp_path / "notes_a")
    notes_b = str(tmp_path / "notes_b")

    # I6: --server-command at end consumes all remaining argv verbatim (REMAINDER),
    # including flags whose names collide with `add` options and spaced paths.
    ns1 = parse_args(
        [
            "add",
            "doc.pdf",
            "--candidates-dir",
            cdir,
            "--notes-root",
            notes_a,
            "--notes-root",
            notes_b,
            "--privacy",
            "shared",
            "--ocr-engine",
            "mineru",
            "--ocr-lang",
            "ch",
            "--server-command",
            "python3",
            "-m",
            "ocr_srv",
            "--title",
            "server-arg-not-add-title",
            "--force",
            "path with spaces/script.py",
        ]
    )
    assert ns1.source == Path("doc.pdf")
    assert ns1.candidates_dir == Path(cdir)
    assert ns1.notes_roots == [Path(notes_a), Path(notes_b)]
    assert ns1.privacy == "shared"
    assert ns1.title is None
    assert ns1.force is False
    assert ns1.ocr_engine == "mineru"
    assert ns1.ocr_lang == "ch"
    assert ns1.server_command == (
        "python3",
        "-m",
        "ocr_srv",
        "--title",
        "server-arg-not-add-title",
        "--force",
        "path with spaces/script.py",
    )

    # Single token with spaces is NOT shlex.split
    ns_single = parse_args(
        [
            "add",
            "doc.pdf",
            "--candidates-dir",
            cdir,
            "--server-command",
            "/path/with spaces/ocr-bin",
        ]
    )
    assert ns_single.server_command == ("/path/with spaces/ocr-bin",)

    # Also verify list/approve/reject CLI parser flags match O2 spec
    ns_list = parse_args(["list", "--candidates-dir", cdir, "--notes-root", notes_a, "--json"])
    assert ns_list.command == "list"
    assert ns_list.candidates_dir == Path(cdir)
    assert ns_list.notes_roots == [Path(notes_a)]
    assert ns_list.as_json is True

    ns_approve = parse_args(
        [
            "approve",
            "0123456789abcdef",
            "--candidates-dir",
            cdir,
            "--notes-root",
            str(tmp_path / "notes"),
            "--vault",
            str(tmp_path / "vault"),
            "--dest",
            "inbox",
            "--allow-supersede",
        ]
    )
    assert ns_approve.command == "approve"
    assert ns_approve.dest == "inbox"
    assert ns_approve.vault == tmp_path / "vault"
    assert ns_approve.notes_root == tmp_path / "notes"
    assert ns_approve.allow_supersede is True

    ns_reject = parse_args(
        ["reject", "0123456789abcdef", "--candidates-dir", cdir, "--notes-root", notes_a]
    )
    assert ns_reject.command == "reject"
    assert ns_reject.candidate_id == "0123456789abcdef"
    assert ns_reject.notes_roots == [Path(notes_a)]

    # Empty --server-command or blank executable rejected with invalid_config (exit 2),
    # while empty/whitespace trailing arguments (e.g., --text "" or --text "   \t\n")
    # MUST be preserved verbatim!
    ns_empty_arg = parse_args(
        [
            "add",
            "doc.pdf",
            "--candidates-dir",
            cdir,
            "--server-command",
            "python3",
            "-m",
            "memfw_adapter_ocr_ingest.fake",
            "--text",
            "",
            "--extra",
            "   \t\n",
        ]
    )
    assert ns_empty_arg.server_command == (
        "python3",
        "-m",
        "memfw_adapter_ocr_ingest.fake",
        "--text",
        "",
        "--extra",
        "   \t\n",
    )
    cfg_empty_arg = IngestConfig(
        candidates_dir=tmp_path / "c",
        server_command=ns_empty_arg.server_command,
    )
    assert cfg_empty_arg.server_command == ns_empty_arg.server_command

    for bad_argv in (
        ["add", "doc.pdf", "--candidates-dir", cdir, "--server-command"],
        ["add", "doc.pdf", "--candidates-dir", cdir, "--server-command", "   "],
        ["add", "doc.pdf", "--candidates-dir", cdir, "--server-command", "python3", "bad\x00arg"],
    ):
        with pytest.raises(OcrIngestError) as exc_info:
            parse_args(bad_argv)
        assert exc_info.value.code == "invalid_config"
        assert exc_info.value.exit_code == 2

    # Decision 2: queue_overlaps_notes helper checks equal, child, parent, and symlink
    notes_root = tmp_path / "real_notes"
    notes_root.mkdir()
    outside_q = tmp_path / "outside_queue"
    outside_q.mkdir()
    check_queue_not_overlapping_notes(outside_q, (notes_root,))

    sym_inside = tmp_path / "sym_to_notes_queue"
    sym_inside.symlink_to(notes_root / "queue")
    for overlapping in (notes_root, notes_root / "queue", tmp_path, sym_inside):
        with pytest.raises(OcrIngestError) as exc_ov:
            check_queue_not_overlapping_notes(overlapping, (notes_root,))
        assert exc_ov.value.code == "queue_overlaps_notes"
        assert exc_ov.value.exit_code == 1


def test_approve_and_reject_are_not_exposed_as_mcp_tools() -> None:
    """Decision 2: approve and reject are CLI-only and never exposed as MCP tools."""

    from memfw_adapter_ocr_ingest import fake as fake_mod

    tool_names = {tool["name"] for tool in fake_mod._OCR_TOOLS}
    assert "approve" not in tool_names
    assert "reject" not in tool_names

    pyproject = tomllib.loads((PKG_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "memfw-ocr-ingest" in pyproject["project"]["scripts"]
    assert "mcp" not in pyproject["project"].get("entry-points", {})


def test_cli_error_plain_text_format(capsys: pytest.CaptureFixture[str]) -> None:
    rc_bad = main(["add", "doc.pdf", "--candidates-dir", "/tmp/c", "--server-command"])
    captured_bad = capsys.readouterr()
    assert rc_bad == 2
    assert captured_bad.out == ""
    assert captured_bad.err == "error: invalid_config\n"
