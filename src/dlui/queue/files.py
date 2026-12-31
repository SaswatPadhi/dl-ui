"""Jobs' files on disk: where each downloaded one is in the downloads, those deleted, moved or back,
by anything (a file manager, a shell, the page), and those being downloaded."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from dlui import safefs
from dlui.disk.archives import Growing
from dlui.disk.browse import downloads_path, within
from dlui.downloaders import Downloader, Item, RunContext
from dlui.downloaders.base import Folders, common_folder, downloaded_path, size_in
from dlui.errors import JobError
from dlui.media.unpack import Tail
from dlui.queue.ends import Coming
from dlui.store import Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)


class Downloading(NamedTuple):
    """A listed file that a running job is downloading: where its tool writes it (its partial
    file), the name it's to have (which says what it is), and what of it is there (``Coming``)."""

    path: Path
    name: str
    coming: Coming


def in_folder(path: str, folder: Path) -> bool:
    """Whether ``path`` (a tool's word for where a file is) is in ``folder``, as it's written."""
    return os.path.normpath(os.path.join(folder, path)).startswith(
        os.path.join(os.path.normpath(folder), "")
    )


def _files_there(root: Path, paths: list[str]) -> set[str]:
    """Which of ``paths`` (as the downloads name them) are files there (``Folders``: a folder of
    many listed once)."""
    folders = Folders([str(root / path) for path in paths], root)
    return {path for path in paths if folders.is_file(str(root / path))}


def finds_files(downloader: Downloader) -> bool:
    """Whether a plugin says where its downloaded files are (``paths``)."""
    return type(downloader).paths is not Downloader.paths


def _name(named: str, own: str) -> str:
    """The name a file's to have in its folder: the last part of what it's ``named``, or its
    ``own`` till then, if that's none (a video's title may end in a "/", or be "..")."""
    name = os.path.basename(named)
    return own if name in ("", ".", "..") else name


class Files:
    """Where jobs' downloaded files are, as their tools saved them, and whether they still are;
    and what running downloads are writing."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        # Told of a job whose files may be elsewhere now (downloaded, or the job removed): by the
        # watcher (``watch``), to look again where they are
        self.on_change: Callable[[str], None] = lambda job_id: None

    async def check(self, job_id: str) -> None:
        """A job's files as they are, before they're shown (its file picker's ``check``): those
        listed without their titles that weren't named by their files as they were downloaded
        (by dl-ui 2.0 or older) are now; and those downloaded are as on disk (``reconcile``)."""
        job = await self.manager.get_job(job_id)
        listed = job.listing and job.listing["state"] == "ready"
        downloader = self.registry.find(job.tool)
        if listed and downloader:
            done = [item for item in await self.store.list_items(job_id) if item.done]
            if names := await asyncio.to_thread(downloader.names, self.commands.on_disk(job), done):
                await self.store.update_items(
                    job_id, {i.idx: {"name": names[i.key]} for i in done if i.key in names}
                )
        await self.reconcile(job_id)

    async def reconcile(self, job_id: str, check: bool = True) -> set[str] | None:
        """A job's files as they are on disk (but with ``check`` false: where those downloaded
        since are, alone): those marked downloaded that aren't there anymore (deleted, or moved
        away, by anything: dl-ui's trash marks its own first) are deleted, not downloaded nor
        chosen, so that they can be chosen again; those deleted that are back where they were
        (as big as they were, where that's known), downloaded again. A running job's too: its
        tool is done with those it has downloaded (those its own post-processing moved away
        aside, never looked for), and the one it's on isn't one. Not while the download folder
        looks away (missing or empty: a share that isn't mounted, whose files would all seem
        gone). Where its files are, and those deleted were (as the downloads name them), to be
        watched (``watch``); None if there's nothing to say: not listed, or by a tool that
        doesn't say where its files are, or gone."""
        try:
            job = await self.manager.get_job(job_id)
        except JobError:
            return None
        tool = self.registry.find(job.tool)
        if not (job.listing and job.listing["state"] == "ready" and tool and finds_files(tool)):
            return None
        root, ctx = self.settings.download_dir, self.commands.on_disk(job)
        done = await self.store.done_on_disk(job_id, unfound=not check)  # (not those moved away)
        await self._located(job_id, tool, ctx, [item for item in done if not item.path])
        if check and not await asyncio.to_thread(safefs.empty, root):
            deleted = await self.store.deleted_items(job_id)
            paths = [item.path for item in (*done, *deleted) if item.path]
            there = await asyncio.to_thread(_files_there, root, paths)
            gone = [item for item in done if item.path not in there]
            # Not where they were found: where their tool finds them now, if it does (moved by
            # it since); else deleted
            elsewhere = await self._located(job_id, tool, ctx, [i for i in gone if i.path])
            gone = [item for item in gone if item.idx not in elsewhere]
            back = [item for item in deleted if item.path in there]
            if back:
                sizes = await asyncio.to_thread(
                    lambda: {i.idx: size_in(str(root / i.path), root) for i in back}
                )
                back = [item for item in back if item.size in (None, sizes[item.idx])]
            if gone:
                log.info("Job %s: deleted %d downloaded file(s)", job_id, len(gone))
                await self.store.mark_deleted(job_id, [item.idx for item in gone])
            if back:
                log.info("Job %s: restored %d deleted file(s)", job_id, len(back))
                await self.store.mark_back(job_id, [item.idx for item in back])
            if gone or back:
                # (its listing alone: the job may have changed, or been removed, meanwhile)
                with contextlib.suppress(JobError):
                    await self.manager.listings.recount(job_id)
        return await self.store.paths(job_id)

    async def _located(
        self, job_id: str, tool: Downloader, ctx: RunContext, items: list[Item]
    ) -> dict[int, str]:
        """Where downloaded ``items`` are, as their tool finds them, by idx (as the downloads
        name them): set on them, and noted where it's new."""
        if not items:
            return {}
        paths = await asyncio.to_thread(tool.paths, ctx, items)
        found, new = {}, {}
        for item in items:
            if (path := paths.get(item.key)) and (
                at := downloads_path(path, ctx.download_dir)
            ) is not None:
                found[item.idx] = at
                if at != item.path:
                    new[item.idx] = item.path = at
        if new:
            await self.store.found_at(job_id, new)
        return found

    async def where(self, job: Job) -> dict[str, list[int]]:
        """Where a job's files are in the downloads, as its tool writes them: its downloaded
        files', each with the items it is (those its tool's post-processing moved away aside),
        and those its last run saved (with none: a job not listed)."""
        found: dict[str, list[int]] = {path: [] for path in job.files}
        tool = self.registry.find(job.tool)
        if not (tool and job.listing):
            return found
        ctx = self.commands.on_disk(job)
        if job.listing["state"] == "ready" and finds_files(tool):
            done = await self.store.done_on_disk(job.id)
            paths = await asyncio.to_thread(tool.paths, ctx, done) if done else {}
            for item in done:
                if path := paths.get(item.key):
                    found.setdefault(path, []).append(item.idx)
        return found

    async def folder(self, job_id: str) -> str | None:
        """The download's own folder in the downloads ("" for the top), or None if no files
        have finished downloading yet."""
        job = await self.manager.get_job(job_id)
        root = self.settings.download_dir
        saved = [at for path in job.files if (at := downloads_path(path, root)) is not None]
        tool = self.registry.find(job.tool)
        items: list[Item] = []
        if job.listing and job.listing["state"] in ("ready", "listing"):
            items = await self.store.list_items(job_id)
            done = await self.store.done_on_disk(job_id)
            saved += [item.path for item in done if item.path]
            missing = [item for item in done if not item.path]
            if missing and tool and finds_files(tool):
                found = await self._located(job_id, tool, self.commands.on_disk(job), missing)
                saved += list(found.values())
        if not saved:
            return None
        if tool:
            ctx = self.commands.on_disk(job)
            if (folder := await asyncio.to_thread(tool.folder, ctx, items, saved)) is not None:
                return folder
        return common_folder(saved)

    async def downloaded(self, job_id: str, idx: int) -> Path:
        """Where a listed file the job downloaded is, to play or view: in the download folder."""
        job = await self.manager.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not (item and item.done and tool):
            raise JobError("This file is not downloaded", 404)
        ctx = self.commands.on_disk(job)
        if not (path := await asyncio.to_thread(downloaded_path, tool, ctx, item)):
            raise JobError("This file no longer exists", 404)
        return path

    async def downloading(self, job_id: str, idx: int) -> Downloading | None:
        """The listed file a running job is downloading now, as far as it has it (where its tool
        can say); None if the job isn't on this file, or nothing of it is there yet (or it's out
        of the download folder, as its tool writes it)."""
        run = self.manager.active.get(job_id)
        item = await self.store.get_item(job_id, idx)
        if not (run and item and not item.done):
            return None
        if item.key not in (run.state.stats.get("downloading") or ()):
            return None
        tool, ctx = self.registry.get(run.job.tool), self.commands.on_disk(run.job)
        found = await asyncio.to_thread(tool.partial, ctx, item, run.state)
        if not (found and in_folder(found, ctx.download_dir)):
            return None
        name = tool.named(found, run.job.url, item)
        return Downloading(Path(found), name, Coming(run.ends, item.key))

    async def place(self, job_id: str, idx: int) -> str:
        """Where a listed file is in the downloads (as they name it): one downloaded, or one being
        downloaded, by the name it's to have there (``growing``)."""
        if coming := await self.downloading(job_id, idx):
            path = coming.path.with_name(_name(coming.name, coming.path.name))
        else:
            path = await self.downloaded(job_id, idx)
        if (at := downloads_path(str(path), self.settings.download_dir)) is None:
            raise JobError("This file is not in the download folder", 404)
        return at

    async def changed(self, job_id: str) -> None:
        """Show a job with its listing's counts as they are now (its files put in the trash, or
        back, say), unless it's gone; and where its files are, found again (``on_change``)."""
        self.on_change(job_id)
        with contextlib.suppress(JobError):
            await self.manager.listings.recount(job_id)

    async def stop_writing(self, rel: str) -> None:
        """Running downloads whose tools are writing a file in ``rel`` (a file or folder of the
        downloads, as the page names it), as it's about to be deleted: no longer
        (``Writing.stop``), once their tools have stopped, so that none writes into what's
        deleted. A UserError (409) if one didn't stop in time."""
        root = self.settings.download_dir
        for run in list(self.manager.active.values()):
            hit = {
                idx
                for path, idx in (await run.writing.now()).items()
                if (at := downloads_path(path, root)) is not None and within(at, rel)
            }
            if hit:
                await run.writing.stop(hit, f"{rel}: deleted from the downloads")

    async def writing_in(self, rel: str) -> set[str]:
        """The files running downloads' tools are writing now in ``rel`` (a file or folder of
        the downloads, as the page names it), as the downloads name them: left as they are as
        the download folder's Delete takes what's downloaded there (``Trash.delete``)."""
        return {at for at in await self.writing_now() if within(at, rel)}

    async def _written(self) -> list[tuple[str, str, Coming]]:
        """The files running downloads' tools are writing now: where each is, as the downloads name
        them, the name it's to have, and what of it is there."""
        root, found = self.settings.download_dir, []
        for run in list(self.manager.active.values()):
            for path, idx in (await run.writing.now()).items():
                if (at := downloads_path(path, root)) is None:
                    continue
                item = None if idx is None else await self.store.get_item(run.job.id, idx)
                named = self.registry.get(run.job.tool).named(path, run.job.url, item)
                name = _name(named, os.path.basename(path))
                found.append((at, name, Coming(run.ends, item and item.key)))
        return found

    async def growing(self) -> dict[str, Growing]:
        """The files running downloads' tools are writing now, by the names they're to have there
        (as the downloads name them): each with where it's written, and its end, where that's
        fetched already (``ends``): an archive's list of what's in it."""
        found: dict[str, Growing] = {}
        cache = self.settings.cache_dir
        for at, name, coming in await self._written():
            tail = Tail(end.path, cache, end.start, end.total) if (end := coming.end) else None
            found[os.path.join(os.path.dirname(at), name)] = Growing(at, tail)
        return found

    async def coming(self, at: str) -> Coming | None:
        """The file that a running download's tool is writing at ``at`` (as the downloads name it);
        None if none is."""
        return next((coming for path, _, coming in await self._written() if path == at), None)

    async def writing_now(self) -> dict[str, tuple[str, int | None]]:
        """The files running downloads' tools are writing now, as the downloads name them, each
        with its download and its number there (None: its one file, or one not listed yet): the
        download folder's window says so of each (``GET /files``)."""
        root, found = self.settings.download_dir, {}
        for run in list(self.manager.active.values()):
            for path, idx in (await run.writing.now()).items():
                if (at := downloads_path(path, root)) is not None:
                    found[at] = run.job.id, idx
        return found
