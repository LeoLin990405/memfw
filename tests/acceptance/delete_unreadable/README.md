# delete_unreadable：`delete --apply` 遇到 vault 里读不到的条目

黑盒验收套件，对应 change `fix-delete-apply-unreadable-traceback`（memfw 0.8.3-a，卡 `agy-delerr`）。
规格：收件箱草稿 `openspec-draft/changes/fix-delete-apply-unreadable-traceback/`
的 `proposal.md` 与 `specs/memory-delete/spec.md`（3 条 Requirement、12 个 Scenario，按行首
`^### Requirement` / `^#### Scenario` 计数）。

## 黑盒约定

- 只通过子进程调用 `memfw`（以及建 bm25s 派生库用的 `memfw-adapter-bm25s`），只看退出码、
  stdout/stderr 的原始字节和磁盘上的文件。不 import memfw，不读 `src/`、`packages/`。
- 每个测试在 pytest 的 `tmp_path` 下自建世界：HOME（XDG 目录都在里面）、TMPDIR、vault、vault 外的
  `outside/`。子进程环境去掉全部 `MEMFW_*` 与代理变量，`NO_PROXY='*'`，`COLUMNS=80`，去掉强制着色
  的变量，stdio 用 UTF-8。数据全部是编造的（记忆 `m-del`、`m-keep`）。
- 「强制着色的变量」按已装的 typer（0.27.3、0.29.3）与 rich（15.0.0）源码实际读取的列出，见
  `delerr_support._TERMINAL_VARS`；其中包括 GitHub Actions 自带的 `GITHUB_ACTIONS`（typer 见到它就按终端
  输出，带 ANSI 颜色码）。0.8.3 发布 PR 的 CI 上 S11 曾因此与金样不符；去掉后子进程回到录金样时的条件
  （stderr 是管道、不是终端）。与金样比的仍是原始字节；只有子串检查（`assert_no_leak`：Traceback、
  路径、条目名）先去掉 ANSI 转义序列再查，免得颜色码把要查的词拆开而漏检。
- 夹具世界：`init` + `m-del` + `m-keep`，再用公开命令建好派生库（`memory-related-build`、
  `catalog build`、`index rebuild`、`corroboration rebuild`、`memfw-adapter-bm25s build`）。
- 「快照」= vault 下全部条目（含隐藏文件、`.pending.json`）+ 沙箱 HOME 下全部条目（bm25s、
  corroboration 等 vault 外派生库都在这里）：相对路径、类型、权限位、普通文件 sha256、符号链接文本
  （不跟随）。比较前先恢复场景改过的权限。
- 权限场景：非 root 运行；root 下 `pytest.skip`（规格要求）。每个 chmod 都经 `World.chmod` 记账，
  用例里 `World.restore()` 复原，夹具收尾再把整个沙箱改回可删除（即使用例中途失败）。
- 每个构造先断言前置条件成立（例如「stat 成功、读内容 EACCES」「lstat 成功、stat EACCES」），
  文件系统不执行权限位时会响亮地失败，不会静默通过。

## 文件

| 文件 | 作用 |
|---|---|
| `delerr_support.py` | 子进程、环境隔离、World 夹具、快照、构造（`prepare_*`）、前置条件与断言 |
| `delerr_goldens.py` | v0.8.2 上录制的金样（原样粘贴，出处写在文件头） |
| `delerr_capture.py` | 重新录制金样的脚本（不是测试，pytest 不收集） |
| `conftest.py` | `world` 夹具 |
| `test_delerr_r1_content_unreadable.py` | Requirement 1，S1–S4 |
| `test_delerr_r2_metadata_unreadable.py` | Requirement 2，S5–S9 |
| `test_delerr_r3_unchanged_paths.py` | Requirement 3，S10–S12 |

## 场景 → 测试

| # | Requirement / Scenario | 测试 | root 下 |
|---|---|---|---|
| S1 | R1 权限 0000 的记忆文件 | `test_s01_memory_file_mode_0000` | skip |
| S2 | R1 指向 0000 文件的符号链接 | `test_s02_symlink_to_mode_0000_file` | skip |
| S3 | R1 恢复权限后删除成功 | `test_s03_delete_succeeds_after_restore` | skip |
| S4 | R1 concepts 下读不到的文件照旧不挡删除 | `test_s04_unreadable_concept_does_not_block` | skip |
| S5 | R2 符号链接的目标在 0000 目录里 | `test_s05_symlink_target_in_mode_0000_dir` | skip |
| S6 | R2 有 r 无 x 的目录 | `test_s06_read_but_no_search_dir` | skip |
| S7 | R2 0000 目录照旧静默跳过 | `test_s07_mode_0000_dir_still_skipped` | skip |
| S8 | R2 悬空符号链接照旧跳过 | `test_s08_dangling_symlink_still_skipped` | 运行 |
| S9 | R2 元数据可读但内容读不到的条目不算跳过 | `test_s09_stat_ok_but_content_unreadable_is_not_skipped` | skip |
| S10 | R3 正常删除与 dry-run 金样 | `test_s10_golden_dry_run`、`test_s10_golden_apply` | 运行 |
| S11 | R3 不存在的 id | `test_s11_nonexistent_id` | 运行 |
| S12 | R3 读不到的文件与不存在的 id 同时出现 | `test_s12_unreadable_file_and_nonexistent_id` | skip |

共 13 条测试。

失败关闭形态（S1、S2、S9、S12）逐条断言：stdout 为空；stderr 恰为 `error: vault_unreadable\n`；退出码 2；
输出不含 `Traceback`、不含 `/` 开头的路径、不含本测试自建的 vault / 沙箱 / HOME / TMPDIR / 仓库 /
venv 的真实绝对路径（先去掉换行与制表框字符再做子串检查，防止被折行的路径漏检）、不含读不到的条目名；
不留 `.pending.json`；`m-del` 仍在；vault 与 HOME 快照前后相同。

## 怎么跑

在仓库根目录：

```bash
MEMFW_VENV=<py3.14 venv> tests/acceptance/run_at_ref.sh delete_unreadable <ref> -p no:xdist -rfE
MEMFW_VENV=<py3.11 venv> tests/acceptance/run_at_ref.sh delete_unreadable <ref> -p no:xdist -rfE
```

规格要求「两版 Python 结果相同」：同一套测试在两个解释器上各跑一次，期望值相同，每条场景只有
唯一的期望结果，所以两版都绿即两版一致。

S12（r2 修订）：规格原文允许「不存在的 id」输出或一行 `error: vault_unreadable` 二选一；规划方
2026-12-15 裁定（T 的 QUESTION [1]，审计 M-1）定为唯一结果 `error: vault_unreadable`、退出码 2，
本套件按此断言，与 S1 同一组失败关闭断言，不再接受「不存在的 id」输出。实际输出的形态仍记成 junit
测试套件属性 `s12_branch`（`nonexistent` / `vault_unreadable` / `other`），只作记录，不参与判定。

## 预期结果

- `v0.8.2`（4438e615），py3.14：S1、S2、S9、S12 失败（断言「输出含 Traceback」），其余 9 条通过。
- `v0.8.2`，py3.11：上面 4 条再加 S5、S6 失败（py3.11 的 `is_file()` 对 EACCES 抛错，同样是
  「输出含 Traceback」），其余 7 条通过。
- 交付提交：两版都 13 条通过。

## 金样

`delerr_goldens.py` 的值由 `delerr_capture.py` 在 `v0.8.2` 上录制（py3.14.8 与 py3.11.16 各一次，
macOS/APFS，非 root），原样粘贴。除 `link_into_locked_dir_apply`、`read_only_dir_apply` 外两版完全
相同；这两条在 v0.8.2/py3.11 上是 traceback，按规格取 v0.8.2/py3.14 的录制作为两版共同期望。

重新录制（在 v0.8.2 的检出里）：

```bash
PYTHONPATH=<suite dir>:<checkout>/src:<checkout>/packages/*/src:<checkout>/packages/adapters/*/src \
MEMFW_BIN=<venv>/bin/memfw <venv>/bin/python <suite dir>/delerr_capture.py <新的空目录>
```

## 已知边界

- 只在 macOS/APFS 上实测过；Linux 上 chmod 语义相同，但没有跑过。
- 套件只覆盖 `delete`（规格范围）；其他写命令、只读 vault 上的 `graph rebuild` 与 corroboration
  重建遇到读不到的条目时的输出不在本套件断言范围内。
- `delete --dry-run` 遇到读不到的条目：规划方 2026-12-15 裁定（T 的 QUESTION [2]）不在本 change
  范围、行为不变，本套件不断言。
