"""Malformed vault.yaml value types are configuration errors, not crashes.

``Repository._validate_config_mapping`` is the one validator behind
``read_config()``, ``configure()`` and the runtime readers. A ``budget_mode``
or ``budget_scope`` that is a sequence or a mapping raised ``TypeError``
(unhashable) and a ``knowledge_protection_boost`` integer past the float
range raised ``OverflowError``; each now raises the ``IntegrityError`` that
the same key's illegal scalar already raised, with the same message
(fix-vault-config-type-errors). Valid configurations return unchanged.
"""

from __future__ import annotations

import copy
import datetime as dt
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from memfw.core.errors import IntegrityError
from memfw.core.repository import Repository
from memfw.tiers.table import _is_finite_number

BUDGET_MODE_MESSAGE = "budget_mode must be body or total"
BUDGET_SCOPE_MESSAGE = "budget_scope must be hot or all"
BOOST_MESSAGE = "knowledge_protection_boost must be a non-negative finite number"

NINES_400 = "9" * 400
#: The first integer whose float() overflows (binary64, ties-to-even), as in
#: ``memfw.tiers.table``.
FLOAT_INT_LIMIT = (1 << 1024) - (1 << 970)

#: (key, trigger, control, message). The control is the same key's illegal
#: scalar that v0.8.2 already reported; the trigger must now read the same.
TRIGGERS = [
    pytest.param("budget_mode", "[body]", "nope", BUDGET_MODE_MESSAGE, id="budget_mode-list"),
    pytest.param("budget_scope", "{a: 1}", "nope", BUDGET_SCOPE_MESSAGE, id="budget_scope-map"),
    pytest.param(
        "knowledge_protection_boost", NINES_400, ".inf", BOOST_MESSAGE, id="boost-400-digits"
    ),
]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The attachment checks expand ``~`` and resolve the home directory.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _set_key(repo: Repository, default: str, key: str, literal: str) -> None:
    """Write the default document with ``key`` set to the YAML ``literal``.

    The default document already sets the three keys, so the line is replaced
    (an appended second line would be a duplicate key, refused at parse time).
    """

    lines = default.splitlines(keepends=True)
    kept = "".join(line for line in lines if line.split(":", 1)[0] != key)
    repo.config_path.write_text(f"{kept}{key}: {literal}\n", encoding="utf-8")


def _vault_with(area: Path, key: str, literal: str) -> Repository:
    """An initialized vault whose ``vault.yaml`` sets ``key`` to the YAML ``literal``."""

    repo = Repository(area / "vault")
    repo.init()
    _set_key(repo, repo.config_path.read_text(encoding="utf-8"), key, literal)
    return repo


def _read_config_error(repo: Repository) -> IntegrityError:
    with pytest.raises(IntegrityError) as caught:
        repo.read_config()
    return caught.value


# --- the reported triggers -------------------------------------------------------


@pytest.mark.parametrize(("key", "trigger", "control", "message"), TRIGGERS)
def test_read_config_reports_trigger_like_the_control(
    tmp_path: Path, key: str, trigger: str, control: str, message: str
) -> None:
    control_error = _read_config_error(_vault_with(tmp_path / "control", key, control))
    trigger_error = _read_config_error(_vault_with(tmp_path / "trigger", key, trigger))

    assert str(control_error) == message
    assert type(trigger_error) is type(control_error)
    assert str(trigger_error) == str(control_error)


@pytest.mark.parametrize(("key", "trigger", "control", "message"), TRIGGERS)
def test_configure_refuses_trigger_without_writing(
    tmp_path: Path, key: str, trigger: str, control: str, message: str
) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    config_before = repo.config_path.read_bytes()
    events_before = repo.events_path.read_bytes()
    config = repo.read_config()
    config[key] = yaml.safe_load(trigger)

    with pytest.raises(IntegrityError) as caught:
        repo.configure(config)

    assert str(caught.value) == message
    assert repo.config_path.read_bytes() == config_before
    assert repo.events_path.read_bytes() == events_before


# --- budget_mode / budget_scope: every collection shape --------------------------

COLLECTIONS = [
    "[]",
    "[body]",
    "[total, body]",
    "[[body]]",
    "[{a: 1}]",
    "{}",
    "{a: 1}",
    "{body: null}",
    "!!omap [{a: 1}]",
    "!!pairs [{a: 1}]",
    # A set already read as the key's error (set membership falls back to a
    # frozenset); kept here as a guard.
    "!!set {body: null}",
    "!!set {}",
]


@pytest.mark.parametrize("literal", COLLECTIONS)
@pytest.mark.parametrize(
    ("key", "message"),
    [("budget_mode", BUDGET_MODE_MESSAGE), ("budget_scope", BUDGET_SCOPE_MESSAGE)],
    ids=["budget_mode", "budget_scope"],
)
def test_budget_collections_are_the_key_error(
    tmp_path: Path, key: str, message: str, literal: str
) -> None:
    error = _read_config_error(_vault_with(tmp_path, key, literal))

    assert str(error) == message


# --- knowledge_protection_boost: integers and the float range ---------------------


@pytest.mark.parametrize(
    "value",
    [
        FLOAT_INT_LIMIT,
        FLOAT_INT_LIMIT + 1,
        1 << 1024,
        10**309,
        int(NINES_400),
        -FLOAT_INT_LIMIT,
        -(1 << 1024),
        -int(NINES_400),
    ],
    ids=["limit", "limit+1", "2^1024", "10^309", "400-nines", "-limit", "-2^1024", "-400-nines"],
)
def test_boost_integer_past_float_range_is_the_key_error(value: int) -> None:
    with pytest.raises(IntegrityError) as caught:
        Repository._validate_config_mapping({"knowledge_protection_boost": value})

    assert str(caught.value) == BOOST_MESSAGE


@pytest.mark.parametrize(
    "value",
    [0, 1, 10**308, FLOAT_INT_LIMIT - 1, 0.0, 2.5, 1.7976931348623157e308],
    ids=["0", "1", "10^308", "limit-1", "0.0", "2.5", "max-float"],
)
def test_boost_finite_values_are_kept(value: float) -> None:
    raw = {"knowledge_protection_boost": value}

    assert Repository._validate_config_mapping(raw) is raw
    assert raw == {"knowledge_protection_boost": value}


@pytest.mark.parametrize(
    "value",
    [
        FLOAT_INT_LIMIT - 2,
        FLOAT_INT_LIMIT - 1,
        FLOAT_INT_LIMIT,
        FLOAT_INT_LIMIT + 1,
        10**308,
        10**309,
    ],
    ids=["limit-2", "limit-1", "limit", "limit+1", "10^308", "10^309"],
)
def test_boost_integer_rule_matches_the_tier_table(value: int) -> None:
    # The tier_decay parser's finite-number rule is the precedent.
    try:
        Repository._validate_config_mapping({"knowledge_protection_boost": value})
    except IntegrityError:
        accepted = False
    else:
        accepted = True

    assert accepted is _is_finite_number(value)


@pytest.mark.parametrize(
    ("literal", "kept"),
    [("1" + "0" * 308, True), ("1" + "0" * 309, False), (NINES_400, False)],
    ids=["10^308", "10^309", "400-nines"],
)
def test_boost_integer_literals_through_read_config(
    tmp_path: Path, literal: str, kept: bool
) -> None:
    repo = _vault_with(tmp_path, "knowledge_protection_boost", literal)

    if kept:
        assert repo.read_config()["knowledge_protection_boost"] == int(literal)
    else:
        assert str(_read_config_error(repo)) == BOOST_MESSAGE


# --- property: every key the validator reads x malformed value types --------------

#: Value shapes a YAML document can hold (``!!set``, ``!!omap``, ``!!binary``,
#: timestamps included), as Python values.
SHAPES: dict[str, Any] = {
    "list": ["body"],
    "empty_list": [],
    "nested_list": [["body"]],
    "list_of_mapping": [{"a": 1}],
    "mapping": {"a": 1},
    "empty_mapping": {},
    "set": {"body"},
    "omap": [("a", 1)],
    "int_2^1024": 1 << 1024,
    "int_-2^1024": -(1 << 1024),
    "int_400_nines": int(NINES_400),
    "int_10^308": 10**308,
    "nan": math.nan,
    "inf": math.inf,
    "-inf": -math.inf,
    "true": True,
    "false": False,
    "null": None,
    "empty_string": "",
    "binary": b"\x00\x01body",
    "timestamp": dt.datetime(2001, 12, 14, 21, 59, 43, tzinfo=dt.UTC),
    "date": dt.date(2002, 12, 14),
    "negative": -1,
    "word": "nope",
}
_UNHASHABLE = {"list", "empty_list", "nested_list", "list_of_mapping", "mapping"}
_UNHASHABLE |= {"empty_mapping", "set", "omap"}
HASHABLE_SHAPES = {name: value for name, value in SHAPES.items() if name not in _UNHASHABLE}

TOP_LEVEL_KEYS = (
    "agent_writes",
    "permissions",
    "budget_level",
    "history_keep",
    "archive_keep_history",
    "log_keep_recent",
    "max_bytes",
    "max_count",
    "budget_mode",
    "budget_scope",
    "auto_enforce_on_write",
    "anchor_always_hot",
    "keyness_enabled",
    "keyness_window",
    "keyness_top_k",
    "knowledge_protection_boost",
    "legacy_privacy_default",
    "new_privacy_default",
    "keyness_reference_path",
    "vault_id",
    "attachments_blob_root",
    "attachments_max_bytes",
    "attachments_max_total_bytes",
    "attachments_roots",
    "attachments_proxy_max_bytes",
    "mcp",
    "tier_decay",
)
_MCP_KEYS = ("attachments", "local_originals", "fleet_compat", "notes_allow_local")
_TIER_PARAMS = ("half_life_days", "idle_days", "score_threshold", "strength_threshold")

Build = Callable[[Any], dict[str, Any]]


def _value_positions() -> list[tuple[str, Build]]:
    positions: list[tuple[str, Build]] = [
        (key, lambda value, key=key: {key: value}) for key in TOP_LEVEL_KEYS
    ]
    positions += [
        (f"mcp.{key}", lambda value, key=key: {"mcp": {key: value}})
        for key in (*_MCP_KEYS, "notes_auto_source")
    ]
    positions.append(("attachments_roots.kh", lambda value: {"attachments_roots": {"kh": value}}))
    positions += [
        (f"tier_decay.{key}", lambda value, key=key: {"tier_decay": {key: value}})
        for key in ("enabled", "by_type", "by_epistemic")
    ]
    positions += [
        ("tier_decay.by_type.x", lambda value: {"tier_decay": {"by_type": {"x": value}}}),
        (
            "tier_decay.by_epistemic.fact",
            lambda value: {"tier_decay": {"by_epistemic": {"fact": value}}},
        ),
    ]
    for param in _TIER_PARAMS:
        positions += [
            (
                f"tier_decay.by_type.x.{param}",
                lambda value, param=param: {"tier_decay": {"by_type": {"x": {param: value}}}},
            ),
            (
                f"tier_decay.by_epistemic.fact.{param}",
                lambda value, param=param: {
                    "tier_decay": {"by_epistemic": {"fact": {param: value}}}
                },
            ),
        ]
    return positions


def _key_positions() -> list[tuple[str, Build]]:
    """Mapping keys the validator reads (YAML keys must be hashable)."""

    return [
        ("<top-level key>", lambda key: {key: 1}),
        ("attachments_roots.<key>", lambda key: {"attachments_roots": {key: "/synthetic-root"}}),
        ("tier_decay.<key>", lambda key: {"tier_decay": {key: {}}}),
        ("tier_decay.by_type.<key>", lambda key: {"tier_decay": {"by_type": {key: {}}}}),
        ("tier_decay.by_epistemic.<key>", lambda key: {"tier_decay": {"by_epistemic": {key: {}}}}),
        ("tier_decay.by_type.x.<key>", lambda key: {"tier_decay": {"by_type": {"x": {key: 1}}}}),
    ]


def _escapes(build: Build, shapes: dict[str, Any]) -> list[str]:
    escaped = []
    for name, value in shapes.items():
        try:
            Repository._validate_config_mapping(build(copy.deepcopy(value)))
        except IntegrityError:
            continue
        except Exception as exc:  # the property under test: nothing else escapes
            escaped.append(f"{name}: {type(exc).__name__}")
    return escaped


@pytest.mark.parametrize(
    "build", [build for _, build in _value_positions()], ids=[n for n, _ in _value_positions()]
)
def test_every_value_position_returns_or_raises_integrity_error(build: Build) -> None:
    assert _escapes(build, SHAPES) == []


@pytest.mark.parametrize(
    "build", [build for _, build in _key_positions()], ids=[n for n, _ in _key_positions()]
)
def test_every_key_position_returns_or_raises_integrity_error(build: Build) -> None:
    assert _escapes(build, HASHABLE_SHAPES) == []


#: The same shapes written as YAML, read through ``read_config()``.
YAML_LITERALS = {
    "list": "[body]",
    "nested_list": "[[body]]",
    "mapping": "{a: 1}",
    "set": "!!set {body: null}",
    "omap": "!!omap [{a: 1}]",
    "pairs": "!!pairs [{a: 1}]",
    "int_400_nines": NINES_400,
    "int_-400_nines": "-" + NINES_400,
    "int_10^309": "1" + "0" * 309,
    "nan": ".nan",
    "inf": ".inf",
    "-inf": "-.inf",
    "true": "true",
    "null": "null",
    "empty_string": "''",
    "binary": "!!binary AAFib2R5",
    "timestamp": "2001-12-14t21:59:43.10-05:00",
    "date": "2002-12-14",
}


@pytest.mark.parametrize("key", TOP_LEVEL_KEYS)
def test_every_key_from_yaml_returns_or_raises_integrity_error(tmp_path: Path, key: str) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()
    default = repo.config_path.read_text(encoding="utf-8")
    escaped = []
    for name, literal in YAML_LITERALS.items():
        _set_key(repo, default, key, literal)
        try:
            repo.read_config()
        except IntegrityError:
            continue
        except Exception as exc:  # the property under test: nothing else escapes
            escaped.append(f"{name}: {type(exc).__name__}")

    assert escaped == []


# --- valid configurations and existing errors are unchanged -----------------------


def test_default_config_reads_back_unchanged(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "vault")
    repo.init()

    assert repo.read_config() == yaml.safe_load(repo.config_path.read_text(encoding="utf-8"))


def test_every_valid_key_is_returned_unchanged() -> None:
    raw: dict[str, Any] = {
        "schema_version": 1,
        "permissions": "full",
        "agent_writes": True,
        "budget_level": "100MB",
        "history_keep": 3,
        "archive_keep_history": 0,
        "log_keep_recent": 50,
        "max_bytes": 0,
        "max_count": 10,
        "budget_mode": "total",
        "budget_scope": "all",
        "auto_enforce_on_write": True,
        "anchor_always_hot": False,
        "keyness_enabled": True,
        "keyness_window": 7,
        "keyness_top_k": 3,
        "knowledge_protection_boost": 10**308,
        "legacy_privacy_default": " Public ",
        "new_privacy_default": "shared",
        "keyness_reference_path": None,
        "vault_id": "0b9a4f8e-3c2d-4e5f-8a7b-6c5d4e3f2a1b",
        "attachments_blob_root": "~/synthetic-blobs",
        "attachments_max_bytes": 1,
        "attachments_max_total_bytes": 2,
        "attachments_roots": {"kh": "/synthetic-root/kh"},
        "attachments_proxy_max_bytes": 3,
        "mcp": {"attachments": True, "fleet_compat": False, "notes_auto_source": " QMD "},
        "tier_decay": {
            "enabled": True,
            "by_type": {"preference": {"half_life_days": 14, "strength_threshold": 1}},
            "by_epistemic": {"fact": {"idle_days": 0, "score_threshold": 0.5}},
        },
    }
    expected = copy.deepcopy(raw)

    assert Repository._validate_config_mapping(raw) is raw
    assert raw == expected


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("budget_mode", "nope", BUDGET_MODE_MESSAGE),
        ("budget_mode", None, BUDGET_MODE_MESSAGE),
        ("budget_mode", 1, BUDGET_MODE_MESSAGE),
        ("budget_mode", True, BUDGET_MODE_MESSAGE),
        ("budget_mode", math.nan, BUDGET_MODE_MESSAGE),
        ("budget_mode", "Body", BUDGET_MODE_MESSAGE),
        ("budget_scope", "nope", BUDGET_SCOPE_MESSAGE),
        ("budget_scope", None, BUDGET_SCOPE_MESSAGE),
        ("budget_scope", 0, BUDGET_SCOPE_MESSAGE),
        ("budget_scope", " hot", BUDGET_SCOPE_MESSAGE),
        ("knowledge_protection_boost", math.inf, BOOST_MESSAGE),
        ("knowledge_protection_boost", -math.inf, BOOST_MESSAGE),
        ("knowledge_protection_boost", math.nan, BOOST_MESSAGE),
        ("knowledge_protection_boost", -1, BOOST_MESSAGE),
        ("knowledge_protection_boost", -0.5, BOOST_MESSAGE),
        ("knowledge_protection_boost", True, BOOST_MESSAGE),
        ("knowledge_protection_boost", "1.0", BOOST_MESSAGE),
        ("knowledge_protection_boost", None, BOOST_MESSAGE),
    ],
)
def test_existing_illegal_scalars_keep_their_message(key: str, value: Any, message: str) -> None:
    with pytest.raises(IntegrityError) as caught:
        Repository._validate_config_mapping({key: value})

    assert str(caught.value) == message
