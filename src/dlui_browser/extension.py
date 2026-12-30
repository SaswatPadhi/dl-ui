"""The driver's end of its extension in the run's Firefox (``extension/``): the copy of it that the
run gets, and the socket on which it says what it finds.

It says so as any page would send something: a request to a made-up host, which its own rule for
the way out leads to that socket. So Firefox speaks SOCKS5 there, as it does to the relay, then
HTTP: what's said is each request's body, JSON. One without a body asks what there is for it to do,
and is answered once there's something.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path

from dlui_browser.protocol import PATTERNS, Order

EXTENSION = Path(__file__).with_name("extension")
LIMIT = 8 << 20  # bytes it may say at once (a page's source, as it's given up on)
WAITS = 60  # seconds it's kept waiting for something to do, till it asks anew


def write(folder: Path, order: Order, driver: str) -> None:
    """The extension, for one run: its sockets, its host's recipe, and whose it is, in run.js."""
    shutil.copytree(EXTENSION, folder)
    run = {
        "relay": f"file://{order.relay}",
        "driver": f"file://{driver}",
        "recipe": order.recipe,
        "patterns": PATTERNS,
        "taken": order.taken,
        "browse": order.browse,
        "record": order.record,
    }
    (folder / "run.js").write_text(f'"use strict";\nconst RUN = {json.dumps(run)};\n')


async def listen(
    path: str, heard: Callable[[dict], None], asks: asyncio.Queue[dict]
) -> asyncio.Server:
    """Hear what a run's extension says: ``heard`` is called with each. What it's to do is in
    ``asks``."""

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        gone = (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.QueueFull)
        gone += (ConnectionError, ValueError)
        try:
            await _socks(reader, writer)
            while (body := await _request(reader)) is not None:
                if not body:
                    writer.write(await _ask(asks))
                    continue
                if isinstance(said := json.loads(body), dict):
                    heard(said)
                # (after that: what couldn't be heard now, it says again)
                writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
        except gone:
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    return await asyncio.start_unix_server(connection, path)


async def _ask(asks: asyncio.Queue[dict]) -> bytes:
    """An answer with the next thing it's to do; after a while without any, with none."""
    try:
        ask = json.dumps(await asyncio.wait_for(asks.get(), WAITS)).encode()
    except TimeoutError:
        return b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n"
    return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(ask), ask)


async def _socks(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """SOCKS5's greeting and its request, for whatever host: said to be connected."""
    _, methods = await reader.readexactly(2)
    await reader.readexactly(methods)
    writer.write(b"\5\0")
    kind = (await reader.readexactly(4))[3]
    size = {1: 4, 4: 16}.get(kind) or (await reader.readexactly(1))[0]
    await reader.readexactly(size + 2)
    writer.write(b"\5\0\0\1" + bytes(6))


async def _request(reader: asyncio.StreamReader) -> bytes | None:
    """An HTTP request's body; None once there are no more."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError:
        return None
    size = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            size = int(value)
    if size > LIMIT:
        raise ValueError("too many requests at once")
    return await reader.readexactly(size)
