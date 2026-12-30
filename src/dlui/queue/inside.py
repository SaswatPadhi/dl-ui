"""What's in a job's archives that aren't downloaded, as its file picker asks, one tapped
(``GET .../inside``): what their lists say, fetched from their site through the job's profile, as
Settings' File ends fetches a downloading file's end (as much, at most: its Max), and kept with the
job's pictures till it's removed, for their folders to be looked through as the download folder's
archives' are (``disk.archives``). An archive in volumes is the same archive, whichever of them is
tapped: all of them have to be in the job's listing (and the sizes of those that are parts of one
file, ".7z.001").

Fetched first, at once: an archive's start (64 KB) and its end; then what those say its list is in
(``media.ends``):

- a zip's list, at its end (``media.lists``): of one in volumes, the last one's (".z01" to ".zip"),
  or all of them as one file (".zip.001");
- a 7z's header, where its start says, which 7-Zip reads of what's fetched alone (``unpack``); of
  one in parts, all of them as one file (".7z.001");
- a RAR 5's files' headers, in each of its volumes: those in its start, and the copies its quick
  open block keeps at its end (``media.lists``). One whose block copies its big files' alone
  (WinRAR's, at first) lists those, and those in its start, and says so (``cut``).

Nothing else is: a tar has no list of its files, nor has a RAR 4. One that can't be opened says why
(``Cant``), kept but where that may change (a server that refused, Settings, its volumes). One whose
link its site turns down as if it had expired is found again first, as its job's clips are: by
listing the job's files again (``Listings.relist``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dlui import safefs
from dlui.disk import archives
from dlui.downloaders import Downloader, Item, Media, RunContext, mega
from dlui.downloaders.base import downloaded_path
from dlui.errors import OverQuota, UserError
from dlui.media import ends, lists, previews, unpack
from dlui.media.ends import Part
from dlui.media.thumbs import makedirs, thumb_id
from dlui.media.unpack import Inner, Listing

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

HEAD = 64 << 10  # bytes of an archive's start, fetched first (a RAR's first headers, say)
_TAIL = 22 + 0xFFFF  # and of its end: a zip's end of its list, with the longest comment it can have
_KEPT = 8  # archives whose lists are kept in memory, the last ones looked in
_FOUND = 64  # and the archives that files tapped are (or are volumes of), the last ones
_AT_ONCE = 4  # volumes fetched at once, of a RAR in several
_TAKES = 120.0  # s: an archive whose list takes longer to fetch isn't waited for
_LISTED = 0.2  # s between looks whether a job's files have been listed again
_TAR = re.compile(r".+\.(?:tar|cbt)(?:\.part|\.\d{3,})?", re.I).fullmatch
_PARTS_OF_ONE = re.compile(r".+\.\d{3,}").fullmatch  # (".7z.001": one file, cut in parts)
_SEVEN = b"7z\xbc\xaf\x27\x1c"

Fetch = Callable[[Part], Awaitable[tuple[bytes, int, int]]]


class Cant(Exception):
    """An archive that can't be opened, and why (its window: "Can't be opened: <why>"); kept
    (``lasting``) where that won't change; ``expired``: its link may have, as its job's listing
    found it."""

    def __init__(self, why: str, lasting: bool = True, expired: bool = False) -> None:
        super().__init__(why)
        self.why, self.lasting, self.expired = why, lasting, expired


@dataclass
class Opened:
    """An archive looked into: its name (its first volume's), what's in it, whether that's all of
    it (``cut``: some of its files aren't listed; ``more``: more than are listed), and which volume
    after its last is missing, if one is."""

    name: str
    top: archives.Folder
    cut: bool = False
    more: bool = False
    missing: str | None = None


@dataclass(frozen=True)
class _Set:
    """An archive's files in its job, as they're named: its name (its first volume's); those to be
    read, in their order (of a zip in volumes, its last one alone); how (``one``: as one file, which
    those in parts of one file are too; ``rar``: each by itself); and the name of the volume that
    would come after its last."""

    name: str
    parts: tuple[Item, ...]
    how: str
    after: str | None

    @property
    def key(self) -> str:
        return "\n".join([self.name, *(f"{part.key}\t{part.size}" for part in self.parts)])


class Insides:
    """A job's archives that aren't downloaded, looked into: their lists, kept, and on their way.
    ``unpacking``: what 7-Zip lists them with (the download folder's archives', as the app has
    it: all that unpacks has so much memory)."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.unpacking = unpack.Unpacking()
        self._open: OrderedDict[tuple[str, str], Opened] = OrderedDict()  # by job and _Set.key
        self._opening: dict[tuple[str, str], asyncio.Task[Opened]] = {}
        # By job and file: the archive it is, as it was found last (its top listed, as it's opened)
        self._found: OrderedDict[tuple[str, int], _Set] = OrderedDict()

    async def listing(self, job_id: str, idx: int, inner: str = "", needle: str = "") -> dict:
        """A folder in an archive of a job's that isn't downloaded (or its top), as
        ``Archives.listing`` lists a downloaded one's: ``entries``, ``more``, and what the page is
        told of the archive (``archive``: its ``name``; whether its list is ``cut``, has ``more``
        files than are listed, and which volume is ``missing``). A UserError if it can't be opened
        (422: why), or there's no such folder in it (404)."""
        try:  # (as it's opened, its top: its job's files looked at again for its volumes)
            opened = await self.opened(job_id, idx, again=not inner.strip("/") and not needle)
        except Cant as cant:
            raise UserError(cant.why) from None
        folder: archives.Folder | None = opened.top
        for name in filter(None, inner.split("/")):
            folder = folder.folders.get(name) if folder else None
        if folder is None:
            raise UserError("Folder not found in this archive", 404)
        entries, more = await asyncio.to_thread(archives.entries, folder, needle, False)
        about: dict[str, Any] = {"name": opened.name}
        about |= {"cut": True} if opened.cut else {}
        about |= {"more": unpack.MOST_LISTED} if opened.more else {}
        about |= {"missing": opened.missing} if opened.missing else {}
        return {"path": inner.strip("/"), "entries": entries, "more": more, "archive": about}

    async def opened(self, job_id: str, idx: int, again: bool = True) -> Opened:
        """An archive of a job's, looked into: what's kept of it, else fetched now (once, however
        many ask). Which it is, by its file's name and those beside it, as found last, unless
        ``again``. Raises Cant if it can't be opened."""
        await self.manager.get_job(job_id)  # (404 first)
        if again or not (found := self._found.get((job_id, idx))):
            item = await self.store.get_item(job_id, idx)
            if item is None:
                raise UserError("File not found", 404)
            found = _set(item, await self.store.list_items(job_id))
            self._found[(job_id, idx)] = found
            while len(self._found) > _FOUND:
                self._found.popitem(last=False)
        self._found.move_to_end((job_id, idx))
        key = (job_id, found.key)
        while not (opened := self._open.get(key)):
            try:  # (fetched on, for another asking, if this one goes)
                self._open[key] = await asyncio.shield(self._opening_of(key, found))
            except asyncio.CancelledError:
                if (me := asyncio.current_task()) and me.cancelling():
                    raise
                await self.manager.get_job(job_id)  # (gone, or fetched anew: ``anew``)
        self._open.move_to_end(key)
        while len(self._open) > _KEPT:
            self._open.popitem(last=False)
        return opened

    def _opening_of(self, key: tuple[str, str], found: _Set) -> asyncio.Task[Opened]:
        """An archive's list on its way: begun now, if it isn't."""
        if not (task := self._opening.get(key)):
            task = self._opening[key] = asyncio.create_task(self._looked(key[0], found))

            def done(task: asyncio.Task[Opened]) -> None:
                self._opening.pop(key, None)
                if not task.cancelled():
                    task.exception()  # (said to whoever asked; or, gone meanwhile, to no one)

            task.add_done_callback(done)
        return task

    def jobs(self) -> set[str]:
        """The jobs with an archive's list on its way."""
        return {job_id for job_id, _ in self._opening}

    def anew(self, job_id: str) -> None:
        """A job's profile goes to another proxy now: what's on its way starts over that way, for
        whoever waits for it."""
        for key in [key for key in self._opening if key[0] == job_id]:
            self._opening[key].cancel()

    def forget(self, job_id: str) -> None:
        """A job is gone: what was kept of its archives in memory too, and what was on its way."""
        for key in [key for key in self._open if key[0] == job_id]:
            del self._open[key]
        for file in [file for file in self._found if file[0] == job_id]:
            del self._found[file]
        self.anew(job_id)

    async def stop(self) -> None:
        tasks = list(self._opening.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- kept -------------------------------------------------------------------------------

    def _kept_path(self, job_id: str, found: _Set) -> Path:
        return self.manager.pictures.folder(job_id) / "inside" / f"{thumb_id(found.key)}.json"

    def _kept(self, job_id: str, found: _Set) -> Opened | None:
        """What was kept of an archive's list; None if nothing is. Raises Cant if it was found that
        it can't be opened."""
        root = self.manager.settings.download_dir
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            if data := safefs.read(self._kept_path(job_id, found), root):
                kept = json.loads(data)
                if "cant" in kept:
                    raise Cant(str(kept["cant"]))
                listing = Listing([_inner(n, *one) for n, one in enumerate(kept["files"])])
                top = archives.tree(listing)
                more = listing.more or bool(kept["more"])
                return Opened(found.name, top, bool(kept["cut"]), more, kept["missing"])
        return None

    def _keep(self, job_id: str, found: _Set, said: dict[str, Any]) -> None:
        path, root = self._kept_path(job_id, found), self.manager.settings.download_dir
        with contextlib.suppress(OSError):  # (no download folder: fetched again next time)
            makedirs(path.parent, root)
            safefs.write(path, root, json.dumps(said, separators=(",", ":")))

    # --- fetched ----------------------------------------------------------------------------

    async def _looked(self, job_id: str, found: _Set) -> Opened:
        """An archive's list: kept, else fetched, and kept (or why it can't be opened, where that
        won't change); by its link as it is now, once more, if it had expired."""
        if kept := await asyncio.to_thread(self._kept, job_id, found):
            return kept
        try:
            try:
                listing, missing = await self._fetched(job_id, found)
            except Cant as cant:
                if not (cant.expired and (again := await self._listed_again(job_id, found))):
                    raise
                found = again
                listing, missing = await self._fetched(job_id, found)
        except Cant as cant:
            if cant.lasting:
                await asyncio.to_thread(self._keep, job_id, found, {"cant": cant.why})
            raise
        files = [_kept_as(one) for one in listing.files]
        said = {"files": files, "cut": listing.cut, "more": listing.more, "missing": missing}
        await asyncio.to_thread(self._keep, job_id, found, said)
        top = await asyncio.to_thread(archives.tree, listing)
        return Opened(found.name, top, listing.cut, listing.more, missing)

    async def _listed_again(self, job_id: str, found: _Set) -> _Set | None:
        """An archive whose link may have expired, with its files as its job's are listed again
        (``Listings.relist``), once they are; None if they aren't (they were just now, say), nor
        have been since it was asked for."""
        listings = self.manager.listings
        await listings.relist(job_id)
        if again := listings.being_listed(job_id, again=True):
            while listings.being_listed(job_id, again=True):  # noqa: ASYNC110
                await asyncio.sleep(_LISTED)
        item = await self.store.get_item(job_id, found.parts[0].idx)
        now = _set(item, await self.store.list_items(job_id)) if item else None
        return now if again or now != found else None

    async def _fetched(self, job_id: str, found: _Set) -> tuple[Listing, str | None]:
        """What an archive's list says, fetched from its site; and the volume after its last, if
        that's missing."""
        job = await self.manager.get_job(job_id)
        tool = self.manager.registry.find(job.tool)
        if tool is None:
            raise Cant(f"{job.tool} is not available", lasting=False)
        _, ctx = await self.manager.commands.context(job)
        if tool.quota and not previews.chosen.ends_quota:
            raise Cant("MEGA is excluded in Settings (File ends: Include MEGA)", lasting=False)
        if tool.quota and self.manager.quotas.until(job.proxy_id):
            raise Cant("MEGA transfer quota is used up", lasting=False)
        reader = _Reader(self.manager, job.id, job.options, tool, ctx, found.parts)
        try:
            async with asyncio.timeout(_TAKES):
                if found.how == "rar":
                    return await _rar(reader, found)
                return await _one(reader, found, self.unpacking)
        except OverQuota as exc:  # (its profile's MEGA downloads, clips and pictures wait)
            await self.manager.quotas.note(job.proxy_id, mega.quota_until(exc.wait))
            raise Cant("MEGA transfer quota is used up", lasting=False) from None
        except previews.Unseekable:
            raise Cant("the server does not support partial downloads", lasting=False) from None
        except (lists.Locked, unpack.Locked):
            raise Cant("the file list is password-protected") from None
        except (ValueError, unpack.Unreadable) as exc:
            if not shutil.which(unpack.BINARY) and isinstance(exc, unpack.Unreadable):
                raise Cant("7-Zip is not installed", lasting=False) from None
            log.info("Job %s: could not read %s: %s", job.id, found.name, exc)
            raise Cant("damaged, or not the type its name says", lasting=False) from None
        except TimeoutError:
            raise Cant("fetching the file list takes too long", lasting=False) from None
        except OSError as exc:  # (its server refused, say)
            why = f"could not fetch the file list: {exc}"
            stale = isinstance(exc, previews.Refused) and exc.stale
            expired = stale and tool.listed_source(found.parts[0], job.url)
            raise Cant(why, lasting=False, expired=expired) from None


def _set(item: Item, items: list[Item]) -> _Set:
    """The archive that a job's file is (or is a volume of), by its name and the names beside it.
    Raises Cant if it can't be opened by them: a tar's; one with a volume that isn't listed, or (of
    one in parts of one file) whose size isn't known."""
    folder, _, name = item.name.rpartition("/")
    if not unpack.is_archive(name):
        raise Cant("not an archive", lasting=False)
    beside = {
        one.name.rpartition("/")[2]: one for one in items if one.name.rpartition("/")[0] == folder
    }
    volumes = unpack.volumes(name, beside)
    if _TAR(name) or _TAR(volumes.opens):
        raise Cant("tar archives have no file list")
    if volumes.missing:
        raise Cant(f"{volumes.missing} is missing", lasting=False)
    parts = tuple(beside[one] for one in volumes.names)
    if len(parts) == 1:
        return _Set(volumes.opens, parts, "one", None)
    if volumes.opens.lower().endswith(".zip"):  # (".z01" to ".zip": its list is in its last)
        return _Set(volumes.opens, parts[-1:], "one", None)
    if _PARTS_OF_ONE(volumes.opens):
        if any(part.size is None for part in parts):
            raise Cant("part sizes are not known yet", lasting=False)
        return _Set(volumes.opens, parts, "one", volumes.after)
    return _Set(volumes.opens, parts, "rar", volumes.after)


def _kept_as(one: Inner) -> list[Any]:
    """A file of an archive's list, as it's kept: its path, size, when it changed, what it is (1: a
    folder, 2: a link, 4: locked), and the file it's the same as."""
    what = one.folder | one.link << 1 | one.locked << 2
    return [one.path, one.size, one.modified, what, one.same]


def _inner(
    n: int, path: str, size: int, modified: str | None, what: int, same: str | None
) -> Inner:
    return Inner(
        path=str(path),
        size=int(size),
        packed=0,
        modified=None if modified is None else str(modified),
        crc=None,
        method="",
        locked=bool(what & 4),
        folder=bool(what & 1),
        link=bool(what & 2),
        same=None if same is None else str(same),
        volume=0,
        offset=None,
        n=n,
    )


class _Reader:
    """An archive's files' bytes, as asked for: those downloaded, from the disk; the others from
    their site, where its tool says (found once); and what's spent on its list beyond their starts
    and ends, Settings' File ends' Max at most."""

    def __init__(
        self,
        manager: JobManager,
        job_id: str,
        options: dict[str, Any],
        tool: Downloader,
        ctx: RunContext,
        parts: tuple[Item, ...],
    ) -> None:
        self.manager, self.job_id, self.options = manager, job_id, options
        self.tool, self.ctx, self.parts = tool, ctx, parts
        self.most = previews.chosen.ends_most << 20
        self.spent = 0
        self._sources: dict[int, Media | Path] = {}
        self._finding = asyncio.Lock()

    def spend(self, size: int) -> None:
        """So many bytes more of its list to fetch: a Cant if that's more than Max lets it be."""
        self.spent += size
        if self.spent > self.most:
            raise Cant(f"file list exceeds {self.most >> 20} MB (Settings: File ends, Max.)",
                       lasting=False)  # fmt: skip

    async def source(self, n: int) -> Media | Path:
        """Where the n-th file's bytes are: its file, downloaded; else where its tool says."""
        async with self._finding:
            if (found := self._sources.get(n)) is not None:
                return found
            item, tool, ctx = self.parts[n], self.tool, self.ctx
            here = item.done and await asyncio.to_thread(downloaded_path, tool, ctx, item)
            if here:
                found = Path(here)
            else:
                if ctx.anothers(item):
                    raise Cant(
                        "the link belongs to another proxy profile: list the job's files again",
                        lasting=False,
                    )
                media = await tool.file_source(
                    item,
                    self.options,
                    ctx,
                    lambda argv: self.manager.commands.capture(
                        self.job_id, argv, ctx, "finding a file", quiet=True
                    ),
                )
                if media is None:
                    raise Cant("the site does not support partial downloads", lasting=False)
                found = media
            self._sources[n] = found
            return found

    async def part(self, n: int, part: Part) -> tuple[bytes, int, int]:
        """A part of the n-th file: its bytes, where they begin in it, and how big it is."""
        source = await self.source(n)
        if isinstance(source, Path):
            return await asyncio.to_thread(_read_here, source, self.ctx.download_dir, part)
        if source.size is not None and part.start is not None:  # (MEGA's: none past its end)
            stop = source.size if part.stop is None else min(part.stop, source.size)
            part = Part(start=min(part.start, max(0, stop - 1)), stop=stop)
        most = (part.last or 0) if part.start is None else (part.stop or 1 << 40) - part.start
        return await previews.fetch_part(source, self.ctx, part, max(1, most), "page")


def _read_here(path: Path, root: Path, part: Part) -> tuple[bytes, int, int]:
    fd = safefs.opened(path, root, resolve=safefs.LINKS)
    try:
        total = os.fstat(fd).st_size
        start = max(0, total - (part.last or 0)) if part.start is None else part.start
        stop = total if part.stop is None or part.start is None else min(part.stop, total)
        return os.pread(fd, max(0, stop - start), start), start, total
    finally:
        os.close(fd)


# --- read as one file ---------------------------------------------------------------------------


class _Whole:
    """An archive's files as one file: the one, or the parts of one, one after another (their
    sizes, as listed); and what's fetched of it."""

    def __init__(self, reader: _Reader) -> None:
        self.reader = reader
        self.sizes = [part.size or 0 for part in reader.parts]
        self.total: int | None = sum(self.sizes) if len(self.sizes) > 1 else None
        self.pieces: list[tuple[int, bytes]] = []  # where each begins in it, and its bytes

    async def fetch(self, part: Part) -> tuple[bytes, int, int]:
        """A part of it: its bytes, where they begin, and how big it is."""
        if self.total is None:
            data, start, total = await self.reader.part(0, part)
            self.total = total
        else:
            total = self.total
            start = max(0, total - (part.last or 0)) if part.start is None else part.start
            stop = total if part.start is None or part.stop is None else min(part.stop, total)
            data, at = b"", 0
            for n, size in enumerate(self.sizes):
                lo, hi = max(start, at), min(stop, at + size)
                if lo < hi:
                    got, _, whole = await self.reader.part(n, Part(start=lo - at, stop=hi - at))
                    if whole != size or len(got) != hi - lo:
                        raise Cant("part sizes do not match the listing", lasting=False)
                    data += got
                at += size
        self.pieces.append((start, data))
        return data, start, total

    def read(self, at: int, size: int) -> bytes:
        """What's fetched of it from ``at``, up to so many bytes: from the one piece with the most
        of them."""
        found = b""
        for start, data in self.pieces:
            some = data[at - start : at - start + size] if start <= at < start + len(data) else b""
            found = some if len(some) > len(found) else found
        return found

    def has(self, start: int, stop: int) -> bool:
        return any(at <= start and stop <= at + len(data) for at, data in self.pieces)


async def _one(reader: _Reader, found: _Set, unpacking: unpack.Unpacking) -> tuple[Listing, None]:
    """The list of an archive read as one file (a zip, a 7z, a RAR 5 by itself): its start and its
    end fetched at once, then what those say its list is in."""
    whole = _Whole(reader)
    head_size = HEAD if whole.total is None else min(HEAD, whole.total)
    (head, _, total), (tail, tail_at, _) = await asyncio.gather(
        whole.fetch(Part(start=0, stop=max(1, head_size))), whole.fetch(Part(last=_TAIL))
    )
    if head.startswith(lists.RAR4):
        raise Cant("RAR 4 archives have no file list")
    if head.startswith(lists.RAR5):
        volume = await _rar_volume(reader, whole.fetch, head, total, tail, tail_at)
        return (await asyncio.to_thread(lists.rar_list, [volume]))[0], None
    if len(head) > 262 and head[257:262] == b"ustar":
        raise Cant("tar archives have no file list")
    if head.startswith(_SEVEN):
        return await _seven(reader, whole, found, total, unpacking), None
    try:  # a zip (or the last of a zip's volumes, which starts as anything)
        more = ends.then("zip", whole.read, tail, tail_at, total)
    except ValueError:
        if found.after and head.startswith(b"PK\x03\x04"):
            raise Cant(f"{found.after} is missing", lasting=False) from None
        raise
    if more and more.start is not None:  # (its list begins before its end, as fetched)
        reader.spend(tail_at - more.start)
        earlier, _, _ = await whole.fetch(Part(start=more.start, stop=tail_at))
        tail, tail_at = earlier + tail, more.start
    return await asyncio.to_thread(lists.zip_list, tail, tail_at, total), None


async def _seven(
    reader: _Reader, whole: _Whole, found: _Set, total: int, unpacking: unpack.Unpacking
) -> Listing:
    """A 7z's list: its header, where its start says (and what it's packed in, before it), read by
    7-Zip of what's fetched alone."""
    try:
        first = ends.first(whole.read)
    except ends.Later:
        raise ValueError("a 7z cut short") from None
    part = first[1] if first and first[0] == "7z" else None
    for _ in range(2):  # (its header; then, packed, what it's packed in)
        if part is None or part.start is None:
            break
        stop = total if part.stop is None else part.stop
        if stop > total:
            if found.after:
                raise Cant(f"{found.after} is missing", lasting=False)
            raise ValueError("a 7z's header past its end")
        if not whole.has(part.start, stop):
            reader.spend(stop - part.start)
            await whole.fetch(Part(start=part.start, stop=stop))
        piece = whole.read(part.start, stop - part.start)
        part = ends.then("7z", whole.read, piece, part.start, total)
    image = os.memfd_create("dl-ui-inside", os.MFD_CLOEXEC)
    try:
        os.ftruncate(image, total)
        for at, data in whole.pieces:
            os.pwrite(image, data, at)
        return await unpacking.listed_alone(image)
    finally:
        os.close(image)


# --- a RAR's volumes, each by itself --------------------------------------------------------------


async def _rar(reader: _Reader, found: _Set) -> tuple[Listing, str | None]:
    """A RAR's list, of its volumes, each's start and end (and its quick open block, where its
    locator says), a few volumes at once."""
    turns = asyncio.Semaphore(_AT_ONCE)

    async def volume(n: int) -> lists.Volume:
        def fetch(part: Part) -> Awaitable[tuple[bytes, int, int]]:
            return reader.part(n, part)

        async with turns:
            (head, _, total), (tail, tail_at, _) = await asyncio.gather(
                fetch(Part(start=0, stop=HEAD)), fetch(Part(last=_TAIL))
            )
            if head.startswith(lists.RAR4):
                raise Cant("RAR 4 archives have no file list")
            return await _rar_volume(reader, fetch, head, total, tail, tail_at)

    volumes = await asyncio.gather(*(volume(n) for n in range(len(found.parts))))
    listing, more = await asyncio.to_thread(lists.rar_list, list(volumes))
    return listing, found.after if more else None


async def _rar_volume(
    reader: _Reader, fetch: Fetch, head: bytes, total: int, tail: bytes, tail_at: int
) -> lists.Volume:
    """What's fetched of a RAR 5's volume (or of all of it, in one): its start, its end, and its
    quick open block, where its locator says (fetched, where its end doesn't have it)."""
    try:
        first = ends.first(lambda at, size: head[at : at + size])
    except ends.Later:
        raise ValueError("a RAR cut short") from None
    quick = first[1] if first and first[0] == "rar" else None
    pieces = [(tail_at, tail)]
    if quick and quick.start is not None and quick.start < tail_at:
        stop = min(tail_at, quick.stop or tail_at)  # (up to its recovery record, if that's next)
        reader.spend(stop - quick.start)
        data, at, _ = await fetch(Part(start=quick.start, stop=stop))
        pieces.append((at, data))
    return lists.Volume(head, total, tuple(pieces), quick.start if quick else None)
