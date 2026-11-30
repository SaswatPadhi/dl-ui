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
from typing import Any

from dlui.config import Settings
from dlui.downloaders import AUTO, Downloader, JobState, Outcome, Registry, RunContext
from dlui.events import EventBus
from dlui.options import validate_options
from dlui.proxies import DIRECT_ID, ProxyProfile, redact, scrubbed_env
from dlui.runner import run_process
from dlui.store import (
    CANCELLED,
    COMPLETED,
    FAILED,
    FINISHED,
    QUEUED,
    Job,
    Store,
    new_job_id,
    now,
)

log = logging.getLogger(__name__)

EMIT_INTERVAL = 0.5  # seconds between live updates per job
SAVE_INTERVAL = 5.0  # seconds between progress writes to SQLite


class JobError(Exception):
    """A request that can't be applied to a job (maps to HTTP 4xx)."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class _Active:
    job: Job
    state: JobState
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    user_cancelled: bool = False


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
        self._stopping = False

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        await self._remove_orphans()
        requeued = await self.store.requeue_interrupted()
        if requeued:
            log.info("re-queued %d interrupted job(s)", requeued)
        self.paused = await self.store.get_setting("paused") == "1"
        if not self.paused:
            self._resumed.set()
        self._workers = [
            asyncio.create_task(self._worker(), name=f"dlui-worker-{i}")
            for i in range(self.settings.max_concurrent)
        ]

    async def stop(self) -> None:
        """Stop workers; running jobs are interrupted and stay queued."""
        self._stopping = True
        for active in self.active.values():
            active.cancel.set()
        self._resumed.set()
        self._wakeup.set()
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

    def _publish_queue(self) -> None:
        self.bus.publish("queue", self.queue_state())

    async def pause(self, reason: str | None = None) -> None:
        self.paused = True
        self.pause_reason = reason
        self._resumed.clear()
        await self.store.set_setting("paused", "1")
        self._publish_queue()

    async def resume(self) -> None:
        self.paused = False
        self.pause_reason = None
        await self.store.set_setting("paused", "0")
        self._resumed.set()
        self._wakeup.set()
        self._publish_queue()

    # --- jobs API --------------------------------------------------------------

    def job_api(self, job: Job, max_files: int | None = 20) -> dict[str, Any]:
        return job.to_api(self.settings.download_dir, max_files=max_files)

    def _publish_job(self, job: Job) -> None:
        self.bus.publish("job", self.job_api(job))

    async def list_jobs(self) -> list[Job]:
        jobs = await self.store.list_jobs()
        # running jobs: overlay live state that hasn't been saved yet
        for i, job in enumerate(jobs):
            if job.id in self.active:
                jobs[i] = self.active[job.id].job
        return jobs

    async def get_job(self, job_id: str) -> Job:
        if job_id in self.active:
            return self.active[job_id].job
        job = await self.store.get_job(job_id)
        if job is None:
            raise JobError("No such job", 404)
        return job

    def make_job(
        self,
        url: str,
        requested_tool: str,
        downloader: Downloader,
        raw_options: dict[str, Any] | None,
        proxy_id: str,
        cookies: str | None,
    ) -> Job:
        options = validate_options(downloader.options, raw_options)
        return Job(
            id=new_job_id(),
            url=url,
            requested_tool=requested_tool,
            tool=downloader.id,
            options=options,
            proxy_id=proxy_id,
            cookies=cookies,
            title=downloader.initial_title(url, options),
        )

    async def add_jobs(self, jobs: list[Job]) -> None:
        for job in jobs:
            await self.store.add_job(job)
            self._publish_job(job)
        self._wakeup.set()

    async def cancel(self, job_id: str) -> Job:
        if job_id in self.active:
            active = self.active[job_id]
            active.user_cancelled = True
            active.cancel.set()
            return active.job
        job = await self.get_job(job_id)
        if job.status != QUEUED:
            raise JobError("Only queued or running jobs can be cancelled")
        await self.store.update_job(job_id, status=CANCELLED, finished_at=now())
        job.status, job.finished_at = CANCELLED, now()
        self._publish_job(job)
        return job

    async def retry(
        self,
        job_id: str,
        tool: str | None = None,
        proxy_id: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> Job:
        job = await self.get_job(job_id)
        if job.status not in FINISHED:
            raise JobError("Only finished jobs can be retried")
        fields: dict[str, Any] = {}
        if tool and tool != job.tool:
            if tool == AUTO:
                tool = (await asyncio.to_thread(self.registry.resolve, job.url))[0].id
            downloader = self.registry.get(tool)
            fields["tool"] = tool
            fields["options"] = validate_options(downloader.options, options or {})
        elif options is not None:
            fields["options"] = validate_options(self.registry.get(job.tool).options, options)
        if proxy_id is not None:
            fields["proxy_id"] = proxy_id
        fields.update(
            status=QUEUED,
            progress=None,
            stats={},
            error=None,
            exit_code=None,
            started_at=None,
            finished_at=None,
            created_at=now(),  # retried jobs go to the back of the queue
        )
        await self.store.update_job(job_id, **fields)
        job = await self.get_job(job_id)
        self._publish_job(job)
        self._wakeup.set()
        return job

    async def remove(self, job_id: str) -> None:
        if job_id in self.active:
            raise JobError("Cancel the job before removing it")
        if not await self.store.delete_job(job_id):
            raise JobError("No such job", 404)
        self._forget(job_id)
        self.bus.publish("job_removed", {"id": job_id})

    async def clear(self, statuses: tuple[str, ...] = (COMPLETED, CANCELLED)) -> list[str]:
        removed = await self.store.delete_jobs(statuses)
        for job_id in removed:
            self._forget(job_id)
            self.bus.publish("job_removed", {"id": job_id})
        return removed

    async def _remove_orphans(self) -> None:
        """Delete logs and scratch dirs left behind by jobs that no longer exist."""
        known = {job.id for job in await self.store.list_jobs()}
        for log_file in self.settings.logs_dir.glob("*.log"):
            if log_file.stem not in known:
                self._forget(log_file.stem)
        for job_dir in self.settings.jobs_dir.iterdir():
            if job_dir.is_dir() and job_dir.name not in known:
                self._forget(job_dir.name)

    def _forget(self, job_id: str) -> None:
        """Delete a removed job's log and scratch directory (never its files)."""
        with contextlib.suppress(OSError):
            (self.settings.logs_dir / f"{job_id}.log").unlink()
        shutil.rmtree(self.settings.jobs_dir / job_id, ignore_errors=True)

    # --- workers ---------------------------------------------------------------

    def _storage_problem(self) -> str | None:
        """Why downloads can't start right now (or None if they can)."""
        target = self.settings.download_dir
        if not os.access(target, os.W_OK | os.X_OK):
            return (
                f"Can't write to {target}. Check the folder's owner and permissions "
                "(or DOCKER_UID/DOCKER_GID), then resume."
            )
        if self.settings.min_free_gb <= 0:
            return None
        try:
            free = shutil.disk_usage(target).free
        except OSError:
            return None
        if free < self.settings.min_free_gb * 1024**3:
            return (
                f"Less than {self.settings.min_free_gb:g} GB free in {target}. "
                "Free up space, then resume."
            )
        return None

    async def _worker(self) -> None:
        while not self._stopping:
            try:
                if self.paused:
                    await self._resumed.wait()
                    continue
                problem = self._storage_problem()
                if problem:
                    await self.pause(problem)
                    continue
                job = await self._next_job()
                if job is None:
                    continue
                if self._stopping:  # shutdown began while claiming: put it back
                    await self.store.update_job(job.id, status=QUEUED, started_at=None)
                    break
                await self._run(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("worker error")
                await asyncio.sleep(1)

    async def _next_job(self) -> Job | None:
        """Claim the next queued job, or wait until one may be available."""
        job = await self.store.claim_next()
        if job is not None:
            return job
        self._wakeup.clear()
        # Re-check after clearing: a job (or stop()) may have arrived meanwhile.
        job = await self.store.claim_next()
        if job is None and not self._stopping:
            await self._wakeup.wait()
        return job

    async def _resolve_context(self, job: Job) -> tuple[Downloader, RunContext]:
        if job.tool not in self.registry:
            raise JobError(f"Unknown tool {job.tool!r}")
        downloader = self.registry.get(job.tool)
        proxy: ProxyProfile | None = None
        if job.proxy_id != DIRECT_ID:
            proxy = await self.store.get_proxy(job.proxy_id)
            if proxy is None:
                raise JobError(f"Proxy profile {job.proxy_id!r} no longer exists")
        cookies = None
        if job.cookies:
            cookies = self.settings.cookies_dir / job.cookies
            if not cookies.is_file():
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
        return downloader, ctx

    async def _run(self, job: Job) -> None:
        state = JobState(title=job.title)
        active = _Active(job=job, state=state)
        self.active[job.id] = active
        self._publish_job(job)
        self._publish_queue()

        returncode: int | None = None
        try:
            downloader, ctx = await self._resolve_context(job)
            outcome, returncode = await self._execute(job, active, downloader, ctx)
        except JobError as exc:
            outcome = Outcome(ok=False, error=str(exc))
        except FileNotFoundError as exc:
            outcome = Outcome(ok=False, error=f"{exc.filename or 'tool'} is not installed")
        except Exception as exc:
            log.exception("job %s crashed", job.id)
            outcome = Outcome(ok=False, error=f"Internal error: {exc}")
        finally:
            self.active.pop(job.id, None)

        if active.cancel.is_set():
            interrupted = self._stopping and not active.user_cancelled
            status = QUEUED if interrupted else CANCELLED
        else:
            status = COMPLETED if outcome.ok else FAILED

        job.status = status
        job.title = state.title or (os.path.basename(state.files[0]) if state.files else job.title)
        job.progress = 100.0 if status == COMPLETED else state.progress
        job.stats = state.stats
        if state.file_count:
            job.files, job.file_count = state.files, state.file_count
        job.error = None if status in (COMPLETED, QUEUED) else (outcome.error or "Cancelled")
        if status == CANCELLED:
            job.error = None
        job.exit_code = returncode
        job.finished_at = None if status == QUEUED else now()
        await self.store.update_job(
            job.id,
            status=job.status,
            title=job.title,
            progress=job.progress,
            stats=job.stats,
            files=job.files,
            file_count=job.file_count,
            error=job.error,
            exit_code=job.exit_code,
            finished_at=job.finished_at,
        )
        self._publish_job(job)
        self._publish_queue()

    async def _execute(
        self, job: Job, active: _Active, downloader: Downloader, ctx: RunContext
    ) -> tuple[Outcome, int]:
        state = active.state
        argv = downloader.build_command(job.url, job.options, ctx)
        log_path = self.settings.logs_dir / f"{job.id}.log"
        last_emit = last_save = time.monotonic()

        with log_path.open("a", encoding="utf-8", buffering=1) as log_file:
            via = ctx.proxy.name if ctx.proxy else "Direct"
            command = shlex.join(arg.replace("\n", "\\n") for arg in argv)
            log_file.write(
                f"\n=== attempt {job.attempts} · {now()} · {downloader.name} · via {via}\n"
                f"$ {redact(command)}\n"
            )

            async def on_line(line: str, stream: str) -> None:
                nonlocal last_emit, last_save
                verdict = downloader.parse_line(line, stream, state, ctx)
                if isinstance(verdict, str):
                    log_file.write(redact(verdict) + "\n")
                elif not verdict:
                    log_file.write(redact(line) + "\n")
                if not state.dirty:
                    return
                tick = time.monotonic()
                if tick - last_emit < EMIT_INTERVAL:
                    return
                last_emit = tick
                state.dirty = False
                self._apply_state(job, state)
                self._publish_job(job)
                if tick - last_save >= SAVE_INTERVAL:
                    last_save = tick
                    await self.store.update_job(
                        job.id,
                        title=job.title,
                        progress=job.progress,
                        stats=job.stats,
                        file_count=job.file_count,
                    )

            returncode = await run_process(
                argv,
                cwd=ctx.job_dir,
                env=scrubbed_env(dict(os.environ)),
                on_line=on_line,
                cancel=active.cancel,
            )
            outcome = downloader.finish(returncode, state, ctx)
            log_file.write(
                f"=== exit code {returncode}"
                + ("" if outcome.ok else f" · {redact(outcome.error or 'failed')}")
                + "\n"
            )
        self._apply_state(job, state)
        return outcome, returncode

    @staticmethod
    def _apply_state(job: Job, state: JobState) -> None:
        job.title = state.title or job.title
        job.progress = state.progress
        job.stats = dict(state.stats)
        job.files = list(state.files) or job.files
        job.file_count = state.file_count or job.file_count
