"""Links that Auto gave a tool that they may not be for: on a hunch (curl, for one that may be a
file; open-dir, for one that may be a folder of an open directory), their site asked what they are,
or as the best that knows their site, which may find nothing there. Another takes those over; the
last of all is the user, by hand (``by_hand``)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from dlui.downloaders import AUTO, Downloader, Item
from dlui.downloaders.base import Unsuited
from dlui.downloaders.filehost import FileHost
from dlui.errors import JobError, UserError
from dlui.queue.commands import Logged
from dlui.reasons import BY_HAND, ITS_OWN, known
from dlui.store import PAUSED, QUEUED, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)


class _Found(Exception):
    """A tool found a file at a link: that's all it was asked."""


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
                self.manager.options(job),
                ctx,
                lambda argv: self.commands.capture(
                    job.id, argv, ctx, "asking its site what it is", held=held
                ),
            )
        except Unsuited as exc:
            if other := await self.fall_back(job.id, downloader, str(exc), exc.kind):
                said = f"{exc}: handing over to {other.name}"
                return other
            now = await self.manager.get_job(job.id)
            if now.tool != downloader.id:  # (taken over meanwhile)
                return self.registry.find(now.tool)
            said = f"{exc}; another download of this link already uses the fallback tool"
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

    async def by_hand(self, job: Job, downloader: Downloader, why: str) -> Downloader | None:
        """A link that Auto's picks couldn't download, of a site that no tool knows: it may be a
        file host's, whose file the user may get by hand, in dl-ui's browser. Its tool takes the
        link over then, and is returned: nothing's opened till the user says so (``Solving``).
        None if there's no such browser, or ``why`` says that it's no page to be opened (its site
        doesn't answer, say, or no longer has it)."""
        if job.requested_tool != AUTO or downloader.id == FileHost.id or known(why) not in BY_HAND:
            return None
        if self.manager.solving.browser.problem or job.files or (job.listing or {}).get("total"):
            return None

        def strange() -> bool:
            if self.registry.preference.exception(job.url):  # (the user's word: that tool's)
                return False
            return not any(tool.knows_site(job.url) for tool in self.registry.all())

        if not await asyncio.to_thread(strange):
            return None
        to = {"tool": FileHost.id, "options": None}
        return await self.fall_back(job.id, downloader, why, to=to)

    async def not_listed(
        self, job_id: str, downloader: Downloader, why: Exception, held: list[Logged]
    ) -> Downloader | None:
        """A job whose files its tool, Auto's pick, couldn't list: its link isn't that tool's kind
        (``Unsuited``), and the next takes it over (``fall_back``); or it found nothing there
        (``why``), and the first of the next that does takes it over, if one does. That one is
        returned. What they say is ``held``, for the log."""
        if isinstance(why, Unsuited):
            return await self.fall_back(job_id, downloader, str(why))
        to = await self._finder(job_id, str(why), held)
        return await self.fall_back(job_id, downloader, str(why), to=to) if to else None

    async def _finder(self, job_id: str, why: str, held: list[Logged]) -> dict[str, Any] | None:
        """The first of the tools after a job's own that know its link's site (``Job.fallback``) to
        find a file there. None if none does, or if ``why`` is no reason to ask them: its site
        doesn't answer, say, or no longer has it, or turned the tool down."""
        if (means := known(why)) and means not in ITS_OWN:
            return None
        with contextlib.suppress(JobError):  # (removed meanwhile)
            job = await self.manager.get_job(job_id)
            after = None if job.files else job.fallback  # (it did find some, once)
            while after and (tool := self.registry.find(after["tool"])):
                if not tool.knows_site(job.url):  # (it would only guess)
                    break
                if await self._finds(job, tool, after["options"], held):
                    return after
                after = after.get("next")
        return None

    async def _finds(
        self, job: Job, tool: Downloader, options: dict[str, Any], held: list[Logged]
    ) -> bool:
        """Whether a tool finds a file at a job's link: it lists it, till its first."""

        async def found(items: list[Item]) -> None:
            raise _Found("it finds files there")

        def run(argv: list[str], lines: Callable[[str], Awaitable[None]] | None = None):
            what = f"listing files with {tool.name}"
            return self.commands.capture(job.id, argv, ctx, what, lines=lines, held=held)

        try:
            other = replace(job, tool=tool.id, options=tool.validate(options).set_for_it())
            _, ctx = await self.commands.context(other)
            given = self.manager.options(other)
            return bool(await tool.list_items(job.url, given, ctx, run, found))
        except _Found:
            return True
        except (UserError, Unsuited):
            return False
        except Exception:
            log.exception("Job %s: could not query %s about the link", job.id, tool.name)
            return False

    async def fall_back(
        self,
        job_id: str,
        downloader: Downloader,
        why: str,
        kind: str = "",
        to: dict[str, Any] | None = None,
    ) -> Downloader | None:
        """A job whose link isn't for the tool that Auto picked after all (open-dir's: a web page,
        not a listing; curl's: a web page, not a file): the tool Auto would pick next takes it over
        (``Job.fallback``), or the one it has for what the link is (``kind``: "folder",
        open-dir's), with the options it was given for that, its listing and title starting over
        (``go_on``); the one after that is left to take it then. ``to``: that tool instead, and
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
            options = other.validate(target.get("options")).set_for_it()
        except UserError:  # (a tool's options changed meanwhile: none, then)
            options = {}
        rest = target.get("next")
        if target is not fallback and other.on_a_hunch(job.url):  # (open-dir's: a page's, still)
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
        log.info("Job %s: %s: handing over to %s", job_id, why, other.name)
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
