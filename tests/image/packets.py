"""What leaves dl-ui's network, a line each: every connection begun (its first packet) and every
packet of anything but TCP, a name's lookup with the name. It runs in a container that dl-ui's image
shares its network with (``conftest``), from before dl-ui starts there."""

import socket
import struct
import subprocess
import sys

NAMES = {1: "icmp", 6: "tcp", 17: "udp"}

# There's no way out of a network like this one: with one said, what looks for it is seen as it
# leaves (Docker lets nothing through)
subprocess.run(["ip", "route", "add", "default", "via", sys.argv[1]], check=True)
packets = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(3))  # ETH_P_ALL
packets.setsockopt(socket.SOL_SOCKET, 33, 64 << 20)  # SO_RCVBUFFORCE: room, for none to be missed
print("ready", flush=True)
while True:
    data, (interface, protocol, direction, *_) = packets.recvfrom(200)
    if missed := struct.unpack("II", packets.getsockopt(263, 6, 8))[1]:  # PACKET_STATISTICS
        print("missed", missed, 0, flush=True)
    if direction != socket.PACKET_OUTGOING or interface == "lo" or protocol == 0x0806:  # (ARP)
        continue
    if protocol != 0x0800:  # (IPv6, say)
        print(hex(protocol), data[24:40].hex(), 0, flush=True)
        continue
    end = (data[0] & 15) * 4  # its header's
    to, kind = socket.inet_ntoa(data[16:20]), NAMES.get(data[9], str(data[9]))
    if kind == "tcp" and data[end + 13] & 0x12 != 0x02:  # (not a SYN alone)
        continue
    port = struct.unpack("!H", data[end + 2 : end + 4])[0] if kind in ("tcp", "udp") else 0
    if (kind, port) == ("udp", 53):  # (after UDP's header and DNS's: each label, its length first)
        name, at = [], end + 20
        while length := data[at]:
            name.append(data[at + 1 : at + 1 + length].decode("latin-1"))
            at += 1 + length
        kind, to = "lookup", ".".join(name).lower()
    print(kind, to, port, flush=True)
