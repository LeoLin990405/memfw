"""The v0.8.2 golden of the delete_cascade_followups acceptance suite.

Produced by running ``cascade_followups_capture.py`` on ``v0.8.2``
(4438e615) with py3.14 and with py3.11; the two captures were byte-identical.
sha256 of the captured JSON (``json.dumps(..., ensure_ascii=False, indent=2,
sort_keys=True)`` plus a newline): b21a79cc868799bb43f057d768db50263cdd6f8ac754ac3422d646d149b368c4.

Do not edit by hand.  Regenerate on the baseline commit and paste the result.
"""

from __future__ import annotations

from typing import Any

GOLDEN: dict[str, Any] = {
    "closed_delete": {
        "False": {
            "delete": {"err": "", "out": "Deleted m-del; rollback is unavailable\n", "rc": 0},
            "recover": {"err": "", "out": '{"reconciled_memory_ids": []}\n', "rc": 0},
        },
        "false": {
            "delete": {"err": "", "out": "Deleted m-del; rollback is unavailable\n", "rc": 0},
            "recover": {"err": "", "out": '{"reconciled_memory_ids": []}\n', "rc": 0},
        },
        "no": {
            "delete": {"err": "", "out": "Deleted m-del; rollback is unavailable\n", "rc": 0},
            "recover": {"err": "", "out": '{"reconciled_memory_ids": []}\n', "rc": 0},
        },
        "off": {
            "delete": {"err": "", "out": "Deleted m-del; rollback is unavailable\n", "rc": 0},
            "recover": {"err": "", "out": '{"reconciled_memory_ids": []}\n', "rc": 0},
        },
    },
    "default_without_projection": {
        "delete": {"err": "", "out": "Deleted m-del; rollback is unavailable\n", "rc": 0},
        "pending_1_after": "---\n"
        "title: Synthetic pending candidate\n"
        "status: target-deleted\n"
        "related:\n"
        "- m-del\n"
        "target_deleted:\n"
        "- m-del\n"
        "---\n"
        "\n"
        "A staged note that names the erased "
        "memory. It names mem:m-del.\n",
        "recover": {"err": "", "out": '{"reconciled_memory_ids": []}\n', "rc": 0},
    },
    "fail_state_delete_rc": {
        "dir_0000": 0,
        "file_0000": 0,
        "identity": 0,
        "not_sqlite": 0,
        "symlink": 0,
    },
    "other_step_failure": {
        "delete": {
            "err": "warning: some derived stores may still carry the "
            "deleted memory (related); run `memfw forget residue "
            "<id>`\n",
            "out": "Deleted m-del; rollback is unavailable\n",
            "rc": 0,
        }
    },
    "residue_closed_related_unreadable": {
        "residue": {
            "err": "",
            "out": "{\n"
            '  "checks": [\n'
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "index"\n'
            "    },\n"
            "    {\n"
            '      "error": "unreadable",\n'
            '      "present": true,\n'
            '      "remedy": "memfw '
            'memory-related-build",\n'
            '      "residue": true,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "related"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "corroboration"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "usage"\n'
            "    },\n"
            "    {\n"
            '      "present": true,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {\n'
            '        "history": 0\n'
            "      },\n"
            '      "store": "vault"\n'
            "    }\n"
            "  ],\n"
            '  "clean": false,\n'
            '  "memory_id": "m-del",\n'
            '  "residue": [\n'
            '    "related"\n'
            "  ],\n"
            '  "state": "deleted"\n'
            "}\n",
            "rc": 1,
        }
    },
    "residue_closed_with_projection": {
        "residue": {
            "err": "",
            "out": "{\n"
            '  "checks": [\n'
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "index"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "related"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "corroboration"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "usage"\n'
            "    },\n"
            "    {\n"
            '      "present": true,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {\n'
            '        "history": 0\n'
            "      },\n"
            '      "store": "vault"\n'
            "    }\n"
            "  ],\n"
            '  "clean": true,\n'
            '  "memory_id": "m-del",\n'
            '  "residue": [],\n'
            '  "state": "deleted"\n'
            "}\n",
            "rc": 0,
        }
    },
    "residue_default": {
        "residue": {
            "err": "",
            "out": "{\n"
            '  "checks": [\n'
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "index"\n'
            "    },\n"
            "    {\n"
            '      "origin": "default",\n'
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "related"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "corroboration"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "usage"\n'
            "    },\n"
            "    {\n"
            '      "origin": "default",\n'
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "catalog"\n'
            "    },\n"
            "    {\n"
            '      "origin": "default",\n'
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "bm25s"\n'
            "    },\n"
            "    {\n"
            '      "present": true,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {\n'
            '        "marked": 1,\n'
            '        "pending": 0,\n'
            '        "unreadable": 0\n'
            "      },\n"
            '      "store": "candidates"\n'
            "    },\n"
            "    {\n"
            '      "present": true,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {\n'
            '        "history": 0\n'
            "      },\n"
            '      "store": "vault"\n'
            "    }\n"
            "  ],\n"
            '  "clean": true,\n'
            '  "memory_id": "m-del",\n'
            '  "residue": [],\n'
            '  "state": "deleted"\n'
            "}\n",
            "rc": 0,
        }
    },
    "residue_related_unreadable": {
        "residue": {
            "err": "warning: some derived stores could not be "
            "read (related: permission_denied); they "
            "count as residue\n",
            "out": "{\n"
            '  "checks": [\n'
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "index"\n'
            "    },\n"
            "    {\n"
            '      "error": "unverified",\n'
            '      "origin": "default",\n'
            '      "present": true,\n'
            '      "reason": "permission_denied",\n'
            '      "remedy": "memfw '
            'memory-related-build",\n'
            '      "residue": true,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "related"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "corroboration"\n'
            "    },\n"
            "    {\n"
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "usage"\n'
            "    },\n"
            "    {\n"
            '      "origin": "default",\n'
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "catalog"\n'
            "    },\n"
            "    {\n"
            '      "origin": "default",\n'
            '      "present": false,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {},\n'
            '      "store": "bm25s"\n'
            "    },\n"
            "    {\n"
            '      "present": true,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {\n'
            '        "marked": 1,\n'
            '        "pending": 0,\n'
            '        "unreadable": 0\n'
            "      },\n"
            '      "store": "candidates"\n'
            "    },\n"
            "    {\n"
            '      "present": true,\n'
            '      "residue": false,\n'
            '      "retained": false,\n'
            '      "rows": {\n'
            '        "history": 0\n'
            "      },\n"
            '      "store": "vault"\n'
            "    }\n"
            "  ],\n"
            '  "clean": false,\n'
            '  "memory_id": "m-del",\n'
            '  "residue": [\n'
            '    "related"\n'
            "  ],\n"
            '  "state": "deleted"\n'
            "}\n",
            "rc": 1,
        }
    },
    "target": "m-del",
}
