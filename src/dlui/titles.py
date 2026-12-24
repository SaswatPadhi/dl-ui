"""Jobs' titles, found in the background before they run; and what the site of a link that Auto
gave its tool on a hunch says it is."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from typing import TYPE_CHECKING

from dlui.commands import Logged
from dlui.downloaders import Downloader
from dlui.downloaders.base import Unsuited
from dlui.errors import JobError, UserError
from dlui.listings import MAX_LISTINGS
from dlui.store import PAUSED, QUEUED, Job
from dlui.tasks import TITLE, track

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)


class Titles:
    """Jobs' titles: each found by its tool, or named by its link's site as that's asked what the
    link is."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        self.tasks = manager.tasks
        self.under_way: dict[str, asyncio.Task] = {}  # by job: finding its title
        # Titles found as many at once as files are listed: a title never waits behind lists
        self._slots = asyncio.Semaphore(MAX_LISTINGS)

    def start(self, job: Job) -> None:
        """Find the title of a job that waits (in the queue, paused, or its run for its files),
        unless it has one, where its tool looks one up quickly (``quick_title``): it reports one
        only once it runs, and its list of files (which names it too) can take long. One whose
        tool Auto picked on a hunch that asks its link's site what it is (curl, for a file),
        waiting or paused, asks first (``_probe``)."""
        tool = self.registry.find(job.tool)
        if not tool or job.id in self.under_way:
            return
        if self.probes(job):
            track(self.under_way, job.id, self._probe(job.id, tool))
        elif not job.title and tool.quick_title:  # (else its listing names it, as soon)
            track(self.under_way, job.id, self._find_title(job.id, tool))

    def probes(self, job: Job) -> bool:
        """Whether a job's tool is Auto's pick on a hunch that its link's site is asked about
        before it's downloaded (``Downloader.probes``), and that hasn't been yet."""
        return (
            bool(job.fallback)
            and (tool := self.registry.find(job.tool)) is not None
            and tool.probes
        )

    async def _probe(self, job_id: str, downloader: Downloader) -> None:
        """Ask the site of a waiting (or paused) job's link that Auto gave its tool on a hunch
        what it is (``ask_site``); a tool that takes it over goes on with it (``go_on``). Where
        the site didn't say, its run asks."""
        stop = functools.partial(self.stop, job_id)
        me = asyncio.current_task()
        with self.tasks.doing(job_id, TITLE, "Asking its site what it is", stop) as task:
            async with self._slots:
                task.began = time.time()
                try:
                    job = await self.manager.get_job(job_id)
                    if job.status not in (QUEUED, PAUSED) or not self.probes(job):
                        return
                    other = await self.ask_site(job, downloader)
                except Exception as exc:  # e.g. removed meanwhile: its run asks, if it runs
                    if not isinstance(exc, UserError):
                        log.exception("asking the site of job %s's link failed", job_id)
                    return
        if other:
            if self.under_way.get(job_id) is me:
                del self.under_way[job_id]  # (its title's to be found with the new tool: go_on)
            with contextlib.suppress(JobError):
                self.manager.go_on(await self.manager.get_job(job_id))

    async def ask_site(self, job: Job, downloader: Downloader) -> Downloader | None:
        """Ask the site of a job's link that Auto gave its tool on a hunch what it is
        (``Downloader.probe``). Its tool's kind: it's no hunch anymore, and its title is what
        the site names it (unless one was given). Not: Auto's next pick takes it over
        (``fall_back``), and that tool is returned; ``Unsuited`` where it can't (another
        download has the link with it). Where the site didn't say, it's asked again as the job
        runs."""
        _, ctx = await self.commands.context(job)
        held: list[Logged] = []
        said = None
        try:
            found = await downloader.probe(
                job.url,
                job.options,
                ctx,
                lambda argv: self.commands.capture(
                    job.id, argv, ctx, "asking its site what it is", held=held
                ),
            )
        except Unsuited as exc:
            if other := await self.manager.fall_back(job.id, downloader, str(exc), exc.kind):
                said = f"{exc}: {other.name} takes it over"
                return other
            now = await self.manager.get_job(job.id)
            if now.tool != downloader.id:  # (taken over meanwhile)
                return self.registry.find(now.tool)
            said = f"{exc}; another download of the link has the tool that would take it over"
            raise Unsuited(said) from None
        else:
            if found:
                said = f"A file: {found.name}" if found.name else "A file"
        finally:
            self.commands.write_log(job.id, held, said)
        if found is None:
            return None
        job = await self.manager.get_job(job.id)  # (as it is now)
        if job.tool != downloader.id:
            return None
        if found.name and not job.options.get("filename"):
            await self.manager.set_title(job.id, found.name)
        await self.store.set_fallback(job.id, None)  # (that alone: it may be paused meanwhile)
        job = await self.manager.get_job(job.id)
        job.fallback = None  # (a running one's own)
        self.manager.publish(job)
        return None

    async def _find_title(self, job_id: str, downloader: Downloader) -> None:
        stop = functools.partial(self.stop, job_id)
        with self.tasks.doing(job_id, TITLE, "Finding its title", stop) as task:
            async with self._slots:
                task.began = time.time()
                try:
                    job = await self.manager.get_job(job_id)
                    # (a running one waits for its files)
                    waits = job.status in (QUEUED, PAUSED) or job_id in self.manager.active
                    if not waits or job.title:
                        return
                    _, ctx = await self.commands.context(job)
                    held: list[Logged] = []  # (written with what it found)
                    title = None
                    try:
                        title = await downloader.find_title(
                            job.url,
                            job.options,
                            ctx,
                            lambda argv: self.commands.capture(
                                job_id, argv, ctx, "finding the title", shown=True, held=held
                            ),
                        )
                    finally:
                        self.commands.write_log(job_id, held, f"title: {title}" if title else None)
                    job = await self.manager.get_job(job_id)
                except Exception as exc:  # e.g. the site refused: the run will say why
                    if not isinstance(exc, UserError):
                        log.exception("finding the title of job %s failed", job_id)
                    return
        if title and not job.title:
            await self.manager.set_title(job_id, title, publish=True)

    def stop(self, job_id: str) -> None:
        """Stop finding a job's title (or asking its link's site), if that's under way."""
        if task := self.under_way.pop(job_id, None):
            task.cancel()
