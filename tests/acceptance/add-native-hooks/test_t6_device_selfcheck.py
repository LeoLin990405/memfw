"""Device self-checks: the suite's own instruments, exercised on whatever commit.

These tests link to no spec scenario on purpose: they check the *test devices*
(clean child environment, in-process tripwires, the closing double's failure
path, fingerprints, the comparison rule, the vault builder's premise, the
bytecode warm-up, the help-text determinism), not the product's hook
behaviour.  They pass on the baseline and on a delivery alike; a red here
means an instrument is broken, and the scenario tests that rely on it cannot
be trusted.  Two regression guards that hold on the baseline live here too
(``memfw hook`` with no sub-command / an unknown sub-command prints no stack
trace).
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Any

import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

PROXY_NAMES = {
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
}

#: What the child environment may contain beyond the variables the test sets.
EXPECTED_CHILD_VARS = {
    "HOME",
    "USERPROFILE",
    "COLUMNS",
    "TERM",
    "TZ",
    "PYTHONIOENCODING",
    "MEMFW_TESTING",
    "ANH_KEEP",
}

#: A snippet that tries one network connection and one child process, each
#: behind ``except OSError`` so that a blocked attempt does not stop it.
ATTEMPT_SNIPPET = (
    "import socket, subprocess\n"
    "try:\n"
    "    socket.create_connection(('127.0.0.1', 9), timeout=0.2)\n"
    "except OSError:\n"
    "    pass\n"
    "try:\n"
    "    subprocess.run(['true'], check=False)\n"
    "except OSError:\n"
    "    pass\n"
    "print('done')\n"
)

#: A snippet that tries a name lookup and a UDP datagram (``socket.gaierror``
#: and ``OSError`` are both caught so that every attempt is made).
LOOKUP_SNIPPET = (
    "import socket\n"
    "try:\n"
    "    socket.getaddrinfo('example.invalid', 443)\n"
    "except OSError:\n"
    "    pass\n"
    "udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
    "try:\n"
    "    udp.sendto(b'x', ('127.0.0.1', 9))\n"
    "except OSError:\n"
    "    pass\n"
    "udp.close()\n"
    "print('done')\n"
)


def _python() -> Path:
    return S.MEMFW_BIN.with_name("python")


def _events(log: Path) -> list[str]:
    return [str(record.get("event")) for record in S.tripwire_records(log)]


# ---------------------------------------------------------------------------
# Child environment
# ---------------------------------------------------------------------------


def test_child_environment_drops_proxies_and_switches(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Only what the test sets reaches the child; proxies, switches and tokens do not.

    The runner's environment is loaded with a proxy, a product switch, a suite
    switch and a token-looking variable first, so that "dropped" is shown, not
    assumed.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HTTP_PROXY", "http://synthetic-proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://synthetic-proxy.invalid:3128")
    monkeypatch.setenv("MEMFW_TESTING", "1")
    monkeypatch.setenv("MEMFW_MCP_CLEARANCE", "local-private")
    monkeypatch.setenv("ANH_KEEP", "yes")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "runner-state"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "runner-path"))
    monkeypatch.setenv("SYNTHETIC_AGENT_TOKEN", "synthetic-token-value")
    proc = S.run(
        [_python(), "-c", "import os, json; print(json.dumps(sorted(os.environ)))"],
        home=home,
        extra_env={"MEMFW_TESTING": "1", "ANH_KEEP": "yes", "HTTP_PROXY": None},
    )
    assert proc.returncode == 0, proc.explain()
    names = json.loads(proc.stdout)
    assert "SYNTHETIC_AGENT_TOKEN" not in names, "a token-looking variable reached the child"
    assert not [name for name in names if name in PROXY_NAMES], sorted(set(names) & PROXY_NAMES)
    assert "MEMFW_MCP_CLEARANCE" not in names, "a product switch of the runner reached the child"
    assert "MEMFW_TESTING" in names and "ANH_KEEP" in names
    unexpected = sorted(
        name
        for name in names
        if name not in S.KEEP_ENV
        and name not in EXPECTED_CHILD_VARS
        and not name.startswith(S.KEEP_ENV_PREFIXES)
    )
    assert not unexpected, f"variables the child should not inherit: {unexpected}"
    values = S.run(
        [_python(), "-c", "import os; print(os.environ['HOME'], os.environ['COLUMNS'])"],
        home=home,
    )
    assert values.stdout.strip() == f"{home} 80", values.explain()


# ---------------------------------------------------------------------------
# Tripwires
# ---------------------------------------------------------------------------


def test_tripwire_records_a_connect_and_a_spawn(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", tripwire=True)
    log = tmp_path / "tripwire.log"
    proc = S.run(
        [_python(), "-c", ATTEMPT_SNIPPET],
        home=home,
        extra_env=S.tripwire_env(log),
        pythonpath=[directory],
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "done", proc.explain()
    records = S.tripwire_records(log)
    events = _events(log)
    assert events[0] == S.ARMED_EVENT, f"no 'armed' record first: {records}"
    assert events.count(S.ARMED_EVENT) == 1, events
    assert "create_connection" in events, f"the connect attempt was not recorded: {events}"
    assert "fork_exec" in events, f"the child-process attempt was not recorded: {events}"
    connect = next(record for record in records if record["event"] == "create_connection")
    assert connect["address"] == repr(("127.0.0.1", 9)), connect
    try:
        S.assert_no_network(records)
    except AssertionError as exc:
        assert "used the network" in str(exc), exc
    else:  # pragma: no cover - the records do contain a connect
        raise AssertionError("assert_no_network accepted a connect record")
    try:
        S.assert_no_spawn(records)
    except AssertionError as exc:
        assert "started a child process" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("assert_no_spawn accepted a fork_exec record")


#: A snippet that starts a ``multiprocessing`` process the ``spawn`` way, which
#: imports the C module ``_posixsubprocess`` by its own name instead of going
#: through ``subprocess`` (rev9 adversarial review: that path used to be unseen).
MULTIPROCESSING_SPAWN_SNIPPET = (
    "import multiprocessing\n"
    "ctx = multiprocessing.get_context('spawn')\n"
    "child = ctx.Process(target=print, args=('child',))\n"
    "try:\n"
    "    child.start()\n"
    "except OSError:\n"
    "    pass\n"
    "if child.pid is not None:\n"
    "    child.join(10)\n"
    "print('done')\n"
)


def test_tripwire_records_a_multiprocessing_spawn(tmp_path: Path) -> None:
    """The spawn start method of ``multiprocessing`` is caught by the spawn tripwire."""
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", tripwire=True)
    log = tmp_path / "tripwire.log"
    proc = S.run(
        [_python(), "-c", MULTIPROCESSING_SPAWN_SNIPPET],
        home=home,
        extra_env=S.tripwire_env(log),
        pythonpath=[directory],
        cwd=tmp_path,
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "done", proc.explain()
    records = S.tripwire_records(log)
    events = _events(log)
    assert events[0] == S.ARMED_EVENT, f"no 'armed' record first: {records}"
    spawns = [event for event in events if event in S.SPAWN_EVENTS]
    assert spawns, f"the multiprocessing spawn attempt was not recorded: {events}"
    try:
        S.assert_no_spawn(records)
    except AssertionError as exc:
        assert "started a child process" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("assert_no_spawn accepted the spawn records")


def test_tripwire_records_lookups_and_datagrams(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", tripwire=True)
    log = tmp_path / "tripwire.log"
    proc = S.run(
        [_python(), "-c", LOOKUP_SNIPPET],
        home=home,
        extra_env=S.tripwire_env(log),
        pythonpath=[directory],
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "done", proc.explain()
    events = _events(log)
    assert "getaddrinfo" in events, f"the name lookup was not recorded: {events}"
    assert "sendto" in events, f"the UDP datagram was not recorded: {events}"


def test_tripwire_refuses_an_unarmed_log(tmp_path: Path) -> None:
    """No ``armed`` record means the tripwire never ran: every check must fail."""
    try:
        S.assert_no_network([])
    except AssertionError as exc:
        assert "never ran" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("assert_no_network accepted an empty log")
    try:
        S.assert_no_spawn([{"event": "fork_exec"}])
    except AssertionError as exc:
        assert "not 'armed'" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("assert_no_spawn accepted a log without 'armed'")


def test_tripwire_is_silent_when_not_switched_on(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", tripwire=True)
    log = tmp_path / "tripwire.log"
    proc = S.run([_python(), "-c", ATTEMPT_SNIPPET], home=home, pythonpath=[directory])
    assert proc.returncode == 0 and proc.stdout.strip() == "done", proc.explain()
    assert not log.exists(), "the tripwire wrote a log although it was not switched on"


def test_tripwire_leaves_plain_sockets_and_threads_alone(tmp_path: Path) -> None:
    """A socket that is created, used through ``socketpair`` and closed is not a record."""
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", tripwire=True)
    log = tmp_path / "tripwire.log"
    code = (
        "import socket, threading\n"
        "left, right = socket.socketpair()\n"
        "left.sendall(b'x'); assert right.recv(1) == b'x'\n"
        "left.close(); right.close()\n"
        "t = threading.Thread(target=lambda: None); t.start(); t.join()\n"
        "print('ok')\n"
    )
    proc = S.run(
        [_python(), "-c", code],
        home=home,
        extra_env=S.tripwire_env(log),
        pythonpath=[directory],
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.explain()
    assert _events(log) == [S.ARMED_EVENT], S.tripwire_records(log)
    S.assert_no_network(S.tripwire_records(log))
    S.assert_no_spawn(S.tripwire_records(log))


def test_tripwire_is_imported_by_the_memfw_process(tmp_path: Path) -> None:
    """The product process does load the ``sitecustomize.py`` (the ``armed`` proof).

    Only the ``armed`` record is asserted here: what ``memfw --version`` may or
    may not do with the network is the product's business, checked by the
    scenario tests on the hook commands.
    """
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", tripwire=True)
    log = tmp_path / "tripwire.log"
    proc = S.cli(
        "--version",
        home=home,
        extra_env=S.tripwire_env(log),
        pythonpath=[directory],
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.explain()
    S.assert_tripwire_armed(S.tripwire_records(log))


# ---------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------


def test_fingerprint_detects_every_kind_of_change(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    (root / "memories").mkdir(parents=True)
    target = root / "memories" / "m-0001.md"
    target.write_text("before\n", encoding="utf-8")
    before = S.fingerprint(root)
    assert set(before) == {".", "memories", "memories/m-0001.md"}, sorted(before)
    assert before["."]["type"] == "dir" and before["memories/m-0001.md"]["sha256"] == (
        S.sha256_file(target)
    ), before

    # content (mtime restored, so only the hash tells)
    stamp = before["memories/m-0001.md"]["mtime_ns"]
    target.write_text("after\n", encoding="utf-8")
    os.utime(target, ns=(stamp, stamp))
    diff = S.fingerprint_diff(before, S.fingerprint(root))
    assert diff["modified"] == ["memories/m-0001.md"] and not diff["added"], diff

    # mode only
    now = S.fingerprint(root)
    target.chmod(0o600)
    diff = S.fingerprint_diff(now, S.fingerprint(root))
    assert diff["modified"] == ["memories/m-0001.md"], diff
    target.chmod(0o644)

    # a new file, a new directory, a removed file -- and the root's own mtime moves
    now = S.fingerprint(root)
    (root / "memories" / "m-0002.md").write_text("x", encoding="utf-8")
    (root / ".hooks").mkdir()
    diff = S.fingerprint_diff(now, S.fingerprint(root))
    assert diff["added"] == [".hooks", "memories/m-0002.md"], diff
    now = S.fingerprint(root)
    (root / "memories" / "m-0002.md").unlink()
    diff = S.fingerprint_diff(now, S.fingerprint(root))
    assert diff["removed"] == ["memories/m-0002.md"], diff

    # a lock file created and deleted again between the two snapshots: the
    # root directory's mtime is the only witness.  The root's mtime is first set
    # one hour back: Linux stamps files from a coarse (jiffy) clock, so the root's
    # last change and a lock written right after the snapshot can share one mtime_ns.
    # Without this step two separate experiments in the 0.8.2 Linux CI-simulation container
    # measured 4 red in 5 lone reruns (r2 I-5 acceptance) and 6 red in 12 runs (C-2 fix);
    # see README.  The real tests start a product process between snapshots (far > a tick).
    stale = time.time_ns() - 3600 * 10**9
    os.utime(root, ns=(stale, stale))
    time0 = S.fingerprint(root)["."]["mtime_ns"]
    assert time0 == stale, (time0, stale)
    lock = root / ".memfw.lock"
    lock.write_text("", encoding="utf-8")
    lock.unlink()
    assert S.fingerprint(root)["."]["mtime_ns"] != time0, "root mtime did not move"

    # a symlink is listed with its target and never followed
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("x", encoding="utf-8")
    (root / "link").symlink_to(outside, target_is_directory=True)
    with_link = S.fingerprint(root)
    assert with_link["link"]["type"] == "symlink", with_link["link"]
    assert with_link["link"]["target"] == str(outside), with_link["link"]
    assert "link/secret.md" not in with_link, "the symlink was followed"
    (outside / "another.md").write_text("y", encoding="utf-8")
    S.assert_fingerprint_unchanged(with_link, S.fingerprint(root), "vault with a link")
    (outside / "another.md").unlink()
    (root / "link").unlink()

    # a directory whose contents cannot be listed is flagged, not skipped
    locked = root / "locked"
    (locked / "inner").mkdir(parents=True)
    (locked / "inner" / "m-0009.md").write_text("hidden\n", encoding="utf-8")
    locked.chmod(0)
    try:
        entry = S.fingerprint(root)["locked"]
        assert entry["type"] == "dir" and entry.get("unreadable") is True, entry
        assert "locked/inner" not in S.fingerprint(root), "an unreadable directory was listed"
    finally:
        locked.chmod(0o700)

    # an unreadable file (mode 0000) keeps size, mtime and mode; no content hash
    secret = root / "settings.json"
    secret.write_text("{}", encoding="utf-8")
    secret.chmod(0)
    entry = S.fingerprint(secret)["."]
    assert entry["type"] == "file" and entry["sha256"] is None and entry["mode"] == "0000", entry
    S.assert_fingerprint_unchanged(S.fingerprint(secret), S.fingerprint(secret), "unreadable")


# ---------------------------------------------------------------------------
# The comparison rule of the golden
# ---------------------------------------------------------------------------


def test_comparison_rule_touches_only_the_volatile_values() -> None:
    """``normalize_rpc_line`` replaces the request id and ``generated_at`` stamps."""
    line = (
        '{"jsonrpc": "2.0", "id": 7, "result": {"content": [{"type": "text", "text": '
        '"{\\"v\\": 2, \\"generated_at\\": \\"2026-12-03T11:16:13.380355+00:00\\", '
        '\\"id\\": \\"m-0001\\", \\"note\\": \\"generated_at is a key\\"}"}]}}'
    )
    out = S.normalize_rpc_line(line)
    assert out.startswith('{"jsonrpc": "2.0", "id": <ID>, "result"'), out[:60]
    assert '\\"generated_at\\": \\"<TS>\\"' in out, out
    assert '\\"id\\": \\"m-0001\\"' in out, "a nested entry id must not be touched"
    assert '\\"note\\": \\"generated_at is a key\\"' in out
    plain = '{"jsonrpc": "2.0", "id": 3, "result": {"generated_at": "2026-12-03T11:16:13Z"}}'
    assert S.normalize_rpc_line(plain) == (
        '{"jsonrpc": "2.0", "id": <ID>, "result": {"generated_at": "<TS>"}}'
    )
    assert S.normalize_rpc_line('{"jsonrpc": "2.0", "id": 2, "result": {}}') == (
        '{"jsonrpc": "2.0", "id": <ID>, "result": {}}'
    )


# ---------------------------------------------------------------------------
# Shell-level parsing of a printed hook command
# ---------------------------------------------------------------------------


def test_shell_words_apply_shell_rules() -> None:
    assert S.shell_words("memfw hook session-start --root '/tmp/synthetic vault'")[-1] == (
        "/tmp/synthetic vault"
    )
    assert S.shell_value('memfw hook closing --root "/tmp/synthetic $v" --agent x', "--root") == (
        "/tmp/synthetic "  # a real shell expands $v inside double quotes: this is the trap
    )
    assert S.shell_value("memfw hook closing --root '/tmp/synthetic $v'", "--root") == (
        "/tmp/synthetic $v"
    )
    assert S.shell_value("memfw hook closing --root=/tmp/synthetic\\ vault", "--root") == (
        "/tmp/synthetic vault"
    )


# ---------------------------------------------------------------------------
# The synthetic vault builder's premise
# ---------------------------------------------------------------------------


def test_synthetic_anchors_are_returned_by_the_core_slot(harness: Any) -> None:
    """The vault builder's premise: the two shared anchors come back from ``core``.

    ``memory_context`` v2 with ``policy: strict`` is the call the hook makes;
    whatever the baseline answers here is what the hook scenarios expect to
    see rendered under ``## core``.
    """
    import anh_cases as C

    vault = harness.vault(C.orchid_and_basalt())
    server = harness.server(vault)
    payload = S.assert_tool_ok(server.call("memory_context", {"v": 2, "policy": "strict"}))
    assert isinstance(payload, dict) and payload.get("v") == 2, payload
    core = [slot for slot in payload["slots"] if slot["name"] == "core"]
    assert len(core) == 1, payload["slots"]
    ids = [entry["id"] for entry in core[0]["entries"]]
    assert ids == ["m-0001", "m-0002"], f"core slot entries: {ids}"
    texts = [entry["text"] for entry in core[0]["entries"]]
    assert texts == [C.BODY_ORCHID, C.BODY_BASALT], texts


# ---------------------------------------------------------------------------
# The closing double's failure path
# ---------------------------------------------------------------------------


def test_closing_double_reports_and_never_breaks_the_process(tmp_path: Path) -> None:
    """With the double switched on the process still runs and a report is written.

    Whether the double can install itself depends on the commit (the registry
    it wraps arrives with ``extend-memory-context``); what must hold everywhere
    is that the product process is not broken and that the report says which.
    """
    home = tmp_path / "home"
    home.mkdir()
    directory = S.write_sitecustomize(tmp_path / "sc", closing_double=True)
    report = tmp_path / "closing-double.json"
    proc = S.run(
        [_python(), "-c", "print('done')"],
        home=home,
        extra_env=S.closing_double_env(report),
        pythonpath=[directory, S.SUITE_DIR],
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "done", proc.explain()
    written = S.closing_double_report(report)
    assert isinstance(written.get("installed"), bool), written
    if written["installed"] is False:
        assert written.get("error"), written
    # the same sitecustomize with the switch off writes nothing and runs the same
    quiet = tmp_path / "quiet.json"
    plain = S.run(
        [_python(), "-c", "print('done')"], home=home, pythonpath=[directory, S.SUITE_DIR]
    )
    assert plain.returncode == 0 and plain.stdout.strip() == "done", plain.explain()
    assert not quiet.exists()


def test_closing_double_counts_what_it_tags(tmp_path: Path) -> None:
    """The probe's bookkeeping, on a stand-in generator (no product involved)."""
    import anh_doubles as D

    class StandIn:
        def generate(self, session_ref):
            return {"suggestions": [{"kind": "fact"}, {"kind": "decision"}]}

        def applies(self, session_ref):
            return True

    probe = D.ClosingProbe(StandIn())
    assert probe.applies("s-1") is True and probe.calls == ["applies"]
    tagged = probe.generate("s-1")
    assert tagged["suggestions"] == [
        {"kind": "fact", "node_id": D.EXTRA_VALUE},
        {"kind": "decision", "node_id": D.EXTRA_VALUE},
    ], tagged
    report = probe.report()
    assert report["tagged_count"] == 2 and report["calls"] == ["applies", "generate"], report
    assert report["unexpected_types"] == [] and report["errors"] == []

    class Objects:
        def generate(self, session_ref):
            return [object(), 5]

    blind = D.ClosingProbe(Objects())
    blind.generate("s-1")
    report = blind.report()
    assert report["tagged_count"] == 0 and [u["type"] for u in report["unexpected_types"]] == [
        "object",
        "int",
    ], report
    try:
        S.assert_double_exercised({"installed": True, **report})
    except AssertionError as exc:
        assert "could not add its extra key" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("assert_double_exercised accepted untagged objects")
    try:
        S.assert_double_exercised({"installed": True, "tagged_count": 0, "calls": []})
    except AssertionError as exc:
        assert "tagged no suggestion" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("assert_double_exercised accepted an unused probe")
    S.assert_double_exercised({"installed": True, "tagged_count": 1, "unexpected_types": []})


def test_closing_probe_rewrites_hints_only_when_asked() -> None:
    """The hint rewrite of the probe: off by default, on with ``hint_text``; other fields stay.

    ``kind`` / ``tool`` / ``evidence`` and the generator's own dicts are left alone,
    and the report says whether the mode was on and how many hints it rewrote.
    """
    import anh_doubles as D

    original = [
        {"kind": "fact", "hint": "synthetic hint one", "evidence": [], "tool": "memory_remember"},
        {
            "kind": "decision",
            "hint": "synthetic hint two",
            "evidence": ["mem:m-0001"],
            "tool": "memory_remember",
        },
    ]

    class StandIn:
        def generate(self, session_ref):
            return {"suggestions": original}

        def applies(self, session_ref):
            return True

    # off (the default): the hints are the generator's, nothing counts as rewritten
    quiet = D.ClosingProbe(StandIn())
    out = quiet.generate("s-1")
    assert out["suggestions"] == [
        {**suggestion, "node_id": D.EXTRA_VALUE} for suggestion in original
    ], out
    report = quiet.report()
    assert report["hint_mode"] is False and report["hint_rewritten_count"] == 0, report
    assert report["tagged_count"] == 2, report

    # on: every tagged suggestion's hint is the text; kind / tool / evidence are not touched
    text = "synthetic <!-- memfw:end --> hint"
    rewriting = D.ClosingProbe(StandIn(), hint_text=text)
    out = rewriting.generate("s-1")
    assert out["suggestions"] == [
        {**suggestion, "node_id": D.EXTRA_VALUE, "hint": text} for suggestion in original
    ], out
    report = rewriting.report()
    assert report["hint_mode"] is True, report
    assert report["hint_rewritten_count"] == 2 == report["tagged_count"], report
    assert report["tagged_suggestions"] == [
        {"kind": "fact", "tool": "memory_remember"},
        {"kind": "decision", "tool": "memory_remember"},
    ], report
    # the generator's own dicts were copied, not edited; an empty text is "not asked"
    assert [suggestion["hint"] for suggestion in original] == [
        "synthetic hint one",
        "synthetic hint two",
    ]
    assert D.ClosingProbe(StandIn(), hint_text="").report()["hint_mode"] is False


def test_closing_probe_counts_an_outer_mapping_as_one_suggestion() -> None:
    """A mapping the generator returns that is no suggestion is tagged like one.

    The probe cannot tell a suggestion from any other mapping, so
    ``assert_double_exercised`` alone vouches for a run in which only such a
    mapping was tagged; what tells the two apart is the comparison the closing
    test makes with the rendered suggestions: here ``tagged_suggestions`` is
    ``kind: None, tool: None`` and unequal to the three rendered (kind, tool).
    """
    import anh_doubles as D

    class Outer:
        def generate(self, session_ref):
            return {"cited_ids": [], "cited_basis": "unavailable"}

        def applies(self, session_ref):
            return True

    probe = D.ClosingProbe(Outer())
    assert probe.applies("s-1") is True
    tagged = probe.generate("s-1")
    assert tagged == {
        "cited_ids": [],
        "cited_basis": "unavailable",
        "node_id": D.EXTRA_VALUE,
    }, tagged
    report = {"installed": True, **probe.report()}
    assert report["tagged_count"] == 1, report
    assert report["tagged_suggestions"] == [{"kind": None, "tool": None}], report
    assert report["unexpected_types"] == [] and report["errors"] == [], report
    # the "was it exercised" precondition alone lets this pass ...
    S.assert_double_exercised(report)
    # ... the closing test's comparison with the rendered suggestions does not
    rendered = [
        {"kind": kind, "tool": tool}
        for kind, tool in (
            ("fact", "memory_remember"),
            ("experience", "memory_remember"),
            ("decision", "memory_remember"),
        )
    ]
    assert report["tagged_suggestions"] != rendered, report["tagged_suggestions"]


def test_closing_double_exit_report_comes_from_the_atexit_rewrite(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Without the ``atexit`` rewrite the report has no ``exit_report``: zero counts
    then say nothing.  The registry is a pair of fake modules (the defining one and
    one that bound the same object), so no ``memfw.*`` is imported; ``atexit.register``
    is replaced inside the double's namespace, so nothing stays registered in the
    test process.
    """
    import anh_doubles as D

    class StandIn:
        def generate(self, session_ref):
            return {"suggestions": [{"kind": "fact", "tool": "memory_remember"}]}

        def applies(self, session_ref):
            return True

    callbacks = getattr(atexit, "_ncallbacks", None)
    callbacks_before = callbacks() if callbacks is not None else None
    registry = MappingProxyType({"free": StandIn()})
    defining, reexporting = ModuleType("_anh_fake_writeback"), ModuleType("_anh_fake_context")
    setattr(defining, D.REGISTRY_NAME, registry)
    setattr(reexporting, D.REGISTRY_NAME, registry)
    monkeypatch.setitem(sys.modules, defining.__name__, defining)
    monkeypatch.setitem(sys.modules, reexporting.__name__, reexporting)
    monkeypatch.setattr(D, "REGISTRY_MODULE", defining.__name__)
    monkeypatch.setenv(D.HINT_ENV, "synthetic <!-- memfw:end --> hint")
    registered: list[Any] = []
    monkeypatch.setattr(D, "atexit", SimpleNamespace(register=registered.append))

    # installed, the process still running: what is on disk is the install-time report
    # (read back from disk: the object the install returns is the live report)
    report_path = tmp_path / "closing-double.json"
    D.install_closing_probe(str(report_path))
    written = S.closing_double_report(report_path)
    assert written["installed"] is True, written
    assert written["rebound_modules"] == [reexporting.__name__, defining.__name__], written
    assert written["registry_type"] == "mappingproxy" and written["generators"] == ["free"], written
    # the hint switch is read where the product process would have it: at install time
    assert written["hint_mode"] is True, written
    assert "exit_report" not in written, written
    assert written["tagged_count"] == 0 and written["hint_rewritten_count"] == 0, written
    assert len(registered) == 1, registered

    # a suggestion goes through the probe, by way of the re-bound module
    probe = reexporting.WRITEBACK_GENERATORS["free"]
    assert isinstance(probe, D.ClosingProbe)
    out = probe.generate("s-1")
    assert out["suggestions"] == [
        {
            "kind": "fact",
            "tool": "memory_remember",
            "node_id": D.EXTRA_VALUE,
            "hint": "synthetic <!-- memfw:end --> hint",
        }
    ], out
    # the counts reach the file only through the callback an exiting process runs
    assert S.closing_double_report(report_path) == written
    registered[0]()
    final = S.closing_double_report(report_path)
    assert final["exit_report"] is True, final
    assert final["tagged_count"] == 1 and final["hint_rewritten_count"] == 1, final
    assert final["tagged_suggestions"] == [{"kind": "fact", "tool": "memory_remember"}], final
    assert final["calls"] == ["generate"] and final["errors"] == [], final
    # the closing test's first precondition: red on the install-time report, green on this one
    assert written.get("exit_report") is not True
    S.assert_double_exercised(final)
    # nothing stayed registered in the test process
    if callbacks is not None:
        assert callbacks() == callbacks_before, "the test process kept an atexit callback"


# ---------------------------------------------------------------------------
# Interpreter warnings and the bytecode warm-up
# ---------------------------------------------------------------------------


def test_interpreter_syntax_warnings_come_from_a_cold_bytecode_cache(tmp_path: Path) -> None:
    """The hazard the warm-up exists for, shown on a private bytecode cache.

    With an empty ``PYTHONPYCACHEPREFIX`` a Python >= 3.12 interpreter prints
    ``SyntaxWarning`` lines (invalid escape sequences shipped by a third-party
    package) the first time it compiles them; after ``compileall`` on the
    same cache the very same command is silent.  On 3.11 nothing is printed
    either way.
    """
    home = tmp_path / "home"
    home.mkdir()
    prefix = tmp_path / "pycache"
    cold = S.cli(
        "--version", home=home, extra_env={"PYTHONPYCACHEPREFIX": str(prefix)}, cwd=tmp_path
    )
    assert cold.returncode == 0 and cold.stdout.strip(), cold.explain()
    cold_is_silent = False
    if sys.version_info >= (3, 12):
        # 0.8.2 integration (audit int082a M-3): since 0.8.1 `memfw --version` no
        # longer imports the package that ships the invalid escapes (jieba), so a
        # cold cache may print nothing at all; the hazard is then absent and the
        # test skips, but only after the warm run below is checked. Any other
        # stderr output still has to be the interpreter's SyntaxWarning.
        cold_is_silent = cold.stderr == ""
    if sys.version_info >= (3, 12) and not cold_is_silent:
        assert "SyntaxWarning" in cold.stderr, (
            "expected the interpreter's SyntaxWarning on a cold cache:\n" + cold.explain()
        )
        # 3.11 prints `File "<path>", line N`; 3.12+ prints `<path>:N: SyntaxWarning`.
        warned_packages = sorted(
            {Path(match).parent.parent for match in re.findall(r"([^\s:]+\.py)", cold.stderr)}
        )
        assert warned_packages, cold.stderr[:500]
        # rev9 (read-only audit): the interpreter gets the suite's clean environment (an
        # isolated HOME, no proxy, token or switch of the runner), plus the private cache.
        subprocess.run(
            [str(_python()), "-m", "compileall", "-q", *(str(p) for p in warned_packages)],
            check=False,
            capture_output=True,
            timeout=600,
            env=S.clean_env(home=home, extra={"PYTHONPYCACHEPREFIX": str(prefix)}),
            cwd=str(tmp_path),
        )
    else:
        assert cold.stderr == "", cold.explain()
    warm = S.cli(
        "--version", home=home, extra_env={"PYTHONPYCACHEPREFIX": str(prefix)}, cwd=tmp_path
    )
    assert warm.returncode == 0, warm.explain()
    assert warm.stderr == "", f"still warning after compileall:\n{warm.explain()}"
    if cold_is_silent:
        pytest.skip(
            "cold `memfw --version` printed nothing: this build compiles no "
            "warning-emitting third-party package (warm run checked)"
        )


def test_session_warm_up_leaves_no_interpreter_warning(harness: Any) -> None:
    """After the session's warm-up (run by the template fixture) ``memfw`` is silent."""
    assert harness.template.exists(), "the template (and with it the warm-up) did not run"
    proc = harness.run("--version")
    assert proc.returncode == 0, proc.explain()
    assert proc.stderr == "", f"interpreter or product warnings on stderr:\n{proc.explain()}"
    assert proc.stdout.strip(), proc.explain()


# ---------------------------------------------------------------------------
# The help text
# ---------------------------------------------------------------------------


def test_help_text_is_stable_and_path_free(harness: Any) -> None:
    """Two ``memfw --help`` runs in the harness agree byte for byte."""
    first, second = harness.run("--help"), harness.run("--help")
    for proc in (first, second):
        assert proc.returncode == 0 and proc.stderr == "", proc.explain()
    assert first.stdout == second.stdout and first.stdout
    assert "/Users/" not in first.stdout and str(harness.home) not in first.stdout


#: An invented help text with the shape of the real one (``│ ... │`` command rows).
#: The real text is the golden's business; this self-check needs only the shape.
SYNTHETIC_HELP = (
    "\n".join(
        [
            " Usage: synthetic [OPTIONS] COMMAND [ARGS]...",
            "",
            "╭─ Commands ────────────────────────────────────────╮",
            "│ alpha      Synthetic command one                    │",
            "│ beta       Synthetic command two                    │",
            "╰─────────────────────────────────────────────────────╯",
        ]
    )
    + "\n"
)
#: The one row the closed state permits the help text to gain (spec: 子命令列表里多出一行 `hook`).
HOOK_COMMAND_ROW = (
    "│ hook                  Run and configure native agent hooks                   │"
)
EXTRA_ROW = "│ extra                 Something else                                   │"
HOOKS_ROW = "│ hooks                 Something else                                   │"
CHANGED_ROW = "│ alpha      Synthetic command one, changed             │"


def _help_with(text: str, index: int, *rows: str) -> str:
    """``text`` with ``rows`` inserted before its line ``index``."""
    lines = text.split("\n")
    lines[index:index] = list(rows)
    return "\n".join(lines)


def _help_without(text: str, index: int) -> str:
    """``text`` without its line ``index``."""
    lines = text.split("\n")
    del lines[index]
    return "\n".join(lines)


def test_help_rule_admits_only_one_inserted_hook_row() -> None:
    """``help_text_changes`` lists the non-equal opcodes; only one inserted ``hook`` row is
    allowed.  ``anh_record_golden.py --check`` and ``test_help_text_gains_exactly_one_line``
    share these two functions, so their reading of "exactly one line more" is pinned here
    on an invented text.
    """
    rows = SYNTHETIC_HELP.split("\n")[:-1]
    # equal texts: no change -- and "no change" is not "gained one line"
    same = S.help_text_changes(SYNTHETIC_HELP, SYNTHETIC_HELP)
    assert same == []
    assert S.help_difference_is_allowed(same) is False
    assert S.help_difference_is_allowed([]) is False
    # the hook row inserted before any line of the text (first, between, last): one
    # ``insert`` opcode that carries exactly that row
    for index in range(len(rows) + 1):
        changes = S.help_text_changes(
            SYNTHETIC_HELP, _help_with(SYNTHETIC_HELP, index, HOOK_COMMAND_ROW)
        )
        assert changes == [("insert", [], [HOOK_COMMAND_ROW])], (index, changes)
        assert S.help_difference_is_allowed(changes) is True, (index, changes)
    # every other difference is refused
    refused = {
        "two rows at once": _help_with(SYNTHETIC_HELP, 3, HOOK_COMMAND_ROW, HOOK_COMMAND_ROW),
        "the hook row and another row": _help_with(SYNTHETIC_HELP, 3, HOOK_COMMAND_ROW, EXTRA_ROW),
        "the hook row at two places": _help_with(
            _help_with(SYNTHETIC_HELP, 1, HOOK_COMMAND_ROW), 5, HOOK_COMMAND_ROW
        ),
        "another row": _help_with(SYNTHETIC_HELP, 3, EXTRA_ROW),
        "a row removed": _help_without(SYNTHETIC_HELP, 3),
        "a row changed": _help_with(_help_without(SYNTHETIC_HELP, 3), 3, CHANGED_ROW),
        "hooks, not hook": _help_with(SYNTHETIC_HELP, 3, HOOKS_ROW),
        "the bare word": _help_with(SYNTHETIC_HELP, 3, "│ hook"),
    }
    for label, current in refused.items():
        changes = S.help_text_changes(SYNTHETIC_HELP, current)
        assert changes, label  # there is a difference to judge at all ...
        assert S.help_difference_is_allowed(changes) is False, (label, changes)
    # the opcodes carry what was removed / changed / inserted, old lines then new lines
    assert S.help_text_changes(SYNTHETIC_HELP, refused["a row removed"]) == [
        ("delete", [rows[3]], [])
    ]
    assert S.help_text_changes(SYNTHETIC_HELP, refused["a row changed"]) == [
        ("replace", [rows[3]], [CHANGED_ROW])
    ]
    assert S.help_text_changes(SYNTHETIC_HELP, refused["two rows at once"]) == [
        ("insert", [], [HOOK_COMMAND_ROW, HOOK_COMMAND_ROW])
    ]
    # ``HOOK_ROW`` wants one whitespace after ``hook``: ``│ hook`` with the end of the line
    # right after the word is no command row (the row as the product prints it passes)
    assert S.HOOK_ROW.match("│ hook") is None
    assert S.HOOK_ROW.match(HOOK_COMMAND_ROW) is not None


def _options_panel(*rows: str) -> str:
    """An invented help text: one typer ``Options`` panel (80 columns) and one command panel."""
    return (
        "\n".join(
            [
                " Usage: synthetic [OPTIONS] COMMAND [ARGS]...",
                "",
                "╭─ Options " + "─" * 68 + "╮",
                *(f"│ {row:<76} │" for row in rows),
                "╰" + "─" * 78 + "╯",
                "╭─ Commands " + "─" * 67 + "╮",
                f"│ {'alpha      Synthetic command one':<76} │",
                "╰" + "─" * 78 + "╯",
            ]
        )
        + "\n"
    )


#: The same invented options as typer 0.27.3 (the lock) and typer 0.29 (unpinned, as on
#: CI) render them: 0.29 adds a ``<bool>`` metavar to flags and re-wraps the descriptions.
OPTIONS_TYPER_027 = _options_panel(
    "--seed          <str>  Inject a synthetic seed",
    "--quiet                Print nothing at all and leave the",
    "                       terminal alone.",
    "--help                 Show this message and exit.",
)
OPTIONS_TYPER_029 = _options_panel(
    "--seed          <str>   Inject a synthetic seed",
    "--quiet         <bool>  Print nothing at all and leave",
    "                        the terminal alone.",
    "--help          <bool>  Show this message and exit.",
)


def test_help_rule_ignores_only_the_typer_layout_of_the_options_panel() -> None:
    """``canonical_help`` (inside ``help_text_changes``) makes the two typer renderings of
    the ``Options`` panel equal, and still sees every change of an option's words.
    """
    assert S.canonical_help(SYNTHETIC_HELP) == SYNTHETIC_HELP  # no Options panel: untouched
    assert S.help_text_changes(OPTIONS_TYPER_027, OPTIONS_TYPER_029) == []
    # the hook row in a command panel is still exactly one inserted physical line
    index = OPTIONS_TYPER_029.split("\n").index(f"│ {'alpha      Synthetic command one':<76} │")
    with_hook = _help_with(OPTIONS_TYPER_029, index, HOOK_COMMAND_ROW)
    changes = S.help_text_changes(OPTIONS_TYPER_027, with_hook)
    assert changes == [("insert", [], [HOOK_COMMAND_ROW])], changes
    assert S.help_difference_is_allowed(changes) is True
    # any change of the options' words is still a refused difference
    refused = {
        "an option added": OPTIONS_TYPER_029.replace(
            "│ --help ", "│ --extra         <str>   Something else" + " " * 37 + "│\n│ --help ", 1
        ),
        "an option removed": _help_without(OPTIONS_TYPER_029, 3),
        "a metavar changed": OPTIONS_TYPER_029.replace("<str>   Inject", "<int>   Inject", 1),
        "a flag got a value": OPTIONS_TYPER_029.replace("<bool>  Print", "<str>   Print", 1),
        "a wrapped word changed": OPTIONS_TYPER_029.replace("the terminal alone.", "the terminal open. "),
        "an option renamed": OPTIONS_TYPER_029.replace("│ --quiet ", "│ --silent", 1),
    }
    for label, current in refused.items():
        assert current != OPTIONS_TYPER_029, f"test bug: {label} changed nothing"
        changes = S.help_text_changes(OPTIONS_TYPER_027, _help_with(current, index, HOOK_COMMAND_ROW))
        assert changes, label
        assert S.help_difference_is_allowed(changes) is False, (label, changes)
    # outside the Options panel the comparison stays byte for byte: a command row that
    # typer re-wraps is a difference
    rewrapped = OPTIONS_TYPER_029.replace(
        f"│ {'alpha      Synthetic command one':<76} │",
        f"│ {'alpha      Synthetic command':<76} │\n│ {'           one':<76} │",
    )
    changes = S.help_text_changes(OPTIONS_TYPER_027, _help_with(rewrapped, index, HOOK_COMMAND_ROW))
    assert S.help_difference_is_allowed(changes) is False, changes


# ---------------------------------------------------------------------------
# Regression guards that hold on the baseline
# ---------------------------------------------------------------------------


def test_malformed_hook_invocations_print_no_traceback(harness: Any) -> None:
    """``memfw hook`` without a sub-command or with an unknown one: no stack trace.

    These two calls are not runtime commands of the spec (which fixes exit
    code 0 for the three it names), so no exit code is asserted -- only that
    typer's usage error is printed without a Python traceback.  True on the
    baseline and on a delivery alike.
    """
    for argv in (["no-such-command"], []):
        proc = harness.run("hook", *argv)
        text = proc.stdout + proc.stderr
        assert "Traceback" not in text, (
            f"argv={argv!r}: a stack trace reached the output:\n{proc.explain()}"
        )


def test_small_helper_contracts() -> None:
    """The session-reference rule, the ISO-8601 check and the queue file name."""
    assert S.is_valid_session_ref("synthetic-session-1")
    assert not S.is_valid_session_ref("a b") and not S.is_valid_session_ref("") and (
        not S.is_valid_session_ref("s" * 201)
    )
    assert S.is_iso8601_with_zone("2026-01-01T00:00:00Z")
    assert S.is_iso8601_with_zone("2026-01-01T00:00:00.5+00:00")
    assert not S.is_iso8601_with_zone("2026-01-01T00:00:00")
    assert S.ingest_request_name("test-agent", "synthetic-session-2") == (
        hashlib.sha256(b"test-agent\0synthetic-session-2").hexdigest()[:16] + ".json"
    )
    assert S.degraded_stderr("timeout") == "memfw-hook: degraded timeout"
