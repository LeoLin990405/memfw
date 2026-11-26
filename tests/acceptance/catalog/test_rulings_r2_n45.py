"""070-N45: privacy / sensitivity fields and tags take part in classification; strictest wins.

Contract: ``<inbox>/contracts/catalog-v1.md`` section 4
("Privacy vocabulary"), the paragraph "Fields and tags (Leo 2026-11-25,
070-N45)", together with the vocabulary table, "Unknown always fails closed"
and "public and shared have equal strictness, below local-private and
unknown"; section 6.2 (strict, legacy public/shared clearance), 6.3 (off-host
admits only public and shared, cannot be overridden) and 6.4 (resolve ->
``filtered_privacy``).
Ruling background: ``<inbox>/rulings-070-080-20261125.md``
section 3.8, 070-N45 (option A).

Independence: written by the acceptance author from the contract text only.
No implementation source under ``src/`` or ``packages/*/src`` was read; only
the public names of ``memfw_catalog_contract`` and the signature of
``ObjectRecord`` (``inspect.signature``) were looked at.  The sensitivity
*field* is ``ObjectRecord.sensitivity_class`` (from that signature).

How the class is observed (black box, public entry point ``admit``):

* ``strict`` with ``clearance`` set to exactly one class admits an object iff
  its resulting class is that class (checked by the field-only controls
  below).  ``observed_class`` tries ``public``, ``shared``, ``local-private``;
  if none admits, the class is ``unknown``.
* ``projection`` build with ``off_host=True`` must admit iff the class is
  ``public``/``shared`` (6.3) -- the "does it leave the host" consequence.
* ``projection`` resolve must report ``filtered_privacy`` for
  ``local-private``/``unknown`` and admit ``public``/``shared`` (6.4, default
  clearance).

All data is synthetic metadata; nothing touches a vault or ``~/.local/share``.
Proxy variables are cleared by an autouse fixture.  The product package is
imported inside the ``catalog`` fixture, so a baseline without the semantics
fails, it does not error at collection.
"""

from __future__ import annotations

from typing import Any

import pytest

from conftest import NOW, record

STRICT = {"name": "strict", "now": NOW}
OFF_HOST = {"name": "projection", "stage": "build", "off_host": True}
RESOLVE = {"name": "projection", "stage": "resolve", "now": NOW}

ON_HOST_ONLY = {"local-private", "unknown"}
OFF_HOST_OK = {"public", "shared"}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


def observed_class(cat: Any, obj: Any) -> str:
    for cls in ("public", "shared", "local-private"):
        if cat.admit(obj, {**STRICT, "clearance": (cls,)}).reason is None:
            return cls
    return "unknown"


def observe(cat: Any, obj: Any) -> dict[str, Any]:
    return {
        "class": observed_class(cat, obj),
        "off_host": cat.admit(obj, OFF_HOST).reason,
        "resolve": cat.admit(obj, RESOLVE).reason,
    }


def describe(obj: Any) -> str:
    keys = ("privacy", "sensitivity_class", "tags")
    return ", ".join(f"{k}={obj.get(k)!r}" for k in keys if k in obj)


def assert_class(cat: Any, obj: Any, allowed: set[str] | str) -> None:
    allowed = {allowed} if isinstance(allowed, str) else set(allowed)
    got = observe(cat, obj)
    what = f"输入[{describe(obj)}] 实际 {got}，期望 class ∈ {sorted(allowed)}"
    assert got["class"] in allowed, what
    if allowed <= OFF_HOST_OK:
        assert got["off_host"] is None, f"off-host 应放行：{what}"
        assert got["resolve"] is None, f"resolve 应放行：{what}"
    elif allowed <= ON_HOST_ONLY:
        assert got["off_host"] is not None, f"off-host 放行了（离机）：{what}"
        assert got["resolve"] == "filtered_privacy", f"resolve 应 filtered_privacy：{what}"


def obj(privacy: Any = "public", tags: tuple[str, ...] = (), **extra: Any) -> dict[str, Any]:
    return record(privacy=privacy, tags=tags, **extra)


PREFIXES = [pytest.param("privacy", id="privacy"), pytest.param("sensitivity", id="sensitivity")]


# ---------------------------------------------------------------------------
# controls: field only, no qualifying tag (must pass on any build)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "privacy,expected",
    [("public", "public"), ("", "public"), ("shared", "shared"), ("fleet", "shared"),
     ("local-private", "local-private"), ("mystery", "unknown")],
)
def test_control_privacy_field_only(catalog, privacy: str, expected: str) -> None:
    """§4 table, field only; validates the observation method itself."""
    assert_class(catalog, obj(privacy), expected)


@pytest.mark.parametrize("tags", [(), ("topic:fruit",), ("fleet_path:somewhere",)], ids=["none", "topic", "fleet_path"])
def test_control_unrelated_tags_do_not_change_the_class(catalog, tags: tuple[str, ...]) -> None:
    assert_class(catalog, obj("public", tags), "public")


# ---------------------------------------------------------------------------
# positive: each prefix on its own raises the class
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("field", ["public", "shared"])
def test_local_private_tag_tightens_a_public_or_shared_field(catalog, prefix: str, field: str) -> None:
    """§4 N45: `<prefix>:local-private` -> local-private; must not leave the host."""
    assert_class(catalog, obj(field, (f"{prefix}:local-private",)), "local-private")


def _object_record(catalog, tags: tuple[str, ...]) -> Any:
    return catalog.ObjectRecord(ref="mem:alpha", kind="memory", privacy="public", lifecycle="active",
                                lifecycle_join="ok", join_status="ok", tags=tags)


def test_control_object_record_instance_without_tag(catalog) -> None:
    got = observe(catalog, _object_record(catalog, ()))
    assert got == {"class": "public", "off_host": None, "resolve": None}, f"ObjectRecord 无标签: {got}"


def test_local_private_tag_on_an_object_record_instance(catalog) -> None:
    """§6: an ObjectRecord and its mapping are equivalent; same rule on the dataclass."""
    got = observe(catalog, _object_record(catalog, ("privacy:local-private",)))
    assert got["class"] == "local-private" and got["off_host"] is not None, f"ObjectRecord: {got}"


@pytest.mark.parametrize("prefix", PREFIXES)
def test_public_tag_value_is_public_not_unknown(catalog, prefix: str) -> None:
    """§4 N45: "`sensitivity:public` is `public`" (and likewise for privacy:)."""
    assert_class(catalog, obj("public", (f"{prefix}:public",)), "public")


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("value", ["shared", "fleet"])
def test_shared_tag_value_is_shared_not_unknown(catalog, prefix: str, value: str) -> None:
    """§4 table: fleet/shared -> shared.

    〔判断〕字段 public + 标签 shared：public 与 shared 同级，"取最严"无法在
    二者间分出胜负，所以只断言结果在 {public, shared}（且离机放行），即标签
    没被当成 unknown。用字段 shared 再测一次确定值。
    """
    assert_class(catalog, obj("public", (f"{prefix}:{value}",)), {"public", "shared"})
    assert_class(catalog, obj("shared", (f"{prefix}:{value}",)), "shared")


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("value", ["secret", "unknown", "private-ish"])
def test_unknown_tag_value_fails_closed(catalog, prefix: str, value: str) -> None:
    """§4: "anything else -> unknown"; unknown fails closed."""
    assert_class(catalog, obj("public", (f"{prefix}:{value}",)), "unknown")


# ---------------------------------------------------------------------------
# strictest wins: a tag can never loosen the field, conflicts take the strictest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("value", ["public", "shared", "fleet"])
def test_tag_cannot_loosen_a_local_private_field(catalog, prefix: str, value: str) -> None:
    assert_class(catalog, obj("local-private", (f"{prefix}:{value}",)), "local-private")


@pytest.mark.parametrize("prefix", PREFIXES)
def test_tag_cannot_loosen_an_unknown_field(catalog, prefix: str) -> None:
    assert_class(catalog, obj("mystery", (f"{prefix}:public",)), "unknown")


@pytest.mark.parametrize(
    "tags",
    [
        ("privacy:public", "privacy:local-private"),
        ("privacy:local-private", "privacy:public"),
        ("sensitivity:public", "sensitivity:local-private"),
        ("sensitivity:local-private", "sensitivity:public"),
        ("privacy:public", "sensitivity:local-private"),
        ("sensitivity:public", "privacy:local-private"),
    ],
    ids=["pp-then-plp", "plp-then-pp", "sp-then-slp", "slp-then-sp", "pp+slp", "sp+plp"],
)
def test_conflicting_tags_take_the_strictest_regardless_of_order(catalog, tags) -> None:
    assert_class(catalog, obj("public", tags), "local-private")


@pytest.mark.parametrize("prefix", PREFIXES)
def test_unknown_tag_beside_a_public_tag_fails_closed(catalog, prefix: str) -> None:
    assert_class(catalog, obj("public", (f"{prefix}:public", f"{prefix}:secret")), "unknown")


@pytest.mark.parametrize("tags", [("privacy:local-private", "sensitivity:secret"),
                                  ("sensitivity:local-private", "privacy:secret")],
                         ids=["plp+ssecret", "slp+psecret"])
def test_local_private_and_unknown_tags_both_stay_on_host(catalog, tags) -> None:
    """〔判断〕契约只说二者都高于 public/shared，没给 local-private 与 unknown 的先后，
    所以只断言结果 ∈ {local-private, unknown} 且不离机。"""
    assert_class(catalog, obj("public", tags), {"local-private", "unknown"})


# ---------------------------------------------------------------------------
# the sensitivity *field* takes part too
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("privacy", ["public", "shared"])
def test_sensitivity_field_local_private_tightens_the_privacy_field(catalog, privacy: str) -> None:
    assert_class(catalog, obj(privacy, sensitivity_class="local-private"), "local-private")


def test_sensitivity_field_public_is_public(catalog) -> None:
    assert_class(catalog, obj("public", sensitivity_class="public"), "public")


def test_sensitivity_field_public_cannot_loosen_a_local_private_privacy_field(catalog) -> None:
    assert_class(catalog, obj("local-private", sensitivity_class="public"), "local-private")


def test_sensitivity_field_unknown_value_fails_closed(catalog) -> None:
    assert_class(catalog, obj("public", sensitivity_class="secret"), "unknown")


@pytest.mark.parametrize("prefix", PREFIXES)
def test_sensitivity_field_and_tag_combine(catalog, prefix: str) -> None:
    """Field public, sensitivity field public, tag local-private -> local-private."""
    assert_class(catalog, obj("public", (f"{prefix}:local-private",), sensitivity_class="public"),
                 "local-private")


# ---------------------------------------------------------------------------
# tag normalisation: surrounding whitespace trimmed, prefix case-insensitive
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("pad", [(" ", " "), ("\t", ""), ("", "\n"), ("  ", "\t ")],
                         ids=["spaces", "lead-tab", "trail-nl", "mixed"])
def test_surrounding_whitespace_is_trimmed(catalog, prefix: str, pad) -> None:
    tag = f"{pad[0]}{prefix}:local-private{pad[1]}"
    assert_class(catalog, obj("public", (tag,)), "local-private")


@pytest.mark.parametrize(
    "spelled",
    ["PRIVACY", "Privacy", "pRiVaCy", "SENSITIVITY", "Sensitivity", "sEnSiTiViTy"],
)
def test_prefix_is_case_insensitive(catalog, spelled: str) -> None:
    assert_class(catalog, obj("public", (f"{spelled}:local-private",)), "local-private")


@pytest.mark.parametrize("prefix", PREFIXES)
def test_trimmed_upper_prefix_public_value_is_public(catalog, prefix: str) -> None:
    """`  SENSITIVITY:public ` -> public: trimming and prefix case do not make it unknown."""
    assert_class(catalog, obj("public", (f"  {prefix.upper()}:public ",)), "public")


# ---------------------------------------------------------------------------
# negative: prefixes that do not qualify do not tighten
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tag",
    ["x-sensitivity:local-private", "x-privacy:local-private", "mysensitivity:local-private",
     "myprivacy:local-private", "sensitivity-x:local-private", "privacy_local-private",
     "privacy", "sensitivity", "privacy local-private", "sensitivity=local-private"],
)
def test_non_qualifying_prefix_does_not_tighten(catalog, tag: str) -> None:
    """§4 N45: "Other prefixes such as `x-sensitivity:` do not qualify"; a tag
    without the `<prefix>:` shape is not a `privacy:<class>`/`sensitivity:<class>` tag."""
    assert_class(catalog, obj("public", (tag,)), "public")


@pytest.mark.parametrize("tag", ["x-sensitivity:secret", "x-privacy:secret"])
def test_non_qualifying_prefix_with_unknown_value_is_ignored(catalog, tag: str) -> None:
    """A non-qualifying tag is ignored entirely, so its odd value is not "unknown" either."""
    assert_class(catalog, obj("public", (tag,)), "public")


# ---------------------------------------------------------------------------
# boundaries derived literally from the table
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "accept070r2：fix070r2/catalog@8621d5b8 对标签的 <class> 做了大小写折叠"
        "（privacy:PUBLIC→public、privacy:LOCAL-PRIVATE→local-private）。〔判断〕实现偏离契约字面："
        "catalog-v1 §4 只让前缀不区分大小写，<class> 按表映射，而字段层 normalize_privacy('PUBLIC') "
        "已被 test_catalog_metadata 钉为 unknown；PUBLIC/Shared 方向是放宽（unknown→可离机）。"
        "Leo 2026-11-26 已裁定按字面（catalog-v1 §4 Tag class matching），实现待 fix070r3/catalog"
    ),
)
@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("value", ["LOCAL-PRIVATE", "Local-Private", "PUBLIC", "Shared"])
def test_class_part_is_not_case_folded(catalog, prefix: str, value: str) -> None:
    """〔判断，按字面〕N45 只说 *prefix* 不区分大小写，`<class>` "maps through the
    table above"；表项是小写字面量，大写不在表里 -> "anything else" -> unknown。
    （与 test_catalog_metadata 已钉的 normalize_privacy("PUBLIC") == "unknown" 一致。）"""
    assert_class(catalog, obj("public", (f"{prefix}:{value}",)), "unknown")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "accept070r2：fix070r2/catalog@8621d5b8 把冒号后的空白也去掉了（'privacy: public'→public）。"
        "〔判断〕实现偏离契约字面：catalog-v1 §4 只修剪整个标签的首尾空白，' public' 不在表里应为 "
        "unknown；方向是放宽。Leo 2026-11-26 已裁定按字面（catalog-v1 §4 Tag class matching），实现待 fix070r3/catalog"
    ),
)
@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("value", [" local-private", " public", "\tshared"])
def test_whitespace_inside_after_colon_is_not_trimmed(catalog, prefix: str, value: str) -> None:
    """〔判断，按字面〕只修剪整个标签的 *surrounding* 空白；冒号后的空白属于
    `<class>`，" public" 不在表里 -> unknown（070-N46 也明确空白不等于空）。"""
    assert_class(catalog, obj("public", (f"{prefix}:{value}",)), "unknown")


@pytest.mark.parametrize("prefix", PREFIXES)
def test_empty_class_tag_maps_to_unknown(catalog, prefix: str) -> None:
    """catalog-v1 §4「Tag class matching」(Leo 2026-11-26)：空 class 的标签（`privacy:` /
    `sensitivity:`）是 unknown，不是 public；empty -> public 那一行只适用于字段。
    （accept070r3：原 test_empty_class_maps_to_public 按旧字面期望 public，契约改后改期望。）"""
    assert_class(catalog, obj("public", (f"{prefix}:",)), "unknown")


def test_sensitivity_private_tag_maps_to_local_private(catalog) -> None:
    """catalog-v1 §4 表 (Leo 2026-11-26)：`private` 仅在 `sensitivity:` 标签里映射为
    `local-private`（保留旧数据在本机可召回，永不离机）。"""
    assert_class(catalog, obj("public", ("sensitivity:private",)), "local-private")


def test_privacy_private_tag_maps_to_unknown(catalog) -> None:
    """catalog-v1 §4 表 (Leo 2026-11-26)：`private` 的 local-private 映射只限 `sensitivity:`
    标签；`privacy:private` 不在表里 -> unknown（fail closed，不离机）。"""
    assert_class(catalog, obj("public", ("privacy:private",)), "unknown")


# ---------------------------------------------------------------------------
# 契约未写清（不写断言，只记录）
# ---------------------------------------------------------------------------
# 1. `privacy:   `（冒号后只有空白）：先整体去首尾空白得到 `privacy:` -> empty -> public；
#    若先切分再看 class 则是 whitespace-only -> unknown。两种读法都说得通，未断言。
# 2. 裸标签 `local-private` / `private`：旧表 "private sensitivity tag" 一句已并入 N45 段，
#    新段只认 `privacy:<class>` / `sensitivity:<class>`，字面看裸标签不参与；但未明确排除，未断言。
# 3. （已由 Leo 2026-11-26 定稿并写成断言：sensitivity:private -> local-private，
#    privacy:private -> unknown，见上面两条用例。）
# 4. local-private 与 unknown 之间谁更严未写（见 test_local_private_and_unknown_tags_both_stay_on_host）。
# 5. 字段 public + 标签 shared 的结果是 public 还是 shared：同级，未写取哪个。
# 6. 前缀与冒号之间有空白（`privacy :local-private`）、全角冒号、非 str 的 tag 元素：未写。
# 7. 旧路径（recall.policy / projection）是否也按 N45 改：admit-everywhere §2 差分是否要记为
#    "已记录的差异"，裁定单标〔未核实〕，本文件只测 catalog-v1 的 admit。
