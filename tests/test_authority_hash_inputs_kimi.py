"""The two authority-head input forms share one contract algorithm."""

from __future__ import annotations

import hashlib

from memfw_catalog_contract import authority_content_head, authority_content_head_from_hashes


def test_authority_head_raw_and_prehashed_inputs_are_identical() -> None:
    files = [("b", b"beta"), ("a", b"alpha")]
    hashed = [(name, hashlib.sha256(raw).hexdigest()) for name, raw in files]

    assert authority_content_head(files, "meta-hash") == authority_content_head_from_hashes(
        hashed, "meta-hash"
    )
    assert authority_content_head(files) == authority_content_head_from_hashes(hashed)
