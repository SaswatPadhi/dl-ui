"""A site that writes down how it's asked, which tells who asks: how that one says hello over TLS,
what it opens HTTP/2 with, and its headers, in their order. ``FIREFOX`` is how the real one asks,
recorded (Mozilla's 162.0.2 on Linux, for each kind of request a page makes: ``firefox.json``).
"""

from __future__ import annotations

import contextlib
import json
import queue
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import hpack
from h2.config import H2Configuration
from h2.connection import H2Connection

from tests.browser.hello import tls
from tests.browser.hosts import CERTIFICATE

FIREFOX: dict[str, Any] = json.loads(Path(__file__).with_name("firefox.json").read_text())


@dataclass
class Asked:
    """A request, and how its connection began."""

    headers: list[str]  # "Name: value"
    method: str
    path: str
    hello: dict[str, Any] | None = None  # (none in plain text)
    # HTTP/2's: the frames before it (each one's kind, stream and content), its stream, its weight
    opens: list[list[Any]] = field(default_factory=list)
    stream: int = 0
    weight: int = 0


class Site:
    """The site, on 127.0.0.1: ``over`` HTTP/2 ("h2"), HTTP/1.1 ("h1"), or that in plain text
    ("plain"). Each request gets the same few bytes, or is sent on to the link ``to``."""

    def __init__(self, over: str, to: str = "") -> None:
        self.over, self.to = over, to
        self.asked: queue.Queue[Asked] = queue.Queue()

    def __enter__(self) -> Site:
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(CERTIFICATE)
        self._tls.set_alpn_protocols(["h2"] if self.over == "h2" else ["http/1.1"])
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._listen, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._listener.close()

    def _listen(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self._listener.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with contextlib.suppress(OSError), conn:
            if self.over == "plain":
                return self._http1(conn, None)
            hello = _hello(conn)
            with self._tls.wrap_socket(conn, server_side=True) as secure:
                (self._http2 if self.over == "h2" else self._http1)(secure, hello)

    def _answer(self, path: str) -> tuple[list[tuple[str, str]], bytes]:
        if self.to and not self.to.endswith(path):
            return [(":status", "302"), ("content-length", "0"), ("location", self.to)], b""
        body = b"here\n"
        what = [("content-type", "image/png"), ("content-length", str(len(body)))]
        return [(":status", "200"), *what], body

    def _http1(self, conn: socket.socket, hello: dict[str, Any] | None) -> None:
        said = b""
        while data := conn.recv(65536):
            said += data
            while b"\r\n\r\n" in said:
                head, _, said = said.partition(b"\r\n\r\n")
                first, *headers = head.decode().split("\r\n")
                method, path, _ = first.split(" ")
                size = next((int(h[15:]) for h in headers if h.startswith("Content-Length:")), 0)
                while len(said) < size:
                    said += conn.recv(65536)
                said = said[size:]
                self.asked.put(Asked(headers, method, path, hello))
                [(_, status), *more], body = self._answer(path)
                lines = [f"HTTP/1.1 {status} OK", *(f"{name}: {value}" for name, value in more)]
                conn.sendall("\r\n".join([*lines, "", ""]).encode())
                conn.sendall(b"" if method == "HEAD" else body)

    def _http2(self, conn: socket.socket, hello: dict[str, Any]) -> None:
        line = H2Connection(H2Configuration(client_side=False))
        line.initiate_connection()
        conn.sendall(line.data_to_send())
        names, said, at = hpack.Decoder(), b"", 24  # (after "PRI * HTTP/2.0...")
        opens: list[list[Any]] = []
        while data := conn.recv(65536):
            line.receive_data(data)  # (it answers for the connection)
            said += data
            while at + 9 <= len(said) and at + 9 + int.from_bytes(said[at : at + 3]) <= len(said):
                size, kind, flags = int.from_bytes(said[at : at + 3]), said[at + 3], said[at + 4]
                stream, content = (
                    int.from_bytes(said[at + 5 : at + 9]),
                    said[at + 9 : at + 9 + size],
                )
                at += 9 + size
                if kind != 1:
                    opens += [[kind, stream, content.hex()]] if content else []
                    continue
                weight = content[4] + 1 if flags & 0x20 else 0
                pairs = [(str(k), str(v)) for k, v in names.decode(content[5 if weight else 0 :])]
                headers = [f"{k}: {v}" for k, v in pairs if not k.startswith(":")]
                method, path = (dict(pairs)[name] for name in (":method", ":path"))
                self.asked.put(Asked(headers, method, path, hello, [*opens], stream, weight))
                answer, body = self._answer(path)
                line.send_headers(stream, answer)
                line.send_data(stream, b"" if method == "HEAD" else body, end_stream=True)
            conn.sendall(line.data_to_send())


def _hello(conn: socket.socket) -> dict[str, Any]:
    """Its ClientHello, left for the server to read."""
    for _ in range(500):
        data = conn.recv(65536, socket.MSG_PEEK)
        if len(data) > 5 and len(data) >= 5 + int.from_bytes(data[3:5]):
            hello = tls(data[: 5 + int.from_bytes(data[3:5])])
            return hello | {"protocols": hello["protocols"].decode()}
        time.sleep(0.01)
    raise OSError("no hello")
