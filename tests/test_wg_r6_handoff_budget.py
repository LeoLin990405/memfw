"""Working-graph handoff limits measured at the CLI and MCP outputs."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.mcp.server import Gateway
from tests.conversation_fixtures import isolated_home as isolated_home
from tests.conversation_fixtures import make_vault, turn, write_store

CAP = 4096
GRAPH_CAP = 2048
APP = "appx"
STAMP = "2026-12-03T10:00:00Z"
LONG_SESSION = "s" * 200
BUDGET_ERROR = "invalid_argument:max_bytes:handoff_budget"
GRAPH_HEADER = "## Working graph\n"
TRUNCATED_FOOTER = "_(truncated to the size cap)_"


def _handoff_vault(tmp_path: Path, rows: list[dict[str, Any]]) -> Path:
    store = write_store(tmp_path / "conversations.sqlite3", rows)
    return make_vault(
        tmp_path / "vault",
        {
            "conversation_store": {"path": str(store)},
            "conversation_share": {"enabled": True},
            "runtime": {"working": {"enabled": True}},
        },
    )


def _cli(
    vault: Path,
    sid: str,
    ref: str | None = None,
    *,
    json_output: bool = False,
    no_working: bool = False,
) -> tuple[bool, str]:
    args = [
        "conversations",
        "handoff",
        sid,
        "--root",
        str(vault),
        "--app",
        APP,
        "--max-bytes",
        str(CAP),
    ]
    if ref is not None:
        args.extend(["--session-ref", ref])
    if json_output:
        args.extend(["--format", "json"])
    if no_working:
        args.append("--no-working")
    result = CliRunner().invoke(cli_app, args)
    if result.exit_code != 0:
        assert result.exit_code == 2
        assert not result.stdout
        return True, result.stderr.strip().removeprefix("error: ")
    return False, result.stdout


def _json_handoff(vault: Path, sid: str, surface: str) -> Callable[[str | None], tuple[bool, str]]:
    if surface == "cli-json":
        return lambda ref: _cli(vault, sid, ref, json_output=True)

    fleet = surface == "fleet"
    gateway = Gateway(vault, app=APP, fleet_compat=fleet)
    tool = "conversation_handoff" if fleet else "conversations_handoff"

    def call(ref: str | None) -> tuple[bool, str]:
        responses: list[dict[str, Any]] = []
        gateway.respond = responses.append  # type: ignore[method-assign]
        args: dict[str, Any] = {"session_id": sid, "max_bytes": CAP}
        if ref is not None:
            args["session_ref"] = ref
        gateway.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }
        )
        payload = responses[0]["result"]
        return payload["isError"], payload["content"][0]["text"]

    return call


@pytest.mark.usefixtures("isolated_home")
@pytest.mark.parametrize("surface", ["mcp", "fleet", "cli-json"])
def test_f1_unicode_source_drops_project_first_at_every_json_output(
    tmp_path: Path, surface: str
) -> None:
    row = turn(APP, LONG_SESSION, 0, "user", "Synthetic handoff goal.", STAMP)
    row["cwd"] = "/" + "🧪" * 511
    row["project"] = "🧪" * 256
    vault = _handoff_vault(tmp_path, [row])
    call = _json_handoff(vault, LONG_SESSION, surface)
    plain_error, plain = call(None)
    attached_error, attached = call(LONG_SESSION)
    mismatch_error, mismatch = call("another-session")
    sizes = [len(value.encode("utf-8")) for value in (plain, attached, mismatch)]
    print(f"{surface}: base/attached/mismatch UTF-8 bytes {sizes}")
    assert not (plain_error or attached_error or mismatch_error)
    assert all(size <= CAP for size in sizes), sizes

    plain_pack, attached_pack, mismatch_pack = map(json.loads, (plain, attached, mismatch))
    for pack in (plain_pack, attached_pack, mismatch_pack):
        assert pack["system"] == plain_pack["system"]
        assert pack["source"] == plain_pack["source"]
        assert pack["source"]["cwd"] == row["cwd"]
        assert "project" not in pack["source"]
        assert pack["source_omissions"] == {"project": "budget"}
        assert "project" in pack["omitted_fields"]
        assert pack["source"]["session_id"] == LONG_SESSION
    assert mismatch_pack["working_omitted"] == "session_mismatch"
    if surface == "fleet":
        assert attached_pack["as_app"] == APP
    if surface == "cli-json":
        assert attached.endswith("\n")


@pytest.mark.usefixtures("isolated_home")
@pytest.mark.parametrize("surface", ["mcp", "fleet", "cli-json", "cli-md"])
def test_f1_irreducible_output_rejects_with_fixed_reason(tmp_path: Path, surface: str) -> None:
    row = turn(APP, LONG_SESSION, 0, "user", "Synthetic body that must stay out of errors.", STAMP)
    row["cwd"] = "/" + "🧪" * 511
    row["project"] = "🧪" * 256
    row["origin"] = "🧪" * 1300  # required by JSON
    row["ts"] = "🧪" * 1300  # updated_at remains visible in Markdown
    vault = _handoff_vault(tmp_path, [row])
    call = (
        (lambda ref: _cli(vault, LONG_SESSION, ref))
        if surface == "cli-md"
        else _json_handoff(vault, LONG_SESSION, surface)
    )
    for ref in (None, LONG_SESSION):
        error, value = call(ref)
        print(f"{surface}: irreducible response error={error}, bytes={len(value.encode('utf-8'))}")
        assert error
        assert value == BUDGET_ERROR


@pytest.mark.usefixtures("isolated_home")
def test_f1_both_optional_fields_drop_in_fixed_order_in_json_and_markdown(tmp_path: Path) -> None:
    row = turn(APP, LONG_SESSION, 0, "user", "Synthetic handoff goal.", STAMP)
    row["cwd"] = "/" + "🧪" * 511
    row["project"] = "🧪" * 256
    row["ts"] = "a" * 1350  # JSON includes both timestamps; Markdown only prints updated_at.
    vault = _handoff_vault(tmp_path, [row])
    json_error, json_output = _cli(vault, LONG_SESSION, json_output=True)
    assert not json_error
    assert len(json_output.encode("utf-8")) <= CAP
    pack = json.loads(json_output)
    assert not {"project", "cwd"}.intersection(pack["source"])
    assert list(pack["source_omissions"].items()) == [("project", "budget"), ("cwd", "budget")]

    row["ts"] = "a" * 2500
    write_store(tmp_path / "conversations.sqlite3", [row])
    plain_error, plain = _cli(vault, LONG_SESSION)
    attached_error, attached = _cli(vault, LONG_SESSION, "another-session")
    assert not (plain_error or attached_error)
    assert len(attached.encode("utf-8")) <= CAP
    # Markdown never prints project, so cutting it would only add a line.
    assert "- Source omitted: project (budget)\n" not in plain
    assert "- Source omitted: cwd (budget)\n" in plain
    assert "- cwd:" not in plain
    assert attached.replace("- Working graph omitted: session_mismatch\n", "") == plain


@pytest.mark.usefixtures("isolated_home")
def test_f1_markdown_budget_rejects_only_actually_oversized_response(tmp_path: Path) -> None:
    timestamp = "a" * 3781
    row = turn(APP, "s1", 0, "tool", "", timestamp)
    row.update(cwd="", project="")
    vault = _handoff_vault(tmp_path, [row])

    # The base pack fits the cap but not the omission reserve, and markdown has
    # no optional source field left to cut. Both paths report the same error.
    assert _cli(vault, "s1", "s1", no_working=True) == (True, BUDGET_ERROR)
    assert _cli(vault, "s1", "another-session") == (True, BUDGET_ERROR)


@pytest.mark.usefixtures("isolated_home")
def test_f2_default_markdown_reports_omission_reason(tmp_path: Path) -> None:
    sid = "budget-test"
    vault = _handoff_vault(tmp_path, [turn(APP, sid, 0, "user", "Synthetic goal.", STAMP)])
    error, stdout = _cli(vault, sid, "another-session")
    print(f"Markdown mismatch UTF-8 bytes {len(stdout.encode('utf-8'))}")
    assert not error
    assert "Working graph omitted: session_mismatch" in stdout
    assert GRAPH_HEADER not in stdout
    assert len(stdout.encode("utf-8")) <= CAP


@pytest.mark.usefixtures("isolated_home")
def test_f2_default_markdown_fits_node_by_actual_visible_output(tmp_path: Path) -> None:
    sid = "budget-test"
    vault = _handoff_vault(tmp_path, [turn(APP, sid, 0, "user", "Synthetic goal.", STAMP)])
    Gateway(vault, app=APP).runtime.working_update(
        app=APP,
        session_ref=sid,
        ops=[
            {
                "op": "add",
                "id": "fits-markdown",
                "type": "goal",
                "text": "Visible evidence-backed goal.",
                "source": [f"file:docs/{index}" + ("z" * 480) + ".md" for index in range(5)],
            }
        ],
    )
    error, stdout = _cli(vault, sid, sid)
    _, json_stdout = _cli(vault, sid, sid, json_output=True)
    print(
        f"Markdown/JSON long-reference UTF-8 bytes "
        f"{len(stdout.encode('utf-8'))}/{len(json_stdout.encode('utf-8'))}"
    )
    assert not error
    assert "Visible evidence-backed goal." in stdout
    assert json.loads(json_stdout)["working_graph"]["nodes"] == []
    assert len(stdout.encode("utf-8")) <= CAP
    assert len(stdout[stdout.index(GRAPH_HEADER) :].encode("utf-8")) <= GRAPH_CAP


@pytest.mark.usefixtures("isolated_home")
def test_f2_complete_markdown_graph_fits_when_truncated_shell_does_not(tmp_path: Path) -> None:
    rows = [
        turn(APP, "s1", 0, "user", "a" * 980, STAMP),
        turn(APP, "s1", 1, "assistant", "a" * 980, STAMP),
        turn(APP, "s1", 2, "assistant", "a" * 692, STAMP),
    ]
    for row in rows:
        row.update(cwd="", project="", origin="")
    vault = _handoff_vault(tmp_path, rows)
    Gateway(vault, app=APP).runtime.working_update(
        app=APP,
        session_ref="s1",
        ops=[{"op": "add", "id": "n", "type": "goal", "text": "A"}],
    )

    _, base = _cli(vault, "s1")
    error, stdout = _cli(vault, "s1", "s1")
    print(f"Markdown base/attachment bytes: {len(base.encode())}/{len(stdout.encode())}")
    assert not error, stdout
    assert len(stdout.encode("utf-8")) <= CAP
    assert "- [goal] `n`: A" in stdout
    assert TRUNCATED_FOOTER not in stdout
    assert stdout.split(GRAPH_HEADER)[0].rstrip() == base.rstrip()


@pytest.mark.usefixtures("isolated_home")
def test_f2_default_markdown_accounts_for_every_node_when_truncated(tmp_path: Path) -> None:
    sid = "budget-test"
    vault = _handoff_vault(tmp_path, [turn(APP, sid, 0, "user", "Synthetic goal.", STAMP)])
    node_ids = [f"finding-{index:03}-" + "x" * 48 for index in range(80)]
    graph = Gateway(vault, app=APP).runtime
    for offset in range(0, len(node_ids), 20):
        graph.working_update(
            app=APP,
            session_ref=sid,
            ops=[
                {"op": "add", "id": node_id, "type": "finding", "text": "🧪" * 96}
                for node_id in node_ids[offset : offset + 20]
            ],
        )
    error, stdout = _cli(vault, sid, sid)
    assert not error
    section = stdout[stdout.index(GRAPH_HEADER) : stdout.index(TRUNCATED_FOOTER)]
    print(f"Markdown truncated graph UTF-8 bytes {len(section.encode('utf-8'))}")
    assert len(stdout.encode("utf-8")) <= CAP
    assert len(section.encode("utf-8")) <= GRAPH_CAP
    lines = section.splitlines()
    shown = [line.split("`")[1] for line in lines if line.startswith("- [finding]")]
    omitted_ids = next(line for line in lines if line.startswith("Truncated IDs: "))
    ids = omitted_ids.split("`")[1::2]
    omitted_count = next(line for line in lines if line.startswith("Omitted count: "))
    count = int(omitted_count.split()[-1])
    assert shown and ids and count > 0
    assert len(set(shown + ids)) == len(shown) + len(ids)
    assert set(shown + ids) <= set(node_ids)
    assert len(shown) + len(ids) + count == len(node_ids)
