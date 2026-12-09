"""R10 / I16, I17, M23, M24, M25. Loopback only.

Imports of names added in r10 stay inside the tests, so running this file on
``48d2cb64`` shows which trigger fails rather than one collection error.

On ``48d2cb64`` an options or conversations anchor that is also referenced
elsewhere still sends the price written inside it, and an alias expansion
past 8 MiB of scalar bytes still loads.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memfw.conversations.service import read_config
from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from tests.conversation_fixtures import isolated_home  # noqa: F401
from tests.test_conv_trunc_r7 import _assert_refused, _run

_MONEY = "    price_in_per_mtok: {pin}\n    price_out_per_mtok: 0\n    max_run_cost_usd: 10\n"


@pytest.fixture(autouse=True)
def _home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


def _options_copied(pin: str) -> str:
    return (
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options: &o\n"
        "    base_url: {{URL}}\n"
        "    max_output_tokens: 1\n"
        "    max_run_tokens: 1000000\n" + _MONEY.format(pin=pin) + "x-copy: *o\n"
    )


def _conversations_copied(pin: str) -> str:
    return (
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations: &c\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options:\n"
        "    base_url: {{URL}}\n"
        "    max_output_tokens: 1\n"
        "    max_run_tokens: 1000000\n" + _MONEY.format(pin=pin) + "x-copy: *c\n"
    )


@pytest.mark.parametrize("pin", ["017", "0.28", '"0.28"'])
def test_i16_copied_options_anchor_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str
) -> None:
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, _options_copied(pin))
    _assert_refused(report, jobs, sent, status)
    text = (root / "vault.yaml").read_text(encoding="utf-8")
    assert "bad-float" not in text


@pytest.mark.parametrize("pin", ["017", "0.28", '"0.28"'])
def test_i16_copied_conversations_anchor_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str
) -> None:
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, _conversations_copied(pin))
    _assert_refused(report, jobs, sent, status)
    assert "bad-float" not in (root / "vault.yaml").read_text(encoding="utf-8")


def test_i16_unused_options_anchor_still_passes_the_spelling(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "conversations:\n"
        + "  backend: extractive\n"
        + "  options: &o\n"
        + "    price_in_per_mtok: 0.28\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 10\n",
        encoding="utf-8",
    )
    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "0.28"
    raw = Repository(root).read_config()
    assert raw["conversations"]["options"]["price_in_per_mtok"] == 0.28


def test_m23_nonspecific_tag_is_bad_option(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "conversations:\n"
        + "  backend: extractive\n"
        + "  options:\n"
        + "    price_in_per_mtok: ! 0.28\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 10\n",
        encoding="utf-8",
    )
    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "bad-float"


def test_m24_configure_ignores_sentinel_outside_money_keys(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    path = root / "vault.yaml"
    raw = repository.read_config()
    raw["x-note"] = "bad-float"
    repository.configure(raw)
    assert "bad-float" in path.read_text(encoding="utf-8")
    stored = repository.read_config()
    stored["conversations"] = {"options": {"price_in_per_mtok": "bad-float"}}
    before = path.read_bytes()
    with pytest.raises(IntegrityError, match="sentinel_value"):
        repository.configure(stored)
    assert path.read_bytes() == before


def test_i17_expanded_bytes_over_8_mib_are_bad_option(tmp_path: Path) -> None:
    ALIAS_EXPANSION_BYTE_CAP = 8 * 1024 * 1024
    leaf = "z" * 2000
    body = (
        f"schema_version: 1\na0: &a0 [{', '.join([leaf] * 100)}]\na1: [{', '.join(['*a0'] * 50)}]\n"
    )
    assert len(body.encode("utf-8")) < 1_048_576
    assert 2000 * 100 * 50 > ALIAS_EXPANSION_BYTE_CAP
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(IntegrityError, match="yaml_alias_expansion_limit"):
        Repository(root).read_config()


def test_i17_file_over_1_mib_is_config_error(tmp_path: Path) -> None:
    leaf = "y" * 4000
    body = (
        "schema_version: 1\n"
        f"a0: &a0 [{', '.join([leaf] * 1000)}]\n"
        f"a1: [{', '.join(['*a0'] * 998)}]\n"
    )
    assert len(body.encode("utf-8")) > 1_048_576
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(IntegrityError, match="config_error"):
        Repository(root).read_config()


def test_service_read_uses_the_snapshot_not_a_second_text_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "vault.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "conversations:\n  backend: extractive\n",
        encoding="utf-8",
    )
    reads = {"n": 0}
    real = Path.read_text

    def wrapped(self: Path, *args: object, **kwargs: object) -> str:
        if self == path:
            reads["n"] += 1
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", wrapped)
    config, vault = read_config(root)
    assert vault == root.resolve()
    assert config["conversations"]["backend"] == "extractive"
    assert reads["n"] == 0


def test_dry_run_json_stops_at_the_byte_cap() -> None:
    from memfw.cli import _bounded_budget_json

    small = _bounded_budget_json({"budget_level": "10MB"})
    assert json.loads(small)["budget_level"] == "10MB"
    huge = {"k": ["x" * 1000] * 9000}
    with pytest.raises(IntegrityError, match="yaml_alias_expansion_limit"):
        _bounded_budget_json(huge)


def _byte_bomb_vault(tmp_path: Path) -> Path:
    """A valid vault whose vault.yaml unfolds past the 8 MiB alias byte cap."""

    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "vault.yaml"
    leaf = "z" * 2000
    path.write_text(
        path.read_text(encoding="utf-8")
        + f"a0: &a0 [{', '.join([leaf] * 100)}]\na1: [{', '.join(['*a0'] * 50)}]\n",
        encoding="utf-8",
    )
    return root


def test_limit_refusal_is_a_snapshot_code_not_an_exception(tmp_path: Path) -> None:
    from memfw.core.vault_yaml import VaultYamlReadError, read_vault_yaml

    root = _byte_bomb_vault(tmp_path)
    snapshot = read_vault_yaml(root)
    assert snapshot.config is None
    assert snapshot.error_code == "config_unreadable"
    assert snapshot.generation is not None
    with pytest.raises(VaultYamlReadError, match="yaml_alias_expansion_limit"):
        snapshot.checked_config()
    recursive = tmp_path / "recursive"
    Repository(recursive).init()
    path = recursive / "vault.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "r: &r [*r]\n", encoding="utf-8")
    assert read_vault_yaml(recursive).error_code == "config_unreadable"
    with pytest.raises(IntegrityError, match="recursive YAML anchor"):
        Repository(recursive).read_config()


def test_mcp_gateway_survives_an_alias_bomb_vault(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from memfw.mcp.server import Gateway
    from tests.test_wire_fleet_notes_gateway import _rpc

    root = _byte_bomb_vault(tmp_path)
    gateway = Gateway(root, clearance="public", app="probe")
    envelope = _rpc(
        gateway,
        "tools/call",
        {"name": "memory_search", "arguments": {"query": "x"}},
        capsys=capsys,
    )["result"]
    # The server stays up and answers with the 0.8.1 envelope.
    assert envelope["isError"] is True
    assert envelope["content"] == [{"type": "text", "text": "config_error"}]


_MCP_REFUSED = {
    # name: (vault.yaml tail, fragments that must not reach the MCP client)
    "alias-limit": (
        f"a0: &a0 [{', '.join(['z' * 2000] * 100)}]\na1: [{', '.join(['*a0'] * 50)}]\n",
        ("yaml_alias_expansion_limit", "bad_option", "zzzz", "a0", "a1"),
    ),
    "recursive-anchor": (
        "x-loop: &r [*r]\n",
        ("recursive", "YAML anchor", "x-loop", "bad_option"),
    ),
    "money-brought-in": (
        "x-d: &d {price_in_per_mtok: 017}\n"
        "conversations:\n  backend: extractive\n  options:\n"
        "    <<: *d\n    price_out_per_mtok: 0\n    max_run_cost_usd: 10\n",
        ("price_in_per_mtok", "017", "bad-float", "x-d", "sentinel", "bad_option"),
    ),
}


@pytest.mark.parametrize("case", sorted(_MCP_REFUSED))
def test_mcp_never_echoes_a_refused_vault_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """Ruling after r10: MCP answers ``config_error`` only, never the refusal text."""

    from memfw.mcp.server import Gateway
    from tests.test_wire_fleet_notes_gateway import _rpc

    tail, fragments = _MCP_REFUSED[case]
    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "vault.yaml"
    path.write_text(path.read_text(encoding="utf-8") + tail, encoding="utf-8")
    gateway = Gateway(root, clearance="public", app="probe")
    for req_id, (tool, args) in enumerate(
        (
            ("memory_search", {"query": "x"}),
            ("conversations_list", {}),
            ("memory_get", {"memory_id": "missing"}),
        ),
        start=2,
    ):
        response = _rpc(
            gateway,
            "tools/call",
            {"name": tool, "arguments": args},
            capsys=capsys,
            req_id=req_id,
        )
        text = json.dumps(response, ensure_ascii=False)
        for fragment in fragments:
            assert fragment not in text, (case, tool, fragment)
        if case != "money-brought-in" and tool == "memory_search":
            assert response["result"] == {
                "content": [{"type": "text", "text": "config_error"}],
                "isError": True,
            }


def test_cli_and_read_config_keep_the_refusal_text(tmp_path: Path) -> None:
    from memfw.core.vault_yaml import VaultYamlReadError

    root = _byte_bomb_vault(tmp_path)
    with pytest.raises(VaultYamlReadError, match="bad_option: yaml_alias_expansion_limit") as e:
        Repository(root).read_config()
    assert e.value.reason == "bad_option"
    with pytest.raises(IntegrityError, match="yaml_alias_expansion_limit"):
        read_config(root)


def test_adapter_reader_reports_config_unreadable_for_a_bomb(tmp_path: Path) -> None:
    import yaml

    from memfw.ports.vault_yaml_io import VaultConfigReadError, read_adapter_vault_config

    root = _byte_bomb_vault(tmp_path)
    with pytest.raises(VaultConfigReadError) as caught:
        read_adapter_vault_config(root, yaml, lambda _config: "private")
    assert caught.value.code == "config_unreadable"


def test_m25_an_edit_after_the_single_read_does_not_change_the_money(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bytes, the mapping and the money spellings come from one read.

    On ``48d2cb64`` the service read vault.yaml a second time for the money
    spellings; an edit between the two reads turned a merged ``017`` into 15.
    """

    from memfw.conversations import service
    from memfw.ports import vault_yaml_io

    root = tmp_path / "vault"
    Repository(root).init()
    path = root / "vault.yaml"
    base = path.read_text(encoding="utf-8")
    merged = base + (
        "x-d: &d {price_in_per_mtok: 017}\n"
        "conversations:\n  backend: extractive\n  options:\n"
        "    <<: *d\n    price_out_per_mtok: 0\n    max_run_cost_usd: 10\n"
    )
    direct = base + (
        "conversations:\n  backend: extractive\n  options:\n"
        "    price_in_per_mtok: 017\n    price_out_per_mtok: 0\n    max_run_cost_usd: 10\n"
    )
    real_parse = vault_yaml_io.parse_vault_text
    real_pass = service._pass_conversation_money

    def edit_then_parse(text: str, yaml_module: object) -> object:
        path.write_text(direct, encoding="utf-8")
        return real_parse(text, yaml_module)

    def edit_then_pass(config: dict, overrides: dict | None = None) -> dict:
        path.write_text(direct, encoding="utf-8")
        return real_pass(config, overrides)

    for name, target, replacement in (
        ("parse_vault_text", vault_yaml_io, edit_then_parse),
        ("_pass_conversation_money", service, edit_then_pass),
    ):
        path.write_text(merged, encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(target, name, replacement)
            config, _vault = read_config(root)
        assert config["conversations"]["options"]["price_in_per_mtok"] == "bad-float", name
