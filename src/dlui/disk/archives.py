"""The download folder's archives, opened as if they were folders: "site/photos.zip/Day 1/a.jpg"
is a file in one, as the Downloads window names it, and is listed, searched, shown and played as
any other, from where it is in its archive (``media.unpack``). Nothing in one can be changed.

An archive is a stranger's, and may be made to do harm. Nothing of it is written to the disk but its
pictures' small copies (and those not, where it has a password). What it says of itself is taken
for no more than that:

- its paths name nothing outside it: ".." and the like are left out of them, and what they name is
  looked up in what was listed, never on the disk; its links are left out;
- it's listed up to a number of files and folders (``unpack.MOST_LISTED``), so deep (``DEEPEST``);
- a file of it is read as it's asked for, and no further than it says it goes on: one that would
  unpack to more than there's room for never is, nor kept in memory, but for a picture's (up to
  ``MOST_PICTURE``), and what unpacks it stops as what asked for it goes away;
- nothing's made by itself of what unpacks to absurdly more than it is (``Inner.tight``); and what
  unpacks has so much memory, and no more (``unpack``).

One still downloading goes by the name it's to have, whatever its tool calls it till then, so that
what's open of it stays so. Passwords are kept in memory alone, till dl-ui stops.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import stat
import time
import zlib
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from dlui.disk import browse, peeks
from dlui.errors import UserError
from dlui.media import previews, thumbs, unpack
from dlui.media.unpack import Files, Inner, Listing, Source, Tail

log = logging.getLogger(__name__)

DEEPEST = 100  # folders in folders: a file further down isn't listed
_LONGEST = 1024  # characters of a name
_OPEN = 8  # archives whose lists are kept, the last ones looked in
_FILES = 2 * unpack.MOST_LISTED  # and the files in them, all together
_TIDY = 5.0  # s: how often what's no longer read is closed
_AGAIN = 5.0  # s: how often one still downloading is listed again, where its list isn't all there
_ASKED = 1.0  # s: how often it's asked what's downloading
MOST_PICTURE = 64 << 20  # bytes: a bigger picture has no small copy
# A video's picture, where a jump in it takes long: made from any place in it, if it has up to so
# many bytes, else from its start alone
_ALL_OF_IT = 1 << 30
_STARTS = 64 << 20
_PASSES = 2000  # files that one pass through a block is to have, at most (7-Zip looks each up)
_LONG = 600.0  # s: a picture on its way for longer isn't waited for
_RAR = re.compile(r".*\.(?:rar|cbr|tar|cbt)", re.I).fullmatch  # (each file's name is where it is)
_MAC = "__MACOSX"  # (what a Mac adds to its zips: hidden, as its files' names, "._x", are)


class Growing(NamedTuple):
    """A file being downloaded: where it's written, and its end, where that's fetched already."""

    path: str
    tail: Tail | None


@dataclass(slots=True)
class Folder:
    """A folder in an archive: its folders and files, by name; how big they all are, how many, and
    the newest one's date."""

    folders: dict[str, Folder] = field(default_factory=dict)
    files: dict[str, Inner] = field(default_factory=dict)
    size: int = 0
    count: int = 0
    modified: str | None = None


def _parts(path: str) -> tuple[str, ...] | None:
    """The names on the way to a file, as an archive has it; None if it's not one to list (none
    of them names anything outside: it's looked up in the archive alone)."""
    parts = tuple(p for p in path.replace("\\", "/").split("/") if p not in ("", ".", ".."))
    if not parts or len(parts) > DEEPEST or any(len(p) > _LONGEST or "\0" in p for p in parts):
        return None
    return parts


def tree(listing: Listing) -> Folder:
    """What's in an archive, in its folders. Of two of the same name, the first; and as many
    folders as files are listed, at most (a file's path may make a hundred)."""
    top, made = Folder(), 0
    known = {one.path: one for one in reversed(listing.files) if not one.same}
    for one in listing.files:
        if one.link or (parts := _parts(one.path)) is None:
            continue
        if one.same and not (one := known.get(one.same)):
            continue
        way = [top]
        for name in parts if one.folder else parts[:-1]:
            if name not in way[-1].folders:
                made += 1
                way[-1].folders[name] = Folder()
            way.append(way[-1].folders[name])
        if one.folder:
            way[-1].modified = way[-1].modified or one.modified
        elif parts[-1] not in way[-1].files:
            way[-1].files[parts[-1]] = one
            for folder in way:
                folder.size += one.size
                folder.count += 1
                folder.modified = max(filter(None, (folder.modified, one.modified)), default=None)
        if made > unpack.MOST_LISTED:
            listing.more = True
            break
    return top


@dataclass
class Archive:
    """One, looked in: its files, what's in it, and what's on its way through it now."""

    rel: str  # as the downloads name it (its volumes: the one that's opened)
    files: Files
    unpacking: unpack.Unpacking
    top: Folder = field(default_factory=Folder)
    listing: Listing = field(default_factory=lambda: Listing([]))
    password: str | None = None
    locked: bool = False  # it has a password, not given yet
    error: str | None = None  # why it can't be opened
    missing: str | None = None  # the volume that isn't there, by name
    listed: float = field(default_factory=time.monotonic)
    passes: list[_Pass] = field(default_factory=list)

    def folder(self, inner: str) -> Folder | None:
        at: Folder | None = self.top
        for name in filter(None, inner.split("/")):
            at = at.folders.get(name) if at else None
        return at

    def file(self, inner: str) -> Inner | None:
        above, _, name = inner.rpartition("/")
        return folder.files.get(name) if (folder := self.folder(above)) else None

    def later(self, one: Inner) -> bool:
        """Whether a file isn't there yet, its archive still being downloaded."""
        if not self.files.growing:
            return False
        if one.ends is not None:
            return one.ends > self.files.there
        # (a 7z is read as it's whole; of another, the last one listed is the one that's coming)
        return self.files.tail is not None or one is self.listing.files[-1]

    def passing(self, one: Inner, idle: bool) -> _Pass:
        """What's to have a file packed with others: what's on its way to it already, or else
        another, in place of those nothing waits for."""
        self.passes = [p for p in self.passes if p.open]
        alike = [p for p in self.passes if p.idle == idle]
        if on_its_way := next((p for p in alike if p.takes(one)), None):
            return on_its_way
        for old in alike:
            if not old.wanted:
                old.close()
        self.passes.append(new := _Pass(self, one, idle))
        return new

    def close(self) -> None:
        self.unpacking.close(self.files)
        for one in self.passes:
            one.close()
        self.passes = []


class Archives:
    """The download folder's (``base``: a real path; ``root``: the same, as dl-ui names it).
    ``growing`` says what's downloading now, by the name each file is to have there."""

    def __init__(
        self, base: Path, root: Path, growing: Callable[[], Awaitable[dict[str, Growing]]]
    ) -> None:
        self.base, self.root = base, root
        self.unpacking = unpack.Unpacking()
        self.relay = previews.Relay()
        self._ask_growing = growing
        self._growing: dict[str, Growing] = {}
        self._asked = 0.0
        self._open: OrderedDict[str, Archive] = OrderedDict()
        self._opening: dict[str, asyncio.Lock] = {}
        # By archive: what it was as its password was given (None: it was downloading), and that
        self._passwords: dict[str, tuple[tuple[int, ...] | None, str]] = {}
        self._tidier: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.relay.start()
        self._tidier = asyncio.create_task(self._tidy())

    async def stop(self) -> None:
        self.relay.stop()
        if self._tidier:
            self._tidier.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._tidier
        for archive in self._open.values():
            archive.close()
        self._open.clear()
        await self.unpacking.stop()

    async def _tidy(self) -> None:
        while True:
            await asyncio.sleep(_TIDY)
            self.unpacking.tidy()

    # --- found, and opened ------------------------------------------------------------------------

    async def at(self, rel: str) -> tuple[Archive, str] | None:
        """The archive on the way to ``rel`` (or there), opened, and what's after it: the first
        file that's named as one; None if there's none."""
        parts = PurePosixPath(rel).parts
        ways = [n for n, name in enumerate(parts, 1) if unpack.is_archive(name)]
        if not ways:
            return None
        if time.monotonic() - self._asked > _ASKED:
            self._growing = await self._ask_growing()
            self._asked = time.monotonic()
        for n in ways:
            of = "/".join(parts[:n])
            if files := await asyncio.to_thread(self._files, of):
                return await self._opened(of, files), "/".join(parts[n:])
        return None

    async def _opened(self, rel: str, files: Files) -> Archive:
        if len(files.paths) > 1:
            rel = f"{rel.rpartition('/')[0]}/{files.opens.name}".lstrip("/")
        async with self._opening.setdefault(rel, asyncio.Lock()):
            archive = self._open.get(rel)
            if archive and not self._changed(archive, files):
                archive.files = files
            else:
                if archive:
                    archive.close()
                archive = self._open[rel] = await self._listed(rel, files)
            self._open.move_to_end(rel)
        while len(self._open) > 1 and (
            len(self._open) > _OPEN
            or sum(len(one.listing.files) for one in self._open.values()) > _FILES
        ):
            old, gone = self._open.popitem(last=False)
            gone.close()
            self._opening.pop(old, None)
        return archive

    def _changed(self, had: Archive, files: Files) -> bool:
        """Whether an archive is to be listed again: it isn't as it was; or, still downloading,
        there may be more of its list by now."""
        was = had.files
        if (was.paths, was.growing, was.tail) != (files.paths, files.growing, files.tail):
            return True
        if (was.sizes, was.changed) == (files.sizes, files.changed):
            return False
        if not files.growing:
            return True
        return files.tail is None and time.monotonic() - had.listed > _AGAIN

    def _files(self, rel: str) -> Files | None:
        """An archive's own files: the one at ``rel``, or its volumes; or one still downloading,
        that's to be there. None if there's no such file."""
        coming = self._growing.get(rel)
        here = self._is_file(rel)
        if not here and not coming:
            return None
        above, _, name = (rel if here or not coming else coming.path).rpartition("/")
        folder = browse.resolve(self.base, above) if above else self.base
        if folder is None:
            return None
        try:  # (what its tool calls something else till it's there is by itself)
            beside = os.listdir(folder) if here else []
            names = unpack.volumes(name, beside)
            infos = [self._volume(folder, above, one) for one in names.names]
            if None in infos:  # (as if those weren't there: the first is missing)
                gone = {one for one, info in zip(names.names, infos, strict=True) if not info}
                names = unpack.volumes(name, [one for one in beside if one not in gone])
                infos = [self._volume(folder, above, one) for one in names.names]
        except OSError:
            return None
        if None in infos:
            return None
        within = [f"{above}/{one}".lstrip("/") for one in names.names]
        written = {one.path for one in self._growing.values()}
        return Files(
            root=self.root,
            paths=tuple(self.root / one for one in within),
            opens=self.root / f"{above}/{names.opens}".lstrip("/"),
            sizes=tuple(info.st_size for info in infos),
            changed=tuple(info.st_mtime_ns for info in infos),
            missing=names.missing,
            after=names.after,
            growing=not written.isdisjoint(within),
            tail=coming.tail if coming and len(within) == 1 and not _RAR(rel) else None,
        )

    def _volume(self, folder: Path, above: str, name: str) -> os.stat_result | None:
        """What the disk says of a file beside an archive (in ``folder``, which is ``above`` in the
        downloads), if it's one to be read: a link's, only where the downloads show what it's to."""
        info = os.lstat(folder / name)
        if stat.S_ISLNK(info.st_mode):
            real = browse.resolve(self.base, f"{above}/{name}".lstrip("/"))
            info = os.stat(real) if real else None
        return info if info and stat.S_ISREG(info.st_mode) else None

    def _is_file(self, rel: str) -> bool:
        if not (real := browse.resolve(self.base, rel)):
            return False
        with contextlib.suppress(OSError):
            return stat.S_ISREG(os.stat(real).st_mode)
        return False

    async def _listed(self, rel: str, files: Files) -> Archive:
        archive = Archive(rel, files, self.unpacking, missing=files.missing)
        given, archive.password = self._passwords.get(rel, (None, None))
        try:
            listing = archive.listing = await self.unpacking.listed(files, archive.password)
        except unpack.Locked:
            archive.locked, archive.password = True, None
            self._passwords.pop(rel, None)
            return archive
        except unpack.Unreadable as exc:
            archive.error = str(exc)
            if files.growing:
                archive.error = "The archive's file list is not downloaded yet"
            elif missing := files.missing or _unending(files):
                archive.error = f"{missing} is missing"
            return archive
        except TimeoutError:
            raise UserError(
                "Too many archives are being unpacked: try again shortly", 503
            ) from None
        if listing.cut and not files.growing:
            archive.missing = archive.missing or _unending(files)
        locked = any(one.locked for one in listing.files)
        if archive.password is not None and not files.growing and given != files.changed:
            # (in place of the one it's of, another, it may be)
            if locked and await self.unpacking.opens(files, listing.files, archive.password):
                self._passwords[rel] = files.changed, archive.password
            else:
                archive.password = None
                self._passwords.pop(rel, None)
        archive.locked = archive.password is None and locked
        archive.top = await asyncio.to_thread(tree, listing)
        return archive

    async def unlock(self, rel: str, password: str) -> bool:
        """An archive's password, given: whether it's the right one."""
        if not (found := await self.at(rel)):
            raise UserError("Archive not found", 404)
        archive, _ = found
        if not archive.locked:
            return True
        try:
            if archive.listing.files:  # (its list isn't locked: its files are)
                there = [one for one in archive.listing.files if not archive.later(one)]
                if archive.files.growing and not any(one.locked and one.size for one in there):
                    raise UserError("Nothing in this archive is downloaded yet", 409)
                if not await self.unpacking.opens(archive.files, there, password):
                    return False
            else:
                archive.listing = await self.unpacking.listed(archive.files, password)
        except unpack.Locked:
            return False
        except unpack.Unreadable as exc:
            raise UserError(str(exc)) from None
        except TimeoutError:
            raise UserError(
                "Too many archives are being unpacked: try again shortly", 503
            ) from None
        archive.password, archive.locked = password, False
        archive.top = await asyncio.to_thread(tree, archive.listing)
        files = archive.files
        self._passwords[archive.rel] = None if files.growing else files.changed, password
        return True

    # --- as it's listed ---------------------------------------------------------------------------

    async def listing(self, rel: str, needle: str = "", hidden: bool = False) -> dict | None:
        """A folder in an archive (or its top), as ``browse.folder`` lists one of the disk's, or
        what ``browse.search`` finds of ``needle`` in it: ``entries``, ``more``, and what the page
        is told of the archive (``archive``). None if ``rel`` isn't in one."""
        if not (found := await self.at(rel)):
            return None
        archive, inner = found
        about: dict[str, Any] = {"path": rel[: len(rel) - len(inner)].rstrip("/")}
        if archive.locked or archive.error:
            nothing = browse.Listed()
            nothing.counts = {"all": 0, "hidden": 0, "partial": 0}
            about |= {"locked": True} if archive.locked else {"error": archive.error}
            return {"entries": nothing, "more": False, "archive": about} if not inner else None
        if (folder := archive.folder(inner)) is None:
            return None
        if archive.missing:
            about["missing"] = archive.missing
        if archive.listing.more:
            about["more"] = unpack.MOST_LISTED
        listed, more = await asyncio.to_thread(entries, folder, needle, hidden, archive.later)
        return {"entries": listed, "more": more, "archive": about}

    async def file(self, rel: str) -> Inside | None:
        """A file in an archive, to be read; None if there's none at ``rel``. A UserError if it has
        a password that wasn't given, isn't downloaded yet, or takes too much memory."""
        if not (found := await self.at(rel)):
            return None
        archive, inner = found
        if archive.locked:
            raise UserError("This archive is password-protected", 403)
        if not (one := archive.file(inner)):
            return None
        if archive.later(one):
            raise UserError("Not downloaded yet", 409)
        if not one.unpacks:
            raise UserError(f"Unpacking this file needs {_gb(one.needs)} of memory", 413)
        return Inside(self, archive, one, rel)


def _unending(files: Files) -> str | None:
    """The volume that comes after an archive's last, if that doesn't look like its last: one's as
    big as the others."""
    return files.after if files.sizes[-1] == files.sizes[0] else None


def _gb(size: int) -> str:
    return f"{size / (1 << 30):.1f} GB"


def entries(
    folder: Folder, needle: str, hidden: bool, later: Callable[[Inner], bool] = lambda one: False
) -> tuple[Any, bool]:
    """What's in a folder of an archive, or what's found of ``needle`` in it and below, as
    ``browse`` lists a folder of the disk's; and whether more is found than is listed. ``later``:
    whether a file isn't there yet (its archive still downloading)."""
    found: list[tuple[dict[str, Any], int]] = []
    needle = needle.casefold()
    more = False
    queue: list[tuple[str, Folder, int]] = [("", folder, 0)]
    for sub, here, within in queue:  # (as it's added to: the nearest first)
        each = [(name, inner, None) for name, inner in here.folders.items()]
        for name, inner, one in [*each, *((name, None, one) for name, one in here.files.items())]:
            what = within | (browse.HIDDEN if name.startswith(".") or name == _MAC else 0)
            if needle and inner and (hidden or not what):
                queue.append((f"{sub}/{name}".lstrip("/"), inner, what))
            if needle and needle not in name.casefold():
                continue
            if len(found) == browse.SEARCHED and needle:
                more = True
                break
            entry = _folder(name, inner) if inner else _file(name, one, later)
            found.append((entry | {"path": sub} if needle else entry, what))
    listed = browse.listed_as(found, browse.HIDDEN * hidden, set())
    if not needle:
        listed.sort(key=lambda entry: (not entry.get("folder"), entry["name"].casefold()))
    return listed, more


def _folder(name: str, folder: Folder) -> dict[str, Any]:
    about = {"modified": folder.modified, "size": folder.size, "files": folder.count}
    return {"name": name, "folder": True, "saved": None, **about}


def _file(name: str, one: Inner | None, later: Callable[[Inner], bool]) -> dict[str, Any]:
    assert one
    about = {"size": one.size, "modified": one.modified, "saved": None, "kind": browse.kind(name)}
    return {"name": name, **about, **({"later": True} if later(one) else {})}


# --- a file in one --------------------------------------------------------------------------------


@dataclass
class Inside:
    """A file in an archive, as pictures and clips are made of one (``peeks.Seen``)."""

    archives: Archives
    archive: Archive
    one: Inner
    rel: str
    packed = True

    @property
    def name(self) -> str:
        return self.rel.rpartition("/")[2]

    @property
    def kind(self) -> str:
        return browse.kind(self.name) or ""

    @property
    def private(self) -> bool:
        """Whether nothing of it is kept on the disk: its archive has a password."""
        return self.one.locked

    @property
    def holder(self) -> str | None:
        """The name of what's kept of its archive (``peeks.key_of`` it, as the download folder's
        walk has the volume it's found through), to go with that."""
        files, parts = self.archive.files, PurePosixPath(self.rel).parts
        for path, size, changed in zip(files.paths, files.sizes, files.changed, strict=True):
            way = path.relative_to(files.root).parts
            if parts[: len(way)] == way:
                return peeks.key_of("/".join(way), size, browse.stamp_ns(changed))
        return None

    @property
    def tag(self) -> str:
        """What it's known by, as long as it's the same (an ETag): by its checksum, or where there's
        none, by when its archive changed (not as that grows: what plays it asks for its parts)."""
        one, files = self.one, self.archive.files
        about = one.n, one.modified, one.crc or files.growing or files.changed
        return f'"{zlib.crc32(repr(about).encode()):08x}-{one.size:x}"'

    async def source(self) -> Source:
        """How it's read, as it's shown or played."""
        if self.kind == "image" and self.one.block is not None and self.one.size <= MOST_PICTURE:
            return _Passing(self.archive, self.one)  # (those after it, looked at next, with it)
        archive = self.archive
        return await archive.unpacking.source(archive.files, self.one, archive.password)

    @property
    def clips(self) -> bool:
        """Whether its clips are cut: not where a jump in it takes long, nor of what isn't to be
        kept."""
        return self.one.jumps and not self.one.tight and not self.private

    @contextlib.asynccontextmanager
    async def url(self) -> AsyncIterator[str]:
        """Where FFmpeg reads it, while in the block: the relay's."""
        archive, one = self.archive, self.one
        if one.tight:
            raise OSError("the archive unpacks to far more than its size")
        source = await archive.unpacking.source(archive.files, one, archive.password, idle=True)
        if not source.quick and one.size > _ALL_OF_IT:
            source = _Start(source, _STARTS)
        try:
            async with self.archives.relay.giving(source) as url:
                yield url
        finally:
            if not source.quick:
                archive.unpacking.close(archive.files, one)

    async def picture(self, path: Path, duration: float | None, root: Path, cache: Path) -> bool:
        """Its small picture, in ``path``: False if it has none."""
        thumbs.makedirs(path.parent, cache)
        if self.kind == "image":
            if (fd := await self.whole()) is None:
                return False
            try:
                return await thumbs.from_memory(fd, path, cache)
            finally:
                os.close(fd)
        async with self.url() as url:
            return await thumbs.from_url(url, path, duration, root, cache)

    async def shrunk(self) -> bytes | None:
        """Its small picture, kept nowhere; None if it has none."""
        if self.kind == "video":
            async with self.url() as url:
                duration = await previews.length(url, self.archives.root)
                return await thumbs.shrunk_from(url, duration, self.archives.root)
        if self.kind != "image" or (fd := await self.whole()) is None:
            return None
        try:
            return await thumbs.shrunk(fd)
        finally:
            os.close(fd)

    async def whole(self) -> int | None:
        """All of it, in memory (a descriptor); None if it's too big to be, or it isn't as its
        archive says. OSError if it can't be had for now."""
        archive, one = self.archive, self.one
        if one.size > MOST_PICTURE or one.tight:
            return None
        async with asyncio.timeout(_LONG):
            if one.block is not None:  # (packed with others: they come one after another)
                had = await archive.passing(one, idle=True).get(one)
            else:
                source = await archive.unpacking.source(
                    archive.files, one, archive.password, idle=True
                )
                try:
                    had = await _in_memory(source, one)
                finally:
                    archive.unpacking.close(archive.files, one)
        if had.sound:
            return had.fd
        os.close(had.fd)
        return None


@dataclass(frozen=True)
class _Start:
    """The start of a file alone, as if it were all of it."""

    of: Source
    size: int
    quick = True

    def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        return self.of.read(start, min(stop, self.size))


class _Had(NamedTuple):
    """A file in memory: its descriptor, and whether it's as its archive says (its checksum)."""

    fd: int
    sound: bool


async def _in_memory(source: Source, one: Inner) -> _Had:
    fd = os.memfd_create("dl-ui-picture", os.MFD_CLOEXEC)
    try:
        crc = size = 0
        async with contextlib.aclosing(source.read(0, one.size)) as pieces:
            async for piece in pieces:
                crc = zlib.crc32(piece, crc)
                size += len(piece)
                os.write(fd, piece)
        os.lseek(fd, 0, os.SEEK_SET)
        return _Had(fd, size == one.size and (one.crc is None or crc == one.crc))
    except BaseException:
        os.close(fd)
        raise


class _Pass:
    """Once through what's packed as one (a 7z's block, a solid RAR), for the pictures in it: a file
    of it can't be had without all those before it, so they're had in one go, for whatever asks
    for them on the way. It waits where nothing further on is asked for, for a while."""

    def __init__(self, archive: Archive, first: Inner, idle: bool) -> None:
        self.archive, self.idle = archive, idle
        self.block = first.block
        self.at = first.n  # what's still to come: the files from here on
        self.wanted: dict[int, list[asyncio.Future[_Had]]] = {}
        self._over = False
        self._flow: unpack.Flow | None = None
        self._asked = asyncio.Event()
        coming = (
            one
            for one in archive.listing.files[first.n :]
            if one.block == self.block
            and 0 < one.size <= MOST_PICTURE
            and browse.kind(one.path) == "image"
        )
        self._coming = [one for one, _ in zip(coming, range(_PASSES), strict=False)]
        self._task = asyncio.create_task(self._go())

    @property
    def open(self) -> bool:
        return not self._over and (self._flow is None or self._flow.open)

    def takes(self, one: Inner) -> bool:
        return self.open and self.at <= one.n <= self._coming[-1].n and one.block == self.block

    async def get(self, one: Inner) -> _Had:
        """A file of it, in memory (the caller's to close)."""
        found: asyncio.Future[_Had] = asyncio.get_running_loop().create_future()
        self.wanted.setdefault(one.n, []).append(found)
        self._asked.set()
        try:
            return await found
        except asyncio.CancelledError:
            if found.done() and not found.cancelled() and not found.exception():
                os.close(found.result().fd)  # (it came as what wanted it went away)
            raise
        finally:
            if found in (waiting := self.wanted.get(one.n, [])):
                waiting.remove(found)
                if not waiting:
                    del self.wanted[one.n]

    async def _go(self) -> None:
        archive, why = self.archive, "unpacking was stopped"
        try:
            for one in self._coming:
                self.at = one.n
                while not any(n >= one.n for n in self.wanted):
                    self._asked.clear()
                    async with asyncio.timeout(unpack.KEPT):
                        await self._asked.wait()
                if not (flow := self._flow):
                    flow = self._flow = await archive.unpacking.flow(
                        archive.files, self._coming, archive.password, self.idle
                    )
                flow.busy = True
                if one.n in self.wanted:
                    self._give(one.n, await _in_memory(_Next(flow), one))
                    self.at = one.n + 1
                else:
                    self.at = one.n + 1  # (from here on, it's not to be had on this pass)
                    await flow.to(flow.at + one.size)
                archive.unpacking.done(flow)
        except TimeoutError:
            pass  # (nothing's asked for anymore; or there's no memory left for it)
        except (OSError, unpack.Unreadable) as exc:
            why = str(exc)
        finally:
            self._over = True
            if self._flow:
                self._flow.close()
            for waiting in self.wanted.values():
                for found in waiting:
                    if not found.done():
                        found.set_exception(OSError(why))

    def _give(self, n: int, had: _Had) -> None:
        """To each that asked for it, one of its own to close."""
        for found in self.wanted.pop(n, []):
            if not found.done():
                found.set_result(_Had(os.dup(had.fd), had.sound))
        os.close(had.fd)

    def close(self) -> None:
        self._task.cancel()


@dataclass(frozen=True)
class _Next:
    """The next file of a flow of several."""

    flow: unpack.Flow
    size: int = 0
    quick = False

    async def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        while start < stop and (piece := await self.flow.piece(stop - start)):
            start += len(piece)
            yield piece


@dataclass(frozen=True)
class _Passing:
    """A picture packed with others, as it's shown: all of it once it comes (``_Pass``)."""

    archive: Archive
    one: Inner
    quick = False

    @property
    def size(self) -> int:
        return self.one.size

    async def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        had = await self.archive.passing(self.one, idle=False).get(self.one)
        try:
            while start < stop and (piece := os.pread(had.fd, unpack.PIECE, start)):
                piece = piece[: stop - start]
                start += len(piece)
                yield piece
        finally:
            os.close(had.fd)
