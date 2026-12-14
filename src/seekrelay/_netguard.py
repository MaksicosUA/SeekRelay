"""Connect only to public addresses.

The check runs where the socket is opened: the name is resolved here, every address it
resolves to must be public, and the connection goes to one of exactly those addresses. A
second DNS answer (DNS rebinding) cannot slip in between the check and the connection, and
a redirect is checked the same way because it opens its own connection.

Messages never name the host or the address: a URL handed to an agent may carry a token.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Collection, Iterable
from typing import Any

import httpcore

__all__ = [
    "DEFAULT_PORTS",
    "BlockedAddressError",
    "GuardedBackend",
    "is_public_address",
]

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[IPAddress]]]

DEFAULT_PORTS: frozenset[int] = frozenset({80, 443})

# Spelled out, because what ``is_global`` covers changed between Python 3.10 and 3.13.
_BLOCKED_V4 = tuple(
    ipaddress.IPv4Network(n)
    for n in (
        "0.0.0.0/8",  # "this network"
        "10.0.0.0/8",
        "100.64.0.0/10",  # carrier-grade NAT
        "127.0.0.0/8",
        "169.254.0.0/16",  # link-local, cloud metadata
        "172.16.0.0/12",
        "192.0.0.0/24",  # IETF protocol assignments
        "192.0.2.0/24",
        "192.88.99.0/24",  # 6to4 relay anycast
        "192.168.0.0/16",
        "198.18.0.0/15",  # benchmarking
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved, with 255.255.255.255
    )
)
_BLOCKED_V6 = tuple(
    ipaddress.IPv6Network(n)
    for n in (
        "::/8",  # unspecified, loopback, IPv4-compatible
        "64:ff9b:1::/48",  # local-use NAT64
        "100::/64",  # discard
        "2001::/23",  # IETF protocol assignments, with Teredo 2001::/32
        "2001:db8::/32",
        "2002::/16",  # 6to4
        "fc00::/7",  # unique local
        "fe80::/10",  # link-local
        "fec0::/10",  # site-local (deprecated)
        "ff00::/8",  # multicast
    )
)
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


class BlockedAddressError(Exception):
    """The URL leads to an address or port that SeekRelay does not connect to.

    ``reason`` is ``"blocked_address"`` or ``"blocked_port"``; the message names neither.
    """

    def __init__(self, message: str, reason: str = "blocked_address") -> None:
        super().__init__(message)
        self.reason = reason


def is_public_address(address: IPAddress) -> bool:
    """True when ``address`` is reachable on the public internet and nothing more."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id:
            return False
        mapped = address.ipv4_mapped
        if mapped is not None:
            return is_public_address(mapped)
        if address in _NAT64:  # DNS64 answers for IPv4-only hosts on IPv6-only networks
            return is_public_address(ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF))
        if any(address in net for net in _BLOCKED_V6):
            return False
    elif any(address in net for net in _BLOCKED_V4):
        return False
    return address.is_global and not address.is_multicast


async def resolve(host: str, port: int) -> list[IPAddress]:
    """Every address ``host`` resolves to, in the resolver's order, without duplicates."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    found: dict[IPAddress, None] = {}
    for _family, _type, _proto, _name, sockaddr in infos:
        # The scope of a link-local IPv6 address is not in sockaddr[0]; such an address
        # is refused anyway.
        found[ipaddress.ip_address(sockaddr[0])] = None
    return list(found)


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """An httpcore network backend that opens TCP connections to public addresses only.

    TLS is untouched: httpcore still sends the host name as SNI and checks the certificate
    against it, because only the socket's destination is chosen here.
    """

    def __init__(
        self,
        *,
        ports: Collection[int] = DEFAULT_PORTS,
        resolver: Resolver = resolve,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._ports = frozenset(ports)
        self._resolve = resolver
        self._inner = inner if inner is not None else httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if port not in self._ports:
            raise BlockedAddressError("the port is not allowed", "blocked_port")
        try:
            addresses = await asyncio.wait_for(self._resolve(host, port), timeout)
        except asyncio.TimeoutError:
            raise httpcore.ConnectTimeout("the name did not resolve in time") from None
        except OSError:
            raise httpcore.ConnectError("the name did not resolve") from None
        if not addresses:
            raise httpcore.ConnectError("the name did not resolve")
        # All or nothing: a name with one private address among public ones is a trick.
        if not all(is_public_address(a) for a in addresses):
            raise BlockedAddressError("the address is not public")
        error: Exception = httpcore.ConnectError("no address accepted the connection")
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    str(address),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddressError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)
