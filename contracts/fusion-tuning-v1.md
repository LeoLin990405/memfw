# 融合调参契约 v1 (`fusion-tuning-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义评测工具里的一个调参工具：只在 dev 上搜索融合权重和记忆保底位置，写出一份「推荐配置」文件；held-out 只在最后验收时用一次。它**不改任何默认值**，不改 `src/memfw`，也不改 `eval-tool-v1`、`eval-ablation-v1` 已定的公式。题目格式和 held-out 切分以 `eval-bank-v1.md` 为准，hit@k 和记得对不对以 `stale-conflict-scoring-v1.md` 为准，精确 McNemar 以 `eval-tool-v1.md` §4 为准。

代码放在 `eval/tool/tuning.py`（逻辑）和 `eval/tool/tune.py`（命令行）。只用 Python 标准库和仓库里已有的 `eval/` 代码，不新增依赖。

---

## 1. 要解决的问题

`fuse-weighted` 的「记忆 2、其余 1」和 `floor-7` 的「前 10 留 7 条给记忆」都是拍脑袋的数。gap 分析 §4 和记忆质量计划第 4 项要求用题库定。直接在全部题上挑最好的配置会把 held-out 也拿来调参，验收分数就虚高。本工具把「在 dev 上挑」和「在 held-out 上验一次」拆成两条命令，并且让挑的那一步碰不到 held-out。

---

## 2. 搜索空间

调参从一个**基线臂**出发。基线臂是一个 `eval-tool-v1` 臂（经 `validate_arm` 规范化），通常是 `ablation-arms.json` 里的 `l4-all`。基线臂的检索开关（`memory`、`bm25s`、`qdrant`、`multihop`）在调参时固定不变；每道题按基线臂只检索一次，之后所有候选配置都只在这份检索结果上重新融合。

一个**候选配置**有四个字段：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `fusion` | `rrf` | 候选配置一律用加权 RRF。基线臂自己可以是 `fill` |
| `weights` | 对象，键为基线臂打开的通道（`memory`、`bm25s`、`qdrant`） | 按适配器的权重，大于等于 0 |
| `source_weights` | 对象，键为 `memory`、`notes`、`conversations` | 按来源的权重，大于 0 |
| `memory_floor` | `null` 或 1..k 的整数 | 记忆保底位置，语义同 `eval-ablation-v1` §2 |

来源由命中 id 的前缀决定：`mem:` 是 `memory`，`kh:` 是 `notes`，`conv:` 是 `conversations`，其它前缀是 `other`，`other` 的来源权重恒为 1。

候选配置的分数：

```text
score(id) = source_weight(source_of(id)) · Σ_通道 weight(通道) / (60 + rank_通道(id))
```

`rank` 从 1 开始，同一通道里重复 id 只留第一次。排序是分数降序，其次最好名次，其次通道顺序，其次 id。所有来源权重为 1 时，这个排序必须与 `eval.tool.fuse.fuse_hits` 对同一 `weights` 的 `rrf` 结果逐条相同。保底位置直接调用 `eval.tool.fuse.apply_memory_floor`。

网格（grid）是一个 JSON 对象：

```json
{"weights": [0, 0.5, 1, 2, 4], "source_weights": [1], "memory_floor": [null, 1, 2, 3, 5, 7]}
```

这是缺省网格。缺省不调来源权重（只有 1），因为 0.8.0 的融合还没有按来源加权的入口；要调来源权重，显式给网格，推荐文件里会写 `requires_source_weights: true`。网格里出现非法值（负权重、来源权重 ≤ 0、非有限数、保底不是 `null` 或 1..k 的整数、布尔值、空列表、未知的键）时拒绝，原因码 `invalid_grid`。显式网格缺一个键时用缺省网格的那一项。不给网格时，缺省网格里大于 k 的保底档自动去掉（`--k 5` 时保底是 `[null, 1, 2, 3, 5]`）；显式网格不做这一步。

权重 0 的意思是「这个通道的条目在 RRF 里得 0 分」，不是「关掉这个通道」：得 0 分的条目排在有分条目之后，前 k 没排满时仍可能出现。0.8.0 若把 0 实现成关闭通道，排序可能不同；采用推荐前要按 0.8.0 的语义复核。

**中立配置**：`rrf`，所有权重 1，所有来源权重 1，`memory_floor` 为 `null`。

---

## 3. 目标函数

对一个配置 `c` 在 dev 题上记：

- `H_s(c)`：来源 `s`（`memory`、`notes`、`conversations`）有金标的题里 hit@10 为 1 的题数；`N_s` 是该来源有金标的题数。
- `H_o(c)`：总 hit@10 为 1 的题数。
- `R(c)`：过时、冲突、被取代三类里 `remember_correct` 为 1 的题数。
- `macro(c)`：所有 `N_s > 0` 的来源的 `H_s / N_s` 的**等权平均**。每个来源权重相同，不偏向记忆，也不偏向题多的来源。
- `mrr(c)`：每题当前金标在前 k 条里第一次出现的名次倒数之和，没出现记 0。

**可行**：`H_s(c) ≥ H_s(b)` 对每个 `N_s > 0` 的来源成立，并且 `H_o(c) ≥ H_o(b)`、`R(c) ≥ R(b)`。`b` 是基线臂。也就是：**任何一个来源的命中都不许比基线少**，总命中和记得对的题也不许少。基线自己总是可行。

两个配置比较，按下面的键依次比，前一个键分出高下就不看后面：

1. 可行的胜过不可行的
2. `macro` 大的胜
3. `H_o` 大的胜
4. `R` 大的胜
5. `mrr` 大的胜
6. 离中立配置近的胜：`Σ|weight − 1| + Σ|source_weight − 1| + (memory_floor 或 0)`
7. 规范 JSON（键排序、无空格）字典序小的胜。这只是为了让结果确定；它有隐含偏好（距离相同时降权的字符串排在升权前，`notes` 的键排在 `memory` 前），不代表哪个来源更重要。走到第 7 个键说明 dev 上分不出高下，报告应这样写

`macro` 和 `mrr` 用有理数（`fractions.Fraction`）比较，不用浮点。

---

## 4. 搜索

缺省 `--search auto`：全网格候选数不超过 20000 时做全网格穷举，否则做坐标上升；`search.method` 写实际用的方法，`search.requested` 写请求的方法。全网格穷举的结果只由 §3 的键决定，与维度顺序无关。坐标上升只是大网格下的近似：平局仍由第 6、7 个键裁决，但维度顺序（记忆通道排第一）决定搜索路径，它可能停在一个离中立配置更远的局部最优上（例如先把记忆权重推高）。所以缺省用全网格；只有超过上限才退到坐标上升，此时推荐文件的 `search.method` 是 `coordinate`，读的人应把它当近似。

**坐标上升**：从中立配置出发，按固定维度顺序（基线打开的通道权重按 `memory`、`bm25s`、`qdrant`，然后来源权重按 `memory`、`notes`、`conversations`，最后 `memory_floor`），每次只改一个维度，试遍该维度的网格值，严格更好才移动。一整轮没有移动就停，最多 10 轮。`--search grid` 强制全网格穷举，候选数超过 20000 时拒绝，原因码 `grid_too_large`。

搜完后把找到的最好配置和基线臂按 §3 的第 1–5 个键比（基线臂可能是 `fill`，第 6、7 个键对它没有定义）：找到的配置不是严格更好时推荐基线，`changed` 为 `false`，推荐的臂就是基线臂（名字改成 `tuned`），来源权重全为 1。

---

## 5. 只在 dev 上拟合

`fit_fusion(questions, backend, base_arm, *, split, k=10, grid=None, search="auto", bank_version="inline", questions_sha256="")`：

- `split` 不是 `"dev"` 时，在遍历题目之前抛 `ValueError("split")`。
- 在检索任何一题之前，先检查全部题号；有一个题号按 `eval.banks.split.split_of` 属于 held-out，就抛 `ValueError("held_out_id")`，`backend.retrieve` 一次也不调用。

命令行 `fit` 读取题库后只按 `split_of` 留下 dev 题再交给 `fit_fusion`。题号是切分函数的唯一输入；held-out 题的题面、金标和检索结果都不进入拟合。后端的别名表（`aliases.json`）每项带 `question_id`，而 held-out 项的规范说法指向那道题的金标，所以 `fit` 在拟合前调用 `restrict_aliases(backend, "dev")`，只留 dev 题的别名项（没有 `question_id` 的项保留）。`accept` 不做这一步：基线和推荐用同一份检索，别名对两边相同。

dev 上的 +N / −M 和精确 McNemar p 值照写，但它们是在同一批题上挑出来以后算的，带选择偏差。推荐文件里写 `dev_pairs_selection_biased: true`，不能拿它当验收。

---

## 6. 推荐配置文件

`fit` 写 `--out` 目录下的 `recommendation.json`，不写别处，不改任何默认值文件。字段：

| 字段 | 内容 |
| --- | --- |
| `schema` | `fusion-tuning-v1` |
| `bank_version`、`questions_sha256` | 题库版本和指纹，取自题库 manifest |
| `split` | `dev` |
| `n`、`k` | dev 题数、k |
| `base_arm` | 规范化后的基线臂 |
| `grid`、`search` | 用到的网格；`{"method", "requested", "evaluated", "passes"}` |
| `baseline`、`recommended_scores` | 两份分数：`overall`、`by_source`（每个来源 `n`、`hit`）、`remember`（`n`、`hit`）、`macro`、`mrr`（后两项写成浮点，仅供阅读） |
| `recommended` | `{"arm", "source_weights"}`。`arm` 是一个能被 `validate_arm` 接受的臂，名字 `tuned`，开关同基线臂 |
| `requires_source_weights` | 有来源权重不等于 1 时为 `true` |
| `changed` | 推荐是否不同于基线臂 |
| `dev_pairs`、`dev_pairs_selection_biased` | 推荐对基线，五组指标的 `plus`、`minus`、`n`、`p_exact` |
| `memfw_version`、`git_branch`、`git_commit` | 出处 |
| `fingerprint` | 除本字段外整个对象的规范 JSON（键排序、分隔符 `,` `:`、不转义非 ASCII）的 UTF-8 字节的 sha256 |

文件里没有题号、问句、金标或命中 id。

---

## 7. held-out 验收（只一次）

`accept(questions, backend, recommendation, *, split, questions_sha256=None)` 用推荐文件里的 `k`，只接受 `split="held-out"`，否则在遍历题目前抛 `ValueError("split")`；题目里出现 dev 题号时抛 `ValueError("dev_id")`。推荐文件的 `fingerprint` 重算不一致时抛 `ValueError("fingerprint")`；给了 `questions_sha256` 且与推荐文件里的不一致时抛 `ValueError("bank_mismatch")`（命令行总是传题库的指纹）。这三项检查都在读题之前。推荐的臂是 `fill` 时用 `fuse_hits` 融合，否则用 §2 的公式。验收不搜索、不改推荐，只把基线臂和推荐配置在 held-out 上各融合一次并配对。

命令行 `accept` 必须给 `--ledger` 文件。账本每行记 `questions_sha256`、`held_out_sha256`（held-out 题号去重排序后用换行连接的 sha256）、`held_out_ids`（每个 held-out 题号的 sha256，排序）、`held_out_queries`（每道 held-out 问句先小写、空白归一后的 sha256，排序）、`fingerprint`、`bank_version`。账本只存哈希，不存题号或问句原文。新的一次验收满足下面任何一条就拒绝，原因码 `held_out_used`：与账本某行的 `questions_sha256` 相同；与某行的 `held_out_sha256` 相同；与某行的 `held_out_ids` 有交集；与某行的 `held_out_queries` 有交集。也就是 **用过的 held-out 题，哪怕只有一道，都不能再验收**，不管换没换推荐，也不管题库文件是否重排、删题、加题或改题号。同时改题号和问句的题算作新题，这条规则拦不住。推荐文件的全部检查都在写账本之前，坏文件不会用掉这一次；账本行在打分**之前**追加，所以打分中途失败也算用过。读账本和追加在同一把文件锁里（有 `fcntl` 的系统上）。`accept()` 库函数本身不查账本；删掉账本也能绕过。这是本机约定，不是安全边界。

验收的统计：五组指标（总、记忆、笔记、会话 hit@10，`remember_correct`）各做一次精确 McNemar，`n = 0` 的组不进入；对进入的组做 Holm 逐步校正，得到 `p_holm`（单调化，截到 1）。结论：

- `no_regression`：没有一组同时满足 `minus > plus` 且 `p_holm < 0.05`。
- `improved`：至少一组满足 `plus > minus` 且 `p_holm < 0.05`。
- `any_minus_gt_plus`：不做检验，只看方向，任何一组 `minus > plus` 就为真。

`no_regression` 的意思是「没有显著变差」，不是「没有变差」。public-v1 的 held-out 只有 45 题，`minus = 4, plus = 0` 时 p = 0.125，仍是 `no_regression`。所以要同时看 `any_minus_gt_plus` 和逐组 +N / −M。指标名沿用 `eval-tool-v1` 的 `hit_at_10`；`k` 不是 10 时它指 hit@k，实际的 k 写在 `k` 字段里。

推荐文件的结构检查也在读题之前：`k` 是正整数；`base_arm` 和推荐的臂都能被 `validate_arm` 接受；推荐臂的 `memory`、`bm25s`、`qdrant`、`multihop`、`rerank` 与基线臂相同；推荐臂的权重键只含基线打开的通道；保底是 `null` 或 1..k；推荐臂的权重是有限数；来源权重恰好有三个来源的键，值是有限正数；推荐臂的 `fusion` 不是 `rrf` 时（`fill` 会忽略权重），它除名字外必须与基线臂完全相同，来源权重必须全为 1。不满足时原因码 `recommendation`。`fingerprint` 只防误改，不防有意伪造：任何人都能重算它。

`accept` 写 `--out` 下的 `acceptance.json`：`schema` 为 `fusion-tuning-v1-acceptance`、推荐的 `fingerprint`、`bank_version`、`questions_sha256`、`split`、`n`、两份分数、`pairs`（含 `p_exact`、`p_holm`）、`verdict`。同样没有题号、问句、金标或命中 id。结论只是报告，是否改默认值由 0.8.0 开发经评测和 Leo 批准决定。

---

## 8. 命令

```text
python -m eval.tool.tune fit \
  --bank eval/banks/public-v1 --arms eval/tool/ablation-arms.json --base l4-all \
  [--grid grid.json] [--search auto|coordinate|grid] [--backend kernel|lexical] [--k 10] \
  --out eval-results/tune

python -m eval.tool.tune accept \
  --bank eval/banks/public-v1 --recommendation eval-results/tune/recommendation.json \
  --ledger eval-results/tune-ledger.jsonl [--backend kernel|lexical] --out eval-results/accept
```

缺省后端是 `kernel`。标准输出是写出的那份 JSON。退出码 0 是跑完，其它任何失败都是 2（参数、题库、网格、推荐文件、held-out 守卫、账本拒绝，以及未预料的异常）；标准错误只写一个原因码：参数错误是 `arguments`，本契约列出的原因码照写，其它失败写异常类名。给一个题库路径就能跑，私人题库的结果目录不公开。
