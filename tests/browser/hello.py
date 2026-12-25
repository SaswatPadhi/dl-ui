"""How a browser says hello, over TLS and then over HTTP/2: what a host can tell a Firefox from
anything else by, before it's asked for a thing. Read off the connection as it comes.
"""

from __future__ import annotations

import contextlib
import queue
import socket
import ssl
import struct
import threading
import time

from tests.browser.hosts import CERTIFICATE


def _words(data: bytes) -> list[str]:
    return [data[i : i + 2].hex() for i in range(0, len(data), 2)]


def tls(record: bytes) -> dict:
    """A ClientHello's lists, each in its order."""
    at = 5 + 4 + 2 + 32  # its record's head, its own, its version, its random
    at += 1 + record[at]  # its session
    size = int.from_bytes(record[at : at + 2])
    found = {"ciphers": _words(record[at + 2 : at + 2 + size])}
    at += 2 + size
    at += 1 + record[at] + 2  # its compressions, then how long its extensions are
    extensions = {}
    while at < len(record):
        kind, size = struct.unpack_from("!HH", record, at)
        extensions[kind] = record[at + 4 : at + 4 + size]
        at += 4 + size
    shares, at = [], 2
    while at < len(extensions[51]):
        group, size = struct.unpack_from("!HH", extensions[51], at)
        shares.append((f"{group:04x}", size))
        at += 4 + size
    return found | {
        "extensions": list(extensions),
        "groups": _words(extensions[10][2:]),
        "signatures": _words(extensions[13][2:]),
        "versions": _words(extensions[43][1:]),
        "protocols": extensions[16][2:],
        "shares": shares,
    }


def http2(data: bytes) -> dict:
    """The settings it opens with, and by how much more it takes at once."""
    assert data.startswith(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
    found, at = {}, 24
    while at + 9 <= len(data):
        size, kind = int.from_bytes(data[at : at + 3]), data[at + 3]
        frame = data[at + 9 : at + 9 + size]
        if kind == 4 and frame:
            found["settings"] = [struct.unpack_from("!HI", frame, i) for i in range(0, size, 6)]
        elif kind == 8:
            found["window"] = int.from_bytes(frame)
        at += 9 + size
    return found


class Listener:
    """A server that lets anyone say hello, writes that down, and hangs up."""

    def __init__(self) -> None:
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(CERTIFICATE)
        self.context.set_alpn_protocols(["h2"])
        self.heard: queue.Queue[tuple[dict, dict]] = queue.Queue()

    def __enter__(self) -> Listener:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.sock.close()

    def first(self) -> tuple[dict, dict]:
        """What the first to come said, over TLS and over HTTP/2."""
        return self.heard.get(timeout=60)

    def _serve(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self.sock.accept()
                self._hear(conn)

    def _hear(self, conn: socket.socket) -> None:
        with contextlib.suppress(OSError), conn:
            conn.settimeout(10)
            record = b""
            while len(record) < 5 or len(record) < 5 + int.from_bytes(record[3:5]):
                time.sleep(0.02)
                if not (record := conn.recv(1 << 16, socket.MSG_PEEK)):
                    return
            with self.context.wrap_socket(conn, server_side=True) as secure:
                time.sleep(0.5)  # (its first frames are sent at once, whatever is answered)
                said = secure.recv(1 << 16)
            self.heard.put((tls(record), http2(said)))
