"""Checksums of downloaded files, for copies that are the same bytes: as little of each file read as
tells them apart. Only files of the same size as another can be (``queue.dupes`` asks for those
alone); of those, a partial checksum first (their start, middle and end), then, of those whose
partial checksums are the same too, the whole one, in a jail of its own, at the lowest
priorities (the disk's too: it's read whole). Both are kept beside the Downloads window's small
copies (``<its name there>.sum``), as the file is then: it changes, they're found again."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import stat
import sys
from pathlib import Path

from dlui import safefs
from dlui.jail import sandbox
from dlui.media import thumbs
from dlui.proxies import scrubbed_env

log = logging.getLogger(__name__)

PIECE = 1 << 16  # bytes of a file at each of its start, middle and end: its partial checksum's
_SUM = re.compile(r"[0-9a-f]{64}")
# Its whole checksum, printed, as Python works it out in the jail (nothing of dl-ui's imported):
# of a file alone, never waiting on what isn't one (a pipe swapped in for it, say)
_WHOLE = (
    "import hashlib, os, stat, sys\n"
    "fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)\n"
    "if not stat.S_ISREG(os.fstat(fd).st_mode):\n"
    "    sys.exit(1)\n"
    "with os.fdopen(fd, 'rb') as file:\n"
    "    print(hashlib.file_digest(file, 'sha256').hexdigest())\n"
)


def partial(root: Path, rel: str, size: int) -> str | None:
    """The partial checksum of a downloaded file (``rel``, in the downloads: ``root``, as the
    Downloads window names it; through links that stay in it): of PIECE bytes at each of its
    start, middle and end (compared with those of files of its size alone). None if it isn't
    there, or isn't that size any more. (In a thread: it reads at most three pieces.)"""
    try:
        fd = safefs.opened(root / rel, root, resolve=safefs.LINKS)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return None
        digest = hashlib.sha256()
        for at in sorted({0, max(0, size // 2 - PIECE // 2), max(0, size - PIECE)}):
            digest.update(os.pread(fd, PIECE, at))
        return digest.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


async def whole(root: Path, rel: str) -> str | None:
    """The SHA-256 of all of a downloaded file (``rel``, in the downloads: ``root``), read in a
    jail of its own, which reads it alone (through its links in the downloads too) and writes
    nothing, at the lowest priorities. None if it isn't there, isn't a file, or couldn't be
    read."""
    jail = sandbox.Jail(
        to=frozenset(),
        read=(sandbox.Beneath(root, root / rel, True),),
        write=(),
        what="a file's checksum",
        idle=True,
    )
    try:
        proc = await sandbox.spawn(
            [sys.executable, "-I", "-c", _WHOLE, str(root / rel)],
            jail,
            env=scrubbed_env(dict(os.environ)),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:  # (gone meanwhile, or a link out of the downloads now, say)
        log.debug("Could not read all of %s: %s", rel, exc)
        return None
    try:
        out, _ = await proc.communicate()
    finally:
        if proc.returncode is None:  # stopped
            proc.kill()
            await proc.wait()
    said = out.decode(errors="replace").strip()
    return said if proc.returncode == 0 and _SUM.fullmatch(said) else None


def kept(path: Path, root: Path) -> tuple[str, str | None] | None:
    """A file's checksums as they're kept (``path``: ``<its name>.sum``): its partial one, and
    its whole one if that's known; None if none are."""
    with contextlib.suppress(OSError, ValueError):
        if (said := safefs.read(path, root, limit=256)) is not None:
            sums = said.decode().split()
            if sums and all(_SUM.fullmatch(s) for s in sums[:2]):
                return sums[0], sums[1] if len(sums) > 1 else None
    return None


def keep(path: Path, root: Path, part: str, full: str | None) -> None:
    """Keep a file's checksums (``path``: ``<its name>.sum``, in dl-ui's own folders: made if they
    aren't there), its partial one, and its whole one if it's known."""
    thumbs.makedirs(path.parent, root)
    safefs.write(path, root, part if full is None else f"{part} {full}")
