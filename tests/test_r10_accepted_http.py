"""The source-only HTTP reader uses the vault YAML construction rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from memfw.index import readonly


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("x: !!bool synthetic-value", None),
        ("x: !!timestamp synthetic-value", None),
        ("base: &a {keep: 7}\n<<: *a\nkeep: 2", 2),
        ("a: &a {keep: 7}\nb: &b {keep: 2}\n<<: [*a, *b]", 7),
        ("keep: 7\nkeep: 2", None),
    ],
)
def test_http_reader_tag_errors_and_source_mapping_precedence(
    tmp_path: Path, text: str, expected: int | None,
) -> None:
    (tmp_path / "vault.yaml").write_text(text, encoding="utf-8")
    if expected is None:
        with pytest.raises(readonly.ServiceError, match="^config_error$") as error:
            readonly._standalone_vault_config(tmp_path)
        assert error.value.code == "config_error"
    else:
        config = readonly._standalone_vault_config(tmp_path)
        assert config is not None and config["keep"] == expected
