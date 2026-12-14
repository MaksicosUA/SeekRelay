from __future__ import annotations

import ipaddress

import httpcore
import pytest

from seekrelay._netguard import BlockedAddressError, GuardedBackend, is_public_address

PUBLIC = ["8.8.8.8", "1.1.1.1", "93.184.215.14", "2606:4700:4700::1111", "2001:4860:4860::8888"]
NOT_PUBLIC = [
    "0.0.0.0",
    "0.1.2.3",
    "10.0.0.1",
    "100.64.0.1",
    "100.127.255.254",
    "127.0.0.1",
    "127.1.2.3",
    "169.254.169.254",
    "172.16.0.1",
    "172.31.255.255",
    "192.0.0.1",
    "192.0.0.170",
    "192.0.2.1",
    "192.88.99.1",
    "192.168.1.1",
    "198.18.0.1",
    "198.51.100.1",
    "203.0.113.1",
    "224.0.0.1",
    "239.255.255.250",
    "240.0.0.1",
    "255.255.255.255",
    "::",
    "::1",
    "::127.0.0.1",
    "::ffff:127.0.0.1",
    "::ffff:10.0.0.1",
    "::ffff:169.254.169.254",
    "64:ff9b::7f00:1",
    "64:ff9b::a9fe:a9fe",
    "64:ff9b:1::1",
    "100::1",
    "2001::1",
    "2001:db8::1",
    "2002:7f00:1::1",
    "2002:808:808::1",
    "fc00::1",
    "fd12:3456::1",
    "fe80::1",
    "fe80::1%1",
    "fec0::1",
    "ff02::1",
]


@pytest.mark.parametrize("address", [*PUBLIC, "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_public_addresses_pass(address: str) -> None:
    assert is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", NOT_PUBLIC)
def test_other_addresses_are_refused(address: str) -> None:
    assert not is_public_address(ipaddress.ip_address(address))


class Recorder(httpcore.AsyncNetworkBackend):
    def __init__(self, fail: set[str] | None = None) -> None:
        self.calls: list[tuple[str, int]] = []
        self.fail = fail or set()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.calls.append((host, port))
        if host in self.fail:
            raise httpcore.ConnectError("refused")
        return httpcore.AsyncMockStream([])

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError

    async def sleep(self, seconds):
        pass


def answers(*replies: list[str]):
    """A resolver that gives each reply in turn: the second answer is the rebinding one."""
    queue = list(replies)

    async def resolver(host: str, port: int):
        return [ipaddress.ip_address(a) for a in queue.pop(0)]

    return resolver


async def test_connects_to_the_checked_address() -> None:
    inner = Recorder()
    backend = GuardedBackend(resolver=answers(["93.184.215.14"]), inner=inner)
    await backend.connect_tcp("example.com", 443)
    assert inner.calls == [("93.184.215.14", 443)]


async def test_rebinding_cannot_change_the_address() -> None:
    # Each connection resolves once; the address checked is the address connected to.
    inner = Recorder()
    backend = GuardedBackend(resolver=answers(["93.184.215.14"], ["127.0.0.1"]), inner=inner)
    await backend.connect_tcp("rebind.example", 80)
    with pytest.raises(BlockedAddressError):
        await backend.connect_tcp("rebind.example", 80)
    assert inner.calls == [("93.184.215.14", 80)]


async def test_one_private_address_refuses_the_name() -> None:
    inner = Recorder()
    backend = GuardedBackend(resolver=answers(["93.184.215.14", "10.0.0.5"]), inner=inner)
    with pytest.raises(BlockedAddressError) as info:
        await backend.connect_tcp("mixed.example", 443)
    assert inner.calls == []
    assert "mixed" not in str(info.value) and "10.0" not in str(info.value)


async def test_a_port_outside_the_list_is_refused_before_resolving() -> None:
    inner = Recorder()
    backend = GuardedBackend(resolver=answers(), inner=inner)
    with pytest.raises(BlockedAddressError):
        await backend.connect_tcp("example.com", 6379)
    assert inner.calls == []


async def test_the_next_address_is_tried_when_one_fails() -> None:
    inner = Recorder(fail={"93.184.215.14"})
    backend = GuardedBackend(resolver=answers(["93.184.215.14", "1.1.1.1"]), inner=inner)
    await backend.connect_tcp("example.com", 443)
    assert inner.calls == [("93.184.215.14", 443), ("1.1.1.1", 443)]


async def test_a_name_that_does_not_resolve_is_a_connect_error() -> None:
    async def resolver(host: str, port: int):
        raise OSError("Name or service not known")

    backend = GuardedBackend(resolver=resolver, inner=Recorder())
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("nowhere.invalid", 443)


async def test_unix_sockets_are_refused() -> None:
    with pytest.raises(BlockedAddressError):
        await GuardedBackend(inner=Recorder()).connect_unix_socket("/run/docker.sock")


@pytest.mark.parametrize("host", ["127.0.0.1", "2130706433", "0x7f.1", "127.1", "localhost", "::1"])
async def test_the_real_resolver_reads_numeric_forms_as_loopback(host: str) -> None:
    # getaddrinfo reads these as 127.0.0.1 (or ::1); the check sees the resolved address.
    inner = Recorder()
    with pytest.raises(BlockedAddressError):
        await GuardedBackend(inner=inner).connect_tcp(host, 80)
    assert inner.calls == []
