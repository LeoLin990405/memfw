# Qdrant Recall & 混合召回契约 v1 (`qdrant-recall-v1`, M12)

状态：规范。实现必须遵守本契约，所有新增行为均以显式开关或可选参数默认关闭，保持既有默认路径逐字节不变。

本契约基于 `memfw-data-architecture-v1.md`（§5.3、§6）与 `hybrid-retrieval-experiment-20261123/report.md` 的离线实验结论，规范 `memfw-adapter-qdrant` 与 `memfw.recall` / `memfw.retrieval` / `memfw.runtime` 的接入边界、嵌入指纹校验、超时与降级码、`projection_version` 生命周期及配对对比接口。

---

## 1. 范围与架构决策（Scope & Architecture Decision）

1. **双适配器 + 客户端 RRF 融合**：
   - 保持两个独立的 recall 适配器（`memfw-adapter-bm25s` 与 `memfw-adapter-qdrant`），由协调层（`RecallKernel` / `Coordinator`）执行客户端等权倒数排名融合（RRF，`k=60`）。
   - 不引入 Qdrant 库内混合检索（prefetch + server-side RRF），不引入 Milvus，不新增数据库服务。
2. **`qdrant_used=false, client_missing` 根因说明**：
   - `src/memfw/retrieval/sparse_hybrid.py` 原先硬编码 `"qdrant_used": False, "qdrant_reason": "client_missing"`，假设必须安装 `qdrant_client` Python 包才能接入 Qdrant。
   - 实际上 `memfw-adapter-qdrant` 直接通过 Python 标准库 `urllib` + `PyYAML` 调用 Qdrant v1.20 REST API（契约夹具对应 `1.20.2`），**不需要**下载或依赖 `qdrant-client` 包。

---

## 2. 默认关闭开关与逐字节兼容保证（Default-Off Switches & Byte-Identical Preservation）

所有新校验、新参数与新构建入口均采用默认关闭 / 可选参数，保证既有调用方与测试输出逐字节不变：

| 组件 | 开关 / 参数 | 默认值 | 默认行为 |
|---|---|---|---|
| `Settings` / `QdrantProvider` | `verify_embedder_fingerprint` | `False` | 保持旧默认：不检查 `expected_embedder_fingerprint`、集合向量维度或 `must_not` scroll；集合中过滤掉不匹配指纹的点后在无有效点时返回 `[]`，`available()` 继续走 `/exists`。 |
| `Settings` / `QdrantProvider` | `expected_embedder_fingerprint` | `""` | 空串时不触发预期指纹比对（仅当 `verify_embedder_fingerprint=True` 且非空时比对）。 |
| `Settings` / `QdrantProvider` | `embedder_version` | `""` | 保持 4 字段 16 位十六进制指纹，与 `HttpEmbeddingProvider.fingerprint` 一致。 |
| `EnvEmbedder` / `embedder_from_env` | `model_version` / `MEMFW_EMBEDDING_VERSION` | `""` | 空串时沿用 4 字段公式 `sha256(f"{model}\|{dimension}\|\|")[:16]`，与 `HttpEmbeddingProvider.fingerprint` 完全一致。 |
| `RecallKernel.__init__` | `provider_configs`, `inflight` | `None`, `None` | 未传入时沿用原有默认 `ProviderConfig(budget=RecallBudget(timeout_seconds=boundary.timeout_seconds))` 与每次调用独立 `InflightRegistry`。 |
| `Runtime.build_recall_kernel(...)` | opt-in 构造方法 | — | `Runtime.search` 与 `Runtime.recall` 默认路径及输出完全不变；未配置 `runtime.recall.adapters` 的 vault 行为保持不变。 |
| `compare_sparse_hybrid(...)` | `qdrant_provider=None`, `qdrant_timeout_seconds=2.0`, `tenant=""` | `None`, `2.0`, `""` | 当 `qdrant_provider is None` 时走现有进程内 bm25s + 哈希稠密向量路径，返回精确既有键集合，且 `"qdrant_used": False, "qdrant_reason": "client_missing"`。 |

---

## 3. 可用性、超时、降级码与 `ProviderUnavailable`

### 3.1 `ProviderUnavailable(*args, code=None)` 与 `Coordinator`

1. `memfw.ports.types.ProviderUnavailable`（经 `memfw_ports` 独立 wheel 与 `_ports.py` 同步暴露，保持 `PORTS_API_VERSION == "0.4.0"`）：
   ```python
   class ProviderUnavailable(RuntimeError):
       def __init__(self, *args: object, code: str | None = None) -> None:
           super().__init__(*args)
           self.code: str | None = code
   ```
2. `Coordinator._recall` 捕获 `ProviderUnavailable` 时：
   - 仅检查 `getattr(slot.error, "code", None)`，不解析 `args[0]` 异常消息文本。
   - 若 `code` 匹配 `^[A-Za-z0-9_-]{1,64}$`，则 `ProviderReport(name, "unavailable", code, latency)`，从而 `result.labels.degraded[name] == f"unavailable:{code}"`（当 `code == "unavailable"` 时为 `"unavailable"`）。
   - 若 `code` 为 `None` 或不合法，退回 `"unavailable"`（`ProviderUnavailable("fell_back_to_fts")` 仍记录 `"unavailable"`，保持向后兼容）。

### 3.2 `QdrantClient` 传输超时映射

`memfw_adapter_qdrant.http.QdrantClient.call`：
- 捕获 `TimeoutError` 以及 `urllib.error.URLError`（当 `isinstance(exc.reason, TimeoutError)` 时）→ 抛出 `QdrantError("timeout")`。
- 其他网络/传输异常（其余 `URLError`、`http.client.HTTPException`、`OSError`）→ 抛出 `QdrantError("unreachable")`。
- `EnvEmbedder.embed` 对超时与网络错误**保持** `EmbedderError("embedding_unreachable")` 不变（兼容既有 sync 重试与 CLI 提示测试）。

### 3.3 `QdrantProvider.available()` 检查与缓存

按顺序执行：
1. 若 `not is_vault(self.root)` → 清除可用性缓存并返回 `Availability.missing("no_vault")`；
2. 若 `self.embedder is None` → 清除可用性缓存、清空 `projection_version = ""` 并返回 `Availability.missing("no_embedder")`；
3. 计算当前 `fingerprint = self.embedder_fingerprint()` 与 `dim = dimension_of(self.embedder)`，并同步更新 `self.projection_version = f"qdrant-{fingerprint}"`（若 `embedder` 维度非法导致 `EmbedderError("bad_dimension")`，清除缓存、清空 `projection_version = ""` 并返回 `Availability.missing("bad_dimension")`）；
4. 当 `self.verify_embedder_fingerprint` 为 `True` 且 `self.expected_embedder_fingerprint` 非空时：
   - 若 `fingerprint != self.expected_embedder_fingerprint`：清除可用性缓存并**不发任何 HTTP 请求**直接返回 `Availability.missing("embedder_mismatch")`；
5. 指纹与维度联合键控的 30 秒 TTL 缓存（`AVAILABILITY_TTL = 30.0`）：
   - 缓存同时记录 `(checked_at, checked_fingerprint, checked_dimension)`；仅当 `self._checked_at is not None`、`self._checked_fingerprint == fingerprint`、`self._checked_dimension == dim` 且 `time.monotonic() - self._checked_at < AVAILABILITY_TTL` 时命中并返回 `Availability.ok()`；
   - 一旦 `embedder` 变更导致 `fingerprint` 或 `dimension` 改变，缓存自动失效并重新校验；
6. 服务端检查（`timeout = min(self.settings.timeout_seconds, 1.0)`）：
   - `GET /`：若 `not server_supported(info.get("version"))` → 清除缓存并返回 `Availability.missing("unsupported_version")`；
   - 若 `not self.verify_embedder_fingerprint`：沿用 `GET /collections/{collection}/exists`，不为 `True` 时返回 `Availability.missing("no_collection")`；
   - 若 `self.verify_embedder_fingerprint` 为 `True`：
     1. `GET /collections/{collection}`（`allow_missing=True`）：返回 `None` → `Availability.missing("no_collection")`；
     2. 校验集合向量维度 `size == dimension_of(self.embedder)`：不等（或缺失）→ `Availability.missing("embedder_mismatch")`；
     3. 执行 `must_not` scroll（`POST /collections/{collection}/points/scroll`）：
        ```json
        {
          "limit": 1,
          "filter": {
            "must": [{"key": "vault", "match": {"value": "<vault_key>"}}],
            "must_not": [{"key": "embedder", "match": {"value": "<fingerprint>"}}]
          },
          "with_payload": false,
          "with_vector": false
        }
        ```
        - 若响应非法 → `Availability.missing("bad_response")`；
        - 若 `points` 非空（存在本 vault 但 `embedder != fingerprint` 的点）→ `Availability.missing("embedder_mismatch")`；
        - 若 `points` 为空（包括空集合或本 vault 0 条记录）→ 允许通过；
   - 以上任一步抛 `QdrantError(code)` 时清除缓存并返回 `Availability.missing(exc.code)`（覆盖 `timeout` / `unreachable` / `unauthorized` / `redirect_refused` / `bad_response` / `response_too_large`）；
7. 全部通过后记录 `(self._checked_at = time.monotonic(), self._checked_fingerprint = fingerprint, self._checked_dimension = dim)` 并返回 `Availability.ok()`。

### 3.4 `QdrantProvider.search()` 降级码、预算扣除与响应防污染

1. 基础参数校验：`query` 校验（非字符串或长度 > 512 抛 `ValueError`）；`cap = min(int(limit), budget.max_candidates)`，若 `cap < 1` 或 `not query.strip()` 直接返回 `[]`（保持已有 `projection_version`）。
2. 若 `self.embedder is None` → 清空 `projection_version = ""` 并抛出 `ProviderUnavailable("no_embedder", code="no_embedder")`。
3. 校验 `expected_dim = dimension_of(self.embedder)` 与 `fingerprint = self.embedder_fingerprint()`（若抛 `EmbedderError`，清除可用性缓存、清空 `projection_version = ""` 并抛出 `ProviderUnavailable(exc.code, code=exc.code)`），随后同步 `self.projection_version = f"qdrant-{fingerprint}"`。
4. 若 `self.verify_embedder_fingerprint` 为 `True` 且 `self.expected_embedder_fingerprint` 非空且 `fingerprint != self.expected_embedder_fingerprint`：
   - 清除可用性缓存，抛出 `ProviderUnavailable("embedder_mismatch", code="embedder_mismatch")`。
5. 记录嵌入开始时间 `started = time.monotonic()`，调用嵌入器并捕获错误：
   - `EmbedderError as exc` → `ProviderUnavailable(exc.code, code=exc.code)`（覆盖 `embedding_rejected`、`embedding_refused`、`embedding_unreachable`、`embedding_bad_response`、`embedding_response_too_large`、`bad_dimension`）；
   - `TimeoutError`（注入 embedder 抛出）→ `ProviderUnavailable("embedding_timeout", code="embedding_timeout")`；
   - `(RuntimeError, OSError)`（注入 embedder 抛出）→ `ProviderUnavailable("embedding_unreachable", code="embedding_unreachable")`；
   - 向量长度 `!= dimension_of(self.embedder)` → `ProviderUnavailable("embedding_bad_response", code="embedding_bad_response")`。
6. HTTP 超时预算计算：
   - 当 `self.verify_embedder_fingerprint` 为 `True` 时，从总预算扣除嵌入已耗时：`remaining = min(self.settings.timeout_seconds, float(budget.timeout_seconds)) - (time.monotonic() - started)`；若 `remaining <= 0`，清除可用性缓存并在**发起 Qdrant HTTP 调用前**直接抛出 `ProviderUnavailable("timeout", code="timeout")`；否则以 `timeout=remaining` 调用 Qdrant。
   - 当 `self.verify_embedder_fingerprint` 为 `False` 时，保持 `timeout = min(self.settings.timeout_seconds, max(0.1, float(budget.timeout_seconds)))`。
7. Qdrant 调用 `POST /collections/{collection}/points/query` 若抛出 `QdrantError as exc`：
   - 清除可用性缓存，抛出 `ProviderUnavailable(exc.code, code=exc.code)`（覆盖 `timeout`、`unreachable`、`unauthorized`、`redirect_refused`、`bad_response`、`response_too_large` 等）。
8. 响应点校验：
   - 若返回 `payload` 属于当前 vault（`payload.get("vault") == self.vault_key`）但 `payload.get("embedder") != fingerprint`：
     - 当 `self.verify_embedder_fingerprint` 为 `True` 时：清除可用性缓存并**立即抛出** `ProviderUnavailable("embedder_mismatch", code="embedder_mismatch")`，绝不静默丢弃或返回陈旧/空结果；
     - 当 `self.verify_embedder_fingerprint` 为 `False` 时：维持旧契约，仅忽略该点。
   - 其余非当前 vault、非当前 tenant、非法 `memory_id` 或非法分值的点按既有规则过滤，不触发 `embedder_mismatch`。

### 3.5 `FakeQdrant` 测试替身扩展

`memfw_adapter_qdrant.fake.FakeQdrant`：
- `__init__(self, *, api_key: str | None = None, version: str = VERSION, delay_seconds: float = 0.0)`：当 `delay_seconds > 0` 时在处理请求前等待 `delay_seconds` 秒，用于本地回环超时测试。
- `_matches(payload, flt)`：除 `"must"` 外支持 `"must_not"` 条件列表（任意条件满足 `payload.get(key) == wanted` 即不匹配），与 Qdrant v1.20 filter 语义一致。

### 3.6 `RecallKernel` 与 `Runtime.build_recall_kernel`

1. `RecallKernel.__init__(providers, *, resolvers, timer=None, provider_configs=None, inflight=None)`：
   - `provider_configs`: 若给出则验证所有键均属于 `providers`（否则 `ValueError("config for unknown provider(s)")`）。
   - `_delegate` 为每个要执行的 provider 构造 `Coordinator` 配置：若 `provider_configs` 中存在该名，保留其 `weight`、`lexical`、`overfetch`、`max_inflight`、`budget.max_candidates`，并将超时设为 `min(config.budget.timeout_seconds, float(boundary.timeout_seconds))`；若未配置则使用 `ProviderConfig(budget=RecallBudget(timeout_seconds=float(boundary.timeout_seconds)))`。
   - 若传入 `inflight`，传递给 `Coordinator(..., inflight=self.inflight)`，跨多次 `RecallKernel.search` 共享并发槽位，阻塞调用未释放前重叠请求快速降级为 `SourceScope(status="busy", reason="busy")`。
   - `_from_report` 保持 `SourceScope.status == report.status` 与 `SourceScope.reason == ("" if report.status == "ok" else (report.reason or report.status))`，完整透传 `"embedder_mismatch"`、`"timeout"`、`"unreachable"`、`"busy"` 等固定原因码。
2. `Runtime.build_recall_kernel(repository=None, *, source="", include_history=False, scope="", include_builtin=True, timer=None) -> RecallKernel`：
   - opt-in 工厂方法：复用 `self.open_repository()`（当 `repository is None`）、`_two_stage_providers`（当 `include_builtin=True`）、`self.recall_adapters(...)`（将 `adapter.weight` 与 `adapter.timeout_seconds or self.provider_timeout` 填入 `provider_configs`）、`default_resolvers(...)`（含 `recall_wiring` 与 `_notes_schemes`）以及 `self.recall_inflight`，返回组装好的 `RecallKernel`。
   - `Runtime.search` 与 `Runtime.recall` 保持既有实现不变。

### 3.7 `retrieval_health` 集成（`embedder_mismatch:<name>`）

1. `memfw.retrieval.health.REASON_CODES` 新增：
   - `"embedder_mismatch:<name>": Reason("yes", "source <name> has an embedder fingerprint mismatch")`
2. 同步更新唯一码表衍生文件与文档，保证既有契约测试全通过：
   - `docs/retrieval-health-codes.json`（由 `python -m memfw.retrieval.health` 生成）；
   - `docs/retrieval-health.md` 与 `docs/retrieval-health.zh-CN.md` 表格；
   - `memfw.retrieval.health` 本身保持**仅导入 Python 标准库**。
3. 发出规则：
   - `from_recall` 的 `_provider_reasons` 当 `degraded[name]` 为 `"unavailable:embedder_mismatch"`（或以 `unavailable:` 开头且细节为 `embedder_mismatch`）时，同时发出 `source_unavailable:<label>` 与 `embedder_mismatch:<label>`；
   - `health_for_outcome(outcome)` 读取 `outcome.scope` 中非 `ok` 行的 `reason`：当 `row.status == "unavailable"` 且 `getattr(row, "reason", "") == "embedder_mismatch"`（或透传 `f"{row.status}:{row.reason}"`）时，同样发出 `source_unavailable:<label>` 与 `embedder_mismatch:<label>`；
   - 有命中时 `mode == "degraded"`（`confidence == "medium"`），0 命中时 `mode == "empty"` 且带 `"empty_degraded"`（`from_recall(..., fail_closed=True, result_count=0)` 带 `"all_sources_failed"`）；
   - `check_reason("embedder_mismatch:qdrant") == "embedder_mismatch:qdrant"`，且 `affects_mode("embedder_mismatch:qdrant") == "yes"`。

---

## 4. `projection_version` 生命周期契约

1. **`QdrantProvider.projection_version`**：
   - `__init__` 阶段即主动初始化：若 `self.embedder is not None` 且可计算合法指纹，则设为 `f"qdrant-{fingerprint}"`；否则为 `""`。
   - `available()` 与 `search()` 开始时均同步刷新 `self.projection_version`（即使 `cap < 1` 或空查询早退，`projection_version` 仍保持非空 `f"qdrant-{fingerprint}"`）。
2. **`SourceScope.projection_version`**：
   - 在 `SourceScope` 末尾追加第 7 个字段 `projection_version: str = ""`，保持 5 参（`SourceScope(source, status, reason, candidate_count, elapsed_ms)`）与 6 参（再加 `hit_count`）位置调用向后兼容。
   - `RecallKernel.search` 从 `Coordinator` 结果的 `result.labels.projection_versions.get(name, "")` 写入 `status == "ok"` 行的 `projection_version`（非 `ok` 行保持 `""`）。
3. **`RecallOutcome.projection_versions`**：
   - `RecallOutcome` 提供 `@property def projection_versions(self) -> dict[str, str]`：返回 `{row.source: row.projection_version for row in self.scope if row.status == "ok" and row.projection_version}`。
   - `memfw.recall.escalate.search_with_escalation`（含 `_fuse` 与 `_unsent`）通过保留每个 `SourceScope` 行的 `projection_version`，自动跨升级步骤完整保留 `outcome.projection_versions`。

---

## 5. 嵌入指纹设计文档与代码现状差异（Design vs Code Delta）

1. **文档规范 vs 现状**：
   - `memfw-data-architecture-v1.md` §5.3 规定统一 5 字段公式：`sha256(model|version|dimension|query_instr|doc_instr)`（64 位小写十六进制）。
   - 当前线上/测试代码（`HttpEmbeddingProvider.fingerprint` 与 `EnvEmbedder.fingerprint` 默认路径）使用 4 字段 16 位十六进制前缀：`sha256(f"{model}\|{dimension}\|{q}\|{d}")[:16]`。
2. **本契约的过渡与并行导出**：
   - 在 `memfw_adapter_qdrant.embed` 提供并由 `memfw_adapter_qdrant` 顶层重导出：
     - `unified_embedder_fingerprint(model: str, version: str, dimension: int, query_instruction: str = "", document_instruction: str = "") -> str`：严格按 `sha256(f"{model}\|{version}\|{dimension}\|{query_instruction}\|{document_instruction}".encode("utf-8")).hexdigest()` 返回 64 位小写十六进制；
     - `check_embedder_fingerprint(actual: str, expected: str) -> str | None`：当且仅当两者均为非空字符串且相等时返回 `None`，任一为空或不等均返回 `"embedder_mismatch"`。
   - `EnvEmbedder(..., model_version: str = "")` 与 `embedder_from_env(..., model_version: str | None = None)`（读取环境变量 `MEMFW_EMBEDDING_VERSION`）以及 `Settings` / `factory` 的 `"embedder_version"` 选项（选项优先于环境变量）：
     - 当版本为空（默认）时：`EnvEmbedder.fingerprint` 保持 4 字段 16 位算法，与 `HttpEmbeddingProvider.fingerprint` 精确相等；
     - 当版本非空时：`EnvEmbedder.fingerprint` 纳入 `model_version`（`sha256(f"{model}\|{model_version}\|{dimension}\|\|")[:16]`），与无版本默认指纹区分；`QdrantProvider.embedder_fingerprint()` 在注入嵌入器未自带该 `model_version`（即 `getattr(embedder, "model_version", "") != self.embedder_version`）时亦纳入 `self.embedder_version` 计算（不修改注入对象）。
   - **0.8.0 迁移预留**：默认 4 字段 16 hex 指纹与 `HttpEmbeddingProvider` 对等行为保持不变，直到 0.8.0 计划中的一次性重嵌入迁移窗口再切换默认值。

---

## 6. 配对对比契约与包独立性（Paired Comparison & Package Independence）

1. **包边界与离线依赖**：
   - 无需安装或下载 `qdrant-client`（不触发 `<!-- INBOX:HOLD -->`）。
   - `src/memfw/**/*.py` 任何源码（含注释与 docstring）**严禁**出现 `memfw_adapter_qdrant` 字面量，以保证内核与适配器解耦架构测试通过。
   - `memfw-adapter-qdrant` 仅依赖标准库、`PyYAML==6.0.3` 与 `memfw-ports==0.4.0`（或 `memfw.ports.*`），包版本保持 `0.1.3`。
2. **`compare_sparse_hybrid` 扩展契约**：
   - 签名：`compare_sparse_hybrid(docs, queries, *, limit=5, qdrant_provider=None, qdrant_timeout_seconds=2.0, tenant="") -> dict[str, object]`。
   - 默认路径（`qdrant_provider is None`）：行为与返回字典键完全不变（`"qdrant_used": False, "qdrant_reason": "client_missing"`），保留 `bm25s.retrieve` 原始返回列表。
   - Opt-in 路径（传入 duck-typed `RecallProvider` 实例 `qdrant_provider`）：
     - 先检查 `qdrant_provider.available()`；若不可用则不报错，回退至进程内 `_dense` 对照分支与**未过滤的原始 `bm25s` 列表**（使 `bm25s_hits`、`hybrid_hits`、`n11..n00`、`effect`、`ci_low`、`ci_high`、`decision` 与 `qdrant_provider=None` 对照臂完全一致），同时设置 `"qdrant_used": False, "qdrant_reason": <fixed_code>, "qdrant_hits": 0, "qdrant_p50_ms": 0.0, "qdrant_projection_version": ""`。
     - 可用时，对每个 query 使用原文 `item.text`（不走 `plan_note_query` 分词）调用 `qdrant_provider.search(item.text, limit=limit, budget=RecallBudget(timeout_seconds=qdrant_timeout_seconds), tenant=tenant, as_of=None)`；bm25s 分支仍保持 `plan_note_query`。
     - 用客户端等权 RRF（`_rrf_ids([sparse_ids, qdrant_ids], k=60, limit=limit)`）融合双路候选；当且仅当全部查询均通过 Qdrant 完成（`qdrant_used=True`）时，仅保留 `bm25s` 得分 `> 0.0` 的真实命中参与 `bm25s_hits` 与双路 RRF，避免未命中填充的零分条目污染配对比较或 RRF 并列打破。
     - 返回全部既有字段，并附带 `"qdrant_used": True, "qdrant_reason": "", "qdrant_hits": <int>, "qdrant_p50_ms": <float>, "qdrant_projection_version": str(getattr(qdrant_provider, "projection_version", "") or "")`。
     - 若查询过程中 `qdrant_provider.search` 抛出 `ProviderUnavailable` 或其他异常，干净提取固定原因码（`getattr(exc, "code", None)` 或合法短码，否则 `"unavailable"` / `"error"`），安全回退至进程内 `_dense` 与原始 `bm25s` 列表并返回 `"qdrant_used": False, "qdrant_reason": <code>`，绝不崩溃。
