"""Slice A r8 regressions for projection meta privacy (I1, I2, N-r7-1, M13)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import memfw.projection as projection
from memfw.core.repository import Repository

NOW = datetime(2026, 12, 11, tzinfo=UTC)


def _setup_meta_vault(
    tmp_path: Path,
    *,
    fm_privacies: tuple[str, ...] = ("public", "shared"),
    meta_entries: dict[str, Any],
    legacy: str | None = None,
) -> tuple[Path, Path, dict[str, str]]:
    vault = tmp_path / "vault"
    repo = Repository(vault)
    repo.init()
    if legacy is not None:
        cfg = repo.read_config()
        cfg["legacy_privacy_default"] = legacy
        repo.configure(cfg)
    items: list[dict[str, Any]] = []
    tokens: dict[str, str] = {}
    for fm_priv in fm_privacies:
        for mk, mv in meta_entries.items():
            key = f"{fm_priv}-{mk}"
            rel = f"synth/{key}.md"
            mid = projection.stable_id(rel)
            token = f"SYNTH_PROJ_{key.upper().replace('-', '_')}_TOKEN"
            tokens[key] = token
            repo.add(
                f"Title {key}",
                f"Synthetic body {token}",
                memory_id=mid,
                tags=[f"fleet_path:{rel}"],
                privacy=fm_priv,
            )
            entry: dict[str, Any] = {
                "path": rel,
                "lifecycle": "active",
                "scope": "fleet",
                "sensitivity": "fleet",
            }
            if mv is not ...:
                entry["privacy"] = mv
            items.append(entry)
    meta_path = tmp_path / "meta.json"
    meta_path.write_text(
        json.dumps({"generated_at": "2026-12-11T00:00:00Z", "items": items}),
        encoding="utf-8",
    )
    return vault, meta_path, tokens


def _exported_text(result: dict[str, Any]) -> str:
    tree = Path(str(result["tree"]))
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(tree.rglob("*"))
        if path.is_file()
    )


@pytest.mark.parametrize("skip_privacy", [(), ("local-private",)])
def test_r8_i1_qmd1_meta_stricter_than_frontmatter_withheld(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_privacy: tuple[str, ...],
) -> None:
    """I1: QMD=1 must not drop catalog privacy rejections for stricter meta entries."""

    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    meta_entries = {
        "lp": "local-private",
        "unk": "confidential",
        "empty": "",
        "blank": "   ",
        "num": 5,
        "list": ["x"],
        "bool": True,
        "map": {"a": 1},
        "pub": "public",
    }
    vault, meta_path, tokens = _setup_meta_vault(tmp_path, meta_entries=meta_entries)
    out = tmp_path / "out"
    res = projection.export_projection(
        vault,
        out,
        lifecycle_source=meta_path,
        policy=projection.ProjectionPolicy(skip_privacy=skip_privacy),
        now=NOW,
    )
    text = _exported_text(res)
    for key, token in tokens.items():
        if key.endswith("-pub"):
            assert token in text, f"{key} should be exported"
        else:
            assert token not in text, f"{key} leaked under QMD=1 skip={skip_privacy}"


def test_r8_i2_qmd0_skip_lp_meta_malformed_and_unknown_withheld(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I2: QMD=0 + --skip-privacy local-private withholds malformed and unknown meta entries."""

    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
    meta_entries = {
        "lp": "local-private",
        "unk": "confidential",
        "empty": "",
        "blank": "   ",
        "num": 5,
        "list": ["x"],
        "bool": True,
        "map": {"a": 1},
        "pub": "public",
    }
    vault, meta_path, tokens = _setup_meta_vault(tmp_path, meta_entries=meta_entries)
    res = projection.export_projection(
        vault,
        tmp_path / "out",
        lifecycle_source=meta_path,
        policy=projection.ProjectionPolicy(skip_privacy=("local-private",)),
        now=NOW,
    )
    text = _exported_text(res)
    for key, token in tokens.items():
        if key.endswith("-pub"):
            assert token in text
        else:
            assert token not in text, f"{key} leaked under QMD=0 --skip-privacy local-private"


def test_r8_nr7_1_qmd0_skip_unknown_meta_public_and_lp_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N-r7-1: QMD=0 + --skip-privacy unknown keeps public/lp/malformed, drops only unknown."""

    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
    meta_entries = {
        "pub": "public",
        "none": "none",
        "nullstr": "null",
        "absent": ...,
        "nullval": None,
        "lp": "local-private",
        "empty": "",
        "unk": "confidential",
    }
    vault, meta_path, tokens = _setup_meta_vault(
        tmp_path, fm_privacies=("public",), meta_entries=meta_entries
    )
    res = projection.export_projection(
        vault,
        tmp_path / "out",
        lifecycle_source=meta_path,
        policy=projection.ProjectionPolicy(skip_privacy=("unknown",)),
        now=NOW,
    )
    text = _exported_text(res)
    for mk in ("pub", "none", "nullstr", "absent", "nullval", "lp", "empty"):
        assert tokens[f"public-{mk}"] in text, f"public-{mk} was over-withheld"
    assert tokens["public-unk"] not in text

    # The original N-r7-1 trigger (audit #3 I-1): the lifecycle source mirrors a
    # malformed frontmatter value (what a generated memory-meta-index holds). A
    # malformed value *is* local-private, so under '--skip-privacy unknown' it
    # is written exactly like the explicit local-private control row.
    mirrored: dict[str, Any] = {"lp": "local-private"}
    mirrored.update({mk: value for mk, (value, _) in _NR7_1_MALFORMED.items()})
    m_vault, m_meta, m_tokens = _setup_meta_vault(
        tmp_path / "mirrors", fm_privacies=("local-private",), meta_entries=mirrored
    )
    for mk, (_, literal) in _NR7_1_MALFORMED.items():
        _rewrite_frontmatter_privacy(m_vault, f"synth/local-private-{mk}.md", literal)
    m_res = projection.export_projection(
        m_vault,
        tmp_path / "mirrors" / "out",
        lifecycle_source=m_meta,
        policy=projection.ProjectionPolicy(skip_privacy=("unknown",)),
        now=NOW,
    )
    m_text = _exported_text(m_res)
    assert m_tokens["local-private-lp"] in m_text, "precondition: explicit lp must be written"
    over_withheld = [mk for mk in _NR7_1_MALFORMED if m_tokens[f"local-private-{mk}"] not in m_text]
    assert not over_withheld, f"meta mirroring malformed frontmatter over-withheld: {over_withheld}"


#: N-r7-1 malformed privacy shapes: (meta value, the same value as a YAML literal).
_NR7_1_MALFORMED: dict[str, tuple[Any, str]] = {
    "blank": ("   ", "'   '"),
    "num": (7, "7"),
    "list": (["public"], "[public]"),
    "bool": (True, "true"),
    "map": ({"level": "public"}, "{level: public}"),
}


def _rewrite_frontmatter_privacy(vault: Path, rel: str, literal: str) -> None:
    """Replace the ``privacy:`` frontmatter line of the memory tagged ``fleet_path:<rel>``."""

    path = vault / "memories" / f"{projection.stable_id(rel)}.md"
    text = path.read_text(encoding="utf-8")
    old = "\nprivacy: local-private\n"
    assert text.count(old) == 1, f"fixture: no single privacy line in {path.name}"
    path.write_text(text.replace(old, f"\nprivacy: {literal}\n"), encoding="utf-8")


def test_r8_m13_meta_empty_fail_closed_and_absent_null_not_tightened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M13: meta privacy='' fails closed as lp; absent/null do not tighten; QMD=0 drops unk."""

    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    meta_entries = {"empty": "", "absent": ..., "nullval": None, "unk": "confidential"}
    vault, meta_path, tokens = _setup_meta_vault(
        tmp_path, fm_privacies=("public",), meta_entries=meta_entries
    )

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "0")
    res_skip_lp = projection.export_projection(
        vault,
        tmp_path / "out-skip-lp",
        lifecycle_source=meta_path,
        policy=projection.ProjectionPolicy(skip_privacy=("local-private",)),
        now=NOW,
    )
    txt_lp = _exported_text(res_skip_lp)
    assert tokens["public-empty"] not in txt_lp
    assert tokens["public-unk"] not in txt_lp
    assert tokens["public-absent"] in txt_lp
    assert tokens["public-nullval"] in txt_lp

    res_default_qmd0 = projection.export_projection(
        vault,
        tmp_path / "out-qmd0-def",
        lifecycle_source=meta_path,
        now=NOW,
    )
    txt_qmd0 = _exported_text(res_default_qmd0)
    assert tokens["public-unk"] not in txt_qmd0
    assert tokens["public-absent"] in txt_qmd0
    assert tokens["public-nullval"] in txt_qmd0

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    res_qmd1 = projection.export_projection(
        vault,
        tmp_path / "out-qmd1-def",
        lifecycle_source=meta_path,
        now=NOW,
    )
    txt_qmd1 = _exported_text(res_qmd1)
    assert tokens["public-empty"] not in txt_qmd1
    assert tokens["public-unk"] not in txt_qmd1
    assert tokens["public-absent"] in txt_qmd1
    assert tokens["public-nullval"] in txt_qmd1
