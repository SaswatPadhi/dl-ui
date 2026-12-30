"""Jobs' titles, found in the background before they run."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from dlui.downloaders import Downloader, RunContext
from dlui.errors import JobError, UserError
from dlui.queue.commands import Logged
from dlui.queue.listings import MAX_LISTINGS
from dlui.queue.tasks import TITLE, track
from dlui.store import PAUSED, QUEUED, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)


class Titles:
    """Jobs' titles: each found by its tool, or named by its link's site as that's asked what the
    link is (``Hunches``)."""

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
        if self.manager.hunches.probes(job):
            track(self.under_way, job.id, self._probe(job.id, tool))
        elif not job.title and tool.quick_title:  # (else its listing names it, as soon)
            track(self.under_way, job.id, self._find_title(job.id, tool))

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
                    if job.status not in (QUEUED, PAUSED) or not self.manager.hunches.probes(job):
                        return
                    other = await self.manager.hunches.ask_site(job, downloader)
                except Exception as exc:  # e.g. removed meanwhile: its run asks, if it runs
                    if not isinstance(exc, UserError):
                        log.exception("Failed to query the site of job %s", job_id)
                    return
        if other:
            if self.under_way.get(job_id) is me:
                del self.under_way[job_id]  # (its title's to be found with the new tool: go_on)
            with contextlib.suppress(JobError):
                self.manager.hunches.go_on(await self.manager.get_job(job_id))

    async def _find_title(self, job_id: str, downloader: Downloader) -> None:
        stop = functools.partial(self.stop, job_id)
        with self.tasks.doing(job_id, TITLE, "", stop) as task:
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

                    def run(argv: list[str], ctx: RunContext = ctx, held: list[Logged] = held):
                        what = "finding the title"
                        return self.commands.capture(job_id, argv, ctx, what, shown=True, held=held)

                    find = functools.partial(downloader.find_title, job.url, job.options, ctx, run)
                    try:
                        title = await self.manager.passes.through(
                            job, downloader, ctx, held, self._aside, find
                        )
                    finally:
                        self.commands.write_log(job_id, held, f"title: {title}" if title else None)
                    job = await self.manager.get_job(job_id)
                except Exception as exc:  # e.g. the site refused: the run will say why
                    if not isinstance(exc, UserError):
                        log.exception("Failed to find the title of job %s", job_id)
                    return
        if title and not job.title:
            await self.manager.set_title(job_id, title, publish=True)

    @contextlib.asynccontextmanager
    async def _aside(self) -> AsyncIterator[None]:
        """Its place, given up for as long as the block lasts (dl-ui's browser is at its site)."""
        self._slots.release()
        try:
            yield
        finally:
            await self._slots.acquire()

    def stop(self, job_id: str) -> None:
        """Stop finding a job's title (or asking its link's site), if that's under way."""
        if task := self.under_way.pop(job_id, None):
            task.cancel()
