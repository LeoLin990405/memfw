"""Regression tests for OKF import bundle_key vs write-gate gitleaks generic-api-key."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.history.redact import make_mature_secret_scanner, redact_mature
from memfw.meta import MetaWriteGateHook, SourceContext
from memfw.okf import export_okf
from memfw.okf.importer import (
    BUNDLE_KEY_PREFIX,
    OkfImportError,
    format_bundle_key,
    import_okf,
    normalize_bundle_key,
)
from memfw.storage.candidate_files import read_candidate
from memfw.storage.candidate_staging import candidate_document

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
# Deterministic bundle_id whose raw 16-hex sha256 prefix ('dc8363e7584b9f0d')
# triggers gitleaks generic-api-key when formatted as `bundle_key=<hex16>`.
REPRO_BUNDLE_ID = "okf-repro-22"
REPRO_RAW_HEX16 = hashlib.sha256(f"bundle_id:{REPRO_BUNDLE_ID}".encode()).hexdigest()[:16]
REPRO_CANONICAL_KEY = f"{BUNDLE_KEY_PREFIX}{REPRO_RAW_HEX16[:8]}:{REPRO_RAW_HEX16[8:]}"


def _make_bundle_with_id(tmp_path: Path, bundle_id: str, *, body: str = "Clean note.") -> Path:
    src = Repository(tmp_path / "src")
    src.init()
    src.add(title="OKF Note", body=body, tags=["k:okf"], source="manual")
    bundle = tmp_path / "bundle"
    export_okf(src.root, bundle)
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["bundle_id"] = bundle_id
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return bundle


def test_deterministic_high_entropy_bundle_id_does_not_trigger_generic_api_key(
    tmp_path: Path,
) -> None:
    # First prove the test fixture genuinely exercises the triggering raw 16-hex digest.
    scanner = make_mature_secret_scanner()
    assert "generic-api-key" in scanner(f"bundle_key={REPRO_RAW_HEX16}")

    bundle = _make_bundle_with_id(tmp_path, REPRO_BUNDLE_ID)
    vault = Repository(tmp_path / "vault")
    vault.init()

    # Use default mature gitleaks scanner in enforce mode (unmodified write gate).
    hook = MetaWriteGateHook(
        vault.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="claude", source_session="sess-okf"),
        now=NOW,
    )
    res = import_okf(bundle, vault.root, dry_run=False, write_gate_hook=hook)
    assert res.counts == {"staged": 1}
    cand_path = res.items[0].candidate
    assert cand_path is not None
    staged = read_candidate(cand_path)
    bundle_key = staged.frontmatter["okf_import"]["bundle_key"]
    assert bundle_key == REPRO_CANONICAL_KEY


def test_quarantine_routing_with_repro_high_entropy_bundle_id(tmp_path: Path) -> None:
    bundle = _make_bundle_with_id(tmp_path, REPRO_BUNDLE_ID, body="Clean quarantine body.")
    vault = Repository(tmp_path / "vault")
    vault.init()

    q_hook = MetaWriteGateHook(
        vault.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="unknown"),
        now=NOW,
    )
    res = import_okf(bundle, vault.root, dry_run=False, write_gate_hook=q_hook)
    assert res.items[0].status == "quarantined"
    cand_path = res.items[0].candidate
    assert cand_path is not None
    assert "_candidates/quarantine/" in cand_path
    staged = read_candidate(cand_path)
    assert staged.frontmatter["okf_import"]["bundle_key"] == REPRO_CANONICAL_KEY


def test_real_secret_in_okf_bundle_is_still_rejected_by_write_gate(tmp_path: Path) -> None:
    # Write gate and gitleaks generic-api-key must remain fully enforced on real secrets.
    bundle = _make_bundle_with_id(
        tmp_path,
        REPRO_BUNDLE_ID,
        body=f"Config note: service_key = {REPRO_RAW_HEX16}",
    )
    vault = Repository(tmp_path / "vault")
    vault.init()

    hook = MetaWriteGateHook(
        vault.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="claude", source_session="sess-secret"),
        now=NOW,
    )
    with pytest.raises(OkfImportError) as exc_info:
        import_okf(bundle, vault.root, dry_run=False, write_gate_hook=hook)
    assert any("generic-api-key" in err for err in exc_info.value.errors), exc_info.value.errors
    assert not any((vault.root / "_candidates" / "remember").glob("*.md"))


def test_format_bundle_key_never_triggers_scanner_across_all_contexts() -> None:
    scanner = make_mature_secret_scanner()
    raw_hits = 0
    for i in range(500):
        bid = f"bundle_id:batch-seed-{i}"
        raw_hex = hashlib.sha256(bid.encode()).hexdigest()[:16]
        if "generic-api-key" in scanner(f"bundle_key={raw_hex}"):
            raw_hits += 1
        key = format_bundle_key(bid)
        assert key == f"{BUNDLE_KEY_PREFIX}{raw_hex[:8]}:{raw_hex[8:]}"
        for text in (
            f"bundle_key: {key}",
            f"bundle_key={key}",
            f'bundle_key: "{key}"',
            f'"bundle_key": "{key}"',
            f"bundle_key {key}",
            f"--bundle-key {key}",
            f"key for {key}",
            key,
        ):
            assert scanner(text) == [], f"unexpected match for {text!r}"

    # Verify full rendered candidate document and mobile-like digits are untouched too.
    rendered = candidate_document(
        title="Rendered check",
        text="Clean body.",
        proposal_id="okf-" + "0" * 32,
        tenant="",
        tags=["k:okf"],
        related=[],
        suggestions=[],
        source="okf:bundle",
        extra={"okf_import": {"bundle": "bundle", "bundle_key": REPRO_CANONICAL_KEY}},
    )
    assert scanner(rendered) == []
    phone_like_key = "okf:13800138:000abcde"
    assert redact_mature(phone_like_key) == phone_like_key
    assert raw_hits >= 10


def test_normalize_bundle_key_accepts_legacy_hex_and_canonical_and_rejects_invalid() -> None:
    assert normalize_bundle_key(REPRO_RAW_HEX16) == REPRO_CANONICAL_KEY
    assert normalize_bundle_key(REPRO_RAW_HEX16.upper()) == REPRO_CANONICAL_KEY
    assert normalize_bundle_key(f"  {REPRO_RAW_HEX16}  ") == REPRO_CANONICAL_KEY
    assert normalize_bundle_key(REPRO_CANONICAL_KEY) == REPRO_CANONICAL_KEY
    assert normalize_bundle_key(REPRO_CANONICAL_KEY.upper()) == REPRO_CANONICAL_KEY
    assert normalize_bundle_key(f" {REPRO_CANONICAL_KEY} ") == REPRO_CANONICAL_KEY

    bad_inputs: list[Any] = [
        None,
        1234567890123456,
        True,
        False,
        b"okf:dc8363e7:584b9f0d",
        "",
        "   ",
        "okf:",
        "okf:short",
        f"okf:{REPRO_RAW_HEX16}",
        f"okf:okf:{REPRO_RAW_HEX16[:8]}:{REPRO_RAW_HEX16[8:]}",
        f"okf: {REPRO_RAW_HEX16[:8]}:{REPRO_RAW_HEX16[8:]}",
        "okf:" + "z" * 8 + ":" + "a" * 8,
        f"other:{REPRO_RAW_HEX16[:8]}:{REPRO_RAW_HEX16[8:]}",
        REPRO_RAW_HEX16 + "0",
        "okf-" + REPRO_RAW_HEX16,
        REPRO_CANONICAL_KEY + "\n",
        "\n" + REPRO_CANONICAL_KEY + "\r\n",
        REPRO_CANONICAL_KEY + "\t",
        REPRO_CANONICAL_KEY + "\x00",
        f"o\u212af:{REPRO_RAW_HEX16[:8]}:{REPRO_RAW_HEX16[8:]}",
        "okf:０１２３４５６７:89abcdef",
    ]
    for bad in bad_inputs:
        with pytest.raises(ValueError):
            normalize_bundle_key(bad)


def test_legacy_bare_hex_bundle_key_candidate_remains_readable_deduplicated_and_applicable(
    tmp_path: Path,
) -> None:
    bundle = _make_bundle_with_id(tmp_path, REPRO_BUNDLE_ID, body="Legacy compatible note.")
    vault = Repository(tmp_path / "vault")
    vault.init()

    hook = MetaWriteGateHook(
        vault.root,
        mode="enforce",
        context=SourceContext(actor="agent", source_app="claude", source_session="sess-legacy"),
        now=NOW,
    )
    first = import_okf(bundle, vault.root, dry_run=False, write_gate_hook=hook)
    assert first.counts == {"staged": 1}
    cand_path = Path(str(first.items[0].candidate))

    # Rewrite staged frontmatter's bundle_key to the legacy bare 16-hex format.
    raw_text = cand_path.read_text(encoding="utf-8")
    assert REPRO_CANONICAL_KEY in raw_text
    legacy_text = raw_text.replace(REPRO_CANONICAL_KEY, REPRO_RAW_HEX16)
    cand_path.write_text(legacy_text, encoding="utf-8")

    # 1. Reading the legacy staged candidate still works and normalizes identically.
    staged = read_candidate(cand_path)
    assert staged.frontmatter["okf_import"]["bundle_key"] == REPRO_RAW_HEX16
    assert normalize_bundle_key(staged.frontmatter["okf_import"]["bundle_key"]) == (
        REPRO_CANONICAL_KEY
    )

    # 2. Re-importing under enforce write gate deduplicates cleanly against the legacy staged file.
    second = import_okf(bundle, vault.root, dry_run=False, write_gate_hook=hook)
    assert second.counts == {"already_staged": 1}

    # 3. Applying the legacy candidate via CLI writes the memory cleanly to the vault.
    applied = CliRunner().invoke(
        app, ["candidate-apply", str(cand_path), "--root", str(vault.root), "--apply"]
    )
    assert applied.exit_code == 0, applied.output
    docs = vault.list()
    assert len(docs) == 1
    assert docs[0].body.strip() == "Legacy compatible note."
