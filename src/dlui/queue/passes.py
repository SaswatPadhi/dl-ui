"""Sites that check who comes, as they take a tool for a bot, and what each lets it in with.

A title or a list of files that a site has such a check before, by its own word
(``reasons.checked``), is asked for again as the Firefox that dl-ui's browser is, by the same tool
(``look.Firefox``). Checked as that too, the browser goes to the job's own link, through the job's
own profile: it gets past it, or the user does, on the job's card, and the tool has its cookies from
then on. A plain 403 is no check: its tool asks once more, as that Firefox, and that's all. Anything
else is the site's answer, as its tool says it. What a site took is kept for that tool's later jobs
there, through that profile, till it turns that down; then the browser goes there again. No other
tool has it: by its cookies, the site would know both for one visitor.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from dlui.downloaders import Downloader, RunContext
from dlui.downloaders.base import Unsuited
from dlui.downloaders.matchers import host, on_site, site_shown
from dlui.errors import UserError
from dlui.look import LIBRARY, Firefox
from dlui.queue.commands import Logged
from dlui.reasons import checked, is_forbidden, known
from dlui.store import Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

_T = TypeVar("_T")
PASSES = "site_passes"  # the setting they're kept in
# What scripts/firefox says of an address that turned a tool down, as it asked as Firefox
DOWN = re.compile(r"\[dl-ui\] turned down \((?P<status>\d+)(?P<check>, a check)?\): (?P<at>\S+)$")

Door = tuple[str, str, str]  # a site's, for a tool that comes through a profile


@dataclass(frozen=True)
class Pass:
    """What a site lets a tool in with: as a Firefox, and with its browser's cookies, if it wanted
    those."""

    firefox: Firefox
    cookies: tuple[dict[str, Any], ...] = ()

    @classmethod
    def loaded(cls, kept: dict[str, Any]) -> Pass:
        return cls(Firefox(**kept["firefox"]), tuple(kept["cookies"]))

    def with_more(self, firefox: Firefox, cookies: Iterable[dict[str, Any]]) -> Pass:
        """With those of another page of the site's too (its files' server's, say)."""
        all_ = {(c["domain"], c["path"], c["name"]): c for c in (*self.cookies, *cookies)}
        return Pass(firefox, tuple(all_.values()))

    def jar(self) -> str:
        """Its cookies, as a cookies file has them."""
        lines = []
        for c in self.cookies:
            on, all_of_it = ("", "FALSE") if c["alone"] else (".", "TRUE")
            http, secure = "#HttpOnly_" if c["http"] else "", str(c["secure"]).upper()
            fields = [f"{http}{on}{c['domain']}", all_of_it, c["path"], secure]
            lines.append("\t".join([*fields, str(c["until"] or 0), c["name"], c["value"]]))
        return "".join(f"{line}\n" for line in lines)


def taken_for_a_bot(job: Job, said: str) -> str:
    """Why a job has nothing of a site that checks who comes, whatever its tool ``said`` last."""
    return f"{job.site or 'The site'} blocked the download as a bot ({said})"


def said_before(job: Job, down: re.Match[str] | None, last: str) -> str | None:
    """Why a job has nothing, where its tool says ``last`` that it's not there: that's of another of
    its site's addresses, tried once one had turned it ``down``. None: its last word is why."""
    if not down or known(last) != "Not found":
        return None
    if down["check"]:
        return taken_for_a_bot(job, last)
    return f"HTTP Error {down['status']} (before {last})"


class Passes:
    """Every site's, by the profile it's asked through, and the tool that asks."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self._kept: dict[Door, Pass] = {}
        self._turns: dict[Door, asyncio.Lock] = {}  # one job sees to it at each, at a time
        # Where nothing got past a check: till when it's not tried again
        self._shut: dict[Door, float] = {}

    async def start(self) -> None:
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            kept = json.loads(await self.store.get_setting(PASSES) or "[]")
            self._kept = {(*door, tool): Pass.loaded(its) for *door, tool, its in kept}

    async def _keep(self, door: Door, its: Pass | None) -> None:
        if its:
            self._kept[door] = its
        else:
            self._kept.pop(door, None)
        await self._save()

    async def _save(self) -> None:
        kept = [[*door, asdict(its)] for door, its in self._kept.items()]
        await self.store.set_setting(PASSES, json.dumps(kept))

    async def forget(self, via: str) -> None:
        """The profile whose cache was ``via`` is gone, or at another proxy."""
        if gone := [door for door in self._kept if door[1] == via]:
            for door in gone:
                del self._kept[door]
            await self._save()

    @staticmethod
    def _door(job: Job, via: str | None) -> Door:
        return job.site or host(job.url), via or "", job.tool

    def of(self, job: Job, via: str | None) -> Pass | None:
        """What a job's site lets its tool in with, through the profile whose cache is ``via``."""
        return self._kept.get(self._door(job, via))

    def looked_at(self, job: Job, tool: Downloader, ctx: RunContext, error: str) -> bool:
        """Whether an error of a download's tool says that who comes is looked at, and where it's to
        do something about: at its site's own address, or where dl-ui's browser was let in before.
        Not at another server that a file of its is on."""
        if not ctx.firefox:  # (its tool's own words: it doesn't say where)
            return checked([error]) and not tool.of_a_file(error)
        its, down = self.of(job, ctx.via), DOWN.search(error)
        if not down or not down["check"]:
            return False
        there = [cookie["domain"] for cookie in its.cookies] if its else []
        return on_site(down["at"], (site_shown(host(job.url)), *there))

    def more_ways(
        self, job: Job, via: str | None, had: Pass | None, error: str, went: bool = False
    ) -> bool:
        """Whether an error of its tool's, which came with what it ``had``, says that a job's site
        looks at who comes, and there's another way to ask it (``other_way``). ``went``: the browser
        has been there."""
        door = self._door(job, via)
        if not checked([error]) or self._is_shut(door):
            return False
        if self._kept.get(door) is not had:  # (another has found one meanwhile)
            return True
        if had is None and self.manager.registry.get(job.tool).as_firefox and LIBRARY:
            return True
        if went or not (down := DOWN.search(error)) or not down["check"]:
            return False
        return not self.manager.solving.cant_visit()

    def _is_shut(self, door: Door) -> bool:
        """Whether nothing got past its check a while ago."""
        return self._shut.get(door, 0.0) > time.time()

    def open(self, job: Job) -> None:
        """The user has a job tried again: nothing's taken for shut at its site."""
        site, _, tool = self._door(job, None)
        shut = self._shut.items()
        self._shut = {door: until for door, until in shut if (door[0], door[2]) != (site, tool)}

    def _firefox(self) -> Firefox:
        """dl-ui's browser's, if it's there: the site sees one and the same."""
        hello = self.manager.solving.browser.hello or {}
        curl = hello.get("curl") or {}
        if not (curl.get("impersonate") and curl.get("curves")):
            return Firefox()
        version = f"{hello['firefox'].partition('.')[0]}.0"  # (162.0.2 goes by 162.0)
        return Firefox(version, curl["impersonate"], curl["curves"])

    async def through(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        held: list[Logged],
        aside: Callable[[], contextlib.AbstractAsyncContextManager[None]],
        ask: Callable[[], Awaitable[_T]],
    ) -> _T:
        """What ``ask`` has of a job's site (its title, its files; UserError: nothing), by its tool,
        as whom the site lets in. ``held`` is what its commands said; ``aside``, the job's turn
        given up while the browser's at it (a captcha can take minutes). At a check, it's stopped
        there while there's another way: it would be so for each of a gallery's files. Its error is
        what it says last, but where a check was in its way then (or ``said_before``)."""
        if (
            tool.quota or tool.needs_solving
        ):  # (MEGA's; a file host's, which has a browser of its own)
            return await ask()
        had: Pass | None = None
        errors: list[str] = []
        checks = stopped = went = False  # (the last: the browser has been there)

        def enough(error: str) -> bool:
            nonlocal stopped
            errors.append(error)
            stopped = stopped or self.more_ways(job, ctx.via, had, error, went)
            return stopped

        while True:
            errors.clear()
            stopped = False
            had = self.manager.commands.let_in(job, ctx)
            ctx.enough = enough
            got, failed = await self._asked(ask, ctx)
            checks = checked([*errors, str(failed or "")])
            if not checks and not (failed and is_forbidden(str(failed))):
                break
            way = await self.other_way(job, tool, ctx, had, went, held, aside, browser=checks)
            if way is not None:
                went = went or way
                continue
            if stopped and failed is None:  # (some of it had come: the rest, as far as it does)
                got, failed = await self._asked(ask, ctx)
            break
        if failed is None:
            return got  # type: ignore[return-value]
        if checks:
            raise UserError(taken_for_a_bot(job, str(failed))) from failed
        down = next((said for line in reversed(errors) if (said := DOWN.search(line))), None)
        if why := said_before(job, down, str(failed)):
            raise UserError(why) from failed
        raise failed

    async def _asked(
        self, ask: Callable[[], Awaitable[_T]], ctx: RunContext
    ) -> tuple[_T | None, UserError | None]:
        """What ``ask`` has, or why it has nothing."""
        try:
            return await ask(), None
        except Unsuited:
            raise
        except UserError as exc:
            return None, exc
        finally:
            ctx.enough = None

    async def other_way(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        had: Pass | None,
        went: bool,
        held: list[Logged],
        aside: Callable[[], contextlib.AbstractAsyncContextManager[None]],
        stop: asyncio.Event | None = None,
        browser: bool = True,
    ) -> bool | None:
        """A job's site turned its tool down, which came with what it ``had``. None: there's no way
        left to ask it now; else whether the browser was let in for it just now, which it isn't sent
        there for twice (``went``), nor where there's no check to get past (``browser``)."""
        commands, door = self.manager.commands, self._door(job, ctx.via)

        def note(what: str) -> None:
            if held:
                commands.write_log(job.id, held, what)
                held.clear()
            else:
                commands.log_line(job.id, what)

        if not browser and (had or not (tool.as_firefox and LIBRARY)):  # (it asked as Firefox)
            note(f"{door[0]} refused the request, also as Firefox")
            # (what a browser was let in with stays: a plain no says nothing of that)
            if had and not had.cookies and self._kept.get(door) is had:
                await self._keep(door, None)
            return None
        async with aside(), self._turns.setdefault(door, asyncio.Lock()):
            if self._is_shut(door):  # (another job has seen to it meanwhile)
                return None
            if (kept := self._kept.get(door)) is not had:
                how = " as Firefox" if kept else ""
                if kept and kept.cookies:
                    how = " with the cookies dl-ui's browser was given"
                note(f"{door[0]} refused the request: retrying{how}")
                return False
            if had is None and tool.as_firefox and LIBRARY:
                note(f"{door[0]} refused the request: retrying as Firefox")
                await self._keep(door, Pass(self._firefox()))
                return False
            solving = self.manager.solving
            if (problem := solving.cant_visit()) or went:
                why = f" ({problem})" if problem else ", also as Firefox"
                note(f"{door[0]} refused the request{why}")
                return await self._no_way(door)
            note(f"{door[0]} refused the request: opening it in dl-ui's browser")
            ended = await solving.visit(job, ctx, job.url, stop)
            if ended["how"] != "in":
                return await self._no_way(door)
            its = (had or Pass(self._firefox())).with_more(self._firefox(), ended["cookies"])
            await self._keep(door, its)
            return True

    async def _no_way(self, door: Door) -> None:
        """Nothing got past its check: its tool goes as itself next time, and nobody tries the rest
        again till a job that failed is tried again by itself."""
        await self._keep(door, None)
        self._shut[door] = time.time() + (self.manager.retry_choice()["every"] or 0)


@contextlib.asynccontextmanager
async def nothing_aside() -> AsyncIterator[None]:
    yield
