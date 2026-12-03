# memfw-mcp-stdio

A hardened, standard-library-only MCP stdio client shared by `memfw` adapters.

## Features

- Zero third-party dependencies and zero network imports.
- Spawns a configured MCP server in its own process group (`start_new_session=True`) with a scrubbed child environment (strips proxy and credential-like variables).
- Bounded reader/writer queues, per-request and optional total session timeouts, and anti-flood limits on server-initiated requests.
- Parses both newline-delimited JSON-RPC 2.0 frames and SSE `data:` framed JSON-RPC lines, plus `structuredContent`, JSON text, SSE-framed text, and plain Markdown/text tool responses.
- Closed-vocabulary `McpStdioError` codes that never echo raw server error text, secrets, document content, or file paths.
- Strict handshake (`initialize` + `notifications/initialized`) without automatic `tools/list`.

## Usage

```python
from pathlib import Path
from memfw_mcp_stdio import McpStdioConfig, create_mcp_client

config = McpStdioConfig(
    command=("/usr/bin/env", "python3", "-m", "example_mcp_server"),
    tmpdir=Path("/tmp/example-workdir"),
    initialize_timeout=15.0,
    default_timeout=60.0,
    total_timeout=300.0,
)

with create_mcp_client(config) as client:
    result = client.call_tool("example_tool", {"input": "sample"})
    if result.is_json:
        data = result.payload
    else:
        markdown = result.payload
```
