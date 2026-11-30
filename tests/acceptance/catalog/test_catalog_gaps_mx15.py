"""MX15: CONVENTIONS section 6.1 gaps of the catalog acceptance suite (0.7.0 steps 2-5).

Scope: the identity / privacy / routing fields of

* ``catalog-v1``            (M17, the ``memfw_catalog_contract`` value package),
* ``catalog-store-v1``      (M18, ``memfw catalog build``),
* ``admit-everywhere-v1``   (M19, the per-projection switches),
* ``memory-knowledge-links-v1`` (M20, ``memfw graph cited-by`` / ``card-search``).

Every identity, privacy or routing field is driven with: key missing, ``None``
(YAML/JSON ``null``), ``""``, whitespace only, and a non-string.  Every
prefix-style rule (``privacy:``, ``sensitivity:``) is tested on its own.

Black box only: the published Python names the contracts list, the published
CLI and its output.  No implementation source was read.  Everything is
synthetic and lives under ``tmp_path``; every child process gets ``HOME`` and
the XDG directories pointed into ``tmp_path`` so no real memfw data directory
is touched.

Where a contract does not decide a case, the test pins the *measured*
behaviour and its docstring says "规范缺口"; where the measured behaviour
contradicts the contract the test is ``xfail(strict=True)`` with
"缺陷：<contract section>".
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from catalog_support import NOW, record

# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------

#: Sentinel: drop the key instead of setting a value.
MISSING = object()

#: The section 6.1 value variants, with readable ids.
BLANKS = [
    pytest.param(MISSING, id="missing"),
    pytest.param(None, id="null"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="spaces"),
    pytest.param("\t", id="tab"),
]
NON_STRINGS = [
    pytest.param(123, id="int"),
    pytest.param(True, id="bool"),
    pytest.param(["x"], id="list"),
]

COMPAT = {"name": "compat", "now": NOW}
COMPAT_PRIVACY = {"name": "compat", "now": NOW, "check_privacy": True}
STRICT = {"name": "strict", "now": NOW}
RESOLVE = {"name": "projection", "stage": "resolve", "now": NOW}
BUILD = {"name": "projection", "stage": "build"}
BUILD_OFF_HOST = {"name": "projection", "stage": "build", "off_host": True}

ALL_PROFILES = {
    "compat": COMPAT,
    "compat+privacy": COMPAT_PRIVACY,
    "strict": STRICT,
    "resolve": RESOLVE,
    "build": BUILD,
    "build+off_host": BUILD_OFF_HOST,
}

#: Profiles that enforce the tenant rule (catalog-v1 6.1, 6.2, 6.4).
TENANT_PROFILES = {"compat": COMPAT, "strict": STRICT, "resolve": RESOLVE}

#: Profiles whose privacy check runs by default or by switch.
PRIVACY_PROFILES = {
    "compat+privacy": COMPAT_PRIVACY,
    "strict": STRICT,
    "resolve": RESOLVE,
    "build+off_host": BUILD_OFF_HOST,
}


def contract() -> Any:
    """Import the M17 contract package inside the test (baseline -> failed)."""
    try:
        import memfw_catalog_contract
    except ModuleNotFoundError as exc:
        pytest.fail(f"memfw_catalog_contract 不可导入（catalog-v1 未实现）：{exc}")
    return memfw_catalog_contract


def with_field(field: str, value: Any, **base: Any) -> dict[str, Any]:
    """A conftest record with one field set to ``value`` or removed."""
    rec = record(**base)
    if value is MISSING:
        rec.pop(field, None)
    else:
        rec[field] = value
    return rec


def verdict(cat: Any, obj: Any, prof: Any) -> tuple[Any, tuple, Any]:
    v = cat.admit(obj, prof)
    return (v.reason, tuple(v.labels), v.weight)


def all_verdicts(cat: Any, obj: Any, profiles: Mapping[str, Any] = ALL_PROFILES) -> dict:
    return {name: verdict(cat, obj, prof) for name, prof in profiles.items()}


def show(value: Any) -> str:
    return "<missing>" if value is MISSING else repr(value)


# ===========================================================================
# A. catalog-v1: record-side identity / privacy fields
# ===========================================================================


@pytest.mark.parametrize("field", ["tenant", "source", "privacy", "sensitivity_class"])
@pytest.mark.parametrize("value", NON_STRINGS)
def test_a_non_string_identity_field_fails_closed_in_every_profile(field: str, value: Any) -> None:
    """catalog-v1 §6: "Invalid metadata fails closed rather than raising"; §3 fields.

    A non-string tenant / source / privacy / sensitivity_class is invalid
    metadata: every profile must refuse it, none may raise.
    """
    cat = contract()
    obj = with_field(field, value)
    got = all_verdicts(cat, obj)
    leaked = {name: v for name, v in got.items() if v[0] is None}
    assert not leaked, f"{field}={value!r} 被放行：{leaked}；全部判定 {got}"


@pytest.mark.parametrize("value", [pytest.param(None, id="null")] + NON_STRINGS)
def test_a_null_or_non_string_tenant_is_refused_everywhere(value: Any) -> None:
    """catalog-v1 §6.1 step 1 ("missing metadata, then tenant") and §6.

    A tenant that is present but ``None`` is not "no tenant": it must not be
    admitted by any profile (measured reason ``missing_meta``).
    """
    cat = contract()
    got = all_verdicts(cat, with_field("tenant", value))
    assert all(v[0] is not None for v in got.values()), got


@pytest.mark.parametrize("value", [MISSING, ""], ids=["missing", "empty"])
@pytest.mark.parametrize("pname", sorted(TENANT_PROFILES))
def test_a_missing_or_empty_tenant_does_not_match_a_named_tenant(value: Any, pname: str) -> None:
    """catalog-v1 §6.1/§6.2 step "tenant", §6.4 step 4: tenant scoping.

    With the profile scoped to tenant ``t1`` (``tenant`` for compat/strict,
    ``tenants`` for resolve -- the key each stage honours, see
    ``test_every_stage_honours_the_tenant_key_it_accepts``), a record without
    a tenant is not the caller's tenant and must be refused.
    """
    cat = contract()
    prof = dict(TENANT_PROFILES[pname])
    if pname == "resolve":
        prof["tenants"] = ("t1",)
    else:
        prof["tenant"] = "t1"
    got = verdict(cat, with_field("tenant", value), prof)
    assert got[0] is not None, f"{pname}: tenant={show(value)} 在 profile tenant=t1 下被放行：{got}"


@pytest.mark.parametrize(
    "value", ["   ", "\t", " t1", "t1 "], ids=["spaces", "tab", "lead", "trail"]
)
@pytest.mark.parametrize("pname", sorted(TENANT_PROFILES))
def test_a_whitespace_tenant_is_not_folded_into_another_tenant(value: str, pname: str) -> None:
    """catalog-v1 §6.1/§6.2/§6.4 tenant rule; 规范缺口：空白 tenant 契约未定义。

    Measured: a whitespace tenant is a distinct tenant, so it neither matches
    the default ``""`` nor a padded ``t1``.  Folding it would widen visibility.
    """
    cat = contract()
    default = verdict(cat, with_field("tenant", value), TENANT_PROFILES[pname])
    prof = dict(TENANT_PROFILES[pname])
    if pname == "resolve":
        prof["tenants"] = ("t1",)
    else:
        prof["tenant"] = "t1"
    scoped = verdict(cat, with_field("tenant", value), prof)
    assert default[0] is not None and scoped[0] is not None, (
        f"{pname}: tenant={value!r} 默认 profile -> {default}，tenant=t1 -> {scoped}"
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(MISSING, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="spaces"),
        pytest.param("\t", id="tab"),
        pytest.param("t1", id="t1"),
        pytest.param("other", id="other"),
    ],
)
def test_compat_tenant_handling_matches_the_recall_policy(legacy, value: Any) -> None:
    """catalog-v1 §6.1: compat is exactly ``recall.policy.evaluate`` + ``compat_fts``.

    Each tenant spelling, unscoped and scoped to ``t1``, gives the same
    (reason, labels, weight) on both sides.
    """
    cat = contract()
    from memfw.recall.policy import MemoryMeta

    rec = with_field("tenant", value)
    meta = MemoryMeta(
        memory_id="mem:alpha",
        tenant=rec.get("tenant", ""),
        source="",
        privacy="public",
        status="unconfirmed",
        lifecycle="active",
        tier="hot",
        layer="current",
        lifecycle_join="ok",
    )
    for scope in ("", "t1"):
        old = legacy.evaluate(meta, legacy.FilterPolicy.compat_fts(tenant=scope), now=NOW)
        old_t = (old.reason, tuple(old.labels), old.weight)
        new_t = verdict(cat, rec, {**COMPAT, "tenant": scope})
        assert old_t == new_t, f"tenant={show(value)} scope={scope!r}: 旧 {old_t} 新 {new_t}"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(MISSING, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="spaces"),
        pytest.param("manual", id="manual"),
    ],
)
def test_compat_source_handling_matches_the_recall_policy(legacy, value: Any) -> None:
    """catalog-v1 §6.1 step 3: exact source, then allowed sources == ``evaluate``."""
    cat = contract()
    from memfw.recall.policy import MemoryMeta

    rec = with_field("source", value)
    meta = MemoryMeta(
        memory_id="mem:alpha",
        tenant="",
        source=rec.get("source", ""),
        privacy="public",
        status="unconfirmed",
        lifecycle="active",
        tier="hot",
        layer="current",
        lifecycle_join="ok",
    )
    for kwargs in ({}, {"source": "manual"}, {"allowed_sources": ("manual",)}):
        import dataclasses

        pol = dataclasses.replace(legacy.FilterPolicy.compat_fts(tenant=""), **kwargs)
        old = legacy.evaluate(meta, pol, now=NOW)
        old_t = (old.reason, tuple(old.labels), old.weight)
        new_t = verdict(cat, rec, {**COMPAT, **kwargs})
        assert old_t == new_t, f"source={show(value)} {kwargs}: 旧 {old_t} 新 {new_t}"


@pytest.mark.parametrize(
    "value", [MISSING, None, "   ", "\t"], ids=["missing", "null", "spaces", "tab"]
)
def test_a_blank_source_never_satisfies_a_named_source(value: Any) -> None:
    """catalog-v1 §6.1 step 3: a profile that names a source refuses a blank one."""
    cat = contract()
    for key, val in (("source", "manual"), ("allowed_sources", ("manual",))):
        got = verdict(cat, with_field("source", value), {**COMPAT, key: val})
        assert got[0] is not None, f"source={show(value)} 在 {key}={val!r} 下被放行：{got}"


@pytest.mark.parametrize("value", [MISSING, None, ""], ids=["missing", "null", "empty"])
@pytest.mark.parametrize("pname", ["compat+privacy", "strict", "build+off_host"])
def test_an_absent_privacy_is_public(value: Any, pname: str) -> None:
    """catalog-v1 §4: "absent, empty, none, null, public -> public"."""
    cat = contract()
    got = verdict(cat, with_field("privacy", value), PRIVACY_PROFILES[pname])
    want = verdict(cat, with_field("privacy", "public"), PRIVACY_PROFILES[pname])
    assert got == want, f"{pname}: privacy={show(value)} -> {got}，public -> {want}"


@pytest.mark.parametrize("value", [MISSING, None], ids=["missing", "null"])
def test_the_resolve_stage_treats_an_absent_privacy_as_public(value: Any) -> None:
    """catalog-v1 §4 + §6.4: privacy missing/None resolves like public."""
    cat = contract()
    got = verdict(cat, with_field("privacy", value), RESOLVE)
    want = verdict(cat, with_field("privacy", "public"), RESOLVE)
    assert got == want, f"resolve: privacy={show(value)} -> {got}，public -> {want}"


@pytest.mark.parametrize("value", ["   ", "\t"], ids=["spaces", "tab"])
def test_a_whitespace_privacy_is_classified_like_its_normalized_form(value: str) -> None:
    """catalog-v1 §4; 规范缺口：表里没有纯空白，按『anything else』应为 unknown。

    Measured (and pinned by MX2 ``test_the_contract_folds_case_and_whitespace``):
    ``normalize_privacy`` folds whitespace to ``public``.  This test pins that
    ``admit`` agrees with ``normalize_privacy`` in every profile -- the two
    public entry points must not disagree on the same input.
    """
    cat = contract()
    canonical = cat.normalize_privacy(value)
    got = all_verdicts(cat, with_field("privacy", value))
    want = all_verdicts(cat, with_field("privacy", canonical))
    assert got == want, f"privacy={value!r} (normalize={canonical!r})：admit {got} vs {want}"


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "\t", 123, True, b"public"],
    ids=["null", "empty", "spaces", "tab", "int", "bool", "bytes"],
)
def test_normalize_privacy_on_blank_and_non_string_input(value: Any) -> None:
    """catalog-v1 §4: null/empty -> public (table), whitespace-only -> unknown, non-string -> \
unknown.

    Aligned 2026-11-26 to catalog-v1 :98 and :100-101 (070-N46): "Empty" is
    the zero-length string; a whitespace-only value is not empty and maps to
    ``unknown``.  The old expectation (whitespace folds to ``public``) predates
    that ruling.
    """
    cat = contract()
    got = cat.normalize_privacy(value)
    want = "public" if value is None or value == "" else "unknown"
    assert got == want, f"normalize_privacy({value!r}) = {got!r}，期望 {want!r}"


# ---------------------------------------------------------------------------
# A.2 sensitivity fields and tag prefixes -- each prefix on its own
# ---------------------------------------------------------------------------


def _assert_local_private(cat: Any, obj: Mapping[str, Any], what: str) -> None:
    """The four observable consequences of ``local-private`` (catalog-v1 §4, §6.3)."""
    got = all_verdicts(cat, obj, PRIVACY_PROFILES)
    assert got["strict"][0] == "privacy", f"{what}: strict {got}"
    assert got["build+off_host"][0] is not None, f"{what}: off-host 放行了 {got}"
    assert got["resolve"][0] == "filtered_privacy", f"{what}: resolve {got}"
    assert (
        got["compat+privacy"][0] is None and "privacy:local-private" in got["compat+privacy"][1]
    ), f"{what}: compat+privacy 应放行并带 privacy:local-private 标签 {got}"


def _assert_classified_like_field(
    cat: Any,
    obj: Mapping[str, Any],
    field_value: str,
    what: str,
    profiles: Mapping[str, Any] = PRIVACY_PROFILES,
) -> None:
    """catalog-v1 §4 :104-106: strictest class wins, so a public record plus one
    tag of class X behaves exactly like a record whose privacy field is X
    (``mystery`` stands for ``unknown``)."""
    got = all_verdicts(cat, obj, profiles)
    want = all_verdicts(cat, record(privacy=field_value), profiles)
    assert got == want, f"{what}: {got} vs privacy 字段={field_value!r} {want}"


@pytest.mark.parametrize(
    "privacy", [MISSING, None, "public", "shared"], ids=["missing", "null", "public", "shared"]
)
def test_the_sensitivity_private_tag_makes_the_object_local_private(privacy: Any) -> None:
    """catalog-v1 §4: "local-private, private sensitivity tag -> local-private".

    Prefix ``sensitivity:`` on its own: ``sensitivity:private`` wins over a
    weaker or absent privacy field.
    """
    cat = contract()
    obj = with_field("privacy", privacy, tags=("sensitivity:private",))
    _assert_local_private(cat, obj, f"sensitivity:private + privacy={show(privacy)}")


@pytest.mark.parametrize("tag", ["Sensitivity:private", "SENSITIVITY:private"])
def test_a_case_variant_of_the_sensitivity_prefix_still_counts(tag: str) -> None:
    """catalog-v1 §4 :107: the prefix is compared case-insensitively."""
    cat = contract()
    _assert_local_private(cat, record(tags=(tag,)), tag)


@pytest.mark.parametrize(
    "tag", ["SENSITIVITY:PRIVATE", "sensitivity: private", "sensitivity:Private"]
)
def test_a_case_or_spacing_variant_of_the_sensitivity_class_is_unknown(tag: str) -> None:
    """catalog-v1 §4 :112-115 (Leo 2026-11-26): the ``<class>`` after the colon is
    compared literally -- not case-folded, not trimmed -- so these are ``unknown``.

    Aligned 2026-11-26: the old test (``..._sensitivity_tag_still_counts``)
    expected ``local-private`` for these spellings, written before the
    literal-class ruling.  ``unknown`` still fails closed everywhere.
    """
    cat = contract()
    _assert_classified_like_field(cat, record(tags=(tag,)), "mystery", tag)


def test_a_sensitivity_public_tag_is_public() -> None:
    """catalog-v1 §4 :108-109: "``sensitivity:public`` is ``public``" (070-N45).

    Aligned 2026-11-26: ``sensitivity:public`` used to be a parameter of
    ``test_any_other_sensitivity_tag_value_fails_closed_off_host`` (expected
    to be refused off-host); the contract now maps it through the table to
    ``public``, consistent with ``test_rulings_r2_k2.py``.
    """
    cat = contract()
    _assert_classified_like_field(
        cat, record(tags=("sensitivity:public",)), "public", "sensitivity:public"
    )


@pytest.mark.parametrize(
    "tag", ["sensitivity:local-private", "sensitivity:", "sensitivity:mystery"]
)
def test_any_other_sensitivity_tag_value_fails_closed_off_host(tag: str) -> None:
    """catalog-v1 §4 "anything else -> unknown" and §6.3 off-host safeguard.

    规范缺口：契约只给了 private 这个敏感度值。实测其余值（含 public）都按
    unknown 处理；这里只钉住安全方向：离机投影不放行，strict 不放行。
    """
    cat = contract()
    got = all_verdicts(cat, record(tags=(tag,)), PRIVACY_PROFILES)
    assert got["build+off_host"][0] is not None, f"{tag}: off-host 放行 {got}"
    assert got["strict"][0] is not None, f"{tag}: strict 放行 {got}"


@pytest.mark.parametrize(
    "tag", [" sensitivity:private", "sensitivity:private ", "\tsensitivity:private"]
)
def test_surrounding_whitespace_around_the_sensitivity_tag_is_trimmed(tag: str) -> None:
    """catalog-v1 §4 :106-107: "A tag is recognised after trimming surrounding whitespace".

    Aligned 2026-11-26: ``" sensitivity:private"`` used to be a parameter of
    the next test (expected: not the prefix, stays public); the 070-N45 text
    trims the tag first, so it is the sensitivity prefix and ``local-private``.
    """
    cat = contract()
    _assert_local_private(cat, record(privacy="public", tags=(tag,)), repr(tag))


@pytest.mark.parametrize("tag", ["x-sensitivity:private", "notsensitivity:private"])
def test_a_sensitivity_marker_not_at_the_start_of_the_tag_is_not_the_prefix(tag: str) -> None:
    """catalog-v1 §4/§5; 规范缺口：前缀规则只对 change event 写明（前导空白、中段不算）。

    Measured: a leading space or a mid-string ``sensitivity:`` is *not* the
    sensitivity prefix, so the object keeps its own privacy field (public,
    admitted off-host).  Pinned so that a change is noticed; the planner has to
    decide whether a malformed private marker should fail closed instead.
    """
    cat = contract()
    got = all_verdicts(cat, record(privacy="public", tags=(tag,)), PRIVACY_PROFILES)
    assert all(v[0] is None for v in got.values()), f"{tag!r}: {got}"


@pytest.mark.parametrize(
    ("tag", "field_value"),
    [
        ("privacy:local-private", "local-private"),
        ("Privacy:local-private", "local-private"),
        ("privacy:unknown", "mystery"),
        ("privacy:private", "mystery"),
        ("Privacy:Local-Private", "mystery"),
    ],
)
def test_a_privacy_prefixed_tag_takes_part_and_the_strictest_wins(
    tag: str, field_value: str
) -> None:
    """catalog-v1 §4 :104-110 (070-N45) + :112-115 (literal class) + :97 (``private`` only in a \
sensitivity tag).

    Aligned 2026-11-26: the old test ``..._does_not_override_the_privacy_field``
    pinned the pre-N45 behaviour (a ``privacy:`` tag is ignored, so
    ``privacy:local-private`` could leave the host).  Now every
    ``privacy:<class>`` tag takes part:

    * ``privacy:local-private`` (prefix any case) -> ``local-private``;
    * ``privacy:unknown`` -> ``unknown`` ("unknown" is not a legacy input, :98);
    * ``privacy:private`` -> ``unknown`` (``private`` maps only in a
      ``sensitivity:`` tag, :97);
    * ``Privacy:Local-Private`` -> ``unknown`` (class compared literally).
    """
    cat = contract()
    _assert_classified_like_field(cat, record(privacy="public", tags=(tag,)), field_value, tag)


@pytest.mark.parametrize("tag", ["privacy:public", "privacy:shared", "Privacy:public"])
def test_a_public_or_shared_privacy_tag_does_not_tighten_a_public_record(tag: str) -> None:
    """Control for the test above (§4 :106-109): a ``privacy:public``/``privacy:shared`` tag
    on a public record ends at public/shared, i.e. like the matching field."""
    cat = contract()
    want = "shared" if tag.endswith("shared") else "public"
    _assert_classified_like_field(cat, record(privacy="public", tags=(tag,)), want, tag)


# History (2026-11-27): ``[spaces]`` and ``[tab]`` below carried a strict xfail
# (070-K1-emptysens, admit layer); both XPASSed(strict) on grok/fts-sensitivity
# rev67 @ 7c8d97d4 (3.14 and 3.11) and the markers were removed with the
# assertions unchanged.


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        pytest.param("   ", id="spaces"),
        pytest.param("\t", id="tab"),
        "none",
        "NULL",
        " null ",
        "public",
    ],
    ids=["null", "empty", "spaces", "tab", "str-none", "str-NULL", "pad-null", "public"],
)
def test_a_blank_sensitivity_class_has_no_effect(value: Any) -> None:
    """catalog-v1 §4 "Empty sensitivity field" (Leo 2026-11-26): empty, whitespace-only,
    null, or ``none``/``null`` (case-insensitive, trimmed) is treated as absent.

    Aligned 2026-11-26: the previous round (§11 of the acceptance report) split
    ``spaces`` off into ``test_a_whitespace_only_sensitivity_class_is_unknown``
    following the general "whitespace-only field is unknown" sentence; the new
    paragraph is specific to the sensitivity field and takes precedence, so
    that test is folded back here.  ``public`` stays: it is the least strict
    class and changes nothing on a public record.
    """
    cat = contract()
    got = all_verdicts(cat, with_field("sensitivity_class", value))
    want = all_verdicts(cat, with_field("sensitivity_class", MISSING))
    assert got == want, f"sensitivity_class={value!r}: {got} vs 缺失 {want}"


@pytest.mark.parametrize("value", ["private", "PRIVATE", "local-private"])
def test_a_private_sensitivity_class_fails_closed(value: str) -> None:
    """catalog-v1 §4 private sensitivity -> local-private (field spelling)."""
    cat = contract()
    got = all_verdicts(cat, record(sensitivity_class=value), PRIVACY_PROFILES)
    assert got["strict"][0] is not None and got["build+off_host"][0] is not None, f"{value}: {got}"
    assert got["resolve"][0] == "filtered_privacy", f"{value}: {got}"


@pytest.mark.parametrize("value", [None, "", 1, "true"], ids=["null", "empty", "int", "str"])
def test_a_non_boolean_sensitivity_flag_fails_closed(value: Any) -> None:
    """catalog-v1 §6 "booleans must be booleans" / invalid metadata fails closed."""
    cat = contract()
    got = all_verdicts(cat, record(sensitivity_private=value))
    assert all(v[0] is not None for v in got.values()), f"sensitivity_private={value!r}: {got}"


def test_a_true_sensitivity_flag_is_local_private() -> None:
    """catalog-v1 §4: the boolean form of the private sensitivity marker."""
    _assert_local_private(contract(), record(sensitivity_private=True), "sensitivity_private=True")


# ---------------------------------------------------------------------------
# A.3 profile-side identity / routing keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["tenant", "source", "change_event_prefix"])
@pytest.mark.parametrize("value", [None, 123, ("t1",)], ids=["null", "int", "tuple"])
def test_a_scalar_profile_key_rejects_null_and_non_strings(key: str, value: Any) -> None:
    """catalog-v1 §6: "Invalid configuration raises ValueError"."""
    cat = contract()
    with pytest.raises(ValueError):
        cat.admit(record(), {**COMPAT, key: value})


@pytest.mark.parametrize(
    "key",
    ["tenants", "allowed_sources", "clearance", "skip_privacy", "kind_set", "excluded_statuses"],
)
@pytest.mark.parametrize(
    "value",
    ["", "   ", "x", 123, (None,), (123,)],
    ids=["empty-str", "spaces-str", "str", "int", "null-item", "int-item"],
)
def test_a_sequence_profile_key_rejects_strings_and_non_string_items(key: str, value: Any) -> None:
    """catalog-v1 §6: "String sequences must be real sequences, not strings"."""
    cat = contract()
    base = BUILD if key == "skip_privacy" else COMPAT
    with pytest.raises(ValueError):
        cat.admit(record(), {**base, key: value})


@pytest.mark.parametrize(
    "value", [(), ("",), ("   ",), None], ids=["empty", "empty-item", "spaces-item", "null"]
)
@pytest.mark.parametrize("privacy", ["local-private", "unknown", "mystery"])
def test_a_blank_clearance_never_opens_the_stricter_classes(value: Any, privacy: str) -> None:
    """catalog-v1 §4 (unknown always fails closed) and §6.2 (strict default clearance).

    A blank clearance must not be read as "everything": local-private and
    unknown stay refused by strict and by the off-host build.
    """
    cat = contract()
    for name, base in (("strict", STRICT), ("build+off_host", BUILD_OFF_HOST)):
        prof = dict(base)
        if value is not None:
            prof["clearance"] = value
        else:
            prof["clearance"] = None
        got = verdict(cat, record(privacy=privacy), prof)
        assert got[0] is not None, f"{name} clearance={value!r} 放行了 privacy={privacy}: {got}"


@pytest.mark.parametrize("value", [(), ("",), ("   ",)], ids=["empty", "empty-item", "spaces-item"])
def test_a_blank_kind_set_admits_nothing(value: tuple) -> None:
    """catalog-v1 §5: "any other kind outside kind_set returns kind"."""
    cat = contract()
    got = verdict(cat, record(), {**COMPAT, "kind_set": value})
    assert got[0] == "kind", f"kind_set={value!r}: {got}"


@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "spaces"])
def test_a_blank_change_event_prefix_never_admits_a_default_change_event(value: str) -> None:
    """catalog-v1 §5; 规范缺口：空前缀契约未定义。

    Whatever a blank custom prefix means, it must not let an object carrying
    the *default* marker through as a memory while events are excluded
    (measured: ``""`` matches every tag -> ``change_event``; ``"   "`` matches
    nothing).  Only the empty string is held to that here; the spaces variant
    is reported.
    """
    cat = contract()
    obj = record(tags=("fleet_path:feedback-change-event-1",))
    got = verdict(cat, obj, {**BUILD, "change_event_prefix": value})
    if value == "":
        assert got[0] == "change_event", f"change_event_prefix='' : {got}"
    else:
        # Measured: a whitespace prefix replaces the default and so the default
        # marker is no longer recognised.  Pinned as measured.
        assert got[0] is None, f"change_event_prefix={value!r}: {got}"


@pytest.mark.parametrize("value", ["   ", "\t"], ids=["spaces", "tab"])
def test_a_whitespace_profile_tenant_matches_no_ordinary_tenant(value: str) -> None:
    """catalog-v1 §6.1 tenant rule; a whitespace scope must not mean "unscoped"."""
    cat = contract()
    for tenant in ("", "t1"):
        got = verdict(cat, record(tenant=tenant), {**COMPAT, "tenant": value})
        assert got[0] == "tenant", f"profile tenant={value!r} 记录 tenant={tenant!r}: {got}"


@pytest.mark.parametrize(
    ("pname", "key", "value"),
    [("resolve", "tenant", "t1"), ("compat", "tenants", ("t1",)), ("strict", "tenants", ("t1",))],
)
def test_every_stage_honours_the_tenant_key_it_accepts(pname: str, key: str, value: Any) -> None:
    """catalog-v1 §6: an accepted tenant key either scopes the stage or raises ValueError."""
    cat = contract()
    prof = {**ALL_PROFILES[pname], key: value}
    try:
        own = verdict(cat, record(tenant="t1"), prof)
        blank = verdict(cat, record(tenant=""), prof)
        other = verdict(cat, record(tenant="t2"), prof)
    except ValueError:
        return
    assert own[0] is None and blank[0] is not None and other[0] is not None, (
        f"{pname} {key}={value!r}: t1 -> {own}, '' -> {blank}, t2 -> {other}"
    )


# ---------------------------------------------------------------------------
# A.4 join / lifecycle reason codes are never blank (admit-everywhere §2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("join_status", MISSING),
        ("join_status", ""),
        ("lifecycle", MISSING),
        ("lifecycle", ""),
        ("lifecycle", None),
        ("lifecycle", "   "),
        ("lifecycle", "\t"),
    ],
    ids=[
        "join-missing",
        "join-empty",
        "life-missing",
        "life-empty",
        "life-null",
        "life-spaces",
        "life-tab",
    ],
)
def test_a_blank_join_or_lifecycle_never_yields_a_blank_reason(field: str, value: Any) -> None:
    """admit-everywhere-v1 §2: "Empty join/lifecycle has fixed reason codes, never an empty string".

    Whitespace join_status is the separate defect test below.
    """
    cat = contract()
    got = all_verdicts(cat, with_field(field, value))
    blank = {n: v for n, v in got.items() if isinstance(v[0], str) and not v[0].strip()}
    assert not blank, f"{field}={show(value)} 得到空白原因码：{blank}"


@pytest.mark.parametrize("value", ["   ", "\t"], ids=["spaces", "tab"])
def test_a_whitespace_join_status_has_a_fixed_build_reason(value: str) -> None:
    """admit-everywhere-v1 §2 + catalog-v1 §6.3 step 2 (join status)."""
    cat = contract()
    for name in ("build", "build+off_host"):
        got = verdict(cat, record(join_status=value), ALL_PROFILES[name])
        assert isinstance(got[0], str) and got[0].strip(), f"{name} join_status={value!r}: {got}"


# ---------------------------------------------------------------------------
# A.5 ObjectRef identity strings (catalog-v1 §2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "\t",
        123,
        True,
        b"mem:a",
        ["mem:a"],
        " mem:a",
        "mem:a ",
        "mem: a",
        "mem:",
        "kh:",
        "kh:#x",
    ],
    ids=[
        "null",
        "empty",
        "spaces",
        "tab",
        "int",
        "bool",
        "bytes",
        "list",
        "lead",
        "trail",
        "inner",
        "mem-empty",
        "kh-empty",
        "kh-heading-only",
    ],
)
def test_a_blank_padded_or_non_string_ref_is_refused(value: Any) -> None:
    """catalog-v1 §2: malformed/lossy untrusted input -> ``None``; the constructor raises \
ValueError."""
    cat = contract()
    assert cat.parse_object_ref(value) is None, (
        f"parse_object_ref({value!r}) = {cat.parse_object_ref(value)!r}"
    )
    assert cat.normalize_object_ref(value) is None, f"normalize_object_ref({value!r})"
    with pytest.raises(ValueError):
        cat.ObjectRef(value)


def test_a_whitespace_note_path_is_kept_not_collapsed() -> None:
    """catalog-v1 §2 (kh: path cleaning, no lossy normalization); 规范缺口：纯空白路径是否合法。

    Measured: ``kh: `` is accepted and percent-encoded to ``kh:%20``.  Pinned:
    it is never collapsed into the empty path (``kh:`` is refused) and
    normalization is idempotent.
    """
    cat = contract()
    once = cat.normalize_object_ref("kh: ")
    assert once is not None and once != "kh:", f"kh: -> {once!r}"
    assert cat.normalize_object_ref(once) == once, (
        f"不幂等：{once!r} -> {cat.normalize_object_ref(once)!r}"
    )


@pytest.mark.parametrize("value", [None, "", "   ", 123], ids=["null", "empty", "spaces", "int"])
def test_object_ref_from_edge_refuses_a_blank_id(value: Any) -> None:
    """catalog-v1 §2: ``object_ref_from_edge(id, "memory")`` on a blank id is not a memory ref."""
    cat = contract()
    try:
        got = cat.object_ref_from_edge(value, "memory")
    except (ValueError, TypeError):
        return
    assert got is None, f"object_ref_from_edge({value!r}) = {got!r}"


# ===========================================================================
# B. catalog-store-v1: sidecar, memory and candidate fields through the CLI
# ===========================================================================

_CLI = "import sys; from memfw.cli import app; sys.exit(app())"

VAULT_YAML = (
    "schema_version: 1\ncontent_format: markdown-frontmatter\ndefault_layer: current\n"
    "default_tier: hot\npermissions: propose_then_confirm\nhistory_keep: 2\n"
    "archive_keep_history: 1\nlog_keep_recent: 100\nbudget_level: 10MB\nbudget_mode: body\n"
    "budget_scope: hot\nanchor_always_hot: true\nkeyness_enabled: false\nkeyness_window: 20\n"
    "keyness_top_k: 5\nknowledge_protection_boost: 1.0\nauto_enforce_on_write: false\n"
)

MEMORY = (
    "---\nid: m-a\ntitle: Synthetic A\ncreated_at: '2026-11-23T00:00:00.000000Z'\n"
    "updated_at: '2026-11-23T00:00:00.000000Z'\nlayer: current\ntier: hot\n{tenant_line}"
    "source: manual\nprovenance: human-authored\nanchor: null\ntags: []\nversion: 1\nsummary: ''\n"
    "is_stub: false\narchive_ref: null\narchived_hash: null\nstrength: 0.5\nreference_count: 0\n"
    "last_access_interval_days: null\nmanually_marked: false\ngroup_key: null\n"
    "recorded_at: '2026-11-23T00:00:00.000000Z'\n---\n\nMX15BODYMARK synthetic body\n"
)

#: The note lives at ``notes/alpha.md``; the sidecar spells it relative to the
#: notes root (see MX2 ``SIDECAR_PATH_CONVENTION`` -- the open §5 dispute is
#: pinned there, not here).
NOTE_PATH = "alpha.md"
SIDECAR_OK = {"path": NOTE_PATH, "tenant": "''", "privacy": "shared", "about": "[]"}

YAML_VALUES = {
    "null": "null",
    "empty": "''",
    "spaces": "'   '",
    "int": "123",
    "list": "[a]",
    "bool": "true",
}

GOOD_CANDIDATE = {
    "relation": "cites",
    "src": "mem:m-a",
    "dst": f"kh:{NOTE_PATH}#Alpha",
    "origin": "candidate",
    "weight": 0.5,
    "evidence": {"producer": "mx15"},
}


def child_env(tmp_path: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child environment: HOME and XDG dirs inside tmp_path, no proxies."""
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
    )
    for key in [k for k in env if k.startswith("MEMFW_CATALOG_ADMIT_")]:
        env.pop(key)
    env.pop("MEMFW_CATALOG_DB", None)
    if extra:
        env.update(extra)
    return env


def run_cli(
    tmp_path: Path, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _CLI, *args],
        capture_output=True,
        text=True,
        env=child_env(tmp_path, env),
        cwd=str(tmp_path),
    )


def tail(proc: subprocess.CompletedProcess, n: int = 800) -> str:
    return (proc.stdout + "\n" + proc.stderr)[-n:]


def require_command(tmp_path: Path, *words: str) -> None:
    """Fail (not skip) when the ref under test does not ship the command."""
    proc = run_cli(tmp_path, *words, "--help")
    if proc.returncode != 0:
        pytest.fail(f"`memfw {' '.join(words)}` 不存在（本 ref 未实现）：\n{tail(proc)}")


def make_vault(
    root: Path,
    *,
    sidecar: Mapping[str, str | None] | None = SIDECAR_OK,
    sidecar_raw: str | None = None,
    tenant_line: str = "tenant: ''\n",
    candidate: str | None = None,
) -> Path:
    for name in ("memories", "notes", "note-meta", "_candidates/links"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")
    (root / "memories" / "m-a.md").write_text(
        MEMORY.format(tenant_line=tenant_line), encoding="utf-8"
    )
    (root / "notes" / NOTE_PATH).write_text("# Alpha\n\nMX15BODYMARK note body\n", encoding="utf-8")
    digest = hashlib.sha256(NOTE_PATH.encode("utf-8")).hexdigest()
    if sidecar_raw is not None:
        text = sidecar_raw
    elif sidecar is not None:
        lines = [f"{k}: {v}" for k, v in sidecar.items() if v is not None]
        text = "---\n" + "\n".join(lines) + "\n---\n\nMX15BODYMARK sidecar body\n"
    else:
        text = None
    if text is not None:
        (root / "note-meta" / f"{digest}.md").write_text(text, encoding="utf-8")
    if candidate is not None:
        (root / "_candidates" / "links" / "c.jsonl").write_text(candidate + "\n", encoding="utf-8")
    return root


def build(tmp_path: Path, root: Path) -> subprocess.CompletedProcess:
    return run_cli(tmp_path, "catalog", "build", "--vault", str(root))


def objects(root: Path) -> list[dict[str, Any]]:
    db = root / "catalog.sqlite3"
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(objects)")]
        return [dict(zip(cols, row, strict=False)) for row in con.execute("SELECT * FROM objects")]
    finally:
        con.close()


def row_for(root: Path, ref: str) -> dict[str, Any]:
    rows = [r for r in objects(root) if r.get("ref") == ref]
    assert rows, f"目录库里没有 {ref}：{[r.get('ref') for r in objects(root)]}"
    return rows[0]


def assert_build_refused(tmp_path: Path, root: Path, what: str) -> None:
    proc = build(tmp_path, root)
    assert proc.returncode != 0, (
        f"{what}：构建应失败，却成功了；"
        f"对象 {objects(root) if (root / 'catalog.sqlite3').exists() else []}"
    )
    assert not (root / "catalog.sqlite3").exists(), f"{what}：失败的构建留下了 catalog.sqlite3"
    assert "MX15BODYMARK" not in proc.stdout + proc.stderr, f"{what}：错误输出带出了正文"
    assert "Traceback" not in proc.stderr, f"{what}：未处理异常\n{tail(proc)}"


@pytest.mark.parametrize("variant", ["missing", *YAML_VALUES])
def test_a_sidecar_path_that_is_not_a_real_string_fails_the_build(
    tmp_path: Path, variant: str
) -> None:
    """catalog-store-v1 §5: "path is required and must equal the path used for the filename \
digest"."""
    require_command(tmp_path, "catalog")
    sc = dict(SIDECAR_OK)
    sc["path"] = None if variant == "missing" else YAML_VALUES[variant]
    root = make_vault(tmp_path / "v", sidecar=sc)
    assert_build_refused(tmp_path, root, f"sidecar path={variant}")


@pytest.mark.parametrize("variant", ["missing", "null", "spaces", "int", "list", "bool"])
def test_a_sidecar_tenant_that_is_absent_or_not_a_tenant_fails_the_build(
    tmp_path: Path, variant: str
) -> None:
    """catalog-store-v1 §5: "tenant is required in a confirmed sidecar"."""
    require_command(tmp_path, "catalog")
    sc = dict(SIDECAR_OK)
    sc["tenant"] = None if variant == "missing" else YAML_VALUES[variant]
    root = make_vault(tmp_path / "v", sidecar=sc)
    assert_build_refused(tmp_path, root, f"sidecar tenant={variant}")


def test_an_empty_sidecar_tenant_is_the_default_tenant(tmp_path: Path) -> None:
    """catalog-store-v1 §5 "the vault's canonical tenant value"; 规范缺口：'' 是否算 required \
已给出。

    Measured: ``tenant: ''`` builds and the note row has tenant ``""`` (the
    same value a note without a sidecar gets).  Pinned: it is never replaced
    by any other tenant.
    """
    require_command(tmp_path, "catalog")
    root = make_vault(tmp_path / "v", sidecar={**SIDECAR_OK, "tenant": "''"})
    proc = build(tmp_path, root)
    assert proc.returncode == 0, tail(proc)
    assert row_for(root, f"kh:{NOTE_PATH}").get("tenant") == "", row_for(root, f"kh:{NOTE_PATH}")


@pytest.mark.parametrize("variant", ["missing", "int", "list", "bool"])
def test_a_sidecar_privacy_that_is_absent_or_not_a_string_fails_the_build(
    tmp_path: Path, variant: str
) -> None:
    """catalog-store-v1 §5: "privacy is required ... invalid/unknown values fail closed"."""
    require_command(tmp_path, "catalog")
    sc = dict(SIDECAR_OK)
    sc["privacy"] = None if variant == "missing" else YAML_VALUES[variant]
    root = make_vault(tmp_path / "v", sidecar=sc)
    assert_build_refused(tmp_path, root, f"sidecar privacy={variant}")


@pytest.mark.parametrize("variant", ["null", "empty", "spaces"])
def test_a_blank_sidecar_privacy_follows_the_contract_vocabulary(
    tmp_path: Path, variant: str
) -> None:
    """catalog-store-v1 §5 ("canonical class or accepted legacy spelling") + catalog-v1 §4.

    规范缺口（有风险）：§5 说 privacy 必填，§4 又把 null/'' 当合法旧写法映射成 public。
    Measured: the build succeeds and the note becomes ``public`` -- an explicit
    but blank privacy in a *confirmed* sidecar ends up as the most permissive
    class, while a missing key fails the build.  Pinned: the stored class is
    exactly what ``normalize_privacy`` gives for the same value (no second
    vocabulary in the store).
    """
    require_command(tmp_path, "catalog")
    cat = contract()
    raw = {"null": None, "empty": "", "spaces": "   "}[variant]
    root = make_vault(tmp_path / "v", sidecar={**SIDECAR_OK, "privacy": YAML_VALUES[variant]})
    proc = build(tmp_path, root)
    if proc.returncode != 0:
        return  # failing the build is the stricter, also acceptable reading
    stored = row_for(root, f"kh:{NOTE_PATH}").get("privacy")
    assert stored == cat.normalize_privacy(raw), (
        f"privacy={variant}: 存为 {stored!r}，契约词表给 {cat.normalize_privacy(raw)!r}"
    )


@pytest.mark.parametrize("variant", ["null", "empty", "spaces", "int"])
def test_a_blank_or_non_string_about_item_fails_the_build(tmp_path: Path, variant: str) -> None:
    """catalog-store-v1 §5: "Each item is a canonical concept oid"."""
    require_command(tmp_path, "catalog")
    raw = (
        "---\n"
        f"path: {NOTE_PATH}\ntenant: ''\nprivacy: shared\nabout:\n  - {YAML_VALUES[variant]}\n"
        "---\n"
    )
    root = make_vault(tmp_path / "v", sidecar_raw=raw)
    assert_build_refused(tmp_path, root, f"about item={variant}")


@pytest.mark.parametrize(
    ("variant", "line", "expected"),
    [
        ("missing", "", ""),
        ("null", "tenant: null\n", ""),
        ("empty", "tenant: ''\n", ""),
        ("spaces", "tenant: '   '\n", "   "),
    ],
)
def test_a_blank_memory_tenant_is_stored_without_inventing_a_tenant(
    tmp_path: Path, variant: str, line: str, expected: str
) -> None:
    """catalog-store-v1 §3.1 (tenant metadata, no inference); 规范缺口：记忆 tenant 空值契约未定义。

    Measured: missing / null / '' become ``""``; whitespace is kept verbatim
    (and is then refused by every tenant-checking profile, see group A).
    Pinned: whitespace is never folded into ``""`` (that would widen it).
    """
    require_command(tmp_path, "catalog")
    # No sidecar: measured, a confirmed sidecar with tenant "default" is refused
    # (invalid_note_sidecar) once the memories no longer carry that tenant --
    # see the report; this test isolates the memory field.
    root = make_vault(tmp_path / "v", tenant_line=line, sidecar=None)
    proc = build(tmp_path, root)
    assert proc.returncode == 0, tail(proc)
    got = row_for(root, "mem:m-a").get("tenant")
    assert got == expected, f"memory tenant={variant}: 存为 {got!r}"


def test_a_non_string_memory_tenant_fails_the_build(tmp_path: Path) -> None:
    """catalog-store-v1 §3.1: fixed metadata schema; invalid metadata is a build error."""
    require_command(tmp_path, "catalog")
    root = make_vault(tmp_path / "v", tenant_line="tenant: 123\n")
    assert_build_refused(tmp_path, root, "memory tenant=123")


@pytest.mark.parametrize("field", ["relation", "src", "dst"])
@pytest.mark.parametrize("variant", ["missing", "null", "empty", "spaces", "int"])
def test_a_blank_or_non_string_candidate_endpoint_fails_the_build(
    tmp_path: Path, field: str, variant: str
) -> None:
    """catalog-store-v1 §6: required fields; "an invalid endpoint or an unknown relation fails the \
build"."""
    require_command(tmp_path, "catalog")
    row = dict(GOOD_CANDIDATE)
    if variant == "missing":
        row.pop(field)
    else:
        row[field] = {"null": None, "empty": "", "spaces": "   ", "int": 123}[variant]
    root = make_vault(tmp_path / "v", candidate=json.dumps(row))
    assert_build_refused(tmp_path, root, f"candidate {field}={variant}")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("weight", None),
        ("weight", "0.5"),
        ("weight", True),
        ("evidence", None),
        ("evidence", "x"),
        ("evidence", []),
        ("origin", None),
        ("origin", ""),
        ("origin", " candidate"),
    ],
    ids=[
        "weight-null",
        "weight-str",
        "weight-bool",
        "evidence-null",
        "evidence-str",
        "evidence-list",
        "origin-null",
        "origin-empty",
        "origin-padded",
    ],
)
def test_a_mistyped_candidate_field_fails_the_build(tmp_path: Path, field: str, value: Any) -> None:
    """catalog-store-v1 §6: weight is a finite JSON number, evidence a JSON object, origin \
literally "candidate"."""
    require_command(tmp_path, "catalog")
    row = {**GOOD_CANDIDATE, field: value}
    root = make_vault(tmp_path / "v", candidate=json.dumps(row))
    assert_build_refused(tmp_path, root, f"candidate {field}={value!r}")


def test_the_well_formed_fixture_builds(tmp_path: Path) -> None:
    """Control for group B: the unmodified fixture builds, so every refusal above is the field's."""
    require_command(tmp_path, "catalog")
    root = make_vault(tmp_path / "v", candidate=json.dumps(GOOD_CANDIDATE))
    proc = build(tmp_path, root)
    assert proc.returncode == 0, tail(proc)
    note = row_for(root, f"kh:{NOTE_PATH}")
    assert (note.get("tenant"), note.get("privacy")) == ("", "shared"), note


# ===========================================================================
# C. admit-everywhere-v1 §1/§5: the QMD switch value
# ===========================================================================


def _qmd_vault(tmp_path: Path) -> Path:
    root = tmp_path / "qv"
    proc = run_cli(tmp_path, "init", str(root))
    assert proc.returncode == 0, tail(proc)
    for privacy in ("public", "shared", "local-private"):
        proc = run_cli(
            tmp_path,
            "add",
            "--root",
            str(root),
            "--title",
            f"synthetic {privacy}",
            "--body",
            "synthetic body",
            "--privacy",
            privacy,
        )
        assert proc.returncode == 0, tail(proc)
    return root


def _switch_state(tmp_path: Path, root: Path, value: str | None, tag: str) -> dict[str, Any]:
    """The export's skip-reason keys for one switch value.

    The synthetic vault has no lifecycle source (its format is not in any
    contract), so every memory is ``unjoined`` and the actual privacy skip is
    not reachable.  What *is* observable is the switch state: with the
    catalogue admission on, the export's ``counts.skipped`` carries the extra
    ``privacy`` reason key (admit-everywhere-v1 §5: "each is counted under its
    fixed skip reason").
    """
    out = tmp_path / f"out-{tag}"
    extra = {} if value is None else {"MEMFW_CATALOG_ADMIT_QMD": value}
    proc = run_cli(
        tmp_path, "projection", "export", "--root", str(root), "--out", str(out), env=extra
    )
    assert proc.returncode == 0, f"MEMFW_CATALOG_ADMIT_QMD={value!r} 导出失败：\n{tail(proc)}"
    doc = json.loads(proc.stdout.strip().splitlines()[-1])
    return doc["counts"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "off"), ("0", "off"), ("", "off"), ("   ", "off"), ("1", "on")],
    ids=["unset", "zero", "empty", "spaces", "one"],
)
def test_the_qmd_switch_value(tmp_path: Path, value: str | None, expected: str) -> None:
    """admit-everywhere-v1 §1 ("=1" enables; unset/0 is the rollback) and §5.

    规范缺口：'' 和纯空白没写；按环境变量惯例当作未设置（off）。
    Every case first checks that "1" really switches (control), so a ref
    without the switch fails here instead of passing the "off" cases vacuously.
    Only the switch *state* is observed (see ``_switch_state``); the count
    totals must be identical in both states for this all-unjoined vault.
    """
    root = _qmd_vault(tmp_path)
    on = _switch_state(tmp_path, root, "1", "probe-on")
    off = _switch_state(tmp_path, root, None, "probe-off")
    assert "privacy" in on["skipped"] and "privacy" not in off["skipped"], (
        f"开关基准不成立：=1 -> {on['skipped']}，unset -> {off['skipped']}"
    )
    got = _switch_state(tmp_path, root, value, "case")
    state = "on" if "privacy" in got["skipped"] else "off"
    assert state == expected, f"MEMFW_CATALOG_ADMIT_QMD={value!r}: 判为 {state}，counts={got}"
    assert got["vault_documents"] == off["vault_documents"] == 3, got


# ===========================================================================
# D. memory-knowledge-links-v1: kh_ref / tenant / clearance on the read-only CLI
# ===========================================================================


@pytest.fixture
def mkl_vault(tmp_path: Path) -> Path:
    root = tmp_path / "mv"
    proc = run_cli(tmp_path, "init", str(root))
    assert proc.returncode == 0, tail(proc)
    return root


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("kh:", "invalid"),
        ("kh: ", "invalid"),
        ("123", "invalid"),
        ("mem:m-a", "invalid"),
    ],
    ids=["empty", "spaces", "kh-empty", "kh-space", "digits", "memory-ref"],
)
def test_cited_by_refuses_a_blank_or_non_note_ref(
    tmp_path: Path, mkl_vault: Path, value: str, why: str
) -> None:
    """memory-knowledge-links-v1 §3: cited-by takes one note ref and canonicalizes it.

    A blank or non-note ref is refused with a nonzero exit and a readable
    message, never a traceback and never an empty success.
    """
    require_command(tmp_path, "graph", "cited-by")
    proc = run_cli(tmp_path, "graph", "cited-by", value, "--root", str(mkl_vault))
    assert proc.returncode != 0, f"kh_ref={value!r} 被接受：{tail(proc)}"
    assert "Traceback" not in proc.stderr, tail(proc)
    assert "kh_ref" in proc.stderr, f"kh_ref={value!r} 的错误信息没点名 kh_ref：{tail(proc)}"


def test_cited_by_canonicalizes_a_legacy_note_ref(tmp_path: Path, mkl_vault: Path) -> None:
    """memory-knowledge-links-v1 §3: a legacy ``note:`` spelling is canonicalized, not rejected."""
    require_command(tmp_path, "graph", "cited-by")
    rebuilt = run_cli(tmp_path, "graph", "rebuild", "--root", str(mkl_vault))
    assert rebuilt.returncode == 0, tail(rebuilt)
    legacy_ref = run_cli(tmp_path, "graph", "cited-by", "note:alpha.md", "--root", str(mkl_vault))
    canonical = run_cli(tmp_path, "graph", "cited-by", "kh:alpha.md", "--root", str(mkl_vault))
    assert canonical.returncode == 0, f"对照组 kh:alpha.md 失败：{tail(canonical)}"
    canonical_doc = json.loads(canonical.stdout.strip().splitlines()[-1])
    assert legacy_ref.returncode == 0, f"note:alpha.md 被拒：{tail(legacy_ref)}"
    legacy_doc = json.loads(legacy_ref.stdout.strip().splitlines()[-1])
    assert legacy_doc == canonical_doc, f"note: -> {tail(legacy_ref)}\nkh: -> {tail(canonical)}"


@pytest.mark.parametrize(
    "command",
    [("graph", "cited-by", "kh:alpha.md"), ("card-search", "probe")],
    ids=["cited-by", "card-search"],
)
@pytest.mark.parametrize("value", ["", "   ", "unknown", "mystery"])
def test_a_blank_or_unknown_clearance_is_refused(
    tmp_path: Path, mkl_vault: Path, command: tuple, value: str
) -> None:
    """memory-knowledge-links-v1 §3/§4 (visibility, "unknown ... drops"); catalog-v1 §4 unknown \
fails closed.

    A clearance that is blank or names ``unknown`` cannot be used to widen the
    read: the CLI refuses it with a nonzero exit.
    """
    require_command(tmp_path, *command[:2] if command[0] == "graph" else command[:1])
    proc = run_cli(tmp_path, *command, "--root", str(mkl_vault), "--clearance", value)
    assert proc.returncode != 0, f"{command[0]} --clearance {value!r} 被接受：{tail(proc)}"
    assert "Traceback" not in proc.stderr, tail(proc)


@pytest.mark.parametrize(
    "command",
    [("graph", "cited-by", "kh:alpha.md"), ("card-search", "probe")],
    ids=["cited-by", "card-search"],
)
@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "spaces"])
def test_a_blank_tenant_option_does_not_crash_a_read_only_lane(
    tmp_path: Path, mkl_vault: Path, command: tuple, value: str
) -> None:
    """memory-knowledge-links-v1 §3/§4 (read-only, tenants must agree); 规范缺口：空白 --tenant \
语义未定义。

    Measured: accepted; on an empty vault the result is empty.  Pinned: no
    crash, valid JSON, nothing returned.  Whether whitespace means "no tenant"
    or "a tenant named '   '" cannot be told apart without fixture data and is
    reported as a gap.
    """
    if command[0] == "graph":
        require_command(tmp_path, "graph", "cited-by")
        run_cli(tmp_path, "graph", "rebuild", "--root", str(mkl_vault))
    else:
        require_command(tmp_path, "card-search")
    proc = run_cli(tmp_path, *command, "--root", str(mkl_vault), "--tenant", value)
    assert proc.returncode == 0, tail(proc)
    doc = json.loads(proc.stdout.strip().splitlines()[-1])
    items = doc.get("memory_ids", doc.get("cards"))
    assert items == [], f"{command[0]} --tenant {value!r}: {doc}"


@pytest.mark.parametrize("value", ["", "   ", "\t"], ids=["empty", "spaces", "tab"])
def test_a_blank_card_query_returns_no_cards(tmp_path: Path, mkl_vault: Path, value: str) -> None:
    """memory-knowledge-links-v1 §4: lexical card lane, bounded and stable; a blank query matches \
nothing."""
    require_command(tmp_path, "card-search")
    proc = run_cli(tmp_path, "card-search", value, "--root", str(mkl_vault))
    assert proc.returncode == 0, tail(proc)
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"cards": []}, proc.stdout
