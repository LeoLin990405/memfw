"""Cold-store publication is exclusive and survives publisher termination."""

import os
import stat
import subprocess
import sys
from pathlib import Path

from memfw.working.store import SqliteWorkingGraphStore, working_store_path


def test_interrupted_first_publication_allows_retry(tmp_path: Path) -> None:
    home, vault = tmp_path / "home", tmp_path / "vault"
    home.mkdir()
    vault.mkdir()
    path = working_store_path(vault, home=home)

    child = """
import os
import sys
from pathlib import Path
from memfw.working import store

path, vault, home = map(Path, sys.argv[1:])
if hasattr(store, "_publish_new_store"):
    publish = store._publish_new_store

    def finish(*args, **kwargs):
        publish(*args, **kwargs)
        os._exit(91)

    store._publish_new_store = finish
else:
    link = os.link

    def finish(src, dst, *args, **kwargs):
        link(src, dst, *args, **kwargs)
        if dst == path.name:
            os._exit(91)

    os.link = finish
graph = store.SqliteWorkingGraphStore(path, vault_root=vault, home=home)
graph.update(app="appx", session_ref="s1", ops=[
    {"op": "add", "id": "lost", "type": "finding", "text": "synthetic"}
])
"""
    interrupted = subprocess.run(
        [sys.executable, "-c", child, str(path), str(vault), str(home)],
        check=False,
        timeout=10,
    )
    assert interrupted.returncode == 91
    mode = path.lstat()
    assert mode.st_nlink == 1
    assert mode.st_uid == os.getuid()
    assert stat.S_IMODE(mode.st_mode) == 0o600
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]

    graph = SqliteWorkingGraphStore(path, vault_root=vault, home=home)
    assert graph.read(app="appx", session_ref="s1")["nodes"] == []
    result = graph.update(
        app="appx",
        session_ref="s1",
        ops=[{"op": "add", "id": "retried", "type": "finding", "text": "synthetic"}],
    )
    assert result["results"] == [{"index": 0, "ok": True}]
    assert [node["id"] for node in graph.read(app="appx", session_ref="s1")["nodes"]] == ["retried"]
