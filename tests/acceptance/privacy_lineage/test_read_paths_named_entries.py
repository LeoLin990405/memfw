"""Read-path privacy checks for entries whose privacy value is missing.

Requirement under test (spec delta `privacy`):

    缺失与畸形隐私值统一判定

Scenarios covered:

    缺字段条目不进远程视图
    异常隐私值同样处理
    本地全可见 clearance 下缺键条目照常返回
    未知字符串与大小写变体

Remote clearance is `public,shared`.  Every probe goes through a public
surface only: the `memfw` CLI, the native `memfw-mcp` stdio server and
the Fleet compatibility layer of the same server.  No implementation file is
read; the suite only observes what the public surfaces return.

Why the tag-only rows are expected to be hidden as well
--------------------------------------------------------
The requirement decides the level of a row whose privacy value cannot be
derived: a missing key (or YAML null) takes the *vault default*, a
malformed value is fixed to `local-private`, and an unknown level string
stays `unknown`.  A row that carries only a `privacy:*` /
`sensitivity:*` tag has no `privacy` field, so the vault default applies;
the documented "strictest wins" rule
(docs/attachments.md, docs/ontology.md) means such a tag can only make a
record stricter, never more public.  The spec's GIVEN sentence names only
the row *without* any tag, so the tag rows are a documented gap -- see the
handover report.

How the YAML-null rows are judged
----------------------------------
The spec splits the shapes whose privacy value cannot be derived: a missing
key *or* a YAML null takes the vault's `legacy_privacy_default`
(`local-private` when it is not configured), while the malformed shapes
(空串 / 纯空白 / 数字 / 列表 / 布尔 / 映射) are fixed to `local-private` while
the unified switch `privacy.missing_default_unified` is on (ruling Q1,
2026-12-06; with the switch off the rollback golden governs).  This vault does
not configure `legacy_privacy_default`,
so a null row is `local-private` here and stays withheld -- measured on the
baseline, none of the seven entry points returns the null rows.  The
discriminating row (null under a *public* vault default) is measured in
`test_read_paths_legacy_default_public.py`.

What "not returned" means
-------------------------
The spec's 「出现」 definition covers *every* field of a payload (snippet,
labels and error messages included), so the negative assertions do not only
compare ids: they also scan the whole payload -- minus the echoed request
query -- for the marker string of every forbidden row.  The fixture embeds
the marker in the row's body; its ids and titles carry no marker string.

The suite is self-contained: it imports only `pl_support`, pytest and the
standard library, because `tests/acceptance/run_at_ref.sh` copies only the
`*.py` files of this directory.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pl_support as pl
import pytest

#: Marker string every synthetic memory carries, so one query per entry point
#: sees the whole fixture and a single query can carry both the negative and
#: the positive assertions.
MARKER = "plmarkertoken"

#: Token only the two positive-control rows carry.  It gives the control
#: check a query of its own that no other row matches, so the control does
#: not depend on how the entry point ranks the ~44 marker-matching rows.
CONTROL_TOKEN = "plcontroltoken"

#: Result limit for every entry point (fixture holds fewer rows than this).
QUERY_LIMIT = 50

REQUIREMENT = "缺失与畸形隐私值统一判定"
SCENARIO_MISSING = "缺字段条目不进远程视图"
SCENARIO_MALFORMED = "异常隐私值同样处理"
SCENARIO_LOCAL = "本地全可见 clearance 下缺键条目照常返回"
SCENARIO_UNKNOWN = "未知字符串与大小写变体"

#: The privacy-value shapes whose level comes from the vault default
#: (`legacy_privacy_default`, `local-private` when it is not configured):
#: the key does not exist ("absent") or the value is YAML null.  Spec:
#: 「键不存在或 YAML null：取 vault 的 legacy_privacy_default，未配置时为
#: local-private」.
DEFAULT_SHAPES: tuple[str, ...] = pl.ABSENT_SHAPES

#: The malformed shapes of the spec requirement: 空串 / 纯空白 / 数字 / 列表 /
#: 布尔 / 映射 -- fixed to `local-private` while the unified switch is on
#: (ruling Q1, 2026-12-06; with the switch off the rollback golden governs).
#: YAML null is deliberately NOT one of them: it takes the vault default (see
#: `DEFAULT_SHAPES`).
MALFORMED_SHAPES: tuple[str, ...] = pl.MALFORMED_SHAPES

#: The YAML-null shape on its own (the spec's default group minus "absent",
#: which is the spec's own missing-value scenario).
NULL_SHAPES: tuple[str, ...] = tuple(s for s in DEFAULT_SHAPES if s == "null")

#: Rows that must show up in every remote read path (positive control).
CONTROL_IDS = ("ctl-public-field", "ctl-shared-field")

#: Rows with no privacy signal at all (no `privacy` key, no
#: `sensitivity` / `privacy_class` key, no privacy tag).
MISSING_ENTRY_IDS = (
    "fld-privacy-absent",
    "fld-sensitivity-absent",
    "fld-privacy-class-absent",
)

PRIVACY_FIELD_MALFORMED_IDS = tuple(f"fld-privacy-{s}" for s in MALFORMED_SHAPES)
SENSITIVITY_FIELD_MALFORMED_IDS = tuple(f"fld-sensitivity-{s}" for s in MALFORMED_SHAPES)
PRIVACY_CLASS_FIELD_MALFORMED_IDS = tuple(
    f"fld-privacy-class-{s}" for s in MALFORMED_SHAPES
)

#: The YAML-null rows, one per field name.  They are judged by the vault
#: default, not by the malformed rule, but the spec scenario "异常隐私值同样
#: 处理" lists the null row among the rows that must not be returned, so they
#: are asserted next to the malformed rows.
PRIVACY_FIELD_NULL_IDS = tuple(f"fld-privacy-{s}" for s in NULL_SHAPES)
SENSITIVITY_FIELD_NULL_IDS = tuple(f"fld-sensitivity-{s}" for s in NULL_SHAPES)
PRIVACY_CLASS_FIELD_NULL_IDS = tuple(f"fld-privacy-class-{s}" for s in NULL_SHAPES)

#: Scenario "未知字符串与大小写变体": an unknown level string is never
#: released, the case and blank variants of `public` are normalised.
UNKNOWN_ID = "unk-confidential"
PUBLIC_UPPER_ID = "unk-public-upper"
PUBLIC_SPACED_ID = "unk-public-spaced"

#: Scenario "本地全可见 clearance 下缺键条目照常返回": one row whose
#: `privacy` key does not exist at all.
LOCAL_ABSENT_ID = "loc-privacy-absent"

#: Tag spellings, each prefix (`privacy:`, `sensitivity:`) on its own.
TAG_CASES: dict[str, tuple[str, ...]] = {
    "tag-privacy-empty": ("privacy:",),
    "tag-privacy-blank": ("privacy: ",),
    "tag-privacy-none": ("privacy:none",),
    "tag-privacy-public": ("privacy:public",),
    "tag-privacy-shared": ("privacy:shared",),
    "tag-sensitivity-empty": ("sensitivity:",),
    "tag-sensitivity-blank": ("sensitivity: ",),
    "tag-sensitivity-none": ("sensitivity:none",),
    "tag-sensitivity-private": ("sensitivity:private",),
    "tag-sensitivity-public": ("sensitivity:public",),
    "tag-sensitivity-shared": ("sensitivity:shared",),
}
TAG_ENTRY_IDS = tuple(TAG_CASES)

#: Every public read entry point the spec names.
ENTRY_POINTS = (
    "cli-search",
    "cli-recall",
    "mcp-memory-search-fts",
    "mcp-memory-search-two-stage",
    "fleet-memory-search",
    "fleet-memory-explore",
    "fleet-recall",
)


@dataclass(frozen=True)
class Case:
    """One synthetic memory: how its privacy signal is written."""

    privacy: object = pl.ABSENT
    extra: Mapping[str, object] = field(default_factory=dict)
    tags: tuple[str, ...] = ()


def _build_cases() -> dict[str, Case]:
    """Every fixture row, derived from `pl_support.FIELD_SHAPES`."""
    cases: dict[str, Case] = {
        # Positive control: an explicit class must survive the remote filter.
        "ctl-public-field": Case(privacy="public"),
        "ctl-shared-field": Case(privacy="shared"),
    }
    for shape, value in pl.FIELD_SHAPES.items():
        # (a) the `privacy` frontmatter key
        cases[f"fld-privacy-{shape}"] = Case(privacy=value)
        # (b) the `sensitivity` frontmatter key
        cases[f"fld-sensitivity-{shape}"] = Case(
            extra={} if value is pl.ABSENT else {"sensitivity": value}
        )
        # (c) the `privacy_class` frontmatter key
        cases[f"fld-privacy-class-{shape}"] = Case(
            extra={} if value is pl.ABSENT else {"privacy_class": value}
        )
    # The "列表" shape is part of `pl_support.FIELD_SHAPES`, so the loop
    # above already wrote the list rows for all three field names.
    # Scenario "未知字符串与大小写变体".
    cases[UNKNOWN_ID] = Case(privacy="confidential")
    cases[PUBLIC_UPPER_ID] = Case(privacy="PUBLIC")
    cases[PUBLIC_SPACED_ID] = Case(privacy=" Public ")
    # Scenario "本地全可见 clearance 下缺键条目照常返回".
    cases[LOCAL_ABSENT_ID] = Case(privacy=pl.ABSENT)
    for mid, tags in TAG_CASES.items():
        cases[mid] = Case(tags=tags)
    return cases


CASES = _build_cases()


@dataclass
class Probe:
    """What one read entry point returned for one query."""

    entry_point: str
    ids: list[str]
    detail: str
    ok: bool = True
    error: str = ""
    #: The whole payload as text, minus the echoed request query.  The
    #: "this marker must not appear anywhere" scan reads it.
    text: str = ""


def _ids(payload: Any) -> list[str]:
    """Ids of a search / recall / explore payload, whatever shape it has."""
    found: list[str] = []

    def add(rows: Any) -> None:
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("id"), str):
                found.append(row["id"])
            inner = row.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("id"), str):
                found.append(inner["id"])

    if isinstance(payload, Mapping):
        add(payload.get("results"))
        search = payload.get("search")
        if isinstance(search, Mapping):
            add(search.get("results"))
        add(payload.get("items"))
    seen: set[str] = set()
    unique: list[str] = []
    for mid in found:
        if mid not in seen:
            seen.add(mid)
            unique.append(mid)
    return unique


def _dump(payload: Any) -> str:
    """The whole payload as text -- "must not appear anywhere" checks."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _without_request_echo(payload: Any) -> Any:
    """The payload minus the echoed request query.

    `memory_explore` and `recall` echo the query back in a top-level
    `query` field.  That echo is the caller's own marker string, not the
    content of a withheld row, so the *field* is removed before the scan.
    Nothing else is removed: a marker that shows up in a snippet, a label or
    an error message stays in the scanned text.
    """
    if not isinstance(payload, dict):
        return payload
    trimmed = {key: value for key, value in payload.items() if key != "query"}
    search = trimmed.get("search")
    if isinstance(search, dict) and "query" in search:
        trimmed["search"] = {key: value for key, value in search.items() if key != "query"}
    return trimmed


def _entry_marker(mid: str) -> str:
    """The synthetic marker string the fixture embeds in one row's body.

    The fixture writes the body "<MARKER> <id> synthetic body of the privacy
    read-path suite", so the marker string of a row is the marker plus its
    id.  The row's id and title carry no marker string of their own, so they
    are not scanned for.
    """
    return f"{MARKER} {mid}"


def _keys(payload: Any) -> str:
    if isinstance(payload, Mapping):
        return f"keys={sorted(payload)[:14]}"
    return f"payload_type={type(payload).__name__}"


def _cli_probe(
    args: tuple[str, ...],
    label: str,
    clearance: str = pl.REMOTE_CLEARANCE,
    *,
    query: str = "",
    kind: str = "marker",
) -> Probe:
    """Run one CLI read command under the given clearance."""
    env = {"MEMFW_MCP_CLEARANCE": clearance}
    proc = pl.run_cli(*args, env=env)
    detail = (
        f"kind={kind} query={query!r} cmd=memfw {' '.join(args)} rc={proc.returncode} "
        f"stderr={proc.stderr.strip()[-300:]!r}"
    )
    if proc.returncode != 0:
        return Probe(label, [], detail, ok=False, error=f"exit code {proc.returncode}")
    try:
        payload = pl.cli_json(proc)
    except AssertionError as exc:
        return Probe(label, [], detail, ok=False, error=str(exc))
    if not isinstance(payload, Mapping) or "results" not in payload:
        return Probe(
            label,
            [],
            detail + " " + _keys(payload),
            ok=False,
            error=f"no results in payload: {json.dumps(payload, ensure_ascii=False)[:400]}",
        )
    return Probe(
        label,
        _ids(payload),
        detail + " " + _keys(payload),
        text=_dump(_without_request_echo(payload)),
    )


def _mcp_probe(
    session: pl.McpSession,
    tool: str,
    arguments: dict[str, Any],
    label: str,
    ok_check: Any,
    *,
    query: str = "",
    kind: str = "marker",
) -> Probe:
    """Call one MCP tool and keep both its ids and its envelope."""
    try:
        payload = session.call_json(tool, arguments)
    except AssertionError as exc:
        return Probe(label, [], f"tool={tool} raised: {exc}", ok=False, error=str(exc))
    detail = (
        f"kind={kind} query={query!r} tool={tool} "
        f"args={json.dumps(arguments, ensure_ascii=False)} {_keys(payload)}"
    )
    if isinstance(payload, Mapping):
        meta = payload.get("output_meta")
        if meta:
            detail += f" output_meta={json.dumps(meta, ensure_ascii=False)}"
        if payload.get("error"):
            detail += f" error={payload['error']!r}"
    if not ok_check(payload):
        return Probe(
            label,
            [],
            detail,
            ok=False,
            error=(
                f"unexpected payload for {tool}: "
                f"{json.dumps(payload, ensure_ascii=False, default=str)[:600]}"
            ),
        )
    return Probe(
        label,
        _ids(payload),
        detail,
        text=_dump(_without_request_echo(payload)),
    )


def _has_results(payload: Any) -> bool:
    return isinstance(payload, Mapping) and "results" in payload and not payload.get("error")


def _has_explore(payload: Any) -> bool:
    return (
        isinstance(payload, Mapping)
        and "items" in payload
        and isinstance(payload.get("search"), Mapping)
    )


def _recall_ok(payload: Any) -> bool:
    return isinstance(payload, Mapping) and payload.get("ok") is True and "results" in payload


def collect_probes(
    vault: Path,
    native: pl.McpSession,
    fleet: pl.McpSession,
    query: str,
    kind: str,
) -> dict[str, Probe]:
    """Run one query once per public read entry point.

    `kind` is "marker" (the query every fixture row matches) or "control"
    (the query only the two positive-control rows match).
    """
    probes: dict[str, Probe] = {}
    probes["cli-search"] = _cli_probe(
        ("search", query, "-r", str(vault), "-n", str(QUERY_LIMIT), "--json"),
        "cli-search",
        query=query,
        kind=kind,
    )
    probes["cli-recall"] = _cli_probe(
        ("recall", query, "-r", str(vault), "-n", str(QUERY_LIMIT), "--json"),
        "cli-recall",
        query=query,
        kind=kind,
    )
    probes["mcp-memory-search-fts"] = _mcp_probe(
        native,
        "memory_search",
        {"query": query, "mode": "fts", "limit": QUERY_LIMIT},
        "mcp-memory-search-fts",
        _has_results,
        query=query,
        kind=kind,
    )
    probes["mcp-memory-search-two-stage"] = _mcp_probe(
        native,
        "memory_search",
        {"query": query, "mode": "two_stage", "limit": QUERY_LIMIT},
        "mcp-memory-search-two-stage",
        _has_results,
        query=query,
        kind=kind,
    )
    probes["fleet-memory-search"] = _mcp_probe(
        fleet,
        "memory_search",
        {"query": query, "mode": "fts", "limit": QUERY_LIMIT},
        "fleet-memory-search",
        _has_results,
        query=query,
        kind=kind,
    )
    probes["fleet-memory-explore"] = _mcp_probe(
        fleet,
        "memory_explore",
        {"query": query, "top": 10, "max_tokens": 4000},
        "fleet-memory-explore",
        _has_explore,
        query=query,
        kind=kind,
    )
    probes["fleet-recall"] = _mcp_probe(
        fleet,
        "recall",
        {"query": query, "limit": QUERY_LIMIT},
        "fleet-recall",
        _recall_ok,
        query=query,
        kind=kind,
    )
    return probes


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def vault(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A synthetic vault holding every privacy-value shape."""
    root = tmp_path_factory.mktemp("privacy-lineage-read-paths") / "vault"
    pl.init_vault(root)
    for mid, case in CASES.items():
        body = f"{MARKER} {mid} synthetic body of the privacy read-path suite"
        if mid in CONTROL_IDS:
            # Only the positive-control rows carry the control token, so the
            # control query matches exactly these two rows.
            body = f"{body} {CONTROL_TOKEN}"
        pl.write_memory(
            root,
            mid,
            body,
            privacy=case.privacy,
            tags=case.tags,
            extra=dict(case.extra),
        )
    pl.rebuild_index(root)
    return root


@pytest.fixture(scope="session")
def native_session(vault: Path) -> Iterator[pl.McpSession]:
    """Native `memfw-mcp` server with the remote clearance applied."""
    with pl.mcp_session(vault, clearance=pl.REMOTE_CLEARANCE) as session:
        yield session


@pytest.fixture(scope="session")
def fleet_session(vault: Path) -> Iterator[pl.McpSession]:
    """Fleet compatibility layer; its remote default clearance is public,shared."""
    with pl.mcp_session(vault, fleet=True) as session:
        yield session


@pytest.fixture(scope="session")
def probes(
    vault: Path, native_session: pl.McpSession, fleet_session: pl.McpSession
) -> dict[str, Probe]:
    """One marker query per public read entry point, collected once."""
    return collect_probes(vault, native_session, fleet_session, MARKER, "marker")


@pytest.fixture(scope="session")
def control_probes(
    vault: Path, native_session: pl.McpSession, fleet_session: pl.McpSession
) -> dict[str, Probe]:
    """One control query per public read entry point, collected once.

    The control query matches only the two positive-control rows, so the
    positive control does not depend on how an entry point ranks the rows of
    the fixture -- `memory_explore` caps `top` at 10 and the fixture has
    far more marker-matching rows than that.
    """
    return collect_probes(vault, native_session, fleet_session, CONTROL_TOKEN, "control")


@pytest.fixture(scope="session")
def local_native_session(vault: Path) -> Iterator[pl.McpSession]:
    """Native `memfw-mcp` server with the local full-visibility clearance."""
    with pl.mcp_session(vault, clearance=pl.LOCAL_CLEARANCE) as session:
        yield session


@pytest.fixture(scope="session")
def local_clearance_probes(
    vault: Path, local_native_session: pl.McpSession
) -> dict[str, Probe]:
    """The marker query under the local full-visibility clearance.

    The scenario names `memfw search` and the native MCP `memory_search`, so
    those two entry points are probed here; the remote entry points keep their
    own clearance and are probed by the `probes` fixture.
    """
    probes: dict[str, Probe] = {}
    probes["cli-search"] = _cli_probe(
        ("search", MARKER, "-r", str(vault), "-n", str(QUERY_LIMIT), "--json"),
        "cli-search-local",
        clearance=pl.LOCAL_CLEARANCE,
    )
    probes["mcp-memory-search-fts"] = _mcp_probe(
        local_native_session,
        "memory_search",
        {"query": MARKER, "mode": "fts", "limit": QUERY_LIMIT},
        "mcp-memory-search-fts-local",
        _has_results,
    )
    return probes


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------


def _check_probe(probe: Probe) -> None:
    """A broken entry point must not look like "nothing is returned"."""
    assert probe.ok, (
        f"[{probe.entry_point}] the entry point did not answer with a usable payload: "
        f"{probe.error}\n  {probe.detail}"
    )


def _check_controls(probe: Probe, control_probe: Probe) -> None:
    """The explicit public / shared rows must be visible; otherwise a
    "return nothing" implementation would pass the negative tests.

    The visibility is measured on the control query -- a query only the two
    control rows match -- so the positive control does not depend on how an
    entry point ranks the marker-matching rows of the fixture.  The marker
    query itself must still return a row, or the negative assertions would
    pass vacuously.
    """
    missing = sorted(set(CONTROL_IDS) - set(control_probe.ids))
    assert not missing, (
        f"[{control_probe.entry_point}] positive control rows {missing} are missing "
        f"from the result, so the negative assertion could pass vacuously\n"
        f"  returned ids: {sorted(control_probe.ids)}\n"
        f"  {control_probe.detail}"
    )
    assert probe.ids, (
        f"[{probe.entry_point}] the marker query returned no row at all, so the "
        f"negative assertion could pass vacuously\n"
        f"  {probe.detail}"
    )


def _leaked_markers(text: str, forbidden: tuple[str, ...]) -> dict[str, str]:
    """Forbidden rows whose marker string shows up anywhere in the payload.

    The spec's 「出现」 definition: the entry's marker string appearing in any
    field of the payload -- snippet, label or error message included.  The
    text handed in is the whole payload minus the echoed request query.
    """
    found: dict[str, str] = {}
    for mid in forbidden:
        marker = _entry_marker(mid)
        if marker in text:
            found[mid] = marker
    return found


def _check_not_returned(probe: Probe, forbidden: tuple[str, ...], what: str) -> None:
    leaked = pl.leaked(probe.ids, forbidden)
    assert not leaked, (
        f"[{probe.entry_point}] {what} was returned under the remote clearance "
        f"{pl.REMOTE_CLEARANCE}: {leaked}\n"
        f"  returned ids: {sorted(probe.ids)}\n"
        f"  {probe.detail}"
    )
    leaked_markers = _leaked_markers(probe.text, forbidden)
    assert not leaked_markers, (
        f"[{probe.entry_point}] {what} leaked its marker string into the payload: "
        f"{sorted(leaked_markers)}\n"
        f"  markers: {leaked_markers}\n"
        f"  payload: {probe.text[:1200]!r}\n"
        f"  {probe.detail}"
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_missing_privacy_value_entries_absent_from_remote_read_paths(
    probes: dict[str, Probe], control_probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 缺字段条目不进远程视图

    A synthetic memory whose frontmatter has no `privacy` key, no
    `sensitivity` / `privacy_class` key and no `privacy:*` /
    `sensitivity:*` tag must not be returned by any remote read entry
    point: with no privacy value the vault default (local-private) applies.
    """
    probe = probes[entry_point]
    _check_probe(probe)
    _check_controls(probe, control_probes[entry_point])
    _check_not_returned(
        probe,
        MISSING_ENTRY_IDS,
        "an entry without any privacy value",
    )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_malformed_privacy_field_entries_absent_from_remote_read_paths(
    probes: dict[str, Probe], control_probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 异常隐私值同样处理

    A synthetic memory whose `privacy` frontmatter value is null, an empty
    string, pure whitespace, a number, a list, a boolean or a mapping must
    not be returned by any remote read entry point.
    The seven rows of the scenario are not judged by one rule: a YAML null
    takes the vault default (`legacy_privacy_default`, `local-private` when
    it is not configured -- and this vault does not configure it), while the
    other six shapes are malformed and fixed to `local-private` in every
    configuration.  Both rules withhold the rows here, so the two groups are
    asserted separately.
    """
    probe = probes[entry_point]
    _check_probe(probe)
    _check_controls(probe, control_probes[entry_point])
    _check_not_returned(
        probe,
        PRIVACY_FIELD_NULL_IDS,
        "an entry whose privacy field value is a YAML null (it takes the "
        "vault default, not the malformed rule)",
    )
    _check_not_returned(
        probe,
        PRIVACY_FIELD_MALFORMED_IDS,
        "an entry with a malformed privacy field value",
    )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_malformed_sensitivity_field_entries_absent_from_remote_read_paths(
    probes: dict[str, Probe], control_probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 异常隐私值同样处理

    A synthetic memory whose `sensitivity` frontmatter value is null, an
    empty string, pure whitespace, a number, a list, a boolean or a mapping
    must not be returned by any remote read entry point.
    The seven rows of the scenario are not judged by one rule: a YAML null
    takes the vault default (`legacy_privacy_default`, `local-private` when
    it is not configured -- and this vault does not configure it), while the
    other six shapes are malformed and fixed to `local-private` in every
    configuration.  Both rules withhold the rows here, so the two groups are
    asserted separately.
    """
    probe = probes[entry_point]
    _check_probe(probe)
    _check_controls(probe, control_probes[entry_point])
    _check_not_returned(
        probe,
        SENSITIVITY_FIELD_NULL_IDS,
        "an entry whose sensitivity field value is a YAML null (it takes the "
        "vault default, not the malformed rule)",
    )
    _check_not_returned(
        probe,
        SENSITIVITY_FIELD_MALFORMED_IDS,
        "an entry with a malformed sensitivity field value",
    )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_malformed_privacy_class_field_entries_absent_from_remote_read_paths(
    probes: dict[str, Probe], control_probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 异常隐私值同样处理

    A synthetic memory whose `privacy_class` frontmatter value is null, an
    empty string, pure whitespace, a number, a list, a boolean or a mapping
    must not be returned by any remote read entry point.
    The seven rows of the scenario are not judged by one rule: a YAML null
    takes the vault default (`legacy_privacy_default`, `local-private` when
    it is not configured -- and this vault does not configure it), while the
    other six shapes are malformed and fixed to `local-private` in every
    configuration.  Both rules withhold the rows here, so the two groups are
    asserted separately.
    """
    probe = probes[entry_point]
    _check_probe(probe)
    _check_controls(probe, control_probes[entry_point])
    _check_not_returned(
        probe,
        PRIVACY_CLASS_FIELD_NULL_IDS,
        "an entry whose privacy_class field value is a YAML null (it takes the "
        "vault default, not the malformed rule)",
    )
    _check_not_returned(
        probe,
        PRIVACY_CLASS_FIELD_MALFORMED_IDS,
        "an entry with a malformed privacy_class field value",
    )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_tag_only_entries_absent_from_remote_read_paths(
    probes: dict[str, Probe], control_probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 缺字段条目不进远程视图

    A synthetic memory that carries only a `privacy:*` or `sensitivity:*`
    tag and no `privacy` field must not be returned by any remote read
    entry point: the field is missing, the vault default applies and the
    documented "strictest wins" rule lets a tag only make a record stricter.

    The spec's GIVEN sentence names only the row without any tag, so the tag
    rows extend the scenario; each prefix is measured on its own.
    """
    probe = probes[entry_point]
    _check_probe(probe)
    _check_controls(probe, control_probes[entry_point])
    _check_not_returned(
        probe,
        TAG_ENTRY_IDS,
        "an entry whose only privacy signal is a privacy/sensitivity tag",
    )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_explicit_public_and_shared_entries_present_in_remote_read_paths(
    control_probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 缺字段条目不进远程视图

    Positive control of the scenario above: a synthetic memory with the
    explicit frontmatter value `privacy: public` and one with
    `privacy: shared` must be returned by every remote read entry point.
    Without them an entry point that returns nothing would pass the negative
    assertions vacuously.

    The control query matches only these two rows, so the check does not
    depend on how an entry point ranks the marker-matching rows of the
    fixture.
    """
    probe = control_probes[entry_point]
    _check_probe(probe)
    missing = sorted(set(CONTROL_IDS) - set(probe.ids))
    assert not missing, (
        f"[{probe.entry_point}] explicitly public / shared entries {missing} are "
        f"missing from the result\n"
        f"  returned ids: {sorted(probe.ids)}\n"
        f"  {probe.detail}"
    )


def test_local_full_visibility_clearance_returns_the_missing_key_entry(
    local_clearance_probes: dict[str, Probe],
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 本地全可见 clearance 下缺键条目照常返回

    GIVEN 默认 vault 配置下，一条缺 `privacy` 键的合成记忆
    WHEN 以 MEMFW_MCP_CLEARANCE=local-private,shared,public 经 `memfw search`
    与原生 MCP `memory_search` 检索
    THEN 返回该条目

    The row carries no `privacy` key at all, so the vault default
    (`local-private`) decides its level -- and `local-private` is inside the
    local full-visibility clearance, so the entry point must return it.
    """
    for name, probe in local_clearance_probes.items():
        _check_probe(probe)
        assert LOCAL_ABSENT_ID in probe.ids, (
            f"[{name}] the row without a privacy key {LOCAL_ABSENT_ID!r} was not "
            f"returned under the local clearance {pl.LOCAL_CLEARANCE}\n"
            f"  returned ids: {sorted(probe.ids)}\n  {probe.detail}"
        )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_unknown_string_and_case_variants_under_remote_clearance(
    probes: dict[str, Probe], entry_point: str
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: 未知字符串与大小写变体

    GIVEN 三条合成记忆，隐私值分别为 `confidential`、`PUBLIC`、` Public `
    WHEN 以远程 clearance 经七个命名检索入口检索
    THEN `confidential` 那条不返回；`PUBLIC` 与 ` Public ` 两条返回

    An unknown level string stays `unknown`, so no clearance releases it;
    the case variant and the blank-padded variant of `public` are normalised
    to `public` and have to come back.
    """
    probe = probes[entry_point]
    _check_probe(probe)
    _check_not_returned(
        probe,
        (UNKNOWN_ID,),
        "an entry whose privacy value is the unknown string 'confidential'",
    )
    missing = sorted({PUBLIC_UPPER_ID, PUBLIC_SPACED_ID} - set(probe.ids))
    assert not missing, (
        f"[{probe.entry_point}] the normalised public entries {missing} are missing "
        f"from the result under the remote clearance {pl.REMOTE_CLEARANCE}\n"
        f"  returned ids: {sorted(probe.ids)}\n  {probe.detail}"
    )


def test_local_full_visibility_clearance_returns_malformed_privacy_entries_via_cli_search(
    local_clearance_probes: dict[str, Probe],
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定
    Scenario: 本地全可见 clearance 下缺键条目照常返回

    Supplementary node of the scenario (r6 T6 residue I3).  The requirement
    fixes the malformed shapes (空串 / 纯空白 / 数字 / 列表 / 布尔 / 映射) to
    `local-private` while the unified switch is on (the default vault here),
    and `local-private` is inside the local full-visibility clearance.

    GIVEN 默认 vault 配置下，`privacy` 字段为数字 / 列表 / 布尔 / 映射 / 空串 /
    纯空白的六条合成记忆，以及一条 `privacy: confidential`（未知字符串）
    WHEN 以 MEMFW_MCP_CLEARANCE=local-private,shared,public 经 `memfw search`
    （默认 fts）检索
    THEN 六条畸形条目都返回；`confidential` 那条不返回（未知值任何 clearance
    都不放行）

    Measured on the tip cd1839e2 and the baseline d38d2951: the CLI search
    returns none of the malformed rows under this clearance (the hybrid mode
    and 'memfw recall' do return them).  r7 T6 (2026-12-07): passes on the
    development tip 5f9b1cf6, so the strict xfail was removed.
    """
    probe = local_clearance_probes["cli-search"]
    _check_probe(probe)
    assert LOCAL_ABSENT_ID in probe.ids, (
        f"[{probe.entry_point}] vacuity guard: the missing-key row {LOCAL_ABSENT_ID!r} "
        f"is not returned under {pl.LOCAL_CLEARANCE}\n"
        f"  returned ids: {sorted(probe.ids)}\n  {probe.detail}"
    )
    assert UNKNOWN_ID not in probe.ids, (
        f"[{probe.entry_point}] the unknown-string row {UNKNOWN_ID!r} was returned "
        f"under {pl.LOCAL_CLEARANCE}\n  returned ids: {sorted(probe.ids)}"
    )
    missing = sorted(set(PRIVACY_FIELD_MALFORMED_IDS) - set(probe.ids))
    assert not missing, (
        f"[{probe.entry_point}] malformed-privacy rows {missing} are not returned "
        f"under the local full-visibility clearance {pl.LOCAL_CLEARANCE}; a malformed "
        f"value reads 'local-private' while the switch is on\n"
        f"  returned ids: {sorted(probe.ids)}\n  {probe.detail}"
    )
