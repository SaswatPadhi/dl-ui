"""Listed files' pictures fetched from their sites while their downloads' proxy profile has nothing
else to do, before the file picker asks for them: a few of each download's in turn, so that each has
some before any has all of its own; of two with as many, the one added last first, as sites' links
expire. One a second through each profile. A site that turns them down for now, or doesn't answer,
is left alone for a while; a download whose links have expired, till its files are listed again (as
its picker's opened, say: not for this).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from dlui.downloaders import Downloader, Item
from dlui.errors import JobError
from dlui.media import previews
from dlui.media.thumbs import thumb_id
from dlui.queue.pictures import CAME, GONE
from dlui.queue.tasks import PICTURES
from dlui.store import CANCELLED, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

ROUND = 24  # of a download's pictures, then of the next one's: what its picker shows first
EVERY = 1.0  # s: a profile's pictures begin so long after each other, on average
QUIET = 30.0  # s: since a profile last had something else to do
TURNED_DOWN = 3  # in a row: the site's left alone, or the download
REST = 3600.0, 86400.0  # s: a site's left alone so long at first, twice as long each time, at most


@dataclass
class _Download:
    """A download's files whose pictures aren't there (by idx), in the order they're fetched; how
    many are; and when it was listed."""

    left: deque[int] = field(default_factory=deque)
    had: int = 0
    listed: str = ""


class Idle:
    """What's left to fetch of each download, and whose turn it is through each profile."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self._downloads: dict[str, _Download] = {}  # by job, once looked through
        self._busy: dict[str, float] = {}  # by profile: when it last was (time.monotonic())
        self._at: dict[str, str] = {}  # by profile: the job whose turn it is
        self._fetching: dict[str, asyncio.Task[None]] = {}  # (by profile)
        # How many were turned down in a row: of a job, or of a site through a profile
        self._refused: Counter[str | tuple[str, str]] = Counter()
        self._resting: dict[tuple[str, str], tuple[float, float]] = {}  # till when, and how long
        self._expired: dict[str, str] = {}  # by job: its links did, as listed then
        self._woken = asyncio.Event()  # there may be more to fetch
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.store.listen(self.changed)
        self._woken.set()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self.store.unlisten(self.changed)
        tasks = [task for task in (self._task, *self._fetching.values()) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- what there is to fetch ------------------------------------------------------------------

    def changed(self, job_id: str) -> None:
        """A job's files changed (listed, chosen, downloaded): looked through again, at its turn."""
        self._downloads.pop(job_id, None)
        self._woken.set()

    def again(self) -> None:
        """Every job's looked through again: Settings may have more of them fetched, or fewer."""
        self._downloads.clear()
        self._woken.set()

    def held(self) -> None:
        """The queue's held, or resumed: full images are downloads, so none is fetched meanwhile."""
        if previews.chosen.full_images:
            self.again()

    def leave(self, *jobs: str) -> None:
        """No more of these jobs' (as the running tasks ask), till their files change, or dl-ui
        starts again."""
        for job_id in jobs:
            self._downloads[job_id] = _Download()
        self._at = {profile: at for profile, at in self._at.items() if at not in jobs}

    def moved(self, profile: str) -> None:
        """A profile goes to another proxy now: a picture about to be fetched the old way isn't, but
        anew; and a site that turned the old one down may not turn this one down."""
        if task := self._fetching.get(profile):
            task.cancel()
        for site in [*self._resting, *(what for what in self._refused if isinstance(what, tuple))]:
            if site[0] == profile:
                self._resting.pop(site, None)
                self._refused.pop(site, None)

    def forget(self, job_id: str) -> None:
        """A job is gone."""
        self._downloads.pop(job_id, None)
        self._expired.pop(job_id, None)
        self._refused.pop(job_id, None)

    def waiting(self) -> dict[tuple[str, str], int]:
        """How many wait of the jobs whose turn it is, as the running tasks show them."""
        its = {job_id: self._downloads.get(job_id) for job_id in self._at.values()}
        return {(job_id, PICTURES): len(has.left) for job_id, has in its.items() if has}

    async def _left(self, job_id: str) -> _Download:
        """What there is to fetch of a job's, as it was looked through last, or now."""
        if (has := self._downloads.get(job_id)) is None:
            looking = self._downloads[job_id] = _Download()
            has = await self._look(job_id)
            if self._downloads.get(job_id) is looking:  # (else it changed meanwhile: next time)
                self._downloads[job_id] = has
        return has

    async def _look(self, job_id: str) -> _Download:
        """What there is to fetch of a job's (nothing, of one that's not listed, or gone)."""
        if not await self.store.pictured_to_come(job_id):
            return _Download()
        with contextlib.suppress(JobError):
            job = await self.manager.get_job(job_id)
            tool, listing = self.manager.registry.find(job.tool), job.listing or {}
            expired = self._expired.get(job_id, "") == listing.get("listed_at")
            if tool and listing.get("state") == "ready" and not expired:
                items = await self.store.list_items(job_id)
                return await asyncio.to_thread(self._lacking, job, tool, items)
        return _Download()

    def _lacking(self, job: Job, tool: Downloader, items: list[Item]) -> _Download:
        """A job's files' pictures that aren't there: first those its picker shows first, whichever
        its order, then the others, as they're listed. (In a thread.)"""
        kept = self.manager.pictures.kept(job.id, "thumbs")
        its = [item for item in items if self.manager.pictures.ahead_of_time(job, tool, item)]
        left = {}
        for item in (*previews.firsts(its), *its):
            site, own = thumb_id(item.thumb or ""), thumb_id(f"file:{item.key}")
            there = {f"{site}.webp", f"{site}.none", f"{own}.webp"}
            there |= {f"{site}.phash", f"{own}.phash"}  # (purged since: not ahead of time again)
            if not kept & there:
                left[item.idx] = True
        had = sum(name.endswith(".webp") for name in kept)
        return _Download(deque(left), had, (job.listing or {}).get("listed_at", ""))

    # --- one after another -----------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            await self._woken.wait()
            self._woken.clear()
            await asyncio.sleep(EVERY * random.uniform(0.5, 1.5))
            try:
                if await self._turn():
                    self._woken.set()
            except Exception:  # (the database, say: in a while)
                log.exception("Failed to find thumbnails to fetch")
                await asyncio.sleep(60)
                self._woken.set()

    async def _turn(self) -> bool:
        """The next picture through each profile that's idle; whether there may be more to come."""
        if not previews.chosen.prefetch:
            return False  # (Settings has none fetched ahead of time)
        if self.manager.dispatcher.reason:  # (no room on the disk, say)
            return True
        now, busy = time.monotonic(), self.manager.tasks.fetching_jobs()
        profiles: dict[str, list[tuple[str, str]]] = {}
        for job_id, status, profile, site in await self.store.newest():
            if job_id in busy:
                self._busy[profile] = now
            if status != CANCELLED:
                profiles.setdefault(profile, []).append((job_id, site or ""))
        more = False
        for profile, jobs in profiles.items():
            if profile in self._fetching:
                more = True
            elif now - self._busy.setdefault(profile, now) < QUIET:
                self._at.pop(profile, None)
                more = True
            else:
                more |= await self._next(profile, jobs)
        return more

    async def _next(self, profile: str, jobs: list[tuple[str, str]]) -> bool:
        """The next picture through an idle profile, of its ``jobs`` (the last added first): one of
        the job that has the fewest rounds of them. Whether any is left, a resting site's too."""
        now, left = time.monotonic(), {}
        for job_id, site in jobs:
            if (has := await self._left(job_id)).left:
                left[job_id] = has, site
                if has.had < ROUND and self._rested(profile, site) <= now:
                    break  # (none of the others has fewer)
        ready = [job for job, (_, site) in left.items() if self._rested(profile, site) <= now]
        turn = min(ready, key=lambda job: left[job][0].had // ROUND, default=None)
        if turn is None:
            self._at.pop(profile, None)
            return bool(left)
        self._at[profile] = turn
        has, site = left[turn]
        fetch = self._fetch(turn, has, (profile, site))
        task = self._fetching[profile] = asyncio.create_task(fetch)
        task.add_done_callback(lambda _: self._fetching.pop(profile, None))
        return True

    def _rested(self, profile: str, site: str) -> float:
        """Till when a site's left alone through a profile."""
        return self._resting.get((profile, site), (0.0, 0.0))[0]

    async def _fetch(self, job_id: str, has: _Download, site: tuple[str, str]) -> None:
        """The next of a job's pictures, and what comes of it for the others (``site``: its
        profile, and its site)."""
        idx = has.left.popleft()
        try:
            how = await self.manager.pictures.quietly(job_id, idx)
        except asyncio.CancelledError:  # (its profile goes to another proxy: that way, then)
            has.left.appendleft(idx)
            raise
        except JobError:  # (it's gone, or its profile)
            return
        if how is None:  # (none to fetch anymore)
            return
        if how == CAME:
            has.had += 1
            self._refused.pop(job_id, None)
            self._refused.pop(site, None)
            self._resting.pop(site, None)
            return
        if self._downloads.get(job_id) is not has:
            return  # (its files changed meanwhile, or it's gone: it may have been stopped for that)
        what = job_id if how == GONE else site
        if how != GONE:
            has.left.append(idx)  # (after the others)
        self._refused[what] += 1
        if self._refused[what] < TURNED_DOWN:
            return
        del self._refused[what]
        if how == GONE:
            self._expired[job_id] = has.listed
            has.left.clear()
            log.info("Job %s: no more thumbnails: their links have expired", job_id)
        else:
            long = min(2 * self._resting.get(site, (0.0, REST[0] / 2))[1], REST[1])
            self._resting[site] = time.monotonic() + long, long
            log.info(
                "No thumbnails from %s for %.0f min: the site refuses them", site[1], long / 60
            )
