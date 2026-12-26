"""What's noted of each packet that leaves (``packets``), whatever is in it (without Docker)."""

from __future__ import annotations

import socket
import struct

import pytest

from tests.image.packets import said

THERE = "192.0.2.7"


def packet(kind: int, rest: bytes, options: bytes = b"") -> bytes:
    """An IPv4 packet to THERE, its header with ``options`` (four bytes at a time) in it."""
    length = 5 + len(options) // 4
    header = bytes([0x40 | length, 0]) + struct.pack("!HHHBBH", 0, 0, 0, 64, kind, 0)
    return header + bytes(4) + socket.inet_aton(THERE) + options + rest


def udp(port: int, payload: bytes) -> bytes:
    return struct.pack("!HHHH", 40000, port, 8 + len(payload), 0) + payload


def tcp(flags: int) -> bytes:
    return struct.pack("!HHIIBBHHH", 40000, 443, 0, 0, 5 << 4, flags, 0, 0, 0)


def query(*labels: bytes) -> bytes:
    """A DNS query for a name of these labels."""
    name = b"".join(bytes([len(label)]) + label for label in labels)
    return bytes(12) + name + b"\0" + struct.pack("!HH", 1, 1)


@pytest.mark.parametrize(
    ("sent", "line"),
    [
        (packet(6, tcp(0x02)), ("tcp", THERE, 443)),  # (a connection's first)
        (packet(6, tcp(0x02), options=bytes(8)), ("tcp", THERE, 443)),
        (packet(6, tcp(0x12)), None),  # (an answer to one)
        (packet(6, tcp(0x10)), None),
        (packet(6, tcp(0x02)[:4]), ("tcp", THERE, 443)),  # (cut short)
        (packet(17, udp(443, b"hello")), ("udp", THERE, 443)),
        (packet(17, b""), ("udp", THERE, 0)),
        (packet(1, b"?"), ("icmp", THERE, 0)),
        (packet(132, b"?"), ("132", THERE, 0)),
        (packet(17, udp(53, query(b"Www", b"example", b"org"))), ("lookup", "www.example.org", 53)),
        (packet(17, udp(53, b"?")), ("lookup", "?", 53)),  # (what the hostile plugin sends)
        (packet(17, udp(53, query())), ("lookup", "?", 53)),  # (the root's)
        (packet(17, udp(53, query(b"a b\n", b"c"))), ("lookup", "a?b?.c", 53)),
        (packet(17, udp(53, query(b"example")[:16])), ("lookup", "exa", 53)),
        (packet(17, udp(53, bytes(12) + b"\xc0\x0c")), ("lookup", "?", 53)),
    ],
)
def test_a_packet_is_noted_whatever_is_in_it(sent, line):
    """Its kind, address (or the name it looks up) and port, three words whatever it's made of: a
    leak is said, then, not lost with the notes of all that comes after it."""
    assert said(sent) == line
    assert line is None or len(" ".join(map(str, line)).split()) == 3
