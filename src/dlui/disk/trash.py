"""The trash: files and folders deleted from the downloads, kept in their ``.trash`` (hidden)
until they're put back or purged, by itself after 30 days (or as Settings has it).

Each deletion is a folder of its own there, ``.trash/<id>/<name>``: what was deleted, moved
whole under its own name (a rename on the same file system: at once, nothing copied), so that
two of the same name never meet. The database says where each was, and which of the jobs'
downloaded files are in it: those are no longer downloaded, nor chosen, so that no job
downloads them again; chosen again, each is put back. What's done on disk is ``trash_fs``'s.

Anything shown can be deleted, downloads' files too (``Trash._taken``): those in it are no
longer downloaded, nor chosen, as their downloads have them (in the trash). The download
folder's Delete takes what's downloaded alone: what the tools are still writing, or working on
(their partial files, which it hides but when asked; where it shows them, those still being
written alone), stays where it is, their downloads going on, nothing of them unchosen
(``trash_fs.still_written``). A download's own (its files', a folder of its listing's) takes
all of it: a file its tool is writing is no longer chosen, its tool running again without it,
before it goes (``Files.stop_writing``). Nothing is moved from another file system (a folder
mounted in the downloads), nor a folder holding one: it would be copied, and the files of a
mount in the trash would be deleted with it.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import secrets
import time
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from dlui.disk import browse, peeks, trash_fs
from dlui.errors import JobError, UserError
from dlui.store import Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

PURGE_INTERVAL = 3600.0  # seconds between looks for what's been there that long
# Seconds at least between looks for where jobs' files are, ahead of a deletion: the download
# folder's window lists its folder every second or so, and each look loads every job (and finds
# where a running one's files are anew, as it has more)
WARM_EVERY = 60.0


def _folder_of(folder: str, files: dict[str, str]) -> str | None:
    """The folder of the downloads that a job's listing's ``folder`` ("Album/Disc 1") is, as
    its downloaded files there say (``{name: path}``: as the listing names each, and as the
    downloads do): the one they're all in, as the listing has them in it ("…/Album/Disc 1");
    None if there's none such (their tool doesn't keep the listing's folders), or it would be
    the downloads' own."""
    found = set()
    for name, path in files.items():
        rel = name[len(folder) + 1 :]
        if not (name.startswith(f"{folder}/") and rel and path.endswith(f"/{rel}")):
            return None
        found.add(path[: -len(rel) - 1])
    if len(found) != 1:
        return None
    (at,) = found
    return at if at == folder or at.endswith(f"/{folder}") else None


def _refused(exc: OSError) -> UserError:
    """Why a file or folder couldn't be moved, in the words the page shows."""
    reasons = {
        errno.EXDEV: (409, "On a different drive from the trash (at the top of Downloads)"),
        errno.EBUSY: (409, "Contains a mounted drive, so it cannot be moved to the trash"),
        errno.ENOENT: (404, "No longer exists"),
        errno.ELOOP: (409, "The path contains a symbolic link, which dl-ui does not follow"),
        errno.EACCES: (403, "Permission denied: check the folder's permissions"),
        errno.EPERM: (403, "Permission denied: check the folder's permissions"),
        errno.ENOSPC: (507, "No space left to record where it goes"),
    }
    status, message = reasons.get(exc.errno or 0, (500, f"Could not move: {exc.strerror}"))
    return UserError(message, status)


class Trash:
    """The trash, for the API: deleting, putting back, purging, and what's there. One change
    at a time; what's been there for as long as Settings has it kept is purged every hour."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.bus = manager.bus
        self._lock = asyncio.Lock()
        self._purger: asyncio.Task | None = None
        self._counting: set[asyncio.Task] = set()  # sizes being counted
        # Where each job's downloaded files are (as the downloads name them), as of what the
        # job was then: found once, as they rarely move (a library's thousands, found for every
        # deletion, took seconds)
        self._where: dict[str, tuple[tuple[Any, ...], dict[str, list[int]]]] = {}
        self._warming: asyncio.Task | None = None
        self._warmed = -WARM_EVERY  # (monotonic) when the last look began
        # How big the folders in each entry are, and how many files they have, by where they are
        # in it ("sub/dir"): found as they're first listed (``held_in``), forgotten as it changes
        self._sized: dict[str, dict[str, tuple[int, int]]] = {}

    @property
    def base(self) -> Path:
        """The downloads, where they really are."""
        return self.settings.download_dir.resolve()

    async def start(self) -> None:
        self._purger = asyncio.create_task(self._purge_hourly())

    async def stop(self) -> None:
        tasks = [*filter(None, [self._purger, self._warming]), *self._counting]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- what's there --------------------------------------------------------

    @property
    def keep(self) -> timedelta | None:
        """How long what's in it stays there (None: till it's purged)."""
        days = self.manager.keep.trash
        return None if days is None else timedelta(days=days)

    def _expires(self, entry: dict[str, Any]) -> str | None:
        expires = self.keep and datetime.fromisoformat(entry["deleted_at"]) + self.keep
        return expires and expires.isoformat(timespec="seconds")

    def _api(self, entry: dict[str, Any]) -> dict[str, Any]:
        name = PurePosixPath(entry["path"]).name
        return {
            "id": entry["id"],
            "name": name,
            "path": entry["path"],  # where it was
            "folder": bool(entry["folder"]),
            "kind": None if entry["folder"] else browse.kind(name),
            "size": entry["size"],  # once counted
            "files": entry["files"],
            "deleted_at": entry["deleted_at"],
            "expires_at": self._expires(entry),
        }

    async def entries(self) -> list[dict[str, Any]]:
        """What's in the trash, the last deleted first."""
        return [self._api(entry) for entry in await self.store.trash_entries()]

    async def held_in(
        self, trash_id: str, inner: str
    ) -> tuple[str, list[dict[str, Any]], str, str | None]:
        """What's in a folder in the trash (``inner`` in the entry ``trash_id``, a folder: "" for
        that itself; see trash_fs.held_in), where it was in the downloads, when its entry was
        deleted, and when it's purged."""
        entry = await self.store.get_trash(trash_id)
        if not entry or not entry["folder"]:
            raise UserError("Folder not found in the trash", 404)
        try:
            parts = trash_fs.split(inner) if inner else ()
        except ValueError:
            raise UserError("Folder not found in the trash", 404) from None
        name = PurePosixPath(entry["path"]).name
        sized = self._sized.setdefault(trash_id, {})
        found = await asyncio.to_thread(trash_fs.held_in, self.base, trash_id, name, parts, sized)
        if found is None:
            raise UserError("Folder not found in the trash", 404)
        return "/".join((entry["path"], *parts)), found, entry["deleted_at"], self._expires(entry)

    async def held_file(self, trash_id: str, inner: str) -> tuple[Path, str, os.stat_result] | None:
        """A file in the trash (``inner`` in the entry ``trash_id``: "" for that itself): where it
        really is (through no link), where it was in the downloads, and what it is; None if
        there's none such."""
        if not (entry := await self.store.get_trash(trash_id)):
            return None
        try:
            parts = trash_fs.split(inner) if inner else ()
        except ValueError:
            return None
        name = PurePosixPath(entry["path"]).name
        found = await asyncio.to_thread(trash_fs.held_file, self.base, trash_id, name, parts)
        if not found:
            return None
        return found[0], "/".join((entry["path"], *parts)), found[1]

    async def open_file(self, trash_id: str, inner: str) -> tuple[int, os.stat_result, str] | None:
        """A file in the trash (``inner`` in the entry ``trash_id``: "" for that itself), opened
        to be shown (through no link): its descriptor (the caller's to close), what it is, and its
        name; None if there's none such."""
        if not (entry := await self.store.get_trash(trash_id)):
            return None
        try:
            parts = trash_fs.split(inner) if inner else ()
        except ValueError:
            return None
        name = PurePosixPath(entry["path"]).name
        found = await asyncio.to_thread(trash_fs.opened_file, self.base, trash_id, name, parts)
        if not found:
            return None
        return found[0], found[1], parts[-1] if parts else name

    async def files_of(self, entries: list[dict[str, Any]]) -> dict[str, os.stat_result]:
        """What each of ``entries`` (as ``entries`` lists them) that's a file is, by id, through
        no link: those that are files still (not a link, nor gone)."""

        def found() -> dict[str, os.stat_result]:
            held = {}
            for entry in entries:
                if not entry["folder"]:
                    with contextlib.suppress(OSError):  # (a folder in the way, say: none)
                        if got := trash_fs.held_file(self.base, entry["id"], entry["name"], ()):
                            held[entry["id"]] = got[1]
            return held

        return await asyncio.to_thread(found)

    async def summary(self) -> dict[str, Any]:
        """How many things are in the trash, and how big they are (those counted so far)."""
        return await self.store.trash_summary()

    async def _publish(self) -> None:
        self.bus.publish("trash", await self.summary())
        self.manager.copies.folder.walk_soon()  # (what's in the download folder, compared, changed)

    async def trashed(self, job_id: str) -> set[int]:
        """The items of a job whose files are in the trash."""
        return set(await self.store.trashed(job_id))

    # --- deleting --------------------------------------------------------------

    async def _files_of(self, job: Job) -> dict[str, list[int]]:
        """Where a job's downloaded files are, as the downloads name them: ``{path:
        [idx]}``. As found before, while the job is as it was then (its state, and how many of
        its files are downloaded, of how many); the trash forgets those of a job whose files
        it takes or puts back (``_changed``)."""
        listing = job.listing or {}  # (its stamp: as Store.job_stamps has it)
        stamp = (job.status, job.finished_at, listing.get("state"), listing.get("done"))
        stamp += (listing.get("total"), len(job.files))
        if (kept := self._where.get(job.id)) and kept[0] == stamp:
            return kept[1]
        found: dict[str, list[int]] = {}
        for where, idxs in (await self.manager.files.where(job)).items():
            if idxs and (at := browse.downloads_path(where, self.settings.download_dir)):
                found.setdefault(at, []).extend(idxs)
        self._where[job.id] = (stamp, found)
        return found

    def warm(self) -> None:
        """Find where jobs' files are ahead of a deletion, in the background (as the downloads
        are looked through): the first one then takes no longer than the others. At most every
        WARM_EVERY s (a deletion finds those of jobs changed since)."""
        if self._warming and not self._warming.done():
            return
        if time.monotonic() - self._warmed < WARM_EVERY:
            return
        self._warmed = time.monotonic()
        self._warming = asyncio.create_task(self._warm())

    async def _warm(self) -> None:
        for job in await self.manager.list_jobs():
            with contextlib.suppress(Exception):  # (removed meanwhile, say: as it's deleted)
                await self._files_of(job)

    def _changed(self, job_ids: Iterable[str]) -> None:
        """Jobs whose files went to the trash, or came back: where they are, found again."""
        for job_id in job_ids:
            self._where.pop(job_id, None)

    async def _taken(self, path: str, folder: bool) -> list[tuple[str, int, str]]:
        """The jobs' downloaded files that deleting ``path`` (a ``folder``, or a file) takes away,
        ``(job_id, idx, where)``: any job's that has a file there (one that two jobs downloaded is
        both's). Only the jobs that changed since the last deletion are loaded."""
        stamps = await self.store.job_stamps()
        self._where = {key: kept for key, kept in self._where.items() if key in stamps}
        taken = []
        for job_id, stamp in stamps.items():
            kept = self._where.get(job_id)
            if job_id not in self.manager.active and kept and kept[0] == stamp:
                files = kept[1]
            else:
                try:
                    files = await self._files_of(await self.manager.get_job(job_id))
                except JobError:  # (removed meanwhile)
                    continue
            there = [at for at in files if browse.within(at, path)] if folder else [path]
            taken += [(job_id, idx, at) for at in there for idx in files.get(at, ())]
        return taken

    async def delete(self, rel: str, whole: bool = True, partial: bool = False) -> dict[str, Any]:
        """Move a file or folder of the downloads (``rel``, as the page names it: "a/b.jpg") to
        the trash, as an entry of its own: the jobs' downloaded files in it aren't downloaded
        anymore, nor chosen. ``whole`` (a download's own deletions): all of it, a file a running
        download is writing in it too, no longer chosen, its tool stopped first
        (``Files.stop_writing``). Else (the download folder's Delete), what's downloaded of
        it alone: what the tools are still writing, or working on (``trash_fs.still_written``:
        where their partial files are shown, ``partial``, those still being written alone),
        stays where it is, with the folders on its way, their downloads going on (409 if that's
        all of it)."""
        base, cache = self.base, self.settings.cache_dir
        try:
            real, name, folder = await asyncio.to_thread(trash_fs.named, base, rel)
        except (ValueError, FileNotFoundError):
            raise UserError("File or folder not found", 404) from None
        except OSError as exc:
            raise _refused(exc) from exc
        path = (real / name).relative_to(base).as_posix()
        up = path.rpartition("/")[0]  # (the folder it's in, as the downloads name it)
        async with self._lock:
            kept: set[str] = set()
            if whole:
                await self.manager.files.stop_writing(path)
            else:
                writing = {
                    at.removeprefix(f"{up}/") for at in await self.manager.files.writing_in(path)
                }
                try:
                    kept, other = await asyncio.to_thread(
                        trash_fs.still_written, base, real, name, folder, writing, partial, cache
                    )
                except OSError as exc:
                    raise _refused(exc) from exc
                if kept and not other:
                    raise UserError("Still downloading", 409)
            taken = await self._taken(path, folder)
            if kept:  # (a file a job has downloaded, being written again: it stays theirs too)
                there = {f"{up}/{each}" if up else each for each in kept}
                taken = [each for each in taken if each[2] not in there]
            trash_id = secrets.token_hex(6)
            entry = await self.store.add_trash(trash_id, path, folder)
            try:
                if kept:
                    args = base, real, name, trash_id, kept, path, partial, cache
                    await asyncio.to_thread(trash_fs.move_except, *args)
                else:
                    await asyncio.to_thread(trash_fs.move_in, base, real, name, trash_id)
            except BaseException as exc:
                await self.store.delete_trash(trash_id)
                if isinstance(exc, OSError):
                    raise _refused(exc) from exc
                raise
            await self.store.trash_items(trash_id, taken)
            self._changed(job_id for job_id, _, _ in taken)
        log.info("Moved %s to the trash (%s)", path, trash_id)
        for job_id in {job_id for job_id, _, _ in taken}:
            await self.manager.files.changed(job_id)
        self._count(trash_id, name)
        await self._publish()
        return self._api(entry)

    async def delete_item(self, job_id: str, idx: int) -> dict[str, Any]:
        """Move a job's downloaded file to the trash; or the one it's downloading, as far as it
        has it (no longer chosen: its tool runs again without it)."""
        try:
            found = await self.manager.files.downloaded(job_id, idx)
        except JobError:  # (404, unless it's downloading it)
            if not (writing := await self.manager.files.downloading(job_id, idx)):
                raise
            found = writing[0]
        if (at := browse.downloads_path(str(found), self.settings.download_dir)) is None:
            raise UserError("This file is not in Downloads", 404)
        return await self.delete(at)

    async def delete_folder(self, job_id: str, folder: str) -> dict[str, Any]:
        """Move a job's folder (as its listing names it: "Album/Disc 1") to the trash, all of it
        (``delete``'s ``whole``): the folder its downloaded files are in, as an entry of its own
        (its partial files too), none of its files chosen anymore (those that were first, so
        that its tool writes none of them there meanwhile). Where its downloaded
        files aren't in a folder of their own (their tool doesn't keep the listing's folders),
        each of them, as ``delete_item`` moves one. The entries (``entries``; ``failed``: those
        that couldn't be moved, ``path``, ``status`` and ``error``), and those of its files that
        were chosen (not downloaded: ``unchosen``), to choose again as it's put back (Undo).
        Nothing moved: as it was, its files chosen again (a UserError, as the first said)."""
        job = await self.manager.get_job(job_id)
        items = [i for i in await self.store.list_items(job_id) if i.name.startswith(f"{folder}/")]
        if not items:
            raise UserError("Folder not found", 404)
        done = {item.idx: item for item in items if item.done}
        paths = {
            idx: at
            for at, idxs in (await self._files_of(job)).items()
            for idx in idxs
            if idx in done
        }
        if not paths:
            raise UserError("None of it is in Downloads", 404)
        at = _folder_of(folder, {done[idx].name: path for idx, path in paths.items()})
        unchosen = await self.manager.choosing.unchoose(job_id, [item.idx for item in items])
        entries: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for path in [at] if at is not None else sorted(set(paths.values())):
            try:
                entries.append(await self.delete(path))
            except UserError as exc:
                failed.append({"path": path, "status": exc.status, "error": str(exc)})
        if not entries:
            with contextlib.suppress(UserError):  # (removed meanwhile)
                await self.manager.choosing.rechoose(job_id, unchosen)
            raise UserError(failed[0]["error"], failed[0]["status"])
        return {"entries": entries, "unchosen": unchosen, "failed": failed}

    def _count(self, trash_id: str, name: str) -> None:
        """Count how big an entry is, and its files, in the background (a folder's thousands)."""
        task = asyncio.create_task(self._counted(trash_id, name))
        self._counting.add(task)
        task.add_done_callback(self._counting.discard)

    async def _counted(self, trash_id: str, name: str) -> None:
        try:
            size, files = await asyncio.to_thread(trash_fs.measure, self.base, trash_id, name)
        except OSError:
            return  # (gone meanwhile)
        await self.store.set_trash_size(trash_id, size, files)
        await self._publish()

    # --- putting back ------------------------------------------------------------

    async def restore(self, trash_id: str) -> dict[str, Any]:
        """Put an entry back where it was (see trash_fs.put_back); the jobs' files in it are
        downloaded again, and chosen, where they're back. Where it went."""
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)):
                raise UserError("Not in the trash", 404)
            try:
                went = await asyncio.to_thread(
                    trash_fs.put_back, self.base, trash_id, entry["path"]
                )
            except (ValueError, FileNotFoundError):
                await self.store.delete_trash(trash_id)  # (deleted by hand)
                await self._publish()
                raise UserError("No longer in the trash", 404) from None
            except OSError as exc:
                raise _refused(exc) from exc
            items = await self.store.in_trash(trash_id)
            back = [
                (job_id, idx)
                for job_id, idx, path in items
                if await asyncio.to_thread(trash_fs.is_file, self.base, path)
            ]
            await self.store.untrash_items(back, done=True)
            kept = set(back)  # (the rest: deleted, as they're not where they were, put beside)
            await self.store.purged_items([i for i in items if (i[0], i[1]) not in kept])
            await self.store.delete_trash(trash_id)
            self._sized.pop(trash_id, None)
            self._changed(job_id for job_id, _, _ in items)
        log.info("Restored %s from the trash as %s", entry["path"], went)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        await self._publish()
        return {"path": went}

    async def restore_parts(self, trash_id: str, paths: Collection[str]) -> dict[str, Any]:
        """Put files or folders in an entry (``paths`` in it, as ``held_in`` names them:
        "sub/a.jpg") back where they were (see trash_fs.put_part_back), the rest staying; the
        jobs' files in them are downloaded again, and chosen, where they're back. The entry goes
        once nothing's left of it. ``restored``, where each went (``path``), and ``failed``
        (``path``, ``status``, ``error``: why)."""
        restored: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)) or not entry["folder"]:
                raise UserError("Folder not found in the trash", 404)
            back: list[str] = []
            for inner in dict.fromkeys(map(trash_fs.cleaned, paths)):
                try:
                    went = await asyncio.to_thread(
                        trash_fs.put_part_back, self.base, trash_id, entry["path"], inner
                    )
                except (ValueError, FileNotFoundError):
                    failed.append({"path": inner, "status": 404, "error": "Not in the trash"})
                except OSError as exc:
                    why = _refused(exc)
                    failed.append({"path": inner, "status": why.status, "error": str(why)})
                else:
                    restored.append({"path": went})
                    back.append("/".join((entry["path"], inner)))
            items = [
                i
                for i in await self.store.in_trash(trash_id)
                if any(browse.within(i[2], at) for at in back)
            ]
            there = [
                (job_id, idx)
                for job_id, idx, path in items
                if await asyncio.to_thread(trash_fs.is_file, self.base, path)
            ]
            await self.store.untrash_items(there, done=True)
            kept = set(there)  # (the rest: deleted, as they're not where they were, put beside)
            await self.store.purged_items([i for i in items if (i[0], i[1]) not in kept])
            await self._changed_entry(trash_id, entry)
            self._changed(job_id for job_id, _, _ in items)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        if restored:
            log.info("Restored %d items of %s from the trash", len(restored), entry["path"])
        await self._publish()
        return {"restored": restored, "failed": failed}

    async def purge_parts(self, trash_id: str, paths: Collection[str]) -> dict[str, Any]:
        """Purge files or folders in an entry (``paths`` in it, as ``held_in`` names them), the
        rest staying; the jobs' files in them are deleted (not downloaded, nor chosen). The
        entry goes once nothing's left of it. How many were (``purged``), and ``failed``
        (``path``, ``status``, ``error``: why)."""
        purged = 0
        failed: list[dict[str, Any]] = []
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)) or not entry["folder"]:
                raise UserError("Folder not found in the trash", 404)
            name, gone = PurePosixPath(entry["path"]).name, []
            kept: dict[str, tuple[int, str]] = {}  # (what's kept of them: deleted with them)
            for inner in dict.fromkeys(map(trash_fs.cleaned, paths)):
                try:
                    held = await self._kept_of(trash_id, entry["path"], inner)
                    await asyncio.to_thread(trash_fs.destroy_part, self.base, trash_id, name, inner)
                except (ValueError, FileNotFoundError):
                    failed.append({"path": inner, "status": 404, "error": "Not in the trash"})
                except OSError as exc:
                    why = _refused(exc)
                    failed.append({"path": inner, "status": why.status, "error": str(why)})
                else:
                    purged += 1
                    gone.append("/".join((entry["path"], inner)))
                    kept |= held
            await self.manager.copies.folder.gone(kept)
            items = [
                i
                for i in await self.store.in_trash(trash_id)
                if any(browse.within(i[2], at) for at in gone)
            ]
            await self.store.purged_items(items)
            await self._changed_entry(trash_id, entry)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        if purged:
            log.info("Purged %d items of %s (%s)", purged, entry["path"], trash_id)
        await self._publish()
        return {"purged": purged, "failed": failed}

    async def _changed_entry(self, trash_id: str, entry: dict[str, Any]) -> None:
        """An entry that parts of went: forgotten if nothing's left of it, else counted again."""
        self._sized.pop(trash_id, None)
        held = await asyncio.to_thread(trash_fs.contents, self.base) or {}
        if trash_id not in held:
            await self.store.delete_trash(trash_id)
        else:
            self._count(trash_id, PurePosixPath(entry["path"]).name)

    async def bring_back(self, job_id: str, chosen: Collection[int]) -> set[int]:
        """Files of a job in the trash that are chosen again: put back where they were (see
        trash_fs.put_one_back), downloaded (and chosen) again; those no longer there (purged
        meanwhile) are left to be downloaded again, as chosen. Those put back (by idx)."""
        trashed = await self.store.trashed(job_id)
        if not (wanted := {idx: trashed[idx] for idx in chosen if idx in trashed}):
            return set()
        touched: dict[str, dict[str, Any]] = {}
        async with self._lock:
            back, gone = [], []
            for idx, (trash_id, path) in wanted.items():
                entry = await self.store.get_trash(trash_id)
                try:
                    there = entry is not None and await asyncio.to_thread(
                        trash_fs.put_one_back, self.base, trash_id, entry["path"], path
                    )
                except (OSError, ValueError) as exc:
                    log.warning("Could not restore %s from the trash: %s", path, exc)
                    there = False
                (back if there else gone).append((job_id, idx))
                if entry:
                    touched[trash_id] = entry
            await self.store.untrash_items(back, done=True)
            await self.store.untrash_items(gone, done=False)
            self._changed([job_id])
            for trash_id, entry in touched.items():  # (emptied, the file all it held: gone)
                await self._changed_entry(trash_id, entry)
        await self._publish()
        return {idx for _, idx in back}

    # --- purging ------------------------------------------------------------------

    async def remove(self, trash_id: str) -> None:
        """Purge an entry; the jobs' files in it are deleted (not downloaded, nor chosen)."""
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)):
                raise UserError("Not in the trash", 404)
            items = await self._destroy(entry)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        await self._publish()

    async def _destroy(self, entry: dict[str, Any]) -> list[tuple[str, int, str]]:
        try:
            kept = await self._kept_of(entry["id"], entry["path"])
            await asyncio.to_thread(trash_fs.destroy, self.base, entry["id"])
        except OSError as exc:
            raise _refused(exc) from exc
        await self.manager.copies.folder.gone(kept)
        items = await self.store.in_trash(entry["id"])
        await self.store.purged_items(items)
        await self.store.delete_trash(entry["id"])
        self._sized.pop(entry["id"], None)
        log.info("Purged %s (%s)", entry["path"], entry["id"])
        return items

    async def _kept_of(
        self, trash_id: str, path: str, inner: str = ""
    ) -> dict[str, tuple[int, str]]:
        """The files of an entry (``trash_id``, which was at ``path`` in the downloads; ``inner`` in
        it: "" for all of it) that something may be kept of (pictures and clips: ``peeks``), by
        where they were, each with its size and time: what's kept of them goes as they're purged."""
        name, at = PurePosixPath(path).name, "/".join(filter(None, (path, inner)))
        try:
            found = await asyncio.to_thread(
                trash_fs.files_in, self.base, trash_id, name, inner, peeks.kept_of
            )
        except OSError as exc:  # (what's kept of them goes as nothing explains it, then)
            log.warning("Could not read %s in the trash: %s", at, exc)
            return {}
        return {"/".join(filter(None, (at, rel))): about for rel, about in found.items()}

    async def empty(self) -> None:
        """Purge everything in the trash: what dl-ui put there, and anything else."""
        async with self._lock:
            items = []
            for entry in await self.store.trash_entries():
                items += await self._destroy(entry)
            for name in await asyncio.to_thread(trash_fs.contents, self.base) or {}:
                try:
                    await asyncio.to_thread(trash_fs.destroy, self.base, name)
                except OSError as exc:
                    raise _refused(exc) from exc
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        await self._publish()

    async def purge(self) -> None:
        """What's been in the trash for as long as it's kept, purged; and what was taken out of it
        by hand, forgotten. Not while the trash isn't there (the downloads' drive isn't
        mounted, say: everything would seem gone). What's there that dl-ui didn't put there (or
        didn't note, stopped as it did), deleted so long after it last changed."""
        long_ago = datetime.now(UTC) - self.keep if self.keep else datetime.min.replace(tzinfo=UTC)
        async with self._lock:
            if (held := await asyncio.to_thread(trash_fs.contents, self.base)) is None:
                return
            items, known = [], set()
            for entry in await self.store.trash_entries():
                known.add(entry["id"])
                if entry["id"] not in held:  # (taken out of it, as dl-ui didn't: deleted)
                    gone = await self.store.in_trash(entry["id"])
                    await self.store.purged_items(gone)
                    await self.store.delete_trash(entry["id"])
                    items += gone
                elif datetime.fromisoformat(entry["deleted_at"]) <= long_ago:
                    try:
                        items += await self._destroy(entry)
                    except UserError as exc:
                        log.warning("Could not purge %s from the trash: %s", entry["path"], exc)
            for name, changed in held.items():
                if name not in known and changed <= long_ago.timestamp():
                    try:
                        await asyncio.to_thread(trash_fs.destroy, self.base, name)
                    except OSError as exc:
                        log.warning("Could not purge %s from the trash: %s", name, exc)
            unsized = [e for e in await self.store.trash_entries() if e["size"] is None]
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        for entry in unsized:  # (dl-ui stopped as they were counted)
            self._count(entry["id"], PurePosixPath(entry["path"]).name)
        await self._publish()

    async def _purge_hourly(self) -> None:
        while True:
            try:
                await self.purge()
            except Exception:  # a disk that's gone, say: next time
                log.exception("Failed to purge expired items from the trash")
            await asyncio.sleep(PURGE_INTERVAL)
