"""The driver's end of its extension in the run's Firefox (``extension/``): the copy of it that the
run gets, and the socket on which it says what it finds.

It says so as any page would send something: a request to a made-up host, which its own rule for
the way out leads to that socket. So Firefox speaks SOCKS5 there, as it does to the relay, then
HTTP: what's said is each request's body, JSON.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path

from dlui_browser.protocol import PATTERNS

EXTENSION = Path(__file__).with_name("extension")
LIMIT = 8 << 20  # bytes it may say at once (a page's source, as it's given up on)


def write(
    folder: Path, *, relay: str, driver: str, recipe: dict, taken: bool = False, visit: bool = False
) -> None:
    """The extension, for one run: its sockets and its host's recipe, in run.js; ``taken``: the
    user's from the start (a profile's browser); ``visit``: to a site that checks who comes."""
    shutil.copytree(EXTENSION, folder)
    run = {
        "relay": f"file://{relay}",
        "driver": f"file://{driver}",
        "recipe": recipe,
        "patterns": PATTERNS,
        "taken": taken,
        "visit": visit,
    }
    (folder / "run.js").write_text(f'"use strict";\nconst RUN = {json.dumps(run)};\n')


async def listen(path: str, heard: Callable[[dict], None]) -> asyncio.Server:
    """Hear what a run's extension says: ``heard`` is called with each."""

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        gone = (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.QueueFull)
        gone += (ConnectionError, ValueError)
        try:
            await _socks(reader, writer)
            while (body := await _request(reader)) is not None:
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
