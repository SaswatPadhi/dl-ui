"""The job manager: queue, worker pool and per-job lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from dlui.config import Settings
from dlui.downloaders import AUTO, Downloader, Item, JobState, Outcome, Registry, RunContext
from dlui.errors import UserError
from dlui.events import EventBus
from dlui.proxies import DIRECT_ID, redact, scrubbed_env
from dlui.runner import run_process
from dlui.store import (
    CANCELLED,
    COMPLETED,
    FAILED,
    PAUSED,
    QUEUED,
    Job,
    Store,
    new_job_id,
    now,
)

log = logging.getLogger(__name__)

EMIT_INTERVAL = 0.5  # seconds between live updates per job
SAVE_INTERVAL = 5.0  # seconds between progress writes to SQLite
# A failure that isn't permanent (see Downloader.is_permanent) is retried after
# these delays, so a job runs at most len(RETRY_DELAYS) + 1 times by itself.
RETRY_DELAYS = (60, 300, 1800)
MAX_LISTINGS = 2  # file listings that run at the same time


class JobError(UserError):
    """A request that doesn't fit the job's current state."""

    status = 409


@dataclass
class _Active:
    job: Job
    state: JobState
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    user_cancelled: bool = False
    paused: bool = False  # stopped by a pause, not a cancel


class JobManager:
    def __init__(self, settings: Settings, store: Store, registry: Registry, bus: EventBus) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry
        self.bus = bus
        self.active: dict[str, _Active] = {}
        self.paused = False
        self.pause_reason: str | None = None
        self._wakeup = asyncio.Event()
        self._resumed = asyncio.Event()
        self._workers: list[asyncio.Task] = []
        self._listings: set[asyncio.Task] = set()
        self._listing_slots = asyncio.Semaphore(MAX_LISTINGS)
        self._stopping = False

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        await self._remove_orphans()
        if requeued := await self.store.requeue_interrupted():
            log.info("re-queued %d interrupted job(s)", requeued)
        self.paused = await self.store.get_setting("paused") == "1"
        if not self.paused:
            self._resumed.set()
        self._workers = [
            asyncio.create_task(self._worker(), name=f"dlui-worker-{i}")
            for i in range(self.settings.max_concurrent)
        ]
        for job in await self.store.list_jobs():  # listings cut short by a restart
            if job.listing and job.listing["state"] == "listing":
                self._list(job)

    async def stop(self) -> None:
        """Stop workers; running jobs are interrupted and stay queued."""
        self._stopping = True
        for active in self.active.values():
            active.cancel.set()
        self._resumed.set()
        self._wakeup.set()
        for task in self._listings:
            task.cancel()
        if self._workers:
            _, pending = await asyncio.wait(self._workers, timeout=20)
            for task in pending:
                task.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)

    # --- queue state -----------------------------------------------------------

    def queue_state(self) -> dict[str, Any]:
        return {
            "paused": self.paused,
            "reason": self.pause_reason,
            "running": len(self.active),
            "slots": self.settings.max_concurrent,
        }

    async def pause_queue(self, reason: str | None = None) -> None:
        self.paused, self.pause_reason = True, reason
        self._resumed.clear()
        await self.store.set_setting("paused", "1")
        self.bus.publish("queue", self.queue_state())

    async def resume_queue(self) -> None:
        self.paused, self.pause_reason = False, None
        await self.store.set_setting("paused", "0")
        self._resumed.set()
        self._wakeup.set()
        self.bus.publish("queue", self.queue_state())

    # --- jobs API --------------------------------------------------------------

    def job_api(self, job: Job, max_files: int | None = 20) -> dict[str, Any]:
        return job.to_api(self.settings.download_dir, max_files=max_files)

    async def _save(self, job: Job) -> None:
        await self.store.save_job(job)
        self.bus.publish("job", self.job_api(job))

    async def list_jobs(self) -> list[Job]:
        # Running jobs: their live state may not be saved yet.
        return [
            self.active[j.id].job if j.id in self.active else j
            for j in await self.store.list_jobs()
        ]

    async def get_job(self, job_id: str) -> Job:
        if job_id in self.active:
            return self.active[job_id].job
        if job := await self.store.get_job(job_id):
            return job
        raise JobError("No such job", 404)

    def make_job(
        self,
        url: str,
        requested_tool: str,
        downloader: Downloader,
        raw_options: dict[str, Any] | None,
        proxy_id: str,
        cookies: str | None,
        paused: bool = False,
    ) -> Job:
        options = downloader.validate(raw_options)
        return Job(
            id=new_job_id(),
            url=url,
            requested_tool=requested_tool,
            tool=downloader.id,
            options=options,
            proxy_id=proxy_id,
            cookies=cookies,
            title=downloader.initial_title(url, options),
            status=PAUSED if paused else QUEUED,
        )

    async def add_jobs(self, jobs: list[Job]) -> None:
        for job in jobs:
            await self.store.add_job(job)
            if job.status == PAUSED:
                self._list(job)
            self.bus.publish("job", self.job_api(job))
        self._wakeup.set()

    async def pause_job(self, job_id: str) -> Job:
        """Hold a job until it is resumed; a running one stops, keeping partial files."""
        if active := self.active.get(job_id):
            active.paused = True
            active.cancel.set()  # _run() marks the job paused once the tool has stopped
            return active.job
        job = await self.get_job(job_id)
        if job.status not in (QUEUED, PAUSED):
            raise JobError("Only queued or running jobs can be paused")
        job.status, job.retry_at = PAUSED, None
        self._list(job)
        await self._save(job)
        return job

    async def resume_job(self, job_id: str) -> Job:
        job = await self.get_job(job_id)
        if job.status != PAUSED:
            raise JobError("Only paused jobs can be resumed")
        job.status, job.error, job.attempts = QUEUED, None, 0
        await self._save(job)
        self._wakeup.set()
        return job

    async def items(self, job_id: str) -> list[Item]:
        await self.get_job(job_id)
        return await self.store.list_items(job_id)

    async def select(self, job_id: str, selected: set[int]) -> Job:
        """Choose which listed items to download (downloaded ones can't change)."""
        job = await self.get_job(job_id)
        if job_id in self.active:
            raise JobError("Pause the job to change which files it downloads")
        if not job.listing or job.listing["state"] != "ready":
            raise JobError("The job's files aren't listed")
        await self.store.select_items(job_id, selected)
        return await self._set_listing(job_id, job.listing | await self.store.item_counts(job_id))

    async def cancel(self, job_id: str) -> Job:
        if active := self.active.get(job_id):
            active.user_cancelled = True
            active.cancel.set()
            return active.job
        job = await self.get_job(job_id)
        if job.status not in (QUEUED, PAUSED):
            raise JobError("Only queued, paused or running jobs can be cancelled")
        job.status, job.retry_at, job.finished_at = CANCELLED, None, now()
        await self._save(job)
        return job

    async def retry(
        self,
        job_id: str,
        tool: str | None = None,
        proxy_id: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> Job:
        job = await self.get_job(job_id)
        if job.status not in (COMPLETED, FAILED, CANCELLED):
            raise JobError("Only finished jobs can be retried")
        if tool == AUTO:
            tool = (await asyncio.to_thread(self.registry.resolve, job.url)).id
        if tool and tool != job.tool:
            job.tool, job.options = tool, self.registry.get(tool).validate(options)
            job.listing = None  # listings are specific to the tool
            await self.store.save_items(job.id, [])
        elif options is not None:
            job.options = self.registry.get(job.tool).validate(options)
        job.proxy_id = proxy_id or job.proxy_id
        job.status, job.progress, job.stats, job.error, job.exit_code = QUEUED, None, {}, None, None
        job.attempts, job.retry_at, job.started_at, job.finished_at = 0, None, None, None
        job.created_at = now()  # retried jobs go to the back of the queue
        await self._save(job)
        self._wakeup.set()
        return job

    async def remove(self, job_id: str) -> None:
        if job_id in self.active:
            raise JobError("Cancel the job before removing it")
        if not await self.store.delete_job(job_id):
            raise JobError("No such job", 404)
        self._forget(job_id)

    async def clear(self) -> list[str]:
        removed = await self.store.delete_finished()
        for job_id in removed:
            self._forget(job_id)
        return removed

    async def _remove_orphans(self) -> None:
        """Delete logs and scratch dirs left behind by jobs that no longer exist."""
        known = {job.id for job in await self.store.list_jobs()}
        found = {f.stem for f in self.settings.logs_dir.glob("*.log")}
        found |= {d.name for d in self.settings.jobs_dir.iterdir() if d.is_dir()}
        for job_id in found - known:
            self._forget(job_id)

    def _forget(self, job_id: str) -> None:
        """Delete a removed job's log and scratch directory (never its files)."""
        with contextlib.suppress(OSError):
            (self.settings.logs_dir / f"{job_id}.log").unlink()
        shutil.rmtree(self.settings.jobs_dir / job_id, ignore_errors=True)
        self.bus.publish("job_removed", {"id": job_id})

    # --- workers ---------------------------------------------------------------

    def _storage_problem(self) -> str | None:
        """Why downloads can't start right now (or None if they can)."""
        target, min_free = self.settings.download_dir, self.settings.min_free_gb
        if not os.access(target, os.W_OK | os.X_OK):
            return (
                f"Can't write to {target}. Check the folder's owner and permissions "
                "(or DOCKER_UID/DOCKER_GID), then resume."
            )
        with contextlib.suppress(OSError):
            if min_free > 0 and shutil.disk_usage(target).free < min_free * 1024**3:
                return f"Less than {min_free:g} GB free in {target}. Free up space, then resume."
        return None

    async def _worker(self) -> None:
        while not self._stopping:
            try:
                if self.paused:
                    await self._resumed.wait()
                elif problem := self._storage_problem():
                    await self.pause_queue(problem)
                elif job := await self._next_job():
                    if self._stopping:  # shutdown began while claiming: put it back
                        job.status, job.started_at = QUEUED, None
                        await self.store.save_job(job)
                        break
                    await self._run(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("worker error")
                await asyncio.sleep(1)

    async def _next_job(self) -> Job | None:
        """Claim the next job that is due, or wait until one may be."""
        if job := await self.store.claim_next():
            return job
        self._wakeup.clear()
        # Check again after clearing: a job (or stop()) may have arrived meanwhile.
        if (job := await self.store.claim_next()) or self._stopping:
            return job
        timeout = None
        if due := await self.store.next_retry():
            timeout = (datetime.fromisoformat(due) - datetime.now(UTC)).total_seconds()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wakeup.wait(), timeout and max(timeout, 1))
        return None

    async def _context(self, job: Job) -> tuple[Downloader, RunContext]:
        if job.tool not in self.registry:
            raise JobError(f"Unknown tool {job.tool!r}")
        proxy = None
        if job.proxy_id != DIRECT_ID and not (proxy := await self.store.get_proxy(job.proxy_id)):
            raise JobError(f"Proxy profile {job.proxy_id!r} no longer exists")
        cookies = self.settings.cookies_dir / job.cookies if job.cookies else None
        if cookies and not cookies.is_file():
            raise JobError(f"Cookies file {job.cookies!r} not found")
        job_dir = self.settings.jobs_dir / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        ctx = RunContext(
            url=job.url,
            download_dir=self.settings.download_dir,
            config_dir=self.settings.config_dir,
            job_dir=job_dir,
            proxy=proxy,
            cookies=cookies,
        )
        return self.registry.get(job.tool), ctx

    async def _run(self, job: Job) -> None:
        active = self.active[job.id] = _Active(job, JobState(title=job.title))
        self.bus.publish("job", self.job_api(job))
        self.bus.publish("queue", self.queue_state())
        returncode = None
        try:
            downloader, ctx = await self._context(job)
            if job.listing and job.listing["state"] == "ready":
                ctx.selection = await self.store.list_items(job.id, pending=True)
            if ctx.selection == []:
                outcome = Outcome(ok=True)  # all chosen files are downloaded already
            else:
                try:
                    outcome, returncode = await self._execute(job, active, downloader, ctx)
                finally:
                    await self._mark_done(job, downloader.done_keys(ctx))
        except JobError as exc:
            outcome = Outcome(ok=False, error=str(exc), permanent=True)
        except FileNotFoundError as exc:
            error = f"{exc.filename or 'The tool'} is not installed"
            outcome = Outcome(ok=False, error=error, permanent=True)
        except Exception as exc:
            log.exception("job %s crashed", job.id)
            outcome = Outcome(ok=False, error=f"Internal error: {exc}", permanent=True)
        finally:
            del self.active[job.id]

        self._apply_state(job, active.state)
        job.exit_code, job.error = returncode, None
        if active.paused:
            job.status = PAUSED
            self._list(job)
        elif active.cancel.is_set():
            # Jobs interrupted by a shutdown run again on the next start.
            interrupted = self._stopping and not active.user_cancelled
            job.status = QUEUED if interrupted else CANCELLED
        elif outcome.ok:
            job.status, job.progress = COMPLETED, 100.0
        elif not outcome.permanent and job.attempts <= len(RETRY_DELAYS):
            job.status, job.error = QUEUED, outcome.error
            job.retry_at = now(RETRY_DELAYS[job.attempts - 1])
        else:
            job.status, job.error = FAILED, outcome.error
        job.finished_at = None if job.status in (QUEUED, PAUSED) else now()
        await self._save(job)
        self.bus.publish("queue", self.queue_state())
        if job.retry_at:
            self._wakeup.set()  # idle workers: recompute when the next retry is due

    async def _mark_done(self, job: Job, keys: set[str]) -> None:
        if job.listing and job.listing["state"] == "ready":
            await self.store.mark_done(job.id, keys)
            job.listing |= await self.store.item_counts(job.id)

    def _list(self, job: Job) -> None:
        """List the job's files in the background, unless they are listed already."""
        tool = self.registry.get(job.tool) if job.tool in self.registry else None
        if not tool or not tool.can_list or (job.listing and job.listing["state"] == "ready"):
            return
        job.listing = {"state": "listing"}
        task = asyncio.create_task(self._listing(job.id, tool))
        self._listings.add(task)
        task.add_done_callback(self._listings.discard)

    async def _listing(self, job_id: str, downloader: Downloader) -> None:
        async with self._listing_slots:
            try:
                job = await self.get_job(job_id)
                _, ctx = await self._context(job)
                items = await downloader.list_items(
                    job.url, job.options, ctx, lambda argv: self._capture(job_id, argv, ctx)
                )
                if items == []:
                    raise UserError("No files found")
                listing = None  # unless the tool listed something
                if items:
                    done = downloader.done_keys(ctx)
                    for item in items:
                        item.done = item.key in done
                    await self.store.save_items(job_id, items)
                    listing = {"state": "ready"} | await self.store.item_counts(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not isinstance(exc, UserError):
                    log.exception("listing job %s failed", job_id)
                listing = {"state": "error", "error": str(exc)}
            with contextlib.suppress(JobError):  # unless the job was removed meanwhile
                await self._set_listing(job_id, listing)

    async def _set_listing(self, job_id: str, listing: dict[str, Any] | None) -> Job:
        """Save a job's listing (only that: the job may change meanwhile) and publish it."""
        await self.store.set_listing(job_id, listing)
        job = await self.get_job(job_id)
        job.listing = listing
        self.bus.publish("job", self.job_api(job))
        return job

    async def _capture(self, job_id: str, argv: list[str], ctx: RunContext) -> str:
        """Run a listing command; return its output (errors go to the job log)."""
        log_path = self.settings.logs_dir / f"{job_id}.log"
        with log_path.open("a", encoding="utf-8") as log_file:
            command = redact(shlex.join(argv))
            log_file.write(f"\n=== listing files · {now()}\n$ {command}\n")
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=ctx.job_dir,
                env=scrubbed_env(dict(os.environ)),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await proc.communicate()
            except asyncio.CancelledError:
                proc.kill()
                raise
            errors = redact(err.decode("utf-8", "replace")).strip()
            log_file.write(f"{errors}\n=== exit code {proc.returncode}\n" if errors else "")
        if proc.returncode and not out.strip():
            last = errors.splitlines()[-1] if errors else f"exit code {proc.returncode}"
            raise UserError(f"Couldn't list the files: {last.removeprefix('ERROR: ')}")
        return out.decode("utf-8", "replace")

    async def _execute(
        self, job: Job, active: _Active, downloader: Downloader, ctx: RunContext
    ) -> tuple[Outcome, int]:
        state = active.state
        argv = downloader.build_command(job.url, job.options, ctx)
        last_emit = last_save = time.monotonic()

        log_path = self.settings.logs_dir / f"{job.id}.log"
        with log_path.open("a", encoding="utf-8", buffering=1) as log_file:
            via = ctx.proxy.name if ctx.proxy else "Direct"
            command = redact(shlex.join(arg.replace("\n", "\\n") for arg in argv))
            log_file.write(f"\n=== attempt {job.attempts} · {now()} · {downloader.name}")
            log_file.write(f" · via {via}\n$ {command}\n")

            async def on_line(line: str, stream: str) -> None:
                nonlocal last_emit, last_save
                verdict = downloader.parse_line(line, stream, state, ctx)
                if verdict is not True:  # True: progress noise, kept out of the log
                    log_file.write(redact(verdict if isinstance(verdict, str) else line) + "\n")
                tick = time.monotonic()
                if not state.dirty or tick - last_emit < EMIT_INTERVAL:
                    return
                last_emit, state.dirty = tick, False
                self._apply_state(job, state)
                if tick - last_save >= SAVE_INTERVAL:
                    last_save = tick
                    await self._save(job)
                else:
                    self.bus.publish("job", self.job_api(job))

            returncode = await run_process(
                argv,
                cwd=ctx.job_dir,
                env=scrubbed_env(dict(os.environ)),
                on_line=on_line,
                cancel=active.cancel,
            )
            outcome = downloader.finish(returncode, state, ctx)
            error = "" if outcome.ok else f" · {redact(outcome.error or 'failed')}"
            log_file.write(f"=== exit code {returncode}{error}\n")
        return outcome, returncode

    @staticmethod
    def _apply_state(job: Job, state: JobState) -> None:
        job.title = state.title or job.title
        job.progress = state.progress
        job.stats = dict(state.stats)
        job.files = list(state.files) or job.files
        job.file_count = state.file_count or job.file_count
