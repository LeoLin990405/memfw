"""Tests for memfw-adapter-ocr-ingest D4: ``list`` and ``reject`` commands."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
    LEDGER_FILENAME,
    LOCK_FILENAME,
    OcrIngestError,
    latest_approved_for_source,
    main,
    read_ledger,
)
from memfw_adapter_ocr_ingest.listing import LIST_ITEM_KEYS, list_candidates  # noqa: E402
from memfw_adapter_ocr_ingest.reject import TRASH_DIRNAME, reject_candidate  # noqa: E402


def _write_candidate(
    candidates_dir: Path,
    candidate_id: str,
    *,
    title: str,
    engine: str = "fake-ocr",
    pages: int = 3,
    quality: str = "ok",
    privacy: str = "local-private",
    created_at: str = "2026-01-01T00:00:00Z",
    source_sha256: str = "a" * 64,
    body_text: str = "SENSITIVE_BODY_MARKER_DO_NOT_LEAK",
    write_json: bool = True,
    omit_json_sha: bool = False,
) -> tuple[bytes, bytes]:
    """Create a synthetic candidate directory with ``candidate.json`` and ``note.md``."""

    candidates_dir.mkdir(parents=True, exist_ok=True)
    cand_dir = candidates_dir / candidate_id
    cand_dir.mkdir(mode=0o700)

    meta: dict[str, Any] = {
        "id": candidate_id,
        "title": title,
        "engine": engine,
        "pages": pages,
        "quality": quality,
        "privacy": privacy,
        "created_at": created_at,
        "extra_ignored_field": "should-not-appear-in-list",
    }
    if not omit_json_sha:
        meta["source_sha256"] = source_sha256

    json_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if write_json:
        (cand_dir / "candidate.json").write_bytes(json_bytes)

    note_text = (
        "---\n"
        f"title: {title}\n"
        f"privacy: {privacy}\n"
        f"source_sha256: {source_sha256}\n"
        f"created_at: {created_at}\n"
        "---\n"
        f"\n{body_text}\n"
    )
    note_bytes = note_text.encode("utf-8")
    (cand_dir / "note.md").write_bytes(note_bytes)
    return json_bytes, note_bytes


def test_list_json_orders_low_before_ok_and_omits_body(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "candidates"
    body_a = "SECRET_BODY_ALPHA_98765"
    body_b = "SECRET_BODY_BETA_12345"

    # Candidate A is ok & older; Candidate B is low & newer -> B MUST come before A.
    _write_candidate(
        cdir,
        "aaaaaaaaaaaaaaaa",
        title="Older Ok Note",
        engine="engine-a",
        pages=10,
        quality="ok",
        privacy="shared",
        created_at="2026-01-01T08:00:00Z",
        body_text=body_a,
    )
    _write_candidate(
        cdir,
        "bbbbbbbbbbbbbbbb",
        title="Newer Low Note",
        engine="engine-b",
        pages=2,
        quality="low",
        privacy="local-private",
        created_at="2026-01-05T12:30:00Z",
        body_text=body_b,
    )

    rc = main(["list", "--candidates-dir", str(cdir), "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    assert body_a not in captured.out
    assert body_b not in captured.out
    assert "extra_ignored_field" not in captured.out

    items = json.loads(captured.out)
    assert [item["id"] for item in items] == ["bbbbbbbbbbbbbbbb", "aaaaaaaaaaaaaaaa"]
    for item in items:
        assert tuple(item.keys()) == LIST_ITEM_KEYS
        assert set(item.keys()) == {
            "id",
            "title",
            "engine",
            "pages",
            "quality",
            "privacy",
            "created_at",
        }
    assert items[0]["quality"] == "low"
    assert items[0]["pages"] == 2
    assert items[1]["quality"] == "ok"
    assert items[1]["privacy"] == "shared"


def test_list_orders_within_quality_buckets_and_tiebreaks_by_id(tmp_path: Path) -> None:
    cdir = tmp_path / "candidates"
    _write_candidate(
        cdir,
        "0000000000000004",
        title="Ok Later",
        quality="ok",
        created_at="2026-02-02T00:00:00Z",
    )
    _write_candidate(
        cdir,
        "0000000000000003",
        title="Ok Earlier",
        quality="ok",
        created_at="2026-02-01T00:00:00Z",
    )
    _write_candidate(
        cdir,
        "0000000000000002",
        title="Low Tie Second",
        quality="low",
        created_at="2026-03-01T00:00:00Z",
    )
    _write_candidate(
        cdir,
        "0000000000000001",
        title="Low Tie First",
        quality="low",
        created_at="2026-03-01T00:00:00Z",
    )
    _write_candidate(
        cdir,
        "0000000000000000",
        title="Low Earliest",
        quality="low",
        created_at="2026-02-15T00:00:00Z",
    )

    items = list_candidates(cdir)
    assert [item["id"] for item in items] == [
        "0000000000000000",
        "0000000000000001",
        "0000000000000002",
        "0000000000000003",
        "0000000000000004",
    ]


def test_list_ignores_auxiliary_entries_and_handles_missing_dir(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "does-not-exist"
    assert list_candidates(missing) == []

    rc = main(["list", "--candidates-dir", str(missing), "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out) == []

    rc_text = main(["list", "--candidates-dir", str(missing)])
    captured_text = capsys.readouterr()
    assert rc_text == 0
    assert captured_text.out == ""

    cdir = tmp_path / "candidates"
    _write_candidate(
        cdir,
        "0123456789abcdef",
        title="Valid Candidate",
        quality="ok",
        created_at="2026-01-10T00:00:00Z",
    )
    # Auxiliary files & directories that must be ignored
    (cdir / TRASH_DIRNAME).mkdir()
    (cdir / TRASH_DIRNAME / "fedcba9876543210-20260110T000000Z").mkdir()
    (cdir / ".tmp-staging-123").mkdir()
    (cdir / LEDGER_FILENAME).write_text('{"event":"rejected"}\n', encoding="utf-8")
    (cdir / LOCK_FILENAME).write_text("", encoding="utf-8")
    (cdir / "not-a-hex-id").mkdir()
    (cdir / "stray-file.txt").write_text("ignored", encoding="utf-8")
    # Symlink to an external directory with a valid-looking candidate id must be skipped
    external = tmp_path / "external_dir"
    external.mkdir()
    os.symlink(external, cdir / "1111111111111111")

    items = list_candidates(cdir)
    assert [item["id"] for item in items] == ["0123456789abcdef"]


def test_list_text_mode_never_prints_note_body(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "candidates"
    secret_body = "UNIQUE_BODY_CONTENT_NEVER_VISIBLE_IN_LIST"
    _write_candidate(
        cdir,
        "abcdef0123456789",
        title="Sample Report",
        engine="ocr-v1",
        pages=7,
        quality="low",
        privacy="public",
        created_at="2026-04-01T10:20:30Z",
        body_text=secret_body,
    )

    rc = main(["list", "--candidates-dir", str(cdir)])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    assert "abcdef0123456789" in captured.out
    assert "low" in captured.out
    assert "Sample Report" in captured.out
    assert secret_body not in captured.out


def test_list_fail_closed_on_symlink_or_non_dir_and_config_loading(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_dir = tmp_path / "real_candidates"
    real_dir.mkdir()
    link_dir = tmp_path / "link_candidates"
    os.symlink(real_dir, link_dir)

    rc = main(["list", "--candidates-dir", str(link_dir), "--json"])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.err == "error: invalid_config\n"

    file_as_dir = tmp_path / "not_a_dir"
    file_as_dir.write_text("x", encoding="utf-8")
    with pytest.raises(OcrIngestError) as exc_info:
        list_candidates(file_as_dir)
    assert exc_info.value.code == "invalid_config"
    assert exc_info.value.exit_code == 2

    # Missing both --candidates-dir and --config fails closed
    rc_missing = main(["list", "--json"])
    captured_missing = capsys.readouterr()
    assert rc_missing == 2
    assert captured_missing.err == "error: invalid_config\n"

    # Config file resolution works
    _write_candidate(real_dir, "2222222222222222", title="Via Config")
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(f"candidates_dir: {real_dir}\n", encoding="utf-8")
    rc_cfg = main(["list", "--config", str(cfg_file), "--json"])
    captured_cfg = capsys.readouterr()
    assert rc_cfg == 0
    assert [item["id"] for item in json.loads(captured_cfg.out)] == ["2222222222222222"]

    # Symlinked candidate.json inside a candidate dir fails closed (exit 1)
    tampered = real_dir / "3333333333333333"
    tampered.mkdir()
    target_json = tmp_path / "outside.json"
    target_json.write_text("{}", encoding="utf-8")
    os.symlink(target_json, tampered / "candidate.json")
    with pytest.raises(OcrIngestError) as exc_tampered:
        list_candidates(real_dir)
    assert exc_tampered.value.code == "invalid_candidate"
    assert exc_tampered.value.exit_code == 1


def test_t6_q1_symlink_candidates_root_is_invalid_config_and_not_followed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T6-Q1: a symlink --candidates-dir is invalid_config exit 2 and is not followed."""

    real_dir = tmp_path / "real-queue"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "queue-link"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    notes = tmp_path / "notes"
    notes.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4 t6q1\n")
    sentinel = tmp_path / "server-started"
    cid = "0123456789abcdef"
    before = sorted(path.name for path in real_dir.iterdir())
    marker = f"open({str(sentinel)!r}, 'w').write('started')"
    commands = [
        ["list", "--candidates-dir", str(link_dir), "--json"],
        ["reject", cid, "--candidates-dir", str(link_dir)],
        [
            "approve",
            cid,
            "--candidates-dir",
            str(link_dir),
            "--notes-root",
            str(notes),
            "--vault",
            str(vault),
            "--dest",
            "inbox",
        ],
        [
            "add",
            str(source),
            "--candidates-dir",
            str(link_dir),
            "--server-command",
            sys.executable,
            "-c",
            marker,
        ],
    ]
    for argv in commands:
        rc = main(argv)
        captured = capsys.readouterr()
        assert rc == 2, argv
        assert captured.out == "", argv
        assert captured.err == "error: invalid_config\n", (argv[0], captured.err)
    assert not sentinel.exists()
    assert sorted(path.name for path in real_dir.iterdir()) == before
    assert link_dir.is_symlink()


def test_reject_moves_intact_to_trash_updates_ledger_and_allows_readd(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "candidates"
    cid = "0123456789abcdef"
    source_sha = "b" * 64
    orig_json, orig_note = _write_candidate(
        cdir,
        cid,
        title="Draft Scan",
        source_sha256=source_sha,
        body_text="FULL_NOTE_BODY_PRESERVED_IN_TRASH",
    )

    rc = main(["reject", cid, "--candidates-dir", str(cdir)])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""

    payload = json.loads(captured.out)
    assert payload["status"] == "rejected"
    assert payload["id"] == cid
    trash_dir_rel = payload["trash_dir"]
    assert re.fullmatch(rf"_trash/{cid}-\d{{8}}T\d{{6}}Z", trash_dir_rel)
    assert not trash_dir_rel.startswith("/")
    assert str(tmp_path) not in captured.out

    # Original candidate dir is gone from pending list
    assert not (cdir / cid).exists()
    assert list_candidates(cdir) == []

    # _trash exists with 0700 mode and candidate files are preserved byte-for-byte
    trash_root = cdir / TRASH_DIRNAME
    assert stat.S_IMODE(os.lstat(trash_root).st_mode) == CANDIDATE_DIR_MODE
    trashed = cdir / trash_dir_rel
    assert trashed.is_dir()
    assert (trashed / "candidate.json").read_bytes() == orig_json
    assert (trashed / "note.md").read_bytes() == orig_note

    # Ledger contains rejected record with no absolute paths
    ledger_raw = (cdir / LEDGER_FILENAME).read_text(encoding="utf-8")
    assert str(tmp_path) not in ledger_raw
    records = read_ledger(cdir)
    assert len(records) == 1
    rec = records[0]
    assert rec["event"] == "rejected"
    assert rec["id"] == cid
    assert rec["source_sha256"] == source_sha
    assert rec["trash_dir"] == trash_dir_rel
    assert not str(rec["trash_dir"]).startswith("/")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", rec["at"])

    # Rejected source is NOT considered approved -> may be added again later
    assert latest_approved_for_source(records, source_sha) is None


def test_reject_falls_back_to_note_frontmatter_for_source_sha256(tmp_path: Path) -> None:
    cdir = tmp_path / "candidates"
    cid = "fedcba9876543210"
    source_sha = "c" * 64
    _, orig_note = _write_candidate(
        cdir,
        cid,
        title="No Json Sha",
        source_sha256=source_sha,
        write_json=False,
    )

    result = reject_candidate(cdir, cid)
    assert result["status"] == "rejected"
    assert result["trash_dir"].startswith("_trash/")
    assert (cdir / result["trash_dir"] / "note.md").read_bytes() == orig_note

    records = read_ledger(cdir)
    assert len(records) == 1
    assert records[0]["source_sha256"] == source_sha

    # Also works when candidate.json exists but omits source_sha256, via --config YAML
    cid2 = "7777777777777777"
    source_sha2 = "d" * 64
    _write_candidate(
        cdir,
        cid2,
        title="Omitted Json Sha",
        source_sha256=source_sha2,
        omit_json_sha=True,
    )
    cfg_file = tmp_path / "reject_cfg.yaml"
    cfg_file.write_text(f"candidates_dir: {cdir}\n", encoding="utf-8")
    assert main(["reject", cid2, "--config", str(cfg_file)]) == 0
    records_after = read_ledger(cdir)
    assert len(records_after) == 2
    assert records_after[1]["id"] == cid2
    assert records_after[1]["source_sha256"] == source_sha2


def test_reject_error_cases_and_symlink_protection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "candidates"
    cdir.mkdir()

    # Missing candidate -> not_found (exit 1), no lock file created
    rc_missing = main(["reject", "0123456789abcdef", "--candidates-dir", str(cdir)])
    captured_missing = capsys.readouterr()
    assert rc_missing == 1
    assert captured_missing.err == "error: not_found\n"
    assert not (cdir / LOCK_FILENAME).exists()

    # Missing candidates_dir -> not_found (exit 1), does not create dir
    nonexistent_dir = tmp_path / "never_created"
    with pytest.raises(OcrIngestError) as exc_nonexistent:
        reject_candidate(nonexistent_dir, "0123456789abcdef")
    assert exc_nonexistent.value.code == "not_found"
    assert exc_nonexistent.value.exit_code == 1
    assert not nonexistent_dir.exists()

    # Invalid candidate id -> invalid_id (exit 2), no lock file created
    for bad_id in ("../escape", "0123", "0123456789ABCDEF", "a/b", "", "_trash", ".."):
        rc_bad = main(["reject", bad_id, "--candidates-dir", str(cdir)])
        captured_bad = capsys.readouterr()
        assert rc_bad == 2
        assert captured_bad.err == "error: invalid_id\n"
    assert not (cdir / LOCK_FILENAME).exists()

    # Symlinked candidate dir -> unsafe_candidate (exit 1), no lock file created
    external = tmp_path / "external_cand"
    external.mkdir()
    os.symlink(external, cdir / "4444444444444444")
    with pytest.raises(OcrIngestError) as exc_sym_cand:
        reject_candidate(cdir, "4444444444444444")
    assert exc_sym_cand.value.code == "unsafe_candidate"
    assert exc_sym_cand.value.exit_code == 1
    assert external.is_dir()
    assert not (cdir / LOCK_FILENAME).exists()

    # Symlinked _trash -> fails closed (invalid_config, exit 2), candidate untouched, no lock
    cid = "5555555555555555"
    orig_json, orig_note = _write_candidate(cdir, cid, title="Protected Candidate")
    outside_trash = tmp_path / "outside_trash"
    outside_trash.mkdir()
    os.symlink(outside_trash, cdir / TRASH_DIRNAME)

    with pytest.raises(OcrIngestError) as exc_sym_trash:
        reject_candidate(cdir, cid)
    assert exc_sym_trash.value.code == "invalid_config"
    assert exc_sym_trash.value.exit_code == 2
    assert (cdir / cid / "candidate.json").read_bytes() == orig_json
    assert (cdir / cid / "note.md").read_bytes() == orig_note
    assert list(outside_trash.iterdir()) == []
    assert not (cdir / LOCK_FILENAME).exists()


def test_reject_rapid_collision_suffixes_without_overwriting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import memfw_adapter_ocr_ingest.reject as reject_mod

    fixed_dt = datetime(2026, 12, 3, 6, 15, 0, tzinfo=UTC)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _FixedDateTime:
            return cls(
                fixed_dt.year,
                fixed_dt.month,
                fixed_dt.day,
                fixed_dt.hour,
                fixed_dt.minute,
                fixed_dt.second,
                tzinfo=tz or UTC,
            )

    monkeypatch.setattr(reject_mod, "datetime", _FixedDateTime)

    cdir = tmp_path / "candidates"
    cid = "6666666666666666"

    _, note_1 = _write_candidate(cdir, cid, title="First Copy", body_text="BODY_ONE")
    res_1 = reject_candidate(cdir, cid)
    assert res_1["trash_dir"] == f"_trash/{cid}-20261203T061500Z"

    _, note_2 = _write_candidate(cdir, cid, title="Second Copy", body_text="BODY_TWO")
    res_2 = reject_candidate(cdir, cid)
    assert res_2["trash_dir"] == f"_trash/{cid}-20261203T061500Z-2"

    _, note_3 = _write_candidate(cdir, cid, title="Third Copy", body_text="BODY_THREE")
    res_3 = reject_candidate(cdir, cid)
    assert res_3["trash_dir"] == f"_trash/{cid}-20261203T061500Z-3"

    assert (cdir / res_1["trash_dir"] / "note.md").read_bytes() == note_1
    assert (cdir / res_2["trash_dir"] / "note.md").read_bytes() == note_2
    assert (cdir / res_3["trash_dir"] / "note.md").read_bytes() == note_3

    records = read_ledger(cdir)
    assert len(records) == 3
    assert [r["trash_dir"] for r in records] == [
        res_1["trash_dir"],
        res_2["trash_dir"],
        res_3["trash_dir"],
    ]


def test_reject_two_phase_commit_point_recovery_and_testing_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cdir = tmp_path / "candidates"
    cid_a = "aaaa1111bbbb2222"
    cid_b = "cccc3333dddd4444"
    cid_c = "eeee5555ffff6666"
    _, note_a = _write_candidate(cdir, cid_a, title="Note A", source_sha256="1" * 64)
    _, note_b = _write_candidate(cdir, cid_b, title="Note B", source_sha256="2" * 64)
    _, note_c = _write_candidate(cdir, cid_c, title="Note C", source_sha256="3" * 64)

    # Without MEMFW_TESTING=1, failpoint env var MUST be ignored.
    monkeypatch.delenv("MEMFW_TESTING", raising=False)
    monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_REJECT", "before_ledger")
    rc_ignored = main(["reject", cid_c, "--candidates-dir", str(cdir)])
    assert rc_ignored == 0
    res_c = json.loads(capsys.readouterr().out)
    assert (cdir / res_c["trash_dir"] / "note.md").read_bytes() == note_c

    # Reject A fails after_ledger (ledger committed, pending dir not renamed yet).
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_REJECT", "after_ledger")
    rc_a = main(["reject", cid_a, "--candidates-dir", str(cdir)])
    captured_a = capsys.readouterr()
    assert rc_a == 1
    assert captured_a.out == ""
    assert captured_a.err == "error: internal_error\n"
    assert not (cdir / cid_a).exists()
    pending_a = [p.name for p in (cdir / TRASH_DIRNAME).iterdir() if p.name.startswith(".pending-")]
    assert len(pending_a) == 1 and cid_a in pending_a[0]

    # Reject B fails before_ledger (moved to pending dir, no ledger record).
    monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_REJECT", "before_ledger")
    rc_b = main(["reject", cid_b, "--candidates-dir", str(cdir)])
    captured_b = capsys.readouterr()
    assert rc_b == 1
    assert captured_b.out == ""
    assert captured_b.err == "error: internal_error\n"
    assert not (cdir / cid_b).exists()

    # Clear failpoint; running reject on a fourth candidate D (or re-running reject) recovers all!
    cid_d = "1111222233334444"
    _, note_d = _write_candidate(cdir, cid_d, title="Note D", source_sha256="4" * 64)
    monkeypatch.delenv("MEMFW_TEST_FAIL_OCR_REJECT", raising=False)
    rc_recover = main(["reject", cid_d, "--candidates-dir", str(cdir)])
    captured_recover = capsys.readouterr()
    assert rc_recover == 0
    assert captured_recover.err == ""
    recovered_d = json.loads(captured_recover.out)
    assert recovered_d["id"] == cid_d
    assert (cdir / recovered_d["trash_dir"] / "note.md").read_bytes() == note_d

    # No .pending-* left in _trash
    leftover = [p.name for p in (cdir / TRASH_DIRNAME).iterdir() if p.name.startswith(".pending-")]
    assert leftover == []

    # A is finalized in _trash matching its ledger record
    records = read_ledger(cdir)
    rec_a = [r for r in records if r.get("id") == cid_a and r.get("event") == "rejected"]
    assert len(rec_a) == 1
    assert (cdir / rec_a[0]["trash_dir"] / "note.md").read_bytes() == note_a

    # B is back in <candidates-dir>/<cid_b> byte-identical, with no rejected ledger entry
    assert (cdir / cid_b / "note.md").read_bytes() == note_b
    assert not any(r.get("id") == cid_b and r.get("event") == "rejected" for r in records)

    # list --json lists B normally
    rc_list = main(["list", "--candidates-dir", str(cdir), "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in listed] == [cid_b]


def test_list_invalid_candidate_privacy_exits_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "candidates"
    _write_candidate(cdir, "1234567890abcdef", title="Bad Priv", privacy="secret")
    rc = main(["list", "--candidates-dir", str(cdir), "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err == "error: invalid_candidate\n"


def test_decision2_list_and_reject_check_queue_notes_overlap(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes_root = tmp_path / "notes"
    notes_root.mkdir()
    bad_queue = notes_root / "queue"
    bad_queue.mkdir()

    rc_list = main(
        ["list", "--candidates-dir", str(bad_queue), "--notes-root", str(notes_root), "--json"]
    )
    cap_list = capsys.readouterr()
    assert rc_list == 1
    assert cap_list.out == ""
    assert cap_list.err == "error: queue_overlaps_notes\n"

    rc_reject = main(
        [
            "reject",
            "0123456789abcdef",
            "--candidates-dir",
            str(bad_queue),
            "--notes-root",
            str(notes_root),
        ]
    )
    cap_reject = capsys.readouterr()
    assert rc_reject == 1
    assert cap_reject.out == ""
    assert cap_reject.err == "error: queue_overlaps_notes\n"
    assert not (bad_queue / LOCK_FILENAME).exists()


def test_reject_recovery_does_not_skip_newly_restaged_same_id(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery after after_ledger failure must not skip a newly re-staged same-ID candidate."""

    cdir = tmp_path / "candidates"
    cid = "9999aaaabbbbcccc"
    _, note_old = _write_candidate(cdir, cid, title="Old Copy", body_text="OLD_BODY")

    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_TEST_FAIL_OCR_REJECT", "after_ledger")
    assert main(["reject", cid, "--candidates-dir", str(cdir)]) == 1
    capsys.readouterr()

    # Re-stage same cid before recovery runs
    _, note_new = _write_candidate(cdir, cid, title="New Copy", body_text="NEW_BODY")
    monkeypatch.delenv("MEMFW_TEST_FAIL_OCR_REJECT", raising=False)

    rc = main(["reject", cid, "--candidates-dir", str(cdir)])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert not (cdir / cid).exists()
    assert (cdir / payload["trash_dir"] / "note.md").read_bytes() == note_new
    records = read_ledger(cdir)
    assert len(records) == 2
    assert (cdir / records[0]["trash_dir"] / "note.md").read_bytes() == note_old
    assert (cdir / records[1]["trash_dir"] / "note.md").read_bytes() == note_new
