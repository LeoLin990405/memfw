"""Small stdlib smoke suite reusable against another catalog-v1 implementation."""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Callable
from typing import Any


def run_contract_suite(module: Any = None) -> list[str]:
    """Return failure messages; an empty list means every smoke check passed."""

    api = importlib.import_module("memfw_catalog_contract") if module is None else module
    failures: list[str] = []

    def check(name: str, call: Callable[[], bool]) -> None:
        try:
            if not call():
                failures.append(name)
        except Exception as exc:  # alternative implementations get a useful failure
            failures.append(f"{name}: {type(exc).__name__}")

    check("note_to_kh", lambda: api.normalize_object_ref("note:a.md#H") == "kh:a.md#H")
    check("note_part", lambda: api.normalize_object_ref("note:a.md#H#2") == "note:a.md#H#2")
    check(
        "edge_roundtrip",
        lambda: api.object_ref_to_edge(api.object_ref_from_edge("m-1")) == "m-1",
    )
    check(
        "ambiguous_legacy",
        lambda: api.parse_object_ref("app:session@1") is None,
    )
    check(
        "event_tag_only",
        lambda: (
            api.is_change_event({"tags": ("fleet_path:feedback-change-event-x",)})
            and not api.is_change_event({"type": "change-event", "tags": ()})
        ),
    )
    check(
        "tombstone",
        lambda: (
            api.admit(
                {
                    "ref": "mem:m-1",
                    "kind": "memory",
                    "tombstone": {
                        "ref": "mem:m-1",
                        "reason": "gone",
                        "time": "2026-01-01T00:00:00Z",
                    },
                },
                "strict",
            ).reason
            == "tombstone"
        ),
    )
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--module", default="memfw_catalog_contract")
    args = parser.parse_args()
    failures = run_contract_suite(importlib.import_module(args.module))
    for failure in failures:
        print(f"FAIL {failure}")
    print(f"{len(failures)} failed")
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
