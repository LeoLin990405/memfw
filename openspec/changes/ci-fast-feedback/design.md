# ci-fast-feedback design

CI 提速第一步。只改 `.github/workflows/ci.yml`、`.github/scripts/run-pytest.py`、两份 README 的 CI 一行，并新增 `tests/test_ci_pytest_scope.py`。不改 `src/`、`packages/` 和已冻结的 `tests/acceptance/**`。第二步（按文件分片到多台 runner）另开 change。

## 1. 要解决什么问题？不改会怎样？

〔事实〕0.8.3 之后，每轮 `checks` 约 2 小时 10 分。PR #133 那一轮里，各步用时是：

- 安装 34 秒；
- `run-pytest.py` 7846 秒；
- ruff 加 mypy 共 7 秒。

pytest 占了 99.5%。

〔事实〕时间集中在少数测试上。本地 Python 3.11 完整跑一遍的 junit 计时：23285 条测试里，最慢的 10 条占总时间的 37%。用时不到 0.1 秒的 18387 条，加起来只有 286 秒。最慢的一条是 `fix-cjk-short-term-scoring/test_latency_gate.py::test_the_10k_section_latency_is_recorded`，本地 1198 秒。CI 日志里，跑到 15% 处有一段 2015 秒没有输出；按文件顺序和本地计时推断，就是这一条。这一点是推断，CI 上没有逐条计时。

〔事实〕这条测试按规格只测量、记录，不作为门（spec 原文：「10,000 可见节规模 SHALL 测量并记录，但不作为门」）。它只在 `MEMFW_LATENCY_GATE_RECORD` 有值时，才把记录写到指定位置。CI 从没设过这个变量，记录写进 pytest 的临时目录，跑完就丢了。

〔事实〕另外两处浪费：

- 原来 `on: push` 和 `on: pull_request` 都不加限制，同一个 PR 提交会跑两轮；
- ruff 和 mypy 排在 pytest 后面。2026-12-16 mypy 2.5.0 发布后，两条新类型错误要等 2 小时 10 分才看得到，main 因此红了一轮。

不改的后果：

- 每个 PR 至少等 2 小时 10 分；
- 类型和格式问题也要等这么久才报出来；
- runner 用量是需要的两倍；
- 10k 规模的时延数字一直没有留下来。

## 2. 有哪些可行方案？为什么选当前方案？

1. **类型和格式检查提前出结果。** 选用新增并行任务 `lint`，跑和 `checks` 末尾完全相同的安装、ruff 和 mypy。`checks` 本身照旧保留这几步：main 的分支保护只要求 `checks` 这一项，从 `checks` 里拿掉它们，类型错误就可能不被要求通过。
   - 不选「把 ruff、mypy 挪到 `checks` 的 pytest 前面」：那样类型一出错，pytest 结果就看不到了，修完还得再等 2 小时。
   - 重复的代价是一台 runner 跑约 1 分钟，不增加等待时间。第二步会改由一个汇总的 `checks` 依赖 `lint`，到时去掉重复。
2. **避免重复运行。** push 只在 `main` 和 `v*` tag 上触发；PR 由 `pull_request` 负责。再加 `concurrency`：同一个 PR 有新提交时，取消它还在跑的旧一轮；其他运行各自一组，不会互相取消。
   - 代价：推到既不是 main、也没开 PR 的分支，不再跑 CI。需要时可以开 PR，或者手动触发（`workflow_dispatch`）。
3. **10k「只记录」测试不进每个 PR。** `run-pytest.py` 增加 `--scope`：
   - `pr`：跳过这条；
   - `full`：跑这条，而且是单独一个 pytest 进程，并把 `MEMFW_LATENCY_GATE_RECORD` 指到 `--record-dir`。
   - workflow 在夜间（`schedule`）、手动（`workflow_dispatch`）、tag 这几类运行中用 `full`，其余用 `pr`。`full` 时把记录目录作为 artifact 上传，保留 90 天。
   - 默认 scope 是 `full`：不带参数调用时什么都不少跑，漏传参数只会变慢，不会少测。
   - 不选「把这条改小或删掉」：它在已冻结的验收套件里（`MANIFEST.sha256`），改它要走验收流程，而且规格要求测这个规模。
4. **以后能看到最慢的测试。** 跑剩余测试的那个进程加上 `--durations=25`，每轮日志都列出最慢的 25 条。这样第二步分片时有 CI 上的真实计时，不必再靠本地推算。

## 3. 请求与数据流、状态保存位置

- 触发：
  - PR 提交 → `pull_request` 运行，`PYTEST_SCOPE=pr`；
  - 合并到 main → `push` 运行，`pr`；
  - 推 `v*` tag → `push` 运行，`full`；
  - 每天 09:23 UTC 在 main 上 → `schedule` 运行，`full`；
  - 手动 → `workflow_dispatch`，`full`。
- `checks` 任务：`run-pytest.py --scope "$PYTEST_SCOPE" --record-dir "$RUNNER_TEMP/latency-records"`。
  1. 先收集一遍，确认 10 个计时节点和 1 个只记录节点各恰好出现一次。缺了或重复了，返回 2 并失败。
  2. 10 个计时节点逐个单独跑（同原来）。
  3. `full` 时，只记录节点单独跑；子进程环境里 `MEMFW_LATENCY_GATE_RECORD=<record-dir>/cjk-latency-gate.json`，测试会写出 `cjk-latency-gate-10k.json`。`pr` 时只打印一行「本 scope 不跑」。
  4. 其余测试在一个进程里跑：排除前两类节点，加 `--durations=25`。
  5. 任一步非 0，整体返回 1。
- 状态：
  - 只记录的数字在 artifact `latency-records` 里；
  - 其余没有新增状态；
  - 剩余测试的进程不设置这个环境变量，和原来一样。

## 4. 可能失败的地方、如何发现、恢复或停止

- **只记录节点被改名或删除**：收集校验报「missing」并点名，CI 失败。另有单测核对这个节点在测试文件里存在。
- **workflow 漏传 `--scope`**：默认 `full`，只会多跑，不会少测。
- **夜间运行失败没人看到**：GitHub 会通知；发版前要确认最近一次夜间运行或 tag 运行是绿的，这条写进第二步的发版清单。
- **`schedule` 的已知限制**：
  - 只在默认分支的 workflow 生效，所以本 PR 合并后才开始；
  - 仓库 60 天没有活动会自动停用。
- **取消旧运行误伤**：分组只按 PR 号；其他运行用 `run_id` 各自成组，main 上的运行不会被取消。
- **`lint` 和 `checks` 结果不一致**：两边的命令和安装由单测逐行比对，必须相同。

## 5. 用什么测试验证？结果能证明什么，还有什么没验证？

- `tests/test_ci_pytest_scope.py`：
  - `run-pytest.py` 的收集校验（缺失、重复、正常三种情况）；
  - 两种 scope 下各会执行哪些命令；
  - 只记录节点的子进程环境；
  - 只记录节点失败时整体失败；
  - 非法 scope 被拒绝；
  - `ci.yml` 的触发条件、取消规则、scope 表达式、上传条件，以及 `lint` 和 `checks` 的命令一致。
- 原有的 `tests/test_ci_agent_native_install.py` 和 `tests/test_standalone_ports_wheel.py` 中的 CI 检查照旧通过。
- 端到端：在开发机上走 `run-pytest.py` 自己的代码路径，用真实测试集收集，再单独跑 10k 节点并设上记录目录，确认记录文件确实写出。
- 还没验证、要看 CI 才知道的：
  - PR 这一轮的实际等待时间降了多少（预计少 30 分钟上下）；
  - `lint` 是否几分钟内出结果；
  - `workflow_dispatch` 加 `full` 那一轮的 artifact 能否正常上传。
