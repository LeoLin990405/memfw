"""Unit tests for ``memfw-adapter-notebook-catalog`` config and adapter wiring."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from memfw_adapter_notebook_catalog.config import (
    ALLOWED_OPTION_KEYS,
    ALLOWED_PRIVACY_VALUES,
    DEFAULT_MAX_AGE_HOURS,
    DEFAULT_NAME,
    DEFAULT_PRIVACY,
    DEFAULT_STALE_AFTER_HOURS,
    IGNORED_INJECTED_KEYS,
    NotebookCatalogConfig,
    build_notebook_url,
    extract_notebook_id,
    parse_config,
    resolve_configured_privacy,
    validate_link_template,
)

from memfw.core.repository import Repository
from memfw.ports.protocols import RecallProvider
from memfw.runtime.recall_adapters import (
    AdapterEntry,
    RecallAdapterError,
    load_adapters,
    parse_entries,
)

STUB = "tests.recall_adapter_stub:factory"


def _vault(tmp_path: Path) -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    return repository


def test_spec_and_factory_contract(tmp_path: Path) -> None:
    import memfw_adapter_notebook_catalog as pkg
    from memfw_adapter_notebook_catalog import SPEC, factory

    assert SPEC.name == "notebooks"
    assert SPEC.kind == "recall"
    assert callable(SPEC.factory)
    assert pkg.factory is factory

    snap = tmp_path / "snap"
    default_provider = factory({"snapshot_dir": str(snap)})
    assert isinstance(default_provider, RecallProvider)
    assert default_provider.name == "notebooks"

    custom_provider = factory({"snapshot_dir": str(snap), "name": "custom_nb"})
    assert isinstance(custom_provider, RecallProvider)
    assert custom_provider.name == "custom_nb"

    with pytest.raises(ValueError, match="bad_link_template"):
        factory({"snapshot_dir": str(snap), "link_template": "https://example.invalid/nb/"})


def test_config_defaults_and_constants(tmp_path: Path) -> None:
    assert DEFAULT_NAME == "notebooks"
    assert DEFAULT_PRIVACY == "local-private"
    assert DEFAULT_STALE_AFTER_HOURS == 48.0
    assert DEFAULT_MAX_AGE_HOURS == 168.0
    assert ALLOWED_PRIVACY_VALUES == frozenset({"public", "shared", "local-private"})
    assert IGNORED_INJECTED_KEYS == frozenset({"vault", "embedder"})
    assert ALLOWED_OPTION_KEYS == frozenset(
        {"snapshot_dir", "privacy", "stale_after_hours", "max_age_hours", "link_template", "name"}
    )

    snap = tmp_path / "snap"
    cfg = parse_config({"snapshot_dir": str(snap), "vault": "/synthetic/vault", "embedder": None})
    assert cfg == NotebookCatalogConfig(
        snapshot_dir=snap,
        name="notebooks",
        privacy="local-private",
        stale_after_hours=48.0,
        max_age_hours=168.0,
        link_template=None,
    )


def test_parse_config_accepts_path_and_all_valid_options(tmp_path: Path) -> None:
    snap = tmp_path / "snap"
    cfg = parse_config(
        {
            "snapshot_dir": snap,
            "name": "custom_nb",
            "privacy": "shared",
            "stale_after_hours": 12,
            "max_age_hours": 72.5,
            "link_template": "https://example.invalid/nb/{id}",
            "vault": str(tmp_path / "vault"),
            "embedder": object(),
        }
    )
    assert cfg.snapshot_dir == snap
    assert cfg.name == "custom_nb"
    assert cfg.privacy == "shared"
    assert cfg.stale_after_hours == 12.0
    assert cfg.max_age_hours == 72.5
    assert cfg.link_template == "https://example.invalid/nb/{id}"


@pytest.mark.parametrize("raw", [None, "https://example.invalid/nb/{id}"])
def test_validate_link_template_valid(tmp_path: Path, raw: str | None) -> None:
    assert validate_link_template(raw) == raw
    cfg = parse_config({"snapshot_dir": str(tmp_path / "snap"), "link_template": raw})
    assert cfg.link_template == raw


@pytest.mark.parametrize(
    "bad_template",
    [
        "",
        "https://example.invalid/nb/",
        "https://example.invalid/{id}/{id}",
        "https://example.invalid/{id}/{other}",
        "https://example.invalid/{{id}}",
        "https://example.invalid/{id}}",
        123,
        True,
        "\n{id}",
        "https://example.invalid/\x00/{id}",
        "https://example.invalid/\x7f/{id}",
    ],
)
def test_validate_link_template_rejects_invalid(tmp_path: Path, bad_template: Any) -> None:
    with pytest.raises(ValueError, match="bad_link_template"):
        validate_link_template(bad_template)
    with pytest.raises(ValueError, match="bad_link_template"):
        parse_config({"snapshot_dir": str(tmp_path / "snap"), "link_template": bad_template})


def test_extract_notebook_id_and_build_notebook_url() -> None:
    template = "https://example.invalid/nb/{id}"
    assert extract_notebook_id("notebooks/abc123") == "abc123"
    assert extract_notebook_id("projects/p/locations/l/notebooks/abc123") == "abc123"
    assert extract_notebook_id("abc123") == "abc123"

    assert build_notebook_url(None, "notebooks/abc123") is None
    assert build_notebook_url(template, "notebooks/abc123") == "https://example.invalid/nb/abc123"
    assert (
        build_notebook_url(template, "projects/p/locations/l/notebooks/abc123")
        == "https://example.invalid/nb/abc123"
    )
    assert (
        build_notebook_url(template, "notebooks/id with/slash-_.~")
        == "https://example.invalid/nb/id%20with%2Fslash-_.~"
    )


@pytest.mark.parametrize("privacy", ["public", "shared", "local-private"])
def test_privacy_valid_values_preserved(tmp_path: Path, privacy: str) -> None:
    assert resolve_configured_privacy(privacy) == privacy
    cfg = parse_config({"snapshot_dir": str(tmp_path / "snap"), "privacy": privacy})
    assert cfg.privacy == privacy


@pytest.mark.parametrize(
    "raw_privacy",
    [None, "", "   ", 5, True, ["shared"], "weird", "SHARED", " public "],
)
def test_privacy_invalid_values_fail_closed_to_local_private(
    tmp_path: Path, raw_privacy: Any
) -> None:
    assert resolve_configured_privacy(raw_privacy) == "local-private"
    cfg = parse_config({"snapshot_dir": str(tmp_path / "snap"), "privacy": raw_privacy})
    assert cfg.privacy == "local-private"


def test_privacy_missing_defaults_to_local_private(tmp_path: Path) -> None:
    cfg = parse_config({"snapshot_dir": str(tmp_path / "snap")})
    assert cfg.privacy == "local-private"


@pytest.mark.parametrize(
    "bad_hours",
    [0, 0.0, -1, -0.5, True, False, math.nan, math.inf, -math.inf, "48", None],
)
def test_hours_validation_rejects_invalid(tmp_path: Path, bad_hours: Any) -> None:
    snap = str(tmp_path / "snap")
    with pytest.raises(ValueError, match="bad_stale_after_hours"):
        parse_config({"snapshot_dir": snap, "stale_after_hours": bad_hours})
    with pytest.raises(ValueError, match="bad_max_age_hours"):
        parse_config({"snapshot_dir": snap, "max_age_hours": bad_hours})


def test_parse_config_rejects_missing_snapshot_dir_unknown_option_and_bad_name(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="missing_snapshot_dir"):
        parse_config(None)
    with pytest.raises(ValueError, match="bad_settings"):
        parse_config(["not-a-mapping"])  # type: ignore[arg-type]
    for bad_dir in (None, "", "   ", "a\x00b", 123):
        with pytest.raises(ValueError, match="missing_snapshot_dir"):
            parse_config({"snapshot_dir": bad_dir})

    snap = str(tmp_path / "snap")
    with pytest.raises(ValueError, match="unknown_option"):
        parse_config({"snapshot_dir": snap, "unexpected": 1})

    for bad_name in (None, "", "BadName", "1abc", "a b", 42):
        with pytest.raises(ValueError, match="bad_name"):
            parse_config({"snapshot_dir": snap, "name": bad_name})


def test_recall_adapters_item_level_name_override(tmp_path: Path) -> None:
    entries = parse_entries(
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {
                            "factory": STUB,
                            "name": "custom_nb",
                            "weight": 0.75,
                            "timeout_seconds": 2.0,
                        }
                    ]
                }
            }
        }
    )
    assert entries == (AdapterEntry(STUB, {}, 0.75, 2.0, "custom_nb"),)

    repository = _vault(tmp_path)
    loaded = load_adapters(entries, root=repository.root, embedder=None, taken=["fts"])
    assert len(loaded) == 1
    assert loaded[0].provider.name == "custom_nb"
    assert loaded[0].weight == 0.75
    assert loaded[0].timeout_seconds == 2.0


@pytest.mark.parametrize("bad_name", [None, "", "BadName", "1bad", "bad name", 123])
def test_recall_adapters_rejects_invalid_item_name(bad_name: Any) -> None:
    with pytest.raises(RecallAdapterError) as caught:
        parse_entries({"runtime": {"recall": {"adapters": [{"factory": STUB, "name": bad_name}]}}})
    assert caught.value.code == "bad_name"


def test_recall_adapters_rejects_conflicting_or_unhonoured_item_name(tmp_path: Path) -> None:
    repository = _vault(tmp_path)

    conflicting = parse_entries(
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": STUB, "name": "custom_nb", "options": {"name": "other"}}
                    ]
                }
            }
        }
    )
    with pytest.raises(RecallAdapterError) as caught:
        load_adapters(conflicting, root=repository.root, embedder=None, taken=["fts"])
    assert caught.value.code == "bad_name"

    unhonoured = parse_entries(
        {
            "runtime": {
                "recall": {
                    "adapters": [
                        {"factory": "tests.recall_adapter_stub:down_factory", "name": "custom_nb"}
                    ]
                }
            }
        }
    )
    with pytest.raises(RecallAdapterError) as caught_unhonoured:
        load_adapters(unhonoured, root=repository.root, embedder=None, taken=["fts"])
    assert caught_unhonoured.value.code == "bad_name"

    duplicate = parse_entries(
        {"runtime": {"recall": {"adapters": [{"factory": STUB, "name": "fts"}]}}}
    )
    with pytest.raises(RecallAdapterError) as caught_dup:
        load_adapters(duplicate, root=repository.root, embedder=None, taken=["fts"])
    assert caught_dup.value.code == "duplicate_name"
