# retro-v087-context-mcp-profiles design

回溯记录，2026-12-20 按任务 P0-6 补写。对应 PR #141（提交 `5eeb0d6b`，2026-12-20 合并，23 个文件，+2524/−20）。版本号在同一个 PR 里改到 0.8.7，tag `v0.8.7` 指向该提交。这个 PR 合并时没有 openspec，没有改 `docs/`，GitHub 上没有 review 记录。本文按仓库的五问格式事后补记，不授权任何改动。

标注：〔事实〕来自提交、PR 描述和当前代码；〔推断〕是从 diff 读出来的，没有文字记录佐证；〔未知〕是当时没有留下的记录。

## 1. 要解决什么问题？不改会怎样？

〔未知〕PR 描述只有 Summary，没有写问题陈述。〔事实〕它加了四项可选能力，都自称关闭态逐字节不变：

1. **MCP 工具集 profile**（`src/memfw/mcp/profiles.py`，252 行）：`memfw-mcp --profile lean`（`MEMFW_MCP_PROFILE`）只暴露 6 个工具；`--toolsets`（`MEMFW_MCP_TOOLSETS`）按组组合。
2. **分级细节的上下文编译器**（`src/memfw/context/compiler.py`，493 行）：`memory_context` 的 `graded_detail` 与 `cache_friendly_order`。
3. **溯源同步**（`src/memfw/curation/provenance_sync.py`，377 行）：源文件改动后，引文未变则零模型调用迁移到新版本，引文变了进入 6 小时的 `stale` 宽限（`DEFAULT_STALE_GRACE_HOURS = 6`，`:31`）。
4. **C5-Bench**（`eval/c5_bench.py`，484 行）：`python -m eval.c5_bench --json`，对编译后的上下文包打 Complete / Current / Cited / Compact / Consistent 五个分。

不改会怎样〔推断〕：这些都是新增的可选能力，不改就没有，不会坏。

## 2. 有哪些可行方案？为什么选当前方案？

〔未知〕PR 描述没有记录被否决的方案。能从代码确定的选择：

- **未知 profile 失败关闭。** `VALID_PROFILES = ("full", "lean")`（`profiles.py:21`）；未启用的工具被调用时回 `tool_not_enabled`（`profiles.py:11`）。
- **三个入口默认关。** MCP 服务端、工具函数和运行时的默认值都是 `False`（`src/memfw/mcp/server.py:407-408`、`src/memfw/mcp/tools_context.py:48-49`、`src/memfw/runtime/runtime.py:4587-4588`）。
- **溯源同步是纯内存库。** 只有 dataclass 和函数，不落盘。

两处名实不符（〔事实〕，P0 核对时发现，PR 描述与 CHANGELOG 没有说明）：

- `compile_graded_context` 和 `compile_context_pack_payload` 的函数默认值是 `True`（`src/memfw/context/compiler.py:295-296,419-420`），而 `compile_context_pack_payload` 由 `memfw.context` 导出。绕过入口直接调这两个函数，默认启用新行为。
- `memory_context` 的 MCP `inputSchema` 只声明 `limit_tokens`、`v`、`policy`、`slots`、`if_version`（`src/memfw/mcp/schema.py:172-209`）。服务端还接受 `phase`、`query`、`session_ref`、`slot_budgets`、`graded_detail`、`cache_friendly_order`（`server.py:400-408`），按 schema 调用的客户端看不到后两个开关。

## 3. 请求与数据流、状态保存位置

- **Profile。** `--profile` / `--toolsets` 或两个环境变量 → 服务端启动时解析 → `tools/list` 经 `filter_tools` 过滤 → 调用被禁工具时在派发前回 `tool_not_enabled`。状态只在进程内。
- **分级编译。** `memory_context` 的两个参数 → `runtime.py:4707` 的 `if graded_detail or cache_friendly_order:` → `compile_context_pack_payload`（`:4710`）→ 结果放进回复的 `compiled_context` 键。不落盘。
- **溯源同步。** `reconcile_source_update`、`replace_stale_atomically`、`sweep_expired_stale`、`detect_multi_source_conflicts`（`provenance_sync.py:175,255,292,314`）。〔事实〕`src/` 里没有调用方：`git grep provenance_sync -- src/ eval/ scripts/ packages/` 只命中 `eval/c5_bench.py:25`。`stale` 状态只存在于函数返回值里，没有持久化，也没有运行时入口。
- **C5-Bench。** 读内置的合成用例，逐维打分，`composite` 低于 0.85 判不通过（`eval/c5_bench.py:248`）。不联网，不调模型。

## 4. 可能失败的地方、如何发现、恢复或停止

- **停止。** 不传 `--profile` / `--toolsets`、不传两个编译开关，即回到原行为。溯源同步没有可停的东西：它没有接线。
- **tag 先于 CI 完成。** tag 和 GitHub release 在合并后数秒内推出，`main` push 运行 `50635165852` 随后在延迟门禁上失败；同一提交的 tag 运行 `50635176827` 和下一次夜间运行 `50642718074` 为 success。〔未知〕门禁失败与本 PR 的改动是否有关；`reports/latency-gate-0.8.7.md` 记录了 `5eeb0d6b` 与 `2daf910b` 的对照测量，倾向抖动而非回归，但明确置信有限、不就该数据下定论。
- **宣称的能力没有生效路径。** 溯源同步在产品路径上不运行；PR #141 当时的 README 和 CHANGELOG 把它列为已交付，后续 `3ae03006` 已在 main 补上“awaiting runtime integration”和“no runtime caller or persistent state”的免责说明。
- **版本号与功能同 PR。** `docs/RELEASING.md` §1 要求发布 PR 更新所有版本表面，§2 是 Gates；仓库没有“版本号必须在独立发布提交里改”的成文规则。截至本文写作时，0.8.7 是最后一个这样的例子。

## 5. 用什么测试验证？结果能证明什么，还有什么没验证？

〔事实〕#141 新增四个测试文件：

| 文件 | 用例数 | 证明（按用例名） |
|---|---|---|
| `tests/test_mcp_toolset_profiles.py` | 8 | 默认不过滤且逐字节一致；lean 在 native 与 Fleet 兼容下精简 schema 并失败关闭；环境变量与显式参数的优先级；未知 profile 以退出码 2 拒绝；stdio 子进程下的 lean |
| `tests/test_context_graded_compiler.py` | 6 | 缓存友好的排序与稳定的前缀指纹；三档细节与预算；CJK 摘录；取代标注；指针行；`memory_context` 不传开关时回复不变 |
| `tests/test_provenance_zero_gap_sync.py` | 4 | 引文迁移不调模型；原子替换；多源冲突保留；版本回退失败关闭 |
| `tests/test_eval_c5_bench.py` | 3 | 内置用例五维全过；每个降级维度可区分；CLI 的 JSON 输出 |

PR 描述自述本地 125 passed 与 229 passed、ruff 与 mypy 通过、C5-Bench `composite=1.0`。合并后 `main` push 运行 `50635165852` 为 failure：只有 `pytest 2` 这一片失败（延迟门禁两臂超限），其余七片与 `lint`、`standalone-wheels` 为 success。

没验证的：

- GitHub 上没有 review 记录；PR 描述引用的 `sa-verify` 回执不在仓库里。
- 没有测试覆盖「直接调用编译器公共函数时的默认值」和「schema 与服务端接受的参数集一致」。
- 溯源同步的四个用例只证明库函数的行为，不证明它在任何产品路径上被调用。
- C5-Bench 只在合成用例上运行；它在真实 vault 上的区分度没有记录。
