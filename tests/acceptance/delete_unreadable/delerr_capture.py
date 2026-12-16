"""Record the v0.8.2 goldens of the delete_unreadable suite (not a test).

Run it with the interpreter and PYTHONPATH of the commit to record, e.g. in a
throwaway checkout of ``v0.8.2``::

    PYTHONPATH=<checkout>/src:<checkout>/packages/*/src... \\
    MEMFW_BIN=<venv>/bin/memfw <venv>/bin/python delerr_capture.py <outdir>

It builds the same synthetic worlds the tests build (delerr_support), runs the
same commands and prints one JSON object: ``{key: {"rc", "stdout",
"stderr"}}`` plus ``_meta`` (memfw --version, python version).  The values in
delerr_goldens.py were pasted from this output; README.md records the run.

Every permission it changes is restored before the next step, and the output
directory is made removable again at the end.
"""

from __future__ import annotations

import json
import platform
import sys
from collections.abc import Callable
from pathlib import Path

from delerr_support import (
    ABSENT_ID,
    TARGET_ID,
    World,
    make_removable,
    prepare_concept_0000,
    prepare_dangling,
    prepare_dir_0000,
    prepare_keep_0000,
    prepare_link_into_locked_dir,
    prepare_plain,
    prepare_read_only_dir,
)


def _shape(run: object) -> dict[str, object]:
    return {"rc": run.rc, "stdout": run.out, "stderr": run.err}  # type: ignore[attr-defined]


def _apply(world: World, memory_id: str = TARGET_ID) -> object:
    return world.memfw("delete", memory_id, "--apply", "-r", str(world.vault))


def capture(outdir: Path) -> dict[str, object]:
    results: dict[str, object] = {}

    def fresh(name: str) -> World:
        return World(outdir / name).build()

    # Scenario 10: dry-run then apply on the same plain vault.
    world = fresh("plain")
    prepare_plain(world)()
    results["plain_dry_run"] = _shape(
        world.memfw("delete", TARGET_ID, "--dry-run", "-r", str(world.vault))
    )
    results["plain_apply"] = _shape(_apply(world))

    # Scenario 11: an id that is not in the vault.
    world = fresh("nonexistent")
    results["nonexistent_apply"] = _shape(_apply(world, ABSENT_ID))

    # Scenario 3: m-keep 0000, delete (fails on v0.8.2 too), restore, delete again.
    world = fresh("after_restore")
    prepare_keep_0000(world)()
    _apply(world)
    world.restore()
    results["after_restore_apply"] = _shape(_apply(world))

    simple: dict[str, Callable[[World], Callable[[], None]]] = {
        "concept_0000_apply": prepare_concept_0000,
        "dir_0000_apply": prepare_dir_0000,
        "dangling_apply": prepare_dangling,
        # The two below are the "py3.14 on v0.8.2" goldens of requirement 2.
        "link_into_locked_dir_apply": prepare_link_into_locked_dir,
        "read_only_dir_apply": prepare_read_only_dir,
    }
    for key, prepare in simple.items():
        world = fresh(key)
        lock = prepare(world)
        lock()
        try:
            results[key] = _shape(_apply(world))
        finally:
            world.restore()

    version = World(outdir / "version").memfw("--version")
    results["_meta"] = {
        "memfw_version": version.out.strip(),
        "python": platform.python_version(),
    }
    return results


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: delerr_capture.py <empty output directory>", file=sys.stderr)
        return 2
    outdir = Path(sys.argv[1])
    outdir.mkdir(parents=True, exist_ok=False)
    try:
        print(json.dumps(capture(outdir), ensure_ascii=False, indent=2, sort_keys=True))
    finally:
        make_removable(outdir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
