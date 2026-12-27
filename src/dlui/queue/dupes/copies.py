"""Each file's copies: the files of every job, chosen or downloaded, and those in the download
folder, pictures and videos alone, compared as what they look like comes to be known
(``dlui.alike``), and how many copies each has.

What's compared of a file is what's there already: its job's listing, the fingerprint kept beside
its picture (``media.thumbs``) as that's made, and a video's clips' frames', as they're cut
(``media.previews``); nothing is fetched for it. A job's files are gathered again as they change
(the store tells as it writes them: listed, chosen, downloaded, trashed), as a picture or a clip
of one is fingerprinted, or as Settings' clips change (cut at other places: a video's frames are
those of its clips cut since). A picture kept from before fingerprints is fingerprinted as it's
found.

The files compared, and their copies, are kept in the database as they change (``compared``),
and are all there as dl-ui starts. Every job's files are gathered then, a job at a time, in the
background: only what changed since is read, and compared, again.

The download folder's files are found by walking it: FIRST_WALK after dl-ui starts, every
WALK_EVERY then, and soon after something's moved to the trash or out of it; a job's, as they're
downloaded. What's known of each is kept with its picture and its clips there (``disk.peeks``), by
its path, size and time. Those not made yet are made from the file in the background, and what it
looks like with them: a file just downloaded first, then the photos there, then the videos, from
the newest, as many at once as Settings says (one, by default: ``Rules.fingerprints``), at the
lowest priorities, and not while what a window shows is being made. A downloaded file is one file
compared, whichever jobs have it, the download folder too: what its jobs' listings say of it, with
what the folder's kept of it if they have none.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import math
import os
import time
from collections import Counter
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
)
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from dlui import alike, safefs
from dlui.alike import Clip, Index, Likeness, Print, Rules
from dlui.disk import browse, peeks, storage, sums
from dlui.media import previews, thumbs
from dlui.media.previews import MOST_CLIPS, preview_id
from dlui.media.thumbs import thumb_id
from dlui.queue.dupes import compared
from dlui.queue.dupes.sets import CopySet, File, sets_of
from dlui.queue.tasks import CLIPS, COMPARING, DUPLICATES, FOLDER, HASHING, PICTURES, Task

if TYPE_CHECKING:
    from dlui.disk.peeks import Peeks
    from dlui.downloaders import Downloader, Item
    from dlui.queue import JobManager

log = logging.getLogger(__name__)
_T = TypeVar("_T")
NONE: Mapping[str, Print] = MappingProxyType({})

AGAIN_AFTER = 1.0  # s: a job's files are gathered again once its changes stop for so long
LEASE = 10.0  # s: what an open copies window lacks is fetched first, while it asks within this
RESTING = 300.0  # s: a file whose picture couldn't be had isn't asked for again before this
FIRST_WALK = 60.0  # s after dl-ui starts: the download folder's files are compared from then on
WALK_EVERY = 300.0  # s: it's walked again (for what others put there, or took away)
PRUNE_EVERY = 86400.0  # s: old pictures and clips of files no longer there go (``Peeks.prune``)
SLICE = 0.02  # s: compared at once at most, then as long a rest (``_rested``)
FEW = 100  # files of the download folder's: so many at most are just downloaded, or looked for
KEPT_AFTER = 5.0  # s: files compared are kept so long after they change (with those since)
KEPT_AT_ONCE = 500  # (so many in a transaction)
STOPPING = 3.0  # s: kept as dl-ui stops, at most


async def _rested(began: float) -> float:
    """Once files have been compared for SLICE s (since ``began``, by the loop's time), as long a
    rest, for all else to have its turn: as a big library's were compared, whatever was asked of
    dl-ui waited for a second or two. When they're compared since, then."""
    loop = asyncio.get_running_loop()
    if (took := loop.time() - began) <= SLICE:
        return began
    await asyncio.sleep(took)
    return loop.time()


class Crew:
    """Up to ``size()`` jobs at once (Settings', as it is as each starts), each a task; those under
    way as it's left (stopped) stopped too."""

    def __init__(self, size: Callable[[], int]) -> None:
        self._size = size
        self._doing: set[asyncio.Task[Any]] = set()
        self._done = asyncio.Event()  # (one done, or woken: there may be more to start)

    @property
    def busy(self) -> bool:
        return bool(self._doing)

    def wake(self) -> None:
        """There may be more to start now: more to do, or more at once (Settings changed)."""
        self._done.set()

    async def wait(self) -> None:
        """Till one is done, or it's woken."""
        self._done.clear()
        await self._done.wait()

    async def room(self) -> None:
        """Till fewer are under way than there may be."""
        while len(self._doing) >= self._size():
            await self.wait()

    def go(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(work)
        self._doing.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[Any]) -> None:
        self._doing.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.warning("couldn't fingerprint or checksum a file: %s", exc, exc_info=exc)
        self._done.set()

    async def idle(self) -> None:
        """Till none is under way."""
        while self._doing:
            await self.wait()

    async def __aenter__(self) -> Crew:
        return self

    async def __aexit__(self, *_: object) -> None:
        for task in self._doing:
            task.cancel()
        await asyncio.gather(*self._doing, return_exceptions=True)


def video(name: str, tool: Downloader | None = None, item: Item | None = None) -> bool | None:
    """Whether a file is a video (True) or a picture (False) by its name, as the Downloads window
    has them (``browse.kind``: whatever Python's types say there); None for neither. A job's file
    of a name that says nothing (yt-dlp's, named by their titles: "x.zip" too), a video if its
    tool says it may be (as its picture's made of it: ``pictures.pictured``)."""
    kind = browse.kind(name)
    if kind in (None, "archive") and tool and item and tool.previews(item):
        return True
    return True if kind == "video" else False if kind == "image" else None


def key_of(job_id: str, item: Item) -> str:
    """Which file a job's file is, as compared: downloaded, where it is (the same file, whichever
    jobs have it); else its job and its number."""
    return f"p:{item.path}" if item.done and item.path else f"j:{job_id}:{item.idx}"


def merged(job: Print | None, disk: Print | None) -> Print | None:
    """What's compared of a file: what its job's listing says, with the fingerprint the download
    folder's kept of it (the file's own) if that has none but a thumbnail's, or none at all, a
    video's clips', if its job's has none, and its checksum; the folder's alone, if no job has
    it."""
    if job is None or disk is None:
        return job or disk
    if disk.picture is not None and (job.picture is None or not job.own):
        job = replace(job, picture=disk.picture, width=disk.width, height=disk.height, own=True)
    if job.video and not job.clips and disk.clips:
        job = replace(job, clips=disk.clips)
    if disk.checksum and not job.checksum:
        job = replace(job, checksum=disk.checksum)
    return job


def _fingerprint(p: Print | None) -> thumbs.Fingerprint | None:
    """A file's picture's fingerprint, as it's known."""
    if p is None or p.picture is None:
        return None
    return thumbs.Fingerprint(p.picture, p.width, p.height)


def _names_of(path: str, size: int, modified: str) -> Iterator[str]:
    """The names that what's kept of a file of the download folder's may have (``peeks``)."""
    name = peeks.key_of(path, size, modified)
    yield from (f"{name}.{ext}" for ext in ("webp", "phash", "none", "sum", "len"))
    if video(path):
        clips = previews.clips_id(name)
        yield from (f"{clips}-{n}.{ext}" for n in range(MOST_CLIPS) for ext in ("mp4", "phash"))


class Reader:
    """What's compared of files, read from what's kept of each: its picture's fingerprint, its
    clips' frames', its checksum. In threads: it changes nothing, and whoever asks keeps what was
    read anew (``pictures``, ``frames``)."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        self.pictures: dict[Path, thumbs.Fingerprint] = {}  # pictures' fingerprints, read once
        self.frames: dict[Path, previews.Frames | None] = {}  # clips' frames', read once

    def of_job(
        self,
        job_id: str,
        items: list[Item],
        folder: Path,
        tool: Downloader | None,
        known: Mapping[str, Print],
    ) -> tuple[
        dict[str, Print],
        dict[Path, thumbs.Fingerprint],
        dict[Path, previews.Frames | None],
        dict[Path, str],
        dict[Path, tuple[str, float]],
    ]:
        """What's compared of a job's files (its folder of pictures and clips: ``folder``): those
        chosen or downloaded, pictures and videos, with what their pictures kept look like (one of
        the file itself first, downloaded), and videos' clips' frames; the fingerprints read anew,
        and the frames'; the pictures kept from before fingerprints (their files' names); and the
        clips without their frames' (``_clips``). Of those ``known`` already, a fingerprint isn't
        read again. (In a thread: it reads, and changes nothing.)"""
        root = self.manager.settings.download_dir
        clips = folder / "previews"
        folder /= "thumbs"
        kept, cut = (self._names(f, root) for f in (folder, clips))
        prints, read, framed, unread, unframed = {}, {}, {}, {}, {}
        for item in items:
            if (
                item.gone
                or not (item.selected or item.done)
                or (moving := video(item.name, tool, item)) is None
            ):
                continue
            was = known.get(key := key_of(job_id, item))
            found, mine = None, f"file:{item.key}"  # (its picture made from the file itself)
            for url in (mine, item.thumb, f"video:{item.key}"):
                if not url:
                    continue
                picture = folder / f"{thumb_id(url)}.webp"
                if found := self.pictures.get(picture):
                    break
                if f"{picture.stem}.phash" in kept:
                    same = was is not None and was.own == (url == mine)
                    if found := (_fingerprint(was) if same else None) or thumbs.fingerprint(
                        picture, root
                    ):
                        read[picture] = found
                        break
                if picture.name in kept and picture not in self.copies.fingerprints.stopped:
                    unread[picture] = item.name
            own = found is None or url == mine  # (else a thumbnail's: a site's picture of it)
            prints[key] = Print(
                key,
                moving,
                alike.name_of(item.name),
                picture=found.looks if found else None,
                clips=self._clips(
                    clips,
                    cut,
                    preview_id(item),
                    framed,
                    unframed,
                    item.name,
                    lambda d=item.duration: d,
                    was.clips if was else (),
                )
                if moving
                else (),
                width=found.width if found and not moving else None,  # (a video's: of no shape)
                height=found.height if found and not moving else None,
                duration=item.duration,
                own=own,
            )
        return prints, read, framed, unread, unframed

    def of_folder(
        self, files: dict[str, tuple[int, str]], known: Collection[str]
    ) -> tuple[
        dict[str, Print],
        dict[str, str],
        dict[str, tuple[str, str]],
        dict[Path, previews.Frames | None],
        dict[Path, tuple[str, float]],
        dict[str, tuple[str, str | None]],
    ]:
        """What's compared of these files of the download folder (by path: their sizes and
        times): their names, and their pictures' fingerprints, videos' clips' frames' and their
        checksums, if they're kept with their pictures and clips; the names their pictures are
        kept under there (by name: their paths), and those whose pictures or clips are still to be
        made (by path: their names, and what they lack: ``_lacks``); the frames read anew; the
        clips without their frames' (``_clips``); and their checksums kept (by path). What's
        ``known`` of some (as dl-ui starts), as they still are, isn't read again. (In a thread: it
        reads, and changes nothing.)"""
        assert self.copies.folder.peeks
        folder, root = self.copies.folder.peeks.folder, self.manager.settings.download_dir
        if len(files) > FEW:
            kept = self._names(folder, root)
        else:
            wanted = (name for path, about in files.items() for name in _names_of(path, *about))
            kept = safefs.there(folder, root, wanted)
        prints, names, unmade, framed, unframed, summed = {}, {}, {}, {}, {}, {}
        for path, (size, modified) in files.items():
            name, moving = path.rpartition("/")[2], video(path) is True
            names[kept_as := peeks.key_of(path, size, modified)] = path
            was = self.copies.folder.prints.get(f"p:{path}") if path in known else None
            found = None
            if f"{kept_as}.phash" in kept:
                found = _fingerprint(was) or thumbs.fingerprint(folder / f"{kept_as}.webp", root)
            if lacks := self._lacks(kept_as, moving, kept):
                unmade[path] = kept_as, lacks
            if f"{kept_as}.sum" in kept and (
                summed_ := (self.copies.checksums.known.get(path) if path in known else None)
                or sums.kept(folder / f"{kept_as}.sum", root)
            ):
                summed[path] = summed_
            prints[f"p:{path}"] = Print(
                f"p:{path}",
                moving,
                alike.name_of(name),
                picture=found.looks if found else None,
                clips=self._clips(
                    folder,
                    kept,
                    previews.clips_id(kept_as),
                    framed,
                    unframed,
                    name,
                    lambda key=kept_as: self._length(folder, kept, key),
                    was.clips if was else (),
                )
                if moving
                else (),
                checksum=summed[path][1] if path in summed else None,
                width=found.width if found and not moving else None,  # (a video's: of no shape)
                height=found.height if found and not moving else None,
            )
        return prints, names, unmade, framed, unframed, summed

    @staticmethod
    def _names(folder: Path, root: Path) -> set[str]:
        """The names in one of dl-ui's folders (none: it isn't there yet)."""
        try:
            return safefs.names(folder, root)
        except OSError:
            return set()

    def _clips(
        self,
        folder: Path,
        kept: set[str],
        clips: str,
        framed: dict[Path, previews.Frames | None],
        unframed: dict[Path, tuple[str, float]],
        name: str,
        duration: Callable[[], float | None],
        known: tuple[Clip, ...],
    ) -> tuple[Clip, ...]:
        """A video's clips, as they were cut (``clips``: their name, ``previews.clips_id``'s), in
        ``folder`` (its names: ``kept``), those whose frames' fingerprints are kept, with them;
        those read anew, in ``framed``; those cut without, in ``unframed``: what each is (a clip
        of the file ``name``), and where it starts in it (as far as its ``duration`` tells). If
        it's ``known`` to have as many, they're those (with something in them, each)."""
        root, cutting = self.manager.settings.download_dir, thumbs.framing()
        there = [at for n in range(MOST_CLIPS) if (at := f"{clips}-{n}.phash") in kept]
        if known and len(there) == len(known):
            for at, clip in zip(there, known, strict=True):
                framed[folder / at] = (clip.at_start, clip.frames)
        found = []
        for n in range(MOST_CLIPS):
            hashed, clip = folder / f"{clips}-{n}.phash", folder / f"{clips}-{n}.mp4"
            if hashed.name not in kept:
                left = (
                    clip not in self.copies.fingerprints.unframeable
                    and clip not in self.copies.fingerprints.stopped
                )
                if clip.name in kept and left and clip not in cutting:  # (cut without)
                    at = previews.starts(duration())  # (as it was cut, as far as it's known)
                    unframed[clip] = (f"{name} · clip {n + 1}", at[n] if n < len(at) else 1.0)
                continue
            if hashed not in self.frames and hashed not in framed:
                framed[hashed] = previews.frames_of(hashed, root)
            if frames := self.frames.get(hashed, framed.get(hashed)):
                at_start, looks = frames
                found.append(Clip(looks, at_start))
        return tuple(found)

    def _lacks(self, name: str, moving: bool, kept: set[str]) -> str | None:
        """What's still to be made of a file of the download folder's (``name``: its pictures' name
        there, among those ``kept``; ``moving``: a video): its picture (PICTURES), what it looks
        like with it; then a video's clips (CLIPS), if Settings has them ahead of time. None if
        there's nothing, or no picture to be had of it."""
        if f"{name}.none" in kept:
            return None
        if f"{name}.webp" not in kept or not (moving or f"{name}.phash" in kept):
            return PICTURES
        if not (moving and previews.chosen.clips_ahead):
            return None
        clips, most = previews.clips_id(name), len(previews.chosen.clip_places)
        there = sum(f"{clips}-{n}.mp4" in kept for n in range(most))
        if there == most:
            return None
        if there:  # (a short one has one alone)
            assert self.copies.folder.peeks
            most = len(previews.starts(self._length(self.copies.folder.peeks.folder, kept, name)))
        return CLIPS if there < most else None

    def _length(self, folder: Path, kept: set[str], key: str) -> float | None:
        """A video of the download folder's length, as the Downloads window keeps it (``key``: its
        name there, among ``kept``, in ``folder``); None if it's not known."""
        with contextlib.suppress(OSError, ValueError):
            if f"{key}.len" in kept and (
                said := safefs.read(
                    folder / f"{key}.len", self.manager.settings.download_dir, limit=64
                )
            ):
                return float(said)
        return None


class Fingerprints:
    """Fingerprints made in the background, of what's kept without one: pictures from before there
    were any, and clips cut without their frames'. As many at once as Settings says
    (``Rules.fingerprints``), each shown among the running tasks of its job (or the download
    folder's: FOLDER) as it is, and told as it's done (``Copies.fingerprinted``)."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        self.unread: dict[Path, str] = {}  # pictures kept from before fingerprints (their files)
        # Clips without their frames' fingerprints (an older dl-ui's, or their fingerprinting
        # stopped): what each is, and where it starts in its video; those FFmpeg couldn't read
        self.unframed: dict[Path, tuple[str, float]] = {}
        self.unframeable: set[Path] = set()
        # Pictures and clips whose fingerprinting was stopped from the running tasks: not looked
        # at again till dl-ui starts again (as a job's files are gathered, say: stopping saves it)
        self.stopped: set[Path] = set()
        self._fixing: asyncio.Task[None] | None = None  # (fingerprints the pictures)
        self._reframing: asyncio.Task[None] | None = None  # (and the clips)
        self._crews: set[Crew] = set()  # (fingerprinting, checksumming: as many as Settings says)

    def under_way(self) -> list[asyncio.Task[None] | None]:
        """What it does in the background, to be stopped with dl-ui."""
        return [self._fixing, self._reframing]

    def wake(self) -> None:
        """There may be more to start now (more to do, or more at once): crews waiting see."""
        for crew in self._crews:
            crew.wake()

    def crew(self, size: Callable[[], int]) -> contextlib.AbstractAsyncContextManager[Crew]:
        """A crew of so many at once (``size``), woken as Settings change."""

        @contextlib.asynccontextmanager
        async def crewed() -> Any:
            crew = Crew(size)
            self._crews.add(crew)
            try:
                async with crew:
                    yield crew
            finally:
                self._crews.discard(crew)

        return crewed()

    async def hashing(
        self,
        job_id: str,
        what: str,
        work: Coroutine[Any, Any, _T],
        kept: Path | None = None,
        kind: str = HASHING,
    ) -> _T | None:
        """``work``, fingerprinting a file (``what``) of a job's (or the download folder's:
        FOLDER; or making its picture, or a clip of it: ``kind``), shown among its running tasks
        while it's under way: None if it's stopped there, and then what it was of (``kept``: a
        picture, or a clip) isn't again till dl-ui starts again."""
        task = asyncio.create_task(work)
        with self.manager.tasks.doing(job_id, kind, what, task.cancel) as shown:
            shown.began = time.time()
            try:
                return await task
            except asyncio.CancelledError:
                if (me := asyncio.current_task()) and me.cancelling():
                    task.cancel()
                    raise
                if kept is not None:
                    self.stopped.add(kept)
                return None

    def refingerprint_later(self, unread: dict[Path, str]) -> None:
        """Fingerprint these pictures, kept from before fingerprints, in the background
        (``_refingerprint``)."""
        self.unread.update(unread)
        if self.unread and not self._fixing:
            self._fixing = asyncio.create_task(self._refingerprint())

    async def _refingerprint(self) -> None:
        """Fingerprint the pictures kept from before fingerprints, as many at once as Settings
        says (``Rules.fingerprints``), those of the files compared alone, each shown among its
        job's running tasks as it is; each tells as it's done (``Copies.fingerprinted``)."""
        try:
            async with self.crew(lambda: self.copies.rules.fingerprints) as crew:
                while self.unread or crew.busy:
                    if not self.unread:
                        await crew.wait()  # (more may come meanwhile)
                        continue
                    await crew.room()
                    if self.unread:
                        picture = next(iter(self.unread))
                        crew.go(self._refingerprint_one(picture, self.unread.pop(picture)))
        finally:
            self._fixing = None

    async def _refingerprint_one(self, picture: Path, name: str) -> None:
        with contextlib.suppress(OSError):
            work = thumbs.refingerprint(picture, self.manager.settings.download_dir)
            await self.hashing(picture.parent.parent.name, name, work, picture)

    def reframe_later(self, unframed: dict[Path, tuple[str, float]]) -> None:
        """Fingerprint the frames of these clips cut without, from the clips themselves, in the
        background (``_reframe``)."""
        self.unframed.update(unframed)
        if self.unframed and not self._reframing:
            self._reframing = asyncio.create_task(self._reframe())

    async def _reframe(self) -> None:
        """Fingerprint the frames of the clips cut without them (an older dl-ui's, or their
        fingerprinting stopped) from the clips themselves, as many at once as Settings says
        (``Rules.fingerprints``), at the lowest priorities, and not while what a window shows is
        being made; each shown among the running tasks of its job (or the download folder's) as it
        is, and told as it's done (``Copies.fingerprinted``)."""
        try:
            async with self.crew(lambda: self.copies.rules.fingerprints) as crew:
                while self.unframed or crew.busy:
                    if not self.unframed:
                        await crew.wait()  # (more may come meanwhile)
                        continue
                    await crew.room()
                    await self.manager.pictures.unviewed()
                    if self.unframed:
                        clip = next(iter(self.unframed))
                        crew.go(self._reframe_one(clip, *self.unframed.pop(clip)))
        finally:
            self._reframing = None

    async def _reframe_one(self, clip: Path, what: str, start: float) -> None:
        root = self.manager.settings.download_dir
        if clip in thumbs.framing() or await asyncio.to_thread(
            safefs.exists, clip.with_suffix(".phash"), root
        ):  # (as it's cut, those it was cut with: or done since)
            return
        try:
            work = thumbs.frames_from(clip, root, start)
            await self.hashing(self.owner(clip), what, work, clip)
        except TimeoutError:  # (no CPU to spare, as downloads run: as it's read again)
            return
        except OSError as exc:  # (not one FFmpeg reads: not again, till dl-ui starts again)
            log.debug("couldn't fingerprint the frames of %s: %s", clip.name, exc)
            self.unframeable.add(clip)

    def waiting(self) -> list[Path]:
        """The pictures and clips that wait to be fingerprinted."""
        return [*self.unread, *self.unframed]

    def stop_waiting(self, job_id: str) -> None:
        """A job's (or the download folder's: FOLDER) waiting to be fingerprinted no longer wait:
        not till dl-ui starts again."""
        self.hold_back([kept for kept in self.waiting() if self.owner(kept) == job_id])

    def hold_back(self, kept: Iterable[Path]) -> None:
        """These pictures and clips aren't fingerprinted again till dl-ui starts again (theirs was
        stopped from the running tasks: a clip's as it's cut, say, not to be redone from it)."""
        for one in kept:
            self.stopped.add(one)
            self.unread.pop(one, None)
            self.unframed.pop(one, None)

    def owner(self, kept: Path) -> str:
        """Whose a picture or clip kept is: its job's, or the download folder's (FOLDER)."""
        return FOLDER if self.copies.folder.keeps(kept) else kept.parent.parent.name


class Checksums:
    """The download folder's files' checksums (``disk.sums``), made in the background: partial ones
    of those of the same size as another, then whole ones of those whose partial ones are the same
    too. As many at once as Settings says (``Rules.checksums``)."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        # By path, as far as they're known: partial, then whole (those of files of the same size as
        # another's alone); those that couldn't be had (or were stopped), not again till dl-ui
        # starts again, or they change
        self.known: dict[str, tuple[str, str | None]] = {}
        self._twins: dict[int, list[str]] = {}  # (by size: those of the same size as others)
        self._unsummable: set[str] = set()
        self._summing: asyncio.Task[None] | None = None
        self._pass: list[tuple[str, bool]] = []  # (those to be had, as the pass began)
        self._next = 0  # (the first of them not under way yet, nor passed over)
        self.left = 0  # (how many from there are still to be had: ``recount``)

    def under_way(self) -> list[asyncio.Task[None] | None]:
        """What it does in the background, to be stopped with dl-ui."""
        return [self._summing]

    def walked(self, files: Mapping[str, tuple[int, str]]) -> None:
        """The download folder's files, as they are now (by path: their sizes and times): those of
        the same size as others."""
        sizes: dict[int, list[str]] = {}
        for path, (size, _) in files.items():
            if size:  # (nothing in it: nothing to tell)
                sizes.setdefault(size, []).append(path)
        self._twins = {size: paths for size, paths in sizes.items() if len(paths) > 1}

    def forget(self, path: str) -> None:
        """A file isn't what it was, or it's gone: its checksum's had again, as it is now."""
        self.known.pop(path, None)
        self._unsummable.discard(path)

    def stop_waiting(self) -> None:
        """Those waiting for theirs no longer do: not till dl-ui starts again, or they change."""
        self._unsummable.update(path for path, _ in self._todo())
        self.recount()

    def _todo(self) -> list[tuple[str, bool]]:
        """The download folder's files whose checksums are to be had, in order: of each file of the
        same size as another, its partial one; then of those whose partial ones are the same too,
        their whole ones (``True``)."""
        partly: list[tuple[str, bool]] = []
        alike: dict[tuple[int, str], list[str]] = {}
        for size, paths in self._twins.items():
            for path in paths:
                if path in self._unsummable:
                    continue
                if (known := self.known.get(path)) is None:
                    partly.append((path, False))
                else:
                    alike.setdefault((size, known[0]), []).append(path)
        wholly = [
            (path, True)
            for paths in alike.values()
            if len(paths) > 1
            for path in paths
            if self.known[path][1] is None
        ]
        return partly + wholly

    def later(self) -> None:
        """Have the download folder's files' checksums made, those to be (``_todo``), in the
        background (``_sum``)."""
        if self.copies.folder.peeks and not self._summing and self._todo():
            self._summing = asyncio.create_task(self._sum())

    def _due(self, path: str, wholly: bool) -> bool:
        """Whether a file's partial checksum is still to be had (or its whole one: ``wholly``), as
        ``_todo`` has them."""
        if path in self._unsummable or (about := self.copies.folder.files.get(path)) is None:
            return False
        if (twins := self._twins.get(about[0])) is None:
            return False
        known = self.known.get(path)
        if not wholly:
            return known is None
        return (
            known is not None
            and known[1] is None
            and any(
                other != path
                and other not in self._unsummable
                and (theirs := self.known.get(other)) is not None
                and theirs[0] == known[0]
                for other in twins
            )
        )

    async def _sum(self) -> None:
        """Make the download folder's files' checksums, as many at once as Settings says
        (``Rules.checksums``), and not while what a window shows is being made: those to be had
        (``_todo``), then those to be had then (the whole ones of files whose partial ones
        are the same: a pass's all made first), till there are none."""
        last = None  # (a pass that made none: the next one, the same, isn't gone through)
        try:
            async with self.copies.fingerprints.crew(lambda: self.copies.rules.checksums) as crew:
                while (todo := self._todo()) and todo != last:
                    self._pass, self._next, self.left, last = todo, 0, len(todo), todo
                    for path, wholly in todo:
                        if self._due(path, wholly):
                            await crew.room()
                            await self.manager.pictures.unviewed()
                        self._next += 1  # (under way, or passed over)
                        if self._due(path, wholly):  # (still: the folder walked meanwhile)
                            self.left -= 1
                            crew.go(self._sum_one(path, wholly))
                            last = None
                    await crew.idle()
        finally:
            self._summing, self._pass, self._next, self.left = None, [], 0, 0

    def recount(self) -> None:
        """Count again how many of the pass's checksums not under way yet are still to be had, as
        some may no longer be: their files changed or gone as the folder's walked, or stopped, or
        the only ones whose partial ones theirs were the same as stopped (a pass's partial ones
        all come before its whole ones: else nothing makes more of them due as it goes on)."""
        self.left = sum(self._due(p, w) for p, w in self._pass[self._next :])

    async def _sum_one(self, path: str, wholly: bool) -> None:
        """Make a file's partial checksum (or its whole one: ``wholly``, at the lowest
        priorities), shown among the download folder's running tasks as it's made, and keep it,
        if the file's as it was then (else it's had again, as it is now). One that can't be had
        (gone, say), or is stopped, isn't again till dl-ui starts again, or the file changes. A
        whole one's compared by at once: two files of the same bytes are exact copies."""
        assert self.copies.folder.peeks
        root, about = self.manager.settings.download_dir, self.copies.folder.files.get(path)
        if about is None:  # (gone since it was its turn)
            return
        if wholly:
            work = sums.whole(root, path)
        else:
            work = asyncio.to_thread(sums.partial, root, path, about[0])
        made = await self.copies.fingerprints.hashing(
            FOLDER, f"{path.rpartition('/')[2]} · checksum", work
        )
        if self.copies.folder.files.get(path) != about:  # (changed meanwhile)
            return
        if made is None:
            self._unsummable.add(path)
            self.recount()
            return
        part, full = (self.known[path][0], made) if wholly else (made, None)
        self.known[path] = (part, full)
        self.copies.change(f"p:{path}")
        kept = self.copies.folder.peeks.folder / f"{peeks.key_of(path, *about)}.sum"
        try:
            await asyncio.to_thread(sums.keep, kept, root, part, full)
        except OSError as exc:  # (a full disk, say)
            log.debug("couldn't keep the checksum of %s: %s", path, exc)
            self._unsummable.add(path)
            self.recount()
            return
        if wholly:
            await self.copies.folder.read_now(path)


def _compared(name: str) -> bool:
    """Whether a file of the download folder is compared, by its name."""
    return video(name) is not None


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
                log.exception("couldn't compare the download folder's files")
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
        files = (await asyncio.to_thread(browse.totals, base, _compared)).files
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
        if files and self.peeks and time.monotonic() - self._pruned > PRUNE_EVERY:
            self._pruned = time.monotonic()
            self._clips_of("")  # (the names they have now)
            await asyncio.to_thread(self.peeks.prune, {*self._kept_as, *self._clips_named})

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
                if not await doing(f"{what} · clip {n + 1}", cut, kind=CLIPS):
                    self._unmakeable.add(name)
                    return
        except OSError as exc:  # (no CPU to spare for it in time, say: as it's walked again)
            log.debug("couldn't make the picture or clips of %s: %s", path, exc)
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
        root = self.manager.settings.download_dir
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
        root = self.manager.settings.download_dir
        found = None
        if (real := await asyncio.to_thread(browse.resolve, root.resolve(), path)) is not None:
            found = await thumbs.measure(real, self.peeks.folder / f"{name}.webp", root)
        if found is None:
            self._unmakeable.add(name)
        return found


class Copies:
    """The files compared (``index``), their copies (``pairs``, both ways), and whose they are."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.reader = Reader(self)
        self.folder = Folder(self)
        self.fingerprints = Fingerprints(self)
        self.checksums = Checksums(self)
        self.rules = alike.DEFAULT  # (Settings': ``choose``)
        self.index = Index(self.rules)
        self.pairs: dict[str, dict[str, Likeness]] = {}  # by file: its copies, how alike each is
        # By file: when it last got a copy (or became one of a group: ``Index.group``). And as
        # jobs' files are downloaded, the copies each has, by its path, till it's compared by that
        self._updated: dict[str, float] = {}
        self._renamed: dict[str, dict[str, Likeness]] = {}
        self.ignored: set[tuple[str, str]] = set()  # pairs said not to be copies (the lesser first)
        self._told: set[str] = set()  # (the files in them)
        # As of which version: how many of a group's files are downloaded (``counts``)
        self._grouped: tuple[int, dict[int, int]] = (0, {})
        # Goes up as any of that changes, or a file's name or size: what's made of them all (the
        # sets of copies) is made again then alone
        self.version = 0
        self.acts = 0  # (and this, as it's by what a window did: to be seen at once)
        self._owners: dict[str, set[str]] = {}  # by file: the jobs that have it
        self._files: dict[str, set[str]] = {}  # by job: its files compared
        self._keys: dict[str, dict[int, str]] = {}  # by job: which file each of its files is
        self._removed: set[str] = set()  # jobs (as a gathering under way may end after)
        self._due: dict[str, asyncio.Task[None]] = {}  # jobs to gather again, soon
        self._took: dict[str, float] = {}  # how long that took each the last time, s
        self._work: asyncio.Task[None] | None = None
        self._wanted: dict[str, float] = {}  # by file: till when an open window lacks its picture
        self._getting: dict[str, asyncio.Task[None]] = {}  # (fetching it)
        self._unseen: dict[str, float] = {}  # by file: till when its picture isn't asked for
        self.lock = asyncio.Lock()  # (gathered one at a time: a job's files, or the folder's)
        self._from_jobs: dict[str, Print] = {}  # by file: what's compared of it, from its job's
        self._listed: dict[str, tuple[str, int | None]] = {}  # (its name and size there)
        self._tasks: set[asyncio.Task[None]] = set()  # (others, under way)
        self._rematching: asyncio.Task[None] | None = None
        self._indexing: Index | None = None  # (being made, as Settings' changed: ``_rematch``)
        # Files changed since they were kept (``_keep``); what those kept are compared by, once all
        # are; and whether there were some, as dl-ui started
        self._unkept: set[str] = set()
        self._changed = asyncio.Event()
        self._kept_by = ""
        self._keeping: asyncio.Task[None] | None = None
        self.recalled = False

    def start(self) -> None:
        """Gather every job's files, in the background, and those of each as it changes (the
        store tells as it writes them); and the download folder's, if they're compared."""
        self.manager.store.listen(self.written)
        thumbs.listen(self.fingerprinted)
        self._work = asyncio.create_task(self._gather_all())
        self.folder.start()

    async def stop(self) -> None:
        """Compare nothing more, and keep what's been compared."""
        self.manager.store.unlisten(self.written)
        thumbs.unlisten(self.fingerprinted)
        tasks = [self._work, *self._due.values(), *self._getting.values()]
        tasks += [self._rematching, self._keeping]
        tasks += self._tasks
        for part in (self.folder, self.fingerprints, self.checksums):
            tasks += part.under_way()
        tasks = [task for task in tasks if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._keeping:  # (else what was kept isn't all there yet)
            try:
                await asyncio.wait_for(self._keep(), STOPPING)
            except Exception as exc:  # (compared again, then, as dl-ui starts)
                log.warning("couldn't keep the files compared: %s", exc or "no time left")

    def _comparing(self) -> contextlib.AbstractContextManager[Task]:
        """All files compared: among the running tasks, if that takes long."""
        return self.manager.tasks.lasting(DUPLICATES, COMPARING)

    async def _gather_all(self) -> None:
        """Every job's files, as dl-ui starts, over those kept as it stopped."""
        async with self.lock:  # (at once: nothing's gathered, nor walked, before those are there)
            self._ignoring(await self.manager.store.ignored())
            await self._recall()
        self._keeping = asyncio.create_task(self._keep_as_they_change())
        with self._comparing() as task:
            for n, (job_id, *_) in enumerate(heads := await self.manager.store.job_heads()):
                task.far(n, len(heads), "download")
                with contextlib.suppress(Exception):  # (gone meanwhile, say: as it changes)
                    await self._gather(job_id, self._from_jobs)
        for key in self._from_jobs.keys() - self._owners.keys():  # (no job's anymore)
            self._disown(key, "")
            self._show(key)

    # --- kept from one start to the next ---------------------------------------------------------

    def _compared_by(self) -> str:
        """What the files are compared by, as far as what's kept of them goes: another dl-ui's, or
        clips cut otherwise (Settings'), aren't as these are; copies by other rules aren't."""
        return json.dumps(
            [compared.VERSION, previews.clips_id(""), alike.MANY, *self.rules.matching()]
        )

    async def _recall(self) -> None:
        """The files compared as they were kept, and their copies; if they were compared by other
        rules, or not all kept (dl-ui didn't stop, it was killed), their copies anew."""
        store, by = self.manager.store, self._compared_by()
        was = await store.get_setting("compared")
        known = json.loads(was) if was else []
        if was and known[:2] != json.loads(by)[:2]:
            await store.forget_compared()
            return
        kept = await asyncio.to_thread(compared.unpacked, *await store.compared())
        self._from_jobs, self._listed = kept.from_jobs, kept.listed
        self.folder.prints, self.folder.files = kept.from_disk, kept.disk
        self.checksums.known = kept.sums
        self._updated = kept.updated
        began = asyncio.get_running_loop().time()
        for key in kept.from_jobs.keys() | kept.from_disk.keys():
            if p := merged(self._from_jobs.get(key), self.folder.prints.get(key)):
                self.index.add(p)
            began = await _rested(began)
        there = self.index.prints
        if was == by:
            for key, copies in kept.pairs.items():
                if key in there:
                    self.pairs[key] = {
                        other: how for other, how in copies.items() if other in there
                    }
            self._pair_again(
                [key for key in self._unkept if key in there]
            )  # (gone meanwhile, some)
            self._kept_by = by
        else:
            with self._comparing() as task:
                for n, key in enumerate(keys := list(there)):
                    task.far(n, len(keys), "file")
                    self._pair(there[key], kept.pairs.get(key, {}))
                    began = await _rested(began)
        await self._date()
        self.version += 1
        self.recalled = bool(there)

    async def _date(self) -> None:
        """When those with copies last got one, where that wasn't kept (3.8 didn't): as the last of
        them was saved, as far as it's known."""
        old = {
            key: [key, *self.pairs.get(key, ())]
            for key, p in self.index.prints.items()
            if key not in self._updated and (self.pairs.get(key) or self.index.group(p))
        }
        if not old:
            return
        saved = await asyncio.to_thread(self._saved, {k for keys in old.values() for k in keys})
        for key, keys in old.items():
            times = [saved[k] for k in keys if k in saved]
            self._updated.setdefault(key, max(times, default=time.time()))
        self.change(*old)

    def _saved(self, keys: Iterable[str]) -> dict[str, float]:
        """When those of these files that are downloaded were saved. (In a thread.)"""
        base, saved = self.manager.settings.download_dir.resolve(), {}
        for key in keys:
            with contextlib.suppress(OSError):  # (gone meanwhile)
                if key.startswith("p:") and (real := browse.resolve(base, key[2:])):
                    saved[key] = os.stat(real).st_ctime
        return saved

    def change(self, *keys: str) -> None:
        """Files to be kept again: they, or their copies, changed."""
        self._unkept.update(keys)
        self._changed.set()

    async def _keep_as_they_change(self) -> None:
        while True:
            await self._changed.wait()
            await asyncio.sleep(KEPT_AFTER)
            self._changed.clear()
            try:
                await self._keep()
            except Exception:  # (a full disk, say)
                log.exception("couldn't keep the files compared")

    async def _keep(self) -> None:
        """Keep the files changed since they were kept, a part at a time: till all are, what's kept
        isn't whole, and says so."""
        waiting = set()  # (still to be compared, as they are now: kept once they are)
        while True:
            part = [self._unkept.pop() for _ in range(min(KEPT_AT_ONCE, len(self._unkept)))]
            files, copies = [], []
            for key in part:
                job, disk = self._from_jobs.get(key), self.folder.prints.get(key)
                if self.index.prints.get(key) != merged(job, disk):
                    waiting.add(key)
                    continue
                files.append(
                    (
                        key,
                        compared.packed(job, *self._listed.get(key, (None, None))),
                        compared.packed(
                            disk,
                            *self.folder.files.get(key[2:], (None, None)),
                            *self.checksums.known.get(key[2:], (None, None)),
                        ),
                        self._updated.get(key),
                    )
                )
                copies += [
                    (key, other, how.visual, how.named, how.overall, how.exact)
                    for other, how in self.pairs.get(key, {}).items()
                ]
            whole = not (self._unkept or waiting or self._rematching)
            by = self._compared_by() if whole else ""
            if files or by != self._kept_by:
                try:
                    await self.manager.store.keep_compared(files, copies, by)
                except BaseException:
                    self._unkept.update(part)
                    raise
                self._kept_by = by
            if not self._unkept:
                break
        self._unkept |= waiting

    def choose(self, rules: Rules) -> None:
        """Settings' duplicates from now on: files compared anew if what tells copies changed (in
        the background: ``_rematch``), and as many fingerprinted, and checksummed, at once as they
        say (those under way finish first, if that's fewer)."""
        was, self.rules = self.rules, rules
        self.fingerprints.wake()
        if rules.matching() == was.matching():
            return
        if self._rematching:  # (and the index it was making, if it was)
            self._rematching.cancel()
            self._indexing = None
        if self.index.prints:
            self._rematching = asyncio.create_task(self._rematch(rules))
        else:  # (none to compare anew: as dl-ui starts, say)
            self._rematching, self.index = None, Index(rules)

    async def _rematch(self, rules: Rules) -> None:
        """Every file's copies anew, as ``rules`` say: their fingerprints in other parts first, if
        those change (a new index, made from the old one, which it follows meanwhile: ``_put``);
        a while at a time (``_rested``)."""
        began = asyncio.get_running_loop().time()
        try:
            with self._comparing() as task:
                task.far(0, len(self.index.prints), "file")
                now = self.index.rules
                if Index.made_for(rules) != Index.made_for(now):
                    self._indexing = Index(rules)
                    for key in list(self.index.prints):
                        if (p := self.index.prints.get(key)) is not None:  # (still: gone meanwhile)
                            self._indexing.add(p)
                        began = await _rested(began)
                    self.index, self._indexing = self._indexing, None
                    self.version += 1
                self.index.rules = rules
                for n, key in enumerate(keys := list(self.index.prints)):
                    task.far(n, len(keys), "file")
                    if (p := self.index.prints.get(key)) is not None:
                        self._pair(p, self._unpair(key))
                    began = await _rested(began)
        finally:
            if self._rematching is asyncio.current_task():
                self._rematching, self._indexing = None, None
                self.change()  # (whole again, once those are kept)

    # --- as things change ----------------------------------------------------------------------

    def written(self, job_id: str) -> None:
        """A job's files were written: gathered again soon."""
        self._soon(job_id)

    def fingerprinted(self, picture: Path) -> None:
        """A picture's fingerprint was kept: its job's files are gathered again soon (or the file
        of the download folder's it's of, read again)."""
        self.reader.pictures.pop(picture, None)
        self.reader.frames.pop(picture.with_suffix(".phash"), None)
        if picture.parent.name in ("thumbs", "previews"):  # (a job's picture, or clip)
            self._soon(picture.parent.parent.name)
        elif self.folder.keeps(picture):
            self.folder.fingerprinted(picture)

    def reclipped(self) -> None:
        """Settings' clips changed: their places, or how long they are (videos' clips are cut
        again, of other moments, and clips of other moments share nothing, copies or not: every
        video's are read again, those cut before no longer); or they're cut ahead of time now
        (downloaded videos' that aren't, to be made)."""
        for job_id in self._files:
            self._soon(job_id)
        self.folder.reclipped()

    def removed(self, job_id: str) -> None:
        """A job removed: its files are no longer compared (but those another job has too, or
        the download folder: what that says of them is compared, in a moment)."""
        self._removed.add(job_id)
        if task := self._due.pop(job_id, None):
            task.cancel()
        self._took.pop(job_id, None)
        self._keys.pop(job_id, None)
        later = []
        for key in self._files.pop(job_id, set()):
            self._disown(key, job_id)
            if key in self.folder.prints:
                later.append(key)
            else:
                self._show(key)
        if later:
            self._tasks.add(task := asyncio.create_task(self._show_later(later)))
            task.add_done_callback(self._tasks.discard)

    async def _show_later(self, keys: list[str]) -> None:
        async with self.lock:
            await self.shown(keys)

    def _soon(self, job_id: str) -> None:
        if job_id not in self._due and job_id not in self._removed:
            self._due[job_id] = asyncio.create_task(self._later(job_id))

    async def _later(self, job_id: str) -> None:
        # (a tenth of the time, at most: one that downloads thousands of files changes all along)
        await asyncio.sleep(max(AGAIN_AFTER, 10 * self._took.get(job_id, 0)))
        self._due.pop(job_id, None)
        try:
            await self._gather(job_id)
        except Exception:  # (gone meanwhile, say: removed)
            log.debug("couldn't gather job %s's files to compare", job_id, exc_info=True)

    # --- gathering -----------------------------------------------------------------------------

    async def _gather(self, job_id: str, known: Mapping[str, Print] = NONE) -> None:
        """A job's files, as they are now, compared (``known``: what was known of them as dl-ui
        started, not read again from their small files, as far as it is what those say)."""
        async with self.lock:
            began = asyncio.get_running_loop().time()
            job = await self.manager.store.get_job(job_id)
            tool = self.manager.registry.find(job.tool) if job else None
            items = await self.manager.store.list_items(job_id)
            prints, read, framed, unread, unframed = await asyncio.to_thread(
                self.reader.of_job, job_id, items, self.manager.pictures.folder(job_id), tool, known
            )
            if job_id in self._removed:  # (meanwhile)
                return
            self.reader.pictures.update(read)
            self.reader.frames.update(framed)
            self.fingerprints.refingerprint_later(unread)
            self.fingerprints.reframe_later(unframed)
            self.fingerprints.wake()  # (more to do: those under way go on, and there may be room)
            by_idx = {item.idx: key for item in items if (key := key_of(job_id, item)) in prints}
            come = {  # (downloaded since: by their paths now)
                key: now
                for idx, key in self._keys.get(job_id, {}).items()
                if key.startswith("j:") and (now := by_idx.get(idx)) and now.startswith("p:")
            }
            for key, now in come.items():
                await self._rekey(key, now)
                had = self.pairs.get(key, {})
                self._renamed[now] = {come.get(other, other): how for other, how in had.items()}
                if (at := self._updated.get(key)) is not None:
                    self._updated.setdefault(now, at)
            if job_id in self._removed:  # (as what was ignored was carried over)
                return
            self._keys[job_id] = by_idx
            had = self._files.get(job_id)
            new = {key[2:] for key in prints.keys() - (had or set()) if key.startswith("p:")}
            if had is None:  # (its files there from before it was added: as walked)
                new -= self.folder.files.keys()
            gone = (had or set()) - prints.keys()
            for key in gone:
                self._disown(key, job_id)
            listed = {key: (i.name, i.size) for i in items if (key := by_idx.get(i.idx))}
            if anew := [key for key, about in listed.items() if self._listed.get(key) != about]:
                self._listed.update(listed)
                self.version += 1
            anew += [key for key, p in prints.items() if self._from_jobs.get(key) != p]
            self.change(*anew)
            for key, p in prints.items():
                self._owners.setdefault(key, set()).add(job_id)
                self._from_jobs[key] = p
            self._files[job_id] = set(prints)
            await self.shown([*gone, *prints])
            self._renamed.clear()
            # (else as it's walked: the first time; and hundreds at once, there from before)
            if 0 < len(new) <= FEW and self.folder.since is not None:
                await self.folder.come(new)
            self._took[job_id] = asyncio.get_running_loop().time() - began

    def waiting(self) -> dict[tuple[str, str], int]:
        """How many files wait to be fingerprinted, by job (FOLDER: the download folder's: its
        checksums too, and by kind, its pictures and clips to be made), as the running tasks
        show them."""
        prints = self.fingerprints
        waiting = Counter((prints.owner(kept), HASHING) for kept in prints.waiting())
        waiting[FOLDER, HASHING] += max(0, self.checksums.left)
        waiting.update((FOLDER, kind) for _, kind in self.folder.unmade.values())
        return {what: n for what, n in waiting.items() if n}

    def stop_hashing(self, job_id: str) -> None:
        """A job's files (or the download folder's: FOLDER) waiting to be fingerprinted no longer
        wait, as the running tasks ask: not till dl-ui starts again."""
        if job_id == FOLDER:
            self.checksums.stop_waiting()
        self.fingerprints.stop_waiting(job_id)

    # --- the copies ----------------------------------------------------------------------------

    async def shown(self, keys: Iterable[str]) -> None:
        """Each of these files compared as it is now (``_show``): a while at a time (``_rested``:
        they're a gallery's thousands, or the download folder's)."""
        began = asyncio.get_running_loop().time()
        for key in keys:
            self._show(key)
            began = await _rested(began)

    def _show(self, key: str) -> None:
        """A file compared as its jobs' listings and the download folder say it is now (its
        copies anew, if that changed); no longer compared, if neither has it."""
        if (p := merged(self._from_jobs.get(key), self.folder.prints.get(key))) is None:
            if key in self.index.prints:
                self._unpair(key)
                self._updated.pop(key, None)
                others = self.index.remove(key)
                if self._indexing is not None:
                    self._indexing.remove(key)
                self.version += 1
                self._pair_again(others)
        elif self.index.prints.get(key) != p:
            self._put(p)

    def _put(self, p: Print) -> None:
        """A file compared as it is now: its copies anew."""
        had = {**self._unpair(p.key), **self._renamed.pop(p.key, {})}
        others = self.index.add(p)
        if self._indexing is not None:
            self._indexing.add(p)
        self._pair(p, had)
        self._pair_again(others)

    def _pair_again(self, keys: Iterable[str]) -> None:
        """These files' copies anew, as another came or went (their name: ``Index.add``)."""
        for key in keys:
            self._unpair(key)
            self._pair(self.index.prints[key])

    def _pair(self, p: Print, had: Mapping[str, Likeness] | None = None) -> None:
        """A file's copies, as the index finds them, both ways. Found now: those it hadn't
        (``had``), or that only may have been, by their names. (None: no file is another than it
        was. Then, those that had none yet.)"""
        self.version += 1
        copies = self.index.copies(p)
        self.pairs[p.key] = copies
        for other, likeness in copies.items():
            self.pairs.setdefault(other, {})[p.key] = likeness
        if had is None:
            found = [other for other in copies if other not in self._updated]
        else:
            found = [
                other
                for other, how in copies.items()
                if other not in had or (had[other].overall is None and how.overall is not None)
            ]
        if found or (p.key not in self._updated and (copies or self.index.group(p))):
            self._updated |= dict.fromkeys((p.key, *found), time.time())
        self.change(p.key, *copies)

    def _unpair(self, key: str) -> dict[str, Likeness]:
        """A file's copies, no longer: those it had."""
        copies = self.pairs.pop(key, {})
        for other in copies:
            if (theirs := self.pairs.get(other)) is not None:
                theirs.pop(key, None)
        self.change(key, *copies)
        return copies

    def _disown(self, key: str, job_id: str) -> None:
        """A file no longer a job's: what's compared of it, no longer its listing's, if it's no
        other job's (to be shown: ``_show``)."""
        self.change(key)
        owners = self._owners.get(key, set())
        owners.discard(job_id)
        if not owners:
            self._owners.pop(key, None)
            self._from_jobs.pop(key, None)
            self._listed.pop(key, None)

    async def _rekey(self, was: str, now: str) -> None:
        """A job's file downloaded, known by its path now: what it was said not to be a copy of,
        it still isn't."""
        if not any(was in pair for pair in self.ignored):
            return
        await self.manager.store.rekey_ignored(was, now)
        self._ignoring(await self.manager.store.ignored())

    def _ignoring(self, pairs: set[tuple[str, str]]) -> None:
        self.ignored, self._told = pairs, {key for pair in pairs for key in pair}
        self.version += 1

    def ignore(self, pairs: set[tuple[str, str]]) -> None:
        """Files said not to be copies of each other (each pair the lesser first)."""
        self._ignoring(self.ignored | pairs)
        self.acts += 1

    def unignore(self, pairs: set[tuple[str, str]]) -> None:
        """Files no longer said not to be."""
        self._ignoring(self.ignored - pairs)
        self.acts += 1

    def went(self, keys: Iterable[str]) -> None:
        """Files just moved to the trash, or no longer chosen: copies of none from now on, not only
        once their jobs' are gathered again and the download folder's walked. (Both are soon, as
        they change: a file put back meanwhile is compared again then.)"""
        for key in keys:
            if key.startswith("p:") and (about := self.folder.files.pop(path := key[2:], None)):
                self.folder.forget(path, about, gone=True)
            self._from_jobs.pop(key, None)
            self.change(key)
            self._show(key)
        self.acts += 1

    def copies_of(self, key: str) -> dict[str, Likeness]:
        """A file's copies (or files that may well be), and how alike each is, but those it was
        said not to be a copy of."""
        there = self.index.prints
        group = self.index.group(there[key]) if key in there else {}
        same = {k: alike.compare(there[key], there[k], self.rules) for k in group if k != key}
        return {
            k: how for k, how in {**self.pairs.get(key, {}), **same}.items() if self._is(key, k)
        }

    def _is(self, key: str, other: str) -> bool:
        """Whether two files weren't said not to be copies."""
        return not self.ignored or (min(key, other), max(key, other)) not in self.ignored

    # --- the sets they make --------------------------------------------------------------------

    async def sets(self) -> list[CopySet]:
        """Every file that has copies, in sets: one to keep, and its copies (``sets_of``)."""
        pairs = {
            key: found
            for key, them in self.pairs.items()
            if (found := {k: how for k, how in them.items() if self._is(key, k)})
        }
        there = dict(self.index.prints)  # (as they are now: they change meanwhile)
        groups: dict[str, Collection[str]] = {}
        for key, p in there.items():
            if key not in groups and (group := self.index.group(p)):
                whole = tuple(group)
                groups |= {k: whole for k in whole if self.index.group(there[k]) is group}
        files = {key: self._known(key) for key in pairs.keys() | groups.keys()}

        def overall(a: str, b: str) -> float:
            return alike.compare(there[a], there[b], self.rules).overall

        return await asyncio.to_thread(sets_of, pairs, files, groups, self.ignored, overall)

    def updated(self, one: CopySet) -> float | None:
        """When a set last got a copy, or one that only may have been was found to be one (a POSIX
        time; None: not known yet)."""
        p = self.index.prints.get(one.kept)  # (each of the others is a copy of it, or of its group)
        files = (one.kept, *(self.index.group(p) if p else ()))
        return max((self._updated[k] for k in files if k in self._updated), default=None)

    def _known(self, key: str) -> File:
        """What tells how good a file is, as far as it's known."""
        p, here = self.index.prints[key], key.startswith("p:")
        name, size = self.listed(key)
        if here:
            name, size = (
                key,
                self.folder.files[key[2:]][0] if key[2:] in self.folder.files else size,
            )
        pixels = p.width * p.height if p.own and p.width and p.height else None
        return File(size, pixels, here, name.rpartition("/")[2], p.checksum)

    def listed(self, key: str) -> tuple[str, int | None]:
        """A job's file's name and size, as its job lists it ("" for one that no job has)."""
        return self._listed.get(key, ("", None))

    @property
    def gathered(self) -> bool:
        """Whether all files have been found once, since dl-ui started: every job's, and the
        download folder's, if they're compared."""
        return bool(self._work and self._work.done()) and (
            not self.folder.peeks or self.folder.walked
        )

    def comparing(self) -> bool:
        """Whether some files are still to be compared: till they're all found, as dl-ui starts; all
        of them again, as Settings' duplicates change; and those still to be fingerprinted."""
        if not self.gathered or self._rematching or self.folder.making:
            return True
        return (
            bool(self.fingerprints.unread or self.fingerprints.unframed or self.folder.unmade)
            or self.checksums.left > 0
        )

    # --- what an open window lacks --------------------------------------------------------------

    def want(self, keys: list[str]) -> bool:
        """An open copies window lacks what these files look like: their pictures are fetched first
        (before those the file picker asks for), as long as it asks again within LEASE; then those
        waiting their turn aren't, and those under way finish. Whether any is on its way. (Not a
        video's: what it looks like is its clips', cut as the file picker or the Downloads window
        asks for them, which its picture tells little of.)"""
        now = time.monotonic()
        for key in keys:
            if (p := self.index.prints.get(key)) is None or p.video:
                continue
            if self._unseen.get(key, 0) > now:
                continue
            if (where := self._where(key)) is not None:
                job_id, idx = where
                fetch = functools.partial(self.manager.pictures.thumbnail, job_id, idx, rank=-1)
                then = functools.partial(self._gather, job_id)
            elif key.startswith("p:") and (about := self.folder.files.get(path := key[2:])):
                fetch = functools.partial(self.folder.looked_at, path, peeks.key_of(path, *about))
                then = functools.partial(self.folder.read_now, path)
            else:
                continue
            self._wanted[key] = now + LEASE
            if key not in self._getting:
                self._getting[key] = asyncio.create_task(self._get(key, fetch, then))
        return any(key in self._getting for key in keys)

    def _where(self, key: str) -> tuple[str, int] | None:
        """A job's file a file compared is (downloaded: any job's that has it)."""
        for job_id in self._owners.get(key, ()):
            for idx, of in self._keys.get(job_id, {}).items():
                if of == key:
                    return job_id, idx
        return None

    async def _get(
        self, key: str, fetch: Callable[[], Awaitable[Any]], then: Callable[[], Awaitable[None]]
    ) -> None:
        """What a file looks like, fetched (or made), then known (``then``)."""
        fetching = asyncio.create_task(fetch())
        try:
            while not fetching.done():
                if self._wanted.get(key, 0) < time.monotonic():  # (no window asks: none more)
                    fetching.cancel()
                    break
                await asyncio.wait({fetching}, timeout=min(1.0, LEASE))
            try:
                got = await fetching
            except asyncio.CancelledError:
                if (me := asyncio.current_task()) and me.cancelling():
                    raise
                return
            except Exception:  # (it has none, or it failed: not asked for again for a while)
                got = None
            if got is None:
                self._unseen[key] = time.monotonic() + RESTING
                return
            await then()  # (what it looks like: known as the window asks next)
        finally:
            self._getting.pop(key, None)
            self._wanted.pop(key, None)

    def jobs_of(self, key: str) -> Collection[str]:
        """The jobs that have a file (none: it's in the download folder alone)."""
        return self._owners.get(key, ())

    def counts(self, key: str) -> list[int] | None:
        """How many copies a file has, itself among them, and how many of those are downloaded;
        None if it has no other."""
        p = self.index.prints.get(key)
        group = self.index.group(p) if p else ()
        if group and key in self._told:  # (some of them aren't, maybe)
            copies = {key, *self.copies_of(key)}
            return [len(copies), _here(copies)] if len(copies) > 1 else None
        copies = [key, *(k for k in self.pairs.get(key, ()) if self._is(key, k))]
        if group:
            if self._grouped[0] != self.version:
                self._grouped = (self.version, {})
            if (here := self._grouped[1].get(id(group))) is None:
                here = self._grouped[1][id(group)] = _here(group)
            return [len(copies) - 1 + len(group), _here(copies[1:]) + here]
        return [len(copies), _here(copies)] if len(copies) > 1 else None


def _here(keys: Iterable[str]) -> int:
    """How many of these files are downloaded."""
    return sum(key.startswith("p:") for key in keys)
