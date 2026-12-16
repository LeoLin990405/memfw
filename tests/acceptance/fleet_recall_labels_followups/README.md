# fleet_recall_labels_followups 验收套件

change `fix-fleet-recall-labels-followups`（卡 `agy-g5f`，0.8.3-a）的黑盒验收套件。规格：
`openspec-draft/changes/fix-fleet-recall-labels-followups/specs/recall/spec.md`
（行首计数 7 条 `### Requirement`、20 个 `#### Scenario`）。

套件只通过公开入口观察被测版本：

- 命令行 `memfw`（`init`、`index rebuild`、`show`）；
- stdio JSON-RPC 服务器 `memfw-mcp --root <vault> [--fleet-compat]`（`initialize`、`tools/list`、
  `tools/call`：兼容模式的 `recall`、`memory_status`，原生的 `memory_search`、`memory_get`）；
- `vault.yaml` 与 vault 里的文件。

唯一的进程内替换是规格 tasks T1 允许的公开仓库入口 `Repository.get`（场景「写事务在读失败后立即结束也报错」），
放在 `_g5f_patched_mcp.py`：它替换 `memfw.core.repository.Repository.get` 后运行 `memfw-mcp` 的入口
`memfw.mcp.server:main`（安装包的 console script 指向它），作为独立服务器进程启动。测试本身不 import
任何 memfw 模块，不读产品源码。

数据全部合成，vault 建在 pytest 的 `tmp_path` 里；每个子进程用一次性 `HOME`、`MEMFW_CACHE_DIR` 与
`XDG_*`，并清空继承来的全部 `MEMFW_*` 与代理变量（`NO_PROXY='*'`）。不触网。

## 运行

```bash
# 任意 ref（共享 runner，只拷本目录 *.py）
MEMFW_VENV=<venv> tests/acceptance/run_at_ref.sh fleet_recall_labels_followups <ref> -p no:xdist -rfE
# 在 v0.8.2 上重录金样（打印 GOLDEN <key> <value>，不比较）
G5F_RECORD=1 MEMFW_VENV=<venv> tests/acceptance/run_at_ref.sh fleet_recall_labels_followups v0.8.2 -p no:xdist -s
```

时序类用例带 `load_sensitive` 标记（marker 在 `pyproject.toml` 已注册）。整套在本机约 2–3 分钟（load1 25–40）；
需要约 250 MB 临时磁盘（两个 60 MB 问题文件及其索引）。

## 覆盖：需求 → 场景 → 用例

| 需求 | 场景 | 用例 | v0.8.2 |
| --- | --- | --- | --- |
| 与原生 labels=true 一致 | 两个入口在 Fleet 可见的问题上逐行一致 | `test_g5f_r1_native_parity.py::test_s1_1_both_entries_agree_row_by_row_on_fleet_visible_questions` | 绿（回归） |
| 同上 | Fleet 不可见的问题只在原生出现 | `test_g5f_r1_native_parity.py::test_s1_2_a_question_fleet_cannot_return_labels_only_natively` | 绿（回归） |
| 标签失败不丢行 | 标签超时后立即重试不 busy | `test_g5f_r2_label_failures.py::test_s2_1_immediate_retry_after_a_label_timeout_is_not_busy` | 多数绿（见 G-2） |
| 同上 | 超时请求的返回时刻有界 | `test_g5f_r2_label_failures.py::test_s2_2_a_timed_out_call_returns_within_deadline_grace_and_margin` | 绿（上界本来成立） |
| 同上 | 写事务在读失败后立即结束也报错 | `test_g5f_r2_label_failures.py::test_s2_3_pending_write_that_ends_right_after_the_failed_read_is_an_error` | 红 |
| 同上 | 读不了但没有写事务时静默跳过 | `test_g5f_r2_label_failures.py::test_s2_4_unreadable_question_without_pending_write_is_skipped_silently` | 绿（回归） |
| 标签 worker 不读超过 2 MB 的文件 | 60 MB 问题文件不拖过截止 | `test_g5f_r3_large_files.py::test_s3_1_a_60_mb_question_does_not_hold_the_worker_past_the_deadline` | 红 |
| 同上 | 恰好 2 MB 的问题仍参与 | `test_g5f_r3_large_files.py::test_s3_2_a_question_of_exactly_2_mb_still_takes_part` | 绿（金样） |
| 含 %TAG 指令的问题文件交给完整解析 | %TAG 重定义前缀的问题被标出 | `test_g5f_r4_tag_directive.py::test_s4_1_a_question_that_redefines_a_tag_prefix_is_labelled` | 红 |
| 同上 | %TAG 文件解析失败时静默跳过 | `test_g5f_r4_tag_directive.py::test_s4_2_a_tag_file_that_does_not_parse_is_skipped_silently` | 绿（回归） |
| metadata worker 受截止约束 | 大 vault 上立即重试不 busy | `test_g5f_r5_metadata_deadline.py::test_s5_1_immediate_retry_on_a_large_vault_is_not_busy` | 红 |
| 同上 | 超时那次的响应与 v0.8.2 相同 | `test_g5f_r5_metadata_deadline.py::test_s5_2_the_timed_out_response_is_the_v082_response` | 绿（金样） |
| 同上 | 截止前完成时与 v0.8.2 一致 | `test_g5f_r5_metadata_deadline.py::test_s5_3_a_scan_that_finishes_in_time_answers_as_v082` | 绿（金样） |
| metadata 回滚开关 | 关闭后回到 v0.8.2 行为 | `test_g5f_r6_metadata_switch.py::test_s6_1_switching_the_deadline_off_brings_back_the_v082_behaviour` | 绿（v0.8.2 不认该键，行为即 0.8.2） |
| 同上 | 非布尔值按开 | `test_g5f_r6_metadata_switch.py::test_s6_2_non_boolean_values_keep_the_deadline_on`（3 个参数：`"false"`、`0`、`null`） | 红 |
| 同上 | memory_status 不变 | `test_g5f_r6_metadata_switch.py::test_s6_3_memory_status_does_not_change_with_the_key` | 绿（回归） |
| 同上 | 不重启生效 | `test_g5f_r6_metadata_switch.py::test_s6_4_the_switch_takes_effect_without_a_restart` | 红 |
| 关闭态与默认态的字节一致性 | 双关闭金样 | `test_g5f_r7_byte_identity.py::test_s7_1_both_switches_off_answer_as_v082` | 绿（金样） |
| 同上 | 原生入口不变 | `test_g5f_r7_byte_identity.py::test_s7_2_native_search_answers_as_v082` | 绿（金样） |
| 同上 | 写事务异常的消息不变 | `test_g5f_r7_byte_identity.py::test_s7_3_pending_transaction_errors_keep_their_v082_bytes` | 绿（金样） |

20 个场景各有用例；收集 23 条（S6.2 参数化 3 条，另有 1 条补充用例）。docstring 里的
`Requirement:` / `Scenario:` 两行供 spec-trace 追溯。

补充用例（不是规格场景，故意不写 `Requirement:` / `Scenario:`）：
`test_g5f_r7_byte_identity.py::test_supplementary_closed_state_surfaces_answer_as_v082`——需求正文点名
`tools/list`、`initialize` 与 v0.8.2 逐字节一致，tasks T2 要求录 `memory_status` 金样；兼容与原生两种
服务器、默认配置。`initialize` 的 `serverInfo.version` 是发行版本号，比较前换成 `<release>`。

## 金样（`_g5f_goldens.py`）

在 v0.8.2（`4438e615`）上用同一请求录制（`G5F_RECORD=1`），py3.14 与 py3.11 录得的值逐字相同。
「规范化」只把顶层 `"elapsed_ms": N` 换成 0，其余字节保持服务端自己的序列化；摘要是规范化文本的
SHA-256。`memfw show` 的错误框受终端宽度影响，CLI 用例固定 `COLUMNS=80`、`LINES=24`、`TERM=dumb`
（两个 ref 相同）。写事务用 vault 根目录的 `.pending.json`（内容 `{}`）造出：在 v0.8.2 上实测 CLI 与
原生 `memory_get` 都据此拒绝读取。

## 夹具要点

- 记忆 = Markdown + YAML frontmatter，直接写进 `<vault>/memories/*.md` 后 `memfw index rebuild -r`
  （绕过写门）。开放问题 = `type: open-question` + `open_question: {question, conflicts, missing,
  resolved_by}`；`about` 手写（`concept:c-topic`）。查询词 `quokkaplan` 只出现在要返回的记忆正文里。
- 「大 vault」：1,500 条公开记忆，每条约 7.6 KB（< 8 KB），带 100 个标签与一段 summary，使 metadata
  全量扫描在本机约 1.5–2.1 s（load1≈35），是截止的 3–4 倍。标签数再多（几百个）Fleet 就不再把它当行返回。
  memory 截止用 0.5 s（见 G-6）。整套只建一次（session 级模板），每条用例复制一份。
- 标签超时（S2.1/S2.2）：100 个与 `c-topic` 相关、frontmatter 约 36 KB 的开放问题。实测（两个 ref）：
  frontmatter 这么大的问题 Fleet 行准入不收（`withheld`），所以 metadata 扫描几乎不花时间，而标签步骤
  仍要逐个处理它们，稳定超过 0.3 s；单个文件的处理远小于 0.1 s 宽限。用 Fleet 可见的问题做不出这个场景：
  metadata 扫描对可见问题的单文件成本与标签扫描相当，而且（由耗时推断）metadata 先跑、标签步骤开始时截止
  已过（见 G-4）。
- 60 MB（S3.1）：普通 frontmatter + 60 MB 正文，建索引前写入；标签截止用 0.1 s（见 G-5）。
- 2 MB（S3.2）：文件恰为 2,097,152 字节，正文带标记词，先用关标签的兼容 recall 确认 Fleet 把它当行返回。
- %TAG（S4.1）：见 G-1。
- 锚点（S1.2）：`tags: &topics [...]`、`about: *topics`。
- M5（S2.3）：`G5F_PATCH_TARGET=q-alpha`；替换只在第一次带 `q-alpha` 的调用上触发，并把「是否触发、
  原函数是否抛出」写进日志，用例先断言这一前提再看响应。

## 规范缺口与偏离（详见报告）

- **G-1 %TAG 场景的字面构造不可用**：规格写 `%TAG !e! tag:example.invalid,2026:` + `type: !e!str
  open-question`。实测两个 ref 上这样的文件都不进索引、Fleet 不当行返回、原生也不给标签（`!e!str` 解析为
  未知标签），场景自己的 GIVEN 不成立。另外 `%TAG` 后的 `---` 若是裸行会被当作 frontmatter 结束。
  用例改用 `%TAG !e! tag:yaml.org,2002:`、`--- # end of YAML directives`、`type: !e!str open-question`，
  并把 `about` 概念写成 `!e!binary <base64>`（文件字节里没有概念原文，也没有 `!!`、`!<`）：两个 ref 上
  Fleet 都把它当行返回、原生都给标签，v0.8.2 的兼容 recall 漏标签（红），交付提交补上（绿）。
- **G-2 S2.1 的基线红不稳定**：在本机 load1 15–30 下，v0.8.2 上 20 次立即重试多数 0 次 busy（偶有 1 次）；
  只在 load1≈50 时观察到约一半 busy。用例只验证交付行为；红绿对照交审计用变异证明。
- **G-3 「固定时钟」无公开入口**（S5.2）：用规范化（`elapsed_ms`→0）比较；同一请求在两个 ref、两次录制上
  摘要相同，响应里没有别的随时钟变化的字段。
- **G-4 S2.2 的上界依赖 metadata 扫描不占时间**：GIVEN 未设 memory 截止，metadata 扫描在标签之前、
  无界；问题若是 Fleet 可见的，请求耗时由 metadata 扫描决定（实测 150 个可见问题约 1.3 s），上界
  `0.3+0.1+0.2` 不可能成立。用例用 Fleet 不收的问题（见上）。
- **G-5 S3.1 截止调到 0.1 s**：v0.8.2 在本机处理 60 MB 文件约 0.25 s，0.3 s 截止下 v0.8.2 也通过；
  按规格通用约定（时限调到能分出红绿）改为 0.1 s。交付提交上标签步骤约几毫秒。
- **G-6 大 vault 场景的 memory 截止调到 0.5 s**（S5.1、S5.2、S6.1、S6.2、S6.4）：0.3 s 下交付提交在
  load1≈45 时有一次 memory 来源本身超时（`fts: timeout`，0 行，不是 busy），违反 S5.1「每次都有 memory 行」；
  同一通用约定下改为 0.5 s，S5.2 的上界相应为 `0.5+0.1+0.2`。metadata 扫描仍是截止的 3–4 倍，v0.8.2 上
  20 次里 19 次 busy。S6.2 只按规格断言「不报错、busy 为 0」，不额外要求每次都有行。

## 维护说明

`_g5f_patched_mcp.py` 只在 S2.3 用；`_g5f_goldens.py` 只能由 `G5F_RECORD=1` 在 v0.8.2 上重录后整体替换。
