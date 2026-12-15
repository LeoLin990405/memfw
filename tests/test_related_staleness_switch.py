"""D3 tests for privacy.related_from_vault switch and vault row hydration."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from memfw.core.errors import MemfwError
from memfw.core.repository import Repository
from memfw.mcp.protocol import _exception_message
from memfw.runtime.memories import RelatedSwitchError


def test_related_from_vault_enabled_defaults_and_yaml_bools() -> None:
    from memfw.runtime.memories import related_from_vault_enabled

    assert related_from_vault_enabled({}) is True
    assert related_from_vault_enabled(None) is True
    assert related_from_vault_enabled("not-a-dict") is True
    assert related_from_vault_enabled({"privacy": "off"}) is True
    assert related_from_vault_enabled({"privacy": None}) is True
    assert related_from_vault_enabled({"privacy": {}}) is True
    assert related_from_vault_enabled({"privacy": {"related_from_vault": True}}) is True
    assert related_from_vault_enabled({"privacy": {"related_from_vault": False}}) is False

    # YAML 1.1 booleans via yaml.safe_load
    assert (
        related_from_vault_enabled(yaml.safe_load("privacy:\n  related_from_vault: no\n")) is False
    )
    assert (
        related_from_vault_enabled(yaml.safe_load("privacy:\n  related_from_vault: off\n")) is False
    )
    assert (
        related_from_vault_enabled(yaml.safe_load("privacy:\n  related_from_vault: yes\n")) is True
    )
    assert (
        related_from_vault_enabled(yaml.safe_load("privacy:\n  related_from_vault: on\n")) is True
    )


@pytest.mark.parametrize("bad", ["false", "true", "y", "n", 0, 1, None, [], {}])
def test_related_from_vault_enabled_non_bool_raises_config_error(bad: object) -> None:
    from memfw.runtime.memories import related_from_vault_enabled

    with pytest.raises(RelatedSwitchError, match="^config_error$"):
        related_from_vault_enabled({"privacy": {"related_from_vault": bad}})


def test_related_unavailable_error_passes_protocol_verbatim() -> None:
    from memfw.runtime.memories import RelatedUnavailableError

    exc = RelatedUnavailableError()
    assert isinstance(exc, MemfwError)
    assert str(exc) == "related_unavailable"
    assert _exception_message(exc, Path("/tmp/synthetic-vault")) == "related_unavailable"


def test_visible_related_rows_from_vault_hydrates_title_and_path(tmp_path: Path) -> None:
    from memfw.runtime.memories import visible_related_rows_from_vault

    repo = Repository(tmp_path / "vault")
    repo.init()
    repo.add("合成标题甲", "body a", memory_id="m-pub", privacy="public")
    repo.add("合成标题丁", "body b", memory_id="m-sh", privacy="shared")
    repo.add("合成标题丙", "body c", memory_id="m-priv", privacy="local-private")

    raw_rows = [
        {"source": "notes", "id": "n1.md", "methods": ["lexical"], "score": 2.0, "evidence": []},
        {
            "source": "memory",
            "id": "m-missing",
            "methods": ["lexical"],
            "score": 1.5,
            "evidence": [],
        },
        {
            "source": "memory",
            "id": "m-priv",
            "title": "泄露旧标题",
            "path": "wrong/path.md",
            "methods": ["lexical"],
            "score": 1.0,
            "evidence": [],
        },
        {
            "source": "memory",
            "id": "m-sh",
            "title": "他库旧标题",
            "path": "memories/stale.md",
            "methods": ["lexical"],
            "score": 0.5,
            "evidence": [{"direction": "outgoing", "method": "lexical"}],
        },
    ]
    kept = visible_related_rows_from_vault(
        repo, raw_rows, lambda doc: doc.privacy != "local-private"
    )
    assert len(kept) == 1
    assert kept[0]["id"] == "m-sh"
    assert kept[0]["title"] == "合成标题丁"
    assert kept[0]["path"] == "memories/m-sh.md"
    assert kept[0]["score"] == 0.5
    assert kept[0]["methods"] == ["lexical"]
    # Input row must not be mutated
    assert raw_rows[3]["title"] == "他库旧标题"
