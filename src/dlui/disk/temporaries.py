"""How much room dl-ui's own files take, for the Tasks window's Storage: files' pictures, clips and
ends (``.dl-ui``), the partial files held of removed downloads, and in /config, the jobs' folders,
their logs and the tools' caches. Not the trash, nor what's downloaded or downloading."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from dlui.config import Settings
from dlui.store import Store

log = logging.getLogger(__name__)

FRESH = 60.0  # seconds: measured again so long after, at soonest
RESTS = 10  # times as long as it took, if that's longer


def taken(
    folders: Iterable[Path], files: Iterable[Path], over: threading.Event | None = None
) -> int:
    """The bytes that these folders take on the disk, with all that's in them, and these files, as
    ``du`` counts them: what's written of each, once however many names it has. Nothing's counted
    through a link, nor what can't be read. Cut short once it's ``over``."""
    size, seen = 0, set()

    def count(info: os.stat_result) -> None:
        nonlocal size
        if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
            if (file := (info.st_dev, info.st_ino)) in seen:
                return
            seen.add(file)
        size += info.st_blocks * 512

    for file in files:
        with contextlib.suppress(OSError):  # (gone meanwhile, say)
            count(os.lstat(file))
    for top in folders:
        with contextlib.suppress(OSError):  # (not there, say)
            for _, _, names, folder in os.fwalk(top):
                if over and over.is_set():
                    return size
                count(os.fstat(folder))
                for name in names:
                    with contextlib.suppress(OSError):
                        count(os.stat(name, dir_fd=folder, follow_symlinks=False))
    return size


class Temporaries:
    """What they take, measured in a thread as it's asked for, and kept a while: asked for, it's
    what was measured last, at once (None until it was first)."""

    def __init__(self, settings: Settings, store: Store) -> None:
        self.store = store
        self.folders = [
            settings.previews_dir,
            settings.jobs_dir,
            settings.logs_dir,
            settings.config_dir / "cache",
        ]
        self._size: int | None = None
        self._next = 0.0  # when it's to be measured again (monotonic)
        self._task: asyncio.Task[None] | None = None
        self._over = threading.Event()  # (dl-ui stops: it doesn't wait for a slow disk)

    def get(self) -> int | None:
        if self._task is None and time.monotonic() >= self._next:
            self._task = asyncio.create_task(self._measured())
        return self._size

    async def _measured(self) -> None:
        began = time.monotonic()
        try:
            held = [Path(row["hidden"]) for row in await self.store.held() if row["size"] is None]
            self._size = await asyncio.to_thread(taken, self.folders, held, self._over)
        except Exception:  # (a bug: logged; the last one meanwhile)
            log.exception("Failed to measure dl-ui's temporary files")
        finally:
            self._next = time.monotonic() + max(FRESH, RESTS * (time.monotonic() - began))
            self._task = None

    async def stop(self) -> None:
        self._over.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
