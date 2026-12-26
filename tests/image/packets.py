"""What leaves dl-ui's network, a line each (its kind, where to, and which port): every connection
begun (its first packet) and every packet of anything but TCP, a name's lookup with the name. It
runs in a container that dl-ui's image shares its network with (``conftest``), from before dl-ui
starts there."""

import re
import socket
import struct
import subprocess
import sys

NAMES = {1: "icmp", 6: "tcp", 17: "udp"}


def asked(query: bytes) -> str:
    """The name that a DNS query asks for (each label, its length first, till an empty one); "?"
    if none can be made out: anything can be sent there."""
    labels = []
    while query and query[0]:
        labels.append(query[1 : 1 + query[0]])
        query = query[1 + query[0] :]
    return re.sub(r"[^\w.-]", "?", b".".join(labels).decode("latin-1").lower(), flags=re.A) or "?"


def said(packet: bytes) -> tuple[str, str, int] | None:
    """An IPv4 packet's kind, where it goes, and its port (0: it has none), however short it was
    made; None for one of a connection that's begun already."""
    to, kind = socket.inet_ntoa(packet[16:20]), NAMES.get(packet[9], str(packet[9]))
    rest = packet[(packet[0] & 15) * 4 :]  # (after its header)
    if kind == "tcp" and len(rest) > 13 and rest[13] & 0x12 != 0x02:  # (not a SYN alone)
        return None
    port = int.from_bytes(rest[2:4]) if kind in ("tcp", "udp") else 0
    if (kind, port) == ("udp", 53):  # (after UDP's header and DNS's)
        return "lookup", asked(rest[20:]), port
    return kind, to, port


def main() -> None:
    # There's no way out of a network like this one: with one said, what looks for it is seen as it
    # leaves (Docker lets nothing through)
    subprocess.run(["ip", "route", "add", "default", "via", sys.argv[1]], check=True)
    packets = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(3))  # ETH_P_ALL
    room = 64 << 20  # for none to be missed (SO_RCVBUFFORCE)
    packets.setsockopt(socket.SOL_SOCKET, 33, room)
    print("ready", flush=True)
    while True:
        data, (interface, protocol, direction, *_) = packets.recvfrom(512)
        if missed := struct.unpack("II", packets.getsockopt(263, 6, 8))[1]:  # PACKET_STATISTICS
            print("missed", missed, 0, flush=True)
        if direction != socket.PACKET_OUTGOING or interface == "lo" or protocol == 0x0806:  # (ARP)
            continue
        if protocol != 0x0800:  # (IPv6, say)
            print(hex(protocol), data[24:40].hex() or "?", 0, flush=True)
        elif line := said(data):
            print(*line, flush=True)


if __name__ == "__main__":
    main()
