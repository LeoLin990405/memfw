# 召回内核契约

**状态：契约，G2 已实现。正文有几处落后于代码，见本节末尾的表。**

入口 `memfw.recall.kernel.RecallKernel.search(query: str, boundary: RecallBoundary) -> RecallOutcome` 已经在仓库里（`src/memfw/recall/kernel.py`）。它不替换 `Coordinator.search`，也不改变 `Runtime.search` 的默认 `mode`。

正文是 G2 立契约时写下的目标行为。文中「今天」「现有」指立契约时的 `dd999d1`，不是当前代码。`tier` 一项已按代码改成三档，三档的行为见第 2 节。其余与代码不符的地方列在下表，以代码为准；按当前代码重写整份契约排在路线图 P1-7。

| 正文说法 | 代码现状 | 依据 |
| --- | --- | --- |
| 第 5 节：跳过原因码只有 `caller_skip`、`not_configured`、`deadline` | 三档里的 `balanced` 和 `accurate` 另有 `no_seeds`、`step_limit`、`tier` | `memfw.recall.boundary.SKIP_REASONS` |
| 第 5 节：`scope` 每行字段只有五个 | 另有 `hit_count`、`projection_version`、`admitted_count` | `memfw.recall.kernel.SourceScope` |
| 第 2 节：`RecallBoundary` 字段表 | 另有 `scope`、`intent`、`deadline_monotonic`、`source_deadlines` | `memfw.recall.boundary.RecallBoundary` |
| 第 6 节：目录类型是会话的 project、笔记的文件夹、记忆的类别 | 四种：`project`、`task_type`、`folder`、`category` | `memfw.recall.escalate.CATALOG_KINDS` |
| 第 6 节：`next_source` 和 `expand_query` G4 才实现 | 两个函数和 `search_with_escalation` 已在代码里，`src/` 中没有调用方。三档升级走 `tiered_search`，步骤固定，不读目录 | `memfw.recall.escalate` |
| 第 7 节：现有 health 没有 `skipped` → `source_skipped:<name>` | 已有 | `memfw.retrieval.health` |

## 1. 状态和要解决的问题

现有入口把「查谁、等多久、没查到算什么」留在路由和实现里面。调用方不能划定这一次的来源和截止。超时、故意没叫、真的没有，最后都可能变成一份空列表。

不改的话，这三件事分不清：

- 截止到了，有的来源没返回；
- 来源被故意跳过，没有查过；
- 被请求的来源都正常返回，过滤之后确实没有命中。

空列表本身也不说明搜过谁。调用方无法判断能不能停，也不能安全地只加一个来源再查。

本契约把这层边界、够不够的判断、以及每次返回里的 `scope` 定死。下面凡是写「必须」「默认」的，都是这层的目标行为，不是 `dd999d1` 的现状。和 `dd999d1` 的差别集中在文末。

## 2. `RecallBoundary`

调用方传入。这一次查什么、等多久，只看这份边界。

| 字段 | 缺省 | 规则 |
| --- | --- | --- |
| `total_timeout_seconds` | `4.0` | 与现有 `DEFAULT_TOTAL_TIMEOUT` 相同。整次调用一个截止，升级步骤算在里面。 |
| `timeout_seconds` | `1.5` | 这一次每个来源的等待上限，与现有 `RecallBudget` 的缺省相同。`two_stage` 里现有的 `3.0` 秒是那条路径的实现细节，不是这层的缺省。 |
| `limit` | `10` | 最大仍是现有的 `200`。大于 `200` 时按 `200` 收，不另造一种拒绝。小于 `1` 或不是整数则拒绝，与现有 `Coordinator.search` 相同。 |
| `sources` | `None` | `None` 表示用这一档的默认来源，不是把所有已注册 provider 都叫上。显式列表就是这一次的边界。 |
| `skip` | 空集 | 调用方明确不叫的来源名。与被请求集合相交的名字，状态为 `skipped`，`reason` 为 `caller_skip`。空集表示没有这种跳过。 |
| `filters` | 现有 `FilterPolicy` | 不在边界上再拆一套过滤字段。`tenant`、`as_of`、隐私、`retired` 都走现有 `FilterPolicy`。 |
| `tier` | 无缺省，必填 | 三档（`recall.boundary.TIERS`）：`fast`、`balanced`、`accurate`。三档之外的值在调用任何来源之前拒绝，不能静默当成 `fast`。`fast` 是本文描述的行为，不升级。`balanced` 在主波之后加一步一跳结构检索（SAG）。`accurate` 再加已配置的重来源 `pageindex`、`lightrag`、`graphrag`，一次调用最多升两级，多出的记为 `skipped`，`reason` 为 `step_limit`。`balanced` 和 `accurate` 要求 `filters.check_privacy` 为真且 `temporal_mode` 为 `strict`，否则拒绝。 |

拒绝发生在调用任何来源之前，不返回一份假装跑过 `fast` 的结果。

`tier=fast` 且 `sources` 为 `None` 时，默认来源只有两类：

- vault FTS5，现有 `FtsProvider`，来源名 `fts`；
- 会话库，来源名 `conversations`。G2 要把它做成现有 `RecallProvider`。这一版没有会话库时，不编一个空成功：`scope` 里该行是 `skipped`，`reason` 为 `not_configured`。

QMD、bm25s、Qdrant、PageIndex 不在 `fast` 的默认集合里。没写进边界的已注册 provider 不会被自动补上。

`total_timeout_seconds` 必须是正的有限数，否则拒绝，与现有 coordinator 对总超时的检查相同。`timeout_seconds` 必须为正，与现有 `RecallBudget` 相同。

## 3. 够不够

不用模型。按下面的顺序判断，命中一条就停。

1. 过滤后的命中列表非空，并且每一个被请求的来源状态都是 `ok`：够了。`ok` 且 `0` 条候选是「这个来源真的没有」，不是失败。
2. 任一被请求的来源不是 `ok`：不够。结果是部分结果，命中列表可以非空。
3. 过滤后为空，而且每个被请求的来源都是 `ok`：没找到。这不是异常，调用成功结束。
4. 模型、分数阈值、rerank 都不参与「够不够」。RRF 的 `k` 保持现有 `DEFAULT_RRF_K`（`60`）。权重保持现有构造期权重。这一版不调。

不单设 `enough` 字段，避免和 `found` / `partial` 做成两套说法：

- 够了：`found` 为真，且 `partial` 为假；
- 不够：`partial` 为真（`found` 可真可假）；
- 没找到：`found` 为假，且 `partial` 为假。

被请求的来源，指这一次边界里要点的来源：`sources` 的显式列表，或该档的默认来源。默认来源里因为没有会话库而变成 `skipped` 的 `conversations`，仍然算被请求过，所以落在第 2 条，不是第 3 条。

## 4. 单源预算和超时返回

时间是整次调用的一个截止，从进入这层开始算，包含升级步骤。升级不把时钟归零。

每个来源的等待是 `min(该源 timeout_seconds, 剩余总截止)`。到点时：

- 该来源状态是 `timeout`；
- 该来源候选为空；
- 已经完成的其他来源保留，不丢弃、不重跑。

线程可以停等。不承诺到点杀得掉仍在跑的线程。这一条与现有 coordinator 的工人线程相同：超时只结束等待，不表示工作线程已经停。

因为总截止已到而不再发出的来源，不算 `ok`，也不写成 `timeout`（它没有被等过）。它在 `scope` 里记为 `skipped`，`reason` 为 `deadline`。已经发出、等到点仍没有结果的，才是 `timeout`，`reason` 为 `timeout`。

## 5. 状态、部分结果、`scope`

来源状态在现有六种之外加一种：

`ok`、`unavailable`、`timeout`、`error`、`invalid`、`busy`、`skipped`。

现有六种的含义不改。`RecallProvider` 仍然只返回候选，不返回正文：`ProviderUnavailable` 记为 `unavailable`，其他异常记为 `error`，畸形输出记为 `invalid`，在飞上限记为 `busy`。

`skipped` 表示这一次故意没叫它。`reason` 只许是这三个短码之一：`caller_skip`（落在 `RecallBoundary.skip` 里）、`not_configured`（边界里的来源没有实现，例如还没有会话库）、`deadline`（总截止已到，还没发出）。它不是 `ok`，也不是空成功。不在边界里、也没被点名的已注册 provider 不写进行，见下面的 `scope` 规则。

被请求后又跳过的来源，其他仍在边界里的来源照常跑。不在边界里的来源不会被自动再跑一轮。现有 coordinator 在「路由到的来源全部失败时，再叫没入路由的 provider」；这个新入口里该行为默认关闭。要加来源，走第 6 节的升级接口，一次一个。

原因码只放固定短码，不放异常原文、路径、查询文本。现有 `_code` 过滤规则保持：只接受已经是短码的字符串（字母、数字、下划线和连字符，长度 1 到 64）；否则换成该状态自己的默认短码。`ok` 且没有别的原因时，`reason` 为空字符串，与今天的来源报告相同。

每次返回都带 `scope`。每个被考虑过的来源一行，字段只有：

| 字段 | 含义 |
| --- | --- |
| `source` | 来源名，例如 `fts`、`conversations` |
| `status` | 上一节七种之一 |
| `reason` | 固定短码；`ok` 且无原因时为空字符串 |
| `candidate_count` | 该来源这次交出并通过候选校验的条数。超时、失败、`skipped` 为 `0`。不是过滤后的命中数 |
| `elapsed_ms` | 该来源这一次的毫秒。没调用则为 `0` |

没叫的来源如果被点名跳过，也在 `scope` 里，状态 `skipped`。没有被点名、也不在边界里的已注册 provider 不进 `scope`。

`partial` 为真，当且仅当某个被请求的来源状态不是 `ok`。只出现在 `scope` 里、但并不属于被请求集合的 `skipped` 行，不单独把 `partial` 设为真。

`found` 为假，当且仅当过滤后命中为空。`found: false` 且 `scope` 完整时，调用本身仍然成功结束。不把「没找到」或「部分结果」写成传输失败。

`hits` 仍是过滤并融合之后的命中，沿用现有融合结果的含义：标识、分数、来源与名次。不含正文。`scope` 缺了就是契约违反，不能只返回空列表。

## 6. 升级和停止

只定接口。G4 才实现。这一版没有经验数据。

```text
next_source(scope, catalog) -> source_name | None
```

- 一次只返回一个来源名，或 `None` 表示停。
- 排序键是期望收益除以代价。
- 没有经验数据时，`next_source` 只允许从来源目录里选：会话的 project、笔记的文件夹、记忆的类别。没有这些目录时返回 `None`。
- 没有目录数据时禁止发明一个来源。已注册但没进目录、也不在当前边界里的来源，不会被这个函数变出来。QMD、bm25s、Qdrant、PageIndex 不会因为注册过就升上来。

换说法（本体扩展）是下一步。这一版只留名字，默认不工作：

```text
expand_query(query) -> tuple[str, ...]
```

默认返回空元组，不调用模型。

停止规则：

- `max_steps` 默认 `1`：最初一次之外，最多再升一级。
- 硬上限 `2`。更高的值拒绝，不截成 `2` 再继续跑。
- 总时间用边界的截止。升级不把时钟归零。
- 到了还没有 `found`：返回没找到（`found` 为假）。`scope` 里写上超时的来源，以及因为截止已到而没发出去的 `skipped` 来源。这仍然是一次成功结束的调用，不是传输失败。若其中有被请求来源不是 `ok`，`partial` 为真。

`max_steps` 是升级环的停止参数，不是 `RecallBoundary` 的字段。

## 7. `retrieval_health` 怎么收 `skipped`

沿用现有 `retrieval/health.py` 的收法：看状态，收成固定码，不把异常原文写进原因。不在这份契约里新造一整张码表。

现有对应保持不变：

- `timeout` → `source_timeout:<name>`
- `busy` → `source_busy:<name>`
- `unavailable` → `source_unavailable:<name>`
- `error` 与 `invalid` → `source_error:<name>`

新增的只有一条：`skipped` → `source_skipped:<name>`。不要把它收成 `source_error`，也不要漏收。

`skipped` 对 mode 的作用，与现有那些会把答案标成降级的来源原因相同。有命中时，`partial` 走现有的 degraded。没有命中时，不能记成健康的空结果。名字里的 `<name>` 沿用现有来源名规则；对不上时沿用现有的未知名字兜底，不把原始字符串原样写进去。

## 8. 没找到的形状

下面是规则 3 的形状：两个被请求的来源都是 `ok`，过滤后没有命中。来源名只用 `fts` 和 `conversations`。毫秒和条数只说明字段在，不是某次真实调用。

```json
{
  "found": false,
  "hits": [],
  "partial": false,
  "scope": [
    {
      "source": "fts",
      "status": "ok",
      "reason": "",
      "candidate_count": 0,
      "elapsed_ms": 0
    },
    {
      "source": "conversations",
      "status": "ok",
      "reason": "",
      "candidate_count": 0,
      "elapsed_ms": 0
    }
  ]
}
```

字段至少有 `found`、`hits`、`partial`、`scope`。没有 `scope` 就不算没找到，而是契约违反。

没有会话库时不要套这个例子。那种情况 `conversations` 的状态是 `skipped`、`reason` 是 `not_configured`，`partial` 为真，见下一节。

## 9. 失败

| 情况 | 调用 | `found` | `partial` | `scope` | 禁止 |
| --- | --- | --- | --- | --- | --- |
| 总截止到了 | 成功结束，不是传输失败 | 只看过滤后的列表是否为空 | 任一被请求来源不是 `ok` 则为真 | 已完成的保留；已发出未返回的为 `timeout`，候选为空；没来得及发出的为 `skipped` | 不把时钟归零后再升一级；不把没发出的写成 `ok` 或 `timeout` |
| 一个来源超时 | 成功结束 | 其余来源过滤后若仍有命中则为真 | 真 | 该行 `status=timeout`，`reason=timeout`，`candidate_count=0`；其他已完成来源保留 | 不把 `timeout` 收成 `ok` |
| 一个来源 `skipped` | 成功结束 | 看过滤后的列表 | 该来源属于被请求集合时为真 | 该行 `status=skipped`。`reason` 只能是 `caller_skip`、`not_configured` 或 `deadline`。`candidate_count=0`。没调用则 `elapsed_ms=0`。边界内其他来源照常跑 | 不假装查过；不自动跑边界外的下一波 |
| 全部 `ok` 但为空 | 成功结束 | 假 | 假 | 每个被请求来源一行 `ok`，`candidate_count=0` | 不把它写成异常或降级 |
| `tier` 不在三档里 | 调用前拒绝，没有检索结果 | 无 | 无 | 无 | 不把三档之外的值当成 `fast`；不返回空 `hits` 冒充一次查询 |

## 10. G2 要改的行为

新入口默认不再自动跑边界外的 fallback 波。

今天现有 `Coordinator.search` 在路由到的来源全部不是 `ok` 时，只要总截止还没到，就会再叫没入路由的 provider。新入口关掉这一步。加来源只走 `next_source`，一次一个，并且仍受同一条总截止约束。

## 明确不做

- 不在 provider 里发实体 get，不返回正文。正文仍由内核在过滤之后读。
- 不把主机、端点写进代码。端点只从配置来。
- 不改 RRF，不改分词，不加 rerank。`k` 保持 `60`，权重保持构造期权重。
- 不把 `skipped` 或超时收成 `ok`。

## 和今天代码的差

对照 `dd999d1`。这一节记录的是立契约时的状态，不是当前代码。

1. 现有 `Coordinator.search(query, *, limit, policy)` 没有 `RecallBoundary`，没有 `tier`，也没有「`sources` 为 `None` 就用这一档默认来源」的语义。查谁由路由决定。`memfw.recall.kernel.RecallKernel` 今天不存在。
2. 路由到的来源全部不是 `ok` 时，现有实现会在总截止之内再跑一波没入路由的 provider，`fallback_reason` 为 `routed_providers_failed`。新入口要求这波默认关闭。G2 还没改。
3. 现有 `ProviderStatus` 只有 `ok`、`unavailable`、`timeout`、`error`、`invalid`、`busy`。没有 `skipped`。
4. 现有返回是 `RecallResult`（`hits`、`labels`、`metrics`、`segments`）。没有 `found`、`partial`、`scope`。空的 `hits` 不附带搜过的范围。
5. 现有 `Runtime.search` 默认 `mode` 是 `hybrid`，不进入 coordinator。进入 coordinator 的是 `two_stage`。那条路径的单源等待是 `3.0` 秒，总等待是 `4.0` 秒。本契约的单源缺省是 `1.5` 秒，不把 `3.0` 收成这层的缺省。
6. 单源等待取 `min(该源超时, 剩余总截止)`、到点记 `timeout` 且候选为空、线程只能停等：这是现有 coordinator 已经这样做的。新入口沿用，不是待写的新机制。
7. RRF 的 `k` 缺省已经是 `60`，权重在构造期给定。契约要求这一版不改，所以这里没有行为差。
8. 现有 health 没有 `skipped` → `source_skipped:<name>`。落在「其余状态」上的来源会收成 `source_error:<name>`。G2 必须把 `skipped` 从那条其余分支里分开，否则契约不成立。
9. `next_source` 和 `expand_query` 今天都不存在。G4 才实现。这一版默认不调用模型，`expand_query` 默认空元组。
10. 今天没有第 3 节那四条「够不够」规则。调用方不能从一份空 `hits` 区分超时和没找到。
