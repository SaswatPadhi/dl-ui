"""Run one tool as a subprocess: stream its output, support cancellation."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path

from dlui.errors import UserError
from dlui.jail.sandbox import Jail, close_pipes, spawn

log = logging.getLogger(__name__)

LineHandler = Callable[[str, str], Awaitable[None]]

# Tools print progress with bare \r (curl's meter) or \n; treat both as line ends.
_LINE_END = re.compile(rb"\r\n|\r|\n")


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


async def run_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    on_line: LineHandler,
    cancel: asyncio.Event,
    jail: Jail,
    kill_grace: float = 10.0,
    started: Callable[[int], None] | None = None,
) -> int:
    """Run ``argv`` in its own process group, in ``jail``, and return its exit code.

    Every output line is passed to ``on_line(line, stream)`` where stream is
    "out" or "err". Setting ``cancel`` sends SIGTERM to the whole process
    group (including ffmpeg children), then SIGKILL after ``kill_grace``.
    ``started(pid)``, if given, is told the process's id as it starts.
    """
    try:
        proc = await spawn(
            argv,
            jail,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        if exc.filename != argv[0]:
            raise
        raise UserError(f"{os.path.basename(argv[0])} is not installed") from exc
    if started:
        started(proc.pid)

    async def pump(stream: asyncio.StreamReader, name: str) -> None:
        pending = b""
        while chunk := await stream.read(65536):
            pending += chunk
            *lines, pending = _LINE_END.split(pending)
            for raw in lines:
                if raw.strip():
                    await _deliver(raw, name)
        if pending.strip():
            await _deliver(pending, name)

    async def _deliver(raw: bytes, name: str) -> None:
        try:
            await on_line(raw.decode("utf-8", "replace").rstrip(), name)
        except Exception:  # a parser bug must not kill the download
            log.exception("Output handler failed")

    assert proc.stdout is not None and proc.stderr is not None
    pumps = asyncio.ensure_future(
        asyncio.gather(pump(proc.stdout, "out"), pump(proc.stderr, "err"))
    )
    cancelled = asyncio.ensure_future(cancel.wait())
    try:
        await asyncio.wait({pumps, cancelled}, return_when=asyncio.FIRST_COMPLETED)
        if cancel.is_set() and proc.returncode is None:
            _signal_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), kill_grace)
            except TimeoutError:
                _signal_group(proc, signal.SIGKILL)
        await pumps
        return await proc.wait()
    finally:
        cancelled.cancel()
        if proc.returncode is None:
            _signal_group(proc, signal.SIGKILL)
            close_pipes(proc)
            with contextlib.suppress(Exception):
                await proc.wait()
        if not pumps.done():
            pumps.cancel()  # which gather reports as its error; an expected one, so mark it seen
            pumps.add_done_callback(lambda done: done.cancelled() or done.exception())
