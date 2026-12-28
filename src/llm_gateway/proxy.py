"""Working out a caller's address when the gateway sits behind reverse proxies.

``X-Forwarded-For`` is a list each proxy appends to: ``client, proxy1, proxy2``.
Anyone can send the header, so an entry is only worth believing when it was
appended by a proxy the operator has named in ``GATEWAY_TRUSTED_PROXIES``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address

Network = IPv4Network | IPv6Network

#: Used when the server gives no peer address at all (for example a Unix socket).
UNKNOWN = "unknown"
_MAX_LENGTH = 64


def _parse(text: str) -> IPv4Address | IPv6Address | None:
    """Read ``1.2.3.4``, ``1.2.3.4:port``, ``2001:db8::1`` or ``[2001:db8::1]:port``."""
    text = text.strip()
    if text.startswith("["):
        text = text[1:].partition("]")[0]
    elif text.count(":") == 1:
        text = text.partition(":")[0]
    try:
        address = ip_address(text)
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_trusted(address: IPv4Address | IPv6Address | None, trusted: Sequence[Network]) -> bool:
    if address is None:
        return False
    return any(address.version == net.version and address in net for net in trusted)


def _label(text: str) -> str:
    """A bounded, canonical bucket name for one address as written."""
    address = _parse(text)
    if address is not None:
        return str(address)
    return text.strip().lower()[:_MAX_LENGTH] or UNKNOWN


def client_address(
    peer: str | None, forwarded_for: Iterable[str], trusted: Sequence[Network]
) -> str:
    """Return the address to hold responsible for a request. Never raises.

    Args:
        peer: Address of the connection itself, as the server reports it.
        forwarded_for: Every ``X-Forwarded-For`` header value on the request.
        trusted: Proxies whose appended entries are believed.

    The header is ignored unless ``peer`` is trusted. Then the list is read from
    the right, skipping trusted proxies, and the first other entry is the
    answer: it was written by a trusted proxy about whoever connected to it.
    Anything further left was supplied by that caller and is not believed. If
    every entry is a trusted proxy the leftmost one is used; with no entries at
    all, the peer.
    """
    if peer is None or not peer.strip():
        return UNKNOWN
    if not trusted or not _is_trusted(_parse(peer), trusted):
        return _label(peer)
    entries = [part for value in forwarded_for for part in value.split(",") if part.strip()]
    for entry in reversed(entries):
        if not _is_trusted(_parse(entry), trusted):
            return _label(entry)
    return _label(entries[0]) if entries else _label(peer)
