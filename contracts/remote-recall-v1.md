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
- 声明依赖：仅 `memfw-ports==0.4.0` 与 `PyYAML==6.0.3`；所有传输（HTTP/1.1 持久连接、HTTPS/TLS、SSH 子进程与进程组控制）以及回环测试替身（`memfw_adapter_remote.fake` 中的 `FakeMemfwHttp`、`FakeQmdMcp`）全部使用 Python 标准库实现，**不引入** `requests`、`urllib3`、`httpx`、`paramiko` 等第三方网络包。
- `memfw_adapter_remote/*.py` 源码的 AST 导入限制：只允许导入 Python 标准库、`yaml`（PyYAML）、包内模块 `memfw_adapter_remote.*`，以及 L0 端口模块 `memfw.ports.*` / `memfw_ports.*`（经 `_ports.py` 桥接）。严禁导入 `memfw.core`、`memfw.recall`、`memfw.runtime`、`memfw.mcp` 或 `scripts/`。
- 所有包内代码、契约文档及回归测试遵循严格脱敏边界：禁止出现真实主机名、个人主目录路径或密钥原文。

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
| `ssh-stdin-json` | 通过 SSH 子进程执行远端只读 JSON 查询 | **绝不**将查询文本、租户或令牌放入命令行 `argv`；请求载荷仅通过 UTF-8 JSON 写入 `stdin` 并关闭写端。必须剥离全部 8 个代理环境变量（大小写：`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`FTP_PROXY`、`http_proxy`、`https_proxy`、`all_proxy`、`ftp_proxy`）。必须以 `shell=False`、`close_fds=True`、`start_new_session=True` 启动独立会话；超时或 stdout 超限（4 MiB）时通过进程组杀除（先 `SIGTERM`，短暂等待未退出则 `SIGKILL` 并 `wait` 回收），确保**零孤儿进程（0 leaked PIDs）**。`ssh_binary`、`ssh_command` 与 `ssh_args` 必须遵守 §2.5 的安全边界（禁止 shell、内联密钥及转发/命令执行选项）。 |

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
6. **端点路径规范化与拒绝规则（`check_endpoint` / `normalized_endpoint`）**：
   - 除拒绝空白/控制字符、userinfo、`?` 查询参数及 `#` fragment 外，还必须在 `check_endpoint` 与 `normalized_endpoint` 阶段 fail-closed 拒绝包含以下路径形态的端点 URL：
     - 点段路径遍历（含字面 `..` 与百分号编码 `%2e%2e` 及其大小写/多轮解码变体，如 `http://127.0.0.1:8080/a/../b`、`http://127.0.0.1:8080/a/%2e%2e/b`）；
     - 路径参数分号（`;`，如 `http://127.0.0.1:8080/x;token=123`）；
     - 路径空段双斜杠（`//`，如 `http://127.0.0.1:8080/a//b`）。
7. **凭据值与 HTTP 请求头安全编码（不回显密钥）**：
   - **环境变量令牌校验**：从 `token_env` / `api_key_env` 读取的令牌值若包含任何控制字符（ASCII `< 32` 或 `127`，含 `\r`、`\n`、`\x00` 注入）或非 ASCII / 非 `latin-1` 可编码字符，必须在构建请求头前 fail-closed 映射为固定原因码 `unauthorized`（`Availability.missing("unauthorized")` / `ProviderUnavailable("unauthorized", code="unauthorized")`），**绝不**抛出未捕获 `ValueError` / `UnicodeEncodeError`，且**绝不**在 `reason`、异常消息或日志中回显令牌原文。
   - **传输层请求头校验**：`PersistentHttpTransport` 在发送前校验全部请求头名与头值，若任一头值或头名含控制字符、CR/LF 或非 ASCII / 非 `latin-1` 字符，立即拒绝发送并 fail-closed 抛出固定错误码 `RemoteTransportError("bad_request")`（不抛出裸 `ValueError` 且绝不回显头值/密钥原文）。

### 2.5 `ssh_binary`、`ssh_command` 与 `ssh_args` 安全边界

配置加载阶段（`Settings.from_mapping` / `factory`）在启动任何 SSH 子进程前执行以下 fail-closed 校验：
1. **禁止通用 Shell 与空/空白填充可执行名**：对 `ssh_binary` 与 `ssh_command[0]` 先执行首尾空白剥离与路径基名提取（如 `"/bin/bash "` 剥离后基名为 `"bash"`），若为空串/纯空白（`""`）或命中 `FORBIDDEN_SHELLS`（`sh`、`bash`、`zsh`、`dash`、`csh`、`tcsh`、`ksh`、`fish`），直接以 `ValueError("forbidden_ssh_shell")` / `ValueError` 拒绝。
2. **禁止空参数与控制字符**：`ssh_args` 与 `ssh_command` 中的每一项都必须为非空、非纯空白字符串，且不含 `\x00`、`\r`、`\n`；传入 `""` 或纯空白项立即抛出 `ValueError`。
3. **禁止内联密钥参数**：严禁在 `ssh_args` 或 `ssh_command` 中出现内联凭据标志或参数（如 `--token=secret`、`--api-key=...`、`--password=...`、`--secret=...` 及其分写形式），命中即抛出 `ValueError` 且报错**绝不回显**密钥原文。
4. **禁止端口转发与命令执行选项**：严禁出现以下 SSH 转发、代理或本地命令执行标志（含粘连、分写、等号与大小写变体），命中即抛出 `ValueError`：
   - `-W`、`-L`、`-R`、`-D`（例如 `-W`、`-L 8080:127.0.0.1:80`、`-L8080:...`）；
   - `-o ProxyCommand=...`、`-o LocalCommand=...`（包括 `["-o", "LocalCommand=id"]` 与 `["-o", "ProxyCommand=sh"]` 等分项写法及任意大小写）。

---

## 3. 禁用集合、隐私闸门与零正文约束

### 3.1 禁止指向的坏记忆集合（Fail-Closed 双重校验）

依据 `fleet-parity-v1.md` §4 与 `fleet-memory-replacement-plan-20261122.md` 2026-11-22 补充约束，远端 QMD/记忆节点上的 `fleet-memory`（金丝雀变更事件）与 `fleet-memory-legacy`（磁盘无文件且曾存隐私风险）为已损坏集合，**严禁**作为召回目标：

1. **`is_forbidden_collection(collection: str | None) -> bool`**：
   - 必须先执行多轮百分号解码（至多 3 轮或直至收敛，防止 `%2d` 与双重编码 `%252d` 绕过）、去除首尾空白、统一小写、将 `\` 规范为 `/`、剥除 `qmd://` 或 `qmd:` scheme 前缀（以及 scheme 后的可选空白与前导 `/`）、截断 `?query` 与 `#fragment` 后缀、并对路径段执行点段规范化（`.` 与 `..` 折叠，如 `./fleet-memory` 与 `safe/../fleet-memory` 折叠后首段仍暴露 `fleet-memory`；未闭合或穿透根的 `..` 后命中禁用名同样拒绝）；若任一折叠阶段或最终首段等于 `"fleet-memory"` 或 `"fleet-memory-legacy"`，返回 `True`；
   - 覆盖全部等价、编码与路径穿越变体：`fleet-memory`、`fleet-memory-legacy`、`FLEET-MEMORY`、`fleet-memory/sub`、`fleet-memory-legacy/docs`、`./fleet-memory`、`qmd://./fleet-memory`、`qmd:fleet-memory`、`qmd://  fleet-memory`、`fleet%2dmemory`、`fleet%252dmemory`、`fleet-memory?x=1`、`fleet-memory#y`、`safe/../fleet-memory` 等。
2. **加载期 Fail-Closed**：`Settings.from_mapping` 与 `factory` 在触发任何网络连接或启动任何子进程**之前**校验 `collection`；命中即抛出 `ValueError("forbidden_collection")`。
3. **响应期防御校验**：绝不信任服务端返回值。若远端响应顶层 `collection` 命中禁用集合，立即抛出 `ProviderUnavailable("forbidden_collection", code="forbidden_collection")`；若单条结果中的 `collection`、`file`、`uri` 或 `path` 字段命中禁用集合（即使同一行带有看似安全的 `id="m-safe"` 配对 `file="fleet%2dmemory/a.md"`），或在 `qmd-http` 下属于其他集合/包含 `..`/前导 `/` / `\`，必须在响应解析阶段直接过滤丢弃，**绝不**构造为 `Candidate`。

### 3.2 隐私准入与租户隔离

1. `clearance` 仅允许 `"public"` 与 `"shared"` 的非空子集（默认 `"public,shared"`，对应 `REMOTE_CLEARANCE`）。配置中包含 `"local-private"`（无论大小写或与其他等级混写）在加载期直接拒绝：`ValueError("local_private_off_host_forbidden")`；其他未知等级或空集合同样拒绝。
2. 响应条目隐私元数据与 `tags` 复核遵循 §3.3 的全字段最严准入闸门（`privacy`、`privacy_class`、`sensitivity`、`tags`，最严者胜出；空串/纯空白/非字符串 fail-closed）。
3. 响应条目租户隔离遵循 §3.3 的显式 `"tenant"` 键校验（只要存在 `"tenant"` 键，即便值为 `None`，也必须与本次 `search(..., tenant=...)` 严格相等）。

### 3.3 响应行准入（`_row_admitted`）、跨集合过滤与 `ref_kind` 引用提取

1. **全字段隐私闸门（`_row_admitted` Strictest-Wins, Fail-Closed）**：
   - 解析单条响应行时，必须检查行内**所有**出现的隐私元数据字段 `privacy`、`privacy_class` 与 `sensitivity`（严禁仅取第一个非空字段而忽略其余字段）：
     - 若上述任一键存在于行中，其值必须为非空非纯空白字符串（`None`、`"   "` 或非字符串如 `int`/`bool` 一律 fail-closed 丢弃）；
     - 将每个合法值去除首尾空白并转小写，任一值命中 `"local-private"`、`"private"`、`"unknown"` 或未同时通过 `REMOTE_CLEARANCE` 与当前 `clearance`（`admits(clearance, val)`），整行立即丢弃；遵循**最严优先**：例如 `{"privacy": "public", "sensitivity": "private"}` 或 `{"privacy": "public", "privacy_class": "local-private"}` 必须丢弃。
   - 若行内存在 `tags` 键：非字符串列表/序列或含非字符串项一律丢弃；任一标签（去除首尾空白并转小写后）命中 `"local-private"`、`"private"`、`privacy:local-private`、`privacy:private`、`privacy:unknown`、`sensitivity:private` 或非准入 `privacy:*` / `sensitivity:*` 标签，整行立即丢弃。
2. **显式租户匹配（含 `tenant: None`）**：
   - 只要响应行中存在 `"tenant"` 键（`if "tenant" in row`），无论其值为 `None`、非字符串或异租户字符串，都必须满足 `isinstance(row["tenant"], str) and row["tenant"] == tenant`；例如 `{"id": "m4", "tenant": None}` 在 `tenant="alpha"` 或 `tenant=""` 下均必须 fail-closed 丢弃。
3. **跨集合隔离（Cross-Collection Filtering）**：
   - 当配置了非空 `settings.collection` 时，不仅 `qmd-http` 必须检查行内 `collection` 与路径前缀，`memfw-http` 与 `ssh-stdin-json` 在响应解析阶段也必须检查：若响应行携带 `collection` 字段，其值必须为字符串且严格等于 `settings.collection`；异集合（如配置 `alpha-notes` 而行返回 `beta-notes`）或非字符串 `collection` 行一律丢弃。
4. **引用类型提取模式（`ref_kind`）**：
   - `auto`（默认）：优先验证并输出合法 `memory_id`/`id`（`ref_kind="memory_id"`），缺失时回退至安全相对 `path`/`file`（`ref_kind="path"`）；
   - `memory_id`：仅接收合法 `memory_id`/`id` 并构造 `Candidate(..., ref_kind="memory_id")`，丢弃仅有路径而无合法 ID 的行；
   - `path`：仅从安全相对 `path`/`file` 构造 `Candidate(..., ref_kind="path")`，过滤丢弃无合法相对路径的纯 ID 行。

### 3.4 零正文与零秘密泄露不变量

`Candidate` 只保留引用（`memory_id` 或合法 `path`）、有限数值 `score`、`rank` 及白名单内的非正文 `extra` 标量（`why`、`score_raw`、`rank_raw`、`chunk`、`page`、`t`、`lang`、`kind`、`locator`）；严禁将远端返回的 `summary`、`snippet`、`body`、`content`、`title` 或任何认证令牌、`token_env` 环境变量值、HTTP 头原文、SSH 内联参数或嵌入器原始异常消息放入 `Candidate`、`repr()`、日志、`Availability.reason` 或 `ProviderUnavailable`。

---

## 4. Tier B 本地查询嵌入、模型版本核对与 `authority_head`

### 4.1 Tier B 本地嵌入规则

1. **查询向量只在本地计算**：当 `tier="B"` 时，配置或运行时注入的 `embedder`（以及 `MEMFW_EMBEDDING_URL`）**必须**为进程内本地模型或指向字面回环地址（`is_loopback_host`）的服务：
   - 若注入的 `embedder` 未显式标记 `local=True` 且其存在 `endpoint`、`base_url` 或 `url` 属性（不为 `None`），该属性值必须为指向字面回环地址的非空字符串 URL；空串（如 `endpoint=""`）、非字符串（如 `endpoint=123`）或非回环地址一律在 `Settings.from_mapping` 与 `RemoteRecallProvider` 构造阶段以 `ValueError("tier_b_local_embedder_required")` fail-closed 拒绝；
   - 若未设置任何远程端点属性（纯进程内模型）或显式设置 `local=True` 则允许；
   - 当 `tier="C"` 且 `verify_embedder=False` 时，允许配置与构造含远程嵌入器的 `Settings` 与 `RemoteRecallProvider`（不触发本地回环嵌入门禁，亦不计算查询向量）。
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
    1. 立即失效可用性缓存（`invalidate_availability_cache()`），**绝不**返回错误模型计算的近邻结果；在 `qmd-http` 后端中还**必须同步清理当前 MCP 会话状态**（重置会话 ID、初始化标志与缓存的远端嵌入元数据），确保下一次 `available()` 发出真实的 HTTP `initialize` 探测而非复用陈旧会话返回假健康；
    2. 默认（`fallback_to_tier_c=False`）：`available()` 返回 `Availability.missing("embedder_mismatch")`，`search()` 抛出 `ProviderUnavailable("embedder_mismatch", code="embedder_mismatch")`；
    3. 若 `fallback_to_tier_c=True`：记录 `provider.fallback_tier = "C"`，`available()` 返回 `Availability.missing("semantic_unavailable")`，`search()` 抛出 `ProviderUnavailable("semantic_unavailable", code="semantic_unavailable")`（供协调器安全回退至词法/本地 C 档来源）。

### 4.4 与现有 `scripts/memfw_readonly_service.py` 的代码现状差异

> **设计 vs 代码现状差异记录**：
> 1. 仓库当前基线中的 `scripts/memfw_readonly_service.py`（`memfw-http/2` 与 `memfw-http/3`）仅实现了 `mode="fts"` 词法检索，**尚未**在 `/health` 或 `/search` 中暴露 `embedder`、`authority_head`、`projection_version` 字段，也**尚未**接受 `query_vector` 参数（非 `"fts"` 模式会返回 `400 mode is not available`）。
> 2. 为同时支持当前只读 HTTP 服务与 Tier B 远程语义扩展，本契约定义 `memfw-http/3` Tier B 可选扩展字段（`embedder`、`query_vector`、`authority_head`、`projection_version`）；当面向现有纯 FTS `memfw_readonly_service.py` 时，通过显式设置 `verify_embedder=False`（或无 `embedder` 的纯词法配置）即可保持完全向后兼容：
>    - **即使处于默认 `tier="B"` 且运行时注入了本地 `embedder`**，只要 `verify_embedder=False`，就必须置 `provider.lexical = True`、`search()` **绝不调用** `embedder.embed()`，在 `memfw-http` 下发送 `mode="fts"` 且请求体**不含** `query_vector` 与 `embedder`（在 `ssh-stdin-json` 下亦省略 `query_vector` 与 `embedder`），且不强制校验远端 `embedder`。
>    - 此外，`backend="qmd-http"` 通过 MCP `tools/call` 发送文本查询（`searches`）而非向量检索，因此无论 `verify_embedder` 为 `True` 或 `False`，均**不调用** `embedder.embed()`（仅在 `verify_embedder=True` 时核对远端 `embedder` 元数据与 `local_identity`）。

### 4.5 `authority_head`、`projection_version` 与嵌入预算扣除

1. **`expected_authority_head` 校验**：当配置设置了非空 `expected_authority_head` 时，若远端 `/health` 或 `/search` 响应缺失 `authority_head` 或返回值与期望不一致，立即失效可用性缓存（`qmd-http` 下同步清理 MCP 会话）并输出/抛出 `authority_stale`（`Availability.missing("authority_stale")` / `ProviderUnavailable("authority_stale", code="authority_stale")`）。
2. **`projection_version` 传播**：
   - 构造或校验通过后按远端返回的合法 `projection_version`（需匹配 `^[A-Za-z0-9._:+-]{1,64}$`），或回退为 `f"remote-{fingerprint[:16]}"`（无指纹且未返回版本时为空串）更新 `self.projection_version`；
   - 通过 `RecallKernel` 自动写入 `SourceScope.projection_version` 并汇总进 `RecallOutcome.projection_versions`（跨升级检索 `search_with_escalation` 保持不丢失）。
3. **查询嵌入耗时扣减与异常映射**：在 `search()` 开始本地 `embedder.embed([query], role="query")` 前记录 `started = time.monotonic()`；
   - 若 `embedder.embed(...)` 抛出 `TimeoutError`，立即失效可用性缓存并映射为 `ProviderUnavailable("embedding_timeout", code="embedding_timeout")`；
   - 若 `embedder.embed(...)` 抛出 `EmbedderError` 或任意其他异常（含非 `RuntimeError`/`OSError` 的通用异常），必须立即失效可用性缓存并 fail-closed 映射为固定码 `ProviderUnavailable("embedding_unreachable", code="embedding_unreachable")`，绝不透传未处理异常或回显内部错误详情；
   - 嵌入完成后计算剩余总预算 `remaining = min(settings.timeout_seconds, float(budget.timeout_seconds)) - (time.monotonic() - started)`。若 `remaining <= 0`，立即失效缓存并**在发出任何网络请求或子进程前**直接抛出 `ProviderUnavailable("timeout", code="timeout")`。

---

## 5. 请求/响应线格式与 `retrieval_health` 原因码映射

### 5.1 `memfw-http/3`（含 Tier B 可选扩展）

- 请求头：
  - `MemFW-Contract: memfw-http/3`
  - `Accept: application/json`
  - `Content-Type: application/json`（`POST` 请求）
  - `X-Memfw-Token: <token>`（仅当配置 `token_env`/`api_key_env` 且对应环境变量非空时发送；禁止在重定向后重放；若环境变量值或出站请求头含控制字符、CRLF 或非 `latin-1` / 非 ASCII 字符，按 §2.4 规则 fail-closed 映射为 `unauthorized` / `bad_request` 且绝不回显令牌原文）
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
  - Tier B 语义模式（`verify_embedder=True` 且存在本地 `embedder`）：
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
  - 纯词法 FTS 模式（`verify_embedder=False` —— 即使在默认 `tier="B"` 下被运行时注入了 `embedder` —— 或无本地 `embedder`）：不调用 `embedder.embed()`，发送 `"mode": "fts"`，请求体中**不附带** `query_vector` 与 `embedder`。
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
  - 状态与降级原因码映射：
    - `POST /search` HTTP `200` 若响应体同时出现 `"degraded": true` 与 `"errors"` 包含 `"index_stale"`（例如 `{"ok": true, "degraded": true, "errors": ["index_stale"], "results": []}`），必须立即失效可用性缓存并抛出 `ProviderUnavailable("index_stale", code="index_stale")`；
    - `token_env` 含控制/非 ASCII 字符 -> `unauthorized`；传输层非法 HTTP 头值 -> `bad_request`；
    - HTTP `400` -> `bad_request`（或非 200 通用错误 `bad_response`）；`401`/`403` -> `unauthorized`；`429` -> `rate_limited`；`5xx` -> `upstream_error`；`3xx` -> `redirect_refused`；响应超 4 MiB -> `response_too_large`；超时 -> `timeout`；连接/协议错误 -> `unreachable`；无效 JSON -> `bad_response`。

### 5.2 `qmd-http`（MCP Streamable HTTP over `ssh-tunnel`）

- 握手与调用序列：
  1. `POST /mcp` `initialize`（`protocolVersion: "2025-06-18"`，`Accept: application/json, text/event-stream`），保存 `Mcp-Session-Id` 与 `protocolVersion`；
  2. `POST /mcp` `notifications/initialized`（期望 `200`/`202`/`204`）；
  3. `POST /mcp` `tools/call`（`name: "query"`，`arguments: {"searches": [...], "limit": ..., "minScore": ..., "candidateLimit": ..., "collections": [collection], "rerank": false}`）；若服务端返回 `404`（会话过期重启），清理会话并重连重试一次；支持 `application/json` 与 `text/event-stream`（`data:` SSE 帧）两种响应体。
- 当 `verify_embedder=True` 时，从 `structuredContent.embedder`、`result.embedder` 或 `initialize` 的 `serverInfo.embedder` / `embedder` 提取远端嵌入身份并校验；缺失或不一致按 §4.3 处理。
- 对 `structuredContent.results[]` 每行：
  - 先用 `is_forbidden_collection` 校验 `collection` 与 `file`（含 URL 编码、点段与 scheme 变体）；
  - 严格剥离 `<collection>/` 或 `qmd://<collection>/` 前缀，拒绝异集合、绝对路径、`\` 及 `.` / `..` 路径段；
  - 过滤不匹配 `tenant`（含 `tenant: None`）或未获 §3.3 全字段隐私闸门准入的记录；
  - 按 `settings.ref_kind` 构造引用（`auto` 下若行带合法 `memory_id` 则 `ref_kind="memory_id"`，否则 `ref_kind="path"`；`path` / `memory_id` 模式严格按 §3.3 过滤不满足目标引用类型的行），**不保留任何正文/摘要/标题**。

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
  （`verify_embedder=False` 或无本地嵌入器时，不调用 `embed()` 并省略 `embedder` 与 `query_vector`。）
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
- 错误码传播与资源边界：当响应 JSON 返回 `"ok": false` 或进程非零退出时，若 JSON 中包含合法白名单原因码（优先检查 `error_code`，其次 `error.code` / `error` / `reason`），直接映射为 `ProviderUnavailable(code, code=code)`（例如 `index_stale`、`embedder_mismatch`、`unauthorized`、`rate_limited`、`authority_stale`、`forbidden_collection`）；非零退出且无合法错误码 -> `upstream_error`（或退出码 `255` -> `unreachable`）；超时 -> 杀除进程组并映射为 `timeout`；stdout 超 4 MiB -> 杀除进程组并映射为 `response_too_large`。

### 5.4 `Coordinator`、`RecallKernel` 与 `retrieval_health` 映射

以下原因码在 `Coordinator` / `RecallKernel` 与 `memfw.retrieval.health`（`from_recall` / `health_for_outcome`）之间严格对齐，无需修改 `src/memfw/**`：

| 适配器故障场景 | `Provider` 输出 (`available()` / `ProviderUnavailable.code`) | `Coordinator` `degraded[name]` / `SourceScope` | `retrieval_health.reasons`（`<name>` 默认 `remote`） |
|---|---|---|---|
| 嵌入模型/版本/维度/指纹不匹配 | `embedder_mismatch` | `unavailable:embedder_mismatch` / `status="unavailable", reason="embedder_mismatch"` | `source_unavailable:<name>` + `embedder_mismatch:<name>` |
| 不匹配且开启 `fallback_to_tier_c=True` | `semantic_unavailable`（并设 `fallback_tier="C"`） | `unavailable:semantic_unavailable` / `status="unavailable", reason="semantic_unavailable"` | `source_unavailable:<name>` |
| 单源内部 HTTP/子进程/预算超时 | `timeout` | `unavailable:timeout` / `status="unavailable", reason="timeout"` | `source_unavailable:<name>` |
| `Coordinator` 墙钟等待超时 | — | `timeout` / `status="timeout", reason="timeout"` | `source_timeout:<name>` + `adapters_timeout` |
| 不可达 / 认证失败 / 5xx 上游错误 / 重定向 / 权威头过期 / 响应超限 / 索引过期 / 嵌入不可达 | `unreachable` / `unauthorized` / `upstream_error` / `redirect_refused` / `authority_stale` / `response_too_large` / `index_stale` / `embedding_unreachable` / `bad_request` | `unavailable:<code>` / `status="unavailable", reason=<code>` | `source_unavailable:<name>` |

> **与 `local-config-v1` 的术语对照说明**：
> - `local-config-v1` 在**静态加载本地配置文件阶段**校验本地查询端与索引端模型声明不一致时使用配置校验码 `embedding_model_mismatch`；
> - 本契约（与 `qdrant-recall-v1` 及 `memfw.retrieval.health.REASON_CODES` 保持一致）在**运行时探测与查询阶段**核对本地嵌入身份与远端服务/集合元数据不一致时使用固定原因码 `embedder_mismatch`（并在 `retrieval_health` 中发射 `embedder_mismatch:<name>` + `source_unavailable:<name>`），在开启 `fallback_to_tier_c=True` 时发射 `semantic_unavailable` 并记录 `fallback_tier="C"`。

---

## 6. 回环测试替身、脱敏边界与 Wave 4 Fail-Closed 安全检查表

### 6.1 回环测试替身（`memfw_adapter_remote.fake`）

- `memfw_adapter_remote.fake` 仅使用 Python 标准库（`http.server.ThreadingHTTPServer`、`ssl`、`hmac`、`json` 等）实现 `FakeMemfwHttp` 与 `FakeQmdMcp`，仅绑定回环地址 `127.0.0.1:0`（不触达任何真实远端服务），支持：
  - `FakeMemfwHttp`：HTTP/1.1 keep-alive 连接复用统计（`connections_opened`、`requests`）、`add_record()` 合成向量/词法检索、`require_token` 常量时间比对、`authority_head` / `projection_version` / `collection`、`redirect_to`（3xx）、`oversize_bytes`（>4 MiB 分块/定长）、`delay_seconds`（慢响应超时）及 `omit_embedder_in_health` / `search_embedder_override`；
  - `FakeQmdMcp`：MCP Streamable HTTP（`initialize` -> `notifications/initialized` -> `tools/call`）、`event_stream=True`（SSE `text/event-stream`）、`restart()` 模拟会话失效 `404` 重试、`tool_calls()` 记录、`tool_embedder_override` 与 `from_recording()` 夹具回放。

### 6.2 脱敏与零路径泄露不变量

- 契约文本、`packages/adapters/memfw-adapter-remote/**` 与 `tests/test_remote_recall_v1.py` 严禁包含真实主机名、真实 Tailscale 节点名、真实外网 IP、个人用户主目录或卷路径前缀及真实凭据原文；测试只使用 RFC 2606 保留域名、回环地址、`192.0.2.0/24`、`100.64.0.0/10`、`fd7a:115c:a1e0::/48` 及 `pytest` `tmp_path`。

### 6.3 Wave 4 Fail-Closed 安全边界汇总表

| 安全边界 / 对抗场景 | 规范章节 | Fail-Closed 判定与固定输出 |
|---|---|---|
| 禁用集合编码/点段/scheme/查询/片段变体（`%2d`、`%252d`、`./fleet-memory`、`safe/../fleet-memory`、`qmd:fleet-memory`、`qmd://  fleet-memory`、`?x=1`、`#y` 及安全 `id` 配对坏 `file`） | §3.1 | `is_forbidden_collection` 返回 `True`；`Settings.from_mapping` 抛 `ValueError("forbidden_collection")`；响应顶层报错 `forbidden_collection`，坏行直接丢弃 |
| `token_env` / HTTP 请求头控制字符（`\r\n`）或非 ASCII / 非 `latin-1` 字符 | §2.4, §5.1 | `RemoteRecallProvider` 映射为 `unauthorized`（`Availability.missing("unauthorized")` / `ProviderUnavailable`）；传输层映射为 `RemoteTransportError("bad_request")`；绝不抛裸 `ValueError` 且绝不回显令牌 |
| 端点 URL 点段遍历（`..`、`%2e%2e`）、路径参数（`;`）与双斜杠（`//`） | §2.4 | `check_endpoint` 返回非空错误码；`normalized_endpoint` 抛 `ValueError` |
| `ssh_args` / `ssh_command` / `ssh_binary` 携带 shell（含 `""` 与 `"/bin/bash "`）、内联密钥（`--token=secret`）或转发/命令执行标志（`-W`、`-L`、`-R`、`-D`、`ProxyCommand`、`LocalCommand`） | §2.5 | 配置加载期直接抛 `ValueError` 且绝不回显内联密钥 |
| 响应行多隐私字段冲突、空白/非串隐私值、`tags` 隐私标记及 `tenant: None` | §3.2, §3.3 | `_row_admitted` 全字段最严胜出；任一隐含私有、未知、空白/非串或显式 `"tenant"` 键不匹配（含 `None`）即丢弃 |
| 默认 `tier="B"` 下运行时注入 `embedder` 且显式 `verify_embedder=False`（以及 `qmd-http` 任意配置） | §4.4, §5.1 | `provider.lexical is True`，不调用 `embedder.embed()`，`POST /search` 发送 `mode="fts"` 且无 `query_vector` |
| `qmd-http` `available()` 建连后 `search()` 遇到 `embedder_mismatch` | §4.3 | 立即清理 MCP 会话与可用性缓存；后续 `available()` 发出真实 HTTP `initialize` 探测并返回 `Availability.missing("embedder_mismatch")` |
| `memfw-http` `POST /search` 返回 `degraded: true` 且 `errors` 含 `"index_stale"` | §5.1 | 失效缓存并抛出 `ProviderUnavailable("index_stale", code="index_stale")` |
| Tier B `embedder` 含 `.endpoint=""` 或非字符串（无 `local=True`）vs Tier C 远端嵌入器兼容 | §4.1 | Tier B 拒绝并抛 `ValueError("tier_b_local_embedder_required")`；`tier="C"` 且 `verify_embedder=False` 在 `Settings` 与 `RemoteRecallProvider` 均正常构建 |
| `embedder.embed()` 抛 `EmbedderError` / 通用异常 | §4.5 | 失效缓存并映射为 `ProviderUnavailable("embedding_unreachable", code="embedding_unreachable")` |
| `ref_kind`（`path` / `memory_id`）与 `memfw-http` 跨集合响应行过滤 | §3.3 | 严格按目标 `ref_kind` 过滤构造 `Candidate`；配置了 `collection` 时丢弃异集合响应行 |
| `ssh-stdin-json` `error_code` 传播与 `EmbedderIdentity` 导出 | §1.2, §5.3 | `error_code` 白名单码原样透传为 `ProviderUnavailable`；顶层导出含 `EmbedderIdentity` |
