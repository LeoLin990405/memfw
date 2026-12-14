class MemfwError(Exception):
    """Base error for user-correctable vault operations."""


class IntegrityError(MemfwError):
    pass


class PendingTransactionError(IntegrityError):
    """Raised when a vault read is blocked by an unresolved pending transaction."""


class NotFoundError(MemfwError):
    pass


class DeletedContentUnavailable(MemfwError):
    pass


class SearchIndexUnavailableError(MemfwError):
    pass
