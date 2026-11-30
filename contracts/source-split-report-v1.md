# 来源拆分报告契约 v1 (`source-split-report-v1`, M6)

状态：规范。实现必须照这份契约，不能反过来改契约去迁就代码。

本契约定义 **memory / notes / conversations 三源独立可见与评测拆分报告**，覆盖召回范围（`SourceScope`）、健康度（`retrieval_health["by_source"]`）与评测汇总（`summary["by_source"]`）。

> **显式范围边界**：本契约**只解决来源拆分统计与独立指标可见性**。本轮**不**引入「top-10 为记忆保留最低名额 / 配额重排」逻辑；RRF 融合排名、`RecallBoundary` 路由与结果过滤顺序均保持现状，配额保留方案留待独立设计评审与后续版本决定。

---

## 1. 要解决的问题

不拆源汇报时，以下两类问题无法从聚合结果中分辨：

1. **汇总命中率掩盖单源退化**：当同一批评测同时包含 `memory`、`notes`、`conversations` 时，单个聚合 `hit_at_10` 会被高命中源拉高，甚至因 `gt_alternatives` 中含其他类别条目而掩盖 `memory:` 失准；
2. **候选数与入围数混淆**：`SourceScope.candidate_count` 只记录各 provider 在过滤与融合前吐出的候选数，不体现最终返回命中列表中有多少条由该来源贡献；若 `notes` 或 `conversations` 在边界里未请求、已跳过或超时，单看总分无法直接读出三个来源各自处于可用、降级还是不可用状态。

---

## 2. 规范来源大类与归类规则

固定三个核心大类：

```python
SOURCE_CATEGORIES = ("memory", "notes", "conversations")
```

归类函数 `source_category(source: str) -> str`（统一小写、去前后空白并保持无副作用纯函数，不导入任何重模块）：

| 目标类别 | 精确匹配集合（小写后） | 前缀匹配（前缀小写） | 后缀匹配（后缀小写） |
|---|---|---|---|
| `conversations` | `{"conversations", "conversation", "conv", "sessions", "session"}` | `("conversations-", "conversations_", "conversation-", "conversation_", "conv-", "conv_")` | — |
| `notes` | `{"notes", "note", "qmd-notes", "qmd_notes"}` | `("notes-", "notes_", "note-", "note_")` | `("-notes", "_notes")` |
| `memory` | `{"fts", "hybrid", "vector", "dense", "bm25", "bm25s", "qdrant", "qmd", "memory", "memories", "vault", "pageindex", "graphrag", "lightrag"}` | `("memory-", "memory_", "memories-", "memories_", "fts-", "fts_")` | `("-memory", "_memory")` |
| `other` | 未落入以上三类的任意非空/异常名字均映射为 `"other"` | — | — |

说明：
- 判断按 `conversations` → `notes` → `memory` → `other` 固定顺序执行；例如 `qmd-notes`、`notes-fts`、`hybrid_notes` 归为 `notes`，而 `qmd`、`fts`、`hybrid` 归为 `memory`。
- 评测侧 `eval.runner.record.eval_source_category(source: str) -> str` 必须与 `memfw.retrieval.health.source_category(source: str) -> str` **保持完全一致的判定矩阵**（不得通过 `eval` 顶层导入 `memfw`，须在测试中做跨模块一致性校验）。

---

## 3. `SourceScope.hit_count`（`memfw.recall.kernel`）

在 `SourceScope` 原有五个字段（`source`、`status`、`reason`、`candidate_count`、`elapsed_ms`）末尾追加第 6 个字段：

```python
hit_count: int = 0
```

语义与约束：
1. `hit_count` 统计最终返回 `outcome.hits` 中 `hit.providers` 包含该 provider 名称的命中条数；
2. 与 `candidate_count` 的区别：`candidate_count` 是过滤/融合前候选数；`hit_count` 是经过 `FilterPolicy`、`RRF` 融合与 `limit` 截断后真正留在 `outcome.hits` 里的贡献条数；
3. 当两个同一运行内的 provider（例如 `fts` 与 `qmd`）共同命中同一条已融合结果（`hit.providers = ("fts", "qmd")`）时，两个 `SourceScope` 各自的 `hit_count` 均计 1（表示各自对最终结果有贡献）；
4. 非 `ok` 状态（`skipped` / `timeout` / `unavailable` / `error` / `invalid` / `busy`）或 `outcome.hits` 为空时，`hit_count` 严格为 `0`；
5. 当 `ok` 来源因 forced fallback 被标写 `reason="fallback_forced"` 时，必须保留其真实统计到的 `hit_count`；
6. 不将未进入 `outcome.hits` 的 `result.segments` 混入 `SourceScope.hit_count`；
7. 默认值 `0` 保持 5 参位置调用及既有字典输入向后兼容。

---

## 4. `retrieval_health["by_source"]`（`memfw.retrieval.health`）

### 4.1 导出接口与纯洁性约束

`memfw.retrieval.health` 继续只使用 Python 标准库（不得导入 `memfw` 其他重子包，不改动 `REASON_CODES` 与 `docs/retrieval-health-codes.json`）：

- `SOURCE_CATEGORIES = ("memory", "notes", "conversations")`
- `source_category(source: str) -> str`
- `source_breakdown_from_scope(scope: Sequence[Any], *, hits: Sequence[Any] | None = None) -> dict[str, dict[str, Any]]`
- `source_breakdown_for_outcome(outcome: Any) -> dict[str, dict[str, Any]]`

### 4.2 向后兼容开关

- `derive(..., by_source: Mapping[str, Any] | None = None)` 与 `from_recall(..., by_source: Mapping[str, Any] | None = None)` 当 `by_source is None` 时**严禁**添加 `"by_source"` 键，保持精确 6 键 `{"schema", "mode", "confidence", "reasons", "score_kind", "note"}`；
- 仅当显式传入 `by_source is not None` 时才附加 `"by_source": dict(by_source)`；
- `health_for_outcome(outcome)` **始终**调用 `source_breakdown_for_outcome(outcome)` 并通过 `by_source=...` 写入 `retrieval_health["by_source"]`。

### 4.3 每个分类条目格式与状态推导

返回值始终包含 `"memory"`、`"notes"`、`"conversations"` 三个键；**仅当至少有一个 scope 行被归入 `"other"` 时**才额外出现 `"other"` 键。每个分类的值为：

```python
{
    "status": str,                  # "not_requested" | "unavailable" | "degraded" | "ok"
    "sources": list[str],           # 出现顺序去重后的小类 source 名
    "ok_sources": list[str],        # 其中 status == "ok" 的 source 名
    "degraded_sources": list[str],  # 其中 status != "ok" 或 reason == "fallback_forced" 的 source 名
    "candidate_count": int,         # 该类所有 scope 行的 candidate_count 之和
    "hit_count": int,               # 该类去重后的命中贡献数
}
```

规则：
1. `status` 按下列优先级判定：
   - 若该大类下无任何 `scope` 行：`status = "not_requested"`；
   - 若全部 `scope` 行的 `status != "ok"`：`status = "unavailable"`；
   - 若既有 `ok` 又有非 `ok`，或者任一行 `reason == "fallback_forced"`：`status = "degraded"`；
   - 否则（全部为 `ok` 且无 `fallback_forced`）：`status = "ok"`。
2. 类内 `hit_count` 去重：
   - 当传入 `hits` 且命中项可读出非空 `providers` 序列时：按唯一命中项统计——只要某条命中在其 `providers` 里至少有一个映射到该大类的 provider，该大类 `hit_count` 仅加 `1`（同一融合命中由 `fts` 与 `qmd` 共同产出时，`"memory"` 的 `hit_count` 计为 `1` 而非 `2`）；
   - 当未提供 `hits` 或命中项无 `providers` 属性时：回退为累加该大类所有 `scope` 行的 `hit_count`（兼容 `getattr` 与 `Mapping` 两种形态，缺失默认为 `0`）。
3. 绝不包含查询字符串、记忆/笔记标题、原文片段或路径。

---

## 5. 评测运行器拆分输出（`eval/runner/{record,arms,runner}.py`）

### 5.1 `scope[*]["hit_count"]` 透传兼容

- `eval/runner/record.py` 的 `normalize_scope` 与 `eval/runner/arms.py` 的 `_normalize_scope_entries`：
  - 当输入 scope 项显式携带 `"hit_count"`（映射）或 `hit_count is not None`（属性）时，校验其为非 `bool` 且 `>= 0` 的 `int` 并透传 `"hit_count"`（`record.py` 违规抛 `ValueError`；`arms.py` 违规按 `contract_violation` 降级）；
  - 当输入 scope 项未提供 `"hit_count"` 时**不主动补写该键**，以保持既有契约形状与旧用例精确相等断言。
- `arms._synthesize_kernel_health` 为没有实时 `health_for_outcome` 的简单桩返回值，保持 `{"mode", "reasons"}` 原shape 不变；当接入真实 `RecallKernel` 时，`_health_from_live_outcome` 自动调用 `health_for_outcome` 产含 `"by_source"` 的完整健康块。

### 5.2 金标准归类与 `summary["by_source"]`

在 `eval/runner/record.py` 提供（不导入 `memfw`）：
- `EVAL_SOURCE_CATEGORIES = ("memory", "notes", "conversations")`
- `gold_source_category(gold_id: str) -> str`：按前缀 `memory:` → `"memory"`、`note:` → `"notes"`、`session:` / `anchor:` → `"conversations"` 映射，其余为 `"other"`；
- `eval_source_category(source: str) -> str`：与第 2 节 `source_category` 一致；
- `extract_gold_by_source(question: Mapping[str, Any]) -> dict[str, list[str]]`：同时兼容 runner 格式（`gold_ids`）与题库格式（`gt_memory`、`gt_notes`、`gt_conversations`，经 `extract_gold_ids` 后按类别分组）。

在 `eval/runner/runner.py` 的 `build_summary` 返回体新增 `"by_source"` 键：
- 始终包含 `"memory"`、`"notes"`、`"conversations"`；仅当实际金标准或 scope 中出现 `"other"` 时追加 `"other"`；
- 每个大类条目结构为：
  ```python
  {
      "n_gold": int,                     # 非拒答、金标准可解析且在该类至少有 1 条金标准的题目数
      "status": str,                     # 由 _sample_status(n_gold) 判定（当前 < 20 为 "样本不足"，>= 20 为 "ok"）
      "hit_at_10_strict": float,         # 仅以该类金标准与同类别过滤后的 gt_alternatives 调用 recall_at(..., 10, mode="strict") 的均值
      "hit_at_10_loose": float,          # 同上，recall_at(..., 10, mode="loose") 的均值
      "recall_at_5": float,              # 仅以该类金标准与同类别 alternatives 计算 strict recall@5
      "recall_at_10": float,             # 同上，strict recall@10
      "mrr": float,                      # 同上，strict MRR
      "hit_count_total": int,            # 所有响应中归入该类的命中去重总数（命中携带非空 providers 时按 {eval_source_category(p)} 归类去重，与 retrieval_health["by_source"].hit_count 一致；无 providers 时回退按命中 id 前缀 gold_source_category 归类）
      "candidate_count_total": int,      # 所有带 scope 响应中该类 candidate_count 累计和
      "source_statuses": dict[str, dict[str, int]],  # {provider_name: {status: count}}
  }
  ```
- **同源 alternatives 防串扰**：计算某一源大类 `cat` 的排名指标时，只保留 `gt_alternatives` 中 `gold_source_category(alt) == cat` 的备选条（带已定义前缀）并过滤传给评分函数，严禁用 `note:` 备选命中去掩盖 `memory:` 漏检；
- **零泄漏保证**：`summary["by_source"]` 严禁写入查询原文、题号 `id`、命中 `id` 或任何文件系统路径。

---

## 6. 评测工具落点（`eval/tool/`，2026-11-24 补）

评测工具主线（`grok/eval-*` 系列）没有 `eval/runner/` 目录，第 5 节在 `eval/tool/` 里这样落地（语义不变，只换文件位置）：

- 归类与汇总：`eval/tool/sources.py`（只用标准库，不导入 `memfw`，也不导入其他 `eval` 模块）提供 `EVAL_SOURCE_CATEGORIES`、`eval_source_category`、`gold_source_category`、`extract_gold_by_source`、`scope_breakdown`（与 `source_breakdown_from_scope(scope)` 在不传 `hits` 时结果相同）；跨模块一致性在测试里校验。
- `gold_source_category` 在第 5.2 节前缀之外，另认题库 `eval-bank-v1` 的前缀：`mem:` → `memory`、`kh:` → `notes`、`conv:` → `conversations`。
- 评测工具一次跑多个臂，所以 `summary["by_source"]` 是「先类别、后臂名」：`summary["by_source"][类别][臂名]`，类别键规则不变（始终有三类，出现 `other` 才加）。每项含第 5.2 节全部字段，另加 `availability`：按题计数的可用状态（`not_requested` / `unavailable` / `degraded` / `ok`，判定同第 4.3 节）。
- 通道没有 scope 行时，按通道名合成行：带降级原因且无命中记 `unavailable`；带原因但有命中仍记 `ok`、列入 `degraded_sources`。评测工具自己的三条通道 `memory`、`bm25s`、`qdrant` 各自检索整个题库，所以对三类都各合成一行，候选数按 id 前缀分到各类；其他通道名按第 2 节归类，只合成一行。
- 通道带 `scope` 行时按第 4.3 节判定；`hit_count` / `candidate_count` 不是非负整数时抛 `ValueError("scope")`（内核同样输入记 0，评测侧按第 5.1 节拒收）。fleet 臂若返回 `retrieval_health["by_source"]`，只取其中 `status`、`candidate_count`、`hit_count`；格式不对就丢弃并记降级原因 `fleet_by_source_invalid`。
- `source_statuses` 的 provider 名只保留形如 `^[A-Za-z][A-Za-z0-9_-]{0,31}$`、且不像题号（`^[a-z]+-[0-9]{4}$`）的名字，其余记 `invalid`；状态词不合规也记 `invalid`。
- 评测命中不带 `providers`，`hit_count_total` 按命中 id 前缀归类（第 5.2 节回退规则）。`hit_at_10_loose` 为同类金标准加同类 `gt_alternatives`；题库没有 `gt_alternatives` 时与 strict 相同。
