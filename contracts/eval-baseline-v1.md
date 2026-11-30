# 召回内核基线契约 v1 (`eval-baseline-v1`)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义：用 `eval-tool-v1` 的路、轮换、精确 McNemar 和打分，在召回内核上检索一份 `eval-bank-v1` 题库。hit@k 和「记得对不对」的公式不改，仍以 `stale-conflict-scoring-v1` 为准。`eval-tool-v1` 的词面后端保持默认，本契约不替换它。

---

## 1. 要解决的问题

词面重叠看不出召回内核的 FTS5 主路、bm25s、向量路和多跳各自有没有用。融合方式如果和多开的通道绑在一起，也分不清是通道的功劳还是融合的功劳。本契约把内核检索和融合拆开，并要求结果目录能在以后的提交上按同一配置重跑。

---

## 2. 后端

`python -m eval.tool run --backend kernel` 使用 `eval.tool.kernel.KernelIndex`。不写 `--backend` 时仍是词面后端，行为与 `eval-tool-v1` 相同。

内核后端：

- 记忆通道调用 `memfw.recall.kernel.RecallKernel`，提供者是 `SimpleFtsProvider`，表名 `memfw_boundary_fts`。一次只把这一次要用的提供者交给内核。
- 建索引时拒绝加载 simple 扩展，分词器固定为 `unicode61`，正文按已安装的 jieba 折成词再写入。这样有没有外部扩展，索引都一样。
- 题库 id 含有冒号，不符合内核的 memory id 规则。索引用 id 的 sha256 前 20 位十六进制当行号。评测 id 和现状标记留在本进程，不写进内核的命中对象。
- 过滤用 `FilterPolicy.compat_fts(tenant="", include_history=True)`。旧文档留在结果里，评测层再标上题库里的现状。默认的严格过滤会把旧文档丢掉，记得对不对就永远是假。
- bm25s 导得进才建索引。导不进时该通道记 `bm25s_unavailable`，其他通道的命中还在。
- Qdrant 是进程内的哈希词袋，余弦相似度，维度 32。不打开套接字，不读取服务地址，也不连接外部向量库。`embed_fingerprint` 固定为 `hashed-bow-v1`。
- 多跳只使用题库 `aliases.json` 里的别名。问句含别名时，用规范说法再查一次 FTS5，这些命中排在原问句命中之前。内核自己的 `expand_query` 本轮不被调用，因为它默认返回空。

融合仍由 `eval.tool.fuse` 做。`fill` 按 memory、bm25s、qdrant 拼接。`rrf` 用 `weight / (60 + rank)`，rank 从 1 开始。内核内部那一次融合只发生在单个提供者的结果上，不代替工具这一层的 fill 和 rrf。

---

## 3. 结果

`--out` 的三份文件和 `eval-tool-v1` 相同。内核跑出来的 `manifest.json` 和 `summary.json` 的 `schema` 是 `eval-baseline-v1`。

`manifest.json` 在适配器版本之外还有：

| 键 | 含义 |
| --- | --- |
| `git_branch` | 当前分支名。只含字母、数字、`.`、`_`、`/`、`-`，最长 80。取不到则为空字符串 |
| `git_commit` | 40 位小写十六进制提交号。取不到则为空字符串 |

适配器名是 `fts`、`bm25s`、`qdrant`。每个都有 `projection_version` 和 `embed_fingerprint`。`fts` 的版本串含 `unicode61`、jieba 版本和题库 id 的摘要。`qdrant` 的版本串以 `qdrant-fake-` 开头。

`summary.json` 的每一段计时除了 p50，还有 p90。两者都是最近名次百分位，与 `eval/retrieval_r0/metrics.py` 的 `percentile` 相同。p50 和 p90 都算计时，不纳入两次运行必须相同的比较。

每一路另外给出 `remember_correct`：`n` 是过时、冲突、被取代三类的题数，`rate` 是其中记得对的比例。`by_category` 只包含题数大于 0 的类。`n = 0` 时不写 `rate`。

汇总和 manifest 里没有问句、金标或命中 id。`items.jsonl` 的字段与 `eval-tool-v1` 相同，不提交。

---

## 4. 切分

默认 `dev`。`held-out` 不会被检索，除非调用方显式选择 `held-out` 或 `all`。`fit_arm_weights` 仍只接受 `dev`，拒绝发生在读题之前。本契约不搜索新权重，也不搜索新提示词。

---

## 5. 命令

```text
python -m eval.tool run \
  --backend kernel \
  --bank eval/banks/public-v1 \
  --arms eval/tool/baseline-arms.json \
  --split dev \
  --out eval-results/baseline-public-v1
```

给另一个符合 `eval-bank-v1` 的目录，换 `--bank` 即可。工具不读取调用方家目录里的库。

退出码与 `eval-tool-v1` 相同：0 是跑完，2 是参数或题库不合法。

---

## 6. 不包括

- 不改召回内核、协调器和适配器的产品代码。
- 不调用云端模型，也不调用外接 rerank。
- 不把词袋向量说成语义嵌入。`hashed-bow-v1` 只表示这一种假向量。
- 不在本契约里重写 McNemar 或 hit@k 的公式。
