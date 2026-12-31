"""The job manager: the queue's jobs, and what's asked of them, each as it is (running, or not);
what they do is its parts' (their files listed, their runs, which starts next...)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import stat
from collections.abc import AsyncIterator, Collection
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dlui import safefs
from dlui.alike import Rules
from dlui.config import Settings
from dlui.configs import Configs
from dlui.disk import peeks, storage
from dlui.disk.temporaries import Keep
from dlui.downloaders import AUTO, Downloader, Item, Registry
from dlui.downloaders.auto import Preference
from dlui.downloaders.base import forget_failed, forget_gone
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.matchers import same_key, site_label, site_shown
from dlui.downloaders.options import Options, masked, unmasked
from dlui.downloaders.rates import kept_rate
from dlui.downloaders.registry import given_after
from dlui.downloaders.ytdlp import FORMATS
from dlui.errors import JobError, UserError
from dlui.events import EventBus
from dlui.media import previews
from dlui.media.previews import Choice
from dlui.media.thumbs import fetching, makedirs
from dlui.proxies import MASK, ProxyProfile, cache_key
from dlui.queue import runs
from dlui.queue.browsing import Browsing
from dlui.queue.choosing import Choosing
from dlui.queue.commands import Commands
from dlui.queue.dispatcher import Dispatcher
from dlui.queue.dupes.copies import Copies
from dlui.queue.files import Files
from dlui.queue.hunches import Hunches
from dlui.queue.idle import Idle
from dlui.queue.inside import Insides
from dlui.queue.learned import LearnedPlugins
from dlui.queue.listings import Listings
from dlui.queue.liveness import Liveness
from dlui.queue.partials import Partials
from dlui.queue.pictures import Pictures
from dlui.queue.quotas import Quotas
from dlui.queue.runs import Run, kept_stats
from dlui.queue.solving import Solving
from dlui.queue.sorting import Order
from dlui.queue.streams import Streams
from dlui.queue.tasks import Tasks
from dlui.queue.titles import Titles
from dlui.queue.turns import ProfileTurns
from dlui.reasons import CONFIG_REJECTED, short
from dlui.store import (
    CANCELLED,
    COMPLETED,
    FINISHED,
    FIRST,
    GRAB,
    PAUSED,
    QUEUED,
    RETRY_FILES,
    RUNNING,
    TRY_NOW,
    Job,
    Store,
    arrived,
    new_job_id,
    now,
)

log = logging.getLogger(__name__)

SETTLING = 10  # seconds what's asked of a job waits for its run's end to be saved (_settled)
ORPHANS_EVERY = 86400.0  # s: what removed jobs left is looked for again (_remove_orphans)


def lists(downloader: Downloader) -> bool:
    """Whether a plugin lists a job's files before it downloads them (not a single file's)."""
    return downloader.can_list and not downloader.one_file


def kept_retries(saved: str | None) -> tuple[int | None, int] | None:
    """Settings' Retries as they were saved ("[3, 300]": times, null for no end, and seconds
    apart); None for none saved, or one this dl-ui doesn't offer (as by default, then)."""
    try:
        most, every = json.loads(saved or "null")
    except (TypeError, ValueError):
        return None
    if (most is None or (type(most) is int and 0 <= most <= runs.RETRY_MOST)) and (
        every in runs.RETRY_WAITS and type(every) is int
    ):
        return most, every
    return None


class JobManager:
    def __init__(self, settings: Settings, store: Store, registry: Registry, bus: EventBus) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry
        self.bus = bus
        self.lookup_turns = ProfileTurns(store)
        self.configs = Configs(settings.config_dir, registry, store)
        self.commands = Commands(settings, store, registry, self.configs, self.lookup_turns.at_once)
        self.quotas = Quotas(self)
        self.order = Order(self)
        self.hunches = Hunches(self)
        self.files = Files(self)
        self.tasks = Tasks(self)
        self.pictures = Pictures(self)
        self.insides = Insides(self)  # what's in archives not downloaded
        self.streams = Streams(self)  # streaming of videos that are not downloaded
        self.listings = Listings(self)
        self.solving = Solving(self)
        self.learned = LearnedPlugins(self)
        self.browsing = Browsing(self)  # a proxy profile's own browser
        self.live = Liveness(self)  # whether each profile works now
        self.titles = Titles(self)
        self.partials = Partials(self)
        self.choosing = Choosing(self)
        self.copies = Copies(self)  # each file's copies
        self.idle = Idle(self)  # pictures fetched while a proxy profile has nothing else to do
        self.dispatcher = Dispatcher(self)
        self.active: dict[str, Run] = {}  # by job: those running
        self.anonymous_volumes: list[str] = []  # where Docker made them: /downloads, say
        self.speed_limit: int | None = None  # bytes/s, each download's
        # Settings' Retries: how many times a download that fails is tried again by itself (None:
        # no end), and how many seconds apart; None till they're set (runs.RETRIES)
        self.retries: tuple[int | None, int] | None = None
        self.keep = Keep()  # Settings' Storage: how long what goes by itself is kept
        self._turn = 0  # where round-robin proxies carry on
        self._refresher: asyncio.Task | None = None  # lists jobs' files again, now and then
        # A job claimed (Dispatcher._claim), or another tool taking one over (Hunches.fall_back):
        # one at a time, so that a job claimed as its link is taken over is taken over as its run
        # has it
        self.claiming = asyncio.Lock()
        self._purger: asyncio.Task | None = None  # deletes partial files held long enough
        self._orphans: asyncio.Task | None = None  # deletes what removed jobs left, daily
        self._telling: asyncio.Task | None = None  # tells the pages how many tasks there are
        self.stopping = False

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        await self.order.start()
        await self.configs.start()
        await self._remove_orphans()
        await asyncio.to_thread(self._move_kept)
        await asyncio.to_thread(self.commands.tidy)
        await self.partials.start()
        if requeued := await self.store.requeue_interrupted():
            log.info("Re-queued %d interrupted job(s)", requeued)
        for job in await self.store.list_jobs():
            if job.site is None:  # (added before sites were kept)
                await self.store.set_site(job.id, await asyncio.to_thread(site_label, job.url))
            elif job.tool != FileHost.id and (site := site_shown(job.site)) != job.site:
                await self.store.set_site(job.id, site)  # (by its host, cyberdrop-dl's, before 4.0)
            if job.listing and "total" in job.listing and "missing" not in job.listing:
                # (counted before 3.8, without those chosen that its site no longer has)
                await self.store.patch_listing(job.id, await self.store.item_counts(job.id))
            await self._upgrade(job)
        await self.lookup_turns.start()
        self.speed_limit = kept_rate(await self.store.get_setting("speed_limit"))
        self.retries = kept_retries(await self.store.get_setting("retries"))
        self.keep = Keep.loaded(await self.store.get_setting("keep"))
        await self.quotas.start()
        if saved := await self.store.get_setting("previews"):  # (else as it is: by default)
            previews.choose(Choice.loaded(saved))
        if saved := await self.store.get_setting("duplicates"):
            self.copies.choose(Rules.loaded(saved))
        kept = [await self.store.get_setting(name) for name in Preference().kept()]
        self.registry.preference = Preference.loaded(*kept)
        self.anonymous_volumes = await asyncio.to_thread(storage.anonymous_volumes, self.settings)
        await self.pictures.relay.start()
        await self.learned.start()
        await self.solving.start()
        await self._set_owners()
        await self.dispatcher.start()
        self._refresher = asyncio.create_task(self.listings.refresh_due())
        self._purger = asyncio.create_task(self.partials.purge_hourly())
        self._orphans = asyncio.create_task(self._remove_orphans_daily())
        self._telling = asyncio.create_task(self.tasks.telling())
        self.copies.start()
        self.idle.start()
        for job in await self.store.list_jobs():  # what a restart cut short
            if job.status in (QUEUED, PAUSED):
                self.titles.start(job)  # (unless it has its title)
            if job.status in (QUEUED, PAUSED) and job.listing and job.listing["state"] != "error":
                self.listings.start(job)

    async def _set_owners(self) -> None:
        """Record which jobs own the files of their links, for those that started before 4.0. (Not
        before the file hosts' plugins are loaded: ``same_key`` goes by them.)"""
        jobs = await self.store.list_jobs()
        for job in sorted(jobs, key=lambda job: (job.status == CANCELLED, job.added_at)):
            if job.status != COMPLETED and (job.files or job.stats.get("partial")):
                link = await asyncio.to_thread(same_key, job.url)
                if not await self.store.owner(job.tool, link):
                    await self.store.set_owner(job.tool, link, job.id)

    async def _upgrade(self, job: Job) -> None:
        """A job's own options (and its next tool's, Auto's) as its tool has them now: those it no
        longer has, as those it has (``Downloader.upgrade``)."""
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
        take now as it was."""
        if tool not in self.registry:  # (a tool there's no more)
            return None
        downloader = self.registry.get(tool)
        try:
            new = downloader.validate(options).set_for_it()
        except UserError as exc:
            log.warning("Job %s: some %s options are no longer valid (%s)", job.id, tool, exc)
            new = downloader.upgrade(options)
        return new if new != options else None

    def options(self, job: Job) -> Options:
        """All of a job's options, by its own and its config files (``Configs.options``)."""
        return self.configs.options(self.registry.get(job.tool), job.proxy_id, job.options)

    async def stop(self) -> None:
        """Start nothing more; running jobs are interrupted and stay queued."""
        self.stopping = True
        self.dispatcher.stop()
        side = [
            *self.listings.under_way.values(),
            *self.titles.under_way.values(),
            *self.pictures.under_way(),
        ]
        side += filter(None, [self._refresher, self._purger, self._orphans, self._telling])
        side += [fetch.task for fetch in fetching().values()]  # (pictures, of any job)
        for task in side:
            task.cancel()
        await asyncio.gather(*side, return_exceptions=True)
        await self.configs.stop()
        await self.idle.stop()
        await self.live.stop()
        await self.insides.stop()
        await self.streams.close()
        await self.copies.stop()
        self.pictures.relay.stop()
        await self.dispatcher.finish()
        await self.browsing.close()
        await self.solving.stop()

    # --- queue state -----------------------------------------------------------

    def queue_state(self) -> dict[str, Any]:
        try:
            disk = shutil.disk_usage(self.settings.download_dir)
            free, total = disk.free, disk.total
        except OSError:  # e.g. its volume isn't mounted
            free = total = None
        return {
            "paused": self.dispatcher.paused,
            "reason": self.dispatcher.reason,
            "running": len(self.active),
            "max_active": self.dispatcher.max_active,  # downloads at once
            "free": free,  # bytes free in /downloads
            "total": total,
            "speed_limit": self.speed_limit,  # bytes/s, each download's
            "retries": self.retry_choice(),  # Settings' Retries
            "sort": self.order.sorted_by,  # the sort last chosen for all: None till one is
            "sorts": self.order.sorts,  # by profile: those sorted by themselves since
            "previews": previews.chosen.public(),  # how they're fetched (Settings)
            "duplicates": self.copies.rules.public(),  # when files are copies (Settings)
            "mega_quota": self.quotas.used_up(),  # by profile: until when MEGA's quota is used up
            "anonymous_volumes": self.anonymous_volumes,  # e.g. ["/downloads"]: nothing mounted
        }

    def publish_queue(self) -> None:
        """Show the queue's state as it is now, on the pages open."""
        self.bus.publish("queue", self.queue_state())

    def retry_choice(self) -> dict[str, int | None]:
        """Settings' Retries as the page has them: ``max``, times (null: no end), ``every``, s."""
        most, every = self.retries or runs.RETRIES
        return {"max": most, "every": every}

    async def set_retries(self, most: int | None, every: int) -> None:
        """Settings' Retries changed: downloads that fail from now on are tried again by
        themselves ``most`` times (None: with no end), ``every`` seconds apart."""
        self.retries = (most, every)
        await self.store.set_setting("retries", json.dumps([most, every]))
        self.publish_queue()

    async def set_keep(self, keep: Keep) -> None:
        """Settings' Storage changed: what's kept longer now goes as it's looked for next (hourly);
        recordings over their number, at once."""
        self.keep = keep
        await self.store.set_setting("keep", json.dumps(asdict(keep)))
        await self.learned.prune()

    async def set_speed_limit(self, rate: int | None) -> None:
        """Set the speed limit of each download. Running ones take it as they start over
        (``Run.takes_new_limit``), if they can resume."""
        self.speed_limit = rate
        await self.store.set_setting("speed_limit", str(rate or ""))
        self.publish_queue()

    def taking_new_limit(self) -> int:
        """How many running downloads start over to take their new speed limit (those that
        can resume: the others keep the old one until they next start)."""
        return sum(run.takes_new_limit() for run in self.active.values())

    async def set_duplicates(self, rules: Rules) -> None:
        """Tell copies as Settings' ``rules`` say from now on (saved): files compared anew, if
        that's changed, and as many fingerprinted, and checksummed, at once as they say."""
        self.copies.choose(rules)
        await self.store.set_setting("duplicates", json.dumps(rules.public()))
        self.publish_queue()

    async def set_previews(self, choice: Choice) -> None:
        """Fetch previews as Settings' ``choice`` says from now on (saved): each download's
        pictures and clips as many at once as it says (those waiting go now, if that's more);
        and if it prefetches more than before (more files, or clips, or MEGA's), listed jobs'
        files are prefetched again, for the rest of them."""
        was = previews.chosen
        previews.choose(choice)
        await self.store.set_setting("previews", json.dumps(choice.public()))
        recut = (choice.clip_places, choice.clip_seconds) != (was.clip_places, was.clip_seconds)
        if recut or (choice.clips_ahead and not was.clips_ahead):
            self.copies.reclipped()  # (videos' frames, at other places; or downloaded ones' clips)
        self.pictures.resize(choice)
        if (choice.prefetch, choice.full_images) != (was.prefetch, was.full_images):
            self.idle.again()
        self.publish_queue()
        clips = choice.prefetch_clips and (
            not was.prefetch_clips
            or choice.clip_places != was.clip_places
            or choice.clip_seconds != was.clip_seconds
        )
        megas = choice.prefetch_quota and choice.clips_quota  # (MEGA's prefetched: both)
        if (
            choice.prefetch > was.prefetch
            or choice.full_images > was.full_images
            or clips
            or (megas and not (was.prefetch_quota and was.clips_quota))
        ):
            for job in await self.list_jobs():
                self.listings.prefetch_again(job)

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
            if j.status in (QUEUED, RUNNING) and GRAB not in j.stats
        ]
        paused = []
        for job in sorted(jobs, key=lambda j: j.status == RUNNING):
            with contextlib.suppress(JobError):  # (one finished, or removed, meanwhile)
                await self.pause_job(job.id, reopens=False)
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
        if self.dispatcher.paused:
            await self.dispatcher.resume()
        return resumed

    # --- jobs API --------------------------------------------------------------

    def job_api(self, job: Job, max_files: int | None = 20) -> dict[str, Any]:
        data = job.to_api(self.settings.download_dir, max_files=max_files)
        data["position"] = self.order.of(job)
        data["why"] = short(job.error)  # (in a few words, for its card)
        data["listing"] = self.listings.shown(job.id, data["listing"])
        if job.tool in self.registry:  # whether pausing it starts it over
            tool = self.registry.get(job.tool)
            data["options"] = masked(tool.options, job.options)  # (its secrets: never shown)
            data["resumable"] = tool.resumable(job.url, self.options(job), job.stats)
            # Held by its profile's MEGA quota: tried when it lets it (but a paused one)
            until = self.quotas.holds(job)
            if until and until >= (job.retry_at or ""):
                data |= {"retry_at": until, "why": "Over quota", "quota": True}
        else:  # (its tool gone: which of them are secret isn't known, so none is shown)
            data["options"] = {key: MASK if value else value for key, value in job.options.items()}
        data["solve"] = self.solving.shown(job)  # its captcha: whose turn, how far (None: none)
        data["learned"] = job.id in self.learned.sites  # one learned from it, to be looked through
        data["improves"] = job.id in self.learned.better  # (its host's works, but could be better)
        return data

    def publish(self, job: Job) -> None:
        """Show a job as it is now, on the pages open."""
        self.bus.publish("job", self.job_api(job))
        self.tasks.published(job)
        self.solving.published(job)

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
                raise JobError("This download is stopping: try again in a moment") from None

    async def get_job(self, job_id: str) -> Job:
        if job_id in self.active:
            return self.active[job_id].job
        if job := await self.store.get_job(job_id):
            return job
        raise JobError("Job not found", 404)

    def make_job(
        self,
        url: str,
        requested_tool: str,
        downloader: Downloader,
        raw_options: dict[str, Any] | None,
        proxy_id: str,
        cookies: str | None,
        paused: bool = False,
        refresh_hours: float = 0,
        fallback: dict[str, Any] | None = None,
    ) -> Job:
        url, options = downloader.taken(url, downloader.validate(raw_options).set_for_it())
        return Job(
            id=new_job_id(),
            url=url,
            requested_tool=requested_tool,
            tool=downloader.id,
            options=options,
            proxy_id=proxy_id,
            cookies=cookies,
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
            own = [self.registry.get(job.tool).site(job.url) for job in jobs]
            sites = [site or site_label(job.url) for site, job in zip(own, jobs, strict=True)]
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
            if not self.solving.takes(job):
                self.publish(job)
        await self.solving.added(jobs)
        self.dispatcher.wake()
        return jobs

    async def same_links(self, urls: list[str]) -> list[dict[str, Any]]:
        """What each of these links has in common with every other to the same thing (``key``),
        and the jobs that have it already, not finished, if any do (``jobs``: their ids): added
        with the same tool as one of them, or as one before it, it's left out."""
        links = await self.store.unfinished_links()

        def look() -> list[dict[str, Any]]:
            there: dict[str, list[str]] = {}
            for job_id, url in links.items():
                there.setdefault(same_key(url), []).append(job_id)
            keys = [same_key(url) for url in urls]
            return [{"key": key} | ({"jobs": there[key]} if key in there else {}) for key in keys]

        return await asyncio.to_thread(look)

    async def _unfinished_jobs(self, but: str = "") -> list[Job]:
        """The jobs that aren't finished: no two jobs may get the same link with the same
        tool at once, since they would write the same files."""
        return [j for j in await self.list_jobs() if j.id != but and j.status not in FINISHED]

    async def check_unfinished(self, job: Job) -> None:
        others = await self._unfinished_jobs(but=job.id)
        key = await asyncio.to_thread(same_key, job.url)
        clash = await asyncio.to_thread(
            lambda: any(j.tool == job.tool and same_key(j.url) == key for j in others)
        )
        if clash:
            raise JobError("This link is already in the queue with the same tool")

    async def taken(self, job: Job) -> bool:
        """Return whether the files of a job belong to another job of the same link and tool: one
        that is running or has written any of them, until it completes, is cancelled or is removed.
        A job never writes to another job's files, so this one must not start."""
        link = await asyncio.to_thread(same_key, job.url)
        other = await self.store.owner(job.tool, link)
        if other is None or other.id == job.id or other.status in (COMPLETED, CANCELLED):
            return False
        if other.id in self.active or other.files:
            return True
        undone, tool = await self.partials.undone(other.id), self.registry.get(job.tool)
        ctx = self.commands.on_disk(other)
        return bool(await asyncio.to_thread(tool.leftovers, ctx, undone, other.stats))

    async def taken_files(self, run: Run, items: list[Item]) -> set[str]:
        """Return the keys of ``items`` that belong to another job of the same tool: files that a
        job added earlier is to download too, unless it was cancelled, or that another job is
        downloading now (a later one, if the earlier one's files were not listed, or not chosen, as
        it started)."""
        tool, job, keys = run.tool, run.job, {item.key for item in items}
        assert tool
        earlier = await self.store.wanted_before(job.id, keys)
        running = [r for r in self.active.values() if r is not run and r.job.tool == job.tool]
        urls = {url for _, url in earlier} | {r.job.url for r in running}

        def look() -> set[str]:
            root = tool.save_root(job.url)
            return {url for url in urls if root is not None and tool.save_root(url) == root}

        shared = await asyncio.to_thread(look)
        taken = {key for key, url in earlier if url in shared}
        for other in running:  # (last: nothing is waited for until the caller has chosen)
            if other.ctx and other.ctx.selection and other.job.url in shared:
                both = keys.intersection(item.key for item in other.ctx.selection)
                taken |= both and both - tool.done_keys(other.ctx)
        return taken

    @contextlib.asynccontextmanager
    async def as_it_is(self, job_id: str) -> AsyncIterator[Run | None]:
        """A job as it is, for what's asked of it: its run (None, if it has none; one ending,
        once it's saved as it ended), and no claim of it (``Dispatcher._claim``) till that's done,
        so that a job that waited isn't saved over its run, begun meanwhile, nor its run begun
        without what's done (or its effect, then, lost)."""
        while True:
            await self._settled(job_id)
            async with self.claiming:
                if (run := self.active.get(job_id)) and run.finishing:
                    continue  # (it ended just now: as it's saved)
                yield run
                return

    async def pause_job(self, job_id: str, quiet: bool = False, reopens: bool = True) -> Job:
        """Hold a job until it is resumed, listing its files (``quiet``, from the running tasks:
        not, so that nothing more goes through its profile): a running job stops (keeping
        partial files), and a finished one re-opens, to download more of its files (not
        ``reopens``: asked for as it was waiting, or running)."""
        async with self.as_it_is(job_id) as run:
            if run:
                run.pause(quiet)  # (the job's marked paused once its tool has stopped)
                return run.job
            job = await self.get_job(job_id)
            if job.status in FINISHED:
                if not reopens:
                    raise JobError("Already finished")
                await self.check_unfinished(job)
            job.status, job.progress, job.retry_at, job.finished_at = PAUSED, None, None, None
            job.stats.pop(GRAB, None)  # (files asked for now, not yet: no longer)
            job.stats.pop(FIRST, None)
            job.stats.pop(RETRY_FILES, None)  # (resumed, it's for all of those it lacks)
            if not quiet:
                self.listings.start(job)
            await self.save(job)
            return job

    async def resume_job(self, job_id: str) -> Job:
        """Resume a paused job: all of its chosen files. One getting files asked for now
        (``GRAB``, a paused job's) goes on with the others once they're in: as it runs, at once
        (nothing stops, nothing's paused after them); as it waits, with them first as it runs,
        ahead of the jobs waiting still (``FIRST``)."""
        async with self.as_it_is(job_id) as run:
            if run and run.grab is not None:
                run.get_the_rest()
                return run.job
            job = await self.get_job(job_id)
            if job.status == QUEUED and (grab := job.stats.pop(GRAB, None)):
                job.stats[FIRST] = grab
                await self.save(job)
                self.dispatcher.wake()
                return job
            if job.status != PAUSED:
                raise JobError("Only paused jobs can be resumed")
            if job.listing and job.listing["state"] == "error":
                job.listing = None  # listed first again (else it downloads everything)
            job.status, job.error, job.attempts = QUEUED, None, 0
            job.stats.pop(GRAB, None)  # (all of its chosen files, then)
            await self.save(job)
        self.titles.start(job)
        self.dispatcher.wake()
        return job

    async def start_next(self, job_id: str) -> Job:
        """A waiting job goes first in line (one waiting to be retried, now): the next to
        start once a download ends, or at once if one may start. One that waits for its profile's
        MEGA quota is tried all the same: MEGA may let it come by now."""
        async with self.as_it_is(job_id) as run:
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
            if job.tool in self.registry and self.quotas.holds(job):
                job.stats[TRY_NOW] = True
            await self.save(job)
            await self.solving.forget_wait(job)
        self.dispatcher.wake()
        return job

    async def items(self, job_id: str) -> list[Item]:
        await self.get_job(job_id)
        return await self.store.list_items(job_id)

    async def set_refresh(self, job_id: str, hours: float) -> Job:
        """Have a job's files listed again every ``hours``, after everything else, for new
        ones; 0: never, as at first."""
        async with self.claiming:  # (its run's copy too, if it's claimed: as_it_is)
            job = await self.get_job(job_id)
            if hours and self.one_file(job):
                raise JobError("A single-file download has no new files to check for", 409)
            await self.store.set_refresh(job_id, hours)
            job.refresh_hours = hours  # if it's running, the live copy too
        self.publish(job)
        return job

    async def set_options(self, job_id: str, raw: dict[str, Any]) -> Job:
        """A job's own options (all of them: any other is as its config files say), checked by its
        tool: its runs' from now on. A running job's tool runs again with them, keeping what it has
        (but for those of its listing alone). Its files are listed again if its listing goes by
        them (an open directory's limits), and their sizes looked up again if those do
        (yt-dlp's quality)."""
        async with self.as_it_is(job_id) as run:  # (a run ending: as it ends, then these)
            job = await self.get_job(job_id)
            if job.tool not in self.registry:
                raise JobError("The download's tool is no longer available", 409)
            downloader, before = self.registry.get(job.tool), self.options(job)
            options = downloader.validate(unmasked(downloader.options, raw, job.options))
            job.options = options.set_for_it()  # (if it's running, the live copy too)
            await self.store.set_options(job_id, job.options)
            changed = {key for key, value in self.options(job).items() if before[key] != value}
            if not changed:
                self.publish(job)
                return job
            if run and changed - downloader.lists_alone:
                run.restart()
        return await self._as_options_changed(job, downloader, changed)

    async def config_changed(self, tool: Downloader, before: dict[str, Options]) -> None:
        """A config file of a tool's is another now: what's listed of the waiting jobs whose options
        (``before``) that changes is listed again by them. Running ones go on as they began."""
        for job_id, was in before.items():
            with contextlib.suppress(JobError):  # (removed meanwhile)
                job = await self.get_job(job_id)
                changed = {key for key, value in self.options(job).items() if was.get(key) != value}
                if job.tool == tool.id and changed and job_id not in self.active:
                    await self._as_options_changed(job, tool, changed)
        await self.start_rejected()

    async def start_rejected(self) -> None:
        """Jobs that couldn't start as a config file of theirs was rejected try again now, each in
        its place in line."""
        for waiting in await self.list_jobs():
            if waiting.retry_at and short(waiting.error) == CONFIG_REJECTED:
                async with self.as_it_is(waiting.id) as run:
                    job = await self.get_job(waiting.id)
                    if job.status == QUEUED and not run:
                        job.retry_at = None
                        await self.save(job)
        self.dispatcher.wake()

    async def waiting_options(self, tool: Downloader) -> dict[str, Options]:
        """The options that a tool's unfinished jobs have, by their ids."""
        jobs = [job for job in await self.list_jobs() if job.tool == tool.id]
        return {job.id: self.options(job) for job in jobs if job.status in (QUEUED, PAUSED)}

    async def _as_options_changed(self, job: Job, downloader: Downloader, changed: set[str]) -> Job:
        """What a job's listing has of the options ``changed``, found again by them."""
        job_id = job.id
        self.streams.forget(job_id)  # (its videos found again by them as they're next streamed)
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
        async with self.claiming:  # (its run's copy too, if it's claimed: as_it_is)
            job = await self.get_job(job_id)
            await self.store.set_hidden(job_id, hidden)
            job.hidden = hidden  # (if it's running, the live copy too)
        self.publish(job)
        return job

    async def cancel(self, job_id: str) -> Job:
        async with self.as_it_is(job_id) as run:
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
        async with self.as_it_is(job_id):
            job = await self.get_job(job_id)
            waiting = job.status == QUEUED and job.retry_at  # for an automatic retry: now instead
            if job.status not in FINISHED and not waiting:
                raise JobError("Only finished jobs and jobs waiting to retry can be retried")
            fallback = job.fallback  # (Auto's next pick: kept)
            if tool == AUTO:
                picked = await asyncio.to_thread(self.registry.resolve, job.url)
                tool = picked.id
                given = given_after(job.fallback)
                fallback = await asyncio.to_thread(self.registry.fallback, job.url, picked, given)
            elif tool:
                fallback = None  # (picked by hand)
            # What it's to be, checked before anything changes (its files, listed, would be gone):
            # its tool's options, and that no other download has its link with that tool.
            other = tool if tool and tool != job.tool else None
            chosen = None
            if other or options is not None:
                if (other or job.tool) not in self.registry:
                    raise JobError("The download's tool is no longer available", 409)
                target = self.registry.get(other or job.tool)
                if options is not None and not other:  # (as shown: its secrets, those it has)
                    options = unmasked(target.options, options, job.options)
                chosen = target.validate(options).set_for_it()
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
        self.dispatcher.wake()
        return job

    async def proxy_moved(self, old: ProxyProfile) -> None:
        """A profile goes to another proxy now: what goes through it starts over that way
        (downloads resume), so that nothing more goes the old way, and its old cache goes."""
        self.pictures.moved(old.id)
        self.idle.moved(old.id)
        self.live.moved(old.id)
        await self.solving.forget_profile(old.id)
        await self.browsing.close(old.id)
        for run in self.active.values():
            if run.job.proxy_id == old.id:
                run.restart()
        await self.quotas.clear(old.id)  # (MEGA's goes by the exit's address)
        doing = {*self.listings.under_way, *self.titles.under_way}
        for job_id in doing | self.pictures.jobs() | self.insides.jobs() | self.streams.jobs():
            job = await self.store.get_job(job_id)
            if job and job.proxy_id == old.id:
                listing, naming = job_id in self.listings.under_way, job_id in self.titles.under_way
                self.listings.stop(job_id)
                self.titles.stop(job_id)
                self.insides.anew(job_id)
                self.pictures.anew(job_id)
                if listing:
                    self.listings.start(job)
                if naming:
                    self.titles.start(job)
        self.forget_cache(old)

    def forget_cache(self, proxy: ProxyProfile) -> None:
        """Delete what the tools kept for a profile at its address."""
        shutil.rmtree(self.settings.config_dir / "cache" / "profiles" / cache_key(proxy), True)

    async def remove(self, job_id: str) -> None:
        async with self.as_it_is(job_id) as run:
            if run:
                raise JobError("Cancel the job before removing it")
            job = await self.get_job(job_id)
            self.listings.stop(job_id)
            undone = await self.partials.undone(job_id)
            if not await self.store.delete_job(job_id):
                raise JobError("Job not found", 404)
        await self.partials.tidy([(job, undone)])
        await self._forget(job_id)

    async def clear(self, ids: Collection[str] | None = None) -> list[str]:
        """Remove the completed and cancelled jobs (all of them, or of ``ids``), but hidden ones."""
        jobs = {job.id: job for job in await self._in_view(ids)}
        cleared = [
            j.id for j in jobs.values() if j.status in (COMPLETED, CANCELLED) and not j.hidden
        ]
        undone = {job_id: await self.partials.undone(job_id) for job_id in cleared}
        removed = await self.store.delete_finished(cleared)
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
        exist (made as one was removed, say), and what their files were said not to be copies
        of. What's there is found before the jobs are: a job's own are made once it's there."""
        found = {f.stem for f in self.settings.logs_dir.glob("*.log")}
        found |= {d.name for d in self.settings.jobs_dir.iterdir() if d.is_dir()}
        # (never through a link: a tool could make .dl-ui one, to the user's files, say)
        with contextlib.suppress(OSError):  # none kept yet, or no download folder
            found |= safefs.names(self.settings.previews_dir, self.settings.download_dir)
        found -= {peeks.FILES, FORMATS}  # (no job's: the Downloads window's; partial files')
        pairs = await self.store.ignored()
        known = {job.id for job in await self.store.list_jobs()}
        ignored = {key.split(":")[1] for pair in pairs for key in pair if key.startswith("j:")}
        await self.copies.forget_ignored(jobs=ignored - known)
        for job_id in found - known:
            await self._forget(job_id)

    async def _remove_orphans_daily(self) -> None:
        while True:
            await asyncio.sleep(ORPHANS_EVERY)
            try:
                await self._remove_orphans()
            except Exception:  # a disk that's gone, say: tomorrow
                log.exception("Failed to delete files left by removed downloads")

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
                log.warning("Could not move %s to %s: %s", old, new, exc)

    async def _forget(self, job_id: str) -> None:
        """Stop what a removed job had under way, and delete its log, scratch directory, and
        its files' pictures and clips (never its files)."""
        self.listings.stop(job_id)  # its listing, lookup, pictures and clips
        self.titles.stop(job_id)
        self.order.positions.pop(job_id, None)
        self.listings.forget(job_id)
        self.pictures.forget(job_id)
        self.insides.forget(job_id)
        self.files.on_change(job_id)  # (no longer watched)
        self.bus.publish("job_removed", {"id": job_id})
        self.solving.removed(job_id)
        self.learned.removed(job_id)
        self.tasks.removed(job_id)
        self.copies.removed(job_id)
        self.idle.forget(job_id)
        await self.copies.forget_ignored(jobs=[job_id])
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
