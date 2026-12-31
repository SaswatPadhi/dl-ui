"""A job's run, from its claim until how it ended is saved: its tool run for its chosen files, again
with a new choice, for a file asked for first or for those that were too slow; what the tool says
followed; and what becomes of the job as it ends (tried again, its files that failed, say)."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import signal
import sqlite3
import stat
import time
from collections.abc import AsyncIterator, Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from dlui import safefs
from dlui.downloaders import Downloader, Item, JobState, Outcome, RunContext
from dlui.downloaders.base import Unsuited, size_in, told
from dlui.downloaders.matchers import same_key
from dlui.downloaders.rates import format_rate
from dlui.errors import UserError
from dlui.jail import sandbox
from dlui.jail.runner import LineHandler, run_process
from dlui.proxies import redact
from dlui.queue.commands import logged_command
from dlui.queue.ends import Ends
from dlui.queue.files import finds_files, in_folder
from dlui.queue.progress import TOO_SLOW, Pace, overall
from dlui.queue.tasks import LISTING_FIRST
from dlui.queue.writing import Writing
from dlui.reasons import FOR_NOW
from dlui.store import (
    CANCELLED,
    COMPLETED,
    FAILED,
    FINISHED,
    FIRST,
    GRAB,
    PAUSED,
    QUEUED,
    RETRY_FILES,
    TRY_NOW,
    WAIT_UNTIL,
    Job,
    now,
)

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

EMIT_INTERVAL = 0.5  # seconds between live updates per job
SAVE_INTERVAL = 5.0  # seconds between progress writes to SQLite
# A failure that isn't permanent (see Downloader.is_permanent) is tried again by itself so many
# times (None: with no end), so many seconds apart: Settings' Retries, these till they're set.
RETRIES: tuple[int | None, int] = (3, 300)
RETRY_MOST = 10  # times, at most, that Settings offers (but no end)
RETRY_WAITS = (60, 120, 300, 600, 900, 1800, 3600, 7200, 21600)  # what it offers between
# What a run finds out that the next ones need: whether the server sends parts of the file (a
# curl download that can't resume starts over at once), the file -J left unfinished, and the
# name curl claimed for the job's own file; how many of its files failed, to try again (shown
# as it runs again); where a run its site failed stopped (gallery-dl's cursor), for the
# next run alone; and the end of its file, fetched once for all of its runs (``queue.ends``).
KEPT_STATS = ("ranges", "partial", "output", "files_failed", "cursor", "file_end")
# A listed file chosen that a completed job's tool passed by, saying nothing of it: failed too
NOT_DOWNLOADED = "Not downloaded"
LINK_TAKEN = "Another download in the queue has this link: remove that one first"
FILE_TAKEN = "Another download in the queue has this file: remove that one first"


def kept_stats(stats: dict[str, Any]) -> dict[str, Any]:
    """Of a job's stats, what its next run needs (``KEPT_STATS``)."""
    return {key: stats[key] for key in KEPT_STATS if key in stats}


def retry_in(retries: tuple[int | None, int] | None, tries: int) -> int | None:
    """How many seconds till a job, or its files that failed, are tried again by themselves,
    having failed in ``tries`` runs, as ``retries`` say (Settings'; None: ``RETRIES``); None if
    they aren't anymore (but by hand)."""
    most, every = retries or RETRIES
    return every if most is None or tries <= most else None


def _keys(files: set[tuple[str, ...]]) -> set[str]:
    """The keys of files known by several (yt-dlp's: an id, and a link), all of them."""
    return {key for keys in files for key in keys}


def _waiting(job: Job) -> str | None:
    """Until when its last run's site said to wait (MEGA's transfer quota), if that's to come."""
    until = job.stats.get(WAIT_UNTIL)
    return until if isinstance(until, str) and until > now() else None


def _saved(job: Job, downloads: Path) -> int:
    """How much a job's files take on disk: its chosen files', if listed, over all of its runs."""
    if job.listing and job.listing["state"] == "ready":
        return job.listing.get("done_size", 0)
    return sum(size_in(path, downloads) or 0 for path in job.files)


class Run:
    """A job running: made as it's claimed, from how far it was, and gone once how it ended is
    saved. What's asked of the job meanwhile (a pause, a new choice of files) is asked of it."""

    def __init__(self, manager: JobManager, job: Job) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.commands = manager.commands
        self.listings = manager.listings
        self.job = job
        stats = kept_stats(job.stats)
        if grab := job.stats.get(GRAB):  # (kept till they're done: through a restart, say)
            stats[GRAB] = grab
        self.state = JobState(title=job.title, progress=job.progress, stats=stats)
        self.began = time.time()
        # Its tool, and what that runs with: none till they're there (``_get``)
        self.tool: Downloader | None = None
        self.ctx: RunContext | None = None
        # Told to stop, and what for: to run its tool again (``restart``), or to end: paused (from
        # the running tasks, with nothing set off through its profile: ``quiet``), cancelled, or
        # back in line to carry on, as the queue is held (or as dl-ui stops)
        self.told_to_stop = asyncio.Event()
        self.again = False
        self.paused = False
        self.quiet = False
        self.cancelled = False
        self.held = False
        # Its files, by their numbers: those its tool is getting (None: all), those to get before
        # the others (asked for now: till a run for them ends by itself, however often its tool
        # starts over), and, for a paused job's files asked for now (GRAB), those alone, and
        # which of them its tool was given
        self.batch: set[int] | None = None
        self.first: set[int] = set(job.stats.get(FIRST) or ())  # (resumed as it waited for them)
        self.grab: set[int] | None = set(grab) if grab else None
        self.grabbed: set[int] = set()
        self.retrying = bool(job.stats.get(RETRY_FILES))  # for its files that failed, alone
        # Tried though its profile's MEGA quota is used up, as far as is known: till its files come
        self.tries_quota = TRY_NOW in job.stats
        # By their keys: those downloaded, those its tool said so of before this run, and how much
        # it has, of how much, of those it has been on and isn't done with (the one it is on, and
        # one it left for a file asked for first: there, to go on with)
        self.done: set[str] = set()
        self.recorded: set[str] = set()
        self.partly: dict[tuple[str, ...], tuple[int, int | None]] = {}
        # Too slow (Pace.trickling), by their keys: those skipped for now, those given their last
        # try (a tool that skips), and those too slow again (failed)
        self.slow: set[tuple[str, ...]] = set()
        self.slow_tried: set[tuple[str, ...]] = set()
        self.slow_out: set[tuple[str, ...]] = set()
        self.can_skip = False  # whether it can leave a file out, run again: listed, or its tool's
        self.pace = Pace()
        self.limit: int | None = None  # the speed limit its tool's current run keeps, bytes/s
        self.tool_running = False  # its tool's process is (a run of it)
        # The tool's process holds ``connection`` while it runs. ``tool_stops`` stops the process:
        # for good (``stop``), or until someone else has used the connection (``tool_paused``)
        self.connection = asyncio.Lock()
        self.tool_stops = asyncio.Event()
        self.runs = 0  # runs of its tool that have ended (its processes gone)
        self.writing = Writing(self)
        self.ends = Ends(self)  # its files' ends, fetched as they download (Settings' File ends)
        # It's over, how it ended being saved (it stays among those running till it is): what's
        # asked of its job meanwhile waits for that (``settled``)
        self.finishing = False
        self.settled = asyncio.Event()

    # --- what's asked of it -----------------------------------------------------

    def stop(self) -> None:
        """Its tool stops, keeping its partial files: what for is said first."""
        self.told_to_stop.set()
        self.tool_stops.set()
        self.ends.cancel()  # (the tool may be paused for one)

    @contextlib.asynccontextmanager
    async def tool_paused(self) -> AsyncIterator[None]:
        """Stop the tool's process while the body runs, then start it again (``_run_tool``)."""
        self.tool_stops.set()
        async with self.connection:
            yield

    def pause(self, quiet: bool = False) -> None:
        """Its job is paused, once its tool has stopped."""
        self.paused, self.quiet = True, quiet
        self.stop()

    def cancel(self) -> None:
        self.cancelled = True
        self.stop()

    def hold(self) -> None:
        """Back in line with what it has, to carry on as the queue resumes."""
        self.held = True
        self.stop()

    def restart(self) -> None:
        """Its tool runs again, with what's changed: its files, its options, its profile..."""
        self.again = True
        self.stop()

    def leave_out(self, idxs: set[int]) -> None:
        """Files no longer chosen: its tool runs again without them, if it was to get any."""
        self.first -= idxs
        if idxs and (self.batch is None or self.batch & idxs):
            self.restart()

    def from_the_start(self) -> None:
        """Files chosen, maybe before where a run its site failed stopped: its tool's next run
        doesn't go on from there."""
        self.state.stats.pop("cursor", None)

    def get_first(self, items: Collection[Item]) -> None:
        """Files asked for now (chosen): before the others, at once, unless it's on them; of a
        paused job's run for such files, with those."""
        idxs = {item.idx for item in items}
        self.from_the_start()
        if self.grab is not None:  # (more of a paused job's: done before the rest)
            self.grab |= idxs
            self.state.update(**{GRAB: sorted(self.grab)})
        writing = self.state.stats.get("downloading") or ()
        if any(item.key not in writing for item in items):  # (the one it's on: goes on)
            if self.batch and self.batch <= self.first:  # (on those asked for before these: they
                self.first -= self.batch  # wait with the others)
            self.first |= idxs
            self.restart()

    def get_the_rest(self) -> None:
        """A paused job's run for its files asked for now goes on with the others once they're in:
        nothing stops, nothing's paused after them."""
        self.first |= self.grab  # (those first still, till they're in)
        self.grab = None
        self.state.stats.pop(GRAB, None)
        self.state.dirty = True  # (shown as running: at its next update)
        self._show()

    def set_title(self, title: str) -> None:
        self.job.title = title
        self.state.set_title(title)

    def takes_new_limit(self) -> bool:
        """Whether its speed limit is another now, and its tool can start over to take it (one
        that can't resume keeps the old one)."""
        job = self.job
        tool = self.tool or self.manager.registry.get(job.tool)
        return (
            self.manager.speed_limit != self.limit
            and not tool.needs_solving  # (its link may work but once)
            and tool.resumable(job.url, self.manager.options(job), self.state.stats)
        )

    def show(self, stage: str | None, title: str | None = None) -> None:
        """What it's at, before its tool runs, and what its file is called: on the pages open."""
        self.state.set_title(title)
        self.state.step(stage)
        self._show()

    # --- from its claim to how it ends ------------------------------------------

    async def run(self) -> None:
        job, manager = self.job, self.manager
        self.listings.stop_ahead(job.id)  # pictures and clips ahead of time: not while it downloads
        if manager.hunches.probes(job):  # (its run asks its link's site itself: _download)
            manager.titles.stop(job.id)
        if job.listing and job.listing["state"] == "ready" and not job.listing.get("looked_up"):
            self.listings.start(job)  # its sizes, before paused jobs' (unless they're being found)
        self._show()  # how far it is already, e.g. with its chosen files
        manager.publish_queue()
        try:
            outcome, returncode = await self._get()
            if not outcome.ok and await self._by_hand(outcome.error or ""):
                outcome = Outcome(ok=False, again=True)
            if self.state.stats.get("refused"):  # (a file host sent no part of its file)
                await manager.learned.improve(job, whole=True)
            # Till how it ended is saved, it's still running, as far as anything asked of its job
            # goes (a cancel, a pause, its removal: they wait for it, JobManager._settled)
            self.finishing = True
            self._apply_state()
            job.exit_code, job.error = returncode, None
            await self._end(outcome)
            if returncode is None and job.error:  # (no run of its tool ended saying why: its
                await asyncio.to_thread(self.commands.log_ended, job.id, job.error)  # log does)
            if self.tool and self.tool.quota and (until := job.stats.get(WAIT_UNTIL)):
                await manager.quotas.note(job.proxy_id, until)  # (its profile's MEGA jobs wait)
            job.finished_at = None if job.status in (QUEUED, PAUSED) else now()
            if job.status in FINISHED:
                self.listings.stop_lookup(job.id)  # (the rest: when shown)
            await self._save_firmly()
        finally:
            del manager.active[job.id]
            self.settled.set()
            manager.solving.ended(job.id)
        manager.publish_queue()
        manager.dispatcher.wake()  # a slot is free, and a retry may be due sooner

    async def _get(self) -> tuple[Outcome, int | None]:
        """The job's files, got (or there from before): how that ended, and its tool's exit code
        (None: no run of it ended)."""
        partials = self.manager.partials
        try:
            self.tool, self.ctx = await self.commands.context(self.job)
            if outcome := await self._saved_before():
                return outcome, None
            if await self.manager.taken(self.job):
                return Outcome(ok=False, error=LINK_TAKEN, permanent=True), None
            via = self.ctx.proxy.name if self.ctx.proxy else "Direct"
            if why := await self.manager.configs.refusal(self.tool, self.job.proxy_id, via):
                every = (self.manager.retries or RETRIES)[1]
                return Outcome(ok=False, error=why, until=now(every)), None
            await partials.take_over(self.job, self.tool, self.state)
            back = await partials.put_back(self.job, self.tool, self.state)
            try:
                return await self._download()
            finally:
                await partials.hide_again(back)  # (those it didn't carry on from)
        except UserError as exc:  # e.g. the tool isn't installed
            return Outcome(ok=False, error=str(exc), permanent=True), None
        except sqlite3.OperationalError as exc:  # e.g. a full disk: try again later
            return Outcome(ok=False, error=f"Could not save to the database: {exc}"), None
        except Exception as exc:
            log.exception("Job %s crashed", self.job.id)
            return Outcome(ok=False, error=f"Internal error: {exc}", permanent=True), None

    async def _end(self, outcome: Outcome) -> None:
        """What the job is now, by how its run ended."""
        job = self.job
        if self.cancelled:  # (paused too, maybe, just before)
            job.status = CANCELLED
            job.stats.pop(GRAB, None)
        elif self.ending and self.grab is None and await self._all_in(outcome):
            await self._complete()
        elif self.paused:
            job.status = PAUSED
            job.stats.pop(GRAB, None)
            if not self.quiet:
                self.listings.start(job)
        elif self.held or self.manager.stopping:
            # Jobs held with the queue (by hand, or for storage) run again once it resumes, and
            # jobs interrupted by a shutdown on the next start (those for files asked for now, for
            # those).
            self._back_in_line()
        elif outcome.again:  # another tool took its link over: with that, at once
            self._back_in_line()
        elif self.grab is not None and (late := await self._late()):
            self._back_in_line()
            job.stats[GRAB] = sorted(late)  # (asked for as it ended)
        elif self.grab is not None:  # its files asked for now, got (or failed): paused again
            job.status, job.error = PAUSED, None if outcome.ok else outcome.error
            job.stats.pop(GRAB, None)
            self.listings.start(job)
        elif outcome.ok or (self.retrying and self.ctx and await self._failed_again(outcome.error)):
            await self._complete()
        elif not outcome.permanent and (until := outcome.until or _waiting(job)):  # (its site's)
            self._back_in_line()
            job.error, job.retry_at = outcome.error, until
        elif (
            not outcome.permanent
            and (wait := retry_in(self.manager.retries, job.attempts)) is not None
        ):
            job.status, job.error = QUEUED, outcome.error
            job.retry_at = now(wait)
        else:
            job.status, job.error = FAILED, outcome.error or "Failed"  # (its own: why)

    async def _all_in(self, outcome: Outcome) -> bool:
        """Return whether the run had ended well, with all of the job's files, by the time it was
        told to stop (a pause that came just then, say): the job is done then. Paused, or back in
        line, it would run again, and a file host's would save its file a second time."""
        if not outcome.ok or self.tool.one_file:
            return outcome.ok
        left = await self.store.list_items(self.job.id, pending=True) or await self._failed_left()
        return not (left or self.state.left_out or (self.job.listing or {}).get("left_out"))

    def _back_in_line(self) -> None:
        """It runs again, this run not a failed try."""
        self.job.status, self.job.attempts = QUEUED, max(self.job.attempts - 1, 0)

    async def _complete(self) -> None:
        """Its run ended well, but for files that failed, or that its site no longer has, or what
        of its link its tool couldn't get at, if any: it waits to try those that failed again (and
        that, if it may yet come), or is failed, for all of them."""
        job = self.job
        job.stats.pop("cursor", None)  # (its files that failed: tried from the start)
        job.stats.pop("file_end", None)
        await self._saved_one()  # (counted as downloaded, first)
        job.stats["saved"] = await asyncio.to_thread(_saved, job, self.settings.download_dir)
        if not self.manager.stopping:  # (else found by the first walk of dl-ui's next start)
            self.manager.copies.folder.came(job.files)
        await self._left_out()
        await self._retry_failed()
        if self.tool.remembers_saved:
            await self._note_saved()
        # Completed once its files that failed are counted and their retry set: never, as it's
        # asked about meanwhile, without them. It waits for that; none to come, it's failed, for
        # them, for any its site no longer has, or for what of its link was left out.
        if job.retry_at:
            job.status = QUEUED
        elif any(job.stats.get(lacks) for lacks in ("files_failed", "files_gone", "left_out")):
            job.status = FAILED
        else:
            job.status, job.progress = COMPLETED, 100.0

    async def _list_one(self) -> None:
        """A one-file job's file, as its run writes it: listed, to see and play as it comes
        (nothing is run). By the run, not its listings, so that it's marked downloaded once
        saved (``_saved_one``), whatever else is listed meanwhile."""
        job, tool = self.job, self.tool
        ctx = self.commands.on_disk(job)
        ctx.last = dict(job.stats)  # (the file it's writing)
        if items := await tool.list_items(job.url, self.manager.options(job), ctx, run=None):
            await self.store.save_items(job.id, items)
            counts = await self.store.item_counts(job.id)
            job.listing = {"state": "ready", "listed_at": now(), "looked_up": True, **counts}

    async def _saved_one(self) -> None:
        """A one-file job's file, listed as it came: downloaded now, as it's saved, by its name
        and size on disk. In place, so that a file picker playing it goes on with it."""
        job, tool = self.job, self.tool
        if not (tool.one_file and job.listing and job.listing["state"] == "ready"):
            return
        ctx = self.commands.on_disk(job)  # (with its file, as saved)
        if new := await self.store.mark_done(job.id, tool.done_keys(ctx)):
            self.manager.files.on_change(job.id)  # (where it is: to be watched)
            paths, sizes = tool.paths(ctx, new), tool.sizes(ctx, new)
            await self.store.update_items(
                job.id,
                {
                    item.idx: {"size": sizes.get(item.key), "name": os.path.basename(path)}
                    for item in new
                    if (path := paths.get(item.key))
                },
            )
        job.listing |= await self.store.item_counts(job.id)

    async def _saved_before(self) -> Outcome | None:
        """A job (none of its runs saved a file, nor has one under way) whose tool knows no
        file it saved before (``Downloader.remembers_saved``: curl), of a link it saved a file
        of, still there as it was: done, with that file, nothing fetched. None otherwise (and the
        note forgotten, if the file has gone or changed)."""
        job, tool = self.job, self.tool
        own = job.files or job.stats.get("output") or job.stats.get("partial")
        if not tool.remembers_saved or own:
            return None
        link = await asyncio.to_thread(same_key, job.url)
        if not (saved := await self.store.saved(job.tool, link)):
            return None
        path, root = saved["path"], self.settings.download_dir
        if not await asyncio.to_thread(
            safefs.as_it_was, Path(path), root, saved["size"], saved["mtime"]
        ):
            await self.store.forget_saved(job.tool, link)
            return None
        self.state.add_file(path)
        self.state.set_title(os.path.basename(path))
        self.state.update(**tool.saved_stats(path))
        note = f"{path}: already saved from this link and unchanged: nothing downloaded"
        await asyncio.to_thread(self.commands.log_line, job.id, note)
        return Outcome(ok=True)

    async def _note_saved(self) -> None:
        """The file a completed job saved (its last), noted for its link, as it is now: a download
        of the link has it already while it's still so (``_saved_before``)."""
        job = self.job
        if not job.files:
            return
        path, root = job.files[-1], self.settings.download_dir
        try:
            info = await asyncio.to_thread(safefs.lstat, Path(path), root, safefs.LINKS)
        except (OSError, ValueError):  # (gone meanwhile, or out of the downloads)
            return
        if info is not None and stat.S_ISREG(info.st_mode):
            link = await asyncio.to_thread(same_key, job.url)
            await self.store.note_saved(job.tool, link, path, info.st_size, info.st_mtime_ns)

    async def _late(self) -> set[int]:
        """Of a paused job's files asked for now, those asked for as its run ended, too late for
        its tool: still to be downloaded."""
        late = (self.grab or set()) - self.grabbed
        pending = await self.store.list_items(self.job.id, pending=True)
        return {item.idx for item in pending if item.idx in late}

    async def _save_firmly(self) -> None:
        """Save how a run ended. A full disk only delays it: the job can't be left
        looking as if it were still running."""
        delay = 1
        while True:
            try:
                return await self.manager.save(self.job)
            except sqlite3.OperationalError as exc:
                log.warning("Failed to save job %s (%s): retrying in %s s", self.job.id, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    # --- its tool's runs --------------------------------------------------------

    @property
    def ending(self) -> bool:
        """Whether it's told to stop to end (paused, cancelled, held, or dl-ui stopping), not to
        run its tool again."""
        return self.paused or self.held or self.cancelled or self.manager.stopping

    @property
    def listed(self) -> bool:
        """Whether its job's files are listed, which its run goes by (what it gets, how far it is):
        not a download of one file's, whose file is listed only to see and play."""
        listing = self.job.listing
        # (by its job's tool: ``tool`` isn't set yet as the job is first shown)
        return bool(listing) and listing["state"] == "ready" and not self.manager.one_file(self.job)

    async def _download(self) -> tuple[Outcome, int | None]:
        """Run the tool for the chosen files: again with a new choice, a file asked for
        first, or files chosen while it ran."""
        job, tool, ctx = self.job, self.tool, self.ctx
        tried: set[int] = set()  # files of runs that ended by themselves
        retried: set[str] = set()  # those tried again at once, by their keys (Outcome.once_more)
        returncode = None
        if self.manager.hunches.probes(job) and (outcome := await self._ask_first()):
            return outcome, returncode
        if outcome := await self._listed_first():
            return outcome, returncode
        self.manager.titles.stop(job.id)  # (the tool reports the title from now on)
        while True:
            ctx.proxy, ctx.cache_dir, ctx.reach = await self.commands.profile(job)  # as it is now
            ctx.cookies = self.commands.cookies(job, ctx.cache_dir)
            if outcome := await self._solved_first():
                return outcome, returncode
            ctx.selection = await self._own_batch(tried)
            if ctx.selection is None:  # (a selection is without them already)
                ctx.skip = frozenset(_keys(self.slow_out | (self.slow - self.slow_tried)))
            else:
                ctx.skip = frozenset()
            ctx.last = kept_stats(self.state.stats)  # what the last run found out
            self.state.stats.pop("cursor", None)  # (this run's alone: then where it stops)
            if ctx.selection == []:  # all chosen files are downloaded (or too slow again)
                return self._slow_outcome(Outcome(ok=True)), returncode
            self.batch = None if ctx.selection is None else {i.idx for i in ctx.selection}
            self.grabbed |= self.batch or set()
            self.can_skip = ctx.selection is not None or tool.skips
            try:
                outcome, returncode = await self._execute()
            finally:
                await asyncio.to_thread(tool.prune_failed, ctx)  # (downloaded now)
                await self._mark()
                # (a listed job's: those chosen)
                gone = job.listing["missing"] if self.listed else len(tool.gone_keys(ctx))
                if gone or "files_gone" in self.state.stats:
                    self.state.update(files_gone=gone)
                failed = tool.failed_keys(ctx)
                if failed or "files_failed" in self.state.stats:
                    self.state.update(files_failed=len(failed))
            stopped = self.told_to_stop.is_set()
            if outcome.page and not stopped and await self._page_instead(outcome.error or ""):
                return Outcome(ok=False, again=True), returncode
            if self.again and not self.ending:
                self.again = False
                self.told_to_stop.clear()
            elif not stopped and (more := outcome.once_more - retried):
                retried |= more
                others = {item.idx for item in ctx.selection or () if item.key not in more}
                tried |= others
                self.first -= others
            elif outcome.ok and self.batch is not None and not stopped:
                tried |= self.batch
                self.first -= self.batch
            elif outcome.ok and not stopped and self.slow - self.slow_tried:
                self.slow_tried |= self.slow  # the rest are in: those too slow, once more
            else:
                return self._slow_outcome(outcome), returncode

    async def _page_instead(self, why: str) -> bool:
        """Whether another tool took over its link, a file's by its name that led to a web page
        (``Hunches.page_instead``): what its own noted of the file that wasn't is forgotten."""
        other = await self.manager.hunches.page_instead(self.job, self.tool, why)
        return await self._handed_over(other, why)

    async def _by_hand(self, why: str) -> bool:
        """Whether its link is the user's to download by hand (``Hunches.by_hand``)."""
        if self.tool is None or self.told_to_stop.is_set():
            return False
        other = await self.manager.hunches.by_hand(self.job, self.tool, why)
        return await self._handed_over(other, why)

    async def _handed_over(self, other: Downloader | None, why: str) -> bool:
        if other is None:
            return False
        note = f"{why}: handing over to {other.name}"
        await asyncio.to_thread(self.commands.log_line, self.job.id, note)
        self.state.stats.clear()
        return True

    async def _solved_first(self) -> Outcome | None:
        """A file host's link: the captcha solved by the user, in a browser of its own
        (``Solving.lead``). None once it has what that leads to (another tool's: at once); else how
        the run ends."""
        return await self.manager.solving.lead(self) if self.tool.needs_solving else None

    async def _ask_first(self) -> Outcome | None:
        """A run's link, Auto's pick on a hunch, its site not asked yet what it is: asked now
        (``Hunches.ask_site``). None once it has been (or it didn't say: downloaded as it is);
        else how the run ends: another tool took it over (it runs again, with that), none can, or
        it was stopped meanwhile (paused, say), its question with it. Its run to go on another way
        (its profile goes to another proxy, say), it's asked again, so."""
        self.show("Checking link")
        try:
            while True:
                asking = asyncio.create_task(self.manager.hunches.ask_site(self.job, self.tool))
                stop = asyncio.create_task(self.told_to_stop.wait())
                try:
                    await asyncio.wait((asking, stop), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (asking, stop):
                        task.cancel()  # (the question's curl with it)
                    await asyncio.gather(asking, stop, return_exceptions=True)
                if not asking.cancelled():
                    break
                if self._stops():
                    return Outcome(ok=False)  # (before its tool ran: how it ends is _end's to say)
        finally:
            self.state.update(stage=None)
            self._show()
        try:
            other = asking.result()
        except Unsuited as exc:  # (and none can take it over)
            return Outcome(ok=False, error=str(exc), permanent=True)
        except Exception:  # (unasked, it's downloaded as it is)
            log.warning("Failed to query the site of job %s", self.job.id, exc_info=True)
            return None
        return Outcome(ok=False, again=True) if other else None

    async def _listed_first(self) -> Outcome | None:
        """A job's files listed before its tool runs, now if they weren't (its title with them,
        and its picker's list), their sizes looked up meanwhile, as it runs. None once they are
        (or there's nothing to list: curl's one file); or if they couldn't be, where its tool
        downloads all of a link's files anyway (gallery-dl, yt-dlp): it does so. Else how its
        run ends: stopped meanwhile; or its tool downloads only the files it's named (a MEGA
        collection's, an open directory's), and they couldn't be listed: tried again later,
        unless that won't help; or another tool took its link over: it runs again, with that."""
        job, tool = self.job, self.tool
        if not tool.can_list or tool.one_file:  # (curl's: its file, once saved)
            return None
        if not self.listed:
            self.listings.start(job)  # (unless under way: since it was added, say)
        elsewhere = await self.listings.elsewhere(job, downloads=True)  # (another profile's)
        again = elsewhere or (job.listing or {}).get("again", False)  # (for what it lacked)
        if not again and self.listings.links_old(job):
            pending = await self.store.list_items(job.id, pending=True)
            # (by their links as they're now)
            again = any(tool.downloads_listed(item, job.url) for item in pending)
        if again:
            log.info("Job %s: listing its files again before running", job.id)
            self.listings.stop(job.id, clips=False)
            self.listings.again(job)

        listing = functools.partial(self.listings.being_listed, job.id, again)
        if listing():
            self.show(LISTING_FIRST)
            try:  # (as its listing goes, or it's stopped: either one, now and then)
                while listing() and not self._stops():  # noqa: ASYNC110
                    await asyncio.sleep(0.2)
            finally:
                self.state.update(stage=None)
                self._show()
        while True:  # (listed as the run was claimed: its copy's older)
            was, saved = job.listing, await self.store.get_job(job.id)
            if job.listing is was:  # (else changed as it was read, all its sizes in, say: again)
                break
        if saved:
            job.listing = saved.listing
        if self._stops():  # (before its tool ran: how it ends is _end's to say)
            return Outcome(ok=False)
        if job.tool != tool.id:  # (Auto's next pick, its link not this tool's kind)
            return Outcome(ok=False, again=True)
        if self.listed:
            if elsewhere and await self.listings.elsewhere(job, downloads=True):
                return Outcome(
                    ok=False, error="Could not list the files again through the job's proxy profile"
                )
            return None
        if not tool.lists_first(job.url):
            return None  # (all of its link's files, as they come: unlisted)
        why = (job.listing or {}).get("error") or "The files were not listed"
        return Outcome(ok=False, error=why, permanent=tool.is_permanent(why))

    def _stops(self) -> bool:
        """Whether a run whose tool hasn't started yet is to end (paused, cancelled, held, or
        dl-ui stopping). Not for a new choice of files alone: its tool gets that as it starts."""
        if self.told_to_stop.is_set() and self.again and not self.ending:
            self.again = False
            self.told_to_stop.clear()
        return self.told_to_stop.is_set()

    async def _own_batch(self, tried: set[int]) -> list[Item] | None:
        """The files for the tool's next run (``_batch``), but those that another job has
        (``JobManager.taken_files``): they fail, and are only tried again by hand."""
        while batch := await self._batch(tried):
            if not (taken := await self.manager.taken_files(self, batch)):
                break
            self.tool.note_all_failed(self.state, self.ctx, taken, FILE_TAKEN)
            await self._mark()
            left_out = {item.idx for item in batch if item.key in taken}
            tried |= left_out
            self.first -= left_out
        return batch

    async def _batch(self, tried: set[int]) -> list[Item] | None:
        """The files for the tool's next run, in order; None: everything (no listing; or one
        under way, or cut short, with all of the files found so far chosen: the rest are too)."""
        job = self.job
        if self.grab is None and not self.listed and await self.store.all_chosen(job.id):
            return None
        pending = await self.store.list_items(job.id, pending=True)
        if self.grab is not None:  # (a paused job's files asked for now: those alone)
            pending = [i for i in pending if i.idx in self.grab]
        keys = {item.key for item in pending}  # (a file no longer chosen doesn't count: overall)
        self.partly = {of: size for of, size in self.partly.items() if keys.intersection(of)}
        # Files asked for first, those among them (in their order), at once: asked for as they
        # were read, the others wait.
        if first := [i for i in pending if i.idx in self.first]:
            return first
        # Those too slow: once the rest are in, tried again (those too slow again, failed: not)
        out, slow = _keys(self.slow_out), _keys(self.slow)
        rest = [i for i in pending if i.idx not in tried and i.key not in out]
        return [i for i in rest if i.key not in slow] or rest

    async def _execute(self) -> tuple[Outcome, int]:
        """Its tool run once, for its batch: how that ended, and its exit code."""
        job, state, tool, ctx = self.job, self.state, self.tool, self.ctx
        state.new_run()
        for of_the_last in ("downloading", "file_bytes", "file_size"):  # (no file yet)
            state.stats.pop(of_the_last, None)
        state.step(tool.begins)
        self.pace.tool_starts()
        self.recorded = tool.done_keys(ctx)  # (what this run saves: new to them)
        self.limit = ctx.limit = self.manager.speed_limit  # (the tool keeps to it, as it starts)
        argv = tool.build_command(job.url, self.manager.options(job), ctx)
        # What the plugin noted for the job's next runs (curl's own file): saved before the
        # tool starts, so that a restart can't lose it.
        if noted := {k: v for k, v in kept_stats(ctx.last).items() if state.stats.get(k) != v}:
            state.update(**noted)
            self._apply_state()
            await self.manager.save(job)

        log_path = self.settings.logs_dir / f"{job.id}.log"
        with log_path.open("a", encoding="utf-8", buffering=1) as log_file:
            via = ctx.proxy.name if ctx.proxy else "Direct"
            log_file.write(f"\n=== Attempt {job.attempts} · {now()} · {tool.name}")
            limit = f" · At most {format_rate(self.limit)}B/s" if self.limit else ""
            log_file.write(f" · Via {via}{limit}\n")
            log_file.write(f"$ {logged_command(argv)}\n")

            async def on_line(line: str, stream: str) -> None:
                verdict = tool.parse_line(line, stream, state, ctx)
                if verdict is not True:  # True: progress noise, kept out of the log
                    log_file.write(redact(verdict if isinstance(verdict, str) else line) + "\n")

            def refused(text: str) -> None:
                if not log_file.closed:
                    log_file.write(f"[killswitch] blocked {text}\n")

            jail = sandbox.tools_jail(ctx, f"job {job.id}'s download", refused=refused)
            updates = asyncio.create_task(self._follow(log_file))
            self.writing.tool_starts()
            self.tool_running = True
            try:
                returncode = await self._run_tool(argv, jail, on_line)
            finally:
                self.tool_running = False
                self.runs += 1
                updates.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await updates
                self.ends.tool_ends()
            await self._quota_lets()  # (all of it here before the last update)
            outcome = tool.finish(returncode, state, ctx)
            if jail.ways_out:  # it would only be refused again
                error = f"Killswitch blocked {jail.ways_out[0]}"
                outcome = Outcome(ok=False, error=error, permanent=True)
            if outcome.error:
                outcome.error = redact(outcome.error)
            stopped = self.told_to_stop.is_set()  # by dl-ui: no failure
            why = "Stopped by dl-ui" if stopped else (outcome.error or "Failed")
            ended = f"=== Exit code {returncode} · {now()}"
            log_file.write(f"{ended}\n" if outcome.ok else f"{ended} · {why}\n")
        return outcome, returncode

    async def _run_tool(self, argv: list[str], jail: sandbox.Jail, on_line: LineHandler) -> int:
        """Run the tool's process, again after each pause (``tool_paused``), and return its exit
        code."""
        returncode = -signal.SIGTERM
        while True:
            async with self.connection:
                if self.told_to_stop.is_set():  # (meanwhile, or before it began: not run again)
                    return returncode
                self.tool_stops.clear()
                with self.commands.lent(self.ctx, argv) as (own, ended):
                    returncode = await run_process(
                        own,
                        cwd=self.ctx.job_dir,
                        env=self.commands.env(self.ctx),
                        on_line=on_line,
                        cancel=self.tool_stops,
                        jail=jail,
                        started=lambda pid: setattr(self.state, "pid", pid),
                    )
                    ended(returncode)
            paused = self.tool_stops.is_set() and not self.told_to_stop.is_set()
            if not paused or returncode == 0:
                return returncode

    async def _follow(self, log_file: TextIO) -> None:
        """Live updates as its tool runs, at most twice a second (saved every few seconds), also
        of what came between output lines: a tool can be silent while it downloads."""
        job, state, tool, ctx = self.job, self.state, self.tool, self.ctx
        last_save, marked = time.monotonic(), (0, 0)
        while True:
            await asyncio.sleep(EMIT_INTERVAL)
            try:
                tool.poll(state, ctx)
            except Exception:  # the download goes on regardless
                log.exception("Failed to poll job %s", job.id)
            if not self.told_to_stop.is_set():
                try:
                    await self.writing.look()
                except Exception:  # the download goes on regardless
                    log.exception("Failed to watch the output of job %s", job.id)
                try:
                    self.ends.look()
                except Exception:  # the download goes on regardless
                    log.exception("Failed to fetch file ends for job %s", job.id)
            # A new speed limit: the tool takes it as it starts over, if it can resume.
            if self.takes_new_limit():
                self.restart()
            keys = self.pace.trickling(state.stats, self.limit, self.can_skip)
            if keys and not self.told_to_stop.is_set():
                said = self._too_slow(keys)
                log.info("Job %s: %s under 10 KB/s for a minute: %s", job.id, keys[0], said)
                if not log_file.closed:
                    log_file.write(f"[dl-ui] {keys[0]}: under 10 KB/s for a minute: {said}\n")
            if not state.dirty:
                continue
            state.dirty = False
            try:
                await self._quota_lets()
                if self.listed:  # listed files, live
                    self.done = self._done_with()
                    marks = len(self.done), len(state.gone), len(state.failed_files)
                    if marks != marked:
                        marked = marks
                        await self._mark()
                titled = job.title
                self._apply_state()
                if tool.one_file and job.stats.get("downloading") and not job.listing:
                    await self._list_one()
                if job.title != titled or time.monotonic() - last_save >= SAVE_INTERVAL:
                    last_save = time.monotonic()
                    await self.manager.save(job)
                else:
                    self.manager.publish(job)
            except Exception:  # the download goes on regardless
                log.exception("Failed to update job %s", job.id)

    async def _quota_lets(self) -> None:
        """Its files come, though its profile's MEGA quota was used up as it was tried (Retry
        now): it isn't anymore, so what waited for it goes on too."""
        if self.tries_quota and self.tool.comes(self.state) and WAIT_UNTIL not in self.state.stats:
            self.tries_quota = False
            await asyncio.shield(self.manager.quotas.clear(self.job.proxy_id))

    def _show(self) -> None:
        """Its state, shown as it is now: before its tool runs, nothing else shows it."""
        self._apply_state()
        self.manager.publish(self.job)

    def _apply_state(self) -> None:
        """Show what the tool says; of a listed job, how far it is with all its files."""
        job, state = self.job, self.state
        job.title = state.title or job.title
        job.progress = state.progress
        job.stats = dict(state.stats)
        job.files = list(state.files) or job.files
        job.file_count = state.file_count or job.file_count
        self.pace.hold(job.stats)  # (before a listed job's ETA, of its speed)
        if self.listed:
            overall(job, self.done, self.partly)
        self.pace.steady(job.stats)
        if self.grab is not None:  # (its files asked for now: not all of those chosen)
            job.stats["eta"] = None

    # --- its files: downloaded, too slow, failed ----------------------------------

    def _done_with(self) -> set[str]:
        """The keys of the files its tool saved, as its record says, and is done with: not the one
        it's on still, which its own post-processing may be moving away (--exec). That's the one it
        says it's on; and the last it saved this run, till it says it's on one not saved yet: its
        record is its own, written as it goes, ahead of what's been read of what it says (by far,
        on a busy machine)."""
        saved = self.tool.done_keys(self.ctx)
        if self.tool_running:
            on = set(self.state.stats.get("downloading") or ())
            if not on or not on.isdisjoint(saved):
                saved -= self.tool.newest_keys(self.ctx) - self.recorded
            saved -= on
        return saved

    async def _mark(self) -> None:
        """Mark the listed files that are downloaded (``done``), with their sizes on disk, and
        those that are gone. Not on disk, a file its tool said was downloaded before this run
        (``recorded``) isn't anymore."""
        job, tool, ctx = self.job, self.tool, self.ctx
        if not self.listed:
            self.done = set()
            return
        done, moved = self._done_with(), set()
        # Of those not marked yet, those on disk: a file deleted (or moved) since its tool
        # got it isn't downloaded anymore, so that it can be chosen again (and one that a
        # download archive skipped isn't either). But one this run saved is, wherever it is
        # now: moved by the tool's own post-processing (--exec), and never looked for again.
        if finds_files(tool) and (fresh := await self.store.not_done(job.id, done)):
            paths = await asyncio.to_thread(tool.paths, ctx, fresh)
            on_disk = {key for key, path in paths.items() if in_folder(path, ctx.download_dir)}
            missing = {item.key for item in fresh if item.key not in on_disk}
            moved = missing - self.recorded
            done -= missing - moved
        if new := await self.store.mark_done(job.id, done, moved):
            self.manager.files.on_change(job.id)  # (where they are: to be watched)
            sizes, names = tool.sizes(ctx, new), tool.names(ctx, new)
            await self.store.update_items(
                job.id,
                {
                    item.idx: {"size": sizes.get(item.key), "name": names.get(item.key)}
                    for item in new
                    if item.key in sizes or item.key in names
                },
            )
        await self.store.mark_gone(job.id, tool.gone_keys(ctx))
        failed = tool.failed_keys(ctx)
        await self.store.mark_failed(job.id, {key: why for key, (_, why) in failed.items()})
        # Counted first, then added to the listing as it is then: ``|= await`` would take it as
        # it was before, and drop what was added meanwhile (its sizes, all looked up, say).
        counts = await self.store.item_counts(job.id)
        job.listing |= counts
        self.done = done

    def _too_slow(self, keys: tuple[str, ...]) -> str:
        """Skip a file too slow for now: the run starts again without it (keeping what it has),
        and once the rest are in, it's tried again. Too slow again, it failed: tried again by
        itself later (a completed job's files that failed). What became of it, for the log."""
        its = [item for item in self.ctx.selection or () if item.key in keys]
        self.first -= {item.idx for item in its}  # (one asked for now too)
        self.restart()
        if keys not in self.slow:
            self.slow.add(keys)
            return "skipped for now: retrying after the other files"
        key = its[0].key if its else keys[0]
        self.tool.note_failed(self.state, self.ctx, key, TOO_SLOW)
        self.slow_out.add(keys)
        return "too slow again: retrying later"

    def _slow_outcome(self, outcome: Outcome) -> Outcome:
        """How a run ended, a file too slow again aside: failed, it's a file that failed (tried
        again by itself), unless the job has no other files, then the job failed. So does one
        whose files are all another job's (``_own_batch``), for good."""
        if not outcome.ok or self.done or self.tool.done_keys(self.ctx):
            return outcome
        if self.slow_out:
            return Outcome(ok=False, error=TOO_SLOW)
        if FILE_TAKEN in self.state.failed_files.values():
            return Outcome(ok=False, error=FILE_TAKEN, permanent=True)
        return outcome

    async def _failed_left(self) -> dict[str, tuple[int, str]]:
        """A job's files that failed (not for good) and are still to download, a listed job's
        chosen ones: each with how many runs it failed in, and why."""
        failed = await asyncio.to_thread(self.tool.failed_keys, self.ctx)
        if failed and self.listed:
            pending = await self.store.list_items(self.job.id, pending=True)
            chosen = {item.key for item in pending}
            failed = {key: record for key, record in failed.items() if key in chosen}
        return failed

    async def _failed_again(self, error: str | None) -> bool:
        """Whether a run for a job's files that failed, which ended badly (its site's error,
        say), was for those alone: then each of them failed again (once more, those this run
        didn't see fail), and the job waits for them again, or is failed."""
        if not (left := await self._failed_left()):
            return False
        if self.listed:
            pending = await self.store.list_items(self.job.id, pending=True)
            if any(item.key not in left for item in pending):
                return False  # (others chosen since: a run of its own, which failed)
        for key in left.keys() - self.state.failed_files.keys():
            self.tool.note_failed(self.state, self.ctx, key, error or "Failed")
        await self._mark()
        return True

    async def _left_out(self) -> None:
        """What of its link its tool couldn't get at, by its listing (or, not listed, its run):
        what a job is without that's after all of its link, not one whose choice leaves out some
        of the files listed. Its next run lists them again first, to get those too."""
        job = self.job
        left_out = told(self.state.left_out)
        if self.listed:
            left_out = job.listing.get("left_out")
            if left_out and await self.store.all_chosen(job.id):
                job.listing["again"] = True
            else:
                left_out = None
        job.stats.pop("left_out", None)
        if left_out:
            job.stats["left_out"] = left_out

    async def _retry_failed(self) -> None:
        """A job's files that failed, as its run ended well but for them: tried again by
        themselves as Settings' Retries say (``retry_in``: by how many runs they failed in, the
        fewest), then only by hand; or when their site said (MEGA's transfer quota, used up),
        however often. What of its link was left out for now (its server was busy, say): as
        often."""
        job, tool, ctx = self.job, self.tool, self.ctx
        job.stats.pop(RETRY_FILES, None)
        if self.listed:  # (never left out, unsaid)
            failed = await asyncio.to_thread(tool.failed_keys, ctx)
            pending = await self.store.list_items(job.id, pending=True)
            if missed := [item for item in pending if item.key not in failed]:
                state = JobState()
                for item in missed:
                    tool.note_failed(state, ctx, item.key, NOT_DOWNLOADED)
                failed = tool.failed_keys(ctx)
                await self.store.mark_failed(job.id, {key: why for key, (_, why) in failed.items()})
                counts = await self.store.item_counts(job.id)
                job.listing |= counts  # (counted first: as in _mark)
        left = await self._failed_left()
        if left or "files_failed" in job.stats:
            job.stats["files_failed"] = len(left)
        if left and (until := _waiting(job)):
            job.retry_at = until
            job.stats[RETRY_FILES] = True
        elif (  # (by the runs its files failed in, the fewest; else, by its own)
            (tries := [t for t, why in left.values() if why != FILE_TAKEN])
            and (wait := retry_in(self.manager.retries, max(min(tries), 1))) is not None
        ) or (
            any(part["why"] in FOR_NOW for part in job.stats.get("left_out", ()))
            and (wait := retry_in(self.manager.retries, job.attempts)) is not None
        ):
            job.retry_at = now(wait)
            job.stats[RETRY_FILES] = True
