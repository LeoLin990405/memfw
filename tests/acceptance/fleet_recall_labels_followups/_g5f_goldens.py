"""Values recorded on v0.8.2 for the comparisons the spec makes against it.

Recorded with ``G5F_RECORD=1`` (see README) on the v0.8.2 commit below, with
the same requests the tests make.  ``*_sha256`` values are SHA-256 digests of
the normalised text (only the top-level ``elapsed_ms`` replaced by 0; the
initialize line with ``serverInfo.version`` masked).
"""

from __future__ import annotations

from typing import Any

#: The v0.8.2 commit the values below were recorded on.
RECORDED_AT = "4438e615a4101b458a3a5213ad396710e2806d48"

V082_GOLDENS: dict[str, Any] = {
    "s3_2/m-row1/recall_labels": [
        "open_question:q-alpha",
        "open_question:q-edge",
        "conflicted",
    ],
    "s5_2/recall/normalized_sha256": (
        "9469d8db3a9a3091ae4bb978309ce39930a11b28f135f86a83738af8d52a177e"
    ),
    "s5_3/recall/any/1/normalized_sha256": (
        "5ddeae74f8971e6a57c554cc845bbfa45aa5c0be76d1eb8393a3aec32fec7d13"
    ),
    "s5_3/recall/any/20/normalized_sha256": (
        "209539bfdc351a9d4773bd3b706f33762a6e9e66bbdbb227528863991142b7f9"
    ),
    "s5_3/recall/progress/1/normalized_sha256": (
        "586f2ad2b42198f3afe2707a5db090befc486b10b9ef190a3389233456a51c7b"
    ),
    "s5_3/recall/progress/20/normalized_sha256": (
        "fa173f9e5c34ff21988f3e95ea7562c131e4e826a70c1fe52e4e96e6325b31c0"
    ),
    "s7_1/recall/any/1/normalized_sha256": (
        "f8a24a8fec3a0b3b398eb1d8a3f77c99ac8bf504ba747b43dd2f013294dea743"
    ),
    "s7_1/recall/any/20/normalized_sha256": (
        "75f9817632e43ec3e4404b126a9e88d10e8598f72dbd5ae6a62f46a93521abfa"
    ),
    "s7_1/recall/progress/1/normalized_sha256": (
        "90a4c96f0e39f3caaa885f0a237eff0e6a6c7af32b3830033fd2e6bdbc2ae006"
    ),
    "s7_1/recall/progress/20/normalized_sha256": (
        "51e8039d8e8ba6af1d60e33bbea24ac17c43a2b9108884a2b4f4e95d96bf9adb"
    ),
    "s7_2/native_memory_search/normalized_sha256": (
        "4aeb3f019b43bc37663db88e70e9e8c6537dc7f74a314b1ed49902d738931fb2"
    ),
    "s7_3/cli_show": {
        "rc": 2,
        "stdout_lines": [],
        "stderr_lines": [
            "Usage: memfw show [OPTIONS] {memory_id}\n",
            "Try 'memfw show --help' for help.\n",
            ("╭─ Error ──────────────────────────────────────────────────────────────────────╮\n"),
            ("│ Invalid value: Vault has a pending transaction; run `memfw recover` first    │\n"),
            ("╰──────────────────────────────────────────────────────────────────────────────╯\n"),
        ],
    },
    "s7_3/native_memory_get": (
        '{"jsonrpc": "2.0", "id": 101, "result": {"content": [{"t'
        'ype": "text", "text": "A pending transaction needs expli'
        'cit `memfw recover`"}], "isError": true}}\n'
    ),
    "supp/tools_list/compat/sha256": (
        "b700dd7c8d2c53f5626a0992b0bf9f8456551e2ed25e9a702f1eebfa1930b29c"
    ),
    "supp/initialize/compat/masked_sha256": (
        "bdf7f53d11965c99a63d6f7ee3cc1f8af9c82a9726535be3fe815f68baadd918"
    ),
    "supp/memory_status/compat/sha256": (
        "808f032eafd654d37bb4a292ab7ab254d37b347a475d2b9ff4ec289b43067515"
    ),
    "supp/tools_list/native/sha256": (
        "7b681a6226edb58d144a04e5ce53d5234e05857f17bf981aa09e3e9927292fac"
    ),
    "supp/initialize/native/masked_sha256": (
        "bdf7f53d11965c99a63d6f7ee3cc1f8af9c82a9726535be3fe815f68baadd918"
    ),
}
