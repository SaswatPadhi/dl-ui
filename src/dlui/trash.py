"""The trash: files and folders deleted from the downloads, kept in their ``.trash`` (hidden, as
``.dl-ui`` is) for 30 days, until they're put back or deleted for good.

Each deletion is a folder of its own there, ``.trash/<id>/<name>``: what was deleted, moved
whole under its own name (a rename on the same file system: at once, nothing copied), so that
two of the same name never meet. The database says where each was, and which of the jobs'
downloaded files are in it: those are no longer downloaded, nor chosen, so that no job
downloads them again; chosen again, each is put back.

Only what no unfinished download writes is deleted (see ``Trash._taken``): a completed or
cancelled download's files and folders, and others where no other download has files, or is
to save some. Nothing is moved from another file system (a folder mounted in the downloads),
nor a folder holding one: it would be copied, and the files of a mount in the trash would be
deleted with it.

The tools write the downloads, ``.trash`` too: so dl-ui goes through no link there at all. Where
the explorer follows links (in the downloads, never out of them, nor into what's hidden), what
it names is moved: a link itself, never what it points to.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import itertools
import logging
import os
import secrets
import shutil
import stat
from collections.abc import Collection, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from dlui import browse, safefs
from dlui.errors import UserError
from dlui.queue import JobManager, mount_points
from dlui.store import CANCELLED, COMPLETED, Job

log = logging.getLogger(__name__)

TRASH = ".trash"  # in the downloads: hidden, as .dl-ui is
KEEP = timedelta(days=30)  # how long what's in the trash stays there
PURGE_INTERVAL = 3600.0  # seconds between looks for what's been there that long
DELETABLE = (COMPLETED, CANCELLED)  # downloads whose files and folders can be deleted
_READ = os.O_RDONLY | os.O_DIRECTORY  # a folder, to list
_PATH = os.O_PATH | os.O_DIRECTORY  # a folder, for the *at calls


@contextlib.contextmanager
def _closing(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        os.close(fd)


def _within(path: str, folder: str) -> bool:
    """Whether ``path`` is ``folder`` or in it (both as the downloads name them: "a/b")."""
    return path == folder or path.startswith(f"{folder}/")


def _parts(rel: str) -> tuple[str, ...]:
    """The names on the way to ``rel`` (as the page names a file or folder of the downloads);
    ValueError for the downloads' top, or what's hidden in them (a name that starts with ".",
    ".." among them) or out of them."""
    parts = PurePosixPath(rel).parts
    if not parts or "\0" in rel or rel.startswith("/") or any(p.startswith(".") for p in parts):
        raise ValueError(rel)
    return parts


def _named(base: Path, rel: str) -> tuple[Path, str, bool]:
    """Where ``rel`` (a file or folder of the downloads, as the page names it) really is: the
    real path of the folder it's in (links on the way in the downloads followed, as the explorer
    does), its name, and whether it's a folder (not a link to one). ValueError for the top, and
    for what's hidden or out of the downloads (or a link on its way points there);
    FileNotFoundError if nothing is there."""
    parts = _parts(rel)
    try:
        fd = safefs.opened(base.joinpath(*parts[:-1]), base, _PATH, resolve=safefs.LINKS)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            raise FileNotFoundError(errno.ENOENT, "no such file or folder", rel) from None
        raise
    with _closing(fd):
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
    if browse.hidden(real, base):
        raise ValueError(rel)
    if stat.S_ISLNK(info.st_mode) and browse.resolve(base, rel) is None:
        raise ValueError(rel)  # (a link the explorer doesn't show: out, hidden, to nothing)
    return real, parts[-1], stat.S_ISDIR(info.st_mode)


def _holds_mount(path: Path) -> bool:
    """Whether a file system is mounted at ``path``, or in it."""
    return any(point.is_relative_to(path) for point in mount_points())


def _move_in(base: Path, real: Path, name: str, trash_id: str) -> None:
    """``name`` in the folder at ``real`` (a real path: no link on its way) moved to a folder of
    its own in the trash, ``.trash/<trash_id>/<name>``: never from another file system, nor a
    folder holding one (EXDEV, EBUSY). Their folders' file systems are compared, not a file's:
    overlayfs (a container's own) says its files are on another (where it keeps them)."""
    entry = base / TRASH / trash_id
    safefs.makedirs(entry, base, own=True)  # (a link a tool put there: taken away)
    try:
        with safefs.folder(real, base) as src, safefs.folder(entry, base) as dst:
            info = os.stat(name, dir_fd=src, follow_symlinks=False)
            if os.fstat(src).st_dev != os.fstat(dst).st_dev:
                raise OSError(errno.EXDEV, "on another file system", name)
            if stat.S_ISDIR(info.st_mode) and _holds_mount(real / name):
                raise OSError(errno.EBUSY, "holds another file system", name)
            safefs.rename_new(src, name, dst, name)
    except BaseException:
        with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
            os.rmdir(trash_id, dir_fd=top)
        raise


def _free(at: int, name: str, folder: bool) -> str:
    """A name like ``name`` that nothing in the folder ``at`` has: "a (2).jpg", "a (3).jpg"…"""
    stem, ext = (name, "") if folder else os.path.splitext(name)
    for n in itertools.count(2):
        new = f"{stem} ({n}){ext}"
        try:
            os.stat(new, dir_fd=at, follow_symlinks=False)
        except FileNotFoundError:
            return new
    raise AssertionError  # (never: the count goes on)


def _merge(src: int, name: str, dst: int, dest: str) -> str:
    """``name`` (in the folder ``src``) moved to ``dest`` (in ``dst``), never over anything: into
    a folder there (where both are folders: what's in it, each the same way), else beside what's
    there, named anew ("a (2).jpg"). The name it went by."""
    try:
        safefs.rename_new(src, name, dst, dest)
        return dest
    except FileExistsError:
        pass
    mine = os.stat(name, dir_fd=src, follow_symlinks=False)
    theirs = os.stat(dest, dir_fd=dst, follow_symlinks=False)
    if stat.S_ISDIR(mine.st_mode) and stat.S_ISDIR(theirs.st_mode):
        with (
            _closing(safefs.openat2(src, name, _READ)) as inner,
            _closing(safefs.openat2(dst, dest, _PATH)) as there,
        ):
            for child in os.listdir(inner):
                _merge(inner, child, there, child)
        with contextlib.suppress(OSError):  # (emptied, unless something stayed)
            os.rmdir(name, dir_fd=src)
        return dest
    new = _free(dst, dest, stat.S_ISDIR(mine.st_mode))
    safefs.rename_new(src, name, dst, new)
    return new


def _put_back(base: Path, trash_id: str, path: str) -> str:
    """What the trash's ``trash_id`` holds, moved back to ``path`` (where it was, in the
    downloads), the folders on its way made again where they're gone (never through a link):
    into a folder there of the same name, else beside what's there, named anew (see _merge).
    Where it went, as the downloads name it."""
    parts = _parts(path)
    entry, there = base / TRASH / trash_id, base.joinpath(*parts[:-1])
    with safefs.folder(entry, base) as src:
        os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
        safefs.makedirs(there, base)
        with safefs.folder(there, base) as dst:
            went = _merge(src, parts[-1], dst, parts[-1])
    with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
        os.rmdir(trash_id, dir_fd=top)  # (emptied)
    return "/".join((*parts[:-1], went))


def _put_one_back(base: Path, trash_id: str, deleted: str, path: str) -> bool:
    """A file at ``path`` (as the downloads named it) that went to the trash in ``deleted`` (its
    folder, or the file itself), moved back there, the folders on its way made again where
    they're gone; left in the trash if something is there now (a file downloaded again: it's
    there all the same). Whether it's there now; False if it isn't in the trash anymore."""
    parts, top = _parts(path), _parts(deleted)
    inside = parts[len(top) - 1 :]  # (in the entry's folder: its name on)
    held = (base / TRASH / trash_id).joinpath(*inside[:-1])
    there = base.joinpath(*parts[:-1])
    try:
        with safefs.folder(held, base) as src:
            os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
            safefs.makedirs(there, base)
            with safefs.folder(there, base) as dst:
                try:
                    safefs.rename_new(src, parts[-1], dst, parts[-1])
                except FileExistsError:
                    mode = os.stat(parts[-1], dir_fd=dst, follow_symlinks=False).st_mode
                    return stat.S_ISREG(mode)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return False
        raise
    if deleted == path:  # (the entry was this file alone)
        with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as at:
            os.rmdir(trash_id, dir_fd=at)
    return True


def _is_file(base: Path, path: str) -> bool:
    """Whether a regular file (not a link) is at ``path``, as the downloads name it."""
    try:
        return safefs.exists(base.joinpath(*_parts(path)), base)
    except (OSError, ValueError):
        return False


def _measure(base: Path, trash_id: str, name: str) -> tuple[int, int]:
    """How big what the trash's ``trash_id`` holds is (``name``), and how many files it has: its
    files', never through a link."""
    with safefs.folder(base / TRASH / trash_id, base) as at:
        info = os.stat(name, dir_fd=at, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            regular = stat.S_ISREG(info.st_mode)
            return (info.st_size, 1) if regular else (0, 0)
        size = files = 0
        with _closing(safefs.openat2(at, name, _READ)) as top:
            for _, _, names, folder in os.fwalk(".", dir_fd=top):
                for each in names:
                    with contextlib.suppress(OSError):  # (gone meanwhile)
                        info = os.stat(each, dir_fd=folder, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):
                            size, files = size + info.st_size, files + 1
        return size, files


def _destroy(base: Path, name: str) -> None:
    """What the trash's ``name`` holds, deleted for good: never through a link (one there: the
    link alone), nor a file system mounted in it (never moved there)."""
    with safefs.folder(base / TRASH, base) as top:
        try:
            info = os.stat(name, dir_fd=top, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=top)
            return
        if _holds_mount(Path(os.readlink(f"/proc/self/fd/{top}")) / name):
            raise OSError(errno.EBUSY, "holds another file system", name)
        shutil.rmtree(name, dir_fd=top)


def _held(base: Path) -> dict[str, float] | None:
    """What's in the trash, by name, each with when it last changed; None if it isn't there."""
    try:
        fd = safefs.opened(base / TRASH, base, _READ)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return None
        raise
    with _closing(fd):
        found = {}
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):
                found[name] = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime
        return found


def _refused(exc: OSError) -> UserError:
    """Why a file or folder couldn't be moved, in the words the page shows."""
    reasons = {
        errno.EXDEV: (409, "It's on another drive than the trash (in the downloads' top)"),
        errno.EBUSY: (409, "Another drive is mounted in it: it can't go to the trash"),
        errno.ENOENT: (404, "It isn't there anymore"),
        errno.ELOOP: (409, "A link is on its way: dl-ui goes through none there"),
        errno.EACCES: (403, "dl-ui isn't allowed to move it: check its folder's permissions"),
        errno.EPERM: (403, "dl-ui isn't allowed to move it: check its folder's permissions"),
        errno.ENOSPC: (507, "No space is left to note where it goes"),
    }
    status, message = reasons.get(exc.errno or 0, (500, f"Couldn't move it: {exc.strerror}"))
    return UserError(message, status)


class Trash:
    """The trash, for the API: deleting, putting back, deleting for good, and what's there.
    One change at a time; what's been there for KEEP is deleted for good every hour."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.bus = manager.bus
        self._lock = asyncio.Lock()
        self._purger: asyncio.Task | None = None
        self._counting: set[asyncio.Task] = set()  # sizes being counted
        # Where each finished job's downloaded files are (as the downloads name them), as of
        # what the job was then: found once, as they rarely move (a library's thousands, found
        # for every deletion, took seconds)
        self._where: dict[str, tuple[tuple[Any, ...], dict[str, list[int]]]] = {}
        self._warming: asyncio.Task | None = None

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

    @staticmethod
    def _api(entry: dict[str, Any]) -> dict[str, Any]:
        name = PurePosixPath(entry["path"]).name
        expires = datetime.fromisoformat(entry["deleted_at"]) + KEEP
        return {
            "id": entry["id"],
            "name": name,
            "path": entry["path"],  # where it was
            "folder": bool(entry["folder"]),
            "kind": None if entry["folder"] else browse.kind(name),
            "size": entry["size"],  # once counted
            "files": entry["files"],
            "deleted_at": entry["deleted_at"],
            "expires_at": expires.isoformat(timespec="seconds"),
        }

    async def entries(self) -> list[dict[str, Any]]:
        """What's in the trash, the last deleted first."""
        return [self._api(entry) for entry in await self.store.trash_entries()]

    async def summary(self) -> dict[str, Any]:
        """How many things are in the trash, and how big they are (those counted so far)."""
        entries = await self.store.trash_entries()
        return {"count": len(entries), "size": sum(e["size"] or 0 for e in entries)}

    async def _publish(self) -> None:
        self.bus.publish("trash", await self.summary())

    async def trashed(self, job_id: str) -> set[int]:
        """The items of a job whose files are in the trash."""
        return set(await self.store.trashed(job_id))

    # --- deleting --------------------------------------------------------------

    def _rel(self, path: str) -> str | None:
        """A tool's word for where a file is, as the downloads name it ("a/b.jpg"), if it's in
        them (as it's written); else None."""
        for root in (os.path.normpath(self.settings.download_dir), str(self.base)):
            full = os.path.normpath(os.path.join(root, path))
            if full.startswith(os.path.join(root, "")):
                return os.path.relpath(full, root)
        return None

    async def _files_of(self, job: Job) -> dict[str, list[int]]:
        """Where a finished job's downloaded files are, as the downloads name them: ``{path:
        [idx]}``. As found before, while the job is as it was then (its state, and how many of
        its files are downloaded, of how many); the trash forgets those of a job whose files
        it takes or puts back (``_changed``)."""
        listing = job.listing or {}
        stamp = (job.status, job.finished_at, listing.get("state"), listing.get("done"))
        stamp += (listing.get("total"), len(job.files))
        if (kept := self._where.get(job.id)) and kept[0] == stamp:
            return kept[1]
        found: dict[str, list[int]] = {}
        for where, idxs in (await self.manager.where(job)).items():
            if idxs and (at := self._rel(where)):
                found.setdefault(at, []).extend(idxs)
        self._where[job.id] = (stamp, found)
        return found

    def warm(self) -> None:
        """Find where finished jobs' files are ahead of a deletion, in the background (as the
        downloads are looked through): the first one then takes no longer than the others."""
        if self._warming is None or self._warming.done():
            self._warming = asyncio.create_task(self._warm())

    async def _warm(self) -> None:
        for job in await self.manager.list_jobs():
            if job.status in DELETABLE:
                with contextlib.suppress(Exception):  # (removed meanwhile, say: as it's deleted)
                    await self._files_of(job)

    def _changed(self, job_ids: Iterable[str]) -> None:
        """Jobs whose files went to the trash, or came back: where they are, found again."""
        for job_id in job_ids:
            self._where.pop(job_id, None)

    async def _taken(self, path: str, folder: bool) -> list[tuple[str, int, str]]:
        """The jobs' downloaded files that deleting ``path`` takes away, ``(job_id, idx, where)``:
        every finished job's that has a file there (one deleted from a job's files is any other
        job's too, that downloaded it); a UserError (409) if a download that isn't finished
        (completed or cancelled) has a file there, or is to save one there; or, a folder (or a
        file not a finished download's), if it's in a folder such a download has files in (it
        may save more there)."""
        jobs = await self.manager.list_jobs()
        finished = {job.id for job in jobs if job.status in DELETABLE}
        self._where = {key: kept for key, kept in self._where.items() if key in finished}
        taken = []
        for job in jobs:
            if job.status in DELETABLE:
                for at, idxs in (await self._files_of(job)).items():
                    if _within(at, path):
                        taken += [(job.id, idx, at) for idx in idxs]
        for job in jobs:
            if job.status in DELETABLE:
                continue
            for where in await self.manager.where(job, pending=True):
                if not (at := self._rel(where)):
                    continue
                beside = (above := os.path.dirname(at)) and _within(path, above)
                if _within(at, path) or (beside and (folder or not taken)):
                    title = job.title or job.url
                    raise UserError(
                        f"{title} isn't finished and saves files here. You can delete this"
                        " once that download is completed or cancelled.",
                        409,
                    )
        return taken

    async def delete(self, rel: str) -> dict[str, Any]:
        """Move a file or folder of the downloads (``rel``, as the page names it: "a/b.jpg") to
        the trash, as an entry of its own; the jobs' downloaded files in it aren't downloaded
        anymore, nor chosen."""
        base = self.base
        try:
            real, name, folder = await asyncio.to_thread(_named, base, rel)
        except (ValueError, FileNotFoundError):
            raise UserError("No such file or folder", 404) from None
        except OSError as exc:
            raise _refused(exc) from exc
        path = (real / name).relative_to(base).as_posix()
        async with self._lock:
            taken = await self._taken(path, folder)
            trash_id = secrets.token_hex(6)
            entry = await self.store.add_trash(trash_id, path, folder)
            try:
                await asyncio.to_thread(_move_in, base, real, name, trash_id)
            except BaseException as exc:
                await self.store.delete_trash(trash_id)
                if isinstance(exc, OSError):
                    raise _refused(exc) from exc
                raise
            await self.store.trash_items(trash_id, taken)
            self._changed(job_id for job_id, _, _ in taken)
        log.info("moved %s to the trash (%s)", path, trash_id)
        for job_id in {job_id for job_id, _, _ in taken}:
            await self.manager.counted(job_id)
        self._count(trash_id, name)
        await self._publish()
        return self._api(entry)

    async def delete_item(self, job_id: str, idx: int) -> dict[str, Any]:
        """Move a job's downloaded file to the trash: a completed or cancelled job's."""
        job = await self.manager.get_job(job_id)
        if job.status not in DELETABLE:
            raise UserError(
                "A download's files can be deleted once it's completed or cancelled", 409
            )
        found = await self.manager.downloaded_file(job_id, idx)  # (404 if it isn't there)
        return await self.delete(found.relative_to(self.base).as_posix())

    def _count(self, trash_id: str, name: str) -> None:
        """Count how big an entry is, and its files, in the background (a folder's thousands)."""
        task = asyncio.create_task(self._counted(trash_id, name))
        self._counting.add(task)
        task.add_done_callback(self._counting.discard)

    async def _counted(self, trash_id: str, name: str) -> None:
        try:
            size, files = await asyncio.to_thread(_measure, self.base, trash_id, name)
        except OSError:
            return  # (gone meanwhile)
        await self.store.set_trash_size(trash_id, size, files)
        await self._publish()

    # --- putting back ------------------------------------------------------------

    async def restore(self, trash_id: str) -> dict[str, Any]:
        """Put an entry back where it was (see _put_back); the jobs' files in it are downloaded
        again, and chosen, where they're back. Where it went."""
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)):
                raise UserError("It isn't in the trash", 404)
            try:
                went = await asyncio.to_thread(_put_back, self.base, trash_id, entry["path"])
            except (ValueError, FileNotFoundError):
                await self.store.delete_trash(trash_id)  # (deleted by hand)
                await self._publish()
                raise UserError("It isn't in the trash anymore", 404) from None
            except OSError as exc:
                raise _refused(exc) from exc
            items = await self.store.in_trash(trash_id)
            back = [
                (job_id, idx)
                for job_id, idx, path in items
                if await asyncio.to_thread(_is_file, self.base, path)
            ]
            await self.store.untrash_items(back, done=True)
            await self.store.delete_trash(trash_id)  # (the rest: not downloaded, as they are)
            self._changed(job_id for job_id, _, _ in items)
        log.info("put %s back from the trash, as %s", entry["path"], went)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.counted(job_id)
        await self._publish()
        return {"path": went}

    async def bring_back(self, job_id: str, chosen: Collection[int]) -> None:
        """Files of a job in the trash that are chosen again: put back where they were (see
        _put_one_back), downloaded (and chosen) again; those no longer there (deleted for good
        meanwhile) are left to be downloaded again, as chosen."""
        trashed = await self.store.trashed(job_id)
        if not (wanted := {idx: trashed[idx] for idx in chosen if idx in trashed}):
            return
        touched = set()
        async with self._lock:
            back, gone = [], []
            for idx, (trash_id, path) in wanted.items():
                entry = await self.store.get_trash(trash_id)
                try:
                    there = entry is not None and await asyncio.to_thread(
                        _put_one_back, self.base, trash_id, entry["path"], path
                    )
                except (OSError, ValueError) as exc:
                    log.warning("couldn't put %s back from the trash: %s", path, exc)
                    there = False
                (back if there else gone).append((job_id, idx))
                if entry:
                    touched.add((trash_id, PurePosixPath(entry["path"]).name))
            await self.store.untrash_items(back, done=True)
            await self.store.untrash_items(gone, done=False)
            self._changed([job_id])
            held = await asyncio.to_thread(_held, self.base) or {}
            for trash_id, name in touched:
                if trash_id not in held:  # (emptied: the file was all it held)
                    await self.store.delete_trash(trash_id)
                else:
                    self._count(trash_id, name)
        await self._publish()

    # --- deleting for good -------------------------------------------------------

    async def remove(self, trash_id: str) -> None:
        """Delete an entry for good; the jobs' files in it stay not downloaded, nor chosen."""
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)):
                raise UserError("It isn't in the trash", 404)
            items = await self._destroy(entry)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.counted(job_id)
        await self._publish()

    async def _destroy(self, entry: dict[str, Any]) -> list[tuple[str, int, str]]:
        try:
            await asyncio.to_thread(_destroy, self.base, entry["id"])
        except OSError as exc:
            raise _refused(exc) from exc
        items = await self.store.in_trash(entry["id"])
        await self.store.delete_trash(entry["id"])
        log.info("deleted %s for good (%s)", entry["path"], entry["id"])
        return items

    async def empty(self) -> None:
        """Delete everything in the trash for good: what dl-ui put there, and anything else."""
        async with self._lock:
            items = []
            for entry in await self.store.trash_entries():
                items += await self._destroy(entry)
            for name in await asyncio.to_thread(_held, self.base) or {}:
                try:
                    await asyncio.to_thread(_destroy, self.base, name)
                except OSError as exc:
                    raise _refused(exc) from exc
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.counted(job_id)
        await self._publish()

    async def purge(self) -> None:
        """What's been in the trash for KEEP, deleted for good; and what was taken out of it
        by hand, forgotten. Not while the trash isn't there (the downloads' drive isn't
        mounted, say: everything would seem gone). What's there that dl-ui didn't put there (or
        didn't note, stopped as it did), deleted KEEP after it last changed."""
        long_ago = datetime.now(UTC) - KEEP
        async with self._lock:
            if (held := await asyncio.to_thread(_held, self.base)) is None:
                return
            items, known = [], set()
            for entry in await self.store.trash_entries():
                known.add(entry["id"])
                if entry["id"] not in held:
                    items += await self.store.in_trash(entry["id"])
                    await self.store.delete_trash(entry["id"])
                elif datetime.fromisoformat(entry["deleted_at"]) <= long_ago:
                    try:
                        items += await self._destroy(entry)
                    except UserError as exc:
                        log.warning("couldn't empty %s from the trash: %s", entry["path"], exc)
            for name, changed in held.items():
                if name not in known and changed <= long_ago.timestamp():
                    try:
                        await asyncio.to_thread(_destroy, self.base, name)
                    except OSError as exc:
                        log.warning("couldn't empty %s from the trash: %s", name, exc)
            unsized = [e for e in await self.store.trash_entries() if e["size"] is None]
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.counted(job_id)
        for entry in unsized:  # (dl-ui stopped as they were counted)
            self._count(entry["id"], PurePosixPath(entry["path"]).name)
        await self._publish()

    async def _purge_hourly(self) -> None:
        while True:
            try:
                await self.purge()
            except Exception:  # a disk that's gone, say: next time
                log.exception("couldn't empty the trash of what's been there long enough")
            await asyncio.sleep(PURGE_INTERVAL)
