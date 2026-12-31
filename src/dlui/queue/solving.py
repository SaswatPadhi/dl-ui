"""Downloads that begin with a captcha (file hosts': ``Downloader.needs_solving``): whose turn it is
at each host, through each proxy profile, and the browser each is solved in, by the user.

Most hosts let an address have one free download at a time (or as many as its plugin says,
``parallel``), and want a wait between two. So the first in line for a host through a profile is
ready once no more of theirs run than that, and the wait is over; its card says so, and nothing's
asked of the host till the user says to solve it (some turn against an address that lets captchas
go unanswered). Then its run starts, whatever else runs: a browser gets as far as the request for
the file (``lead``), and the run goes on to download it.

A host may mostly ask for nothing that's seen (its plugin's ``alone``): its downloads start by
themselves then, in the queue's order, as any other's. A captcha that comes all the same waits for
the user for a while; and one left unanswered has the next wait for them too, till one's solved.

A host without a plugin has its downloads done by hand: none is in line there, and nothing's opened
till the user takes one over. Every run's recorded: a plugin's learned from what the user did
(``queue.learned``), where there was none, or it got stuck and they took over.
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
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, TextIO
from urllib.parse import urlsplit

from dlui import safefs
from dlui.domains import domain_of
from dlui.downloaders import Outcome
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.matchers import same_key
from dlui.errors import JobError
from dlui.filehosts.browser import (
    Browser,
    Captcha,
    Found,
    Session,
    boxes,
    link,
    new_name,
    number,
    words,
)
from dlui.filehosts.hosts import KNOWN, Host
from dlui.filehosts.learning import MEANINGS, Step, meaning
from dlui.filehosts.recording import Ad, Page, Recording
from dlui.filehosts.relay import way_out
from dlui.proxies import DIRECT_ID, cache_key, check_proxy, redact
from dlui.reasons import short
from dlui.store import QUEUED, RUNNING, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager
    from dlui.queue.runs import Run

log = logging.getLogger(__name__)

WAITS = "host_waits"  # the setting they're kept in
ALONE = 180.0  # seconds a captcha waits for the user, where its download started by itself
LOOK = 30.0  # seconds between two looks for the plugin a download lacks
MOST_POINTS = 400  # of a finger's way, at once
PAUSE = 0.25  # seconds between two of them, at most
MOST_WAITING = 5000  # most inputs that may wait to be played on a browser's screen
BY_HAND = 300.0  # seconds a browser without a plugin waits for the user, where "stuck" is Off
NO_PLUGIN = "No plugin for this host"
# How a plugin gets stuck, as its browser says (extension/page.js)
UNMATCHED = "no plugin step matched this page"
COVERED = re.compile("(.+): another element covers it")
READY = ("ready", "take")  # a job's states that a browser can be opened in (``solve``)
AGAIN = Outcome(ok=False, again=True)  # back in line, for its turn again: no failed try
# In a job's folder: the page a browser gave up on, for its plugin to be mended by
PAGE = {"said": "page.json", "source": "page.html", "picture": "page.png"}

Line = tuple[str, str]  # a host's, through a profile


@dataclass(eq=False)
class Going:
    """A job's browser, from when it's told to open till it's gone."""

    host: Host
    out: TextIO  # its job's log
    phase: str = "opening"  # then "countdown", "captcha" and "sent", as its host's pages go; or
    # "stuck": its plugin is, or there's none, and it waits for the user to take it over
    until: float | None = None  # when the countdown ends, it's too late to answer, or it closes
    lasts: float | None = None  # how long that is in all
    session: Session | None = None
    alone: bool = False  # nobody's there for it: it started by itself, or they've left it
    solved: bool = False  # its captcha's answered (or none's asked): the user isn't needed, for now
    asking: bool = False  # a captcha of its is there
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # the user's had enough
    leaving: asyncio.TimerHandle | None = None  # as nobody's there for its captcha
    leaves: float = 0.0  # and when it closes then (time.time())
    hand: asyncio.Lock = field(default_factory=asyncio.Lock)  # one touch after another
    hands: Hands | None = None  # plays the user's input on its screen (Take over)
    steps: list[str] = field(default_factory=list)  # of its plugin, done
    clicks: tuple[int, str] = (0, "")  # how many buttons it has gone to, and what the last says
    stuck: dict[str, Any] | None = None  # its browser's word of it: how it failed, but for the user
    holds: float = 0.0  # seconds it waits for them then, from when they've left it
    takers: int = 0  # windows that have it taken over: it doesn't close while one does
    told: float = 0.0  # when that wait ends, as its card was told last
    recording: Recording | None = None  # what's done in it
    popups: dict[str, tuple[str, int]] = field(default_factory=dict)  # those closed, by their
    # domains: the last one's link, and how many
    said: list[Step] = field(default_factory=list)  # what they said that its pages mean
    selected: Found | None = None  # what they pointed at last, on its page
    address: str | None = None  # its exit's

    def held(self) -> float | None:
        """Seconds it waits for the user still, while it's stuck (0: no longer); else None."""
        if self.stuck is None:
            return None
        return self.holds if self.takers else max(0.0, (self.until or 0) - time.time())

    def wait(self) -> None:
        """Stuck, its wait for the user starts over, from when no window has it taken over."""
        self.at("stuck", None if self.takers else self.holds)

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
            self.leaves = time.time() + ALONE

    def stay(self) -> None:
        if self.leaving:
            self.leaving.cancel()
            self.leaving = None

    def take(self) -> None:
        """The user has come to it."""
        self.alone = False
        self.stay()

    def leave(self) -> None:
        """The user has left it: its plugin goes on, and a captcha waits as it would for one that
        started by itself."""
        self.alone = True
        self.ask(self.asking)

    @property
    def captcha(self) -> Captcha | None:
        return self.session.captcha if self.session else None

    def shown(self) -> dict[str, Any]:
        """What the page draws of it. (Seconds, not times: its clock may be another.)"""
        until = min(filter(None, (self.until, self.leaving and self.leaves)), default=None)
        left = None if until is None else round(max(0, until - time.time()), 1)
        said = {"state": "going", "phase": self.phase, "left": left, "of": self.lasts}
        said |= {"solved": self.solved, "alone": self.alone, "clicks": self.clicks}
        said["watch"] = bool(self.session and not self.session.ended.is_set())  # (Inspect)
        if self.host.plugin is None:
            said["by_hand"] = True
        if self.stuck is not None:
            said["popups"] = [[site, times] for site, (_, times) in self.popups.items()]
            said["lacks"] = self._lacks()
        if (captcha := self.captcha) and self.session:
            said |= {"width": captcha.width, "height": captcha.height, "typing": captcha.typing}
            said["picture"] = self.session.looks
        return said

    def _lacks(self) -> str | None:
        """What its plugin is stuck for, in words for the user: a button that's under something; or
        those that it hasn't pressed, none of which is there (which is next can't be told). None if
        there's no plugin, or it's something else."""
        why = str(self.stuck.get("why")) if self.stuck and self.host.plugin else ""
        steps = (self.host.plugin or {}).get("steps") or []
        named = {step.get("name") or "press": step for step in steps if step.get("press")}
        if covered := COVERED.fullmatch(why):
            return f"Button covered: {_called(named.get(covered[1]) or {'name': covered[1]})}"
        if why != UNMATCHED:
            return None
        # (a learned plugin's go from the last to the first)
        left = [_called(step) for name, step in reversed(named.items()) if name not in self.steps]
        if not left:
            return "Download link not found"
        return f"Button{'s' if len(left) > 1 else ''} not found: {', '.join(left)}"


def _called(step: dict[str, Any]) -> str:
    """What a plugin's button is called: what it says, if that's by plain words; else its name."""
    says = (step.get("says") or "").removeprefix("^")
    if not says or re.search(r"[\\^$.|?*+()\[\]{}]", re.sub(r"\\\W", "", says)):
        says = step.get("name") or step["press"]
    says = re.sub(r"\\(\W)", r"\1", says)
    return f"“{says[0].upper()}{says[1:]}”"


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
        self._there: set[str] = set()  # jobs with nothing to solve (``_look_for_files``)
        self._solved: set[str] = set()  # those, and jobs with their link: they go on by themselves
        self._alone: set[str] = set()  # those that may start by themselves, their hosts' way
        self._again: list[str] = []  # when others of those are to be tried again
        self._asked: set[Line] = set()  # where one had a captcha all the same, not solved since
        self._told: list[str] = []  # by the user, to be solved: in line for a browser
        self._begun: set[str] = set()  # those whose runs have started for it
        self._going: dict[str, Going] = {}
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
        while it's open (``Browsing``)."""
        return self.browser.room - (self.manager.browsing.profile is not None)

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
        there's nothing to solve then (``Run._saved_before``). Nor is there for those whose link
        another job has (``JobManager.taken``): their runs fail at once."""
        for job in jobs:
            key = await asyncio.to_thread(same_key, job.url)
            saved = not job.files and await self.store.saved(job.tool, key)
            if saved or await self.manager.taken(job):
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
        self._going.pop(job_id, None)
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

    def look_again(self) -> None:
        """A plugin's there now, or another: the lines go by it at once."""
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
            if any(said and said.get("by_hand") for said in self._shown.values()):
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
        busy: Counter[Line] = Counter()
        waiting: list[tuple[Job, Host | None]] = []
        shown: dict[str, dict[str, Any] | None] = {}
        for job in jobs:
            host = KNOWN.of(job.url)
            if job.status == RUNNING or job.id in solved or job.id in self.manager.active:
                if job.id in solved:
                    shown[job.id] = None
                if host and not job.retry_at:
                    busy[host.id, job.proxy_id] += 1
            else:
                waiting.append((job, host))
        places: dict[Line, int] = {}
        told, alone, again = set(), set(), []
        for job, host in waiting:
            if host is None:
                shown[job.id] = said = self._without_plugin(job, held)
                if said["state"] == "told":
                    told.add(job.id)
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
            elif busy[line] + place > host.parallel:
                said["limit"] = host.parallel
            else:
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

    def _without_plugin(self, job: Job, held: bool) -> dict[str, Any]:
        """What's said of a job that waits, whose host has no plugin: that the user can take it
        over (``take``), but for how long its host is to be left alone, as they said it says."""
        host = Host.unknown(job.url)
        said = {"state": "take", "host": host.name, "by_hand": True}
        if self.browser.problem:
            return said | {"state": "off", "why": NO_PLUGIN}
        if until := self._until.get((host.id, job.proxy_id)):
            return said | {"state": "wait", "until": until}
        if job.id in self._told and not held:
            return said | {"state": "told"}
        return said | ({"why": why} if (why := self._why.get(job.id)) else {})

    def shown(self, job: Job) -> dict[str, Any] | None:
        """What a job's card says of its captcha; None once there's nothing to say: its file
        comes, or it isn't in line."""
        if job.tool not in self.tools or job.id in self._solved:
            return None
        if job.status == RUNNING and (going := self._going.get(job.id)):
            return {"host": going.host.name, **going.shown()}
        host = KNOWN.of(job.url) or Host.unknown(job.url)
        said = {
            "host": host.name,
            **({"limit": host.parallel} if host.plugin else {"by_hand": True}),
        }
        if job.status == RUNNING:
            opening = job.id in self._begun
            return {"state": "going", **said, "phase": "opening"} if opening else None
        if job.status == QUEUED:  # (just back in line: its place there is known in a moment)
            state = "line" if host.plugin else "take"
            return self._shown.get(job.id, {"state": state, **said, "place": None})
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
        if job.tool not in self.tools:
            return
        host = KNOWN.of(job.url) or Host.unknown(job.url)
        if self._until.pop((host.id, job.proxy_id), None):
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
        self._can_solve()
        async with self._turns:
            await self._look()
            self._can_solve()  # (still)
            ids = list(dict.fromkeys(ids))
            ready = [i for i in ids if (self._shown.get(i) or {}).get("state") in READY]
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
        return [i for i in ids if i in there]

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
            if job := self.manager.active.get(job_id):
                self.manager.publish(job.job)
        return going

    async def _start_told(self) -> set[str]:
        """Those told to be solved, begun as there's room for their browsers (just looked at):
        which have been. Where there's none, that of the captcha left first is closed for it."""
        begun = set()
        left = [going for going in self._going.values() if going.leaving]
        if self._told and left and len(self._begun) >= self.room:
            min(left, key=lambda going: going.leaves).stop.set()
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

    async def leave(self, ids: Collection[str]) -> None:
        """The user has closed the window of these jobs' captchas: those not begun wait till it's
        opened again; a browser that's open stays so for a while (``ALONE``), for them to come back
        to. (After what's under way: one that's being told only now, ``solve``, is left too.)"""
        async with self._turns:
            self._told = [job_id for job_id in self._told if job_id not in ids]
            for job_id in ids:
                if going := self._going.get(job_id):
                    if not going.session and not going.solved:
                        going.stop.set()
                    elif going.stuck is None and not going.takers:
                        going.leave()
                        self._told_wait(job_id, going)
                else:  # (its run has only just started)
                    self._begun.discard(job_id)
        self._due.set()

    def screen(self, job_id: str) -> Session:
        """A job's browser, for a page to watch its screen: while it's open."""
        going = self._going.get(job_id)
        if not going or not going.session or going.session.ended.is_set():
            raise JobError("The browser is not open")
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
        """The user's input on a browser's screen, played after what they did before it
        (``Hands``): a stuck one's (Take over), whose wait for them starts over; or while it asks
        for a captcha, after which its plugin goes on."""
        there = self._going.get(job_id)
        if there and there.captcha and there.stuck is None:
            going = self._come_to(job_id)
        else:
            going = self._theirs(job_id)
            if going.recording:
                going.recording.hand(did)
            alone = going.alone
            going.take()
            going.wait()
            moved = (going.until or 0) - going.told >= 1  # (its card's: once a second, at most)
            if alone or moved:
                self._told_wait(job_id, going)
        if going.hands is None:
            going.hands = Hands(lambda: going.session, f"Job {job_id}")
        going.hands.add(did)

    @contextlib.contextmanager
    def taken(self, job_id: str) -> Iterator[None]:
        """While a window shows a job's browser (Inspect, Take over): it stays open for as long as
        that is, even with nothing done in it (during a host's countdown, say); then its wait for
        the user starts over."""
        if not (going := self._going.get(job_id)):
            yield
            return
        going.takers += 1
        try:
            self._looked_at(job_id, going)
            yield
        finally:
            going.takers -= 1
            self._looked_at(job_id, going)

    def _looked_at(self, job_id: str, going: Going) -> None:
        """A window shows a job's browser now, or no longer."""
        if going.stuck is not None:
            going.wait()
        elif going.takers:
            going.take()
        else:
            going.leave()
        self._told_wait(job_id, going)

    def _told_wait(self, job_id: str, going: Going) -> None:
        going.told = going.until or 0
        if job := self.manager.active.get(job_id):
            self.manager.publish(job.job)

    def _theirs(self, job_id: str) -> Going:
        """A job's browser that waits for the user to take it over; a JobError if it doesn't."""
        going = self._going.get(job_id)
        if not going or not going.session or not going.held():
            raise JobError("The browser is not waiting for you", 409)
        return going

    def popup(self, job_id: str, site: str) -> None:
        """A site's pop-up that was closed in it, opened after all: the last one of its."""
        going = self._theirs(job_id)
        if site not in going.popups or not going.session:
            raise JobError("Pop-up not found", 404)
        going.session.open(going.popups[site][0])

    async def select(self, job_id: str, x: float, y: float) -> Found:
        """What its page has at a place on its screen, for the user to say what it is (``mark``)."""
        going = self._theirs(job_id)
        going.selected = found = await going.session.read(x, y) if going.session else None
        if found is None:
            raise JobError("No element found at this position", 422)
        return found

    def mark(self, job_id: str, kind: str, found: bool = False) -> None:
        """What the user selected (or the browser ``found``: what it took for one) is its page's
        countdown or captcha, which goes into what's recorded; or it says that there's no file, for
        now or for good (``learning.MEANINGS``): that ends it. The host's plugin looks for it there
        the next time."""
        going = self._theirs(job_id)
        what = going.session.marks.get(kind) if found and going.session else going.selected
        if what is None or not going.session:
            raise JobError("No element selected")
        if kind not in MEANINGS:
            if kind == "count" and not re.search(r"\d", what.text or ""):
                raise JobError("No time found at this position", 422)
            going.session.mark(kind)
            return
        if not what.text or not what.by:
            raise JobError("No text found at this position", 422)
        going.said.append(meaning(kind, what.text, what.by))
        going.session.over(how=kind, text=what.text, seconds=what.seconds)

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
            if self.browser.problem:
                return Outcome(ok=False, error=NO_PLUGIN, permanent=True)
            host = Host.unknown(job.url)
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
    def _logged(self, run: Run, host: Host, alone: bool) -> Iterator[Going]:
        """What a job's browser does, in its log, as a run of a tool is."""
        assert run.ctx
        via = run.ctx.proxy.name if run.ctx.proxy else "Direct"
        log_path = self.settings.logs_dir / f"{run.job.id}.log"
        with log_path.open("a", encoding="utf-8", buffering=1) as out:  # (each line as it comes)
            what = "Host pages (automatic)" if alone else "Solving the captcha"
            what = what if host.plugin else "Host pages (manual)"
            out.write(f"\n=== {what} · {now()} · {host.name} · Via {via}\n")
            going = self._going[run.job.id] = Going(host, out, alone=alone, solved=alone)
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

    async def _browse(self, run: Run, going: Going) -> dict[str, Any]:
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
        self, run: Run, going: Going, told: list[asyncio.Task[bool]]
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
        going.address = exit_.get("ip")
        known = [going.address, exit_.get("timezone")]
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

        going.recording = Recording(run.job.url)
        relay = self.settings.browser_dir / f"{name}.sock"
        order = {
            "relay": relay.name,
            "link": run.job.url,
            "referer": self.manager.options(run.job)["referer"] or None,
            "plugin": going.host.plugin,
            "exit": {k: exit_.get(v) for k, v in (("address", "ip"), ("timezone", "timezone"))}
            | {"trip": exit_.get("trip")},
            "hold": self._waits(run) > 0,  # (stuck, it waits: Take over)
        }
        async with (
            way_out(relay, ctx.proxy, ctx.reach, heard, what) as way,
            self.browser.open(name, **order) as session,
        ):
            going.session = session
            self.manager.publish(run.job)  # (it can be watched now: Inspect)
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
                        if not going.host.plugin:  # (it may be taken over again)
                            return {"how": "stopped"}
                        kept = ("why", "page", "picture", "html")
                        return {"how": "failed", **{key: going.stuck.get(key) for key in kept}}
            finally:
                going.session = None
                self.manager.publish(run.job)

    def _follow(self, run: Run, going: Going, said: dict[str, Any]) -> None:
        """What the browser says as it goes."""
        what = said.get("say")
        if what == "opened":
            firefox = (self.browser.hello or {}).get("firefox")
            going.say(f"opened in Firefox {firefox}")
            if not going.host.plugin:
                self._hand_over(run, going, {}, "no plugin")
        elif what == "title" and not run.job.title:  # (for now: its page may have it cut short)
            run.show(run.state.stats.get("stage"), words(said.get("text"), 300))
        elif what == "pressed":
            going.steps.append(step := words(said.get("step"), 100) or "?")
            going.say(f"clicked: {step}")
        elif what == "marks" and going.session and (on := going.session.marks.get("press")):
            going.clicks = (going.clicks[0] + 1, on.text or "")
            self.manager.publish(run.job)
        elif what == "wait" and (seconds := number(said.get("seconds"))):
            going.solved = going.solved or said.get("alone") is True
            going.say(f"the host requires a {seconds:.0f} s wait")
            self._show(run, going, "countdown", seconds)
        elif what == "captcha":
            captcha, asking = going.captcha, going.phase == "captcha"
            going.solved = not captcha and (asking or going.solved)
            going.ask(captcha is not None)
            line = (going.host.id, run.job.proxy_id)
            (self._asked.add if captcha else self._asked.discard)(line)
            if captcha and not asking:
                size = f"{captcha.width}×{captcha.height}"
                going.say(f"captcha to solve ({size})")
                left = captcha.until and captcha.until - time.time()
                self._show(run, going, "captcha", left)
            elif captcha:
                self.manager.publish(run.job)
            elif asking:
                going.say("captcha solved or gone")
                self._show(run, going, "sent")
        elif what == "stuck":  # (its plugin is: the user's to take it over, if they come)
            self._hand_over(run, going, said, f"stuck: {words(said.get('why')) or '?'}")
        elif what == "seen" and going.recording:
            if isinstance(event := going.recording.add(said.get("seen")), Ad):
                site = domain_of(urlsplit(event.url).hostname or "")
                times = going.popups.get(site, ("", 0))[1]
                going.popups[site] = (event.url, times + 1)
                if going.stuck is not None:
                    self.manager.publish(run.job)
            elif isinstance(event, Page):  # (what was on the last one isn't there)
                going.selected = None
        elif what == "fields" and going.session:
            going.session.type_at(boxes(said.get("boxes")))

    def _waits(self, run: Run) -> int:
        """The seconds that a run's browser waits for the user, once it's stuck (0: it fails)."""
        return int(self.manager.options(run.job)["take_over"])

    def _hand_over(self, run: Run, going: Going, said: dict[str, Any], why: str) -> None:
        """A browser is the user's from now on, to be taken over for a while: its plugin is stuck
        (``said``: how), or there's none."""
        going.stuck, going.holds = said, self._waits(run)
        if not going.host.plugin:
            going.holds = going.holds or BY_HAND
        elif going.recording:
            html = said.get("html")
            going.recording.handed(html if isinstance(html, str) else "")
        going.stay()
        waits = f"; waiting {going.holds / 60:.0f} min for you to take over" if going.holds else ""
        going.say(f"{why}{waits}")
        self._show(run, going, "stuck", None if going.takers else going.holds)

    @staticmethod
    def _show(run: Run, going: Going, phase: str, seconds: float | None = None) -> None:
        stages = {
            "opening": "Opening page",
            "countdown": "Countdown",
            "captcha": "Captcha needed",
            "sent": "Waiting for site",
            "stuck": "Plugin failed" if going.host.plugin else "No plugin",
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
        found = link(ended.get("link")) if how == "link" else None
        seen = how in MEANINGS and ended.get("text") and ended.get("by")
        if found or going.said or seen:
            for what in await self._learned(run.job, going, found, ended if seen else {}):
                going.say(what)
        if how == "link" or (how == "limit" and not going.asking):
            self._asked.discard((host.id, profile))  # (it goes on without the user again)
        if how == "link":
            if found is None:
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
            seconds = number(ended.get("seconds"))
            seconds = seconds or int(self.manager.options(run.job)["limit_wait"])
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

    async def _learned(
        self, job: Job, going: Going, found: dict[str, Any] | None, ended: dict[str, Any]
    ) -> list[str]:
        """What comes of a browser's recording, up to its file, or to what a page means, by the user
        or the plugin (``ended``): a plugin of what they did, or more of their host's. Or, where the
        plugin did it all, the recording's saved, if there's none like it, and what it shows to be
        better in the plugin is theirs to look through. In words, for the log."""
        learned, recording, file = self.manager.learned, going.recording, found and found["url"]
        assert recording
        firefox = (self.browser.hello or {}).get("firefox", "")
        if going.stuck is not None:
            made = await learned.by_hand(job, recording, file, going.said, firefox, going.address)
            return ["plugin learned: ready for review"] if made else []
        said = []
        if file and await learned.by_itself(job, going.host.id, recording, file):
            said.append("recording saved: the plugin took a new route")
        how = (
            (ended["how"], words(ended["text"]) or "", words(ended["by"]) or "") if ended else None
        )
        if await learned.improve(job, recording, file, how, firefox, going.address):
            said.append("plugin improvements found: ready for review")
        return said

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
            "plugin": going.host.plugin,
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


class Hands:
    """Plays the user's input on a browser's screen in order, in the background.

    The request that brings the input is answered at once, so the page can send the next one at
    once. A mouse move (``("mouse", x, y, down, ms)``) is played ``ms`` after the previous input
    was played, or at once if it arrived later than that: the browser stays about one request
    behind the user however long they go on. (If each request waited for its input to be played,
    every round trip would add to the delay.) A wheel turn (``("wheel", x, y, down, right)``), a
    key (``("key", name, ctrl, shift)``) and typed text (``("text", text)``) are played as soon
    as their turn comes.

    ``browser`` returns the browser's session, or None once it has gone; the waiting input is then
    dropped. ``whose`` begins its log line (``Job …``)."""

    def __init__(self, browser: Callable[[], Session | None], whose: str) -> None:
        self._browser, self._whose = browser, whose
        self._waiting: deque[tuple[Any, ...]] = deque()
        self._playing: asyncio.Task[None] | None = None
        self._last = 0.0  # when the last input was played (time.monotonic())

    def add(self, did: Sequence[tuple[Any, ...]]) -> None:
        """Queues more input after the waiting input. Raises a 429 JobError instead if more than
        ``MOST_WAITING`` inputs would be waiting."""
        if len(self._waiting) + len(did) > MOST_WAITING:
            queued = f"{MOST_WAITING:,} inputs are queued for the browser"
            raise JobError(f"Cannot accept more input: {queued}", 429)
        self._waiting.extend(did[:MOST_POINTS])
        if self._playing is None or self._playing.done():
            self._playing = asyncio.create_task(self._play())

    async def _play(self) -> None:
        try:
            while self._waiting:
                kind, *what = self._waiting[0]
                if kind == "mouse":
                    due = self._last + min(max(what[3] / 1000, 0), PAUSE)
                    if (wait := due - time.monotonic()) > 0:
                        await asyncio.sleep(wait)
                if (session := self._browser()) is None:  # (it has gone meanwhile)
                    self._waiting.clear()
                    return
                self._waiting.popleft()
                if kind == "mouse":
                    x, y, down, _ = what
                    session.mouse(x, y, bool(down))
                elif kind == "wheel":
                    session.wheel(*what)
                elif kind == "key":
                    session.key(*what)
                elif kind == "text":
                    session.typed_in(*what)
                self._last = time.monotonic()
        except Exception:
            log.exception("%s: failed to send input to the browser", self._whose)
            self._waiting.clear()
