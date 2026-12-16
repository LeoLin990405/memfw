# bump-filelock-430 design

## 1. 要解决什么问题？不改会怎样？

2026-12-10 的 Dependabot 快照显示主分支存在 30 条 open 运行时告警（5 条 medium、25 条 low），全部指向基线 `uv.lock` 锁定的 `filelock==4.2.1`（基线 `pyproject.toml:13` 原声明为 `filelock>=3.15`）：

- 其中 29 条修复版本为 `4.3.0`（含 5 条 medium：`GHSA-jcf5-mpj4-xfg8`、`GHSA-cx2x-xp53-fq3w`、`GHSA-c7vg-7rqj-fjhq`、`GHSA-22wc-j8c9-7gxg`、`GHSA-fmp2-7mgr-gp5h`），1 条修复版本为 `4.2.12`（`GHSA-386w-3w6q-9c53`，Unix `FileLock` 多用户目录下可被竞争重命名的问题，直接落入 `memfw` 使用的 `filelock.FileLock` 路径）。
- 若不修复：30 条 Dependabot 告警持续保持 open；本机 `uv sync --frozen` 与按锁部署的环境停留在含 `GHSA-386w-3w6q-9c53` 的 `4.2.1`；CI（`.github/workflows/ci.yml` 的 `checks` 使用 `pip install -e '.[dev]'` 直接解析 PyPI 最新 `4.x`）与本机按锁测试环境长期存在版本漂移。

## 2. 有哪些可行方案？为什么选当前方案？

### Q1：`pyproject.toml:13` 依赖下限
- **选用方案**：将 `pyproject.toml:13` 的 `filelock>=3.15` 提升为 `filelock>=4.3.0`（并在 `uv.lock` 的 `memfw` 元数据中同步为 `>=4.3.0`）。
- **弃用方案**：
  - 仅改 `uv.lock` 不改 `pyproject.toml`：通过 `pip` 安装 `memfw` 的用户仍可能解析到受 30 条告警影响的旧版本，且 `pyproject.toml` 宣称兼容未经测试的 `3.15..4.2.x` 区间。
  - 改为 `>=4.2.12`：仅覆盖 `GHSA-386w`，仍保留其余 29 条告警的受影响区间。
- **取舍**：`memfw` 通常安装在独立 venv 或 `uv tool` 隔离环境中，提升下限与其他包冲突的概率极低。

### Q2：目标锁定版本
- **选用方案**：使用与 CI 一致的 `uv 0.13.3` 执行 `uv lock --upgrade-package filelock`，升级至解析器给出的最新 `4.x`（实测为 `4.5.3`）。
- **弃用方案**：钉死精确 `4.3.0`。
- **取舍**：CI `pip` 已测试最新 `4.x`，用户通过 `pip` 安装亦获得最新 `4.x`；本机锁定最新 `4.x` 可消除本机与 CI 的版本差异，并让本机 macOS 全量测试覆盖 Linux CI 测不到的 macOS 目录探测路径。前提是 D0 核验确认新版本 `< 5.0`、`License-Expression == MIT`、`Requires-Python` 覆盖 `3.11`/`3.14`、无新增 `Requires-Dist` 且无意外连带升级。

## 3. 请求和数据具体经过哪些步骤？状态保存在哪里？

本变更不修改任何 `src/`、`packages/` 或 `scripts/` 代码。`memfw` 对 `filelock` 的调用路径保持原样：
- 主仓库锁：`src/memfw/core/repository.py:159` 在 vault 根目录创建 `.memfw.lock`（`FileLock(str(self.root / ".memfw.lock"))`，未显式传 `mode`，与 `threading.RLock` 配合使用）。
- 发布与索引锁：`src/memfw/index/proxies.py:457`（`mode=0o600, timeout=30`）、`src/memfw/meta/staging.py:642,893`、`src/memfw/meta/review_batch.py:1460`、`src/memfw/meta/wiring.py:722` 及脚本 `scripts/mlx_local_transport.py:109`、`scripts/day3_experiment.py:571`。
- 唯一运行态行为差异（`filelock 4.5.3` Unix 后端 `_native/_unix.py:182`）：当锁文件尚未存在、`open_mode & (S_IWGRP | S_IWOTH)` 非零（包含未显式设置 `mode` 时的默认 `0o666`，以及显式含组/其他写位模式；`src/memfw/index/proxies.py:457` 显式传入 `mode=0o600` 故不触发）且允许软锁回退时，4.5.3 在打开锁文件前探测所在目录是否支持 `flock`。Linux 优先用 `O_TMPFILE` 匿名文件；macOS 无 `O_TMPFILE`，会在锁文件所在目录短暂创建 `.filelock-probe-<32hex>` 并立即 `unlink` 与 `close`，之后按 `0o666 & ~umask` 创建 `.memfw.lock`（与 4.2.1 权限位一致）。

## 4. 哪些地方可能失败？失败后如何发现、恢复或停止？

- **版本/元数据漂移或连带升级风险（D0 门禁）**：若 PyPI 出现 `>=5.0`、非 `MIT` 许可证、`Requires-Python` 剔除 3.11/3.14、新增 `Requires-Dist` 或连带升级非 `virtualenv`/`python-discovery` 包，立即 HOLD 停止交付。
- **macOS 探测文件残留或权限位变化**：若中断或文件系统异常导致 `.filelock-probe-*` 残留或 `.memfw.lock` 权限位在同 umask 下发生变化，通过 D3 的 macOS 第一次写入探测对比与两版全量测试立即发现并 HOLD。
- **回滚方法**：本卡仅改动 `pyproject.toml:13`、`uv.lock` 中 `filelock` 与 `memfw` 依赖行、静态测试 `tests/test_dependency_floors.py` 与本 `design.md`。如需回滚，只需 `git revert` 本卡提交即可将锁定版本与依赖下限还原为 `4.2.1` / `>=3.15`。

## 5. 验证计划

1. **D0 核验**：对比基线 `filelock 4.2.1` 与升级版 `4.5.3` 的 `METADATA` 及公开/Unix 后端 API，确认零破坏性变化与无连带包改动。
2. **Canon TDD 红→绿**：先编写静态测试 `tests/test_dependency_floors.py`，在基线（py3.14 与 py3.11）验证红牌；再升级 `pyproject.toml` 与 `uv.lock`，执行 `uv lock --check --offline` 与两版 `uv sync --frozen`，验证绿牌。
3. **macOS 第一次写入对比**：相同 `umask` 下在基线 venv（4.2.1）与升级后 venv（4.5.3）上分别初始化合成 vault 并写入合成记忆，确认 vault 根目录项完全一致、无 `.filelock-probe-*` 残留、`.memfw.lock` 权限位相同（py3.14 与 py3.11 各一次）。
4. **发布元数据与独立 wheel**：在基线与交付分别构建 `memfw` wheel，核对 `Requires-Dist: filelock>=4.3.0` 仅该项变化；两版 Python 运行 `tests/test_standalone_ports_wheel.py`。
5. **锁相关定向与两版全量（授权例外）**：在 py3.14 与 py3.11 运行全部锁相关定向测试、`mypy`、`ruff`，并通过 `full-run.py` 在隔离环境下各跑一次全量，完成只读对抗自审后交付。
