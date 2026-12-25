"""Putting the extension in: through Firefox's debugging socket, as a developer would, since
Mozilla's build takes no unsigned one from a folder. A page can't tell that the socket is there
(``navigator.webdriver`` stays false), and nothing in the run's jail can connect to it.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path


class Debugger:
    """One conversation of Firefox's remote debugging protocol: JSON, each with its length."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    async def heard(self) -> dict:
        size = await self.reader.readuntil(b":")
        return json.loads(await self.reader.readexactly(int(size[:-1])))

    async def ask(self, actor: str, what: str, **more) -> dict:
        said = json.dumps({"to": actor, "type": what, **more}).encode()
        self.writer.write(b"%d:%s" % (len(said), said))
        while True:
            answer = await self.heard()
            if answer.get("from") == actor and "type" not in answer:  # (else: news of its own)
                return answer


async def install(socket: str, extension: Path, wait: float) -> None:
    """Put the extension in this folder in, once Firefox listens on that socket."""
    until = time.monotonic() + wait
    while True:
        try:
            reader, writer = await asyncio.open_unix_connection(socket)
            break
        except OSError:
            if time.monotonic() > until:
                raise TimeoutError("Firefox opened no debugging socket") from None
            await asyncio.sleep(0.05)
    try:
        firefox = Debugger(reader, writer)
        await firefox.heard()  # (its greeting)
        root = await firefox.ask("root", "getRoot")
        answer = await firefox.ask(
            root["addonsActor"],
            "installTemporaryAddon",
            addonPath=str(extension),
            openDevTools=False,
        )
        if "error" in answer:
            raise RuntimeError(f"Firefox didn't take the extension: {str(answer)[:300]}")
    finally:
        writer.close()
