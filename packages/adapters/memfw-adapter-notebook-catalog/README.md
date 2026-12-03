# memfw-adapter-notebook-catalog

外部只读笔记本目录召回适配器（默认关闭）。通过本机只读 MCP stdio 中转程序定期同步笔记本与来源标题到本地派生快照，并在 `memfw` 的 `recall` 中返回纯指引行（pointer-only rows）。

Optional, off-by-default external recall adapter for `memfw`. Syncs notebook and source titles into a local derived catalog snapshot through a local read-only MCP stdio relay, and contributes pointer-only rows to `recall`.

---

## 1. 只读，经本地中转程序 / Read-Only via Local MCP Relay

本适配器严格遵守 **只读，经本地中转程序**（Read-only via local MCP relay）边界：

- **仅走本地 MCP stdio 中转**：`memfw-notebook-sync` 仅启动你配置的本地只读中转命令（`--server-command <relay-command> ...`），通过标准输入输出（NDJSON JSON-RPC 2.0）通信。
- **只读工具硬白名单**：仅允许调用 `list_notebooks`、`list_sources`、`get_notebook`、`get_source` 四个只读工具；实际同步过程仅发送 `initialize`、`notifications/initialized`、`list_notebooks`、`list_sources`，绝不调用任何写入工具。
- **不直连外部云端 API**：适配器自身不发起任何直连外网请求。
- **不读取凭据与令牌**：同步器与召回提供者均不读取 OAuth 令牌、凭据文件或令牌环境变量。
- **不返回正文内容**：召回结果只包含标题、命中的来源标题（`matched_sources`）、同步时间（`synced_at`）、分数与可选深链接（`url`），永不包含任何来源正文（无 `body` / `content` / `snippet` / `text` 字段）。
- **不写入 Vault**：`<snapshot-dir>` 是位于 `<vault-root>` 之外的可丢弃本地派生缓存；适配器绝不写入 `<vault-root>`、`memories/` 或 `_candidates/`。

---

## 2. 本机 `vault.yaml` 配置示例 / Local `vault.yaml` Configuration

未配置本适配器时，`memfw` 不会导入本包，`recall` 与 `tools/list` 行为保持逐字节不变。

在 `<vault-root>/vault.yaml` 的 `runtime.recall.adapters` 下添加（所有路径与链接请替换为本机实际值）：

```yaml
runtime:
  recall:
    adapters:
      - factory: "memfw_adapter_notebook_catalog:factory"
        name: "notebooks"          # 可选 / optional; 默认 "notebooks"
        weight: 1.0                # 可选 / optional
        timeout_seconds: 2.0       # 可选 / optional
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
| `factory` | adapter 项 | 是 | — | 固定为 `"memfw_adapter_notebook_catalog:factory"`。 |
| `name` | adapter 项 | 否 | `"notebooks"` | 可选覆盖返回行的 `source` 名称及降级标识 `source_unavailable:<name>`。 |
| `options.snapshot_dir` | `options` | 是 | — | 本地快照目录 `<snapshot-dir>`，应位于 `<vault-root>` 之外。 |
| `options.privacy` | `options` | 否 | `"local-private"` | 仅接受 `"public"` / `"shared"` / `"local-private"`。缺省或任何非法值（空串、空白、`null`、非字符串、未知词元）一律按 fail-closed 归一化为 `"local-private"`（在默认 `public,shared` clearance 下返回 0 行）。 |
| `options.stale_after_hours` | `options` | 否 | `48` | 快照超过该小时数（但未超 `max_age_hours`）时，仍返回命中行并标记 `stale: true`，不进入 `degraded`。 |
| `options.max_age_hours` | `options` | 否 | `168` | 快照超过该小时数时拒绝返回并上报 `index_stale`（体现为 `source_unavailable:<name>`）。 |
| `options.link_template` | `options` | 否 | 不设置 | 可选深链接模板，必须**恰好包含一个 `{id}` 占位符**且不含其他花括号（例如 `https://example.invalid/nb/{id}`）；将 `{id}` 替换为 `notebooks/` 后的笔记本 ID。格式非法时在加载阶段直接抛出 `ValueError("bad_link_template")`。未设置时不输出 `url` 字段。 |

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

- `--snapshot-dir <snapshot-dir>`：快照输出目录（自动设置 `0700` 权限，内部文件 `0600`）。
- `--server-command <relay-command> [args...]`：本机只读 MCP stdio 中转程序及其参数。
- `--max-rpm`（默认 `50`）：滑动 60 秒窗口内的工具调用速率上限；遇 `429` / `RESOURCE_EXHAUSTED` 限速错误时以指数退避加抖动重试，单次调用最多重试 5 次。
- `--max-notebooks`（默认 `1000`）：最多拉取的笔记本数量，达到上限时停止翻页并在 `meta.json` 中记录 `truncated: true`。

### 查看快照状态 / Status Check

```bash
memfw-notebook-sync --snapshot-dir <snapshot-dir> --status --json
```

存在快照时返回退出码 `0`，输出包含 `schema_version`、`synced_at`、`age_hours`、`notebook_count`、`source_count`、`truncated`；无快照时返回退出码 `3` 并输出 `{"exists": false}`。

### 退出码语义 / Exit Codes

| 退出码 | 含义 / Meaning |
|---|---|
| `0` | 同步成功，或 `--status` 检测到有效快照。 |
| `3` | `--status` 模式下 `<snapshot-dir>` 中不存在快照。 |
| `75` | `EX_TEMPFAIL`：另一个 `memfw-notebook-sync` 进程正持有 `<snapshot-dir>/.sync.lock`，本次直接退出且不触碰已有快照。 |
| 其他非零 | 同步失败（如 `schema_mismatch`、中转错误或重试耗尽）；原有快照保持逐字节不变、无临时文件残留，且 stdout/stderr 仅输出固定短码，不泄漏标题、中转命令或令牌。 |

---

## 4. macOS `launchd` 定时同步示例 / Periodic Sync Example (Every 6 Hours)

> **示例模板（Example template only）**：以下 plist 仅为配置模板，使用前请将 `<memfw-notebook-sync-bin>`、`<snapshot-dir>`、`<relay-command>`、`<log-dir>` 替换为本机实际路径与命令。建议每 6 小时同步一次（`StartInterval` = `21600` 秒）。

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

  <key>StandardOutPath</key>
  <string>&lt;log-dir&gt;/memfw-notebook-sync.out.log</string>
  <key>StandardErrorPath</key>
  <string>&lt;log-dir&gt;/memfw-notebook-sync.err.log</string>
</dict>
</plist>
```

---

## 5. 隐私、文件权限与新鲜度 / Privacy, File Modes & Freshness

- **权限与原子写入**：`<snapshot-dir>` 权限强制为 `0700`，目录内所有快照文件（`.sync.lock`、`catalog.<gen>.jsonl`、`meta.json`）权限强制为 `0600`。同步器仅在全部页拉取并完成 schema 校验后，通过单次原子 `os.replace` 替换 `meta.json`；并发写者由 `.sync.lock` 非阻塞排他锁拦截并退出 `75`。
- **隐私默认安全关闭**：未显式配置或配置非法 `privacy` 时一律落回 `"local-private"`，默认 `public,shared` clearance 下不返回任何指引行。
- **新鲜度阈值（`stale_after_hours` vs `max_age_hours`）**：

| 快照状态 / Snapshot Age | 行为 / Recall Behavior |
|---|---|
| `age_hours <= stale_after_hours`（默认 `<= 48h`） | 正常返回指引行，不标 `stale`，不进 `degraded`。 |
| `stale_after_hours < age_hours <= max_age_hours`（默认 `48h..168h`） | 仍返回匹配指引行，每行带 `stale: true`，不进 `degraded`。 |
| `age_hours > max_age_hours`（默认 `> 168h`） | 报 `ProviderUnavailable(code="index_stale")`，`degraded` 与 `retrieval_health` 记录 `source_unavailable:<name>`，其余来源照常返回。 |
| 快照缺失或损坏 | 报 `ProviderUnavailable(code="unavailable")`，`degraded` 与 `retrieval_health` 记录 `source_unavailable:<name>`，不抛出未捕获异常。 |

---

## 6. 离线回环假服务测试 / Offline Testing with Loopback Fake

本包自带确定性回环假 MCP stdio 服务 `memfw_adapter_notebook_catalog.fake`，全部使用合成标题（例如 `"Synthetic Quantum Reading"`、`"Intro to qubits (synthetic)"`、`"合成示例：机器学习读书笔记"`），不访问网络或真实账号，可用于本地离线验证：

```bash
memfw-notebook-sync \
  --snapshot-dir <snapshot-dir> \
  --server-command <python-bin> -m memfw_adapter_notebook_catalog.fake

memfw-notebook-sync --snapshot-dir <snapshot-dir> --status --json
```
