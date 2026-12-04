"""TDD regression tests for write_gate.mode YAML boolean off/false/true handling (rev=31 D2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.meta.wiring import parse_write_gate_mode, resolve_write_gate_mode
from memfw.ports.write_gate import (
    detect_configured_write_gate_mode,
    parse_write_gate_mode_literal,
    resolve_default_write_gate_hook,
)


def _write_vault_yaml(tmp_path: Path, name: str, yaml_text: str) -> Path:
    vault = tmp_path / name
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "vault.yaml").write_text(yaml_text, encoding="utf-8")
    return vault


def test_registered_write_gate_uses_the_config_read_diagnostic(tmp_path: Path) -> None:
    vault = _write_vault_yaml(tmp_path, "bad_gate", "#" * 1_048_577)
    with pytest.raises(IntegrityError, match="^config_error$"):
        resolve_default_write_gate_hook(vault)


@pytest.mark.parametrize(
    "yaml_text",
    [
        "runtime:\n  write_gate:\n    mode: off\n",
        "runtime:\n  write_gate:\n    mode: Off\n",
        "runtime:\n  write_gate:\n    mode: OFF\n",
        "runtime:\n  write_gate:\n    mode: oFf\n",
        "runtime:\n  write_gate:\n    mode: false\n",
        "runtime:\n  write_gate:\n    mode: False\n",
        "runtime:\n  write_gate:\n    mode: FALSE\n",
        "runtime:\n  write_gate:\n    mode: no\n",
        "runtime:\n  write_gate:\n    mode: No\n",
        "runtime:\n  write_gate:\n    mode: NO\n",
        "runtime: {write_gate: {mode: off}}\n",
        "runtime: {write_gate: {mode: false}}\n",
        "runtime: {write_gate: {mode: no}}\n",
        "runtime:\n  write_gate: {mode: off}\n",
        "runtime:\n  write_gate:\n    mode: 'off'\n",
        'runtime:\n  write_gate:\n    mode: "off"\n',
    ],
)
def test_unquoted_and_quoted_off_resolve_to_off(tmp_path: Path, yaml_text: str) -> None:
    vault = _write_vault_yaml(tmp_path, "v_off", yaml_text)
    assert resolve_write_gate_mode(vault, environ={}) == "off"
    assert detect_configured_write_gate_mode(vault, environ={}) == "off"


def test_quoted_shadow_and_enforce_unchanged(tmp_path: Path) -> None:
    for mode in ("shadow", "enforce"):
        vault = _write_vault_yaml(
            tmp_path,
            f"v_{mode}",
            f'runtime:\n  write_gate:\n    mode: "{mode}"\n',
        )
        assert resolve_write_gate_mode(vault, environ={}) == mode
        assert detect_configured_write_gate_mode(vault, environ={}) == mode


@pytest.mark.parametrize(
    "yaml_text",
    [
        "runtime:\n  write_gate:\n    mode: true\n",
        "runtime:\n  write_gate:\n    mode: True\n",
        "runtime:\n  write_gate:\n    mode: TRUE\n",
        "runtime:\n  write_gate:\n    mode: on\n",
        "runtime:\n  write_gate:\n    mode: On\n",
        "runtime:\n  write_gate:\n    mode: ON\n",
        "runtime:\n  write_gate:\n    mode: yes\n",
        "runtime:\n  write_gate:\n    mode: Yes\n",
        "runtime:\n  write_gate:\n    mode: YES\n",
        "runtime: {write_gate: {mode: true}}\n",
        "runtime: {write_gate: {mode: on}}\n",
    ],
)
def test_boolean_true_in_yaml_rejected_with_allowed_values_and_quote_hint(
    tmp_path: Path, yaml_text: str
) -> None:
    vault = _write_vault_yaml(tmp_path, "v_true", yaml_text)
    for fn in (resolve_write_gate_mode, detect_configured_write_gate_mode):
        with pytest.raises(ValueError) as excinfo:
            fn(vault, environ={})
        msg = str(excinfo.value)
        for allowed in ("off", "shadow", "enforce"):
            assert allowed in msg
        assert "quote" in msg.lower()
        assert str(tmp_path) not in msg
        assert "/" not in msg


@pytest.mark.parametrize(
    "yaml_text",
    [
        "runtime:\n  write_gate:\n    mode: n\n",
        "runtime:\n  write_gate:\n    mode: N\n",
        "runtime:\n  write_gate:\n    mode: FaLsE\n",
        "runtime:\n  write_gate:\n    mode: nO\n",
        "runtime:\n  write_gate:\n    mode: y\n",
        "runtime:\n  write_gate:\n    mode: Y\n",
        "runtime:\n  write_gate:\n    mode: oN\n",
        "runtime:\n  write_gate:\n    mode: tRuE\n",
        "runtime:\n  write_gate:\n    mode: yEs\n",
        "runtime: {write_gate: {mode: n}}\n",
        "runtime: {write_gate: {mode: FaLsE}}\n",
        "runtime:\n  write_gate:\n    mode:\n",
        "runtime:\n  write_gate:\n    mode:   # comment\n",
        "runtime:\n  write_gate:\n    mode:\n      nested: enforce\n",
        "runtime:\n  write_gate:\n    mode: |\n      invalid\n",
        "runtime:\n  write_gate:\n    mode: null\n",
        "runtime:\n  write_gate:\n    mode: ~\n",
        "runtime: {write_gate: {mode: null}}\n",
    ],
)
def test_yaml_non_boolean_edge_and_empty_mode_fail_closed_in_both_parsers(
    tmp_path: Path, yaml_text: str
) -> None:
    vault = _write_vault_yaml(tmp_path, "v_edge_fail", yaml_text)
    for fn in (resolve_write_gate_mode, detect_configured_write_gate_mode):
        with pytest.raises(ValueError):
            fn(vault, environ={})


def test_direct_bool_mode_literal_parsing() -> None:
    assert parse_write_gate_mode_literal(False) == "off"
    assert parse_write_gate_mode(False) == "off"

    for fn in (parse_write_gate_mode_literal, parse_write_gate_mode):
        with pytest.raises(ValueError) as excinfo:
            fn(True)
        msg = str(excinfo.value)
        for allowed in ("off", "shadow", "enforce"):
            assert allowed in msg
        assert "quote" in msg.lower()


@pytest.mark.parametrize(
    "bad",
    [
        0,
        0.0,
        1,
        "",
        "   ",
        None,
        "false",
        "no",
        "true",
        "on",
        "yes",
        "strict",
        [],
        {},
    ],
)
def test_non_boolean_falsy_and_invalid_strings_still_rejected(bad: object) -> None:
    for fn in (parse_write_gate_mode_literal, parse_write_gate_mode):
        with pytest.raises(ValueError):
            fn(bad)


def test_env_string_false_still_rejected_and_tighten_only_preserved(tmp_path: Path) -> None:
    vault_off = _write_vault_yaml(
        tmp_path, "v_tight_off", "runtime:\n  write_gate:\n    mode: off\n"
    )
    assert resolve_write_gate_mode(vault_off, environ={"MEMFW_WRITE_GATE_MODE": "enforce"}) == (
        "enforce"
    )
    assert (
        detect_configured_write_gate_mode(vault_off, environ={"MEMFW_WRITE_GATE_MODE": "shadow"})
        == "shadow"
    )
    for bad_env in ("false", "no", "true", "on", "yes"):
        with pytest.raises(ValueError):
            resolve_write_gate_mode(vault_off, environ={"MEMFW_WRITE_GATE_MODE": bad_env})
        with pytest.raises(ValueError):
            detect_configured_write_gate_mode(
                vault_off, environ={"MEMFW_WRITE_GATE_MODE": bad_env}
            )

    vault_enforce = _write_vault_yaml(
        tmp_path, "v_tight_enf", "runtime:\n  write_gate:\n    mode: enforce\n"
    )
    assert resolve_write_gate_mode(vault_enforce, mode=False, environ={}) == "enforce"  # type: ignore[arg-type]
    assert (
        detect_configured_write_gate_mode(vault_enforce, mode=False, environ={})  # type: ignore[arg-type]
        == "enforce"
    )

    vault_true = _write_vault_yaml(
        tmp_path, "v_tight_true", "runtime:\n  write_gate:\n    mode: true\n"
    )
    with pytest.raises(ValueError):
        resolve_write_gate_mode(vault_true, environ={"MEMFW_WRITE_GATE_MODE": "enforce"})
    with pytest.raises(ValueError):
        detect_configured_write_gate_mode(vault_true, environ={"MEMFW_WRITE_GATE_MODE": "enforce"})
