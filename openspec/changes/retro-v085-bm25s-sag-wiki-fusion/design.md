# retro-v085-bm25s-sag-wiki-fusion design

回溯记录，2026-12-20 按任务 P0-6 补写。对应 PR #138（squash 提交 `130dbe32`，记为 v0.8.5，2026-12-20 合并，36 个文件，+3521/−96）。这个 PR 合并时没有 openspec，没有改 `docs/`，GitHub 上没有 review 记录。本文按仓库的五问格式事后补记，不授权任何改动。

标注：〔事实〕来自提交、PR 描述和固定快照的代码；〔推断〕是从 diff 和条目对应读出来的，没有文字记录佐证；〔未知〕是当时没有留下的记录。本次补写未取得 #138 终审全文，第 4 节的 P2 编号与问题摘要沿用写作前已存在的回溯草稿，只对代码去向做了独立核对，原始措辞仍待核。

快照：除另注外，本文的源码与测试行号以 `5eeb0d6b`（v0.8.7）为准，「当前」一类说法也指该快照；其后 `main` 上的行号已有漂移。明确写 `130dbe32`、`19b3eadc` 或 `d73287b1` 的地方指那个提交。

## 1. 要解决什么问题？不改会怎样？

〔未知〕PR 描述有 Summary 和 Verification 两节，没有单独的问题陈述。〔事实〕它做了三件事：

1. BM25S 适配器（`packages/adapters/memfw-adapter-bm25s`）：mmap 加载（失败回落 eager）；静态基座加轻量增量叠加层，`delta_threshold=128`，超过阈值自动合并；可选的 `include_cards` / `include_wiki`。
2. `RecallKernel` 分三档：`TIERS = ("fast", "balanced", "accurate")`（`src/memfw/recall/boundary.py:16`），加 1-hop SAG 结构扩展（`src/memfw/recall/sag.py`）和 accurate 档的 heavy 源（`pageindex`、`lightrag`、`graphrag`，`boundary.py:18`）。
3. `src/memfw/wiki/`：从 Markdown 记忆抽取 wiki 条目，`memfw wiki stage / check / approve / list / reindex`（`src/memfw/cli.py:4111-4188`），`WikiRecallProvider`，OKF `--include-wiki`，MCP 只读工具。

不改会怎样〔推断〕：`tier` 只接受 `fast`，没有结构扩展；改一条记忆要重建整个 BM25S 矩阵；没有 wiki 条目这条产物线。这些都是新增能力，不改就没有，不会坏。

## 2. 有哪些可行方案？为什么选当前方案？

〔未知〕PR 描述没有记录被否决的方案。能从代码和测试确定的选择：

- **默认档不变。** 运行时入口的 `tier` 缺省是 `fast`（`src/memfw/runtime/search.py:1542`），`RecallBoundary.tier` 本身是必填字段（`src/memfw/recall/boundary.py:28-30`）。`tests/test_v085_fusion_e2e.py::test_default_tier_is_the_pre_tier_call`（定义在 `:253`）和 `tests/test_recall_sag_tiers.py::test_fast_wire_shape_and_explicit_source_boundary` 各钉住一部分：前者在同一版本内比较不传 `tier` 与显式 `fast`，结果 id 列表和顶层键集合相同，且没有 `tier` 键（`:257-259`）；后者断言 `fast` 的 `RecallOutcome` 序列化后没有 `tier` 和 `segments`（`:269-271`）。
- **SAG 有硬上限。** `sag.py:19-21`：`MAX_SEEDS = 8`、`MAX_EDGES = 64`、`MAX_REFS = 16`。`tiered_search` 至多做一次 SAG 1-hop，accurate 档另外至多调用两次 heavy 源；步数上限 `MAX_ESCALATION_STEPS = 2` 只计 heavy 源，不计 SAG（`escalate.py:27,389-391,407,432-433`）。
- **wiki 准入 fail-closed。** `src/memfw/wiki/job_builder.py:1-7`：抽取是确定性的，条目正文是某一节原文的前缀；clearance 之外的记忆只计数，不列 id。
- **MCP wiki 工具默认关。** 开关 `mcp.wiki` 必须严格为 `True`（`tests/test_v085_fusion_e2e.py::test_wiki_tools_are_opt_in`）。
- **名实不符的一处。** PR 描述写 "Lazy-imported integration of `memfw-wiki-gate` and `memfw-adapter-wikigen`"。〔事实〕`src/` 下对这两个包没有任何引用（`git grep`），`src/memfw/wiki/` 不导入模型、embedder 或网络客户端（`src/memfw/wiki/__init__.py:7`）。核心的 wiki 是抽取式的，不经模型生成。

## 3. 请求与数据流、状态保存位置

- **BM25S 增量。** `store.update()` 重读当前准入语料，算出变更集与隐藏集，返回构建结果，不写盘（`store.py:716-814`）；`store.save()` 把它写成新的代际目录，再用 `os.rename` 原子发布（`store.py:853-977`）。有可用基座时，`save()` 优先用硬链接复用基座的模型文件，文件系统不支持时改为复制（`store.py:906-913`）。状态在适配器的数据目录里，不在 vault 的 Markdown 中。模型文件带完整性清单是 0.8.6 才加的（`INDEX_FORMAT = 4`，`store.py:73`）。
- **分档召回。** `RecallBoundary.tier` 不是 `fast` 时，`kernel.py` 改调 `recall/escalate.py` 的 `tiered_search`：第一波 → SAG 1-hop →（仅 accurate）heavy 源。返回 `TieredOutcome`，比 `RecallOutcome` 多 `tier`、`segments` 等字段。每一跳里解析成记忆 id 的候选仍要过 `FilterPolicy` 和调用方准入（`coordinator.py:540-577,633`）；segment（例如笔记的一节）不经调用方准入，由 `segment_verdict` 按租户、隐私级别和来源单独过滤（`coordinator.py:607-621`，`src/memfw/recall/policy.py:546-568`）。
- **Wiki。** `stage` 从已放行的记忆生成候选；`check` 重新核对源哈希、源当前隐私级别、正文是否仍在源里；`approve` 先对每个已检查条目再核对一次，任一核对不通过就在写入之前整批拒绝（`src/memfw/wiki/intake.py:142-146`）。全部通过后才逐条写入，最后重建索引（`:147-149`）；单个文件的替换是原子的（`src/memfw/wiki/store.py:131-145`），整批不是，也没有回滚：中途遇到 I/O 失败，可能一部分条目已是 `approved`，索引也没有重建。条目是 `wiki/` 下的 Markdown，这是权威状态；`wiki/.derived/` 是可删除的派生索引。
- **读路径。** `WikiRecallProvider` 和 `runtime/wiki.py` 逐条核对源仍然可提供（`src/memfw/wiki/read.py` 的 `servable_source`）。MCP wiki 工具在 `runtime/wiki.py`，只读，受 `mcp.wiki` 控制。但 0.8.5 的 `WikiRecallProvider` 读路径不是只读的：`130dbe32` 的 `src/memfw/wiki/provider.py:50` 调 `index_rows()`，后者经 `ensure_index()` 在需要时重建 `wiki/.derived/`（`130dbe32` 的 `src/memfw/wiki/store.py:183-195`）。这一点由 #139 改掉。

## 4. 可能失败的地方、如何发现、恢复或停止

〔事实，来自历史任务摘要〕合并前有一份第三方只读终审（针对评审尖端 `be7d1d53`，结论 REQUEST_CHANGES：无 P0，2 条 P1，12 条 P2，静态追踪、未运行测试）。原始全文未在 GitHub PR review/comment API、仓库或本次可检索历史中找到。下表的问题摘要来自现有回溯草稿，代码去向已在 `5eeb0d6b` 上逐项核对；「`130dbe32`」表示修复在 squash 提交内，即 `git diff be7d1d53 130dbe32` 的 10 个文件（+121/−33）之中。

| 终审编号 | 问题 | 去向 |
|---|---|---|
| P1-1 | `okf export --include-wiki` 不按 `--clearance` 过滤 | `130dbe32` 已修：`src/memfw/okf/export.py:217,469`；测试 `test_okf_include_wiki_respects_narrow_clearance` |
| P1-2 | Fleet `recall` 在非 `fast` 档用默认 `FilterPolicy`，丢掉调用方 clearance | `130dbe32` 已修：`src/memfw/runtime/fleet_compat.py:6076-6080` |
| P2-1 | SAG 未配置且无命中时报 `no_seeds` 而非 `not_configured` | `130dbe32` 已修：`recall/escalate.py:399-408` |
| P2-2 | `if reader is None: continue` 死代码 | `130dbe32` 已修：`recall/escalate.py:419-420` |
| P2-4 | heavy 波的 `segments` 没并入结果 | `130dbe32` 已修：`recall/escalate.py:451-456` |
| P2-6 | `WikiStore.list` 跟随符号链接目录 | `130dbe32` 已修：`src/memfw/wiki/store.py:121-123` |
| P2-7 | bm25s `read_extra` 读文件无大小上限 | `130dbe32` 已修：`extras.py:41,47-48`，64 KiB |
| P2-9 | SAG 取样依赖文件系统顺序 | `130dbe32` 已修：`recall/builtin.py:483-490` |
| P2-3、5、8、10、11、12 | balanced 档显式 heavy 源无痕迹；wiki provider 读路径写 vault；bm25s 模型文件无 fsync 无摘要；`_tier_search` 丢弃 `rounds` / `shadow_*`；`MAX_SCANNED` 静默截断；按 glob 顺序选基座 | PR #139（0.8.6）逐项修复。〔推断〕依据是 0.8.6 的 CHANGELOG 条目与这六条一一对应 |

〔事实〕P2-1、P2-4、P2-6、P2-7、P2-9 在 `130dbe32` 里没有专门回归测试：`git grep no_seeds 130dbe32 -- tests/` 没有命中，`tests/test_recall_sag_tiers.py` 里对 `segments` 只断言 `fast` 档不带它（`130dbe32` 的 `:222`，`5eeb0d6b` 的 `:271`），#138 新增的四个测试文件里没有针对符号链接目录、64 KiB 上限或取样顺序的用例。P0-5(e) 所列的四项是 P2-1、P2-4、P2-7、P2-9；本文另列 P2-6，因为 `WikiStore.list` 的符号链接拒绝也没有对应测试。

其他失败点：

- **mmap 文件被截断。** 0.8.5 只在加载期兜底（`test_adapter_bm25s_delta.py::test_load`）；0.8.6 加了加载前校验，从磁盘读代际时能挡住已经损坏的文件；代际加载之后文件再被外部改坏，仍然发现不了，`score()` 阶段的 SIGBUS 仍可能发生（见 `retro-v086-fusion-hardening/design.md` 第 4 节）。
- **冻结套件。** 新增的 `wiki` 命令行让 `add-native-hooks` 的帮助文本规则多放行一行，`anh_support.py` 与其 MANIFEST 在同一提交里改动。审计见 `reports/frozen-suite-audit-0.8.4-0.8.5.md`。
- **停止。** 只就默认调用路径而言：关掉 `mcp.wiki`，MCP 的 wiki 工具不可用（`src/memfw/runtime/wiki.py:51-58`）；不传 `tier`，召回走 `fast`；不在 `runtime.recall.adapters` 里配 bm25s，它不参与召回。这三项不覆盖全部 wiki 入口：`WikiRecallProvider` 由 `runtime.recall.adapters` 单独启用，要另外移除（`src/memfw/wiki/provider.py:3`）；`memfw wiki` 命令和 `okf export --include-wiki` 不受 `mcp.wiki` 控制，不调用即不生效（`src/memfw/cli.py:4111-4193,4221-4242`）。

## 5. 用什么测试验证？结果能证明什么，还有什么没验证？

〔事实〕#138 带来四个测试文件，共 36 个测试函数（按函数名与父提交 `5cbd58b0` 对比；参数化函数只计一次，不等于 pytest 收集的用例数）：`tests/test_v085_fusion_e2e.py`（10）、`tests/test_recall_sag_tiers.py`（8）、`tests/test_llm_wiki.py`（10）、`tests/test_adapter_bm25s_delta.py`（8）。PR 描述记录的验证是 ruff、mypy、`memfw-spec-trace --check-manifest` 通过，以及隔离跑这四个文件加 `tests/test_okf_export_scratch_safety.py` 等。合并后 `main` push 运行 `50601062865` 为 success。

这些测试证明（按用例名）：

- 同一版本内，不传 `tier` 与显式 `fast` 的结果 id 列表和顶层键集合相同，回复没有 `tier` 键；`fast` 的内核结果序列化后没有 `tier` 和 `segments`。没有与分档之前的版本比较，也没有比较其余字段的值；
- SAG 在扩展前后都过滤，记忆 id 的调用方准入不能被第二个源绕过（`tests/test_recall_sag_tiers.py:282-296`，用例不含 segment），heavy 源的步数上限与截止时间会拦住后续工作；
- wiki 的状态机、源变更后阻止 check 与 approve、隐私收紧后阻止、撤回的源在所有出口下架；派生索引删掉后召回会重建它（`130dbe32` 的 `tests/test_llm_wiki.py:133-141`）；一次 MCP `wiki_search` 前后 `wiki/w-*.md` 的内容不变（`130dbe32` 的 `tests/test_v085_fusion_e2e.py:306-308`，只比对这些 Markdown 文件，不覆盖 `wiki/.derived/`）；
- BM25S 叠加层的复用、掩码、重载、清除，以及只带 delta 的 id 在残留清理里可见。

不属于 #138 的证明：召回不写派生索引、只读 wiki 目录上仍能召回，这两点到 #139（`19b3eadc`，0.8.6）才实现并有测试（`19b3eadc` 的 `tests/test_llm_wiki.py:125,148,171`）。

没验证的（截至 `5eeb0d6b`）：

- GitHub 上没有 review 记录；终审是静态追踪，没有运行测试，当时环境里也没装 bm25s 和 jieba。
- P2-1、P2-4、P2-6、P2-7、P2-9 的修复没有专门回归测试；其中 P0-5(e) 的四项为 P2-1、P2-4、P2-7、P2-9。
- delta 层与基座的分数是否可比、名次倒置率多少，没有测量（当时列为 P0-5 的待核项）。后续：`d73287b1` 让叠加层按基座的统计量打分，并加了与全量重建比较倒置率的测试（`tests/test_p0_5_store_defects.py:155-190`，合成语料，断言倒置率不超过 0.05）。
- bm25s 的 wiki 准入不校验 `source_hash`（当时列为 P0-5 的待核项）。后续：`d73287b1` 对带 `source_id` 的 wiki 条目加了校验（`extras.py:45-61,85-86`），测试见 `tests/test_p0_5_store_defects.py:78,98`。

以上两处后续的行号以 `d73287b1` 为准；该提交晚于 `v0.8.7`，不在 0.8.5 至 0.8.7 的任何一版里。
