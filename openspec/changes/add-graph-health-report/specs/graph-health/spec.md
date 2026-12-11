# spec delta: graph-health（add-graph-health-report）

只用编造数据。测试图由测试者用公开命令造：在合成 vault 里写记忆，用 `memfw memory-related-build` 和 `memfw graph rebuild` 生成投影；需要精确控制边时，用记忆之间的显式引用字段（例如 `supersedes`、`related`）造类型化边。

术语：
- 节点：调用范围内可见的、非 stub 的记忆（`memories/` 下）。不在调用范围内的记忆和非记忆节点（笔记、概念）不计入，指向它们的边也不计入。
- 有向边：投影里一条从记忆 A 指向记忆 B 的边，A ≠ B。同一对 (A, B) 有多条边（不同 method 或 relation）只算一条。
- 「合并图」：两份投影的有向边取并集。
- 分位数用最近秩法：把 N 个值升序排好，第 q 分位取第 ⌈q·N⌉ 个（N=0 时为 null）。
- 直方图分箱固定为：`0`、`1`、`2`、`3-4`、`5-8`、`9-16`、`17-32`、`33+`。

## ADDED Requirements

### Requirement: 只读的图健康命令
系统 SHALL 提供 `memfw graph health --json [--root <vault>] [--related-db <文件>] [--top N]`（`--top` 默认 10，取值 1–100）。输出一个 JSON 对象，至少含：
- `schema`：`"memfw-graph-health/1"`；
- `scope`：`{"tenant": <字符串>, "clearance": [<升序>] | null}`；
- `projections`：`{"related": <投影状态>, "typed": <投影状态>}`，投影状态是 `{"status": "ok" | "stale" | "unavailable", "projected_at": <UTC ISO-8601> | null, "reason": <固定代码> | null}`；
- `graphs`：`{"related": <图指标> | null, "typed": <图指标> | null, "merged": <图指标>}`，不可用的投影对应 null，`merged` 只用可用的投影；
- `observational`：见「观察指标」需求。

<图指标> 的键：
- `nodes`、`edges`（去重后的有向边数）；
- `isolated`：`{"count", "ratio"}`，孤立 = 入度和出度都是 0；
- `in_degree`、`out_degree`：各为 `{"p50", "p90", "p99", "max", "histogram": {<分箱>: <节点数>}}`，直方图八个分箱都出现，值可以是 0；
- `top_in_degree`：列表，每项 `{"id", "in_degree"}`，按入度降序、id 升序，取前 `--top` 个且只列入度 ≥ 1 的；
- `components`：`{"count", "largest", "largest_ratio"}`，按无向弱连通计算，孤立节点各算一个分量；
- `type_coverage`：列表，每项 `{"type": <type 值，没有 type 写 "(none)">, "nodes", "with_edges", "ratio"}`，按 type 升序；`with_edges` 是度 ≥ 1 的节点数。

比例保留 6 位小数；N=0 时比例为 null。

命令 SHALL NOT 修改 vault 里的任何文件，SHALL NOT 在 vault、投影所在目录或其他任何位置新建文件（含 SQLite 的 `-wal`、`-shm`、`-journal`），SHALL NOT 重建投影。输出 SHALL 只含 id、type 值、固定代码和数字，SHALL NOT 含正文、标题、文件路径。

#### Scenario: 已知答案的合成图
- GIVEN 合成 vault 有记忆 `m-a`…`m-f`（`m-a`、`m-b` 是 `type: lesson`，其余无 type），类型化边只有 `m-a→m-b`、`m-a→m-c`、`m-b→m-c`、`m-d→m-e`，`related` 投影里没有记忆之间的边，两份投影都是刚构建的
- WHEN 运行 `memfw graph health --json`
- THEN `graphs.merged` 为：`nodes` 6、`edges` 4；`isolated` 1 / 0.166667；`in_degree` p50 0、p90 2、max 2，直方图 `0`:3、`1`:2、`2`:1；`out_degree` p50 0、p90 2、max 2，直方图 `0`:3、`1`:2、`2`:1；`top_in_degree` 依次是 `m-c`(2)、`m-b`(1)、`m-e`(1)；`components` 3 / 最大 3 / 0.5；`type_coverage` 里 `lesson` 是 2/2，`(none)` 是 3/4

#### Scenario: 多条边只算一次
- GIVEN 在上一场景的基础上，`m-a` 和 `m-b` 之间在 `related` 投影里也有一条 `m-a→m-b`，类型化边里 `m-a→m-b` 有两种关系
- WHEN 运行命令
- THEN `graphs.merged.edges` 仍是 4，`m-b` 的入度仍是 1

#### Scenario: top-N 截断
- GIVEN 12 条记忆都指向 `m-hub`，另有 `m-x` 被 3 条指向
- WHEN 运行 `memfw graph health --json --top 1`
- THEN `top_in_degree` 只有一项 `{"id": "m-hub", "in_degree": 12}`

#### Scenario: 只读
- GIVEN 记下 vault 目录、`--related-db` 所在目录、类型化边投影所在目录下每个文件的字节哈希、mode、mtime 和文件清单
- WHEN 运行 `memfw graph health --json`
- THEN 前后完全相同，没有新文件（含 `-wal`、`-shm`、`-journal`）

#### Scenario: 不泄漏
- GIVEN 记忆标题和正文各埋一个合成标记串
- WHEN 运行命令
- THEN stdout、stderr 不含标记串，也不含 vault、投影文件的路径

### Requirement: 按调用范围过滤
命令 SHALL 用与 `memfw search` 相同的方式确定调用范围：租户取 `MEMFW_TENANT`（缺省 `""`），可见性取 `MEMFW_MCP_CLEARANCE`（未设时不过滤，格式错误时收窄为 `public`）。不在范围内的记忆 SHALL NOT 计入任何指标，也不出现在 `top_in_degree` 里；连到它们的边 SHALL 不计入。

#### Scenario: 隐私过滤
- GIVEN 上面的已知答案图，`m-c` 设为 `privacy: local-private`，其余 `shared`
- WHEN 设 `MEMFW_MCP_CLEARANCE=public,shared` 运行命令
- THEN `merged.nodes` 是 5、`edges` 是 2（`m-a→m-b`、`m-d→m-e`），输出里没有 `m-c`；不设该变量时与已知答案相同

#### Scenario: 租户过滤
- GIVEN 另有租户 `t2` 的记忆 `m-t2`，它指向 `m-a`
- WHEN 不设 `MEMFW_TENANT` 运行
- THEN `m-t2` 不计入，`m-a` 的入度仍是 0

### Requirement: 投影过期与不可用
- 投影文件不存在时，该投影的状态 SHALL 是 `unavailable`，`reason` 是 `related_projection_missing` 或 `typed_projection_missing`，`projected_at` 为 null。
- 投影存在但无法以只读方式读出（格式不对、表缺失），`reason` 是 `related_projection_unreadable` 或 `typed_projection_unreadable`。
- 投影存在且可读，但与当前 vault 不一致（判定方法见 design），状态 SHALL 是 `stale`，照常计算指标。
- `projected_at` 是投影文件的修改时间（UTC）。
- 两份投影都不可用时，命令 SHALL 只输出 `{"status": "unavailable", "reason": "graph_projections_missing"}`（两份都不存在）或 `{"status": "unavailable", "reason": "graph_projections_unreadable"}`（其余情况），退出码 4；至少一份可用时退出码 0。
- 命令 SHALL NOT 因此重建任何投影。

#### Scenario: 一份缺失
- GIVEN 只构建了类型化边投影，`--related-db` 指向不存在的文件
- WHEN 运行命令
- THEN 退出码 0，`projections.related` 是 `{"status": "unavailable", "projected_at": null, "reason": "related_projection_missing"}`，`graphs.related` 是 null，`graphs.merged` 等于 `graphs.typed`；运行后该文件仍不存在

#### Scenario: 两份都缺失
- GIVEN 一个从没构建过投影的 vault
- WHEN 运行命令
- THEN 退出码 4，stdout 正好是 `{"status": "unavailable", "reason": "graph_projections_missing"}`，没有新文件

#### Scenario: 过期
- GIVEN 构建投影之后又新增了一条记忆
- WHEN 运行命令
- THEN 两份投影的 `status` 都是 `stale`，`projected_at` 等于投影文件的修改时间，指标照旧算出（新记忆按孤立节点计入）

#### Scenario: 损坏
- GIVEN 类型化边投影文件被替换成任意字节
- WHEN 运行命令
- THEN `projections.typed.reason` 是 `typed_projection_unreadable`，退出码取决于 `related` 是否可用，stderr 不含路径和 SQLite 错误原文

### Requirement: 观察指标
输出 SHALL 含 `observational`：`{"note": "observation only, not an optimization target", "degree_entropy_I": <数>, "complexity_4I1mI": <数>}`，基于 `graphs.merged` 的总度（入度 + 出度）分布：
- p_k = 总度为 k 的节点数 / 节点数；
- H = −Σ p_k · ln p_k；
- K = 出现过的不同总度值的个数；K ≤ 1 时 I = 0，否则 I = H / ln K；
- `complexity_4I1mI` = 4 · I · (1 − I)；
- 都保留 4 位小数；节点数为 0 时两者为 null。

#### Scenario: 已知答案
- GIVEN 已知答案图（总度：`m-a`、`m-b`、`m-c` 为 2，`m-d`、`m-e` 为 1，`m-f` 为 0）
- WHEN 运行命令
- THEN `degree_entropy_I` 是 0.9206，`complexity_4I1mI` 是 0.2923

#### Scenario: 度全相同
- GIVEN 4 条记忆两两成对（`m-1→m-2`、`m-3→m-4`），总度都是 1
- WHEN 运行命令
- THEN 两个值都是 0


## 规划方第 3 轮补充（2026-12-06，依据 reports/planner-rulings-graph-tiered-20261206.md）
以下内容优先于上文同名场景。

### MODIFIED「多条边只算一次」场景的前提（Q1）
语义不变：同一有序对 (A,B) 的多条边只算一条，A→B 与 B→A 计为两条。场景字面改为：
GIVEN 在已知答案图上，让 `m-a` 和 `m-b` 共享一个词元，使 related 投影里出现 `m-a→m-b` 和 `m-b→m-a` 一对边（其余记忆之间仍无 related 边，测试先断言这个前提）；类型化边里 `m-a→m-b` 有两种关系
THEN `graphs.merged.edges` 是 5（原 4 条加 `m-b→m-a`），`m-b` 的入度仍是 1，`m-a` 的入度是 1；`graphs.typed.edges` 仍是 4

### Requirement: 按调用范围过滤（与 `memfw search` 用同一范围解析：租户、clearance、来源白名单 `MEMFW_ALLOWED_SOURCES`）

#### Scenario: 来源白名单
- GIVEN 两条同租户、`privacy: public` 的记忆 `m-a`、`m-b`，`m-b→m-a` 有类型化边，两份投影都刚构建
- WHEN 设 `MEMFW_ALLOWED_SOURCES` 只放行 `m-a` 的来源，分别运行 `memfw search` 和 `memfw graph health --json`
- THEN graph 的节点集合与 search 可见集合相同；`merged.nodes` 为 1，`edges` 为 0；输出不含 `m-b`

其余 Q 的口径（Q5 `type_coverage` 按码点升序、Q7 投影不可读时 `projected_at: null` 且状态 `unavailable`、Q8/Q9 与 search 实际生效范围一致、Q10 tenant 解析不出的记忆不计节点、直方图八箱恒定输出零值）见裁定文件，测试据此断言。
