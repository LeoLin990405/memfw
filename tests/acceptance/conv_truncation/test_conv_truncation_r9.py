"""Round-9 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

Written from the planner rulings 「依据复审 #8（Claude B，FAIL 82d2cd43）与验收
r8（Claude A，PASS 套件 33fe32fa）—— 2026-12-08」 in
``planner-rulings-conv-trunc-audit5-20261207.md``, black box and offline:

1. I14 -> 一律拒绝: when the ``options``, the ``conversations`` or the root
   mapping that holds a money key is brought in by an alias or a merge
   (``*x``, ``<<:``, ``!!merge``), every money key in it is ``bad_option``
   with no request -- whatever YAML reads the value as (int, YAML 1.1 int,
   quoted string, float).  Decided on the resolution chain of the value, not
   on the first path a node is visited by: a merge that supplies only
   non-money keys does not taint money written directly (controls).
2. I15: ``Repository.read_config()`` keeps the constructed values (as in
   v0.8.0/v0.8.1); the internal sentinel appears only in the conversation
   service.  Write-back paths (``memfw privacy new-default``, ``memfw budget
   configure``, the first ``vault_id``) keep the original prices; any write of
   the sentinel is refused and nothing reaches the disk.
3. 上限口径 (M20): only nodes produced by alias expansion count; a config
   without aliases is readable whatever its size; over the cap the error is
   ``bad_option: yaml_alias_expansion_limit`` (nesting:
   ``bad_option: yaml_nesting_too_deep``), explaining the cause without
   echoing content.  Validator A's 293-byte 4x10 sample and auditor B's
   1000-entry merge sample must read.
4. 口径: an explicit YAML tag (``!!float``, ``!!int``, ``!!str``, verbatim
   ``!<...>``) written on a money key is ``bad_option`` (fail-closed).

The closed state (no change in effect) is compared byte for byte with the
v0.8.1 release ``c2dfd5b3``: the golden values in ``golden_r9_v081.py`` were
captured there by ``capture_golden_r9.py``.

Nodes that are red on r8 ``82d2cd43`` carried ``xfail(strict=True)`` while
the suite was frozen on r8; the markers are removed for r9 (EXPECTED.md lists
them).  Everything is synthetic; the only sockets go to a loopback stand-in.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import conv_truncation_support as support
import golden_r9_v081 as golden
import pytest
from test_conv_truncation_r4 import (  # noqa: F401 -- fixtures are used by name
    PROBE_USAGE,
    M,
    RawEndpoint,
    endpoints,
    make_setup,
    reply_body,
)
from test_conv_truncation_r6 import _require, run_from_disk
from test_conv_truncation_r7 import _assert_refused_bad_option, _read_both, _write
from test_conv_truncation_r8 import fanout_yaml, read_in_child

#: Node ids (``test[param-id]``) red on r8 ``82d2cd43``.  While the suite was
#: frozen on r8 each of them carried ``xfail(strict=True, raises=AssertionError)``.
R8_RED: frozenset[str] = frozenset(
    {
        "test_alias_expansion_over_the_cap_names_the_reason",
        "test_auditor_b_1000_entry_merge_sample_reads",
        "test_configure_refuses_to_write_the_sentinel",
        "test_explicit_tag_on_money_is_bad_option[float-max_run_cost_usd]",
        "test_explicit_tag_on_money_is_bad_option[float-price_in_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[float-price_out_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[int-max_run_cost_usd]",
        "test_explicit_tag_on_money_is_bad_option[int-price_in_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[int-price_out_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[str-max_run_cost_usd]",
        "test_explicit_tag_on_money_is_bad_option[str-price_in_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[str-price_out_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[verbatim-float-max_run_cost_usd]",
        "test_explicit_tag_on_money_is_bad_option[verbatim-float-price_in_per_mtok]",
        "test_explicit_tag_on_money_is_bad_option[verbatim-float-price_out_per_mtok]",
        "test_large_plain_config_reads_with_or_without_one_alias[one-alias]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-max_run_cost_usd-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-max_run_cost_usd-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-max_run_cost_usd-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-max_run_cost_usd-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_in_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_in_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_in_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_in_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_out_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_out_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_out_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-alias-price_out_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-max_run_cost_usd-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-max_run_cost_usd-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-max_run_cost_usd-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-max_run_cost_usd-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_in_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_in_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_in_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_in_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_out_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_out_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_out_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-merge-price_out_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-max_run_cost_usd-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-max_run_cost_usd-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-max_run_cost_usd-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-max_run_cost_usd-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_in_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_in_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_in_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_in_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_out_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_out_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_out_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[conversations-tagged-merge-price_out_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-max_run_cost_usd-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-max_run_cost_usd-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-max_run_cost_usd-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-max_run_cost_usd-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_in_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_in_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_in_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_in_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_out_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_out_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_out_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[options-alias-price_out_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-max_run_cost_usd-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-max_run_cost_usd-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-max_run_cost_usd-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-max_run_cost_usd-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_in_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_in_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_in_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_in_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_out_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_out_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_out_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-merge-price_out_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-max_run_cost_usd-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-max_run_cost_usd-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-max_run_cost_usd-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-max_run_cost_usd-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_in_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_in_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_in_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_in_per_mtok-quoted-str]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_out_per_mtok-hex-0x10]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_out_per_mtok-int]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_out_per_mtok-octal-017]",
        "test_money_in_a_brought_in_mapping_is_bad_option[root-tagged-merge-price_out_per_mtok-quoted-str]",
        "test_nesting_over_64_in_a_file_with_aliases_is_too_deep",
        "test_read_config_keeps_brought_in_money_like_v081[merge-defaults]",
        "test_read_config_keeps_brought_in_money_like_v081[shared-anchor]",
        "test_sentinel_already_on_disk_is_not_written_back[budget]",
        "test_sentinel_already_on_disk_is_not_written_back[privacy]",
        "test_sentinel_already_on_disk_is_not_written_back[vault-id]",
        "test_validator_a_293_byte_4x10_sample_reads",
        "test_write_back_keeps_original_prices_like_v081[merge-defaults-budget]",
        "test_write_back_keeps_original_prices_like_v081[merge-defaults-privacy]",
        "test_write_back_keeps_original_prices_like_v081[merge-defaults-vault-id]",
        "test_write_back_keeps_original_prices_like_v081[root-merge-budget]",
        "test_write_back_keeps_original_prices_like_v081[root-merge-privacy]",
        "test_write_back_keeps_original_prices_like_v081[root-merge-vault-id]",
        "test_write_back_keeps_original_prices_like_v081[shared-anchor-budget]",
        "test_write_back_keeps_original_prices_like_v081[shared-anchor-privacy]",
        "test_write_back_keeps_original_prices_like_v081[shared-anchor-vault-id]",
    }
)

_R8_XFAIL = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="red on r8 82d2cd43; closed by r9 (rulings 依据复审 #8)",
)


def _p(test: str, *values: Any, id: str) -> Any:  # noqa: A002 -- pytest's name
    """``pytest.param`` carrying the r8 strict xfail when the node is in ``R8_RED``."""
    marks = [_R8_XFAIL] if f"{test}[{id}]" in R8_RED else []
    return pytest.param(*values, id=id, marks=marks)


def _r8(test: Any) -> Any:
    """The r8 strict xfail for an unparametrised test in ``R8_RED``."""
    return _R8_XFAIL(test) if test.__name__ in R8_RED else test


MONEY_KEYS = ("price_in_per_mtok", "price_out_per_mtok", "max_run_cost_usd")

#: The money keys not under test: YAML ints, which r8 passed through every
#: whole-mapping route (so each node isolates the key under test).
OTHERS = {"price_in_per_mtok": "0", "price_out_per_mtok": "1", "max_run_cost_usd": "10"}

#: Spelling per kind: (price spelling, limit spelling, expected safe_load value
#: for the price spelling, expected value for the limit spelling).
KINDS: dict[str, tuple[str, str, Any, Any]] = {
    "int": ("3", "10", 3, 10),
    "quoted-str": ("'0.28'", "'10'", "0.28", "10"),
    "float": ("0.28", "10.5", 0.28, 10.5),
    "hex-0x10": ("0x10", "0x10", 16, 16),
    "octal-017": ("017", "017", 15, 15),
}

_HEADER = (
    "schema_version: 1\n"
    "conversation_share:\n"
    "  enabled: true\n"
    "conversation_worker:\n"
    "  idle_minutes: 0\n"
)
_BACKEND = ("backend: memfw_adapter_deepseek:factory", "cloud: true")


def _block(lines: list[str], indent: int) -> str:
    pad = " " * indent
    return "".join(f"{pad}{line}\n" for line in lines)


def _non_money(url: str) -> list[str]:
    return [
        f"base_url: {json.dumps(url)}",
        f"max_output_tokens: {M}",
        "max_run_tokens: 10000000",
    ]


def _money(money: dict[str, str]) -> list[str]:
    return [f"{key}: {money[key]}" for key in MONEY_KEYS]


def route_text(route: str, url: str, money: dict[str, str]) -> str:
    """``vault.yaml`` text whose options (all of them, money included) reach
    ``conversations.options`` by ``route``."""
    opts = _non_money(url) + _money(money)
    conv_head = list(_BACKEND)
    if route == "direct":
        return (
            _HEADER + "conversations:\n" + _block(conv_head, 2) + "  options:\n" + _block(opts, 4)
        )
    if route in ("options-alias", "options-merge", "options-tagged-merge", "options-merge-list"):
        body = {
            "options-alias": "  options: *o\n",
            "options-merge": "  options:\n    <<: *o\n",
            "options-tagged-merge": "  options:\n    !!merge <<: *o\n",
            "options-merge-list": "  options:\n    <<: [*o]\n",
        }[route]
        return (
            "x-o: &o\n"
            + _block(opts, 2)
            + _HEADER
            + "conversations:\n"
            + _block(conv_head, 2)
            + body
        )
    conv_anchor = "x-c: &c\n" + _block(conv_head, 2) + "  options:\n" + _block(opts, 4)
    if route == "conversations-alias":
        return conv_anchor + _HEADER + "conversations: *c\n"
    if route == "conversations-merge":
        return conv_anchor + _HEADER + "conversations:\n  <<: *c\n"
    if route == "conversations-tagged-merge":
        return conv_anchor + _HEADER + "conversations:\n  !!merge <<: *c\n"
    root_anchor = (
        "x-r: &r\n  conversations:\n" + _block(conv_head, 4) + "    options:\n" + _block(opts, 6)
    )
    if route == "root-merge":
        return root_anchor + "<<: *r\n" + _HEADER
    if route == "root-tagged-merge":
        return root_anchor + "!!merge <<: *r\n" + _HEADER
    raise AssertionError(route)


ROUTES = (
    "options-alias",
    "options-merge",
    "options-tagged-merge",
    "options-merge-list",
    "conversations-alias",
    "conversations-merge",
    "conversations-tagged-merge",
    "root-merge",
    "root-tagged-merge",
)


def _write_route(setup: support.WorkerSetup, text: str) -> dict[str, Any]:
    import yaml

    path = setup.vault / "vault.yaml"
    path.write_text(text, encoding="utf-8")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded["conversations"]["options"]


def _new_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoints: Callable[..., RawEndpoint]
) -> tuple[support.WorkerSetup, RawEndpoint]:
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    setup = make_setup(tmp_path / "run", monkeypatch)
    endpoint = endpoints(lambda _i: reply_body(usage=PROBE_USAGE))
    return setup, endpoint


# ---------------------------------------------------------------------------
# I14: the mapping that holds the money key is brought in -> bad_option
# ---------------------------------------------------------------------------

I14_CASES = [
    _p(
        "test_money_in_a_brought_in_mapping_is_bad_option",
        route,
        key,
        kind,
        id=f"{route}-{key}-{kind}",
    )
    for route in ROUTES
    for key in MONEY_KEYS
    for kind in KINDS
]


@pytest.mark.parametrize(("route", "key", "kind"), I14_CASES)
def test_money_in_a_brought_in_mapping_is_bad_option(
    route: str,
    key: str,
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I14: the ``options`` / ``conversations`` / root mapping holding the
    money keys reaches the config by an alias, a ``<<:`` merge (also a merge
    list and an explicit ``!!merge`` tag); the key under test has the spelling
    of ``kind`` (the others are plain ints).  Two passes from disk, each
    ``unavailable:bad_option``, no request, nothing spent.

    Written directly (``route == direct``) the int / quoted / float spellings
    are sent and ``0x10`` is ``bad_option`` (round-8 controls), so the route
    alone must explain the refusal.  Audit #8: on ``82d2cd43`` int, YAML 1.1
    int and quoted string were sent through the alias / merge of a whole
    mapping (``017`` as 15, ``0x10`` as 16); floats were refused by the
    service.
    """
    price, limit, price_value, limit_value = KINDS[kind]
    money = {**OTHERS, key: limit if key == "max_run_cost_usd" else price}
    expected = limit_value if key == "max_run_cost_usd" else price_value
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    loaded = _write_route(setup, route_text(route, endpoint.url, money))
    _require(loaded.get(key) == expected and type(loaded.get(key)) is type(expected), loaded)
    _require(loaded.get("base_url") == endpoint.url, loaded)
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


def _control_text(name: str, url: str) -> str:
    money = _money(
        {"price_in_per_mtok": "0.28", "price_out_per_mtok": "0.42", "max_run_cost_usd": "10"}
    )
    if name == "direct":
        return route_text("direct", url, dict(zip(MONEY_KEYS, ("0.28", "0.42", "10"), strict=True)))
    if name == "options-merge-supplies-only-non-money":
        return (
            "x-o: &o\n"
            + _block(_non_money(url), 2)
            + _HEADER
            + "conversations:\n"
            + _block(list(_BACKEND), 2)
            + "  options:\n    <<: *o\n"
            + _block(money, 4)
        )
    if name == "conversations-merge-supplies-only-backend":
        return (
            "x-c: &c\n"
            + _block(list(_BACKEND), 2)
            + _HEADER
            + "conversations:\n  <<: *c\n  options:\n"
            + _block(_non_money(url) + money, 4)
        )
    if name == "root-merge-supplies-only-non-conversation-keys":
        return (
            "x-r: &r\n  conversation_share:\n    enabled: true\n"
            "<<: *r\n"
            "schema_version: 1\n"
            "conversation_worker:\n  idle_minutes: 0\n"
            "conversations:\n"
            + _block(list(_BACKEND), 2)
            + "  options:\n"
            + _block(_non_money(url) + money, 4)
        )
    raise AssertionError(name)


@pytest.mark.parametrize(
    "name",
    [
        "direct",
        "options-merge-supplies-only-non-money",
        "conversations-merge-supplies-only-backend",
        "root-merge-supplies-only-non-conversation-keys",
    ],
)
def test_merge_that_supplies_no_money_does_not_taint_direct_money_control(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I14 (判定按金额值的解析来源链): a merge in options, in
    conversations or at the root that supplies only non-money keys does not
    bring the money in -- the money keys are written directly in a mapping
    written directly, so the run is sent (``errors == {}``, a request).  The
    money is quoted-free decimal text, as in the round-8 direct controls."""
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    loaded = _write_route(setup, _control_text(name, endpoint.url))
    _require(loaded.get("base_url") == endpoint.url, loaded)
    _require(loaded.get("price_out_per_mtok") == 0.42, loaded)
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) >= 1, report


# ---------------------------------------------------------------------------
# 口径: an explicit YAML tag written on a money key -> bad_option
# ---------------------------------------------------------------------------

TAGS: dict[str, tuple[str, str]] = {
    "float": ("!!float 0.28", "!!float 10.5"),
    "int": ("!!int 3", "!!int 10"),
    "str": ("!!str 0.28", "!!str 10"),
    "verbatim-float": ("!<tag:yaml.org,2002:float> 0.28", "!<tag:yaml.org,2002:float> 10.5"),
}


@pytest.mark.parametrize(
    ("tag", "key"),
    [
        _p("test_explicit_tag_on_money_is_bad_option", tag, key, id=f"{tag}-{key}")
        for tag in TAGS
        for key in MONEY_KEYS
    ],
)
def test_explicit_tag_on_money_is_bad_option(
    tag: str,
    key: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """口径 (裁定 4): an explicit YAML tag on a money key written directly
    (no merge, no alias) is ``bad_option``, no request, twice.  The same
    values untagged are sent (round-8 direct controls).  On ``82d2cd43`` a
    direct ``!!float 0.28`` was sent as the text ``0.28`` (validator r8 §5.2).
    """
    price, limit = TAGS[tag]
    direct = dict(zip(MONEY_KEYS, ("0.28", "0.42", "10"), strict=True))
    money = {**direct, key: limit if key == "max_run_cost_usd" else price}
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    loaded = _write_route(setup, route_text("direct", endpoint.url, money))
    _require(key in loaded, loaded)
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


@_r8
def test_explicit_tag_on_a_non_money_option_is_sent_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for the tag rule: tags on non-money options (``!!str`` on
    ``base_url``, ``!!int`` on ``max_output_tokens``) with untagged money
    are sent -- the rule is about the money keys only."""
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    text = route_text(
        "direct", endpoint.url, dict(zip(MONEY_KEYS, ("0.28", "0.42", "10"), strict=True))
    )
    text = text.replace("    base_url: ", "    base_url: !!str ", 1)
    text = text.replace(f"    max_output_tokens: {M}", f"    max_output_tokens: !!int {M}", 1)
    _require("!!str" in text and "!!int" in text, text)
    loaded = _write_route(setup, text)
    _require(
        loaded.get("max_output_tokens") == M and loaded.get("base_url") == endpoint.url, loaded
    )
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) >= 1, report


# ---------------------------------------------------------------------------
# I15: read_config keeps the original values; the sentinel never reaches disk
# ---------------------------------------------------------------------------

#: The conversation service's internal sentinel named by the rulings (I15).
SENTINEL = "bad-float"


def _vault_from(tmp_path: Path, text: str) -> Path:
    from memfw.core.repository import Repository

    vault = tmp_path / "vault"
    vault.mkdir(parents=True)
    Repository(vault).init()
    (vault / "vault.yaml").write_text(text, encoding="utf-8")
    return vault


def _write_back(vault: Path, path: str) -> None:
    import capture_golden_r9

    capture_golden_r9.write_back(vault, path)


@pytest.mark.parametrize(
    "name",
    [_p("test_read_config_keeps_brought_in_money_like_v081", n, id=n) for n in golden.I15_INPUTS],
)
def test_read_config_keeps_brought_in_money_like_v081(name: str, tmp_path: Path) -> None:
    """I15 (首选修法): ``Repository.read_config()`` on a vault whose money is
    brought in by a merge / shared anchor / whole-options alias / root merge
    returns exactly what v0.8.1 returns (``repr`` equal to the golden); no
    sentinel.  On ``82d2cd43`` the merged prices read back as ``bad-float``."""
    from memfw.core.repository import Repository

    vault = _vault_from(tmp_path, golden.I15_INPUTS[name])
    config = Repository(vault).read_config()
    assert SENTINEL not in repr(config), config
    assert repr(config) == golden.I15_READ_CONFIG[name]


@pytest.mark.parametrize(
    ("name", "path"),
    [
        _p("test_write_back_keeps_original_prices_like_v081", n, w, id=f"{n}-{w}")
        for n in golden.I15_INPUTS
        for w in golden.WRITE_PATHS
    ],
)
def test_write_back_keeps_original_prices_like_v081(name: str, path: str, tmp_path: Path) -> None:
    """I15 回归: ``memfw privacy new-default shared``, ``memfw budget configure
    --max-count 7 --apply`` and the first ``vault_id`` (``ensure_vault_id``)
    on a vault with brought-in money write ``vault.yaml`` byte-identical to
    v0.8.1 (``vault_id`` normalised): the prices keep their values, no
    sentinel; the next ``read_config`` has the original prices too."""
    from memfw.core.repository import Repository

    vault = _vault_from(tmp_path, golden.I15_INPUTS[name])
    _write_back(vault, path)
    text = (vault / "vault.yaml").read_text(encoding="utf-8")
    assert SENTINEL not in text, text
    normalised = golden_normalise(text)
    assert normalised.encode("utf-8") == golden.I15_AFTER_WRITE[name][path], normalised
    options = Repository(vault).read_config()["conversations"]["options"]
    assert SENTINEL not in repr(options), options


def golden_normalise(text: str) -> str:
    import capture_golden_r9

    return capture_golden_r9.normalise(text)


@_r8
def test_configure_refuses_to_write_the_sentinel(tmp_path: Path) -> None:
    """I15 另加防线: a write-back of a config whose money holds the sentinel
    raises and leaves ``vault.yaml`` byte-for-byte unchanged."""
    from memfw.core.repository import Repository

    vault = _vault_from(tmp_path, golden.I15_INPUTS["merge-defaults"])
    before = (vault / "vault.yaml").read_bytes()
    repository = Repository(vault)
    config = repository.read_config()
    config["conversations"]["options"]["price_in_per_mtok"] = SENTINEL
    try:
        repository.configure(config)
    except Exception:  # noqa: BLE001 -- any controlled error
        raised = True
    else:
        raised = False
    assert raised, "configure() wrote a config holding the sentinel"
    assert (vault / "vault.yaml").read_bytes() == before


@pytest.mark.parametrize(
    "path",
    [_p("test_sentinel_already_on_disk_is_not_written_back", w, id=w) for w in golden.WRITE_PATHS],
)
def test_sentinel_already_on_disk_is_not_written_back(path: str, tmp_path: Path) -> None:
    """I15 另加防线 through the real commands: a ``vault.yaml`` that already
    spells ``price_in_per_mtok: bad-float`` (e.g. written by r8) is not
    rewritten by the three write-back paths: the path fails (non-zero exit /
    exception) and the file bytes are unchanged."""
    text = golden.I15_INPUTS["merge-defaults"].replace(
        "    <<: *defaults\n", f"    <<: *defaults\n    price_in_per_mtok: {SENTINEL}\n"
    )
    _require(f"price_in_per_mtok: {SENTINEL}" in text, text)
    vault = _vault_from(tmp_path, text)
    before = (vault / "vault.yaml").read_bytes()
    try:
        _write_back(vault, path)
    except Exception:  # noqa: BLE001 -- RuntimeError (CLI exit != 0) or the repo error
        raised = True
    else:
        raised = False
    assert raised, f"{path} succeeded on a vault.yaml holding the sentinel"
    assert (vault / "vault.yaml").read_bytes() == before


# ---------------------------------------------------------------------------
# 上限口径 (M20): only alias-expanded nodes count; cap and depth messages
# ---------------------------------------------------------------------------


def _assert_reads(vault: Path) -> list[Any]:
    out = []
    for name, result in _read_both(vault):
        assert not isinstance(result, BaseException), (name, type(result).__name__, result)
        out.append(result[0] if isinstance(result, tuple) else result)
    return out


@_r8
def test_validator_a_293_byte_4x10_sample_reads(tmp_path: Path) -> None:
    """上限口径: validator A's r8 observation O1 -- the 293-byte, 4-level,
    fan-out-10 alias tree (10^4 leaves at the deepest level) reads in both
    public readers, quickly, with the expanded values.  (``82d2cd43``:
    ``IntegrityError: bad_option``.)"""
    text = fanout_yaml(4, 10)
    _require(len(text.encode()) == 293, len(text.encode()))
    vault = _write(tmp_path / "vault", text)
    for row in read_in_child(vault, tmp_path):
        assert row["error"] is None, row
        assert row["seconds"] < 5.0, row
    level = [1] * 10
    for _ in range(4):
        level = [level] * 10
    for config in _assert_reads(vault):
        assert config["x4"] == level


def _merge_1000_text() -> str:
    lines = ["schema_version: 1", "x-d: &d"]
    lines += [f"  k{i}: {i}" for i in range(50)]
    lines.append("entries:")
    for e in range(1000):
        lines += [f"  e{e}:", "    <<: *d", f"    name: e{e}"]
    return "\n".join(lines) + "\n"


@_r8
def test_auditor_b_1000_entry_merge_sample_reads(tmp_path: Path) -> None:
    """上限口径: auditor B's M20 sample -- 1000 entries, each ``<<: *d`` of a
    50-key default mapping -- reads in both readers, each entry with 51
    keys.  (``82d2cd43``: ``IntegrityError: bad_option``.)"""
    vault = _write(tmp_path / "vault", _merge_1000_text())
    for config in _assert_reads(vault):
        entries = config["entries"]
        assert len(entries) == 1000
        assert all(len(entry) == 51 for entry in entries.values())
        assert entries["e999"]["k49"] == 49 and entries["e999"]["name"] == "e999"


_BIG = 120_000


@pytest.mark.parametrize(
    "aliases",
    [
        _p("test_large_plain_config_reads_with_or_without_one_alias", False, id="no-alias"),
        _p("test_large_plain_config_reads_with_or_without_one_alias", True, id="one-alias"),
    ],
)
def test_large_plain_config_reads_with_or_without_one_alias(aliases: bool, tmp_path: Path) -> None:
    """上限口径: only alias-expanded nodes count.  A config with 120,000
    plain scalars reads (``no-alias``: as in v0.8.1, a regression guard);
    adding one small alias elsewhere does not change that (``one-alias``:
    ``82d2cd43`` refused it as ``bad_option``, audit #8 M20)."""
    head = "schema_version: 1\n" + ("x-a: &a 1\nx-b: *a\n" if aliases else "")
    text = head + "big: [" + ", ".join(str(i) for i in range(_BIG)) + "]\n"
    vault = _write(tmp_path / "vault", text)
    for config in _assert_reads(vault):
        assert len(config["big"]) == _BIG and config["big"][-1] == _BIG - 1
        if aliases:
            assert config["x-b"] == 1


#: Distinctive content that the cap message must not echo.
_LEAF = "zqleafvalue"
_KEY = "zqsecretkey"


def _named_fanout(depth: int, fan: int) -> str:
    lines = ["schema_version: 1", f"{_KEY}0: &a0 [" + ", ".join([_LEAF] * fan) + "]"]
    for level in range(1, depth + 1):
        lines.append(f"{_KEY}{level}: &a{level} [" + ", ".join([f"*a{level - 1}"] * fan) + "]")
    return "\n".join(lines) + "\n"


@_r8
def test_alias_expansion_over_the_cap_names_the_reason(tmp_path: Path) -> None:
    """上限口径: the 7-level fan-out-10 tree (audit #7's shape) is refused by
    both readers in under 1 s as ``IntegrityError`` whose message contains
    ``bad_option: yaml_alias_expansion_limit`` and echoes no content (no
    key or leaf text of the file).  (``82d2cd43``: the message was only
    ``bad_option``.)"""
    vault = _write(tmp_path / "vault", _named_fanout(7, 10))
    for row in read_in_child(vault, tmp_path):
        assert row["error"] == "IntegrityError", row
        assert "bad_option: yaml_alias_expansion_limit" in row["message"], row
        assert _LEAF not in row["message"] and _KEY not in row["message"], row
        assert row["seconds"] < 1.0, row


def _alias_chain(depth: int) -> str:
    lines = ["schema_version: 1", f"{_KEY}0: &a0 [{_LEAF}]"]
    for level in range(1, depth + 1):
        lines.append(f"{_KEY}{level}: &a{level} [*a{level - 1}]")
    return "\n".join(lines) + "\n"


def _nested_with_alias(depth: int) -> str:
    """``depth`` levels of nested flow lists around an alias, in a file
    whose anchor is used (so the file has alias expansion)."""
    return (
        "schema_version: 1\n"
        f"{_KEY}a: &a {_LEAF}\n"
        f"{_KEY}b: *a\n"
        f"{_KEY}x: " + "[" * depth + "*a" + "]" * depth + "\n"
    )


@_r8
def test_nesting_over_64_in_a_file_with_aliases_is_too_deep(tmp_path: Path) -> None:
    """上限口径: nesting depth cap 64.  A file with an anchor and aliases and
    a 100-level nested value around an alias (far below the parser's own
    limit and below the node cap) is refused by both readers as
    ``IntegrityError`` with ``bad_option: yaml_nesting_too_deep``, no
    content echoed, in under 1 s.  (``82d2cd43`` read it.)

    Not asserted (see EXPECTED.md): whether the depth of a structure built
    by a *chain* of anchors (each a list holding an alias of the previous
    one) counts -- the rulings do not say which depth the cap measures.
    """
    vault = _write(tmp_path / "vault", _nested_with_alias(100))
    for row in read_in_child(vault, tmp_path):
        assert row["error"] == "IntegrityError", row
        assert "bad_option: yaml_nesting_too_deep" in row["message"], row
        assert _LEAF not in row["message"] and _KEY not in row["message"], row
        assert row["seconds"] < 1.0, row


_CTL = "test_nesting_below_the_cap_or_without_alias_reads_control"


@pytest.mark.parametrize(
    "text",
    [
        _p(_CTL, _alias_chain(40), id="alias-chain-40"),
        _p(_CTL, _nested_with_alias(40), id="nested-40-with-alias"),
        _p(_CTL, "schema_version: 1\nx: " + "[" * 100 + "1" + "]" * 100 + "\n", id="plain-100"),
    ],
)
def test_nesting_below_the_cap_or_without_alias_reads_control(text: str, tmp_path: Path) -> None:
    """Control for the depth cap: an alias chain 40 anchors long and a
    40-level nested value around an alias (both below 64) read; 100 levels of
    plain nesting with no alias at all read as in v0.8.1 (无别名的配置不论大小
    都可读)."""
    vault = _write(tmp_path / "vault", text)
    for config in _assert_reads(vault):
        if f"{_KEY}x" in config:
            value = config[f"{_KEY}x"]
            for _ in range(40):
                assert isinstance(value, list) and len(value) == 1
                value = value[0]
            assert value == _LEAF
        elif "x" in config:
            value: Any = config["x"]
            for _ in range(100):
                assert isinstance(value, list) and len(value) == 1
                value = value[0]
            assert value == 1
        else:
            value = config[f"{_KEY}40"]
            for _ in range(40):
                value = value[0]
            assert value == [_LEAF]


# ---------------------------------------------------------------------------
# Closed state: byte-identical to v0.8.1 (golden from c2dfd5b3)
# ---------------------------------------------------------------------------


@_r8
def test_init_vault_yaml_and_read_config_are_v081_bytes(tmp_path: Path) -> None:
    """Closed state: ``Repository.init()`` on an empty directory writes the
    v0.8.1 ``vault.yaml`` bytes, and ``read_config()`` returns the same value
    (``repr``) as v0.8.1.  (The default request bodies are compared by
    ``test_default_configuration_request_body_is_byte_identical`` in the
    round-1 file; their golden equals v0.8.1, see EXPECTED.md.)"""
    from memfw.core.repository import Repository

    vault = tmp_path / "vault"
    vault.mkdir()
    Repository(vault).init()
    assert (vault / "vault.yaml").read_bytes() == golden.INIT_VAULT_YAML
    assert repr(Repository(vault).read_config()) == golden.INIT_READ_CONFIG
    assert golden.CAPTURED_ON.startswith("c2dfd5b3")
