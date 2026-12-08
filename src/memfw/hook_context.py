"""Local, read-only assembly and text projection for the native hooks."""

from __future__ import annotations

import json
import os
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import yaml

from .context.writeback import WRITEBACK_SCHEMA
from .core.errors import MemfwError
from .core.models import MemoryDocument
from .core.repository import Repository
from .hook_state import HookFailure, is_agent_path
from .ports.context import PACK_VERSION_RE
from .ports.privacy import legacy_default_from_config
from .ports.reference.usage import NullUsageSink
from .ports.types import MEMORY_ID_RE, PATH_REF_RE, check_name
from .ports.usage import UsageSink
from .projection import Lifecycle, ProjectionError, lifecycle_source_from_config, parse_meta_index
from .runtime.recall_wiring import RecallWiring
from .runtime.runtime import Runtime
from .runtime.usage import RuntimeOptions, options_from_config
from .runtime.vault_yaml import VaultYamlSnapshot
from .usage import SqliteUsageSink, projection_path

_END = "<!-- memfw:end -->\n"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


@contextmanager
def _open_directory(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(path, _DIR_FLAGS, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _read_regular(directory: int, name: str) -> bytes:
    with os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("not a standalone regular file")
        return stream.read()


class _HookRepository(Repository):
    """Use the Markdown readers without following links or consulting the event log."""

    def read_vault_file(self, path: Path) -> bytes:
        relative = path.relative_to(self.root)
        if not relative.name or ".." in relative.parts or is_agent_path(relative):
            raise ValueError("invalid vault-relative path")
        with ExitStack() as stack:
            directory = stack.enter_context(_open_directory(self.root))
            for component in relative.parts[:-1]:
                directory = stack.enter_context(_open_directory(component, parent=directory))
            return _read_regular(directory, relative.name)

    @contextmanager
    def _memory_directory(self) -> Iterator[int]:
        with (
            _open_directory(self.root) as vault,
            _open_directory("memories", parent=vault) as memories,
        ):
            yield memories

    def list(self) -> list[MemoryDocument]:
        self.assert_no_pending()
        documents = []
        try:
            with self._memory_directory() as memories:
                for name in sorted(os.listdir(memories)):
                    if not name.endswith(".md"):
                        continue
                    try:
                        raw = _read_regular(memories, name)
                        documents.append(self.parse(raw.decode("utf-8"), expected_id=name[:-3]))
                    except (MemfwError, OSError, ValueError):
                        continue
        except FileNotFoundError:
            pass
        return documents

    def read_context_bytes(self, memory_id: str) -> bytes:
        self.assert_no_pending()
        if not MEMORY_ID_RE.fullmatch(memory_id):
            raise ValueError("invalid memory id")
        with self._memory_directory() as memories:
            return _read_regular(memories, f"{memory_id}.md")

    def get(self, memory_id: str) -> MemoryDocument:
        return self.parse(self.read_context_bytes(memory_id).decode("utf-8"), expected_id=memory_id)

    def read_config(self) -> dict[str, Any]:
        raw = yaml.safe_load(self.read_vault_file(self.config_path))
        return self._validate_config_mapping(raw)


def _hook_usage_sink(root: Path) -> UsageSink:
    """The snapshot-reading usage store, or none when its path is refused.

    0.8.1 refuses a projection path that leaves the data root (a symlinked or
    settings-linked directory); the hook then has no usage evidence instead of
    failing the whole context.
    """

    try:
        path = projection_path(root, home=Path.home().resolve())
    except (MemfwError, OSError, ValueError):
        return NullUsageSink()
    return SqliteUsageSink(path, snapshot_reads=True)


class _HookRuntime(Runtime):
    def __init__(
        self, repository: _HookRepository, config: dict[str, Any], clearance: frozenset[str]
    ) -> None:
        self._hook_repository = repository
        self._hook_options = options_from_config(config)
        self._hook_lifecycle_source = lifecycle_source_from_config(config, repository.root)
        super().__init__(
            repository.root,
            tenant="",
            allowed_sources=(),
            clearance=clearance,
            legacy_privacy_snapshot=legacy_default_from_config(config),
            preserve_privacy_presence=True,
            embedder=None,
            entity_enabled=False,
            context_cache=False,
            usage_sink=_hook_usage_sink(repository.root),
        )

    def options(self, *, vault_yaml: VaultYamlSnapshot | None = None) -> RuntimeOptions:
        # The hook's own no-follow config read decides; a 0.8.1 request
        # snapshot (fix A) never overrides it.
        del vault_yaml
        return self._hook_options

    def configured_lifecycle(
        self, repository: Repository | None = None, *, wiring: RecallWiring | None = None,
    ) -> Lifecycle | None:
        del wiring
        source = self._hook_lifecycle_source
        if source is None:
            return None
        try:
            raw = self._hook_repository.read_vault_file(source)
            return Lifecycle(meta=parse_meta_index(json.loads(raw)))
        except (OSError, ProjectionError, ValueError):
            return Lifecycle(unreadable=True)


def _check_local_config(config: dict[str, Any]) -> None:
    runtime = config.get("runtime")
    for section in (config, runtime):
        if not isinstance(section, dict):
            continue
        backend = section.get("backend")
        if isinstance(backend, dict):
            backend = backend.get("type") or backend.get("kind") or backend.get("url")
        if isinstance(backend, str) and backend.strip().lower() not in ("", "local", "filesystem"):
            raise HookFailure("remote_not_allowed")


def _without_controls(text: str) -> str:
    """Drop control and format characters, keeping LF so a later line can still be multiline."""

    return "".join(
        char for char in text if char == "\n" or unicodedata.category(char) not in ("Cc", "Cf")
    )


def _body(text: str) -> str:
    """Escape comment delimiters and preserve only LF among control characters."""

    return _without_controls(text).replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def _continuation(text: str, *, indent: str = "  ") -> str:
    return _body(text).replace("\n", "\n" + indent)


def _present_text(value: object) -> str | None:
    """No field line when the value is empty after control characters are removed.

    Whitespace-only values already emit nothing. A value that is only bells,
    zero-width characters, or spaces around those used to pass the whitespace
    check and then render as an empty ``text:`` line.
    """

    if isinstance(value, str) and _without_controls(value).strip():
        return value
    return None


def _ref(value: str) -> str:
    if not PATH_REF_RE.fullmatch(value):
        raise ValueError("invalid reference")
    return value


def _capped(header: str, blocks: list[str], footer: str, max_bytes: int, omitted: int = 0) -> str:
    """Keep the longest prefix of whole blocks, including any required marker."""

    limits = [0]
    fixed_size = len((header + footer + _END).encode("utf-8"))
    for block in blocks:
        limits.append(limits[-1] + len(block.encode("utf-8")))

    for kept in range(len(blocks), -1, -1):
        removed = len(blocks) - kept + omitted
        marker = f"<!-- memfw:truncated items={removed} -->\n" if removed else ""
        if fixed_size + limits[kept] + len(marker) <= max_bytes:
            return header + "".join(blocks[:kept]) + footer + marker + _END
    raise ValueError("context envelope too large")


def _render_start(payload: dict[str, Any], max_bytes: int) -> str:
    version = payload["pack_version"]
    if not PACK_VERSION_RE.fullmatch(version):
        raise ValueError("invalid pack version")
    header = f"<!-- memfw:context phase=start pack={version} -->\n"
    degraded = []
    blocks = []
    for slot in payload["slots"]:
        name = check_name(slot["name"])
        if "degraded" in slot:
            degraded.append(name)
            continue
        truncated = set(slot.get("truncated_ids", ()))
        heading = f"## {name}\n"
        for entry in slot["entries"]:
            if entry["id"] in truncated:
                continue
            blocks.append(f"{heading}- [{_ref(entry['id'])}] {_continuation(entry['text'])}\n")
            heading = ""
    footer = f"<!-- memfw:degraded-slots {','.join(degraded)} -->\n" if degraded else ""
    # Engine truncated_ids are already absent from ``blocks``. Q32's ``n`` counts
    # only entries this render dropped to stay inside ``max_bytes``.
    return _capped(header, blocks, footer, max_bytes)


def _render_closing(payload: dict[str, Any], max_bytes: int) -> str:
    writeback = payload["writeback"]
    if writeback["schema"] != WRITEBACK_SCHEMA or writeback["advisory"] is not True:
        raise ValueError("invalid writeback envelope")
    generator = check_name(writeback["generator"])
    header = f"<!-- memfw:writeback advisory=true generator={generator} -->\n"
    blocks = []
    for suggestion in writeback["suggestions"]:
        kind = check_name(suggestion["kind"])
        tool = check_name(suggestion["tool"])
        lines = [f"- kind={kind} tool={tool}\n"]
        for field in ("hint", "text"):
            value = _present_text(suggestion.get(field))
            if value is not None:
                lines.append(f"  {field}: {_continuation(value, indent='    ')}\n")
        evidence = " ".join(_ref(ref) for ref in suggestion["evidence"])
        lines.append(f"  evidence: {evidence or '(none)'}\n")
        blocks.append("".join(lines))
    return _capped(header, blocks, "", max_bytes)


def build_context(
    *,
    root: Path,
    agent: str,
    phase: str,
    clearance: frozenset[str],
    session_ref: str | None,
    max_bytes: int,
    fail_phase: str | None = None,
) -> str:
    """Assemble and fully render one context before any caller emits it."""

    try:
        repository = _HookRepository(root)
        if is_agent_path(repository.root):
            raise HookFailure("vault_unreadable")
        config = repository.read_config()
    except (MemfwError, OSError, TypeError, ValueError, yaml.YAMLError):
        raise HookFailure("vault_unreadable") from None
    _check_local_config(config)
    try:
        if fail_phase == "assemble":
            raise RuntimeError("injected assembly failure")
        runtime = _HookRuntime(repository, config, clearance)
        if phase not in ("start", "closing") or not runtime.context_extended_enabled():
            raise HookFailure("context_unavailable")
        # `--max-bytes` is a rendered UTF-8 cap, not a context token budget.
        # Passing it as limit_tokens dropped control-character entries that
        # still fit after rendering, and a large cap returned more than the
        # default MCP memory_context call. Truncation is the longest prefix
        # of this same call, applied in the renderer below.
        payload = runtime.memory_context(
            v=2,
            phase=phase,
            policy="strict",
            session_ref=session_ref,
            app=agent,
            repository_factory=lambda: repository,
            record_metering=False,
        )
        if payload.get("phase") != phase:
            raise HookFailure("context_unavailable")
    except HookFailure:
        raise
    except ValueError as exc:
        if str(exc).startswith("invalid_argument:"):
            raise HookFailure("context_unavailable") from None
        raise HookFailure("context_error") from None
    except Exception:  # noqa: BLE001 - hook callers receive fixed reason codes
        raise HookFailure("context_error") from None

    try:
        if fail_phase == "render":
            raise RuntimeError("injected rendering failure")
        render = _render_start if phase == "start" else _render_closing
        return render(payload, max_bytes)
    except HookFailure:
        raise
    except Exception:  # noqa: BLE001 - no partial output or exception text to the caller
        raise HookFailure("internal") from None
