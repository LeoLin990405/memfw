"""Vault readers honor the mapping pairs of merge sources and preserve tagged values."""

from pathlib import Path

import pytest
import yaml

from memfw.core.vault_yaml import read_vault_yaml
from memfw.index import readonly


@pytest.mark.parametrize(
    "document",
    [
        "<<: !!set {fixture: null}",
        "base: &base !!set {fixture: null}\n<<: *base\n'<<': literal",
        "template: &template !!set {shared: null}\n<<: *template\nshared: explicit",
        "value: !!set {a: null, b: null}",
    ],
)
def test_tagged_mapping_matches_safe_load(tmp_path: Path, document: str) -> None:
    (tmp_path / "vault.yaml").write_text(document, encoding="utf-8")
    expected = yaml.safe_load(document)
    assert read_vault_yaml(tmp_path).checked_config() == expected
    assert readonly._standalone_vault_config(tmp_path) == expected


@pytest.mark.parametrize(
    "document",
    [
        "tagged: !!set {duplicate: null, duplicate: null}",
        "<<: !!set {duplicate: null, duplicate: null}",
        "tagged: !!set [not-a-mapping]",
    ],
)
def test_invalid_tagged_mapping_returns_fixed_error(tmp_path: Path, document: str) -> None:
    (tmp_path / "vault.yaml").write_text(document, encoding="utf-8")
    assert read_vault_yaml(tmp_path).error_code == "config_unreadable"
    with pytest.raises(readonly.ServiceError, match="^config_error$"):
        readonly._standalone_vault_config(tmp_path)
