"""Live transport stub. The default refuses to open a connection."""

from __future__ import annotations


def network_disabled(url: str, body: bytes) -> None:
    """Reject a network send. Tests and the default runner use this."""

    raise ValueError("network_disabled")


__all__ = ["network_disabled"]
