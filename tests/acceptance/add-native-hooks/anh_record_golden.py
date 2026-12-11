"""Record or check the closed-state golden of the ``add-native-hooks`` suite.

    <venv>/bin/python tests/acceptance/add-native-hooks/anh_record_golden.py --record
    <venv>/bin/python tests/acceptance/add-native-hooks/anh_record_golden.py --check

Run it from the root of a checkout of the commit the golden should be
recorded on (tasks.md T2: the commit the developer actually based on).  The
recorder only uses public entry points (``memfw --help``, ``memfw init``,
``memfw add``, ``memfw-mcp``) and the pytest-free helpers of the suite.

What is recorded and how it is compared
---------------------------------------
* ``memfw --help``: the exact text, rendered for an 80-column terminal.  On a
  delivery it may differ from the golden by exactly one inserted line, the
  ``hook`` command row (scenario ``帮助文本只多一行``); any other difference
  is reported.  Which difference is allowed is decided by
  ``anh_support.help_difference_is_allowed`` -- the same rule the test uses.
* One ``memfw-mcp`` session on a synthetic vault with ``runtime.context.extended:
  true``: the exact ``tools/list`` and ``resources/list`` answer lines and the
  ``memory_context`` answers of a v1 default call, a v2 ``phase: "start"`` call
  and a v2 ``phase: "closing"`` call (tasks.md T2).  ``memfw-mcp`` has no public
  fixed-clock entry (``memfw --now`` is CLI-only), so two per-call values are
  replaced by placeholders before the comparison
  (``anh_support.normalize_rpc_line``): the JSON-RPC request id and every
  ``generated_at`` timestamp.  Every other byte must match.
* The vault and the isolated ``HOME`` (where the usage store would live) are
  fingerprinted before and after the session: nothing may change.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S

SUITE_DIR = Path(__file__).resolve().parent
GOLDEN_FILE = SUITE_DIR / "anh_golden.py"
GOLDEN_VERSION = 2

#: The two v2 calls of the "关闭态金样" scenario and of tasks.md T2.
PHASE_START_ARGUMENTS = {"v": 2, "phase": "start"}
PHASE_CLOSING_ARGUMENTS = {"v": 2, "phase": "closing"}


def git_commit(root: Path) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    return done.stdout.strip() if done.returncode == 0 else "<unknown>"


def memfw_version(home: Path, cwd: Path) -> str:
    proc = S.cli("--version", home=home, cwd=cwd, extra_env={"TMPDIR": str(cwd.parent / "tmp")})
    return proc.stdout.strip()


def record(workdir: Path, repo_root: Path) -> dict[str, Any]:
    """Build the golden document from scratch in ``workdir``."""
    home = workdir / "home"
    home.mkdir(parents=True)
    cwd = S.scratch_dir(workdir, "cwd")  # the product never runs in the checkout
    tmp = S.scratch_dir(workdir, "tmp")  # nor does it use the runner's temp dir
    template = S.init_template(workdir / "template-home")
    memories = list(C.orchid_and_basalt())
    vault = S.make_vault(
        workdir,
        "golden-vault",
        template=template,
        memories=memories,
        yaml_extra=S.context_block(extended=True),
        home=home,
        cwd=cwd,
        extra_env={"TMPDIR": str(tmp)},
    )
    xdg_state = workdir / "xdg-state"
    xdg_state.mkdir()

    help_proc = S.cli(
        "--help",
        home=home,
        extra_env={"XDG_STATE_HOME": str(xdg_state), "TMPDIR": str(tmp)},
        cwd=cwd,
    )
    assert help_proc.returncode == 0, f"memfw --help failed:\n{help_proc.explain()}"
    assert help_proc.stderr == "", f"memfw --help wrote to stderr:\n{help_proc.explain()}"

    # "vault 和 usage store 的内容都不变": the usage store lives under HOME.
    vault_before = S.fingerprint(vault)
    home_before = S.fingerprint(home)

    server = S.start_server(
        vault,
        home=home,
        app=S.MARK_AGENT,
        extra_env={"XDG_STATE_HOME": str(xdg_state), "TMPDIR": str(tmp)},
        cwd=cwd,
    )
    try:
        assert server.initialize() is not None, "memfw-mcp did not start"
        samples: dict[str, Any] = {"help": help_proc.stdout}
        #: ``(sample key, JSON-RPC method, tool-call params)`` in replay order.
        calls: list[tuple[str, str, dict[str, Any] | None]] = [
            ("tools_list", "tools/list", None),
            ("resources_list", "resources/list", None),
            ("context_v1_default", "tools/call", {"name": "memory_context", "arguments": {}}),
            (
                "context_v2_phase_start",
                "tools/call",
                {"name": "memory_context", "arguments": PHASE_START_ARGUMENTS},
            ),
            (
                "context_v2_phase_closing",
                "tools/call",
                {"name": "memory_context", "arguments": PHASE_CLOSING_ARGUMENTS},
            ),
        ]
        for key, method, params in calls:
            if params is None:
                message = server.rpc(method)
                assert "result" in message, f"{method} answered a JSON-RPC error: {message}"
            else:
                S.assert_tool_ok(server.call(params["name"], params["arguments"]))
            samples[key] = S.normalize_rpc_line(server.last_raw)
            assert samples[key], f"{key}: empty answer line"
    finally:
        server.close()

    S.assert_fingerprint_unchanged(vault_before, S.fingerprint(vault), "vault")
    S.assert_fingerprint_unchanged(home_before, S.fingerprint(home), "HOME")
    state_dir = xdg_state / "memfw" / "hooks"
    assert not state_dir.exists(), "no hook command ran, yet the hook state directory exists"

    recorded = {
        "commit": git_commit(repo_root),
        "memfw_version": memfw_version(home, cwd),
        "python": platform.python_version(),
    }
    return {
        "golden_version": GOLDEN_VERSION,
        "recorded": recorded,
        "recipe": {
            "app": S.MARK_AGENT,
            "memories": [memory.__dict__ for memory in memories],
            "vault_yaml_block": S.context_block(extended=True),
            "calls": [
                {"key": key, "method": method, "params": params} for key, method, params in calls
            ],
        },
        "samples": samples,
    }


def load_golden() -> dict[str, Any]:
    import anh_golden

    return json.loads(anh_golden.GOLDEN_JSON)


def render(document: dict[str, Any]) -> str:
    payload = json.dumps(document, ensure_ascii=False, indent=1, sort_keys=False)
    assert '"""' not in payload, "golden document contains a triple quote"
    recorded = document["recorded"]
    return (
        '"""Closed-state golden of the ``add-native-hooks`` acceptance suite.\n'
        "\n"
        "Generated by ``anh_record_golden.py --record``; do not edit by hand.\n"
        f"Recorded on commit ``{recorded['commit']}`` "
        f"(memfw {recorded['memfw_version']}, Python {recorded['python']}).\n"
        '"""\n'
        "\n"
        "# ruff: noqa: E501  (one JSON-RPC answer line per line, compared byte for byte)\n"
        "\n"
        "GOLDEN_JSON = r\"\"\"\n"
        f"{payload}\n"
        '"""\n'
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="anh_record_golden")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="write anh_golden.py")
    mode.add_argument(
        "--check", action="store_true", help="re-record and compare with anh_golden.py"
    )
    args = parser.parse_args(argv)

    repo_root = SUITE_DIR.parents[2]
    with tempfile.TemporaryDirectory(prefix="anh-golden-") as tmp:
        document = record(Path(tmp), repo_root)

    if args.record:
        GOLDEN_FILE.write_text(render(document), encoding="utf-8")
        print(f"recorded on {document['recorded']['commit']} -> {GOLDEN_FILE}")
        for key, value in document["samples"].items():
            print(f"  {key}: {len(value.encode('utf-8'))} bytes")
        return 0

    try:
        existing = load_golden()
    except ImportError:
        print("anh_golden.py is missing; run with --record first", file=sys.stderr)
        return 1
    differences = []
    allowed = []
    for key in sorted(set(existing["samples"]) | set(document["samples"])):
        old = existing["samples"].get(key, "")
        new = document["samples"].get(key, "")
        if old == new:
            continue
        # tasks.md T2 / scenario 帮助文本只多一行: on a delivery ``memfw --help`` may
        # gain exactly the ``hook`` command row; every other sample, and the help text
        # on the recording commit itself, is compared byte for byte.
        if (
            key == "help"
            and isinstance(old, str)
            and isinstance(new, str)
            and S.help_difference_is_allowed(S.help_text_changes(old, new))
        ):
            allowed.append(key)
            continue
        differences.append(key)
    if existing["recipe"] != document["recipe"]:
        differences.append("recipe")
    for key in differences:
        print(f"DIFFERS: {key}")
        old = existing["samples"].get(key, "")
        new = document["samples"].get(key, "")
        if isinstance(old, str) and isinstance(new, str):
            old_lines, new_lines = old.splitlines(), new.splitlines()
            for index, (before, after) in enumerate(zip(old_lines, new_lines, strict=False), 1):
                if before != after:
                    print(f"  line {index}\n    golden: {before[:300]}\n    now:    {after[:300]}")
                    break
            if len(old_lines) != len(new_lines):
                print(f"  line count golden={len(old_lines)} now={len(new_lines)}")
    for key in allowed:
        print(f"ALLOWED: {key} (exactly one line inserted: the `hook` command row)")
    old_recorded, new_recorded = existing["recorded"], document["recorded"]
    print(
        f"golden recorded on {old_recorded['commit']} "
        f"(memfw {old_recorded['memfw_version']}, Python {old_recorded['python']}); "
        f"now on {new_recorded['commit']} "
        f"(memfw {new_recorded['memfw_version']}, Python {new_recorded['python']})"
    )
    stamp = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    if differences:
        verdict = "DIFFERENT"
    elif allowed:
        verdict = "identical except the allowed `hook` row in help"
    else:
        verdict = "identical"
    print(f"checked at {stamp}: {verdict}")
    return 1 if differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
