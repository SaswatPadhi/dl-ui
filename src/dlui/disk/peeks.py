"""Pictures and clips of the download folder's files, by their paths: each made from the file itself
(nothing fetched), in the background as the file's downloaded (``queue.dupes``), or as a window
first asks for it (a tile coming into view, a video's hovered or swiped across), and kept beside the
pictures and clips of the jobs' files (``FILES``), named for the file's path, size and time,
so that a file that changes gets new ones. What's known of each (a video's length, which of its
clips are cut, that it has no picture) is kept here too, for listings to say. Those of a file in an
archive are listed under the archive's name (``<archive>.in``). They're kept as long as their file
is there as it was, or in the trash: deleted as it goes (``drop``), and what nothing explains
anymore, now and then (``sweep``); made again if they're asked for again.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
import os
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol

from dlui import safefs
from dlui.disk import browse
from dlui.media import previews, thumbs
from dlui.media.previews import MOST_CLIPS

if TYPE_CHECKING:
    from dlui.disk.archives import Inside

log = logging.getLogger(__name__)

FILES = "files"  # in dl-ui's cache folder, beside each job's own
KEPT = frozenset({"webp", "none", "phash", "sum", "len", "mp4"})  # (else left over: half made)
SHOWN = frozenset({"image", "video"})  # the kinds with pictures
INSIDE = "in"  # what's kept of an archive's files: their names, a line each
READ = 200  # lengths kept (a small file each) read at a time, in a thread
_OF = ("webp", "none", "phash", "sum", "len")  # what's kept of a file, by its name
_OF_CLIPS = ("mp4", "phash", "gray")  # of each of its clips (``.gray``: its frames, being cut)


def key_of(rel: str, size: int, modified: str) -> str:
    """A file's name for its pictures and clips: of its path (as listings name it), size and
    time (as they say it)."""
    return hashlib.sha256(f"{rel}\0{size}\0{modified}".encode()).hexdigest()[:24]


def kept_of(name: str) -> bool:
    """Whether something may be kept of a file, by its name: a picture's or a video's picture and
    clips, or those of what's in an archive."""
    return browse.kind(name) in (*SHOWN, "archive")


class Seen(Protocol):
    """A file that has a picture and clips: one of the download folder's (``Here``), or one in an
    archive there (``archives.Inside``)."""

    @property
    def name(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def clips(self) -> bool:
        """Whether it has clips, if it's a video."""
        ...

    @property
    def packed(self) -> bool:
        """Whether it's to be unpacked first, which may take a while."""
        ...

    @property
    def holder(self) -> str | None:
        """The name of what's kept of the archive it's in (``key_of`` it), if it's in one."""
        ...

    def url(self) -> AbstractAsyncContextManager[str]:
        """Where FFmpeg reads it, while in the block."""
        ...

    async def picture(self, path: Path, duration: float | None, root: Path, cache: Path) -> bool:
        """Its small picture, made in ``path`` (``thumbs.from_file``): False if it has none."""
        ...


@dataclass(frozen=True)
class Here:
    """A file of the download folder: where it really is, and what it is."""

    real: Path
    kind: str
    clips = True
    packed = False
    holder = None

    @property
    def name(self) -> str:
        return self.real.name

    @contextlib.asynccontextmanager
    async def url(self) -> AsyncIterator[str]:
        yield f"file:{self.real}"

    async def picture(self, path: Path, duration: float | None, root: Path, cache: Path) -> bool:
        return await thumbs.from_file(self.real, path, duration, root, cache)


class Peeks:
    def __init__(
        self,
        base: Path,
        root: Path,
        cache: Path,
        viewing: Callable[[], AbstractContextManager[Any]] = contextlib.nullcontext,
    ) -> None:
        self.base = base  # the download folder, a real path (browse's)
        self.root = root  # the same, as dl-ui names it (safefs')
        self.cache, self.folder = cache, cache / FILES
        # While one a window asks for is made: those made in the background wait (Pictures.viewing)
        self._viewing = viewing
        self._lengths: dict[str, float | None] = {}  # a video's (None: it doesn't say)
        self._clips: dict[str, set[int]] = {}  # those cut
        self._unpictured: set[str] = set()  # those found to have no picture
        # What's kept of them, found once: by its names, then the lengths, read (known)
        self._kept: asyncio.Task[None] | None = None
        self._reading: asyncio.Task[None] | None = None
        self._work: dict[tuple[str, ...], asyncio.Task[Any]] = {}
        self._pictures = asyncio.Semaphore(4)  # made at once, as windows ask (by FFmpeg)
        self._packed = asyncio.Semaphore(4)  # (so that a big archive's don't hold up the others)
        self._cuts = asyncio.Semaphore(2)

    async def stop(self) -> None:
        for task in [self._kept, self._reading, *self._work.values()]:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def known(self) -> None:
        """What's kept found (once), before ``about`` is asked, by its names alone: the lengths
        are read after that, as listings go on without them. A small file each, thousands of
        them on a slow disk kept the first folder opened waiting for half a minute."""
        if not self._kept:
            self._kept = asyncio.create_task(self._find())
        await asyncio.shield(self._kept)

    def about(self, rel: str, entry: dict[str, Any]) -> dict[str, Any]:
        """What a listing says of a file's (``entry``, at ``rel``) picture and clips: ``thumb``,
        a picture's or a video's (a name that changes with the file), unless it was found to
        have none, or a download is writing it; and a video's ``preview`` (one that changes with
        Settings' clips too), the ``clips`` cut so far, and its ``duration`` once it's known."""
        if entry.get("kind") not in SHOWN:
            return {}
        key = key_of(rel, entry["size"], entry["modified"])
        # (one a download is writing has another key each time: its picture's made once it's whole)
        none = entry.get("writing") or key in self._unpictured
        about: dict[str, Any] = {"thumb": None if none else key}
        if entry["kind"] == "video":
            cut = previews.clips_id(key)
            about |= {
                "preview": cut,
                "clips": sorted(self._clips.get(cut, ())),
                "duration": self._lengths.get(key),
            }
        return about

    async def picture(self, rel: str, shown: bool = True) -> Path | None:
        """A small picture of the file at ``rel`` (in the download folder, as the page names
        it): a picture's, or a frame of a video's, made first if need be: for a window (``shown``),
        None too if it couldn't be for now; else in the background, OSError then. None if there's
        none (no such file, nor one of those)."""
        if not (found := await asyncio.to_thread(self._file, rel)):
            return None
        return await self.pictured(*found, shown)

    async def picture_of(self, real: Path, rel: str, info: os.stat_result) -> Path | None:
        """As ``picture``, of a file found otherwise: one in the trash (``real``: where it is,
        through no link; ``info``: what it is), named for where it was in the download folder
        (``rel``), so that the picture it had there is its own (and it, put back, has the one it
        had here). None if there's none (nor one of those)."""
        if browse.kind(rel) not in SHOWN or not stat.S_ISREG(info.st_mode):
            return None
        key = key_of(rel, info.st_size, browse.stamp(info))
        return await self.pictured(Here(real, browse.kind(rel) or ""), key)

    async def pictured(self, one: Seen, key: str, shown: bool = True) -> Path | None:
        """A file's small picture, kept under ``key`` (``key_of``), made first if need be (as
        ``picture``)."""
        path = self.folder / f"{key}.webp"
        if await asyncio.to_thread(safefs.exists, path, self.cache):
            return path
        if key in self._unpictured:
            return None
        make = functools.partial(self._picture, one, key, path, shown)
        try:
            return await self._once(("picture", key), make)
        except OSError as exc:  # (the disk, say, or no CPU to spare in time: maybe next time)
            if not shown:
                raise
            log.warning("No thumbnail for %s yet: %s", one.name, exc)
            return None

    async def clips(self, rel: str) -> int:
        """How many clips the video at ``rel`` has, as Settings has them now (none: it isn't one,
        or it isn't there); TimeoutError if that couldn't be told in time, for now."""
        if not (found := await asyncio.to_thread(self._file, rel)) or found[0].kind != "video":
            return 0
        return len(previews.starts(await self._length(*found)))

    async def clip(self, rel: str, n: int, shown: bool = True) -> Path | None:
        """Clip ``n`` of the video at ``rel`` (as a job's are: from across it, a short one's
        alone), cut first if need be (``shown``: as ``picture``). None if there's none;
        TimeoutError if it couldn't be cut in time (no CPU to spare, as downloads run), for now."""
        if not (found := await asyncio.to_thread(self._file, rel)):
            return None
        return await self.clip_of(*found, n, shown)

    async def clip_of(self, one: Seen, key: str, n: int, shown: bool = True) -> Path | None:
        """As ``clip``, of a file whose clips are kept under ``key``."""
        if one.kind != "video" or not one.clips:
            return None
        cut = previews.clips_id(key)  # (as Settings has them now)
        path = self.folder / f"{cut}-{n}.mp4"
        if await asyncio.to_thread(safefs.exists, path, self.cache):
            return path
        make = functools.partial(self._cut, one, key, n, path, shown)
        return await self._once(("clip", cut, str(n)), make)

    def _file(self, rel: str) -> tuple[Here, str] | None:
        """The file at ``rel``, and what it's known by here; None if there's no such file, or it's
        neither a picture nor a video."""
        rel = "/".join(PurePosixPath(rel).parts)
        if browse.kind(rel) not in SHOWN or not (real := browse.resolve(self.base, rel)):
            return None
        try:
            info = os.stat(real)
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return Here(real, browse.kind(rel) or ""), key_of(rel, info.st_size, browse.stamp(info))

    async def _once(
        self, what: tuple[str, ...], make: Callable[[], Awaitable[Path | None]]
    ) -> Path | None:
        """One made at a time, however often it's asked for: on, if the asking goes away."""
        if not (task := self._work.get(what)):
            task = self._work[what] = asyncio.create_task(make())
            task.add_done_callback(lambda _: self._work.pop(what, None))
        return await asyncio.shield(task)

    @contextlib.asynccontextmanager
    async def _turn(self, turns: asyncio.Semaphore, shown: bool) -> AsyncIterator[None]:
        """A turn to make one that a window asks for (``shown``), those made in the background
        waiting meanwhile (which take none of these: as many at once as their own turns let)."""
        if not shown:
            yield
            return
        with self._viewing():
            async with turns:
                yield

    async def shrunk(self, one: Inside, key: str) -> bytes | None:
        """The small picture of a file in a locked archive: made each time, kept nowhere."""
        if key in self._unpictured:
            return None
        try:
            async with self._turn(self._packed, shown=True):
                if picture := await one.shrunk():
                    return picture
        except OSError as exc:
            log.warning("No thumbnail for %s yet: %s", one.name, exc)
            return None
        self._unpictured.add(key)
        return None

    async def _picture(self, one: Seen, key: str, path: Path, shown: bool) -> Path | None:
        if holder := one.holder:
            await asyncio.to_thread(self._list, holder, key)
        async with self._turn(self._packed if one.packed else self._pictures, shown):
            duration = await self._length(one, key) if one.kind == "video" else None
            made = await one.picture(path, duration, self.root, self.cache)
        if made:
            return path
        self._unpictured.add(key)
        with contextlib.suppress(OSError):
            safefs.create(self.folder / f"{key}.none", self.cache)
        return None

    async def _length(self, one: Seen, key: str) -> float | None:
        """A video's length, found once (kept beside its pictures); TimeoutError, not kept, if
        ffprobe had no CPU to spare in time (at the lowest priority, as downloads run)."""
        if key in self._lengths:
            return self._lengths[key]
        try:
            async with one.url() as url:
                seconds = await previews.length(url, self.root)
        except TimeoutError:  # (no CPU to spare for it in time, as downloads run: next time)
            raise
        except OSError as exc:  # (not one FFmpeg reads)
            log.warning("Could not get the duration of %s: %s", one.name, exc)
            seconds = None
        self._lengths[key] = seconds
        with contextlib.suppress(OSError):
            thumbs.makedirs(self.folder, self.cache)
            said = "" if seconds is None else str(seconds)
            safefs.write(self.folder / f"{key}.len", self.cache, said)
        return seconds

    async def _cut(self, one: Seen, key: str, n: int, path: Path, shown: bool) -> Path | None:
        if holder := one.holder:
            await asyncio.to_thread(self._list, holder, key, path.stem.rpartition("-")[0])
        async with self._turn(self._cuts, shown):
            try:
                at = previews.starts(await self._length(one, key) or 0.0)
                if n >= len(at):
                    return None
                thumbs.makedirs(self.folder, self.cache)
                async with one.url() as url:
                    cut = await previews.cut(url, at[n], path, self.root, self.cache)
            except TimeoutError as exc:  # (no CPU to spare for it in time, as downloads run)
                log.warning("No clip %d for %s yet: %s", n + 1, one.name, exc)
                raise
            except OSError as exc:
                log.warning("Could not cut clip %d of %s: %s", n + 1, one.name, exc)
                return None
        if not cut:
            return None
        self._clips.setdefault(path.stem.rpartition("-")[0], set()).add(n)  # (its clips_id)
        if not one.packed:  # (compared with other files': one in an archive isn't)
            thumbs.frames_later(path, self.cache, at[n], f"{one.name} · Clip {n + 1}")
        else:
            safefs.unlink(path.with_suffix(".gray"), self.cache)
        return path

    def _list(self, holder: str, *names: str) -> None:
        """What's to be kept of a file in an archive (named so: ``names``) listed under the
        archive's name (``holder``), to go with it (``drop``, ``sweep``); not if it can't be (a
        full disk): made all the same, then, and deleted as nothing explains it (``sweep``)."""
        with contextlib.suppress(OSError):
            thumbs.makedirs(self.folder, self.cache)
            listed = "\n".join(names) + "\n"
            safefs.append(self.folder / f"{holder}.{INSIDE}", self.cache, listed)

    async def _find(self) -> None:
        lengths, clips, unpictured = await asyncio.to_thread(self._names)
        self._unpictured |= unpictured
        for key, cut in clips.items():  # (with those cut meanwhile)
            self._clips.setdefault(key, set()).update(cut)
        self._reading = asyncio.create_task(self._read(lengths))

    def _names(self) -> tuple[list[str], dict[str, set[int]], set[str]]:
        """What's kept, by its names: the lengths, the clips cut, the pictures not to be made."""
        lengths: list[str] = []
        clips: dict[str, set[int]] = {}
        unpictured: set[str] = set()
        with contextlib.suppress(OSError):  # (none kept yet)
            for name in safefs.names(self.folder, self.cache):
                stem, _, ext = name.partition(".")
                if ext == "len":
                    lengths.append(stem)
                elif ext == "none":
                    unpictured.add(stem)
                elif ext == "mp4" and "-" in stem:
                    key, _, n = stem.rpartition("-")
                    if n.isdigit():
                        clips.setdefault(key, set()).add(int(n))
        return lengths, clips, unpictured

    async def _read(self, keys: list[str]) -> None:
        """The lengths kept under ``keys``."""

        def read(some: list[str]) -> dict[str, float | None]:
            found: dict[str, float | None] = {}
            for key in some:
                with contextlib.suppress(OSError, ValueError):
                    said = safefs.read(self.folder / f"{key}.len", self.cache)
                    if said is not None:  # (pruned meanwhile)
                        found[key] = float(said) if said else None
            return found

        for i in range(0, len(keys), READ):
            self._lengths.update(await asyncio.to_thread(read, keys[i : i + READ]))

    def drop(self, files: Mapping[str, tuple[int, str]]) -> None:
        """Delete what's kept of these files (by path: each with its size and time as listings
        said them), gone or not as they were; of an archive, what's kept of the files in it too,
        as listed under its name. Never through a link. (In a thread.)"""
        own: set[str] = set()  # (what's kept of each file is named so: key_of's)
        cut: set[str] = set()  # (its clips': previews.clips_id's)
        lists: list[str] = []  # (archives')
        for path, (size, modified) in files.items():
            key = key_of(path, size, modified)
            if (kind := browse.kind(path)) == "archive":
                inside = self._listed_in(key)  # (either: which isn't said)
                own |= inside
                cut |= inside
                lists.append(f"{key}.{INSIDE}")
            elif kind in SHOWN:
                own.add(key)
                if kind == "video":
                    cut.add(previews.clips_id(key))
        names = [f"{stem}.{ext}" for stem in own for ext in _OF]
        names += [f"{s}-{n}.{ext}" for s in cut for n in range(MOST_CLIPS) for ext in _OF_CLIPS]
        with contextlib.suppress(OSError), safefs.folder(self.folder, self.cache) as kept:
            for name in (*names, *lists):  # (the lists last: what they list gone first)
                with contextlib.suppress(OSError):  # (none there, mostly)
                    os.unlink(name, dir_fd=kept)
        for stem in own | cut:  # (what's known of them, forgotten)
            self._lengths.pop(stem, None)
            self._clips.pop(stem, None)
            self._unpictured.discard(stem)

    def sweep(self, files: Mapping[str, tuple[int, str]], before: float) -> None:
        """Delete what's kept that's of none of these files (by path: each with its size and time,
        as listings say them; those there, and those in the trash), nor of what's in those that
        are archives (as listed under their names), if it was made before ``before``: of files
        gone or changed as nothing watched, or left half made. Never through a link. (In a
        thread.)"""
        current: set[str] = set()
        archives: set[str] = set()
        for path, (size, modified) in files.items():
            key = key_of(path, size, modified)
            if (kind := browse.kind(path)) == "archive":
                archives.add(key)
            elif kind in SHOWN:
                current |= {key, previews.clips_id(key)} if kind == "video" else {key}
        names = safefs.names(self.folder, self.cache)
        for key in archives:
            if f"{key}.{INSIDE}" in names:
                current |= self._listed_in(key)
        gone = False
        with contextlib.suppress(OSError), safefs.folder(self.folder, self.cache) as kept:
            for name in names:
                with contextlib.suppress(OSError):
                    stem, _, ext = name.partition(".")
                    whose = stem.rpartition("-")[0]  # (a clip's: <clips_id>-<n>)
                    if ext == INSIDE and stem in archives:
                        continue
                    if ext in KEPT and (stem in current or whose in current):
                        continue
                    if os.stat(name, dir_fd=kept, follow_symlinks=False).st_mtime < before:
                        os.unlink(name, dir_fd=kept)
                        gone = True
        if gone:
            self.again()

    def again(self) -> None:
        """What's kept is found again, as it's next asked of: some of it was deleted."""
        self._lengths.clear()
        self._clips.clear()
        self._unpictured.clear()
        self._kept = None

    def _listed_in(self, key: str) -> set[str]:
        """What's kept of the files in the archive whose name is ``key``, by their names
        (``_list``): none if nothing is."""
        with contextlib.suppress(OSError):
            if listed := safefs.read(self.folder / f"{key}.{INSIDE}", self.cache):
                return set(listed.decode("utf-8", "replace").split())
        return set()
