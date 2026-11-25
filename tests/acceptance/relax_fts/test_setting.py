# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Acceptance tests -- Requirement: FTS term fallback setting.

Spec (``specs/recall/spec.md``, quoted):

    The recall kernel SHALL accept a setting ``recall.fts.term_fallback`` with
    values ``off`` and ``or``, defaulting to ``off``. The setting SHALL resolve
    in this order: explicit argument, then environment variable
    ``MEMFW_RECALL_FTS_TERM_FALLBACK``, then ``vault.yaml`` key
    ``recall.fts.term_fallback``, then the default. Any other value SHALL be
    rejected with a configuration error that does not include filesystem paths.

Scenarios: *default is off*, *invalid value rejected*.  The resolution-order
tests below are supplementary (they test the requirement's own sentence).

The entry points are assumptions A2-A6 of ``_relaxfts_surface`` -- the spec
does not name them.

Behavioural probe used throughout: the spec's fallback scenario query
``How many filaments does the river sketch use?`` against an index whose only
``filaments`` document has none of the frame words.  With ``off`` it returns
nothing (all terms required); with ``or`` it returns that document.
"""

from __future__ import annotations

import sqlite3

import _relaxfts_surface as surface
import pytest
from _relaxfts_env import SETTING_ENV

PROBE_QUERY = "How many filaments does the river sketch use?"
PROBE_DOCUMENTS = (
    ("doc_strands", "Cinder Spiral uses 3 filaments."),
    ("doc_frame", "How the harbor does look at dusk"),
    ("doc_other", "A lantern hangs over a quiet pier."),
)


def _probe(term_fallback: str | None = None) -> list[str]:
    connection = sqlite3.connect(":memory:")
    try:
        provider = surface.make_provider(connection, PROBE_DOCUMENTS, term_fallback=term_fallback)
        return [ref for ref, _ in surface.search(provider, PROBE_QUERY)]
    finally:
        connection.close()


def _assert_config_error(exc: BaseException, *extra_paths: str) -> None:
    message = str(exc)
    assert surface.is_configuration_error(exc), (
        f"抛出的不是配置错误：{type(exc).__name__}: {message!r}"
    )
    assert surface.SETTING_NAME in message or SETTING_ENV in message, (
        f"错误信息没有点出设置名：{message!r}"
    )
    for value in surface.ALLOWED_VALUES:
        assert f"'{value}'" in message or f'"{value}"' in message or f"`{value}`" in message or (
            f" {value}" in message
        ), f"错误信息没有列出允许值 {value!r}：{message!r}"
    assert not surface.contains_path(message, *extra_paths), (
        f"错误信息里出现了文件系统路径：{message!r}"
    )


# --------------------------------------------------------------------------- #
# Scenario: default is off
# --------------------------------------------------------------------------- #
def test_default_is_off_resolved_value() -> None:
    """Requirement: FTS term fallback setting
    Scenario: default is off

    WHEN no argument, environment variable or ``vault.yaml`` key is set
    THEN the effective value is ``off`` -- read through the resolver (A4).
    """
    assert surface.resolve() == "off"


def test_default_is_off_resolved_value_with_empty_vault(tmp_path) -> None:
    """Requirement: FTS term fallback setting
    Scenario: default is off

    Same, with a vault root that has no ``vault.yaml`` at all.
    """
    assert surface.resolve(vault_root=tmp_path) == "off"


def test_default_is_off_behaviour() -> None:
    """Requirement: FTS term fallback setting
    Scenario: default is off

    Behavioural form: a provider built with no argument and no environment
    variable does *not* fall back -- the probe query returns nothing.  This
    holds before the change too, so it is expected to pass on the baseline.
    """
    assert _probe() == []


# --------------------------------------------------------------------------- #
# Scenario: invalid value rejected
# --------------------------------------------------------------------------- #
def test_invalid_env_value_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting
    Scenario: invalid value rejected

    WHEN the environment variable is set to ``maybe``
    THEN recall setup raises a configuration error naming the setting and the
    allowed values, and the message contains no filesystem path.

    "Recall setup" = building the provider; the first search is accepted as the
    latest point (assumption A3).
    """
    monkeypatch.setenv(SETTING_ENV, "maybe")
    connection = sqlite3.connect(":memory:")
    try:
        with pytest.raises(Exception) as caught:
            provider = surface.make_provider(connection, PROBE_DOCUMENTS)
            surface.search(provider, PROBE_QUERY)
            pytest.fail(
                "MEMFW_RECALL_FTS_TERM_FALLBACK=maybe 没有被拒绝：建 provider 和第一次检索都没报错"
            )
        if caught.type is pytest.fail.Exception:
            raise caught.value
        _assert_config_error(caught.value)
    finally:
        connection.close()


def test_invalid_env_value_rejected_by_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting
    Scenario: invalid value rejected

    The same through the resolver (A4).
    """
    monkeypatch.setenv(SETTING_ENV, "maybe")
    with pytest.raises(Exception) as caught:
        surface.resolve()
    _assert_config_error(caught.value)


@pytest.mark.parametrize("value", ["maybe", "on", "and", "true"])
def test_invalid_explicit_value_rejected(value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: "Any other value
    SHALL be rejected" for the explicit-argument tier).
    """
    connection = sqlite3.connect(":memory:")
    try:
        with pytest.raises(Exception) as caught:
            surface.make_provider(connection, PROBE_DOCUMENTS, term_fallback=value)
        _assert_config_error(caught.value)
    finally:
        connection.close()


@pytest.mark.parametrize("value", ["on", "and", "true"])
def test_invalid_env_values_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: other invalid
    environment values, through the resolver).
    """
    monkeypatch.setenv(SETTING_ENV, value)
    with pytest.raises(Exception) as caught:
        surface.resolve()
    _assert_config_error(caught.value)


def test_invalid_vault_yaml_value_rejected_without_path(tmp_path) -> None:
    """Requirement: FTS term fallback setting (supplementary: the
    ``vault.yaml`` tier; the message must not show the vault path).
    """
    vault = tmp_path / "vault-made-up"
    vault.mkdir()
    surface.write_vault_yaml(vault, "maybe")
    with pytest.raises(Exception) as caught:
        surface.resolve(vault_root=vault)
    _assert_config_error(caught.value, str(vault), str(tmp_path), "vault-made-up")


# --------------------------------------------------------------------------- #
# Resolution order (supplementary, the requirement's own sentence)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value", ["off", "or"])
def test_explicit_values_accepted(value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: both allowed
    values resolve to themselves when passed explicitly).
    """
    assert surface.resolve(value) == value


@pytest.mark.parametrize("value", ["off", "or"])
def test_env_value_used(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: environment tier)."""
    monkeypatch.setenv(SETTING_ENV, value)
    assert surface.resolve() == value


@pytest.mark.parametrize(
    ("written", "value"),
    [("off", "off"), ("or", "or"), ('"off"', "off"), ('"or"', "or")],
    ids=["off-bare", "or-bare", "off-quoted", "or-quoted"],
)
def test_vault_yaml_value_used(tmp_path, written: str, value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: ``vault.yaml``
    tier, nested key per assumption A5).

    ``off-bare`` is deliberate: YAML 1.1 loaders (PyYAML) read a bare ``off``
    as the boolean ``false``.  A user writes ``term_fallback: off``; the spec
    names the value ``off``; so the bare form must resolve to ``off`` too.
    This is the author's reading of the spec and is listed as a spec gap.
    """
    surface.write_vault_yaml(tmp_path, written)
    assert surface.resolve(vault_root=tmp_path) == value


def test_explicit_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting (supplementary: argument before
    environment).
    """
    monkeypatch.setenv(SETTING_ENV, "or")
    assert surface.resolve("off") == "off"
    monkeypatch.setenv(SETTING_ENV, "off")
    assert surface.resolve("or") == "or"


def test_env_beats_vault_yaml(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Requirement: FTS term fallback setting (supplementary: environment
    before ``vault.yaml``).
    """
    surface.write_vault_yaml(tmp_path, "or")
    monkeypatch.setenv(SETTING_ENV, "off")
    assert surface.resolve(vault_root=tmp_path) == "off"


def test_explicit_beats_vault_yaml(tmp_path) -> None:
    """Requirement: FTS term fallback setting (supplementary: argument before
    ``vault.yaml``).
    """
    surface.write_vault_yaml(tmp_path, "or")
    assert surface.resolve("off", vault_root=tmp_path) == "off"


def test_env_or_switches_provider_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting (supplementary: the environment
    tier reaches the provider -- with ``or`` set only in the environment, the
    probe query falls back and finds the ``filaments`` document).
    """
    monkeypatch.setenv(SETTING_ENV, "or")
    assert "doc_strands" in _probe(), f"实际结果：{_probe()!r}"


def test_explicit_off_beats_env_or_on_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting (supplementary: an explicit
    ``off`` argument wins over ``or`` in the environment, at the provider).
    """
    monkeypatch.setenv(SETTING_ENV, "or")
    assert _probe("off") == []


def test_explicit_or_beats_env_off_on_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting (supplementary: an explicit
    ``or`` argument wins over ``off`` in the environment, at the provider).
    """
    monkeypatch.setenv(SETTING_ENV, "off")
    assert "doc_strands" in _probe("or"), f"实际结果：{_probe('or')!r}"
