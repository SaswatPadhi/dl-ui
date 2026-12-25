"""Each browser's way out: a socket of its own in the folder dl-ui shares with the browser's
container, and behind it a program (``relay_run``) that leads through the run's proxy profile, in a
jail which reaches that profile's proxy alone. dl-ui makes no connection itself."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from dlui.jail import sandbox
from dlui.proxies import ProxyProfile, redact, scrubbed_env

log = logging.getLogger(__name__)

_RUN = Path(__file__).with_name("relay_run.py")


def _listener(path: Path) -> socket.socket:
    _gone(path)
    listener = socket.socket(socket.AF_UNIX)
    try:
        listener.bind(str(path))
        path.chmod(0o666)  # (its browser is another user, in the other container)
        listener.listen(128)
    except BaseException:
        listener.close()
        raise
    return listener


def _gone(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


@contextlib.asynccontextmanager
async def way_out(
    path: Path,
    proxy: ProxyProfile | None,
    reach: frozenset[sandbox.Address] | sandbox.Direct,
    said: Callable[[dict[str, str]], None],
    what: str,
) -> AsyncIterator[asyncio.Task[int]]:
    """A relay at ``path``, for as long as the block lasts, through ``proxy`` (None: Direct), as
    ``sandbox.pinned`` has it with its ``reach``. ``said`` is told what it says; ``what`` is whose
    it is, for the server log. The task ends if it does, which it shouldn't."""
    mine = sorted(reach.hosts) if isinstance(reach, sandbox.Direct) else []
    spec = sandbox.Secret("way-out", json.dumps({"proxy": proxy and proxy.url, "mine": mine}))
    # A page may try addresses it has no business with: turned down, which is no news
    jail = sandbox.Jail(to=reach, what=what, quiet=True)
    try:
        with _listener(path) as listener:
            proc = await sandbox.spawn(
                [sys.executable or "python3", "-I", "-S", str(_RUN), spec],
                jail,
                env=scrubbed_env(dict(os.environ)),
                stdin=listener,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        hearing = asyncio.create_task(_hear(proc, said, what))
        try:
            yield hearing
        finally:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await hearing
    finally:
        _gone(path)


async def _hear(
    proc: asyncio.subprocess.Process, said: Callable[[dict[str, str]], None], what: str
) -> int:
    assert proc.stdout and proc.stderr
    errors = asyncio.create_task(proc.stderr.read())
    async for line in proc.stdout:
        try:
            said(json.loads(line))
        except ValueError:
            log.warning("%s: its way out said what isn't JSON", what)
    if why := redact((await errors).decode("utf-8", "replace")).strip():
        log.warning("%s: its way out: %s", what, why.splitlines()[-1])
    return await proc.wait()
