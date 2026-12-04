"""Replace filesystem and network locations in status labels."""

from __future__ import annotations

import ipaddress
import re
import socket

_ABSOLUTE_PATH = re.compile(r"(?:^|:)[/\\]|(?:^|:)[A-Za-z]:[/\\]")
_DNS_NAME = re.compile(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]{1,62}\.?", re.IGNORECASE)
_BRACKETED_ADDRESS = re.compile(r"(?:^|:)\[([^\]]+)\](?::[0-9]+)?$")
_SECRET_PREFIX = re.compile(r"(?:^|[:/])(?:sk[-]|gh[pousr]_|akia)", re.IGNORECASE)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def status_location_marker(value: str) -> str | None:
    if value.lower().startswith("file://"):
        return "<root>"
    if "://" in value:
        return "<host>"
    if _ABSOLUTE_PATH.search(value):
        return "<root>"
    if len(value) > 256:
        return None
    for part in value.split("/"):
        address = _BRACKETED_ADDRESS.search(part)
        if _is_ip(address[1] if address else part):
            return "<host>"
        # Provider prefixes such as 'deepseek:' can precede an IPv6 label.
        for separator in re.finditer(":", part):
            suffix = part[separator.end():]
            if ":" in suffix and _is_ip(suffix):
                return "<host>"
    hostname = socket.gethostname().casefold()
    local_aliases = {"localhost", hostname, hostname.partition(".")[0]}
    for label in re.split(r"[:/]", value):
        if label.casefold() in local_aliases or _DNS_NAME.fullmatch(label):
            return "<host>"
        if "." in label and _is_ip(label.rstrip(".")):
            return "<host>"
    return None


def status_secret_prefix(value: str) -> bool:
    return _SECRET_PREFIX.search(value) is not None
