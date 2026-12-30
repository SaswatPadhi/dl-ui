"""A browser's way out: a SOCKS5 proxy on a local socket, which leads through its run's proxy
profile, or straight on for Direct.

dl-ui listens on that socket, and hands it to this program as its standard input. It runs one for
each browser, in a jail that reaches the profile's proxy and nothing else (``relay``): whatever a
page does, or Firefox by itself, goes that way or nowhere.

It has the standard library alone. What it's asked for, it says, a line of JSON for each host:

- ``{"host": "example.com"}``: the first time it's asked for
- ``{"failed": "example.com", "why": …}``: the first time it couldn't be reached
- ``{"own": "…"}``: Firefox's own calls (to Mozilla, say), turned down: it's told to make none, but
  a new version may think of one
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import ipaddress
import json
import re
import socket
import ssl
import struct
import sys
from collections.abc import Awaitable, Callable
from urllib.parse import unquote, urlsplit

CONNECT = 30  # seconds to connect, and to be let through
Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]

# SOCKS5's answers
DONE, FAILED, FORBIDDEN, UNREACHABLE, REFUSED, UNKNOWN, STRANGE = 0, 1, 2, 4, 5, 7, 8

# What Firefox asks for by itself: hosts, or all of a domain's
OWN = frozenset(
    "detectportal.firefox.com aus5.mozilla.org addons.mozilla.org ads.mozilla.org "
    "ciscobinary.openh264.org safebrowsing.googleapis.com".split()
)
OWNS = (
    *(".services.mozilla.com", ".cdn.mozilla.net", ".telemetry.mozilla.org"),
    *(".addons.mozilla.org", ".prod.mozaws.net", ".prod.cloudops.mozgcp.net"),
)
# Names only a local network answers for (as dl-ui's ``sandbox.local_name`` has them)
LOCAL = (".lan", ".local", ".home.arpa", ".internal", ".localhost")
# A host's name (another script's letters come in ASCII: "xn--caf-dma.example")
NAME = re.compile(r"([a-z0-9_-]{1,63}\.)*[a-z0-9_-]{1,63}\.?", re.I)
# What none ends in: an address's last part, however that's written ("127.1", "0x7f.0x1")
NUMBER = re.compile(r"\d+|0x[0-9a-f]*", re.I)
INTERNET = ipaddress.ip_network("2000::/3")  # IPv6's, as far as it's given out


class Unreached(Exception):
    """A host that isn't reached: why, as SOCKS5 says it."""

    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code


def known(text: str) -> str | None:
    """The host that's asked for: a name, or an address, as those are written (an IPv4 one in
    IPv6's clothes as what it is). None for anything else, which no browser says by itself: an
    address in disguise (``127.1``, which a browser makes ``127.0.0.1``, and a proxy may too), or
    what would say more than a host to a proxy, or in a log (a line's end)."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        last = text.removesuffix(".").rpartition(".")[2]
        name = len(text) < 255 and NAME.fullmatch(text) and not NUMBER.fullmatch(last)
        return text if name else None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id:
            return None
        ip = ip.ipv4_mapped or ip
    return str(ip)


def local(host: str) -> bool:
    """Whether a host (a ``known`` one) is this machine, or on a local network (this one's, or the
    proxy's): no page has any business there, and one that tries learns nothing. (Not whether a
    name leads there: it's the proxy's to look up.)"""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        name = host.lower().rstrip(".")
        return "." not in name or name.endswith(LOCAL)
    return not ip.is_global or ip.is_multicast or (ip.version == 6 and ip not in INTERNET)


def own(host: str) -> bool:
    host = host.lower().rstrip(".")
    return host in OWN or host.endswith(OWNS)


# --- what a browser asks ------------------------------------------------------------------------


async def asked(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[str, int]:
    """Where to, as SOCKS5 has it (without a sign-in: the socket is this browser's alone). It's
    what the browser says, whatever that is (``known``)."""
    version, methods = await reader.readexactly(2)
    if version != 5 or 0 not in await reader.readexactly(methods):
        raise ConnectionError("not SOCKS5")
    writer.write(b"\x05\x00")
    version, command, _, kind = await reader.readexactly(4)
    if kind == 1:
        host = socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
    elif kind == 4:
        host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    elif kind == 3:
        host = (await reader.readexactly((await reader.readexactly(1))[0])).decode("latin-1")
    else:
        answer(writer, STRANGE)
        raise ConnectionError("unknown address type")
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    if version != 5 or command != 1:
        answer(writer, UNKNOWN)
        raise ConnectionError("not a CONNECT request")
    return host, port


def answer(writer: asyncio.StreamWriter, code: int) -> None:
    writer.write(bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0]))


# --- the ways on --------------------------------------------------------------------------------


async def to_proxy(host: str | None, port: int | None, **how: ssl.SSLContext | None) -> Streams:
    try:
        return await asyncio.open_connection(host, port, **how)
    except OSError as exc:
        why = exc.strerror or str(exc)
        raise Unreached(FAILED, f"cannot reach the proxy ({why})") from None


async def straight(host: str, port: int) -> Streams:
    """For Direct: the jail lets it to public addresses alone."""
    return await asyncio.open_connection(host, port, happy_eyeballs_delay=0.25)


def through_socks(proxy: str) -> Callable[[str, int], Awaitable[Streams]]:
    to = urlsplit(proxy)
    user, password = (unquote(part or "").encode() for part in (to.username, to.password))

    async def way(host: str, port: int) -> Streams:
        reader, writer = await to_proxy(to.hostname, to.port)
        try:
            writer.write(b"\x05\x02\x00\x02" if user else b"\x05\x01\x00")
            _, method = await reader.readexactly(2)
            if method == 2:
                sign_in = bytes([1, len(user)]) + user + bytes([len(password)]) + password
                writer.write(sign_in)
                if (await reader.readexactly(2))[1]:
                    raise Unreached(FAILED, "the proxy rejected the username or password")
            elif method:
                raise Unreached(FAILED, "the proxy requires another authentication method")
            writer.write(b"\x05\x01\x00" + address(host) + struct.pack("!H", port))
            _, code, _, kind = await reader.readexactly(4)
            if code:
                raise Unreached(code, f"the proxy could not reach the host (SOCKS error {code})")
            size = {1: 4, 4: 16}.get(kind) or (await reader.readexactly(1))[0]
            await reader.readexactly(size + 2)
        except BaseException:
            writer.close()
            raise
        return reader, writer

    return way


def address(host: str) -> bytes:
    """A host as SOCKS5 has it: names are the proxy's to look up."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        name = host.encode("ascii")
        return bytes([3, len(name)]) + name
    return bytes([1 if ip.version == 4 else 4]) + ip.packed


def at_http(proxy: str) -> tuple[Callable[[], Awaitable[Streams]], str]:
    """An HTTP proxy: what connects to it, and what signs a request in there (a header's line)."""
    to = urlsplit(proxy)
    more = ""
    if to.username:
        user = f"{unquote(to.username)}:{unquote(to.password or '')}"
        more = f"Proxy-Authorization: Basic {base64.b64encode(user.encode()).decode()}\r\n"
    tls = ssl.create_default_context() if to.scheme == "https" else None
    return functools.partial(to_proxy, to.hostname, to.port, ssl=tls), more


def through_http(proxy: str) -> Callable[[str, int], Awaitable[Streams]]:
    connect, more = at_http(proxy)

    async def way(host: str, port: int) -> Streams:
        reader, writer = await connect()
        try:
            where = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            writer.write(f"CONNECT {where} HTTP/1.1\r\nHost: {where}\r\n{more}\r\n".encode())
            head = await reader.readuntil(b"\r\n\r\n")
            status = int(head.split(None, 2)[1])
            if status // 100 != 2:
                code = UNREACHABLE if status in (502, 503, 504) else FAILED
                raise Unreached(code, f"the proxy could not reach the host (HTTP {status})")
        except BaseException:
            writer.close()
            raise
        return reader, writer

    return way


# --- each connection ----------------------------------------------------------------------------


class Relay:
    def __init__(self, proxy: str | None, mine: list[str]) -> None:
        if proxy is None:
            self.way: Callable[[str, int], Awaitable[Streams]] = straight
        else:
            scheme = urlsplit(proxy).scheme
            self.way = (through_socks if scheme == "socks5h" else through_http)(proxy)
        self.mine = frozenset(mine)  # local addresses that the link itself is at
        self.said: set[tuple[str, str]] = set()

    def say(self, what: str, host: str, **more: str) -> None:
        """Each thing of a host once."""
        if (what, host) not in self.said and len(self.said) < 2000:
            self.said.add((what, host))
            print(json.dumps({what: host[:300], **more}), flush=True)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, EOFError, ValueError):
            try:
                host, port = await asyncio.wait_for(asked(reader, writer), CONNECT)
                try:
                    streams = await asyncio.wait_for(self.reach(host, port), CONNECT)
                except Unreached as exc:
                    answer(writer, exc.code)
                    await writer.drain()
                    return
                answer(writer, DONE)
                await both(reader, writer, *streams)
            finally:
                writer.close()

    async def reach(self, text: str, port: int) -> Streams:
        if (host := known(text)) is None:
            self.say("failed", ascii(text), why=(why := "not a valid host"))
            raise Unreached(FAILED, why)
        if own(host):
            self.say("own", host)
            raise Unreached(FORBIDDEN, "Firefox's own service")
        if local(host) and host not in self.mine:
            raise Unreached(REFUSED, "a local address")
        self.say("host", host)
        try:
            return await self.way(host, port)
        except Unreached as exc:
            self.say("failed", host, why=str(exc))
            raise
        except (OSError, EOFError, ValueError) as exc:  # (its proxy gone, say)
            why = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
            self.say("failed", host, why=why)
            raise Unreached(REFUSED, why) from None


async def both(*ends: asyncio.StreamReader | asyncio.StreamWriter) -> None:
    """What either end says, to the other, till both are done."""
    reader, writer, there, onward = ends
    try:
        await asyncio.gather(pour(reader, onward), pour(there, writer))
    finally:
        onward.close()


async def pour(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(1 << 16):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()
    else:  # (TLS has no such thing: the proxy's connection ends whole)
        writer.close()


class Listening(socket.socket):
    """A socket that dl-ui listens at already as it hands it over. asyncio would have it listen
    once more as it begins to serve there, which nothing may in a jail."""

    def listen(self, *_: int) -> None:
        pass


async def main(spec: dict) -> None:
    relay = Relay(spec["proxy"], spec["mine"])
    server = await asyncio.start_unix_server(relay.serve, sock=Listening(fileno=0))
    await server.serve_forever()


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as given:
        order = json.load(given)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(order))
