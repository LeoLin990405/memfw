"""Slice A r8 regressions for M2, M3, M4, and M10."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

import memfw.projection as projection
from memfw.core.content_tombstone import TombstoneUnreadable, ensure_sidecar_append_safe
from memfw.core.repository import Repository

NOW = datetime(2026, 12, 11, tzinfo=UTC)


def test_r8_m2_export_failures_switch_gated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2: With privacy switch off, export-failures keeps per-item rows even with --skip-privacy."""

    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    cfg = repo.read_config()
    cfg["privacy"] = {"missing_default_unified": False}
    repo.configure(cfg)
    repo.add("Pub", "SYNTH_M2_PUB", memory_id="e-pub", tags=["fleet_path:memories/e-pub.md"])
    (repo.memories_dir / "e-broken.md").write_text("---\nbroken: [\n---\nbody\n", encoding="utf-8")

    meta = tmp_path / "meta.json"
    meta.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-11T00:00:00Z",
                "items": [
                    {"path": "memories/e-pub.md", "lifecycle": "active", "privacy": "public"}
                ],
            }
        ),
        encoding="utf-8",
    )
    res_off = projection.export_projection(
        vault,
        tmp_path / "out-off",
        lifecycle_source=meta,
        policy=projection.ProjectionPolicy(skip_privacy=("local-private",)),
        now=NOW,
    )
    lines_off = [
        json.loads(line)
        for line in Path(str(res_off["failures_path"])).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(item.get("id") == "e-broken" for item in lines_off)

    cfg["privacy"] = {"missing_default_unified": True}
    repo.configure(cfg)
    res_on = projection.export_projection(
        vault,
        tmp_path / "out-on",
        lifecycle_source=meta,
        policy=projection.ProjectionPolicy(skip_privacy=("local-private",)),
        now=NOW,
    )
    lines_on = [
        json.loads(line)
        for line in Path(str(res_on["failures_path"])).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all("id" not in item and "count" in item for item in lines_on)


def _stage_candidate_with_suggestions(
    vault: Path,
    name: str,
    body: str,
    suggestions: list[tuple[str, str]],
    *,
    related: list[str] | None = None,
) -> Path:
    cdir = vault / "_candidates" / "remember"
    cdir.mkdir(parents=True, exist_ok=True)
    path = cdir / f"{name}.md"
    lines = [
        "---",
        f"title: Follow-up {name}",
        f"proposal_id: prop-{name}",
        f"content_hash: sha256:{hashlib.sha256(body.encode('utf-8')).hexdigest()}",
        "suggestions:",
    ]
    for mid, title in suggestions:
        lines.extend([f"  - memory_id: {mid}", f"    title: {title}", "    score: 0.5"])
    if related:
        lines.append("related:")
        for rel_id in related:
            lines.append(f"  - {rel_id}")
    lines.extend(["---", "", body, ""])
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _run_cli(tmp_path: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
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
            "NO_COLOR": "1",
        }
    )
    return subprocess.run(
        [sys.executable, "-c", "from memfw.entrypoint import main; main()", *argv],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_r8_m3_and_m4_candidate_apply_suggestion_titles(tmp_path: Path) -> None:
    """M3: refusal keeps title when switch is off; M4: dry-run drops deleted title when on."""

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()

    del_title = "SYNTH_DEL_SUGG_TITLE"
    live_title = "SYNTH_LIVE_SUGG_TITLE"
    m_del = repo.add(del_title, "Victim synthetic body M34", memory_id="m-del").id
    m_live = repo.add(live_title, "Live synthetic body M34", memory_id="m-live").id

    cand_ok = _stage_candidate_with_suggestions(
        vault, "ok", "Fresh unrelated body M4", [(m_del, del_title), (m_live, live_title)]
    )
    cand_refuse = _stage_candidate_with_suggestions(
        vault,
        "refuse",
        "Fresh unrelated body M3",
        [(m_del, del_title), (m_live, live_title)],
        related=["00000000-0000-0000-0000-00000000dead"],
    )
    repo.delete(m_del)

    # Switch ON: M4 dry-run success must omit del_title and keep live_title.
    p_dry_on = _run_cli(tmp_path, ["candidate-apply", str(cand_ok), "-r", str(vault)])
    assert p_dry_on.returncode == 0, p_dry_on.stderr
    assert del_title not in p_dry_on.stdout
    assert live_title in p_dry_on.stdout

    # Switch OFF: M4 dry-run success and M3 refusal keep del_title (baseline parity).
    cfg = repo.read_config()
    cfg["write"] = {"tombstone_check": False}
    repo.configure(cfg)

    p_dry_off = _run_cli(tmp_path, ["candidate-apply", str(cand_ok), "-r", str(vault)])
    assert p_dry_off.returncode == 0, p_dry_off.stderr
    assert del_title in p_dry_off.stdout

    p_ref_off = _run_cli(
        tmp_path, ["candidate-apply", str(cand_refuse), "-r", str(vault), "--apply"]
    )
    assert p_ref_off.returncode == 1, p_ref_off.stderr
    payload = json.loads(p_ref_off.stdout)
    assert payload["error"] == "related_not_found"
    assert payload["suggestions"][0]["title"] == del_title


def test_r8_m10_sidecar_rejects_hardlink(tmp_path: Path) -> None:
    """M10: hardlinked .memfw/content-tombstones.jsonl must fail closed without writing outside."""

    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    repo.add("Victim", "SYNTH_M10_BODY", memory_id="m-m10")

    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(b"original-outside\n")
    (vault / ".memfw").mkdir(exist_ok=True)
    os.link(outside, vault / ".memfw" / "content-tombstones.jsonl")

    with pytest.raises(TombstoneUnreadable):
        ensure_sidecar_append_safe(vault)

    p = _run_cli(tmp_path, ["delete", "m-m10", "-r", str(vault), "--apply"])
    assert p.returncode != 0
    assert outside.read_bytes() == b"original-outside\n"
