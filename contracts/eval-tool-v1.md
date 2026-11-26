# 评测工具契约 v1 (`eval-tool-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义一个命令行评测工具：给一个 `eval-bank-v1` 题库目录和一组「路」（arm），对同一批题逐路打分、做配对检验、并分段计时。题目格式、held-out 切分和 hit@k / 记得对不对的公式以 `eval-bank-v1.md`、`stale-conflict-scoring-v1.md` 为准。本工具不改那些公式。

工具放在 `eval/tool/`。配对检验和计时只用 Python 标准库。可以读取 `memfw` 的版本号，不得为了计时去改 `src/memfw`。

---

## 1. 要解决的问题

只报一个总命中率时，看不出多开的那一路是帮助了记忆还是只帮助了笔记，也看不出两路的差别是不是来自同一批题。各路如果总是按同一个顺序跑，先跑的那一路会吃到缓存。本工具把这三件事分开：同一题的各路挨着跑、顺序逐题轮换；配对用精确 McNemar；计时按段拆开。

---

## 2. 一路的开关

一路是一个 JSON 对象：

| 键 | 类型 | 含义 |
| --- | --- | --- |
| `name` | string | 路的名字。正则 `^[a-z][a-z0-9-]{0,40}$`。一组里唯一 |
| `memory` | bool | 打开记忆词面检索 |
| `bm25s` | bool | 打开 bm25s |
| `qdrant` | bool | 打开 Qdrant |
| `multihop` | bool | 用题库里的别名把问句扩到规范说法 |
| `fusion` | string | `fill` 或 `rrf` |
| `weights` | object | 各通道权重，键只能是 `memory`、`bm25s`、`qdrant`，值是大于等于 0 的数 |
| `rerank` | bool | 可省略，省略等于 false。为 false 时不调用外部服务，`rerank` 段写 0。（Leo 2026-11-25, EVT-2；Leo 明确批准修订此句，这是补规范，不是迁就代码）开关为 true 时必须同时给 `rerank_backend`，否则拒绝，原因码 `rerank_config_missing`；为 false 或省略却带了 `rerank_backend` 块，拒绝，原因码 `rerank_config_unused`。本句取代原句「开关为 true 但没有配置模型时同样不调用，并且写 0」：原句写于 rerank 还只是占位开关时，现在静默写 0 会产出一个和基线臂一样的假对照臂。这对上一版是不兼容收紧，发版说明要写一句 |
| `rerank_backend` | object | （Leo 2026-11-25, EVT-1）rerank 配置块，只在 `rerank: true` 时给。块里的 `backend` 可省略，省略时按 `rerank-http-v1` §1 第 3 条取 `llama.cpp`。归一化后的块（`backend` 显式写出）记进 `manifest.json` 的该路开关，所以省略 `backend` 和显式写 `llama.cpp` 得到的 manifest 相同。（Leo 2026-11-25, EVT-4/5）`endpoint` 空白敏感：首尾带空白（含 `\t`、`\n`）即拒绝，原因码 `rerank_config_invalid:endpoint`，不先去掉空白再用；校验的字符串就是请求用的地址 |
| `query_shape` | string | （Leo 2026-11-25, A219-7, A219-9）内核臂交给 `RecallKernel.search` 的 query 形状：`raw`（缺省，问句原文不变）、`quoted_and_tokens`（旧拼法：每个词元加引号，隐式 AND）、`or_tokens`（工具侧 OR，只用于诊断，不进 `relax-fts-all-terms/eval.md` 的 L/R0/R1 组）。记进 `manifest.json` 的该路开关，缺省时写 `raw`。其他值拒绝，原因码 `invalid_query_shape`，拒绝前不检索任何一题 |

三个检索开关至少开一个。`fusion` 不是这两个值就拒绝，原因码 `invalid_fusion`。权重为负拒绝，原因码 `invalid_weight`。

`fill`：按 `memory`、`bm25s`、`qdrant` 的顺序拼接，同一 id 只留第一次。`rrf`：`score = Σ weight / (60 + rank)`，`rank` 从 1 开始。同一通道里重复 id 只留第一次。排序是分数降序，其次最好名次，其次通道顺序，其次 id。权重缺省是 1。

---

## 3. 轮换

同一道题的各路挨着跑完，再跑下一题。第 `t` 题（从 0 开始）的执行顺序是配置顺序向左旋转 `t % 路数` 位。比较时谁是基线不看执行顺序，只看配置里的顺序：第一路是基线，后面每一路和它配。

---

## 4. 精确 McNemar

对一个二元指标，记候选路做对而基线做错的题数为 `plus`（报告里的 +N），候选做错而基线做对的题数为 `minus`（−M）。两路相同的题不进入检验。

`n = plus + minus`。`n = 0` 时 p 值为 1。否则在「不一致的题里两路机会相等」的假设下，不一致题服从 `Binomial(n, 1/2)`。双侧精确 p 值是所有概率不大于观测点的点数之和：

```text
p = (Σ_{k=0}^{n} [C(n, k) <= C(n, plus)] · C(n, k)) / 2^n
```

比较用组合数，不把概率先变成浮点数再比。不用卡方，也不做连续性校正。`plus` 或 `minus` 不是非负整数（布尔值不算整数）时抛 `ValueError`。

指标有五组，每组都出 +N、−M、p：

1. 总 hit@10
2. 记忆 hit@10
3. 笔记 hit@10
4. 会话 hit@10
5. `remember_correct`，只含过时、冲突、被取代三类

某一来源没有金标的题不进入该来源的分子或分母，也不算成平局。该来源金标题数为 0 时不报告 p 值。总 hit@10 不能单独用来判断记忆有没有变好。记忆有没有变好看记忆这一组的 +N / −M。

---

## 5. 分段计时

每一路、每一题记下五段，单位是毫秒，且都大于等于 0：

| 段 | 计什么 |
| --- | --- |
| `encode` | 问句编码。一道题编码一次，各路共用这一段 |
| `retrieve` | 这一路的检索 |
| `fuse` | 这一路的融合 |
| `rerank` | rerank。没有配置外接模型时不调用外部模型，这一段写 0。这一段没有运行时也写 0，不记空操作耗时 |
| `total` | 上面四段之和 |

汇总对每一段报告题数和 p50（最近名次百分位，与 `eval/retrieval_r0/metrics.py` 的 `percentile` 相同）。同一配置跑两次，manifest 必须相同；summary 除各段计时外必须相同。计时不要求相同。多写 p90 不违反本句。

---

## 6. 降级

一路在一道题上用了打不开的通道，检索结果仍然可以含其他通道的命中，同时记一次降级。原因码只允许：

| 原因码 | 何时 |
| --- | --- |
| `qdrant_unavailable` | 打开了 Qdrant，但没有注入可用的客户端 |
| `bm25s_unavailable` | 打开了 bm25s，但当前解释器导不进 `bm25s` |

汇总按原因码计数。不把问句写进降级记录。工具不得为了探测 Qdrant 去连网络。没有注入客户端就是不可用。

---

## 7. 结果目录和 manifest

`--out` 指向一个目录。里面有：

- `manifest.json`：`schema`、`bank_version`、`questions_sha256`、`memfw_version`、各适配器的 `name`、`projection_version`、`embed_fingerprint`、各路开关。`questions_sha256` 与 `questions.jsonl` 不一致时跑分拒绝，原因码 `questions_sha256`（`eval-bank-v1`）。
- `summary.json`：只有计数、比率、+N / −M、p 值和计时。没有问句、题号、金标或命中 id
- `items.jsonl`：逐题得失，每行一个对象，键只有 `id`、`arm`、`hit_at_10`、`memory`、`notes`、`conversations`、`remember_correct`。命中值是 `0`、`1` 或 `null`。不含问句、金标或命中 id。默认不提交。仓库忽略 `/eval-results/`。私人题库的这一文件不公开。

`fit_arm_weights(..., split)` 只接受 `split="dev"`。别的值抛 `ValueError("split")`，而且抛之前不遍历题目。本轮这个函数不搜索新权重，只在 dev 上确认调用方给的权重并返回题数。

跑分本身可以显式选择 `dev`、`held-out` 或 `all`。默认是 `dev`。默认跑分不得去检索 held-out 题。

---

## 8. 命令

```text
python -m eval.tool run \
  --bank eval/banks/public-v1 \
  --arms eval/tool/demo-arms.json \
  --split dev \
  --out eval-results/demo
```

标准输出是 `summary.json` 的同一份内容。退出码 0 是跑完，2 是参数或题库不合法。标准错误只写原因码。

演示用的公开题库就是 E1 的 `public-synthetic-v1`。演示结果的汇总写进里程碑报告，不把 `items.jsonl` 交进仓库。
