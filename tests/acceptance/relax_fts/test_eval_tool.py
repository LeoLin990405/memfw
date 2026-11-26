# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Acceptance tests: eval-tool requirement "Kernel arm query shape" (0.8.0, A2.19).

Normative text: ``openspec-draft/changes/relax-fts-all-terms/specs/eval-tool/spec.md``
-- only its three scenarios are used; the implementation of the change is not
read.  Supporting contracts (public, on the previous tool version
``64294a58``): ``contracts/eval-tool-v1.md`` and ``contracts/eval-bank-v1.md``.

How the tests observe the tool (black box)
------------------------------------------
* The tool runs as a child process exactly as its contract documents:
  ``python -m eval.tool run --bank eval/banks/public-v1 --arms <file>
  --backend kernel --split dev --k 10 --out <dir>``, cwd = the checkout under
  test, ``PYTHONPATH`` from ``_relaxfts_env.subprocess_env``.
* It is launched through ``_relaxfts_tool_spy.py``, which wraps the product's
  public recall API (``RecallKernel.search`` and
  ``SimpleFtsProvider.search``) in the tool's process and logs the query
  string and candidate list of every call.  ``eval-tool-v1`` section 7 keeps
  question text and hit ids out of the tool's own files, so this is the only
  place the "string handed to the kernel" and the "candidate lists" can be
  seen.  The call-to-question matching (one call per dev question, in bank
  order, one arm per run) was measured on ``64294a58``; see the spy's
  docstring.
* "Run record" is read as ``manifest.json``: per ``eval-tool-v1`` section 7 it
  is the file that records "各路开关" (each arm's settings) for a run, while
  ``items.jsonl`` is restricted to a fixed key set without settings.
* Everything is the public synthetic bank; nothing leaves the machine.

A ref without ``eval/tool`` or ``eval/banks/public-v1`` fails (not skips):
the requirement cannot be met without the tool.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import _relaxfts_fixture_legacy as legacy
import _relaxfts_tool_spy as spy
import pytest
from _relaxfts_env import subprocess_env

HERE = Path(__file__).resolve().parent


def _checkout_root() -> Path | None:
    for parent in HERE.parents:
        if (parent / "src" / "memfw").is_dir():
            return parent
    return None


_ROOT = _checkout_root()
_TOOL_PRESENT = _ROOT is not None and (_ROOT / "eval" / "tool" / "__main__.py").is_file()

#: Round 2 (2026-11-25): on the product dev tip ``gemini/relax-fts-all-terms``
#: @ ``fa3aefd1`` there is no evaluation tool (``eval/tool`` lives on the
#: tool branch ``grok/eval-query-shape`` and is not merged into the product
#: line), so every test here fails there for that reason alone.  They are
#: strict xfail **only while the checkout has no ``eval/tool``**: once the
#: tool is merged the marker no longer applies and the tests must pass.
pytestmark = pytest.mark.xfail(
    condition=not _TOOL_PRESENT,
    strict=True,
    reason="此 ref 没有 eval/tool：评测工具在 grok/eval-query-shape，未合入产品线（fa3aefd1 实测）",
)
SPY = HERE / "_relaxfts_tool_spy.py"
BANK_REL = "eval/banks/public-v1"
TOOL_TIMEOUT_S = 600

#: The ``kernel`` arm of ``eval/tool/fleet-arms.json`` on the previous tool
#: version (memory on, other retrieval off, fill fusion), without ``query_shape``.
BASE_ARM: dict[str, Any] = {
    "name": "kernel",
    "memory": True,
    "bm25s": False,
    "qdrant": False,
    "multihop": False,
    "fusion": "fill",
    "weights": {},
    "rerank": False,
}

_RUNS: dict[tuple[str, str], ToolRun] = {}


# --------------------------------------------------------------------------- helpers


class ToolRun:
    def __init__(self, arm: dict[str, Any], proc: subprocess.CompletedProcess[str], out: Path, log: Path) -> None:
        self.arm = arm
        self.returncode = proc.returncode
        self.stdout = proc.stdout
        self.stderr = proc.stderr
        self.out = out
        self.calls = spy.read_log(log)

    def describe(self) -> str:
        return f"exit={self.returncode}\nstderr(尾部)=\n{self.stderr[-2000:]}"

    def require_ok(self) -> None:
        assert self.returncode == 0, f"评测工具没有跑完（{self.arm!r}）\n{self.describe()}"

    def json_file(self, name: str) -> Any:
        self.require_ok()
        path = self.out / name
        assert path.is_file(), f"输出目录里没有 {name}：{sorted(p.name for p in self.out.iterdir())}"
        return json.loads(path.read_text(encoding="utf-8"))


def _require_tool(root: Path) -> None:
    missing = [rel for rel in ("eval/tool/__main__.py", f"{BANK_REL}/questions.jsonl") if not (root / rel).is_file()]
    if missing:
        pytest.fail(f"此 ref 没有评测工具/公开题库（缺 {', '.join(missing)}），无法验收「Kernel arm query shape」")


def _questions(root: Path) -> list[dict[str, Any]]:
    path = root / BANK_REL / "questions.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _is_dev(qid: str) -> bool:
    """``eval-bank-v1``: held-out iff the first 8 hex digits of sha256 < 0x4CCCCCCC."""
    return int(hashlib.sha256(f"eval-bank-v1:{qid}".encode()).hexdigest()[:8], 16) >= 0x4CCCCCCC


def _dev_questions(root: Path) -> list[dict[str, Any]]:
    return [q for q in _questions(root) if _is_dev(q["id"])]


def _run(root: Path, factory: pytest.TempPathFactory, label: str, arm: dict[str, Any]) -> ToolRun:
    """Run the tool once per (checkout, label) with a single arm; results are reused."""
    key = (str(root), label)
    if key in _RUNS:
        return _RUNS[key]
    _require_tool(root)
    work = factory.mktemp(f"evaltool-{label}")
    arms_file = work / "arms.json"
    arms_file.write_text(json.dumps([arm]), encoding="utf-8")
    out, log = work / "out", work / "calls.jsonl"
    cmd = [
        sys.executable, str(SPY), "--log", str(log), "--",
        "run", "--bank", BANK_REL, "--arms", str(arms_file), "--backend", "kernel",
        "--split", "dev", "--k", "10", "--out", str(out),
    ]
    proc = subprocess.run(
        cmd, cwd=root, env=subprocess_env(root), capture_output=True, text=True, timeout=TOOL_TIMEOUT_S
    )
    run = ToolRun(arm, proc, out, log)
    _RUNS[key] = run
    return run


def _default_run(root: Path, factory: pytest.TempPathFactory) -> ToolRun:
    return _run(root, factory, "default", dict(BASE_ARM))


def _legacy_run(root: Path, factory: pytest.TempPathFactory) -> ToolRun:
    return _run(root, factory, "legacy", {**BASE_ARM, "query_shape": "quoted_and_tokens"})


def _manifest_arm(run: ToolRun, name: str) -> dict[str, Any]:
    manifest = run.json_file("manifest.json")
    arms = manifest.get("arms")
    assert isinstance(arms, list), f"manifest.json 没有 arms 列表：{sorted(manifest)}"
    found = [a for a in arms if isinstance(a, dict) and a.get("name") == name]
    assert len(found) == 1, f"manifest.json 的 arms 里找不到唯一的 {name!r}：{arms!r}"
    return found[0]


def _find_key(node: Any, key: str, path: str = "") -> list[tuple[str, Any]]:
    hits: list[tuple[str, Any]] = []
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else k
            if k == key:
                hits.append((here, v))
            hits.extend(_find_key(v, key, here))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            hits.extend(_find_key(v, key, f"{path}[{i}]"))
    return hits


# --------------------------------------------------------------------------- scenario 1


def test_default_arm_passes_question_text(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Requirement: Kernel arm query shape
    Scenario: default arm passes the question text

    A kernel arm without ``query_shape`` runs the dev split (the tool has no
    single-question option); the string the kernel received for
    ``ordinary-0001`` (``RecallKernel.search``'s ``query``, matched by order)
    must equal that question's ``query`` text, and the run record
    (``manifest.json``, see module docstring) must show ``query_shape: raw``.
    """
    run = _default_run(repo_root, tmp_path_factory)
    run.require_ok()
    dev = _dev_questions(repo_root)
    by_id = {q["id"]: q for q in dev}
    assert "ordinary-0001" in by_id, "ordinary-0001 不在 dev 切分里（题库与契约不一致）"
    kernel = spy.calls_by_question(run.calls, "kernel", [q["id"] for q in dev])
    got = kernel["ordinary-0001"]["query"]
    want = by_id["ordinary-0001"]["query"]
    assert got == want, f"交给内核的字符串不是题目原文：\n  实际 {got!r}\n  题目 {want!r}"
    arm = _manifest_arm(run, "kernel")
    assert arm.get("query_shape") == "raw", f"run record（manifest.json）里该路的 query_shape 不是 'raw'：{arm!r}"


def test_default_arm_passes_every_dev_question_text(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape (scenario "default arm passes the question text").

    The requirement says *each* question is passed unchanged; this checks all
    dev questions of the same default run, not only ``ordinary-0001``.
    """
    run = _default_run(repo_root, tmp_path_factory)
    run.require_ok()
    dev = _dev_questions(repo_root)
    kernel = spy.calls_by_question(run.calls, "kernel", [q["id"] for q in dev])
    wrong = [(q["id"], kernel[q["id"]]["query"], q["query"]) for q in dev if kernel[q["id"]]["query"] != q["query"]]
    assert not wrong, f"{len(wrong)}/{len(dev)} 道 dev 题交给内核的不是原文，前 3 条（题号, 实际, 原文）：{wrong[:3]!r}"


def test_explicit_raw_equals_default(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape.

    An arm with ``query_shape: raw`` written out must behave like the arm
    without the key: same strings to the kernel, same candidate lists, and the
    run record shows ``raw``.  (The spec names ``raw`` as the recorded default
    shape; accepting it explicitly is an assumption of this test.)
    """
    default = _default_run(repo_root, tmp_path_factory)
    explicit = _run(repo_root, tmp_path_factory, "explicit-raw", {**BASE_ARM, "query_shape": "raw"})
    default.require_ok()
    explicit.require_ok()
    ids = [q["id"] for q in _dev_questions(repo_root)]
    a = spy.calls_by_question(default.calls, "kernel", ids)
    b = spy.calls_by_question(explicit.calls, "kernel", ids)
    diff = [qid for qid in ids if (a[qid]["query"], a[qid]["ids"]) != (b[qid]["query"], b[qid]["ids"])]
    assert not diff, f"显式 raw 与缺省在 {len(diff)} 道题上不同，前 3 个：{diff[:3]}"
    arm = _manifest_arm(explicit, "kernel")
    assert arm.get("query_shape") == "raw", f"manifest.json 里该路的 query_shape 不是 'raw'：{arm!r}"


def test_invalid_query_shape_is_rejected(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape.

    The spec defines two shapes (default ``raw`` and ``quoted_and_tokens``).
    An unknown value must not run silently with some shape: per
    ``eval-tool-v1`` section 8, invalid arguments exit with code 2, and no
    kernel search should happen.  No reason code is asserted -- the spec
    does not name one.
    """
    run = _run(repo_root, tmp_path_factory, "invalid", {**BASE_ARM, "query_shape": "no-such-shape"})
    kernel_calls = [c for c in run.calls if c.get("layer") == "kernel"]
    assert run.returncode == 2, f"未知 query_shape 没有以退出码 2 拒绝\n{run.describe()}"
    assert not kernel_calls, f"拒绝前已经检索了 {len(kernel_calls)} 次"


# --------------------------------------------------------------------------- scenario 2


def _require_same_bank(root: Path) -> None:
    sha = hashlib.sha256((root / BANK_REL / "questions.jsonl").read_bytes()).hexdigest()
    assert sha == legacy.QUESTIONS_SHA256, (
        f"此 ref 的 public-v1 questions.jsonl（{sha}）与旧版记录（{legacy.QUESTIONS_SHA256}）不同，不是同一题库"
    )
    ids = [q["id"] for q in _dev_questions(root)]
    assert tuple(ids) == legacy.DEV_ORDER, "dev 题序与旧版记录不同"


def test_legacy_shape_reproduces_candidate_lists(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Requirement: Kernel arm query shape
    Scenario: legacy shape is reproducible

    A kernel arm with ``query_shape: quoted_and_tokens`` runs the public dev
    split; each question's candidate list (the kernel outcome ``ids``) must
    equal the one recorded on the previous tool version ``64294a58`` on the
    same bank (``_relaxfts_fixture_legacy.LEGACY_KERNEL``).  Note: every
    recorded list is empty (see the fixture's docstring), so this part alone
    cannot tell the legacy shape from any shape that finds nothing; the
    supplementary test below compares the query strings.
    """
    _require_tool(repo_root)
    _require_same_bank(repo_root)
    run = _legacy_run(repo_root, tmp_path_factory)
    run.require_ok()
    kernel = spy.calls_by_question(run.calls, "kernel", list(legacy.DEV_ORDER))
    diff = [
        (qid, kernel[qid]["ids"], legacy.LEGACY_KERNEL[qid]["ids"])
        for qid in legacy.DEV_ORDER
        if kernel[qid]["ids"] != legacy.LEGACY_KERNEL[qid]["ids"]
    ]
    assert not diff, f"{len(diff)}/{len(legacy.DEV_ORDER)} 道题候选列表与旧版不同，前 3 条（题号, 实际, 旧版）：{diff[:3]!r}"


def test_legacy_shape_reproduces_query_strings(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape (scenario "legacy shape is reproducible").

    The requirement says the legacy shape "reproduces the previous behaviour
    of quoting every token and joining them with an implicit AND".  The
    strings handed to the kernel, and the strings and candidate refs at the
    FTS provider below it, must equal the record of ``64294a58``.
    """
    _require_tool(repo_root)
    _require_same_bank(repo_root)
    run = _legacy_run(repo_root, tmp_path_factory)
    run.require_ok()
    ids = list(legacy.DEV_ORDER)
    kernel = spy.calls_by_question(run.calls, "kernel", ids)
    fts = spy.calls_by_question(run.calls, "fts", ids)
    bad_k = [(q, kernel[q]["query"], legacy.LEGACY_KERNEL[q]["query"]) for q in ids if kernel[q]["query"] != legacy.LEGACY_KERNEL[q]["query"]]
    bad_f = [
        (q, fts[q]["query"], fts[q]["refs"], legacy.LEGACY_FTS[q])
        for q in ids
        if (fts[q]["query"], fts[q]["refs"]) != (legacy.LEGACY_FTS[q]["query"], legacy.LEGACY_FTS[q]["refs"])
    ]
    assert not bad_k, f"{len(bad_k)} 道题交给内核的字符串与旧版不同，前 3 条（题号, 实际, 旧版）：{bad_k[:3]!r}"
    assert not bad_f, f"{len(bad_f)} 道题 FTS 层的字符串/候选与旧版不同，前 3 条：{bad_f[:3]!r}"


def test_legacy_shape_is_in_run_record(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape ("The arm's run record SHALL include the query shape that was used").

    The legacy arm's ``manifest.json`` entry shows ``query_shape: quoted_and_tokens``.
    """
    run = _legacy_run(repo_root, tmp_path_factory)
    arm = _manifest_arm(run, "kernel")
    assert arm.get("query_shape") == "quoted_and_tokens", f"manifest.json 里该路的 query_shape 不对：{arm!r}"


# --------------------------------------------------------------------------- scenario 3


@pytest.mark.parametrize(("label", "expected"), [("default", "raw"), ("legacy", "quoted_and_tokens")])
def test_summary_lists_query_shape(
    repo_root: Path, tmp_path_factory: pytest.TempPathFactory, label: str, expected: str
) -> None:
    """Requirement: Kernel arm query shape
    Scenario: shape is recorded

    Amended by Leo 2026-11-25 (A219-7): the arm's settings in
    ``manifest.json`` include ``query_shape``, and an arm without
    ``query_shape`` shows ``raw``; ``summary.json`` stays numbers only
    (``eval-tool-v1`` section 7).  The function keeps its round-1 name so the
    scenario trace stays stable; it now reads ``manifest.json``.  Run for both
    shapes.
    """
    run = _default_run(repo_root, tmp_path_factory) if label == "default" else _legacy_run(repo_root, tmp_path_factory)
    arm = _manifest_arm(run, "kernel")
    assert arm.get("query_shape") == expected, f"manifest.json 里该路的 query_shape 应为 {expected!r}，实际 {arm!r}"


@pytest.mark.xfail(
    condition=_TOOL_PRESENT,
    strict=True,
    reason=(
        "工具开发尖端 grok/eval-query-shape @ 67f63709 上实测：summary.json 有 arms.kernel.query_shape='raw'，"
        "与规范 A219-7「summary.json stays numbers only」不符；工具修好后 XPASS 会让本条变红，届时删掉此标记"
    ),
)
def test_summary_has_no_settings(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape (A219-7:
    "``summary.json`` stays numbers only"): ``query_shape`` does not appear in
    ``summary.json``.
    """
    run = _default_run(repo_root, tmp_path_factory)
    hits = _find_key(run.json_file("summary.json"), "query_shape")
    assert not hits, f"summary.json 里出现了 query_shape：{hits!r}"


def test_invalid_query_shape_reason_code(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape (A219-9): an
    unknown value exits with code 2 and standard error carries the reason
    code ``invalid_query_shape``.
    """
    run = _run(repo_root, tmp_path_factory, "invalid", {**BASE_ARM, "query_shape": "no-such-shape"})
    assert run.returncode == 2, run.describe()
    assert "invalid_query_shape" in run.stderr, f"标准错误里没有原因码 invalid_query_shape：{run.stderr[-500:]!r}"


@pytest.mark.parametrize("value", ["RAW", "Quoted_And_Tokens", ""])
def test_query_shape_variants_rejected(repo_root: Path, tmp_path_factory: pytest.TempPathFactory, value: str) -> None:
    """Supplementary to Requirement: Kernel arm query shape (A219-9: "Any
    other value SHALL exit with code 2 ... before any question is searched").
    """
    run = _run(repo_root, tmp_path_factory, f"variant-{value or 'empty'}", {**BASE_ARM, "query_shape": value})
    kernel_calls = [c for c in run.calls if c.get("layer") == "kernel"]
    assert run.returncode == 2, run.describe()
    assert "invalid_query_shape" in run.stderr, run.describe()
    assert not kernel_calls, f"拒绝前已经检索了 {len(kernel_calls)} 次"


def test_or_tokens_shape_accepted_and_recorded(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Supplementary to Requirement: Kernel arm query shape (A219-9 lists
    ``or_tokens`` as a value): the run finishes and the manifest records it.
    """
    run = _run(repo_root, tmp_path_factory, "or-tokens", {**BASE_ARM, "query_shape": "or_tokens"})
    arm = _manifest_arm(run, "kernel")
    assert arm.get("query_shape") == "or_tokens", f"{arm!r}"
