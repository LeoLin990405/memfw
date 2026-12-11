"""R9 / I14, I15, alias-expansion cap, explicit tags. Loopback only.

On ``82d2cd43`` an options, conversations, or root mapping brought in by an
alias or a merge still sends; ``read_config`` already contains ``bad-float``
and a later write stores it; the 293-byte 4×10 fan-out and a 1000-entry merge
are refused.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from memfw.conversations.service import read_config
from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from tests.conversation_fixtures import isolated_home  # noqa: F401
from tests.test_conv_trunc_r7 import _assert_refused, _run
from tests.test_conv_trunc_r8 import _fanout

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


def _share(url: str) -> str:
    return (
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        f"  options:\n"
        f"    base_url: {url}\n"
        "    max_output_tokens: 1\n"
        "    max_run_tokens: 1000000\n"
    )


def _money(pin: str, pout: str = "0", cap: str = "10") -> str:
    return (
        f"    price_in_per_mtok: {pin}\n"
        f"    price_out_per_mtok: {pout}\n"
        f"    max_run_cost_usd: {cap}\n"
    )


def test_i14_options_alias_is_bad_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = (
        "x-opts: &o\n"
        "  base_url: {{URL}}\n"
        "  max_output_tokens: 1\n"
        "  max_run_tokens: 1000000\n"
        "  price_in_per_mtok: 0x10\n"
        "  price_out_per_mtok: 0\n"
        "  max_run_cost_usd: 10\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options: *o\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["conversations"]["options"]["price_in_per_mtok"] == 16
    assert "bad-float" not in str(raw["conversations"]["options"])


def test_i14_conversations_alias_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-conv: &c\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options:\n"
        "    base_url: {{URL}}\n"
        "    max_output_tokens: 1\n"
        "    max_run_tokens: 1000000\n"
        "    price_in_per_mtok: '0.28'\n"
        "    price_out_per_mtok: 0\n"
        "    max_run_cost_usd: 10\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations: *c\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["conversations"]["options"]["price_in_per_mtok"] == "0.28"


def test_i14_conversations_merge_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-conv: &c\n"
        "  options:\n"
        "    base_url: {{URL}}\n"
        "    max_output_tokens: 1\n"
        "    max_run_tokens: 1000000\n"
        "    price_in_per_mtok: 017\n"
        "    price_out_per_mtok: 0\n"
        "    max_run_cost_usd: '0.0045'\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  <<: *c\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
    )
    report, jobs, sent, status, _root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)


def test_i14_root_merge_is_bad_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = (
        "x-root: &r\n"
        "  conversations:\n"
        "    backend: memfw_adapter_deepseek:factory\n"
        "    cloud: true\n"
        "    options:\n"
        "      base_url: {{URL}}\n"
        "      max_output_tokens: 1\n"
        "      max_run_tokens: 1000000\n"
        "      price_in_per_mtok: 017\n"
        "      price_out_per_mtok: 0\n"
        "      max_run_cost_usd: '10'\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "<<: *r\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["x-root"]["conversations"]["options"]["price_in_per_mtok"] == 15


@pytest.mark.parametrize("literal", ["!!float 0.28", "!!str 0.28", "!!int 17"])
def test_explicit_tag_on_a_direct_price_is_bad_option(
    literal: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _share("{{URL}}") + _money(literal)
    report, jobs, sent, status, _root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)


def test_unused_anchor_on_a_direct_price_still_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _share("{{URL}}") + _money("&p 0.28", pout="0", cap="10")
    _report, _jobs, _sent, status, root = _run(tmp_path, monkeypatch, document)
    assert status["state"] == "ready"
    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "0.28"


def test_explicit_key_overrides_a_merged_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # v0.8.1 rejects a repeated own key. The merge supplies 017; the one direct
    # price_in replaces it. price_out and the cap stay direct so the load is ready.
    document = (
        "x-defaults: &d\n"
        "  price_in_per_mtok: 017\n"
        + _share("{{URL}}")
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 10\n"
        + "    <<: *d\n"
        + "    price_in_per_mtok: 0.28\n"
    )
    _report, _jobs, _sent, status, root = _run(tmp_path, monkeypatch, document)
    assert status["state"] == "ready"
    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "0.28"
    raw = Repository(root).read_config()
    assert raw["x-defaults"]["price_in_per_mtok"] == 15


def _vault(tmp_path: Path, extra: str) -> tuple[Repository, Path]:
    root = tmp_path / "vault"
    repository = Repository(root)
    repository.init()
    path = root / "vault.yaml"
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")
    return repository, path


_MERGED = (
    "x-defaults: &d\n"
    "  price_in_per_mtok: 0.27\n"
    "  price_out_per_mtok: 1.10\n"
    "conversations:\n"
    "  backend: memfw_adapter_deepseek:factory\n"
    "  options:\n"
    "    <<: *d\n"
    "    max_run_cost_usd: 2\n"
)


def test_i15_read_config_keeps_merged_prices_and_writes_do_too(tmp_path: Path) -> None:
    repository, path = _vault(tmp_path, _MERGED)
    raw = repository.read_config()
    assert raw["conversations"]["options"]["price_in_per_mtok"] == 0.27
    assert isinstance(raw["conversations"]["options"]["price_out_per_mtok"], float)
    assert "bad-float" not in path.read_text(encoding="utf-8")
    raw["new_privacy_default"] = "shared"
    repository.configure(raw)
    raw = repository.read_config()
    raw["budget_level"] = "100MB"
    repository.configure(raw)
    repository.ensure_vault_id()
    text = path.read_text(encoding="utf-8")
    assert "bad-float" not in text
    assert "0.27" in text
    assert "1.1" in text


def test_i15_configure_refuses_a_sentinel_and_does_not_write(tmp_path: Path) -> None:
    repository, path = _vault(tmp_path, _MERGED)
    before = path.read_bytes()
    raw = repository.read_config()
    raw["conversations"]["options"]["price_in_per_mtok"] = "bad-float"
    with pytest.raises(IntegrityError, match="sentinel_value"):
        repository.configure(raw)
    assert path.read_bytes() == before


def test_fanout_4_by_10_loads_and_7_by_10_is_named(tmp_path: Path) -> None:
    shallow = tmp_path / "shallow"
    shallow.mkdir()
    text = _fanout(depth=4, fan=10)
    assert len(text.encode("utf-8")) == 293
    (shallow / "vault.yaml").write_text(text, encoding="utf-8")
    assert Repository(shallow).read_config()["x4"][0][0][0][0][0] == 1

    deep = tmp_path / "deep"
    deep.mkdir()
    (deep / "vault.yaml").write_text(_fanout(depth=7, fan=10), encoding="utf-8")
    with pytest.raises(IntegrityError, match="yaml_alias_expansion_limit"):
        Repository(deep).read_config()


def test_thousand_entry_merge_loads(tmp_path: Path) -> None:
    defaults = "x-defaults: &d\n" + "".join(f"  k{i}: v{i}\n" for i in range(50))
    projects = "projects:\n" + "".join(f"  p{i}: {{<<: *d, name: p{i}}}\n" for i in range(1000))
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text("schema_version: 1\n" + defaults + projects, encoding="utf-8")
    config = Repository(root).read_config()
    assert config["projects"]["p999"]["k49"] == "v49"
    assert config["projects"]["p999"]["name"] == "p999"


def test_one_alias_beside_a_large_list_loads(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    body = "schema_version: 1\na: &a 1\nb: *a\nbig: [" + ",".join(["1"] * 110_000) + "]\n"
    (root / "vault.yaml").write_text(body, encoding="utf-8")
    config = Repository(root).read_config()
    assert config["a"] == 1
    assert config["b"] == 1
    assert len(config["big"]) == 110_000


def test_depth_over_64_with_an_alias_is_named_and_without_one_still_loads(tmp_path: Path) -> None:
    nested = "[" * 80 + "1" + "]" * 80
    with_alias = tmp_path / "alias"
    with_alias.mkdir()
    (with_alias / "vault.yaml").write_text(
        "schema_version: 1\na: &a 1\nb: *a\nx: " + nested + "\n", encoding="utf-8"
    )
    with pytest.raises(IntegrityError, match="yaml_nesting_too_deep"):
        Repository(with_alias).read_config()

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "vault.yaml").write_text("schema_version: 1\nx: " + nested + "\n", encoding="utf-8")
    assert Repository(plain).read_config()["schema_version"] == 1


def test_child_imports_this_tree() -> None:
    code = "import memfw, sys; sys.stdout.write(memfw.__file__)\n"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    done = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == str(REPO / "src" / "memfw" / "__init__.py")
