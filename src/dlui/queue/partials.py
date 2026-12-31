"""The partial files of removed downloads: an unfinished one's held for a while, hidden beside where
they were, for a download of the same link with the same tool to carry on from; a finished one's
(it shouldn't have any) deleted."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from dlui import safefs
from dlui.downloaders import Downloader, Item, JobState
from dlui.downloaders.base import host_folder
from dlui.downloaders.matchers import same_key
from dlui.store import CANCELLED, COMPLETED, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

# An unfinished download's partial files, as it's removed, are held, hidden beside where they were
# (named HELD and a token), for some days (Settings': ``Keep.partials``): a download of the same
# link with the same tool carries on from them. What's been held that long is deleted every
# HOLD_INTERVAL seconds.
HELD = ".dl-ui-held-"
HOLD_INTERVAL = 3600.0


def _hide(path: str, root: Path, hidden: str | None = None) -> str | None:
    """A partial file (a regular file in the downloads, ``root``: not a link, nor anything out of
    them) renamed beside itself, hidden: ``hidden``'s name if that's free, else a new one
    (``.dl-ui-held-<token>``). Where it is now; None if it isn't there, or can't be renamed."""
    file = Path(path)
    name = Path(hidden).name if hidden else f"{HELD}{secrets.token_hex(6)}"
    try:
        with safefs.folder(file.parent, root, safefs.LINKS) as at:
            if not stat.S_ISREG(os.stat(file.name, dir_fd=at, follow_symlinks=False).st_mode):
                return None
            try:
                safefs.rename_new(at, file.name, at, name)
            except FileExistsError:  # (the name it had before: taken meanwhile)
                name = f"{HELD}{secrets.token_hex(6)}"
                safefs.rename_new(at, file.name, at, name)
    except (OSError, ValueError):  # (gone, or out of the downloads, say)
        log.debug("Could not set aside %s", path, exc_info=True)
        return None
    return str(file.parent / name)


def _unhide(hidden: str, path: str, root: Path) -> tuple[int, int] | bool:
    """A held file (``_hide``) put back where it was, never over anything there: its size and
    time (in nanoseconds) then; False if it stays hidden (something is there now, or it can't be
    renamed), True if it isn't held anymore (gone)."""
    file = Path(path)
    try:
        with safefs.folder(file.parent, root, safefs.LINKS) as at:
            safefs.rename_new(at, Path(hidden).name, at, file.name)
            info = os.stat(file.name, dir_fd=at, follow_symlinks=False)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return True
        log.warning("Could not restore %s: %s", path, exc)
        return False
    except ValueError:  # (out of the downloads: never held there)
        return True
    return info.st_size, info.st_mtime_ns


def _drop_held(hidden: str, root: Path) -> None:
    """A held file purged, or a finished download's partial file: a regular file alone (never
    through a link)."""
    try:
        info = safefs.lstat(Path(hidden), root, safefs.LINKS)
        if info is not None and stat.S_ISREG(info.st_mode):
            safefs.unlink(Path(hidden), root, safefs.LINKS)
    except (OSError, ValueError):
        log.debug("Could not delete %s", hidden, exc_info=True)


class Partials:
    """Removed downloads' partial files, held (``tidy``): hidden, put back for a run, hidden again
    and deleted one at a time."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        self._holding = asyncio.Lock()

    async def start(self) -> None:
        """Held files a run had put back as dl-ui stopped: hidden again, if they're as they were."""
        await self.hide_again(
            [
                (r["path"], r["size"], r["mtime"])
                for r in await self.store.held()
                if r["size"] is not None
            ]
        )

    async def undone(self, job_id: str) -> list[Item]:
        """A job's listed files that aren't downloaded (chosen or not): those it may have left
        partial files of."""
        return [item for item in await self.store.list_items(job_id) if not item.done]

    async def tidy(self, removed: list[tuple[Job, list[Item]]]) -> None:
        """After jobs are removed (each with its files not downloaded): what only their tools
        kept for them and holds nothing (curl's empty file) deleted, and the partial files they
        left (``Downloader.leftovers``) held, an unfinished one's, for a download of the same
        link to carry on from (``_hold``), a finished one's deleted; but not those that another
        download may use yet: one of the same link with the same tool, which has taken them over
        (``take_over``) or will find them by their names (a job that recorded which file is its own,
        ``partial``: held for that one); or one with that file listed and not downloaded, or
        downloading it now."""
        others = await self.manager.list_jobs()  # (those left)
        links = await asyncio.to_thread(lambda: {(j.tool, same_key(j.url)) for j in others})
        doomed: list[tuple[str, str, str]] = []  # (path, tool, link)
        finished: list[str] = []  # (paths)
        for job, undone in removed:
            try:
                tool = self.registry.get(job.tool)
                await asyncio.to_thread(
                    tool.removed, job.url, job.stats, self.settings.download_dir
                )
                link = await asyncio.to_thread(same_key, job.url)
                found = (job.tool, link) in links and not job.stats.get("partial")
                if found or await self.store.owner(job.tool, link):
                    continue
                left = await asyncio.to_thread(
                    tool.leftovers, self.commands.on_disk(job), undone, job.stats
                )
            except Exception:  # a tool that's gone, a disk that isn't there: nothing to tidy
                log.debug("Failed to clean up after job %s", job.id, exc_info=True)
                continue
            if not left:
                continue
            busy = await self.store.undone_keys(job.tool, list(left))
            for run in self.manager.active.values():
                if run.job.tool == job.tool:
                    busy.update(run.state.stats.get("downloading") or ())
            if kept := [key for key in left if key in busy]:
                log.info(
                    "Job %s: kept partial files of %d file(s): another job uses them",
                    job.id,
                    len(kept),
                )
            mine = [path for key, paths in left.items() if key not in busy for path in paths]
            if job.status == COMPLETED:
                finished += mine
            else:
                doomed += [(path, job.tool, link) for path in mine]
        if finished:
            root = self.settings.download_dir
            await asyncio.to_thread(lambda: [_drop_held(path, root) for path in finished])
            log.info("Removed finished downloads: deleted %d partial file(s)", len(finished))
        if doomed:
            await self._hold(doomed)

    async def _hold(self, doomed: list[tuple[str, str, str]]) -> None:
        """Partial files of removed downloads, ``(path, tool, link)``, held for a while: each hidden
        beside where it was, for a download of the same link with the same tool to carry on from
        (``put_back``). One held before at the same path gives way to it (deleted)."""
        root = self.settings.download_dir

        def hide() -> list[tuple[str, str, str, str]]:
            return [
                (path, hidden, tool, link)
                for path, tool, link in dict.fromkeys(doomed)
                if (hidden := _hide(path, root))
            ]

        async with self._holding:
            held = await asyncio.to_thread(hide)
            before = await self.store.held(path for path, *_ in held)
            await asyncio.to_thread(lambda: [_drop_held(row["hidden"], root) for row in before])
            await self.store.hold(held)
        if held:
            log.info("Removed downloads: set aside %d partial file(s)", len(held))

    async def take_over(self, job: Job, downloader: Downloader, state: JobState) -> None:
        """Make a job the owner of its link's files (``JobManager.taken``). If a cancelled job owned
        them, it hands over its partial file. That is only needed for curl, whose jobs record which
        file is their own: the other tools find a link's partial files by their names."""
        link = await asyncio.to_thread(same_key, job.url)
        other = await self.store.owner(job.tool, link)
        await self.store.set_owner(job.tool, link, job.id)
        if other is None or other.id == job.id or other.status != CANCELLED:
            return
        path, own = other.stats.get("partial"), other.stats.get("output")
        if own and not path:  # (cancelled before its first progress line)
            path = str(self.settings.download_dir / host_folder(other.url) / own)
        known = path and downloader.adopt(
            job.url, self.manager.options(job), [path], dict(state.stats)
        )
        if known:
            state.update(**known)
            other.stats = {key: value for key, value in other.stats.items() if key not in known}
            other.listing = None  # (that file)
            await self.store.save_items(other.id, [])
            await self.manager.save(other)

    async def put_back(
        self, job: Job, downloader: Downloader, state: JobState
    ) -> list[tuple[str, int, int]]:
        """The partial files held of removed downloads of the job's link with its tool (``_hold``),
        put back where they were for its run, to carry on from (what its tool needs to know of
        them: ``Downloader.adopt``); those with something else there now stay hidden. Each with
        its size and time (in nanoseconds) as it went back."""
        root = self.settings.download_dir
        link = await asyncio.to_thread(same_key, job.url)
        async with self._holding:
            rows = await self.store.held_for(job.tool, link)
            if not rows:
                return []
            went = await asyncio.to_thread(
                lambda: [(row["path"], _unhide(row["hidden"], row["path"], root)) for row in rows]
            )
            back = [(path, *put) for path, put in went if isinstance(put, tuple)]
            for path, size, mtime in back:
                await self.store.held_out(path, size, mtime)
            await self.store.unhold(path for path, put in went if put is True)  # (gone)
        if back:
            paths = [path for path, *_ in back]
            known = downloader.adopt(job.url, self.manager.options(job), paths, dict(state.stats))
            if known:
                state.update(**known)
            log.info(
                "Job %s: restored %d partial file(s) from a removed download", job.id, len(back)
            )
        return back

    async def hide_again(self, back: list[tuple[str, int, int]]) -> None:
        """Of the held files put back for a run (``put_back``), each it left as it was: hidden
        again, held as long as it was; the others are the job's own now (carried on from, or
        finished: gone)."""
        if not back:
            return
        root = self.settings.download_dir
        async with self._holding:
            rows = {row["path"]: row for row in await self.store.held(p for p, *_ in back)}

            def hide() -> list[tuple[str, str | None]]:
                return [
                    (path, _hide(path, root, rows[path]["hidden"]))
                    if safefs.as_it_was(Path(path), root, size, mtime)
                    else (path, None)
                    for path, size, mtime in back
                    if path in rows
                ]

            for path, hidden in await asyncio.to_thread(hide):
                if hidden:
                    await self.store.held_in(path, hidden)
                else:
                    await self.store.unhold([path])

    async def purge(self, days: int | None = None) -> None:
        """The partial files held for so many ``days`` (as Settings has it), purged. Not while the
        downloads aren't there (their drive isn't mounted, say: they'd seem gone)."""
        days = self.manager.keep.partials if days is None else days
        root, long_ago = self.settings.download_dir, now(-days * 86400)
        if await asyncio.to_thread(safefs.empty, root):
            return
        async with self._holding:
            old = [
                r for r in await self.store.held() if r["size"] is None and r["held_at"] <= long_ago
            ]
            if not old:
                return
            await asyncio.to_thread(lambda: [_drop_held(row["hidden"], root) for row in old])
            await self.store.unhold(row["path"] for row in old)
        log.info("Deleted %d partial file(s) of removed downloads", len(old))

    async def purge_hourly(self) -> None:
        while True:
            try:
                await self.purge()
            except Exception:  # a disk that's gone, say: next time
                log.exception("Failed to delete expired partial files")
            await asyncio.sleep(HOLD_INTERVAL)
