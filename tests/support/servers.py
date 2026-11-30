"""Local test servers: a file server and a SOCKS5 proxy.

They let the integration tests run the real yt-dlp, gallery-dl and curl
binaries without network access:

* ``FileServer`` serves generated files, with Range support and optional
  throttling so that the tools report progress.
* ``Socks5Proxy`` is a small SOCKS5 server that resolves a fake host name
  (``media.test``) itself. A tool can only reach ``http://media.test:<port>``
  by passing the host name to the proxy, which shows that it used the proxy
  and did not resolve the name locally (``socks5h`` semantics, no DNS leak).
"""

from __future__ import annotations

import contextlib
import http.server
import re
import socket
import socketserver
import struct
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

FAKE_HOST = "media.test"
TEST_IP = "203.0.113.7"  # TEST-NET-3, reserved for documentation

_SIGNATURES = {
    ".jpg": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00",
    ".png": b"\x89PNG\r\n\x1a\n",
    ".mp4": b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
}
_TYPES = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".mp4": "video/mp4",
    ".zip": "application/zip",
    ".iso": "application/octet-stream",
    ".bin": "application/octet-stream",
}
_PATTERN = bytes((i * 31 + 7) % 251 for i in range(251))  # repeats every 251 bytes


def _extension(name: str) -> str:
    return name[name.rfind(".") :].lower() if "." in name else ""


def _payload_range(name: str, start: int, length: int) -> bytes:
    """Bytes ``start`` to ``start + length`` of the generated file ``name``."""
    head = _SIGNATURES.get(_extension(name), b"")
    out = bytearray()
    if start < len(head):
        out += head[start : start + length]
    offset = max(0, start - len(head))
    remaining = length - len(out)
    if remaining > 0:
        first = offset % len(_PATTERN)
        repeats = (first + remaining) // len(_PATTERN) + 1
        out += (_PATTERN * repeats)[first : first + remaining]
    return bytes(out)


def make_payload(name: str, size: int) -> bytes:
    """Deterministic file content that starts with a plausible magic number."""
    return _payload_range(name, 0, size)


class _FileHandler(http.server.BaseHTTPRequestHandler):
    server: _FileHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        """Suppress per-request logging."""

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _serve(self, head: bool) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.server.requests.append((self.command, self.path, dict(self.headers)))
        if parts.path == "/ip":  # behaves like api.ipify.org
            self._send_bytes(TEST_IP.encode(), "text/plain", head)
            return
        match = re.fullmatch(r"/(files|cd)/([^/]+)", parts.path)
        if not match:
            self.send_error(404)
            return
        kind, name = match[1], unquote(match[2])
        size = int(query.get("size", ["65536"])[0])
        rate = int(query.get("rate", ["0"])[0])  # bytes per second; 0 = unthrottled

        start, end, status = 0, size - 1, 200
        requested = self.headers.get("Range")
        if requested and (rm := re.fullmatch(r"bytes=(\d+)-(\d*)", requested.strip())):
            start = int(rm[1])
            end = min(int(rm[2]), size - 1) if rm[2] else size - 1
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        self.send_response(status)
        self.send_header("Content-Type", _TYPES.get(_extension(name), "application/octet-stream"))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if kind == "cd":
            self.send_header("Content-Disposition", f'attachment; filename="served-{name}"')
        self.end_headers()
        if head:
            return
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for chunk in self._chunks(name, start, end, rate):
                self.wfile.write(chunk)

    @staticmethod
    def _chunks(name: str, start: int, end: int, rate: int) -> Iterator[bytes]:
        step = 64 * 1024
        for offset in range(start, end + 1, step):
            length = min(step, end + 1 - offset)
            yield _payload_range(name, offset, length)
            if rate:
                time.sleep(length / rate)

    def _send_bytes(self, body: bytes, content_type: str, head: bool) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)


class _FileHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    requests: list


class FileServer:
    """Threaded HTTP file server on 127.0.0.1 with a random port."""

    def __init__(self) -> None:
        self._httpd = _FileHTTPServer(("127.0.0.1", 0), _FileHandler)
        self._httpd.requests = []
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def requests(self) -> list:
        return self._httpd.requests

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    def __enter__(self) -> FileServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@dataclass
class _ProxyState:
    hosts: dict[str, str]
    username: str | None = None
    password: str | None = None
    connections: list[tuple[str, str, int]] = field(default_factory=list)  # (atyp, host, port)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise ConnectionError("client closed")
        buf += part
    return buf


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := src.recv(65536):
            dst.sendall(data)
    with contextlib.suppress(OSError):
        dst.shutdown(socket.SHUT_WR)


class _Socks5Handler(socketserver.BaseRequestHandler):
    server: _Socks5Server

    def handle(self) -> None:
        state = self.server.state
        client: socket.socket = self.request
        try:
            ver, nmethods = _recv_exact(client, 2)
            methods = _recv_exact(client, nmethods)
            if ver != 5:
                return
            if state.username is not None:
                if 2 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x02")
                _, ulen = _recv_exact(client, 2)
                user = _recv_exact(client, ulen).decode()
                (plen,) = _recv_exact(client, 1)
                pwd = _recv_exact(client, plen).decode()
                if (user, pwd) != (state.username, state.password):
                    client.sendall(b"\x01\x01")
                    return
                client.sendall(b"\x01\x00")
            else:
                client.sendall(b"\x05\x00")

            ver, cmd, _, atyp = _recv_exact(client, 4)
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact(client, 4))
                kind = "ipv4"
            elif atyp == 3:
                (length,) = _recv_exact(client, 1)
                host = _recv_exact(client, length).decode()
                kind = "domain"
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
                kind = "ipv6"
            else:
                return
            (port,) = struct.unpack("!H", _recv_exact(client, 2))
            state.connections.append((kind, host, port))
            if cmd != 1:  # only CONNECT
                client.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                return
            target = state.hosts.get(host, host)
            if target not in ("127.0.0.1", "::1", "localhost"):
                # Never let tests reach the real network.
                client.sendall(b"\x05\x02\x00\x01" + b"\x00" * 6)
                return
            try:
                upstream = socket.create_connection((target, port), timeout=10)
            except OSError:
                client.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)
                return
            client.sendall(
                b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 0)
            )
            upstream.settimeout(None)
            client.settimeout(None)
            t = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t.start()
            _pipe(client, upstream)
            t.join(timeout=30)
            upstream.close()
        except (ConnectionError, OSError, ValueError):
            return


class _Socks5Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    state: _ProxyState


class Socks5Proxy:
    """SOCKS5 proxy on 127.0.0.1 that resolves ``media.test`` to 127.0.0.1.

    ``hosts`` adds more fake host names that only the proxy can resolve.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        port: int = 0,
        hosts: tuple[str, ...] = (),
    ) -> None:
        self._srv = _Socks5Server(("127.0.0.1", port), _Socks5Handler)
        names = (FAKE_HOST, "localhost", *hosts)
        self._srv.state = _ProxyState(
            hosts=dict.fromkeys(names, "127.0.0.1"),
            username=username,
            password=password,
        )
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    @property
    def connections(self) -> list[tuple[str, str, int]]:
        return self._srv.state.connections

    def url(self, scheme: str = "socks5h") -> str:
        st = self._srv.state
        auth = f"{st.username}:{st.password}@" if st.username is not None else ""
        return f"{scheme}://{auth}127.0.0.1:{self.port}"

    def __enter__(self) -> Socks5Proxy:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()
