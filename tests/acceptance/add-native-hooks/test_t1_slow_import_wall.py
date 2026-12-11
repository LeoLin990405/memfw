"""T1 -- hard timeout when the context import itself is slow (r3, 2026-12-07).

Requirement ``硬超时`` of ``specs/agent-hooks/spec.md``:

* 「从命令入口开始计时」 and 「从外部看，进程从启动到退出的墙钟时间 SHALL 不超过超时值加
  1.0 秒」 -- the bound holds whatever part of the command is slow;
* the planner's r3 card (T6 r2 defect A): a call that finishes inside ``--timeout``
  must not degrade -- the old fixed ~0.86 s import cap degraded ``--timeout 2`` and
  ``--timeout 5`` calls whose import took a little over 0.86 s.

How the slow import is built: a ``sitecustomize.py`` written into the test's own
temporary directory and put on ``PYTHONPATH`` adds a ``sys.meta_path`` finder
that sleeps once when ``memfw.hook_context`` is looked up, then lets the normal
finders import it.  This stands in for a slow disk or a loaded machine (T6 r2
measured imports of ~0.86-1.1 s at load 25-55).  Product code is not touched;
the product is still driven only through the public ``memfw hook`` command, and
only exit code, stderr, stdout and wall-clock time are asserted.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S
import pytest
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

#: The test-only variable read by the sitecustomize below (seconds, float).
IMPORT_DELAY_ENV = "ANH_IMPORT_DELAY_S"

SLOW_IMPORT_SITECUSTOMIZE = """\
# Acceptance-suite instrument (add-native-hooks r3): delay the first lookup of
# memfw.hook_context by $ANH_IMPORT_DELAY_S seconds, then import it normally.
import os, sys, time

_delay = float(os.environ.get("ANH_IMPORT_DELAY_S", "0") or 0)
if _delay > 0:
    class _SlowContextImport:
        done = False

        def find_spec(self, name, path=None, target=None):
            if name == "memfw.hook_context" and not _SlowContextImport.done:
                _SlowContextImport.done = True
                time.sleep(_delay)
            return None

    sys.meta_path.insert(0, _SlowContextImport())
"""

ASSEMBLING_COMMANDS = ("session-start", "closing")


def slow_import_path(tmp_path: Path) -> list[Path]:
    directory = tmp_path / "sitecustomize-slow-import"
    directory.mkdir(exist_ok=True)
    (directory / "sitecustomize.py").write_text(SLOW_IMPORT_SITECUSTOMIZE, encoding="utf-8")
    return [directory]


def opening(command: str) -> str:
    return "<!-- memfw:context" if command == "session-start" else "<!-- memfw:writeback"


@pytest.mark.parametrize("timeout", ["2", "5"])
@pytest.mark.parametrize("command", ASSEMBLING_COMMANDS)
def test_slow_import_inside_timeout_does_not_degrade(
    harness: Any, tmp_path: Path, command: str, timeout: str
) -> None:
    """
    Requirement: 硬超时
    Scenario: 可配置的超时（「第二次正常输出上下文」 -- 超时内完成即不降级）
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN the context import takes 1.2 s (more than the old fixed 0.86 s cap,
    # well inside --timeout 2 and --timeout 5); no assembly delay
    proc = h.hook(
        command,
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--timeout",
        timeout,
        env=h.env(**{IMPORT_DELAY_ENV: "1.2"}),
        pythonpath=slow_import_path(tmp_path),
    )
    # THEN the command succeeds: exit 0, empty stderr, the context on stdout
    S.assert_succeeded(proc)
    assert proc.stdout.startswith(opening(command)), proc.explain()
    assert proc.stdout.splitlines()[-1] == S.CONTEXT_CLOSE, proc.explain()
    S.assert_within(proc, float(timeout) + 1.0, f"{command} --timeout {timeout}, 1.2 s import")


@pytest.mark.parametrize(
    ("import_delay", "timeout"),
    [("0.9", "2"), ("1.5", "2"), ("0.9", "5"), ("4.0", "5")],
    ids=[
        "import-0.9-timeout-2",
        "import-1.5-timeout-2",
        "import-0.9-timeout-5",
        "import-4.0-timeout-5",
    ],
)
@pytest.mark.parametrize("command", ASSEMBLING_COMMANDS)
def test_slow_import_and_slow_assembly_keep_the_wall_clock_bound(
    harness: Any, tmp_path: Path, command: str, import_delay: str, timeout: str
) -> None:
    """
    Requirement: 硬超时
    Scenario: 慢组装被截断（墙钟时间不超过超时值加 1.0 秒，导入慢时也一样）
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN MEMFW_TESTING=1, MEMFW_TEST_HOOK_DELAY_MS=60000 (assembly never ends)
    # AND the context import takes `import_delay` seconds (< --timeout)
    env = {
        S.TESTING_ENV: "1",
        S.HOOK_DELAY_ENV: "60000",
        IMPORT_DELAY_ENV: import_delay,
    }
    proc = h.hook(
        command,
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--timeout",
        timeout,
        env=h.env(**env),
        pythonpath=slow_import_path(tmp_path),
    )
    # THEN degraded timeout, and the whole process ends within timeout + 1.0 s
    S.assert_degraded(proc, "timeout", command=command)
    S.assert_within(
        proc,
        float(timeout) + 1.0,
        f"{command} --timeout {timeout}, {import_delay} s import, endless assembly",
    )


# -- r4 (2026-12-07) ------------------------------------------------------------------
# 规划方第 4 轮澄清（spec 末尾）：导入可以不计入组装预算，但总墙钟 SHALL ≤ 超时 + 1.0 秒；
# 「导入本身拖到总上限附近时，按 timeout 降级并在总上限内退出」。
# 规划方裁定 Q31：记录写入 SHALL 有自己的时间预算，从「超时 + 1.0 秒」的墙钟余量里切出，
# 不少于 300 ms；「记录预算用尽」只允许出现在比 Q31 负载探针更极端的环境里。
# 所以慢导入下按 timeout 降级时，degraded.jsonl 里仍要有恰好一条 timeout 记录。


@pytest.mark.parametrize(
    ("import_delay", "timeout"),
    [("0.9", "2"), ("1.5", "2"), ("0.9", "5"), ("4.0", "5")],
    ids=[
        "import-0.9-timeout-2",
        "import-1.5-timeout-2",
        "import-0.9-timeout-5",
        "import-4.0-timeout-5",
    ],
)
@pytest.mark.parametrize("command", ASSEMBLING_COMMANDS)
def test_slow_import_timeout_still_writes_its_record(
    harness: Any, tmp_path: Path, command: str, import_delay: str, timeout: str
) -> None:
    """
    Requirement: degraded 记录（规划方裁定 Q31：记录预算 ≥ 300 ms，切自墙钟余量）
    Scenario: 慢组装被截断（导入慢时也一样）
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN the same slow import + endless assembly as the wall-clock test above
    env = {
        S.TESTING_ENV: "1",
        S.HOOK_DELAY_ENV: "60000",
        IMPORT_DELAY_ENV: import_delay,
    }
    proc = h.hook(
        command,
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--timeout",
        timeout,
        env=h.env(**env),
        pythonpath=slow_import_path(tmp_path),
    )
    S.assert_degraded(proc, "timeout", command=command)
    S.assert_within(
        proc,
        float(timeout) + 1.0,
        f"{command} --timeout {timeout}, {import_delay} s import, endless assembly",
    )
    # THEN exactly one record, reason timeout, in $XDG_STATE_HOME/memfw/hooks
    rows = S.read_degraded(h.state_dir)
    assert [row.get("reason") for row in rows] == ["timeout"], (
        f"a slow-import timeout must still leave exactly one `timeout` record "
        f"(Q31: the record keeps >= 300 ms of the timeout + 1.0 s slack): rows={rows}\n"
        f"{proc.explain()}"
    )


@pytest.mark.parametrize("command", ASSEMBLING_COMMANDS)
def test_import_past_the_timeout_degrades_within_the_wall(
    harness: Any, tmp_path: Path, command: str
) -> None:
    """
    Requirement: 硬超时（第 4 轮澄清：导入本身拖到总上限附近时按 timeout 降级、在总上限内退出）
    Scenario: 慢组装被截断
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN the import alone takes 2.8 s with --timeout 2 (total bound 3.0 s); no assembly delay
    proc = h.hook(
        command,
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--timeout",
        "2",
        env=h.env(**{IMPORT_DELAY_ENV: "2.8"}),
        pythonpath=slow_import_path(tmp_path),
    )
    S.assert_degraded(proc, "timeout", command=command)
    S.assert_within(proc, 3.0, f"{command} --timeout 2, 2.8 s import")
    rows = S.read_degraded(h.state_dir)
    assert [row.get("reason") for row in rows] == ["timeout"], f"rows={rows}\n{proc.explain()}"


# -- r5 (2026-12-07) ------------------------------------------------------------------
# 规划方第 5 轮澄清（spec 末尾，依据 T6 r4 的 N5/N6）：组装截止 = 启动 + 超时 + 0.4 s；
# 降级记录写入截止 = 组装截止 + 不少于 0.3 s；总上限仍是超时 + 1.0 s。「任何按 timeout
# 降级的路径（包括导入慢、组装未开始）都 SHALL 写恰好一条降级记录。」
# 上面 r4 的 8 项只覆盖 --timeout 2 / 5。T6 r4 的 N5 现场样本是短超时：导入 1.1 s 配
# --timeout 0.2（组装还没开始），r4 上同样 records=[]。这里补短超时这一档：导入至少比
# 「超时 + 0.4 s」长 0.5 s，所以降级是确定的，不依赖机器负载；只断言降级、墙钟和恰好一条记录，
# 不断言内部的 0.4 / 0.3 常数。


@pytest.mark.parametrize(
    ("import_delay", "timeout", "assembly_delay_ms"),
    [("1.1", "0.2", None), ("1.1", "0.2", "60000"), ("1.5", "0.5", None), ("1.5", "0.5", "60000")],
    ids=[
        "import-1.1-timeout-0.2",
        "import-1.1-timeout-0.2-endless-assembly",
        "import-1.5-timeout-0.5",
        "import-1.5-timeout-0.5-endless-assembly",
    ],
)
@pytest.mark.parametrize("command", ASSEMBLING_COMMANDS)
def test_short_timeout_slow_import_writes_exactly_one_record(
    harness: Any,
    tmp_path: Path,
    command: str,
    import_delay: str,
    timeout: str,
    assembly_delay_ms: str | None,
) -> None:
    """
    Requirement: degraded 记录（第 5 轮澄清：任何按 timeout 降级的路径都写恰好一条）
    Scenario: 慢组装被截断（导入慢、组装未开始时也一样）
    """
    h = harness
    vault = h.vault(C.orchid_and_basalt())
    # GIVEN the context import alone outlasts timeout + 0.4 s by at least 0.5 s
    env = {IMPORT_DELAY_ENV: import_delay}
    if assembly_delay_ms is not None:
        env.update({S.TESTING_ENV: "1", S.HOOK_DELAY_ENV: assembly_delay_ms})
    proc = h.hook(
        command,
        "--root",
        vault,
        "--agent",
        S.MARK_AGENT,
        "--timeout",
        timeout,
        env=h.env(**env),
        pythonpath=slow_import_path(tmp_path),
    )
    # THEN degraded timeout within timeout + 1.0 s, and exactly one `timeout` record
    S.assert_degraded(proc, "timeout", command=command)
    S.assert_within(
        proc, float(timeout) + 1.0, f"{command} --timeout {timeout}, {import_delay} s import"
    )
    rows = S.read_degraded(h.state_dir)
    assert [row.get("reason") for row in rows] == ["timeout"], (
        f"round 5: every timeout degradation writes exactly one record, also when the "
        f"import is slow and assembly never started: rows={rows}\n{proc.explain()}"
    )
