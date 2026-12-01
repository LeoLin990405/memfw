"""Public error types shared by catalogue writers."""


class CatalogError(Exception):
    """A catalogue operation failed without changing the previous catalogue."""


class CatalogLockTimeoutError(CatalogError, TimeoutError):
    """Raised when `<db>.lock` cannot be acquired within the configured timeout."""
