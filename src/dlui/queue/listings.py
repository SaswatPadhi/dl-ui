"""Jobs' files, found in the background, a stage at a time: listed, then their sizes looked up, then
pictures and clips ahead of time (pictures); and listed again, for new ones."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from dlui.downloaders import Downloader, Item, RunContext
from dlui.downloaders.base import NO_FILES, told
from dlui.errors import JobError, UserError
from dlui.jail import sandbox
from dlui.jail.runner import run_process
from dlui.proxies import DIRECT_ID, redact
from dlui.queue.commands import Logged
from dlui.queue.tasks import FILES, SIZES, Task, done_by, track
from dlui.queue.turns import Turns
from dlui.store import CANCELLED, FINISHED, MAX_REFRESH_HOURS, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

MAX_LISTINGS = 4  # file listings that run at the same time
REFRESHES = 2  # jobs whose files are listed again in the background at the same time
REFRESH_CHECK = 60.0  # seconds between looks for jobs whose files are due to be listed again
LISTING_SHOW_INTERVAL = 2.0  # seconds between showings of the files a listing has found so far
# A listing that found its link isn't its tool's kind: another tool took it over (fall_back)
_FELL_BACK: dict[str, Any] = {"state": "fell back"}
LOOKUP_SAVE_INTERVAL = 2.0  # seconds between saves of the sizes found
# Files found while a listing goes on have their sizes looked up meanwhile, in parts of those
# found within this many seconds of each other (or details_chunk of them): a site that has a
# page fetched for each file doesn't get a lookup run, and a connection, for each.
LOOKUP_GATHER = 5.0
# A server that doesn't answer a lookup (or says it's busy): a run stops once this many files
# in a row go unanswered; those files go back in line, after the rest, to be asked about again
# LOOKUP_PAUSE[0] later at the earliest, LOOKUP_TRIES times in all (then they're left without
# sizes); and while it doesn't answer most of a part, the job's whole lookup pauses, without
# holding a turn: LOOKUP_PAUSE[0] at first, twice as long each time, up to LOOKUP_PAUSE[1].
LOOKUP_STREAK = 10
LOOKUP_TRIES = 3
LOOKUP_PAUSE = (30.0, 300.0)
# Seconds since a job's files were listed (or that was tried) after which their links, as its
# listing found them, may have expired (sites sign theirs): one turned down as if it had (a
# video's, a picture's: previews.stale) has them listed again, first in line, as does a run that
# downloads from them (yt-dlp's, of a playlist listed with its formats) before its tool runs. Not
# sooner: so fresh, they hadn't (a file gone from its site is turned down so too)
RELIST_AFTER = 3600.0
# Why a file that was listed through another profile isn't to be had, where its list through its
# job's own doesn't have it: the only links to it were given to the other
UNLISTED = "Not in its list, as this profile gets it"


class Feed:
    """The files a listing finds, for their sizes to be looked up meanwhile (``add``), and the
    rest once it's done (``end``). ``start`` starts the lookup, as the first are found."""

    def __init__(self, start: Callable[[], Coroutine[Any, Any, None]]) -> None:
        self.start = start
        self.task: asyncio.Task | None = None
        self.files: list[Item] = []  # found, not in a part yet
        self.since = 0.0  # when the first of them was found (time.monotonic())
        self.given: set[int] = set()  # (idx) all of those
        self.ended = False
        self.more = asyncio.Event()

    def add(self, files: list[Item], end: bool = False) -> None:
        files = [item for item in files if item.idx not in self.given]
        self.given.update(item.idx for item in files)
        if files and not self.files:
            self.since = time.monotonic()
        self.files += files
        self.ended = end
        self.more.set()
        if self.task is None and (files or end):
            self.task = asyncio.create_task(self.start())

    async def wait(self) -> None:
        """Until more are found, or the listing is done, or those found have waited enough."""
        self.more.clear()
        left = self.since + LOOKUP_GATHER - time.monotonic() if self.files else None
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.more.wait(), left)


@dataclass
class _Part:
    """Some of a job's files, whose sizes are looked up in one run of its tool."""

    span: str  # which they are, of all that are looked up ("11-20")
    files: list[Item]
    asked: int = 0  # how often they were asked about
    after: float = 0.0  # when they may be again (time.monotonic())


class Lookup:
    """The sizes (and such) that a job's listing lacked, looked up (``run``): of ``only`` these
    files, if given; of those the ``feed`` gives, as they're found, if given. New files' first, a
    part of the files at a time (``details_chunk``), each part waiting its turn (``rank``), so
    that other jobs' parts go between them, its profile's turns (``lookup_turns``);
    ``details_at_once`` parts at once (else as many as there are turns), if there are turns to
    spare. They're saved as they come."""

    def __init__(
        self,
        listings: Listings,
        job_id: str,
        downloader: Downloader,
        rank: Callable[[], int],
        only: set[int] | None = None,
        feed: Feed | None = None,
    ) -> None:
        self.listings = listings
        self.manager = listings.manager
        self.store = listings.store
        self.commands = listings.commands
        self.tasks = listings.tasks
        self.job_id = job_id
        self.downloader = downloader
        self.rank = rank
        self.only = only
        self.feed = feed
        self._items: list[Item] = []  # the files it looks up, as far as they're found
        self._size = 1  # how many of them a part has
        self._parts: deque[_Part] = deque()  # those to come
        self._found: dict[int, dict[str, Any]] = {}  # by file (idx), what's not saved yet
        self._sized = 0  # how many files' were found
        self._saved = 0.0  # when they were last saved (time.monotonic())
        # The job's title, if that's found too; else its file's name, if it has just the one
        self._job_title: str | None = None
        self._single_name: str | None = None
        # While its server doesn't answer: how long it pauses, until when
        self._pause, self._calm = 0.0, 0.0

    async def run(self) -> None:
        """Look them all up (but those its server doesn't give, asked a few times)."""
        job_id, began = self.job_id, time.monotonic()
        self._saved = began
        try:
            job = await self.manager.get_job(job_id)
            if await self.listings.elsewhere(job):
                return  # (not by another profile's links: once they're listed again)
            _, ctx = await self.commands.context(job)
            if not self.feed:
                self._items = [
                    i
                    for i in await self.store.list_items(job_id)
                    if i.size is None and not i.done and (self.only is None or i.idx in self.only)
                    if not ctx.anothers(i)
                ]
            self._items.sort(key=lambda i: not i.new)  # (listed again: the rest after the new ones)
            self.listings.looking_up[job_id] = self
            self.manager.publish(await self.manager.get_job(job_id))
            turns = self.manager.lookup_turns
            # (yt-dlp's: as many videos as its profile has)
            chunk = turns.videos_of(job.proxy_id) if self.downloader.lookup_videos else None
            self._size = max(1, chunk or self.downloader.details_chunk)
            for at in range(0, len(self._items), self._size):
                files = self._items[at : at + self._size]
                self._parts.append(_Part(f"{at + 1}–{at + len(files)}", files))
            self.tasks.waiting[job_id, SIZES] = lambda: len(self._parts)
            if self._parts or self.feed:
                if self.feed:
                    log.info("job %s: looking up the sizes of its files as they're found", job_id)
                else:
                    log.info("job %s: looking up the sizes of %d files", job_id, len(self._items))
                at_once = self.downloader.details_at_once or turns.at_once(job.proxy_id)
                workers = [
                    asyncio.create_task(self._turns(job, ctx))
                    for _ in range(at_once if self.feed else min(len(self._parts), at_once))
                ]
                try:
                    await asyncio.gather(*workers)
                finally:
                    for worker in workers:
                        worker.cancel()
                log.info(
                    "job %s: sizes of %d of %d files found in %.0f s",
                    job_id,
                    self._sized,
                    len(self._items),
                    time.monotonic() - began,
                )
        except asyncio.CancelledError:
            raise
        except JobError:
            return  # the job is gone, or its proxy: try again when it's paused again
        except Exception:
            log.exception("looking up sizes for job %s failed", job_id)
        finally:
            done_by(self.listings.looking_up, job_id, self)
        with contextlib.suppress(JobError):
            await self._save(looked_up=True)

    async def _turns(self, job: Job, ctx: RunContext) -> None:
        """Ask about a part at a time, each as its turn comes, till there are no more."""
        while True:
            self._take()
            if not self._parts:
                if not self.feed or (self.feed.ended and not self.feed.files):
                    return
                await self.feed.wait()  # (more found, or those found have waited enough)
                continue
            if (wait := max(self._calm, self._parts[0].after) - time.monotonic()) > 0:
                await asyncio.sleep(wait)  # (its server didn't answer: let it be)
                continue
            async with self.manager.lookup_turns.of(job.proxy_id)(self.rank):
                if not self._parts:
                    continue
                part = self._parts.popleft()
                again = " again" if part.asked else ""
                what = f"Files {part.span} of {len(self._items)}"
                if part.asked:
                    what = f"{len(part.files)} of files {part.span}{again}"
                asking = self._ask(job, ctx, part.files, f"looking up sizes{again}")
                one = asyncio.create_task(asking)
                with self.tasks.doing(self.job_id, SIZES, what, one.cancel) as task:
                    task.began = time.time()
                    try:
                        unanswered = await one
                    except asyncio.CancelledError:  # stopped alone: on to the next part
                        if (me := asyncio.current_task()) and me.cancelling():
                            raise
                        continue
            self._answered(part, unanswered)

    def _take(self) -> None:
        """Parts of the files found meanwhile: whole ones, and the rest once they've waited
        LOOKUP_GATHER s or the listing is done; before those asked about again."""
        feed, size = self.feed, self._size
        while (
            feed
            and feed.files
            and (
                len(feed.files) >= size
                or feed.ended
                or time.monotonic() - feed.since >= LOOKUP_GATHER
            )
        ):
            files = feed.files[:size]
            del feed.files[:size]
            feed.since = time.monotonic()
            before = len(self._items)
            self._parts.insert(
                next((k for k, part in enumerate(self._parts) if part.asked), len(self._parts)),
                _Part(f"{before + 1}–{before + len(files)}", files),
            )
            self._items.extend(files)

    async def _ask(self, job: Job, ctx: RunContext, files: list[Item], what: str) -> list[Item]:
        """Look up ``files``; return those whose server didn't answer (or said it's busy),
        and all the rest if it stopped answering (``LOOKUP_STREAK`` files in a row)."""
        again: list[Item] = []
        answered: set[int] = set()
        streak, stop = 0, asyncio.Event()  # (cancelling the task stops it too)
        command = self.downloader.details_command(job.options, ctx, files)
        if not command:
            return again
        argv, read = command
        with self.commands.job_log(self.job_id, what, argv) as logged:

            async def on_line(line: str, stream: str) -> None:
                nonlocal streak
                if stream == "err":
                    logged.append(redact(line))
                elif result := read(line):
                    item, details = result
                    answered.add(item.idx)
                    if details is None:
                        again.append(item)
                        streak += 1
                        if streak >= LOOKUP_STREAK:
                            stop.set()
                        return
                    streak = 0
                    if title := details.pop("job_title", None):
                        self._job_title = self._job_title or title
                    if name := details.get("name"):
                        self._single_name = self._single_name or name
                    self._found[item.idx] = details
                    self._sized += 1
                    if time.monotonic() - self._saved >= LOOKUP_SAVE_INTERVAL:
                        self._saved = time.monotonic()
                        await self._save()

            code = await run_process(
                argv,
                cwd=ctx.job_dir,
                env=self.commands.env(ctx),
                on_line=on_line,
                cancel=stop,
                jail=sandbox.tools_jail(ctx, f"job {self.job_id}'s lookup"),
            )
            if stop.is_set():  # it stopped answering: the rest of them too, later
                again += [item for item in files if item.idx not in answered]
                why = f"no answer for {streak} files in a row: the rest later"
            else:
                why = ""
            got = len(files) - len(again)
            later = f", {len(again):,} to ask again later" if again else ""
            logged.append(f"[dl-ui] sizes found: {got:,} of {len(files):,}{later}")
            if why:
                logged.append(f"=== ended · {now()} · {why}")
            else:
                logged.append(f"=== exit code {code} · {now()}")
        return again

    def _answered(self, part: _Part, unanswered: list[Item]) -> None:
        """A part's been asked about: those of its files that went ``unanswered`` go back in line,
        after the rest, LOOKUP_TRIES times in all; most of them, the whole lookup pauses."""
        if 2 * len(unanswered) > len(part.files):  # most of them: let its server be a while
            self._pause = min(max(2 * self._pause, LOOKUP_PAUSE[0]), LOOKUP_PAUSE[1])
            self._calm = time.monotonic() + self._pause
        else:
            self._pause = 0.0
        if not unanswered:
            return
        if part.asked + 1 >= LOOKUP_TRIES:
            log.warning(
                "job %s: no answer about %d files, asked %d times: left without sizes",
                self.job_id,
                len(unanswered),
                LOOKUP_TRIES,
            )
            return
        later = max(self._calm, time.monotonic() + LOOKUP_PAUSE[0])
        self._parts.append(_Part(part.span, unanswered, part.asked + 1, later))
        log.info(
            "job %s: no answer about %d of %d files: asking again in %.0f s%s",
            self.job_id,
            len(unanswered),
            len(part.files),
            later - time.monotonic(),
            f" (its lookup pauses for {self._pause:.0f} s)"
            if self._calm > time.monotonic()
            else "",
        )

    async def _save(self, **extra: Any) -> None:
        """Save what's been found since the last time (``extra``: for the job's listing), and the
        job's title, if it has none."""
        sizes = self._found.copy()  # (other parts find more meanwhile)
        self._found.clear()
        await self.store.update_items(self.job_id, sizes, undone_only=True)  # (it may be running)
        counts = await self.store.item_counts(self.job_id)
        title = self._job_title or (self._single_name if counts["total"] == 1 else None)
        if title and not (await self.manager.get_job(self.job_id)).title:
            await self.manager.set_title(self.job_id, title)
        await self.listings.patch(self.job_id, counts | extra)


class Listings:
    """Jobs' files: listed, their sizes looked up, listed again. A job has one such piece of work
    at a time (``under_way``), which goes on from stage to stage; stopped, it starts over at the
    first not done."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        self.tasks = manager.tasks
        self.pictures = manager.pictures
        self.under_way: dict[str, asyncio.Task] = {}  # by job
        self.looking_up: dict[str, object] = {}  # jobs whose sizes are being looked up: by whom
        self._refreshing: set[str] = set()  # jobs whose files are being listed again
        # By job: when its files were last listed again, or that was tried (saved after: _listing)
        self._refreshed: dict[str, float] = {}
        self._asked: set[str] = set()  # jobs whose file picker waits for their files or sizes
        # What the file picker waits for and running jobs' first, then the others', then files
        # listed again in the background (_rank)
        self._turns = Turns(MAX_LISTINGS)
        self._in_line: set[str] = set()  # jobs whose files wait their turn to be listed
        self._listing_files: set[str] = set()  # jobs whose files are being listed (a run waits)

    def start(self, job: Job) -> bool:
        """In the background (a running job's first): list its files, then look up what the
        listing lacked (sizes), then fetch pictures and clips ahead of time; each stage that
        isn't done already, unless they're under way. Whether its files are listed from the
        first: ``job``'s listing says so then, for the caller to save."""
        tool = self.registry.find(job.tool)
        listed = bool(job.listing and job.listing["state"] == "ready")
        if not tool or not tool.can_list or job.id in self.under_way:
            return False
        if tool.one_file and not job.files:  # (its file, once a run has saved it)
            return False
        if not listed:
            job.listing = {"state": "listing"}
            self._in_line.add(job.id)  # until its turn
            self._listing_files.add(job.id)  # until they're listed (or that ends otherwise)
        looked_up = bool(listed and job.listing.get("looked_up"))
        listing = self._listing(job.id, tool, listed, looked_up, profile=job.proxy_id)
        track(self.under_way, job.id, listing)
        return not listed

    def again(self, job: Job, background: bool = False) -> None:
        """List a listed job's files again, adding new ones, then look up their sizes; in the
        ``background``, after everything else. Its listing stays as it is meanwhile."""
        tool = self.registry.find(job.tool)
        if not tool or not tool.can_list or job.id in self.under_way:
            return
        self._refreshing.add(job.id)
        listing = self._listing(
            job.id, tool, False, refresh=True, background=background, profile=job.proxy_id
        )
        track(self.under_way, job.id, listing)
        self.manager.publish(job)

    async def refresh_due(self) -> None:
        """Now and then, list again the files of jobs that look for new files, each listed
        longer ago than its own ``refresh_hours`` (but cancelled ones), the longest ago first, a
        few at a time, after everything else. One whose listing failed waits as long again,
        from then: its site isn't asked every minute."""
        while True:
            await asyncio.sleep(REFRESH_CHECK)
            if len(self._refreshing) >= REFRESHES:
                continue
            try:
                jobs = [job for job in await self.manager.list_jobs() if self._due(job)]
            except Exception:  # e.g. the database, for now
                log.exception("looking for jobs to list again failed")
                continue
            jobs.sort(key=lambda job: job.listing.get("listed_at", ""))
            for job in jobs[: REFRESHES - len(self._refreshing)]:
                log.info("job %s: listing its files again", job.id)
                self.again(job, background=True)

    def _due(self, job: Job) -> bool:
        """Whether a job that looks for new files is due to be listed again: listed (or tried, in
        vain) longer ago than its ``refresh_hours`` (a year at most: an older dl-ui took more),
        but a cancelled one, or one being listed."""
        hours = min(job.refresh_hours, MAX_REFRESH_HOURS)
        return (
            hours > 0
            and job.status != CANCELLED
            and bool(job.listing)
            and job.listing["state"] == "ready"
            and job.listing.get("listed_at", "") < now(-hours * 3600)
            and self._refreshed.get(job.id, 0) < time.time() - hours * 3600
            and job.id not in self.under_way
        )

    async def ask(self, job_id: str) -> Job:
        """List a job's files without holding it; a finished job stays finished. Its file
        picker waits: its files, or its sizes, go first."""
        job = await self.manager.get_job(job_id)
        self._asked.add(job_id)
        if await self.elsewhere(job):
            self.again(job)
        if self.start(job):
            return await self.save(job_id, job.listing)
        if job_id not in self.under_way:  # (nothing to wait for)
            self._asked.discard(job_id)
        self.manager.publish(job)  # (listed, or under way, and that says so itself)
        return job

    async def refresh(self, job_id: str) -> Job:
        """List a job's files again now, first in line, then look up the sizes of the new ones:
        its link may have more by now (a channel's, a gallery's). Sizes still being looked up,
        and pictures and clips fetched ahead of time, come after it."""
        job = await self.manager.get_job(job_id)
        if self.manager.one_file(job):
            raise JobError("Its one file has nothing new to look for", 409)
        if job.listing and job.listing["state"] == "ready" and job_id not in self._refreshing:
            self.stop(job_id, clips=False)  # (the sizes not found yet: after it)
            self.again(job)
        return await self.ask(job_id)  # first in line; not listed yet: that, first

    async def relist(self, job_id: str) -> None:
        """List a job's files again, first in line, for their links as they are now (sites'
        expire): one of its files' links, as its listing found it, was turned down as if it had.
        Not unless they may have (links_old)."""
        with contextlib.suppress(JobError):  # (removed meanwhile)
            job = await self.manager.get_job(job_id)
            if self.links_old(job):
                log.info("job %s: a file's link was turned down: its files listed again", job_id)
                self.stop(job_id, clips=False)  # (its sizes not found yet: after it)
                self.again(job)

    def links_old(self, job: Job) -> bool:
        """Whether a job's listed files' links may have expired: listed RELIST_AFTER s ago or more,
        and not listed again since (or tried, in vain), nor being listed again now."""
        return (
            bool(job.listing)
            and job.listing["state"] == "ready"
            and job.id not in self._refreshing
            and job.listing.get("listed_at", "") <= now(-RELIST_AFTER)
            and self._refreshed.get(job.id, 0) <= time.time() - RELIST_AFTER
        )

    async def elsewhere(self, job: Job, downloads: bool = False) -> bool:
        """Whether a listed job has files to come whose links, as its listing found them, were
        given to another profile (``RunContext.anothers``): it's to be listed again, for its own.
        ``downloads``: only those that its tool downloads by those links, not just their pictures
        and clips."""
        tool = self.registry.find(job.tool)
        if not (tool and job.listing and job.listing["state"] == "ready"):
            return False
        if downloads and tool.reads_again:
            return False
        with contextlib.suppress(JobError):  # (its profile is gone: nothing goes through it)
            _, ctx = await self.commands.context(job)
            return bool(ctx.via) and await self.store.has_anothers(job.id, ctx.via)
        return False

    async def forget_sizes(self, job: Job) -> Job:
        """Forget the sizes of a listed job's files not downloaded yet: looked up again."""
        await self.store.forget_sizes(job.id)
        counts = await self.store.item_counts(job.id)
        return await self.save(job.id, (job.listing or {}) | counts | {"looked_up": False})

    def prefetch_again(self, job: Job) -> None:
        """Prefetch a listed job's files' pictures and clips again (those there stay), unless
        it's running or has other background work under way."""
        tool = self.registry.find(job.tool)
        listed = job.listing and job.listing.get("state") == "ready"
        if tool and listed and job.id not in self.manager.active and job.id not in self.under_way:
            track(self.under_way, job.id, self.pictures.ahead(job.id, tool))

    def stop(self, job_id: str, clips: bool = True) -> None:
        """Stop a job's listing, lookup or pictures and clips ahead of time (none more are
        fetched; those under way finish); and with ``clips``, those under way too, the file
        picker's included: only for a job removed, one whose route changed, or as the running
        tasks window asks."""
        if task := self.under_way.pop(job_id, None):
            task.cancel()
        for jobs in (self._in_line, self._listing_files, self._refreshing):
            jobs.discard(job_id)
        self.looking_up.pop(job_id, None)
        self.pictures.prefetching.pop(job_id, None)
        self._asked.discard(job_id)
        if clips:
            self.pictures.stop(job_id)

    def stop_ahead(self, job_id: str) -> None:
        """Stop fetching pictures and clips ahead of time (those under way finish); a listing or
        a lookup goes on."""
        if job_id in self.pictures.prefetching:
            self.stop(job_id, clips=False)

    def stop_lookup(self, job_id: str) -> None:
        """Stop looking up a job's sizes, if it is."""
        if job_id in self.looking_up:
            self.stop(job_id, clips=False)

    def forget(self, job_id: str) -> None:
        """A job is gone (what it had under way stopped)."""
        self._refreshed.pop(job_id, None)

    def shown(self, job_id: str, listing: dict[str, Any] | None) -> dict[str, Any] | None:
        """A job's listing with what's under way, as its card and its file picker have it (a copy
        of the job may have none yet: one whose listing is just starting, before that's saved, or
        that was added and listed at once)."""
        if job_id in self._listing_files and (listing or {}).get("state") in (None, "error"):
            listing = {"state": "listing"}
        if listing is None:
            return None
        doing = {
            "looking_up": self.looking_up,
            "in_line": self._in_line,
            "refreshing": self._refreshing,
        }
        under_way = {what: True for what, jobs in doing.items() if job_id in jobs}
        return listing | under_way if under_way else listing

    def being_listed(self, job_id: str, again: bool = False) -> bool:
        """Whether a job's files are being listed, or wait their turn to be (``again``: or they're
        listed again)."""
        return job_id in self._listing_files or (again and job_id in self._refreshing)

    def awaited(self, job_id: str) -> bool:
        """Whether a job's file picker waits for its files or sizes."""
        return job_id in self._asked

    async def _listing(
        self,
        job_id: str,
        downloader: Downloader,
        listed: bool,
        looked_up: bool = False,
        refresh: bool = False,
        background: bool = False,
        profile: str = DIRECT_ID,
    ) -> None:
        """A job's files, then their sizes, then pictures and clips ahead of time: a stage
        at a time, each shown as it comes (sizes as they're found), each after the last. A
        ``refresh`` lists them again, adding new ones, and is done once they're shown; then
        their sizes are looked up. In the ``background``, after everything else, holding
        nothing up. Listed the first time, their sizes are looked up as they're found. Pictures
        and clips ahead of time through the job's ``profile`` go one at a time meanwhile
        (``ProfileTurns.finding``)."""
        rank = self._rank(job_id, background)
        finding = functools.partial(self.manager.lookup_turns.finding, profile)
        if background:
            finding = contextlib.nullcontext
        me = asyncio.current_task()
        only = None  # the files whose sizes are looked up, if not all whose sizes aren't known
        feed = None
        if not (listed or refresh):

            def look_up() -> Coroutine[Any, Any, None]:
                work = Lookup(self, job_id, downloader, rank, feed=feed).run()
                return self.tasks.stage(job_id, SIZES, work)

            feed = Feed(look_up)
        try:
            # A finished job's: its files on disk, at once (as big as they are: nothing to
            # look up). Asking its site again for them is ⟳'s (refresh).
            disk = None if listed or refresh else await self._list_downloaded(job_id, downloader)
            if disk:
                self._in_line.discard(job_id)
                feed, looked_up = None, True
                with contextlib.suppress(JobError):  # unless the job was removed meanwhile
                    await self.save(job_id, disk)
                self._listed(job_id, me)
            elif not listed:
                what = f"Listing{' again' * refresh} with {downloader.name}"
                stop = functools.partial(self.stop, job_id, clips=False)
                with finding(), self.tasks.doing(job_id, FILES, what, stop) as task:
                    try:
                        async with self._turns(rank):
                            task.began = time.time()
                            self._in_line.discard(job_id)
                            listing, only = await self._list_files(
                                job_id, downloader, refresh, task, feed
                            )
                    finally:
                        self._in_line.discard(job_id)
                    self._refreshing.discard(job_id)  # listed again: done (shown just below)
                    if refresh:  # (or tried; as its new listing's time is saved: links_old)
                        self._refreshed[job_id] = time.time()
                    with contextlib.suppress(JobError):  # unless the job was removed meanwhile
                        if refresh and not listing:  # that failed: as it was (a running job
                            listing = (await self.manager.get_job(job_id)).listing  # would get all)
                        await self.save(job_id, None if listing is _FELL_BACK else listing)
                    self._listed(job_id, me)  # (its run goes on: its sizes, as it does)
                    if listing and listing["state"] == "error":  # shown as it is, now it's over
                        with contextlib.suppress(JobError):  # (till then: as being listed)
                            self.manager.publish(await self.manager.get_job(job_id))
                if listing is _FELL_BACK:  # another tool took its link over: it goes on with it
                    if self.under_way.get(job_id) is me:
                        del self.under_way[job_id]  # (its listing's its own: go_on)
                    with contextlib.suppress(JobError):
                        self.manager.hunches.go_on(await self.manager.get_job(job_id))
                    return
                if not listing or listing["state"] != "ready":
                    return
                looked_up = bool(listing.get("looked_up"))  # listed again: nothing new
            await self._done_already(job_id)
            if feed:  # those found last, and those a listing cut short found (once it's shown)
                rest = await self.store.list_items(job_id)
                feed.add([item for item in rest if item.size is None and not item.done], end=True)
                with finding():
                    await feed.task  # type: ignore[misc]
            elif not looked_up:  # right away, as other jobs' files are listed; while it runs too
                with finding():
                    work = Lookup(self, job_id, downloader, rank, only).run()
                    await self.tasks.stage(job_id, SIZES, work)
        finally:
            if feed and feed.task:  # (stopped, or the listing failed)
                feed.task.cancel()
            self._listed(job_id, me)  # (stopped, say)
            asked = job_id in self._asked
            if self.under_way.get(job_id) is me:  # (else stopped: what comes next is its own)
                self._asked.discard(job_id)
        await self.pictures.ahead(job_id, downloader, asked)

    async def _done_already(self, job_id: str) -> None:
        """A job that waits or is paused, never run, listed, its chosen files all downloaded (but
        unavailable ones): its link added again, its files there from before. Finished, as its
        run would end, finding nothing to fetch, with none run. Not one running (its run ends so
        itself), nor one that ran: paused, a finished job re-opens, for files to be chosen."""
        if job_id in self.manager.active:
            return
        if job := await self.store.finish_waiting(job_id):
            log.info("job %s: its files are all downloaded already: finished", job_id)
            self.manager.publish(job)

    def _listed(self, job_id: str, listing: asyncio.Task | None) -> None:
        """A job's files are listed, or their listing ended otherwise: a run waiting for them
        goes on (``Run._listed_first``). Unless that was stopped, and another listing is its
        own."""
        if self.under_way.get(job_id) is listing:
            self._listing_files.discard(job_id)

    def _rank(self, job_id: str, background: bool = False) -> Callable[[], int]:
        """A job's place among those whose files or sizes wait their turn: those its file
        picker waits for (or a refresh asked for) and a running job's come first, then the
        others', then those listed again in the ``background``."""

        def rank() -> int:
            if job_id in self._asked:
                return 0
            return 2 if background else 0 if job_id in self.manager.active else 1

        return rank

    async def _list_downloaded(self, job_id: str, downloader: Downloader) -> dict[str, Any] | None:
        """The files of a job that ended well (completed, or failed for some of them alone) as
        its tool's record and the disk have them, with nothing fetched (nor its profile needed,
        which may be gone): those still there, downloaded, as big as they are. Files listed
        before (a listing cut short) stay as they were. Listed as of when it ended, its link
        last asked. None if its tool can't tell, or none are there: listed as before, then."""
        try:
            job = await self.manager.get_job(job_id)
            if not job.ended_well:
                return None
            ctx = self.commands.on_disk(job)
            items = await asyncio.to_thread(downloader.downloaded_items, ctx)
            if not items:
                return None
            known = {item.key: item.idx for item in await self.store.list_items(job_id)}
            fresh = [item for item in items if item.key not in known]
            await self.store.merge_items(job_id, fresh, True, new=False)
            done = {item.key: item.size for item in items if item.done}
            await self.store.mark_done(job_id, set(done))
            sizes = {known[key]: {"size": size} for key, size in done.items() if key in known}
            await self.store.update_items(job_id, sizes)
            await self.store.mark_gone(job_id, {item.key: item.gone for item in items if item.gone})
            if not job.title and (title := downloader.listing_title(items, ctx)):
                await self.manager.set_title(job_id, title)
        except JobError:  # (removed meanwhile)
            return None
        except Exception:  # (listed as before, then)
            log.exception("job %s: its files couldn't be listed from disk", job_id)
            return None
        log.info("job %s: %d files listed from disk", job_id, len(items))
        listing = {"state": "ready", "listed_at": job.finished_at or now(), "looked_up": True}
        if left_out := job.stats.get("left_out"):  # (by its run: its next one lists it first)
            listing |= {"left_out": left_out, "again": True}
        return listing | await self.store.item_counts(job_id)

    async def _list_files(
        self,
        job_id: str,
        downloader: Downloader,
        refresh: bool = False,
        task: Task | None = None,
        feed: Feed | None = None,
    ) -> tuple[dict[str, Any] | None, set[int] | None]:
        """List a job's files (``refresh``: again, adding new ones); return its listing, and
        the files whose sizes are to be looked up, if not all whose sizes aren't known: listed
        again, the new ones (the others' were looked up already). Listed the first time, they're
        shown as they're found, if its tool tells (at once, then every LISTING_SHOW_INTERVAL s;
        its ``task`` says how many), each chosen if all of those before it are: files found
        after a choice that leaves some out come unchosen, as new ones of a job listed again
        do. Those without sizes go to the ``feed``, to be looked up meanwhile."""
        began = time.monotonic()
        held: list[Logged] = []  # its commands' log, written once it's known what they found
        said: str | None = None
        try:
            job = await self.manager.get_job(job_id)
            _, ctx = await self.commands.context(job)
            again = " again" if refresh else ""
            log.info(
                "job %s: listing its files%s with %s: %s",
                job_id,
                again,
                downloader.name,
                redact(job.url),
            )
            self.manager.publish(await self.manager.get_job(job_id))  # no longer in line
            done, gone = downloader.done_keys(ctx), downloader.gone_keys(ctx)
            # Files listed from disk, which the site may know by other keys: as they are.
            aliases = downloader.aliases(ctx)
            known = {item.key for item in await self.store.list_items(job_id)} if aliases else ()
            aliases = {key: mine for key, mine in aliases.items() if mine in known}

            def mark(items: list[Item]) -> None:
                for item in items:
                    if item.key not in known and item.key in aliases:
                        item.key = aliases[item.key]
                    item.done = item.done or item.key in done
                    item.gone = None if item.done else gone.get(item.key)
                    item.via = ctx.via if downloader.listed_link(item, ctx.url) else None

            waiting: list[Item] = []  # found, not shown yet
            shown, what = 0.0, task.what if task else ""

            async def found(items: list[Item]) -> None:
                nonlocal shown
                mark(items)
                waiting.extend(items)
                if time.monotonic() - shown < LISTING_SHOW_INTERVAL:
                    return
                shown = time.monotonic()
                added = set(await self.store.merge_items(job_id, waiting, new=False))
                if feed:
                    feed.add(
                        [i for i in waiting if i.idx in added and i.size is None and not i.done]
                    )
                waiting.clear()
                counts = await self.store.item_counts(job_id)
                if task:
                    task.what = f"{what} · {counts['total']:,} found"
                listing = {"state": "listing", **counts, "found": counts["total"]}
                await self.save(job_id, listing)

            def run(argv: list[str], lines: Callable[[str], Awaitable[None]] | None = None):
                return self.commands.capture(job_id, argv, ctx, lines=lines, held=held)

            items = await downloader.list_items(
                job.url, job.options, ctx, run, None if refresh else found
            )
            if items is None:
                return None, None  # the tool can't list this one
            out = [line for *_, lines in held for text in lines for line in text.splitlines()]
            left_out = downloader.left_out(ctx, out)
            if not items:
                raise UserError(left_out[0].why if left_out else NO_FILES)
            done, gone = downloader.done_keys(ctx), downloader.gone_keys(ctx)  # (by now)
            mark(items)
            downloaded = [i for i in items if i.done]
            sizes = await asyncio.to_thread(downloader.sizes, ctx, downloaded)
            names = await asyncio.to_thread(downloader.names, ctx, downloaded)
            for item in items:
                item.size = sizes.get(item.key, item.size)  # downloaded: as big as it is
                item.name = names.get(item.key, item.name)  # (one listed without its title)
            listing: dict[str, Any] = {"state": "ready", "listed_at": now()}
            if cut := downloader.cut_short(ctx):  # (its limits stopped it: more are there)
                listing["cut"] = cut
            if left_out:  # (more are there, too, that it couldn't get at)
                listing["left_out"] = told(left_out)
            only = None
            if refresh:  # new files: chosen if all of an unfinished job's are, and marked new
                chosen = False if job.status in FINISHED else None
                if (job.listing or {}).get("again"):  # (what was left out before: chosen too)
                    chosen = True
                fetched = await self.pictures.fetched(job_id)
                for item in items:  # (a picture that's there keeps its link: it's kept by that)
                    item.thumb = item.thumb or fetched.get(item.key)
                added = await self.store.merge_items(job_id, items, chosen)
                await self.pictures.carry(job_id, fetched, items)
                self.pictures.renewed(job, downloader, items)
                if (job.listing or {}).get("looked_up"):  # (else the rest are looked up too)
                    only = set(added)
                    listing["looked_up"] = not added  # nothing new: nothing to look up
            else:  # those not shown yet, and what all of them are by now (their names, say)
                await self.store.merge_items(job_id, items, new=False)
                await self.store.mark_done(job_id, {i.key for i in items if i.done})
                await self.store.mark_gone(job_id, {i.key: i.gone for i in items if i.gone})
            if ctx.via:  # (those listed through another alone: as far as this one's told, gone)
                await self.store.mark_unlisted(job_id, ctx.via, UNLISTED)
            if title := downloader.listing_title(items, ctx):  # e.g. the playlist's
                await self.manager.set_title(job_id, title)
            took = time.monotonic() - began
            new = f", {len(added)} new," if refresh else ""
            log.info("job %s: %d files listed%s%s in %.0f s", job_id, len(items), again, new, took)
            counts = await self.store.item_counts(job_id)
            said = f"{len(items):,} files listed{again}" + "".join(
                f", {n:,} {of}"
                for n, of in (
                    (len(added) if refresh else 0, "new"),
                    (counts["done"], "downloaded"),
                    (counts["gone"], "unavailable"),
                )
                if n
            )
            return listing | counts, only
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            other = None
            if not refresh:
                other = await self.manager.hunches.not_listed(job_id, downloader, exc, held)
            if other:
                said = f"{exc}: {other.name} takes it over"
                return _FELL_BACK, None
            if isinstance(exc, UserError):
                log.info("job %s: no files listed%s: %s", job_id, " again" * refresh, exc)
            else:
                log.exception("listing job %s failed", job_id)
            # Listed again, it keeps its listing: a running job would get everything otherwise.
            return (None if refresh else {"state": "error", "error": str(exc)}), None
        finally:
            self.commands.write_log(job_id, held, said)

    async def patch(self, job_id: str, changes: dict[str, Any]) -> None:
        """Add ``changes`` (counts) to a job's listing as it is as they're saved, and publish it:
        one under way stays so, one done meanwhile stays done, and none stays none."""
        await self.store.patch_listing(job_id, changes)
        job = await self.manager.get_job(job_id)
        if job_id in self.manager.active and job.listing:  # (its live copy, saved as it runs)
            job.listing = {**job.listing, **changes}
        self.manager.publish(job)

    async def recount(self, job_id: str) -> Job:
        """Show a job with its listing's counts as they are now (a listing under way: as it is,
        rather than as it was before the counts were found)."""
        counts = await self.store.item_counts(job_id)
        job = await self.manager.get_job(job_id)
        if job.listing and job.listing["state"] == "ready":
            return await self.save(job_id, job.listing | counts)
        self.manager.publish(job)
        return job

    async def save(self, job_id: str, listing: dict[str, Any] | None) -> Job:
        """Save a job's listing (only that: the job may change meanwhile) and publish it."""
        await self.store.set_listing(job_id, listing)
        job = await self.manager.get_job(job_id)
        job.listing = listing
        self.manager.publish(job)
        return job
