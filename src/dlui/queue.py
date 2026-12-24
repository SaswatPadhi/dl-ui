"""The job manager: queue, worker pool and per-job lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import stat
from collections import Counter
from collections.abc import AsyncIterator, Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dlui import peeks, previews, safefs, storage
from dlui.commands import Commands
from dlui.config import Settings
from dlui.downloaders import AUTO, Downloader, Item, Registry
from dlui.downloaders.base import (
    forget_failed,
    forget_gone,
)
from dlui.downloaders.matchers import same_key, site_label
from dlui.downloaders.registry import Preference
from dlui.errors import JobError, UserError
from dlui.events import EventBus
from dlui.files import Files
from dlui.hunches import Hunches
from dlui.listings import Listings
from dlui.options import masked, unmasked
from dlui.partials import Partials
from dlui.pictures import Pictures
from dlui.previews import Choice
from dlui.proxies import DIRECT_ID, MASK, ProxyProfile, cache_key
from dlui.quotas import Quotas
from dlui.rates import MOST, format_rate, kept_rate
from dlui.runs import LISTING_FIRST, Run, kept_stats
from dlui.sorting import Order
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
    RUNNING,
    Job,
    Store,
    arrived,
    new_job_id,
    now,
)
from dlui.tasks import CLIPS, DOWNLOAD, FILES, PICTURES, SIZES, TITLE, Tasks
from dlui.thumbs import fetching, makedirs, stop_fetching, thumb_id
from dlui.titles import Titles
from dlui.turns import ProfileTurns

log = logging.getLogger(__name__)

SETTLING = 10  # seconds what's asked of a job waits for its run's end to be saved (_settled)
MAX_ACTIVE = 2  # downloads at once, unless set otherwise
STORAGE_CHECK_INTERVAL = 30.0  # seconds between checks of a queue paused for storage
SPACE_INTERVAL = 5.0  # seconds between checks of the free space shown


def lists(downloader: Downloader) -> bool:
    """Whether a plugin lists a job's files before it downloads them (not a single file's)."""
    return downloader.can_list and not downloader.one_file


def _due(job: Job) -> bool:
    """Whether a finished job's files that failed are to be tried again by themselves (when its
    ``retry_at`` comes): as good as waiting (paused by Pause All, its link with its tool not
    added again, its profile kept)."""
    return job.status in (COMPLETED, FAILED) and bool(job.retry_at)


def _failed_files(job: Job) -> bool:
    """Whether a job failed for its files alone: its run ended well (no error of its own), but
    files of it failed (not for good). It's failed till they're in, tried again by themselves."""
    return job.status == FAILED and job.error is None


def _in_line(retry_at: str | None) -> str:
    """What a download that waits says, for the running tasks: that it's in line."""
    return "Retrying later" if retry_at else "In line"


def _downloading(job: Job) -> str:
    """What a download is on, for the running tasks: its step before files come (yt-dlp's), and
    how far the download is; else the file it's on, as its tool names it (a video in a playlist,
    by its title; a download of one file, by its title, where its tool doesn't name it), and how
    far that file is; or, in line, that it is."""
    if job.status == QUEUED:
        return _in_line(job.retry_at)
    stats = job.stats or {}
    stage = stats.get("stage")
    if stage not in (None, "downloading", "downloaded"):
        return f"{stage} · {int(job.progress)}%" if job.progress is not None else stage
    what = stats.get("current") or job.title or "Downloading"
    # A download of several files: how far the one it's on is, where that's known (the job's
    # own, beside a file's name, would read as the file's); of one, the download's
    several = (job.listing or {}).get("total", 0) > 1 or (stats.get("items") or 0) > 1
    got, size = stats.get("file_bytes"), stats.get("file_size")
    if not several:
        done = job.progress
    elif got is not None and size:
        done = min(100 * got / size, 100)
    else:
        done = None
    return f"{what} · {int(done)}%" if done is not None else what


class JobManager:
    def __init__(self, settings: Settings, store: Store, registry: Registry, bus: EventBus) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry
        self.bus = bus
        self.lookup_turns = ProfileTurns(store)
        self.commands = Commands(settings, store, registry, self.lookup_turns.at_once)
        self.quotas = Quotas(self)
        self.order = Order(self)
        self.hunches = Hunches(self)
        self.files = Files(self)
        self.tasks = Tasks(self)
        self.pictures = Pictures(self)
        self.listings = Listings(self)
        self.titles = Titles(self)
        self.partials = Partials(self)
        self.active: dict[str, Run] = {}
        self.paused = False
        self.pause_reason: str | None = None
        self.anonymous_volumes: list[str] = []  # where Docker made them: /downloads, say
        self.max_active = MAX_ACTIVE  # downloads at once
        self.profile_max_active: dict[str, int] = {}  # and per proxy profile, where set
        self.speed_limit: int | None = None  # bytes/s for downloads without a limit of their own
        self._wakeup = asyncio.Event()
        self._resumed = asyncio.Event()
        self._dispatcher: asyncio.Task | None = None  # starts queued jobs
        self._running: set[asyncio.Task] = set()  # one per running job
        self._space: asyncio.Task | None = None  # reports the free space
        self._turn = 0  # where round-robin proxies carry on
        self._refresher: asyncio.Task | None = None  # lists jobs' files again, now and then
        # A job claimed, or another tool taking one over (fall_back): one at a time, so that a
        # job claimed as its link is taken over is taken over as its run has it (_claim)
        self.claiming = asyncio.Lock()
        self._purger: asyncio.Task | None = None  # deletes partial files held long enough
        self.stopping = False

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        await self.order.start()
        await self._remove_orphans()
        await asyncio.to_thread(self._move_kept)
        await self.partials.start()
        if requeued := await self.store.requeue_interrupted():
            log.info("re-queued %d interrupted job(s)", requeued)
        for job in await self.store.list_jobs():
            if job.site is None:  # (added before sites were kept)
                await self.store.set_site(job.id, await asyncio.to_thread(site_label, job.url))
            if job.listing and "total" in job.listing and "size_all" not in job.listing:
                # (counted before 3.1, without the size of all of its files)
                await self.store.patch_listing(job.id, await self.store.item_counts(job.id))
            await self._upgrade(job)
        self.paused = await self.store.get_setting("paused") == "1"
        if not self.paused:
            self._resumed.set()
        self.max_active = int(await self.store.get_setting("max_active") or MAX_ACTIVE)
        self.profile_max_active = json.loads(
            await self.store.get_setting("profile_max_active") or "{}"
        )
        await self.lookup_turns.start()
        self.speed_limit = kept_rate(await self.store.get_setting("speed_limit"))
        await self.quotas.start()
        if saved := await self.store.get_setting("previews"):  # (else as it is: by default)
            previews.choose(Choice.loaded(saved))
        self.registry.preference = Preference.loaded(
            await self.store.get_setting("auto_prefer"), await self.store.get_setting("auto_except")
        )
        self.anonymous_volumes = await asyncio.to_thread(storage.anonymous_volumes, self.settings)
        await self.pictures.relay.start()
        self._dispatcher = asyncio.create_task(self._dispatch(), name="dlui-dispatcher")
        self._space = asyncio.create_task(self._report_space())
        self._refresher = asyncio.create_task(self.listings.refresh_due())
        self._purger = asyncio.create_task(self.partials.purge_hourly())
        for job in await self.store.list_jobs():  # what a restart cut short
            if job.status in (QUEUED, PAUSED):
                self.titles.start(job)  # (unless it has its title)
            if job.status in (QUEUED, PAUSED) and job.listing and job.listing["state"] != "error":
                self.listings.start(job)

    async def _upgrade(self, job: Job) -> None:
        """A job's options (and its next tool's, Auto's) as its tool has them now: those it no
        longer has, as those it has (``Downloader.upgrade``), and new ones as by default."""
        if (options := self._upgraded(job, job.tool, job.options)) is not None:
            await self.store.set_options(job.id, options)
        if (
            job.fallback
            and (options := self._upgraded(job, job.fallback["tool"], job.fallback["options"]))
            is not None
        ):
            await self.store.set_fallback(job.id, {**job.fallback, "options": options})

    def _upgraded(self, job: Job, tool: str, options: dict[str, Any]) -> dict[str, Any] | None:
        """``options`` as ``tool`` has them now, unless they're so already; a value it doesn't
        take now (a speed an older dl-ui took) as it was, its runs taking it as they did."""
        if tool not in self.registry:  # (a tool there's no more)
            return None
        downloader = self.registry.get(tool)
        try:
            new = downloader.validate(options)
        except UserError as exc:
            log.warning(
                "job %s: its %s options as they were, as far as now's (%s)", job.id, tool, exc
            )
            new = downloader.validate({}) | downloader.upgrade(options)
        return new if new != options else None

    async def stop(self) -> None:
        """Start nothing more; running jobs are interrupted and stay queued."""
        self.stopping = True
        for run in self.active.values():
            run.stop()
        self._resumed.set()
        self.wake()
        side = [
            *self.listings.under_way.values(),
            *self.titles.under_way.values(),
            *self.pictures.cutting(),
        ]
        side += filter(None, [self._space, self._refresher, self._purger])
        for task in side:
            task.cancel()
        for fetch in fetching().values():  # pictures, of any job
            fetch.task.cancel()
        await asyncio.gather(*side, return_exceptions=True)
        self.pictures.relay.stop()
        if tasks := [*self._running, *filter(None, [self._dispatcher])]:
            _, pending = await asyncio.wait(tasks, timeout=20)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- queue state -----------------------------------------------------------

    def queue_state(self) -> dict[str, Any]:
        try:
            disk = shutil.disk_usage(self.settings.download_dir)
            free, total = disk.free, disk.total
        except OSError:  # e.g. its volume isn't mounted
            free = total = None
        return {
            "paused": self.paused,
            "reason": self.pause_reason,
            "running": len(self.active),
            "max_active": self.max_active,  # downloads at once
            "free": free,  # bytes free in /downloads
            "total": total,
            "speed_limit": self.speed_limit,  # bytes/s, each download without a limit of its own
            "sort": self.order.sorted_by,  # the sort last chosen: None till one is
            "previews": previews.chosen.public(),  # how they're fetched (Settings)
            "mega_quota": self.quotas.used_up(),  # by profile: until when MEGA's quota is used up
            "anonymous_volumes": self.anonymous_volumes,  # e.g. ["/downloads"]: nothing mounted
        }

    def publish_queue(self) -> None:
        """Show the queue's state as it is now, on the pages open."""
        self.bus.publish("queue", self.queue_state())

    async def _report_space(self) -> None:
        """Publish the queue's state when the free space changes, as downloads fill it; and
        pause the queue, downloads under way too, as soon as there's too little."""
        free = None
        while True:
            if (state := self.queue_state())["free"] != free:
                free = state["free"]
                self.bus.publish("queue", state)
            if not self.paused and (
                problem := await asyncio.to_thread(storage.problem, self.settings)
            ):
                await self._hold_for_storage(problem)
            await asyncio.sleep(SPACE_INTERVAL)

    async def _hold_for_storage(self, problem: str) -> None:
        """Pause the queue for a storage problem: downloads under way go back in line with
        what they have, as when it's held by hand, to carry on once it's solved (the queue
        then resumes by itself)."""
        if self.active:
            log.warning("paused %d download(s): %s", len(self.active), problem)
        await self.pause_queue(problem)
        for run in self.active.values():
            run.hold()

    def wake(self) -> None:
        """A job may start now, or sooner: the dispatcher looks again."""
        self._wakeup.set()

    async def set_speed_limit(self, rate: int | None) -> None:
        """Set the speed limit of each download without a limit of its own. Moved from one
        speed to another, it moves each download's own limit in proportion. Running
        downloads take theirs as they start over (see _execute), if they can resume."""
        old, self.speed_limit = self.speed_limit, rate
        await self.store.set_setting("speed_limit", str(rate or ""))
        if old and rate and rate != old:
            for job in await self.list_jobs():  # running ones: their live copies
                if own := kept_rate(job.options.get("rate_limit")):
                    scaled = format_rate(min(max(round(own * rate / old), 1024), MOST))
                    job.options = {**job.options, "rate_limit": scaled}
                    await self.store.set_options(job.id, job.options)
                    self.publish(job)
        self.publish_queue()

    def taking_new_limit(self) -> int:
        """How many running downloads start over to take their new speed limit (those that
        can resume: the others keep the old one until they next start)."""
        return sum(run.takes_new_limit() for run in self.active.values())

    async def set_max_active(self, count: int) -> None:
        """Set how many downloads run at once. Running ones carry on either way."""
        self.max_active = count
        await self.store.set_setting("max_active", str(count))
        self.wake()
        self.publish_queue()

    async def set_previews(self, choice: Choice) -> None:
        """Fetch previews as Settings' ``choice`` says from now on (saved): each download's
        pictures and clips as many at once as it says (those waiting go now, if that's more);
        and if it prefetches more than before (more files, or clips, or MEGA's), listed jobs'
        files are prefetched again, for the rest of them."""
        was = previews.chosen
        previews.choose(choice)
        await self.store.set_setting("previews", json.dumps(choice.public()))
        self.pictures.resize(choice)
        self.publish_queue()
        clips = choice.prefetch_clips and (
            not was.prefetch_clips
            or choice.clip_places != was.clip_places
            or choice.clip_seconds != was.clip_seconds
        )
        megas = choice.prefetch_quota and choice.clips_quota  # (MEGA's prefetched: both)
        if (
            choice.prefetch > was.prefetch
            or clips
            or (megas and not (was.prefetch_quota and was.clips_quota))
        ):
            for job in await self.list_jobs():
                self.listings.prefetch_again(job)

    async def set_profile_max_active(self, counts: dict[str, int | None]) -> None:
        """Set how many downloads run at once through proxy profiles; None: as many as
        overall."""
        merged = {**self.profile_max_active, **counts}
        self.profile_max_active = {key: count for key, count in merged.items() if count}
        await self.store.set_setting("profile_max_active", json.dumps(self.profile_max_active))
        self.wake()

    def limit_of(self, job: Job) -> int | None:
        """The speed limit a job's tool keeps: the job's own, else the overall one."""
        return kept_rate(job.options.get("rate_limit")) or self.speed_limit

    async def pause_queue(self, reason: str | None = None) -> None:
        """Pause by hand, or for a storage problem (``reason``). Only the former is
        kept across restarts: storage is checked again on start (and the disk may be full)."""
        self.paused, self.pause_reason = True, reason
        self._resumed.clear()
        stop_fetching(None, wholes=True)  # pictures that are files themselves: their downloads
        if not reason:
            await self.store.set_setting("paused", "1")
        self.publish_queue()

    async def hold_queue(self) -> None:
        """Hold the queue by hand (the API's), and put running jobs back in line: they carry
        on where they left off once the queue resumes."""
        await self.pause_queue()
        for run in self.active.values():
            run.hold()

    async def resume_queue(self) -> None:
        self.paused, self.pause_reason = False, None
        await self.store.set_setting("paused", "0")
        self._resumed.set()
        self.wake()
        self.publish_queue()

    async def _in_view(self, ids: Collection[str] | None) -> list[Job]:
        """The jobs ``ids`` names (all those the queue shows: none hidden), in its order."""
        jobs = await self.list_jobs()
        jobs = (
            [j for j in jobs if j.id in ids]
            if ids is not None
            else [j for j in jobs if not j.hidden]
        )
        return sorted(jobs, key=self.order.of)

    async def pause_jobs(self, ids: Collection[str] | None = None) -> list[str]:
        """Pause downloads waiting or running (the queue's Pause: all it shows, or ``ids``), each
        as its own pause does; those waiting first, so that none starts as the others stop. One
        getting files asked for now (counted as paused) goes on."""
        jobs = [
            j
            for j in await self._in_view(ids)
            if (j.status in (QUEUED, RUNNING) or _due(j)) and GRAB not in j.stats
        ]
        paused = []
        for job in sorted(jobs, key=lambda j: j.status == RUNNING):
            with contextlib.suppress(JobError):  # (one finished, or removed, meanwhile)
                await self.pause_job(job.id)
                paused.append(job.id)
        return paused

    async def resume_jobs(self, ids: Collection[str] | None = None) -> list[str]:
        """Resume paused downloads (the queue's Resume: all it shows, or ``ids``), those getting
        files asked for now too (the rest with them), each as its own resume does; and the
        queue, if it was held."""
        jobs = [j for j in await self._in_view(ids) if j.status == PAUSED or GRAB in j.stats]
        resumed = []
        for job in jobs:
            with contextlib.suppress(JobError):  # (one resumed, or removed, meanwhile)
                await self.resume_job(job.id)
                resumed.append(job.id)
        if self.paused:
            await self.resume_queue()
        return resumed

    # --- jobs API --------------------------------------------------------------

    def job_api(self, job: Job, max_files: int | None = 20) -> dict[str, Any]:
        data = job.to_api(self.settings.download_dir, max_files=max_files)
        data["position"] = self.order.of(job)
        data["listing"] = self.listings.shown(job.id, data["listing"])
        if job.tool in self.registry:  # whether pausing it starts it over
            tool = self.registry.get(job.tool)
            data["options"] = masked(tool.options, job.options)  # (its secrets: never shown)
            data["resumable"] = tool.resumable(job.url, job.options, job.stats)
            # Held by its profile's MEGA quota: tried when it lets it (but a paused one)
            waits = job.status == QUEUED or (job.status in (COMPLETED, FAILED) and job.retry_at)
            if tool.quota and waits and (until := self.quotas.until(job.proxy_id)):
                data["retry_at"] = max(job.retry_at or "", until)
        else:  # (its tool gone: which of them are secret isn't known, so none is shown)
            data["options"] = {key: MASK if value else value for key, value in job.options.items()}
        return data

    def publish(self, job: Job) -> None:
        """Show a job as it is now, on the pages open."""
        self.bus.publish("job", self.job_api(job))

    async def save(self, job: Job) -> None:
        await self.store.save_job(job)
        self.publish(job)

    async def set_title(self, job_id: str, title: str, publish: bool = False) -> None:
        """Save a job's title, keeping any running copy and its state in sync."""
        title = title[:300]
        await self.store.set_title(job_id, title)
        if run := self.active.get(job_id):
            run.set_title(title)
        if publish:
            with contextlib.suppress(JobError):
                self.publish(await self.get_job(job_id))

    async def list_jobs(self) -> list[Job]:
        # Running jobs: their live state may not be saved yet.
        return [
            self.active[j.id].job if j.id in self.active else j
            for j in await self.store.list_jobs()
        ]

    async def _settled(self, job_id: str) -> None:
        """Wait for a job whose run is ending to be saved as it ended: what's asked of it
        meanwhile (a cancel, a pause, its removal) is done as it would be just after, never
        as if it were in between (a removed job's card came back; a cancel was turned down,
        as it wasn't running anymore, nor saved as anything else). A 409 if that takes long
        (a full disk, say)."""
        run = self.active.get(job_id)
        if run and run.finishing:
            try:
                await asyncio.wait_for(run.settled.wait(), SETTLING)
            except TimeoutError:
                raise JobError("This download is ending: try again in a moment") from None

    async def get_job(self, job_id: str) -> Job:
        if job_id in self.active:
            return self.active[job_id].job
        if job := await self.store.get_job(job_id):
            return job
        raise JobError("No such job", 404)

    def make_job(
        self,
        url: str,
        requested_tool: str,
        downloader: Downloader,
        raw_options: dict[str, Any] | None,
        proxy_id: str,
        cookies: str | None,
        paused: bool = False,
        agent: str = "",
        refresh_hours: float = 0,
        fallback: dict[str, Any] | None = None,
    ) -> Job:
        options = downloader.validate(raw_options)
        return Job(
            id=new_job_id(),
            url=url,
            requested_tool=requested_tool,
            tool=downloader.id,
            options=options,
            proxy_id=proxy_id,
            cookies=cookies,
            agent=agent,
            title=downloader.initial_title(url, options),
            status=PAUSED if paused else QUEUED,
            # Listed at once, whether it waits or not (but a single file, once it's saved)
            listing={"state": "listing"} if lists(downloader) else None,
            refresh_hours=refresh_hours,
            fallback=fallback,
        )

    def take_turns(self, choices: list[str], count: int) -> list[str]:
        """Spread ``count`` downloads over ``choices`` in turn, carrying on from where the
        last spread ended (so that one link at a time takes turns as well)."""
        picks = [choices[(self._turn + n) % len(choices)] for n in range(count)]
        self._turn += count
        return picks

    async def add_jobs(self, jobs: list[Job]) -> list[Job]:
        """Add jobs, leaving out links already in the queue with the same tool, also written
        another way (``youtu.be/ID`` for ``youtube.com/watch?v=ID``), and repeats: on top, in the
        order given, added at once (sorted by when added, they stay in that order)."""
        unfinished = await self._unfinished_jobs()

        def look() -> tuple[list[str], list[str], set[tuple[str, str]]]:
            sites = [site_label(job.url) for job in jobs]
            keys = [same_key(job.url) for job in jobs]
            return sites, keys, {(same_key(j.url), j.tool) for j in unfinished}

        sites, keys, busy = await asyncio.to_thread(look)
        kept = []
        for job, site, key in zip(jobs, sites, keys, strict=True):
            job.site = site
            if (key, job.tool) not in busy:
                busy.add((key, job.tool))
                kept.append(job)
        jobs = kept
        if not jobs:
            raise JobError("Already in the queue")
        self.order.put_on_top(jobs)
        added = min(job.created_at for job in jobs)  # (all at once: by when added, they tie)
        for job in jobs:
            job.added_at = added
            await self.store.add_job(job)
            self.titles.start(job)  # its title first (or what its site says it is), paused or not;
            self.listings.start(job)  # its files at once, waiting or not (a run waits for them)
            self.publish(job)
        self.wake()
        return jobs

    async def _unfinished_jobs(self, but: str = "") -> list[Job]:
        """The jobs that aren't finished: no two jobs may get the same link with the same
        tool at once, since they would write the same files."""
        return [
            j
            for j in await self.list_jobs()
            if j.id != but and (j.status not in FINISHED or _due(j))
        ]

    async def check_unfinished(self, job: Job) -> None:
        others = await self._unfinished_jobs(but=job.id)
        key = await asyncio.to_thread(same_key, job.url)
        clash = await asyncio.to_thread(
            lambda: any(j.tool == job.tool and same_key(j.url) == key for j in others)
        )
        if clash:
            raise JobError("This link is in the queue already, with the same tool")

    @contextlib.asynccontextmanager
    async def _as_it_is(self, job_id: str) -> AsyncIterator[Run | None]:
        """A job as it is, for what's asked of it: its run (None, if it has none; one ending,
        once it's saved as it ended), and no claim of it (_claim) till that's done, so that a
        job that waited isn't saved over its run, begun meanwhile, nor its run begun without
        what's done (or its effect, then, lost)."""
        while True:
            await self._settled(job_id)
            async with self.claiming:
                if (run := self.active.get(job_id)) and run.finishing:
                    continue  # (it ended just now: as it's saved)
                yield run
                return

    async def pause_job(self, job_id: str, quiet: bool = False) -> Job:
        """Hold a job until it is resumed, listing its files (``quiet``, from the running tasks:
        not, so that nothing more goes through its profile): a running job stops (keeping
        partial files), and a finished one re-opens, to download more of its files."""
        async with self._as_it_is(job_id) as run:
            if run:
                run.pause(quiet)  # (the job's marked paused once its tool has stopped)
                return run.job
            job = await self.get_job(job_id)
            if job.status in FINISHED:
                await self.check_unfinished(job)
            job.status, job.progress, job.retry_at, job.finished_at = PAUSED, None, None, None
            job.stats.pop(GRAB, None)  # (files asked for now, not yet: no longer)
            job.stats.pop(FIRST, None)
            if not quiet:
                self.listings.start(job)
            await self.save(job)
            return job

    async def resume_job(self, job_id: str) -> Job:
        """Resume a paused job: all of its chosen files. One getting files asked for now
        (``GRAB``, a paused job's) goes on with the others once they're in: as it runs, at once
        (nothing stops, nothing's paused after them); as it waits, with them first as it runs,
        ahead of the jobs waiting still (``FIRST``)."""
        async with self._as_it_is(job_id) as run:
            if run and run.grab is not None:
                run.get_the_rest()
                return run.job
            job = await self.get_job(job_id)
            if job.status == QUEUED and (grab := job.stats.pop(GRAB, None)):
                job.stats[FIRST] = grab
                await self.save(job)
                self.wake()
                return job
            if job.status != PAUSED:
                raise JobError("Only paused jobs can be resumed")
            if job.listing and job.listing["state"] == "error":
                job.listing = None  # listed first again (else it downloads everything)
            job.status, job.error, job.attempts = QUEUED, None, 0
            job.stats.pop(GRAB, None)  # (all of its chosen files, then)
            await self.save(job)
        self.titles.start(job)
        self.wake()
        return job

    async def start_next(self, job_id: str) -> Job:
        """A waiting job goes first in line (one waiting to be retried, now): the next to
        start once a download ends, or at once if one may start."""
        async with self._as_it_is(job_id) as run:
            job = await self.get_job(job_id)
            if job.status != QUEUED or run:
                raise JobError("Only waiting jobs can start next")
            jobs = await self.list_jobs()
            others = [j.created_at for j in jobs if j.status == QUEUED and j.id != job_id]
            first = min(others, default="")
            if first and first <= job.created_at:  # in line by when they came: one goes before it
                before = datetime.fromisoformat(first) - timedelta(seconds=1)
                job.created_at = before.isoformat(timespec="seconds")
            job.retry_at = None
            await self.save(job)
        self.wake()
        return job

    async def items(self, job_id: str) -> list[Item]:
        await self.get_job(job_id)
        return await self.store.list_items(job_id)

    async def set_refresh(self, job_id: str, hours: float) -> Job:
        """Have a job's files listed again every ``hours``, after everything else, for new
        ones; 0: never, as at first."""
        async with self.claiming:  # (its run's copy too, if it's claimed: _as_it_is)
            job = await self.get_job(job_id)
            if hours and self.one_file(job):
                raise JobError("Its one file has nothing new to look for", 409)
            await self.store.set_refresh(job_id, hours)
            job.refresh_hours = hours  # if it's running, the live copy too
        self.publish(job)
        return job

    async def set_options(self, job_id: str, raw: dict[str, Any]) -> Job:
        """A job's own options (its tool's, as its file picker has them), checked by its tool:
        its runs' from now on. A running job's tool runs again with them, keeping what it has
        (but for those of its listing alone). Its files are listed again if its listing goes by
        them (an open directory's limits), and their sizes looked up again if those do
        (yt-dlp's quality)."""
        async with self._as_it_is(job_id) as run:  # (a run ending: as it ends, then these)
            job = await self.get_job(job_id)
            if job.tool not in self.registry:
                raise JobError("Its tool isn't there anymore", 409)
            downloader = self.registry.get(job.tool)
            options = downloader.validate(unmasked(downloader.options, raw, job.options))
            changed = {key for key, value in options.items() if job.options.get(key) != value}
            if not changed:
                return job
            job.options = options  # (if it's running, the live copy too)
            await self.store.set_options(job_id, options)
            if run and changed - downloader.lists_alone:
                run.restart()
        listing = job.listing and job.listing["state"]
        sized = listing in ("listing", "ready") and changed & downloader.sized_by
        if listing == "ready" and changed & downloader.lists_by:
            self.listings.stop(job_id, clips=False)  # (one listing again by the old: by these)
            if sized:
                await self.listings.forget_sizes(job)
            return await self.listings.refresh(job_id)
        if listing and (changed & downloader.lists_by or sized):
            self.listings.stop(job_id, clips=False)  # (by the old ones: again, by these)
            if sized:  # (those found so far, as they're listed again, keep the sizes they have)
                if listing == "ready":  # (its sizes alone)
                    job = await self.listings.forget_sizes(job)
                else:
                    await self.store.forget_sizes(job_id)
                self.listings.stop(job_id, clips=False)  # (one begun meanwhile: by these too)
            if self.listings.start(job):  # (listed again from the first)
                return await self.listings.save(job_id, job.listing)
        self.publish(job)
        return job

    async def set_hidden(self, job_id: str, hidden: bool) -> Job:
        """Hide a job from the queue (it goes on as it was), or show it there again."""
        async with self.claiming:  # (its run's copy too, if it's claimed: _as_it_is)
            job = await self.get_job(job_id)
            await self.store.set_hidden(job_id, hidden)
            job.hidden = hidden  # (if it's running, the live copy too)
        self.publish(job)
        return job

    async def select(self, job_id: str, selected: set[int], seen: int | None = None) -> Job:
        """Choose which listed items to download (downloaded ones can't change); while they're
        being listed, of those found so far. Those after the first ``seen`` (the files the
        choice was made from, if given: others came meanwhile) are chosen if all of those are,
        as those found later will be. A running job carries on with the new choice, and a
        finished one re-opens, paused, if the choice has files it hasn't downloaded."""
        async with self._as_it_is(job_id) as run:
            job = await self.get_job(job_id)
            items = await self.store.list_items(job_id)
            if not (items and job.listing and job.listing["state"] in ("ready", "listing")):
                raise JobError("The job's files aren't listed")
            undone = {item.idx for item in items if not (item.done or item.gone)}
            if seen is not None and {i for i in undone if i < seen} <= selected:
                selected |= {i for i in undone if i >= seen}
            reopen = job.status in FINISHED and bool(undone & selected)
            if reopen:
                await self.check_unfinished(job)
            if run:
                run.from_the_start()
            elif job.stats.pop("cursor", None):  # (chosen before where it stopped, say)
                await self.save(job)
            await self.store.select_items(job_id, selected)
            await self.store.clear_new(job_id)  # seen, and chosen or not
            thumbs = self.pictures.folder(job_id) / "thumbs"
            for item in items:  # a picture that's the file itself, fetched as it's chosen: no more
                if item.thumb and item.selected and item.idx not in selected:
                    stop_fetching(thumbs, thumbs / f"{thumb_id(item.thumb)}.webp", wholes=True)
            if reopen:
                job = await self.get_job(job_id)  # (its listing may have come on meanwhile)
                job.status, job.progress, job.retry_at, job.finished_at = PAUSED, None, None, None
                job.stats.pop(RETRY_FILES, None)
                forget_failed(self.settings.jobs_dir / job_id)  # chosen again: from the first
                await self.store.mark_failed(job_id, {})
                await self.save(job)
            elif _failed_files(job):
                await self._failed_no_more(job_id)
            run = self.active.get(job_id)  # (one that ended meanwhile: as it is)
            if run:
                run.leave_out(undone - selected)
        return await self.listings.recount(job_id)

    async def _failed_no_more(self, job_id: str) -> None:
        """A job failed for its files alone, none of which is chosen now: completed, with the
        rest (unless it's running them meanwhile). Held as it is (_as_it_is), by the caller."""
        if (await self.store.item_counts(job_id))["failed"]:
            return
        job = await self.get_job(job_id)
        if _failed_files(job) and job_id not in self.active:
            job.status, job.progress, job.retry_at = COMPLETED, 100.0, None
            job.stats.pop(RETRY_FILES, None)
            job.stats["files_failed"] = 0
            await self.save(job)

    async def unchoose(self, job_id: str, idxs: Collection[int]) -> list[int]:
        """Files of a job no longer chosen (a folder of it put in the trash), the job as it is
        (a finished one isn't re-opened, as ``select`` re-opens it): those of them that were
        (downloaded ones are as they are). A running job's tool runs again without them, if it
        was to get them; a picture that's one of them, fetched as it's chosen, no longer is."""
        async with self._as_it_is(job_id) as run:
            items = await self.store.get_items(job_id, set(idxs))
            was = [item for item in items if item.selected and not item.done]
            if not was:
                return []
            dropped = {item.idx for item in was}
            await self.store.unselect_items(job_id, dropped)
            thumbs = self.pictures.folder(job_id) / "thumbs"
            for item in was:
                if item.thumb:
                    stop_fetching(thumbs, thumbs / f"{thumb_id(item.thumb)}.webp", wholes=True)
            if run:
                run.leave_out(dropped)
            await self._failed_no_more(job_id)
        await self.listings.recount(job_id)
        return sorted(dropped)

    async def rechoose(self, job_id: str, idxs: Collection[int]) -> Job:
        """Files of a job chosen again (a folder of it put back from the trash: Undo), the job as
        it is (a finished one isn't re-opened, as ``select`` re-opens it): a running one gets
        them once it's done with those it's on. Downloaded ones are as they are."""
        async with self._as_it_is(job_id) as run:
            await self.store.select_items(job_id, set(idxs), add=True)
            if run:
                run.from_the_start()
            else:  # (chosen before where it stopped, say)
                job = await self.get_job(job_id)
                if job.stats.pop("cursor", None):
                    await self.save(job)
        return await self.listings.recount(job_id)

    async def download_now(self, job_id: str, idxs: Collection[int]) -> Job:
        """Download listed files now (a folder's, say): a running job's next, at once, then the
        others as before; a paused job's (and one waiting for files asked for so) alone, once a
        download may start, ahead of the jobs waiting, the job paused again once they're done
        (``GRAB``), its other files chosen as they were; a completed job's (those it has, not
        chosen till now), chosen, as it runs again for them, ahead of the jobs waiting
        (``FIRST``: it has no others), completed again once they're in. Those downloaded
        already, or that the site no longer has, aren't asked for (JobError: if none is left,
        or one alone was)."""
        asked = set(idxs)
        async with self._as_it_is(job_id) as run:
            found = await self.store.get_items(job_id, asked)
            if not asked or len(found) < len(asked):
                raise JobError("No such file", 404)
            items = [item for item in found if not (item.done or item.gone)]
            if len(found) == 1 and not items:
                raise JobError(
                    "That file is downloaded already"
                    if found[0].done
                    else "The site no longer has that file"
                )
            if not items:
                raise JobError("Those files are downloaded already, or the site no longer has them")
            now = {item.idx for item in items}
            if run:
                await self.store.select_items(job_id, now, add=True)
                run.get_first(items)
                return await self.listings.recount(job_id)
            job = await self.get_job(job_id)
            job.stats.pop("cursor", None)  # (files before where it last stopped: from the start)
            if job.status == QUEUED and (first := job.stats.get(FIRST)):  # (these first too)
                await self.store.select_items(job_id, now, add=True)
                job.stats[FIRST] = sorted({*first, *now})
                await self.save(job)
                return await self.listings.recount(job_id)
            if job.status == COMPLETED:  # it runs again (as a new choice re-opens it: select)
                await self.check_unfinished(job)
                await self.store.select_items(job_id, now, add=True)
                job.status, job.progress, job.error, job.attempts = QUEUED, None, None, 0
                job.retry_at = job.finished_at = None
                job.stats[FIRST] = sorted(now)
            else:
                grab = job.stats.get(GRAB)
                if not (job.status == PAUSED or (job.status == QUEUED and grab)):
                    raise JobError(
                        "Only a running, paused or completed download can download a file now"
                    )
                await self.store.select_items(job_id, now, add=True)
                job.stats[GRAB] = sorted({*(grab or ()), *now})
                job.status, job.error = QUEUED, None
            await self.save(job)
        self.wake()
        return await self.listings.recount(job_id)

    async def cancel(self, job_id: str) -> Job:
        async with self._as_it_is(job_id) as run:
            if run:
                run.cancel()
                return run.job
            job = await self.get_job(job_id)
            if job.status not in (QUEUED, PAUSED):
                raise JobError("Only queued, paused or running jobs can be cancelled")
            self.listings.stop(job_id, clips=False)  # (its pictures and clips under way: kept)
            job.status, job.retry_at, job.finished_at = CANCELLED, None, now()
            job.stats.pop(GRAB, None)
            job.stats.pop(FIRST, None)
            await self.save(job)
            return job

    async def retry(
        self,
        job_id: str,
        tool: str | None = None,
        proxy_id: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> Job:
        async with self._as_it_is(job_id):
            job = await self.get_job(job_id)
            waiting = job.status == QUEUED and job.retry_at  # for an automatic retry: now instead
            if job.status not in FINISHED and not waiting:
                raise JobError("Only finished jobs, and ones waiting to be retried, can be retried")
            fallback = job.fallback  # (Auto's next pick, if it picked on a hunch: kept)
            if tool == AUTO:
                picked = await asyncio.to_thread(self.registry.resolve, job.url)
                tool = picked.id
                given = job.fallback and {job.fallback["tool"]: job.fallback["options"]}
                fallback = await asyncio.to_thread(self.registry.fallback, job.url, picked, given)
            elif tool:
                fallback = None  # (picked by hand)
            # What it's to be, checked before anything changes (its files, listed, would be gone):
            # its tool's options, and that no other download has its link with that tool.
            other = tool if tool and tool != job.tool else None
            chosen = None
            if other or options is not None:
                if (other or job.tool) not in self.registry:
                    raise JobError("Its tool isn't there anymore", 409)
                target = self.registry.get(other or job.tool)
                if options is not None and not other:  # (as shown: its secrets, those it has)
                    options = unmasked(target.options, options, job.options)
                chosen = target.validate(options)
            if job.status in FINISHED or other:
                await self.check_unfinished(replace(job, tool=other or job.tool))
            # Nothing more for it through its old profile, or with its old tool; its pictures and
            # clips under way finish, unless they go through a profile it no longer has.
            self.listings.stop(job.id, clips=bool(proxy_id) and proxy_id != job.proxy_id)
            self.titles.stop(job.id)
            if job.listing and job.listing["state"] != "ready":
                job.listing = None  # listed again when it's paused, or its files are asked for
            if other:
                job.tool, job.options = other, chosen
                job.listing = None  # listings are specific to the tool
                await self.store.save_items(job.id, [])
            elif chosen is not None:
                job.options = chosen
            if job.listing and self.one_file(job):  # its file as saved: listed once saved anew
                job.listing = None
                await self.store.save_items(job.id, [])
            job.proxy_id = proxy_id or job.proxy_id
            job.fallback = fallback
            forget_gone(self.settings.jobs_dir / job.id)  # tried again, by hand
            forget_failed(self.settings.jobs_dir / job.id)  # (each, from its first try on)
            await self.store.clear_gone(job.id)
            await self.store.mark_failed(job.id, {})
            if job.listing and job.listing["state"] == "ready":
                counts = await self.store.item_counts(job.id)
                job.listing |= counts  # (counted first: a listing changed meanwhile is kept)
            job.status, job.progress, job.error, job.exit_code = QUEUED, None, None, None
            job.stats = kept_stats(job.stats)
            job.attempts, job.retry_at, job.started_at, job.finished_at = 0, None, None, None
            job.created_at = arrived()  # retried jobs go to the back of the queue
            await self.save(job)
        self.titles.start(job)
        self.wake()
        return job

    async def proxy_moved(self, old: ProxyProfile) -> None:
        """A profile goes to another proxy now: what goes through it starts over that way
        (downloads resume), so that nothing more goes the old way, and its old cache goes."""
        self.pictures.moved(old.id)
        for run in self.active.values():
            if run.job.proxy_id == old.id:
                run.restart()
        for job_id in {*self.listings.under_way, *self.titles.under_way, *self.pictures.jobs()}:
            job = await self.store.get_job(job_id)
            if job and job.proxy_id == old.id:
                listing, naming = job_id in self.listings.under_way, job_id in self.titles.under_way
                self.listings.stop(job_id)
                self.titles.stop(job_id)
                if listing:
                    self.listings.start(job)
                if naming:
                    self.titles.start(job)
        self.forget_cache(old)

    def forget_cache(self, proxy: ProxyProfile) -> None:
        """Delete what the tools kept for a profile at its address."""
        shutil.rmtree(self.settings.config_dir / "cache" / "profiles" / cache_key(proxy), True)

    async def remove(self, job_id: str) -> None:
        async with self._as_it_is(job_id) as run:
            if run:
                raise JobError("Cancel the job before removing it")
            job = await self.get_job(job_id)
            self.listings.stop(job_id)
            undone = await self.partials.undone(job_id)
            if not await self.store.delete_job(job_id):
                raise JobError("No such job", 404)
        await self.partials.tidy([(job, undone)])
        await self._forget(job_id)

    async def clear(self) -> list[str]:
        jobs = {job.id: job for job in await self.list_jobs()}
        cleared = [
            j.id for j in jobs.values() if j.status in (COMPLETED, CANCELLED) and not j.hidden
        ]
        undone = {job_id: await self.partials.undone(job_id) for job_id in cleared}
        removed = await self.store.delete_finished()
        await self.partials.tidy([(jobs[j], undone.get(j, [])) for j in removed if j in jobs])
        for job_id in removed:
            await self._forget(job_id)
        return removed

    def one_file(self, job: Job) -> bool:
        """Whether a job's tool's listing is its one file (curl's), of which its card says
        nothing."""
        return bool((tool := self.registry.find(job.tool)) and tool.one_file)

    async def _remove_orphans(self) -> None:
        """Delete logs, scratch dirs, pictures and clips left behind by jobs that no longer
        exist."""
        known = {job.id for job in await self.store.list_jobs()}
        found = {f.stem for f in self.settings.logs_dir.glob("*.log")}
        found |= {d.name for d in self.settings.jobs_dir.iterdir() if d.is_dir()}
        # (never through a link: a tool could make .dl-ui one, to the user's files, say)
        with contextlib.suppress(OSError):  # none kept yet, or no download folder
            found |= safefs.names(self.settings.previews_dir, self.settings.download_dir)
        found.discard(peeks.FILES)  # (no job's: the Downloads window's, by path)
        for job_id in found - known:
            await self._forget(job_id)

    def _move_kept(self) -> None:
        """Move the pictures and clips that an older dl-ui (before 1.4) kept in /config to the
        downloads, where they're kept now, rather than fetch them again; if it can't, it tries
        next time. Both are folders the tools write: never through a link."""
        jobs, root = self.settings.jobs_dir, self.settings.download_dir
        for old in (*jobs.glob("*/thumbs"), *jobs.glob("*/previews")):
            info = safefs.lstat(old, jobs)
            if info is None or not stat.S_ISDIR(info.st_mode):
                continue
            new = self.pictures.folder(old.parent.name) / old.name
            try:
                makedirs(new, root)
                for name in safefs.names(old, jobs):
                    keep = Path(name).suffix in (".webp", ".mp4", ".none")
                    there = keep and safefs.lstat(new / name, root) is not None
                    if keep and not there and (data := safefs.read(old / name, jobs)) is not None:
                        safefs.write(new / name, root, data)
                with safefs.folder(old.parent, jobs) as job:
                    shutil.rmtree(old.name, dir_fd=job)  # and what's left of any cut short
            except OSError as exc:  # e.g. the download folder is missing
                log.warning("couldn't move %s to %s: %s", old, new, exc)

    async def _forget(self, job_id: str) -> None:
        """Stop what a removed job had under way, and delete its log, scratch directory, and
        its files' pictures and clips (never its files)."""
        self.listings.stop(job_id)  # its listing, lookup, pictures and clips
        self.titles.stop(job_id)
        self.order.positions.pop(job_id, None)
        self.listings.forget(job_id)
        self.pictures.forget(job_id)
        self.files.on_change(job_id)  # (no longer watched)
        self.bus.publish("job_removed", {"id": job_id})
        await asyncio.to_thread(self._delete, job_id)  # (thousands of pictures, on a NAS)

    def _delete(self, job_id: str) -> None:
        with contextlib.suppress(OSError):
            (self.settings.logs_dir / f"{job_id}.log").unlink()
        shutil.rmtree(self.settings.jobs_dir / job_id, ignore_errors=True)
        root = self.settings.download_dir
        with contextlib.suppress(OSError), safefs.folder(self.settings.previews_dir, root) as kept:
            shutil.rmtree(job_id, dir_fd=kept)  # (never through a link: .dl-ui is the tools' too)
        with contextlib.suppress(OSError):  # the last job's: no trace of them in the downloads
            self.settings.previews_dir.rmdir()

    # --- workers ---------------------------------------------------------------

    async def _dispatch(self) -> None:
        """Start queued jobs as they may: as slots free up, overall and per profile."""
        failures = 0  # in a row: wait longer each time, e.g. while a disk is full
        while not self.stopping:
            try:
                if self.paused and self.pause_reason:  # paused for storage: until it's solved
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._resumed.wait(), STORAGE_CHECK_INTERVAL)
                    if self.paused and self.pause_reason and not storage.problem(self.settings):
                        await self.resume_queue()
                elif self.paused:
                    await self._resumed.wait()
                elif problem := storage.problem(self.settings):
                    await self._hold_for_storage(problem)
                elif job := await self._next_job():
                    if self.stopping:  # shutdown began while claiming: put it back
                        job.status, job.started_at = QUEUED, None
                        await self.store.save_job(job)
                        break
                    self._start(job)
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("dispatcher error")
                failures += 1
                await asyncio.sleep(min(2**failures, 60))

    def _start(self, job: Job) -> None:
        """Run a claimed job in the background."""
        run = self.active[job.id] = Run(self, job)
        task = asyncio.create_task(run.run(), name=f"dlui-job-{job.id}")
        self._running.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            log.error("running a job failed", exc_info=exc)

    def _full(self) -> list[str]:
        """The proxy profiles that run as many downloads as they may."""
        running = Counter(run.job.proxy_id for run in self.active.values())
        limits = self.profile_max_active
        return [p for p, n in running.items() if p in limits and n >= limits[p]]

    async def _claim(self) -> Job | None:
        """Claim the next job that is due, if a slot is free for it: overall and on its
        profile (and that its profile's MEGA quota lets go); not one whose run isn't over. The
        dispatcher starts it before anything else goes on (nothing it awaits comes between):
        another tool taking its link over meanwhile (fall_back) finds it running, as it is."""
        if not self._free():
            return None
        async with self.claiming:
            return await self.store.claim_next(
                self._full(), self.quotas.waiting(), tuple(self.active)
            )

    def _free(self) -> bool:
        return len(self.active) < self.max_active

    async def _next_job(self) -> Job | None:
        """Claim the next job that may start, or wait until one may."""
        if job := await self._claim():
            return job
        self._wakeup.clear()
        # Check again after clearing: a job (or stop()) may have arrived meanwhile.
        if (job := await self._claim()) or self.stopping:
            return job
        timeout = None
        if self._free():  # (when a retry is due, or a profile's MEGA quota ends)
            due = await self.store.next_retry(self._full(), self.quotas.waiting())
            if dues := [d for d in (due, *self.quotas.used_up().values()) if d]:
                timeout = (datetime.fromisoformat(min(dues)) - datetime.now(UTC)).total_seconds()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wakeup.wait(), timeout and max(timeout, 1))
        return None

    # --- running tasks ---------------------------------------------------------

    async def running_tasks(self) -> list[dict[str, Any]]:
        """Jobs' downloads (under way, or in line) and background work, by the proxy profile
        it goes through (in their order), by job (in the queue's), then by kind: each task
        (what it's on, and when it began; None while it waits its turn), and how many more
        wait to start (a lookup's parts, say)."""
        jobs: dict[str, dict[str, dict[str, Any]]] = {}

        def add(job_id: str, kind: str, task_id: str, what: str, began: float | None) -> None:
            group = jobs.setdefault(job_id, {}).setdefault(kind, {"tasks": [], "waiting": 0})
            began_at = began and datetime.fromtimestamp(began, UTC).isoformat()
            group["tasks"].append({"id": task_id, "what": what, "began": began_at})

        heads = await self.store.job_heads()  # (running ones: their live copies, below)
        profiles_of = {job_id: profile for job_id, _, profile, _ in heads}
        for job_id, status, _, retry_at in heads:  # downloads (not one waiting for its file list)
            run = self.active.get(job_id)
            if run:
                status, profiles_of[job_id] = run.job.status, run.job.proxy_id
            if run and status == RUNNING:
                if run.state.stats.get("stage") != LISTING_FIRST:
                    what = _downloading(run.job)
                    add(job_id, DOWNLOAD, f"{DOWNLOAD}:{job_id}", what, run.began)
            elif status == QUEUED:
                what = _downloading(run.job) if run else _in_line(retry_at)
                add(job_id, DOWNLOAD, f"{DOWNLOAD}:{job_id}", what, None)
        for task in self.tasks.under_way.values():
            add(task.job_id, task.kind, task.id, task.what, task.began)
        for path, fetch in fetching().items():  # pictures, kept by thumbs
            job_id = path.parent.parent.name
            add(job_id, PICTURES, f"{PICTURES}:{path.stem}", fetch.name, fetch.began)
        for (job_id, kind), waiting in self.tasks.waiting.items():
            if count := waiting():
                jobs.setdefault(job_id, {}).setdefault(kind, {"tasks": [], "waiting": 0})
                jobs[job_id][kind]["waiting"] += count
        order = (DOWNLOAD, FILES, SIZES, PICTURES, CLIPS, TITLE)
        profiles: dict[str, list[dict[str, Any]]] = {}
        for job_id, kinds in sorted(jobs.items(), key=lambda j: self.order.positions.get(j[0], 0)):
            if (profile := profiles_of.get(job_id)) is None:  # gone: what it had under way stops
                continue
            groups = [
                {
                    "kind": kind,
                    "tasks": sorted(kinds[kind]["tasks"], key=lambda t: t["began"] or "~"),
                    "waiting": kinds[kind]["waiting"],
                }
                for kind in order
                if kind in kinds
            ]
            profiles.setdefault(profile, []).append({"id": job_id, "groups": groups})
        known = [DIRECT_ID, *(proxy.id for proxy in await self.store.list_proxies())]
        place = {profile: n for n, profile in enumerate(known)}  # (as Settings lists them)
        return [
            {"profile": profile, "jobs": profiles[profile]}
            for profile in sorted(profiles, key=lambda p: place.get(p, len(place)))
        ]

    async def stop_tasks(
        self, job_id: str, kind: str | None = None, task_id: str | None = None
    ) -> None:
        """Stop a job's download (it pauses) and background work (from the running tasks
        window): all of it, all of a ``kind``, or one task. What's stopped is done again when
        it's needed: its files, say, when the file picker asks for them, or when the job is
        paused again or dl-ui restarts; a download, when it's resumed."""
        thumbs = self.pictures.folder(job_id) / "thumbs"
        if task_id == f"{DOWNLOAD}:{job_id}" or kind == DOWNLOAD or not (task_id or kind):
            await self._pause_quietly(job_id)
        if task_id:
            if (task := self.tasks.under_way.get(task_id)) and task.job_id == job_id:
                task.stop()
            elif task_id.startswith(f"{PICTURES}:"):
                stop_fetching(thumbs, thumbs / f"{task_id.partition(':')[2]}.webp")
        elif kind:
            self.tasks.stop(job_id, kind)
            if kind == PICTURES:
                stop_fetching(thumbs)
        else:
            self.listings.stop(job_id)
            self.titles.stop(job_id)
        with contextlib.suppress(JobError):  # (the job is gone)
            job = await self.get_job(job_id)
            if (
                job.listing
                and job.listing["state"] == "listing"
                and job_id not in self.listings.under_way
            ):
                job.listing = None  # listed when it's paused again, or its files are asked for
            await self.listings.save(job_id, job.listing)

    async def _pause_quietly(self, job_id: str) -> None:
        """Pause a job's download, under way or in line, from the running tasks: nothing the
        pause would set off (its files listed, say) goes through its profile meanwhile."""
        with contextlib.suppress(JobError):  # (the job is gone)
            if job_id in self.active or (await self.get_job(job_id)).status == QUEUED:
                await self.pause_job(job_id, quiet=True)

    async def stop_profile(self, profile: str) -> None:
        """Stop all that goes through a proxy profile (from the running tasks window): its jobs'
        downloads pause, those in line first (so that none starts as the others stop), and
        their background work stops."""
        groups = [group for group in await self.running_tasks() if group["profile"] == profile]
        jobs = [job["id"] for group in groups for job in group["jobs"]]
        for job_id in sorted(jobs, key=lambda job_id: job_id in self.active):
            await self.stop_tasks(job_id)
