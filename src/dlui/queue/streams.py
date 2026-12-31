"""Streaming of listed videos that are not downloaded, for the browser's own player.

Each byte range the player requests is fetched from the video's site with curl, through the job's
proxy profile, in the same way as for clips (``previews.pieces``); MEGA files are decrypted as
they arrive. Only a video that is a single file with both video and audio can be streamed, as its
tool reports it (``Downloader.stream_source``). A video that its site serves only in segments
(HLS), or with video and audio as separate files, would have to be assembled first, so it is
refused with the reason."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from dlui.downloaders import Downloader, Item, mega
from dlui.downloaders.base import Media, RunContext
from dlui.errors import JobError, OverQuota, Unstreamable, UserError
from dlui.media import previews
from dlui.media.previews import Refused, Unseekable, Unsent, preview_id
from dlui.queue.pictures import NO_SOURCE_TTL, SOURCE_TTL
from dlui.store import Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

CANNOT = "Cannot stream"
# Content-Type of a streamed video, by file extension. QuickTime files are sent as MP4, which they
# mostly are: browsers that play MP4 play them.
TYPES = {
    **dict.fromkeys(("mp4", "m4v", "mov"), "video/mp4"),
    "webm": "video/webm",
    "mkv": "video/x-matroska",
    "ogv": "video/ogg",
    "3gp": "video/3gpp",
    "flv": "video/x-flv",
    "avi": "video/x-msvideo",
    "wmv": "video/x-ms-wmv",
}
# Reasons given after CANNOT. A player needs range requests to seek.
_WHOLE = "the video server does not support partial requests"
_ANOTHERS = "the link belongs to another proxy profile: list the job's files again"
_NO_CURL = "could not run curl"
# Its server's answer was complete, but shorter than the part asked for (an error page, say, or
# another file than the one whose size it gave before)
_SHORT = "the video server sent less than requested"


@dataclass(frozen=True)
class Stream:
    """A video found for streaming: its source (``media``, with its size known) and its file
    extension (``ext``, "" if unknown)."""

    media: Media
    ext: str

    @property
    def type(self) -> str:
        """The Content-Type the video is sent with."""
        return TYPES.get(self.ext, "application/octet-stream")


@dataclass(frozen=True)
class Asked:
    """A video found for streaming, together with the state of one request: the job and its run
    context as they are now, and the listed file."""

    job: Job
    ctx: RunContext
    item: Item
    stream: Stream


class _Stopped(Exception):
    """A lookup, or a stream's first chunk, was stopped by ``Streams.stop`` (for example, the
    job's route changed)."""


def _why(exc: Exception) -> str:
    """The reason a video cannot be streamed, as shown after "Cannot stream: "."""
    return _WHOLE if isinstance(exc, Unseekable) else str(exc)


def streamed(tool: Downloader, item: Item) -> bool:
    """Whether a listed file can be streamed: a video that its tool can stream (``streams``) and
    that its site still has. MEGA files only when Settings allows clips of MEGA videos, as MEGA
    counts the data sent against its transfer quota."""
    return tool.streams(item) and not item.gone and not previews.spared(tool.quota, item.done)


class Streams:
    """Streams listed videos from their sites: ``found`` looks a video up, then ``sent`` sends the
    byte ranges the player requests (``opened``: both)."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        # Lookup results by (job ID, file ID), with the time they were found: a stream (its size
        # known), or the reason a video cannot be streamed (kept for NO_SOURCE_TTL, as for clips)
        self._found: dict[tuple[str, str], tuple[float, Stream | Unstreamable]] = {}
        self._finding: dict[tuple[str, str], asyncio.Task[Stream]] = {}  # one lookup per video
        self._sending: dict[str, set[Body]] = {}  # streams being sent, by job ID

    async def found(self, job_id: str, idx: int) -> Asked:
        """Look up a listed video for streaming. A recent lookup is reused; otherwise the video is
        found through the job's proxy (yt-dlp extracts it) and its server is asked for its size.
        If a link from the job's listing has expired, the job's files are listed again and the
        new link is used. A lookup that ``stop`` cancels starts over with the job's new route.
        Raises JobError: 404 if the file is not a video that can be streamed (``streamed``), else
        409 with the reason ("Cannot stream: the site serves this video in segments")."""
        while True:
            try:
                return await self._asked(job_id, idx)
            except _Stopped:
                continue

    async def _asked(self, job_id: str, idx: int) -> Asked:
        job = await self.manager.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not (item and tool and streamed(tool, item)):
            raise JobError("No stream for this file", 404)
        job, ctx = await self.manager.pictures.context(job)
        try:
            try:
                stream = await self._looked_up(job, tool, ctx, item)
            except Refused as exc:  # an expired link from the listing: list the files again
                if not (now := await self.manager.pictures.linked_again(job, tool, item, exc)):
                    raise
                job, ctx, item = now
                stream = await self._looked_up(job, tool, ctx, item)
        except JobError:
            raise
        except (OSError, UserError) as exc:
            raise JobError(f"{CANNOT}: {_why(exc)}") from None
        return Asked(job, ctx, item, stream)

    async def _looked_up(self, job: Job, tool: Downloader, ctx: RunContext, item: Item) -> Stream:
        """A video's cached lookup, or a new one (``_find``). Concurrent requests share one lookup,
        which continues if they all go away, so that its result is cached."""
        if ctx.anothers(item):
            raise JobError(f"{CANNOT}: {_ANOTHERS}")
        if tool.quota and self.manager.quotas.until(job.proxy_id):
            raise JobError(f"{CANNOT}: {mega.OVER_QUOTA}")  # nothing is requested from MEGA
        key = (job.id, preview_id(item))
        if found := self._found.get(key):
            at, stream = found
            age = time.monotonic() - at
            if isinstance(stream, Unstreamable):
                if age < NO_SOURCE_TTL:
                    raise Unstreamable(str(stream))
            elif age < SOURCE_TTL:
                return stream
        if not (task := self._finding.get(key)):
            task = self._finding[key] = asyncio.create_task(self._find(job, tool, ctx, item, key))

            def done(_: asyncio.Task[Stream]) -> None:
                if self._finding.get(key) is task:
                    del self._finding[key]
                if not task.cancelled():
                    task.exception()  # retrieved here; the requests that awaited it raise it

            task.add_done_callback(done)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise
            raise _Stopped from None

    async def _find(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, key: tuple[str, str]
    ) -> Stream:
        """Find a video's source through the job's proxy and ask its server for its size."""
        try:
            found = await tool.stream_source(
                item,
                self.manager.options(job),
                ctx,
                lambda argv: self.commands.capture(
                    job.id, argv, ctx, "finding a stream", quiet=True, failed=""
                ),
            )
            if found is None:
                raise Unstreamable("video not found")
            media, ext = found
            if media.size is None:
                media.size = await previews.size_of(media, ctx)
        except Exception as exc:
            if isinstance(exc, Unstreamable):
                self._found[key] = time.monotonic(), exc
            if isinstance(exc, OverQuota):  # MEGA downloads and clips of the profile wait too
                await self.manager.quotas.note(job.proxy_id, mega.quota_until(exc.wait))
            log.info("Job %s: cannot stream %s: %s", job.id, item.name, _why(exc))
            raise
        stream = Stream(media, ext)
        self._found[key] = time.monotonic(), stream
        return stream

    async def opened(
        self, job_id: str, idx: int, part: Callable[[int], tuple[int, int] | None]
    ) -> tuple[Asked, tuple[int, int] | None, Body]:
        """A video found by ``found``, the range asked for (``part``, given the video's size:
        None for all of it), and the body that sends it (``sent``). A route change while the
        first chunk is fetched starts it over on the new route."""
        while True:
            asked = await self.found(job_id, idx)
            size = asked.stream.media.size or 0
            wanted = part(size)
            begin, stop = wanted or (0, size)
            try:
                return asked, wanted, await self.sent(asked, begin, stop)
            except _Stopped:
                continue

    async def sent(self, asked: Asked, begin: int, stop: int) -> Body:
        """The body that sends bytes ``begin`` to ``stop`` (exclusive) of a video found by
        ``found``, as they arrive. The first chunk is fetched before returning, so that a refusal
        raises JobError (502) with the reason instead of a cut-off response; ``_Stopped`` if
        ``stop`` is called for the job meanwhile. Sending stops when ``stop`` is called for the
        job (its curl is killed at once, whether or not the body is being read), or when the
        server stops sending or sends less than requested; the video is then looked up again on
        the next request (the page asks again with ``POST`` when its player stops, to show the
        reason)."""
        job, item = asked.job, asked.item
        body = Body(self, asked, begin, stop)  # (``stop`` reaches it from now on)
        try:
            body.first = await anext(body.fetching, b"")
        except BaseException as exc:
            await body.aclose()
            if body.stopped and isinstance(exc, (Unsent, OSError)):
                raise _Stopped from None
            if isinstance(exc, Unsent):
                await self._unsent(job, item, exc.why)
                raise JobError(f"{CANNOT}: {_why(exc.why)}", 502) from None
            if isinstance(exc, OSError):  # curl could not be started, for example
                log.warning("Job %s: failed to stream %s: %s", job.id, item.name, exc)
                raise JobError(f"{CANNOT}: {_NO_CURL}", 502) from None
            raise
        if body.stopped:
            await body.aclose()
            raise _Stopped
        if not body.first and begin < stop:  # (nothing came)
            await body.aclose()
            await self._unsent(job, item, OSError(_SHORT))
            raise JobError(f"{CANNOT}: {_SHORT}", 502)
        return body

    async def _unsent(self, job: Job, item: Item, why: OSError) -> None:
        """Handle a server that stopped sending a video (``why``): the cached lookup is dropped,
        so the next request finds the video again (its link may have expired; otherwise its
        server gives the reason again), and an exceeded MEGA transfer quota is recorded."""
        self._found.pop((job.id, preview_id(item)), None)
        if isinstance(why, OverQuota):  # MEGA downloads and clips of the profile wait too
            await self.manager.quotas.note(job.proxy_id, mega.quota_until(why.wait))
        log.info("Job %s: failed to stream %s: %s", job.id, item.name, _why(why))

    def jobs(self) -> set[str]:
        """The jobs with streams being looked up or sent, or with cached lookups."""
        return {*self._sending, *(key[0] for key in (*self._finding, *self._found))}

    def busy(self) -> set[str]:
        """The jobs with streams being looked up or sent: their profiles are busy."""
        return {*self._sending, *(key[0] for key in self._finding)}

    def stop(self, job_id: str) -> None:
        """Stop a job's streams (their curl killed at once) and lookups, and drop its cached
        lookups (for example, because its route changed or it was removed)."""
        for body in [*self._sending.get(job_id, ())]:
            body.stop()
        for key in [key for key in self._finding if key[0] == job_id]:
            self._finding[key].cancel()
        self.forget(job_id)

    async def close(self) -> None:
        """Stop every stream and lookup, as dl-ui stops."""
        finding = [*self._finding.values()]
        for job_id in self.jobs():
            self.stop(job_id)
        await asyncio.gather(*finding, return_exceptions=True)

    def forget(self, job_id: str) -> None:
        """Drop a job's cached lookups (its options changed, say): the next request looks its
        videos up again. Streams being sent go on."""
        for key in [key for key in self._found if key[0] == job_id]:
            del self._found[key]

    def renewed(self, job: Job, tool: Downloader, items: list[Item]) -> None:
        """A job's files were listed again (``items``): the cached lookups of those whose source
        is the link from the listing are dropped, as their links are new (as for clips)."""
        if found := [key for key in self._found if key[0] == job.id]:
            listed = {preview_id(item) for item in items if tool.listed_source(item, job.url)}
            for key in (key for key in found if key[1] in listed):
                del self._found[key]


class Body(AsyncIterator[bytes]):
    """The body of a stream's answer (``Streams.sent``): bytes ``begin`` to ``stop`` (exclusive)
    of a video, ``first`` fetched already, then the rest as it arrives (``fetching``). Closing it
    stops curl, whether or not it was read. ``stop`` kills curl at once: the body ends with what
    curl had sent, and nothing more is fetched."""

    def __init__(self, streams: Streams, asked: Asked, begin: int, stop: int) -> None:
        self._streams, self._job, self._item = streams, asked.job, asked.item
        self.fetches = previews.Fetches()
        self.fetching = previews.pieces(
            asked.stream.media, asked.ctx, begin, stop - 1, patient=True, fetches=self.fetches
        )
        self.first = b""
        self.left = stop - begin  # (bytes not sent yet)
        self.stopped = False
        streams._sending.setdefault(self._job.id, set()).add(self)
        self._waits = contextlib.ExitStack()  # (its profile's pictures and clips ahead of time)
        self._waits.enter_context(streams.manager.pictures.streaming(self._job.proxy_id))

    async def __anext__(self) -> bytes:
        chunk, self.first = self.first, b""
        if not chunk:
            try:
                chunk = await anext(self.fetching, b"")
            except Unsent as failed:
                if not self.stopped:
                    await self._streams._unsent(self._job, self._item, failed.why)
            except OSError as exc:
                if not self.stopped:
                    log.info("Job %s: failed to stream %s: %s", self._job.id, self._item.name, exc)
            else:
                if not (chunk or self.stopped) and self.left:  # (sent less than requested)
                    await self._streams._unsent(self._job, self._item, OSError(_SHORT))
        if not chunk:
            await self.aclose()
            raise StopAsyncIteration
        self.left -= len(chunk)
        return chunk

    def stop(self) -> None:
        """End the body, its curl killed at once (its job's route changed, say)."""
        self.stopped = True
        self.fetches.kill()

    async def aclose(self) -> None:
        bodies = self._streams._sending.get(self._job.id, set())
        bodies.discard(self)
        if not bodies:
            self._streams._sending.pop(self._job.id, None)
        self._waits.close()
        await self.fetching.aclose()
