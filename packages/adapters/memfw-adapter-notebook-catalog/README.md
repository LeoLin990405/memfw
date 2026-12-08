# memfw-adapter-notebook-catalog

外部只读笔记本目录召回适配器（默认关闭）。通过本机只读 MCP stdio 中转程序定期同步笔记本与来源标题到本地派生快照，并在 `memfw` 的兼容 `recall` 中返回纯指引行（pointer-only rows）。

Optional, off-by-default external recall adapter for `memfw`. Syncs notebook and source titles into a local derived catalog snapshot through a local read-only MCP stdio relay, and contributes pointer-only rows to fleet-compat `recall`.

---

## 1. 只读，经本地中转程序 / Read-Only via Local MCP Relay

本适配器严格遵守 **只读，经本地中转程序**（Read-only via local MCP relay）边界：

- **仅走本地 MCP stdio 中转**：`memfw-notebook-sync` 仅启动你配置的本地只读中转命令（`--server-command <relay-command> ...`），通过标准输入输出（NDJSON JSON-RPC 2.0）通信。
- **双工具只读硬白名单**：`tools/call` 严格仅允许 **`list_notebooks`** 和 **`list_sources`** 两个分页目录只读工具；**禁止调用 `get_notebook`、`get_source` 以及一切写类工具**（协议消息仅限 `initialize`、`notifications/initialized`、`tools/list`、`ping`）。
- **不直连外部云端 API**：适配器自身不发起任何直连外网请求。
- **不读取凭据与令牌**：同步器与召回提供者均不读取 OAuth 令牌、凭据文件或令牌环境变量。
- **零日志文件与 stderr 单行摘要**：`memfw-notebook-sync` **不写任何日志文件**，仅输出到 stdout/stderr；绝不原样透传中转程序的 stderr，结束时最多在自身 stderr 输出一行摘要：`server_stderr: bytes=<N> exit_code=<rc>`。
- **不返回正文内容**：指引行仅包含 `source`、`title`、`matched_sources`、`synced_at`、`stale`、`score`、`okf.privacy` 及可选 `url`，永不包含任何正文字段（无 `snippet` / `body` / `text` / `content` / `full_text` / `excerpt`），也不计入 `output_meta.withheld`。
- **不写入 Vault**：`<snapshot-dir>` 是位于 `<vault-root>` 之外的可丢弃本地派生缓存；适配器绝不写入 `<vault-root>`、`memories/` 或 `_candidates/`。

---

## 2. 本机 `vault.yaml` 配置示例 / Local `vault.yaml` Configuration

未配置本适配器时，`memfw` 不会导入本包，兼容 `recall` 与 `tools/list` 行为与 `release/0.8.1` 基线保持逐字节一致。

在 `<vault-root>/vault.yaml` 的 `runtime.recall.adapters` 下添加（所有路径与链接请替换为本机实际值）。来源身份是适配器声明的 `SPEC.source_name`（`notebooks`）。`source` 可以省略；省略时健康项以这个声明名运行。写了就必须是 `notebooks`。

```yaml
runtime:
  recall:
    adapters:
      - factory: "memfw_adapter_notebook_catalog:factory"
        source: notebooks          # 可省略；写了必须与声明名一致 / optional; must match declaration
        timeout_s: 2.0             # 可选 / optional；不填时沿用 0.8.1 外部来源默认超时
        options:
          snapshot_dir: "<snapshot-dir>"
          privacy: "local-private" # 默认值；仅当本机需要默认 recall 可见时改为 "shared"
          stale_after_hours: 48
          max_age_hours: 168
          link_template: "https://example.invalid/nb/{id}"
```

### 配置项说明 / Option Reference

| 键 / Key | 位置 | 必填 | 默认值 | 说明 / Description |
|---|---|---|---|---|
| `factory` | adapter 项 | 是 | — | 固定为 `"memfw_adapter_notebook_catalog:factory"`。来源名由 `SPEC.source_name` 固定为 `"notebooks"`，不可通过配置改名。省略 `source` 时用这个声明名；写了就必须与声明一致，否则该项是 `config_error`。 |
| `timeout_s` | adapter 项 | 否 | 0.8.1 默认每源超时 | 可选正数（秒），控制本外部来源单次查询超时；不填时使用 0.8.1 笔记外部来源默认超时。 |
| `options.snapshot_dir` | `options` | 是 | — | 本地快照目录 `<snapshot-dir>`，应位于 `<vault-root>` 之外。缺省、`null`、空串、纯空白或非字符串时**加载不抛错**，仅在召回时按不可用降级且不回显配置值。 |
| `options.privacy` | `options` | 否 | `"local-private"` | **仅精确匹配**三个字符串：`"public"`、`"shared"`、`"local-private"`。缺省以及其他所有值——包括 `"fleet"`、`"SHARED"`、带首尾空白（如 `"\tshared\n"`、`" public"`）、空串 `""`、纯空白、`"weird"`、`null`、非字符串——一律安全关闭为 `"local-private"`（在默认 `public,shared` clearance 下返回 0 行；调用方放行 `local-private` 时以 `okf.privacy: "local-private"` 返回）。 |
| `options.stale_after_hours` | `options` | 否 | `48` | 快照年龄（`now - synced_at`）超过该小时数但未超 `max_age_hours` 时，仍正常返回命中指引行并标记 `stale: true`，不进入 `degraded`。 |
| `options.max_age_hours` | `options` | 否 | `168` | 快照年龄超过该小时数时拒绝返回，进入 `degraded["notebooks"] = "unavailable:index_stale"` 且 `retrieval_health.reasons` 含 `source_unavailable:notebooks`。 |
| `options.link_template` | `options` | 否 | 不设置 | 可选深链接模板，必须**恰好包含一个 `{id}` 占位符**且不含其他花括号（例如 `https://example.invalid/nb/{id}`）；将 `{id}` 替换为 `notebooks/` 后的笔记本 ID。格式非法时 `factory` 抛 `ValueError("bad_link_template")`，仅降级 `notebooks` 来源。未设置时行上不出现 `url` 字段。 |

> **测试时钟说明**：`memfw-notebook-sync --now <ISO-8601>` 与 recall provider 的 `MEMFW_TEST_NOW=<ISO-8601>` 均只在同时设置 `MEMFW_TESTING=1` 时生效（仅设其一不生效，照常用系统 UTC 时钟）。生产配置请勿设置 `MEMFW_TESTING`。

---

## 3. `memfw-notebook-sync` 命令行用法 / CLI Usage

### 手动同步 / Manual Sync

```bash
memfw-notebook-sync \
  --snapshot-dir <snapshot-dir> \
  --max-rpm 50 \
  --max-notebooks 1000 \
  --server-command <relay-command>
```

常用参数：

- `--snapshot-dir <snapshot-dir>`：快照输出目录（自动设置 `0700` 权限，目录下所有普通文件含锁文件均为 `0600`）。
- `--server-command <relay-command> [args...]`：本机只读 MCP stdio 中转程序及其参数。先拿锁再启动该命令。
- `--json`：开启后，成功结果与错误均以单个 JSON 对象输出到 stdout（失败时为 `{"ok": false, "reason": "<code>"}`，如 `schema_mismatch`）；不带 `--json` 时错误信息以 `error: <code>` 输出到 stderr。
- `--max-rpm`（默认 `50`）：任意 60 秒滑动窗口内的工具调用速率上限（含重试）；遇含 `429` 或 `RESOURCE_EXHAUSTED` 的 JSON-RPC error 或 `isError: true` 工具结果时按带抖动指数退避重试，单次调用最多重试 5 次（共 6 次尝试）。
- `--max-notebooks`（默认 `1000`）：最多拉取的笔记本数量，达到上限即停止分页并在 `meta.json` 中记录 `truncated: true`。

### 查看快照状态 / Status Check

```bash
memfw-notebook-sync --snapshot-dir <snapshot-dir> --status --json
```

存在快照时返回退出码 `0`，输出 `schema_version`、`synced_at`、`age_hours`、`notebook_count`、`source_count`、`truncated`；无快照时返回退出码 `3` 并输出 `{"exists": false}`。

### 退出码语义 / Exit Codes

| 退出码 | 含义 / Meaning |
|---|---|
| `0` | 同步成功，或 `--status` 检测到有效快照。 |
| `3` | `--status` 模式下 `<snapshot-dir>` 中不存在快照。 |
| `75` | `EX_TEMPFAIL`：另一个 `memfw-notebook-sync` 进程正持有 `<snapshot-dir>/.sync.lock`，本次直接退出、不启动中转服务端、不触碰已有快照。 |
| 其他非零 | 同步失败（如 `schema_mismatch`、工具层 `isError: true`、中转错误或重试耗尽）；原有快照保持逐字节不变、无临时文件残留、不写日志文件，且 stdout/stderr 仅输出固定短码（服务端 stderr 最多 1 行字节数与退出码摘要），不泄漏标题、中转命令或令牌。 |

---

## 4. macOS `launchd` 定时同步示例 / Periodic Sync Example (Every 6 Hours)

> **示例模板（Example template only）**：以下 plist 仅为合法 XML 配置模板，使用前请将 `<memfw-notebook-sync-bin>`、`<snapshot-dir>`、`<relay-command>` 替换为本机实际路径与命令。建议每 6 小时同步一次（`StartInterval` = `21600` 秒）。`memfw-notebook-sync` 自身不写任何日志文件，仅输出到 stdout/stderr。

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.memfw.notebook-sync</string>

  <key>ProgramArguments</key>
  <array>
    <string>&lt;memfw-notebook-sync-bin&gt;</string>
    <string>--snapshot-dir</string>
    <string>&lt;snapshot-dir&gt;</string>
    <string>--max-rpm</string>
    <string>50</string>
    <string>--max-notebooks</string>
    <string>1000</string>
    <string>--server-command</string>
    <string>&lt;relay-command&gt;</string>
  </array>

  <!-- 每 6 小时执行一次 / Run every 6 hours (21600 seconds) -->
  <key>StartInterval</key>
  <integer>21600</integer>

  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
```

---

## 5. 降级码表（完整）/ Degraded Code Table

任意导致 `notebooks` 来源不可用或失败的情形下，兼容 `recall` 均满足统一约束：不返回 `notebooks` 行、记忆行与其他健康外部来源照常返回、不抛出未捕获异常、不回显任何配置值。

| 情形 / Scenario | `degraded` 键值 / Entry | `retrieval_health.reasons` 包含 | 说明 / Notes |
|---|---|---|---|
| `snapshot_dir` 无效（缺省、`null`、空串、纯空白、非字符串）或快照缺失 / 不可读 / 损坏 | `degraded["notebooks"]`（`source_unavailable:notebooks`） | `source_unavailable:notebooks` | 加载阶段不抛错，仅在召回时降级并隐藏配置值。 |
| 快照过旧（`age_hours > max_age_hours`，默认 `> 168h`） | `degraded["notebooks"] = "unavailable:index_stale"` | `source_unavailable:notebooks` | 拒绝返回过期快照行；刷新快照后自动恢复。 |
| 单源查询超时（超过 `timeout_s` 或 `wiring.timeout_for` 默认超时） | `degraded["notebooks"] = "source_timeout:notebooks"` | `source_unavailable:notebooks`、`source_timeout:notebooks` | 沿用 0.8.1 外部来源超时约定，不阻塞记忆或其他外部来源。 |
| 并发满载（`BoundedGatewayRunner` 在途请求达上限） | `degraded["notebooks"] = "source_busy:notebooks"` | `source_unavailable:notebooks`、`source_busy:notebooks` | 沿用 0.8.1 有界并发约定，立即返回记忆行与其他健康来源，不阻塞请求。 |
| Provider 运行时异常 | `degraded["notebooks"] = "source_error:notebooks"` | `source_unavailable:notebooks`、`source_error:notebooks` | 异常被隔离并折叠为固定短码，不向外抛错。 |
| 加载失败且声明名是 `notebooks`（例如 `link_template` 非法，或写了 `source: notebooks`） | `degraded["notebooks"] = "source_error:notebooks"` | `source_unavailable:notebooks`、`source_error:notebooks` | 身份来自 `SPEC.source_name`。不回显模板字符串。 |
| 健康适配器省略 `source` | 不降级 | 无 | 以 `SPEC.source_name`（`notebooks`）运行。不是 `adapter_<index>`。 |
| 配置 `source` 与 `SPEC.source_name` 不一致 | `degraded["adapter_<index>"] = "config_error"` | `source_error:adapter_<index>` | 不调用提供者，记忆行照常返回。不能靠配置改名。 |
| 模块无法导入且没有声明名，或配置非法，或与保留名重名，或未声明适配器在工厂里失败 | `degraded["adapter_<index>"] = "source_error:adapter_<index>"`（例如 `adapter_0`）；模块无法导入时，键改用配置里写的 `source`（例如 `notebooks`；形如 `adapter_<n>` 的 `source` 不作键，仍是本项的 `adapter_<index>`） | `source_unavailable:<键>`、`source_error:<键>` | 只降级该项，记忆行照常返回，不是整请求 `config_error`。缺模块时配置里写的 `source` 作为 degraded 键；其余未声明名一律 `adapter_<index>`，自报名和 `options.label` 都不是身份。不回显模块名或配置值。 |
| `weight` / `timeout_s` 不是有限数 | `degraded["<source>"]` 为 `bad_weight` 或 `bad_timeout` | `source_unavailable:<source>`、`source_error:<source>` | 只丢掉这一项。前面的健康 `notebooks` 项和记忆行仍返回。不回显原值。 |
| 调用方来源白名单非空且不含声明名 `notebooks` | 不出现 `notebooks` | 不含 `source_unavailable:notebooks` | 不加载、不调用提供者。加载失败也不写入 `degraded`。这是授权排除，不是故障。空白项 `' notebooks '` 按现有解析去掉空白后仍算允许。 |
| 公开 `score` | 行内 `score` 等于提供者原始分 | 无 `rrf_score` | RRF 只用于排序，不写进行。 |
| CLI `search --mode two_stage` 与 `--mode fts` | 无 `notebooks` 行 | 不适用 | 指引行只进兼容 MCP `recall`。 |
| 快照变旧但未过期（`stale_after_hours < age_hours <= max_age_hours`，默认 `48h..168h`） | **不进入 `degraded`** | 不含 `source_unavailable:notebooks` | 仍正常返回匹配指引行，每行标 `stale: true`。 |

---

## 6. 升级说明 / Upgrade Note (Core Change b)

> **适用范围**：在 `vault.yaml` 的 `runtime.recall.adapters` 中配置了**其他外部适配器**的 vault。未配置 `runtime.recall.adapters` 的 vault 完全不受影响。

在引入核心改动 (b)（外部来源失败隔离）之后，当 `runtime.recall.adapters` 中存在任意外部适配器**加载失败**时，行为发生了如下变化：

- **改动前**：任一外部适配器在加载阶段失败会导致 `memory` 来源整体降级，兼容 `recall` 返回 `0` 条记忆行并在 `degraded` 中报告 `memory`。
- **改动后**：只有加载失败的那一个外部适配器会被记入 `degraded`。本适配器的键是 `SPEC.source_name`（`notebooks`）。模块无法导入时键是配置里写的 `source`，没写、或写成 `adapter_<n>` 形式时是本项的 `adapter_<index>`，记忆行照常返回。`memory` 与其余健康适配器照常返回，不回显配置值。

本包不在根工作区成员里，因此不改 `uv.lock`。在包目录单独构建：

```bash
uv build --wheel --out-dir /tmp/nb-wheel packages/adapters/memfw-adapter-notebook-catalog
```

`uv build --wheel --package memfw-adapter-notebook-catalog` 在仓库根目录会失败，因为根工作区看不到这个包。

---

## 7. 离线回环假服务测试 / Offline Testing with Loopback Fake

本包自带确定性回环假 MCP stdio 服务 `memfw_adapter_notebook_catalog.fake`，全部使用合成标题（例如 `"Synthetic Quantum Reading"`、`"Intro to qubits (synthetic)"`、`"合成示例：机器学习读书笔记"`），不访问网络或真实账号，可用于本地离线验证：

```bash
memfw-notebook-sync \
  --snapshot-dir <snapshot-dir> \
  --server-command <python-bin> -m memfw_adapter_notebook_catalog.fake

memfw-notebook-sync --snapshot-dir <snapshot-dir> --status --json
```
