"""fix070r3 C1: FTS catalog admission must not wrongly refuse §4 tags (synthetic data only).

Codex pre-audit, list item 1 (FTS half): with ``MEMFW_CATALOG_ADMIT_FTS`` on,
MM0 (``read_path.tag_levels``) counts ``sensitivity:public`` as ``unknown`` and
``object_record_from_metadata`` dropped the tag, so the contract could not
classify it; the same metadata admitted directly by ``admit()`` was kept.
catalog-v1 §4: ``sensitivity:public`` is ``public``; strictest class wins.

Not covered here on purpose (awaiting Leo): ``sensitivity:private`` mapping,
case/whitespace normalisation of the tag class, empty class, public/shared tie.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from memfw_catalog_contract import admit
from memfw_catalog_contract.admission import _privacy

from memfw.core.catalog_admit import compat_profile, object_record_from_metadata
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.index import read_path
from memfw.index.readonly import _catalog_admit_document, search_vault

PUBLIC = frozenset({"public"})
SHARED = frozenset({"shared"})
PUBLIC_SHARED = frozenset({"public", "shared"})
ALL = frozenset({"public", "shared", "local-private"})


_ROOT_HOLDER: dict[str, Path] = {}


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _ROOT_HOLDER["root"] = tmp_path / "adapter-root"
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for key in ("MEMFW_CATALOG_ADMIT_QMD", "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_FTS"):
        monkeypatch.delenv(key, raising=False)


def _metadata(tags: list[str], privacy: str | None = "public") -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "id": "alpha",
        "tenant": "tenant-a",
        "source": "manual",
        "status": "confirmed",
        "tags": tags,
    }
    if privacy is not None:
        metadata["privacy"] = privacy
    return metadata


def _via_adapter(
    metadata: dict[str, Any], clearance: frozenset[str], legacy: str = "public"
) -> bool:
    """The real FTS adapter chain: readonly._catalog_admit_document on a file."""

    root = _ROOT_HOLDER["root"]
    (root / "memories").mkdir(parents=True, exist_ok=True)
    text = "---\n" + yaml.safe_dump(metadata, sort_keys=False) + "---\n\nbody\n"
    (root / "memories" / "alpha.md").write_text(text, encoding="utf-8")
    return _catalog_admit_document(
        root,
        "alpha",
        tenant="tenant-a",
        clearance=clearance,
        legacy_privacy=legacy,
        tombstones={},
    )


def _direct(metadata: dict[str, Any], clearance: frozenset[str], legacy: str = "public") -> bool:
    record = object_record_from_metadata("alpha", metadata, legacy_privacy=legacy)
    profile = compat_profile(
        tenant="tenant-a", clearance=clearance, include_history=True, check_privacy=True
    )
    return admit(record, profile).kept


# Tags the §4 table gives a clear permissive class, with a clearance that holds it.
ALLOWED = [
    ("sensitivity:public", PUBLIC),
    ("sensitivity:none", PUBLIC),
    ("sensitivity:null", PUBLIC),
    ("sensitivity:shared", SHARED),
    ("sensitivity:fleet", SHARED),
    ("privacy:public", PUBLIC),
    ("privacy:shared", SHARED),
    ("privacy:fleet", SHARED),
    ("sensitivity:local-private", ALL),
]

REFUSED = [
    ("privacy:local-private", PUBLIC_SHARED),
    ("sensitivity:private", PUBLIC_SHARED),
    ("sensitivity:secret", ALL),
    ("privacy:secret", ALL),
    ("sensitivity:local-private", PUBLIC_SHARED),
    (" privacy:local-private", PUBLIC_SHARED),
    ("\tsensitivity:private", PUBLIC_SHARED),
    (" PRIVACY:local-private", PUBLIC_SHARED),
    ("sensitivity:shared", PUBLIC),
]


# ------------------------------------------------------------------ counter-examples


@pytest.mark.parametrize(("tag", "clearance"), ALLOWED)
def test_adapter_chain_matches_direct_admit_for_allowed_tags(
    tag: str, clearance: frozenset[str]
) -> None:
    privacy = "shared" if clearance == SHARED else "public"
    metadata = _metadata([tag], privacy=privacy)
    assert _direct(metadata, clearance) is True
    assert _via_adapter(metadata, clearance) is True


def test_sensitivity_public_record_keeps_the_tag_for_the_contract() -> None:
    metadata = _metadata(["sensitivity:public", "topic:x"])
    assert read_path.metadata_level(metadata, "public") == "unknown"  # MM0 alone
    record = object_record_from_metadata(
        "alpha",
        metadata,
        legacy_privacy="public",
        effective_privacy="public",
        tags_left_to_contract=True,
    )
    assert record.tags == ("sensitivity:public", "topic:x")
    assert _privacy(record) == "public"


def test_full_mm0_result_with_tags_counted_stays_strict() -> None:
    # Default mode: a caller that resolved MM0 over every tag (the pre-C1
    # contract of this helper) gets MM0's verdict; it is never relaxed.
    record = object_record_from_metadata(
        "alpha",
        _metadata(["sensitivity:public"]),
        legacy_privacy="public",
        effective_privacy="unknown",
    )
    assert _privacy(record) == "unknown"


# Leo 2026-11-26 "Tag class matching": literal class, empty class is unknown.
LITERAL_UNKNOWN = ["privacy:PUBLIC", "privacy:Shared", "privacy: public", "privacy:", "sensitivity:"]


@pytest.mark.parametrize("tag", LITERAL_UNKNOWN)
def test_adapter_chain_refuses_non_literal_or_empty_class(tag: str) -> None:
    metadata = _metadata([tag])
    assert _direct(metadata, PUBLIC) is False
    assert _via_adapter(metadata, PUBLIC) is False


@pytest.mark.parametrize("tag", ["privacy:PUBLIC", "privacy:"])
def test_fts_search_refuses_non_literal_or_empty_class(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tag: str
) -> None:
    repository = _vault(tmp_path, [("alpha", "public", [tag])])
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    found = search_vault(repository.root, "c1needle", tenant="tenant-a", clearance="public")
    assert found["results"] == []


@pytest.mark.parametrize("tag", ["sensitivity:public", "sensitivity:shared"])
def test_fts_search_admits_contract_public_or_shared_tag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tag: str
) -> None:
    repository = _vault(tmp_path, [("alpha", "public", [tag])])
    clearance = "public" if tag.endswith("public") else "public,shared"
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    found = search_vault(repository.root, "c1needle", tenant="tenant-a", clearance=clearance)
    assert [item["id"] for item in found["results"]] == ["alpha"]


# ------------------------------------------------------------------ still refused


@pytest.mark.parametrize(("tag", "clearance"), REFUSED)
def test_adapter_chain_still_refuses_strict_tags(tag: str, clearance: frozenset[str]) -> None:
    metadata = _metadata([tag])
    assert _direct(metadata, clearance) is False
    assert _via_adapter(metadata, clearance) is False


def test_mixed_tags_strictest_still_wins() -> None:
    metadata = _metadata(["sensitivity:public", "privacy:local-private"])
    assert _via_adapter(metadata, PUBLIC_SHARED) is False
    assert _via_adapter(metadata, ALL) is True
    metadata = _metadata(["sensitivity:public", "sensitivity:secret"])
    assert _via_adapter(metadata, ALL) is False


@pytest.mark.parametrize("privacy", ["local-private", "secret", "   "])
def test_strict_field_is_not_relaxed_by_a_public_tag(privacy: str) -> None:
    metadata = _metadata(["sensitivity:public"], privacy=privacy)
    assert _via_adapter(metadata, PUBLIC_SHARED) is False


def test_missing_field_uses_strict_legacy_default() -> None:
    metadata = _metadata(["sensitivity:public"], privacy=None)
    assert _via_adapter(metadata, PUBLIC_SHARED, legacy="local-private") is False
    assert _via_adapter(metadata, PUBLIC_SHARED, legacy="public") is True


def test_sensitivity_field_unknown_is_not_relaxed() -> None:
    metadata = {**_metadata(["sensitivity:public"]), "sensitivity": "secret"}
    assert _via_adapter(metadata, ALL) is False


def test_caller_stricter_than_mm0_recompute_is_kept() -> None:
    # e.g. an unreadable header: readonly passes "unknown" for other reasons.
    metadata = _metadata(["sensitivity:public"])
    record = object_record_from_metadata(
        "alpha",
        metadata,
        legacy_privacy="public",
        effective_privacy="local-private",
        tags_left_to_contract=True,
    )
    assert _privacy(record) == "local-private"


@pytest.mark.parametrize(
    ("tag", "clearance"),
    [("sensitivity:secret", "public,shared,local-private"), (" privacy:local-private", "public")],
)
def test_fts_search_still_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tag: str, clearance: str
) -> None:
    repository = _vault(tmp_path, [("alpha", "public", [tag])])
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    found = search_vault(repository.root, "c1needle", tenant="tenant-a", clearance=clearance)
    assert found["results"] == []


# ------------------------------------------------------------------ helpers


def _vault(tmp_path: Path, memories: list[tuple[str, str, list[str]]]) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    config_path = repository.root / "vault.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["legacy_privacy_default"] = "public"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    for memory_id, privacy, tags in memories:
        header = {
            "id": memory_id,
            "title": memory_id,
            "tenant": "tenant-a",
            "source": "manual",
            "status": "confirmed",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "privacy": privacy,
            "tags": tags,
        }
        text = "---\n" + yaml.safe_dump(header, sort_keys=False) + "---\n\nc1needle body\n"
        (repository.root / "memories" / f"{memory_id}.md").write_text(text, encoding="utf-8")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository
