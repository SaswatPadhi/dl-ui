"""An address server (STUN) in the container. A page can ask WebRTC for the browser's addresses
with the help of one, as captchas do; without a network it would get an error that no ordinary
browser shows. So the run's Firefox takes any server's name for this machine
(``network.dns.forceResolve``), and is answered here with its exit's address, which the host sees
anyway, after as long as the way there and back takes. Nothing leaves the container.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
import socket
import struct
from collections.abc import Callable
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


def inode(port: int, table: str = "/proc/net/udp") -> int | None:
    """The inode of the UDP socket at a local port, which tells whose it is."""
    with open(table, encoding="ascii") as sockets:
        next(sockets)  # (the columns' names)
        for line in sockets:
            words = line.split()
            if int(words[1].partition(":")[2], 16) == port:
                return int(words[9])
    return None


class _Server(asyncio.DatagramProtocol):
    def __init__(self, whose: Callable[[int | None], Seen | None]) -> None:
        self.whose = whose

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        seen = self.whose(inode(addr[1]))
        said = seen and answer(data, seen.address, addr[1])
        if said:
            late = seen.trip * random.uniform(1, 1.3)  # (never twice the same)
            asyncio.get_running_loop().call_later(late, self.transport.sendto, said, addr)


async def serve(whose: Callable[[int | None], Seen | None], ports: tuple[int, ...] = PORTS) -> None:
    """Answer on this machine's own address. ``whose``: what's seen of the run that the socket
    with this inode is of (None: nothing's answered)."""
    loop = asyncio.get_running_loop()
    for port in ports:
        try:
            await loop.create_datagram_endpoint(
                lambda: _Server(whose), local_addr=("127.0.0.1", port), family=socket.AF_INET
            )
        except OSError as exc:  # (a port under 1024, where the container may not have those)
            log.warning("no address server on port %d: %s", port, exc.strerror)
