"""Outbound URL policy for admin-supplied provider and SMTP targets.

The gateway and tracker may call URLs configured by an administrator.  This is
still a trust boundary: a mistaken or malicious target must not reach loopback,
link-local, private, or cloud-metadata services unless the operator explicitly
opts a provider into private networking (for a local Ollama/vLLM server).
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

BLOCKED_HOSTNAMES = {
    "metadata",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data",
}


class OutboundURLError(ValueError):
    """The URL is not allowed by the outbound policy."""


def _is_forbidden_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def validate_url(url: str, *, allow_private: bool = False, resolve: bool = True) -> str:
    """Validate and normalise an outbound HTTP(S) URL.

    Set ``resolve=False`` only for tests or for a URL whose hostname is not
    available locally.  Production callers should resolve and reject forbidden
    addresses.  Redirects must be passed through this function again.
    """
    raw = (url or "").strip()
    if not raw:
        raise OutboundURLError("URL is empty")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"}:
        raise OutboundURLError("only http and https URLs are allowed")
    if not parts.hostname:
        raise OutboundURLError("URL has no hostname")
    if parts.username or parts.password:
        raise OutboundURLError("URL must not contain credentials")
    hostname = parts.hostname.lower().rstrip(".")
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(".metadata.google.internal"):
        raise OutboundURLError("cloud metadata hostnames are blocked")
    if hostname in {"localhost", "localhost.localdomain"} and not allow_private:
        raise OutboundURLError("loopback hostnames are blocked")
    if not resolve:
        return raw
    try:
        infos = socket.getaddrinfo(hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise OutboundURLError(f"hostname does not resolve: {hostname}") from exc
    addresses = {info[4][0] for info in infos}
    if not addresses:
        raise OutboundURLError(f"hostname does not resolve: {hostname}")
    for value in addresses:
        try:
            address = ipaddress.ip_address(str(value).split("%", 1)[0])
        except ValueError as exc:
            raise OutboundURLError(f"invalid resolved address: {value}") from exc
        if _is_forbidden_ip(address) and not allow_private:
            raise OutboundURLError(
                f"target {hostname} resolves to a private, loopback, or metadata address"
            )
    return raw


def validate_redirect(location: str, *, current: str, allow_private: bool = False) -> str:
    """Resolve a redirect target relative to ``current`` and validate it."""
    from urllib.parse import urljoin

    return validate_url(urljoin(current, location), allow_private=allow_private)
