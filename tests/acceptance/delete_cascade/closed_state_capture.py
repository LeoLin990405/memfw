"""Capture the closed-state (delete.cascade_derived: false) behaviour.

With the switch off, the delivery commit must behave exactly like the
baseline: same stdout, same stderr, same exit codes, derived stores untouched,
candidate files untouched, and no derived-store registry written.

This module is both importable (the tests use capture_closed_state) and
runnable, so the golden file can be regenerated from any commit:

    python closed_state_capture.py > closed-state-golden.json

Run it on the BASELINE to produce the golden, then let the suite compare every
other commit against it.

Normalisation, and why it is needed (all of it is volatile on the baseline
against itself, so masking it cannot hide a regression):

* the sandbox paths are replaced by placeholders, in both the written and the
  macOS-resolved spelling;
* catalog build prints elapsed_seconds, a wall-clock measurement;
* the candidate is staged through the MCP server, which has no clock or id
  injection, so its path, ids, timestamps and content hash differ per run.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from delete_cascade_support import (
    FIXED_NOW,
    FIXED_SEED,
    REFERENCING_CANDIDATE_BODY,
    REFERENCING_CANDIDATE_TITLE,
    TARGET_ID,
    Sandbox,
    capture_step,
    sha256_tree,
)


def _store_digests(sandbox: Sandbox) -> dict[str, str]:
    digests: dict[str, str] = {
        "related": sha256_tree(sandbox.related_db()),
        "catalog": sha256_tree(sandbox.catalog_db()),
    }
    builds = sandbox.bm25s_build_dirs()
    digests["bm25s"] = sha256_tree(builds[0]) if builds else "absent"
    return digests


def capture_closed_state(sandbox: Sandbox) -> dict[str, Any]:
    """Run the closed-state scenario and return a comparable record."""

    kw = {"now": FIXED_NOW, "seed": FIXED_SEED}

    sandbox.init_vault(**kw)
    sandbox.add_target_and_control(**kw)
    sandbox.set_cascade(False)
    sandbox.build_related(**kw)
    sandbox.build_catalog(**kw)
    sandbox.build_bm25s()
    sandbox.mcp_remember(
        content=REFERENCING_CANDIDATE_BODY,
        title=REFERENCING_CANDIDATE_TITLE,
        related=[TARGET_ID],
        privacy="public",
    )

    steps: list[dict[str, Any]] = []

    steps.append(
        {"step": "memory-related-build", **capture_step(sandbox.build_related(**kw), sandbox)}
    )
    steps.append(
        {"step": "catalog-build", **capture_step(sandbox.build_catalog(**kw), sandbox)}
    )

    before = _store_digests(sandbox)
    candidate_before = {
        path.name: path.read_bytes() for path in sandbox.candidate_files()
    }

    steps.append({"step": "delete", **capture_step(sandbox.delete(TARGET_ID, **kw), sandbox)})
    steps.append(
        {"step": "candidates", **capture_step(sandbox.candidates(**kw), sandbox)}
    )
    docs = sandbox.bm25s_docs()
    steps.append(
        {
            "step": "forget-residue",
            **capture_step(
                sandbox.residue(
                    TARGET_ID,
                    "--related-db",
                    str(sandbox.related_db()),
                    "--catalog-db",
                    str(sandbox.catalog_db()),
                    "--bm25s-manifest",
                    str(docs[0]),
                    **kw,
                ),
                sandbox,
            ),
        }
    )

    after = _store_digests(sandbox)
    candidate_after = {
        path.name: path.read_bytes() for path in sandbox.candidate_files()
    }

    return {
        "steps": steps,
        "related_unchanged": before["related"] == after["related"],
        "catalog_unchanged": before["catalog"] == after["catalog"],
        "bm25s_unchanged": before["bm25s"] == after["bm25s"],
        "candidate_bytes_unchanged": candidate_before == candidate_after,
        "derived_dir_exists": sandbox.derived_registry_dir().exists(),
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="closed-state.") as raw:
        record = capture_closed_state(Sandbox(Path(raw) / "sandbox"))
    sys.stdout.write(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
