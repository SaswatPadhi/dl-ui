"""What a running download's tool is writing, and its run without a file of those that's deleted: by
dl-ui (the page's Delete), or under it, by anything (a shell, a file manager)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import TYPE_CHECKING

from dlui.downloaders import Item
from dlui.errors import JobError, UserError

if TYPE_CHECKING:
    from dlui.queue.runs import Run

log = logging.getLogger(__name__)

STOP_WAIT = 15.0  # s: for a tool to stop writing a file that's being deleted (its grace is 10 s)
NOTE_AGAIN = 3.0  # s: where a running tool writes, asked again so often while it says nowhere


def _vanished(writing: dict[str, int | None]) -> dict[str, int | None]:
    """Those of the files a tool was writing that aren't there anymore."""
    return {path: idx for path, idx in writing.items() if not os.path.lexists(path)}


def _really(writing: dict[str, int | None]) -> dict[str, int | None]:
    """The files a tool writes that are there, by where they really are (as /proc names them)."""
    return {os.path.realpath(p): idx for p, idx in writing.items() if os.path.lexists(p)}


def _open_deleted(group: int) -> set[str]:
    """The files that the processes of a process group (a tool's) have open, deleted since:
    where each was, as /proc says (really)."""
    found = set()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as stat_file:
                said = stat_file.read()
            # pid (comm) state ppid pgrp ...: its name may have spaces and parentheses
            if int(said[said.rfind(b")") + 2 :].split()[2]) != group:
                continue
            fds = os.listdir(f"/proc/{name}/fd")
        except (OSError, ValueError, IndexError):  # (gone meanwhile)
            continue
        for fd in fds:
            with contextlib.suppress(OSError):
                if (target := os.readlink(f"/proc/{name}/fd/{fd}")).endswith(" (deleted)"):
                    found.add(target.removesuffix(" (deleted)"))
    return found


class Writing:
    """The files a run's tool is writing: its partial files, each with its item's number (None: a
    job not listed, its one file; or a file not listed yet)."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.manager = run.manager
        self.store = run.manager.store
        self.commands = run.manager.commands
        # As noted while they're there (``look``): each file's real path, with its item; the keys
        # of the files the tool was on then; and when (monotonic)
        self.noted: dict[str, int | None] = {}
        self._keys: tuple[str, ...] = ()
        self._at = 0.0

    def tool_starts(self) -> None:
        """Its tool runs (again): what the last run wrote no longer counts."""
        self.noted, self._keys = {}, ()

    async def now(self) -> dict[str, int | None]:
        """The files its tool is writing now (as it writes them), each with its item: none while
        it doesn't run."""
        run = self.run
        if run.finishing or not run.tool_running:
            return {}
        state, job = run.state, run.job
        tool = self.manager.registry.find(job.tool)
        if not tool:
            return {}
        ctx = self.commands.on_disk(job)
        keys = [key for key in state.stats.get("downloading") or () if isinstance(key, str)]
        found: dict[str, int | None] = {}
        if not keys:
            if isinstance(partial := state.stats.get("partial"), str):
                found[partial] = None  # (curl's)
            return found
        items = await self.store.undone(job.id, set(keys))
        for item in items or [Item(key=keys[0], name="")]:  # (a file not listed yet: by its key)
            if path := await asyncio.to_thread(tool.partial, ctx, item, state):
                found[path] = item.idx if items else None
        return found

    async def stop(self, idxs: set[int | None], why: str) -> None:
        """Files its tool is writing, about to be deleted: no longer (``_drop``), once it has
        stopped, so that it doesn't write into what's deleted. A UserError (409) if it didn't in
        time."""
        ran = self.run.runs
        await self._drop(idxs, why)
        await self._stopped(ran)

    async def look(self) -> None:
        """Its files deleted as its tool writes them (by anything: a shell, a file manager): no
        longer chosen (``_drop``). Where it writes is noted while it's there; once it isn't,
        whether the tool has it open still, deleted (/proc says), tells deleted from done (renamed
        as it's whole), or left (a format merged, say)."""
        state = self.run.state
        keys = tuple(k for k in state.stats.get("downloading") or () if isinstance(k, str))
        vanished = await asyncio.to_thread(_vanished, self.noted)
        if (
            keys == self._keys
            and not vanished
            and (self.noted or time.monotonic() - self._at < NOTE_AGAIN)
        ):
            return
        lost = set()
        if vanished and (pid := getattr(state, "pid", None)):
            deleted = await asyncio.to_thread(_open_deleted, pid)
            lost = {idx for path, idx in vanished.items() if path in deleted}
        if lost and not self.run.told_to_stop.is_set():
            gone = ", ".join(sorted(os.path.basename(p) for p in vanished))
            await self._drop(lost, f"{gone}: deleted as it was being downloaded")
            self.noted, self._keys = {}, ()
            return
        self.noted = await asyncio.to_thread(_really, await self.now())
        self._keys, self._at = keys, time.monotonic()

    async def _drop(self, idxs: set[int | None], why: str) -> None:
        """Files its tool is writing, deleted (or about to be): no longer chosen, and its tool
        runs again without them; a job not listed (or whose file isn't listed yet), cancelled. As
        its log says."""
        job_id = self.run.job.id
        with contextlib.suppress(OSError):
            await asyncio.to_thread(self.commands.log_line, job_id, f"{why}: no longer chosen")
        log.info("job %s: %s", job_id, why)
        if None in idxs:
            with contextlib.suppress(JobError):
                await self.manager.cancel(job_id)
            return
        items = await self.store.list_items(job_id)
        chosen = {item.idx for item in items if item.selected and not item.done}
        await self.store.select_items(job_id, chosen - idxs)
        self.run.restart()
        with contextlib.suppress(JobError):
            await self.manager.listings.recount(job_id)

    async def _stopped(self, ran: int) -> None:
        """Wait for its tool, told to stop (to run again, or cancelled), to have: its run after
        ``ran`` ended (its processes gone), or the job's. UserError (409) if it didn't within
        STOP_WAIT."""
        deadline = time.monotonic() + STOP_WAIT
        while self.run.tool_running and self.run.runs == ran:
            if time.monotonic() > deadline:
                raise UserError("Its download didn't stop writing it: try again in a moment", 409)
            await asyncio.sleep(0.05)
