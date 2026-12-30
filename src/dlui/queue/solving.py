"""Downloads that begin with a captcha (file hosts': ``Downloader.needs_solving``): whose turn it is
at each host, through each proxy profile, and the browser each is solved in, by the user.

A host lets an address have one free download at a time, and most want a wait between two. So the
first in line for a host through a profile is ready once nothing else of theirs runs and that wait
is over; its card says so, and nothing's asked of the host till the user says to solve it (some
turn against an address that lets captchas go unanswered). Then its run starts, whatever else runs:
a browser gets as far as the request for the file (``lead``), and the run goes on to download it.

A host may mostly ask for nothing that's seen (its plugin's ``alone``): its downloads start by
themselves then, in the queue's order, as any other's. A captcha that comes all the same waits for
the user for a while; and one left unanswered has the next wait for them too, till one's solved.

A site that takes another tool for a bot is a browser's to get past too (``visit``): by itself, or
the user solves its captcha, on the job's card as well.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, TextIO
from urllib.parse import urlsplit

from dlui import safefs
from dlui.downloaders import Outcome, RunContext
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.matchers import same_key
from dlui.errors import JobError
from dlui.filehosts.browser import (
    Browser,
    Captcha,
    Session,
    boxes,
    cookies,
    link,
    new_name,
    number,
    words,
)
from dlui.filehosts.hosts import KNOWN, Host
from dlui.filehosts.relay import way_out
from dlui.proxies import DIRECT_ID, cache_key, check_proxy, redact
from dlui.reasons import short
from dlui.store import QUEUED, RUNNING, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager
    from dlui.queue.runs import Run

log = logging.getLogger(__name__)

WAITS = "host_waits"  # the setting they're kept in
UNTOLD = 3600.0  # seconds a host's limit is taken for, where it doesn't say
ALONE = 180.0  # seconds a captcha waits for the user, where its download started by itself
LOOK = 30.0  # seconds between two looks for the plugin a download lacks
MOST_POINTS = 400  # of a finger's way, at once
PAUSE = 0.25  # seconds between two of them, at most
NO_PLUGIN = "No plugin for this host"
_NO_LINK = re.compile(r"(?!)")  # (a visit's host has none)
AGAIN = Outcome(ok=False, again=True)  # back in line, for its turn again: no failed try
# In a job's folder: the page a browser gave up on, for its recipe to be mended by
PAGE = {"said": "page.json", "source": "page.html", "picture": "page.png"}

Line = tuple[str, str]  # a host's, through a profile


@dataclass(eq=False)
class Going:
    """A job's browser, from when it's told to open till it's gone."""

    host: Host
    out: TextIO  # its job's log
    phase: str = "opening"  # then "countdown", "captcha" and "sent", as its host's pages go; or
    # "stuck": its recipe is, and it waits for the user to take it over
    until: float | None = None  # when the countdown ends, it's too late to answer, or it closes
    lasts: float | None = None  # how long that is in all
    session: Session | None = None
    alone: bool = False  # it started by itself: the user hasn't come to it
    solved: bool = False  # its captcha's answered (or none's asked): the user isn't needed, for now
    asking: bool = False  # a captcha of its is there
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # the user's had enough
    leaving: asyncio.TimerHandle | None = None  # as they haven't come to its captcha
    hand: asyncio.Lock = field(default_factory=asyncio.Lock)  # one touch after another
    steps: list[str] = field(default_factory=list)  # of its recipe, done
    stuck: dict[str, Any] | None = None  # its browser's word of it: how it failed, but for the user
    holds: float = 0.0  # seconds it waits for them then, from each thing they do in it
    visit: bool = False  # it's at a site that takes its job's tool for a bot (no recipe's)
    link: str = ""  # what it opens
    told: float = 0.0  # when that wait ends, as its card was told last
    tell: Callable[[], None] = lambda: None  # has its job shown as it is

    def held(self) -> float | None:
        """Seconds it waits for the user still, while it's stuck (0: no longer); else None."""
        if self.stuck is None:
            return None
        return max(0.0, (self.until or 0) - time.time())

    def at(self, phase: str, seconds: float | None = None) -> None:
        self.phase, self.lasts = phase, seconds and round(seconds, 1)
        self.until = None if seconds is None else time.time() + seconds

    def say(self, line: str) -> None:
        self.out.write(f"[browser] {redact(line)}\n")

    def ask(self, asking: bool) -> None:
        """A captcha has come (or gone): with nobody there, it isn't left open for long."""
        self.asking = asking
        if not asking:
            self.stay()
        elif self.alone and not self.leaving:
            self.leaving = asyncio.get_running_loop().call_later(ALONE, self.stop.set)

    def stay(self) -> None:
        if self.leaving:
            self.leaving.cancel()
            self.leaving = None

    def take(self) -> None:
        """The user has come to it."""
        self.alone = False
        self.stay()

    @property
    def captcha(self) -> Captcha | None:
        return self.session.captcha if self.session else None

    def shown(self) -> dict[str, Any]:
        """What the page draws of it. (Seconds, not times: its clock may be another.)"""
        left = None if self.until is None else round(max(0, self.until - time.time()), 1)
        said = {"state": "going", "phase": self.phase, "left": left, "of": self.lasts}
        said |= {"solved": self.solved, "alone": self.alone, "visit": self.visit}
        said["watch"] = bool(self.session and self.session.watchable)  # (Inspect)
        if (captcha := self.captcha) and self.session:
            said |= {"width": captcha.width, "height": captcha.height, "typing": captcha.typing}
            said["picture"] = self.session.looks
        return said


class Visit:
    """What goes on in a site's page that a job's browser is at (``Solving.visit``), for its tool:
    as a run's does (``Run``), as far as its browser goes by it."""

    def __init__(self, manager: JobManager, job: Job, ctx: RunContext, stop: asyncio.Event) -> None:
        self.manager, self.job, self.ctx = manager, job, ctx
        self.told_to_stop = stop
        self._telling: set[asyncio.Task[None]] = set()

    def show(self, stage: str | None, title: str | None = None) -> None:
        """Its card, as it is now (the job may have changed since)."""
        telling = asyncio.create_task(self._tell())
        self._telling.add(telling)
        telling.add_done_callback(self._telling.discard)

    async def _tell(self) -> None:
        with contextlib.suppress(JobError):  # (removed meanwhile)
            self.manager.publish(await self.manager.get_job(self.job.id))


class Solving:
    """Whose turn it is, and what's being solved."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.browser = Browser(self.settings.browser_dir, self._browser_changed)
        self.tools = {tool.id: tool for tool in manager.registry.all() if tool.needs_solving}
        for tool in self.tools.values():
            tool.browser = self.browser  # ty: ignore[missing-attribute]
        self._until: dict[Line, str] = {}  # when a host has the next one wait till
        # What's said of each job that waits (None: it waits as any other does)
        self._shown: dict[str, dict[str, Any] | None] = {}
        self._there: set[str] = set()  # jobs whose file was saved before
        self._solved: set[str] = set()  # those, and jobs with their link: they go on by themselves
        self._alone: set[str] = set()  # those that may start by themselves, their hosts' way
        self._again: list[str] = []  # when others of those are to be tried again
        self._asked: set[Line] = set()  # where one had a captcha all the same, not solved since
        self._told: list[str] = []  # by the user, to be solved: in line for a browser
        self._begun: set[str] = set()  # those whose runs have started for it
        self._going: dict[str, Going] = {}
        self._visits = 0  # browsers at sites that take a tool for a bot
        self._why: dict[str, str] = {}  # why a job's is to be solved again
        self._known: dict[str, tuple[Any, ...]] = {}  # what a job's place in line goes by
        self._due = asyncio.Event()
        self._turns = asyncio.Lock()  # the lines are gone through by one at a time
        self._keeping: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if not self.tools:
            return
        await asyncio.to_thread(KNOWN.look, self.settings.config_dir)
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            kept = json.loads(await self.store.get_setting(WAITS) or "{}")
            self._until = {
                (host, profile): until
                for host, profiles in kept.items()
                for profile, until in profiles.items()
                if isinstance(until, str) and until > now()
            }
        await self.browser.start()
        await self._look_for_files(await self.store.unfinished_of(self.tools))
        await self._line_up()
        self._keeping = asyncio.create_task(self._keep())

    async def stop(self) -> None:
        if self._keeping:
            self._keeping.cancel()
            await asyncio.gather(self._keeping, return_exceptions=True)
        await self.browser.stop()

    # --- whose turn it is -------------------------------------------------------------------------

    @property
    def room(self) -> int:
        """How many browsers downloads may have at once: a proxy profile's own takes one's place
        while it's open (``Browsing``), as one at a site does that takes a tool for a bot."""
        return self.browser.room - (self.manager.browsing.profile is not None) - self._visits

    def freed(self) -> None:
        """A browser's place is free again: another's turn, maybe."""
        self._due.set()

    def solved(self) -> tuple[list[str], list[str]]:
        """The tools whose jobs don't start by themselves, and those of them that do now (as the
        store's ``claim_next`` takes them): those with their link; and, while there's room for one
        browser more, those that need nobody."""
        claimed = sum(job_id in self.manager.active for job_id in self._alone)  # (not begun yet)
        room = self.room - len(self._begun) - len(self._told) - claimed
        return list(self.tools), [*self._solved, *(self._alone if room > 0 else ())]

    async def _look_for_files(self, jobs: Collection[Job]) -> None:
        """Those whose link's file was saved before: a run finds whether it's there still, and
        there's nothing to solve then (``Run._saved_before``)."""
        for job in jobs:
            key = await asyncio.to_thread(same_key, job.url)
            if not job.files and await self.store.saved(job.tool, key):
                self._there.add(job.id)

    def takes(self, job: Job) -> bool:
        return job.tool in self.tools

    async def added(self, jobs: Collection[Job]) -> None:
        """New jobs, shown with their places in line from the first."""
        if mine := [job for job in jobs if self.takes(job)]:
            await self._look_for_files(mine)
            await self._line_up()
            for job in mine:
                self.manager.publish(job)

    def published(self, job: Job) -> None:
        """A job's shown anew: the lines are looked at again if that changes them."""
        if job.tool not in self.tools and job.id not in self._known:
            return
        place = (job.tool, job.status, job.retry_at, job.proxy_id, job.created_at)
        if self._known.get(job.id) != place:
            self._known[job.id] = place
            self._due.set()

    def ended(self, job_id: str) -> None:
        """A job's run is over, and saved so: another's turn, maybe."""
        self._begun.discard(job_id)
        self._alone.discard(job_id)
        if (going := self._going.get(job_id)) and not going.visit:
            del self._going[job_id]
        if job_id in self._known:
            self._due.set()

    def removed(self, job_id: str) -> None:
        self._there.discard(job_id)
        self._why.pop(job_id, None)
        if self._known.pop(job_id, None):
            self._due.set()

    def held(self) -> None:
        """The queue's held: none of those told begins (``_look``)."""
        self._due.set()

    def _browser_changed(self) -> None:
        if self.browser.problem:  # (the user isn't left with those it can't open)
            self._told.clear()
        self._due.set()
        for tool in self.tools.values():  # (Settings')
            self.manager.bus.publish("browser", tool.status())

    async def _keep(self) -> None:
        """The lines as they are, whenever something changes them, or a wait is over: a host's, or a
        job's that's to be tried again."""
        while True:
            waits = [*self._until.values(), *self._again]
            ends = [datetime.fromisoformat(until).timestamp() for until in waits]
            soonest = min((max(0.0, end - time.time()) for end in ends), default=None)
            if any(said and said.get("why") == NO_PLUGIN for said in self._shown.values()):
                soonest = LOOK if soonest is None else min(soonest, LOOK)  # (one may be put there)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._due.wait(), soonest and soonest + 0.1)
            self._due.clear()
            try:
                await self._line_up()
            except Exception:
                log.exception("Failed to determine whose turn it is at the file hosts")
                await asyncio.sleep(1)

    async def _line_up(self) -> None:
        """The lines as they are now; and those told to be solved, begun as there's room."""
        async with self._turns:
            await self._look()
            await self._start_told()

    async def _look(self) -> None:
        """What each job that waits is told (shown on its card), and what's to become of it: those
        told to be solved are so for as long as it's their turn."""
        jobs = await self.store.unfinished_of(self.tools)
        if jobs:
            await asyncio.to_thread(KNOWN.look, self.settings.config_dir)
        ways = {proxy.id: cache_key(proxy) for proxy in await self.store.list_proxies()}
        ways[DIRECT_ID] = cache_key(None)
        folder = self.settings.jobs_dir

        def with_link(job: Job) -> bool:
            way = ways.get(job.proxy_id)  # (as it is now: a link's no good by another)
            return job.id in self._there or FileHost.has_link(folder / job.id, way)

        solved = await asyncio.to_thread(lambda: {job.id for job in jobs if with_link(job)})
        # (Nothing's waited for from here on: all of it is as it is now)
        before, self._solved, moment = self._solved, solved, now()
        self._until = {line: until for line, until in self._until.items() if until > now()}
        held = self.manager.dispatcher.paused or self.manager.stopping
        busy: set[Line] = set()
        waiting: list[tuple[Job, Host | None]] = []
        shown: dict[str, dict[str, Any] | None] = {}
        for job in jobs:
            host = KNOWN.of(job.url)
            if job.status == RUNNING or job.id in solved or job.id in self.manager.active:
                if job.id in solved:
                    shown[job.id] = None
                if host and not job.retry_at:
                    busy.add((host.id, job.proxy_id))
            else:
                waiting.append((job, host))
        places: dict[Line, int] = {}
        told, alone, again = set(), set(), []
        for job, host in waiting:
            if host is None:
                shown[job.id] = {"state": "off", "why": NO_PLUGIN}
                continue
            line = (host.id, job.proxy_id)
            by_itself = host.alone and line not in self._asked and not self.browser.problem
            if by_itself and job.retry_at and job.retry_at > moment:  # (the others go meanwhile)
                shown[job.id] = None
                again.append(job.retry_at)
                continue
            place = places[line] = places.get(line, 0) + 1
            said: dict[str, Any] | None = {"state": "line", "host": host.name, "place": place}
            if self.browser.problem:
                said |= {"state": "off", "why": short(self.browser.problem)}
            elif place == 1 and line not in busy:
                if until := self._until.get(line):
                    said |= {"state": "wait", "until": until}
                elif job.id in self._told and not held:
                    said["state"] = "told"
                    told.add(job.id)
                elif not by_itself:
                    said["state"] = "ready"
                    if why := self._why.get(job.id):
                        said["why"] = why
                else:
                    said = None
                    alone.add(job.id)
            shown[job.id] = said
        self._told = [job_id for job_id in self._told if job_id in told]
        self._alone = alone | {job_id for job_id in self._alone if job_id in self.manager.active}
        self._again = again
        last, self._shown = self._shown, shown
        if alone or self._solved - before:  # (or there may be room for one of them now)
            self.manager.dispatcher.wake()
        for job in jobs:
            changed = last.get(job.id, {}) != shown.get(job.id, {})
            if changed and job.status == QUEUED and job.id not in self.manager.active:
                with contextlib.suppress(JobError):  # (as it is by now: paused, say, or removed)
                    self.manager.publish(await self.manager.get_job(job.id))

    def shown(self, job: Job) -> dict[str, Any] | None:
        """What a job's card says of its captcha; None once there's nothing to say: its file
        comes, or it isn't in line."""
        if (going := self._going.get(job.id)) and going.visit:
            return {"host": going.host.name, **going.shown()}
        if job.tool not in self.tools or job.id in self._solved:
            return None
        if job.status == RUNNING and (going := self._going.get(job.id)):
            return {"host": going.host.name, **going.shown()}
        name = self.tools[job.tool].site(job.url)
        if job.status == RUNNING:
            opening = job.id in self._begun
            return {"state": "going", "host": name, "phase": "opening"} if opening else None
        if job.status == QUEUED:  # (just back in line: its place there is known in a moment)
            return self._shown.get(job.id, {"state": "line", "host": name, "place": None})
        return None

    # --- a host's wait ----------------------------------------------------------------------------

    async def _note_wait(self, host: Host, profile: str, seconds: float) -> str:
        until = self._until[host.id, profile] = now(seconds)
        await self._save_waits()
        return until

    async def _save_waits(self) -> None:
        kept: dict[str, dict[str, str]] = {}
        for (host, profile), until in self._until.items():
            kept.setdefault(host, {})[profile] = until
        await self.store.set_setting(WAITS, json.dumps(kept))
        self._due.set()

    async def forget_wait(self, job: Job) -> None:
        """A job is to go next: its host isn't waited for any longer (its address changed, say; if
        it hasn't, the host says so again)."""
        host = KNOWN.of(job.url) if job.tool in self.tools else None
        if host and self._until.pop((host.id, job.proxy_id), None):
            await self._save_waits()

    async def forget_profile(self, profile: str) -> None:
        """A profile leads elsewhere now, or is gone: no host has known it there."""
        self._asked = {line for line in self._asked if line[1] != profile}
        self._until = {line: until for line, until in self._until.items() if line[1] != profile}
        await self._save_waits()

    # --- what the user does -----------------------------------------------------------------------

    async def solve(self, ids: Sequence[str]) -> list[str]:
        """Open a browser for each of these jobs whose turn it is, as many at once as there's room
        for, the others after them; and come to those that have one (they started by themselves, or
        somebody was here before). Those it's for."""
        visits = [i for i in ids if (going := self._going.get(i)) and going.visit]
        for job_id in visits:
            self._come_to(job_id)
        if not (ids := [i for i in ids if i not in visits]):
            return visits
        self._can_solve()
        async with self._turns:
            await self._look()
            self._can_solve()  # (still)
            ids = list(dict.fromkeys(ids))
            ready = [i for i in ids if (self._shown.get(i) or {}).get("state") == "ready"]
            there = {*self._told, *self._begun} & {*ids}
            for job_id in there & {*self._going}:
                self._come_to(job_id)
            for job_id in ready:
                self._why.pop(job_id, None)
            self._told += ready
            there |= await self._start_told()
            await self._look()
            if not (there := there | {*self._told} & {*ids}):
                self._can_solve()
                raise JobError("No captcha to solve for this download now")
        return visits + [i for i in ids if i in there]

    def _can_solve(self) -> None:
        """Whether any can be solved now, or a JobError that says why not."""
        if self.browser.problem:
            raise JobError(self.browser.problem, 503)
        if self.manager.dispatcher.paused:
            raise JobError("The queue is paused: resume it first")

    def _come_to(self, job_id: str) -> Going:
        """The user's at a job's browser: it stays open for them."""
        going = self._going[job_id]
        if going.alone:
            going.take()
            self._tell(job_id)
        return going

    def _tell(self, job_id: str) -> None:
        """A job whose browser is open, shown as it is now."""
        if going := self._going.get(job_id):
            going.tell()

    async def _start_told(self) -> set[str]:
        """Those told to be solved, begun as there's room for their browsers (just looked at):
        which have been."""
        begun = set()
        while self._told and len(self._begun) < self.room:
            job_id = self._told.pop(0)
            self._begun.add(job_id)
            started = False
            try:
                started = await self.manager.dispatcher.start_now(job_id)
            finally:
                if started:
                    begun.add(job_id)
                else:  # (paused meanwhile, say)
                    self._begun.discard(job_id)
                    self._due.set()
        return begun

    async def close(self, ids: Collection[str]) -> None:
        """Enough of these jobs' captchas: their browsers go, before anything's sent, and it's
        their turn again. One that's answered goes on (a cancel stops it, as any other). (After
        what's under way: one that's being told only now, ``solve``, is closed too.)"""
        async with self._turns:
            self._told = [job_id for job_id in self._told if job_id not in ids]
            for job_id in ids:
                if going := self._going.get(job_id):
                    if not going.solved:
                        going.take()
                        going.stop.set()
                else:  # (its run has only just started)
                    self._begun.discard(job_id)
        self._due.set()

    def screen(self, job_id: str) -> Session:
        """A job's browser, for a page to watch its screen: while it's open, if it can be."""
        going = self._going.get(job_id)
        if not going or not going.session or going.session.ended.is_set():
            raise JobError("The browser is not open")
        if not going.session.watchable:
            raise JobError("dl-ui's browser cannot show its screen: update its image")
        return going.session

    def picture(self, job_id: str) -> Captcha:
        """A job's captcha, as it looks now."""
        if (going := self._going.get(job_id)) and (captcha := going.captcha):
            return captcha
        raise JobError("No captcha to show now", 404)

    async def touch(self, job_id: str, points: Sequence[Sequence[float]]) -> None:
        """The user's finger on its picture: where it was, whether it was down, and the
        milliseconds since the point before, as they came (``[x, y, down, ms]``)."""
        self.picture(job_id)
        going = self._come_to(job_id)
        async with going.hand:
            for x, y, down, ms in points[:MOST_POINTS]:
                await asyncio.sleep(min(max(ms / 1000, 0), PAUSE))
                if going.session:
                    going.session.point(x, y, bool(down))

    async def write(self, job_id: str, text: str) -> None:
        """What they typed for it, in the field they tapped."""
        if not self.picture(job_id).typing:
            raise JobError("This captcha has no text field")
        going = self._come_to(job_id)
        async with going.hand:
            if going.session:
                going.session.write(text)

    async def hand(self, job_id: str, did: Sequence[tuple[Any, ...]]) -> None:
        """The user's hand on a stuck browser's screen (Take over), as it came (``played``). Its
        wait for them starts over."""
        going = self._going.get(job_id)
        if not going or not going.session or not going.held():
            raise JobError("The browser is not waiting for you", 409)
        alone = going.alone
        going.take()
        going.at("stuck", going.holds)
        moved = (going.until or 0) - going.told >= 1  # (its card's time: once a second, at most)
        if alone or moved:
            going.told = going.until or 0
            self._tell(job_id)
        async with going.hand:
            await played(did, lambda: going.session)

    # --- a site that takes a tool for a bot -------------------------------------------------------

    def cant_visit(self) -> str | None:
        """Why no browser can go to one; None if one can."""
        if self.browser.problem:
            return self.browser.problem
        if not (self.browser.hello or {}).get("visit"):
            return "dl-ui's browser does not support this: update its image"
        return None

    async def visit(
        self, job: Job, ctx: RunContext, at: str, stop: asyncio.Event | None = None
    ) -> dict[str, Any]:
        """A page of a site's that turned a job's tool down, opened in a browser of its own, through
        its profile, till the site lets that in: by itself, or once the user has solved its captcha
        on the job's card (one that comes waits for them for a while; so does a browser it finds no
        way in with, for them to take over). With the ``cookies`` it was let in with
        (``how`` "in"); else how it ended."""
        while self.room - len(self._begun) - len(self._told) < 1:  # (there's a place in a while)
            if stop and stop.is_set():
                return {"how": "stopped"}
            await asyncio.sleep(0.5)
        visit = Visit(self.manager, job, ctx, stop or asyncio.Event())
        host = Host("", job.site or urlsplit(at).hostname or "Its site", _NO_LINK, 0.0, True, {})
        self._visits += 1
        try:
            with self._logged(visit, host, alone=True, at=at) as going:
                ended = await self._browse(visit, going)
                how = ended.get("how")
                if how == "in":
                    ended = {"how": "in", "cookies": cookies(ended.get("cookies"))}
                    names = ", ".join(sorted({c["name"] for c in ended["cookies"]})) or "none"
                    going.say(f"admitted (cookies: {names})")
                elif how == "stopped" and going.alone and not visit.told_to_stop.is_set():
                    going.say("nobody solved the captcha")
                else:
                    going.say(words(ended.get("why")) or str(how))
                return ended
        except OSError as exc:
            log.warning("Job %s: could not open a browser: %s", job.id, exc)
            return {"how": "failed", "why": f"could not open a browser ({exc.strerror or exc})"}
        finally:
            self._visits -= 1
            self._going.pop(job.id, None)
            self._due.set()
            visit.show(None)

    # --- a run's browser --------------------------------------------------------------------------

    async def lead(self, run: Run) -> Outcome | None:
        """The first half of a run: its host's pages gone through by a browser of its own, up to
        the request for the file, which is kept for the second half (``FileHost.keep_link``). None
        once it has that (from before, maybe); else how the run ends."""
        job = run.job
        assert run.ctx
        if await asyncio.to_thread(FileHost.kept_link, run.ctx):
            return None
        await asyncio.to_thread(FileHost.drop_link, run.ctx.job_dir)  # (another profile's, if any)
        self._there.discard(job.id)  # (its file from before isn't there now)
        self._solved.discard(job.id)
        self._alone.discard(job.id)
        self._why.pop(job.id, None)
        host = KNOWN.of(job.url)
        if alone := job.id not in self._begun:
            if not self._may_go_alone(host, job.proxy_id):  # (its link is gone, say)
                return AGAIN
            self._begun.add(job.id)
        if host is None:
            return Outcome(ok=False, error=NO_PLUGIN, permanent=True)
        try:
            with self._logged(run, host, alone) as going:
                ended = await self._browse(run, going)
                going.at("sent")  # (over, but for what's to become of it)
                outcome, why = await self._became(run, going, ended)
                if why:
                    going.say(why)
        except OSError as exc:
            log.warning("Job %s: could not open its browser: %s", job.id, exc)
            outcome = self._failed(f"could not open a browser ({exc.strerror or exc})")
        self._begun.discard(job.id)  # (there's room for another's)
        self._due.set()
        run.show(None)
        return outcome

    def _may_go_alone(self, host: Host | None, profile: str) -> bool:
        """Whether a download of a host's may begin with nobody there for it, now."""
        return (
            host is not None
            and host.alone
            and not {(host.id, profile)} & {*self._asked, *self._until}
            and len(self._begun) < self.room
        )

    @contextlib.contextmanager
    def _logged(
        self, run: Run | Visit, host: Host, alone: bool, at: str | None = None
    ) -> Iterator[Going]:
        """What a job's browser does, in its log, as a run of a tool is. ``at``: the page it's to
        be let in to (a visit's)."""
        assert run.ctx
        via = run.ctx.proxy.name if run.ctx.proxy else "Direct"
        log_path = self.settings.logs_dir / f"{run.job.id}.log"
        with log_path.open("a", encoding="utf-8", buffering=1) as out:  # (each line as it comes)
            what = "Host pages (automatic)" if alone else "Solving the captcha"
            if at:
                what = f"dl-ui's browser at {redact(at)}"
            out.write(f"\n=== {what} · {now()} · {host.name} · Via {via}\n")
            going = self._going[run.job.id] = Going(host, out, alone=alone, solved=alone)
            going.visit, going.link = at is not None, at or run.job.url
            going.holds = ALONE if at else FileHost.waits(run.job.options)
            going.tell = lambda: self._shown_now(run)
            try:
                yield going
            except BaseException as exc:
                why = str(exc) or type(exc).__name__
                out.write(f"=== Ended · {now()} · {redact(why)}\n")
                raise
            else:
                out.write(f"=== Exit code 0 · {now()}\n")
            finally:
                going.stay()

    def _shown_now(self, run: Run | Visit) -> None:
        if isinstance(run, Visit):
            run.show(None)
        else:
            self.manager.publish(run.job)

    async def _browse(self, run: Run | Visit, going: Going) -> dict[str, Any]:
        """A browser opened for its link, till it says how it ended (or it's told to stop)."""
        ctx = run.ctx
        assert ctx
        self._show(run, going, "opening")
        told = [asyncio.create_task(e.wait()) for e in (going.stop, run.told_to_stop)]
        try:
            return await self._through(run, going, told)
        finally:
            for task in told:
                task.cancel()

    async def _through(
        self, run: Run | Visit, going: Going, told: list[asyncio.Task[bool]]
    ) -> dict[str, Any]:
        """Its host's pages, gone through, till that's over or one of ``told`` is."""
        ctx = run.ctx
        assert ctx
        url, env = ctx.proxy and ctx.proxy.url, dict(os.environ)
        looking = asyncio.create_task(check_proxy(url, self.settings.proxy_test_url, env))
        try:
            await asyncio.wait([looking, *told], return_when=asyncio.FIRST_COMPLETED)
        finally:
            looking.cancel()  # (nothing, once it's done)
        if any(task.done() for task in told):
            return {"how": "stopped"}
        exit_ = looking.result()
        known = [exit_.get("ip"), exit_.get("timezone")]
        going.say(f"from {', '.join(filter(None, known)) or 'an unknown address'}")
        name = new_name()
        what = f"job {run.job.id}'s browser"

        def heard(said: dict[str, str]) -> None:
            said = {key: words(text) or "?" for key, text in said.items()}
            if host := said.get("host"):
                going.say(f"-> {host}")
            elif host := said.get("failed"):
                going.say(f"-> {host}: {said.get('why')}")
            elif host := said.get("own"):
                going.say(f"-> {host}: Firefox's own service, blocked")

        relay = self.settings.browser_dir / f"{name}.sock"
        order = {
            "relay": relay.name,
            "link": going.link,
            **({"visit": True} if going.visit else {"recipe": going.host.recipe}),
            "exit": {k: exit_.get(v) for k, v in (("address", "ip"), ("timezone", "timezone"))}
            | {"trip": exit_.get("trip")},
            "hold": going.holds > 0,  # (stuck, it waits: Take over)
        }
        async with (
            way_out(relay, ctx.proxy, ctx.reach, heard, what) as way,
            self.browser.open(name, **order) as session,
        ):
            going.session = session
            going.tell()  # (it can be watched now: Inspect)
            try:
                while True:
                    said = asyncio.create_task(session.next())
                    try:
                        await asyncio.wait(
                            [said, *told, way],
                            timeout=going.held(),  # (stuck: till it's waited for the user)
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not said.done():
                            said.cancel()
                    if said.done() and not said.cancelled():
                        message = said.result()
                        if message.get("say") == "ended":
                            return message
                        self._follow(run, going, message)
                    elif way.done():
                        return {"how": "failed", "why": "the relay ended"}
                    elif any(task.done() for task in told):
                        return {"how": "stopped"}
                    elif going.stuck is not None and going.held() == 0:
                        going.say("nobody took over in time")
                        kept = ("why", "page", "picture", "html")
                        return {"how": "failed", **{key: going.stuck.get(key) for key in kept}}
            finally:
                going.session = None
                going.tell()

    def _follow(self, run: Run | Visit, going: Going, said: dict[str, Any]) -> None:
        """What the browser says as it goes."""
        what = said.get("say")
        if what == "opened":
            firefox = (self.browser.hello or {}).get("firefox")
            going.say(f"opened in Firefox {firefox}")
        elif what == "title" and not going.visit and not run.job.title:
            # (for now: its page may have it cut short)
            run.show(run.state.stats.get("stage"), words(said.get("text"), 300))
        elif what == "pressed":
            going.steps.append(step := words(said.get("step"), 100) or "?")
            going.say(f"clicked: {step}")
        elif what == "wait" and (seconds := number(said.get("seconds"))):
            going.solved = going.solved or said.get("alone") is True
            going.say(f"the host requires a {seconds:.0f} s wait")
            self._show(run, going, "countdown", seconds)
        elif what == "captcha":
            captcha, asking = going.captcha, going.phase == "captcha"
            going.solved = not captcha and (asking or going.solved)
            going.ask(captcha is not None)
            if not going.visit:
                line = (going.host.id, run.job.proxy_id)
                (self._asked.add if captcha else self._asked.discard)(line)
            if captcha and not asking:
                size = f"{captcha.width}×{captcha.height}"
                going.say(f"captcha to solve ({size})")
                left = captcha.until and captcha.until - time.time()
                self._show(run, going, "captcha", left)
            elif captcha:
                going.tell()
            elif asking:
                going.say("captcha solved or gone")
                self._show(run, going, "sent")
        elif what == "stuck":  # (its recipe is: the user's to take it over, if they come)
            going.stuck = said
            going.stay()
            waits = (
                f"; waiting {going.holds / 60:.0f} min for you to take over" if going.holds else ""
            )
            going.say(f"stuck: {words(said.get('why')) or '?'}{waits}")
            self._show(run, going, "stuck", going.holds)
        elif what == "fields" and going.session:
            going.session.type_at(boxes(said.get("boxes")))

    @staticmethod
    def _show(run: Run | Visit, going: Going, phase: str, seconds: float | None = None) -> None:
        stages = {
            "opening": "Opening page",
            "countdown": "Countdown",
            "captcha": "Captcha needed",
            "sent": "Waiting for site",
            "stuck": "Recipe failed",
        }
        going.at(phase, seconds)
        run.show(stages[phase])

    async def _became(
        self, run: Run, going: Going, ended: dict[str, Any]
    ) -> tuple[Outcome | None, str | None]:
        """What's to become of a run, by how its browser ended; and what its log says of it."""
        host, profile, how = going.host, run.job.proxy_id, ended.get("how")
        ctx, tool = run.ctx, run.tool
        assert ctx and tool
        if run.told_to_stop.is_set():  # (how it ends is the run's to say)
            return Outcome(ok=False, again=True), "Stopped by dl-ui"
        if how == "link" or (how == "limit" and not going.asking):
            self._asked.discard((host.id, profile))  # (it goes on without the user again)
        if how == "link":
            if (found := link(ended.get("link"))) is None:
                return self._failed("the browser handed over what isn't a link to a file"), None
            curl = (self.browser.hello or {}).get("curl") or {"impersonate": "", "curves": ""}
            await asyncio.to_thread(FileHost.keep_link, ctx, found, curl)
            self._solved.add(run.job.id)
            run.state.stats.pop("page", None)
            asked = " (already requested)" if found["asked"] else ""
            if host.between:
                await self._note_wait(host, profile, host.between)
            return None, f"the link leads to {re.sub(r'[?#].*', '…', found['url'])}{asked}"
        text = words(ended.get("text"))
        if how == "limit":
            seconds = number(ended.get("seconds")) or UNTOLD
            until = await self._note_wait(host, profile, seconds)
            return AGAIN, f"not available now: “{text}” (until {until})"
        if how in ("gone", "refused"):
            error = f"{host.name}: {text or how}"
            return Outcome(ok=False, error=error, permanent=True), error
        if how == "late":  # (nobody's there: no more of them are asked for)
            if not going.alone:
                self._told.clear()
            self._why[run.job.id] = "the captcha was not answered in time"
            return AGAIN, "not answered in time: nothing was sent"
        if how == "stopped":
            nobody = "nobody was there to solve it: " if going.alone else ""
            return AGAIN, f"{nobody}closed, nothing was sent"
        if how == "lost":
            gone = "dl-ui's browser disconnected"
            if going.alone:  # (tried again, as others are)
                return Outcome(ok=False, error=gone), gone
            self._why[run.job.id] = gone
            return AGAIN, gone
        why = words(ended.get("why")) or "the browser failed without an error message"
        if kept := await asyncio.to_thread(self._keep_page, run.job, going, ended, why):
            run.state.update(page=True)
        return self._failed(why), "the last page was saved" if kept else None

    @staticmethod
    def _failed(why: str) -> Outcome:
        return Outcome(ok=False, error=f"Host page: {why}", permanent=True)

    def _keep_page(self, job: Job, going: Going, ended: dict[str, Any], why: str) -> bool:
        """The page the browser gave up on, in the job's folder. Whether there was one."""
        folder = self.settings.jobs_dir / job.id
        for name in PAGE.values():
            safefs.unlink(folder / name, folder)
        page = ended.get("page") if isinstance(ended.get("page"), dict) else {}
        source, picture = ended.get("html"), ended.get("picture")
        if not (source or picture or page):
            return False
        said = {
            "why": why,
            "link": job.url,
            "address": words(page.get("address"), 4000),
            "title": words(page.get("title")),
            "status": number(page.get("status")),
            "steps": going.steps,
            "host": going.host.id,
            "recipe": going.host.recipe,
            "firefox": (self.browser.hello or {}).get("firefox"),
            "at": now(),
        }
        safefs.write(folder / PAGE["said"], folder, json.dumps(said, indent=2, ensure_ascii=False))
        if isinstance(source, str):
            safefs.write(folder / PAGE["source"], folder, source.encode("utf-8", "replace"))
        with contextlib.suppress(ValueError, TypeError):
            if (data := base64.b64decode(picture)).startswith(b"\x89PNG"):
                safefs.write(folder / PAGE["picture"], folder, data)
        return True


async def played(did: Sequence[tuple[Any, ...]], browser: Callable[[], Session | None]) -> None:
    """The user's hand on a browser's screen, as it came: their mouse, as a finger's way is for a
    captcha (``("mouse", x, y, down, ms)``), its wheel (``("wheel", x, y, down, right)``), a key
    (``("key", name, ctrl, shift)``) and what they typed (``("text", text)``), each to the browser
    there is then (``browser``: none, once it's gone)."""
    for kind, *what in did[:MOST_POINTS]:
        if (session := browser()) is None:  # (it's gone meanwhile)
            return
        if kind == "mouse":
            x, y, down, ms = what
            await asyncio.sleep(min(max(ms / 1000, 0), PAUSE))
            session.mouse(x, y, bool(down))
        elif kind == "wheel":
            session.wheel(*what)
        elif kind == "key":
            session.key(*what)
        elif kind == "text":
            session.typed_in(*what)
