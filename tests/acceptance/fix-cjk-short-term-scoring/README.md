# fix-cjk-short-term-scoring — 独立验收套件（minimax，T 角色）

为 change `fix-cjk-short-term-scoring`（0.8.2 必须项）写的黑盒验收测试。

* 被测：r5 tip `eebb0684`（r4 `094031b5` → r3 `b458e0e9` → perf `8c0699a5` 与 fix-cjk r2 `4048e4eb`）。
* 依据：`proposal.md`、`specs/notes-fts-cjk-ranking/spec.md`（含 r3 补句、r4 修订与 r5 裁定修订）、`design.md`（含「开发交付后裁定」「同源审计 #1 裁定」「r2 交付裁定」「r3 交付裁定」「同源复审 #3 裁定」「r4 交付裁定」「同源定向复审 #4 裁定」「minimax r3 验收 REJECT 的裁定」Q1–Q16「r5 交付裁定」）、`docs/cjk-short-term-scoring.md`、`docs/history.md`，以及本仓库既有验收套件（`relax_fts/`、`privacy_probe/`、`searchable_memory/`、`recall_060/`、`conversations_v3/`）。
* **不读** `src/`、`packages/`、开发者单测；不改开发代码；不 push / tag / PR / stash。
* 裁定与缺陷分级见报告 `inbox/reports/minimax-accept-fix-cjk-r5-20261209.md`。
* 本轮相对 r3 套件（`e38f7dbf`）的改动：按裁定改 Q4/Q5/Q7/Q10/Q12/Q15/Q16，并新增两组 r4/r5 回归（`test_catalog_path_forms.py`、`test_sessions_meta.py`）。
* **r5b 补丁**（claude 接手 minimax 小卡 `cards-20261209/minimax-fix-cjk-accept-r5b.md`，分支 `claude/accept-fix-cjk-r5b`，
  保留 `abd1fe25` 及之前的提交；报告 `inbox/reports/claude-accept-fix-cjk-r5b-20261209.md`）：依据 design
  「minimax r5 验收 REJECT 的裁定」——
  1. `test_admission_cache.py::test_a_catalog_change_invalidates_the_cache` 的 `[tilde-built-with-the-catalog]`、
     `[symlink-built-with-the-catalog]` 两格由「不降级」改为「响亮降级」（`LOUD_DEGRADATION_CELLS`，§12）；其余 6 格仍零容忍；
  2. 按 R5-Q1 把原生入口的比对范围定为「`memory_search` + 原生实际存在的入口」，
     新增 `test_off_v080.py::test_the_native_scope_is_what_the_native_entry_exposes`；
  3. `_cjk_baseline.py` 去掉 `[tilde-built-with-the-catalog]`（0.8.1 在这一格同样响亮降级，新判据下基线绿）。

## 1. 目录

| 文件 | 作用 |
| --- | --- |
| `conftest.py` | 夹具：每个测试隔离 HOME/XDG、删除代理变量与产品变量；合成 vault 模板；基线必红标记钩子 |
| `_cjk_env.py` | 设置名、环境变量名、错误文案、固定码、假 HOME 与环境清理 |
| `_cjk_surface.py` | **唯一**接触产品的地方：Gateway + `handle()`、`memfw` CLI、notes 索引只读探查、SQLite 故障注入 |
| `_cjk_vault.py` | 合成 vault 与合成记忆（规格场景库、并列库、准入库、上限库、2000 条时延语料） |
| `_cjk_queries.py` | 自造题集（英文、长中文词、CJK 短词、引号短语、14 条非 CJK 替代集） |
| `_cjk_matrix.py` | 请求矩阵（原生 memory_search 4 个 limit；Fleet memory_search limit10 + memory_explore + recall 5 意图）与逐字节摘要。**非对称是实测结果**：三个 ref 的原生入口 `tools/list` 都没有 `memory_explore` / `recall`，见模块 docstring 与报告 QUESTION |
| `_cjk_golden.py` | **生成物**：基线 / v0.8.0 / parity 三臂金样，按 `sqlite<版本>+py<主.次>` 分环境 |
| `_cjk_structure_golden.py` | **生成物**：`search` 段非映射时，fts / multihop / two_stage 三个模式在基线上的回应 |
| `_cjk_baseline.py` | 「基线必红」清单（默认不生效，见 §7） |
| `record_golden.py` / `record_parity.py` / `record_structure.py` | 在指定 ref 上重录金样（不是测试） |
| `test_catalog_path_forms.py` | **r4/r5 回归**：catalog 四形态（`~`、相对路径、符号链接、WAL）× 两种索引状态下，tombstone 增删都让准入缓存失效；降级必须响亮（r3 红 5/5、r5 绿） |
| `test_sessions_meta.py` | **r4/r5 回归**：会话库 meta 被手改（审计点名的两种状态）后不做整表重算、`sessions status` 报 `stale` + `repair: rebuild`、rebuild 后恢复（r3 红、r5 绿） |
| `test_*.py` | 验收测试 |
| `run_at_ref.sh` | 指向共享 runner `tests/acceptance/run_at_ref.sh` 的薄壳 |

## 2. 规格 Scenario → 测试

| Requirement / Scenario | 测试 |
| --- | --- |
| 设置：未配置等同 off | `test_cjk_setting.py::test_unset_is_equivalent_to_off` |
| 设置：环境变量覆盖 vault.yaml | `test_cjk_setting.py::test_environment_variable_overrides_vault_yaml`、`::test_environment_variable_off_overrides_vault_yaml_bm25`、`::test_vault_yaml_alone_reaches_the_retriever` |
| 设置：非法取值报错 | `test_cjk_setting.py::test_invalid_vault_yaml_value_is_a_configuration_error`（14 种字面量）、`::test_invalid_value_is_reported_in_every_mode`（5 模式 × 3 代表值）、`::test_invalid_environment_value_stops_startup`（6 个值；空串不在其中，见下面「空串按未设置」） |
| 关闭态：off 态金样（Fleet 兼容面对 v0.8.1，Q5） | `test_cjk_off_unchanged.py::test_fleet_surface_matches_v081_when_unset`、`::test_fleet_surface_matches_v081_with_explicit_off`、`::test_fleet_surface_matches_v081_with_vault_yaml_off`、`::test_fleet_surface_matches_v081_with_a_section_cap`、`::test_the_two_arms_were_recorded_on_the_same_request_set`、`::test_off_state_does_not_run_joint_scoring`、`::test_off_state_is_stable_across_two_runs` |
| 关闭态：原生入口对 v0.8.0（Q5；范围按 R5-Q1） | `test_off_v080.py::test_the_native_scope_is_what_the_native_entry_exposes`（原生 `tools/list` 里属于三工具的集合 == v0.8.0 原生金样覆盖的工具集合，且含 `memory_search`；Fleet 面含全部三工具）、`::test_native_entry_is_byte_identical_to_v080`、`::test_native_entry_with_explicit_off_is_v080`、`::test_native_entry_with_vault_yaml_off_is_v080`、`::test_native_entry_with_a_section_cap_is_still_v080`、`::test_the_split_is_meaningful_and_satisfiable`（0.8.1 与 v0.8.0 在原生请求上若不再一致、或在 Fleet 请求上完全一致，这条会响亮失败） |
| 非 CJK：英文查询在 bm25 下不变 | `test_non_cjk_unchanged.py::test_english_queries_are_unchanged_under_bm25`、`::test_quoted_phrase_queries_are_unchanged_under_bm25`（引号短语含 2 字中文短语与短语语义对照，见 §5.1） |
| 非 CJK：只有长中文词的查询不变 | `test_non_cjk_unchanged.py::test_long_cjk_queries_are_unchanged_under_bm25`、`::test_long_cjk_queries_do_not_take_the_joint_path`（前提：这些查询不进联合路径，见 §5.3） |
| 非 CJK：14 条非 CJK 基线不变（Q3 接受自造集；Q4 删去 raw_score 那一半） | `test_non_cjk_unchanged.py::test_non_cjk_parity_set_is_unchanged_under_bm25`、`::test_non_cjk_parity_matches_the_baseline_golden`（只比 id、顺序、score） |
| 非 CJK：unicode61 索引不受影响 | `test_non_cjk_unchanged.py::test_unicode61_index_is_unaffected` |
| 排序：只含短词的相关记忆排到前面 | `test_cjk_ranking.py::test_short_only_memory_ranks_first` |
| 排序：候选集合不变 | `test_cjk_ranking.py::test_candidate_set_is_unchanged` |
| 排序：结果确定（含并列按节 id 升序，Q10） | `test_cjk_ranking.py::test_results_are_deterministic`、`::test_ties_break_by_ascending_section_id`（按 notes 索引里读回的真实节 id 升序）、`::test_ties_do_not_depend_on_the_order_the_candidates_are_read_in`（`PRAGMA reverse_unordered_selects=ON` 把所有无序 SELECT 反过来，并断言 notes 索引那条连接确实在 PRAGMA 生效期间打开）、`::test_score_outranks_section_id` |
| 排序：公式常数（k1=1.2、b=0.75、tf 不重叠） | `test_cjk_ranking.py::test_term_frequency_saturation_uses_k1_1_2`、`::test_length_normalisation_uses_b_0_75`、`::test_tf_counts_non_overlapping_occurrences` |
| 排序：比较口径按 ASCII 小写（design 2.2） | `test_cjk_ranking.py::test_query_case_does_not_change_the_joint_ranking` |
| 排序：tf 按字段计，不跨字段边界（docs） | `test_cjk_ranking.py::test_term_frequency_does_not_cross_field_boundaries` |
| 不可见行不影响可见行的分数 | `test_admission.py::test_adding_a_private_memory_does_not_change_visible_results`、`::test_fleet_mode_private_memory_does_not_change_visible_results`、`::test_off_mode_visible_ids_survive_a_private_memory`、`::test_the_private_memory_is_visible_without_a_clearance` |
| 不可见行：语料统计（N、avgdl）只算可见行 | `test_admission.py::test_statistics_ignore_memories_the_caller_cannot_see` |
| 不可见行：Scenario Outline 的 tenant / history / as_of 三维（source 与 clearance 两维见上两行；事件范围一维按 Q16 标注跳过） | `test_admission_dimensions.py::test_a_memory_of_another_tenant_does_not_change_the_visible_scores`、`::test_a_superseded_memory_does_not_change_the_visible_scores`、`::test_a_memory_created_after_as_of_does_not_change_the_visible_scores`（每条都带「同一条隐藏行被准入时顺序确实翻转」的对照臂） |
| 不可见行：准入不改变不走联合打分的查询 | `test_admission_dimensions.py::test_admission_does_not_change_a_query_that_never_takes_the_joint_path` |
| 失败退回：注入 SQL 错误 | `test_failure_modes.py::test_sqlite_error_falls_back_to_the_original_order`、`::test_sqlite_error_on_a_short_only_query_falls_back_to_the_original_order`、`::test_sqlite_error_in_the_corpus_statistics_falls_back_to_the_original_order`、`::test_sqlite_error_in_the_section_count_falls_back_to_the_original_order`、`::test_off_is_unaffected_by_the_joint_sql_fault`、`::test_off_never_runs_any_joint_statement`、`::test_shadow_failure_does_not_mark_the_primary_query`（联合打分路径上的语句清单见 §5.2，shadow 模式见 §5.4） |
| 失败退回：r2 新增码 | `test_failure_modes.py::test_admission_failure_falls_back_with_the_code`、`::test_admission_failure_never_leaks_a_private_row`、`::test_section_cap_skips_joint_scoring`、`::test_default_section_cap_is_ten_thousand`、`::test_section_cap_ceiling_is_fifty_thousand` |
| 单条记忆读不了：不进结果、不记 `:admission`、不跳过联合打分、不计入统计（r4 修订 /「同源复审 #3 裁定」5） | `test_failure_modes.py::test_an_unreadable_memory_is_not_admitted_and_is_not_reported`（权限位 / 内容无法解析两种变体）、`::test_an_unreadable_memory_is_not_counted_in_the_statistics`、`::test_a_visible_memory_that_cannot_be_read_is_not_counted_in_the_statistics`（索引里确实有它的节、且形状对统计敏感；上一条是「先破坏再首次检索」，索引里没有它的节，对统计不具区分力，见 §13） |
| 准入缓存：记忆文件 / catalog / 环境变量 / 2 秒窗口 / pending 变化后下一次查询必须重算 | `test_admission_cache.py::test_a_memory_file_change_invalidates_the_cache`（编辑、新增、删除、原子替换）、`::test_a_catalog_change_invalidates_the_cache`（4 种路径形态 × 2 种索引状态）、`::test_a_catalog_change_in_the_wal_invalidates_the_cache`、`::test_a_catalog_environment_change_invalidates_the_cache`、`::test_a_change_inside_the_two_second_window_is_not_served_from_the_cache`、`::test_a_pending_transaction_does_not_leave_an_empty_admission_set_in_the_cache` |
| 准入缓存：缓存**真正变热**之后，同尺寸同 mtime 的改写与 catalog tombstone 仍然让它失效 | `test_admission_cache.py::test_a_same_size_same_mtime_change_invalidates_a_warm_cache`、`::test_a_catalog_change_invalidates_a_warm_cache`（先静置 `SETTLE_SECONDS = 3.0`；变异测试发现原有用例测不到热缓存后补的，见 §13、§14） |
| 准入缓存：pending 事务时联合结果为空（Q12 标注跳过） | `test_admission_cache.py::test_a_pending_transaction_leaves_the_joint_result_empty`（skip；带 pending 标记的 vault 会被整个调用拒绝，没有可比对的回应；可观察的那一半是上一行里的 `::test_a_pending_transaction_does_not_leave_an_empty_admission_set_in_the_cache`） |
| 准入缓存：catalog 四形态（`~`、相对路径、符号链接、WAL）× 两种索引状态的 r4/r5 回归 | `test_catalog_path_forms.py::test_a_tombstone_add_and_delete_invalidate_a_warm_cache`（8 个参数；缓存先静置变热；加/删 tombstone 后同进程 == 新进程、可见性双向变化；联合打分真跑时顺序按公式；降级必须响亮。r3 红 5/5、r5 绿） |
| 会话汇总表（conversation_sessions）：meta 被手改后不整表重算、status 提示 rebuild、rebuild 后恢复（r4/r5 回归） | `test_sessions_meta.py::test_a_hand_edited_meta_never_recomputes_the_whole_table`（`write_gen_missing` / `version_2_gens_differ` 两种审计状态；标记行只可能被整表重算修好；脏键路径仍刷新变化会话的行；`conversations list` 走分组 SQL 不返回坏行；r3 红、r5 绿） |
| 准入场景里「刷新 notes 索引」（Q7） | `_cjk_vault.rebuild_notes_index` 删除 `.memory-hybrid.sqlite` 与 `.memory-hybrid.manifest.json` 后由下一次 `memory_search` 重建（`memfw index rebuild` 不刷新前者，见 §8） |
| 准入缓存：不同准入参数分开存放、不写盘 | `test_admission_cache.py::test_two_clearances_do_not_share_one_admitted_set`、`::test_two_as_of_values_do_not_share_one_admitted_set`、`::test_source_and_tenant_do_not_share_one_admitted_set`、`::test_more_than_thirty_two_parameter_sets_stay_separate`、`::test_the_admission_cache_is_never_written_to_disk` |
| 准入缓存命中时统计不含私有 id（原生 MCP / Fleet / CLI × 两种隐藏口味 × 两种 clearance） | `test_admission_cache.py::test_a_hidden_memory_is_never_counted_in_the_statistics` |
| 节数上限按可见节计数（准入之后才数） | `test_section_cap_visible.py::test_the_cap_counts_only_visible_sections`（native/Fleet × 隐藏行含/不含查询词）、`::test_a_visible_memory_over_the_cap_skips_joint_scoring`、`::test_the_default_cap_does_not_count_hidden_sections` |
| 关闭状态与 v0.8.0 逐字节一致（原生入口） | 见上面「关闭态：原生入口对 v0.8.0（Q5）」一行 |
| 4k 节配对时延门（p95 增量 ≤150 ms）与 10k 记录 | `test_latency_gate.py::test_the_4k_section_latency_gate`、`::test_the_10k_section_latency_is_recorded`（只记录） |
| 设置：空串按未设置（r3 补句 / I2） | `test_cjk_setting.py::test_empty_environment_values_fall_back_to_vault_yaml`、`::test_empty_environment_values_fall_back_to_off_when_nothing_is_configured`、`::test_empty_environment_values_do_not_exempt_the_structure_check` |
| 设置：`search` / `search.fts` 非映射只在适用的模式报错 | `test_cjk_setting.py::test_a_search_block_that_is_not_a_mapping_is_refused_only_where_it_applies`、`::test_a_non_empty_environment_value_exempts_the_structure_check` |
| 跳过码只出现在 errors：跳过时 health 与未跳过相同（含 `memory_explore` 的嵌套 `search.errors`） | `test_skip_codes.py::test_a_size_skip_leaves_the_health_byte_identical`（memory_search / memory_explore；health 子树按原始字节比较，并核对跳过码在整份回应里只出现在 `errors` 数组中） |
| 跳过码只出现在 errors：准入跳过不掩盖其他理由码 | `test_skip_codes.py::test_an_admission_skip_does_not_mask_the_other_reason_codes`（hybrid / vector；规格点名的 `semantic_empty` 在本环境不可构造，见 §8 Q6） |
| 跳过码只出现在 errors：准入跳过不掩盖 `semantic_empty`（Q15 标注跳过） | `test_skip_codes.py::test_an_admission_skip_does_not_mask_semantic_empty`（skip；本环境没有 embedder，`semantic_empty` 造不出来，实质由上一行覆盖） |
| 跳过码只出现在 errors：理由码表不变（32 码、无 `cjk_` 前缀） | `test_skip_codes.py::test_the_contract_reason_code_table_is_unchanged`（读被测 ref 的 `docs/retrieval-health-codes.json` 与 `contracts/qdrant-recall-v1.md`） |
| 设置：上限环境变量覆盖 vault.yaml | `test_cjk_setting.py::test_the_cap_environment_variable_overrides_vault_yaml`（yaml=50000、env=1 → `skipped:size`；并核对跳过后返回 off 的排序） |
| 不需要重建索引 | `test_no_rebuild.py::test_enabling_bm25_does_not_write_the_notes_index`、`::test_one_index_answers_both_settings` |
| 任务追加：Fleet recall 两种设置逐字节相同（来源是 design 偏离 4 / r2 裁定 3「recall 不经此路径」，不在 spec 的 14 个 Scenario 里） | `test_fleet_recall_parity.py::test_fleet_recall_is_identical_under_off_and_bm25`、`::test_fleet_memory_search_does_take_the_joint_path` |
| 任务追加：节数上限的取值校验 | `test_cjk_setting.py::test_max_sections_accepts_the_documented_range`、`::test_max_sections_rejects_other_values`、`::test_max_sections_environment_rejects_other_values`、`::test_top_level_search_not_a_mapping_is_refused_only_where_it_applies` |
| 任务追加：时延只记录 | `test_perf_record.py::test_latency_record_of_the_two_settings` |


## 3. 怎么跑

```bash
# 交付提交（默认不带任何 xfail）
MEMFW_VENV=/path/to/py314venv tests/acceptance/fix-cjk-short-term-scoring/run_at_ref.sh eebb0684

# 0.8.1 基线：套用「基线必红」strict xfail 清单
MEMFW_BASELINE_XFAIL=1 MEMFW_VENV=/path/to/py314venv \
  tests/acceptance/fix-cjk-short-term-scoring/run_at_ref.sh 16160df2

# 只跑一个模块（runner 把 MEMFW_SUITE_TARGET 当成单个 pytest 目标）
MEMFW_SUITE_TARGET=tests/acceptance/fix-cjk-short-term-scoring/test_admission_cache.py \
  MEMFW_VENV=... run_at_ref.sh b458e0e9

# 矩阵跑法：排除时延门模块（它在高负载机器上只会记「未判定」）并落 junit XML
MEMFW_VENV=/path/to/py314venv tests/acceptance/fix-cjk-short-term-scoring/run_at_ref.sh b458e0e9 \
  --tb=line --ignore=tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py \
  --junitxml=/path/to/work/r3-py314.xml

# 时延记录落盘（记录文件必须落在可写目录；不要用 /tmp）
MEMFW_PERF_RECORD=.../perf.json MEMFW_LATENCY_GATE_RECORD=.../gate.json \
  MEMFW_VENV=... run_at_ref.sh eebb0684

# 会话库回归的 ingest 耗时记录（test_sessions_meta.py 逐行追加 JSON）
MEMFW_SESSIONS_META_RECORD=.../sessions.jsonl MEMFW_SUITE_TARGET=.../test_sessions_meta.py \
  MEMFW_VENV=... run_at_ref.sh eebb0684
```

runner 会为 `<ref>` 建一次性 worktree、只拷 `*.py`、用 `PYTHONPATH` 指向该 ref 的源码树（不装 wheel），
跑完即清理；不开 xdist。验收用过两个解释器：
`python3.14.8`（`sqlite3.54.1`）与 `python3.11.16`（`sqlite3.53.1`），
两个 venv 只装第三方依赖与 pytest，**不装 memfw**。

## 4. 入口面（只碰这些）

* `memfw.mcp.server.Gateway(root, *, clearance=..., fleet_compat=...)` 与 `Gateway.handle(jsonrpc_message)`，
  回应取 `result.content[0].text`（JSON）+ `isError`——既有验收套件 `recall_060`、`searchable_memory` 用的同一公开面。
* `memfw` 命令行 `init`、`index rebuild`；会话库回归用 `conversations sessions status|rebuild` 与 `conversations list`。
* `tools/list`：确认三个 ref 的原生 / Fleet 工具面（§8 R5-Q1）。
* 会话库的 ingest 入口：`memfw.history.conversations.ConversationStore(path).ingest(reader, [StoreRoot(...)])`，
  reader 是注册进 `memfw.history.sources.READERS` 的自造 reader——没有能 ingest 任意 agent 源的命令行（§13）。
  观察面仍是公开 CLI 与只读 SQLite 内省；手改 meta、写坏标记行属于 SQLite 故障注入。
* `.memory-hybrid.sqlite`：只读打开（`file:...?mode=ro`），看 `sqlite_master`（确认 `tokenize='trigram'`）、
  `meta.fts_tokenizer`、`sections` / `notes` 计数与 `notes.path`。
* 响应字段：`results[].id`、顺序、`score`、`errors`；`recall` 的 `elapsed_ms`。

## 5. 合成语料与题集（全部自造）

| 库 | 内容 | 用途 |
| --- | --- | --- |
| spec | A（3×迁移 + 1×备份）、B（1×scheduler）、6 条只含 1×备份；正文等长、标题等长 | 规格排序场景 |
| golden | 12 条中英混合记忆（含多节记忆） | 金样矩阵、非 CJK 题集、失败模式 |
| tie / tie-control | 标题正文逐字节相同的两条；对照库后路径 tf 更高 | 并列与「分数优先于节 id」 |
| admission | 6 条 public/shared 可见记忆 ± 1 条同短词 local-private | 不可见行场景（两个全新构建的库） |
| k1 / b / overlap | 三个「顺序由常数决定」的库：两词（13×备份 对 1×迁移）、单语长度归一、含 `ababab` 的长词 | k1=1.2、b=0.75、tf 不重叠 |
| stats | 3 条可见 + 1 条隐藏（`local-private`，或另一个 `source`；正文 60 字、含 1 次「迁移」，**计入 N/avgdl/df 会翻掉可见顺序**） | 语料统计只算可见行；准入缓存命中时也不计入 |
| stats（tombstone 后期望序） | 同上 3 条可见，`mem:st-a` 被 catalog tombstone 之后：只算 st-b、st-c，公式给出 `st-c, st-b` | catalog 变化后准入必须更新（旧准入会给出 `st-b, st-c`） |
| stats（两种隐藏行） | 3 条可见 + 1 条 `local-private` + 1 条 `source: remote-conductor` | 40 组准入参数互不串台 |
| boundary | 2 条记忆：`bx-x` 正文以「备」结尾、标题以「份」开头（无分隔符拼接会多算一次「备份」） | tf 按字段计，不跨字段边界 |
| cap | 精确控制节数（10,000 与 10,001；以及 10,000 可见 + 500 不可见）；`cap_memories_mixed` 的可见行按 1 / 2 / 3 次重复「备份 迁移」并补齐到 80 字（等 `dl`），使公式给出的联合顺序 `cap-00002, cap-00001, cap-00000` 与 off 的节 id 升序可辨 | 节数上限按可见节计数 |
| perf | 2000 条中文记忆 × 2 节 = 4000 节（25% `local-private`、25% `shared`）；另有一份 5000 条 = 10,000 节 | 时延门（4k）与 10k 记录 |
| catalog | `memfw catalog build` 建的合成 catalog；tombstone 用普通 SQL 写进 `tombstones(ref, reason, time)` | catalog 变化后准入更新（绝对 / `~` / 相对 / 符号链接四种路径形态） |

不读任何真实 vault、笔记、主机名或私有评测集。

### 5.1 引号短语的形状（为什么必须测 2 字短语）

产品把「整条查询是一个双引号短语」排除在联合打分之外。3 字以上的短语切词后是**一个长词**，
根本不会产生短词，所以只有 **2 字引号短语**（`"备份"`、`"迁移"`）才真正走到这道门；
英文 2 字短语（`"AI"`）会被「短词里没有 CJK 字符」那条规则挡下。引号题集因此是：

| 查询 | 作用 |
| --- | --- |
| `"备份"`、`"迁移"` | 2 字中文短语：唯一能触到引号门的形状。`off` 与 `bm25` 必须逐字节相同，且必须有命中 |
| `"备份迁移"` | 短语语义对照：库里没有这四个字连续出现，加引号必须**零命中**；同一批字不加引号（`备份迁移`）必须命中 |
| `"Moss Ladder"`、`"scheduler backup"` | 英文短语（既有题集） |

变异测试里「去掉引号门」这一变异在补上 2 字短语之前存活、补上之后被杀死（§14）。

### 5.2 联合打分路径上的语句（故障矩阵）

在交付 ref 上逐条注入 `sqlite3.OperationalError`（每条语句单独注入，混合查询与短词-only 查询各一遍，
`work/probe_fault_matrix.py`），联合打分路径上的 8 类语句**全部**按文档回退（原排序 + `cjk_short_scoring_failed`，
不抛给调用方）：

| 语句 | 作用 | 套件是否钉住 |
| --- | --- | --- |
| `SELECT s.id, lower(heading)‖char(10)‖…, length(…) FROM sections s JOIN notes n …`（含 `sections_fts`） | 候选行 + 文本与长度（长词 + 短词） | ✅ `test_sqlite_error_falls_back_to_the_original_order` |
| 同上但**不含** `sections_fts` | 候选行（只有短词） | ✅ `test_sqlite_error_on_a_short_only_query_falls_back_to_the_original_order` |
| `SELECT count(*), avg(length(…)) FROM sections s JOIN notes n …` | 语料统计 N / avgdl | ✅ `test_sqlite_error_in_the_corpus_statistics_falls_back_to_the_original_order` |
| `SELECT count(*) FROM sections s JOIN notes n …` | 上限判定的节数（准入前） | ✅ `test_sqlite_error_in_the_section_count_falls_back_to_the_original_order` |
| `SELECT 1 FROM sqlite_temp_master …`、`PRAGMA temp_store=MEMORY`、`CREATE TEMP TABLE memfw_joint_admitted_notes`、`INSERT INTO memfw_joint_admitted_notes`、`SELECT n.id, n.path FROM notes n …` | 准入临时表与可见记忆枚举 | ❌ 只在矩阵里实测，没有写成测试 |

原路径（off）自己的语句（子串查询 `SELECT s.id AS id, 0.0 AS score …`、最终取行等）不在联合打分路径上，
注入它们**不会**产生 `cjk_short_scoring_failed`；`test_off_never_runs_any_joint_statement` 断言三个判别式在 off 下
一次都不触发（两种查询都测）。

### 5.3 长中文词题集为什么是这 6 条（实测前提）

「只有长中文词的查询不变」这条 Scenario 的前提是**这些查询根本不进入联合路径**。题集最初写的是
`知识图谱 快照管理`、`容灾演练 校验和`、`增量同步 日志轮转`、`调度器 人工智能`；对抗审查 B 实测发现其中 4 条会被
jieba 切成 2 字词（`知识/图谱`、`容灾/演练`、`增量/同步`、`调度`），**真的进了联合路径**——「不变」只是因为命中只有
1–3 条、顺序碰巧相同。题集因此换成实测满足前提的 6 条（`work/probe_long_cjk.py`：联合候选语句一次都不执行，
且每条都有命中），并加了一条前提断言 `test_long_cjk_queries_do_not_take_the_joint_path`：把联合候选语句武装成
「一执行就报错」，断言它一次也没被命中。`数据库 AI` 覆盖规格条件的另一半（短词里没有 CJK 字符）。

### 5.4 note-keywords shadow 模式

design「同源审计 #1 裁定」Minor 3 与 docs 写明：shadow 查询失败只记 shadow 日志，**不给主查询打**
`cjk_short_scoring_failed`。这条裁定只有在 shadow 模式打开时才可能违反，所以
`test_shadow_failure_does_not_mark_the_primary_query` 在**测试体内**设 `MEMFW_NOTE_KEYWORDS=shadow`
（`conftest.py` 的 autouse 夹具会清掉所有 `MEMFW_*`，在 setup 阶段清、测试体在其后运行）。

* 查询 `如何备份迁移?`：「如何」是停用词，改写后的 shadow 文本是 `备份迁移`。
* 判别式 `shadow_only_predicate(6)`：联合候选语句每个短词贡献 3 个 `instr(`（heading / content / title），
  主查询 3 个短词 = 9 个、shadow 2 个短词 = 6 个，所以按 `instr(` 计数只命中 shadow 那一条（实测 `fired=1`）。
* 断言：注入后主查询 `errors` 里没有 `cjk_short_scoring_failed`，回应与未注入时相同。
* 对抗审查 B 在 r2 与 M19 两棵树上实测过这条差异（r2 `errors=[]`，M19 `errors=['cjk_short_scoring_failed']`）。

## 6. 假设（ASSUMPTION）

**A1 — SQLite 故障注入。** `tasks.md` T1 只允许 monkeypatch sqlite3 连接；`sqlite3.Connection` / `Cursor`
是不可变类型，所以改为替换 `sqlite3.connect`（含已加载 memfw 模块里绑定的 `connect`）注入 factory 子类。
判别式是**模式**，不是精确 SQL 文本；每条故障测试都断言注入确实触发过，所以重构 SQL 不会把故障测试变成静默通过。
三个判别式（`joint_candidate_predicate` / `joint_statistics_predicate` / `joint_section_count_predicate`）
都要求语句带上**只有联合打分才有的形状**（`length(s.heading)` 或 `avg(`），因此不会命中 off 路径的子串查询
（`SELECT s.id AS id, 0.0 AS score …`）；`test_off_never_runs_any_joint_statement` 把这一点钉住。
判别式最初写成「同时含 `sections_fts` 与 `instr(`」，漏掉了**只有短词**的候选语句（那种形状不含 `sections_fts`），
自查与对抗审查发现后已改（见 §5.2 与报告 §5）。`shadow_only_predicate` 依赖 `instr(` 的**个数**（每个短词 3 个），
所以它绑在一条具体查询上；查询或语句形状一变，测试会以「注入没有生效」响亮失败。

**A2 — 准入失败的注入点。** 规格与 r2 裁定点名了 `cjk_short_scoring_skipped:admission`（「准入无法求值（抛错）时」），
但没有任何文档点名公开的注入入口。本套件 patch `NotesIndex._admitted_note_ids`（该 ref 上是 staticmethod，
用 `__dict__` 取/还原描述符）。ref 上没有该属性时以 `SurfaceMissing` **响亮失败**，不 skip。见 §8 Q1。

**A3 — 第二个准入钩子。** `memfw.memory_hybrid._joint_admission_document` 也是联合打分路径上的准入文档构造器。
本套件只钉它的 fail-safe 行为（不抛给调用方、原排序、不泄露），**不**断言 `skipped:admission`，见 §8 Q2。

**A7 — 单个记忆的准入失败。** `_joint_admission_document` 是按记忆逐个调用的准入文档构造器。
`joint_document_fault_for(memory_id)` 只让其中一个记忆抛错（其余照常），并返回实际触发的记忆 id，
测试断言注入确实生效。文档只写了「准入无法求值（抛错）时」的整条规则，没有单独写部分失败；
套件按整条规则断言，并在报告里就部分失败的语义提 QUESTION。

**A4 — 金样的环境键。** 响应字节依赖 sqlite 与解释器版本，所以金样按 `sqlite<版本>+py<主.次>` 分环境录制。
找不到本环境的键时（0.8.2 发版复审 r2 I-5，规划裁定方案 A）：

* 默认 `pytest.skip`，原因里写明缺的环境键与已录制的键（「缺少环境键 sqlite…+py… 的金样」）；
  CI（ubuntu + setup-python）与任何没录过的解释器构建都走这条，不会因为环境不同而红。
* 设 `MEMFW_CJK_GOLDEN_STRICT=1` 时保持原来的**响亮失败**（「本环境 … 没有录制金样」）。本机验收在录过的环境里跑，
  用这个开关确认金样比对确实执行、没有被悄悄跳过。该变量在 `_cjk_env.KEEP_VARS` 里，不会被每条测试的环境清理删掉。
* 只有「环境键缺失」会 skip；键在但缺某个臂（baseline / v0.8.0 / parity）仍然失败。
* 受影响的是 4 个文件里读金样的 14 条：`test_cjk_off_unchanged.py` 5 条、`test_off_v080.py` 6 条、
  `test_cjk_setting.py` 2 条（结构金样）、`test_non_cjk_unchanged.py` 1 条。逻辑在 `_cjk_matrix.arms_for_this_env`。

**A5 — 14 条非 CJK 题集。** 0.8.1 发布审计自己的 14 条 parity 套件与它的序列化金样（SHA-256 `53c251ec…a79e3`）
不在本仓库里，本套件自造 14 条替代集并在基线上录自己的金样。见 §8 Q3。

**A6 — 「不写索引」的观测点。** 规格场景写「只读请求，`record_access` 关闭」。本套件不依赖该开关，而是直接比较
`.memory-hybrid.sqlite` 的 SHA-256（`index.sqlite3` 不在断言范围内）。

**A8 — `as_of` 走 MCP 工具的额外参数。** `memory_search` 的工具 schema 里没有 `as_of`（只有 query / limit / mode /
policy / rounds / source / scope / search_scope / include_change_events / intent / labels），但检索器接受它
（命令行有 `--as-of`），所以本套件把它作为 `tools/call` 的额外参数传进去。回应里 `st-late` 确实随 `as_of` 出现/消失，
说明参数被采纳。**这是假设**：若 `as_of` 只在 CLI 生效，这条测试会以「as_of 之前的记忆出现在结果里」失败。

**A9 — catalog 的构造与写入。** 规格只说「`MEMFW_CATALOG_DB` 指向合成 catalog」。本套件用公开命令
`memfw catalog build --vault … --database …` 建库，断言它有 `tombstones(ref, reason, time)` 表，
然后用普通 SQL 增删一行 tombstone（`mem:st-a`）。「写入落在 `-wal`」这一臂需要把连接保持打开
（`PRAGMA wal_autocheckpoint=0`）：SQLite 在最后一个连接关闭时会把日志 checkpoint 回主库，
连接一关写入就不在 `-wal` 里了。`MEMFW_CATALOG_DB` 的四种路径形态（绝对、`~`、相对、符号链接）
是 design「同源复审 #3 裁定」1 点名的回归面。

**A10 — 时延门的两个读法。** 见 `test_latency_gate.py` 的模块 docstring：「4,000 可见节」与「25% `local-private`」
在 `public,shared` clearance 下不能同时成立，所以 4k 门测两个臂（3,000 可见 / 4,000 可见）；
「各跑至少 50 次」读作每个设置每种模式 ≥50 个样本（10 条查询 × 5 次，成对采样）。

**A11 — `two_stage` 回应的计时字段。** `mode=two_stage` 的 `memory_search` 回应带 `recall_metrics.total_ms` 与
`providers[].latency_ms`，同一提交两次运行就不同；结构金样与对应测试把它们归一化为 0（`normalise_metrics`），
其余字节原样比较。

## 7. 「基线必红」清单

`_cjk_baseline.py` 列出在 0.8.1 基线 `16160df2` 上**必须失败**的测试（设置、联合打分、两个 `skipped:*` 码与
`failed` 码在基线上都不存在）。标记**默认不生效**：`conftest.py` 只在 `MEMFW_BASELINE_XFAIL=1` 时给这些测试
加 `xfail(strict=True)`。因此

* 交付套件里没有 xfail 装饰器，在交付提交上按原样跑；
* 基线红可以由交付 bundle 复现；
* 清单里的测试若在基线上意外通过，基线那一次会因 strict XPASS 而失败，清单不会悄悄腐烂。

「不变」类测试（off 金样、非 CJK parity、Fleet recall parity、不重建索引、理由码表）在基线上通过，不在清单里。

本轮的清单由 `work/gen_baseline_r5_union.py` 从**两个解释器各自的未标记基线跑**（`--junitxml`）取**并集**生成，
所以「只在 py3.11 上红」的测试也在清单里。本轮实测：py3.14 与 py3.11 各 **139 红 / 176 收集**，
两个红集合**逐条相同**（没有「只在一个解释器上红」的条目），并集 **139 条**、覆盖 14 个模块
（`test_cjk_setting.py` 57 条最多，其次 `test_admission_cache.py` 25 条、`test_failure_modes.py` 12 条、
`test_cjk_ranking.py` 9 条、`test_catalog_path_forms.py` 7 条、`test_sessions_meta.py` 2 条）。

**r5b**：去掉 `[tilde-built-with-the-catalog]` 后清单为 **138 条**（该格按裁定改为「响亮降级」，0.8.1 在这一格同样响亮降级，
基线上是绿的）。r5b 套件 177 条在基线上标记跑：py3.14、py3.11 各 **36 passed / 138 xfailed / 3 skipped，0 failed、0 XPASS**
（多出的 1 条 passed 是 R5-Q1 的范围测试，属「不变」类）。

时延门模块不在矩阵跑法里（见 §3），所以清单里没有它的条目，`conftest.py` 的钩子对「模块未收集」只是跳过、
不会报错。**不要**把该模块整块加进清单：四条门臂在基线上应当因 liveness 断言而红（基线没有联合打分，
off 与 bm25 走同一条路径，顺序不会不同），而 10k 记录那条只断言 `verdict == "只记录"`，在基线上应当是绿的——
本轮**没有**在基线上跑时延门来核对这一点，所以清单里既不加它也不声明它在基线上的颜色。

## 8. 未决问题（QUESTION）

编号用 R5-Q*，避免与 design 的裁定编号 Q1–Q16 混淆。

**R5-Q1 — 修订规格里「原生入口（原生模式的 memory_search、memory_explore、recall）」在产品里不存在。**
实测（`tools/list`，v0.8.0 `9f8ecc93`、0.8.1 基线 `16160df2`、r5 `eebb0684` 三版**完全一致**）：
原生入口 15 个工具，**没有** `memory_explore` 与 `recall`；Fleet 兼容面 27 个工具，含这两个。
所以「原生入口比 v0.8.0」只覆盖 `memory_search`，`memory_explore` / `recall` 只能作为 Fleet 请求比 0.8.1。
套件按实测保持非对称矩阵（6 条查询 × 11 个请求 = 66），并用
`test_off_v080.py::test_the_split_is_meaningful_and_satisfiable` 钉住「原生一致、Fleet 有差异」这个前提
（前提不成立时响亮失败）。请规格维护方改写这一句。
**r5b 已按裁定落地**：design「minimax r5 验收 REJECT 的裁定」R5-Q1 把原生入口改为「只列 memory_search 和原生实际存在的入口」。
`test_off_v080.py::test_the_native_scope_is_what_the_native_entry_exposes` 用被测 ref 的原生 `tools/list` 推出比对范围，
并断言它恰好等于 v0.8.0 原生金样覆盖的工具集合——将来哪个 ref 在原生面露出 `memory_explore` / `recall`，这条会响亮失败
（需要补录金样），不会被悄悄排除在比对之外。

**R5-Q2 — r5 上 `~` 与符号链接形态仍降级，卡片门禁「I1 的 3 条必须全绿」未达成。** 见 §12。
需要规划方裁定：非绝对路径是按「只支持绝对路径 + 不支持的配置必须响亮失败」（r4 交付裁定 1、Q11/Q13）
改判据，还是仍按「同源复审 #3 裁定」1 的「不降级」要求改代码。本轮按 Q11/Q13 给出复现并按 Important 处理。
**r5b 已裁定**：沿用 r4 交付裁定 1（只支持绝对路径），不支持的写法响亮降级是正确的失败关闭；两格期望改为「响亮降级」，见 §12。

**R5-Q3 — 整条准入抛错时的 `skipped:admission` 没有公开注入入口。** design 裁定 Q1/Q2 允许用私有钩子注入，
并点名「调用方的准入」指 `NotesIndex._admitted_note_ids`；套件据此用私有钩子。若要求只碰公开面，
这条场景无法黑盒验证。

**R5-Q4 — 14 条非 CJK 基线不在仓库。** design 裁定 Q3 接受自造的 14 条集，金样在基线上录制；
Q4 已把 `raw_score` 那一半从规格删去，套件只比 id、顺序、score。

**R5-Q5 — `memfw index rebuild` 不刷新 `.memory-hybrid.sqlite`。** 基线与交付 ref 行为相同（既有行为）。
Q7 已把规格改写为「删除 `.memory-hybrid.sqlite` 与 `.memory-hybrid.manifest.json` 后由下一次
`memory_search` 重建」，`_cjk_vault.rebuild_notes_index` 按此实现。

**R5-Q6 — 「准入跳过不掩盖其他理由码」点名的 `semantic_empty` 不可构造。** 验收环境没有 embedder，
两个 ref 的语义侧一律报 `semantic_unavailable`。Q15 裁定标注后跳过，实质由
`test_an_admission_skip_does_not_mask_the_other_reason_codes` 覆盖。

**R5-Q7 — Scenario Outline 的「事件范围」维度不可构造。** 实测 `scope` / `include_change_events` 不按事件 id 过滤、
`search_scope` 是枚举、frontmatter 的 `change_event:` 不改变可见性。Q16 裁定标注后跳过。

**R5-Q8 — 回应里没有「联合打分已运行」的正向信号。** `retrieval_health.score_kind` 在 off 下同样是 `bm25`，
`results[].why` 同为 `lexical`，`score` 是名次分。Q14 接受夹具梯度形状的验法（见 §13）。

**R5-Q9 — 会话库回归的「r3 红」只落在 `repair` 字段上。** r3 与 r5 在两种手改状态下**都不**整表重算
（整表重算是 r4 引入的缺陷，r5 修掉），所以「不整表重算」在两版都成立；只在 r5 成立的是
`sessions status` 的 `repair: rebuild` 提示与 rebuild 后的完整恢复链路。更强的可观察量
（一次 ingest 里整表 `INSERT … GROUP BY` 的次数）需要 trace 回调，属白盒，本套件不收。

## 9. 金样

`record_golden.py`（66 个请求的矩阵）与 `record_parity.py`（14 条 × 2 个 limit）在指定 ref 上录金样：
同一 ref 上建两个独立 vault、分别以「未设置」与「显式 off」跑，要求四次运行逐字节一致才写盘。
唯一归一化是 `recall.elapsed_ms`（同一提交两次运行就不同）；其余字节原样哈希。
已录：`baseline`（`16160df2`）、`v0.8.0`（tag v0.8.0 → `9f8ecc93`）、`parity`（`16160df2`），
各在 `sqlite3.54.1+py3.14` 与 `sqlite3.53.1+py3.11` 两个环境。其他环境里读金样的用例 skip
（`MEMFW_CJK_GOLDEN_STRICT=1` 时失败），见 A4。

`record_structure.py` 另录一份**结构金样**：`search` 段非映射（两种形状）时，`fts` / `multihop` / `two_stage`
三个模式在基线 `16160df2` 上的 `memory_search` 回应（同样要求两个独立 vault 一致）。
归一化是 `elapsed_ms` 与 `recall_metrics` 的计时字段（A11）。

## 10. 时延门

`test_latency_gate.py` 是规格的**门**：4,000 节语料（2000 条记忆 × 2 节，25% `local-private`、25% `shared`），
两个 clearance 臂 × 原生/Fleet 两种模式，每个设置 50 个成对样本（10 条查询 × 5 次），
`p95(bm25) − p95(off) ≤ 150 ms`；10,000 节只测量并记录（`test_the_10k_section_latency_is_recorded`）。

* **作废**只看环境，不看时延差：测量前后任一 `load1 ≥ 15`，或穿插在样本间的固定 CPU 探针中位数达到本机标定值的
  2 倍。作废的那次留档、不参与判定，停顿 30 s / 60 s 后重测。2 倍只用本机数据核对过，故意取宽（取窄了 CI 上会一直 skip），
  待用 CI 留存的记录收紧。
* **判定**：第一次有效测量在门限内即通过；超限则补测到 3 次有效测量，用**全部有效样本合并后**的 p95 差判定
  （不是取最小值，慢样本都留在合并样本里）。作废满 3 次就停，用已有的有效测量判定，所以无法复核的超限仍然判红。
* 3 次全部作废时记「未判定」并 **skip**，同时向日志输出 `::warning`：规格写明这不算失败，但也不算通过。
* 每次测量的逐对原始样本、探针、CPU 时间、load 与（Linux 上的）PSI / cgroup / steal 计数，不论结果都写进 JSON；
  CI 上落在 `pytest-report-<shard>` artifact 的 `cjk-latency-gate-<arm>-<mode>.json`。
* 断言「两个设置确实走不同路径」（至少一半查询在 bm25 下顺序不同），否则时延差是在测同一条路径两次；
  这一条也让时延门在基线上必红（基线上 `bm25` 这个环境变量不存在）。
* `test_perf_record.py` 保留为纯记录（2000 条、10 条查询 × 3 次），不设门。

## 11. MANIFEST

`MANIFEST.sha256` 覆盖本目录除它自己以外的所有文件，格式与 `shasum -a 256 -c` 兼容：

```bash
cd tests/acceptance/fix-cjk-short-term-scoring && shasum -a 256 -c MANIFEST.sha256
```

整合修复（0.8.2 发版审计 I-1）：原 `test_off_unchanged.py`、`test_setting.py` 与 `tests/acceptance/relax_fts/` 下的同名文件在全量收集时撞名（目录无 `__init__.py`，prepend 导入模式），改名为 `test_cjk_off_unchanged.py`、`test_cjk_setting.py`；测试内容不变，`_cjk_baseline.py` 的键、本 README 的引用随之改名，MANIFEST 重算。

修订（0.8.2 发版复审 r2 I-5）：金样环境键缺失时改为 skip、`MEMFW_CJK_GOLDEN_STRICT=1` 时失败（A4）；
改了 `_cjk_matrix.py`、`_cjk_env.py`（KEEP_VARS）、四个读金样的测试文件与本 README，金样文件本身未改，MANIFEST 重算。

## 12. 非绝对路径 catalog 的「响亮降级」（r5b：原 2 条已知红按裁定改判据）

**r5b 现状**：r5 `eebb0684` 上全套 **177 条 = 174 passed / 3 skipped / 0 failed**，py3.14 ×2、py3.11 ×2 四遍一致
（junit：`claude-accept-cjk-r5b-work/r5b-py{314,311}-{1,2}.xml`）。

**裁定**（design「minimax r5 验收 REJECT 的裁定」）：沿用 r4 交付裁定 1，`MEMFW_CATALOG_DB` 只支持绝对路径；
不支持的写法响亮地降级是正确的失败关闭，不算缺陷。所以
`test_admission_cache.py::test_a_catalog_change_invalidates_the_cache` 的两格
`[tilde-built-with-the-catalog]`、`[symlink-built-with-the-catalog]`（`LOUD_DEGRADATION_CELLS`）改为「响亮降级」，
其余 6 格仍是零容忍。两格里**每一次**回答（同进程第一次 / 第二次 / 加 tombstone / 删 tombstone，
以及三个新进程回答）都必须是下面两种之一：

* **联合打分跑了**：顺序符合公式（3 行 `STATS_EXPECTED_ORDER`，tombstone 后 2 行 `STATS_TOMBSTONED_ORDER`）；
* **降级了，且响亮**，同时满足：
  1. **有理由码**：`errors` 里有以 `fts index unavailable:` / `cjk_short_scoring_failed` / `cjk_short_scoring_skipped:` 开头的码；
  2. **退回原排序**：`(id, score)` 列表与设置为 `off` 的孪生 vault（同一 catalog 形态、同一步、同进程）的回答逐项相同；
  3. 可见集合正确（不多不少）。

另外，不论是否降级：

* **不陈旧**：加 tombstone 后、删 tombstone 后，同进程回答与新进程回答**逐字节相同**；变更前同进程第二次 == 新进程；
* **不泄漏**：加 tombstone 后，同进程与新进程的回答里 `st-a` 既不在 ids 里，也不出现在回应文本任何位置；
* 两次都是联合打分时，冷热缓存回应逐字节相同。

是否降级**只记录、不要求**（R5-Q3：不支持的写法「可能」降级）。记录（`MEMFW_ADMCACHE_RECORD`）在 4 遍里完全一致：
`tilde/built-with-the-catalog` 7 次回答**全部**降级（`fts index unavailable: projection_accounting_mismatch`）；
`symlink/built-with-the-catalog` 只有同进程**第一次**降级（`fts index unavailable: catalog_database_symlink`），其余 6 次联合打分。

**区分力（变异，均在 r5 上、两格都杀死）**：把降级回答的 `errors` 去掉 → 红在「没有理由码」；把降级回答的结果反序 → 红在
「没有退回原排序」；让加 tombstone 后的同进程回答复用旧回答（模拟陈旧）→ 红；在回应里塞一个 `st-a` 字段 → 红在「不泄漏」。
r3 `b458e0e9` 上这两格同样绿（r3 的陈旧红在 `[tilde-already-built]`，不在这两格）；0.8.1 基线上
`[tilde-built-with-the-catalog]` 绿（基线同样响亮降级）、`[symlink-built-with-the-catalog]` 红（第二次回答不按公式），
因此基线清单去掉了前者（§7）。

### 12.1 r3 的三条红在 r5 上的去向

| r3 的红 | r5 上的状态 |
| --- | --- |
| `[tilde-built-with-the-catalog]`（降级） | r5 原样套件 8/8 红；**r5b 按裁定改为「响亮降级」后 4/4 绿** |
| `[symlink-built-with-the-catalog]`（降级） | r5 原样套件 8/8 红；**r5b 按裁定改为「响亮降级」后 4/4 绿** |
| `[tilde-already-built]`（陈旧，不稳定） | **0/8 复现**；新回归 `test_catalog_path_forms.py` 在 r5 上 8/8 绿、在 r3 上 5/5 红 |

### 12.2 r2 轮已修、r3 确认转绿的三条（r5 未变）

| r2 的红 | 状态 |
| --- | --- |
| `test_cjk_setting.py::test_invalid_environment_value_stops_startup[]`（空串） | 按 r3 补句 / I2 改写为「空串按未设置」，绿 |
| `test_cjk_setting.py::test_max_sections_environment_rejects_other_values[]`（空串） | 同上，绿 |
| `test_failure_modes.py::test_partial_admission_failure_is_not_silent` | 按「同源复审 #3 裁定」5 / r4 修订改写为两条「单条记忆读不了」测试，绿 |

## 13. 已知限制

* 响应不暴露原始 BM25 分数（只有名次分），所以 k1 / b / idf / tf 的**数值**无法从黑盒读出；
  套件用四个「顺序由常数决定」的合成库把常数钉在**顺序**上（§2），并核对并列规则与
  「分数优先于节 id」的对照。夹具的期望顺序由规格公式离线推出（推导写在各测试的 docstring 里），
  套件内**不含**任何 BM25 参考实现。
* `test_ties_break_by_ascending_section_id` 在基线上也通过（off 路径恰好也按 id 追加只命中短词的节），
  真正与基线区分的是对照测试 `test_score_outranks_section_id`。
* 并列裁决（分数相同按节 id 升序）在公开面上**钉不住**：联合候选语句没有 `ORDER BY`，行序来自 SQLite 的扫描顺序
  （实测 `EXPLAIN` 为 `SCAN s`，恒为节 id 升序），于是「显式并列裁决」与「稳定排序 + 行序巧合」产出相同结果。
  对抗审查 B 给过一条能区分两者的**白盒**单元测试（把并列行按相反顺序喂给排序函数：r2 通过、M02 失败），
  但 `tasks.md` T1 限定观察面只用公开入口，本套件不收白盒测试；记为已知限制，并建议开发侧补一条单元测试（报告 Minor）。
* `assert_switch_is_live` 只证明开关**接线**了（off 与 bm25 的回应不同），不证明分数语义；
  分数语义由 §2 的排序测试与四个「顺序由常数决定」的夹具钉住。
* 时延数字受本机负载影响，记录里带 `load1` 与 `cpu_count`。
* `dl` 是否含两个字段分隔符（`len(heading)+len(content)+len(title)+2`）规格与文档都没有写死；
  对抗审查 A 实测：少算这 2 个字符时，六个夹具（k1 / b / overlap / stats / spec / tie-control）
  的期望序**完全不变**，所以本套件不钉这个口径（期望序也不依赖它）。
* 回应里**没有**「联合打分已运行」的正向字段：`retrieval_health.score_kind` 在 off 下同样是 `bm25`，
  `results[].why` 同为 `lexical`，而 `score` 是排名融合分 `1/(60+rank)`——只要顺序相同，off 与 bm25 的
  `(id, score)` 就完全一样。所以「联合打分确实生效」只能钉在**顺序**上：cap 库的可见行因此做成
  1 / 2 / 3 次重复的梯度形状（`CAP_REPEATS`），使公式给出的联合顺序与 off 的节 id 升序不同（§5）。
* `test_an_unreadable_memory_is_not_counted_in_the_statistics` 是「先破坏记忆、再做第一次检索」：
  notes 索引在首次检索时才建，所以那条记忆的节**从未进过**索引，「不计入统计」在统计上不可区分
  （变异测试里「把读不了的记忆放进准入集合」在这条上存活）。真正钉住统计的是
  `test_a_visible_memory_that_cannot_be_read_is_not_counted_in_the_statistics`：索引在记忆可读时建好，
  额外记忆用 `STATS_UNREADABLE_MEMORY`（与 `STATS_PRIVATE_MEMORY` 同形状但**可见**，所以 clearance
  不会把它挡在统计之外），计入统计会把可见顺序从 `st-b, st-a, st-c` 翻成 `st-a, st-c, st-b`。
* 准入缓存的测试要测到「命中旧缓存」，必须先**静置**（`SETTLE_SECONDS`）：产品首次检索会写 catalog 库
  并刷新它的 ctime，代际因此落在 2 秒 racy 窗口内（`settled=False`），准入集合不入缓存。
  任何「调用后立刻改写」的用例都只能证明「重算的结果正确」，证明不了「缓存会失效」（见 §14）。
* `test_section_cap_visible.py` 只钉「上限按可见节计数」：它的可见行等长、两词 `df` 相同，
  即使隐藏行被错误计入 N / avgdl / df 也不会翻掉可见顺序；「语料统计只算可见行」由
  `test_admission.py` 的 stats 夹具（计入即翻序）钉住。

* 原生入口没有 `memory_explore` / `recall`（三版一致），所以关闭态矩阵只能非对称；见 §8 R5-Q1。
* `test_catalog_path_forms.py` 在**降级**回答上只钉「可见集合 + 新鲜度 + 响亮」，不钉公式顺序：
  降级时排序退回原路径，公式不适用；「不降级」由 `test_admission_cache.py` 的断言负责并单独报告（§12）。
  降级本身不是无条件的：只有已知缺陷那一格（`TOLERATED_DEGRADATION` = `tilde/built-with-the-catalog`）
  允许**被测量**的回答降级，其余 7 格一旦降级就响亮失败；**第一次**调用不再被丢弃，它必须响亮
  （r5 上符号链接形态在「索引还要现建」的那一次调用降级，见 §12），并把逐格降级形态写进
  `MEMFW_FORMS_RECORD` 指定的 JSONL。
* `test_sessions_meta.py` 的断言顺序是**结构在前、提示在后**：标记行（整表重算与否）与脏键行、
  `conversations list` 回退先判，`repair: rebuild` 最后判。r3 停在提示那一半（代理红），
  r4 `094031b5` 停在标记行那一半（行为红：整表重算把坏行修好了），r5 全绿（见 §14）。
* `test_sessions_meta.py` 的 ingest 入口是产品 Python API（`ConversationStore.ingest` + 注册进
  `memfw.history.sources.READERS` 的自造 reader）：没有能 ingest 任意 agent 源的命令行。
  观察到的一切都是公开面（`sessions status|rebuild`、`conversations list`）加只读 SQLite 内省，
  手改本身是 SQLite 故障注入。计时断言用「干净 meta 上同形状的增量 ingest」做基线，
  结构断言（标记行、脏键行、`repair`）承担判定。
* 会话库回归的语料是 40 会话 × 100 turn：整表重算与否由标记行结构判定，不靠耗时；耗时只作旁证
  （r5 手改态 0.083–0.089 s，r3 手改态 0.066–0.073 s，健康态 0.062–0.078 s）。

## 14. 本轮的区分力证据（r3 红 / r5 绿）

本轮**不重做源码变异**：独立验收作者不读 `src/`、`packages/`、开发者单测，无法在不读源码的前提下构造
锚点变异（r3 轮的 13 个变异由 `work/mut_r3final2_driver.py` 在沙箱里完成，过程与结果保留在
`work/mut_r3final2_*`、`work/mut-r3b-yvz2/`）。本轮新增的两组回归用**被测对象本身**做区分力证据：
r3 是「坏」的版本，r5 是「好」的版本。

| 回归 | r3 `b458e0e9` | r4 `094031b5` | r5 `eebb0684` | 红的断言 |
| --- | --- | --- | --- | --- |
| `test_catalog_path_forms.py`（8 参数） | **5/5 遍红**（py3.14 ×3、py3.11 ×2；每遍 8 参数里 1 条红） | 8/8 绿（缓存失效在 r4 已修好） | 8/8 绿 | `[tilde-already-built]` 加 tombstone 之后：同进程读到了旧准入（catalog 的变化没有让缓存失效） |
| `test_sessions_meta.py`（2 参数） | **2/2 红（代理红）** | **2/2 红（行为红）** | 2/2 绿 | r3：stale 的会话汇总表应提示 `repair: rebuild`（status 只有 `{"state": "stale", "sessions": 40}`）；r4：整表重算发生了——未变化会话的坏行被修好了 |

* 0.8.1 基线（`16160df2`）上这两组回归同样红，而且红得更彻底：四形态 8 个参数里 **7 条红**
  （基线没有联合打分，顺序不按公式；唯一绿的是 `[tilde-built-with-the-catalog]`——基线上 `~` 形态同样
  响亮降级，符合本模块「降级必须响亮」的契约）；会话库 **2/2 红**，且红在预置阶段
  （0.8.1 的 `memfw conversations` 根本没有 `sessions` 子命令，退出码 2）。
* 四形态回归比 r3 套件自带的 `[tilde-already-built]` 稳定得多：r3 套件那条在 r3 上 12 遍只红 5 次
  （它在第一次调用之后立刻改写，缓存常常还没变热），本模块先静置 `SETTLE_SECONDS = 3.0` 让缓存真正变热，
  于是 r3 上 5/5 复现。
* 会话库回归的两种红要分开看：**r3 是代理红**（r3 从来没有这个缺陷，只差 r5 新增的 `repair` 提示字段，
  见 §8 R5-Q9）；**r4 `094031b5` 才是行为红**——r4 引入了「每次 sync 整表重算」，标记行被修好
  （`sessions5-r4-py314.xml`，断言原文「整表重算发生了——未变化会话的坏行被修好了」）。
  断言顺序因此是结构在前、提示在后。实测耗时也印证：r4 手改态 ingest **0.186–0.191 s**，
  而 r3 0.030–0.041 s、r5 0.024–0.040 s（同一 store、同一形状）。
  注意耗时阈值（`5 × healthy + 0.5` = 0.66 s）**抓不住** r4，判定完全由结构断言承担（§13）。
* 四形态回归在 r4 上是 **8/8 绿**（`forms3-r4-py314.xml`）：缓存失效那一半在 r4 就修好了，
  r3 的红只属于 r3。两组回归因此指向两个不同的版本：四形态 → r3 坏、r4 起好；
  会话库 → r4 坏、r5 好。
* **Q10 的反序 PRAGMA 臂没有 r3/r5 区分力**：`test_cjk_ranking.py` 在 r3 与 r5 上同为 11 passed
  （对抗审查独立复跑确认），它是一条面向未来的守卫，不是本轮的区分力证据。
* 其余改动的区分力：Q10 的反序 PRAGMA 臂（`test_ties_do_not_depend_on_the_order_the_candidates_are_read_in`）
  在 r5 上通过；Q5 的 `test_the_split_is_meaningful_and_satisfiable` 用两臂金样钉住前提，
  前提不成立时会响亮失败；三处 skip（Q12/Q15/Q16）的用例体里都留了「若被执行就失败」的断言，
  skip 标记被移除时会立刻暴露。

### 14.1 r3 轮的变异记录（13 个，全部杀死；保留备查）

在沙箱里把 r3 交付 ref 的源码改坏再跑套件（驱动 `work/mut_r3final2_driver.py`，沙箱
`work/mut-r3b-yvz2/`，结果 `work/mut_r3final2_results.json`、日志 `work/mut_r3final2_driver.log`）：
M05（语料统计算进不可见行）、M06（上限按全部节计数）、M07（上限 off-by-one）、M09（代际忽略 ctime）、
M10（代际忽略 catalog 库 / `-wal` 签名）、M13（空串当成有效值）、M14（`search` 非映射不报错）、
M16（读不了的记忆仍进准入集合）、M17（Fleet 模式不跑联合打分）、M20（off 态仍跑联合打分）、
M21（准入忽略 tenant）、M22（跳过码被推导成理由码）、M23（理由码表新增 `cjk_` 码）——
**13/13 全部被杀死**；M09 / M10 / M16 是补测后杀死的（见 r3 报告 §5.1）。

### 14.1 上一轮（r2）的变异记录（编号体系不同，保留备查）

在沙箱里把交付 ref 的源码改坏再跑套件（**27 个变异**：排序常数、tf、idf、候选集合、并列规则、
两个 `skipped:*` 码与 `failed` 码、节数上限、设置校验、非 CJK 门、引号门、索引写入、shadow 标记，
以及联合打分各语句的失败回退）：

* **被杀死（23 个）**：M01、M03–M13、M16–M20、M22–M27。
  * M03（k1）、M04（b）、M06（tf 重叠）、M07（统计口径）由「顺序由常数决定」的库杀死；
  * M10（完全不记 `cjk_short_scoring_failed`）由四条故障测试一起杀死；
  * M19（shadow 失败给主查询打码）由 `test_shadow_failure_does_not_mark_the_primary_query` 杀死
    （对抗审查 B 的 Critical；补这条测试之前它存活）。
  * M20（去掉 CJK 门）由 5 条测试杀死，其中 `test_long_cjk_queries_do_not_take_the_joint_path`
    是新加的前提断言（对抗审查 B 的 Important 1）；
  * M22（去掉引号门）由 §5.1 的 2 字引号短语杀死；M23（大小写敏感计数）由
    `test_query_case_does_not_change_the_joint_ranking` 杀死；M24（无分隔符拼接计 tf）由
    `test_term_frequency_does_not_cross_field_boundaries` 杀死——这三个在补测试之前都存活；
  * M25（节数查询失败当成空范围）、M26（统计查询失败用默认值继续）、M27（失败码只在有长词时记）
    分别由 §5.2 的三条新故障测试杀死。
* **修复方向（2 个，不算缺口）**：M14（空环境变量被接受）、M15（上限空环境变量被接受）让
  `test_invalid_environment_value_stops_startup[]` 与 `test_max_sections_environment_rejects_other_values[]`
  这两条**已知红**转绿且不产生新失败——这正是 Important 1 的修法方向。
* 判定口径：目标文件里已有「交付提交上本来就红」的测试时（`test_cjk_setting.py`、`test_failure_modes.py`），
  不能用退出码判杀死，要比较**失败集合**与未变异时的差集；`work/run_mutants_final.py` 按此实现，
  并把「已知红转绿」单独记为 `turned_green`。
* **等价或公开面不可观测（2 个，补测试也杀不掉）**：
  * M21「去掉 trigram 门」：unicode61 索引上切词结果里短词恒为空，联合路径在更外层就被
    「没有短词」挡下，这道门不可达。
  * M02「去掉并列时的节 id 排序」：候选行来自没有 `ORDER BY` 的 SQL，实测 11 次联合打分
    （3 个库、native 与 Fleet、带与不带准入过滤）全部按节 id 升序到达，并列顺序因此不变。
    单元层面（把并列行按非升序喂入）该变异会改变输出，但公开面上构造不出这种输入（§13）。
