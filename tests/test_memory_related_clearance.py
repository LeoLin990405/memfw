"""G6 ``fix-memory-related-clearance``: ``memfw memory-related`` honours the clearance.

Developer unit tests (the acceptance suite is written separately from the spec).
Synthetic vaults only; every memory shares the marker words so the lexical
related projection links them all.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.repository import Repository
from memfw.related import RelatedIndex
from tests._cli_output import strip_ansi

MARK = "zephyrquartz lanternfold marker"
REMOTE = "public,shared"
ENV_KEYS = (
    "MEMFW_MCP_CLEARANCE",
    "MEMFW_TENANT",
    "MEMFW_ALLOWED_SOURCES",
    "MEMFW_APP",
    "MEMFW_MCP_FLEET_COMPAT",
    "MEMFW_EMBEDDING_URL",
    "MEMFW_USAGE_SIGNAL",
    "MEMFW_RECORD_ACCESS",
    "MEMFW_CATALOG_EMBEDDER_RELATED",
)


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _patch_frontmatter(path: Path, updates: dict[str, Any], drop: tuple[str, ...] = ()) -> None:
    text = path.read_text(encoding="utf-8")
    _, front, body = text.split("---\n", 2)
    data = yaml.safe_load(front)
    for key in drop:
        data.pop(key, None)
    data.update(updates)
    path.write_text(
        "---\n" + yaml.safe_dump(data, allow_unicode=True, sort_keys=False) + "---\n" + body,
        encoding="utf-8",
    )


def _vault(tmp_path: Path, extra: dict[str, Any] | None = None) -> Repository:
    """m-pub public, m-sh shared, m-priv local-private, plus ``extra`` raw privacy values."""

    repo = Repository(tmp_path / "v")
    repo.init()
    repo.add("Pub " + MARK, MARK + " alpha", memory_id="m-pub", privacy="public")
    repo.add("Shared " + MARK, MARK + " beta", memory_id="m-sh", privacy="shared")
    repo.add("Priv " + MARK, MARK + " secretkiwi", memory_id="m-priv", privacy="local-private")
    for memory_id, value in (extra or {}).items():
        repo.add("Odd " + memory_id + " " + MARK, MARK + " odd", memory_id=memory_id,
                 privacy="public")
        path = repo.root / "memories" / f"{memory_id}.md"
        if value is _MISSING:
            _patch_frontmatter(path, {}, drop=("privacy",))
        else:
            _patch_frontmatter(path, {"privacy": value})
    RelatedIndex(repo.root / ".memfw-related.sqlite").rebuild_memory(repo)
    return repo


_MISSING = object()


def _cli(repo: Repository, memory_id: str, *extra: str, root: bool = True) -> Any:
    args = ["memory-related", memory_id, "--related-db", str(repo.root / ".memfw-related.sqlite")]
    if root:
        args += ["--root", str(repo.root)]
    return CliRunner().invoke(app, [*args, *extra])


def _ids(result: Any) -> list[str]:
    assert result.exit_code == 0, (result.stdout, result.stderr)
    return [row["id"] for row in json.loads(result.stdout)["related"]]


def _vault_hashes(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        )
        for path in sorted(root.rglob("*"))
    }


# --- new behaviour: the CLI under a clearance -------------------------------------


def test_remote_clearance_drops_private_neighbour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _cli(repo, "m-pub")
    assert _ids(result) == ["m-sh"]
    assert "secretkiwi" not in result.stdout
    assert "Priv " not in result.stdout


def test_remote_clearance_withheld_subject_reads_as_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _cli(repo, "m-priv")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: Memory not found: m-priv\n"
    missing = _cli(repo, "m-nope")
    assert missing.exit_code == 2
    assert missing.stderr == "error: Memory not found: m-nope\n"


def test_public_clearance_also_drops_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public")
    assert _ids(_cli(repo, "m-pub")) == []


def test_full_local_clearance_keeps_all_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "local-private,shared,public")
    assert sorted(_ids(_cli(repo, "m-pub"))) == ["m-priv", "m-sh"]


def test_malformed_clearance_narrows_to_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "public,bogus")
    assert _ids(_cli(repo, "m-pub")) == []


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (_MISSING, False),
        (None, False),
        ("", False),
        ("   ", False),
        (7, False),
        (["public"], False),
        (True, False),
        ({"level": "public"}, False),
        ("confidential", False),
        ("PUBLIC", True),
        (" Public ", True),
    ],
    ids=["missing", "null", "empty", "blank", "int", "list", "bool", "map", "unknown",
         "upper", "spaced"],
)
def test_privacy_value_forms_follow_the_search_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: Any, shown: bool
) -> None:
    repo = _vault(tmp_path, {"m-odd": value})
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    assert ("m-odd" in _ids(_cli(repo, "m-pub"))) is shown
    # The same rule as ``memfw search`` under the same clearance.
    search = CliRunner().invoke(app, ["search", "lanternfold", "--root", str(repo.root)])
    assert search.exit_code == 0, search.stderr
    assert ("m-odd" in search.stdout) is shown


def test_legacy_public_default_admits_missing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path, {"m-odd": _MISSING, "m-blank": ""})
    config = repo.read_config()
    config["legacy_privacy_default"] = "public"
    repo.configure(config)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    ids = _ids(_cli(repo, "m-pub"))
    assert "m-odd" in ids
    search = CliRunner().invoke(app, ["search", "lanternfold", "--root", str(repo.root)])
    assert ("m-blank" in ids) is ("m-blank" in search.stdout)


def test_other_tenant_neighbour_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository(tmp_path / "v")
    repo.init()
    repo.add("A " + MARK, MARK + " a", memory_id="m-a", privacy="public", tenant="t-alpha")
    repo.add("B " + MARK, MARK + " b", memory_id="m-b", privacy="public", tenant="t-beta")
    repo.add("A2 " + MARK, MARK + " a2", memory_id="m-a2", privacy="public", tenant="t-alpha")
    RelatedIndex(repo.root / ".memfw-related.sqlite").rebuild_memory(repo)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    monkeypatch.setenv("MEMFW_TENANT", "t-alpha")
    assert _ids(_cli(repo, "m-a")) == ["m-a2"]
    other = _cli(repo, "m-b")
    assert other.exit_code == 2
    assert other.stdout == ""
    assert other.stderr == "error: memory is not visible in this tenant\n"


def test_stale_neighbour_gone_from_vault_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    (repo.root / "memories" / "m-sh.md").unlink()
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "local-private,shared,public")
    assert _ids(_cli(repo, "m-pub")) == ["m-priv"]


def test_limit_counts_only_visible_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    for index in range(4):
        repo.add(f"Priv{index} " + MARK, MARK + " hidden", memory_id=f"m-p{index}",
                 privacy="local-private")
    RelatedIndex(repo.root / ".memfw-related.sqlite").rebuild_memory(repo)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    assert _ids(_cli(repo, "m-pub", "--limit", "1")) == ["m-sh"]
    assert _ids(_cli(repo, "m-pub", "--limit", "0")) == []


def test_cleared_run_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _vault(tmp_path)
    before = _vault_hashes(repo.root)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _ids(_cli(repo, "m-pub"))
    _cli(repo, "m-priv")
    assert _vault_hashes(repo.root) == before


def test_unopenable_vault_fails_closed_without_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    nowhere = tmp_path / "not-a-vault"
    nowhere.mkdir()
    result = CliRunner().invoke(app, [
        "memory-related", "m-pub", "--related-db", str(repo.root / ".memfw-related.sqlite"),
        "--root", str(nowhere),
    ])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: vault_unavailable\n"
    (repo.root / "vault.yaml").write_text("privacy: [unclosed\n", encoding="utf-8")
    broken = _cli(repo, "m-pub")
    assert broken.exit_code == 2
    assert broken.stderr == "error: vault_unavailable\n"
    assert str(tmp_path) not in broken.stderr


def test_corrupt_projection_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    (repo.root / ".memfw-related.sqlite").write_bytes(b"not a sqlite database" * 64)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _cli(repo, "m-pub")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: related_unavailable\n"


def test_malformed_projection_rows_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    repo = _vault(tmp_path)
    db = repo.root / ".memfw-related.sqlite"
    connection = sqlite3.connect(db)
    connection.execute("UPDATE related_edges SET evidence='null'")
    connection.commit()
    connection.close()
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _cli(repo, "m-pub")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: related_unavailable\n"
    assert "Traceback" not in result.stderr


# --- rollback and unchanged paths ---------------------------------------------------


def test_no_clearance_output_is_unchanged_and_needs_no_vault(
    tmp_path: Path,
) -> None:
    repo = _vault(tmp_path)
    expected = json.dumps(
        {
            "memory_id": "m-pub",
            "related": RelatedIndex(repo.root / ".memfw-related.sqlite").related(
                "memory", "m-pub", limit=10
            ),
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    with_root = _cli(repo, "m-pub")
    without_root = _cli(repo, "m-pub", root=False)
    assert with_root.stdout == expected
    assert without_root.stdout == expected
    assert sorted(_ids(with_root)) == ["m-priv", "m-sh"]


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_clearance_means_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    repo = _vault(tmp_path)
    plain = _cli(repo, "m-pub").stdout
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", blank)
    assert _cli(repo, "m-pub").stdout == plain


def test_switch_false_restores_unfiltered_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    plain_pub = _cli(repo, "m-pub")
    plain_priv = _cli(repo, "m-priv")
    config = repo.read_config()
    config["privacy"] = {"related_clearance": False}
    repo.configure(config)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    assert _cli(repo, "m-pub").stdout == plain_pub.stdout
    off_priv = _cli(repo, "m-priv")
    assert (off_priv.exit_code, off_priv.stdout) == (plain_priv.exit_code, plain_priv.stdout)


@pytest.mark.parametrize(
    "privacy_section",
    [{"related_clearance": True}, {}, "related_clearance: false", ["related_clearance"]],
    ids=["true", "empty", "scalar", "list"],
)
def test_switch_true_or_absent_keeps_the_filter_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, privacy_section: Any
) -> None:
    repo = _vault(tmp_path)
    path = repo.root / "vault.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["privacy"] = privacy_section
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    assert _ids(_cli(repo, "m-pub")) == ["m-sh"]


def _write_switch(repo: Repository, literal: str) -> None:
    path = repo.root / "vault.yaml"
    base = path.read_text(encoding="utf-8")
    assert "privacy" not in base
    path.write_text(base + f"privacy:\n  related_clearance: {literal}\n", encoding="utf-8")


#: Present values that do not load (yaml.safe_load) as a Python bool (M-3n);
#: PyYAML reads ``y``/``n`` as strings.
NOT_A_BOOLEAN = [
    '"false"', "'false'", "'no'", "0", "1", "null", "~", "", "!!str false", "[false]",
    "{off: true}", "disabled", "n", "y",
]
#: Spellings safe_load reads as bool: the YAML 1.1 ones count too (ruling 16:5x).
BOOLEAN_OFF = ["false", "False", "FALSE", "no", "No", "off", "OFF", "!!bool 'false'"]
BOOLEAN_ON = ["true", "True", "yes", "on"]


@pytest.mark.parametrize("literal", NOT_A_BOOLEAN)
def test_switch_value_that_is_not_a_boolean_is_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    """M-3n: a present switch must load as a boolean; anything else is config_error."""

    repo = _vault(tmp_path)
    _write_switch(repo, literal)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    for memory_id in ("m-pub", "m-priv", "m-nope", "a/b"):
        _assert_fails_closed(_cli(repo, memory_id), "config_error", repo)


@pytest.mark.parametrize("literal", BOOLEAN_OFF + BOOLEAN_ON)
def test_switch_boolean_spellings_written_by_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    repo = _vault(tmp_path)
    plain = _cli(repo, "m-pub")
    _write_switch(repo, literal)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _cli(repo, "m-pub")
    if literal in BOOLEAN_OFF:
        assert (result.exit_code, result.stdout, result.stderr) == (
            plain.exit_code,
            plain.stdout,
            plain.stderr,
        )
    else:
        assert _ids(result) == ["m-sh"]


@pytest.mark.parametrize("literal", ["no", '"false"', "null"])
def test_bad_switch_is_not_read_without_a_clearance(tmp_path: Path, literal: str) -> None:
    """Without a clearance the switch is never read: the baseline output stays byte-identical."""

    repo = _vault(tmp_path)
    plain = _cli(repo, "m-pub")
    _write_switch(repo, literal)
    again = _cli(repo, "m-pub")
    assert (again.exit_code, again.stdout, again.stderr) == (
        plain.exit_code,
        plain.stdout,
        plain.stderr,
    )


def test_related_clearance_enabled_unit() -> None:
    from memfw.runtime.memories import RelatedSwitchError, related_clearance_enabled

    assert related_clearance_enabled({}) is True
    assert related_clearance_enabled(None) is True
    assert related_clearance_enabled({"privacy": "off"}) is True
    assert related_clearance_enabled({"privacy": {}}) is True
    assert related_clearance_enabled({"privacy": {"related_clearance": False}}) is False
    assert related_clearance_enabled({"privacy": {"related_clearance": True}}) is True
    for value in ("no", "false", 0, None, [], {}):
        with pytest.raises(RelatedSwitchError, match="^config_error$"):
            related_clearance_enabled({"privacy": {"related_clearance": value}})


def test_visible_related_rows_unit(tmp_path: Path) -> None:
    from memfw.runtime.memories import visible_related_rows

    repo = _vault(tmp_path)
    rows = [
        {"source": "memory", "id": "m-sh"},
        {"source": "notes", "id": "m-sh"},
        {"source": "memory", "id": "m-gone"},
        {"source": "memory", "id": "m-priv"},
        {"id": "m-pub"},
    ]
    kept = visible_related_rows(repo, rows, lambda doc: doc.privacy != "local-private")
    assert kept == [{"source": "memory", "id": "m-sh"}]


# --- guards: native MCP and Fleet already use the same rule ------------------------


def _mcp_related(gateway: Any, memory_id: str, capsys: pytest.CaptureFixture[str]) -> Any:
    capsys.readouterr()
    gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": "codex", "version": "1"}}})
    capsys.readouterr()
    gateway.handle({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "memory_related", "arguments": {"memory_id": memory_id}},
    })
    response = json.loads(capsys.readouterr().out.strip())
    return response["result"]


def test_native_mcp_and_cli_agree_under_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from memfw.mcp.server import Gateway

    repo = _vault(tmp_path, {"m-blank": "", "m-up": "PUBLIC"})
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _mcp_related(Gateway(repo.root), "m-pub", capsys)
    assert result["isError"] is False
    native_ids = [row["id"] for row in json.loads(result["content"][0]["text"])["related"]]
    assert sorted(native_ids) == ["m-sh", "m-up"]
    assert sorted(_ids(_cli(repo, "m-pub"))) == sorted(native_ids)
    withheld = _mcp_related(Gateway(repo.root), "m-priv", capsys)
    assert withheld["isError"] is True
    assert "secretkiwi" not in withheld["content"][0]["text"]


def test_fleet_related_uses_remote_clearance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from memfw.mcp.server import Gateway

    repo = _vault(tmp_path)
    config = repo.read_config()
    config["mcp"] = {"fleet_compat": True}
    repo.configure(config)
    result = _mcp_related(Gateway(repo.root, fleet_compat=True), "m-pub", capsys)
    assert result["isError"] is False
    assert [row["id"] for row in json.loads(result["content"][0]["text"])["related"]] == ["m-sh"]
    withheld = _mcp_related(Gateway(repo.root, fleet_compat=True), "m-priv", capsys)
    assert withheld["isError"] is True


# --- r2: audit I-A, I-B, M-1, M-4, M-6 and repeatability ----------------------------


def _set_item_column(repo: Repository, memory_id: str, column: str, value: object) -> None:
    import sqlite3

    connection = sqlite3.connect(repo.root / ".memfw-related.sqlite")
    connection.execute(
        f"UPDATE related_items SET {column}=? WHERE source='memory' AND id=?",  # noqa: S608
        (value, memory_id),
    )
    connection.commit()
    connection.close()


def _assert_fails_closed(result: Any, message: str, repo: Repository) -> None:
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {message}\n"
    assert "Traceback" not in result.stderr
    assert str(repo.root) not in result.stderr


@pytest.mark.parametrize("column", ["title", "path"])
def test_blob_row_field_fails_closed_under_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, column: str
) -> None:
    """I-A: a row field JSON cannot carry is ``related_unavailable``, not a traceback."""

    repo = _vault(tmp_path)
    _set_item_column(repo, "m-sh", column, b"\x00blob")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_fails_closed(_cli(repo, "m-pub"), "related_unavailable", repo)


def test_blob_evidence_method_fails_closed_under_clearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-A: serialization itself sits inside the fail-closed mapping."""

    import sqlite3

    repo = _vault(tmp_path)
    connection = sqlite3.connect(repo.root / ".memfw-related.sqlite")
    # Without a "method" key in the evidence JSON the raw column reaches the output.
    connection.execute("UPDATE related_edges SET method=?, evidence='{}'", (b"\x00blob",))
    connection.commit()
    connection.close()
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_fails_closed(_cli(repo, "m-pub"), "related_unavailable", repo)


def test_switch_off_ignores_unrelated_runtime_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-B: with the switch off, a setting the Runtime rejects cannot block the rollback."""

    repo = _vault(tmp_path)
    plain = {memory_id: _cli(repo, memory_id) for memory_id in ("m-pub", "m-priv")}
    config = repo.read_config()
    config["privacy"] = {"related_clearance": False}
    repo.configure(config)
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "bogus")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    for memory_id, expected in plain.items():
        off = _cli(repo, memory_id)
        assert (off.exit_code, off.stdout, off.stderr) == (
            expected.exit_code,
            expected.stdout,
            expected.stderr,
        )
    assert sorted(_ids(plain["m-pub"])) == ["m-priv", "m-sh"]


def test_switch_on_with_rejected_runtime_setting_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_RECALL_FTS_TERM_FALLBACK", "bogus")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_fails_closed(_cli(repo, "m-pub"), "vault_unavailable", repo)


def test_stale_projection_tenant_agrees_with_native_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """M-4: the CLI passes ``tenant=`` to the projection read, as MCP does."""

    from memfw.mcp.server import Gateway

    repo = _vault(tmp_path, {"m-up": "PUBLIC"})
    _set_item_column(repo, "m-sh", "tenant", "stale-other-tenant")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _mcp_related(Gateway(repo.root), "m-pub", capsys)
    assert result["isError"] is False
    native_ids = [row["id"] for row in json.loads(result["content"][0]["text"])["related"]]
    assert native_ids == ["m-up"]
    assert _ids(_cli(repo, "m-pub")) == native_ids


def test_stale_projection_subject_tenant_reads_empty_like_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from memfw.mcp.server import Gateway

    repo = _vault(tmp_path)
    _set_item_column(repo, "m-pub", "tenant", "stale-other-tenant")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    result = _mcp_related(Gateway(repo.root), "m-pub", capsys)
    assert json.loads(result["content"][0]["text"])["related"] == []
    assert _ids(_cli(repo, "m-pub")) == []


@pytest.mark.parametrize("bad_id", ["M-PUB", "", "a/b", "../vault", "m-pub\nx", "-x"])
def test_invalid_id_reads_as_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    """M-6: an id the vault cannot hold is ``Memory not found``, not ``related_unavailable``."""

    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    args = ["memory-related", "--related-db", str(repo.root / ".memfw-related.sqlite"),
            "--root", str(repo.root), "--", bad_id]
    result = CliRunner().invoke(app, args)
    from memfw.ports.types import MEMORY_ID_RE

    # A well-formed id (M-PUB) is looked up; a malformed one is echoed escaped.
    shown = bad_id if MEMORY_ID_RE.fullmatch(bad_id) else repr(bad_id)
    _assert_fails_closed(result, f"Memory not found: {shown}", repo)


def test_invalid_id_with_newline_cannot_forge_a_second_stderr_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-1n: an id carrying a newline is echoed escaped; stderr stays exactly one line."""

    repo = _vault(tmp_path)
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    forged = "m-pub\nerror: related_unavailable"
    args = ["memory-related", "--related-db", str(repo.root / ".memfw-related.sqlite"),
            "--root", str(repo.root), "--", forged]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1
    assert result.stderr == "error: Memory not found: 'm-pub\\nerror: related_unavailable'\n"


def test_help_adds_only_the_root_option() -> None:
    """M-1: the clearance note lives in a comment, not in the help text."""

    # Typer fixes FORCE_TERMINAL at import time (on under GitHub Actions), so
    # CliRunner output can carry style codes inside "--root"; drop them first.
    text = strip_ansi(
        CliRunner().invoke(app, ["memory-related", "--help"], terminal_width=200).stdout
    )
    assert "Read related current memories from the derived edge projection." in text
    assert "--root" in text
    assert "withheld memory" not in text
    assert "allowed sources" not in text


def _subprocess_run(args: list[str], env: dict[str, str]) -> tuple[int, bytes, bytes]:
    import subprocess
    import sys

    code = "import sys; from memfw.cli import app; sys.argv[0] = 'memfw'; app()"
    done = subprocess.run(  # noqa: S603 - fixed interpreter, synthetic vault
        [sys.executable, "-c", code, *args], env=env, capture_output=True, check=False,
        timeout=120,
    )
    return done.returncode, done.stdout, done.stderr


@pytest.mark.parametrize("clearance", [None, REMOTE])
def test_output_is_byte_stable_across_five_runs(
    tmp_path: Path, clearance: str | None
) -> None:
    """Decision 5: the same command five times (different hash seeds) prints the same bytes."""

    import os

    repo = _vault(tmp_path, {"m-up": "PUBLIC"})
    env = {key: value for key, value in os.environ.items()
           if key not in ENV_KEYS and "proxy" not in key.lower()}
    env["HOME"] = str(tmp_path / "home")
    if clearance is not None:
        env["MEMFW_MCP_CLEARANCE"] = clearance
    args = ["memory-related", "m-pub", "--related-db", str(repo.root / ".memfw-related.sqlite"),
            "--root", str(repo.root)]
    runs = []
    for seed in ("0", "1", "2", "3", "4"):
        runs.append(_subprocess_run(args, {**env, "PYTHONHASHSEED": seed}))
    assert runs[0][0] == 0, runs[0]
    assert json.loads(runs[0][1])["related"]
    assert all(run == runs[0] for run in runs[1:])


def test_subject_with_foreign_frontmatter_id_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M-6 boundary: a damaged file under the exact id is not reported as missing."""

    repo = _vault(tmp_path)
    _patch_frontmatter(repo.root / "memories" / "m-pub.md", {"id": "m-other"})
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", REMOTE)
    _assert_fails_closed(_cli(repo, "m-pub"), "related_unavailable", repo)
