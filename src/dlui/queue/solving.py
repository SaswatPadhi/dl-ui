"""Downloads that begin with a captcha (file hosts': ``Downloader.needs_solving``): whose turn it is
at each host, through each proxy profile, and the browser each is solved in, by the user.

A host lets an address have one free download at a time, and most want a wait between two. So the
first in line for a host through a profile is ready once nothing else of theirs runs and that wait
is over; its card says so, and nothing's asked of the host till the user says to solve it (some
turn against an address that lets captchas go unanswered). Then its run starts, whatever else runs:
a browser gets as far as the request for the file (``lead``), and the run goes on to download it.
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
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, TextIO

from dlui import safefs
from dlui.downloaders import Outcome
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.matchers import same_key
from dlui.errors import JobError
from dlui.filehosts.browser import Browser, Captcha, Session, link, new_name, number, words
from dlui.filehosts.hosts import KNOWN, Host
from dlui.filehosts.relay import way_out
from dlui.proxies import check_proxy, redact
from dlui.store import QUEUED, RUNNING, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager
    from dlui.queue.runs import Run

log = logging.getLogger(__name__)

WAITS = "host_waits"  # the setting they're kept in
UNTOLD = 3600.0  # seconds a host's limit is taken for, where it doesn't say
LOOK = 30.0  # seconds between two looks for the plugin a download lacks
MOST_POINTS = 400  # of a finger's way, at once
PAUSE = 0.25  # seconds between two of them, at most
NO_PLUGIN = "there's no plugin for this host"
AGAIN = Outcome(ok=False, again=True)  # back in line, for its turn again: no failed try
# In a job's folder: the page a browser gave up on, for its recipe to be mended by
PAGE = {"said": "page.json", "source": "page.html", "picture": "page.png"}

Line = tuple[str, str]  # a host's, through a profile


@dataclass(eq=False)
class Going:
    """A job's browser, from when it's told to open till it's gone."""

    host: Host
    out: TextIO  # its job's log
    phase: str = "opening"  # then "countdown", "captcha" and "sent", as its host's pages go
    until: float | None = None  # when the countdown ends, or it's too late to answer
    lasts: float | None = None  # how long that is in all
    session: Session | None = None
    solved: bool = False  # its captcha's answered (or none's asked): the user isn't needed, for now
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # the user's had enough
    hand: asyncio.Lock = field(default_factory=asyncio.Lock)  # one touch after another
    steps: list[str] = field(default_factory=list)  # of its recipe, done

    def at(self, phase: str, seconds: float | None = None) -> None:
        self.phase, self.lasts = phase, seconds and round(seconds, 1)
        self.until = None if seconds is None else time.time() + seconds

    def say(self, line: str) -> None:
        self.out.write(f"[browser] {redact(line)}\n")

    @property
    def captcha(self) -> Captcha | None:
        return self.session.captcha if self.session else None

    def shown(self) -> dict[str, Any]:
        """What the page draws of it. (Seconds, not times: its clock may be another.)"""
        left = None if self.until is None else round(max(0, self.until - time.time()), 1)
        said = {"state": "going", "phase": self.phase, "left": left, "of": self.lasts}
        said["solved"] = self.solved
        if (captcha := self.captcha) and self.session:
            said |= {"width": captcha.width, "height": captcha.height, "typing": captcha.typing}
            said["picture"] = self.session.looks
        return said


class Solving:
    """Whose turn it is, and what's being solved."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.browser = Browser(self.settings.browser_dir, self._browser_changed)
        self.tools = {tool.id: tool for tool in manager.registry.all() if tool.needs_solving}
        for tool in self.tools.values():
            tool.browser = self.browser
        self._until: dict[Line, str] = {}  # when a host has the next one wait till
        self._shown: dict[str, dict[str, Any]] = {}  # what's said of each job that waits
        self._there: set[str] = set()  # jobs whose file was saved before
        self._solved: set[str] = set()  # those, and jobs with their link: they go on by themselves
        self._told: list[str] = []  # by the user, to be solved: in line for a browser
        self._begun: set[str] = set()  # those whose runs have started for it
        self._going: dict[str, Going] = {}
        self._known: dict[str, tuple[Any, ...]] = {}  # what a job's place in line goes by
        self._due = asyncio.Event()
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

    def solved(self) -> tuple[list[str], list[str]]:
        """The tools whose jobs don't start by themselves, and those of them that do (as the
        store's ``claim_next`` takes them)."""
        return list(self.tools), list(self._solved)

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
        self._going.pop(job_id, None)
        if job_id in self._known:
            self._due.set()

    def removed(self, job_id: str) -> None:
        self._there.discard(job_id)
        if self._known.pop(job_id, None):
            self._due.set()

    def _browser_changed(self) -> None:
        if self.browser.problem:  # (the user isn't left with those it can't open)
            self._told.clear()
        self._due.set()
        for tool in self.tools.values():  # (Settings')
            self.manager.bus.publish("browser", tool.status())

    async def _keep(self) -> None:
        """The lines as they are, whenever something changes them, or a host's wait is over."""
        while True:
            ends = [datetime.fromisoformat(until).timestamp() for until in self._until.values()]
            soonest = min((max(0.0, end - time.time()) for end in ends), default=None)
            if any(said.get("why") == NO_PLUGIN for said in self._shown.values()):
                soonest = min(soonest or LOOK, LOOK)  # (one may be put there)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._due.wait(), soonest and soonest + 0.1)
            self._due.clear()
            try:
                await self._line_up()
                await self._start_told()
            except Exception:
                log.exception("couldn't tell whose turn it is at the file hosts")
                await asyncio.sleep(1)

    async def _line_up(self) -> None:
        """What each job that waits is told (shown on its card)."""
        jobs = await self.store.unfinished_of(self.tools)
        if jobs:
            await asyncio.to_thread(KNOWN.look, self.settings.config_dir)
        folder = self.settings.jobs_dir
        solved = await asyncio.to_thread(
            lambda: {j.id for j in jobs if j.id in self._there or FileHost.has_link(folder / j.id)}
        )
        more, self._solved = solved - self._solved, solved
        self._until = {line: until for line, until in self._until.items() if until > now()}
        busy: set[Line] = set()
        waiting: list[tuple[Job, Host | None]] = []
        for job in jobs:
            host = KNOWN.of(job.url)
            if job.status == RUNNING or job.id in self._solved or job.id in self.manager.active:
                if host and not job.retry_at:
                    busy.add((host.id, job.proxy_id))
            else:
                waiting.append((job, host))
        places: dict[Line, int] = {}
        shown: dict[str, dict[str, Any]] = {}
        for job, host in waiting:
            if host is None:
                shown[job.id] = {"state": "off", "why": NO_PLUGIN}
                continue
            line = (host.id, job.proxy_id)
            place = places[line] = places.get(line, 0) + 1
            said: dict[str, Any] = {"state": "line", "host": host.name, "place": place}
            if self.browser.problem:
                said |= {"state": "off", "why": self.browser.problem}
            elif job.id in self._told:
                said["state"] = "told"
            elif place == 1 and line not in busy:
                until = self._until.get(line)
                said |= {"state": "wait", "until": until} if until else {"state": "ready"}
            shown[job.id] = said
        before, self._shown = self._shown, shown
        for job, _ in waiting:
            if before.get(job.id) != shown[job.id] and job.id not in self.manager.active:
                self.manager.publish(job)
        if more:
            self.manager.dispatcher.wake()

    def shown(self, job: Job) -> dict[str, Any] | None:
        """What a job's card says of its captcha; None once there's nothing to say: its file
        comes, or it isn't in line."""
        if job.tool not in self.tools or job.id in self._solved:
            return None
        if job.status == RUNNING and (going := self._going.get(job.id)):
            return {"host": going.host.name, **going.shown()}
        name = self.tools[job.tool].site(job.url)
        if job.status == RUNNING:
            opening = job.id in self._begun
            return {"state": "going", "host": name, "phase": "opening"} if opening else None
        if job.status == QUEUED:  # (just back in line: its place there is known in a moment)
            return self._shown.get(job.id) or {"state": "line", "host": name, "place": None}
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
        if gone := [line for line in self._until if line[1] == profile]:
            for line in gone:
                del self._until[line]
            await self._save_waits()

    # --- what the user does -----------------------------------------------------------------------

    async def solve(self, ids: Sequence[str]) -> list[str]:
        """Open a browser for each of these jobs whose turn it is, as many at once as there's room
        for, the others after them. Those it's for."""
        if self.browser.problem:
            raise JobError(self.browser.problem, 503)
        if self.manager.dispatcher.paused:
            raise JobError("The queue is held: resume it first")
        await self._line_up()
        ready = [i for i in dict.fromkeys(ids) if self._shown.get(i, {}).get("state") == "ready"]
        if not ready:
            raise JobError("There's no captcha to solve for it now")
        self._told += ready
        await self._start_told()
        await self._line_up()
        return ready

    async def _start_told(self) -> None:
        """Those told to be solved, started as there's room for their browsers."""
        while self._told and len(self._begun) < self.browser.room:
            job_id = self._told.pop(0)
            self._begun.add(job_id)
            started = False
            try:
                started = await self.manager.dispatcher.start_now(job_id)
            finally:
                if not started:  # (paused meanwhile, say)
                    self._begun.discard(job_id)
                    self._due.set()

    def close(self, ids: Collection[str]) -> None:
        """Enough of these jobs' captchas: their browsers go, before anything's sent, and it's
        their turn again. One that's answered goes on (a cancel stops it, as any other)."""
        self._told = [job_id for job_id in self._told if job_id not in ids]
        for job_id in ids:
            if going := self._going.get(job_id):
                if not going.solved:
                    going.stop.set()
            else:  # (its run has only just started)
                self._begun.discard(job_id)
        self._due.set()

    def picture(self, job_id: str) -> Captcha:
        """A job's captcha, as it looks now."""
        if (going := self._going.get(job_id)) and (captcha := going.captcha):
            return captcha
        raise JobError("There's no captcha to see now", 404)

    async def touch(self, job_id: str, points: Sequence[Sequence[float]]) -> None:
        """The user's finger on its picture: where it was, whether it was down, and the
        milliseconds since the point before, as they came (``[x, y, down, ms]``)."""
        self.picture(job_id)
        going = self._going[job_id]
        async with going.hand:
            for x, y, down, ms in points[:MOST_POINTS]:
                await asyncio.sleep(min(max(ms / 1000, 0), PAUSE))
                if going.session:
                    going.session.point(x, y, bool(down))

    async def write(self, job_id: str, text: str) -> None:
        """What they typed for it, in the field they tapped."""
        if not self.picture(job_id).typing:
            raise JobError("This captcha has nothing to type in")
        going = self._going[job_id]
        async with going.hand:
            if going.session:
                going.session.write(text)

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
        if job.id not in self._begun:  # (nobody's there for it: its link is gone, say)
            self._solved.discard(job.id)
            return AGAIN
        if (host := KNOWN.of(job.url)) is None:
            return Outcome(ok=False, error=NO_PLUGIN, permanent=True)
        try:
            with self._logged(run, host) as going:
                ended = await self._browse(run, going)
                going.at("sent")  # (over, but for what's to become of it)
                outcome, why = await self._became(run, going, ended)
                if why:
                    going.say(why)
        except OSError as exc:
            log.warning("job %s's browser couldn't be opened: %s", job.id, exc)
            outcome = self._failed(f"no browser could be opened for it ({exc.strerror or exc})")
        self._begun.discard(job.id)  # (there's room for another's)
        self._due.set()
        run.show(None)
        return outcome

    @contextlib.contextmanager
    def _logged(self, run: Run, host: Host) -> Iterator[Going]:
        """What a job's browser does, in its log, as a run of a tool is."""
        assert run.ctx
        via = run.ctx.proxy.name if run.ctx.proxy else "Direct"
        with (self.settings.logs_dir / f"{run.job.id}.log").open("a", encoding="utf-8") as out:
            out.write(f"\n=== solving its captcha · {now()} · {host.name} · via {via}\n")
            going = self._going[run.job.id] = Going(host, out)
            try:
                yield going
            except BaseException as exc:
                why = str(exc) or type(exc).__name__
                out.write(f"=== ended · {now()} · {redact(why)}\n")
                raise
            else:
                out.write(f"=== exit code 0 · {now()}\n")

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
        known = [exit_.get("ip"), exit_.get("timezone")]
        going.say(f"from {', '.join(filter(None, known)) or 'an address that is not known'}")
        name = new_name()
        what = f"job {run.job.id}'s browser"

        def heard(said: dict[str, str]) -> None:
            if host := said.get("host"):
                going.say(f"-> {host}")
            elif host := said.get("failed"):
                going.say(f"-> {host}: {said.get('why')}")
            elif host := said.get("own"):
                going.say(f"-> {host}: Firefox's own, turned down")

        relay = self.settings.browser_dir / f"{name}.sock"
        order = {
            "relay": relay.name,
            "link": run.job.url,
            "recipe": going.host.recipe,
            "exit": {k: exit_.get(v) for k, v in (("address", "ip"), ("timezone", "timezone"))}
            | {"trip": exit_.get("trip")},
        }
        async with (
            way_out(relay, ctx.proxy, ctx.reach, heard, what) as way,
            self.browser.open(name, **order) as session,
        ):
            going.session = session
            try:
                while True:
                    said = asyncio.create_task(session.next())
                    try:
                        await asyncio.wait([said, *told, way], return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        if not said.done():
                            said.cancel()
                    if not said.done() or said.cancelled():
                        if way.done():
                            return {"how": "failed", "why": "its way out ended"}
                        return {"how": "stopped"}
                    message = said.result()
                    if message.get("say") == "ended":
                        return message
                    self._follow(run, going, message)
            finally:
                going.session = None

    def _follow(self, run: Run, going: Going, said: dict[str, Any]) -> None:
        """What the browser says as it goes."""
        what = said.get("say")
        if what == "opened":
            firefox = (self.browser.hello or {}).get("firefox")
            going.say(f"opened in Firefox {firefox}")
        elif what == "title" and not run.job.title:  # (for now: its page may have it cut short)
            run.show(run.state.stats.get("stage"), words(said.get("text"), 300))
        elif what == "pressed":
            going.steps.append(step := words(said.get("step"), 100) or "?")
            going.say(f"pressed: {step}")
        elif what == "wait" and (seconds := number(said.get("seconds"))):
            going.solved = going.solved or said.get("alone") is True
            going.say(f"its host has it wait {seconds:.0f} s")
            self._show(run, going, "countdown", seconds)
        elif what == "captcha":
            captcha, asking = going.captcha, going.phase == "captcha"
            going.solved = not captcha and (asking or going.solved)
            if captcha and not asking:
                size = f"{captcha.width} by {captcha.height}"
                going.say(f"a captcha to solve ({size})")
                left = captcha.until and captcha.until - time.time()
                self._show(run, going, "captcha", left)
            elif captcha:
                self.manager.publish(run.job)
            elif asking:
                going.say("solved, or gone")
                self._show(run, going, "sent")

    @staticmethod
    def _show(run: Run, going: Going, phase: str, seconds: float | None = None) -> None:
        stages = {
            "opening": f"opening {going.host.name}",
            "countdown": f"{going.host.name}'s countdown",
            "captcha": "a captcha to solve",
            "sent": f"waiting for {going.host.name}",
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
            return Outcome(ok=False, again=True), "stopped by dl-ui"
        if how == "link":
            if (found := link(ended.get("link"))) is None:
                return self._failed("the browser handed over what isn't a link to a file"), None
            curl = (self.browser.hello or {}).get("curl") or {"impersonate": "", "curves": ""}
            await asyncio.to_thread(FileHost.keep_link, ctx, found, curl)
            self._solved.add(run.job.id)
            run.state.stats.pop("page", None)
            asked = " (which it has been asked for already)" if found["asked"] else ""
            if host.between:
                await self._note_wait(host, profile, host.between)
            return None, f"it leads to {re.sub(r'[?#].*', '…', found['url'])}{asked}"
        text = words(ended.get("text"))
        if how == "limit":
            seconds = number(ended.get("seconds")) or UNTOLD
            until = await self._note_wait(host, profile, seconds)
            return AGAIN, f"not now: “{text}” (till {until})"
        if how in ("gone", "refused"):
            error = f"{host.name}: {text or how}"
            return Outcome(ok=False, error=error, permanent=True), error
        if how == "late":  # (nobody's there: no more of them are asked for)
            self._told.clear()
            return AGAIN, "it wasn't answered in time: nothing was sent"
        if how == "stopped":
            return AGAIN, "closed: nothing was sent"
        if how == "lost":
            return AGAIN, "dl-ui's browser went away"
        why = words(ended.get("why")) or "the browser failed, without a word"
        if kept := await asyncio.to_thread(self._keep_page, run.job, going, ended, why):
            run.state.update(page=True)
        return self._failed(why), "the page it was at is kept" if kept else None

    @staticmethod
    def _failed(why: str) -> Outcome:
        return Outcome(ok=False, error=f"Its page: {why}", permanent=True)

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
            safefs.write(folder / PAGE["source"], folder, source)
        with contextlib.suppress(ValueError, TypeError):
            if (data := base64.b64decode(picture)).startswith(b"\x89PNG"):
                safefs.write(folder / PAGE["picture"], folder, data)
        return True
