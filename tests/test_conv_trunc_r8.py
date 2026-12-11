"""R8 / I13, M18, M19. Loopback only. No call reaches a real provider.

On ``fe4e3b1f`` the brought-in money cases send, the 7-layer alias sample does
not return within a second, and a deep list is reported as a recursive anchor.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from tests.conversation_fixtures import isolated_home  # noqa: F401
from tests.test_conv_trunc_r7 import _assert_refused, _header, _run

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _home(isolated_home: Path) -> Path:  # noqa: F811
    return isolated_home


def _fanout(depth: int = 7, fan: int = 10) -> str:
    """The audit probe: ``depth`` alias layers, ``fan`` copies each, plus ``x0``."""

    lines = ["schema_version: 1", "x0: &a0 [" + ", ".join(["1"] * fan) + "]"]
    for index in range(1, depth + 1):
        lines.append(f"x{index}: &a{index} [" + ", ".join([f"*a{index - 1}"] * fan) + "]")
    return "\n".join(lines) + "\n"


def test_i13_merge_octal_is_bad_option_and_the_source_keeps_yaml11(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``017`` merged into a price is refused. The anchored mapping still reads 15."""

    document = (
        "x-defaults: &d\n"
        "  price_in_per_mtok: 017\n"
        "  price_out_per_mtok: 0\n"
        "  max_run_cost_usd: 10\n" + _header("{{URL}}", max_output=1) + "    <<: *d\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["x-defaults"]["price_in_per_mtok"] == 15
    assert isinstance(raw["x-defaults"]["price_in_per_mtok"], int)


def test_i13_merge_hex_is_bad_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = (
        "x-defaults: &d\n"
        "  price_in_per_mtok: 0x10\n"
        "  price_out_per_mtok: 0\n"
        "  max_run_cost_usd: 10\n" + _header("{{URL}}", max_output=1) + "    <<: *d\n"
    )
    report, jobs, sent, status, _root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)


def test_i13_merge_quoted_string_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merged quoted price is refused. The anchored mapping keeps the string."""

    document = (
        "x-defaults: &d\n"
        "  price_in_per_mtok: '0.28'\n" + _header("{{URL}}", max_output=1) + "    <<: *d\n"
        "    price_out_per_mtok: 0.42\n"
        "    max_run_cost_usd: 10\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["x-defaults"]["price_in_per_mtok"] == "0.28"


def test_merged_non_money_key_stays_a_float(tmp_path: Path) -> None:
    """``timeout_s`` rides along in the merge and keeps its YAML type."""

    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text(
        "schema_version: 1\n"
        "x-defaults: &d\n"
        "  price_in_per_mtok: '0.28'\n"
        "  timeout_s: 1.5\n"
        "conversations:\n"
        "  options:\n"
        "    <<: *d\n",
        encoding="utf-8",
    )
    raw = Repository(root).read_config()
    assert isinstance(raw["conversations"]["options"]["timeout_s"], float)
    assert raw["conversations"]["options"]["timeout_s"] == 1.5
    assert isinstance(raw["x-defaults"]["timeout_s"], float)
    from memfw.conversations.service import read_config

    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "bad-float"


def test_i13_merge_int_output_price_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-defaults: &d\n"
        "  price_out_per_mtok: 0\n" + _header("{{URL}}", max_output=1) + "    <<: *d\n"
        "    price_in_per_mtok: 0.28\n"
        "    max_run_cost_usd: 10\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["conversations"]["options"]["price_in_per_mtok"] == 0.28
    assert isinstance(raw["conversations"]["options"]["price_in_per_mtok"], float)
    from memfw.conversations.service import read_config

    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "0.28"
    assert config["conversations"]["options"]["price_out_per_mtok"] == "bad-float"


def test_i13_merge_quoted_cap_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-defaults: &d\n"
        "  max_run_cost_usd: '10'\n" + _header("{{URL}}", max_output=1) + "    <<: *d\n"
        "    price_in_per_mtok: 0.28\n"
        "    price_out_per_mtok: 0.42\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["conversations"]["options"]["price_in_per_mtok"] == 0.28
    assert isinstance(raw["conversations"]["options"]["price_out_per_mtok"], float)
    from memfw.conversations.service import read_config

    config, _vault = read_config(root)
    assert config["conversations"]["options"]["price_in_per_mtok"] == "0.28"
    assert config["conversations"]["options"]["price_out_per_mtok"] == "0.42"
    assert config["conversations"]["options"]["max_run_cost_usd"] == "bad-float"


def test_i13_shared_anchor_octal_is_bad_option_and_the_other_key_stays_int(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: &p 017\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 10\n"
        + "retrieval_extra:\n"
        + "  count: *p\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["retrieval_extra"]["count"] == 15
    assert isinstance(raw["retrieval_extra"]["count"], int)


def test_i13_shared_anchor_hex_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-anchor:\n"
        "  n: &p 0x10\n" + _header("{{URL}}", max_output=1) + "    price_in_per_mtok: *p\n"
        "    price_out_per_mtok: 0\n"
        "    max_run_cost_usd: 10\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["x-anchor"]["n"] == 16
    assert isinstance(raw["x-anchor"]["n"], int)


def test_i13_aliased_quoted_string_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-anchor:\n"
        "  weight: &p '0.28'\n" + _header("{{URL}}", max_output=1) + "    price_in_per_mtok: *p\n"
        "    price_out_per_mtok: 0\n"
        "    max_run_cost_usd: 1\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert raw["x-anchor"]["weight"] == "0.28"


def test_i13_aliased_explicit_float_in_range_is_bad_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = (
        "x-anchor:\n"
        "  weight: &p !!float 0.28\n"
        + _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: *p\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 1\n"
    )
    report, jobs, sent, status, root = _run(tmp_path, monkeypatch, document)
    _assert_refused(report, jobs, sent, status)
    raw = Repository(root).read_config()
    assert isinstance(raw["x-anchor"]["weight"], float)
    assert raw["x-anchor"]["weight"] == 0.28


def test_direct_octal_stays_decimal_text_and_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A price written on the key keeps the scalar text. ``017`` is 17 and is in range."""

    document = (
        _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: 017\n"
        + "    price_out_per_mtok: 0\n"
        + "    max_run_cost_usd: 10\n"
    )
    _report, _jobs, _sent, status, root = _run(tmp_path, monkeypatch, document)
    assert status["state"] == "ready"
    assert status.get("reason") != "unavailable:bad_option"
    from memfw.conversations.service import read_config

    config, _vault = read_config(root)
    loaded = config["conversations"]["options"]["price_in_per_mtok"]
    assert loaded == "017"


def test_direct_quoted_string_still_sends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = (
        _header("{{URL}}", max_output=1)
        + "    price_in_per_mtok: '0.28'\n"
        + "    price_out_per_mtok: '0.42'\n"
        + "    max_run_cost_usd: '10'\n"
    )
    _report, _jobs, _sent, status, _root = _run(tmp_path, monkeypatch, document)
    assert status["state"] == "ready"
    assert status.get("reason") != "unavailable:bad_option"


def test_m18_seven_layer_fanout_is_bad_option_within_a_second(tmp_path: Path) -> None:
    text = _fanout()
    assert len(text.encode("utf-8")) == 470
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text(text, encoding="utf-8")
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from memfw.core.errors import IntegrityError\n"
        "from memfw.core.repository import Repository\n"
        "try:\n"
        "    Repository(Path(sys.argv[1])).read_config()\n"
        "except IntegrityError as exc:\n"
        "    sys.stdout.write(str(exc))\n"
        "    raise SystemExit(0)\n"
        "sys.stdout.write('NO_ERROR')\n"
        "raise SystemExit(2)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src") + (
        (":" + env["PYTHONPATH"]) if env.get("PYTHONPATH") else ""
    )
    started = time.perf_counter()
    try:
        done = subprocess.run(
            [sys.executable, "-c", code, str(root)],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError("read_config still running after 2s") from exc
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, elapsed
    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr)
    assert done.stdout == "bad_option: yaml_alias_expansion_limit"


def test_m18_a_single_alias_still_loads(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text(
        "schema_version: 1\nname: &n demo\nother: *n\n", encoding="utf-8"
    )
    config = Repository(root).read_config()
    assert config["name"] == "demo"
    assert config["other"] == "demo"


def test_m19_deep_nesting_without_an_anchor_says_nested_too_deep(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text(
        "schema_version: 1\nx: " + ("[" * 3000) + ("]" * 3000) + "\n", encoding="utf-8"
    )
    with pytest.raises(IntegrityError, match="嵌套过深") as caught:
        Repository(root).read_config()
    assert "recursive" not in str(caught.value)


def test_m16_recursive_anchor_message_stays(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "vault.yaml").write_text("schema_version: 1\nx-loop: &a [*a]\n", encoding="utf-8")
    with pytest.raises(IntegrityError, match="recursive YAML anchor"):
        Repository(root).read_config()


def test_m18_child_import_path_is_this_tree() -> None:
    """The fan-out child must import this worktree, not another checkout's memfw."""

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
