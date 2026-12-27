# retro-v086-fusion-hardening design

回溯记录，2026-12-20 按任务 P0-6 补写。对应 PR #139（提交 `19b3eadc`，2026-12-20 合并，13 个文件，+552/−29）。版本号由其后的 PR #140（`2daf910b`）改到 0.8.6，`v0.8.6` 指向 `2daf910b`。这个 PR 合并时没有 openspec，没有改 `docs/`，GitHub 上没有 review 记录。本文按仓库的五问格式事后补记，不授权任何改动。

标注：〔事实〕来自提交、PR 描述、历史任务摘要和固定快照的代码；〔推断〕是从条目对应读出来的，没有文字记录佐证；〔未知〕是当时没有留下的记录。#138 终审全文未取得，不作为事实来源；凡涉及终审编号的对应关系都是〔推断〕。

快照：除另注外，本文的源码与测试行号以 `5eeb0d6b`（v0.8.7）为准，「当前」一类说法也指该快照；其后 `main` 上的行号已有漂移（例如 `d73287b1` 改过 `store.py` 和 `wiki/store.py`）。

## 1. 要解决什么问题？不改会怎样？

〔事实〕PR 描述第一句是 "Hardens the v0.8.5 fusion stack"，分三条线：

1. **BM25S 模型文件**（`packages/adapters/memfw-adapter-bm25s`）：`fsync` 每个 `*.index.*` 模型文件，目录 `fsync` 为尽力执行；`manifest.json` 记 `{size, sha256}` 清单（`INDEX_FORMAT` 3 → 4，`store.py:73`）；从磁盘加载代际之前校验；这时发现损坏，就自动隔离并重建。已经加载的代际在指纹未变时不再复查（见第 4 节）。
2. **Wiki 严格只读召回**（`src/memfw/wiki/`、`src/memfw/runtime/wiki.py`）：`index_rows(readonly=True)` 用 SQLite `mode=ro` 打开派生索引（`wiki/store.py:203-233`），指纹相符就直接读，只读挂载本身不触发回退；索引缺失、是符号链接、指纹不符或读取失败时，才回退到内存扫描。两条路都不写文件；wiki 工具回报 `truncated`（`runtime/wiki.py:128,173`）。
3. **`balanced` 档可观测性与参数对齐**（`src/memfw/recall/`）：显式请求 heavy 源时记 `SourceScope(name, "skipped", "tier", 0, 0)`（`escalate.py:380`），`"tier"` 进 `SKIP_REASONS`（`boundary.py:20-22`）；固定波次的 `balanced` 和 `accurate` 拒绝任何显式的 `rounds`，不只是非法值，调用方要省略它或传 `None`（`src/memfw/runtime/search.py:1589-1591`）；`shadow_*` 则干净地忽略。

〔推断〕这三条线对应 #138 终审的六条 P2（编号沿用 `retro-v085-bm25s-sag-wiki-fusion/design.md` 第 4 节，终审原文未核对）：模型文件对应 P2-8，只读召回对应 P2-5，`balanced` 档对应 P2-3，`rounds` / `shadow_*` 对应 P2-10，`truncated` 对应 P2-11，「按 `mtime_ns` 选最新基座」（`store.py:712`）对应 P2-12。依据是 CHANGELOG 条目与该节的问题摘要一一对应，PR 描述没有引用终审编号。

不改会怎样〔推断；依据代码路径与 PR 描述，#138 终审全文未取得，不能作为事实核对〕：截断的 npy 在 mmap 下可能在 `score()` 阶段触发无法捕获的 SIGBUS；作为 recall 适配器启用时，派生索引指纹相符就直接读，但索引缺失或失效时，一次 `memory_search` 会尝试在 `<vault>/wiki/.derived/` 重建它，在只读挂载上可能引发文件系统错误（`OSError`）或 `sqlite3.Error`（`130dbe32` 的 `src/memfw/wiki/store.py:159-191`）；`balanced` 查询的调用方分不清「本档不跑」和「没配」。

## 2. 有哪些可行方案？为什么选当前方案？

〔未知〕PR 描述没有记录被否决的方案。PR 描述记下了评审中改掉的一处：`provider.refresh()` 原先不处理 `ModelIntegrityError`，评审指出后改为捕获它并落到 `store.update()` + `store.save()`（`provider.py:275`）。

能从代码和测试确定的选择：

- **校验放在加载之前。** `_verify_model_files`（`store.py:1020`）在 `bm25s.BM25.load(mmap=True)` 之前核对清单、类型、大小和 SHA-256。
- **旧代际 fail-closed 到 eager。** 没有 `model_files` 清单的 format-3 代际用 `mmap=False` 加载（`test_legacy_without_inventory_uses_eager_load`）。
- **`docs.json` 不变。** 清单写进 `manifest.json`，为了保持关闭态下 forget 残留的逐字节一致（PR 描述）。
- **`balanced` 不置 `partial`。** 只记一行 scope，不翻转 `partial=True`。

## 3. 请求与数据流、状态保存位置

- **BM25S。** `store.save()` 写模型文件后逐个 `fsync`（`store.py:1006-1014`，出错即抛出），再原子发布；临时目录和索引目录的 `fsync` 是尽力执行，`OSError` 会被忽略（`store.py:980-987`）；`store.load()` 先 `_verify_model_files`，失败抛 `ModelIntegrityError`（`store.py:89`）；`provider.refresh()` 捕获后走重建，把坏代际隔离。这条路径只在需要从磁盘读代际时才走：进程内已有加载好的代际且指纹未变时，`refresh()` 直接返回它，不调 `store.load()`，也就不校验（`provider.py:267-270`）。状态在适配器数据目录的代际目录里。
- **Wiki 只读。** `WikiRecallProvider.search()` 调 `index_rows(readonly=True)`：以 `mode=ro` 打开派生索引；索引缺失、是符号链接、指纹不符或读取失败，就在内存里扫 Markdown。`wiki/.derived/` 可以不存在，也可以不可写。
- **`balanced` 档。** `tiered_search` 遇到显式写进 `boundary.sources` 的 heavy 源时，不执行，只追加一行 `skipped/tier`。

## 4. 可能失败的地方、如何发现、恢复或停止

- **加载时发现模型文件损坏。** `search()` / `status()` 从磁盘加载代际时校验不过，不会崩溃，而是隔离后重建（`test_provider_quarantines_and_rebuilds_corrupted_generation`；用例截断文件后新建了一个 provider，`tests/test_adapter_bm25s_delta.py:298-299`）。模型文件 `fsync` 失败时中止发布（`test_model_sync_failure_aborts_publication`，只对 `*.index.*` 文件注入失败）；目录 `fsync` 失败不中止发布，也不报告。
- **加载之后文件才损坏。** 不会被发现，也不会自动恢复：指纹未变时 `refresh()` 直接返回已加载的代际（`provider.py:267-270`），`search()` 和 `status()` 都不重新校验（`provider.py:312,362`）。被映射的文件若遭外部截断，`score()` 仍可能触发 SIGBUS。提交 `19b3eadc` 的说明也写明，哈希校验 "cannot prevent later external mutation"。怀疑文件被外部改坏时，重启进程或重新创建 provider，让下一次请求从磁盘加载并校验。
- **只读 vault。** `test_provider_search_on_readonly_wiki_dir_never_writes`、`test_readonly_index_fingerprint_mismatch_falls_back_without_writing` 钉住不写。
- **`truncated` 只报有无。** 不透露被扣下的条目数（`test_wiki_tools_report_scan_truncation_without_withheld_counts`）。
- **停止。** BM25S 完整性校验没有独立的关闭开关。恢复 0.8.5 的旧代际目录不能代替版本回滚：加载器 `store.load()` 仍能以 eager 模式读没有清单的 format-3 代际（`store.py:1064-1074`），但格式号参与指纹和 scope 的计算（`store.py:240,725-741`），所以正常的 `provider.refresh()` 按当前指纹找不到旧代际（`provider.py:267-292`），`update()` 也因 scope 不符不拿它当基座（`store.py:775-776`），结果是全量重建并发布 format 4，发布后还会尽力删除其他代际目录（`store.py:941,973-975`）。以上由读代码得出；`test_legacy_without_inventory_uses_eager_load` 只改写当前代际的清单后直接调 `store.load()`，不覆盖这条路径。
- **回滚。** 提交 `19b3eadc` 的说明里，BM25S 一项写的回滚办法是还原该提交并重建派生索引。实际的版本回滚和索引重建流程没有在本次回溯中验证。
- **流程。** 13 个文件在 46 分钟内合并，GitHub 上没有 review 记录；PR 描述引用的交叉评审和 `sa-verify` 回执不在仓库里。

## 5. 用什么测试验证？结果能证明什么，还有什么没验证？

〔事实〕#139 在 #138 的四个测试文件里加了 13 个测试函数（`git show <sha>:<file>` 对比函数名；参数化函数只计一次，不等于 pytest 收集的用例数）：

- `tests/test_adapter_bm25s_delta.py`（7 个）：`test_sync_and_inventory_full_and_delta`、`test_integrity_before_loader`、`test_legacy_without_inventory_uses_eager_load`、`test_legacy_truncated_file_returns_none_without_mmap`、`test_provider_quarantines_and_rebuilds_corrupted_generation`、`test_newest_matching_base`、`test_model_sync_failure_aborts_publication`；
- `tests/test_llm_wiki.py`（3 个）：`test_provider_reads_matching_index_without_rebuilding_or_scanning`、`test_readonly_index_fingerprint_mismatch_falls_back_without_writing`、`test_provider_search_on_readonly_wiki_dir_never_writes`；
- `tests/test_recall_sag_tiers.py`（2 个）：`test_balanced_reports_explicit_heavy_sources_without_running_them`、`test_fixed_waves_reject_rounds_and_ignore_shadow_hooks`；
- `tests/test_v085_fusion_e2e.py`（1 个）：`test_wiki_tools_report_scan_truncation_without_withheld_counts`。

没有新的测试文件，也没有验收套件。

合并后 `main` push 运行 `50607618566` 为 success，tag `v0.8.6` 触发的 CI 运行 `50620259279` 为 success。

没验证的：

- PR 描述的「62 passed」「红绿差分」是作者自述，仓库里没有回执。
- 没有针对「损坏代际在 `score()` 阶段触发 SIGBUS」的端到端复现；测试验证的是加载前的拦截。也没有测试覆盖「同一个 provider 加载之后文件再损坏」。
- 没有针对「只读挂载上存在有效索引」的测试：读有效索引的用例在可写目录上跑，只读目录的用例先删掉了 `.derived/`。
- 仓库外的评审记录无法核对，包括 #138 终审全文。
