"""The running tasks: jobs' downloads and background work, as their window shows them, and stops
them. What each is on, its stages, and how much of each waits to start."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import logging
import time
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from dlui.disk import peeks
from dlui.errors import JobError
from dlui.media.thumbs import fetching, framing, stop_fetching, stop_framing
from dlui.proxies import DIRECT_ID
from dlui.store import QUEUED, RUNNING, Job

if TYPE_CHECKING:
    from pathlib import Path

    from dlui.queue import JobManager

log = logging.getLogger(__name__)

# A job's download, and its background work, by kind, as the running tasks window shows them
DOWNLOAD = "download"
FILES, SIZES, PICTURES, CLIPS, TITLE = "files", "sizes", "pictures", "clips", "title"
HASHING = "hashing"  # (fingerprints: pictures' and clips' frames', as files are compared)
COMPARING = "comparing"  # (all files with each other: as dl-ui starts, or Settings' rules change)
KINDS = (DOWNLOAD, FILES, SIZES, PICTURES, CLIPS, HASHING, COMPARING, TITLE)  # (in that order)
# dl-ui's own work, no job's, by what it's on, as jobs' is by job: the download folder's files that
# no job lists, and all files' copies; as if it went through a profile of its own (SERVER). None
# of these can be a job's id (10 hex digits), nor a profile's (a slug)
FOLDER, DUPLICATES = "downloads", "duplicates"
SERVER, OWN = ":server", (FOLDER, DUPLICATES)  # (in the window's order)
# A run's stage as it waits for its files to be listed: its file list alone (FILES) shows, not a
# download, which hasn't begun
LISTING_FIRST = "Listing files"
TELL_EVERY = 1.0  # s: what the navbar's count is made of, looked at so often while a page is open
LASTING = 1.0  # s: work that's mostly over in no time shows once it has taken so long


@dataclass
class Task:
    """A piece of a job's background work, as the running tasks window shows it: what it's
    on ("" where its kind says it all), and when it began (None while it waits its turn).
    ``stop`` stops it: it's done again when it's needed (a job's files, when they're asked for,
    say); None: it can't be stopped."""

    id: str
    job_id: str  # (or one of OWN: dl-ui's own)
    kind: str  # one of KINDS (but DOWNLOAD: Tasks.shown() adds those)
    what: str
    stop: Callable[[], object] | None
    began: float | None = None  # time.time()

    def far(self, done: int, total: int, of: str) -> None:
        """How far it is: "60,231 files · 43%" (``of``: "file")."""
        plural = "" if total == 1 else "s"
        self.what = f"{total:,} {of}{plural} · {100 * done // max(1, total)}%"


def done_by(doing: dict[str, object], job_id: str, me: object) -> None:
    """Mark ``job_id``'s work in ``doing`` done, if it's ``me``'s: one stopped, ending after its
    replacement began, leaves the replacement's mark."""
    if doing.get(job_id) is me:
        del doing[job_id]


def track(tasks: dict[str, asyncio.Task], job_id: str, work: Coroutine[Any, Any, None]) -> None:
    """Run ``work`` in the background as ``tasks[job_id]``, until it ends."""
    task = tasks[job_id] = asyncio.create_task(work)
    task.add_done_callback(lambda done: tasks.pop(job_id) if tasks.get(job_id) is done else None)


def _in_line(retry_at: str | None) -> str:
    """What a download that waits says, for the running tasks: nothing, if it's in line (that it
    waits is said)."""
    return "Retrying later" if retry_at else ""


def _downloading(job: Job) -> str:
    """What a download is on, for the running tasks: its step before files come (yt-dlp's), and
    how far the download is; else the file it's on, as its tool names it (a video in a playlist,
    by its title; a download of one file, by its title, where its tool doesn't name it), and how
    far that file is."""
    if job.status == QUEUED:
        return _in_line(job.retry_at)
    stats = job.stats or {}
    stage = stats.get("stage")
    if stage not in (None, "downloading", "downloaded"):
        return f"{stage} · {int(job.progress)}%" if job.progress is not None else stage
    what = stats.get("current") or job.title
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
    far = f"{int(done)}%" if done is not None else None
    return " · ".join(filter(None, (what, far)))


class Tasks:
    """Jobs' background work under way, or waiting its turn (but pictures, which thumbs keeps); its
    stages, that can stop alone (the stages after them going on); how much of each waits to start
    (``waiting``); and the window that shows it, with the downloads."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.under_way: dict[str, Task] = {}
        self.waiting: dict[tuple[str, str], Callable[[], int]] = {}
        self._ids = itertools.count(1)
        self._stages: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._statuses: dict[str, str] = {}  # each job's, as it was shown last
        self._changes = 0  # jobs' statuses changed, and jobs removed: so many so far
        self._told = 0  # the count the pages were told last (none, at first)

    @contextlib.contextmanager
    def doing(
        self, job_id: str, kind: str, what: str, stop: Callable[[], object]
    ) -> Iterator[Task]:
        """Show ``what`` a job has under way among the running tasks, while in the block: as
        waiting its turn until its ``began`` is set. ``stop`` stops it."""
        task = Task(str(next(self._ids)), job_id, kind, what, stop)
        self.under_way[task.id] = task
        try:
            yield task
        finally:
            del self.under_way[task.id]

    @contextlib.contextmanager
    def lasting(self, job_id: str, kind: str) -> Iterator[Task]:
        """As ``doing``, of dl-ui's own work that can't be stopped, and is mostly over in no time:
        shown once it has taken LASTING s (or it'd flash by), with how far it is (``Task.far``)."""
        task = Task(str(next(self._ids)), job_id, kind, "", None, time.time())
        show = functools.partial(self.under_way.__setitem__, task.id, task)
        showing = asyncio.get_running_loop().call_later(LASTING, show)
        try:
            yield task
        finally:
            showing.cancel()
            self.under_way.pop(task.id, None)

    async def stage(self, job_id: str, kind: str, work: Coroutine[Any, Any, None]) -> None:
        """A stage of a job's background work, in a task of its own: stopped alone (from the
        running tasks), the stages after it go on."""
        stage = self._stages[job_id, kind] = asyncio.create_task(work)
        try:
            await stage
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise  # all of the job's background work stopped
            with contextlib.suppress(JobError):  # (no longer looking up its sizes, say)
                self.manager.publish(await self.manager.get_job(job_id))
        finally:
            if self._stages.get((job_id, kind)) is stage:  # (else another's begun since: its own)
                del self._stages[job_id, kind]
                self.waiting.pop((job_id, kind), None)

    def stop(self, job_id: str, kind: str) -> None:
        """Stop a job's work of a ``kind``: its stage, and each task of it."""
        if stage := self._stages.get((job_id, kind)):
            stage.cancel()
        for task in [t for t in self.under_way.values() if (t.job_id, t.kind) == (job_id, kind)]:
            if task.stop:
                task.stop()

    # --- the window ---------------------------------------------------------------

    async def shown(self) -> list[dict[str, Any]]:
        """What the window shows: dl-ui's own work (SERVER), then jobs' downloads (under way, or in
        line) and background work, by the proxy profile it goes through (in their order), by job
        (in the queue's), each with its site (which the window has them by), then by kind: each
        task (what it's on, and when it began; None while it waits its turn), and how many more
        wait to start (a lookup's parts, say)."""
        jobs = self._gathered(heads := await self.manager.store.job_heads())
        sites = {job_id: site for job_id, *_, site in heads}
        profiles: dict[str, list[dict[str, Any]]] = {}
        order = dict(self.manager.order.positions) | {own: n for n, own in enumerate(OWN)}
        for job_id, (profile, kinds) in sorted(jobs.items(), key=lambda j: order.get(j[0], 0)):
            groups = [
                {
                    "kind": kind,
                    "tasks": sorted(group["tasks"], key=lambda t: t["began"] or "~"),
                    "waiting": group["waiting"],
                }
                for kind, group in kinds.items()
            ]
            job = {"id": job_id, "site": sites.get(job_id), "groups": groups}
            profiles.setdefault(profile, []).append(job)
        proxies = [proxy.id for proxy in await self.manager.store.list_proxies()]
        place = {profile: n for n, profile in enumerate([SERVER, DIRECT_ID, *proxies])}
        return [
            {"profile": profile, "jobs": profiles[profile]}
            for profile in sorted(profiles, key=lambda p: place.get(p, len(place)))
        ]

    def fetching_jobs(self) -> set[str]:
        """The jobs that have something going through their proxy profiles, or waiting its turn:
        their downloads, listings, lookups and titles, their streams, and the pictures and clips
        their windows ask for. (Not what's fetched while a profile's idle, for that:
        ``queue.idle``.)"""
        manager = self.manager
        jobs = {*manager.active, *manager.listings.under_way, *manager.titles.under_way}
        jobs |= manager.streams.busy()
        jobs |= {task.job_id for task in self.under_way.values() if task.kind == CLIPS}
        return jobs | {
            path.parent.parent.name for path in fetching().keys() - manager.pictures.quiet
        }

    def _gathered(
        self, heads: list[tuple[str, str, str, str | None, str | None]], idle: bool = True
    ) -> dict[str, tuple[str, dict[str, dict[str, Any]]]]:
        """What the window shows of each job of ``heads`` (the store's; those running as their runs
        have them): its proxy profile, and by kind (in KINDS' order) each task and how many more
        wait to start (but not pictures fetched while its profile's idle, unless ``idle``). A job
        that's gone isn't there: what it had under way stops."""
        jobs: dict[str, dict[str, dict[str, Any]]] = {}

        def add(
            job_id: str, kind: str, task_id: str, what: str, began: float | None, stops: bool = True
        ) -> None:
            group = jobs.setdefault(job_id, {}).setdefault(kind, {"tasks": [], "waiting": 0})
            began_at = began and datetime.fromtimestamp(began, UTC).isoformat()
            task = {"id": task_id, "what": what, "began": began_at}
            group["tasks"].append(task if stops else task | {"stops": False})

        profiles_of = {job_id: profile for job_id, _, profile, *_ in heads}
        for job_id, status, _, retry_at, _ in heads:  # downloads (not one waiting for its list)
            run = self.manager.active.get(job_id)
            if run:
                status, profiles_of[job_id] = run.job.status, run.job.proxy_id
            if run and status == RUNNING:
                if run.state.stats.get("stage") != LISTING_FIRST:
                    what = _downloading(run.job)
                    add(job_id, DOWNLOAD, f"{DOWNLOAD}:{job_id}", what, run.began)
            elif status == QUEUED:
                what = _downloading(run.job) if run else _in_line(retry_at)
                add(job_id, DOWNLOAD, f"{DOWNLOAD}:{job_id}", what, None)
        for task in self.under_way.values():
            add(task.job_id, task.kind, task.id, task.what, task.began, task.stop is not None)
        for path, fetch in fetching().items():  # pictures, kept by thumbs
            if idle or path not in self.manager.pictures.quiet:
                job_id = path.parent.parent.name
                add(job_id, PICTURES, f"{PICTURES}:{path.stem}", fetch.name, fetch.began)
        folder = self.manager.settings.previews_dir / peeks.FILES  # (the download folder's)
        for path, under_way in framing().items():  # clips' frames, fingerprinted by thumbs
            job_id = FOLDER if path.parent == folder else path.parent.parent.name
            add(job_id, HASHING, f"{HASHING}:{path.stem}", under_way.what, under_way.began)
        waiting = [(key, count()) for key, count in self.waiting.items()]
        waiting += self.manager.copies.waiting().items()
        waiting += self.manager.idle.waiting().items() if idle else ()
        for (job_id, kind), count in waiting:
            if count:
                jobs.setdefault(job_id, {}).setdefault(kind, {"tasks": [], "waiting": 0})
                jobs[job_id][kind]["waiting"] += count
        profiles_of |= dict.fromkeys(OWN, SERVER)
        return {
            job_id: (profile, {kind: kinds[kind] for kind in KINDS if kind in kinds})
            for job_id, kinds in jobs.items()
            if (profile := profiles_of.get(job_id)) is not None
        }

    # --- the navbar's count ----------------------------------------------------------

    def published(self, job: Job) -> None:
        """A job, as it's shown anew: its status counts again if it changed (or it's new). Its
        progress alone, shown twice a second while it runs, changes nothing."""
        if self._statuses.get(job.id) != job.status:
            self._statuses[job.id] = job.status
            self._changes += 1

    def removed(self, job_id: str) -> None:
        """A job removed: what it had is counted no more."""
        self._statuses.pop(job_id, None)
        self._changes += 1

    async def count(self) -> int:
        """How many tasks there are, under way or waiting their turn (the navbar's count): all the
        window shows, but what's fetched while a profile's idle, for that."""
        jobs = self._gathered(await self.manager.store.job_heads(), idle=False)
        return sum(
            len(group["tasks"]) + group["waiting"]
            for _, kinds in jobs.values()
            for group in kinds.values()
        )

    def _made_of(self) -> tuple[Any, ...]:
        """What the count is made of, as far as it's known without the store (the jobs' statuses
        there change as they're shown: ``_changes``): whenever the count changes, this does."""
        runs = sorted(
            (job_id, run.job.status, run.state.stats.get("stage") == LISTING_FIRST)
            for job_id, run in self.manager.active.items()
        )
        waiting = sorted((key, count()) for key, count in self.waiting.items())
        hashing = len(framing()), sorted(self.manager.copies.waiting().items())
        pictures = len(fetching().keys() - self.manager.pictures.quiet)
        return self._changes, runs, len(self.under_way), pictures, waiting, hashing

    async def telling(self) -> None:
        """Tell the pages how many tasks there are as that changes (as a lookup's parts are found,
        say, or a picture the file picker asked for is fetched): what it's made of is looked at
        every TELL_EVERY s while a page is open, and counted again once that changed. A page
        that opens is told it in the state it's sent first."""
        seen, failing = None, False
        while True:
            await asyncio.sleep(TELL_EVERY)
            if not self.manager.bus.listening or (now := self._made_of()) == seen:
                continue
            try:
                count = await self.count()
            except Exception:  # (looked at again next time; said once, till it works again)
                if not failing:
                    log.exception("Failed to count running tasks")
                failing = True
                continue
            # (what began as it was counted, and is over by the next look, is in it: counted again)
            seen, failing = (now if self._made_of() == now else None), False
            if count != self._told:
                self._told = count
                self.manager.bus.publish("tasks", {"count": count})

    async def stop_job(
        self, job_id: str, kind: str | None = None, task_id: str | None = None
    ) -> None:
        """Stop a job's download (it pauses) and background work (from the window): all of it, all
        of a ``kind``, or one task. What's stopped is done again when it's needed: its files, say,
        when the file picker asks for them, or when the job is paused again or dl-ui restarts; a
        download, when it's resumed. Of dl-ui's own, the download folder's (FOLDER) alone: its
        files' pictures and clips, and their hashing."""
        if job_id == DUPLICATES:
            return
        thumbs = self.manager.pictures.folder(job_id) / "thumbs"
        clips = self.manager.pictures.folder(job_id) / "previews"
        if job_id == FOLDER:
            clips = self.manager.settings.previews_dir / peeks.FILES
        elif task_id == f"{DOWNLOAD}:{job_id}" or kind == DOWNLOAD or not (task_id or kind):
            await self._pause_quietly(job_id)
        if task_id:
            if (task := self.under_way.get(task_id)) and task.job_id == job_id and task.stop:
                task.stop()
            elif task_id.startswith(f"{PICTURES}:"):
                stop_fetching(thumbs, thumbs / f"{task_id.partition(':')[2]}.webp")
            elif task_id.startswith(f"{HASHING}:"):
                if (clip := clips / f"{task_id.partition(':')[2]}.mp4") in framing():
                    self.manager.copies.fingerprints.hold_back([clip])
                stop_framing(clips, clip)
        elif kind:
            self.stop(job_id, kind)
            if kind == PICTURES:
                self.manager.idle.leave(job_id)
                stop_fetching(thumbs)
            elif kind == HASHING:
                self._stop_hashing(job_id, clips)
            if job_id == FOLDER:
                self.manager.copies.folder.stop_making(kind)
        else:
            self.stop(job_id, HASHING)
            self._stop_hashing(job_id, clips)
            if job_id == FOLDER:
                for made in (PICTURES, CLIPS):
                    self.stop(job_id, made)
                self.manager.copies.folder.stop_making(PICTURES, CLIPS)
                return
            self.manager.idle.leave(job_id)
            self.manager.listings.stop(job_id)
            self.manager.titles.stop(job_id)
        if job_id == FOLDER:
            return
        with contextlib.suppress(JobError):  # (the job is gone)
            job = await self.manager.get_job(job_id)
            if (
                job.listing
                and job.listing["state"] == "listing"
                and job_id not in self.manager.listings.under_way
            ):
                job.listing = None  # listed when it's paused again, or its files are asked for
            await self.manager.listings.save(job_id, job.listing)

    def _stop_hashing(self, job_id: str, clips: Path) -> None:
        """Stop a job's hashing (or the download folder's: FOLDER), of its clips (in ``clips``)
        as they're cut too, and what waits: not again till dl-ui starts again."""
        self.manager.copies.fingerprints.hold_back(
            [clip for clip in framing() if clip.parent == clips]
        )
        self.manager.copies.stop_hashing(job_id)
        stop_framing(clips)

    async def _pause_quietly(self, job_id: str) -> None:
        """Pause a job's download, under way or in line, from the running tasks: nothing the
        pause would set off (its files listed, say) goes through its profile meanwhile."""
        with contextlib.suppress(JobError):  # (the job is gone)
            if (
                job_id in self.manager.active
                or (await self.manager.get_job(job_id)).status == QUEUED
            ):
                await self.manager.pause_job(job_id, quiet=True, reopens=False)

    async def stop_profile(
        self, profile: str, kind: str | None = None, site: str | None = None
    ) -> None:
        """Stop all that goes through a proxy profile, or a ``site``'s of it, or all of a ``kind``
        (from the window; or dl-ui's own work, SERVER, what of it can be): its jobs' downloads
        pause, those in line first (so that none starts as the others stop), and their background
        work stops."""
        jobs = [
            job["id"]
            for group in await self.shown()
            if group["profile"] == profile
            for job in group["jobs"]
            if site in (None, job["site"])
            if not kind or any(has["kind"] == kind for has in job["groups"])
        ]
        for job_id in sorted(jobs, key=lambda job_id: job_id in self.manager.active):
            await self.stop_job(job_id, kind)
        if kind in (None, PICTURES):  # (nor the others', while it's idle)
            newest = await self.manager.store.newest()
            self.manager.idle.leave(
                *(job for job, _, its, at in newest if its == profile and site in (None, at))
            )
