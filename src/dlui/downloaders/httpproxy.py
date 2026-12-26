"""An HTTP proxy for a tool that can't use SOCKS ones, beside it in its job's jail: each connection
that the tool asks it for goes on through the job's profile's proxy, SOCKS or HTTP, which looks its
host's name up. What the tool then says to a site over https stays between the two.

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
import secrets
import socket
import threading
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from dlui.filehosts.relay_run import CONNECT, Streams, both, known, through_http, through_socks

HEAD = 1 << 16  # bytes of a request's head, at most
Way = Callable[[str, int], Awaitable[Streams]]


class Refused(Exception):
    """A request that isn't one: the status it's answered with."""


def serve(listener: socket.socket, proxy: str) -> str:
    """Serve at ``listener`` (on 127.0.0.1), through ``proxy``, in a thread of its own, for as
    long as the runner runs. Its URL, with its password."""
    way = (through_socks if urlsplit(proxy).scheme == "socks5h" else through_http)(proxy)
    word = f"dl-ui:{secrets.token_hex(16)}"
    signed = f"Basic {base64.b64encode(word.encode()).decode()}"

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, EOFError, ValueError, asyncio.LimitOverrunError):
            try:
                await _pass_on(reader, writer, way, signed)
            finally:
                writer.close()

    async def forever() -> None:
        server = await asyncio.start_server(connection, sock=listener, limit=HEAD)
        await server.serve_forever()

    threading.Thread(target=asyncio.run, args=(forever(),), name="http-proxy", daemon=True).start()
    return f"http://{word}@127.0.0.1:{listener.getsockname()[1]}"


async def _pass_on(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, way: Way, signed: str
) -> None:
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT)
    try:
        if not hmac.compare_digest(_signed(head), signed):
            raise Refused("407 Proxy Authentication Required")
        host, port, first = _asked(head)
        there, onward = await asyncio.wait_for(way(host, port), CONNECT)
    except Refused as exc:
        return writer.write(f"HTTP/1.1 {exc}\r\nContent-Length: 0\r\n\r\n".encode())
    except Exception:  # (the profile's proxy gone, or it can't reach the site)
        return writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    if first is None:
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
    else:
        onward.write(first)
    await both(reader, writer, there, onward)


def _signed(head: bytes) -> str:
    """What a request signs in with (``Proxy-Authorization``)."""
    for line in head.decode("latin-1").split("\r\n")[1:]:
        name, _, value = line.partition(":")
        if name.lower() == "proxy-authorization":
            return value.strip()
    return ""


def _asked(head: bytes) -> tuple[str, int, bytes | None]:
    """Where a request goes: ``CONNECT host:port`` (https's), or a plain one (http's), with what
    to say there: as it is, but for a proxy's own (its address whole, its headers for one)."""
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
    path = (at.path or "/") + (f"?{at.query}" if at.query else "")
    kept = [h for h in headers if not h.lower().startswith(("proxy-", "connection:"))]
    said = "\r\n".join([f"{method} {path} {version}", "Connection: close", *kept])
    return host, port or 80, said.encode("latin-1")
