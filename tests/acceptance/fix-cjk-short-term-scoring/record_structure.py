# ruff: noqa: E501
#!/usr/bin/env python3
"""Record the answers of the modes that must ignore a malformed `search` block.

    python record_structure.py <out.json> [--arm NAME]

The script is **not** a test.  It runs on whatever ref is on PYTHONPATH and
records, for each of the two malformed shapes of the spec scenario「search 段不是
映射」and each of the three modes that must ignore it (`fts`、`multihop`、
`two_stage`), the `memory_search` answer on the suite's golden vault.  Two
independent vaults must agree, otherwise the recording is refused.

Nothing outside the temporary directory is read or written; HOME/XDG are
redirected into it and every `MEMFW_*` / proxy variable is removed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import _cjk_env as cjk_env  # noqa: E402
import _cjk_matrix as cjk_matrix  # noqa: E402
import _cjk_surface as surface  # noqa: E402
import _cjk_vault as cjk_vault  # noqa: E402

#: The two malformed shapes the spec scenario names.
SHAPES: tuple[str, ...] = ("top-level-search", "search-fts")

#: The modes that must ignore the structure problem ("行为与 0.8.1 相同").
MODES: tuple[str, ...] = ("fts", "multihop", "two_stage")

QUERY = cjk_vault.SPEC_QUERY
LIMIT = 10


def _scrub_process_environment() -> None:
    for name in list(os.environ):
        if name in cjk_env.PROXY_VARS or (name.startswith("MEMFW_") and name not in cjk_env.KEEP_VARS):
            os.environ.pop(name, None)


def _apply(vault: Path, shape: str) -> None:
    if shape == "top-level-search":
        cjk_vault.set_top_level_search(vault, "nonsense")
    else:
        cjk_vault.set_non_mapping_fts(vault, '"x"')


def _record(root: Path) -> dict[str, dict[str, object]]:
    vault = root / "golden"
    env = cjk_env.child_env(cjk_env.fake_home(root))
    cjk_vault.build_vault(vault, list(cjk_vault.GOLDEN_MEMORIES), env=env)
    out: dict[str, dict[str, object]] = {}
    for shape in SHAPES:
        _apply(vault, shape)
        try:
            for mode in MODES:
                call = cjk_matrix.search_text(vault, QUERY, setting=None, limit=LIMIT, mode=mode)
                text, _ = surface.normalise_timing(call.text)
                text, _ = surface.normalise_metrics(text)
                out[f"{shape}/{mode}"] = {
                    "is_error": bool(call.is_error),
                    "sha256": surface.digest(text),
                    "bytes": len(text.encode("utf-8")),
                    "ids": [] if call.is_error else call.ids,
                }
        finally:
            cjk_vault.clear_search_block(vault)
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--arm", default="baseline")
    arguments = parser.parse_args()

    _scrub_process_environment()
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    with tempfile.TemporaryDirectory(prefix="cjk-structure-") as first, tempfile.TemporaryDirectory(
        prefix="cjk-structure-"
    ) as second:
        run_a = _record(Path(first))
        run_b = _record(Path(second))

    problems = [
        f"{key}: 两次录制不一致（{run_a[key]} / {run_b[key]}）"
        for key in sorted(run_a)
        if run_a[key] != run_b.get(key)
    ]
    if problems:
        print("结构金样录制不确定，不能使用:", file=sys.stderr)
        for item in problems:
            print("  " + item, file=sys.stderr)
        return 2

    payload = {
        "arm": arguments.arm,
        "env": cjk_matrix.env_key(),
        "shapes": list(SHAPES),
        "modes": list(MODES),
        "query": QUERY,
        "limit": LIMIT,
        "requests": len(run_a),
        "matrix": run_a,
    }
    Path(arguments.output).write_text(
        json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"recorded arm={payload['arm']} env={payload['env']} requests={payload['requests']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
