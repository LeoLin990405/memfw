"""070-K1: a ``sensitivity`` *field* in memory frontmatter is classified on the FTS read path.

Item: 070-K1.  Bug report (planner): on the FTS read path a memory whose
frontmatter has ``sensitivity: public`` is classified ``unknown``, so
``privacy: public`` + ``sensitivity: public`` is refused under clearance
``{public, shared}``.  The bug report is only the trigger; the oracle is the
contract.

Contract (inbox version is authoritative): ``<inbox>/contracts/catalog-v1.md``

* §4 table: absent, empty, ``none``, ``null``, ``public`` -> ``public``;
  ``fleet``, ``shared`` -> ``shared``; ``local-private`` -> ``local-private``;
  ``private`` -> ``local-private`` *only in a ``sensitivity:`` tag*; anything
  else, including a whitespace-only value -> ``unknown``.  So a sensitivity
  FIELD value ``private`` is ``unknown``.
* §4 "Fields and tags" (070-N45): the privacy field, the sensitivity field and
  every ``privacy:``/``sensitivity:`` tag take part; the strictest class wins.
* §4 "Tag class matching": fields keep legacy normalisation (surrounding
  whitespace trimmed, case-insensitive), so ``" public "`` and ``"PUBLIC"`` are
  ``public``; a whitespace-only field value is ``unknown``.
* §4: ``public`` and ``shared`` have equal strictness, but both on one record
  give ``shared``, so a ``{public}``-only clearance does not receive it;
  ``unknown`` always fails closed when privacy is checked; legacy clearance
  ``none`` expands to ``{public, shared}``.
* §6.1/§6.2: compat/strict are ``recall.policy.evaluate`` (the FTS read path).

Expected value for every case: the set of classes from privacy field,
sensitivity field and sensitivity tag; any ``local-private``/``unknown`` ->
refused under both clearances; else ``shared`` if any part is shared, else
``public``; admitted iff that class is in the clearance.

How it is observed (public surfaces only):

* Layer A (end to end, the read path the bug is about): a synthetic vault
  under ``tmp_path`` (``memfw init`` + ``memfw add`` for one template memory,
  then hand-written ``memories/<id>.md`` copies of that template with the
  privacy / sensitivity / tags lines changed), ``memfw index rebuild``, then
  the ``memfw-mcp`` stdio server (``memfw.mcp.server.main``), tool
  ``memory_search`` ``mode=fts``, with ``MEMFW_MCP_CLEARANCE`` set to
  ``public`` or ``public,shared``.  ``memfw index search`` has no clearance
  option (``--help``), so it cannot observe K1; the MCP FTS search is the FTS
  read path that takes a clearance.  Each memory has a unique body token and
  is queried on its own.  Observation precondition (not a contract claim):
  with no clearance set every synthetic memory must be found, so a refusal
  under a clearance is a privacy refusal and not a search miss.
* Layer B (public API): ``memfw.recall.builtin.VaultIdResolver`` (named in the
  ``MemoryMeta`` docstring as the resolver that fills it from the vault) reads
  the same files, and ``memfw.recall.policy.evaluate`` judges them with
  ``FilterPolicy(privacy_clearance={"none"}, check_privacy=True)`` -- the
  contract's legacy clearance ``none`` = ``{public, shared}``.  Only
  ``verdict.reason is None`` is asserted; no internal field is inspected.

Independence: written by the acceptance-test side from the contract only.  No
implementation source under ``src/`` or ``packages/*/src`` and no developer
branch/report was read; only ``--help`` output and
``inspect.signature``/``__doc__``/``dir()`` of public names.  All data is
synthetic under ``tmp_path``; child processes get HOME/XDG inside
``tmp_path`` and no proxy variables.  Product imports happen inside
fixtures/tests, so a missing feature fails instead of erroring at collection.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_CLI = "import sys; from memfw.cli import app; sys.exit(app())"
_MCP = "import sys; from memfw.mcp.server import main; sys.exit(main())"

ABSENT = object()

# clearance name -> (MEMFW_MCP_CLEARANCE value, classes it grants)
CLEARANCES = {
    "pub": ("public", {"public"}),
    "pubshared": ("public,shared", {"public", "shared"}),
}

_FIELD_CLASS = {
    # contract §4 table + field normalisation (trim, case-insensitive)
    "public": "public",
    "none": "public",
    "null": "public",
    "shared": "shared",
    "fleet": "shared",
    "local-private": "local-private",
}


def sensitivity_field_is_empty(raw: Any) -> bool:
    """catalog-v1 §4 "Empty sensitivity field" (Leo 2026-11-26, accept070r2 §10.3-1):
    empty string, whitespace only, YAML null, or the string ``none``/``null``
    (case-insensitive, trimmed) is treated as if the field were absent."""
    return raw is None or (isinstance(raw, str) and raw.strip().lower() in {"", "none", "null"})


def field_class(raw: str) -> str:
    """§4 for a privacy/sensitivity FIELD: trimmed, case-insensitive; ``private`` -> unknown."""
    if raw == "":
        raise AssertionError("empty field values are deliberately not tested (see ambiguity note)")
    if raw.strip() == "":
        return "unknown"
    return _FIELD_CLASS.get(raw.strip().lower(), "unknown")


def tag_class(tag: str) -> str:
    """§4 for a ``sensitivity:<class>`` tag: literal class, ``private`` -> local-private."""
    prefix, _, cls = tag.strip().partition(":")
    assert prefix.lower() == "sensitivity"
    if cls == "private":
        return "local-private"
    return {"public": "public", "none": "public", "null": "public", "shared": "shared",
            "fleet": "shared", "local-private": "local-private"}.get(cls, "unknown")


def resulting_class(privacy: str, sensitivity: Any, tag: str | None) -> str:
    classes = {field_class(privacy)}
    if sensitivity is not ABSENT and not sensitivity_field_is_empty(sensitivity):
        classes.add(field_class(sensitivity))
    if tag is not None:
        classes.add(tag_class(tag))
    if classes & {"local-private", "unknown"}:
        return "on-host"  # never admitted under {public} or {public, shared}
    return "shared" if "shared" in classes else "public"


# ---------------------------------------------------------------------------
# case matrix
# ---------------------------------------------------------------------------

SENS_VALUES: list[tuple[str, Any]] = [
    ("absent", ABSENT),
    ("public", "public"),
    ("shared", "shared"),
    ("private", "private"),
    ("local-private", "local-private"),
    ("mystery", "mystery"),
    ("pad-public", " public "),
    ("upper-PUBLIC", "PUBLIC"),
    ("title-Shared", "Shared"),
    ("ws-only", "   "),
    # catalog-v1 §4 "Empty sensitivity field" (2026-11-26): all of these behave as absent
    ("empty", ""),
    ("yaml-null", None),
    ("tab-only", "\t"),
    ("str-none", "none"),
    ("pad-NULL", " NULL "),
]
TAGS: list[tuple[str, str | None]] = [
    ("notag", None),
    ("tag-spublic", "sensitivity:public"),
    ("tag-sshared", "sensitivity:shared"),
]

CASES: list[tuple[str, str, Any, str | None]] = []  # (case id, privacy, sensitivity, tag)
for _sid, _sv in SENS_VALUES:
    for _tid, _tv in TAGS:
        CASES.append((f"p-public_s-{_sid}_{_tid}", "public", _sv, _tv))
for _sid, _sv in [s for s in SENS_VALUES if s[0] in
                  {"absent", "public", "shared", "pad-public", "upper-PUBLIC", "mystery", "private"}]:
    CASES.append((f"p-shared_s-{_sid}_notag", "shared", _sv, None))
CASES += [
    ("p-public_s-fleet_notag", "public", "fleet", None),
    # privacy-field-only controls (validate the observation method)
    ("ctl_p-local-private", "local-private", ABSENT, None),
    ("ctl_p-mystery", "mystery", ABSENT, None),
    ("ctl_p-fleet", "fleet", ABSENT, None),
]
CASE_INDEX = {cid: i for i, (cid, *_rest) in enumerate(CASES)}
assert len(CASE_INDEX) == len(CASES)


def mem_id(cid: str) -> str:
    return f"k1m{CASE_INDEX[cid]:03d}"


def token(cid: str) -> str:
    # fixed width, distinct letters around the number: no token is a substring of another
    return f"qzk{CASE_INDEX[cid]:03d}vw"


# ---------------------------------------------------------------------------
# process helpers
# ---------------------------------------------------------------------------


def child_env(base: Path, clearance: str | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    home = base / "home"
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
    )
    for key in [k for k in env if k.startswith("MEMFW_")]:
        env.pop(key)
    if clearance is not None:
        env["MEMFW_MCP_CLEARANCE"] = clearance
    return env


def run_cli(base: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-W", "ignore", "-c", _CLI, *args], capture_output=True,
                          text=True, env=child_env(base), cwd=str(base), timeout=300)


def tail(proc: subprocess.CompletedProcess, n: int = 800) -> str:
    return f"exit={proc.returncode}\n" + (proc.stdout + "\n" + proc.stderr)[-n:]


def mcp_search_all(base: Path, root: Path, clearance: str | None) -> dict[str, list[str]]:
    """One ``memfw-mcp`` stdio session; one ``memory_search mode=fts`` per case token."""
    msgs: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "acceptance-k1", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    for cid, *_rest in CASES:
        msgs.append({"jsonrpc": "2.0", "id": 100 + CASE_INDEX[cid], "method": "tools/call",
                     "params": {"name": "memory_search",
                                "arguments": {"query": token(cid), "mode": "fts", "limit": 10}}})
    proc = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", _MCP, "--root", str(root), "--app", "acceptance"],
        input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True,
        env=child_env(base, clearance), cwd=str(base), timeout=600,
    )
    by_id: dict[int, Any] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and isinstance(msg.get("id"), int):
            by_id[msg["id"]] = msg
    out: dict[str, list[str]] = {}
    for cid, *_rest in CASES:
        msg = by_id.get(100 + CASE_INDEX[cid])
        if msg is None or "result" not in msg:
            pytest.fail(f"MCP 会话（clearance={clearance!r}）没有返回 {cid} 的结果：{msg}\n{tail(proc)}")
        res = msg["result"]
        if res.get("isError"):
            pytest.fail(f"memory_search 报错（clearance={clearance!r}, {cid}）：{res}")
        payload = json.loads(res["content"][0]["text"])
        out[cid] = [h.get("id") or h.get("memory_id") for h in payload.get("results", [])]
    return out


# ---------------------------------------------------------------------------
# the synthetic vault
# ---------------------------------------------------------------------------


def write_memory(template: str, path: Path, cid: str, privacy: str, sensitivity: Any, tag: str | None) -> None:
    out: list[str] = []
    for line in template.splitlines():
        if line.startswith("id: "):
            out.append(f"id: {mem_id(cid)}")
        elif line.startswith("privacy: "):
            out.append(f"privacy: {json.dumps(privacy)}")
            if sensitivity is not ABSENT:
                out.append(f"sensitivity: {json.dumps(sensitivity)}")
        elif line.startswith("tags: "):
            out.append(f"tags: {json.dumps([tag] if tag is not None else [])}")
        elif line.strip() == "TEMPLATEBODY":
            out.append(f"{token(cid)} synthetic body")
        else:
            out.append(line)
    text = "\n".join(out) + "\n"
    for needed in (f"id: {mem_id(cid)}", "privacy: ", "tags: ", token(cid)):
        assert needed in text, f"模板改写失败（缺 {needed!r}）：模板为\n{template}"
    path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("k1")
    root = base / "v"
    proc = run_cli(base, "init", str(root))
    assert proc.returncode == 0, f"memfw init 失败\n{tail(proc)}"
    proc = run_cli(base, "add", "-r", str(root), "--id", "k1tpl", "--title", "Synthetic",
                   "--body", "TEMPLATEBODY", "--privacy", "public")
    assert proc.returncode == 0, f"memfw add（模板）失败\n{tail(proc)}"
    tpl_path = root / "memories" / "k1tpl.md"
    assert tpl_path.is_file(), f"模板记忆不在 memories/k1tpl.md：{list((root / 'memories').iterdir())}"
    template = tpl_path.read_text(encoding="utf-8")
    for cid, privacy, sensitivity, tag in CASES:
        write_memory(template, root / "memories" / f"{mem_id(cid)}.md", cid, privacy, sensitivity, tag)
    tpl_path.unlink()
    proc = run_cli(base, "index", "rebuild", "-r", str(root))
    assert proc.returncode == 0, f"memfw index rebuild 失败\n{tail(proc)}"
    return root


@pytest.fixture(scope="module")
def observed(vault: Path) -> dict[str | None, dict[str, list[str]]]:
    base = vault.parent
    results: dict[str | None, dict[str, list[str]]] = {None: mcp_search_all(base, vault, None)}
    for value, _granted in CLEARANCES.values():
        results[value] = mcp_search_all(base, vault, value)
    return results


def describe(privacy: str, sensitivity: Any, tag: str | None) -> str:
    sens = "<无>" if sensitivity is ABSENT else repr(sensitivity)
    return f"privacy={privacy!r} sensitivity={sens} tag={tag!r}"


# ---------------------------------------------------------------------------
# expected-failure bookkeeping (filled after the first runs; reasons say contract vs measured)
# ---------------------------------------------------------------------------

#: Measured at code 5ba8117a (both Pythons): every one of these is "contract says
#: admitted, implementation refuses" -- never the other direction.
XFAIL_CLI_IDS = frozenset({
    # sensitivity FIELD with a public/shared-mapped value is refused (the K1 bug proper)
    "p-public_s-public_notag-pub",
    "p-public_s-public_notag-pubshared",
    "p-public_s-public_tag-spublic-pub",
    "p-public_s-public_tag-spublic-pubshared",
    "p-public_s-public_tag-sshared-pubshared",
    "p-public_s-shared_notag-pubshared",
    "p-public_s-shared_tag-spublic-pubshared",
    "p-public_s-shared_tag-sshared-pubshared",
    "p-public_s-pad-public_notag-pub",
    "p-public_s-pad-public_notag-pubshared",
    "p-public_s-pad-public_tag-spublic-pub",
    "p-public_s-pad-public_tag-spublic-pubshared",
    "p-public_s-pad-public_tag-sshared-pubshared",
    "p-public_s-upper-PUBLIC_notag-pub",
    "p-public_s-upper-PUBLIC_notag-pubshared",
    "p-public_s-upper-PUBLIC_tag-spublic-pub",
    "p-public_s-upper-PUBLIC_tag-spublic-pubshared",
    "p-public_s-upper-PUBLIC_tag-sshared-pubshared",
    "p-public_s-title-Shared_notag-pubshared",
    "p-public_s-title-Shared_tag-spublic-pubshared",
    "p-public_s-title-Shared_tag-sshared-pubshared",
    "p-shared_s-public_notag-pubshared",
    "p-shared_s-shared_notag-pubshared",
    "p-shared_s-pad-public_notag-pubshared",
    "p-shared_s-upper-PUBLIC_notag-pubshared",
    "p-public_s-fleet_notag-pubshared",
    # sensitivity TAG alone (no field) with a public/shared class is refused
    "p-public_s-absent_tag-spublic-pub",
    "p-public_s-absent_tag-spublic-pubshared",
    "p-public_s-absent_tag-sshared-pubshared",
    # privacy FIELD `fleet` (-> shared) is refused under {public, shared}; Leo 2026-11-26: in K1 scope
    "ctl_p-fleet-pubshared",
})
XFAIL_API_IDS = frozenset({
    "p-public_s-public_notag",
    "p-public_s-shared_notag",
    "p-public_s-pad-public_notag",
    "p-public_s-upper-PUBLIC_notag",
    "p-public_s-title-Shared_notag",
    "p-shared_s-public_notag",
    "p-shared_s-shared_notag",
    "p-shared_s-pad-public_notag",
    "p-shared_s-upper-PUBLIC_notag",
    "p-public_s-fleet_notag",
})


def _reason(where: str, privacy: str, sensitivity: Any, tag: str | None, granted: set[str]) -> str:
    cls = resulting_class(privacy, sensitivity, tag)
    return (f"070-K1 {where}: catalog-v1 §4 says {describe(privacy, sensitivity, tag)} -> class {cls!r}, "
            f"admitted under clearance {sorted(granted)}; measured: refused")


#: 070-K1-emptysens: cases whose expectation comes from the "Empty sensitivity
#: field" paragraph and that the implementation under test does not meet yet.
#: Filled in from the run on the 0.7.0 merge tip (release/0.7.0-merge @ 13d9d659),
#: never by reading the code.  ``empty`` and ``yaml-null`` already pass there.
XFAIL_EMPTYSENS_CLI_IDS: frozenset[str] = frozenset({
    "p-public_s-pad-NULL_notag-pub",
    "p-public_s-pad-NULL_notag-pubshared",
    "p-public_s-pad-NULL_tag-spublic-pub",
    "p-public_s-pad-NULL_tag-spublic-pubshared",
    "p-public_s-pad-NULL_tag-sshared-pubshared",
    "p-public_s-str-none_notag-pub",
    "p-public_s-str-none_notag-pubshared",
    "p-public_s-str-none_tag-spublic-pub",
    "p-public_s-str-none_tag-spublic-pubshared",
    "p-public_s-str-none_tag-sshared-pubshared",
    "p-public_s-tab-only_notag-pub",
    "p-public_s-tab-only_notag-pubshared",
    "p-public_s-tab-only_tag-spublic-pub",
    "p-public_s-tab-only_tag-spublic-pubshared",
    "p-public_s-tab-only_tag-sshared-pubshared",
    "p-public_s-ws-only_notag-pub",
    "p-public_s-ws-only_notag-pubshared",
    "p-public_s-ws-only_tag-spublic-pub",
    "p-public_s-ws-only_tag-spublic-pubshared",
    "p-public_s-ws-only_tag-sshared-pubshared",
})
XFAIL_EMPTYSENS_API_IDS: frozenset[str] = frozenset({
    "p-public_s-pad-NULL_notag",
    "p-public_s-str-none_notag",
    "p-public_s-tab-only_notag",
    "p-public_s-ws-only_notag",
})


def _reason_emptysens(where: str, privacy: str, sensitivity: Any, tag: str | None, granted: set[str]) -> str:
    cls = resulting_class(privacy, sensitivity, tag)
    return (f"070-K1-emptysens {where}: catalog-v1 §4 'Empty sensitivity field' treats "
            f"sensitivity={sensitivity!r} as absent, so {describe(privacy, sensitivity, tag)} -> class {cls!r}, "
            f"admitted under clearance {sorted(granted)}; measured: refused")


XFAIL_CLI: dict[tuple[str, str], str] = {}
XFAIL_API: dict[str, str] = {}
for _cid, _p, _s, _t in CASES:
    for _cname, (_v, _g) in CLEARANCES.items():
        if f"{_cid}-{_cname}" in XFAIL_CLI_IDS:
            XFAIL_CLI[(_cid, _cname)] = _reason("MCP memory_search mode=fts", _p, _s, _t, _g)
        elif f"{_cid}-{_cname}" in XFAIL_EMPTYSENS_CLI_IDS:
            XFAIL_CLI[(_cid, _cname)] = _reason_emptysens("MCP memory_search mode=fts", _p, _s, _t, _g)
    if _cid in XFAIL_API_IDS:
        XFAIL_API[_cid] = _reason("VaultIdResolver+evaluate(clearance none)", _p, _s, _t, {"public", "shared"})
    elif _cid in XFAIL_EMPTYSENS_API_IDS:
        XFAIL_API[_cid] = _reason_emptysens("VaultIdResolver+evaluate(clearance none)", _p, _s, _t,
                                            {"public", "shared"})
assert len(XFAIL_CLI) == len(XFAIL_CLI_IDS) + len(XFAIL_EMPTYSENS_CLI_IDS)
assert len(XFAIL_API) == len(XFAIL_API_IDS) + len(XFAIL_EMPTYSENS_API_IDS)


def _cli_params() -> list[Any]:
    params = []
    for cid, privacy, sensitivity, tag in CASES:
        for cname in CLEARANCES:
            marks = []
            reason = XFAIL_CLI.get((cid, cname))
            if reason:
                marks.append(pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason))
            params.append(pytest.param(cid, privacy, sensitivity, tag, cname, id=f"{cid}-{cname}", marks=marks))
    return params


# ===========================================================================
# Layer A: end to end through the MCP FTS read path
# ===========================================================================


@pytest.mark.parametrize(("cid", "privacy", "sensitivity", "tag", "cname"), _cli_params())
def test_fts_read_path_admits_iff_strictest_class_is_cleared(
    observed: dict[str | None, dict[str, list[str]]], cid: str, privacy: str, sensitivity: Any,
    tag: str | None, cname: str,
) -> None:
    """catalog-v1 §4 + §6: admitted iff the strictest class of field/sensitivity/tag is in the clearance."""
    mid = mem_id(cid)
    what = describe(privacy, sensitivity, tag)
    # observation precondition: without a clearance the memory is findable at all
    assert mid in observed[None][cid], (
        f"观察前提失效：未设 clearance 时 {what} 的记忆 {mid} 搜不到（{observed[None][cid]}），"
        "无法区分隐私拒绝与检索未命中"
    )
    value, granted = CLEARANCES[cname]
    cls = resulting_class(privacy, sensitivity, tag)
    want = cls in granted
    got = mid in observed[value][cid]
    assert got == want, (
        f"{what}，clearance={sorted(granted)}：契约结果类 {cls!r} → 应{'放行' if want else '拒绝'}，"
        f"实际{'放行' if got else '拒绝'}（命中 {observed[value][cid]}）"
    )


# ===========================================================================
# Layer B: public API -- VaultIdResolver + recall.policy.evaluate, legacy clearance none
# ===========================================================================

API_CASES = [c for c in CASES if c[3] is None]


def _api_params() -> list[Any]:
    params = []
    for cid, privacy, sensitivity, tag in API_CASES:
        marks = []
        reason = XFAIL_API.get(cid)
        if reason:
            marks.append(pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason))
        params.append(pytest.param(cid, privacy, sensitivity, tag, id=f"{cid}-none", marks=marks))
    return params


@pytest.mark.parametrize(("cid", "privacy", "sensitivity", "tag"), _api_params())
def test_evaluate_with_legacy_clearance_none(vault: Path, cid: str, privacy: str, sensitivity: Any,
                                             tag: str | None) -> None:
    """§4 "legacy clearance none expands to {public, shared}" + §6: evaluate on the resolver's meta."""
    from memfw.recall.builtin import VaultIdResolver
    from memfw.recall.policy import FilterPolicy, evaluate

    mid = mem_id(cid)
    res = VaultIdResolver(vault).resolve([mid])
    assert mid in res and res[mid].meta is not None, f"VaultIdResolver 读不到 {mid}：{res}"
    policy = FilterPolicy(privacy_clearance=frozenset({"none"}), check_privacy=True)
    verdict = evaluate(res[mid].meta, policy, now=datetime.now(timezone.utc))
    cls = resulting_class(privacy, sensitivity, tag)
    want = cls in {"public", "shared"}
    got = verdict.reason is None
    assert got == want, (
        f"{describe(privacy, sensitivity, tag)}，clearance=none(={{public, shared}})：契约结果类 {cls!r} → "
        f"应{'放行' if want else '拒绝'}，实际 verdict={verdict}"
    )


# ---------------------------------------------------------------------------
# 契约未写清（不写断言，只记录）
# ---------------------------------------------------------------------------
# 1. 〔已裁定 2026-11-26，见 sensitivity_field_is_empty 与 SENS_VALUES 末 5 项；以下为原记录〕sensitivity 字段为空串 ``""``（或 YAML null）：§4 表 "absent, empty ... -> public"
#    是对字段而言，但 "Tag class matching" 段又说 "the empty-is-public row applies only to the
#    privacy field, never to a tag"——字面上 "only to the privacy field" 可能把 sensitivity
#    字段也排除在外（则为 unknown），也可能只是在区分字段与标签。两种读法都说得通，本文件不测。
#    同一行的旧写法 ``none`` / ``null``（字符串）作为 sensitivity 字段值有同样的歧义，也不测
#    （主会话核对后删去，2026-11-26）。
# 2. ``memfw index search`` 没有 clearance 选项（--help），它不做隐私过滤，无法观察 K1；
#    端到端层改用 ``memfw-mcp`` 的 ``memory_search mode=fts`` + ``MEMFW_MCP_CLEARANCE``。
# 3. 观察前提"未设 clearance 时全部可检索"是观察方法的假设，不是契约要求。
# 4. ``FilterPolicy`` 的 privacy_clearance 词表（``none`` / ``local-private``）与契约 §6 profile
#    的 ``clearance``（public/shared/...）不同；B 层只用契约明写的旧值 ``none``，不猜
#    ``{"public"}`` 在 FilterPolicy 里的含义。
