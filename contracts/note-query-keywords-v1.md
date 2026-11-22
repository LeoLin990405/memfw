# 笔记查询关键词 v1

状态：规范。默认关闭。不改 `prepare_note_query` 的切词结果。

开关名字：`MEMFW_NOTE_KEYWORDS`。

取值只有三个，大小写不敏感，前后空白丢掉：

| 值 | 含义 |
|---|---|
| `off` | 默认。未设置、空、或任何别的词都按 `off`。 |
| `shadow` | 用原问句查询并原样返回，再用关键词另查一次，只记命中数和耗时。 |
| `on` | 关键词那一串才送去查。 |

## 接在哪

发查询之前调用 `prepare_note_query` 的，只有这些笔记词面路径：

| 路径 | 什么时候调用 |
|---|---|
| 笔记 FTS5 | `NotesIndex.search` 的词面那一臂（`mode` 是 `fts` 或 `hybrid`）。向量那一臂仍用原问句。 |
| QMD 笔记 | 运行时装上的、名字是 `qmd-notes` 的提供者。适配器包只能导入 ports，所以包在运行时的外层，不写进适配器源码。 |
| bm25s 对照 | `compare_sparse_hybrid` 里送给 bm25s 的问句。 |

不调用的：

| 路径 | 为什么 |
|---|---|
| 笔记向量 | 向量吃的是整句，关键词会把语义问句切碎。 |
| QMD 记忆 `qmd` | 查的是记忆投影，不是笔记。 |
| bm25s 记忆适配器 | 查的是记忆库，用它自己的切词，不是笔记树。 |
| 记忆 FTS、会话 | 不是笔记查询。 |

## 三种模式

`prepare_note_query` 只在 `shadow` 和 `on` 时调用。`off` 不调用它。

`segmenter == "missing"`（没有 jieba）：`shadow` 和 `on` 都用整句去查，原因码 `note_keywords_missing`。不把空串送出去。

问句经过准备后没有改写（`rewritten` 为假，且不是 missing）：查原问句，不写原因码，shadow 也不再查第二次。

| 模式 | 实际拿去查的文本 | 返回的命中 | 原因码 |
|---|---|---|---|
| `off` | 原问句 | 和今天一样 | 无 |
| `shadow` | 原问句。若关键词不同，再查一次但丢掉命中 | 和 `off` 逐条相同 | 日志 `note_keywords_shadow`，带 `primary_hits`、`shadow_hits`、`elapsed_ms` |
| `on` | 关键词拼成的串；没有改写或 jieba 缺失时仍是原问句 | 这次查询的命中 | 改写了记 `note_keywords_on`；jieba 缺失记 `note_keywords_missing` |

笔记搜索没有召回 `scope`。这三种模式都不改召回 `scope`，也不改来源状态。

笔记 FTS 和 bm25s 对照的第二次查询若失败：返回第一次的命中，日志只有 `note_keywords_shadow_error`。不把异常原文、问句、笔记正文写进日志。

`qmd-notes` 的 shadow 不发第二次查询。协调层对这一次 `search` 只有一份等待，而且 QMD 在 HTTP 返回之后还要读笔记，那段不受预算约束。第二次查询可能让第一次的命中被记成超时。所以这里只记 `note_keywords_shadow_error`，返回第一次的命中。`on` 仍然只查一次。

向量检索不调用 `prepare_note_query`。bm25s 对照里，只有送给 bm25s 的问句走这个计划；旁边的向量臂仍用原问句。

日志函数不接收问句参数。允许出现的只有上面四个短码和两个命中数、一个毫秒数。

## 不做

不改线上配置，不把默认改成 `on`，不升级 QMD，不连接远程向量库。
