"""Round-10 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

Written from the planner rulings 「依据复审 #9 … 2026-12-09」 and 「r10 交付
（ec04ca80）后的裁定」 in ``planner-rulings-conv-trunc-audit5-20261207.md`` and
the triggers / outward behaviour of audit #9
(``claude-082-audit-convtrunc-r9.review.md``), black box and offline:

1. I16: an ``options`` or ``conversations`` mapping anchored in place and
   referenced from anywhere else (alias or merge) -> a money key written
   directly in it is ``bad_option``, no request.  An anchor nothing
   references stays the direct spelling (control).
2. I17: ``vault.yaml`` is read through the 1 MiB snapshot reader (a 4 MB
   worst case is refused before parsing); alias expansion is also capped by
   unfolded scalar bytes (8 MiB) with ``bad_option:
   yaml_alias_expansion_limit``; ``memfw budget configure --dry-run`` stays
   bounded.  Each worst case runs in its own child under a watchdog: peak
   RSS < 1 GiB and wall clock < 30 s (generous on purpose -- audit #9
   measured 12 GB / 4 GB of output on r9).
3. M23: the non-specific tag ``!`` on a money key is ``bad_option``.
   M24: a write-back scans only the money keys; the literal ``bad-float`` on
   any other key is written back unchanged.
4. MCP: a refused ``vault.yaml`` answers with the v0.8.1 ``config_error``
   envelope byte for byte (golden ``golden_r10_v081.py`` captured on
   ``c2dfd5b3`` by ``capture_golden_r10.py``); the reply carries no fragment
   of the file; the server stays up.
5. M25 (two reads): a ``017`` merged in must not be accepted as 15 when
   ``vault.yaml`` is replaced between two reads of one conversation read.
   Built black box by interposing on the process's file-open calls (no
   product code patched): every logical access to ``vault.yaml`` after the
   first one first swaps the file for a version without money keys.

While frozen on r9 ``48d2cb64`` the nodes red there carry
``xfail(strict=True, raises=AssertionError)`` (set ``R9_RED``); the markers
are removed for r10 ``c163c2df``.  Everything is synthetic; the only sockets
go to a loopback stand-in.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import pathlib
import select
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import golden_r9_v081
import pytest
from test_conv_truncation_r4 import (  # noqa: F401 -- fixtures are used by name
    RawEndpoint,
    endpoints,
)
from test_conv_truncation_r6 import _require, run_from_disk
from test_conv_truncation_r7 import _assert_refused_bad_option, _write
from test_conv_truncation_r9 import (
    _BACKEND,
    _HEADER,
    MONEY_KEYS,
    SENTINEL,
    _block,
    _new_run,
    _non_money,
    _vault_from,
    _write_back,
    _write_route,
    route_text,
)

try:  # captured on v0.8.1; absent only while capture_golden_r10.py runs there
    import golden_r10_v081 as golden
except ImportError:  # pragma: no cover
    golden = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# I16: options / conversations anchored in place and referenced elsewhere
# ---------------------------------------------------------------------------

#: Spelling of the key under test -> (price spelling, limit spelling).
I16_KINDS: dict[str, tuple[str, str]] = {
    "octal-017": ("017", "017"),
    "underscore-1_000": ("1_000", "1_000"),
    "quoted": ("'0.28'", "'10'"),
    "float": ("0.28", "10.5"),
    "int": ("3", "10"),
}

#: The money keys not under test: plain decimal text, sent when direct.
_DIRECT = {"price_in_per_mtok": "0.28", "price_out_per_mtok": "0.42", "max_run_cost_usd": "10"}


def anchored_in_place_text(container: str, ref: str | None, url: str, money: dict[str, str]) -> str:
    """``vault.yaml`` whose ``conversations`` (or its ``options``) mapping is
    written in place with an anchor; ``ref`` adds a reference to that anchor
    elsewhere (``alias``: ``x-copy: *a``; ``merge``: ``x-copy: {<<: *a}``;
    ``None``: no reference)."""
    opts = _non_money(url) + [f"{key}: {money[key]}" for key in MONEY_KEYS]
    if container == "options":
        body = "conversations:\n" + _block(list(_BACKEND), 2) + "  options: &a\n" + _block(opts, 4)
    elif container == "conversations":
        body = "conversations: &a\n" + _block(list(_BACKEND), 2) + "  options:\n" + _block(opts, 4)
    else:
        raise AssertionError(container)
    tail = {None: "", "alias": "x-copy: *a\n", "merge": "x-copy:\n  <<: *a\n"}[ref]
    return _HEADER + body + tail


I16_CASES = [
    pytest.param(container, ref, key, kind, id=f"{container}-{ref}-{key}-{kind}")
    for container in ("options", "conversations")
    for ref in ("alias", "merge")
    for key in MONEY_KEYS
    for kind in I16_KINDS
]


@pytest.mark.parametrize(("container", "ref", "key", "kind"), I16_CASES)
def test_money_in_an_anchored_and_referenced_container_is_bad_option(
    container: str,
    ref: str,
    key: str,
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """I16 (裁定 #9-1, r8 behaviour restored): ``options: &a`` (or
    ``conversations: &a``) written in place and referenced from another key
    by an alias or a merge; the money key under test is written directly in
    that mapping.  Two passes from disk, each ``unavailable:bad_option``, no
    request, nothing spent.  Audit #9: r9 ``48d2cb64`` sent ``017`` (as 17),
    ``1_000``, ``'0.28'``, ``0.28`` through this shape."""
    price, limit = I16_KINDS[kind]
    money = {**_DIRECT, key: limit if key == "max_run_cost_usd" else price}
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    loaded = _write_route(setup, anchored_in_place_text(container, ref, endpoint.url, money))
    _require(key in loaded and loaded.get("base_url") == endpoint.url, loaded)
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


@pytest.mark.parametrize("container", ["options", "conversations"])
def test_anchor_in_place_that_nothing_references_is_sent_control(
    container: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """Control for I16 (r9 验收裁定 3, CHANGELOG): the same mapping anchored in
    place but never referenced keeps the direct spelling -- sent."""
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    loaded = _write_route(setup, anchored_in_place_text(container, None, endpoint.url, _DIRECT))
    _require(loaded.get("price_out_per_mtok") == 0.42, loaded)
    report = run_from_disk(setup)
    assert report.errors == {}, report
    assert len(endpoint.requests) >= 1, report


# ---------------------------------------------------------------------------
# M23: the non-specific tag '!' on a money key
# ---------------------------------------------------------------------------

M23_CASES = [
    pytest.param(key, spelled, id=f"{key}-{name}")
    for key in MONEY_KEYS
    for name, spelled in (("plain", "plain"), ("quoted", "quoted"))
]


@pytest.mark.parametrize(("key", "spelled"), M23_CASES)
def test_non_specific_tag_on_money_is_bad_option(
    key: str,
    spelled: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoints: Callable[..., RawEndpoint],
) -> None:
    """M23 (裁定 #9-4): ``price_in_per_mtok: ! 0.28`` -- the non-specific
    tag is an explicit tag; written directly on a money key it is
    ``bad_option``, no request, twice.  (r9 sent it.)"""
    value = {"price_in_per_mtok": "0.28", "price_out_per_mtok": "0.42", "max_run_cost_usd": "10"}
    literal = value[key] if spelled == "plain" else f"'{value[key]}'"
    money = {**_DIRECT, key: f"! {literal}"}
    setup, endpoint = _new_run(tmp_path, monkeypatch, endpoints)
    loaded = _write_route(setup, route_text("direct", endpoint.url, money))
    _require(str(loaded.get(key)) == value[key], loaded)
    for _pass in range(2):
        report = run_from_disk(setup)
        _assert_refused_bad_option(report, endpoint, setup)


# ---------------------------------------------------------------------------
# M24: the write-back scans only the money keys
# ---------------------------------------------------------------------------

M24_PLACES = {
    "root-key": ("x-note: bad-float\n", "x-note: bad-float"),
    "nested-list": ("x-notes:\n  a:\n  - bad-float\n", "- bad-float"),
}


@pytest.mark.parametrize(
    ("place", "path"),
    [pytest.param(p, w, id=f"{p}-{w}") for p in M24_PLACES for w in golden_r9_v081.WRITE_PATHS],
)
def test_bad_float_text_on_another_key_is_written_back(
    place: str, path: str, tmp_path: Path
) -> None:
    """M24 (裁定 #9-4): the literal ``bad-float`` on a key that is not one of
    the three money keys does not block ``memfw privacy new-default
    shared``, ``memfw budget configure --apply`` or the first ``vault_id``:
    the write succeeds and keeps that text; the money keeps its values.
    (r9 refused all three with ``bad_option: sentinel_value``.)"""
    from memfw.core.repository import Repository

    extra, kept = M24_PLACES[place]
    text = golden_r9_v081.I15_INPUTS["merge-defaults"]
    vault = _vault_from(tmp_path, extra + text)
    before = Repository(vault).read_config()["conversations"]["options"]
    try:
        _write_back(vault, path)
    except Exception as exc:  # noqa: BLE001 -- a refusal is the failure under test
        raise AssertionError(f"{path} refused a vault.yaml with bad-float on {place}") from exc
    after_text = (vault / "vault.yaml").read_text(encoding="utf-8")
    assert kept in after_text, after_text
    options = Repository(vault).read_config()["conversations"]["options"]
    for key in MONEY_KEYS:
        assert options.get(key) == before.get(key), (key, options, before)
        assert options.get(key) != SENTINEL


# ---------------------------------------------------------------------------
# I17: snapshot size cap, unfolded-byte cap, bounded dry-run
# ---------------------------------------------------------------------------

RSS_LIMIT = 1 << 30  # 1 GiB
WALL_LIMIT_S = 30.0
#: Output guard for the child (RLIMIT_FSIZE): far above the 8 MiB cap.
FSIZE_LIMIT = 64 << 20
#: The byte cap named by the rulings (8 MiB) and the dry-run output bound.
BYTE_CAP = 8 << 20

_LEAF_MARK = "zqleaf"
_KEY_MARK = "zqsecret"


def worst_fanout(leaf_len: int, leaves: int = 1000, aliases: int = 998) -> str:
    """Audit #9 I17 shape: ``a0: &a0 [<leaf> x leaves]`` then
    ``a1: [*a0 x aliases]``."""
    leaf = _LEAF_MARK + "z" * (leaf_len - len(_LEAF_MARK))
    return (
        "schema_version: 1\n"
        f"{_KEY_MARK}0: &a0 [" + ", ".join([leaf] * leaves) + "]\n"
        f"{_KEY_MARK}1: [" + ", ".join(["*a0"] * aliases) + "]\n"
    )


def big_scalar_aliases(count: int, size: int = 65536) -> str:
    """One ``size``-byte scalar anchored once and aliased ``count`` times:
    few nodes, ``count * size`` unfolded bytes."""
    leaf = _LEAF_MARK + "z" * (size - len(_LEAF_MARK))
    return (
        "schema_version: 1\n"
        f"{_KEY_MARK}s: &s {leaf}\n"
        f"{_KEY_MARK}y: [" + ", ".join(["*s"] * count) + "]\n"
    )


def json_fanout() -> str:
    """A small file that reads (990,000 alias-expanded 7-byte scalars,
    about 6.6 MiB unfolded) but whose JSON dump passes 8 MiB."""
    return (
        "schema_version: 1\n"
        f"{_KEY_MARK}s: &s zqleafz\n"
        f"{_KEY_MARK}1: &a1 [" + ", ".join(["*s"] * 1000) + "]\n"
        f"{_KEY_MARK}2: [" + ", ".join(["*a1"] * 990) + "]\n"
    )


SHAPES: dict[str, Callable[[], str]] = {
    "4mb-worst": lambda: worst_fanout(4000),
    "1mib-worst": lambda: worst_fanout(1030),
    "9mib-unfolded": lambda: big_scalar_aliases(144),
}


def _shape(name: str) -> str:
    text = SHAPES[name]()
    size = len(text.encode("utf-8"))
    if name == "4mb-worst":
        _require(size > 4_000_000, size)
    if name == "1mib-worst":
        _require(1_000_000 < size <= 1 << 20, size)
    return text


def bounded_child(argv: list[str], tmp_path: Path, label: str) -> dict[str, Any]:
    """Run ``argv`` with a watchdog: killed past ``RSS_LIMIT`` (``ps`` poll)
    or ``WALL_LIMIT_S``; stdout to a file capped by RLIMIT_FSIZE.  Returns
    exit code, ``killed``, peak RSS (``wait4``), seconds, stdout path, stderr."""
    import resource

    out = tmp_path / f"{label}.stdout"
    env = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    def limits() -> None:  # pragma: no cover - runs in the child
        resource.setrlimit(resource.RLIMIT_FSIZE, (FSIZE_LIMIT, FSIZE_LIMIT))

    start = time.perf_counter()
    killed = None
    with open(out, "wb") as handle:
        proc = subprocess.Popen(
            argv, stdout=handle, stderr=subprocess.PIPE, env=env, preexec_fn=limits
        )
        assert proc.stderr is not None
        os.set_blocking(proc.stderr.fileno(), False)
        err = b""
        while True:
            pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
            try:
                err += proc.stderr.read() or b""
            except BlockingIOError:
                pass
            if pid:
                break
            if killed is None and time.perf_counter() - start > WALL_LIMIT_S:
                proc.kill()
                killed = "wall"
            elif killed is None:
                rss = subprocess.run(
                    ["ps", "-o", "rss=", "-p", str(proc.pid)], capture_output=True, text=True
                ).stdout.strip()
                if rss.isdigit() and int(rss) * 1024 > RSS_LIMIT:
                    proc.kill()
                    killed = "rss"
            time.sleep(0.05)
        try:
            err += proc.stderr.read() or b""
        except BlockingIOError:
            pass
    peak = usage.ru_maxrss if sys.platform == "darwin" else usage.ru_maxrss * 1024
    return {
        "label": label,
        "exit": os.waitstatus_to_exitcode(status),
        "killed": killed,
        "peak_mb": round(peak / 2**20, 1),
        "seconds": round(time.perf_counter() - start, 2),
        "stdout": out,
        "stdout_bytes": out.stat().st_size,
        "stderr": err.decode("utf-8", "replace"),
    }


def _assert_bounded(row: dict[str, Any]) -> None:
    shown = {k: v for k, v in row.items() if k not in ("stdout", "stderr")}
    assert row["killed"] is None, shown
    assert row["peak_mb"] * 2**20 < RSS_LIMIT, shown
    assert row["seconds"] < WALL_LIMIT_S, shown


_READ_CHILD = textwrap.dedent(
    """
    import json, sys, time
    from pathlib import Path
    from memfw.conversations.service import read_config
    from memfw.core.repository import Repository
    vault = Path(sys.argv[1])
    out = []
    for name, call in (
        ("Repository.read_config", lambda: Repository(vault).read_config()),
        ("service.read_config", lambda: read_config(vault)),
    ):
        start = time.perf_counter()
        try:
            call()
            kind, message = None, ""
        except BaseException as exc:
            from memfw.core.errors import IntegrityError
            kind = "IntegrityError" if isinstance(exc, IntegrityError) else type(exc).__name__
            message = str(exc)
        out.append({"reader": name, "error": kind, "message": message[:500],
                    "seconds": time.perf_counter() - start})
    print(json.dumps(out))
    """
)


def _vault_with(tmp_path: Path, text: str) -> Path:
    return _write(tmp_path / "vault", text)


def read_bounded(vault: Path, tmp_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    script = tmp_path / "read_child.py"
    script.write_text(_READ_CHILD, encoding="utf-8")
    row = bounded_child([sys.executable, "-I", str(script), str(vault)], tmp_path, "read")
    _assert_bounded(row)
    _require(row["exit"] == 0, row["stderr"][-2000:])
    return row, json.loads(row["stdout"].read_text().strip().splitlines()[-1])


def dry_run_bounded(vault: Path, tmp_path: Path) -> dict[str, Any]:
    memfw = str(Path(sys.executable).parent / "memfw")
    argv = [sys.executable, "-I", memfw, "budget", "configure", "--dry-run", "--max-count", "5"]
    row = bounded_child([*argv, "--root", str(vault)], tmp_path, "dry-run")
    _assert_bounded(row)
    return row


def test_4mb_worst_case_is_refused_before_parsing(tmp_path: Path) -> None:
    """I17 (a): audit #9's 4 MB worst case (``[<4000 B> x 1000]`` aliased 998
    times) is over the 1 MiB snapshot limit: both readers raise
    ``IntegrityError`` with ``config_error`` (as v0.8.1), echo no content,
    bounded.  (r9 read it: no size cap.)"""
    vault = _vault_with(tmp_path, _shape("4mb-worst"))
    _row, results = read_bounded(vault, tmp_path)
    for result in results:
        assert result["error"] == "IntegrityError", result
        assert "config_error" in result["message"], result
        assert _LEAF_MARK not in result["message"] and _KEY_MARK not in result["message"], result


@pytest.mark.parametrize("name", ["1mib-worst", "9mib-unfolded"])
def test_unfolded_bytes_over_the_cap_are_bad_option(name: str, tmp_path: Path) -> None:
    """I17 (b): a file under 1 MiB whose aliases unfold past 8 MiB of scalar
    bytes -- audit #9's 1 MiB worst case (about 1 GB unfolded, within the
    node cap) and one 64 KiB scalar aliased 144 times (9 MiB, 145 nodes) --
    is refused by both readers: ``IntegrityError`` with ``bad_option:
    yaml_alias_expansion_limit``, no content echoed, bounded.  (r9 read both:
    the cap counted nodes only.)"""
    vault = _vault_with(tmp_path, _shape(name))
    _row, results = read_bounded(vault, tmp_path)
    for result in results:
        assert result["error"] == "IntegrityError", result
        assert "bad_option: yaml_alias_expansion_limit" in result["message"], result
        assert _LEAF_MARK not in result["message"] and _KEY_MARK not in result["message"], result


def test_unfolded_bytes_under_the_cap_read_control(tmp_path: Path) -> None:
    """Control for I17 (b): the same 64 KiB scalar aliased 96 times (6 MiB
    unfolded) reads in both readers with every alias expanded."""
    vault = _vault_with(tmp_path, big_scalar_aliases(96))
    _row, results = read_bounded(vault, tmp_path)
    assert all(result["error"] is None for result in results), results
    from memfw.core.repository import Repository

    config = Repository(vault).read_config()
    values = config[f"{_KEY_MARK}y"]
    assert len(values) == 96 and all(v == config[f"{_KEY_MARK}s"] for v in values)
    assert len(values[0]) == 65536


@pytest.mark.parametrize("name", ["4mb-worst", "1mib-worst", "9mib-unfolded"])
def test_budget_dry_run_on_a_worst_case_is_bounded(name: str, tmp_path: Path) -> None:
    """I17 (c) + 回归: ``memfw budget configure --dry-run --max-count 5`` on
    each worst case fails (exit != 0) with peak RSS < 1 GiB, < 30 s, and
    prints at most 8 MiB.  Audit #9 on r9: 4 MB -> 4 GB output / 12 GB RSS;
    1 MiB -> 1 GB / 3.2 GB."""
    vault = _vault_with(tmp_path, _shape(name))
    row = dry_run_bounded(vault, tmp_path)
    assert row["exit"] != 0, {k: v for k, v in row.items() if k != "stderr"}
    assert row["stdout_bytes"] <= BYTE_CAP, row["stdout_bytes"]
    assert _LEAF_MARK not in row["stdout"].read_text(errors="replace")[:4096]


def test_budget_dry_run_output_over_8_mib_is_refused(tmp_path: Path) -> None:
    """I17 (c), known issue accepted (r10 裁定 2): a small file that reads
    (990,000 aliased 7-byte scalars) but whose JSON output would pass 8 MiB:
    the dry-run prints ``bad_option`` (not the 10 MB dump), exits 1, bounded.
    (r9 printed 10.9 MB.)"""
    vault = _vault_with(tmp_path, json_fanout())
    _row, results = read_bounded(vault, tmp_path)
    _require(all(result["error"] is None for result in results), results)
    row = dry_run_bounded(vault, tmp_path)
    shown = {k: v for k, v in row.items() if k not in ("stdout", "stderr")}
    assert row["exit"] == 1, shown
    stdout = row["stdout"].read_text(errors="replace")
    assert row["stdout_bytes"] < 4096, shown
    assert "bad_option" in stdout, stdout
    assert _LEAF_MARK not in stdout and _KEY_MARK not in stdout, stdout


def test_budget_dry_run_under_the_cap_prints_the_config_control(tmp_path: Path) -> None:
    """Control for I17 (c): 6 MiB unfolded (under the cap) -> the dry-run
    prints the whole JSON config, exit 0, bounded."""
    vault = _vault_with(tmp_path, big_scalar_aliases(96))
    row = dry_run_bounded(vault, tmp_path)
    shown = {k: v for k, v in row.items() if k not in ("stdout", "stderr")}
    assert row["exit"] == 0, (shown, row["stderr"][-1500:])
    dumped = json.loads(row["stdout"].read_text())
    assert dumped["max_count"] == 5
    assert len(dumped[f"{_KEY_MARK}y"]) == 96


# ---------------------------------------------------------------------------
# MCP: a refused vault.yaml -> the v0.8.1 config_error envelope, no echo
# ---------------------------------------------------------------------------


class McpSession:
    """Minimal stdio JSON-RPC client for ``memfw-mcp`` (raw reply lines)."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc = proc
        self.next_id = 0

    def send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def read_line(self, timeout: float = 30.0) -> str:
        assert self.proc.stdout is not None
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise AssertionError(f"MCP server did not answer within {timeout}s")
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(f"MCP server closed stdout (exit {self.proc.poll()})")
        return line.rstrip("\n")

    def call_raw(self, name: str, arguments: dict[str, Any]) -> str:
        self.next_id += 1
        self.send(
            {
                "jsonrpc": "2.0",
                "id": self.next_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        while True:
            line = self.read_line()
            if json.loads(line).get("id") == self.next_id:
                return line


@contextmanager
def mcp_session(vault: Path, home: Path) -> Iterator[McpSession]:
    binary = Path(sys.executable).with_name("memfw-mcp")
    env = {"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    proc = subprocess.Popen(
        [str(binary), "--root", str(vault)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )
    session = McpSession(proc)
    try:
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "conv-trunc-r10", "version": "1"},
                },
            }
        )
        while json.loads(session.read_line()).get("id") != 0:
            pass
        session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        yield session
    finally:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass


def _nested_with_alias(depth: int) -> str:
    return (
        "schema_version: 1\n"
        f"{_KEY_MARK}a: &a {_LEAF_MARK}value\n"
        f"{_KEY_MARK}b: *a\n"
        f"{_KEY_MARK}x: " + "[" * depth + "*a" + "]" * depth + "\n"
    )


def _node_bomb() -> str:
    lines = ["schema_version: 1", f"{_KEY_MARK}0: &a0 [" + ", ".join([_LEAF_MARK] * 10) + "]"]
    for level in range(1, 8):
        lines.append(f"{_KEY_MARK}{level}: &a{level} [" + ", ".join([f"*a{level - 1}"] * 10) + "]")
    return "\n".join(lines) + "\n"


MCP_REFUSED: dict[str, Callable[[], str]] = {
    "node-cap": _node_bomb,
    "byte-cap-1mib-worst": lambda: _shape("1mib-worst"),
    "byte-cap-9mib-unfolded": lambda: _shape("9mib-unfolded"),
    "nesting-100-with-alias": lambda: _nested_with_alias(100),
    "over-1mib-4mb-worst": lambda: _shape("4mb-worst"),
}


@pytest.mark.parametrize("name", list(MCP_REFUSED))
def test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope(
    name: str, tmp_path: Path
) -> None:
    """r10 裁定 1/4: ``memfw-mcp`` on a ``vault.yaml`` refused at read time
    (node cap, byte cap, nesting cap, over 1 MiB) answers each
    ``memory_search`` call with exactly the v0.8.1 ``config_error`` reply
    line (golden from ``c2dfd5b3``, ids 1 and 2), stays up for the second
    call, and neither the reply nor the server stderr carries a fragment of
    the file (key names, leaf text)."""
    assert golden is not None and golden.CAPTURED_ON.startswith("c2dfd5b3")
    vault = _vault_with(tmp_path, MCP_REFUSED[name]())
    with mcp_session(vault, tmp_path) as session:
        lines = [session.call_raw("memory_search", {"query": "x"}) for _ in range(2)]
        alive = session.proc.poll() is None
        session.proc.kill()
        assert session.proc.stderr is not None
        stderr = session.proc.stderr.read()
    assert alive
    assert tuple(line.encode("utf-8") for line in lines) == golden.MCP_CONFIG_ERROR_LINES, lines
    for text in (*lines, stderr):
        assert _LEAF_MARK not in text and _KEY_MARK not in text, text[-2000:]


def test_mcp_unparseable_vault_yaml_matches_the_same_envelope_control(tmp_path: Path) -> None:
    """Control: a ``vault.yaml`` that does not parse answers the same bytes on
    the build under test as on v0.8.1 (the envelope itself is unchanged)."""
    import capture_golden_r10

    assert golden is not None
    vault = _vault_with(tmp_path, capture_golden_r10.UNPARSEABLE)
    with mcp_session(vault, tmp_path) as session:
        lines = [session.call_raw("memory_search", {"query": "x"}) for _ in range(2)]
    assert tuple(line.encode("utf-8") for line in lines) == golden.MCP_CONFIG_ERROR_LINES, lines


# ---------------------------------------------------------------------------
# M25: a replacement between two reads must not let a merged 017 through as 15
# ---------------------------------------------------------------------------

_RACE_FIRST = (
    "x-o: &o\n  price_in_per_mtok: 017\n"
    + _HEADER
    + "conversations:\n"
    + _block(list(_BACKEND), 2)
    + "  options:\n    <<: *o\n"
    + "    base_url: http://127.0.0.1:9/\n"
)
_RACE_SECOND = (
    _HEADER
    + "conversations:\n"
    + _block(list(_BACKEND), 2)
    + "  options:\n    base_url: http://127.0.0.1:9/\n"
)


@contextmanager
def swap_after_first_access(target: Path, replacement: str) -> Iterator[list[str]]:
    """Interpose on ``os.open``, ``open``/``io.open`` and ``Path.read_text`` /
    ``read_bytes`` / ``open``: the first top-level access to ``target`` runs
    as is; before every later one ``target`` is replaced by ``replacement``
    (a concurrent editor landing between two reads).  Nested calls of one
    access (``read_text`` -> ``open``) count once.  Yields the access log."""
    log: list[str] = []
    depth = [0]
    name = target.name
    originals = {
        "os.open": os.open,
        "open": builtins.open,
        "Path.read_text": pathlib.Path.read_text,
        "Path.read_bytes": pathlib.Path.read_bytes,
        "Path.open": pathlib.Path.open,
    }

    def hits(arg: Any) -> bool:
        if not isinstance(arg, str | bytes | os.PathLike):
            return False
        try:
            return os.fsdecode(arg).endswith(name)
        except TypeError:
            return False

    def wrap(label: str, func: Callable[..., Any]) -> Callable[..., Any]:
        def inner(first: Any, *args: Any, **kwargs: Any) -> Any:
            if depth[0] == 0 and hits(first):
                log.append(label)
                if len(log) > 1:
                    depth[0] += 1
                    try:
                        tmp = target.with_name(name + ".swap")
                        with originals["open"](tmp, "w", encoding="utf-8") as handle:
                            handle.write(replacement)
                        os.replace(tmp, target)
                    finally:
                        depth[0] -= 1
            depth[0] += 1
            try:
                return func(first, *args, **kwargs)
            finally:
                depth[0] -= 1

        return inner

    os.open = wrap("os.open", originals["os.open"])  # type: ignore[assignment]
    builtins.open = io.open = wrap("open", originals["open"])  # type: ignore[assignment]
    pathlib.Path.read_text = wrap("Path.read_text", originals["Path.read_text"])  # type: ignore[method-assign]
    pathlib.Path.read_bytes = wrap("Path.read_bytes", originals["Path.read_bytes"])  # type: ignore[method-assign]
    pathlib.Path.open = wrap("Path.open", originals["Path.open"])  # type: ignore[method-assign]
    try:
        yield log
    finally:
        os.open = originals["os.open"]  # type: ignore[assignment]
        builtins.open = io.open = originals["open"]  # type: ignore[assignment]
        pathlib.Path.read_text = originals["Path.read_text"]  # type: ignore[method-assign]
        pathlib.Path.read_bytes = originals["Path.read_bytes"]  # type: ignore[method-assign]
        pathlib.Path.open = originals["Path.open"]  # type: ignore[method-assign]


def test_replacement_between_reads_does_not_let_merged_017_through_as_15(
    tmp_path: Path,
) -> None:
    """M25 (裁定 #9-2a): the conversation read path
    (``memfw.conversations.service.read_config``) on a vault whose
    ``price_in_per_mtok: 017`` is merged in, while ``vault.yaml`` is replaced
    by a version with no money keys before any second access.  The price the
    service hands on must never be 15: it is refused (the first snapshot) or
    absent (the replacement), never the YAML 1.1 value of the first file
    combined with the clean check of the second.  Audit #9 on r9: ``'15'``
    accepted."""
    from memfw.conversations.service import read_config

    vault = _vault_from(tmp_path, _RACE_FIRST)
    _require(SENTINEL not in _RACE_FIRST, _RACE_FIRST)
    with swap_after_first_access(vault / "vault.yaml", _RACE_SECOND) as log:
        try:
            result = read_config(vault)
        except Exception as exc:  # noqa: BLE001 -- a refusal is acceptable
            result = exc
    _require(len(log) >= 1, log)
    if isinstance(result, Exception):
        return
    config = result[0] if isinstance(result, tuple) else result
    price = config["conversations"]["options"].get("price_in_per_mtok")
    assert price not in (15, "15", 15.0, "017", 17, "17"), (price, log)


def test_no_replacement_merged_017_is_refused_control(tmp_path: Path) -> None:
    """Control for the race test: without a replacement the same vault's
    merged ``017`` is refused (the sentinel, I13) on the conversation read
    path -- so the race test's outcome is about the replacement only."""
    from memfw.conversations.service import read_config

    vault = _vault_from(tmp_path, _RACE_FIRST)
    result = read_config(vault)
    config = result[0] if isinstance(result, tuple) else result
    assert config["conversations"]["options"].get("price_in_per_mtok") == SENTINEL


# ---------------------------------------------------------------------------
# Frozen on r9 48d2cb64: the nodes red there are strict xfail
# ---------------------------------------------------------------------------

#: Node names red on r9 ``48d2cb64`` (both Python versions); while the suite
#: is frozen on r9 each carries ``xfail(strict=True, raises=AssertionError)``.
R9_RED: frozenset[str] = frozenset(
    {
        "test_4mb_worst_case_is_refused_before_parsing",
        "test_bad_float_text_on_another_key_is_written_back[nested-list-budget]",
        "test_bad_float_text_on_another_key_is_written_back[nested-list-privacy]",
        "test_bad_float_text_on_another_key_is_written_back[nested-list-vault-id]",
        "test_bad_float_text_on_another_key_is_written_back[root-key-budget]",
        "test_bad_float_text_on_another_key_is_written_back[root-key-privacy]",
        "test_bad_float_text_on_another_key_is_written_back[root-key-vault-id]",
        "test_budget_dry_run_on_a_worst_case_is_bounded[1mib-worst]",
        "test_budget_dry_run_on_a_worst_case_is_bounded[4mb-worst]",
        "test_budget_dry_run_on_a_worst_case_is_bounded[9mib-unfolded]",
        "test_budget_dry_run_output_over_8_mib_is_refused",
        "test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope[byte-cap-1mib-worst]",
        "test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope[byte-cap-9mib-unfolded]",
        "test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope[nesting-100-with-alias]",
        "test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope[node-cap]",
        "test_mcp_refused_vault_yaml_answers_the_v081_config_error_envelope[over-1mib-4mb-worst]",
        "test_mcp_unparseable_vault_yaml_matches_the_same_envelope_control",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-max_run_cost_usd-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-max_run_cost_usd-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-max_run_cost_usd-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-max_run_cost_usd-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-max_run_cost_usd-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_in_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_in_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_in_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_in_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_in_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_out_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_out_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_out_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_out_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-alias-price_out_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-max_run_cost_usd-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-max_run_cost_usd-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-max_run_cost_usd-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-max_run_cost_usd-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-max_run_cost_usd-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_in_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_in_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_in_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_in_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_in_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_out_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_out_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_out_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_out_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[conversations-merge-price_out_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-max_run_cost_usd-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-max_run_cost_usd-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-max_run_cost_usd-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-max_run_cost_usd-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-max_run_cost_usd-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_in_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_in_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_in_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_in_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_in_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_out_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_out_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_out_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_out_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-alias-price_out_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-max_run_cost_usd-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-max_run_cost_usd-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-max_run_cost_usd-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-max_run_cost_usd-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-max_run_cost_usd-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_in_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_in_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_in_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_in_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_in_per_mtok-underscore-1_000]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_out_per_mtok-float]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_out_per_mtok-int]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_out_per_mtok-octal-017]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_out_per_mtok-quoted]",
        "test_money_in_an_anchored_and_referenced_container_is_bad_option[options-merge-price_out_per_mtok-underscore-1_000]",
        "test_non_specific_tag_on_money_is_bad_option[max_run_cost_usd-plain]",
        "test_non_specific_tag_on_money_is_bad_option[max_run_cost_usd-quoted]",
        "test_non_specific_tag_on_money_is_bad_option[price_in_per_mtok-plain]",
        "test_non_specific_tag_on_money_is_bad_option[price_in_per_mtok-quoted]",
        "test_non_specific_tag_on_money_is_bad_option[price_out_per_mtok-plain]",
        "test_non_specific_tag_on_money_is_bad_option[price_out_per_mtok-quoted]",
        "test_replacement_between_reads_does_not_let_merged_017_through_as_15",
        "test_unfolded_bytes_over_the_cap_are_bad_option[1mib-worst]",
        "test_unfolded_bytes_over_the_cap_are_bad_option[9mib-unfolded]",
    }
)


@pytest.fixture(autouse=True)
def _r9_strict_xfail(request: pytest.FixtureRequest) -> None:
    if request.node.name in R9_RED:
        request.applymarker(pytest.mark.xfail(strict=True, raises=AssertionError))
