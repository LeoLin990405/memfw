# HTTP Rerank 适配器契约 v1

依据：`contracts/rerank-v1.md`、`inbox/kimi.md` rev 33、`inbox/reports/minimax-rev24-20261123.md` 1.7 与 1.10；默认后端依据 OpenSpec change `rerank-default-llamacpp`（计划 A2.10）。

本契约规定 HTTP rerank 适配器与 TEI、Jina/QMD、llama.cpp 服务之间的线格式，以及它接入现有 rerank 管道时必须遵守的守恒、回退、排序、隐私和测试要求。本契约不授权下载或接入真实模型。

## 1. 开关与兼容默认值

1. HTTP rerank **默认关闭**。开关未显式打开时，不得发出 HTTP 请求，不得加载运行时或模型，现有行为必须逐字节不变。
2. `fast` 不重排；`reranker is None` 与 `MEMFW_FORCE_FALLBACK=reranker` 的既有行为不变。HTTP 适配器只能挂在既有 rerank 档位之后，不能绕过公开管道 `rerank_for_tier`。
3. **默认后端是 `llama.cpp`**（A2.10 `rerank-default-llamacpp`）：rerank 已开启但没有配置 `backend` 时，使用 llama.cpp 的 `POST /v1/rerank`，即 Jina/QMD 线格式（`wire_format: jina`）。「开启」的判定（Leo 2026-11-25, MX18-5）：给了端点**并且**候选数 > 0；只给端点、候选数为 0 时不算开启，零请求。库构造器、通用 Mapping 适配器、`memfw notes search`、`memfw-notes-mcp` 与评测工具 arm（Leo 2026-11-25, EVT-1；见 `eval-tool-v1.md` §2 `rerank_backend`，归一化后在 manifest 里显式写出 `backend`）的缺省一致。
4. `backend` 只接受 `llama.cpp` 或 `tei`（大小写、空白敏感；空字符串、其他字符串和非字符串一律拒绝）。（Leo 2026-11-25, MX18-5）库参数显式传 `None` 等同于没写，按第 3 条走默认；其他非字符串照旧拒绝。`backend: tei` 选择 TEI 线格式，行为与本变更之前一致。CLI 与 MCP 对应参数为 `--rerank-backend`。
5. 较早的线格式开关（库参数 `api_format`、CLI/MCP 参数 `--rerank-format`，取值 `jina`/`tei`）保留：只给它时按它选择（`jina` → `llama.cpp`，`tei` → `tei`）；与 `backend` 同时给出且不一致时，构造或启动时明确拒绝，不得静默择一。
6. 适配器把配置的端点 URL 原样用作请求地址，不追加或改写路径。（Leo 2026-11-25, EVT-4/5）端点空白敏感，首尾带空白（含 `\t`、`\n`）即拒绝，不先去掉空白再用；llama.cpp 部署应把端点写成 `.../v1/rerank`，TEI 部署写成 `.../rerank`。
7. 部署优先级为 **llama.cpp 运行时 + Jina/QMD 线格式**（`/v1/rerank`）；原生 TEI 运行时是备选，需显式写 `backend: tei`。

配置示例仅示例，不会启用功能或下载模型：

```yaml
enabled: false
# backend 省略即为 llama.cpp（Jina/QMD 线格式，/v1/rerank）；TEI 需显式写 backend: tei
endpoint: http://127.0.0.1:8099/v1/rerank
model: bge-reranker-v2-m3-Q8_0
batch_size: 20
timeout_seconds: 60
```

`model` 的默认值仅为配置示例值 `bge-reranker-v2-m3-Q8_0`（Leo 2026-11-25, RR-1：示例与产品默认模型由 gte 改为 bge-reranker-v2-m3 Q8_0；rerank 仍默认关闭）。适配器不得因此解析、拉取、转换或下载该模型。`model` 字段语义见 §8。

## 2. HTTP 请求

### 2.1 公共要求

1. 使用 HTTP POST 和 JSON 请求体；端点可配置。一次请求只处理一个候选批次。
2. `query` 是当前查询字符串；候选按本批次输入顺序放入 `texts` 或 `documents`。不得用候选 id 代替文本，也不得在请求中自行增删候选。
3. 请求必须使用有界超时。空候选列表直接返回空结果，**不得发出请求**。
4. 不得设置小于本批次候选数的 `top_n`。TEI 请求不发送 `top_n`；Jina 模式发送的 `top_n` 必须等于本批次候选数。
5. 不得把 TEI 与 Jina 字段混发。尤其不得向 TEI 发送 `documents`、`model` 或 `top_n`。

### 2.2 TEI 模式（`backend: tei`，`wire_format: tei`）

请求体只含：

```json
{
  "query": "查询文本",
  "texts": ["候选 0", "候选 1"]
}
```

成功响应必须是 JSON 裸数组，每个元素形如：

```json
[
  {"index": 1, "score": 0.75},
  {"index": 0, "score": 0.25, "text": "可选回显文本"}
]
```

`text` 可省略；适配器不依赖回显文本确定候选身份，也不要求它与输入相同。数组顺序没有语义，身份只由 `index` 确定。

### 2.3 Jina/QMD/llama.cpp 模式（默认；`backend: llama.cpp`，`wire_format: jina`）

请求体为：

```json
{
  "model": "bge-reranker-v2-m3-Q8_0",
  "query": "查询文本",
  "documents": ["候选 0", "候选 1"],
  "top_n": 2
}
```

成功响应必须是含 `results` 列表的对象，每个结果元素形如：

```json
{
  "results": [
    {"index": 1, "relevance_score": 0.75},
    {"index": 0, "relevance_score": 0.25}
  ]
}
```

响应中的其他对象级元数据可忽略；`results` 的数组顺序没有语义，身份只由 `index` 确定。

## 3. 响应校验与失败分类

### 3.1 全量有效才算有效

对每个批次，只有下列检查全部通过才可使用响应：

1. HTTP 状态为 200，且响应体能解析为 JSON。（Leo 2026-11-25, MX18-5）本契约的「成功状态」只指 200；204 等其他 2xx 一律按 §3.2 的非成功状态记 `reranker_error`。
2. TEI 的顶层值是列表；Jina 模式的顶层值是对象，且 `results` 是列表。结果行必须是对象。
3. 每行的 `index` 是整数（布尔值不算整数），满足 `0 <= index < 本批次候选数`。
4. 本批次的每个输入位置 `0..n-1` 在响应中**恰好出现一次**。不得有重复、缺失或越界 index。
5. TEI 的 `score`、Jina 的 `relevance_score` 必须是有限 JSON 数值；布尔值、字符串、`null`、`NaN`、正无穷和负无穷均无效。（Leo 2026-11-25, MX18-5）JSON 解析器接受的裸 `NaN`/`Infinity`/`-Infinity` 记号按非有限分数处理，记 `reranker_invalid`，不记 `reranker_error`。
6. 响应条数必须等于本批次候选数。不得用 `top_n` 截断后的部分结果补出成功结果。

任何一项不满足，均记固定短码 **`reranker_invalid`**，并返回**整个输入的原顺序**。特别是顶层非列表、Jina `results` 非列表、重复 index、缺失 index、越界 index、非数值分数及非有限分数都属于 `reranker_invalid`。

### 3.2 传输与解析失败

超时（含连接或读取超时）、连接失败、HTTP 非成功状态、HTTP 协议异常、JSON 语法或解码异常，均记固定短码 **`reranker_error`**，并返回**整个输入的原顺序**。

成功 HTTP 响应若已是合法 JSON、但结构或内容不符合 3.1，则属于 `reranker_invalid`，不得误记为 `reranker_error`。

### 3.3 禁止部分应用

不得接受部分有效结果，不得只应用成功批次、成功前缀或有效行。多批次调用中，只要任一批次出现 `reranker_invalid` 或 `reranker_error`，此前及此后所有服务结果都必须丢弃，返回**整个输入的原顺序**。

公开 rerank 边界不得向上抛出上述服务异常。失败结果不得只回退失败批次而保留其他批次的重排。

## 4. 排序语义

1. 适配器先按本批次 index 将分数映射回输入候选，再把局部 index 映射回全局候选位置；服务返回的 id/index 集合违约时不得猜测或修补。
2. 所有候选均取得有效分数后，按分数从高到低排序。分数相同使用稳定排序，保持这些候选在**整个原始输入**中的相对顺序。
3. 分数只用于本次排序。不得用于阈值过滤、候选删除、融合权重、归一化后加权或任何跨模型/跨运行时比较。
4. 重排只能改变已有候选的顺序，不能增加、删除或替换候选 id。公开管道仍须独立执行 `rerank-v1.md` 的 id 守恒检查。
5. 空候选直接返回原空列表，不发请求，也不产生服务错误。

## 5. 候选批量

1. 配置项 `batch_size` 默认 **20**，允许值为整数 **1..32**（Leo 2026-11-25, MX18-5：布尔值不算整数，与 §3.1 第 3 条对 index 的规则一致）；不得配置为大于 32。非法配置应在启用或构造时明确拒绝，不得静默放大。
2. 候选数超过批量上限时，按原顺序切成连续批次，每批不超过 `batch_size`，并逐批使用从 0 开始的局部 index。
3. 每批都遵守相同的 `top_n`、全量校验和有限分数要求；Jina 模式的 `top_n` 等于**该批实际候选数**，不是总候选数。
4. 所有批次成功后才能进行全局稳定排序；任一批失败都回退整个原顺序。不得把单批排序结果直接拼接成最终结果。
5. 批量拆分不得改变相同分数候选的原始相对顺序。

## 6. 日志与隐私

1. 服务失败只记录固定短码 `reranker_invalid` 或 `reranker_error`。
2. 异常原文、堆栈、HTTP 错误体、响应原文、query、document/text、候选内容及其片段，不得进入返回字段或日志正文。
3. 不得通过拼接异常消息、记录请求/响应体、调试转储或重试诊断绕过上一项要求。
4. 服务回显的可选 `text` 只可作为未使用字段忽略，不得记录或用于替换原候选文本。
5. 通用 Mapping 适配器默认拒绝向非 loopback 端点发送内容；只有 `allow_remote=True` 或既有 `MEMFW_EMBEDDING_ALLOW_REMOTE` 明确允许时才发送。被门禁拒绝时零请求并回原顺序。（Leo 2026-11-25, MX18-10）同一门禁同样约束 notes 层的 `HttpRerankerProvider`（`memfw notes search` 与 `memfw-notes-mcp` 经它发送，载荷同为 query 与候选全文）：默认拒绝非 loopback 端点，只在同样的显式允许下发送，被拒绝时零请求并回原顺序。核实依据：MX3 在 `kimi/rerank` @ `60c155b8` 实测该 provider 会向非 loopback 端点发连接；此后该文件只有 `b7366eb7` 一次提交，其报告未提门禁，且该提交上构造器签名没有 `allow_remote` 参数（只看签名）。实现须补门禁。
6. Mapping 候选必须按输入位置映射回原对象，不能用外部 id 建字典恢复候选。重复 id、缺失 id 或 `1`/`"1"` 字符串化碰撞不得造成候选对象替换。
7. 严格守恒与固定短码只约束新 HTTP 路径；未启用 HTTP 时，既有自定义 reranker 的部分结果、错误形式与默认关闭行为保持不变。

## 7. 本地假服务契约测试

契约测试只能使用本机临时假服务和造出来的数据，不下载模型、不连接真实 rerank 服务、不读真实 vault、笔记或会话库。至少覆盖：

1. 默认关闭时零请求且原行为不变；空候选零请求。
2. TEI 与 Jina 两种请求字段精确匹配；TEI 不带 `top_n`，Jina `top_n` 等于批大小；开启但未写 `backend` 时库构造器、CLI 与 MCP 均为 llama.cpp/`jina`；`backend: tei` 仍走 TEI；非法 `backend` 及与 `--rerank-format` 冲突均被拒绝。
3. 正常响应确实能改变顺序；乱序返回的各行按 index 正确映射，而不是按响应数组位置映射。
4. 相同分数稳定保原序；分数不进入阈值或权重逻辑。
5. 重复、缺失、越界 index，顶层/`results` 非列表，结果行非对象，非数值及非有限分数，均为 `reranker_invalid` 并回整个原顺序。
6. 超时、连接失败、HTTP 非成功状态及坏 JSON 均为 `reranker_error` 并回整个原顺序。
7. 混合有效/无效行、只返回部分候选，以及多批次中仅部分批次成功，均不得应用任何部分结果。
8. 返回字段和日志不含异常原文、响应体、query 或 document，只含相应固定短码。
9. 默认批量为 20；大于 32 的配置被拒绝；跨批局部 index 正确映射，跨批相同分数仍保整个输入原序。
10. 至少一条成功用例断言顺序实际变化，防止请求格式错误被静默回退掩盖。

## 8. 模型文件清单与真实接入门禁

以下仅保留 Leo 批准后可能使用的文件清单；本契约及假服务测试**不下载其中任何文件**。

（Leo 2026-11-25, RR-1、RR-3）默认（示例）模型改为 bge-reranker-v2-m3 Q8_0，gte 改为备选；表中加「许可」列，材料里查不到的写「未核实」。

| 方案 | 文件 | 来源 | 大小 | 许可 |
|---|---|---|---:|---|
| llama.cpp + bge（默认示例） | `bge-reranker-v2-m3-Q8_0.gguf` | `gpustack/bge-reranker-v2-m3-GGUF` | 635.7 MB | 未核实 |
| llama.cpp + bge（可选 FP16） | `bge-reranker-v2-m3-FP16.gguf` | 同上 | 1159.8 MB | 未核实 |
| TEI + bge 备选 | HF 主权重与同仓库 tokenizer/config 文件 | `BAAI/bge-reranker-v2-m3` | 权重 2271.1 MB | 未核实 |
| llama.cpp + gte 备选 | `gte-multilingual-reranker-base-Q8_0.gguf` | `gpustack/gte-multilingual-reranker-base-GGUF` | 332.2 MB | apache-2.0（GGUF 仓库标注） |
| llama.cpp + gte（可选 FP16） | `gte-multilingual-reranker-base-FP16.gguf` | 同上 | 618.9 MB | apache-2.0（同上仓库标注） |
| TEI + gte 备选 | `model.safetensors`、`tokenizer.json`、`config.json`、`tokenizer_config.json` 等同仓库配置文件 | `Alibaba-NLP/gte-multilingual-reranker-base` | 权重 611.9 MB，配置几 MB | 未核实 |
| llama.cpp + Qwen3-0.6B | `qwen3-reranker-0.6b-q8_0.gguf` | `ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF` | 639.2 MB | 未核实 |

M5 上优先使用已安装的 llama.cpp Metal 后端。bge 示例如下（Leo 2026-11-25, RR-3：参数对齐 09b 实测跑通的命令，llama.cpp 0.9.0 build 12110；`--host 127.0.0.1` 只监听本机；09b 实测端口为 18093，这里用 8099 与 §1 示例端点一致，其余参数相同）：

```bash
llama-server -m ~/models/bge-reranker-v2-m3-Q8_0.gguf \
  --rerank --host 127.0.0.1 --port 8099 -c 8192 -ub 8192 -b 8192
```

gte 与 Qwen3-0.6B 只替换为表中对应 GGUF；本机 llama.cpp 0.9.0（build 12110）加载 gte GGUF 报 `unknown model architecture: 'new'`，用不了。Qwen3 的 pooling/排序必须另做正确性检查，未通过不得接入。TEI 作为 gte/bge 的备选运行时，需显式配置 `backend: tei`，使用 TEI `/rerank` 线格式；M5 Metal 需要 Homebrew 原生 TEI，ARM64 Docker 仅 CPU。Qwen3ForCausalLM 不得走 TEI。

`model` 字段语义（Leo 2026-11-25, RR-3）：`model` 原样放进 Jina 请求体和运行记录；llama-server 是否按它选模型不作保证，因此应写实际加载的 GGUF 名（如 `bge-reranker-v2-m3-Q8_0`）。

真实接入模型前必须先冻结 held-out 题库与评测口径，并取得 Leo 的明确批准；批准前不得下载权重、默认开启 HTTP rerank 或把真实模型接入管道。真实接入后还须通过排序正确性检查，并在冻结的 held-out 评测上比较 nDCG、MRR 与延迟，不能仅凭合成题集或公开榜单启用。
