"""Replace filesystem and network locations in status labels."""

from __future__ import annotations

import ipaddress
import re
import socket

_ABSOLUTE_PATH = re.compile(r"(?:^|:)[/\\]|(?:^|:)[A-Za-z]:[/\\]")
_DNS_NAME = re.compile(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]{1,62}\.?", re.IGNORECASE)
_BRACKETED_ADDRESS = re.compile(r"(?:^|:)\[([^\]]+)\](?::[0-9]+)?$")
_SECRET_PREFIX = re.compile(r"(?:^|[:/])(?:sk[-]|gh[pousr]_|akia)", re.IGNORECASE)
# Google API keys: 'AIza' and a long tail. Case-sensitive so ordinary words stay.
_GOOGLE_KEY = re.compile(r"(?:^|[^A-Za-z0-9])AIza[0-9A-Za-z_-]{16,}")
# A port after a host label ('host-a:11434') and dotted-number shorthand ('127.1').
_PORT = re.compile(r"[0-9]{2,5}")
_HOST_LABEL = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.?", re.IGNORECASE)
_DOTTED_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}\.?")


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
    labels = re.split(r"[:/]", value)
    for index, label in enumerate(labels):
        if label.casefold() in local_aliases or _DNS_NAME.fullmatch(label):
            return "<host>"
        if "." in label and _is_ip(label.rstrip(".")):
            return "<host>"
        if index and _is_port(label, labels[index - 1]):
            return "<host>"
        if _DOTTED_NUMBER.fullmatch(label) and _is_short_ipv4(label.rstrip(".")):
            return "<host>"
    return None


def _is_port(label: str, previous: str) -> bool:
    """A port after a host: any port after a dotted host label ('box.lan:80'),
    otherwise 80, 443 or an unprivileged port that is not a year ('host-a:11434').

    Model tags such as 'llama3:70', 'yi:34' or 'gpt-4o:2024' stay.
    """
    if not _PORT.fullmatch(label) or int(label) > 65535:
        return False
    if _HOST_LABEL.fullmatch(previous):
        return True
    number = int(label)
    return number in (80, 443) or (number >= 1024 and not 1900 <= number <= 2099)


def _is_short_ipv4(label: str) -> bool:
    """Loopback shorthand an IPv4 resolver accepts: '127.1', '127.0.1'.

    Other dotted numbers ('3.5', '2.5.1') read as versions and stay.
    """
    parts = label.split(".")
    if parts[0] != "127" or any(len(part) > 10 for part in parts):
        return False
    try:
        socket.inet_aton(label)
    except OSError:
        return False
    return True


def status_secret_prefix(value: str) -> bool:
    return _SECRET_PREFIX.search(value) is not None or _GOOGLE_KEY.search(value) is not None
