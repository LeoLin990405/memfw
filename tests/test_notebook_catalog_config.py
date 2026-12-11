"""Unit tests for ``memfw-adapter-notebook-catalog`` config and shared testing clock."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta, timezone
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
    TEST_NOW_ENV,
    TESTING_GATE_ENV,
    NotebookCatalogConfig,
    build_notebook_url,
    extract_notebook_id,
    parse_config,
    parse_iso_utc_strict,
    resolve_configured_privacy,
    resolve_testing_now,
    validate_link_template,
)

from memfw.ports.protocols import RecallProvider


class _StrSubclass(str):
    pass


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
    assert default_provider.config.snapshot_dir == snap

    no_settings_provider = factory()
    assert isinstance(no_settings_provider, RecallProvider)
    assert no_settings_provider.name == "notebooks"
    assert no_settings_provider.config.snapshot_dir is None

    invalid_dir_provider = factory({"snapshot_dir": "   "})
    assert isinstance(invalid_dir_provider, RecallProvider)
    assert invalid_dir_provider.name == "notebooks"
    assert invalid_dir_provider.config.snapshot_dir is None

    with pytest.raises(ValueError, match="unknown_option"):
        factory({"snapshot_dir": str(snap), "name": "custom_nb"})

    with pytest.raises(ValueError, match="bad_link_template"):
        factory({"snapshot_dir": str(snap), "link_template": "https://example.invalid/nb/"})


def test_config_defaults_and_constants(tmp_path: Path) -> None:
    assert DEFAULT_NAME == "notebooks"
    assert DEFAULT_PRIVACY == "local-private"
    assert DEFAULT_STALE_AFTER_HOURS == 48.0
    assert DEFAULT_MAX_AGE_HOURS == 168.0
    assert TESTING_GATE_ENV == "MEMFW_TESTING"
    assert TEST_NOW_ENV == "MEMFW_TEST_NOW"
    assert ALLOWED_PRIVACY_VALUES == frozenset({"public", "shared", "local-private"})
    assert IGNORED_INJECTED_KEYS == frozenset({"vault", "embedder"})
    assert ALLOWED_OPTION_KEYS == frozenset(
        {"snapshot_dir", "privacy", "stale_after_hours", "max_age_hours", "link_template"}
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
            "privacy": "shared",
            "stale_after_hours": 12,
            "max_age_hours": 72.5,
            "link_template": "https://example.invalid/nb/{id}",
            "vault": str(tmp_path / "vault"),
            "embedder": object(),
        }
    )
    assert cfg.snapshot_dir == snap
    assert cfg.name == "notebooks"
    assert cfg.privacy == "shared"
    assert cfg.stale_after_hours == 12.0
    assert cfg.max_age_hours == 72.5
    assert cfg.link_template == "https://example.invalid/nb/{id}"


def test_parse_config_none_and_missing_snapshot_dir_load_as_none() -> None:
    cfg_none = parse_config(None)
    assert cfg_none == NotebookCatalogConfig(
        snapshot_dir=None,
        name="notebooks",
        privacy="local-private",
        stale_after_hours=48.0,
        max_age_hours=168.0,
        link_template=None,
    )

    cfg_empty = parse_config({})
    assert cfg_empty.snapshot_dir is None
    assert cfg_empty.name == "notebooks"


@pytest.mark.parametrize(
    "bad_dir",
    [
        None,
        "",
        "   ",
        "\t\n",
        "a\x00b",
        Path("   "),
        Path("a\x00b"),
        5,
        True,
        False,
        [],
        {},
        _StrSubclass("/synthetic/subpath"),
    ],
)
def test_invalid_snapshot_dir_does_not_raise_and_stores_none(bad_dir: Any) -> None:
    cfg = parse_config({"snapshot_dir": bad_dir})
    assert cfg.snapshot_dir is None
    assert cfg.name == "notebooks"
    assert cfg.privacy == "local-private"

    direct = NotebookCatalogConfig(snapshot_dir=bad_dir)
    assert direct.snapshot_dir is None


def test_fixed_name_cannot_be_overridden(tmp_path: Path) -> None:
    snap = tmp_path / "snap"
    for candidate in ("custom_nb", "notebooks", "", None, 42):
        with pytest.raises(ValueError, match="unknown_option"):
            parse_config({"snapshot_dir": str(snap), "name": candidate})

    assert NotebookCatalogConfig(snapshot_dir=snap, name="notebooks").name == "notebooks"
    for bad_name in ("custom_nb", "", "NOTEBOOKS", _StrSubclass("notebooks"), None, 42):
        with pytest.raises(ValueError, match="bad_name"):
            NotebookCatalogConfig(snapshot_dir=snap, name=bad_name)  # type: ignore[arg-type]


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
    [
        None,
        "",
        "  ",
        "   ",
        5,
        True,
        ["shared"],
        "weird",
        "SHARED",
        "\tshared\n",
        " public",
        " public ",
        "fleet",
        _StrSubclass("shared"),
        _StrSubclass("public"),
    ],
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


def test_parse_config_rejects_non_mapping_and_unknown_options(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="bad_settings"):
        parse_config(["not-a-mapping"])  # type: ignore[arg-type]

    snap = str(tmp_path / "snap")
    with pytest.raises(ValueError, match="unknown_option"):
        parse_config({"snapshot_dir": snap, "unexpected": 1})
    with pytest.raises(ValueError, match="unknown_option"):
        parse_config({"snapshot_dir": snap, 123: "bad"})  # type: ignore[dict-item]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-01-01T00:00:00Z", datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)),
        ("2026-01-01T00:00:00z", datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)),
        ("2026-01-01T02:30:00+02:30", datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)),
        ("2026-01-01T00:00:00.500000-01:00", datetime(2026, 1, 1, 1, 0, 0, 500000, tzinfo=UTC)),
        ("2026-01-01 00:00:00+00:00", datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)),
    ],
)
def test_parse_iso_utc_strict_valid(raw: str, expected: datetime) -> None:
    parsed = parse_iso_utc_strict(raw)
    assert parsed == expected
    assert parsed.tzinfo == UTC


@pytest.mark.parametrize(
    "bad_timestamp",
    [
        "",
        "   ",
        "2026-01-01",
        "2026-01-01T00:00:00",
        " 2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00Z ",
        "2026-01-01T00:00:00+00:00Z",
        "not-a-timestamp",
        None,
        123,
        True,
        datetime(2026, 1, 1, tzinfo=UTC),
    ],
)
def test_parse_iso_utc_strict_rejects_invalid(bad_timestamp: Any) -> None:
    with pytest.raises(ValueError, match="bad_timestamp"):
        parse_iso_utc_strict(bad_timestamp)


def test_resolve_testing_now_gate_and_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    sys_time = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    cli_str = "2026-01-01T00:00:00Z"
    env_str = "2026-02-02T03:00:00+03:00"
    cli_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    env_dt = datetime(2026, 2, 2, 0, 0, 0, tzinfo=UTC)

    # Gate unset: both cli_now and MEMFW_TEST_NOW (even malformed) are ignored.
    assert (
        resolve_testing_now(
            cli_now=cli_str,
            env_var=TEST_NOW_ENV,
            env={TEST_NOW_ENV: env_str},
            system_now=lambda: sys_time,
        )
        == sys_time
    )
    assert (
        resolve_testing_now(
            cli_now="not-a-timestamp",
            env_var=TEST_NOW_ENV,
            env={TEST_NOW_ENV: "also-bad"},
            system_now=lambda: sys_time,
        )
        == sys_time
    )

    # Gate set to non-"1" values: ignored.
    for non_one in ("0", "", "true", " 1 ", "yes"):
        assert (
            resolve_testing_now(
                cli_now=cli_str,
                env_var=TEST_NOW_ENV,
                env={TESTING_GATE_ENV: non_one, TEST_NOW_ENV: env_str},
                system_now=lambda: sys_time,
            )
            == sys_time
        )

    # Gate == "1" with neither cli_now nor env_var value: falls back to system_now.
    assert (
        resolve_testing_now(
            cli_now=None,
            env_var=TEST_NOW_ENV,
            env={TESTING_GATE_ENV: "1"},
            system_now=lambda: sys_time,
        )
        == sys_time
    )
    assert (
        resolve_testing_now(
            cli_now="",
            env_var=TEST_NOW_ENV,
            env={TESTING_GATE_ENV: "1", TEST_NOW_ENV: ""},
            system_now=lambda: sys_time,
        )
        == sys_time
    )

    # Gate == "1" with cli_now takes precedence over env_var.
    assert (
        resolve_testing_now(
            cli_now=cli_str,
            env_var=TEST_NOW_ENV,
            env={TESTING_GATE_ENV: "1", TEST_NOW_ENV: env_str},
            system_now=lambda: sys_time,
        )
        == cli_dt
    )

    # Gate == "1" with empty/None cli_now uses env_var.
    assert (
        resolve_testing_now(
            cli_now=None,
            env_var=TEST_NOW_ENV,
            env={TESTING_GATE_ENV: "1", TEST_NOW_ENV: env_str},
            system_now=lambda: sys_time,
        )
        == env_dt
    )
    assert (
        resolve_testing_now(
            cli_now="",
            env_var=TEST_NOW_ENV,
            env={TESTING_GATE_ENV: "1", TEST_NOW_ENV: env_str},
            system_now=lambda: sys_time,
        )
        == env_dt
    )

    # Gate == "1" with malformed cli_now or env_var raises ValueError("bad_timestamp").
    with pytest.raises(ValueError, match="bad_timestamp"):
        resolve_testing_now(
            cli_now="2026-01-01T00:00:00",
            env={TESTING_GATE_ENV: "1"},
            system_now=lambda: sys_time,
        )
    with pytest.raises(ValueError, match="bad_timestamp"):
        resolve_testing_now(
            env_var=TEST_NOW_ENV,
            env={TESTING_GATE_ENV: "1", TEST_NOW_ENV: "malformed"},
            system_now=lambda: sys_time,
        )

    # Non-UTC / naive system_now is normalized to UTC.
    offset_tz = timezone(timedelta(hours=2))
    assert resolve_testing_now(
        env={},
        system_now=lambda: datetime(2026, 6, 15, 14, 0, 0, tzinfo=offset_tz),
    ) == datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)

    # Default env reads os.environ, default system_now reads real UTC clock.
    monkeypatch.setenv(TESTING_GATE_ENV, "1")
    monkeypatch.setenv(TEST_NOW_ENV, cli_str)
    assert resolve_testing_now(env_var=TEST_NOW_ENV) == cli_dt

    monkeypatch.delenv(TESTING_GATE_ENV, raising=False)
    live_before = datetime.now(UTC)
    live = resolve_testing_now(cli_now=cli_str, env_var=TEST_NOW_ENV)
    live_after = datetime.now(UTC)
    assert live.tzinfo == UTC
    assert live_before <= live <= live_after
