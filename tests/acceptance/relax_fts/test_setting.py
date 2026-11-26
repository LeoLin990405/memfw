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

The entry points are E1-E6 of ``_relaxfts_surface`` (named by the spec since
A219-1); round 1 had to assume them.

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


def _assert_config_error(exc: BaseException, *extra_paths: str, value: str | None = None) -> None:
    message = str(exc)
    # Whitespace variants of an allowed word (" or ") are substrings of any
    # message that lists the allowed values, so they cannot be checked here.
    if value is not None and value.strip() and value.strip() not in surface.ALLOWED_VALUES:
        assert value not in message, f"错误信息回显了输入值 {value!r}（规范 A219-3 不许）：{message!r}"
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
    THEN the effective value is ``off`` -- read through the resolver (E3).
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
    latest point (E1; spec A219-2 allows either, before any FTS statement).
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

    The same through the resolver (E3).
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
    [("or", "or"), ('"off"', "off"), ('"or"', "or")],
    ids=["or-bare", "off-quoted", "or-quoted"],
)
def test_vault_yaml_value_used(tmp_path, written: str, value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: ``vault.yaml``
    tier, nested key per E5).

    Round 1 had an ``off-bare`` case expecting ``off``; spec A219-4 (Leo
    2026-11-25) rejects a bare ``off`` instead, so that case moved to
    ``test_bare_off_in_vault_yaml_rejected``.  A bare ``or`` is not a YAML 1.1
    boolean word and stays a string.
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


# --------------------------------------------------------------------------- #
# Round 2 (spec amended by Leo 2026-11-25, A219-2/3/4)
# --------------------------------------------------------------------------- #
def test_invalid_env_value_rejected_before_any_fts_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting
    Scenario: invalid value rejected

    "... and no FTS statement has been executed before the error" (A219-2):
    the connection's SQLite trace holds no ``MATCH`` statement when the
    configuration error surfaces.
    """
    monkeypatch.setenv(SETTING_ENV, "maybe")
    connection = sqlite3.connect(":memory:")
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        with pytest.raises(ValueError) as caught:
            provider = surface.make_provider(connection, PROBE_DOCUMENTS)
            surface.search(provider, PROBE_QUERY)
        _assert_config_error(caught.value, value="maybe")
        assert surface.match_strings(statements) == [], f"报错前已执行 FTS 语句：{statements!r}"
    finally:
        connection.close()


def test_invalid_env_value_rejected_by_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting
    Scenario: invalid value rejected

    Setup = constructing the provider, the kernel or the runtime (A219-2).
    The provider is built first with a valid explicit ``off``; constructing
    ``RecallKernel`` while the environment says ``maybe`` must raise, before
    any FTS statement.
    """
    connection = sqlite3.connect(":memory:")
    statements: list[str] = []
    try:
        provider = surface.make_provider(connection, PROBE_DOCUMENTS, term_fallback="off")
        connection.set_trace_callback(statements.append)
        monkeypatch.setenv(SETTING_ENV, "maybe")
        with pytest.raises(ValueError) as caught:
            surface.make_kernel(provider)
        _assert_config_error(caught.value, value="maybe")
        assert surface.match_strings(statements) == [], f"报错前已执行 FTS 语句：{statements!r}"
    finally:
        connection.close()


def test_invalid_env_value_rejected_by_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Requirement: FTS term fallback setting
    Scenario: invalid value rejected

    The runtime path (E4): ``MEMFW_RECALL_FTS_TERM_FALLBACK=maybe`` and a
    made-up vault directory -- setup raises, no path in the message.
    """
    vault = tmp_path / "vault-made-up"
    vault.mkdir()
    monkeypatch.setenv(SETTING_ENV, "maybe")
    with pytest.raises(ValueError) as caught:
        surface.resolve(vault_root=vault)
    _assert_config_error(caught.value, str(vault), str(tmp_path), "vault-made-up", value="maybe")


@pytest.mark.parametrize("value", ["OR", "Off", "oR", "OFF", " or ", "or ", " "])
def test_case_variants_rejected_explicit(value: str) -> None:
    """Requirement: FTS term fallback setting
    Scenario: case variants rejected, empty environment variable unset

    Explicit argument ``OR`` / ``Off`` (and other case or whitespace variants)
    raise the configuration error at the provider (A219-3: case-sensitive,
    not stripped).
    """
    connection = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ValueError) as caught:
            surface.make_provider(connection, PROBE_DOCUMENTS, term_fallback=value)
        _assert_config_error(caught.value, value=value)
    finally:
        connection.close()


@pytest.mark.parametrize("value", ["OR", "Off"])
def test_case_variants_rejected_explicit_kernel(value: str) -> None:
    """Requirement: FTS term fallback setting
    Scenario: case variants rejected, empty environment variable unset

    The kernel's explicit argument ``fts_term_fallback`` (E2) rejects them too.
    """
    connection = sqlite3.connect(":memory:")
    try:
        provider = surface.make_provider(connection, PROBE_DOCUMENTS)
        with pytest.raises(ValueError) as caught:
            surface.make_kernel(provider, fts_term_fallback=value)
        _assert_config_error(caught.value, value=value)
    finally:
        connection.close()


@pytest.mark.parametrize("value", ["OR", "Off", " or ", " "])
def test_case_variants_rejected_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Requirement: FTS term fallback setting
    Scenario: case variants rejected, empty environment variable unset

    ``MEMFW_RECALL_FTS_TERM_FALLBACK`` set to ``OR`` / ``Off`` -- or to a
    non-empty whitespace value (A219-3) -- raises at provider setup and in
    the resolver.
    """
    monkeypatch.setenv(SETTING_ENV, value)
    connection = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ValueError) as caught:
            surface.make_provider(connection, PROBE_DOCUMENTS)
        _assert_config_error(caught.value, value=value)
    finally:
        connection.close()
    with pytest.raises(ValueError) as caught_resolver:
        surface.resolve()
    _assert_config_error(caught_resolver.value, value=value)


@pytest.mark.parametrize("value", ['"OR"', '"Off"'])
def test_case_variants_rejected_vault_yaml(tmp_path, value: str) -> None:
    """Requirement: FTS term fallback setting (supplementary: the same case
    variants, quoted, in ``vault.yaml`` are rejected by the runtime).
    """
    surface.write_vault_yaml(tmp_path, value)
    with pytest.raises(ValueError) as caught:
        surface.resolve(vault_root=tmp_path)
    _assert_config_error(caught.value, str(tmp_path), value=value.strip('"'))


def test_empty_env_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting
    Scenario: case variants rejected, empty environment variable unset

    ``MEMFW_RECALL_FTS_TERM_FALLBACK=""`` is treated as unset: no error, the
    resolver gives the default ``off`` and the provider does not fall back.
    """
    monkeypatch.setenv(SETTING_ENV, "")
    assert surface.resolve() == "off"
    assert _probe() == []


def test_empty_env_does_not_override_vault_yaml(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Requirement: FTS term fallback setting
    Scenario: case variants rejected, empty environment variable unset

    Being unset, the empty environment variable lets the ``vault.yaml`` tier
    decide: ``"or"`` in ``vault.yaml`` wins over ``""`` in the environment.
    """
    surface.write_vault_yaml(tmp_path, '"or"')
    monkeypatch.setenv(SETTING_ENV, "")
    assert surface.resolve(vault_root=tmp_path) == "or"


def test_empty_env_keeps_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement: FTS term fallback setting (supplementary: the empty
    environment variable does not disturb an explicit ``or``).
    """
    monkeypatch.setenv(SETTING_ENV, "")
    assert "doc_strands" in _probe("or")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "开发尖端 gemini/relax-fts-all-terms @ fa3aefd1 上实测：裸 off 被拒绝、类型和无路径都对，"
        "但信息仍是固定的 \"recall.fts.term_fallback must be 'off' or 'or'\"，"
        "没有规范 A219-4 要求补的「值必须是带引号的字符串」；修好后 XPASS 会让本条变红，届时删掉此标记"
    ),
)
def test_bare_off_in_vault_yaml_rejected(tmp_path) -> None:
    """Requirement: FTS term fallback setting
    Scenario: bare off in vault.yaml rejected

    ``vault.yaml`` has ``recall: {fts: {term_fallback: off}}`` without quotes
    and nothing else is set: recall setup (the runtime, E4) raises the
    configuration error, and the message says the value must be a quoted
    string, still without any path (A219-4).  Replaces round 1's
    ``test_vault_yaml_value_used[off-bare]``, which expected ``off``.
    """
    vault = tmp_path / "vault-made-up"
    vault.mkdir()
    surface.write_vault_yaml(vault, "off")
    with pytest.raises(ValueError) as caught:
        surface.resolve(vault_root=vault)
    _assert_config_error(caught.value, str(vault), str(tmp_path), "vault-made-up")
    message = str(caught.value).lower()
    assert "quot" in message or "引号" in message, f"错误信息没有说明值必须是带引号的字符串：{caught.value}"


def test_bare_off_rejected_as_config_error(tmp_path) -> None:
    """Requirement: FTS term fallback setting
    Scenario: bare off in vault.yaml rejected

    Rejected without the "quoted string" wording check: the error is a
    configuration error with no path.  Kept apart so the type and the wording
    are reported separately.
    """
    surface.write_vault_yaml(tmp_path, "off")
    with pytest.raises(ValueError) as caught:
        surface.resolve(vault_root=tmp_path)
    _assert_config_error(caught.value, str(tmp_path))
