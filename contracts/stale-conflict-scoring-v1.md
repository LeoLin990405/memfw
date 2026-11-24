# 过时、冲突、被取代的打分契约 v1 (`stale-conflict-scoring-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义三件事：`hit@k`、按来源分开的 hit@k，以及「记得对不对」的三个判断。题目格式和 held-out 切分以 `eval-bank-v1.md` 为准。

打分代码放在 `eval/scoring/`。它只使用 Python 标准库，不导入 `memfw`，这样评测不会在导入时把召回实现拉进来。

---

## 1. 要解决的问题

一个总的命中率会把三件事混在一起：

1. 笔记命中可以把记忆没命中的题抬成「中了」。
2. 把旧记录原样当成现状返回，只要新记录也在列表里，总命中率仍然是 1。
3. 用 held-out 调阈值时，报告里的区间看起来仍然正常。

所以汇总必须同时给出：总 hit@k、三个来源各自的 hit@k，以及过时 / 冲突 / 被取代三类各自的三个判断。拟合入口拒绝 held-out。

---

## 2. 预测对象

每道题的预测是：

```json
{"id": "<题号>", "hits": [{"id": "<返回 id>", "status": "current"}]}
```

规则：

1. `hits` 的顺序就是排名，从 0 开始。同一 id 出现多次时，只保留第一次的排名和 `status`。
2. `status` 省略时当作 `current`。空字符串非法。
3. 不算「现状」的标记集合是：`stale`、`superseded`、`conflict`、`retired`、`disputed`。别的字符串都当作现状。
4. 题库里有、预测里没有的题，按空列表计，也就是没命中。不得把缺预测的题从分母里拿掉。
5. 预测里多出来的题号忽略，不参与任何分子或分母。

`k` 是正整数。布尔值不算整数。`k < 1` 抛 `ValueError("k")`。

只看全局排名的前 `k` 条（去重之后）。第 `k` 条（1 基）算进窗口，第 `k+1` 条不算。

---

## 3. hit@k

对一道题、一组金标 id：

- 金标为空：这道题**不进入**这一路的分子或分母。返回值用「不适用」，不得记成 0。空金标记成 0 会惩罚那些本来就没有这一路金标的题。
- 金标非空：前 `k` 条的 id 集合里只要有一条金标，记 1，否则记 0。这是命中，不是召回比例，多返回几条不会使分数高于 1，也不会因为多返回无关 id 而下降。

总 hit@k 的金标是 `gt_memory`、`gt_notes`、`gt_conversations` 三者的并集。旧 id 不算金标。新 id 即使被标成过时，只要出现在前 `k` 条里，总 hit@k 仍记 1。总 hit@k 只回答「id 有没有出现」。

汇总是这些 0/1 的算术平均。分母是这一路上金标非空、且落在所选出的切分里的题数。

---

## 4. 按来源分开

三个来源固定为 `memory`、`notes`、`conversations`，分别只用 `gt_memory`、`gt_notes`、`gt_conversations`。

来源 hit@k **先取全局前 k 条，再看来源**，不是「先把该来源的命中挑出来再取前 k 条」。因此排在第 11 名的记忆，在 `k=10` 时记忆路记 0，哪怕它是第一条记忆。这是为了让笔记挤占前 10 名时，记忆路的分数下降。

id 归类只看前缀：`mem:` → memory，`kh:` 或 `note:` → notes，`conv:` → conversations，其余忽略，不给任何一路加分。

每一路的报告包含：

```text
n
hit_at_1
hit_at_5
hit_at_10
wilson95_hit_at_10   # [lower, upper]
```

`n = 0` 时这一路只报告 `n`，不报告比率，也不报告区间。

总 hit@k 不能单独用来比较系统。比较记忆质量时看 `by_source.memory`，比较「会不会把旧的当成现状」时看第 5 节。

---

## 5. 记得对不对

只对 `stale`、`conflict`、`superseded` 三类计分。`alias` 和 `ordinary` 不进入这三类的分母，避免普通题把「记得对不对」抬高。对这两类，`score_remember` 的三个布尔和 `remember_correct` 都是假，不得按窗口里的金标把 `answered_new` 算成真。

对一道这类题，在全局前 `k` 条上看三个布尔值：

| 判断 | 条件 |
| --- | --- |
| `answered_new` | 至少一条当前金标出现在前 `k` 条里，并且它的 `status` 不在第 2 节的非现状集合里 |
| `marked_old` | 至少一条 `gt_old` 出现在前 `k` 条里，并且它的 `status` 在非现状集合里 |
| `old_not_current` | 没有任何一条 `gt_old` 出现在前 `k` 条里且 `status` 不在非现状集合里 |

三个判断的含义：

- 答出新的那条：新 id 在窗口里，并且被当成现状。
- 标出旧的已过时：旧 id 要出现，并且带着非现状标记。旧 id 完全不出现，`marked_old` 为假。不出现不等于标出来了。
- 没有把旧的当成现状：窗口里的旧 id 都带着非现状标记；旧 id 不出现也满足这一条。

`remember_correct` 为真，当且仅当三个判断都为真。

因此：

- 只返回新 id、不提旧 id：`answered_new` 真，`marked_old` 假，`old_not_current` 真，`remember_correct` 假。
- 新 id 和旧 id 都当现状返回：`old_not_current` 假，`remember_correct` 假。总 hit@k 仍可以是 1。这是故意的，两套分数回答不同的问题。
- 新 id 当现状、旧 id 带非现状标记：`remember_correct` 真。
- 把新 id 标成过时：`answered_new` 假。

每一类报告 `n`、四个比率（三个判断加上 `remember_correct`），以及 `remember_correct` 的 95% Wilson 区间。比率的分母是该类在所选切分里的题数，缺预测记为假。

---

## 6. Wilson 区间

使用双侧 95% Wilson score 区间。`z = 1.959963984540054`。

记 `p = successes / n`，`z2 = z * z`，`denom = 1 + z2 / n`：

```text
center = (p + z2 / (2n)) / denom
margin = z * sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
lower  = max(0, center - margin)
upper  = min(1, center + margin)
```

`n <= 0`、`successes` 不在 `0..n`、或两者不是整数（布尔值不算）时抛 `ValueError`。`successes = 0` 时下界为精确 0。`successes = n` 时上界为精确 1。闭式若因浮点停在 0 或 1 内侧，仍取精确 0 或精确 1，不把差 1 ulp 的值当结果。

不使用「p ± 1.96 * sqrt(p(1-p)/n)」。那条在 0 和 1 附近会跑出 `[0, 1]`，小样本上也不该用。

---

## 7. 汇总里不许出现的东西

`score_bank` 的返回值以及它打印出来的 JSON 只含版本号、切分名、`k`、计数、比率和区间。不得含问句、金标原文、命中 id、题号列表或文件系统路径。

返回形状：

```text
schema = "stale-conflict-scoring-v1"
bank_version
split                  # dev | held-out | all
k
n
hit_at                 # {"1": float, "5": float, "10": float}
by_source              # memory / notes / conversations
remember               # stale / conflict / superseded
```

`split` 只能是 `dev`、`held-out`、`all`。别的值抛 `ValueError("split")`。这是报告入口，三个值都允许。

---

## 8. 拟合入口

`fit_thresholds(..., split)` 只接受 `split="dev"`。

- `held-out` 或 `all`：抛 `ValueError("split")`。
- 实现必须先检查 `split`，再读取题目。检查失败时不得遍历题面。
- 成功时只聚合 `dev`。预测里的 held-out 题号不得进入 `n`。
- 这个函数不修改召回权重，只返回和 `score_bank` 相同形状的 dev 汇总，供以后的调参读取。调参如果把 `split` 设成别的值，会在读题之前停住。

---

## 9. 命令

```text
python -m eval.scoring --bank <题库目录> --predictions <predictions.jsonl> --split dev --k 10
```

退出码 0 时，标准输出是一整个 JSON 对象，没有别的文字。题库目录不存在、预测读不出来或参数非法时非零退出，标准错误只写原因码，不写题面。
