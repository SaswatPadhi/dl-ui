"""Each file's copies: the files of every job, chosen or downloaded, pictures and videos alone,
compared as what they look like comes to be known (``dlui.alike``), and how many copies each has.

What's compared of a file is what's there already: its job's listing, and the fingerprint kept
beside its picture (``media.thumbs``) as that's made; nothing is fetched for it. A job's files are
gathered again as they change (the store tells as it writes them: listed, chosen, downloaded,
trashed), or as a picture of one is fingerprinted. Nothing of it is kept: it's gathered again as
dl-ui starts, a job at a time, in the background, and a picture kept from before fingerprints is
fingerprinted as it's found.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import time
from pathlib import Path
from typing import TYPE_CHECKING

from dlui import alike, safefs
from dlui.alike import Index, Likeness, Print
from dlui.media import thumbs
from dlui.media.thumbs import thumb_id

if TYPE_CHECKING:
    from dlui.downloaders import Item
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

AGAIN_AFTER = 1.0  # s: a job's files are gathered again once its changes stop for so long
LEASE = 10.0  # s: what an open copies window lacks is fetched first, while it asks within this
RESTING = 300.0  # s: a file whose picture couldn't be had isn't asked for again before this


def video(name: str) -> bool | None:
    """Whether a file is a video (True) or a picture (False) by its name; None for neither."""
    kind = mimetypes.guess_type(name)[0] or ""
    return True if kind.startswith("video/") else False if kind.startswith("image/") else None


def key_of(job_id: str, item: Item) -> str:
    """Which file a job's file is, as compared: downloaded, where it is (the same file, whichever
    jobs have it); else its job and its number."""
    return f"p:{item.path}" if item.done and item.path else f"j:{job_id}:{item.idx}"


class Copies:
    """The files compared (``index``), their copies (``pairs``, both ways), and whose they are."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.index = Index()
        self.pairs: dict[str, dict[str, Likeness]] = {}  # by file: its copies, how alike each is
        self.ignored: set[tuple[str, str]] = set()  # pairs said not to be copies (the lesser first)
        self._owners: dict[str, set[str]] = {}  # by file: the jobs that have it
        self._files: dict[str, set[str]] = {}  # by job: its files compared
        self._keys: dict[str, dict[int, str]] = {}  # by job: which file each of its files is
        self._removed: set[str] = set()  # jobs (as a gathering under way may end after)
        self._read: dict[Path, thumbs.Fingerprint] = {}  # pictures' fingerprints, read once
        self._due: dict[str, asyncio.Task[None]] = {}  # jobs to gather again, soon
        self._unread: dict[Path, None] = {}  # pictures kept from before fingerprints (in order)
        self._work: asyncio.Task[None] | None = None
        self._fixing: asyncio.Task[None] | None = None  # (fingerprints them)
        self._wanted: dict[str, float] = {}  # by file: till when an open window lacks its picture
        self._getting: dict[str, asyncio.Task[None]] = {}  # (fetching it)
        self._unseen: dict[str, float] = {}  # by file: till when its picture isn't asked for

    def start(self) -> None:
        """Gather every job's files, in the background, and those of each as it changes (the
        store tells as it writes them)."""
        self.manager.store.written = self.written
        thumbs.listen(self.fingerprinted)
        self._work = asyncio.create_task(self._gather_all())

    async def stop(self) -> None:
        self.manager.store.written = lambda job_id: None
        thumbs.unlisten(self.fingerprinted)
        tasks = [self._work, self._fixing, *self._due.values(), *self._getting.values()]
        tasks = [task for task in tasks if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _gather_all(self) -> None:
        self.ignored = await self.manager.store.ignored()
        for job_id, *_ in await self.manager.store.job_heads():
            with contextlib.suppress(Exception):  # (gone meanwhile, say: as it changes)
                await self._gather(job_id)

    # --- as things change ----------------------------------------------------------------------

    def written(self, job_id: str) -> None:
        """A job's files were written (``Store.written``): gathered again soon."""
        self._soon(job_id)

    def fingerprinted(self, picture: Path) -> None:
        """A picture's fingerprint was kept: its job's files are gathered again soon."""
        self._read.pop(picture, None)
        if picture.parent.name == "thumbs":
            self._soon(picture.parent.parent.name)

    def removed(self, job_id: str) -> None:
        """A job removed: its files are no longer compared (but those another job has too)."""
        self._removed.add(job_id)
        if task := self._due.pop(job_id, None):
            task.cancel()
        self._keys.pop(job_id, None)
        for key in self._files.pop(job_id, set()):
            self._disown(key, job_id)

    def _soon(self, job_id: str) -> None:
        if job_id not in self._due and job_id not in self._removed:
            self._due[job_id] = asyncio.create_task(self._later(job_id))

    async def _later(self, job_id: str) -> None:
        await asyncio.sleep(AGAIN_AFTER)
        self._due.pop(job_id, None)
        try:
            await self._gather(job_id)
        except Exception:  # (gone meanwhile, say: removed)
            log.debug("couldn't gather job %s's files to compare", job_id, exc_info=True)

    # --- gathering -----------------------------------------------------------------------------

    async def _gather(self, job_id: str) -> None:
        """A job's files, as they are now, compared."""
        items = await self.manager.store.list_items(job_id)
        folder = self.manager.pictures.folder(job_id) / "thumbs"
        prints, read, unread = await asyncio.to_thread(self._prints, job_id, items, folder)
        if job_id in self._removed:  # (meanwhile)
            return
        self._read.update(read)
        self._unread.update(dict.fromkeys(unread))
        if self._unread and not self._fixing:
            self._fixing = asyncio.create_task(self._refingerprint())
        by_idx = {item.idx: key for item in items if (key := key_of(job_id, item)) in prints}
        for idx, key in self._keys.get(job_id, {}).items():  # downloaded since: its path now
            if key.startswith("j:") and (now := by_idx.get(idx)) and now.startswith("p:"):
                await self._rekey(key, now)
        self._keys[job_id] = by_idx
        was = self._files.get(job_id, set())
        for key in was - prints.keys():
            self._disown(key, job_id)
        for key, p in prints.items():
            self._owners.setdefault(key, set()).add(job_id)
            if self.index.prints.get(key) != p:
                self._put(p)
        self._files[job_id] = set(prints)

    def _prints(
        self, job_id: str, items: list[Item], folder: Path
    ) -> tuple[dict[str, Print], dict[Path, thumbs.Fingerprint], list[Path]]:
        """What's compared of a job's files: those chosen or downloaded, pictures and videos, with
        what their pictures kept look like (a picture's own first: from the file, downloaded); the
        fingerprints read anew; and the pictures kept from before fingerprints. (In a thread: it
        reads, and changes nothing.)"""
        root = self.manager.settings.download_dir
        try:
            kept = safefs.names(folder, root)
        except OSError:  # (none yet)
            kept = set()
        prints, read, unread = {}, {}, []
        for item in items:
            if (
                item.gone
                or not (item.selected or item.done)
                or (moving := video(item.name)) is None
            ):
                continue
            found = None
            for url in () if moving else (f"file:{item.key}", item.thumb, f"video:{item.key}"):
                if not url:  # (a video's is its frames': its cover isn't)
                    continue
                picture = folder / f"{thumb_id(url)}.webp"
                if found := self._read.get(picture):
                    break
                if f"{picture.stem}.phash" in kept and (found := thumbs.fingerprint(picture, root)):
                    read[picture] = found
                    break
                if picture.name in kept:
                    unread.append(picture)
            key = key_of(job_id, item)
            prints[key] = Print(
                key,
                moving,
                alike.name_of(item.name),
                picture=found.looks if found else None,
                width=found.width if found else None,
                height=found.height if found else None,
                duration=item.duration,
            )
        return prints, read, unread

    async def _refingerprint(self) -> None:
        """Fingerprint the pictures kept from before fingerprints, one at a time, those of the
        files compared alone; each tells as it's done (``fingerprinted``)."""
        root = self.manager.settings.download_dir
        try:
            while self._unread:
                picture = next(iter(self._unread))
                del self._unread[picture]
                with contextlib.suppress(OSError):
                    await thumbs.refingerprint(picture, root)
        finally:
            self._fixing = None

    # --- the copies ----------------------------------------------------------------------------

    def _put(self, p: Print) -> None:
        """A file compared as it is now: its copies anew."""
        self._unpair(p.key)
        self.index.add(p)
        copies = self.index.copies(p)
        self.pairs[p.key] = copies
        for other, likeness in copies.items():
            self.pairs.setdefault(other, {})[p.key] = likeness

    def _unpair(self, key: str) -> None:
        for other in self.pairs.pop(key, {}):
            if (theirs := self.pairs.get(other)) is not None:
                theirs.pop(key, None)

    def _disown(self, key: str, job_id: str) -> None:
        """A file no longer a job's: no longer compared, if it's no other's."""
        owners = self._owners.get(key, set())
        owners.discard(job_id)
        if not owners:
            self._owners.pop(key, None)
            self._unpair(key)
            self.index.remove(key)

    async def _rekey(self, was: str, now: str) -> None:
        """A job's file downloaded, known by its path now: what it was said not to be a copy of,
        it still isn't."""
        if not any(was in pair for pair in self.ignored):
            return
        await self.manager.store.rekey_ignored(was, now)
        self.ignored = await self.manager.store.ignored()

    def ignore(self, pairs: set[tuple[str, str]]) -> None:
        """Files said not to be copies of each other (each pair the lesser first)."""
        self.ignored |= pairs

    def unignore(self, pairs: set[tuple[str, str]]) -> None:
        """Files no longer said not to be."""
        self.ignored -= pairs

    def copies_of(self, key: str) -> dict[str, Likeness]:
        """A file's copies (or files that may well be), and how alike each is, but those it was
        said not to be a copy of."""
        return {
            other: likeness
            for other, likeness in self.pairs.get(key, {}).items()
            if (min(key, other), max(key, other)) not in self.ignored
        }

    # --- what an open window lacks --------------------------------------------------------------

    def want(self, keys: list[str]) -> bool:
        """An open copies window lacks what these files look like: their pictures are fetched first
        (before those the file picker asks for), as long as it asks again within LEASE; then those
        waiting their turn aren't, and those under way finish. Whether any is on its way. (Not a
        video's: what it looks like is its frames', which its picture doesn't tell.)"""
        now = time.monotonic()
        for key in keys:
            if (p := self.index.prints.get(key)) is None or p.video:
                continue
            if self._unseen.get(key, 0) > now or (where := self._where(key)) is None:
                continue
            self._wanted[key] = now + LEASE
            if key not in self._getting:
                self._getting[key] = asyncio.create_task(self._get(key, *where))
        return any(key in self._getting for key in keys)

    def _where(self, key: str) -> tuple[str, int] | None:
        """A job's file a file compared is (downloaded: any job's that has it)."""
        for job_id in self._owners.get(key, ()):
            for idx, of in self._keys.get(job_id, {}).items():
                if of == key:
                    return job_id, idx
        return None

    async def _get(self, key: str, job_id: str, idx: int) -> None:
        fetching = asyncio.create_task(self.manager.pictures.thumbnail(job_id, idx, rank=-1))
        try:
            while not fetching.done():
                if self._wanted.get(key, 0) < time.monotonic():  # (no window asks: none more)
                    fetching.cancel()
                    break
                await asyncio.wait({fetching}, timeout=min(1.0, LEASE))
            try:
                await fetching
            except asyncio.CancelledError:
                if (me := asyncio.current_task()) and me.cancelling():
                    raise
                return
            except Exception:  # (it has none, or it failed: not asked for again for a while)
                self._unseen[key] = time.monotonic() + RESTING
                return
            await self._gather(job_id)  # (what it looks like: known as the window asks next)
        finally:
            self._getting.pop(key, None)
            self._wanted.pop(key, None)

    def counts(self, key: str) -> list[int] | None:
        """How many copies a file has, itself among them, and how many of those are downloaded;
        None if it has no other."""
        if not (copies := self.copies_of(key)):
            return None
        downloaded = sum(k.startswith("p:") for k in (key, *copies))
        return [1 + len(copies), downloaded]
