"""Unified missing-privacy reading and the read-only privacy audit."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.privacy_audit import REMOTE_ENTRANCES, audit_report, impact_count
from memfw.core.repository import Repository
from memfw.ports.privacy import config_flag, effective_level, missing_like, unified_read_level

RUNNER = CliRunner()


def test_missing_like_covers_every_empty_form_and_not_real_strings() -> None:
    assert missing_like(None, present=False)
    assert missing_like(None, present=True)
    assert missing_like("")
    assert missing_like("   ")
    assert missing_like(1)
    assert missing_like(["public"])
    assert missing_like(True)
    assert not missing_like("none")
    assert not missing_like("null")
    assert not missing_like("public")
    assert not missing_like("secret")


def test_unified_flag_defaults_off_inside_the_helper() -> None:
    assert unified_read_level(None, present=False, unified=False) == effective_level(
        None, present=False
    )
    assert unified_read_level(None, present=False, unified=True) == "local-private"
    assert unified_read_level("secret", unified=True) == "unknown"
    assert unified_read_level("public", unified=True) == "public"


def test_only_a_real_false_turns_a_switch_off() -> None:
    assert config_flag(None, "privacy", "missing_default_unified", default=True) is True
    assert config_flag({}, "privacy", "missing_default_unified", default=True) is True
    assert config_flag({"privacy": "no"}, "privacy", "missing_default_unified", default=True)
    assert config_flag(
        {"privacy": {"missing_default_unified": "false"}},
        "privacy",
        "missing_default_unified",
        default=True,
    )
    assert (
        config_flag(
            {"privacy": {"missing_default_unified": False}},
            "privacy",
            "missing_default_unified",
            default=True,
        )
        is False
    )


def _write(root: Path, name: str, front: str) -> None:
    directory = root / "memories"
    directory.mkdir(exist_ok=True)
    (directory / f"{name}.md").write_text(f"---\n{front}\n---\nbody of {name}\n", encoding="utf-8")


def test_audit_counts_missing_not_explicit_public(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    for name in ("a", "b", "c"):
        _write(repository.root, name, "title: synthetic")
    _write(repository.root, "p1", "title: synthetic\nprivacy: public")
    _write(repository.root, "p2", "title: synthetic\nprivacy: public")
    _write(
        repository.root,
        "tagged",
        "title: synthetic\ntags:\n  - privacy:local-private",
    )
    assert impact_count(repository.root, "local-private") == 3
    report = audit_report(repository.root, "local-private")
    assert set(report["entries"]) == set(REMOTE_ENTRANCES)
    assert set(report["entries"].values()) == {3}
    rendered = json.dumps(report)
    for secret in ("body of a", "synthetic", str(repository.root)):
        assert secret not in rendered
    before = repository.events_path.read_bytes()
    result = RUNNER.invoke(app, ["privacy", "audit", "--root", str(repository.root), "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["entries"]["fleet_memory_search"] == 3
    assert repository.events_path.read_bytes() == before
