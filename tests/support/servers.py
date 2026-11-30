"""Local test servers: a file server and a SOCKS5 proxy.

They let the integration tests run the real yt-dlp, gallery-dl and curl
binaries without touching the internet:

* ``FileServer`` serves generated files (with Range support and optional
  throttling, so the tools print progress).
* ``Socks5Proxy`` is a small SOCKS5 server that resolves a fake hostname
  (``media.test``) itself. A tool can only reach ``http://media.test:<port>``
  by sending the hostname to the proxy, which proves it used the proxy and did
  not resolve DNS locally (i.e. ``socks5h`` semantics, no DNS leak).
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
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

FAKE_HOST = "media.test"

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
    ".bin": "application/octet-stream",
}


def make_payload(name: str, size: int) -> bytes:
    """Deterministic file content, starting with a plausible magic number."""
    ext = name[name.rfind(".") :] if "." in name else ""
    head = _SIGNATURES.get(ext, b"")
    body = bytes((i * 31 + 7) % 251 for i in range(max(0, size - len(head))))
    return (head + body)[:size]


class _FileHandler(http.server.BaseHTTPRequestHandler):
    server: _FileHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # silence
        pass

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _serve(self, head: bool) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.server.requests.append((self.command, self.path, dict(self.headers)))
        if parts.path == "/ip":  # like api.ipify.org
            body = b"203.0.113.7"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        m = re.fullmatch(r"/(files|cd)/([\w.\-]+)", parts.path)
        if not m:
            self.send_error(404)
            return
        kind, name = m.groups()
        size = int(query.get("size", ["65536"])[0])
        rate = int(query.get("rate", ["0"])[0])  # bytes/second, 0 = unthrottled
        data = make_payload(name, size)
        ext = name[name.rfind(".") :] if "." in name else ""

        start = 0
        status = 200
        rng = self.headers.get("Range")
        if rng and (rm := re.fullmatch(r"bytes=(\d+)-(\d*)", rng.strip())):
            start = int(rm.group(1))
            end = int(rm.group(2)) if rm.group(2) else size - 1
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = data[start : end + 1]
            status = 206

        self.send_response(status)
        self.send_header("Content-Type", _TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{start + len(data) - 1}/{size}")
        if kind == "cd":
            self.send_header("Content-Disposition", f'attachment; filename="served-{name}"')
        self.end_headers()
        if head:
            return
        chunk = 8192
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for i in range(0, len(data), chunk):
                self.wfile.write(data[i : i + chunk])
                if rate:
                    time.sleep(chunk / rate)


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
                # never let tests reach the real network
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
    """SOCKS5 proxy on 127.0.0.1 that maps ``media.test`` to 127.0.0.1."""

    def __init__(self, username: str | None = None, password: str | None = None) -> None:
        self._srv = _Socks5Server(("127.0.0.1", 0), _Socks5Handler)
        self._srv.state = _ProxyState(
            hosts={FAKE_HOST: "127.0.0.1", "localhost": "127.0.0.1"},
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
