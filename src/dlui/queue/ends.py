"""A running download's files' ends (``media.ends``), fetched beside it as they download, as
Settings' File ends has them: so that a file opens as it downloads, what reads it reading its end
first (a video's player its index, an archive's reader its list of files). Each is kept, apart
from its file, in the download's folder of dl-ui's own (``.dl-ui/<job>/ends``) while its file
downloads, and taken away once it's whole, or once the run's tool stops.

A file host's link serves one connection at a time (``Downloader.one_connection``). There, the
download is paused while the end is fetched, and only if it can be resumed. This is done once: the
end is kept for the download's later runs, until the file is whole.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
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
    """A file's end, as kept: where (``path``), from where in the file (``start``), how big the
    file is (``total``), as its server said, and whether it plays only with it (``needed``)."""

    path: Path
    start: int
    total: int
    needed: bool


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
        self._writing: object = None  # what its tool says it's writing, as it was last looked at
        self._clearing = asyncio.Lock()
        # Set (another in its place) each time it's looked at what its tool is on: there may be
        # more of a file by then, or it's no longer on it
        self.looked = asyncio.Event()

    def on(self) -> list[str]:
        """The files its tool is on, by their keys."""
        return [k for k in self.run.state.stats.get("downloading") or () if isinstance(k, str)]

    def look(self) -> None:
        """What its tool is on, looked at as it runs: a file still downloading after AFTER has its
        end fetched; one it's no longer on (whole, or left) has its end taken away."""
        keys = set(self.on())
        now = time.monotonic()
        self._turn()
        for key in [key for key in self._seen if key not in keys]:
            self._drop(key)
        for key in keys:
            if now - self._seen.setdefault(key, now) >= AFTER and key not in self._fetching:
                self._fetching[key] = asyncio.create_task(self._fetch(key))
        self._tell()

    def _turn(self) -> None:
        """Its tool may be on another file of the same (a video's sound, after its picture): what
        was kept isn't that one's end."""
        if (writing := self.run.state.notes.get("writing")) != self._writing:
            self._writing = writing
            for key in list(self._seen):
                self._drop(key)

    def tool_ends(self) -> None:
        """Its tool stopped: its files' ends are taken away (fetched again as it runs again)."""
        for key in {*self._seen, *self._fetching, *self.kept}:
            self._drop(key)
        self._tell()

    def purged(self) -> None:
        """Those kept were deleted (Settings' Storage): each is fetched again only as someone opens
        its file (``now``)."""
        for key in self.kept:
            self._seen[key] = math.inf
            self._fetching.pop(key, None)
        self.kept.clear()

    def cancel(self) -> None:
        """Stop fetching: the run is about to stop its tool."""
        for task in self._fetching.values():
            task.cancel()

    def _tell(self) -> None:
        self.looked.set()
        self.looked = asyncio.Event()

    async def now(self, key: str) -> bool:
        """Once the end of a file its tool is on is fetched, now if it wasn't yet; or isn't to be.
        False if what says where it is isn't there yet, or its tool left the file meanwhile."""
        self._turn()
        self._seen.setdefault(key, time.monotonic())
        if not (task := self._fetching.get(key)):
            task = self._fetching[key] = asyncio.create_task(self._fetch(key))
        await asyncio.wait({task})
        return self._fetching.get(key) is task

    def _drop(self, key: str) -> None:
        self._seen.pop(key, None)
        if task := self._fetching.pop(key, None):
            task.cancel()
        end = self.kept.pop(key, None)
        if end and not (self.run.tool.one_connection and self.run.state.stats.get("partial")):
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
            log.info("Job %s: could not fetch the end of %s: %s", job.id, redact(key), exc)
            if self.run.tool.one_connection:  # (its log says that it was paused for it)
                said = f"could not fetch the end of the file: {exc}"
                await asyncio.to_thread(self.manager.commands.log_line, job.id, said)

    async def _fetched(self, key: str) -> object:
        """Its end, fetched and kept if it's one Settings has, and needs one; ``_LATER`` if what
        says isn't there yet."""
        run, job, chosen = self.run, self.run.job, previews.chosen
        tool, ctx = run.tool, run.ctx
        if not (tool and ctx) or (tool.quota and not chosen.ends_quota):
            return None
        once, stats = tool.one_connection, run.state.stats
        if once:
            if end := stats.get("file_end"):  # (by an earlier run)
                if await asyncio.to_thread(safefs.exists, self._path(key), self.root):
                    self.kept[key] = End(self._path(key), *end)
                    return None  # (else it was purged since)
            elif "file_end" in stats:  # (it failed)
                return None
            if not tool.resumable(job.url, self.manager.options(job), stats):
                return None
        on = self.on()
        items = await self.manager.store.undone(job.id, {key, *on})
        item = next((one for one in items if one.key == key), None)
        if not item:  # (one not listed yet, curl's; or a video, said by its id and its link)
            if items or key not in on[:1]:
                return None
            item = Item(key=key, name="")
        if not (found := await asyncio.to_thread(tool.partial, ctx, item, run.state)):
            return _LATER
        path = Path(found)
        name = tool.named(found, ctx.url, item)
        kind = ends.group(name)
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
            self.manager.options(job),
            ctx,
            lambda argv: self.manager.commands.capture(
                job.id, argv, ctx, "finding a file's end", quiet=True
            ),
            run.state,
        )
        if media is None:
            return None
        if once:
            said = "paused to fetch the end of the file"
            await asyncio.to_thread(self.manager.commands.log_line, job.id, said)
        async with run.tool_paused() if once else contextlib.nullcontext():
            if once:
                stats["file_end"] = []  # (never again for this download, even if this fails)
            for _ in range(2):  # (a zip's or 7z's: where its list is, then that)
                asked = part if kind == "archives" else ends.in_blocks(part)
                room = most + ends.BLOCK  # (its block's start comes on top of what Settings has)
                data, start, total = await previews.fetch_part(
                    media, ctx, asked, room, media.kind or _AS[kind], patient=True
                )
                at = start if part.start is None else part.start
                more = await asyncio.to_thread(ends.then, how, read, data[at - start :], at, total)
                if more is None:
                    end = End(self._path(key), start, total, how in ends.NEEDED)
                    return await self._keep(key, name, data, end)
                if (more.stop or total) - (more.start or 0) > most:
                    return None
                part = more
        return None

    def _path(self, key: str) -> Path:
        return self.folder / hashlib.sha256(key.encode()).hexdigest()[:16]

    async def _keep(self, key: str, name: str, data: bytes, end: End) -> None:
        """A file's end, as it came: kept, unless its file was left meanwhile."""
        async with self._clearing:
            if not self._cleared:
                await asyncio.to_thread(self._clear)
                self._cleared = True
        await asyncio.to_thread(safefs.write, end.path, self.root, data)
        if self._fetching.get(key) is not _me():  # left meanwhile
            safefs.unlink(end.path, self.root)
            return
        self.kept[key] = end
        if self.run.tool.one_connection:
            self.run.state.update(file_end=[end.start, end.total, end.needed])
        said = "Job %s: fetched the end of %s, from byte %s of %s"
        log.info(said, self.run.job.id, name, end.start, end.total)

    def _clear(self) -> None:
        """The folder made, and what an earlier run left in it taken away."""
        makedirs(self.folder, self.root)
        for name in safefs.names(self.folder, self.root):
            safefs.unlink(self.folder / name, self.root)


class Coming:
    """A file that a run's tool is writing (by its ``key``: None, the only one it's on, not
    listed), as a player has it: what's there of it, and its end, where that's fetched."""

    def __init__(self, of: Ends, key: str | None) -> None:
        self.of, self._key = of, key

    @property
    def key(self) -> str | None:
        return next(iter(self.of.on()), None) if self._key is None else self._key

    @property
    def end(self) -> End | None:
        return self.of.kept.get(self.key or "")

    async def opened(self, file: int) -> End | None:
        """Its end, as someone opens it (``file``: its descriptor). One that doesn't start to play
        without it has it fetched at once, not after AFTER, and waited for, if it's to be."""

        def read(at: int, size: int) -> bytes:
            return os.pread(file, size, at)

        while not self.end and self.of.run.tool_running:
            looked = self.of.looked
            if key := self.key:  # (it says which it's on a moment after it begins)
                if key not in self.of.on():
                    break
                with contextlib.suppress(ends.Later):
                    if not await asyncio.to_thread(ends.plays_with, read):
                        break
                    if await self.of.now(key):
                        break
            await looked.wait()
        return self.end

    def tail(self, total: int) -> tuple[int, int] | None:
        """From where in it its end is, and what that's kept in, opened; None if it isn't there
        (anymore), or is that of a file of another size than ``total``."""
        if (end := self.end) and end.total == total:
            with contextlib.suppress(OSError):
                return end.start, safefs.opened(end.path, self.of.root)
        return None

    def more(self) -> asyncio.Event | None:
        """What's set as there may be more of it; None if there won't be (its tool has done with
        it, or dl-ui is stopping)."""
        return None if not self.end or self.of.manager.bus.closed else self.of.looked


def _me() -> asyncio.Task[object] | None:
    return asyncio.current_task()
