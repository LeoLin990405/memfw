"""Synthetic vaults and an offline host for the fleet-vault sync tests.

Nothing here reads a real vault. ``SyncHost`` runs a sync script unchanged under
a temporary ``HOME``: ``ssh`` and ``rsync`` are stubs that map the remote paths
onto a local directory, so no test opens a connection.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from memfw.core.models import EventKind
from memfw.core.repository import Repository
from memfw.index import MemoryIndex

ROOT = Path(__file__).resolve().parents[1]
SOURCES = (ROOT / "src", ROOT / "packages" / "memfw-catalog-contract" / "src")
CANDIDATE = ROOT / "scripts" / "fleet-vault-sync.sh"
LEGACY = ROOT / "tests" / "fixtures" / "fleet_vault_sync" / "legacy-fleet-vault-sync.sh"
#: Pins the negative control: an edit that repairs its fault would make T02 empty.
LEGACY_SHA256 = "1db5dfc0b2360f96160f644b403bf45ab18b58ae90178dcaa147af29cf978ae7"

_RSYNC_STUB = """#!/bin/bash
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    -e) shift 2; continue ;;
    --rsync-path=*) shift; continue ;;
    authority.example:*) args+=("$FAKE_REMOTE${1#authority.example:}") ;;
    *) args+=("$1") ;;
  esac
  shift
done
exec "$REAL_RSYNC" "${args[@]}"
"""
_SSH_STUB = """#!/bin/bash
cmd="${!#}"
eval "${cmd//\\/srv/$FAKE_REMOTE/srv}"
"""


def write_memories(directory: Path, bodies: dict[str, str]) -> None:
    """Replace ``directory`` with one valid Markdown memory per entry."""

    scratch = directory.parent / f".{directory.name}-scratch"
    repository = Repository(scratch)
    repository.init()
    for memory_id, body in bodies.items():
        repository.add(memory_id, body, memory_id=memory_id)
    if directory.exists():
        shutil.rmtree(directory)
    shutil.copytree(scratch / "memories", directory)
    shutil.rmtree(scratch)


def add_memory(root: Path, memory_id: str, body: str) -> str:
    """Commit a real CREATE into the vault at ``root``, as an author does; return its event hash.

    Not an access: from then on the chain's last word on the memory is "it exists, with
    the hash of exactly the file this leaves in ``memories/``".
    """

    Repository(root).add(memory_id, body, memory_id=memory_id)
    created = [event for event in Repository(root).events() if event.memory_id == memory_id]
    assert [event.kind for event in created] == [EventKind.CREATE]
    return created[0].event_hash


def append_access(root: Path, count: int, *, memory_id: str = "m0") -> list[str]:
    """Commit ``count`` access events the way a search does; return their hashes."""

    repository = Repository(root)
    return [
        repository.capture_event(
            EventKind.MEMORY_ACCESS,
            actor="mechanism",
            details={"memory_id": memory_id, "operation": "fts_retrieve"},
        ).event_hash
        for _ in range(count)
    ]


def hashes(root: Path) -> list[str]:
    """The whole logical chain, read by memfw itself (not by the code under test)."""

    return [event.event_hash for event in Repository(root).events()]


def search_ids(root: Path, query: str) -> set[str]:
    return {row[0] for row in MemoryIndex(root / "index.sqlite3").search(query)}


class SyncHost:
    def __init__(self, base: Path) -> None:
        self.home = base / "home"
        self.data = self.home / ".local" / "share" / "memfw"
        self.vault = self.data / "fleet-vault"
        self.state = self.data / "fleet-vault-sync-state"
        self.remote = base / "remote"
        self.view = self.remote / "srv" / "view"
        self.authority = self.remote / "srv" / "authority"
        self.stubs = base / "stubs"

        Repository(self.view).init()  # a derived view has a valid but empty chain
        concepts = self.authority / "concepts"
        concepts.mkdir(parents=True)
        (concepts / "alpha.md").write_text("# alpha\n", encoding="utf-8")
        (self.authority / "_candidates" / "remember").mkdir(parents=True)
        (self.authority / "_candidates" / "remember" / "from-authority.md").write_text("a\n")

        (self.data / "vault").mkdir(parents=True)
        (self.data / "vault" / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
        rsync = shutil.which("rsync")
        assert rsync is not None
        self.rsync = rsync
        python = sys.executable
        self.venv = self.data / "venv"
        venv = self.venv / "bin"
        self._script(
            venv / "memfw",
            f"#!/bin/bash\nexec '{python}' -c 'from memfw.cli import app; app()' \"$@\"\n",
        )
        # The installed venv has memfw in site-packages; here it comes from
        # PYTHONPATH, which -I would drop.
        self._script(
            venv / "python",
            f'#!/bin/bash\n[ "$1" = -I ] && shift\nexec \'{python}\' "$@"\n',
        )
        self._script(self.stubs / "rsync", _RSYNC_STUB)
        self._script(self.stubs / "ssh", _SSH_STUB)

    @staticmethod
    def _script(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def publish_view(
        self, bodies: dict[str, str], *, copies: Mapping[str, Path] | None = None
    ) -> None:
        """Replace what the authority serves.

        A ``copies`` entry goes into the view with the bytes of the live file and an
        mtime a minute older. Rendering the memory again for the view would give it
        another timestamp, so another hash than the CREATE on record says. The older
        mtime is what makes the pull move the file: the sync seeds its staging copy
        from the live memories, and rsync takes a file for current when size and
        mtime agree.
        """

        write_memories(self.view / "memories", bodies)
        for memory_id, live in (copies or {}).items():
            copy = self.view / "memories" / f"{memory_id}.md"
            shutil.copyfile(live, copy)
            older = int(live.stat().st_mtime) - 60
            os.utime(copy, (older, older))

    def run(self, script: Path, *arguments: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "PYTHONPATH": os.pathsep.join(map(str, SOURCES)),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "en_US.UTF-8",
            "FAKE_REMOTE": str(self.remote),
            "FLEET_SYNC_VENV": str(self.venv),
            "FLEET_SYNC_VIEW_SRC": "authority.example:/srv/view/",
            "FLEET_SYNC_CONCEPTS_SRC": "authority.example:/srv/authority/concepts/",
            "FLEET_SYNC_CAND_REMOTE": "authority.example:/srv/authority/_candidates",
            "FLEET_SYNC_NOTES_ENDPOINT": "http://127.0.0.1:9/mcp",
            "REAL_RSYNC": self.rsync,
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            **extra,
        }
        return subprocess.run(
            ["/bin/bash", str(script), *arguments],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
