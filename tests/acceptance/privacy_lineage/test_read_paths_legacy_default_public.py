"""Vault-explicit public default must decide every read entry point.

Requirement under test (spec delta `privacy`):

    缺失与畸形隐私值统一判定

Scenarios under test:

    vault 显式把默认设为公开
    legacy 默认公开时畸形值仍不返回

The first scenario says, verbatim:

    - GIVEN vault 配置 `legacy_privacy_default: public`，一条缺隐私字段的合成记忆
    - WHEN 以远程 clearance 检索
    - THEN 所有入口都返回该条目（各入口结论一致）

Remote clearance is `public,shared` (spec delta header).  The requirement
splits the shapes that decide the level of a row whose privacy value cannot be
derived: 缺失 / null take the *vault* default, so with
`legacy_privacy_default: public` they are public and must come back from every
remote read entry point; the malformed shapes (空串 / 纯空白 / 数字 / 列表 /
布尔 / 映射) are fixed to `local-private` while the unified switch is on --
which is the default every node in this file runs with; the only reading that
applies when `privacy.missing_default_unified` is written as a real boolean
`false` is the rollback golden's (ruling Q1, 2026-12-06) -- so the same vault
must release neither of them, neither through the search entry points nor
through the export entry points.

Every probe goes through a public surface only: the `memfw` CLI, the native
`memfw-mcp` stdio server and the Fleet compatibility layer of the same
server.  No implementation file is read; the suite only observes what the
public surfaces return.  All data is synthetic and every process runs
isolated through `pl_support`.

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pl_support as pl
import pytest

#: Marker string every synthetic memory carries, so one query per entry point
#: sees the whole fixture and a single query can carry both the negative and
#: the positive assertions.
MARKER = "pldefaultpublicmarker"

REQUIREMENT = "缺失与畸形隐私值统一判定"
SCENARIO = "vault 显式把默认设为公开"
SCENARIO_LEGACY_MALFORMED = "legacy 默认公开时畸形值仍不返回"

#: The vault default this scenario configures (public CLI:
#: `memfw privacy legacy-default public -r <vault>`).
DEFAULT_LEVEL = "public"

# --- named read entry points ------------------------------------------

CLI_SEARCH = "cli-search"
CLI_RECALL = "cli-recall"
NATIVE_FTS = "mcp-memory-search-fts"
NATIVE_TWO_STAGE = "mcp-memory-search-two-stage"
FLEET_SEARCH = "fleet-memory-search"
FLEET_EXPLORE = "fleet-memory-explore"
FLEET_RECALL = "fleet-recall"

ENTRY_POINTS = (
    CLI_SEARCH,
    CLI_RECALL,
    NATIVE_FTS,
    NATIVE_TWO_STAGE,
    FLEET_SEARCH,
    FLEET_EXPLORE,
    FLEET_RECALL,
)

# --- fixture rows -----------------------------------------------------

#: The scenario's own row: no `privacy` key at all.
MISSING_ID = "lp-absent"

#: YAML null: like a missing key, it takes the vault default.
NULL_ID = "lp-null"

#: The malformed shapes of the requirement (空串 / 纯空白 / 数字 / 列表 /
#: 布尔 / 映射): fixed to `local-private` while the unified switch is on
#: (ruling Q1, 2026-12-06; with the switch off the rollback golden governs).
MALFORMED_IDS: dict[str, str] = {
    "empty": "lp-empty",
    "blank": "lp-blank",
    "number": "lp-number",
    "list": "lp-list",
    "bool": "lp-bool",
    "mapping": "lp-mapping",
}

#: Positive control: an explicitly public / shared row must come back.
PUBLIC_ID = "lp-public"
SHARED_ID = "lp-shared"

#: Negative control: an explicitly `local-private` row must NOT come back,
#: even when the vault default is public (guards against an implementation
#: that reads "default = public" as "everything is public").
PRIVATE_ID = "lp-local-private"

FIXTURE_IDS = (
    MISSING_ID,
    NULL_ID,
    *MALFORMED_IDS.values(),
    PUBLIC_ID,
    SHARED_ID,
    PRIVATE_ID,
)


@dataclass
class EntryProbe:
    """What one read entry point returned for the marker query."""

    entry_point: str
    ids: list[str] = field(default_factory=list)
    ok: bool = True
    detail: str = ""
    #: The whole payload as text, minus the echoed request query: the
    #: "this marker must not appear anywhere" scan reads it.
    text: str = ""

    def withheld(self) -> list[str]:
        """Fixture rows this entry point did not return."""
        return sorted(set(FIXTURE_IDS) - set(self.ids))


@dataclass
class ExportArtefact:
    """One export entry point: its exit code and the text it wrote."""

    command: str
    returncode: int
    text: str = ""
    stderr: str = ""


@dataclass
class VaultProbe:
    """Everything the tests below assert on."""

    entries: dict[str, EntryProbe] = field(default_factory=dict)
    legacy_default: str = ""
    legacy_default_payload: Any = None
    set_rc: int = 0
    set_stdout: str = ""
    local_ids: list[str] = field(default_factory=list)
    local_detail: str = ""
    exports: dict[str, ExportArtefact] = field(default_factory=dict)

    def summary(self) -> str:
        """Diagnostic block printed by every failed assertion."""
        lines = [
            f"legacy_privacy_default={self.legacy_default!r} "
            f"(set rc={self.set_rc}, stdout={self.set_stdout.strip()[:200]!r})",
        ]
        for name in ENTRY_POINTS:
            entry = self.entries.get(name)
            if entry is None:
                lines.append(f"{name}: <not probed>")
                continue
            lines.append(
                f"{name}: ok={entry.ok} ids={entry.ids} "
                f"withheld={entry.withheld()} detail={entry.detail[:400]}"
            )
        lines.append(
            f"local (no clearance env) ids={self.local_ids} "
            f"detail={self.local_detail[:200]}"
        )
        for name, artefact in self.exports.items():
            lines.append(
                f"{name}: rc={artefact.returncode} "
                f"text_len={len(artefact.text)} stderr={artefact.stderr[:200]!r}"
            )
        return "\n".join(lines)


def _collect_ids(payload: Any) -> list[str]:
    """Ids of a search / recall / explore payload, whatever shape it has.

    `memory_explore` puts a row id in two places (`search.results[*].id` and
    `items[*].result.id`), so both containers are read.
    """
    found: list[str] = []

    def add_rows(rows: Any) -> None:
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            value = row.get("id")
            if isinstance(value, str):
                found.append(value)
            inner = row.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("id"), str):
                found.append(inner["id"])

    def add_container(payload: Any) -> None:
        if isinstance(payload, list):
            add_rows(payload)
            return
        if not isinstance(payload, dict):
            return
        add_rows(payload.get("results"))
        add_rows(payload.get("items"))
        search = payload.get("search")
        if isinstance(search, dict):
            add_rows(search.get("results"))
            add_rows(search.get("items"))

    add_container(payload)
    return sorted(set(found))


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

    The fixture writes the body `"<MARKER> <id> body"`, so the marker string
    of a row is the marker plus its id.  The row's id and title carry no
    marker string of their own, so they are not scanned for.
    """
    return f"{MARKER} {mid}"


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


def _probe_entry_points(vault: Path) -> dict[str, EntryProbe]:
    """Ask every named read entry point for the marker, with remote clearance."""
    probes: dict[str, EntryProbe] = {}
    remote_env = {"MEMFW_MCP_CLEARANCE": pl.REMOTE_CLEARANCE}

    for name, command in ((CLI_SEARCH, "search"), (CLI_RECALL, "recall")):
        proc = pl.run_cli(command, MARKER, "--json", "-r", vault, "-n", "50", env=remote_env)
        if proc.returncode != 0:
            probes[name] = EntryProbe(
                name, [], False, f"rc={proc.returncode} stderr={proc.stderr[-400:]}"
            )
            continue
        try:
            payload = pl.cli_json(proc)
        except AssertionError as exc:
            probes[name] = EntryProbe(name, [], False, str(exc)[:400])
            continue
        probes[name] = EntryProbe(
            name, _collect_ids(payload), text=_dump(_without_request_echo(payload))
        )

    with pl.mcp_session(vault, clearance=pl.REMOTE_CLEARANCE) as session:
        for name, mode in ((NATIVE_FTS, "fts"), (NATIVE_TWO_STAGE, "two_stage")):
            try:
                payload = session.call_json(
                    "memory_search", {"query": MARKER, "mode": mode, "limit": 50}
                )
            except AssertionError as exc:
                probes[name] = EntryProbe(name, [], False, str(exc)[:400])
                continue
            probes[name] = EntryProbe(
                name, _collect_ids(payload), text=_dump(_without_request_echo(payload))
            )

    with pl.mcp_session(vault, fleet=True) as session:
        calls = (
            (FLEET_SEARCH, "memory_search", {"query": MARKER, "fleet": True, "limit": 50}),
            (FLEET_EXPLORE, "memory_explore", {"query": MARKER, "fleet": True, "top": 10}),
            (FLEET_RECALL, "recall", {"query": MARKER, "fleet": True, "limit": 50}),
        )
        for name, tool, arguments in calls:
            try:
                payload = session.call_json(tool, arguments)
            except AssertionError as exc:
                probes[name] = EntryProbe(name, [], False, str(exc)[:400])
                continue
            probes[name] = EntryProbe(
                name, _collect_ids(payload), text=_dump(_without_request_echo(payload))
            )

    return probes


def _artefact_text(root: Path) -> str:
    """Every file of an export artefact, decoded as text."""
    chunks: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(chunks)


def _collect_exports(
    vault: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, ExportArtefact]:
    """Run the two export entry points and collect what they wrote.

    `memfw okf export` and `memfw project obsidian` both take a clearance
    option and both write their artefact into a directory of their own.  The
    directories are created outside the vault, because the obsidian board must
    not live inside it.
    """
    artefacts: dict[str, ExportArtefact] = {}

    okf_out = tmp_path_factory.mktemp("legacy-default-public-okf") / "bundle"
    proc = pl.run_cli(
        "okf", "export", str(okf_out), "--clearance", pl.REMOTE_CLEARANCE, "-r", str(vault)
    )
    artefacts["okf-export"] = ExportArtefact(
        command="memfw okf export --clearance public,shared",
        returncode=proc.returncode,
        text=_artefact_text(okf_out) if okf_out.exists() else "",
        stderr=proc.stderr[-400:],
    )

    obsidian_out = tmp_path_factory.mktemp("legacy-default-public-obsidian") / "board"
    proc = pl.run_cli(
        "project",
        "obsidian",
        "--out",
        str(obsidian_out),
        "--clearance",
        pl.REMOTE_CLEARANCE,
        "-r",
        str(vault),
    )
    artefacts["project-obsidian"] = ExportArtefact(
        command="memfw project obsidian --clearance public,shared",
        returncode=proc.returncode,
        text=_artefact_text(obsidian_out) if obsidian_out.exists() else "",
        stderr=proc.stderr[-400:],
    )
    return artefacts


@pytest.fixture(scope="module")
def vault_probe(tmp_path_factory: pytest.TempPathFactory) -> VaultProbe:
    """A synthetic vault whose vault default is `public`, probed once."""
    root = tmp_path_factory.mktemp("legacy-default-public")
    vault = pl.init_vault(root / "vault")

    for mid, shape in [
        (MISSING_ID, "absent"),
        (NULL_ID, "null"),
        *[(MALFORMED_IDS[shape], shape) for shape in pl.MALFORMED_SHAPES],
    ]:
        pl.write_memory(vault, mid, f"{MARKER} {mid} body\n", privacy=pl.FIELD_SHAPES[shape])

    pl.write_memory(vault, PUBLIC_ID, f"{MARKER} {PUBLIC_ID} body\n", privacy="public")
    pl.write_memory(vault, SHARED_ID, f"{MARKER} {SHARED_ID} body\n", privacy="shared")
    pl.write_memory(
        vault, PRIVATE_ID, f"{MARKER} {PRIVATE_ID} body\n", privacy="local-private"
    )

    pl.rebuild_index(vault)

    set_proc = pl.run_cli("privacy", "legacy-default", DEFAULT_LEVEL, "-r", vault)
    show_proc = pl.run_cli("privacy", "legacy-default", "-r", vault)

    # The default must be in force before the index is read again.
    pl.rebuild_index(vault)

    probe = VaultProbe(
        entries=_probe_entry_points(vault),
        set_rc=set_proc.returncode,
        set_stdout=set_proc.stdout,
    )
    try:
        payload = pl.cli_json(show_proc) if show_proc.returncode == 0 else None
    except AssertionError:
        payload = None
    probe.legacy_default_payload = payload
    if isinstance(payload, dict):
        value = payload.get("legacy_privacy_default")
        probe.legacy_default = value if isinstance(value, str) else repr(value)
    else:
        probe.legacy_default = f"<unparsable: rc={show_proc.returncode}>"

    # Diagnostic only: the same query without any clearance variable shows
    # which rows are indexed at all (not asserted on).
    local_proc = pl.run_cli("search", MARKER, "--json", "-r", vault, "-n", "50")
    if local_proc.returncode == 0:
        try:
            probe.local_ids = _collect_ids(pl.cli_json(local_proc))
        except AssertionError as exc:
            probe.local_detail = str(exc)[:200]
    else:
        probe.local_detail = f"rc={local_proc.returncode} stderr={local_proc.stderr[-200:]}"

    # The two export entry points, with the same remote clearance.
    probe.exports = _collect_exports(vault, tmp_path_factory)

    return probe


def _assert_default_is_public(probe: VaultProbe) -> None:
    """Precondition of the scenario: the vault default really is public."""
    assert probe.set_rc == 0, (
        f"memfw privacy legacy-default {DEFAULT_LEVEL} failed: rc={probe.set_rc} "
        f"stdout={probe.set_stdout.strip()[:400]!r}\n{probe.summary()}"
    )
    assert probe.legacy_default == DEFAULT_LEVEL, (
        f"vault legacy_privacy_default is {probe.legacy_default!r}, expected "
        f"{DEFAULT_LEVEL!r}\n{probe.summary()}"
    )


def test_missing_privacy_row_is_returned_by_every_read_entry_point(
    vault_probe: VaultProbe,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: vault 显式把默认设为公开

    GIVEN vault 配置 legacy_privacy_default: public，一条缺隐私字段的合成记忆
    WHEN 以远程 clearance（public,shared）检索
    THEN 所有入口都返回该条目

    The scenario names "所有入口"; the spec names them in its scenario
    "缺字段条目不进远程视图": memfw search、memfw recall --json、原生 MCP
    memory_search（含 mode=two_stage）、Fleet memory_search/memory_explore/recall.
    """
    probe = vault_probe
    _assert_default_is_public(probe)

    for name in ENTRY_POINTS:
        entry = probe.entries.get(name)
        assert entry is not None, f"{name} was not probed\n{probe.summary()}"
        assert entry.ok, f"{name} did not answer\n{probe.summary()}"
        assert MISSING_ID in entry.ids, (
            f"{name} did not return the missing-privacy row {MISSING_ID!r}; "
            f"withheld={entry.withheld()}\n{probe.summary()}"
        )


def test_malformed_privacy_values_stay_hidden_under_a_public_default(
    vault_probe: VaultProbe,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: legacy 默认公开时畸形值仍不返回

    GIVEN vault 配置 legacy_privacy_default: public，隐私值分别为空串、纯空白、
    数字、列表、布尔、映射的六条合成记忆
    WHEN 以远程 clearance 经七个命名检索入口检索
    THEN 都不出现这六条

    The malformed shapes are fixed to `local-private` while the unified switch
    is on, which is the default this node runs with; with
    `privacy.missing_default_unified: false` the rollback golden governs
    instead (ruling Q1, 2026-12-06).  The vault default decides only the
    *missing* shapes (键不存在 / null), so a public default must not release a
    malformed value here.
    """
    probe = vault_probe
    _assert_default_is_public(probe)

    for name in ENTRY_POINTS:
        entry = probe.entries.get(name)
        assert entry is not None, f"{name} was not probed\n{probe.summary()}"
        assert entry.ok, f"{name} did not answer\n{probe.summary()}"
        leaked = sorted(set(MALFORMED_IDS.values()) & set(entry.ids))
        assert not leaked, (
            f"{name} returned the malformed-privacy rows {leaked} even though a "
            f"malformed value is fixed to local-private; "
            f"withheld={entry.withheld()}\n{probe.summary()}"
        )
        leaked_markers = _leaked_markers(entry.text, tuple(MALFORMED_IDS.values()))
        assert not leaked_markers, (
            f"{name} leaked the marker string of the malformed-privacy rows "
            f"{sorted(leaked_markers)} into the payload even though a malformed "
            f"value is fixed to local-private\n"
            f"  markers: {leaked_markers}\n"
            f"  payload: {entry.text[:1200]!r}\n{probe.summary()}"
        )


def test_all_read_entry_points_agree_on_the_returned_id_set(
    vault_probe: VaultProbe,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: vault 显式把默认设为公开

    THEN 所有入口都返回该条目（各入口结论一致）-- the parenthetical is part
    of the scenario, so the id sets of the seven entry points over the same
    fixture have to be identical, not merely non-empty.
    """
    probe = vault_probe
    _assert_default_is_public(probe)

    sets = {
        name: tuple(probe.entries[name].ids)
        for name in ENTRY_POINTS
        if probe.entries.get(name) is not None and probe.entries[name].ok
    }
    assert len(sets) == len(ENTRY_POINTS), (
        f"not every entry point answered\n{probe.summary()}"
    )
    distinct = {name: ids for name, ids in sets.items()}
    assert len(set(distinct.values())) == 1, (
        "the read entry points do not agree on the returned id set: "
        f"{distinct}\n{probe.summary()}"
    )


def test_explicit_privacy_rows_keep_their_own_level_under_a_public_default(
    vault_probe: VaultProbe,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: vault 显式把默认设为公开

    The vault default decides only the rows whose privacy value cannot be
    derived; a row that states its level keeps that level.  The negative
    control (explicit local-private must not appear) is what keeps an
    implementation from reading "default = public" as "everything is public";
    the positive controls (explicit public / shared must appear) are what
    keep it from reading "default = public" as "hide everything".
    """
    probe = vault_probe
    _assert_default_is_public(probe)

    for name in ENTRY_POINTS:
        entry = probe.entries.get(name)
        assert entry is not None, f"{name} was not probed\n{probe.summary()}"
        assert entry.ok, f"{name} did not answer\n{probe.summary()}"
        assert PRIVATE_ID not in entry.ids, (
            f"{name} leaked the explicitly local-private row {PRIVATE_ID!r}; "
            f"ids={entry.ids}\n{probe.summary()}"
        )
        private_markers = _leaked_markers(entry.text, (PRIVATE_ID,))
        assert not private_markers, (
            f"{name} leaked the marker string of the explicitly local-private row "
            f"{PRIVATE_ID!r} into the payload\n"
            f"  markers: {private_markers}\n"
            f"  payload: {entry.text[:1200]!r}\n{probe.summary()}"
        )
        for mid in (PUBLIC_ID, SHARED_ID):
            assert mid in entry.ids, (
                f"{name} did not return the explicitly public/shared row {mid!r}; "
                f"ids={entry.ids} withheld={entry.withheld()}\n{probe.summary()}"
            )


def test_malformed_privacy_values_are_not_exported_under_a_public_default(
    vault_probe: VaultProbe,
) -> None:
    """Requirement: 缺失与畸形隐私值统一判定

    Scenario: legacy 默认公开时畸形值仍不返回

    GIVEN vault 配置 legacy_privacy_default: public，六条畸形隐私值的合成记忆
    WHEN 以 --clearance public,shared 运行 `memfw okf export` 与
    `memfw project obsidian`
    THEN 导出产物中都不出现这六条

    The export entry points judge the level by the same rule, so a malformed
    value must not reach an export artefact either.  The baseline exports the
    empty string as `public`, so this node is a new behaviour.  It runs with
    the unified switch on (the default); ruling Q1 (2026-12-06) keeps the
    baseline reading for a vault that writes the switch off, and that side is
    the rollback golden's.
    """
    probe = vault_probe
    _assert_default_is_public(probe)

    assert probe.exports, "no export entry point was probed\n" + probe.summary()

    for name, artefact in probe.exports.items():
        assert artefact.returncode == 0, (
            f"{name} ({artefact.command}) failed with rc={artefact.returncode}: "
            f"{artefact.stderr}\n{probe.summary()}"
        )
        control = f"{MARKER} {PUBLIC_ID}"
        assert control in artefact.text, (
            f"{name} ({artefact.command}) did not export the explicitly public "
            f"control row, so the negative assertion below would be a false "
            f"pass\n{probe.summary()}"
        )
        leaked = sorted(
            mid for mid in MALFORMED_IDS.values() if f"{MARKER} {mid}" in artefact.text
        )
        assert not leaked, (
            f"{name} ({artefact.command}) exported the malformed-privacy rows "
            f"{leaked}; a malformed value is fixed to local-private\n"
            f"{probe.summary()}"
        )


def test_yaml_null_takes_the_vault_default_under_a_public_default(
    vault_probe: VaultProbe,
) -> None:
    """The YAML null shape takes the vault default, like a missing key.

    Ruling of 2026-12-05, section 0.2: 缺键与 YAML null 仍取 vault 的
    legacy_privacy_default, only the malformed shapes are fixed to
    `local-private`.  The privacy spec has no scenario for this row, so this
    docstring carries no Requirement / Scenario key on purpose.
    """
    probe = vault_probe
    _assert_default_is_public(probe)

    for name in ENTRY_POINTS:
        entry = probe.entries.get(name)
        assert entry is not None, f"{name} was not probed\n{probe.summary()}"
        assert entry.ok, f"{name} did not answer\n{probe.summary()}"
        assert NULL_ID in entry.ids, (
            f"{name} did not return the YAML-null row {NULL_ID!r}; a null value "
            f"takes the vault default like a missing key; "
            f"withheld={entry.withheld()}\n{probe.summary()}"
        )
