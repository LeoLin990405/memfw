# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Run ``python -m eval.tool`` with recording wrappers around the recall kernel.

Usage::

    python _relaxfts_tool_spy.py --log <calls.jsonl> -- <eval.tool arguments...>

Part of the ``relax-fts-all-terms`` acceptance suite (0.8.0, A2.19), eval-tool
requirement "Kernel arm query shape".  The spec is about the string the
evaluation tool *hands to the recall kernel* and about the kernel arm's
*candidate lists*.  The tool's own outputs carry neither (``eval-tool-v1``
section 7: no question text and no hit ids in ``summary.json`` or
``items.jsonl``), so this script observes them on the product's public recall
API, in the tool's own process:

``kernel`` layer
    ``memfw.recall.kernel.RecallKernel.search(query, boundary)`` -- the recall
    kernel's entry point.  Logged: ``query`` and the outcome's ``ids`` (the
    kernel's candidate list, in order).
``fts`` layer
    ``memfw.recall.simple_fts.SimpleFtsProvider.search(query, *, limit, ...)``
    -- the full-text provider underneath the kernel.  Logged: ``query`` and the
    returned candidates' ``ref`` values, in order.

Each wrapper calls the original method with the original arguments and
returns its result unchanged.  If the original raises, the call is still
logged (``ids``/``refs`` are ``null`` and ``error`` names the exception) and
the exception propagates unchanged.  One JSON line per call::

    {"layer": "kernel"|"fts", "seq": <0-based call number in that layer>,
     "query": <str>, "ids"|"refs": [<str>, ...] | null, "error"?: <str>}

Then ``eval.tool`` runs as ``__main__`` with ``sys.argv`` set to the
arguments after ``--``; its exit code is passed through.

How calls are matched to questions (measured, not read from code)
-----------------------------------------------------------------
Measured on the previous tool version (commit ``64294a58``, bank
``public-v1``, ``--split dev``, 105 dev questions, Python 3.14 and 3.11):

* with one kernel arm, ``RecallKernel.search``, the coordinator's ``search``
  and ``SimpleFtsProvider.search`` are each called exactly **once per dev
  question** (105 / 105 / 105), and the calls come in the order of the dev
  questions in ``questions.jsonl`` -- checked by comparing the word sequence of
  every logged query with its question (all 105 dev word sequences are
  distinct, so the check is meaningful);
* with two kernel arms the count doubles (210) and the two arms' calls for a
  question are adjacent, so the arm cannot be told from the log.  The tests
  therefore always run **one arm per tool run**.

``calls_by_question`` relies on that measurement and raises when a layer's
call count is not the dev question count, so a tool that calls the kernel a
different number of times is reported loudly instead of being matched
wrongly.

No implementation source was read to write this file; only public names and
signatures (``inspect.signature``) of the product API were used.
"""

from __future__ import annotations

import json
import runpy
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _as_text_list(values: Any) -> list[str]:
    return [str(getattr(v, "ref", v)) for v in values]


def _wrap(cls: type, name: str, layer: str, key: str, extract: Callable[[Any], list[str]], sink) -> None:
    original = getattr(cls, name)
    counter = {"n": 0}

    def wrapper(self, query, *args, **kwargs):  # type: ignore[no-untyped-def]
        seq = counter["n"]
        counter["n"] += 1
        try:
            result = original(self, query, *args, **kwargs)
        except BaseException as exc:
            sink({"layer": layer, "seq": seq, "query": query, key: None, "error": f"{type(exc).__name__}: {exc}"})
            raise
        sink({"layer": layer, "seq": seq, "query": query, key: extract(result)})
        return result

    wrapper.__wrapped__ = original  # type: ignore[attr-defined]
    setattr(cls, name, wrapper)


def install(log_path: Path) -> None:
    """Wrap the kernel and FTS ``search`` methods so every call is appended to *log_path*."""
    from memfw.recall.kernel import RecallKernel
    from memfw.recall.simple_fts import SimpleFtsProvider

    def sink(record: dict[str, Any]) -> None:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    _wrap(RecallKernel, "search", "kernel", "ids", lambda outcome: _as_text_list(outcome.ids), sink)
    _wrap(SimpleFtsProvider, "search", "fts", "refs", _as_text_list, sink)


def read_log(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def calls_by_question(calls: list[dict[str, Any]], layer: str, dev_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Match one layer's calls to dev question ids by order (one call per question, measured)."""
    mine = [c for c in calls if c.get("layer") == layer]
    if not mine:
        raise AssertionError(
            f"spy 在 {layer} 层一次调用都没看到：内核臂没有经过这个公开接口。"
            "规范缺口：规范没说「交给内核的字符串」在哪个公开接口上观察"
        )
    if len(mine) != len(dev_ids):
        raise AssertionError(
            f"{layer} 层调用次数 {len(mine)} != dev 题数 {len(dev_ids)}；"
            "spy 的「单路运行时每题一次、按题序」对应关系（在 64294a58 上实测）在此 ref 上不成立"
        )
    return {qid: call for qid, call in zip(dev_ids, mine, strict=True)}


def main(argv: list[str]) -> int:
    usage = "usage: _relaxfts_tool_spy.py --log <jsonl> -- <eval.tool args...>"
    if "--" not in argv:
        print(usage, file=sys.stderr)
        return 2
    cut = argv.index("--")
    own, tool_args = argv[:cut], argv[cut + 1 :]
    if len(own) != 2 or own[0] != "--log":
        print(usage, file=sys.stderr)
        return 2
    log_path = Path(own[1])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")
    install(log_path)
    sys.argv = ["eval.tool", *tool_args]
    try:
        runpy.run_module("eval.tool", run_name="__main__", alter_sys=True)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
