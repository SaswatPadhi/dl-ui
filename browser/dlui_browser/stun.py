"""An address server (STUN) in the container. A page can ask WebRTC for the browser's addresses
with the help of one, as captchas do; without a network it would get an error that no ordinary
browser shows. So the run's Firefox takes any server's name for this machine
(``network.dns.forceResolve``), and is answered here with its exit's address, which the host sees
anyway, after as long as the way there and back takes. Nothing leaves the container.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import random
import socket
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Where such servers listen: STUN's own ports, TURN's over TLS, Google's, Jitsi's, and those that
# get through firewalls
PORTS = (3478, 3479, 5349, 10000, 19302, 19305, 53, 80, 443)
COOKIE = 0x2112A442


@dataclass(frozen=True)
class Seen:
    """What an address server sees of a run: its exit's address (IPv4), ``trip`` seconds away
    (there and back)."""

    address: str
    trip: float


def answer(message: bytes, address: str, port: int) -> bytes | None:
    """To one asking for its address, from ``port`` (RFC 5389: a binding request); None to
    anything else."""
    if len(message) < 20 or struct.unpack_from(">HxxI", message) != (0x0001, COOKIE):
        return None
    where = int(ipaddress.IPv4Address(address)) ^ COOKIE
    mapped = struct.pack(">HHxBHI", 0x0020, 8, 1, port ^ (COOKIE >> 16), where)
    return struct.pack(">HHI", 0x0101, len(mapped), COOKIE) + message[8:20] + mapped


Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _plain(address: str | bytes) -> Address:
    """An address, an IPv4 one as that, however it's written (::ffff:127.0.0.1)."""
    ip = ipaddress.ip_address(address)
    return (ip.ipv4_mapped if ip.version == 6 else None) or ip


def _sockets() -> Iterator[tuple[Address, int, int]]:
    """This machine's UDP sockets: each one's address and port here, and its inode."""
    for table in ("/proc/net/udp", "/proc/net/udp6"):
        with contextlib.suppress(FileNotFoundError), open(table, encoding="ascii") as lines:
            next(lines)  # (the columns' names)
            for line in lines:
                columns = line.split()
                where, _, port = columns[1].partition(":")
                parts = [int(where[i : i + 8], 16) for i in range(0, len(where), 8)]
                address = _plain(struct.pack(f"={len(parts)}I", *parts))
                yield address, int(port, 16), int(columns[9])


def inode(host: str, port: int) -> int | None:
    """The inode of the UDP socket at an address and a port, which tells whose it is; None if
    there's none, or it can't be told which."""
    here = _plain(host)
    found = {
        inode
        for address, at, inode in _sockets()
        if at == port and (address == here or address.is_unspecified)
    }
    return found.pop() if len(found) == 1 else None


class _Server(asyncio.DatagramProtocol):
    def __init__(self, whose: Callable[[int | None], Seen | None]) -> None:
        self.whose = whose

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        asker = inode(*addr[:2])
        seen = self.whose(asker)
        said = seen and answer(data, seen.address, addr[1])

        def send() -> None:
            if inode(*addr[:2]) == asker:  # (not another's by now, at the same port)
                self.transport.sendto(said, addr)

        if said:
            late = seen.trip * random.uniform(1, 1.3)  # (never twice the same)
            asyncio.get_running_loop().call_later(late, send)


def _listener(port: int) -> socket.socket:
    """A socket that has a port to itself, on every address of this machine's, IPv4 and IPv6: a
    browser that got at it could else send others what they'd take for a server's word."""
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    except OSError:  # (a system without IPv6)
        sock, anywhere = socket.socket(socket.AF_INET, socket.SOCK_DGRAM), "0.0.0.0"
    else:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        anywhere = "::"
    try:
        sock.bind((anywhere, port))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


async def serve(
    whose: Callable[[int | None], Seen | None], ports: tuple[int, ...] = PORTS
) -> tuple[int, ...]:
    """Answer on this machine's own addresses. ``whose``: what's seen of the run that the socket
    with this inode is of (None: nothing's answered). The ports it has: a browser may hear those
    alone."""
    loop = asyncio.get_running_loop()
    had = []
    for port in ports:
        try:
            sock = _listener(port)
        except OSError as exc:  # (a port under 1024, where the container may not have those)
            log.warning("no address server on port %d: %s", port, exc.strerror)
            continue
        await loop.create_datagram_endpoint(lambda: _Server(whose), sock=sock)
        had.append(port)
    return tuple(had)
