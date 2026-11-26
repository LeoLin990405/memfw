"""Shadow SQLite catalogue rebuilt from L0 metadata."""

from .builder import BuildResult, CatalogBuilder, CatalogError, LegacyConflictError
from .registration import projection_health, record_projection, retrieval_health
from .store import catalog_status, export_bytes, export_catalog, export_hash

__version__ = "0.1.0"

__all__ = [
    "BuildResult",
    "CatalogBuilder",
    "CatalogError",
    "LegacyConflictError",
    "catalog_status",
    "export_bytes",
    "export_catalog",
    "export_hash",
    "projection_health",
    "record_projection",
    "retrieval_health",
]
