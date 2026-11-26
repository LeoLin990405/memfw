"""Shared fixtures for the conversations-v3 acceptance suite.

Subject under test
------------------
The unified conversation store of the memfw recall line: the public
``memfw.conversations`` surface, the ``memfw.history.sources`` reader
registry, the ``SqliteStoreSource`` every format shares, and the
``ConversationRecallProvider``.

Normative document
------------------
``$MEMFW_INBOX/contracts/conversations-v3.md`` -- only its
clauses are used here; the implementation is never read.

Everything is synthetic
-----------------------
The suite invents an agent that does not exist -- ``acceptance-fake`` --
with its own JSONL layout, writes a reader for it, registers that reader and
ingests two invented sessions.  That is exactly the proof contract section 6
asks for: *registering a reader is enough*.  No real agent session store,
vault, note tree or private evaluation set is read, and nothing leaves the
machine.

Why the fixtures do not import ``memfw``
-----------------------------------------
The baseline ref has no ``memfw.conversations`` at all.  Every fixture here
therefore only touches the filesystem, and the module import happens inside
the test body through :func:`require_module`.  That keeps the baseline run a
clean set of failures instead of a collection error.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

#: The invented agent of contract section 6.
FAKE_AGENT = "acceptance-fake"

#: The invented agent's home-relative root.
FAKE_ROOT = ".acceptance-fake/sessions"

#: The session ids the invented agent stores.
FAKE_SESSION_ID = "sess-1"

#: The other invented agent, used to check the per-app visibility rules.
OTHER_AGENT = "acceptance-other"

#: The other invented agent's session id.
OTHER_SESSION_ID = "sess-2"

#: The term every invented turn carries.
TERM = "zephyr"

#: A secret-shaped string: the store must withhold turns like this one.
SECRET_TEXT = "sk" "-abcdef0123456789abcdef"

#: The vault configuration that turns conversation sharing on.
VAULT_YAML = """schema_version: 1
conversation_share:
  enabled: true
"""


class FakeReader:
    """A reader for the invented ``acceptance-fake`` agent.

    The format is one JSON object per file with a ``session_id`` and a list
    of ``turns`` -- a layout no real agent uses.  The reader implements
    exactly the two methods of the ``Reader`` protocol: :meth:`sessions` and
    :meth:`read`.
    """

    agent = FAKE_AGENT
    default_roots = [FAKE_ROOT]

    def sessions(self, root: Path) -> Iterator[Any]:
        """Yield one locator per JSONL file under ``root``."""
        from memfw.history.sources.base import SessionLocator

        for path in sorted(Path(root).glob("*.jsonl")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            yield SessionLocator(
                agent=self.agent,
                path=path,
                key=f"{self.agent}:{raw['session_id']}",
                session_id=raw["session_id"],
                fingerprint=f"fp-{raw['session_id']}",
            )

    def read(self, locator: Any, *, after: int = -1) -> Iterator[Any]:
        """Yield the records after ``after``, in offset order."""
        from memfw.history.sources.base import ConversationRecord

        raw = json.loads(Path(locator.path).read_text(encoding="utf-8"))
        for offset, turn in enumerate(raw["turns"]):
            if offset <= after:
                continue
            yield ConversationRecord(
                agent=self.agent,
                session_id=raw["session_id"],
                offset=offset,
                turn=offset,
                role=turn["role"],
                text=turn["text"],
                timestamp=turn["ts"],
                cwd=turn.get("cwd", "/synthetic/project"),
                project=turn.get("project", "synthetic"),
                model=turn.get("model", "fake-model"),
                origin=turn.get("origin", "interactive"),
                parent_session=turn.get("parent_session", ""),
            )


class OtherReader(FakeReader):
    """The same invented format under a second invented agent name."""

    agent = OTHER_AGENT
    default_roots = [".acceptance-other/sessions"]


@dataclass(frozen=True)
class Conversations:
    """The synthetic conversation setup of one test."""

    home: Path
    source_root: Path
    other_source_root: Path
    vault_root: Path
    store_path: Path


def _write_session(root: Path, session_id: str, turns: list[dict[str, Any]]) -> None:
    """Write one invented session file into ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    payload = {"session_id": session_id, "turns": turns}
    (root / f"{session_id}.jsonl").write_text(
        json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
    )


@pytest.fixture
def synthetic_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Conversations:
    """The synthetic files of the invented agents -- no ``memfw`` import.

    ``HOME`` is pointed at the temporary directory: the share looks its
    worker state up under ``$HOME/.local/share/memfw``, and the repository's
    own ``tests/real_home_guard.py`` fails any test that touches the real
    per-user data dir.  Isolating ``HOME`` keeps the suite hermetic *and*
    keeps the guard happy.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    source_root = home / FAKE_ROOT
    other_source_root = home / ".acceptance-other" / "sessions"

    _write_session(
        source_root,
        FAKE_SESSION_ID,
        [
            {
                "role": "user",
                "text": f"{TERM} 的合成会话",
                "ts": "2026-01-01T00:00:00Z",
            },
            {
                "role": "assistant",
                "text": f"{TERM} 的合成回答",
                "ts": "2026-01-01T00:01:00Z",
            },
        ],
    )
    _write_session(
        other_source_root,
        OTHER_SESSION_ID,
        [
            {
                "role": "user",
                "text": f"{TERM} 的另一条合成会话",
                "ts": "2026-01-02T00:00:00Z",
            }
        ],
    )

    vault_root = home / "vault"
    vault_root.mkdir(parents=True, exist_ok=True)
    (vault_root / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")

    return Conversations(
        home=home,
        source_root=source_root,
        other_source_root=other_source_root,
        vault_root=vault_root,
        store_path=home / "store.sqlite3",
    )


def require_module(dotted: str) -> Any:
    """Import ``dotted`` inside a test body, failing cleanly when absent."""
    import importlib

    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        pytest.fail(f"本 ref 没有该模块: {dotted} ({exc})")


#: Every registry write :func:`register_reader` made during the current test,
#: as ``(registry, key, previous value or _MISSING)``.  The autouse fixture
#: below undoes them after each test.
_MISSING = object()
_REGISTRY_WRITES: list[tuple[dict, str, Any]] = []


@pytest.fixture(autouse=True)
def _restore_reader_registry() -> Iterator[None]:
    """Undo the invented readers after each test.

    ``READERS`` is process-global: without this, ``acceptance-fake`` and
    ``acceptance-other`` stayed registered and leaked into every later test
    in the same pytest process.  Nothing is imported here (see the module
    docstring); only writes recorded by :func:`register_reader` are reverted.
    """
    yield
    while _REGISTRY_WRITES:
        registry, key, previous = _REGISTRY_WRITES.pop()
        if previous is _MISSING:
            registry.pop(key, None)
        else:
            registry[key] = previous


def register_reader(reader_class: Any) -> Any:
    """Register an invented reader in the public registry and return an instance."""
    sources = require_module("memfw.history.sources")

    _REGISTRY_WRITES.append(
        (sources.READERS, reader_class.agent, sources.READERS.get(reader_class.agent, _MISSING))
    )
    sources.READERS[reader_class.agent] = reader_class
    return reader_class()


def ingest(setup: Conversations, reader_class: Any = FakeReader) -> Any:
    """Ingest the invented sessions into a fresh store and return the counts."""
    require_module("memfw.history.sources")
    history = require_module("memfw.history.conversations")
    base = require_module("memfw.history.sources.base")

    reader = register_reader(reader_class)
    root = setup.source_root if reader_class.agent == FAKE_AGENT else setup.other_source_root
    store = history.ConversationStore(setup.store_path)
    counts = store.ingest(reader, [base.StoreRoot(path=root, origin="interactive")])
    return counts


def build_share(
    setup: Conversations, caller: str = "acceptance", policy_config: dict | None = None
) -> Any:
    """Ingest the invented sessions and open a share over them."""
    conversations = require_module("memfw.conversations")
    require_module("memfw.history.sources")

    register_reader(FakeReader)
    register_reader(OtherReader)
    history = require_module("memfw.history.conversations")
    base = require_module("memfw.history.sources.base")

    store = history.ConversationStore(setup.store_path)
    store.ingest(FakeReader(), [base.StoreRoot(path=setup.source_root, origin="interactive")])
    store.ingest(
        OtherReader(), [base.StoreRoot(path=setup.other_source_root, origin="interactive")]
    )

    if policy_config is not None:
        vault_yaml = setup.vault_root / "vault.yaml"
        lines = ["schema_version: 1", "conversation_share:", "  enabled: true"]
        for key, value in sorted(policy_config.items()):
            lines.append(f"  {key}: {value}")
        vault_yaml.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return conversations.open_share(setup.vault_root, caller, store=setup.store_path)


def memfw_binary() -> str:
    """Return the ``memfw`` executable of the ref under test."""
    candidate = os.environ.get("MEMFW_BIN")
    if candidate and Path(candidate).exists():
        return candidate
    found = shutil.which("memfw")
    if found:
        return found
    pytest.skip("找不到 memfw 可执行文件（设置 MEMFW_BIN 或把 memfw 放进 PATH）")


def run_cli(*args: str) -> tuple[int, str, str]:
    """Run ``memfw`` with ``args`` and return ``(returncode, stdout, stderr)``."""
    completed = subprocess.run(
        [memfw_binary(), *args], capture_output=True, text=True, env=os.environ.copy()
    )
    return completed.returncode, completed.stdout, completed.stderr
