"""Black-box acceptance tests for the degradation alert task (0.6.0, M16).

Subject under test
------------------
M16 is the "degradation alert" item of the 0.6.0 recall line: when a recall
source stays degraded for 24 hours or more, a watcher writes an alert into
``inbox/alerts/<date>-<source>.md`` and pushes a notification; when the source
recovers it writes one "recovered" record.  The design plan also says the
launchd job for it is production configuration -- the plan and the plist are
written by Claude and **installed only after Leo approves**.

Normative document
------------------
There is **no contract for M16**.  The only normative text is the design plan
``$MEMFW_INBOX/memfw-memory-quality-plan-20261123.md``:

* line 22 -- "a source that stays degraded for more than 24 hours: write an
  alert into the inbox (``inbox/alerts/``) and push a notification; after it
  recovers, write one 'recovered' record";
* line 38 -- "alerts must not spam: one alert per source per reason per 24
  hours, and one when it recovers";
* line 49 -- "the launchd job is production configuration: the plan and the
  plist are written by Claude and **installed only after Leo approves**";
* line 60 -- the task itself: run a synthetic canary query plus ``status``
  every hour, record each source's state, and write
  ``inbox/alerts/<date>-<source>.md`` after 24 hours of continuous
  degradation.

What is *not* available
-----------------------
At the time of writing (2026-11-23) M16 is **not implemented at all**.  This
was established with three independent checks, not by guessing:

* no contract: no file in ``$MEMFW_INBOX/contracts/`` covers
  a 24 hour degradation alert (``fallback-switch-v1.md`` is about forced
  fallback reason codes, ``worker-scan-v1.md`` is about a starved worker --
  neither is this);
* no milestone: neither ``grok-D16.md`` nor ``gemini-from-grok-D16.md``
  exists under ``$MEMFW_INBOX/milestones/``;
* no branch: no ref named ``gemini/alerts`` or ``grok/alerts`` exists, and the
  developer brief ``inbox/.state/queue/gemini/22-dev-alerts.md`` is still in
  the *pending* queue, not in ``sent/``.

Consequently the **behavioural** requirements (the 24 hour threshold, the
24 hour de-duplication window, the recovery record, the hourly canary) have
**no implementation to be measured against**.  Writing assertions that pretend
to measure them would be worse than not writing them: they would either fail
for the wrong reason or -- worse -- be quietly "fixed" by someone loosening
them.  Those tests are therefore present but **explicitly skipped**, each with
a precise reason naming what is missing.

What *is* measurable today
--------------------------
Exactly one of the four clauses is a property of the repository and of this
machine, and it is testable right now: **the launchd job must not be
installed**.  Line 49 and line 60 both make Leo's approval a precondition, so
the state of the repository and of ``~/Library/LaunchAgents`` is a real
acceptance criterion, not a formality.

Note on scope: ``src/memfw/conversations/schedule.py`` mentions
``~/Library/LaunchAgents`` and ``launchctl`` in its **module docstring**, in
order to state that memfw never writes there.  The assertions below are
therefore written against *executable* content only -- docstrings and comments
are excluded on purpose, and that exclusion is what the AST-based check does.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

import pytest

#: The design plan that carries the only normative text for M16.  It lives in
#: the planning inbox, outside the repository: ``MEMFW_INBOX`` names that
#: directory.  When it is unset the plan is unreachable and the test that
#: reads it skips, exactly as it does when the file is missing.
PLAN = Path(os.environ.get("MEMFW_INBOX", "<MEMFW_INBOX unset>")) / "memfw-memory-quality-plan-20261123.md"

#: The four labels of the M16 clauses, as quoted from the plan.
PLAN_LINE_ALERT = 22
PLAN_LINE_DEDUP = 38
PLAN_LINE_LAUNCHD = 49
PLAN_LINE_TASK = 60

#: Substrings that would mean "this repository installs a launchd agent".
#: The verbs that actually install an agent.  A file is judged as a whole:
#: mentioning ``launchctl`` *and* one of these verbs anywhere in its executable
#: content is enough, because the command may be assembled from separate
#: constants (``["launchctl", "load", path]``) and no single string would
#: contain both.
LAUNCHD_VERBS = ("load", "bootstrap", "enable")

#: A path segment that only appears when something writes an agent into
#: ``~/Library/LaunchAgents``.  The segment is looked for on its own so that
#: ``Path.home() / "Library" / "LaunchAgents"`` is caught too.
LAUNCH_AGENTS_SEGMENT = "launchagents"

#: Labels that would belong to an M16 launch agent.  Scoped on purpose: the
#: machine has unrelated memfw agents installed (conversations cycle, obsidian
#: refresh) and they are **not** part of M16 -- and it also has agents that
#: are not memfw's at all (e.g. ``com.example.codexbar-health.plist``), which must
#: not trip this check either.  M16 is a memfw feature, so the label has to
#: name memfw **and** one of these tokens.
#: Tokens that belong to the M16 task specifically.  "health" and "watch" on
#: their own were too broad: memfw already ships a ``retrieval-health``
#: feature, so an agent named ``com.memfw.retrieval-health`` would have been
#: mistaken for M16's.  These four are M16-specific.
M16_LAUNCHD_TOKENS = ("alert", "degrad", "canary", "watchdog")


def _is_m16_label(name: str) -> bool:
    """Does this launch agent's name belong to the M16 task?"""
    lowered = name.lower()
    return "memfw" in lowered and any(token in lowered for token in M16_LAUNCHD_TOKENS)


def _repo_root() -> Path:
    """The checkout under test.

    The suite is copied into a throwaway worktree by ``run_at_ref.sh``, so the
    repository root is found by walking up from this file until a directory
    with ``src/memfw`` shows up.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "memfw").is_dir():
            return parent
    raise AssertionError(
        f"找不到被测仓库根目录（{here} 往上没有含 src/memfw 的目录）—— "
        "静默回退到猜测出来的路径会让扫描范围变得不可信。"
    )


def _executable_strings(path: Path) -> list[str]:
    """Every string constant in a Python file that is **not** a docstring.

    A docstring is the first statement of a module, class or function; its
    value shows up in the AST as a plain ``Constant`` too, so docstrings are
    filtered out explicitly.  What is left is text the program can actually
    act on -- a subprocess argument, a path, a comparison.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):  # pragma: no cover - defensive
        return []
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                out.append(node.value)
    # A command assembled from separate constants -- ``["launchctl", "load",
    # path]`` -- carries no single string that mentions both.  Joining the
    # elements of an all-constant list or tuple restores that shape.
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            if not node.elts:
                continue
            if not all(
                isinstance(item, ast.Constant) and isinstance(item.value, str)
                for item in node.elts
            ):
                continue
            out.append(" ".join(item.value for item in node.elts))
    return out


def _source_files(root: Path) -> list[Path]:
    """Python and shell sources of the repository, skipping build noise."""
    out: list[Path] = []
    for pattern in ("src/**/*.py", "packages/**/*.py", "scripts/**/*.py", "scripts/**/*.sh"):
        for path in sorted(root.glob(pattern)):
            if path.is_file() and "__pycache__" not in path.parts:
                out.append(path)
    return out


# ---------------------------------------------------------------------------
# A. the clause that is measurable today: nothing is installed
# ---------------------------------------------------------------------------


def test_m16_the_design_plan_is_the_only_normative_text_and_it_is_reachable() -> None:
    """The four M16 clauses must still be readable in the design plan.

    The plan is a *document*, not an implementation.  If a future contract for
    M16 appears, this test is the place to notice that the clauses moved, and
    the skip reasons below must be revisited.
    """
    if not PLAN.is_file():
        pytest.skip(f"设计稿不可达（{PLAN}）—— 这一项的条款依据不在本机")
    lines = PLAN.read_text(encoding="utf-8").splitlines()
    for number in (PLAN_LINE_ALERT, PLAN_LINE_DEDUP, PLAN_LINE_LAUNCHD, PLAN_LINE_TASK):
        assert 0 < number <= len(lines), f"设计稿没有第 {number} 行"
        assert lines[number - 1].strip(), f"设计稿第 {number} 行是空的"

    assert "24" in lines[PLAN_LINE_ALERT - 1], "第 22 行不再提 24 小时"
    assert "24" in lines[PLAN_LINE_DEDUP - 1], "第 38 行不再提 24 小时"
    assert "Leo" in lines[PLAN_LINE_LAUNCHD - 1], "第 49 行不再提 Leo 批准"
    assert "Leo" in lines[PLAN_LINE_TASK - 1], "第 60 行不再提 Leo 批准"

    # If a contract for M16 ever appears, the clauses will have moved and the
    # skip reasons below must be revisited.  Look for it -- the docstring
    # promises this, so the promise has to be kept by an actual scan.
    contracts = PLAN.parent / "contracts"
    if contracts.is_dir():
        for candidate in sorted(contracts.glob("*.md")):
            text = candidate.read_text(encoding="utf-8", errors="replace").lower()
            if "degradation alert" in text or "降级告警" in text:
                pytest.fail(
                    f"契约目录里出现了 M16 的契约：{candidate} —— "
                    "本文件里那 5 条 skip 必须按契约重写，不能再按设计稿散文。"
                )


def test_m16_repository_ships_only_launchd_templates() -> None:
    """The repository's launchd assets are templates, never installable files.

    Plan line 49 makes installation Leo's decision.  The repository therefore
    may only carry ``*.plist.template`` files: an installed ``.plist`` would
    mean the job could be loaded without anyone approving it.
    """
    root = _repo_root()
    launchd_dir = root / "scripts" / "launchd"
    if not launchd_dir.is_dir():
        pytest.skip("仓库里没有 scripts/launchd/ 目录（本 ref 没有 launchd 资产）")
    assets = [p for p in sorted(launchd_dir.rglob("*")) if p.is_file()]
    assert assets, "scripts/launchd/ 是空的"
    offenders = [p.relative_to(root).as_posix() for p in assets if not p.name.endswith(".plist.template")]
    assert not offenders, (
        "仓库里有不是 .plist.template 的 launchd 资产："
        f"{offenders} —— 可安装的 .plist 意味着不需要 Leo 批准也能装上。"
    )


def test_m16_repository_has_no_alert_watch_launchd_asset() -> None:
    """No launchd asset for the M16 task exists yet -- and none is installed.

    Plan line 49 and line 60 both require Leo's approval before the job is
    installed, so the pre-approval state is "no asset, no agent".
    """
    root = _repo_root()
    launchd_dir = root / "scripts" / "launchd"
    if launchd_dir.is_dir():
        for path in sorted(launchd_dir.rglob("*")):
            if path.is_file():
                lowered = path.name.lower()
                assert not _is_m16_label(path.name), (
                    f"仓库里出现了 M16 的 launchd 资产：{path.relative_to(root).as_posix()}"
                    " —— 装它要 Leo 先批准（设计稿 :49/:60）。"
                )


def test_m16_no_source_file_installs_a_launchd_agent() -> None:
    """No executable content in the repository installs a launchd agent.

    Docstrings are excluded on purpose: ``src/memfw/conversations/schedule.py``
    mentions ``~/Library/LaunchAgents`` and ``launchctl`` precisely to state
    that memfw never writes there.  What is forbidden is a program that can
    actually do it.
    """
    root = _repo_root()
    offenders: list[str] = []
    for path in _source_files(root):
        if path.suffix == ".py":
            texts = _executable_strings(path)
        else:
            texts = [path.read_text(encoding="utf-8", errors="replace")]
        blob = "\n".join(texts).lower()
        if LAUNCH_AGENTS_SEGMENT in blob:
            offenders.append(f"{path.relative_to(root).as_posix()}: mentions LaunchAgents")
        elif "launchctl" in blob and any(verb in blob for verb in LAUNCHD_VERBS):
            offenders.append(
                f"{path.relative_to(root).as_posix()}: mentions launchctl together with an "
                "install verb"
            )
    assert not offenders, (
        "仓库里有会安装 launchd 的可执行内容："
        f"{offenders} —— 装 M16 的 launchd 要 Leo 先批准（设计稿 :49/:60）。"
    )


def test_m16_no_m16_launchd_agent_is_installed_on_this_machine() -> None:
    """The machine has no installed M16 launch agent.

    Read-only: it lists ``~/Library/LaunchAgents`` and asks ``launchctl`` what
    is loaded.  Scoped to M16's tokens on purpose -- the machine legitimately
    carries other memfw agents (the conversations cycle and the obsidian
    refresh), and those are not M16's business.
    """
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    if agents_dir.is_dir():
        installed = [
            p.name
            for p in sorted(agents_dir.iterdir())
            if p.is_file() and _is_m16_label(p.name)
        ]
        assert not installed, (
            f"本机装了 M16 的 launchd agent：{installed}"
            " —— 装它要 Leo 先批准（设计稿 :49/:60）。"
        )

    try:
        listed = subprocess.run(
            ["launchctl", "list"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - defensive
        pytest.skip("本机没有 launchctl（不是 macOS 或不在 PATH 上）")
    if listed.returncode != 0:
        pytest.skip("launchctl list 不可用（退出码 %s）" % listed.returncode)
    loaded = [
        line.split("\t")[0]
        for line in listed.stdout.splitlines()
        if _is_m16_label(line)
    ]
    assert not loaded, f"本机加载了 M16 的 launchd job：{loaded}"


# ---------------------------------------------------------------------------
# B. the clauses that cannot be measured yet -- skipped, with a reason
# ---------------------------------------------------------------------------

_NOT_IMPLEMENTED = (
    "M16 尚未落地：无契约（contracts/ 里没有 24 小时降级告警的契约）、"
    "无里程碑（grok-D16.md / gemini-from-grok-D16.md 都不存在）、"
    "无分支（gemini/alerts / grok/alerts 都不存在），"
    "开发任务书 inbox/.state/queue/gemini/22-dev-alerts.md 还在待派队列里。"
    "没有可测对象；等契约出来、里程碑落地后再写成实断言。"
)


@pytest.mark.skip(reason=_NOT_IMPLEMENTED)
def test_m16_alert_is_written_only_after_24_hours_of_continuous_degradation() -> None:
    """Plan line 22 / line 60: 24 hours of continuous degradation, then an alert.

    The threshold needs an injected clock or a state file whose timestamp the
    test can move; neither exists yet, so the requirement cannot be measured
    without guessing the implementation's state format.
    """


@pytest.mark.skip(reason=_NOT_IMPLEMENTED)
def test_m16_one_alert_per_source_and_reason_per_24_hours() -> None:
    """Plan line 38: the same source and the same reason alert at most once
    per 24 hours."""


@pytest.mark.skip(reason=_NOT_IMPLEMENTED)
def test_m16_recovery_writes_exactly_one_recovered_record() -> None:
    """Plan line 22 / line 38: after recovery, one 'recovered' record."""


@pytest.mark.skip(reason=_NOT_IMPLEMENTED)
def test_m16_the_watcher_runs_a_synthetic_canary_every_hour() -> None:
    """Plan line 60: an hourly task over a synthetic canary query plus
    ``status``; the canary must use made-up questions only."""


@pytest.mark.skip(reason=_NOT_IMPLEMENTED)
def test_m16_alert_files_live_at_inbox_alerts_date_dash_source() -> None:
    """Plan line 22 / line 60: the alert path is ``inbox/alerts/<date>-<source>.md``."""
