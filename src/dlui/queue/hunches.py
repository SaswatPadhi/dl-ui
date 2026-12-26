"""Links that Auto gave their tool on a hunch (curl, for one that may be a file; open-dir, for one
that may be a folder of an open directory): their site asked what they are, and another tool taking
over those that aren't that tool's kind after all."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from dlui.downloaders import AUTO, Downloader
from dlui.downloaders.base import Unsuited
from dlui.errors import JobError, UserError
from dlui.queue.commands import Logged
from dlui.store import PAUSED, QUEUED, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)


class Hunches:
    """What becomes of such links (``Job.fallback``: the tool Auto would pick next): each as its
    site says it is, or as its tool finds it."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands

    def probes(self, job: Job) -> bool:
        """Whether a job's tool is Auto's pick on a hunch that its link's site is asked about
        before it's downloaded (``Downloader.probes``), and that hasn't been yet."""
        return (
            bool(job.fallback)
            and (tool := self.registry.find(job.tool)) is not None
            and tool.probes
        )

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
            if other := await self.fall_back(job.id, downloader, str(exc), exc.kind):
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

    async def page_instead(self, job: Job, downloader: Downloader, why: str) -> Downloader | None:
        """A link that Auto gave its tool for its name, a file's (curl's), but that led to a web
        page: a tool with an extractor of its own for it takes it over (``Registry.for_page``),
        and is returned. None if there's none, if its tool was picked by hand, or if another
        download has the link with that tool."""
        if job.requested_tool != AUTO:
            return None
        to = await asyncio.to_thread(self.registry.for_page, job.url, downloader)
        return await self.fall_back(job.id, downloader, why, to=to) if to else None

    async def fall_back(
        self,
        job_id: str,
        downloader: Downloader,
        why: str,
        kind: str = "",
        to: dict[str, Any] | None = None,
    ) -> Downloader | None:
        """A job whose tool Auto picked on a hunch (``Downloader.on_a_hunch``), its link not that
        tool's kind after all (an open directory's: a web page, not a listing; curl's: a web
        page, not a file): the tool Auto would pick next takes it over (``Job.fallback``), or the
        one it has for what the link is (``kind``: "folder", open-dir's), with the options it was
        given for that, its listing and title starting over (``go_on``); where that one has it on
        a hunch too, the next one is left to take it after that. ``to``: that tool instead, and
        its options. None where there's none (a tool picked by hand), or another download has the
        link with that tool."""
        try:
            job = await self.manager.get_job(job_id)
        except JobError:  # (removed meanwhile)
            return None
        fallback = to or job.fallback or {}
        target = fallback.get(kind) if kind and isinstance(fallback.get(kind), dict) else fallback
        if job.tool != downloader.id or target.get("tool") not in self.registry:
            return None
        other = self.registry.get(target["tool"])
        try:
            await self.manager.check_unfinished(replace(job, tool=other.id))
        except JobError:
            return None
        try:
            options = other.validate(target.get("options"))
        except UserError:  # (a tool's options changed meanwhile: as by default)
            options = other.validate(None)
        rest = None  # (open-dir's, for a page that isn't a listing: yt-dlp's, as Auto picked it)
        if target is not fallback and other.on_a_hunch(job.url):
            rest = {"tool": fallback.get("tool"), "options": fallback.get("options")}
        title = other.initial_title(job.url, options)
        # As its run has it, if it runs (claimed meanwhile, say: its copy as it waited is older
        # now); else as it waits, unless another tool took it over meanwhile.
        async with self.manager.claiming:
            if run := self.manager.active.get(job_id):
                job = run.job
            was = None if run else downloader.id
            if job.tool != downloader.id or not await self.store.take_over(
                job, other.id, options, rest, title, was
            ):
                return None
            if run:
                run.state.title = job.title
            await self.store.save_items(job_id, [])
        log.info("job %s: %s: %s takes it over", job_id, why, other.name)
        with contextlib.suppress(JobError):  # (as it is now: paused meanwhile, say)
            self.manager.publish(await self.manager.get_job(job_id))
        return other

    def go_on(self, job: Job) -> None:
        """A job another tool took over (``fall_back``) goes on with it: its title found, and
        listed, if it waits (in line or paused; listed too if its file picker waits for its
        files). A running one runs again (``Run._listed_first``)."""
        if job.status in (QUEUED, PAUSED):
            self.manager.titles.start(job)
        if job.status in (QUEUED, PAUSED) or self.manager.listings.awaited(job.id):
            self.manager.listings.start(job)
        self.manager.dispatcher.wake()
