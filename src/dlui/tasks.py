"""Jobs' background work, as the running tasks window shows it: what each is on, its stages, and how
much of each waits to start."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from dlui.errors import JobError

if TYPE_CHECKING:
    from dlui.queue import JobManager

# A job's download, and its background work, by kind, as the running tasks window shows them
DOWNLOAD = "download"
FILES, SIZES, PICTURES, CLIPS, TITLE = "files", "sizes", "pictures", "clips", "title"


@dataclass
class Task:
    """A piece of a job's background work, as the running tasks window shows it: what it's
    on, and when it began (None while it waits its turn). ``stop`` stops it: it's done again
    when it's needed (a job's files, when they're asked for, say)."""

    id: str
    job_id: str
    kind: str  # FILES, SIZES, PICTURES, CLIPS or TITLE (DOWNLOAD: running_tasks() adds those)
    what: str
    stop: Callable[[], object]
    began: float | None = None  # time.time()


def done_by(doing: dict[str, object], job_id: str, me: object) -> None:
    """Mark ``job_id``'s work in ``doing`` done, if it's ``me``'s: one stopped, ending after its
    replacement began, leaves the replacement's mark."""
    if doing.get(job_id) is me:
        del doing[job_id]


def track(tasks: dict[str, asyncio.Task], job_id: str, work: Coroutine[Any, Any, None]) -> None:
    """Run ``work`` in the background as ``tasks[job_id]``, until it ends."""
    task = tasks[job_id] = asyncio.create_task(work)
    task.add_done_callback(lambda done: tasks.pop(job_id) if tasks.get(job_id) is done else None)


class Tasks:
    """Jobs' background work under way, or waiting its turn (but pictures, which thumbs keeps); its
    stages, that can stop alone (the stages after them going on); and how much of each waits to
    start (``waiting``)."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.under_way: dict[str, Task] = {}
        self.waiting: dict[tuple[str, str], Callable[[], int]] = {}
        self._ids = itertools.count(1)
        self._stages: dict[tuple[str, str], asyncio.Task[None]] = {}

    @contextlib.contextmanager
    def doing(
        self, job_id: str, kind: str, what: str, stop: Callable[[], object]
    ) -> Iterator[Task]:
        """Show ``what`` a job has under way among the running tasks, while in the block: as
        waiting its turn until its ``began`` is set. ``stop`` stops it."""
        task = Task(str(next(self._ids)), job_id, kind, what, stop)
        self.under_way[task.id] = task
        try:
            yield task
        finally:
            del self.under_way[task.id]

    async def stage(self, job_id: str, kind: str, work: Coroutine[Any, Any, None]) -> None:
        """A stage of a job's background work, in a task of its own: stopped alone (from the
        running tasks), the stages after it go on."""
        stage = self._stages[job_id, kind] = asyncio.create_task(work)
        try:
            await stage
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise  # all of the job's background work stopped
            with contextlib.suppress(JobError):  # (no longer looking up its sizes, say)
                self.manager.publish(await self.manager.get_job(job_id))
        finally:
            if self._stages.get((job_id, kind)) is stage:  # (else another's begun since: its own)
                del self._stages[job_id, kind]
                self.waiting.pop((job_id, kind), None)

    def stop(self, job_id: str, kind: str) -> None:
        """Stop a job's work of a ``kind``: its stage, and each task of it."""
        if stage := self._stages.get((job_id, kind)):
            stage.cancel()
        for task in [t for t in self.under_way.values() if (t.job_id, t.kind) == (job_id, kind)]:
            task.stop()
