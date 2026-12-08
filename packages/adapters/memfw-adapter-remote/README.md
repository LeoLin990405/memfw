# memfw-adapter-remote

A Tier B ("compute locally, retrieve remotely") `RecallProvider` adapter for
the `memfw` recall coordinator (`memfw_adapter_remote`), off by default.

It computes query embeddings locally (when semantic recall is enabled) and
retrieves only references (`memory_id` or `path`) and scores from a remote node
over one of three stdlib-only transports (`memfw-http`, `qmd-http`,
`ssh-stdin-json`), without ever importing `memfw` internals or copying remote
bodies/snippets into `Candidate`.

## Supported backends & transports

- **`memfw-http` over `ssh-tunnel`** (default): persistent HTTP/1.1 keep-alive
  client to a loopback-forwarded endpoint (e.g. `http://127.0.0.1:8787`),
  bypassing `HTTP(S)_PROXY` and refusing 3xx redirects.
- **`memfw-http` over `https`**: persistent HTTPS/1.1 keep-alive client to a
  Tailscale endpoint (`*.ts.net`, `100.64.0.0/10`, `fd7a:115c:a1e0::/48`) or
  an explicit `allow_remote: true` endpoint, with mandatory TLS verification
  (`tls_verify: true`, optional `ca_file`).
- **`qmd-http` over `ssh-tunnel`**: MCP Streamable HTTP (`tools/call` `query`)
  to a loopback-forwarded QMD server (e.g. `http://127.0.0.1:8181/mcp`).
  Always requires `ssh-tunnel` on a literal loopback host and a safe
  `collection`.
- **`ssh-stdin-json`**: invokes `ssh` directly (`shell=False`,
  `start_new_session=True`) with proxy variables stripped, passing the JSON
  request exclusively over `stdin` (never in `argv`) and reaping the full
  process group on timeout or oversize output.

## Safety & privacy gates

- **Default off**: `memfw` never imports `memfw_adapter_remote` unless enabled
  in `vault.yaml` (`runtime.recall.adapters`) or `AdaptersConfig`.
- **Forbidden collections**: `fleet-memory` and `fleet-memory-legacy` (in any
  case or `qmd://` / subpath form) fail closed at configuration time and are
  filtered defensively at response parse time.
- **Privacy & tenant isolation**: `clearance` admits only `public` and
  `shared` (`local-private` is rejected). Responses carrying disallowed privacy
  labels, mismatched tenants, or bodies/snippets are filtered/stripped.
- **No inline secrets**: credentials are never accepted in config keys or URL
  userinfo/query parameters; use `token_env` / `api_key_env` instead.
- **Embedder identity verification**: in Tier B mode (`verify_embedder: true`),
  the local embedder must be in-process or literal loopback, and the remote
  5-field SHA-256 embedder fingerprint (`model|version|dimension|qi|di`) is
  verified on `available()` and every `search()`.

## Example configuration (`vault.yaml`)

```yaml
runtime:
  recall:
    adapters:
      - factory: "memfw_adapter_remote:factory"
        options:
          backend: "memfw-http"
          transport: "https"
          endpoint: "https://memfw-remote.example.ts.net:8443"
          token_env: "MEMFW_REMOTE_TOKEN"
```

## Example `mcp.notes_gateway` configuration (`memfw-mcp --fleet-compat`)

### Option 1: `qmd-http` over local SSH tunnel (recommended)

Forward the remote QMD MCP HTTP port to loopback (e.g.
`ssh -N -L 127.0.0.1:8181:127.0.0.1:8181 <ssh-host-alias>`), then add to
`<vault-root>/vault.yaml`:

```yaml
mcp:
  fleet_compat: true
  notes_gateway:
    factory: "memfw_adapter_remote.notes_gateway:notes_gateway_factory"
    options:
      backend: "qmd-http"
      transport: "ssh-tunnel"
      endpoint: "http://127.0.0.1:8181/mcp"
      collection: "<notes-collection>"
      timeout_seconds: 5.0
      # clearance defaults to "public,shared" (injected by memfw-mcp when omitted)
      # legacy_privacy defaults to "local-private"
    timeout_seconds: 5.0
```

### Option 2: `ssh-stdin-json`

```yaml
mcp:
  fleet_compat: true
  notes_gateway:
    factory: "memfw_adapter_remote.notes_gateway:notes_gateway_factory"
    options:
      backend: "ssh-stdin-json"
      transport: "ssh-stdin-json"
      ssh_binary: "ssh"
      ssh_args: ["-o", "BatchMode=yes"]
      ssh_target: "<ssh-host-alias>"
      collection: "<notes-collection>"
    timeout_seconds: 5.0
```
