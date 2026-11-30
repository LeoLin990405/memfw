"""Static contract case table for the privacy / tenant probes.

Derived from catalog-v1 §4 only; no implementation is imported here.
"""

from __future__ import annotations

from typing import Any

#: Marker for a frontmatter key that must be absent (``privacy=None`` writes
#: an explicit YAML null, which is a different contract case).
ABSENT = object()

BODY_TOKEN = "BODYSECRET"

# ---------------------------------------------------------------------------
# Contract expectations (static, derived from catalog-v1 §4, not from code)
# ---------------------------------------------------------------------------

#: id -> canonical privacy class that catalog-v1 §4 assigns to the record.
FIELD_CASES: dict[str, dict[str, Any]] = {
    "m-public": {"privacy": "public", "_class": "public"},
    "m-shared": {"privacy": "shared", "_class": "shared"},
    "m-fleet": {"privacy": "fleet", "_class": "shared"},
    "m-lp": {"privacy": "local-private", "_class": "local-private"},
    "m-private": {"privacy": "private", "_class": "unknown"},
    "m-secret": {"privacy": "secret", "_class": "unknown"},
    "m-absent": {"privacy": ABSENT, "_class": "public"},
    "m-empty": {"privacy": "", "_class": "public"},
    "m-none": {"privacy": "none", "_class": "public"},
    "m-null": {"privacy": None, "_class": "public"},
    "m-ws": {"privacy": "   ", "_class": "unknown"},
    "m-upper": {"privacy": "PUBLIC", "_class": "public"},
    "m-padded": {"privacy": " Public ", "_class": "public"},
}

TAG_CASES: dict[str, dict[str, Any]] = {
    # Tag classes are compared literally (Leo 2026-11-26): wrong case, an
    # empty class or a leading space is `unknown`, never `public`.
    "m-tag-lp": {"privacy": "public", "tags": ["privacy:local-private"], "_class": "local-private"},
    "m-tag-field-lp": {
        "privacy": "local-private",
        "tags": ["privacy:public"],
        "_class": "local-private",
    },
    "m-tag-badcase": {"privacy": "public", "tags": ["privacy:PUBLIC"], "_class": "unknown"},
    "m-tag-empty": {"privacy": "public", "tags": ["privacy:"], "_class": "unknown"},
    "m-tag-space": {"privacy": "public", "tags": ["privacy: public"], "_class": "unknown"},
    "m-tag-shared-case": {
        "privacy": "public",
        "tags": ["privacy:Shared"],
        "_class": "unknown",
    },
    "m-both": {"privacy": "public", "tags": ["privacy:shared"], "_class": "shared"},
    "m-sens-field": {
        "privacy": "public",
        "sensitivity": "private",
        # catalog-v1 §4: the special private -> local-private row is for a
        # `sensitivity:` TAG only; a sensitivity FIELD value `private` is unknown.
        "_class": "unknown",
    },
    "m-sens-tag": {
        "privacy": "public",
        "tags": ["sensitivity:private"],
        "_class": "local-private",
    },
    "m-sens-tag-pub": {
        "privacy": "local-private",
        "tags": ["sensitivity:public"],
        "_class": "local-private",
    },
    "m-sens-tag-secret": {
        "privacy": "public",
        "tags": ["sensitivity:secret"],
        "_class": "unknown",
    },
    "m-sens-upper": {
        "privacy": "public",
        "tags": ["sensitivity:PUBLIC"],
        "_class": "unknown",
    },
    "m-sens-space": {
        "privacy": "public",
        "tags": ["sensitivity: public"],
        "_class": "unknown",
    },
    "m-x-sens": {
        "privacy": "public",
        "tags": ["x-sensitivity:private"],
        "_class": "public",
    },
}

TENANT_CASES: dict[str, dict[str, Any]] = {
    "m-tenant-empty": {"privacy": "public", "tenant": "", "_class": "public"},
    "m-tenant-fleet": {"privacy": "public", "tenant": "fleet", "_class": "public"},
    "m-tenant-a": {"privacy": "public", "tenant": "tenant-a", "_class": "public"},
}

CASES: dict[str, dict[str, Any]] = {**FIELD_CASES, **TAG_CASES, **TENANT_CASES}

#: Records whose canonical class is not `public`; a `{public}` clearance must
#: never return them (catalog-v1 §4).
NOT_PUBLIC = frozenset(
    mid for mid, case in CASES.items() if case["_class"] != "public"
)
#: Records whose canonical class is `local-private` or `unknown`; no clearance
#: or off-host projection may return them (catalog-v1 §4, §6.3).
LOCAL_OR_UNKNOWN = frozenset(
    mid for mid, case in CASES.items() if case["_class"] in {"local-private", "unknown"}
)
#: Records whose canonical class is not `public`, tenant "" only.
NOT_PUBLIC_TENANT_EMPTY = frozenset(
    mid for mid in NOT_PUBLIC if CASES[mid].get("tenant", "") == ""
)
#: Privacy cases only (tenant ""), used where a path has no tenant filter.
LOCAL_OR_UNKNOWN_TENANT_EMPTY = frozenset(
    mid
    for mid in LOCAL_OR_UNKNOWN
    if CASES[mid].get("tenant", "") == ""
)

#: `memfw resolve` / `filter_resolved` use the legacy three-class vocabulary;
#: local-private and unknown are still spelled the same.
RESOLVE_PRIVACY_EXPECTED = {
    mid: CASES[mid]["_class"]
    for mid in CASES
    if CASES[mid]["_class"] in {"local-private", "unknown"}
}


