# unify-sqlite-snapshot 验收套件（黑盒金样，独立测试者 Claude）

依据：卡片 `agy-083-sqlitesnap`（change `unify-sqlite-snapshot`，没有 OpenSpec 草稿，卡片即规格）的
「Why」「验收场景」「测试要求」「T 验收」「待决问题」；卡内 QUESTION Q1–Q4 由规划方按推荐答案定稿
（2026-12-15）。只经公开入口观察：`memfw` CLI（`init`、`add`、`graph rebuild`、`memory-related-build`、
`graph health --json`、`working read`）和 `memfw-mcp` stdio 服务（`working_update`、`working_read`、
`memory_context`、`conversations_handoff`）。不读 `src/`、`packages/`、开发者的 design.md 与报告。
投影和工作图存储只从外面动：外部 `sqlite3` 切日志模式、持写锁、旁放 `-wal`、换成符号链接、改头部字节、
改权限位。数据全部合成（`m-000`…`m-023`、`zorpq` / `quilma`、`合成目标甲`）。

## 怎么跑

```sh
# 在仓库根目录；两版解释器各一遍
MEMFW_VENV=<repo>/.venv    tests/acceptance/run_at_ref.sh unify-sqlite-snapshot <ref> -p no:xdist -rfE
MEMFW_VENV=<repo>/.venv311 tests/acceptance/run_at_ref.sh unify-sqlite-snapshot <ref> -p no:xdist -rfE
# 或者在被测检出里直接跑（产品取自该检出的 venv）
.venv/bin/python -m pytest tests/acceptance/unify-sqlite-snapshot -q -p no:xdist
```

跑之前把 `HOME`、`XDG_*`、`TMPDIR` 指到临时目录，`NO_PROXY='*'`，清掉 `MEMFW_*` 和 `*_PROXY`。
套件自己给每个 `memfw` / `memfw-mcp` / 写者子进程一个干净环境（`sqlitesnap_support.Sandbox.env`）：
`HOME` 和四个 `XDG_*`、`TMPDIR` 都指到用例自己的临时目录，去掉代理、`MEMFW_*`、`FLEET_*`，
设 `NO_COLOR=1`、`TERM=dumb`、`COLUMNS=80`、`PYTHONWARNINGS=ignore`（解释器警告随版本不同，不属于被比较的
产品输出）、`MEMFW_USAGE_SIGNAL=0`（与 WG 套件相同，关掉用量记录，免得只读入口被无关写入误伤）。
全套 42 项，在负载 30–40 的机器上一版解释器约 2 分钟。

## 金样

* **录在 `v0.8.2`（`4438e615`）上**，交付提交上比较：
  ```sh
  git worktree add --detach /tmp/base v0.8.2      # 任一临时检出
  <repo>/.venv/bin/python tests/acceptance/unify-sqlite-snapshot/record_goldens.py --tree /tmp/base --record
  <repo>/.venv311/bin/python tests/acceptance/unify-sqlite-snapshot/record_goldens.py --tree /tmp/base --check
  ```
  `--tree` 指被测检出：脚本像 `run_at_ref.sh` 一样把 `PYTHONPATH` 指到它的 `src/`、`packages/*/src`，产品代码取自
  该检出；脚本和 `sqlitesnap_support` 自己不 import `memfw`。`--record` 不在 `4438e615` 上就拒绝（`--allow-other-ref`
  才放行）。`--check` 重测全部用例并与金样逐字段比较，不同就退出 1。
* **存放方式：内嵌成 `.py` 模块 `sqlitesnap_golden.py`**（`GOLDEN_JSON` 原样 JSON 字符串 + `RECORDED` 元数据）。
  理由：`run_at_ref.sh` 只把套件目录下的 `*.py` 拷进临时 worktree，`Path(__file__)` 在那里找不到别的文件；
  内嵌模块随套件一起被拷走，不需要额外的环境变量，`MANIFEST.sha256` 也直接覆盖它。不要手改，重录即可。
* **解释器**：`v0.8.2` 上 py3.14 录、py3.11 `--check` 得 `identical: 37 cases`，py3.14 再 `--check` 一次也
  `identical`（测量稳定）。两版金样逐字节相同，所以只存一份；`RECORDED["recorded_with"]` 记录录制所用的版本。
  两个 venv 的 SQLite 都是 3.53.1；换了 SQLite 大版本或解释器后若 `--check` 不再 identical，按解释器分开存。
* 同一个用例函数（`sqlitesnap_support.run_case(case_id, …)`）既给录制脚本用也给测试用，录制与比较不会漂移。

### 归一化（逐个字段）

只在 `normalize_text` / `normalize_value` 两处做，其余字节原样比较：

| 字段 | 出现在 | 处理 | 为什么 |
|---|---|---|---|
| `projected_at` 的值 | `graph health` stdout | 原文里 `"projected_at": "<ISO>"` 的值换成 `"<ts>"`，空格、键序、数字都不动 | 文档定义为投影文件 mtime（UTC），每次建投影都变 |
| `created_at`、`updated_at` | `working_read`、`memfw working read`、handoff 的 `source` | 换成 `<created_at>` / `<updated_at>`（CLI 原文里换成 `<ts>`） | 节点经 MCP 写入，MCP 没有公开的固定时钟（`--now` 只属于 CLI） |
| `generated_at` | `memory_context` | 换成 `<generated_at>` | 每次调用的时钟 |
| 以 `_ms` 结尾的数值 | 任何 MCP 应答 | 换成 `0` | 耗时（本套件的应答里实际没有出现） |
| 用例临时目录、隔离 HOME 的绝对路径 | 任何输出 | 换成 `<WORK>` / `<HOME>` | 每次运行不同；实测金样里一次都没有出现（产品不回显路径） |

MCP 应答按 WG 套件的规则比较：解析 JSON、只做上面的遮盖、再按 `sort_keys` 规范化后比较；`graph health` 与
`memfw working read` 比较原文（逐字节，除上表字段）、stderr 原文和退出码。录制脚本和自检测试都会拒绝含有
未遮盖时间戳（合成会话里固定的 `2026-01-05T10:00:00Z` / `10:01:00Z` 除外）、`/Users/`、`/home/`、`/tmp/`、
`/private/`、`/var/folders/`、本机主机名或用户名的金样。

## 用例与场景

| 需求 / 场景（卡片） | 测试 | 用例数 | 夹具 |
|---|---|---|---|
| graph health 的快照读法不变 / 正常投影 | `test_graph_health_snapshot.py::test_scenario_normal_projections` | 2 | `delete`：两个投影都是 DELETE 模式且完整；`wal`：两个投影都切到 WAL，已提交的事务（删掉 4 个记忆的边）只在 `-wal` 里 |
| 同上 / 活跃写者持锁 | `::test_scenario_active_writer_holds_lock` | 12 | related、typed 各一组：外部写者 `cache_size=2` + `BEGIN IMMEDIATE`，把边改成 `note` 并插入填充行迫使溢出，日志模式 MEMORY / OFF / DELETE / TRUNCATE / PERSIST；另有 WAL + `locking_mode=EXCLUSIVE` 已提交并持锁 |
| 同上 / 旁置 WAL | `::test_scenario_stray_wal` | 10 | related、typed 各五组 (a)–(e)：主库头 `01 01`，旁放捐赠库生成的 `-wal` |
| 同上 / 拒绝符号链接与坏文件 | `::test_scenario_symlinks_and_bad_files` | 8 | related、typed 各四组：主库是符号链接；投影切 WAL 后 `-wal` 是符号链接；头部 magic 改成 `XQLite format 3`；主库 0644 |
| 工作图快照读的结果不变 / WAL 模式存储 | `test_working_graph_snapshot.py::test_scenario_wal_store_without_side_files`、`::test_scenario_wal_store_with_side_files` | 2 | 会话 `s-1` 两个节点（`g1` goal、`f1` finding）；外部 `sqlite3` 切 WAL 并 `wal_checkpoint(TRUNCATE)`；一组删掉 `-wal`/`-shm`，一组在外部连接关闭前拷下、关闭后放回 |
| 同上 / 0400 存储 | `::test_scenario_store_mode_0400` | 1 | WAL 模式（无旁文件）且存储文件 0400 |
| 同上 / 存储不可信 | `::test_scenario_untrusted_store_symlink`、`::test_scenario_untrusted_store_foreign_sqlite` | 2 | 切 WAL 后存储换成指向副本的符号链接；或换成一个 WAL 模式、0600、只有 `zz_foreign` 表的合成 SQLite 文件 |
| 装置自检 | `test_suite_selfcheck.py` | 5 | 金样覆盖全部用例、录在 `4438e615`、无不稳定字段、归一化只遮盖文档列出的字段、每个场景都有用例 |

每条 graph 测试先比金样（exit、stdout、stderr），再直接按卡片断言：不可用的投影是
`{"status": "unavailable", "projected_at": null, "reason": "<投影>_projection_unreadable"}`、另一个投影 `ok`、
`graphs.<投影>` 为 `null`、`graphs.merged` 等于另一个投影的图（未提交事务的边没有进统计）；(b) 与 0644 两个投影都可用，
(b) 的全部指标与 DELETE 模式金样相同；WAL 组每个投影的边数都少于 DELETE 模式金样（已提交帧被应用）；stdout / stderr
不带夹具路径，stderr 不带 SQLite 细节或 traceback。`measure_health` 在命令前后对两个投影目录和 vault 做清单
（类型、大小、权限、mtime_ns、sha256 或链接目标），任何新增、删除、变化都判红。

每条 WG 测试比四个只读入口的金样：MCP `working_read`、`memory_context` v2 `slots: ["working"]`、
带 `session_ref` 的 `conversations_handoff`（会话号与 `s-1` 相同，否则 handoff 报 `working_omitted:
session_mismatch`、不附工作图），以及 CLI `memfw working read`（卡片三个调用之外加的一个只读入口）。
`measure_working` 在四个调用前后对 `working/`、整个数据根和 vault 做同样的清单；WAL / 0400 组还断言 `working/`
里恰好是存储文件（带旁文件那组再加 `-shm`、`-wal`），即没有新建 `-wal`、`-shm` 或临时文件。不可信组断言
`working_read` 与 CLI 都报 `store_unavailable`、不带路径和 traceback。

夹具自证（不成立就是夹具错误，`pytest.fail`，不算产品的红）：投影头部是 4096 页、`01 01`；写者报告的日志模式就是
要求的模式，主文件在写者持锁时已经变化，且把主文件单独拷出来能数到未提交的 `note` 行（溢出真的发生、而且带着语义
改动），普通只读连接被锁挡住；WAL 组主库头是 `02 02`、只看主文件数到原行数、加上 `-wal` 后行数变少；旁置 WAL 的
magic、格式号、页大小（同页 4096 / 异页 512）、帧数、提交帧有无都按变体核对，(e) 用 WAL 模式下的 `VACUUM`
让整库都在已提交帧里，再把主库截成 0 字节。

## red-green 排除清单（CONVENTIONS §6.1）

本套件 42 个节点全部不算「基线上该红」：

* 37 个金样节点（`test_graph_health_snapshot.py` 32 个、`test_working_graph_snapshot.py` 5 个）：按定义在 `v0.8.2`
  录、交付后比较，基线上必然是绿的；卡片对这两项需求的要求就是「与 v0.8.2 相同」。
* 5 个装置自检节点（`test_suite_selfcheck.py`）。

卡片里唯一的新行为是「WG 快照子进程不超出调用方的剩余预算」，裁定 Q4 不加测试钩子，所以不进黑盒（见下）。
本套件因此没有基线应红的节点。

## 不覆盖的（写明交给谁）

* 需求「WG 快照子进程不超出调用方的剩余预算」的三个场景（预算已用完、子进程慢于剩余预算、子进程正常时超时等于
  剩余预算）：公开入口控制不了剩余预算，Q4 定为不加 `MEMFW_TESTING` 钩子；交给开发单测（模拟子进程耗时）和审计变异
  （超时改回 5.0 → 截止单测变红）。
* 需求「只剩一份实现」：按卡片由审计在磁盘上核对，不进黑盒。
* 读到一半存储被替换：由仓库内 `before_connect_hook` 用例覆盖（卡片指明），不进黑盒。
* 非锚定模式用 `Path.lstat` 而不是 `os.stat` 这类读法细节：黑盒看不到，由 `tests/test_graph_health_wal.py`（不改一字）
  证明。
* 子进程启动耗时：不是可观察输出，交给开发者报告。

## 文件

| 文件 | 作用 |
|---|---|
| `sqlitesnap_support.py` | 共享装置：干净环境、CLI / MCP 客户端、合成 vault、投影与写者夹具、WG 夹具、归一化、用例登记表。不依赖 pytest |
| `sqlitesnap_fixtures.py` | pytest fixture（`template_base`）与金样断言。没有 `conftest.py`，免得与别的套件冲突 |
| `sqlitesnap_golden.py` | 金样（脚本生成，不要手改） |
| `record_goldens.py` | 录制 / 复核金样 |
| `test_graph_health_snapshot.py`、`test_working_graph_snapshot.py`、`test_suite_selfcheck.py` | 测试 |
| `MANIFEST.sha256` | 除自身外所有文件的 sha256；`shasum -a 256 -c MANIFEST.sha256` |
