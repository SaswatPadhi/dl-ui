"""A running download's files' ends (``media.ends``), fetched beside it as they download, as
Settings' File ends has them: so that a file opens as it downloads, what reads it reading its end
first (a video's player its index, an archive's reader its list of files). Each is kept, apart
from its file, in the download's folder of dl-ui's own (``.dl-ui/<job>/ends``) while its file
downloads, and taken away once it's whole, or once the run's tool stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from dlui import safefs
from dlui.downloaders import Item, mega
from dlui.errors import OverQuota, UserError
from dlui.media import ends, previews
from dlui.media.thumbs import makedirs
from dlui.proxies import redact

if TYPE_CHECKING:
    from dlui.queue.runs import Run

log = logging.getLogger(__name__)

AFTER = 5.0  # s: a file still downloading after this long has its end fetched (sooner done: none)
# How each kind's end is asked for, as a browser would: a video's player, an audio file's; a file
# opened by its link, from a place in it
_AS = {"videos": "video", "audio": "audio", "archives": "page"}
_LATER = object()  # (what says where a file's end is isn't there yet: looked at again)


@dataclass(frozen=True)
class End:
    """A file's end, as kept: where (``path``), from where in the file (``start``), and how big
    the file is (``total``), as its server said."""

    path: Path
    start: int
    total: int


class Ends:
    """A run's files' ends: fetched as its tool downloads them, kept till they're whole."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.manager = run.manager
        self.root = run.settings.download_dir
        self.folder = run.settings.previews_dir / run.job.id / "ends"
        self.kept: dict[str, End] = {}  # by its file's key
        # By their keys: when each file its tool is on was first seen downloading (monotonic), and
        # the fetch of its end (done, or being: once a run, but where what says isn't there yet)
        self._seen: dict[str, float] = {}
        self._fetching: dict[str, asyncio.Task[None]] = {}
        # What an earlier run left (dl-ui stopped as it ran): taken away as the first end is kept
        self._cleared = False
        self._clearing = asyncio.Lock()

    def look(self) -> None:
        """What its tool is on, looked at as it runs: a file still downloading after AFTER has its
        end fetched; one it's no longer on (whole, or left) has its end taken away."""
        keys = {k for k in self.run.state.stats.get("downloading") or () if isinstance(k, str)}
        now = time.monotonic()
        for key in [key for key in self._seen if key not in keys]:
            self._drop(key)
        for key in keys:
            if now - self._seen.setdefault(key, now) >= AFTER and key not in self._fetching:
                self._fetching[key] = asyncio.create_task(self._fetch(key))

    def tool_ends(self) -> None:
        """Its tool stopped: its files' ends are taken away (fetched again as it runs again)."""
        for key in {*self._seen, *self._fetching, *self.kept}:
            self._drop(key)

    def _drop(self, key: str) -> None:
        self._seen.pop(key, None)
        if task := self._fetching.pop(key, None):
            task.cancel()
        if end := self.kept.pop(key, None):
            with contextlib.suppress(OSError):
                safefs.unlink(end.path, self.root)

    async def _fetch(self, key: str) -> None:
        job = self.run.job
        try:
            if await self._fetched(key) is _LATER and self._fetching.get(key) is _me():
                del self._fetching[key]  # (looked at again, as its tool goes on)
        except OverQuota as exc:  # (its profile's MEGA downloads, clips and ends wait)
            await self.manager.quotas.note(job.proxy_id, mega.quota_until(exc.wait))
        except (OSError, ValueError, UserError) as exc:  # not fetched: its server refused, say
            log.info("job %s: the end of %s isn't fetched: %s", job.id, redact(key), exc)

    async def _fetched(self, key: str) -> object:
        """Its end, fetched and kept if it's one Settings has, and needs one; ``_LATER`` if what
        says isn't there yet."""
        run, job, chosen = self.run, self.run.job, previews.chosen
        tool, ctx = run.tool, run.ctx
        if not (tool and ctx) or (tool.quota and not chosen.ends_quota):
            return None
        items = await self.manager.store.undone(job.id, {key})
        item = items[0] if items else Item(key=key, name="")  # (one file, not listed yet: curl's)
        if not (found := await asyncio.to_thread(tool.partial, ctx, item, run.state)):
            return _LATER
        path = Path(found)
        kind = ends.group(item.name or path.name)
        if not (kind and getattr(chosen, f"ends_{kind}")):
            return None
        if tool.quota and self.manager.quotas.until(job.proxy_id):
            return None  # (over MEGA's transfer quota: its download waits too)

        def read(at: int, size: int) -> bytes:
            fd = safefs.opened(path, self.root, resolve=safefs.LINKS)
            try:
                return os.pread(fd, size, at)
            finally:
                os.close(fd)

        try:
            first = await asyncio.to_thread(ends.first, read)
        except ends.Later:
            return _LATER
        if not first:
            return None  # (none needed: an MP4 with its index first, say)
        how, part = first
        most = chosen.ends_most << 20
        if (part.last or (part.stop or part.start or 0) - (part.start or 0)) > most:
            return None  # (as far as its size is known by now)
        media = await tool.file_source(
            item,
            job.options,
            ctx,
            lambda argv: self.manager.commands.capture(
                job.id, argv, ctx, "finding a file's end", quiet=True
            ),
        )
        if media is None:
            return None
        for _ in range(2):  # (a zip's or 7z's: where its list is, then that)
            data, start, total = await previews.fetch_part(media, ctx, part, most, _AS[kind])
            more = await asyncio.to_thread(ends.then, how, read, data, start, total)
            if more is None:
                return await self._keep(key, item.name or path.name, data, start, total)
            if (more.stop or total) - (more.start or 0) > most:
                return None
            part = more
        return None

    async def _keep(self, key: str, name: str, data: bytes, start: int, total: int) -> None:
        """A file's end, as it came (from ``start``, of a file of ``total`` bytes): kept, unless
        its file was left meanwhile."""
        path = self.folder / hashlib.sha256(key.encode()).hexdigest()[:16]
        async with self._clearing:
            if not self._cleared:
                await asyncio.to_thread(self._clear)
                self._cleared = True
        await asyncio.to_thread(safefs.write, path, self.root, data)
        if self._fetching.get(key) is not _me():  # left meanwhile
            safefs.unlink(path, self.root)
            return
        self.kept[key] = End(path, start, total)
        log.info(
            "job %s: the end of %s fetched, from byte %s of %s", self.run.job.id, name, start, total
        )

    def _clear(self) -> None:
        """The folder made, and what an earlier run left in it taken away."""
        makedirs(self.folder, self.root)
        for name in safefs.names(self.folder, self.root):
            safefs.unlink(self.folder / name, self.root)


def _me() -> asyncio.Task[object] | None:
    return asyncio.current_task()
