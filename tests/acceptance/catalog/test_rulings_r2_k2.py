"""070-K2: a ``sensitivity:public`` tag must classify the same at build and at resolve.

Bug report (planner): in the projection resolve stage (catalog-v1 §6.4) a
``sensitivity:public`` TAG is classified ``unknown``; the same record that the
build stage admits is refused (``filtered_privacy``) at the resolve stage.

Contract (the only oracle): ``<inbox>/contracts/catalog-v1.md``

* §4 "Privacy vocabulary": the table; "Fields and tags (070-N45)" -- the
  privacy field, the sensitivity field and every ``privacy:<class>`` /
  ``sensitivity:<class>`` tag take part, the strictest wins; a tag is
  recognised after trimming surrounding whitespace, the prefix compared
  case-insensitively, so ``sensitivity:public`` is ``public``; other prefixes
  such as ``x-sensitivity:`` do not qualify; "Tag class matching" -- the class
  is compared literally (``sensitivity:PUBLIC`` is ``unknown``), an empty class
  (``sensitivity:``) is ``unknown``; ``private`` in a ``sensitivity:`` tag is
  ``local-private``; public + shared on one record is ``shared``, so a caller
  whose clearance is only ``{public}`` does not receive it; legacy clearance
  ``none`` expands to ``{public, shared}``; unknown always fails closed.
* §6.3 build (``skipped privacy class``) and §6.4 resolve (``privacy ->
  filtered_privacy``); "In both build and resolve stages, off-host admission
  permits only public and shared ... regardless of skip_privacy or clearance.
  Callers cannot override this safeguard."
* CLI layer only: ``<inbox>/contracts/admit-everywhere-v1.md`` §1/§2/§5 name the
  switch ``MEMFW_CATALOG_ADMIT_QMD=1`` (QMD export = projection build, resolved
  hits = projection resolve) and say the switch-off path stays legacy, which is
  why the CLI tests turn the switch on.

Differential method: for every record and every clearance ``C`` the build
stage is run with ``skip_privacy`` = the complement of ``C`` and the resolve
stage with ``clearance=C``.  Both must admit exactly when the contract class is
in ``C``, hence both must agree; a resolve refusal must be ``filtered_privacy``.

Layers:

(a) public API: ``memfw_catalog_contract.admit`` with
    ``{"name": "projection", "stage": "build"|"resolve", ...}`` and the
    ``off_host=True`` variants.
(b) CLI end to end: a synthetic vault (``memories/*.md`` with frontmatter tags,
    plus a synthetic ``status/memory-meta-index.json`` so the join is ``ok``);
    build = ``memfw projection export --skip-privacy ...`` (the exported ids of
    the manifest); resolve = ``memfw resolve -r <vault> --ids-stdin`` and the
    public ``memfw.projection.filter_decision`` / ``filter_resolved`` with
    ``FilterSettings(clearance=...)`` on the documents that command printed.

Independence: written by the acceptance author from the contract text only.
No file under ``src/`` or ``packages/*/src`` was read, nor any developer
branch or report.  Only ``--help`` output, ``inspect.signature``, ``__doc__``
and ``dir()`` of public names were looked at (``memfw projection export
--help``, ``memfw resolve --help``, ``memfw.projection.FilterSettings`` /
``filter_decision`` / ``filter_resolved`` / ``resolve`` docstrings,
``memfw_catalog_contract.ObjectRecord`` signature), plus the existing test
helper ``tests/projection_fixtures.py`` for the shape of a synthetic vault.

Scope notes (dropped as not decidable from the contract, see the report):

* the CLI ``--skip-privacy`` accepts no ``shared``, so the clearance ``{public}``
  is checked at the API layer only;
* a record carrying both a ``local-private`` and an ``unknown`` source: the
  contract does not order the two, so the clearance that names
  ``local-private`` is not asserted for it (both stay refused otherwise).

Slice A (``fix-privacy-fail-closed-and-lineage``, 2026-12-07 rewrite by the
independent acceptance author, planner ruling I1):

* the CLI layer (b) runs on two vaults.  ``cli_world`` sets the slice A
  rollback switch ``privacy: {missing_default_unified: false}``; there the
  original §4 oracle (``expected_classes``) is kept unchanged.
  ``cli_world_switch_on`` leaves vault.yaml as ``memfw init``/``Repository.init``
  wrote it (switch on by default, no ``legacy_privacy_default``); there a
  missing privacy *field* reads ``local-private`` (slice A spec
  specs/privacy/spec.md: key absent -> ``legacy_privacy_default``, unset ->
  ``local-private``), and tags still only tighten
  (``switch_on_classes``).  Nodes whose decided verdict differs from the
  baseline oracle were ``strict xfail`` (``raises=AssertionError``, reason
  prefix ``privacy-lineage:``) until delivery; the others are guards.
  r6 T6 (2026-12-07): all 24 such nodes XPASS(strict) on the development tip
  cd1839e2, so slice A is delivered here (已交付，去标): ``SLICE_A_DELIVERED =
  True`` drops the marks, ``switch_on_changes`` still names the cells, and the
  assertions are unchanged.
* the API layer (a) is the catalog contract ``admit()`` with no vault: slice A
  keeps the catalog vocabulary ("catalog 存的标签不改，由各出口重判"), so (a) is
  unchanged.

Synthetic data only; HOME/XDG_* of the child processes live under the test's
tmp dir; every ``*_proxy`` variable is removed.  Product imports happen inside
fixtures/tests, so a missing feature FAILS instead of erroring at collection.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from catalog_support import NOW, record

# ---------------------------------------------------------------------------
# the contract model (§4), written from the text only
# ---------------------------------------------------------------------------

PUBLIC, SHARED, LP, UNKNOWN = "public", "shared", "local-private", "unknown"
ALL_CLASSES = (PUBLIC, SHARED, LP, UNKNOWN)
HIGH = {LP, UNKNOWN}

#: The clearances checked at the API layer; ``unknown`` is never cleared (§4).
API_CLEARANCES: tuple[frozenset[str], ...] = (
    frozenset({PUBLIC}),
    frozenset({PUBLIC, SHARED}),
    frozenset({PUBLIC, SHARED, LP}),
)
#: The CLI ``--skip-privacy`` cannot name ``shared``; these two are expressible.
CLI_CLEARANCES: tuple[frozenset[str], ...] = (
    frozenset({PUBLIC, SHARED}),
    frozenset({PUBLIC, SHARED, LP}),
)


def field_class(raw: str | None) -> str:
    """§4 table for the privacy *field* (trimmed, case-insensitive)."""
    if raw is None or raw == "":
        return PUBLIC
    if raw.strip() == "":
        return UNKNOWN
    value = raw.strip().lower()
    if value in ("none", "null", "public"):
        return PUBLIC
    if value in ("fleet", "shared"):
        return SHARED
    if value == "local-private":
        return LP
    return UNKNOWN


def tag_class(tag: str) -> str | None:
    """§4 for one tag; ``None`` = the tag does not qualify."""
    text = tag.strip()
    prefix, sep, cls = text.partition(":")
    if not sep or prefix.lower() not in ("privacy", "sensitivity"):
        return None
    if cls == "":
        return UNKNOWN
    if cls == "public":
        return PUBLIC
    if cls in ("fleet", "shared"):
        return SHARED
    if cls == "local-private":
        return LP
    if cls == "private" and prefix.lower() == "sensitivity":
        return LP
    return UNKNOWN


def expected_classes(privacy: str | None, tags: tuple[str, ...]) -> frozenset[str]:
    """The set of classes the contract allows (one element unless LP vs unknown tie)."""
    found = {field_class(privacy)}
    found |= {c for c in (tag_class(t) for t in tags) if c is not None}
    high = found & HIGH
    if high:
        return frozenset(high)
    return frozenset({SHARED}) if SHARED in found else frozenset({PUBLIC})


def expected_admit(classes: frozenset[str], clearance: frozenset[str]) -> bool | None:
    """True/False, or ``None`` when the contract does not decide (LP/unknown tie)."""
    verdicts = {c in clearance and c != UNKNOWN for c in classes}
    return verdicts.pop() if len(verdicts) == 1 else None


def switch_on_classes(privacy: str | None, tags: tuple[str, ...]) -> frozenset[str]:
    """Slice A, switch on, vault without ``legacy_privacy_default``.

    A missing privacy field reads ``local-private``; an explicit field keeps
    the §4 class; tags join with the same strictest-wins rule (they only
    tighten).  Planner ruling 2026-12-07 (rulings sliceA audit #1, addendum
    "依据 Claude 验收改写 r2" item 2): a missing field next to an ``unknown``
    tag fails closed -- the record is ``unknown`` and no clearance admits it.
    For an explicit field, ``local-private`` vs ``unknown`` stays undecided,
    exactly as in ``expected_classes``.
    """
    found = {LP if privacy is None else field_class(privacy)}
    found |= {c for c in (tag_class(t) for t in tags) if c is not None}
    if privacy is None and UNKNOWN in found:
        return frozenset({UNKNOWN})
    high = found & HIGH
    if high:
        return frozenset(high)
    return frozenset({SHARED}) if SHARED in found else frozenset({PUBLIC})


def skip_for(clearance: frozenset[str]) -> tuple[str, ...]:
    return tuple(c for c in ALL_CLASSES if c not in clearance)


# ---------------------------------------------------------------------------
# the matrix
# ---------------------------------------------------------------------------

#: id -> sensitivity tag (``None`` = no such tag, the control row).
SENS_TAGS: dict[str, str | None] = {
    "no-sens": None,
    "s-public": "sensitivity:public",
    "s-shared": "sensitivity:shared",
    "s-private": "sensitivity:private",
    "s-empty": "sensitivity:",
    "x-private": "x-sensitivity:private",
    "x-public": "x-sensitivity:public",
    "ws-Case-public": " Sensitivity:public ",
    "tab-public": "\tsensitivity:public",
    "UPPER-shared": "SENSITIVITY:shared",
    "s-PUBLIC-literal": "sensitivity:PUBLIC",
}
PRIV_TAGS: dict[str, str | None] = {
    "no-ptag": None,
    "p-public": "privacy:public",
    "p-shared": "privacy:shared",
    "p-lp": "privacy:local-private",
}
FIELDS: dict[str, str | None] = {"f-public": "public", "f-shared": "shared", "f-absent": None}


def tags_of(sens: str | None, ptag: str | None) -> tuple[str, ...]:
    return tuple(t for t in (sens, ptag) if t is not None)


#: Strict xfails: (layer, sens id, ptag id) -> reason.  Filled from measurement.
#: History (2026-11-27): the 12 CLI strict xfails of 070-K2 (s-public, s-shared,
#: UPPER-shared x no-ptag/p-public/p-shared/p-lp; measured at 5ba8117a as export
#: admits / resolve filtered_privacy) XPASSed(strict) on grok/resolve-sensitivity
#: @ e0459d23 (3.14 and 3.11); the markers were removed with the assertions
#: unchanged.  The dict stays (empty) so a future deviation can be recorded.
XFAIL: dict[tuple[str, str, str], str] = {}


def matrix(layer: str) -> list[Any]:
    out = []
    for sid in SENS_TAGS:
        for pid in PRIV_TAGS:
            marks = []
            reason = XFAIL.get((layer, sid, pid))
            if reason:
                marks.append(pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason))
            out.append(pytest.param(sid, pid, id=f"{sid}-{pid}", marks=marks))
    return out


def switch_on_changes(sid: str, pid: str) -> bool:
    """True when slice A (switch on) flips a verdict the baseline oracle decides.

    A cell the baseline oracle leaves undecided (``local-private`` next to
    ``unknown``) and the switch-on oracle now decides is a guard, not an
    xfail: measured 2026-12-07, the baseline 4e01876e already refuses the two
    such cells (``s-empty-p-lp`` and ``s-PUBLIC-literal-p-lp`` with a missing
    field, clearance ``{public, shared, local-private}``), so a strict xfail
    there would XPASS on the baseline.
    """
    tags = tags_of(SENS_TAGS[sid], PRIV_TAGS[pid])
    for privacy in FIELDS.values():
        for clearance in CLI_CLEARANCES:
            old = expected_admit(expected_classes(privacy, tags), clearance)
            new = expected_admit(switch_on_classes(privacy, tags), clearance)
            if old is not None and new is not None and new != old:
                return True
    return False


SWITCH_ON_REASON = (
    "privacy-lineage: with the default switch on and no legacy_privacy_default, "
    "a memory without a privacy field must read local-private at projection "
    "export and resolve; the baseline reads it as public"
)


#: Slice A delivery switch for the acceptance suite (not a product switch).
#: ``True`` since the r6 T6 acceptance of ``fix-privacy-fail-closed-and-lineage``
#: (development tip cd1839e2): every cell ``switch_on_changes`` flags XPASSed
#: (strict) there, so the strict xfail is dropped (已交付，去标) and the cells are
#: hard assertions.  The criterion ``switch_on_changes`` is kept; ``False``
#: restores the pre-delivery strict xfail (e.g. against the baseline d38d2951).
SLICE_A_DELIVERED = True


def matrix_switch_on() -> list[Any]:
    out = []
    for sid in SENS_TAGS:
        for pid in PRIV_TAGS:
            marks = []
            if not SLICE_A_DELIVERED and switch_on_changes(sid, pid):
                marks.append(
                    pytest.mark.xfail(strict=True, raises=AssertionError, reason=SWITCH_ON_REASON)
                )
            out.append(pytest.param(sid, pid, id=f"{sid}-{pid}", marks=marks))
    return out


def describe(privacy: str | None, tags: tuple[str, ...]) -> str:
    return f"privacy字段={privacy!r} tags={list(tags)!r}"


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# (a) public API layer: admit(), build vs resolve
# ---------------------------------------------------------------------------


def api_record(privacy: str | None, tags: tuple[str, ...]) -> dict[str, Any]:
    obj = record(tags=tags)
    if privacy is None:
        obj.pop("privacy")
    else:
        obj["privacy"] = privacy
    return obj


@pytest.mark.parametrize("sid,pid", matrix("api"))
def test_api_build_and_resolve_agree_with_the_contract(catalog, sid: str, pid: str) -> None:
    """§4 + §6.3/§6.4: same record, same clearance -> same verdict in both stages."""
    problems: list[str] = []
    for fid, privacy in FIELDS.items():
        tags = tags_of(SENS_TAGS[sid], PRIV_TAGS[pid])
        obj = api_record(privacy, tags)
        classes = expected_classes(privacy, tags)
        what = f"{fid}: {describe(privacy, tags)}，契约类={sorted(classes)}"
        for clearance in API_CLEARANCES:
            want = expected_admit(classes, clearance)
            build = catalog.admit(
                obj, {"name": "projection", "stage": "build", "skip_privacy": skip_for(clearance)}
            ).reason
            resolve = catalog.admit(
                obj,
                {
                    "name": "projection",
                    "stage": "resolve",
                    "now": NOW,
                    "clearance": tuple(sorted(clearance)),
                },
            ).reason
            tag = f"{what} clearance={sorted(clearance)} build={build!r} resolve={resolve!r}"
            if want is None:  # contract does not order LP vs unknown
                continue
            if (build is None) != (resolve is None):
                problems.append(f"build 与 resolve 判定不一致：{tag}")
            if (build is None) != want:
                problems.append(f"build 应{'放行' if want else '拒绝'}：{tag}")
            if (resolve is None) != want:
                problems.append(f"resolve 应{'放行' if want else '拒绝'}：{tag}")
            if not want and resolve is not None and resolve != "filtered_privacy":
                problems.append(f"resolve 拒绝理由应为 filtered_privacy：{tag}")
        # legacy default resolve clearance ``none`` == {public, shared}
        want = expected_admit(classes, frozenset({PUBLIC, SHARED}))
        resolve = catalog.admit(obj, {"name": "projection", "stage": "resolve", "now": NOW}).reason
        if want is not None and (resolve is None) != want:
            problems.append(
                f"resolve 默认 clearance(none={{public,shared}}) 应"
                f"{'放行' if want else 'filtered_privacy'}：{what} resolve={resolve!r}"
            )
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("sid,pid", matrix("offhost"))
def test_api_off_host_admits_only_public_and_shared_in_both_stages(
    catalog, sid: str, pid: str
) -> None:
    """§6.3: off-host permits only public/shared; skip_privacy/clearance cannot widen it."""
    widen = (
        {},
        {"skip_privacy": ()},
        {"clearance": ALL_CLASSES},
        {"clearance": ALL_CLASSES, "skip_privacy": ()},
    )
    problems: list[str] = []
    for fid, privacy in FIELDS.items():
        tags = tags_of(SENS_TAGS[sid], PRIV_TAGS[pid])
        obj = api_record(privacy, tags)
        classes = expected_classes(privacy, tags)
        want = classes <= {PUBLIC, SHARED}
        for stage in ("build", "resolve"):
            for extra in widen:
                prof: dict[str, Any] = {
                    "name": "projection",
                    "stage": stage,
                    "off_host": True,
                    **extra,
                }
                if stage == "resolve":
                    prof["now"] = NOW
                got = catalog.admit(obj, prof).reason
                if (got is None) != want:
                    problems.append(
                        f"off-host {stage} {extra} 应{'放行' if want else '拒绝（不得离机）'}："
                        f"{fid}: {describe(privacy, tags)}，"
                        f"契约类={sorted(classes)}，实际 reason={got!r}"
                    )
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# (b) CLI end to end: memfw projection export (build) vs memfw resolve (resolve)
# ---------------------------------------------------------------------------

_CLI = "import sys; from memfw.cli import app; sys.exit(app())"
SWITCH = "MEMFW_CATALOG_ADMIT_QMD"


def stable_id(rel: str) -> str:
    return "f" + hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]


def child_env(base: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    for key in [k for k in env if k.startswith("MEMFW_CATALOG_")]:
        env.pop(key)
    home = base / "home"
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
    )
    env[SWITCH] = "1"
    return env


def run_cli(base: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _CLI, *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=child_env(base),
        cwd=str(base),
    )


def tail(proc: subprocess.CompletedProcess, n: int = 800) -> str:
    return f"exit={proc.returncode}\n" + (proc.stdout + "\n" + proc.stderr)[-n:]


def last_json(text: str) -> dict[str, Any]:
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"没有 JSON 输出：{text[-400:]}")


def cli_cases() -> Iterator[tuple[str, str, str, str | None, tuple[str, ...]]]:
    for sid, sens in SENS_TAGS.items():
        for pid, ptag in PRIV_TAGS.items():
            for fid, privacy in FIELDS.items():
                yield sid, pid, fid, privacy, tags_of(sens, ptag)


def set_unified_switch_off(root: Path) -> None:
    """Write ``privacy: {missing_default_unified: false}`` (a real boolean) to vault.yaml."""
    import yaml

    path = root / "vault.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert isinstance(data, dict), f"vault.yaml 不是映射：{data!r}"
    assert "privacy" not in data, f"init 已写 privacy 键，测试前提不成立：{data['privacy']!r}"
    data["privacy"] = {"missing_default_unified": False}
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["privacy"] == {
        "missing_default_unified": False
    }


def _module_env_patch(request: pytest.FixtureRequest) -> pytest.MonkeyPatch:
    # Function-scoped autouse `_no_proxy` cannot undo a module fixture. Restore
    # when the module fixture ends so later modules still see the process
    # environment (v0.8.1 e15b3bb: NO_PROXY used to leak out as removed).
    patch = pytest.MonkeyPatch()
    request.addfinalizer(patch.undo)
    return patch


@pytest.fixture(scope="module")
def cli_world(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[str, Any]:
    """The whole matrix in one vault with the slice A switch off (rollback contract)."""
    return build_cli_world(
        tmp_path_factory.mktemp("k2cli"), _module_env_patch(request), switch_off=True
    )


@pytest.fixture(scope="module")
def cli_world_switch_on(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> dict[str, Any]:
    """The same matrix in a vault left as ``Repository.init`` wrote it (switch on)."""
    return build_cli_world(
        tmp_path_factory.mktemp("k2cli-on"), _module_env_patch(request), switch_off=False
    )


def build_cli_world(base: Path, patch: pytest.MonkeyPatch, *, switch_off: bool) -> dict[str, Any]:
    """One synthetic vault holding the whole matrix, exported and resolved once."""
    from datetime import datetime

    import yaml

    try:
        from memfw.core.repository import Repository
    except ModuleNotFoundError as exc:  # pragma: no cover
        pytest.fail(f"memfw 不可导入：{exc}")

    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            patch.delenv(name, raising=False)
    root = base / "vault"
    counter = iter(range(100_000))
    repo = Repository(
        root,
        clock=lambda: datetime(2026, 11, 10, tzinfo=UTC),
        id_factory=lambda: hashlib.sha256(f"k2:{next(counter)}".encode()).hexdigest()[:32],
    )
    repo.init()
    if switch_off:
        set_unified_switch_off(root)
    items: list[dict[str, Any]] = []
    ids: dict[tuple[str, str, str], dict[str, Any]] = {}
    for n, (sid, pid, fid, privacy, tags) in enumerate(cli_cases()):
        rel = f"k2-synthetic-{n:03d}.md"
        mid = stable_id(rel)
        repo.add(
            f"synthetic k2 {n}",
            "synthetic body",
            memory_id=mid,
            tags=[f"fleet_path:{rel}"],
            source="fleet-import",
            provenance="imported",
        )
        path = root / "memories" / f"{mid}.md"
        _, raw, body = path.read_text(encoding="utf-8").split("---\n", 2)
        meta = yaml.safe_load(raw)
        meta["tags"] = [f"fleet_path:{rel}", *tags]
        if privacy is None:
            meta.pop("privacy", None)
        else:
            meta["privacy"] = privacy
        path.write_text(
            "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body,
            encoding="utf-8",
        )
        stored = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n", 2)[1])
        assert list(stored["tags"][1:]) == list(tags), f"测试数据写入失败：{stored['tags']!r}"
        items.append({"path": rel, "lifecycle": "active", "privacy": privacy, "scope": "fleet"})
        ids[(sid, pid, fid)] = {"id": mid, "privacy": privacy, "tags": tags}
    meta_path = base / "status" / "memory-meta-index.json"
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-11-10T00:05:00Z",
                "root": "/synthetic",
                "stats": {"items": len(items)},
                "items": items,
            }
        ),
        encoding="utf-8",
    )

    exported: dict[frozenset[str], set[str]] = {}
    for i, clearance in enumerate(CLI_CLEARANCES):
        out = base / f"out{i}"
        proc = run_cli(
            base,
            "projection",
            "export",
            "-r",
            str(root),
            "--out",
            str(out),
            "--lifecycle-source",
            str(meta_path),
            "--skip-privacy",
            ",".join(skip_for(clearance)),
        )
        if proc.returncode != 0:
            pytest.fail(f"`memfw projection export` 失败：\n{tail(proc)}")
        summary = last_json(proc.stdout)
        manifest = json.loads(Path(summary["manifest_path"]).read_text(encoding="utf-8"))
        exported[clearance] = {d["id"] for d in manifest["documents"]}

    # `memfw resolve` takes at most 50 ids per call (its own error message), so batch.
    all_ids = [v["id"] for v in ids.values()]
    payload: dict[str, Any] | None = None
    for start in range(0, len(all_ids), 40):
        stdin = "\n".join(all_ids[start : start + 40]) + "\n"
        proc = run_cli(
            base,
            "resolve",
            "-r",
            str(root),
            "--ids-stdin",
            "--lifecycle-source",
            str(meta_path),
            "--max-lines",
            "0",
            stdin=stdin,
        )
        if proc.returncode != 0:
            pytest.fail(f"`memfw resolve` 失败：\n{tail(proc)}")
        part = last_json(proc.stdout)
        assert part.get("lifecycle_source_status") == "ok", (
            f"resolve 来源状态非 ok：{part.get('lifecycle_source_status')!r}"
        )
        if payload is None:
            payload = part
        else:
            payload["documents"] = [*payload["documents"], *part["documents"]]
    assert payload is not None
    docs = {d["id"]: d for d in payload["documents"]}
    assert set(docs) == {v["id"] for v in ids.values()}, (
        "resolve 未返回全部测试文档（测试数据问题）"
    )
    assert all(d["join_status"] == "ok" for d in docs.values()), "测试数据 join 不是 ok"
    return {"ids": ids, "exported": exported, "payload": payload, "docs": docs}


@pytest.fixture()
def resolve_filter(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``filter_decision``/``filter_resolved`` with the QMD switch on (in process)."""
    for key in [k for k in os.environ if k.startswith("MEMFW_CATALOG_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(SWITCH, "1")
    import memfw.projection as projection

    return projection


@pytest.mark.parametrize("sid,pid", matrix("cli"))
def test_cli_export_and_resolve_agree_with_the_contract(
    cli_world, resolve_filter, sid: str, pid: str
) -> None:
    """§4 + §6.3/§6.4 end to end: exported at build <=> kept at resolve, reason filtered_privacy.

    Vault with the slice A switch off: the original oracle, unchanged.
    """
    check_cli_world(cli_world, resolve_filter, sid, pid, expected_classes)


@pytest.mark.parametrize("sid,pid", matrix_switch_on())
def test_cli_switch_on_missing_privacy_field_reads_local_private(
    cli_world_switch_on, resolve_filter, sid: str, pid: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 导出入口对缺失与畸形值失败关闭

    Same matrix and same end-to-end checks as
    ``test_cli_export_and_resolve_agree_with_the_contract``, on a vault with
    the switch on (default) and no ``legacy_privacy_default``.  A record
    without a privacy field is ``local-private``: for the clearance
    ``{public, shared}`` (``--skip-privacy local-private,unknown``) the
    projection export must skip it and resolve must filter it with
    ``filtered_privacy``; the clearance ``{public, shared, local-private}``
    still admits it unless a tag tightens further.  Explicit ``public`` / ``shared`` fields are the
    controls and keep the §4 verdicts.
    """
    check_cli_world(cli_world_switch_on, resolve_filter, sid, pid, switch_on_classes)


def check_cli_world(
    world: dict[str, Any],
    proj: Any,
    sid: str,
    pid: str,
    classes_of: Any,
) -> None:
    cli_world = world
    problems: list[str] = []
    for clearance in CLI_CLEARANCES:
        settings = proj.FilterSettings(clearance=frozenset(clearance), now=NOW)
        kept_ids = {
            d["id"] for d in proj.filter_resolved(cli_world["payload"], settings)["documents"]
        }
        for fid in FIELDS:
            case = cli_world["ids"][(sid, pid, fid)]
            mid, privacy, tags = case["id"], case["privacy"], case["tags"]
            classes = classes_of(privacy, tags)
            want = expected_admit(classes, clearance)
            if want is None:
                continue
            doc = cli_world["docs"][mid]
            reason, _labels = proj.filter_decision(doc, settings)
            built = mid in cli_world["exported"][clearance]
            kept = mid in kept_ids
            tag = (
                f"{fid}: {describe(privacy, tags)}，契约类={sorted(classes)} "
                f"clearance={sorted(clearance)} "
                f"export导出={built} resolve保留={kept} filter_decision={reason!r} "
                f"(resolve privacy_class={doc.get('privacy_class')!r})"
            )
            if built != kept:
                problems.append(f"build 与 resolve 判定不一致：{tag}")
            if built != want:
                problems.append(f"export 应{'导出' if want else '跳过'}：{tag}")
            if kept != want:
                problems.append(f"resolve 应{'保留' if want else '过滤'}：{tag}")
            if (reason is None) != kept:
                problems.append(f"filter_decision 与 filter_resolved 不一致：{tag}")
            if not want and reason is not None and reason != "filtered_privacy":
                problems.append(f"resolve 拒绝理由应为 filtered_privacy：{tag}")
    assert not problems, "\n".join(problems)
