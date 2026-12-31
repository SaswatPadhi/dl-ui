"""The download folder's files, compared too.

They're found by walking it: FIRST_WALK after dl-ui starts, every WALK_EVERY then, and soon after
something's moved to the trash or out of it; a job's, as they're downloaded. What's known of each
is kept with its picture and its clips there (``disk.peeks``), by its path, size and time. Those
not made yet are made from the file in the background, and what it looks like with them: a file
just downloaded first, then the photos there, then the videos, from the newest, as many at once as
Settings says (one, by default: ``Rules.fingerprints``), at the lowest priorities, and not while
what a window shows is being made. What's kept of a file goes as a walk finds it gone or changed
(but in the trash, as it was), or as it's purged; and what nothing explains, every PRUNE_EVERY.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import time
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from dlui.alike import Print
from dlui.disk import browse, peeks, storage, trash_fs
from dlui.media import previews, thumbs
from dlui.queue.dupes.prints import video
from dlui.queue.tasks import CLIPS, FOLDER, PICTURES

if TYPE_CHECKING:
    from dlui.disk.peeks import Peeks
    from dlui.queue.dupes.copies import Copies

log = logging.getLogger(__name__)

AGAIN_AFTER = 1.0  # s: files are read again once their changes stop for so long (jobs' too)
RESTS = 10  # times as long as it took: jobs' files gathered, or the sets listed, again, at soonest
FIRST_WALK = 60.0  # s after dl-ui starts: the download folder's files are compared from then on
WALK_EVERY = 300.0  # s: it's walked again (for what others put there, or took away)
PRUNE_EVERY = 86400.0  # s: what's kept that nothing explains, made that long ago, goes (``_sweep``)


def _compared(name: str) -> bool:
    """Whether a file of the download folder is compared, by its name."""
    return video(name) is not None


def _under(path: str, folders: Collection[str]) -> bool:
    """Whether a file of the download folder (at ``path``) is in one of these folders ("": the
    download folder itself)."""
    parts = path.split("/")
    return any("/".join(parts[:n]) in folders for n in range(len(parts)))


class Folder:
    """The download folder's files, compared too (``compare``): found by walking it, or as they're
    downloaded; what's kept of each read, and its picture and clips made, where there are none."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        # Its files: by path, their size and time (as listings say), and what's compared of each
        # (by file); the names their pictures have there (peeks.key_of's); those whose pictures or
        # clips are still to be made, the last first (by path: its name, and what it lacks:
        # PICTURES, CLIPS), those that couldn't be for now (tried as it's walked again), and by
        # name, those that can't be, or were stopped (till they change, or dl-ui starts again)
        self.peeks: Peeks | None = None  # (None: its files aren't compared)
        self.files: dict[str, tuple[int, str]] = {}
        # Its files that what's kept of is kept for: those compared, the others (hidden ones,
        # archives, links) and those in folders that couldn't be read, as they were before
        self.seen: dict[str, tuple[int, str]] | None = None  # (None: not walked yet)
        self.prints: dict[str, Print] = {}
        self._kept_as: dict[str, str] = {}  # (by name: its path)
        self._clips_named: dict[str, str] = {}  # (by its clips' name: a video's path)
        self._clips_for: previews.Choice | None = None  # (as Settings had its clips then)
        self.unmade: dict[str, tuple[str, str]] = {}
        self._unmade_yet: dict[str, tuple[str, str]] = {}
        self._unmakeable: set[str] = set()
        self.making: set[str] = set()  # (under way, by name)
        self._redo: set[str] = set()  # paths whose fingerprints were kept: read again soon
        self._walk_soon = asyncio.Event()
        self._walk_first = asyncio.Event()  # (the first one now: a window asks for all copies)
        self.walked = False  # (once, since dl-ui started)
        # Files downloaded since the last walk began, as they were found (None: none has begun)
        self.since: dict[str, tuple[int, str]] | None = None
        self._walking: asyncio.Task[None] | None = None
        self._makes: asyncio.Task[None] | None = None
        self._pruned = -math.inf  # (time.monotonic(): when old ones last went)
        self._redoing: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()  # (runs' files, looked at: ``came``)

    def compare(self, peeks: Peeks) -> None:
        """Compare the download folder's files too, with what the Downloads window keeps of them
        (``peeks``: their small copies, and what's known of them)."""
        self.peeks = peeks

    def start(self) -> None:
        """Walk it now and then, if it's compared."""
        if self.peeks:
            self._walking = asyncio.create_task(self._walk_now_and_then())

    def under_way(self) -> list[asyncio.Task[None] | None]:
        """What it does in the background, to be stopped with dl-ui."""
        return [self._walking, self._makes, self._redoing, *self._tasks]

    def keeps(self, picture: Path) -> bool:
        """Whether a picture (or a clip) is one of its files', rather than a job's."""
        return self.peeks is not None and picture.parent == self.peeks.folder

    def fingerprinted(self, picture: Path) -> None:
        """The fingerprint of one of its pictures was kept (or of a clip's frames): the file it's
        of is read again soon."""
        if picture.suffix == ".mp4":  # (a clip, named for its video's clips)
            path = self._clips_of(picture.stem.rpartition("-")[0])
        else:
            path = self._kept_as.get(picture.stem)
        if path is not None:
            self._redo.add(path)
            if not self._redoing:
                self._redoing = asyncio.create_task(self._redo_later())

    def _clips_of(self, name: str) -> str | None:
        """The video of the download folder's whose clips are named so (``previews.clips_id``'s,
        as Settings has them now: as they change, so do the names)."""
        if self._clips_for is not previews.chosen:
            self._clips_named = {
                previews.clips_id(peeks.key_of(path, *about)): path
                for path, about in self.files.items()
                if video(path)
            }
            self._clips_for = previews.chosen
        return self._clips_named.get(name)

    def reclipped(self) -> None:
        """Settings' clips changed (``Copies.reclipped``): its videos' are read again."""
        self._redo |= {path for path in self.files if video(path)}
        if self._redo and not self._redoing:
            self._redoing = asyncio.create_task(self._redo_later())

    def stop_making(self, *kinds: str) -> None:
        """The download folder's files waiting for their pictures (PICTURES), or clips (CLIPS), no
        longer do, as the running tasks ask: not till dl-ui starts again, or they change."""
        for path, (name, kind) in list(self.unmade.items()):
            if kind in kinds:
                self._unmakeable.add(name)  # (not as they're read again)
                del self.unmade[path]

    def on_disk(self, path: str) -> tuple[int, str] | None:
        """A file of the download folder's size and time (as listings say), as it was last walked;
        None for one that wasn't there then, or isn't compared."""
        return self.files.get(path)

    def walk_soon(self) -> None:
        """Something was moved to the trash, or out of it: the download folder's walked again soon
        (once its files are compared)."""
        self._walk_soon.set()

    def walk_now(self) -> None:
        """A window asks for all copies: if dl-ui just started, it's walked now."""
        self._walk_first.set()

    async def _walk_now_and_then(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._walk_first.wait(), FIRST_WALK)
        while True:
            self._walk_soon.clear()
            try:
                await self._walk()
            except Exception:  # (a bug: logged; walked again, later)
                log.exception("Failed to compare the files in Downloads")
            self.walked = True  # (or it isn't there)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._walk_soon.wait(), WALK_EVERY)
            await asyncio.sleep(AGAIN_AFTER)  # (all of what's moved: a folder's files, say)

    async def _walk(self) -> None:
        """The download folder's files, as they are now, compared (not while it isn't there: its
        drive not mounted, say)."""
        base = self.manager.settings.download_dir.resolve()
        if not await asyncio.to_thread(base.is_dir):
            return
        self.since = {}
        cache = self.manager.settings.cache_dir
        walked = await asyncio.to_thread(browse.totals, base, peeks.kept_of, cache)
        files = {path: about for path, about in walked.files.items() if _compared(path)}
        others = walked.hidden | walked.linked  # (and the archives:)
        others |= {path: about for path, about in walked.files.items() if path not in files}
        async with self.copies.lock:
            files |= self.since  # (it may have been past them by then)
            self.unmade = self._unmade_yet | self.unmade  # (those that couldn't be: last)
            self._unmade_yet = {}
            was, self.files = self.files, files
            if was != files:
                self.copies.version += 1
            self._clips_for = None  # (its videos' clips' names, found again)
            self.copies.checksums.walked(files)
            changed = {path: about for path, about in files.items() if was.get(path) != about}
            for path, about in was.items():
                if files.get(path) != about:
                    self.forget(path, about, gone=path not in files)
            await self.copies.shown([f"p:{path}" for path in was if path not in files])
            if self.walked:
                await self.read(changed)
            else:  # (the first one: what's still to be made of those kept is found too)
                await self.read(files, files.keys() - changed.keys())
            self.copies.checksums.recount()
            self.copies.checksums.later()  # (of the same size as others now, say)
        before = was if self.seen is None else self.seen  # (the first walk: those kept)
        seen = files | others
        if walked.unread:  # (what's in them couldn't be read just now: as it was)
            unread = {path: about for path, about in before.items() if _under(path, walked.unread)}
            seen = unread | seen
        self.seen = seen
        await self._drop({path: about for path, about in before.items() if seen.get(path) != about})
        if time.monotonic() - self._pruned > PRUNE_EVERY:
            self._pruned = time.monotonic()
            try:
                await self._sweep()
            except OSError as exc:  # (the trash couldn't be read, say: what's in it is kept)
                log.warning("Could not delete stored data for files that no longer exist: %s", exc)

    async def _drop(self, stale: Mapping[str, tuple[int, str]]) -> None:
        """What's kept of these files (by path: their size and time, as they were) deleted, but
        of those the trash holds as they were (put back, they have it); and what those gone were
        said not to be copies of."""
        if not stale or not self.peeks:
            return
        base = self.manager.settings.download_dir.resolve()
        if entries := await self.manager.store.trash_entries():
            held = await asyncio.to_thread(trash_fs.held_as, base, entries, stale)
            stale = {path: about for path, about in stale.items() if path not in held}
        await self.gone(stale)

    async def gone(self, files: Mapping[str, tuple[int, str]]) -> None:
        """These files are gone, or not as they were (by path: their size and time, as they
        were): what's kept of them deleted, and what those no longer there were said not to be
        copies of. (A file put back as it was is had again, as a walk finds it.)"""
        if files and self.peeks:
            await asyncio.to_thread(self.peeks.drop, files)
        there = self.seen or {}
        await self.copies.forget_ignored(keys=[f"p:{path}" for path in files if path not in there])

    async def _sweep(self) -> None:
        """What's kept that nothing explains deleted, if it was made PRUNE_EVERY ago or more: what's
        kept of the download folder's files as they are now, and of those in the trash as they
        were, stays (``Peeks.sweep``)."""
        assert self.peeks
        base = self.manager.settings.download_dir.resolve()
        entries = await self.manager.store.trash_entries()
        held = await asyncio.to_thread(trash_fs.held_files, base, entries, peeks.kept_of)
        files = held | (self.seen or {}) | self.files
        await asyncio.to_thread(self.peeks.sweep, files, time.time() - PRUNE_EVERY)

    def came(self, files: Iterable[str]) -> None:
        """A run ended, and these are the files its tool saved (as it names them): looked at now,
        those its job doesn't list too (curl's, listed as they're asked for)."""
        root = self.manager.settings.download_dir
        paths = {at for file in files if (at := browse.downloads_path(file, root))}
        if paths and self.since is not None:  # (else the first walk finds them)
            self._tasks.add(task := asyncio.create_task(self._came(paths)))
            task.add_done_callback(self._tasks.discard)

    async def _came(self, paths: Collection[str]) -> None:
        async with self.copies.lock:
            await self.come(paths)

    async def come(self, paths: Collection[str]) -> None:
        """Files just downloaded, found in the download folder at once, as its walk would find
        them: their pictures and clips are made next."""
        base = self.manager.settings.download_dir.resolve()
        found = await asyncio.to_thread(browse.about, base, filter(_compared, paths))
        if files := {path: about for path, about in found.items() if self.files.get(path) != about}:
            self.files |= files
            if self.seen is not None:  # (what's kept of them goes with them, from now on)
                self.seen |= files
            self.since = (self.since or {}) | files
            self.copies.version += 1
            self._clips_for = None
            await self.read(files)

    def forget(self, path: str, about: tuple[int, str], gone: bool) -> None:
        """A file of the download folder isn't what it was (``about``: its size and time then), or
        it's gone."""
        self.copies.change(f"p:{path}")
        self._kept_as.pop(peeks.key_of(path, *about), None)
        self.copies.checksums.forget(path)
        if gone:
            self.prints.pop(f"p:{path}", None)
            self.unmade.pop(path, None)
            self._unmade_yet.pop(path, None)

    async def read(self, files: dict[str, tuple[int, str]], known: Collection[str] = ()) -> None:
        """What's compared of these files of the download folder (by path: their sizes and
        times), read anew (but of those ``known`` still: ``Reader.of_folder``); their pictures and
        clips that aren't kept, to be made: of these files before others found before."""
        prints, names, unmade, framed, unframed, summed = await asyncio.to_thread(
            self.copies.reader.of_folder, files, known
        )
        self.copies.reader.frames.update(framed)
        self.copies.fingerprints.reframe_later(unframed)
        self.copies.change(*(key for key, p in prints.items() if self.prints.get(key) != p))
        self.copies.checksums.known.update(summed)
        self.prints.update(prints)
        self._kept_as.update(names)
        for path in files:  # (one that waits still, as it was, keeps its turn)
            if self.unmade.get(path) != unmade.get(path):
                self.unmade.pop(path, None)
        # (the last goes first: photos, before videos, which take longer; the newest of each)
        for path in sorted(unmade, key=lambda path: (video(path) is not True, files[path][1])):
            if unmade[path][0] not in self._unmakeable | self.making:
                self.unmade[path] = unmade[path]
        if self.unmade and not self._makes:
            self._makes = asyncio.create_task(self._make())
        self.copies.fingerprints.wake()  # (more to do: there may be room for it)
        await self.copies.shown(prints)

    async def read_now(self, path: str) -> None:
        async with self.copies.lock:
            if (about := self.files.get(path)) is not None:
                await self.read({path: about})

    async def _redo_later(self) -> None:
        """The files of the download folder whose fingerprints were kept meanwhile, read again."""
        try:
            while self._redo:
                await asyncio.sleep(AGAIN_AFTER)
                async with self.copies.lock:
                    paths, self._redo = self._redo, set()
                    await self.read({p: self.files[p] for p in paths if p in self.files})
        finally:
            self._redoing = None

    async def _make(self) -> None:
        """Make the pictures and clips of the download folder's files that aren't kept, from the
        files, as many at once as Settings says (``Rules.fingerprints``), at the lowest
        priorities, and not while what a window shows is being made, nor while the disk is too
        full for downloads; what each looks like is told as it's kept (``fingerprinted``)."""
        try:
            async with self.copies.fingerprints.crew(
                lambda: self.copies.rules.fingerprints
            ) as crew:
                while self.unmade or crew.busy:
                    if not self.unmade:
                        await crew.wait()  # (more may come meanwhile)
                        continue
                    await crew.room()
                    await self.manager.pictures.unviewed()
                    if await asyncio.to_thread(storage.problem, self.manager.settings):
                        await crew.idle()
                        return  # (as it's walked again)
                    if self.unmade:
                        path, (name, lacks) = self.unmade.popitem()
                        self.making.add(name)
                        crew.go(self._make_one(path, name, lacks))
        finally:
            self._makes = None

    async def _make_one(self, path: str, name: str, lacks: str) -> None:
        """Make a file of the download folder's picture (unless it ``lacks`` its clips alone),
        then its clips, if it's a video and Settings has them ahead of time; not while a download
        writes it."""
        assert self.peeks
        what, moving = path.rpartition("/")[2], video(path) is True
        doing = functools.partial(self.copies.fingerprints.hashing, FOLDER)
        try:
            if (
                not self.copies.jobs_of(f"p:{path}")
                and path in await self.manager.files.writing_now()
            ):
                return  # (as it's done)
            if lacks == PICTURES and not await doing(
                what, self.looked_at(path, name, shown=False), kind=PICTURES
            ):
                self._unmakeable.add(name)  # (none, or stopped: not as it's read again, either)
                return
            if not (moving and previews.chosen.clips_ahead):
                return
            for n in range(await self.peeks.clips(path)):
                await self.manager.pictures.unviewed()
                cut = self.peeks.clip(path, n, shown=False)
                if not await doing(f"{what} · Clip {n + 1}", cut, kind=CLIPS):
                    self._unmakeable.add(name)
                    return
        except OSError as exc:  # (no CPU to spare for it in time, say: as it's walked again)
            log.debug("Could not make the thumbnail or clips of %s: %s", path, exc)
            self._unmade_yet[path] = name, lacks
        finally:
            self.making.discard(name)

    async def looked_at(
        self, path: str, name: str, shown: bool = True
    ) -> thumbs.Fingerprint | bool | None:
        """What a file of the download folder's looks like, for an open copies window (``shown``;
        else in the background): its picture, made if it isn't kept, its fingerprint with it, or
        else that alone (a picture kept from before fingerprints; not a video's, which its
        picture tells little of: True); None if there's none."""
        assert self.peeks
        root = self.manager.settings.cache_dir
        if (made := await self.peeks.picture(path, shown)) is None:
            return None
        if (found := await asyncio.to_thread(thumbs.fingerprint, made, root)) or video(path):
            return found or True
        return await self._measured(path, name)

    async def _measured(self, path: str, name: str) -> thumbs.Fingerprint | None:
        """The fingerprint of a picture of the download folder's (``name``: where it's kept with
        the small copies), made from it, and kept; None if it isn't one (or it's gone): not made
        again till it changes."""
        assert self.peeks
        root, cache = self.manager.settings.download_dir, self.manager.settings.cache_dir
        found = None
        if (real := await asyncio.to_thread(browse.resolve, root.resolve(), path)) is not None:
            found = await thumbs.measure(real, self.peeks.folder / f"{name}.webp", root, cache)
        if found is None:
            self._unmakeable.add(name)
        return found
