"""Which job starts next, and when: as slots free up, overall and on its proxy profile. None while
the queue is held: by hand, or as there's no room for downloads."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from dlui.disk import storage
from dlui.media.thumbs import stop_fetching
from dlui.queue.runs import Run
from dlui.store import QUEUED, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

MAX_ACTIVE = 2  # downloads at once, unless set otherwise
STORAGE_CHECK_INTERVAL = 30.0  # seconds between checks of a queue paused for storage
SPACE_INTERVAL = 5.0  # seconds between checks of the free space shown


class Dispatcher:
    """Starts the queue's jobs as they may, each in a task of its own (``Run``)."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.max_active = MAX_ACTIVE  # downloads at once
        self.profile_max_active: dict[str, int] = {}  # and per proxy profile, where set
        self.paused = False  # held, all of it
        self.reason: str | None = None  # why, for a storage problem (by hand: None)
        self._resumed = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._running: set[asyncio.Task] = set()  # one per running job
        self._dispatching: asyncio.Task | None = None
        self._watching: asyncio.Task | None = None  # the free space

    async def start(self) -> None:
        self.paused = await self.store.get_setting("paused") == "1"
        if not self.paused:
            self._resumed.set()
        self.max_active = int(await self.store.get_setting("max_active") or MAX_ACTIVE)
        self.profile_max_active = json.loads(
            await self.store.get_setting("profile_max_active") or "{}"
        )
        self._dispatching = asyncio.create_task(self._dispatch(), name="dlui-dispatcher")
        self._watching = asyncio.create_task(self._report_space())

    def stop(self) -> None:
        """dl-ui stops: nothing more starts, and what runs is told to stop (``finish``)."""
        for run in self.manager.active.values():
            run.stop()
        self._resumed.set()
        self.wake()
        if self._watching:
            self._watching.cancel()

    async def finish(self) -> None:
        """Wait for what runs to have stopped, for 20 s at most."""
        tasks = [*self._running, *filter(None, [self._dispatching, self._watching])]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=20)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- how much at once, and holding it ----------------------------------------

    async def set_max_active(self, count: int) -> None:
        """Set how many downloads run at once. Running ones carry on either way."""
        self.max_active = count
        await self.store.set_setting("max_active", str(count))
        self.wake()
        self.manager.publish_queue()

    async def set_profile_max_active(self, counts: dict[str, int | None]) -> None:
        """Set how many downloads run at once through proxy profiles; None: as many as
        overall."""
        merged = {**self.profile_max_active, **counts}
        self.profile_max_active = {key: count for key, count in merged.items() if count}
        await self.store.set_setting("profile_max_active", json.dumps(self.profile_max_active))
        self.wake()

    async def hold(self, problem: str | None = None) -> None:
        """Hold the queue, by hand (the API's) or for a storage ``problem``, and put running jobs
        back in line with what they have: they carry on where they left off once it resumes (by
        itself, once a problem's solved). Only held by hand is it so after a restart: storage is
        checked again then (and the disk may be full)."""
        if problem and self.manager.active:
            log.warning("paused %d download(s): %s", len(self.manager.active), problem)
        self.paused, self.reason = True, problem
        self._resumed.clear()
        stop_fetching(None, wholes=True)  # pictures that are files themselves: their downloads
        if not problem:
            await self.store.set_setting("paused", "1")
        self.manager.publish_queue()
        self.manager.solving.held()
        for run in self.manager.active.values():
            run.hold()
        self.wake()  # (for the dispatcher to wait for that, not for a job to start)

    async def resume(self) -> None:
        self.paused, self.reason = False, None
        await self.store.set_setting("paused", "0")
        self._resumed.set()
        self.wake()
        self.manager.publish_queue()

    async def _report_space(self) -> None:
        """Publish the queue's state when the free space changes, as downloads fill it; and
        pause the queue, downloads under way too, as soon as there's too little."""
        free = None
        while True:
            if (state := self.manager.queue_state())["free"] != free:
                free = state["free"]
                self.manager.bus.publish("queue", state)
            if not self.paused and (
                problem := await asyncio.to_thread(storage.problem, self.settings)
            ):
                await self.hold(problem)
            await asyncio.sleep(SPACE_INTERVAL)

    # --- what starts next ---------------------------------------------------------

    def wake(self) -> None:
        """A job may start now, or sooner: the dispatcher looks again."""
        self._wakeup.set()

    async def _dispatch(self) -> None:
        """Start queued jobs as they may: as slots free up, overall and per profile."""
        failures = 0  # in a row: wait longer each time, e.g. while a disk is full
        while not self.manager.stopping:
            try:
                if self.paused and self.reason:  # held for storage: until it's solved
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._resumed.wait(), STORAGE_CHECK_INTERVAL)
                    if self.paused and self.reason and not storage.problem(self.settings):
                        await self.resume()
                elif self.paused:
                    await self._resumed.wait()
                elif problem := storage.problem(self.settings):
                    await self.hold(problem)
                elif job := await self._next_job():
                    self._start(job)
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("dispatcher error")
                failures += 1
                await asyncio.sleep(min(2**failures, 60))

    def _start(self, job: Job) -> None:
        """Run a claimed job in the background."""
        run = self.manager.active[job.id] = Run(self.manager, job)
        task = asyncio.create_task(run.run(), name=f"dlui-job-{job.id}")
        self._running.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            log.error("running a job failed", exc_info=exc)

    async def _claim(self) -> Job | None:
        """Claim the next job that is due, if a slot is free for it: overall and on its
        profile (and that its profile's MEGA quota lets go); not one whose run isn't over, nor any
        while the queue's held, or dl-ui stops. The dispatcher starts it before anything else goes
        on (nothing it awaits comes between): another tool taking its link over meanwhile
        (``Hunches.fall_back``) finds it running, as it is."""
        if self.paused or self.manager.stopping or not self._free():
            return None
        async with self.manager.claiming:
            job = await self.store.claim_next(
                self._full(),
                self.manager.quotas.waiting(),
                tuple(self.manager.active),
                self.manager.solving.solved(),
            )
            if job and (self.paused or self.manager.stopping):  # (as it was claimed: put back)
                job.status, job.started_at, job.attempts = QUEUED, None, job.attempts - 1
                await self.store.save_job(job)
                return None
            return job

    async def start_now(self, job_id: str) -> bool:
        """Start a job that waits, whatever its place in line and however many run: one whose
        captcha the user is there to solve (its link is good for a while alone). Whether it has:
        not in a queue that's held, nor one that isn't there to start."""
        async with self.manager.claiming:
            if self.paused or self.manager.stopping or job_id in self.manager.active:
                return False
            if not (job := await self.store.claim(job_id)):
                return False
            if self.paused or self.manager.stopping:  # (as it was claimed: put back)
                job.status, job.started_at, job.attempts = QUEUED, None, job.attempts - 1
                await self.store.save_job(job)
                return False
            self._start(job)
        return True

    def _full(self) -> list[str]:
        """The proxy profiles that run as many downloads as they may."""
        running = Counter(run.job.proxy_id for run in self.manager.active.values())
        limits = self.profile_max_active
        return [p for p, n in running.items() if p in limits and n >= limits[p]]

    def _free(self) -> bool:
        return len(self.manager.active) < self.max_active

    async def _next_job(self) -> Job | None:
        """Claim the next job that may start, or wait until one may."""
        if job := await self._claim():
            return job
        self._wakeup.clear()
        # Check again after clearing: a job (or stop(), or hold()) may have arrived meanwhile.
        if (job := await self._claim()) or self.manager.stopping or self.paused:
            return job
        timeout, quotas = None, self.manager.quotas
        if self._free():  # (when a retry is due, or a profile's MEGA quota ends)
            solved = self.manager.solving.solved()
            due = await self.store.next_retry(self._full(), quotas.waiting(), solved)
            if dues := [d for d in (due, *quotas.used_up().values()) if d]:
                timeout = (datetime.fromisoformat(min(dues)) - datetime.now(UTC)).total_seconds()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wakeup.wait(), timeout and max(timeout, 1))
        return None
