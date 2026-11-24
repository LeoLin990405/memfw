# 公开分层对比契约 v1

这一份只描述评测工具里的公开实验。它不改 `memory_search` 的默认路径，也不引入 Milvus。

## 1. 臂

配置文件是一个臂的数组，字段仍是 `eval-tool-v1`。`fusion` 只允许 `fill` 和 `rrf`。加权不是新的 fusion 字符串：它是 `fusion` 为 `rrf`，并且 `weights` 里的通道权重不全相等。缺省权重是 `1.0`。

层序固定为这五个名字，后一层在前一层上加开关：

| 名字 | 相对前一层 |
| --- | --- |
| `l0-memory` | 只开记忆 |
| `l1-bm25s` | 加上 bm25s |
| `l2-qdrant` | 加上 Qdrant |
| `l3-multihop` | 加上多跳 |
| `l4-all` | 全开。开关与 `l3-multihop` 相同，融合仍是 `fill` |

另外三臂不进入层序，用来对照融合和保底：

- `fuse-rrf`：与 `l4-all` 相同的开关，`fusion` 为 `rrf`，`weights` 为空（等权）。
- `fuse-weighted`：同样的开关，`fusion` 为 `rrf`，`memory` 权重 2，`bm25s` 和 `qdrant` 权重 1。
- `floor-7`：与 `l4-all` 相同的开关和 `fill`，`memory_floor` 为 7。

没有 Milvus 臂。

## 2. 记忆保底

`memory_floor` 可以不写。不写时，`fill` 和 `rrf` 与没有这个字段时逐条相同。

写了就必须是大于等于 0 的整数，否则 `invalid_floor`。在前 `k` 条里，先按记忆通道自己的顺序留下最多 `memory_floor` 条不重复的记忆命中，剩下的位置先给其他通道，再把没用完的记忆命中补上。`k` 为 10 且 `memory_floor` 为 7 时，前 7 条是记忆，后 3 条先给适配器。

## 3. 只在 dev 上选择

`split` 不是 `dev` 时，选择函数在读取任何逐题得失之前抛 `ValueError("split")`。held-out 和 `all` 不产生 `ablation.chosen`。

dev 上，相邻层的 plus / minus 用工具已有的精确 McNemar：候选对了而上一层错了算 plus，反过来算 minus。`ablation.layers` 按层序记录这四步相邻比较。选择则从 `l0-memory` 往下看每一层：只有它相对**当前已选层** plus 大于 minus，已选层才换成它。打平或变差的层跳过，不挡住后面真正多命中的层。

`ablation.layers` 列出这四步的 `baseline`、`candidate`、`plus`、`minus`、`p_exact`。`ablation.chosen` 是一个层的名字。summary 里不写题号列表。

最划算的组合就是这个 `chosen`。它只看 dev 的命中得失，不看 held-out，也不把融合臂或保底臂算进选择。
