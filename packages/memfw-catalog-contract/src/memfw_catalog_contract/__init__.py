"""memfw catalog-v1 public contract; no runtime dependencies or I/O."""

from .admission import (
    DEFAULT_CHANGE_EVENT_PREFIX,
    AdmissionProfile,
    Verdict,
    admit,
    classify_privacy,
    is_change_event,
    normalize_privacy,
)
from .fingerprints import (
    authority_content_head,
    authority_content_head_from_hashes,
    check_embedder,
    embedder_fingerprint,
)
from .models import Link, ObjectRecord, ProjectionRecord, Tombstone
from .refs import (
    ObjectRef,
    normalize_object_ref,
    object_ref_from_edge,
    object_ref_to_edge,
    parse_object_ref,
)

__version__ = "0.1.0"
CONTRACT = {
    "name": "catalog-v1",
    "version": "1.0",
    "package_version": __version__,
    "api": "memfw_catalog_contract",
}

__all__ = [
    "CONTRACT",
    "DEFAULT_CHANGE_EVENT_PREFIX",
    "AdmissionProfile",
    "Link",
    "ObjectRecord",
    "ObjectRef",
    "ProjectionRecord",
    "Tombstone",
    "Verdict",
    "admit",
    "authority_content_head",
    "authority_content_head_from_hashes",
    "check_embedder",
    "classify_privacy",
    "embedder_fingerprint",
    "is_change_event",
    "normalize_object_ref",
    "normalize_privacy",
    "object_ref_from_edge",
    "object_ref_to_edge",
    "parse_object_ref",
]
