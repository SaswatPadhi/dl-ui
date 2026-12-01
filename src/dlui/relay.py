"""Speed limits, kept by dl-ui: overall, and per download.

The tools can limit a download's speed, but only as it starts, and not together with
other downloads. Limited downloads therefore go through this relay: a SOCKS5 proxy on
127.0.0.1 that connects on through the job's own profile (or directly), and lets what a
download receives through a token bucket: its own, or the one that all downloads without
a limit of their own share. Limits are looked up as the bytes flow, so changing one
applies at once. Only received bytes are metered: requests are small.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
import re
import secrets
import socket
import ssl
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from urllib.parse import unquote, urlsplit

from dlui.proxies import DIRECT_ID, ProxyProfile

log = logging.getLogger(__name__)

CHUNK = 64 * 1024
_RATE = re.compile(r"(\d+(?:\.\d+)?)([KMG]?)", re.IGNORECASE)
_SOCKS_ERRORS = {1: "failure", 2: "not allowed", 3: "network unreachable", 4: "host unreachable"}
_SOCKS_ERRORS |= {5: "connection refused", 6: "timed out", 7: "command", 8: "address type"}


def parse_rate(value: str | int | None) -> int | None:
    """Bytes per second from "5M", "500K" or "1.5G" (powers of 1024, as the tools read
    them) or a number; None for none. Raises ValueError for anything else."""
    if value in (None, "", 0):
        return None
    if isinstance(value, int):
        if value < 0:
            raise ValueError("A speed limit can't be negative")
        return value
    if not (match := _RATE.fullmatch(str(value).strip())):
        raise ValueError(f"Not a speed: {value!r} (e.g. 5M, 500K)")
    number, unit = match.groups()
    return round(float(number) * 1024 ** " KMG".index(unit.upper() or " ")) or None


def format_rate(rate: int) -> str:
    """A speed as parse_rate reads it, and the tools: "5M", "409.6K", "300"."""
    for unit, size in (("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if rate >= size:
            return f"{rate / size:.4g}{unit}"
    return str(rate)


class Bucket:
    """Bytes per second that the downloads taking from it share."""

    def __init__(self) -> None:
        self.tokens = 0.0
        self.stamp = time.monotonic()

    async def take(self, want: int, rate: int) -> int:
        """Wait until up to ``want`` bytes may pass at ``rate``; return how many."""
        part = min(want, max(rate // 10, 1024))  # a tenth of a second's worth at a time
        burst = max(rate / 4, part)
        while True:
            now = time.monotonic()
            self.tokens = min(burst, self.tokens + (now - self.stamp) * rate)
            self.stamp = now
            if self.tokens >= part:
                self.tokens -= part
                return part
            await asyncio.sleep((part - self.tokens) / rate)

    def give_back(self, unused: int) -> None:
        self.tokens += unused


# The bucket a download takes from and its rate in bytes per second; None: not limited.
Limit = Callable[[], tuple[Bucket, int] | None]


@dataclass
class _Route:
    upstream: ProxyProfile | None  # the job's own profile; None: Direct
    limit: Limit


class Relay:
    def __init__(self) -> None:
        self.port = 0
        self._server: asyncio.Server | None = None
        self._secret = secrets.token_urlsafe(16)  # only dl-ui's own downloads get through
        self._routes: dict[str, _Route] = {}  # by SOCKS user name
        self._clients: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for writer in list(self._clients):
            writer.close()

    def route(self, upstream: ProxyProfile | None, limit: Limit) -> ProxyProfile:
        """The proxy for a download to use: this relay, metered by ``limit``, and on
        through ``upstream``. Pass it to unroute() once the download is done."""
        user = secrets.token_hex(8)
        self._routes[user] = _Route(upstream, limit)
        profile = upstream or ProxyProfile(DIRECT_ID, "Direct", "")
        return replace(profile, url=f"socks5h://{user}:{self._secret}@127.0.0.1:{self.port}")

    def unroute(self, proxy: ProxyProfile) -> None:
        self._routes.pop(urlsplit(proxy.url).username or "", None)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        upstream: asyncio.StreamWriter | None = None
        try:
            route, host, port = await asyncio.wait_for(self._greet(reader, writer), 30)
            try:
                up_reader, upstream = await asyncio.wait_for(_open(route.upstream, host, port), 30)
            except (OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
                log.info("relay: can't reach %s:%s: %s", host, port, exc)
                writer.write(b"\x05\x05\x00\x01" + bytes(6))  # connection refused
                return
            writer.write(b"\x05\x00\x00\x01" + bytes(6))  # connected
            await writer.drain()
            requests = asyncio.create_task(_copy(reader, upstream))
            try:
                await self._metered(up_reader, writer, route)
            finally:
                requests.cancel()
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError):
            pass  # a client that went away, or one that isn't ours
        finally:
            self._clients.discard(writer)
            for side in (writer, upstream):
                if side:
                    side.close()

    async def _greet(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> tuple[_Route, str, int]:
        """The SOCKS5 handshake (RFC 1928, 1929): which download, and where to."""
        version, count = await reader.readexactly(2)
        if version != 5 or 2 not in await reader.readexactly(count):
            writer.write(b"\x05\xff")
            raise ValueError("not one of dl-ui's downloads")
        writer.write(b"\x05\x02")  # user name and password
        _, size = await reader.readexactly(2)
        user = (await reader.readexactly(size)).decode(errors="replace")
        password = await reader.readexactly((await reader.readexactly(1))[0])
        route = self._routes.get(user)
        if route is None or not secrets.compare_digest(password, self._secret.encode()):
            writer.write(b"\x01\x01")
            raise ValueError("not one of dl-ui's downloads")
        writer.write(b"\x01\x00")
        _, command, _, kind = await reader.readexactly(4)
        if kind == 1:
            host = socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
        elif kind == 4:
            host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
        elif kind == 3:
            name = await reader.readexactly((await reader.readexactly(1))[0])
            host = name.decode(errors="replace")
        else:
            writer.write(b"\x05\x08\x00\x01" + bytes(6))
            raise ValueError("address type not supported")
        (port,) = struct.unpack("!H", await reader.readexactly(2))
        if command != 1:  # CONNECT is all that downloads need
            writer.write(b"\x05\x07\x00\x01" + bytes(6))
            raise ValueError("command not supported")
        return route, host, port

    async def _metered(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, route: _Route
    ) -> None:
        """Pass on what the site sends, as fast as the download's limit allows."""
        while True:
            bucket, allowed = None, CHUNK
            if limit := route.limit():
                bucket, rate = limit
                allowed = await bucket.take(CHUNK, rate)
            data = await reader.read(allowed)
            if bucket and len(data) < allowed:
                bucket.give_back(allowed - len(data))
            if not data:
                return
            writer.write(data)
            await writer.drain()


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass on what the tool sends."""
    with contextlib.suppress(OSError):
        while data := await reader.read(CHUNK):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()


async def _open(
    proxy: ProxyProfile | None, host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to host:port, through ``proxy`` (None: directly)."""
    if proxy is None:
        return await asyncio.open_connection(host, port)
    url = urlsplit(proxy.url)
    user, password = unquote(url.username or ""), unquote(url.password or "")
    tls = ssl.create_default_context() if url.scheme == "https" else None
    reader, writer = await asyncio.open_connection(url.hostname, url.port, ssl=tls)
    try:
        if url.scheme.startswith("socks"):
            if url.scheme == "socks5":  # socks5 resolves here, socks5h at the proxy
                infos = await asyncio.get_running_loop().getaddrinfo(host, port)
                host = infos[0][4][0]
            await _socks5(reader, writer, host, port, user, password)
        else:
            await _tunnel(reader, writer, host, port, user, password)
    except BaseException:
        writer.close()
        raise
    return reader, writer


async def _socks5(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    host: str,
    port: int,
    user: str,
    password: str,
) -> None:
    writer.write(b"\x05\x02\x00\x02" if user or password else b"\x05\x01\x00")
    _, method = await reader.readexactly(2)
    if method == 2:
        name, secret = user.encode(), password.encode()
        writer.write(b"\x01" + bytes([len(name)]) + name + bytes([len(secret)]) + secret)
        if (await reader.readexactly(2))[1]:
            raise OSError("the proxy turned down its user name and password")
    elif method:
        raise OSError("the proxy wants a sign-in it wasn't given")
    try:
        ip = ipaddress.ip_address(host)
        address = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
    except ValueError:
        name = host.encode("idna")
        address = b"\x03" + bytes([len(name)]) + name
    writer.write(b"\x05\x01\x00" + address + struct.pack("!H", port))
    _, reply, _, kind = await reader.readexactly(4)
    if reply:
        raise OSError(f"the proxy couldn't connect: {_SOCKS_ERRORS.get(reply, reply)}")
    size = {1: 4, 4: 16}.get(kind) or (await reader.readexactly(1))[0]
    await reader.readexactly(size + 2)  # the address it connected from


async def _tunnel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    host: str,
    port: int,
    user: str,
    password: str,
) -> None:
    """An HTTP(S) proxy's CONNECT tunnel."""
    target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    head = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
    if user or password:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        head += f"Proxy-Authorization: Basic {token}\r\n"
    writer.write(f"{head}\r\n".encode())
    status = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[1] != b"200":
        raise OSError(f"the proxy answered {b' '.join(status[1:]).decode(errors='replace')}")
