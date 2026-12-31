"""A job's files' pictures and clips: those a page asks for, and the first files' ahead of time. A
picture comes from its site (thumbs), and a clip is cut from the video there (previews); a
downloaded file's are made from it, once for every window (peeks). What's known of a file past its
listing comes with them: what a picture says of itself (its size, its EXIF: about), looked at as
its picture is fetched from its site, and a video's size, as its clips are cut. All are kept with
the downloads."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import itertools
import json
import logging
import math
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dlui import safefs
from dlui.disk import browse, peeks
from dlui.downloaders import Downloader, Item, Media, RunContext, mega
from dlui.downloaders.base import downloaded_path
from dlui.errors import JobError, NoSourceNow, OverQuota
from dlui.media import about, previews
from dlui.media.ends import Part
from dlui.media.previews import (
    NO_CLIPS,
    Choice,
    Refused,
    Relay,
    Unseekable,
    cut,
    firsts,
    length,
    preview_id,
    starts,
)
from dlui.media.thumbs import (
    fetching,
    frame_later,
    frames_later,
    framing,
    from_url,
    makedirs,
    stop_fetching,
    tell,
    thumb_id,
    thumbnail,
)
from dlui.queue.tasks import CLIPS, PICTURES, done_by
from dlui.queue.turns import AHEAD, Turns
from dlui.store import PAUSED, QUEUED, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

# Seconds a video's source is used for its clips (sites' links expire: one its server turns down
# as if it had, Refused.stale, is found again at once)
SOURCE_TTL = 3600.0
# Seconds a video whose tool finds no source of one file for it just now (NoSourceNow: streamed in
# parts, as its site has it for now) goes without clips, till it's asked again
NO_SOURCE_TTL = 600.0
# What came of a picture fetched while its profile's idle (Pictures.quietly)
CAME, GONE, LATER = "came", "gone", "later"


class ClipLater(Exception):
    """A clip couldn't be cut just now (its site didn't answer, say): it's tried again when
    it's next asked for; not before ``until``, where that's known (MEGA's quota, used up)."""

    def __init__(self, message: str, until: str | None = None) -> None:
        super().__init__(message)
        self.until = until


def pictured(tool: Downloader, item: Item) -> bool:
    """Whether a downloaded file's picture is made from the file itself: a picture's or a
    video's, by its name (as the download folder's files' are), or a video's as its tool has it
    (yt-dlp's, named by their titles). No other file's (an archive's, say): there's nothing in
    it to make one of, and trying reads it."""
    return browse.kind(item.name) in peeks.SHOWN or tool.previews(item)


def _inside(path: Path, root: Path) -> bool:
    """Whether ``path`` is in ``root``, its links followed (a file a tool would save)."""
    return path.resolve().is_relative_to(root.resolve())


def _retry_after(until: str | None) -> dict[str, str] | None:
    """When to ask again (Retry-After, in seconds from now), where it's known."""
    if not until:
        return None
    wait = (datetime.fromisoformat(until) - datetime.now(UTC)).total_seconds()
    return {"Retry-After": str(max(1, math.ceil(wait)))}


class _Viewing:
    """What windows show that's being made: how much, and ``over`` while it's nothing."""

    def __init__(self) -> None:
        self._now = 0
        self.over = asyncio.Event()
        self.over.set()

    @contextlib.contextmanager
    def __call__(self) -> Iterator[None]:
        self._now += 1
        self.over.clear()
        try:
            yield
        finally:
            self._now -= 1
            if not self._now:
                self.over.set()


class Pictures:
    """Listed jobs' files' pictures and clips. What the file picker asks for goes first (each job's
    turns). Those ahead of time take turns with their job's profile's lookups: one at a time while
    files or sizes are being found through it, or wait their turn (but those listed again in the
    background), else as many as it has (Shared), the jobs whose came first first; none while a
    clip the file picker asked for is being cut through the same profile (``viewing``)."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        self.tasks = manager.tasks
        # Each download's pictures and clips, as many at once as Settings says (previews.chosen):
        # those the file picker asks for first (the clips of the file it asked for last first),
        # then those prefetched (by job id and kind: PICTURES, CLIPS).
        self._turns: dict[tuple[str, str], Turns] = {}
        # Jobs whose first pictures and clips are fetched ahead of time: by whom
        self.prefetching: dict[str, object] = {}
        self._viewed = _Viewing()  # (all windows'; and those fetched through each profile)
        self._viewed_by: dict[str, _Viewing] = collections.defaultdict(_Viewing)
        self._ahead_order = itertools.count()  # jobs' pictures and clips ahead of time: in turn
        self.relay = Relay()  # FFmpeg reads the videos it cuts clips of from here
        # The file the picker asked for clips of last (hovered, or swiped across last): its go
        # first, then others' asked for before, then those prefetched.
        self._shown: tuple[str, int] | None = None  # (job id, idx) of that file
        self._clips: dict[tuple[str, str, int], asyncio.Task] = {}  # being cut
        # Videos, as found (or that none of one file was, just now)
        self._sources: dict[tuple[str, str], tuple[float, Media | NoSourceNow | None]] = {}
        self._profile_gen: dict[str, int] = {}  # bumped when a profile's proxy changes
        self.peeks: peeks.Peeks | None = None  # the downloaded files' own, by path
        self.quiet: set[Path] = set()  # being fetched while nothing waits for them (quietly)
        # Those of files being downloaded, fetched to show meanwhile: once each (by job id and idx)
        self._meanwhile: dict[tuple[str, int], asyncio.Task[None]] = {}
        # What pictures say of themselves, being looked at (by job id and file key: known), and
        # those of them that a window asks for, which go first
        self._learning: dict[tuple[str, str], asyncio.Task] = {}
        self._first: set[tuple[str, str]] = set()

    async def thumbnail(self, job_id: str, idx: int, rank: int = 0) -> Path:
        """A small picture of a listed file (see _picture), fetched or made once: before those
        fetched ahead of time, and (``rank`` -1) before others asked for (an open copies
        window's)."""
        job = await self.manager.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not item or not (item.thumb or item.done or (tool and tool.previews(item))):
            raise JobError("No thumbnail for this file", 404)
        job, ctx = await self.context(job)
        turn = self._turns_of(job_id, PICTURES)(lambda: rank)  # (before those prefetched)
        if not (path := await self._picture(job, tool, ctx, item, turn)):
            raise JobError("Could not get a thumbnail for this file", 404)
        return path

    async def _picture(
        self,
        job: Job,
        tool: Downloader | None,
        ctx: RunContext,
        item: Item,
        slots: asyncio.Semaphore | None = None,
        allow_frame: bool = True,
        idle: bool = False,
        refused: Callable[[], Awaitable[None]] | None = None,
    ) -> Path | None:
        """A small picture of a listed file, kept in the cache folder: one fetched before, as it
        is; else a downloaded file's, made from the file itself, with nothing fetched; else
        fetched from its site, through the job's proxy; else (when a video has no thumbnail or
        its fetch fails permanently) a single frame grabbed from the video via the relay. None if
        it has none. ``idle``: ahead of time, for no window. ``refused`` is told of a link turned
        down as if it had expired (else its job's files are listed again)."""
        folder, root = self.folder(job.id) / "thumbs", ctx.kept_dir
        if item.thumb and safefs.exists(kept := folder / f"{thumb_id(item.thumb)}.webp", root):
            return kept
        if not item.thumb and safefs.exists(
            grabbed := folder / f"{thumb_id(f'video:{item.key}')}.webp", root
        ):
            return grabbed
        made = folder / f"{thumb_id(f'file:{item.key}')}.webp"  # (from the file, downloaded)
        if safefs.exists(made, root):  # (made before: of a file in the trash now, say)
            return made
        if (
            item.done
            and tool
            and pictured(tool, item)  # (else none's made of it)
            and (here := await asyncio.to_thread(downloaded_path, tool, ctx, item))
        ):
            if await self._shared(here, made, shown=not idle):
                return made
            mine = f"file:{item.key}"  # (the items' thumb names it so too)
            if path := await thumbnail(mine, ctx, folder, slots, item.name, here, item.duration):
                return path

        if ctx.anothers(item):
            return None  # (its link isn't its profile's: once it's listed again)
        can_frame = bool(tool and not item.done and tool.previews(item))
        if tool and previews.spared(tool.quota, item.done):
            allow_frame = False  # (not even on demand)
        fallback = (
            functools.partial(self._video_frame, job, tool, ctx, item, idle=idle)
            if can_frame and allow_frame
            else frame_later  # (an ask that may grab it does so: one ahead of time doesn't)
            if can_frame
            else None
        )
        if not item.thumb:
            if not (can_frame and allow_frame):
                return None
            return await thumbnail(
                f"video:{item.key}", ctx, folder, slots, item.name, fallback=fallback
            )
        if tool and not item.done and not tool.whole(item):  # (its picture isn't the file itself)
            self._learn_later(job, tool, ctx, item)
        if tool and tool.own_picture(item):  # (MEGA's: encrypted)
            get = functools.partial(tool.fetch_picture, item, ctx)
            return await thumbnail(
                item.thumb, ctx, folder, slots, item.name, get=get, fallback=fallback
            )

        if tool:
            own, headers = tool.asks_with(item, item.thumb, ctx)
            ctx = replace(ctx, own=own, headers=headers)

        async def expired() -> None:  # (its link as its listing found it: listed again)
            if tool and tool.listed_source(item, job.url):
                await self.manager.listings.relist(job.id)

        fetch = functools.partial(
            thumbnail, item.thumb, ctx, folder, slots, item.name, refused=refused or expired
        )
        full = bool(tool and not item.done and tool.whole(item))
        if full and (not previews.chosen.full_images or self.manager.dispatcher.reason):
            return None  # (Settings has none fetched in full; or the disk has no room for them)
        if not (tool and full and item.selected):
            return await fetch(fallback=fallback)
        # The picture is the file itself: fetching it is downloading it, so a chosen file's is kept
        # as its download, never fetched again (another's isn't, as it may never be downloaded).
        whole = await asyncio.to_thread(tool.destination, ctx, item)
        if not (whole and _inside(whole, ctx.download_dir)):
            return None
        path = await fetch(whole=whole, rate=self.manager.speed_limit)
        if path and await asyncio.to_thread(safefs.exists, whole, ctx.download_dir, safefs.LINKS):
            await self._kept_whole(job.id, tool, ctx, item, whole)
        return path

    async def _shared(
        self, here: Path, path: Path, n: int | None = None, shown: bool = True
    ) -> bool:
        """A downloaded file's (``here``) picture, or its clip ``n``, as the download folder has it
        (made first, if need be: ``shown`` in a window, or ahead of time), put at ``path`` as its
        job's too, for as long as that has it: the same file, not made again. False if it has none
        there (a file that isn't a picture or a video by its name, say)."""
        if not self.peeks:
            return False
        root = self.settings.cache_dir
        rel, kept = safefs.relative(here, self.settings.download_dir), None
        if n is not None:
            kept = await self.peeks.clip(rel, n, shown)
        else:
            with contextlib.suppress(OSError):  # (none for now: no CPU to spare in time, say)
                kept = await self.peeks.picture(rel, shown)
        if not kept:
            return False

        def share() -> None:
            for suffix in (".phash", kept.suffix):  # (what it looks like first: known with it)
                with contextlib.suppress(FileNotFoundError):  # (a clip's: not known yet)
                    safefs.share(kept.with_suffix(suffix), path.with_suffix(suffix), root)

        def framed(_: object) -> None:
            with contextlib.suppress(OSError):  # (its job's removed meanwhile, say)
                share()
                tell(path)

        under_way = framing().get(kept)  # (looked for first: it may be done as the others are)
        try:
            await asyncio.to_thread(makedirs, path.parent, root)
            await asyncio.to_thread(share)
        except OSError as exc:  # (a full disk, say)
            log.debug("Could not copy the thumbnail and previews of %s to its job: %s", rel, exc)
            return False
        if under_way:  # (what a clip's frames look like: once it's known)
            under_way.task.add_done_callback(framed)
        else:
            tell(path)
        return True

    async def _video_frame(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        item: Item,
        path: Path,
        idle: bool = False,
    ) -> bool:
        """Grab a single frame from a remote video (at ``clip_places[0]`` into it, else 0.0s)
        into ``path``. Reuses clip 0 locally if already cut. Returns False when no frame can be
        extracted permanently; raises OSError on transient failures so it can be tried again.
        ``idle``: its tool finds the video at the lowest priorities (ahead of time)."""
        root, cache = ctx.download_dir, ctx.kept_dir
        clip0 = self.folder(job.id) / "previews" / f"{preview_id(item)}-0.mp4"
        if await asyncio.to_thread(safefs.exists, clip0, cache) and await from_url(
            f"file:{clip0}", path, None, cache, cache
        ):
            return True
        if tool.quota and (until := self.manager.quotas.until(job.proxy_id)):
            raise OSError(f"{mega.OVER_QUOTA} (until {until})")
        await previews.rest()
        try:
            video = await self._source(job, tool, ctx, item, idle)
            if video is None:
                return False
            async with self.relay.serving(video, ctx) as url:
                duration = item.duration or video.duration
                if duration is None:
                    video.duration = duration = await length(url, root) or 0.0
                if await from_url(url, path, duration or None, root, cache):
                    return True
                self.relay.check(url)  # (a part that didn't come: not none, for now)
                return False
        except Unseekable:
            return False
        except OverQuota as exc:
            await self.manager.quotas.note(job.proxy_id, mega.quota_until(exc.wait))
            raise OSError(str(exc)) from exc
        except OSError as exc:
            if isinstance(exc, Refused) and exc.stale:  # (its link may have expired: found again)
                self._sources.pop((job.id, preview_id(item)), None)
                if tool.listed_source(item, job.url):  # (as its listing found it: listed again)
                    await self.manager.listings.relist(job.id)
            raise
        except Exception as exc:
            raise OSError(str(exc)) from exc

    async def _kept_whole(
        self, job_id: str, tool: Downloader, ctx: RunContext, item: Item, whole: Path
    ) -> None:
        """A whole picture kept as its file's download: downloaded, as its tool would record
        it, and as big as it is."""
        if await self.store.mark_done(job_id, {item.key}):
            info = await asyncio.to_thread(safefs.lstat, whole, ctx.download_dir, safefs.LINKS)
            if info is not None:
                await self.store.update_items(job_id, {item.idx: {"size": info.st_size}})
            try:
                await asyncio.to_thread(tool.note_done, ctx, [item.key])
            except OSError as exc:  # (a link where its record goes: its tool finds the file)
                log.warning("Job %s: %s is not in the tool's records: %s", job_id, item.name, exc)
            with contextlib.suppress(JobError):  # (removed meanwhile)
                await self.manager.listings.recount(job_id)

    # --- what's known of a file past its listing ------------------------------------------------

    async def known(self, job_id: str, idx: int) -> dict[str, object]:
        """What's known of a listed file past its listing, for its window: a picture's size and
        EXIF (``about.look``: looked at as its picture's fetched from its site, else now, before
        anything else of its job's pictures and clips), a video's size (as it was listed, or as
        its clips are cut). Empty where nothing is, or can be."""
        job = await self.manager.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        if not item:
            raise JobError("File not found", 404)
        if item.width and item.height and not item.done:
            return {"width": item.width, "height": item.height}
        if (kept := await asyncio.to_thread(self._known, job, item)) is not None:
            return kept
        tool = self.registry.find(job.tool)
        if not (tool and (about.picture(item.name) or tool.previews(item))):
            return {}
        job, ctx = await self.context(job)
        return await self._learn(job, tool, ctx, item, first=True) or {}

    def _known_path(self, job: Job, item: Item) -> Path:
        """Where it's kept. Of a video whose clips are cut from another version than it downloads,
        by what picks that one, till it's downloaded (3.9 kept those clips' size, as ``about:``)."""
        what, tool = "about", self.registry.find(job.tool)
        if tool and tool.clips_smaller:
            options = self.manager.options(job)
            by = [] if item.done else [options[key] for key in sorted(tool.sized_by)]
            what = f"video:{json.dumps(by)}"
        return self.folder(job.id) / "about" / f"{thumb_id(f'{what}:{item.key}')}.json"

    def _known(self, job: Job, item: Item) -> dict[str, object] | None:
        """What's kept of what's known of a file; None if nothing has been looked at."""
        with contextlib.suppress(OSError, ValueError):
            if data := safefs.read(self._known_path(job, item), self.settings.cache_dir):
                said = json.loads(data)
                return said if isinstance(said, dict) else None
        return None

    def _keep_known(self, job: Job, item: Item, said: dict[str, object]) -> None:
        path, root = self._known_path(job, item), self.settings.cache_dir
        with contextlib.suppress(OSError):  # (a full disk, say: looked at again next time)
            makedirs(path.parent, root)
            safefs.write(path, root, json.dumps((self._known(job, item) or {}) | said))

    def _learn_later(self, job: Job, tool: Downloader, ctx: RunContext, item: Item) -> None:
        """What a picture says of itself, looked at in the background (``_learn``)."""
        if about.picture(item.name):
            self._learning_of(job, tool, ctx, item)

    async def _learn(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, first: bool = False
    ) -> dict[str, object] | None:
        """What a picture says of itself (``_looked``), looked at once, however often it's asked:
        ``first``, its window's asking, before whatever else of its job's pictures and clips
        waits (also if it was waiting already), else after them all."""
        key = (job.id, item.key)
        if first:
            self._first.add(key)
        task = self._learning_of(job, tool, ctx, item)
        try:
            return await asyncio.shield(task)  # (looked at on, for later, if this asking goes away)
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise
            return None  # (its job's route changed, say)

    def _learning_of(self, job: Job, tool: Downloader, ctx: RunContext, item: Item) -> asyncio.Task:
        key = (job.id, item.key)
        if not (task := self._learning.get(key)):
            task = self._learning[key] = asyncio.create_task(self._looked(job, tool, ctx, item))

            def done(_: asyncio.Task) -> None:
                self._learning.pop(key, None)
                self._first.discard(key)

            task.add_done_callback(done)
        return task

    async def _looked(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, again: bool = False
    ) -> dict[str, object] | None:
        """What a picture says of itself, kept (nothing, of one whose server sends nothing but all
        of it); None if it couldn't be looked at just now (its server refused, say). As its
        window asks: by its link as it is now, once more (``again``), if it had expired."""
        key = (job.id, item.key)
        if (kept := await asyncio.to_thread(self._known, job, item)) is not None:
            return kept
        look = self._look if about.picture(item.name) else self._measure
        try:
            async with self._turns_of(job.id, PICTURES)(lambda: -2 if key in self._first else 3):
                said = await look(job, tool, ctx, item, first=key in self._first)
        except Unseekable:
            said = {}  # (for good)
        except OverQuota as exc:  # its profile's MEGA downloads, clips and pictures wait
            await self.manager.quotas.note(job.proxy_id, mega.quota_until(exc.wait))
            return None
        except Exception as exc:  # (its server refused, say: looked at again next time)
            asked = key in self._first and not again
            if asked and (now := await self.linked_again(job, tool, item, exc)):
                job, ctx, item = now
                return await self._looked(job, tool, ctx, item, again=True)
            log.info("Job %s: no details yet for %s: %s", job.id, item.name, exc)
            return None
        if said is not None:
            await asyncio.to_thread(self._keep_known, job, item, said)
        return said

    async def linked_again(
        self, job: Job, tool: Downloader, item: Item, exc: Exception
    ) -> tuple[Job, RunContext, Item] | None:
        """A file whose link, as its listing found it, was turned down (``exc``) as if it had
        expired: with the one it has once its job's files are listed again
        (``Listings.relisted``). None if it was for something else, or if they haven't been
        listed since."""
        if not (isinstance(exc, Refused) and exc.stale and tool.listed_source(item, job.url)):
            return None
        again = await self.manager.listings.relisted(job.id)
        now = await self.store.get_item(job.id, item.idx)
        if now is None or not (again or now != item):
            return None
        job, ctx = await self.context(await self.manager.get_job(job.id))
        return job, ctx, now

    async def _look(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, first: bool = False
    ) -> dict[str, object] | None:
        """``about.look`` of a picture: of its file, downloaded; else of its site's, its first
        about.HEAD bytes fetched as its page would ask for it, then a part where those say (a
        WebP's EXIF, say). Nothing of one its tool can't fetch a part of; None of one not to be
        fetched now (another profile's link; MEGA's, as its clips: while Settings spares its
        quota, or, but for its window's asking, ``first``, ahead of time without
        ``prefetch_quota``)."""
        root = ctx.download_dir
        if item.done and (here := await asyncio.to_thread(downloaded_path, tool, ctx, item)):

            def read_here(at: int, size: int) -> bytes:
                fd = safefs.opened(here, root, resolve=safefs.LINKS)
                try:
                    return os.pread(fd, size, at)
                finally:
                    os.close(fd)

            def look_here() -> dict[str, object]:
                fd = safefs.opened(here, root, resolve=safefs.LINKS)
                try:
                    size = os.fstat(fd).st_size
                finally:
                    os.close(fd)
                return about.look(read_here, size)

            return await asyncio.to_thread(look_here)
        if ctx.anothers(item) or self._spared(tool, first):
            return None
        if tool.quota and self.manager.quotas.until(job.proxy_id):
            return None  # (over MEGA's transfer quota: its download waits too)
        media = await tool.file_source(
            item,
            self.manager.options(job),
            ctx,
            lambda argv: self.commands.capture(
                job.id, argv, ctx, "finding a file", quiet=True, idle=True
            ),
        )
        if media is None or media.size == 0:
            return {}
        start = Part(start=0, stop=min(about.HEAD, media.size or about.HEAD))  # (MEGA's: no more)
        data, _, total = await previews.fetch_part(media, ctx, start, about.HEAD, "image")
        loop = asyncio.get_running_loop()

        def read(at: int, size: int) -> bytes:  # (its start, fetched already; then a part)
            if at == 0 and size <= len(data):
                return data[:size]
            part = Part(start=at, stop=at + size)
            asked = previews.fetch_part(media, ctx, part, size, "image")
            try:
                return asyncio.run_coroutine_threadsafe(asked, loop).result(timeout=120)[0]
            except (OSError, TimeoutError):  # (what its start said stands)
                return b""

        return await asyncio.to_thread(about.look, read, total)

    async def _measure(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, first: bool = False
    ) -> dict[str, object] | None:
        """A video's size (``previews.dimensions``): of its file, downloaded; else of the video its
        tool finds, through the relay: the one it downloads, not a smaller one for its clips.
        None where it isn't to be fetched now (as ``_look``)."""
        root = ctx.download_dir
        if item.done and (here := await asyncio.to_thread(downloaded_path, tool, ctx, item)):
            return dict(await previews.dimensions(f"file:{here}", root))
        if ctx.anothers(item) or self._spared(tool, first):
            return None
        if tool.quota and self.manager.quotas.until(job.proxy_id):
            return None
        if tool.clips_smaller:
            video = await tool.as_downloaded(
                item,
                self.manager.options(job),
                ctx,
                lambda argv: self.commands.capture(
                    job.id, argv, ctx, "finding a video's resolution", quiet=True, idle=not first
                ),
            )
            if isinstance(video, dict):  # (its site says)
                return dict(video)
        else:
            video = await self._source(job, tool, ctx, item)
        if video is None:
            return {}
        async with self.relay.serving(video, ctx) as url:
            return dict(await previews.dimensions(url, root))

    @staticmethod
    def _spared(tool: Downloader, first: bool) -> bool:
        """Whether a site's quota (MEGA's) is spared what's known of its files, as their clips:
        unless Settings has those clips (``spared``), and, ahead of time (not ``first``, for a
        window), unless it has them ahead of time too (``prefetch_quota``)."""
        chosen = previews.chosen
        return previews.spared(tool.quota, done=False) or (
            tool.quota and not first and not chosen.prefetch_quota
        )

    async def _measured(self, job: Job, item: Item, url: str, root: Path) -> None:
        """A video's size, found once (a clip of it just cut: what it says of itself is in the
        relay's hands still, or in its file) and kept."""
        if await asyncio.to_thread(self._known, job, item) is not None:
            return
        try:
            said = await previews.dimensions(url, root)
        except Exception as exc:  # (never its clip's: that's cut)
            log.info("Job %s: no size for %s yet: %s", job.id, item.name, exc)
            return
        await asyncio.to_thread(self._keep_known, job, item, dict(said))

    async def preview(self, job_id: str, idx: int, n: int) -> Path:
        """Clip ``n`` of a listed video, from across it (cut first if need be, through the
        job's proxy); there are a few, or one of a short video. The file asked for last goes
        first: its clips before others' asked for before, while pictures and clips ahead of
        time wait."""
        job = await self.manager.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not (item and tool and tool.previews(item)) or previews.spared(tool.quota, item.done):
            raise JobError("No preview for this file", 404)
        self._shown = job_id, idx
        job, ctx = await self.context(job)
        try:
            with self.viewing(job.proxy_id):  # (ahead of time: after it)
                path = await self._clip(job, tool, ctx, item, n, shown=True)
        except ClipLater as exc:  # not none: the file picker plays the others meanwhile
            later = _retry_after(exc.until)  # (not asked for before then)
            raise JobError("Could not cut this preview: try again later", 503, later) from exc
        if not path:
            raise JobError("No preview for this file", 404)
        return path

    async def _clip(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        item: Item,
        n: int,
        shown: bool = False,
    ) -> Path | None:
        """A video's clip ``n``, kept in the cache folder; None if there is none (no video, or no
        such clip). One the file picker asked for (``shown``) is cut in its turn; one ahead of
        time, at once (they go one at a time). Raises ClipLater if it couldn't be cut just now
        (its site didn't answer, say), or its cut was stopped (its job's route changed, say)."""
        folder = self.folder(job.id) / "previews"
        path, none = (
            folder / f"{preview_id(item)}-{n}.mp4",
            folder / f"{preview_id(item)}{NO_CLIPS}",
        )
        root = self.settings.cache_dir
        if safefs.exists(path, root):
            return path
        if not item.done and safefs.exists(none, root):  # (downloaded since, it has its own)
            return None
        key = (job.id, preview_id(item), n)
        if not (task := self._clips.get(key)):  # one cut at a time, however often it's asked
            task = self._clips[key] = asyncio.create_task(self._cut(job, tool, ctx, item, n, shown))
            task.add_done_callback(lambda _: self._clips.pop(key, None))
        try:
            return await asyncio.shield(task)  # cut on, for later, if this request goes away
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise
            raise ClipLater("stopped") from None  # (its job's route changed, say: not none)

    async def _cut(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        item: Item,
        n: int,
        shown: bool,
    ) -> Path | None:
        folder = self.folder(job.id) / "previews"
        path = folder / f"{preview_id(item)}-{n}.mp4"
        root, cache = ctx.download_dir, ctx.kept_dir

        def first() -> int:  # (the file the picker asked for last)
            return 0 if self._shown == (job.id, item.idx) else 1

        me = asyncio.current_task()  # (a task of its own: _clip)
        what = f"{item.name} · Clip {n + 1}"
        with self.tasks.doing(job.id, CLIPS, what, me.cancel if me else lambda: None) as task:
            async with self._turns_of(job.id, CLIPS)(first if shown else lambda: 2):
                task.began = time.time()
                try:
                    if here := item.done and await asyncio.to_thread(
                        downloaded_path, tool, ctx, item
                    ):
                        if await self._shared(here, path, n, shown):
                            return path
                        makedirs(folder, cache)  # downloaded: cut from it, not fetched
                        file = f"file:{here}"
                        at = starts(item.duration or await length(file, root) or 0.0)
                        if not (n < len(at) and await cut(file, at[n], path, root, cache)):
                            return None
                        frames_later(path, cache, at[n], what)  # (once it's shown)
                        await self._measured(job, item, file, root)
                        return path
                    if previews.spared(tool.quota, done=False):  # (Settings: not MEGA's)
                        return None
                    if tool.quota and (until := self.manager.quotas.until(job.proxy_id)):
                        raise ClipLater(mega.OVER_QUOTA, until)  # (none asked of MEGA till then)
                    await previews.rest()  # (asking its site: a while after the last)
                    video = await self._source(job, tool, ctx, item, idle=not shown)
                    makedirs(folder, cache)
                    if video is None:  # not one, for good
                        log.info("Job %s: no clips for %s: it has no video", job.id, item.name)
                        safefs.create(folder / f"{preview_id(item)}{NO_CLIPS}", cache)
                        return None
                    try:
                        async with self.relay.serving(video, ctx) as url:
                            if video.duration is None:  # (0: it doesn't say: from its start)
                                video.duration = await length(url, root) or 0.0
                            at = starts(video.duration)
                            if n < len(at):
                                await self.relay.fetched(url, at[n], root)
                                if await cut(url, at[n], path, root, cache):
                                    frames_later(path, cache, at[n], what)  # (once it's shown)
                                    if not tool.clips_smaller:  # (else it's not its own)
                                        await self._measured(job, item, url, root)
                                    return path
                            self.relay.check(url)  # (a part that didn't come: not none, for now)
                            return None  # (none from past its end)
                    except Refused as exc:  # (its link may have expired: found again next time)
                        if exc.stale:
                            self._sources.pop((job.id, preview_id(item)), None)
                            # (as its listing found it: listed again)
                            if tool.listed_source(item, job.url):
                                await self.manager.listings.relist(job.id)
                        raise
                except Unseekable as exc:  # none, for good: not asked for again and again
                    log.info("Job %s: no clips for %s: %s", job.id, item.name, exc)
                    safefs.create(folder / f"{preview_id(item)}{NO_CLIPS}", cache)
                    return None
                except OverQuota as exc:  # its profile's: its MEGA clips and downloads wait
                    until = mega.quota_until(exc.wait)
                    await self.manager.quotas.note(job.proxy_id, until)
                    raise ClipLater(str(exc), until) from exc
                except ClipLater:
                    raise
                except Exception as exc:  # the site refused, no download folder, no FFmpeg
                    log.warning("Job %s: no clip %s for %s yet: %s", job.id, n + 1, item.name, exc)
                    raise ClipLater(str(exc)) from exc

    async def _source(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, idle: bool = False
    ) -> Media | None:
        """Where a listed video is, as its tool finds it (kept a while for its other clips;
        ``idle``: at the lowest priorities, ahead of time, as FFmpeg cuts clips). Raises ClipLater
        if it found none of one file just now (NoSourceNow), till it's asked again (after
        NO_SOURCE_TTL)."""
        if ctx.anothers(item):
            raise ClipLater("its link isn't its profile's: once it's listed again")
        key = (job.id, preview_id(item))
        if found := self._sources.get(key):
            at, video = found
            age = time.monotonic() - at
            if isinstance(video, NoSourceNow):
                if age < NO_SOURCE_TTL:
                    raise ClipLater(str(video), now(NO_SOURCE_TTL - age))  # (asked again then)
            elif age < SOURCE_TTL:
                return video
        try:
            video = await tool.preview_source(
                item,
                self.manager.options(job),
                ctx,
                lambda argv: self.commands.capture(
                    job.id, argv, ctx, "finding a preview", quiet=True, idle=idle
                ),
            )
        except NoSourceNow as exc:  # none of one file just now: its clips, asked again later
            self._sources[key] = time.monotonic(), exc
            raise ClipLater(str(exc), now(NO_SOURCE_TTL)) from exc
        self._sources[key] = time.monotonic(), video
        return video

    def kept(self, job_id: str, kind: str) -> set[str]:
        """The names of what's kept of a job's files' pictures or clips (``kind``: thumbs,
        previews): ``<thumb_id>.webp``, ``<preview_id>-<n>.mp4``, and markers of those there
        are none of: ``<thumb_id>.none``, a picture given up on, and ``<preview_id>.noclips``,
        a video whose clips are (previews.NO_CLIPS)."""
        with contextlib.suppress(OSError):  # none yet
            return safefs.names(self.folder(job_id) / kind, self.settings.cache_dir)
        return set()

    async def fetched(self, job_id: str) -> dict[str, str]:
        """The links of a job's files' pictures that are kept (fetched), by file key."""
        kept = await asyncio.to_thread(self.kept, job_id, "thumbs")
        if not any(name.endswith(".webp") for name in kept):
            return {}
        thumbs = await self.store.thumbs(job_id)
        return {key: url for key, url in thumbs.items() if f"{thumb_id(url)}.webp" in kept}

    async def carry(self, job_id: str, pictured: dict[str, str], items: list[Item]) -> None:
        """The pictures kept of a job's files (``pictured``, by key: their links) listed again with
        other links to them (sites sign theirs anew, as they expire): kept as those of their new
        links, the files the same, not fetched again. Not one whose link several files' new ones
        replace (which is whose?), nor one whose link a file still has (it's that one's)."""
        new = {item.key: item.thumb for item in items if item.thumb}  # (none: it keeps its own)
        after = {key: new.get(key, link) for key, link in pictured.items()}
        used = {thumb_id(link) for link in (*after.values(), *new.values())}
        moves: dict[str, set[str]] = {}
        for key, link in pictured.items():
            if after[key] != link:
                moves.setdefault(thumb_id(link), set()).add(thumb_id(after[key]))
        moves = {was: to for was, to in moves.items() if len(to) == 1 and was not in used}
        if not moves:
            return
        folder, root = self.folder(job_id) / "thumbs", self.settings.cache_dir

        def carry() -> None:
            for was, to in moves.items():
                now = to.pop()
                with contextlib.suppress(OSError):  # (gone meanwhile, say: fetched again)
                    safefs.link(folder / f"{was}.webp", folder / f"{now}.webp", root)
                with contextlib.suppress(OSError):  # (its fingerprint, else made again from it)
                    safefs.link(folder / f"{was}.phash", folder / f"{now}.phash", root)

        await asyncio.to_thread(carry)

    def stop(self, job_id: str) -> None:
        """Stop fetching a job's pictures and cutting its clips, and forget where its videos
        are (found its old way): its route changed, say, or it's gone."""
        stop_fetching(self.folder(job_id) / "thumbs")
        for tasks in (self._clips, self._learning, self._meanwhile):
            for key in [key for key in tasks if key[0] == job_id]:
                tasks[key].cancel()
        for key in [key for key in self._sources if key[0] == job_id]:
            del self._sources[key]
        self.relay.forget()

    def _turns_of(self, job_id: str, kind: str) -> Turns:
        """A job's turns for its pictures (``kind`` PICTURES) or clips (CLIPS)."""
        if not (turns := self._turns.get((job_id, kind))):
            chosen = previews.chosen
            n = chosen.pictures_at_once if kind == PICTURES else chosen.clips_at_once
            turns = self._turns[job_id, kind] = Turns(n)
        return turns

    @contextlib.contextmanager
    def viewing(self, profile: str | None = None) -> Iterator[None]:
        """What a window is showing is being made: a clip the file picker asked for, fetched
        through its job's ``profile`` (its pictures and clips ahead of time wait meanwhile), or a
        picture or clip of the download folder's (peeks: nothing's fetched). What's made of
        downloaded files in the background waits for either."""
        through = self._viewed_by[profile]() if profile else contextlib.nullcontext()
        with self._viewed(), through:
            yield

    def streaming(self, profile: str) -> contextlib.AbstractContextManager[None]:
        """A video is streamed through ``profile``: its pictures and clips ahead of time wait
        meanwhile, as for a clip that a window shows (``viewing``)."""
        return self._viewed_by[profile]()

    async def unviewed(self) -> None:
        """Till nothing a window shows is being made (``viewing``)."""
        await self._viewed.over.wait()

    def ahead_of_time(self, job: Job, tool: Downloader, item: Item) -> bool:
        """Whether a file's picture may be fetched from its site before it's asked for. One that's
        the file itself (its site has no smaller one), if Settings has those, only of a chosen
        file (it's kept as its download) of a job that's to download it, the queue not held."""
        if not item.thumb or item.done or item.gone:
            return False
        if not tool.whole(item):
            return True
        wanted = previews.chosen.full_images and item.selected and job.status in (QUEUED, PAUSED)
        return wanted and not self.manager.dispatcher.paused

    async def meanwhile(self, job_id: str, idx: int | None) -> dict[str, Any]:
        """What the download folder's listing says of the picture of a file that a download is
        writing: its site's, or a frame grabbed of it before, once it's here (``thumb``, and whose,
        ``download``). One that isn't is fetched, once, after what windows wait for; nothing till
        then, nor where there's none."""
        item = None if idx is None else await self.store.get_item(job_id, idx)
        if idx is None or item is None:
            return {}
        name = thumb_id(item.thumb or f"video:{item.key}")
        path = self.folder(job_id) / "thumbs" / f"{name}.webp"
        if await asyncio.to_thread(safefs.exists, path, self.settings.cache_dir):
            return {"thumb": name, "download": {"job": job_id, "idx": idx}}
        if item.thumb and (job_id, idx) not in self._meanwhile:
            self._meanwhile[job_id, idx] = asyncio.create_task(self._fetch_meanwhile(job_id, idx))
        return {}

    async def _fetch_meanwhile(self, job_id: str, idx: int) -> None:
        try:
            await self.quietly(job_id, idx)
        except JobError:  # (it's gone, or its profile)
            pass
        except Exception:
            log.exception("Failed to fetch a thumbnail for job %s", job_id)

    async def quietly(self, job_id: str, idx: int) -> str | None:
        """A file's picture fetched from its site while its profile's idle (``queue.idle``), or as
        it's downloaded (``meanwhile``), its job's files not listed again for it: CAME; or GONE,
        its link turned down as if it had expired, or nothing it can be had from; or LATER, its
        site busy, say, or not answering. None if there's none to fetch (anymore)."""
        job = await self.manager.get_job(job_id)
        item, tool = await self.store.get_item(job_id, idx), self.registry.find(job.tool)
        if not (item and tool and self.ahead_of_time(job, tool, item)):
            return None
        _, ctx = await self.commands.context(job)
        if ctx.anothers(item):
            return None
        expired = False

        async def refused() -> None:
            nonlocal expired
            expired = True

        turn = self._turns_of(job_id, PICTURES)(lambda: 1)
        path = self.folder(job_id) / "thumbs" / f"{thumb_id(item.thumb or '')}.webp"
        self.quiet.add(path)
        try:
            if await self._picture(job, tool, ctx, item, turn, False, idle=True, refused=refused):
                return CAME
        finally:
            self.quiet.discard(path)
        none = await asyncio.to_thread(safefs.exists, path.with_suffix(".none"), ctx.kept_dir)
        return GONE if expired or none else LATER

    async def ahead(self, job_id: str, downloader: Downloader, asked: bool = False) -> None:
        """Prefetch the pictures, then the first clips, of the files the file picker shows first,
        whichever its order, before it's opened, as Settings has it (``previews.chosen``): in the
        background, as many at once as the job's turns let (what the file picker asks for goes
        first), each a while after the last (``previews.rest``), each in a turn of its profile's
        lookups': one at a time while files or sizes are being found through it, else as many as
        it has, the jobs whose came first first (Shared); none while a clip the file picker asked
        for is cut through that profile (viewing); and not while the job downloads, nor while it
        waits to (it gets them, or once its profile's idle: ``queue.idle``), unless its file
        picker asked for its files (``asked``)."""
        chosen = previews.chosen
        if job_id in self.manager.active or not chosen.prefetch:
            return
        with contextlib.suppress(JobError):  # (removed: as below)
            if (await self.manager.get_job(job_id)).status == QUEUED and not asked:
                return
        me = self.prefetching[job_id] = object()  # (from here, a run that starts stops it)
        try:
            job = await self.manager.get_job(job_id)
            _, ctx = await self.commands.context(job)
            files = await asyncio.to_thread(firsts, await self.store.list_items(job_id))
            # Clips (and video-frame thumbnails), if Settings prefetches them: not of a site that
            # counts what it sends against a quota (MEGA's) unless it says so too (its clips
            # too), but those of downloaded files (from them)
            costs = downloader.quota and not (chosen.prefetch_quota and chosen.clips_quota)
            pictures = deque(
                item
                for item in files
                if (item.done and pictured(downloader, item))  # (made from it: see pictured)
                or self.ahead_of_time(job, downloader, item)
                or (downloader.previews(item) and not costs)
            )
            clipped = [i for i in files if downloader.previews(i) and (i.done or not costs)]
            videos = deque(clipped if chosen.prefetch_clips else [])
            began = time.monotonic()
            shared, first = self.manager.lookup_turns.of(job.proxy_id), next(self._ahead_order)

            async def fetch(item: Item) -> None:
                turn = self._turns_of(job_id, PICTURES)(lambda: 1)
                await self._picture(
                    job, downloader, ctx, item, turn, allow_frame=not costs, idle=True
                )

            async def cut(item: Item) -> None:
                with contextlib.suppress(ClipLater):  # when it's asked for, then
                    await self._clip(job, downloader, ctx, item, 0)

            unviewed = self._viewed_by[job.proxy_id].over

            async def each(left: deque[Item], take: Callable[[Item], Awaitable[None]]) -> None:
                """One after another, each in a turn of the profile's lookups'."""
                while left:
                    await unviewed.wait()
                    async with shared(lambda: AHEAD, ahead=True, order=first):
                        if left and unviewed.is_set():  # (else after it, or none left)
                            await take(left.popleft())

            async def all_of(
                kind: str, left: deque[Item], take: Callable[[Item], Awaitable[None]]
            ) -> None:
                """As many at once as the job's turns let (those waiting take turns too)."""
                self.tasks.waiting[job_id, kind] = lambda: len(left)
                async with asyncio.TaskGroup() as group:
                    for _ in range(max(1, self._turns_of(job_id, kind).limit)):
                        group.create_task(each(left, take))

            await self.tasks.stage(job_id, PICTURES, all_of(PICTURES, pictures, fetch))
            await self.tasks.stage(job_id, CLIPS, all_of(CLIPS, videos, cut))
            log.info(
                "Job %s: prefetched thumbnails and previews of the first files shown in %.0f s",
                job_id,
                time.monotonic() - began,
            )
        except JobError:  # the job is gone, or its proxy: when it's paused again
            pass
        except Exception:  # (the earlier stages are done)
            log.exception("Failed to fetch thumbnails and clips for job %s", job_id)
        finally:
            done_by(self.prefetching, job_id, me)

    def folder(self, job_id: str) -> Path:
        """Where a job's files' pictures (``thumbs``) and clips (``previews``) are kept."""
        return self.settings.cache_dir / job_id

    def renewed(self, job: Job, tool: Downloader, items: list[Item]) -> None:
        """A job's files, listed again (``items``): videos found as listed before are as listed now
        (their links, renewed)."""
        if found := [key for key in self._sources if key[0] == job.id]:
            listed = {preview_id(item) for item in items if tool.listed_source(item, job.url)}
            for key in (key for key in found if key[1] in listed):
                del self._sources[key]

    def resize(self, choice: Choice) -> None:
        """As many at once as Settings' ``choice`` says, each job's (those waiting go now, if
        that's more)."""
        for (_, kind), turns in self._turns.items():
            turns.resize(choice.pictures_at_once if kind == PICTURES else choice.clips_at_once)

    def moved(self, profile: str) -> None:
        """A profile goes to another proxy now: what's asked for as a job's context is made
        (``context``) gets one of the new."""
        self._profile_gen[profile] = self._profile_gen.get(profile, 0) + 1

    async def context(self, job: Job) -> tuple[Job, RunContext]:
        """A job and its context, for what its window asks for: by its profile's proxy as that is
        once it's made."""
        while True:
            gen = self._profile_gen.get(job.proxy_id, 0)
            _, ctx = await self.commands.context(job)
            if self._profile_gen.get(job.proxy_id, 0) == gen:
                return job, ctx
            job = await self.manager.get_job(job.id)

    def anew(self, job_id: str) -> None:
        """A job's profile goes to another proxy now: the pictures that were on their way for the
        download folder (``meanwhile``) are fetched that way, as it's listed next."""
        for key in [key for key, task in self._meanwhile.items() if not task.done()]:
            if key[0] == job_id:
                self._meanwhile.pop(key).cancel()

    def jobs(self) -> set[str]:
        """The jobs with pictures or clips on their way (or looked at), or videos found."""
        meanwhile = (key for key, task in self._meanwhile.items() if not task.done())
        return {
            *(path.parent.parent.name for path in fetching()),
            *(key[0] for key in (*self._clips, *self._learning, *self._sources, *meanwhile)),
        }

    def under_way(self) -> list[asyncio.Task]:
        """Clips being cut, pictures looked at, and those fetched for the download folder."""
        return [*self._clips.values(), *self._learning.values(), *self._meanwhile.values()]

    def forget(self, job_id: str) -> None:
        """A job is gone (what it had under way stopped)."""
        for kind in (PICTURES, CLIPS):
            self._turns.pop((job_id, kind), None)
        for key in [key for key in self._meanwhile if key[0] == job_id]:
            del self._meanwhile[key]
