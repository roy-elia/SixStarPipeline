"""Network-boundary validation for scraper-provided source URLs."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlparse


async def validate_public_source_url(
    url: str,
    *,
    resolve_dns: bool = True,
    allowed_host_suffixes: frozenset[str] | None = None,
) -> None:
    """Reject local, private, credential-bearing, or non-HTTPS source URLs."""

    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("source URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("source URL must not contain embedded credentials")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("source URL must contain a hostname")
    normalized_host = hostname.rstrip(".").casefold()
    if normalized_host == "localhost" or normalized_host.endswith((".localhost", ".local")):
        raise ValueError("source URL hostname is not public")
    if allowed_host_suffixes and not any(
        normalized_host == suffix or normalized_host.endswith(f".{suffix}")
        for suffix in allowed_host_suffixes
    ):
        raise ValueError("source URL hostname is not trusted for this platform")

    try:
        literal_address = ipaddress.ip_address(normalized_host)
    except ValueError:
        literal_address = None
    if literal_address is not None:
        if not literal_address.is_global:
            raise ValueError("source URL address is not public")
        return

    if not resolve_dns:
        return

    addresses = await asyncio.to_thread(_resolve_host_addresses, normalized_host)
    if not addresses:
        raise ValueError("source URL hostname did not resolve")
    if any(not address.is_global for address in addresses):
        raise ValueError("source URL resolved to a non-public address")


def _resolve_host_addresses(hostname: str) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve all stream addresses for one hostname without returning raw DNS data."""

    try:
        records = socket.getaddrinfo(
            hostname,
            443,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ValueError("source URL hostname could not be resolved") from exc

    addresses: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for record in records:
        address_text = record[4][0]
        try:
            addresses.add(ipaddress.ip_address(address_text))
        except ValueError:
            continue
    return addresses
