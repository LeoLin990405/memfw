"""Loopback fake MCP stdio server for notebook catalog tests and evals.

Implements NDJSON JSON-RPC 2.0 over stdin/stdout (one UTF-8 JSON object per
line, flushed immediately) using only the Python 3.11+ standard library.

Supported JSON-RPC methods:
- ``initialize``
- ``notifications/initialized`` (notification; no reply)
- ``ping``
- ``tools/list`` (read tools, plus optional write tools when enabled)
- ``tools/call`` (``list_notebooks``, ``list_sources``, ``get_notebook``,
  ``get_source``, and write tools which always return ``isError: true``)

All built-in fixtures are strictly synthetic.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO: dict[str, str] = {"name": "fake-notebook-mcp", "version": "0.1.0"}
MAX_PAGE_SIZE = 100
READ_TOOL_NAMES: tuple[str, ...] = (
    "list_notebooks",
    "list_sources",
    "get_notebook",
    "get_source",
)
WRITE_TOOL_NAMES: tuple[str, ...] = (
    "create_notebook",
    "create_source",
    "update_notebook",
)
BAD_SCHEMA_MODES: frozenset[str] = frozenset(
    {"missing_notebooks", "missing_name", "missing_sources", "loop_token"}
)
RATE_LIMIT_ERROR_TEXT = "RESOURCE_EXHAUSTED (HTTP 429)"
RATE_LIMIT_RPC_CODE = -32000
RATE_LIMIT_RPC_MESSAGE = "RESOURCE_EXHAUSTED"
RATE_LIMIT_RPC_DATA = 429
_LOOP_TOKEN = "loop-page-token"

_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "list_notebooks": {
        "name": "list_notebooks",
        "description": "List synthetic notebooks with optional pagination.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter": {"type": "string"},
                "pageSize": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
                "pageToken": {"type": "string"},
                "page_token": {"type": "string"},
            },
        },
    },
    "list_sources": {
        "name": "list_sources",
        "description": "List synthetic sources belonging to a notebook.",
        "inputSchema": {
            "type": "object",
            "required": ["parent"],
            "properties": {
                "parent": {"type": "string"},
                "pageSize": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE},
                "pageToken": {"type": "string"},
                "page_token": {"type": "string"},
                "notebook": {"type": "string"},
                "name": {"type": "string"},
                "notebook_name": {"type": "string"},
            },
        },
    },
    "get_notebook": {
        "name": "get_notebook",
        "description": "Get metadata for a single synthetic notebook.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "notebook": {"type": "string"},
            },
        },
    },
    "get_source": {
        "name": "get_source",
        "description": "Get metadata for a single synthetic source.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "source": {"type": "string"},
                "notebook": {"type": "string"},
            },
        },
    },
    "create_notebook": {
        "name": "create_notebook",
        "description": "Synthetic write tool (always rejected).",
        "inputSchema": {"type": "object", "properties": {"displayName": {"type": "string"}}},
    },
    "create_source": {
        "name": "create_source",
        "description": "Synthetic write tool (always rejected).",
        "inputSchema": {
            "type": "object",
            "properties": {"notebook": {"type": "string"}, "displayName": {"type": "string"}},
        },
    },
    "update_notebook": {
        "name": "update_notebook",
        "description": "Synthetic write tool (always rejected).",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "displayName": {"type": "string"}},
        },
    },
}


def _check_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} must be an integer >= 1")
    return value


def _check_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be an integer >= 0")
    return value


def _check_non_negative_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{field_name} must be a finite number >= 0.0")
    as_float = float(value)
    if not math.isfinite(as_float) or as_float < 0.0:
        raise ValueError(f"{field_name} must be a finite number >= 0.0")
    return as_float


def make_synthetic_fixture(
    notebook_count: int = 7,
    *,
    notebook_page_size: int = 3,
    source_page_size: int = 2,
    advertise_write_tools: bool = False,
    fail_list_sources_on: int | None = None,
    fail_error_message: str = "synthetic error",
    rate_limit_calls: Mapping[str, Any] | None = None,
    rate_limit_as_rpc_error: bool = False,
    bad_schema_mode: str | None = None,
    delay_seconds: float = 0.0,
    stderr_text: str = "",
    exit_code: int = 0,
    fail_on_startup: bool = False,
) -> dict[str, Any]:
    """Build a synthetic fixture mapping suitable for tests and CLI ``--fixture``.

    With default arguments, creates 7 notebooks (3 pages at page size 3) with
    0-4 sources per notebook (notebooks 4 and 5 split across 2 pages at source
    page size 2).
    """

    count = _check_non_negative_int(notebook_count, "notebook_count")
    nb_page_size = _check_positive_int(notebook_page_size, "notebook_page_size")
    src_page_size = _check_positive_int(source_page_size, "source_page_size")
    delay = _check_non_negative_float(delay_seconds, "delay_seconds")
    code = _check_non_negative_int(exit_code, "exit_code")
    if fail_list_sources_on is not None:
        _check_positive_int(fail_list_sources_on, "fail_list_sources_on")
    if not isinstance(rate_limit_as_rpc_error, bool):
        raise ValueError("rate_limit_as_rpc_error must be a boolean")
    if bad_schema_mode is not None and bad_schema_mode not in BAD_SCHEMA_MODES:
        raise ValueError(f"unsupported bad_schema_mode: {bad_schema_mode!r}")
    if not isinstance(stderr_text, str):
        raise ValueError("stderr_text must be a string")
    if not isinstance(fail_on_startup, bool):
        raise ValueError("fail_on_startup must be a boolean")

    notebooks: list[dict[str, Any]] = []
    for idx in range(1, count + 1):
        nb_id = f"nb-{idx:03d}"
        nb_name = f"notebooks/{nb_id}"
        day = ((idx - 1) % 28) + 1
        src_count = (idx - 1) % 5
        sources: list[dict[str, Any]] = []
        for s_idx in range(1, src_count + 1):
            sources.append(
                {
                    "name": f"{nb_name}/sources/s-{s_idx:03d}",
                    "displayName": f"Synthetic Source {idx}-{s_idx}",
                    "mimeType": "text/plain" if s_idx % 2 == 1 else "application/pdf",
                    "state": "ACTIVE",
                    "createTime": f"2026-01-{day:02d}T00:{s_idx:02d}:00Z",
                }
            )
        notebooks.append(
            {
                "name": nb_name,
                "displayName": f"Synthetic Notebook {idx}",
                "createTime": f"2026-01-{day:02d}T00:00:00Z",
                "sources": sources,
            }
        )

    return {
        "notebooks": notebooks,
        "notebook_page_size": nb_page_size,
        "source_page_size": src_page_size,
        "advertise_write_tools": bool(advertise_write_tools),
        "fail_list_sources_on": fail_list_sources_on,
        "fail_error_message": fail_error_message,
        "rate_limit_calls": dict(rate_limit_calls) if rate_limit_calls is not None else {},
        "rate_limit_as_rpc_error": rate_limit_as_rpc_error,
        "bad_schema_mode": bad_schema_mode,
        "delay_seconds": delay,
        "stderr_text": stderr_text,
        "exit_code": code,
        "fail_on_startup": fail_on_startup,
    }


def _parse_rate_limit_rules(raw: Mapping[str, Any]) -> dict[tuple[str, int], int]:
    """Normalize flexible ``rate_limit_calls`` declarations into ``{(tool, call_idx): times}``.

    Accepted mapping entries:
    - ``{"list_notebooks": 2}`` -> ``{("list_notebooks", 1): 2}``
    - ``{"list_sources:2": 2}`` -> ``{("list_sources", 2): 2}``
    - ``{"list_sources": {"2": 2}}`` -> ``{("list_sources", 2): 2}``
    """

    rules: dict[tuple[str, int], int] = {}
    for raw_key, raw_value in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError("rate_limit_calls keys must be non-empty strings")
        if isinstance(raw_value, Mapping):
            tool = raw_key.strip()
            for raw_idx, raw_times in raw_value.items():
                try:
                    call_idx = int(str(raw_idx))
                except ValueError as exc:
                    raise ValueError(f"invalid rate_limit call index: {raw_idx!r}") from exc
                call_idx = _check_positive_int(call_idx, "rate_limit call index")
                times = _check_non_negative_int(raw_times, "rate_limit times")
                if times > 0:
                    rules[(tool, call_idx)] = times
            continue

        if ":" in raw_key:
            tool_part, idx_part = raw_key.rsplit(":", 1)
            tool = tool_part.strip()
            if not tool:
                raise ValueError(f"invalid rate_limit_calls key: {raw_key!r}")
            try:
                call_idx = int(idx_part.strip())
            except ValueError as exc:
                raise ValueError(f"invalid rate_limit_calls key: {raw_key!r}") from exc
            call_idx = _check_positive_int(call_idx, "rate_limit call index")
        else:
            tool = raw_key.strip()
            call_idx = 1

        times = _check_non_negative_int(raw_value, "rate_limit times")
        if times > 0:
            rules[(tool, call_idx)] = times
    return rules


def _clone_notebook(raw: Mapping[str, Any]) -> dict[str, Any]:
    copied = dict(raw)
    raw_sources = raw.get("sources")
    if raw_sources is None:
        copied["sources"] = []
    elif isinstance(raw_sources, list):
        copied["sources"] = [dict(src) if isinstance(src, Mapping) else src for src in raw_sources]
    else:
        raise ValueError("notebook 'sources' must be a list")
    return copied


@dataclass(frozen=True, slots=True)
class FakeFixture:
    """Validated fixture configuration for :class:`FakeNotebookMcpServer`."""

    notebooks: tuple[dict[str, Any], ...]
    notebook_page_size: int = 3
    source_page_size: int = 2
    advertise_write_tools: bool = False
    fail_list_sources_on: int | None = None
    fail_error_message: str = "synthetic error"
    rate_limit_calls: dict[str, Any] = field(default_factory=dict)
    rate_limit_as_rpc_error: bool = False
    bad_schema_mode: str | None = None
    delay_seconds: float = 0.0
    stderr_text: str = ""
    exit_code: int = 0
    fail_on_startup: bool = False

    def __post_init__(self) -> None:
        _check_positive_int(self.notebook_page_size, "notebook_page_size")
        _check_positive_int(self.source_page_size, "source_page_size")
        if not isinstance(self.advertise_write_tools, bool):
            raise ValueError("advertise_write_tools must be a boolean")
        if self.fail_list_sources_on is not None:
            _check_positive_int(self.fail_list_sources_on, "fail_list_sources_on")
        if not isinstance(self.fail_error_message, str):
            raise ValueError("fail_error_message must be a string")
        if not isinstance(self.rate_limit_as_rpc_error, bool):
            raise ValueError("rate_limit_as_rpc_error must be a boolean")
        if self.bad_schema_mode is not None and self.bad_schema_mode not in BAD_SCHEMA_MODES:
            raise ValueError(f"unsupported bad_schema_mode: {self.bad_schema_mode!r}")
        _check_non_negative_float(self.delay_seconds, "delay_seconds")
        if not isinstance(self.stderr_text, str):
            raise ValueError("stderr_text must be a string")
        _check_non_negative_int(self.exit_code, "exit_code")
        if not isinstance(self.fail_on_startup, bool):
            raise ValueError("fail_on_startup must be a boolean")
        _parse_rate_limit_rules(self.rate_limit_calls)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None = None) -> FakeFixture:
        """Build a :class:`FakeFixture` from a mapping, filling defaults when omitted."""

        if data is None:
            data = make_synthetic_fixture()
        raw_notebooks = (
            data["notebooks"] if "notebooks" in data else make_synthetic_fixture()["notebooks"]
        )
        if not isinstance(raw_notebooks, list):
            raise ValueError("fixture 'notebooks' must be a list")
        notebooks: list[dict[str, Any]] = []
        for item in raw_notebooks:
            if not isinstance(item, Mapping):
                raise ValueError("each notebook entry must be an object")
            notebooks.append(_clone_notebook(item))

        raw_rl = data.get("rate_limit_calls")
        if raw_rl is None:
            rl_dict: dict[str, Any] = {}
        elif isinstance(raw_rl, Mapping):
            rl_dict = dict(raw_rl)
        else:
            raise ValueError("rate_limit_calls must be an object")

        raw_adv = data.get("advertise_write_tools", False)
        if not isinstance(raw_adv, bool):
            raise ValueError("advertise_write_tools must be a boolean")

        raw_rl_rpc = data.get("rate_limit_as_rpc_error", False)
        if not isinstance(raw_rl_rpc, bool):
            raise ValueError("rate_limit_as_rpc_error must be a boolean")

        raw_stderr = data.get("stderr_text", "")
        if raw_stderr is None:
            stderr_text = ""
        elif isinstance(raw_stderr, str):
            stderr_text = raw_stderr
        else:
            raise ValueError("stderr_text must be a string")

        raw_fail_startup = data.get("fail_on_startup", False)
        if not isinstance(raw_fail_startup, bool):
            raise ValueError("fail_on_startup must be a boolean")

        return cls(
            notebooks=tuple(notebooks),
            notebook_page_size=_check_positive_int(
                data.get("notebook_page_size", 3), "notebook_page_size"
            ),
            source_page_size=_check_positive_int(
                data.get("source_page_size", 2), "source_page_size"
            ),
            advertise_write_tools=raw_adv,
            fail_list_sources_on=(
                None
                if data.get("fail_list_sources_on") is None
                else _check_positive_int(data.get("fail_list_sources_on"), "fail_list_sources_on")
            ),
            fail_error_message=(
                "synthetic error"
                if data.get("fail_error_message") is None
                else str(data["fail_error_message"])
            ),
            rate_limit_calls=rl_dict,
            rate_limit_as_rpc_error=raw_rl_rpc,
            bad_schema_mode=(
                None if data.get("bad_schema_mode") is None else str(data.get("bad_schema_mode"))
            ),
            delay_seconds=_check_non_negative_float(
                data.get("delay_seconds", 0.0), "delay_seconds"
            ),
            stderr_text=stderr_text,
            exit_code=_check_non_negative_int(data.get("exit_code", 0), "exit_code"),
            fail_on_startup=raw_fail_startup,
        )

    @classmethod
    def from_file(cls, path: str | Path) -> FakeFixture:
        """Load and validate a fixture from a UTF-8 JSON file."""

        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("fixture JSON root must be an object")
        return cls.from_mapping(raw)

    def with_overrides(
        self,
        *,
        notebook_page_size: int | None = None,
        source_page_size: int | None = None,
        advertise_write_tools: bool | None = None,
        fail_list_sources_on: int | None = None,
        fail_error_message: str | None = None,
        extra_rate_limit_calls: Mapping[str, Any] | None = None,
        rate_limit_as_rpc_error: bool | None = None,
        bad_schema_mode: str | None = None,
        delay_seconds: float | None = None,
        stderr_text: str | None = None,
        exit_code: int | None = None,
        fail_on_startup: bool | None = None,
    ) -> FakeFixture:
        """Return a new :class:`FakeFixture` with non-``None`` fields overridden."""

        merged_rl = dict(self.rate_limit_calls)
        if extra_rate_limit_calls:
            merged_rl.update(extra_rate_limit_calls)
        return FakeFixture(
            notebooks=self.notebooks,
            notebook_page_size=(
                self.notebook_page_size if notebook_page_size is None else notebook_page_size
            ),
            source_page_size=(
                self.source_page_size if source_page_size is None else source_page_size
            ),
            advertise_write_tools=(
                self.advertise_write_tools
                if advertise_write_tools is None
                else advertise_write_tools
            ),
            fail_list_sources_on=(
                self.fail_list_sources_on if fail_list_sources_on is None else fail_list_sources_on
            ),
            fail_error_message=(
                self.fail_error_message if fail_error_message is None else fail_error_message
            ),
            rate_limit_calls=merged_rl,
            rate_limit_as_rpc_error=(
                self.rate_limit_as_rpc_error
                if rate_limit_as_rpc_error is None
                else rate_limit_as_rpc_error
            ),
            bad_schema_mode=(
                self.bad_schema_mode if bad_schema_mode is None else bad_schema_mode
            ),
            delay_seconds=self.delay_seconds if delay_seconds is None else delay_seconds,
            stderr_text=self.stderr_text if stderr_text is None else stderr_text,
            exit_code=self.exit_code if exit_code is None else exit_code,
            fail_on_startup=(
                self.fail_on_startup if fail_on_startup is None else fail_on_startup
            ),
        )


def _rpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, *, data: Any = None) -> dict[str, Any]:
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error_obj}


def _tool_ok(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "isError": False,
        "structuredContent": payload,
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            }
        ],
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "isError": True,
        "content": [{"type": "text", "text": message}],
    }


def _notebook_metadata(notebook: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in notebook.items() if key != "sources"}


def _parse_page_offset(raw_token: Any, *, allow_loop_token: bool) -> int | None:
    if raw_token is None or raw_token == "":
        return 0
    if not isinstance(raw_token, str):
        return None
    if allow_loop_token and raw_token == _LOOP_TOKEN:
        return 0
    token = raw_token.removeprefix("offset:")
    if not token.isdigit():
        return None
    return int(token)


def _parse_page_size(args: Mapping[str, Any], default_size: int) -> int | None:
    if "pageSize" not in args:
        return default_size
    raw_size = args["pageSize"]
    if (
        isinstance(raw_size, bool)
        or not isinstance(raw_size, int)
        or raw_size < 1
        or raw_size > MAX_PAGE_SIZE
    ):
        return None
    return min(default_size, raw_size)


class FakeNotebookMcpServer:
    """In-process and stdio loopback fake MCP server for notebook catalog tests."""

    def __init__(
        self,
        fixture: FakeFixture | Mapping[str, Any] | None = None,
        *,
        call_log_path: str | Path | None = None,
    ) -> None:
        if isinstance(fixture, FakeFixture):
            self._fixture = fixture
        else:
            self._fixture = FakeFixture.from_mapping(fixture)
        self._call_log_path = Path(call_log_path) if call_log_path is not None else None
        self._call_records: list[dict[str, Any]] = []
        self._logical_call_index: dict[str, int] = {}
        self._rate_limit_remaining: dict[tuple[str, int], int] = _parse_rate_limit_rules(
            self._fixture.rate_limit_calls
        )
        self._notebooks_by_name: dict[str, dict[str, Any]] = {}
        self._sources_by_name: dict[str, dict[str, Any]] = {}
        for nb in self._fixture.notebooks:
            nb_name = nb.get("name")
            if isinstance(nb_name, str) and nb_name:
                self._notebooks_by_name[nb_name] = nb
            raw_sources = nb.get("sources")
            if isinstance(raw_sources, list):
                for src in raw_sources:
                    if isinstance(src, Mapping):
                        src_name = src.get("name")
                        if isinstance(src_name, str) and src_name:
                            self._sources_by_name[src_name] = dict(src)

    @property
    def fixture(self) -> FakeFixture:
        """Return the validated :class:`FakeFixture` backing this server."""

        return self._fixture

    @property
    def call_log(self) -> list[str]:
        """Return the ordered list of method and tool names observed so far."""

        return [str(entry["method"]) for entry in self._call_records]

    @property
    def call_records(self) -> list[dict[str, Any]]:
        """Return copies of ``{"method": ..., "arguments": ...}`` records observed so far."""

        return [
            {"method": entry["method"], "arguments": dict(entry["arguments"])}
            for entry in self._call_records
        ]

    def _record_call(self, method: str, arguments: Mapping[str, Any] | None = None) -> None:
        record: dict[str, Any] = {
            "method": method,
            "arguments": dict(arguments) if arguments is not None else {},
        }
        self._call_records.append(record)
        if self._call_log_path is not None:
            self._call_log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._call_log_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()

    def _build_tools_list(self) -> list[dict[str, Any]]:
        names = list(READ_TOOL_NAMES)
        if self._fixture.advertise_write_tools:
            names.extend(WRITE_TOOL_NAMES)
        return [dict(_TOOL_SCHEMAS[name]) for name in names]

    def _lookup_notebook(self, raw_key: Any) -> dict[str, Any] | None:
        if not isinstance(raw_key, str) or not raw_key:
            return None
        found = self._notebooks_by_name.get(raw_key)
        if found is not None:
            return found
        if "/" not in raw_key:
            return self._notebooks_by_name.get(f"notebooks/{raw_key}")
        return None

    def _lookup_source(self, raw_key: Any, notebook_key: Any = None) -> dict[str, Any] | None:
        if not isinstance(raw_key, str) or not raw_key:
            return None
        found = self._sources_by_name.get(raw_key)
        if found is not None:
            return found
        if isinstance(notebook_key, str) and notebook_key and "/" not in raw_key:
            nb_prefix = notebook_key if "/" in notebook_key else f"notebooks/{notebook_key}"
            return self._sources_by_name.get(f"{nb_prefix}/sources/{raw_key}")
        return None

    def _handle_list_notebooks(self, args: Mapping[str, Any]) -> dict[str, Any]:
        if "filter" in args and args["filter"] is not None and not isinstance(args["filter"], str):
            return _tool_error("invalid_filter")

        page_size = _parse_page_size(args, self._fixture.notebook_page_size)
        if page_size is None:
            return _tool_error("invalid_page_size")

        raw_token = args.get("pageToken") if "pageToken" in args else args.get("page_token")
        bad_mode = self._fixture.bad_schema_mode
        offset = _parse_page_offset(raw_token, allow_loop_token=(bad_mode == "loop_token"))
        if offset is None:
            return _tool_error("invalid_page_token")

        end = offset + page_size
        page_items = [_notebook_metadata(nb) for nb in self._fixture.notebooks[offset:end]]

        if bad_mode == "missing_notebooks":
            return _tool_ok({"items": page_items})

        if bad_mode == "missing_name" and page_items:
            stripped = dict(page_items[0])
            stripped.pop("name", None)
            page_items[0] = stripped

        payload: dict[str, Any] = {"notebooks": page_items}
        if bad_mode == "loop_token":
            token_value = raw_token if isinstance(raw_token, str) and raw_token else _LOOP_TOKEN
            payload["nextPageToken"] = token_value
        elif end < len(self._fixture.notebooks):
            payload["nextPageToken"] = str(end)
        return _tool_ok(payload)

    def _handle_list_sources(
        self, args: Mapping[str, Any], *, logical_call: int
    ) -> dict[str, Any]:
        if (
            self._fixture.fail_list_sources_on is not None
            and logical_call == self._fixture.fail_list_sources_on
        ):
            return _tool_error(self._fixture.fail_error_message)

        nb_key = (
            args.get("parent")
            or args.get("notebook")
            or args.get("name")
            or args.get("notebook_name")
        )
        notebook = self._lookup_notebook(nb_key)
        if notebook is None:
            return _tool_error("notebook_not_found")

        page_size = _parse_page_size(args, self._fixture.source_page_size)
        if page_size is None:
            return _tool_error("invalid_page_size")

        raw_token = args.get("pageToken") if "pageToken" in args else args.get("page_token")
        bad_mode = self._fixture.bad_schema_mode
        offset = _parse_page_offset(raw_token, allow_loop_token=(bad_mode == "loop_token"))
        if offset is None:
            return _tool_error("invalid_page_token")

        raw_sources = notebook.get("sources")
        sources = raw_sources if isinstance(raw_sources, list) else []
        end = offset + page_size
        page_items = [dict(src) if isinstance(src, Mapping) else src for src in sources[offset:end]]

        if bad_mode == "missing_sources":
            return _tool_ok({"items": page_items})

        payload: dict[str, Any] = {"sources": page_items}
        if bad_mode == "loop_token" and sources:
            token_value = raw_token if isinstance(raw_token, str) and raw_token else _LOOP_TOKEN
            payload["nextPageToken"] = token_value
        elif end < len(sources):
            payload["nextPageToken"] = str(end)
        return _tool_ok(payload)

    def _handle_get_notebook(self, args: Mapping[str, Any]) -> dict[str, Any]:
        nb_key = args.get("name") or args.get("notebook") or args.get("notebook_name")
        notebook = self._lookup_notebook(nb_key)
        if notebook is None:
            return _tool_error("notebook_not_found")
        return _tool_ok(_notebook_metadata(notebook))

    def _handle_get_source(self, args: Mapping[str, Any]) -> dict[str, Any]:
        src_key = args.get("name") or args.get("source") or args.get("source_name")
        nb_key = args.get("parent") or args.get("notebook") or args.get("notebook_name")
        source = self._lookup_source(src_key, notebook_key=nb_key)
        if source is None:
            return _tool_error("source_not_found")
        return _tool_ok(dict(source))

    def _consume_rate_limit(self, tool_name: str) -> bool:
        logical_idx = self._logical_call_index.get(tool_name, 1)
        rl_key = (tool_name, logical_idx)
        remaining = self._rate_limit_remaining.get(rl_key, 0)
        if remaining > 0:
            self._rate_limit_remaining[rl_key] = remaining - 1
            return True
        return False

    def _handle_tool_call(self, tool_name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        logical_idx = self._logical_call_index.get(tool_name, 1)
        self._logical_call_index[tool_name] = logical_idx + 1

        if tool_name in WRITE_TOOL_NAMES:
            return _tool_error("write_not_allowed")
        if tool_name == "list_notebooks":
            return self._handle_list_notebooks(args)
        if tool_name == "list_sources":
            return self._handle_list_sources(args, logical_call=logical_idx)
        if tool_name == "get_notebook":
            return self._handle_get_notebook(args)
        if tool_name == "get_source":
            return self._handle_get_source(args)
        return _tool_error(f"unknown_tool: {tool_name}")

    def handle_message(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Process a single decoded JSON-RPC 2.0 message.

        Returns a JSON-RPC response dict, or ``None`` for notifications.
        """

        has_id = "id" in message
        req_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(req_id if has_id else None, -32600, "invalid request")

        raw_params = message.get("params")
        if raw_params is None:
            params: Mapping[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            params = raw_params
        else:
            return _rpc_error(req_id, -32602, "params must be an object") if has_id else None

        if method == "initialize":
            self._record_call("initialize", params)
            if not has_id:
                return None
            return _rpc_ok(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": dict(SERVER_INFO),
                },
            )

        if method == "notifications/initialized":
            self._record_call("notifications/initialized", params)
            return None

        if method == "ping":
            self._record_call("ping", params)
            return _rpc_ok(req_id, {}) if has_id else None

        if method == "tools/list":
            self._record_call("tools/list", params)
            return _rpc_ok(req_id, {"tools": self._build_tools_list()}) if has_id else None

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _rpc_error(req_id, -32602, "missing tool name") if has_id else None
            raw_args = params.get("arguments")
            if raw_args is None:
                args: Mapping[str, Any] = {}
            elif isinstance(raw_args, Mapping):
                args = raw_args
            else:
                return _rpc_error(req_id, -32602, "arguments must be an object") if has_id else None

            self._record_call(tool_name, args)
            if self._fixture.delay_seconds > 0.0:
                time.sleep(self._fixture.delay_seconds)
            if self._consume_rate_limit(tool_name):
                if not has_id:
                    return None
                if self._fixture.rate_limit_as_rpc_error:
                    return _rpc_error(
                        req_id,
                        RATE_LIMIT_RPC_CODE,
                        RATE_LIMIT_RPC_MESSAGE,
                        data=RATE_LIMIT_RPC_DATA,
                    )
                return _rpc_ok(req_id, _tool_error(RATE_LIMIT_ERROR_TEXT))
            result = self._handle_tool_call(tool_name, args)
            return _rpc_ok(req_id, result) if has_id else None

        if not has_id:
            return None
        return _rpc_error(req_id, -32601, f"method not found: {method}")

    def serve(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        """Serve NDJSON JSON-RPC 2.0 requests from ``stdin`` to ``stdout`` until EOF."""

        in_stream = sys.stdin if stdin is None else stdin
        out_stream = sys.stdout if stdout is None else stdout
        err_stream = sys.stderr if stderr is None else stderr

        if self._fixture.stderr_text:
            err_stream.write(self._fixture.stderr_text)
            err_stream.flush()

        if self._fixture.fail_on_startup:
            return self._fixture.exit_code if self._fixture.exit_code != 0 else 1
        if self._fixture.stderr_text and self._fixture.exit_code != 0:
            return self._fixture.exit_code

        for raw_line in in_stream:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except ValueError:
                self._write_line(out_stream, _rpc_error(None, -32700, "parse error"))
                continue
            if not isinstance(parsed, Mapping):
                self._write_line(out_stream, _rpc_error(None, -32600, "invalid request"))
                continue
            response = self.handle_message(parsed)
            if response is not None:
                self._write_line(out_stream, response)
        return self._fixture.exit_code

    @staticmethod
    def _write_line(out_stream: TextIO, payload: Mapping[str, Any]) -> None:
        out_stream.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        out_stream.flush()


def _parse_rate_limit_list_sources_arg(raw: str) -> tuple[str, int]:
    parts = [part.strip() for part in raw.split(":")]
    if len(parts) == 1:
        times = _check_non_negative_int(int(parts[0]), "rate_limit_list_sources")
        return ("list_sources:1", times)
    if len(parts) == 2:
        call_idx = _check_positive_int(int(parts[0]), "rate_limit_list_sources call_index")
        times = _check_non_negative_int(int(parts[1]), "rate_limit_list_sources times")
        return (f"list_sources:{call_idx}", times)
    raise ValueError(f"invalid --rate-limit-list-sources value: {raw!r}")


def _parse_rate_limit_tool_arg(raw: str) -> tuple[str, int]:
    parts = [part.strip() for part in raw.split(":")]
    if len(parts) == 2 and parts[0]:
        times = _check_non_negative_int(int(parts[1]), "rate_limit_tool times")
        return (f"{parts[0]}:1", times)
    if len(parts) == 3 and parts[0]:
        call_idx = _check_positive_int(int(parts[1]), "rate_limit_call call_index")
        times = _check_non_negative_int(int(parts[2]), "rate_limit_call times")
        return (f"{parts[0]}:{call_idx}", times)
    raise ValueError(f"invalid rate-limit specification: {raw!r}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memfw_adapter_notebook_catalog.fake",
        description="Run a loopback fake MCP stdio server for synthetic notebook fixtures.",
    )
    parser.add_argument("--fixture", type=Path, default=None, help="Path to fixture JSON file.")
    parser.add_argument(
        "--call-log",
        type=Path,
        default=None,
        help="Path to JSONL file recording every method and tool call.",
    )
    parser.add_argument(
        "--notebook-page-size",
        type=int,
        default=None,
        help="Override page size for list_notebooks.",
    )
    parser.add_argument(
        "--source-page-size",
        type=int,
        default=None,
        help="Override page size for list_sources.",
    )
    parser.add_argument(
        "--advertise-write-tools",
        action="store_true",
        default=None,
        help="Also advertise write tools in tools/list.",
    )
    parser.add_argument(
        "--fail-list-sources-on",
        type=int,
        default=None,
        help="1-based list_sources call index that returns an error.",
    )
    parser.add_argument(
        "--fail-error-message",
        type=str,
        default=None,
        help="Error message returned when fail-list-sources-on triggers.",
    )
    parser.add_argument(
        "--rate-limit-list-sources",
        type=str,
        default=None,
        help="Inject HTTP 429 on list_sources (<times> or <call_index>:<times>).",
    )
    parser.add_argument(
        "--rate-limit-tool",
        action="append",
        default=[],
        help="Inject HTTP 429 on first call of a tool (<tool>:<times>). Repeatable.",
    )
    parser.add_argument(
        "--rate-limit-call",
        action="append",
        default=[],
        help="Inject HTTP 429 on a specific call (<tool>:<call_index>:<times>). Repeatable.",
    )
    parser.add_argument(
        "--rate-limit-rpc-error",
        action="store_true",
        default=None,
        help="Emit rate-limit errors as JSON-RPC errors instead of isError tool results.",
    )
    parser.add_argument(
        "--bad-schema",
        type=str,
        choices=sorted(BAD_SCHEMA_MODES),
        default=None,
        help="Inject a malformed response schema mode.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=None,
        help="Optional per-tool-call delay in seconds.",
    )
    parser.add_argument(
        "--stderr-text",
        type=str,
        default=None,
        help="Write synthetic text to stderr when serving.",
    )
    parser.add_argument(
        "--exit-code",
        type=int,
        default=None,
        help="Process exit code returned by the fake server.",
    )
    parser.add_argument(
        "--fail-on-startup",
        action="store_true",
        default=None,
        help="Exit immediately on startup after writing --stderr-text if set.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m memfw_adapter_notebook_catalog.fake``."""

    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    base_fixture = (
        FakeFixture.from_file(args.fixture)
        if args.fixture is not None
        else FakeFixture.from_mapping()
    )

    extra_rl: dict[str, int] = {}
    if args.rate_limit_list_sources is not None:
        key, times = _parse_rate_limit_list_sources_arg(args.rate_limit_list_sources)
        extra_rl[key] = times
    for spec in args.rate_limit_tool:
        key, times = _parse_rate_limit_tool_arg(spec)
        extra_rl[key] = times
    for spec in args.rate_limit_call:
        key, times = _parse_rate_limit_tool_arg(spec)
        extra_rl[key] = times

    fixture = base_fixture.with_overrides(
        notebook_page_size=args.notebook_page_size,
        source_page_size=args.source_page_size,
        advertise_write_tools=True if args.advertise_write_tools is True else None,
        fail_list_sources_on=args.fail_list_sources_on,
        fail_error_message=args.fail_error_message,
        extra_rate_limit_calls=extra_rl or None,
        rate_limit_as_rpc_error=True if args.rate_limit_rpc_error is True else None,
        bad_schema_mode=args.bad_schema,
        delay_seconds=args.delay_seconds,
        stderr_text=args.stderr_text,
        exit_code=args.exit_code,
        fail_on_startup=True if args.fail_on_startup is True else None,
    )

    server = FakeNotebookMcpServer(fixture, call_log_path=args.call_log)
    return server.serve()


__all__ = [
    "BAD_SCHEMA_MODES",
    "MAX_PAGE_SIZE",
    "PROTOCOL_VERSION",
    "RATE_LIMIT_ERROR_TEXT",
    "RATE_LIMIT_RPC_CODE",
    "RATE_LIMIT_RPC_DATA",
    "RATE_LIMIT_RPC_MESSAGE",
    "READ_TOOL_NAMES",
    "SERVER_INFO",
    "WRITE_TOOL_NAMES",
    "FakeFixture",
    "FakeNotebookMcpServer",
    "main",
    "make_synthetic_fixture",
]


if __name__ == "__main__":
    raise SystemExit(main())
