# ci-install-agent-native-wheel design

## Leo 批准记录（硬闸门）

- **批准原文**：`可以的`
- **批准时间**：`2026-12-13 09:02:33-06:00`（`2026-12-13 23:02:33 CST`，接续卡 `agy-083-ciwheel` 硬闸门请示后回复）
- **批准范围**：修改 `.github/workflows/ci.yml` 的 `checks` 任务（在第 19 行安装与第 20 行运行 `run-pytest.py` 之间插入 `memfw-adapter-agent-native` 安装与导入探测），并同 PR 带入静态回归测试 `tests/test_ci_agent_native_install.py` 与本 `design.md`（按卡 Q1 推荐）。

## 1. 要解决什么问题？不改会怎样？

1. 〔事实〕基线 `v0.8.2`（`4438e615a4101b458a3a5213ad396710e2806d48`）下，`.github/workflows/ci.yml:19` 的 `checks` 任务仅执行 `pip install -e '.[dev]' ./packages/memfw-catalog-contract ./packages/memfw-catalog`，未安装独立非 workspace 适配器包 `packages/adapters/memfw-adapter-agent-native`。
2. 〔事实〕`tests/acceptance/add-native-hooks/` 中的 50 条能力声明相关用例通过 `anh_support.py:241-256` 的 `agent_native_adapter_missing()` 守卫检测 `memfw` 同目录解释器能否导入 `memfw_adapter_agent_native`，缺包即以退出码 0 静默 skip。因此 CI 照搬基线时这 3 个能力测试文件表现为 `24 passed, 50 skipped`（从未在 Linux GitHub Runner 上真实执行）。
3. **不改的后果**：`memfw hook capabilities` / `print-config` 的实现或适配器包一旦退化，GitHub `checks` 门禁依然亮绿，形成持续漏检。

## 2. 有哪些可行方案与选型？

1. **安装位置选型：`ci.yml` vs `.github/scripts/run-pytest.py`**（卡 Q3）：
   - 选用在 `.github/workflows/ci.yml` 的 `checks` 任务显式插入步骤；不改 `run-pytest.py`。理由：`run-pytest.py` 职责是隔离计时节点并运行 pytest，不应耦合包安装；写在 `ci.yml` 直观可见，回滚也只需 revert 本次提交。
2. **安装方式选型：`--no-deps` vs 带依赖安装**（卡 Q2）：
   - 选用 `pip install --no-deps ./packages/adapters/memfw-adapter-agent-native`。理由：适配器将 `PyYAML` 固定为 `==6.0.3` 且以 `hatchling==1.33.0` 构建，而 CI 的 `pip install -e '.[dev]'` 未锁版本时可能解析到更高版本（例如 12-10 CI 式 venv 中的 `6.0.4`），带依赖安装会把整个 `checks` 环境的 `PyYAML` 降级并波及无关用例；主仓库 `memfw` 本身已声明 `PyYAML` 运行依赖，且本地整合全程使用 `--no-deps` 安装验证。代价：CI `checks` 不检验适配器精确 pin，该职责留给 `standalone-wheels` 任务或后续专项。
3. **目录直装 vs 先构建 wheel**：
   - 选用 `pip install --no-deps ./packages/adapters/memfw-adapter-agent-native`。`pip` 会经 PEP 517（构建隔离拉取 `hatchling==1.33.0`）就地构建 wheel 并安装到同一环境，无需维护额外临时 `RUNNER_TEMP` 产物路径与清理逻辑。
4. **失败暴露机制（装不上不静默 skip）**：
   - 紧接着新增导入探测步骤，定位当前 `memfw` 可执行文件同目录解释器并用 `-I` 隔离导入 `memfw_adapter_agent_native`（与 `anh_support.py:245-252` 完全同源）。一旦安装失败或未落到 `memfw` 所在 venv，该步骤直接非 0 退出拦住 CI，绝不让 50 条用例重新变成静默 skip。
   - 不采用在守卫 `anh_support.py` 新增 `MEMFW_REQUIRE_AGENT_NATIVE=1` 开关（卡 Q4）：验收套件已冻结，改守卫需要作者重冻 `MANIFEST`；导入探测 + 静态测试 `tests/test_ci_agent_native_install.py` 已分别拦截运行时缺包和日后误删步骤两类退化。

## 3. 请求/构建流与状态在哪里？

1. `checks` 任务依次执行：
   - 第 19 行：`pip install -e '.[dev]' ./packages/memfw-catalog-contract ./packages/memfw-catalog`；
   - 新增安装步：`pip install --no-deps ./packages/adapters/memfw-adapter-agent-native`；
   - 新增探测步：通过 `memfw_bin="$(command -v memfw)"` 定位 `$(dirname "$memfw_bin")/python -I -c "import memfw_adapter_agent_native"`；
   - 原第 20 行（之后顺延）：`python .github/scripts/run-pytest.py`。
2. `memfw-adapter-agent-native` 随 checks Runner Python 环境一同销毁，不写仓库或任何持久化目录，不碰 `standalone-wheels` 任务，不修改 `pyproject.toml` 或 `uv.lock`。

## 4. 哪些地方可能失败？如何发现、恢复或停止？

- **可能失败点**：
  1. `hatchling==1.33.0` 在 PEP 517 构建隔离期无法从 PyPI 获取；
  2. 安装未落进 `command -v memfw` 对应的同一 Python 环境，或依赖版本与主环境冲突；
  3. 未来有人误删或挪动 `ci.yml` 中新增步骤（将导致静默恢复 50 skip）；
  4. Linux Runner 上此前从未跑过的 50 条 hooks 用例中某个别测试存在 Linux 平台差异。
- **发现与恢复**：
  - 情形 1/2：新增安装步与导入探测步直接非 0 报错中断 job，不进入 pytest；
  - 情形 3：新增静态回归测试 `tests/test_ci_agent_native_install.py` 在 `ruff` + `pytest` 门禁中直接标红报警；
  - 情形 4：需等 Leo 推送 PR 后观察真实 GitHub Actions `checks` 日志逐条归因；如确需紧急回滚 CI，直接 `git revert` 本提交即可恢复 v0.8.2 原有行为（无运行时开关需要维护）。

## 5. 用什么测试验证？证明了什么，还有什么没验证？

- **已在本机验证**：
  1. `tests/test_ci_agent_native_install.py` 在基线 `ci.yml` 失败（红）、在修改后 `ci.yml` 通过（绿），覆盖 Python 3.14 与 3.11；
  2. 本地 Python 3.11 CI 式对照环境（`civenv-ctrl` 与 `civenv`）：`pip freeze` 对比证明仅新增 `memfw-adapter-agent-native` 一行且其余全部依赖（含 `PyYAML`）版本零变化；未装适配器时 `50 skipped` 且探测步非 0；装后探测步退出 0，3 个 hooks 测试文件在清代理、`env -i`、`CI=true GITHUB_ACTIONS=true` 下 `74 passed` 且 0 条因缺适配器被 skip；
  3. 定向（`test_ci_agent_native_install.py`、`test_standalone_ports_wheel.py`、`test_082_int_anh_guard.py`、`tests/acceptance/add-native-hooks/`）双版 Python 通过、`ruff check .`、`ruff format --check`、`mypy` 与 py3.14 隔离全量。
- **尚未验证（〔待验证〕）**：
  - Linux GitHub Runner 上的实际 PR/push CI 执行（需 Leo 推送本分支开「只改 CI」PR 后观察真实 `checks` 日志，确认 `skipped` 比 v0.8.2 的 168 少 50、`passed` 多 50、`failed=0`，且 `standalone-wheels` 保持不变）；
  - Gitea 镜像 CI 是否也读取 `.github/workflows/ci.yml`（仓库无 `.gitea/` 目录）。
