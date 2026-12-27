"""Listed files' sizes, looked up in the background where their listing lacks them: a part of a
job's files at a time, each as its turn comes, as they're found or once they're all listed."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from dlui.downloaders import Downloader, Item, RunContext
from dlui.errors import JobError
from dlui.jail import sandbox
from dlui.jail.runner import run_process
from dlui.proxies import redact
from dlui.queue.tasks import SIZES, done_by
from dlui.store import Job, now

if TYPE_CHECKING:
    from dlui.queue.listings import Listings

log = logging.getLogger(__name__)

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
