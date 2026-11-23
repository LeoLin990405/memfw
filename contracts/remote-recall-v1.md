# 远程召回适配器契约 v1 (`remote-recall-v1`, M13 / S2b)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约基于 `gemini.md`（rev 26）、`fleet-memory-replacement-plan-20261122.md`（S2b 与 Tier B 规则）、`memfw-data-architecture-v1.md`（§5.3 与 §5.6）、`local-config-v1.md`、`fleet-parity-v1.md`（§4 与 §5 Group D）及 `qdrant-recall-v1.md`，规范 **Tier B「本地算、远程取」远程 `RecallProvider` 适配器包 `memfw-adapter-remote`** 的包边界、传输安全与长连接隔离、禁用集合与隐私闸门、本地查询嵌入与远程模型/版本/权威头校验、三类后端线格式及 `retrieval_health` 映射。

> **显式脱敏与隔离边界**：
> 1. 本契约及公开仓库测试、样例中**严禁**出现真实主机名、真实 tailnet 节点名、真实服务器 IP、个人主目录或卷路径、真实笔记标题或任何密钥原文；仅允许 RFC 2606 保留域名（如 `memfw-remote.example.ts.net`、`remote.example`）、回环地址（`127.0.0.1`、`[::1]`）、RFC 5737 文档网段（`192.0.2.0/24`）及合成 Tailscale 示例地址（`100.64.0.10`、`fd7a:115c:a1e0::1`）。
> 2. 所有测试只使用本机合成数据与回环假服务或本地可执行替身；严禁在契约或测试中连接任何真实远端服务器或读取真实个人 vault。

---

## 1. 架构与包边界（`memfw-adapter-remote`）

### 1.1 包布局与依赖约束

- 分发包路径：`packages/adapters/memfw-adapter-remote`
- Python 包名：`memfw_adapter_remote`
- 版本：`0.1.0`（Requires Python `>=3.11`）
- 声明依赖：仅 `memfw-ports==0.4.0` 与 `PyYAML==6.0.3`；所有传输（HTTP/1.1 持久连接、HTTPS/TLS、SSH 子进程与进程组控制）全部使用 Python 标准库实现，**不引入** `requests`、`urllib3`、`httpx`、`paramiko` 等第三方网络包。
- `memfw_adapter_remote/*.py` 源码的 AST 导入限制：只允许导入 Python 标准库、`yaml`（PyYAML）、包内模块 `memfw_adapter_remote.*`，以及 L0 端口模块 `memfw.ports.*` / `memfw_ports.*`（经 `_ports.py` 桥接）。严禁导入 `memfw.core`、`memfw.recall`、`memfw.runtime`、`memfw.mcp` 或 `scripts/`。

### 1.2 顶层导出契约

`memfw_adapter_remote` 顶层必须导出：

- `factory(settings: Mapping[str, Any] | None = None) -> RemoteRecallProvider`
- `SPEC: AdapterSpec`（`name="remote"`，`kind="recall"`，`factory=factory`，`requires=()`，`version="0.1.0"`）
- `RemoteRecallProvider`
- `Settings`
- `EmbedderIdentity`
- `check_endpoint`
- `is_forbidden_collection`
- `is_loopback_host`
- `is_tailscale_host`
- `unified_embedder_fingerprint`
- `extract_local_embedder_identity`
- `check_remote_embedder_identity`

### 1.3 接入缝与默认关闭保证

1. **入口注册**：
   - `vault.yaml` 的 `runtime.recall.adapters` 通过 `factory: "memfw_adapter_remote:factory"` 接入（支持运行时注入 `vault` 与 `embedder`）；
   - `pyproject.toml` 注册 entry point `[project.entry-points."memfw.adapters"]` -> `remote = "memfw_adapter_remote:SPEC"`，配合 `AdapterRegistry`（未在 `AdaptersConfig.enabled` 启用前保持 `disabled`，不导入实现）。
2. **默认逐字节不变**：
   - `src/memfw/**/*.py`（含注释与 docstring）**严禁**出现字面量 `memfw_adapter_remote`；
   - 未配置 `runtime.recall.adapters` 或未启用 `remote` 时，既有 `Runtime.search`、`Runtime.recall` 与默认 `RecallKernel` 行为必须**逐字节不变**。

---

## 2. 传输协议、代理隔离与连接复用

### 2.1 三种传输模式

| `transport` | 适用场景 | 强制端点与安全规则 |
|---|---|---|
| `ssh-tunnel` | 经本地 SSH 端口转发访问 `memfw-http` 或 `qmd-http` | `scheme` 必须为 `http` 或 `https`；主机**必须**满足 `is_loopback_host(host) == True`（即使 `allow_remote=True` 也不允许非回环地址）。使用基于 `http.client.HTTPConnection`（或回环 `HTTPSConnection`）的 HTTP/1.1 持久长连接复用单个 TCP socket，不在正常调用之间主动关闭连接（`connections_opened` 跨多次 `available()` + `search()` 保持复用，仅在连接断开、错误或显式 `close()` 时重建）。 |
| `https` | 直连 Tailscale HTTPS 服务或显式 `allow_remote=True` 的远端服务 | `scheme` **必须**为 `https`（严禁明文 `http://`）。非回环主机**强制** `tls_verify=True`（任何非回环端点设置 `tls_verify=False` 在构造/校验阶段即拒绝）；允许通过 `ca_file` 指定私有/自签名 CA PEM 证书路径以执行真实 TLS 校验。非回环主机**必须**满足 `is_tailscale_host(host) == True`，除非显式设置 `allow_remote=True`。使用基于 `http.client.HTTPSConnection` 的持久 HTTPS/1.1 keep-alive 长连接。 |
| `ssh-stdin-json` | 通过 SSH 子进程执行远端只读 JSON 查询 | **绝不**将查询文本、租户或令牌放入命令行 `argv`；请求载荷仅通过 UTF-8 JSON 写入 `stdin` 并关闭写端。必须剥离全部 8 个代理环境变量（大小写：`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`FTP_PROXY`、`http_proxy`、`https_proxy`、`all_proxy`、`ftp_proxy`）。必须以 `shell=False`、`close_fds=True`、`start_new_session=True` 启动独立会话；超时或 stdout 超限（4 MiB）时通过进程组杀除（先 `SIGTERM`，短暂等待未退出则 `SIGKILL` 并 `wait` 回收），确保**零孤儿进程（0 leaked PIDs）**。禁止将 `sh`、`bash`、`zsh` 等通用 shell 作为 `ssh_binary`。 |

### 2.2 `qmd-http` 的强制隧道约束

`backend="qmd-http"` 对接 `qmd mcp --http`：QMD 的 MCP HTTP 服务端无内置认证且仅绑定本机回环地址，因此：
- **必须**使用 `transport="ssh-tunnel"` 且 `endpoint` 满足 `is_loopback_host(host) == True`；
- 传入 `transport="https"` 或任意非回环 `endpoint`（即便设置 `allow_remote=True`）必须在配置/工厂阶段直接拒绝（`ValueError`）。

### 2.3 字面主机判定规则（绝不触发 DNS 解析）

1. **`is_loopback_host(host: str | None) -> bool`**：
   - 仅检查字面值（去掉首尾空白、方括号 `[...]`、末尾 `.` 与 IPv6 zone id `%...`）：
     - `"localhost"`（不区分大小写）；
     - 规范 IPv4 回环网段 `127.0.0.0/8`（通过 `ipaddress.ip_address` 解析）；
     - IPv6 `::1` 与 IPv4 映射地址 `::ffff:127.0.0.0/8`。
   - **明确拒绝**非规范 IPv4 字面量（如 `127.1`、`2130706433`、`0x7f.0.0.1`、`0177.0.0.1`）及一切域名/外网 IP。
2. **`is_tailscale_host(host: str | None) -> bool`**：
   - 仅检查字面值（同样不解析 DNS）：
     - 合法 MagicDNS 域名 `*.ts.net`（至少包含一个合法非空主标签，不接受裸 `ts.net` 或 `.ts.net`）；
     - Tailscale IPv4 CGNAT 网段 `100.64.0.0/10`（含其 IPv4-mapped IPv6 形式）；
     - Tailscale IPv6 ULA 网段 `fd7a:115c:a1e0::/48`。

### 2.4 所有 HTTP 传输的通用硬边界

1. **完全绕过环境代理**：HTTP/HTTPS 客户端直接构建在 `http.client.HTTPConnection` / `http.client.HTTPSConnection` 上（不使用 `urllib.request` 默认代理链），对回环、`*.ts.net` / Tailscale IP 及显式 `allow_remote` 直连端点一律**不读取也不走**任何 `HTTP(S)_PROXY` / `ALL_PROXY` / `FTP_PROXY`。
2. **拒绝 3xx 重定向**：收到任意 `300..399` 状态码立即关闭连接并报错 `redirect_refused`（映射为 `ProviderUnavailable("redirect_refused", code="redirect_refused")`），绝不自动跟随，防止 `X-Memfw-Token` 凭据泄露至跳转目标。
3. **响应体 4 MiB 上限**：`MAX_RESPONSE_BYTES = 4 * 1024 * 1024`（`4,194,304` 字节）。先检查声明的 `Content-Length`，并在分块读取（含 `Transfer-Encoding: chunked`）过程中实时累加字节数；一旦超过 4 MiB 立即关闭 socket 并映射为固定原因码 `response_too_large`。
4. **全链路总墙钟预算（Watchdog）**：每次调用按剩余墙钟预算安装 watchdog 定时器，到期直接对当前活动 socket 调用 `shutdown(socket.SHUT_RDWR)` 并关闭，完整覆盖 TCP 连接、慢速滴流响应头（slow headers）与慢速滴流分块响应体（slow-drip chunked body）；超时后释放锁并映射到 `timeout`，不阻塞后续请求为 `busy`。
5. **禁止内联密钥（`inline_secret_forbidden`）**：
   - 配置映射中若出现 `token`、`api_key`、`password`、`secret`、`auth_token`、`bearer_token` 等内联密钥字段，或 `endpoint` URL 中携带 userinfo（`user:pass@`）或查询参数凭据（`?token=` / `?api_key=` 等），在配置加载阶段即以 `ValueError("inline_secret_forbidden")` 拒绝（报错消息**绝不回显**密钥原文）。
   - 仅允许通过 `token_env` / `api_key_env`（合法环境变量名 `^[A-Z_][A-Z0-9_]{0,63}$`）在运行时从环境变量读取共享令牌。

---

## 3. 禁用集合、隐私闸门与零正文约束

### 3.1 禁止指向的坏记忆集合（Fail-Closed 双重校验）

依据 `fleet-parity-v1.md` §4 与 `fleet-memory-replacement-plan-20261122.md` 2026-11-22 补充约束，远端 QMD/记忆节点上的 `fleet-memory`（金丝雀变更事件）与 `fleet-memory-legacy`（磁盘无文件且曾存隐私风险）为已损坏集合，**严禁**作为召回目标：

1. **`is_forbidden_collection(collection: str | None) -> bool`**：
   - 去除首尾空白、统一小写、将 `\` 规范为 `/`、剥除可选前缀 `qmd://` 与前导 `/` 后，若首段等于 `"fleet-memory"` 或 `"fleet-memory-legacy"`，返回 `True`；
   - 覆盖全部等价与子路径变体：`fleet-memory`、`fleet-memory-legacy`、`FLEET-MEMORY`、`fleet-memory/sub`、`fleet-memory-legacy/docs`、`qmd://fleet-memory/path`、`qmd://fleet-memory-legacy/path` 等。
2. **加载期 Fail-Closed**：`Settings.from_mapping` 与 `factory` 在触发任何网络连接或启动任何子进程**之前**校验 `collection`；命中即抛出 `ValueError("forbidden_collection")`。
3. **响应期防御校验**：绝不信任服务端返回值。若远端响应顶层 `collection` 命中禁用集合，立即抛出 `ProviderUnavailable("forbidden_collection", code="forbidden_collection")`；若单条结果中的 `collection`、`file` 或 `uri` 字段命中禁用集合，或在 `qmd-http` 下属于其他集合/包含 `..`/前导 `/` / `\`，必须在响应解析阶段直接过滤丢弃，**绝不**构造为 `Candidate`。

### 3.2 隐私准入与租户隔离

1. `clearance` 仅允许 `"public"` 与 `"shared"` 的非空子集（默认 `"public,shared"`，对应 `REMOTE_CLEARANCE`）。配置中包含 `"local-private"`（无论大小写或与其他等级混写）在加载期直接拒绝：`ValueError("local_private_off_host_forbidden")`；其他未知等级或空集合同样拒绝。
2. 若远端响应条目附带 `privacy` / `privacy_class` / `sensitivity` 元数据，解析阶段必须复核：任何标记为 `"local-private"`、`"private"`、`"unknown"` 或不在已配置 `clearance` 内的条目立即丢弃。
3. 若远端响应条目附带 `tenant` 字段，必须严格等于本次 `search(..., tenant=...)` 的 `tenant`（空串仅匹配空串），跨租户条目一律丢弃。
4. **零正文与零秘密泄露**：`Candidate` 只保留引用（`memory_id` 或合法 `path`）、有限数值 `score`、`rank` 及白名单内的非正文 `extra` 标量（`why`、`score_raw`、`rank_raw`、`kind` 等）；严禁将远端返回的 `summary`、`snippet`、`body`、`content`、`title` 或任何认证令牌放入 `Candidate`、日志或异常消息。

---

## 4. Tier B 本地查询嵌入、模型版本核对与 `authority_head`

### 4.1 Tier B 本地嵌入规则

1. **查询向量只在本地计算**：当 `tier="B"` 时，配置或运行时注入的 `embedder`（以及 `MEMFW_EMBEDDING_URL`）**必须**为进程内本地模型或指向字面回环地址（`is_loopback_host`）的服务；若检测到非回环远端嵌入端点，配置阶段立即以 `ValueError("tier_b_local_embedder_required")` 拒绝。
2. 向量库与索引本体留在远端服务器；本地只计算单个查询向量并校验身份一致性，不在本地复制远端全量向量索引。

### 4.2 统一 5 字段嵌入指纹与身份提取

采用 `memfw-data-architecture-v1.md` §5.3 定义的统一 5 字段 SHA-256 指纹公式：

```python
unified_embedder_fingerprint(
    model: str,
    version: str,
    dimension: int,
    query_instruction: str = "",
    document_instruction: str = "",
) -> str:
    marker = f"{model}|{version}|{dimension}|{query_instruction}|{document_instruction}"
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()  # 64 位小写十六进制
```

- `extract_local_embedder_identity(embedder, *, model_name="", model_version="", dimension=None, query_instruction="", document_instruction="") -> EmbedderIdentity`：
  - 从配置覆盖项或 `embedder` 实例属性提取 `model`（`model` / `model_name`，回退 `fingerprint` 或类名）、`version`（`model_version` / `version`）、`dimension`（正整数 `1..65536`，非 `bool`）、`query_instruction` 与 `document_instruction`；若显式配置项与 `embedder` 自带属性冲突，直接 fail closed 抛出 `ValueError`；
  - 计算 64 位小写十六进制 `fingerprint = unified_embedder_fingerprint(...)`。
- `check_remote_embedder_identity(local: EmbedderIdentity, remote: Mapping[str, Any] | None) -> str | None`：
  - 全部通过返回 `None`，任一项缺失、类型非法或不一致返回 `"embedder_mismatch"`：
    1. `remote` 必须为非空映射；
    2. 模型名：`remote.get("model")` 或 `remote.get("name")` 必须为非空字符串且等于 `local.model`（两者同现时必须彼此相等）；
    3. 模型版本：`remote.get("version")`（或 `remote.get("model_version")`）必须等于 `local.version`（`local.version` 非空时远端必填且相等；`local.version` 为空时远端不可携带不同的非空版本号）；
    4. 向量维度：`remote.get("dimension")` 必须为非布尔整数且等于 `local.dimension`；
    5. 统一指纹：`remote.get("fingerprint")` 必须为非空字符串且严格等于 `local.fingerprint`（64 位小写 hex）。

### 4.3 `verify_embedder` 激活条件、不一致拒绝与 `fallback_to_tier_c`

- `verify_embedder` 默认解析规则：
  - 若配置显式传入布尔值 `verify_embedder`，按其值生效；
  - 若省略（`None`），只要 `tier == "B"` **且**（存在本地 `embedder` 或配置了非空 `model_name` / `model_version`），默认自动开启 `verify_embedder=True`；否则（如未传嵌入器的纯词法 FTS）为 `False`。
- 当 `verify_embedder=True` 时，**每次** `available()`（受 TTL 缓存保护，缓存键为 `(fingerprint, dimension, authority_head)`）与 **每次** `search()`（检查响应体中的 `embedder` 字段）都必须调用 `check_remote_embedder_identity` 核对远端元数据：
  - 若远端未返回 `embedder` 元数据，或模型名/版本/维度/指纹任一项不一致：
    1. 立即失效可用性缓存（`invalidate_availability_cache()`），**绝不**返回错误模型计算的近邻结果；
    2. 默认（`fallback_to_tier_c=False`）：`available()` 返回 `Availability.missing("embedder_mismatch")`，`search()` 抛出 `ProviderUnavailable("embedder_mismatch", code="embedder_mismatch")`；
    3. 若 `fallback_to_tier_c=True`：记录 `provider.fallback_tier = "C"`，`available()` 返回 `Availability.missing("semantic_unavailable")`，`search()` 抛出 `ProviderUnavailable("semantic_unavailable", code="semantic_unavailable")`（供协调器安全回退至词法/本地 C 档来源）。

### 4.4 与现有 `scripts/memfw_readonly_service.py` 的代码现状差异

> **设计 vs 代码现状差异记录**：
> 1. 仓库当前基线中的 `scripts/memfw_readonly_service.py`（`memfw-http/2` 与 `memfw-http/3`）仅实现了 `mode="fts"` 词法检索，**尚未**在 `/health` 或 `/search` 中暴露 `embedder`、`authority_head`、`projection_version` 字段，也**尚未**接受 `query_vector` 参数（非 `"fts"` 模式会返回 `400 mode is not available`）。
> 2. 为同时支持当前只读 HTTP 服务与 Tier B 远程语义扩展，本契约定义 `memfw-http/3` Tier B 可选扩展字段（`embedder`、`query_vector`、`authority_head`、`projection_version`）；当面向现有纯 FTS `memfw_readonly_service.py` 时，通过设置 `verify_embedder=False`（或无 `embedder` 的纯词法配置）即可保持完全向后兼容，此时 `provider.lexical = True`，不发送 `query_vector` 且不强制校验 `embedder`。

### 4.5 `authority_head`、`projection_version` 与嵌入预算扣除

1. **`expected_authority_head` 校验**：当配置设置了非空 `expected_authority_head` 时，若远端 `/health` 或 `/search` 响应缺失 `authority_head` 或返回值与期望不一致，立即失效可用性缓存并输出/抛出 `authority_stale`（`Availability.missing("authority_stale")` / `ProviderUnavailable("authority_stale", code="authority_stale")`）。
2. **`projection_version` 传播**：
   - 构造或校验通过后按远端返回的合法 `projection_version`（需匹配 `^[A-Za-z0-9._:+-]{1,64}$`），或回退为 `f"remote-{fingerprint[:16]}"`（无指纹且未返回版本时为空串）更新 `self.projection_version`；
   - 通过 `RecallKernel` 自动写入 `SourceScope.projection_version` 并汇总进 `RecallOutcome.projection_versions`（跨升级检索 `search_with_escalation` 保持不丢失）。
3. **查询嵌入耗时扣减**：在 `search()` 开始本地 `embedder.embed([query], role="query")` 前记录 `started = time.monotonic()`；嵌入完成后计算剩余总预算 `remaining = min(settings.timeout_seconds, float(budget.timeout_seconds)) - (time.monotonic() - started)`。若 `remaining <= 0`，立即失效缓存并**在发出任何网络请求或子进程前**直接抛出 `ProviderUnavailable("timeout", code="timeout")`。

---

## 5. 请求/响应线格式与 `retrieval_health` 原因码映射

### 5.1 `memfw-http/3`（含 Tier B 可选扩展）

- 请求头：
  - `MemFW-Contract: memfw-http/3`
  - `Accept: application/json`
  - `Content-Type: application/json`（`POST` 请求）
  - `X-Memfw-Token: <token>`（仅当配置 `token_env`/`api_key_env` 且对应环境变量非空时发送；禁止在重定向后重放）
- `GET /health` 响应（`200`）：
  ```json
  {
    "ok": true,
    "service": "memfw",
    "contract": "memfw-http/3",
    "index_present": true,
    "related_index_present": false,
    "contracts": ["memfw-http/2", "memfw-http/3"],
    "modes": ["fts", "semantic"],
    "endpoints": ["/health", "/search"],
    "embedder": {
      "model": "nomic-embed-text",
      "version": "1.5",
      "dimension": 768,
      "fingerprint": "<64-hex>"
    },
    "authority_head": "<sha256-or-tag>",
    "projection_version": "remote-v1"
  }
  ```
  （`verify_embedder=False` 的纯词法服务允许省略 `embedder`、`authority_head`、`projection_version`。）
- `POST /search` 请求体：
  - Tier B 语义模式（`verify_embedder=True` 或存在本地 `embedder`）：
    ```json
    {
      "query": "homelab backup",
      "limit": 10,
      "tenant": "",
      "mode": "semantic",
      "embedder": {
        "model": "nomic-embed-text",
        "version": "1.5",
        "dimension": 768,
        "fingerprint": "<64-hex>"
      },
      "query_vector": [0.1, 0.2]
    }
    ```
    （`as_of` 非空时附带 ISO-8601 字符串 `"as_of"`；`collection` 非空时附带 `"collection"`。）
  - 纯词法 FTS 模式（`verify_embedder=False` 且无本地 `embedder`）：发送 `"mode": "fts"`，不附带 `query_vector` 与 `embedder`。
- `POST /search` 成功响应（`200`）：
  ```json
  {
    "contract": "memfw-http/3",
    "mode": "semantic",
    "degraded": false,
    "errors": [],
    "embedder": {
      "model": "nomic-embed-text",
      "version": "1.5",
      "dimension": 768,
      "fingerprint": "<64-hex>"
    },
    "authority_head": "<sha256-or-tag>",
    "projection_version": "remote-v1",
    "results": [
      {
        "id": "m-backup",
        "score": 0.91,
        "raw_score": 0.91,
        "tenant": "",
        "privacy": "public"
      }
    ]
  }
  ```
  - HTTP `401`/`403` -> `unauthorized`；`429` -> `rate_limited`；`5xx` -> `upstream_error`；`3xx` -> `redirect_refused`；响应超 4 MiB -> `response_too_large`；超时 -> `timeout`；连接/协议错误 -> `unreachable`；无效 JSON -> `bad_response`。

### 5.2 `qmd-http`（MCP Streamable HTTP over `ssh-tunnel`）

- 握手与调用序列：
  1. `POST /mcp` `initialize`（`protocolVersion: "2025-06-18"`，`Accept: application/json, text/event-stream`），保存 `Mcp-Session-Id` 与 `protocolVersion`；
  2. `POST /mcp` `notifications/initialized`（期望 `200`/`202`/`204`）；
  3. `POST /mcp` `tools/call`（`name: "query"`，`arguments: {"searches": [...], "limit": ..., "minScore": ..., "candidateLimit": ..., "collections": [collection], "rerank": false}`）；若服务端返回 `404`（会话过期重启），清理会话并重连重试一次；支持 `application/json` 与 `text/event-stream`（`data:` SSE 帧）两种响应体。
- 当 `verify_embedder=True` 时，从 `structuredContent.embedder`、`result.embedder` 或 `initialize` 的 `serverInfo.embedder` / `embedder` 提取远端嵌入身份并校验；缺失或不一致按 §4.3 处理。
- 对 `structuredContent.results[]` 每行：
  - 先用 `is_forbidden_collection` 校验 `collection` 与 `file`；
  - 严格剥离 `<collection>/` 或 `qmd://<collection>/` 前缀，拒绝异集合、绝对路径、`\` 及 `.` / `..` 路径段；
  - 过滤不匹配 `tenant` 或未获 `clearance` 准入的记录；
  - 若行带合法 `memory_id` 则构造 `Candidate(ref=memory_id, ref_kind="memory_id", ...)`，否则构造 `Candidate(ref=rel_path, ref_kind="path", ...)`，**不保留任何正文/摘要/标题**。

### 5.3 `ssh-stdin-json`

- 标准输入 JSON（UTF-8 单次写入后关闭 `stdin`）：
  ```json
  {
    "op": "search",
    "query": "homelab backup",
    "limit": 10,
    "tenant": "",
    "clearance": ["public", "shared"],
    "collection": "safe-collection",
    "embedder": {"model": "...", "version": "...", "dimension": 16, "fingerprint": "<64-hex>"},
    "query_vector": [0.1, 0.2]
  }
  ```
  （`verify_embedder=False` 且无本地嵌入器时省略 `embedder` 与 `query_vector`。）
- 标准输出 JSON：
  ```json
  {
    "ok": true,
    "embedder": {"model": "...", "version": "...", "dimension": 16, "fingerprint": "<64-hex>"},
    "authority_head": "<head>",
    "projection_version": "remote-ssh-1",
    "results": [
      {"id": "m-backup", "score": 0.88, "tenant": "", "privacy": "public"}
    ]
  }
  ```
- 子进程非零退出且无合法错误码 -> `upstream_error`（或 `unreachable`）；超时 -> 杀除进程组并映射为 `timeout`；stdout 超 4 MiB -> 杀除进程组并映射为 `response_too_large`。

### 5.4 `Coordinator`、`RecallKernel` 与 `retrieval_health` 映射

以下原因码在 `Coordinator` / `RecallKernel` 与 `memfw.retrieval.health`（`from_recall` / `health_for_outcome`）之间严格对齐，无需修改 `src/memfw/**`：

| 适配器故障场景 | `Provider` 输出 (`available()` / `ProviderUnavailable.code`) | `Coordinator` `degraded[name]` / `SourceScope` | `retrieval_health.reasons`（`<name>` 默认 `remote`） |
|---|---|---|---|
| 嵌入模型/版本/维度/指纹不匹配 | `embedder_mismatch` | `unavailable:embedder_mismatch` / `status="unavailable", reason="embedder_mismatch"` | `source_unavailable:<name>` + `embedder_mismatch:<name>` |
| 不匹配且开启 `fallback_to_tier_c=True` | `semantic_unavailable`（并设 `fallback_tier="C"`） | `unavailable:semantic_unavailable` / `status="unavailable", reason="semantic_unavailable"` | `source_unavailable:<name>` |
| 单源内部 HTTP/子进程/预算超时 | `timeout` | `unavailable:timeout` / `status="unavailable", reason="timeout"` | `source_unavailable:<name>` |
| `Coordinator` 墙钟等待超时 | — | `timeout` / `status="timeout", reason="timeout"` | `source_timeout:<name>` + `adapters_timeout` |
| 不可达 / 认证失败 / 5xx 上游错误 / 重定向 / 权威头过期 / 响应超限 | `unreachable` / `unauthorized` / `upstream_error` / `redirect_refused` / `authority_stale` / `response_too_large` | `unavailable:<code>` / `status="unavailable", reason=<code>` | `source_unavailable:<name>` |

> **与 `local-config-v1` 的术语对照说明**：
> - `local-config-v1` 在**静态加载本地配置文件阶段**校验本地查询端与索引端模型声明不一致时使用配置校验码 `embedding_model_mismatch`；
> - 本契约（与 `qdrant-recall-v1` 及 `memfw.retrieval.health.REASON_CODES` 保持一致）在**运行时探测与查询阶段**核对本地嵌入身份与远端服务/集合元数据不一致时使用固定原因码 `embedder_mismatch`（并在 `retrieval_health` 中发射 `embedder_mismatch:<name>` + `source_unavailable:<name>`），在开启 `fallback_to_tier_c=True` 时发射 `semantic_unavailable` 并记录 `fallback_tier="C"`。
