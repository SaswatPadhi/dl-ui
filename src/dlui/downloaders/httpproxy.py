"""An HTTP proxy for a tool that can't use SOCKS ones, beside it in its job's jail: each connection
that the tool asks it for goes on through the job's profile's proxy, SOCKS or HTTP, which looks its
host's name up. What the tool then says to a site over https stays between the two; over http, the
site has it as the tool says it, but for what's a proxy's.

A tool's runner serves it (``serve``) at a socket that dl-ui opened for it (``sandbox.Listener``):
the tool, in the same jail, can connect there and to the profile's proxy, and nowhere else. The
profile's password stays with the runner: no command line says it. The tool has one of its own, for
this proxy: with Docker's ``network_mode: host``, the machine's other programs reach it too.

The standard library alone (its runner is run with ``-I``), and what the browser's way out has of
the ways on (``filehosts.relay_run``)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import re
import secrets
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from dlui.filehosts.relay_run import (
    CONNECT,
    Listening,
    Streams,
    at_http,
    known,
    pour,
    through_http,
    through_socks,
)

HEAD = 1 << 16  # bytes of a request's head, at most
# A header that says whether its connection goes on (aiohttp takes one with a space there too)
_GOES_ON = re.compile(rb"(?:proxy-)?connection[ \t]*:", re.IGNORECASE)


@dataclass(frozen=True)
class Onward:
    """The profile's proxy: ``through`` it, to a host's port. An HTTP one is given plain requests
    whole, once it's connected to (``to``), each signed in with a header (``sign_in``; or none): it
    may let https's port alone be tunneled to."""

    through: Callable[[str, int], Awaitable[Streams]]
    to: Callable[[], Awaitable[Streams]] | None = None
    sign_in: str = ""


class Refused(Exception):
    """A request that isn't one: the status it's answered with."""


def serve(fd: int, proxy: str) -> str:
    """Serve at the socket ``fd`` (``sandbox.Listener``'s, on 127.0.0.1), through ``proxy``, in a
    thread of its own, for as long as the runner runs. Its URL, with its password."""
    listener = Listening(fileno=fd)
    if urlsplit(proxy).scheme == "socks5h":
        onward = Onward(through_socks(proxy))
    else:
        connect, sign_in = at_http(proxy)
        onward = Onward(through_http(proxy), connect, sign_in.strip())
    word = f"dl-ui:{secrets.token_hex(16)}"
    signed = f"Basic {base64.b64encode(word.encode()).decode()}"

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, EOFError, ValueError, asyncio.LimitOverrunError):
            try:
                await _pass_on(reader, writer, onward, signed)
            finally:
                writer.close()

    async def forever() -> None:
        server = await asyncio.start_server(connection, sock=listener, limit=HEAD)
        await server.serve_forever()

    threading.Thread(target=asyncio.run, args=(forever(),), name="http-proxy", daemon=True).start()
    return f"http://{word}@127.0.0.1:{listener.getsockname()[1]}"


async def _pass_on(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, onward: Onward, signed: str
) -> None:
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT)
    try:
        if not hmac.compare_digest(_signed(head), signed):
            raise Refused("407 Proxy Authentication Required")
        host, port, first = _asked(head, onward.sign_in if onward.to else None)
        way = onward.to() if onward.to and first else onward.through(host, port)
        there, out = await asyncio.wait_for(way, CONNECT)
    except Refused as exc:
        return writer.write(f"HTTP/1.1 {exc}\r\nContent-Length: 0\r\n\r\n".encode())
    except Exception:  # (the profile's proxy gone, or it can't reach the site)
        return writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    try:
        if first is None:
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await asyncio.gather(_say(reader, out), pour(there, writer))
        else:
            out.write(first)
            said = re.search(rb"(?im)^content-length:[ \t]*(\d+)", first)
            size = int(said[1]) if said else 0
            await asyncio.gather(_say(reader, out, size), _answer(there, writer))
    finally:
        out.close()


async def _say(
    reader: asyncio.StreamReader, out: asyncio.StreamWriter, size: int | None = None
) -> None:
    """What the tool says there, till it closes: all of it, in a tunnel; of a plain request, its
    content (``size``) alone. More is another request, which would go to that site as it is,
    whichever it's for, with what's said to this proxy alone: the connection ends then."""
    while data := await reader.read(1 << 16):
        out.write(data[:size])
        await out.drain()
        if size is not None:
            if len(data) > size:
                break
            size -= len(data)
    out.close()


async def _answer(there: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """The answer to a plain request, as it comes, but that the tool is told its connection ends
    with it (``_say``)."""
    while (line := await there.readline()).startswith(b"HTTP/"):
        more = re.match(rb"\S+ 1\d\d\b", line)  # ("100 Continue": the answer's to come)
        writer.write(line + b"Connection: close\r\n")
        theirs = False
        while (line := await there.readline()).strip(b"\r\n"):
            if line[:1] not in (b" ", b"\t"):  # (else it goes on with the one before)
                theirs = not _GOES_ON.match(line)
            if theirs:
                writer.write(line)
        if not more:
            break
        writer.write(line)
    writer.write(line)
    await pour(there, writer)


def _signed(head: bytes) -> str:
    """What a request signs in with (``Proxy-Authorization``)."""
    for line in head.decode("latin-1").split("\r\n")[1:]:
        name, _, value = line.partition(":")
        if name.lower() == "proxy-authorization":
            return value.strip()
    return ""


def _asked(head: bytes, sign_in: str | None = None) -> tuple[str, int, bytes | None]:
    """Where a request goes: ``CONNECT host:port`` (https's), or a plain one (http's), with what
    to say there: to its site, as it is, but for a proxy's own (its address whole, its headers for
    one); to an HTTP proxy, whole, with that one's ``sign_in``."""
    line, *headers = head.decode("latin-1").split("\r\n")
    try:
        method, target, version = line.split(" ")
        at = urlsplit(f"//{target}" if method == "CONNECT" else target)
        host, port = known(at.hostname or ""), at.port
    except ValueError:
        raise Refused("400 Bad Request") from None
    if host is None or (method != "CONNECT" and at.scheme != "http"):
        raise Refused("400 Bad Request")
    if method == "CONNECT":
        return host, port or 443, None
    if any(header.lower().startswith("transfer-encoding:") for header in headers):
        raise Refused("411 Length Required")  # (where it ends, only its size says: ``_say``)
    lines = []
    for header in headers:
        if header.lower().startswith("proxy-authorization:"):
            lines += [sign_in] if sign_in else []
        elif sign_in is not None or not header.lower().startswith("proxy-"):
            lines.append(header)
    if sign_in is None:
        target = (at.path or "/") + (f"?{at.query}" if at.query else "")
    said = "\r\n".join([f"{method} {target} {version}", *lines])
    return host, port or 80, said.encode("latin-1")
