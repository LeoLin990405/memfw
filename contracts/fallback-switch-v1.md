# 后备开关 v1

状态：规范。实现必须照这份契约，不能反过来改契约去迁就代码。

生产环境默认关闭。不设置 `MEMFW_FORCE_FALLBACK` 时，现有主路径保持原样。开关只在测试、演练和明确要走后备的时候打开。

## 环境变量

名字：`MEMFW_FORCE_FALLBACK`。

值是逗号分隔的组件名，或者单独的 `all`。

- 未设置，或去掉空白后为空：什么都不强制。
- 逗号前后的空白丢掉。连续逗号产生的空段丢掉。
- 比较是精确的，区分大小写。`Simple` 不是 `simple`。
- `all` 这个词表示「每一个已知组件」。它不包含未知名字。
- 未知名字不会被强制。`forced("not-a-component")` 永远是 `False`，即使环境变量里写了这个词。
- 已知名字和未知名字可以写在一起。未知的被忽略，已知的照常生效。
- 每次调用都读当前进程的环境。不缓存。测试用完要清掉，全量测试不要带着这个变量跑。

## 已知组件

固定清单，只有这五个：

| 名字 | 外部组件 | 后备 | 这一轮谁接开关 |
|---|---|---|---|
| `simple` | SQLite FTS5 的 simple 扩展 | jieba 切词后写入 unicode61 | Grok |
| `qmd` | QMD 的 MCP `query` | 这个源不可用，别的源（FTS5）回答 | Grok |
| `reranker` | 调用方传入的真实重排器 | `OverlapReranker` | Grok |
| `ranx` | `ranx.optimize_fusion` | 默认权重 1.0 | Grok |
| `datasketch` | datasketch 的 MinHash | 纯 Python MinHash | 只接受这个名字。实现是 Gemini 的，不在这一轮 |

## 函数

```text
memfw.fallback.forced(name: str) -> bool
```

- 实现放在 `memfw.ports.fallback.forced`。这个模块只用标准库。
- `memfw.fallback.forced` 是同一个函数对象的再导出。契约上的名字是 `memfw.fallback.forced`。
- `name` 不在已知清单里，返回 `False`。
- 环境里有 `all`，或者有这个 `name`，返回 `True`。
- `memfw.recall` 不能直接 `import memfw`。召回代码只能经 `recall/_ports.py` 拿到 `memfw.ports.fallback.forced`。

## 原因码

两个码，都是短码，不加空格：

| 码 | 什么时候写 |
|---|---|
| `fallback_forced` | 开关把这个组件拨到后备。外部组件这次没有被调用。 |
| `simple_unavailable` | 开关是关的，而且 simple 扩展没有加载成功。这是原有的码。 |

开关已经写成 `fallback_forced` 之后，后面的切词失败不能把它改写成 `simple_unavailable`。

`simple_unavailable` 留在分词器自己的 `tokenizer_reason` 上。它不是 `retrieval_health` 的原因码。现在的机器没有加载 simple，如果把它升成健康度码，每次搜索都会被标成降级。这一轮不这么做。

## 结果和健康度上怎么标

召回范围行（`SourceScope`）的 `reason` 恰好是 `fallback_forced` 时，`health_for_outcome` 往 `retrieval_health.reasons` 里加 `fallback_forced:<name>`。

`<name>` 是来源名，小写，规则和现有的 `<name>` 参数一样。对不上的写成 `unknown`。

这个码的 `affects_mode` 是 `yes`：有结果时 `mode` 是 `degraded`，置信度 `medium`。不许把强制后备标成 `full`。

来源自己已经不可用时，原有的 `source_unavailable:<name>` 仍然要出现。两个码可以同时在。

## 每个组件打开以后做什么

### `simple`

开关打开：

- 不调用扩展加载器，也不调用 `simple_query`。
- FTS 表用 `unicode61`。
- 索引用 jieba 切词，空格拼起来再存。规则和扩展缺失时一样：短于 2 的词丢掉，按 casefold 去重，最多 16 个。
- 中文查询先走加引号的 AND，AND 为空再走 OR。
- `tokenizer_reason` 是 `fallback_forced`。
- 搜索成功时，来源状态仍是 `ok`，`partial` 不因此变成真。升级逻辑看的是状态，不看这个原因。范围行的 `reason` 写成 `fallback_forced`。

开关关闭，并且设置了 `MEMFW_SIMPLE_PATH`：

- 这个值是库文件，不写进源码，也不把库复制进仓库。
- 带 `.dylib` 的路径，和不带这个后缀的同一路径，都能交给 `load_extension`。SQLite 会自己补 `.dylib`。
- 词典是库文件旁边的 `dict` 目录。建 `tokenize = 'simple'` 的表之前，必须先在同一条连接上执行 `jieba_dict(<那个目录>)`。没做这一步时，扩展会按进程的当前目录去开 `./dict`，打不开就中止进程。词典目录不在旁边，就不要建 simple 表，原因仍是 `simple_unavailable`，改走 unicode61。
- 查询用 `jieba_query`，不用 `simple_query`。`jieba_dict` 之后 `simple_query` 仍按字切开。

开关关闭，并且没有这个变量、文件不在、或加载失败：原因是 `simple_unavailable`，范围行的 `reason` 在搜索成功时仍是空字符串。

开关打开时，即使 `MEMFW_SIMPLE_PATH` 有值，也不加载扩展。

会话召回是已知差异。`conversations` 这条在开关打开时不调用 `segment`，把原查询送去 `share.search`，`tokenizer_reason` 是 `fallback_forced`。它的后备不是 jieba。理由：这个提供者原来的后备就是原查询，这一轮不改查询的形状。

### `qmd`

`qmd` 和 `qmd-notes` 都认这一个名字。

开关打开：

- `available()` 返回不可用，原因 `fallback_forced`。
- 不调用 MCP，不发 `query`。
- 协调器把这个源标成 `unavailable`。同一个搜索里的其他源继续回答。
- 健康度同时有 `source_unavailable:<name>` 和 `fallback_forced:<name>`。
- 因为状态不是 `ok`，这次结果的 `partial` 是真。这和原来的「源不可用」一样。

开关关闭：`available()` 按端点和清单的原有规则来，原因不是 `fallback_forced`。

### `reranker`

`rerank_for_tier` 的返回值仍是同一批候选，只可能改顺序。

开关关闭：

- `tier` 是 `fast`，或者没有传入重排器：保持原顺序。
- 否则调用传入的那个重排器。

开关打开：

- 不调用传入的重排器。
- 改用 `OverlapReranker`，`fast` 也用。
- 这个函数只返回列表，不返回原因码。`retrieval_health` 不会因此多一个码。理由：健康度只从回答里已经有的字段推导，而重排这一步今天没有自己的范围行。顺序变成重叠重排的顺序，就是结果上的标记。

### `ranx`

`weights_for` 对每个来源都是 `1.0`。搜索路径本来就不调用 ranx。开关不改变 `weights_for`。

`fit_weights`：

1. 先看 `split`。不是 `dev` 就抛 `ValueError("split")`。开关开着也一样，不能因此去读 held-out。
2. 是 `dev` 并且开关打开：不导入 ranx。返回默认权重，`reason` 是 `fallback_forced`，`split` 是 `dev`。
3. 是 `dev` 并且开关关闭：和现在一样。导入失败是 `ranx_unavailable`，判断为空是 `ranx_unused`，拟合成功是 `ranx`。

### `datasketch`

`forced("datasketch")` 按上面的规则返回真或假。这一轮没有代码在它为真时改走纯 Python MinHash。那是 Gemini 的后备。

## 不在这份契约里

对照容差、每月演练、线上金丝雀、状态表，都不在这一轮。`no-extras` 的 workflow 也不在这一轮，不由这份契约改门禁文件。

## 测试要求

有后备的组件，契约测试按 `external` 和 `fallback` 两个参数都跑，两边都要过。

只有一边能断言的行为，要在测试里写明是哪一边，以及理由。已经确定的差异：

- 真实扩展那一边读 `MEMFW_SIMPLE_PATH`。变量没设，或库文件不在，测试跳过，并写明原因。跳过不算通过。
- `木牌绳子` 这种两个词不在同一行的问句：扩展的 `jieba_query` 是 AND，结果为空。unicode61 后备在 AND 为空时改走 OR，能命中多行。这是已知差异。理由：扩展返回的是它自己的查询式，后备才有 AND 然后 OR。
- 没有扩展时，用一个会失败的加载器证明原因仍是 `simple_unavailable`。那不是真实扩展的通过。
- 会话召回的后备是原查询，不是 jieba。
- `reranker` 的后备不产生健康度码。
- `datasketch` 这一轮只断言名字被接受，不断言有降级实现。
