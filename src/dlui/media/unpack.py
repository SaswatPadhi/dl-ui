"""Archives (zips, 7z, RARs, tars) read as they are: what's in one, and each of its files as it's
asked for, unpacked to no disk.

7-Zip reads them (``7zz``), in a jail that reaches nothing and reads that archive's files alone:
an archive comes from anywhere. A password goes to it on its input, never on its command line.
What's in one is what it lists (``Unpacking.listed``). A file comes the quickest way there is
(``Unpacking.source``):

- one that's there as it is (videos and pictures, mostly) is a part of the archive's own file: read
  from there, from any place in it (``Stored``);
- one a zip deflated is inflated in a jail of its own (``inflate``), which keeps a place to go on
  from every so often: a jump back in a video doesn't start it over (``Inflated``);
- any other comes from 7-Zip, from its start (``Flowing``).

An archive in several files (volumes: ``x.part1.rar``, ``x.r00``, ``x.7z.001``, ``x.z01``) is all of
them, whichever is asked for. One still downloading is read as far as it's there, its list from
its end, fetched ahead of the rest (``queue.ends``), where there is one.

One may be made to do harm: to unpack to more than any disk holds, or to ask for all the memory
there is. So what lists it has so long, and lists so many files (``MOST_LISTED``); what unpacks it
goes no further than it's read, and stops once nothing reads it; and all of that together has so
much memory (``_MEMORY``), and is the first to go if the machine runs out of it.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import fcntl
import itertools
import json
import os
import re
import shutil
import struct
import sys
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from dlui import safefs
from dlui.jail import sandbox
from dlui.media import stored
from dlui.proxies import scrubbed_env

BINARY = "7zz"
_INFLATE = Path(__file__).with_name("inflate.py")
PIECE = 1 << 20  # bytes read at a time
_STEP = 64 << 20  # passed over at a time, on the way to what's asked for
MOST_LISTED = 100_000  # files and folders listed of an archive, at most
_MOST_SAID = 128 << 20  # bytes of a list, at most (some 300 a file)
_LONGEST = 4096  # characters of a file's path: one with more isn't listed
_LISTING = 60.0  # s: a list that takes longer isn't waited for
_TRYING = 20.0  # s: a password's tried for so long (a big file's, whose checksum is at its end)
KEPT = 30.0  # s: how long what unpacks a file is kept, for what's read of it next
_MOST_KEPT = 3  # of those, of one file, at most
# The memory that all that's unpacking may have together, and each of them: what its archive's
# dictionary takes, and what 7-Zip does besides (or LEAST). One that needs more isn't unpacked
_MEMORY = 2 << 30
_BESIDES = 64 << 20
_LEAST = 128 << 20
_LISTS = 512 << 20  # (what lists one: a million files take some 300 MB)
_NO_MEMORY = 8  # (7-Zip's exit code)
_WAITS = 30.0  # s: how long one waits for others to end, for there to be as much
_MANY = 100  # volumes: of more, a jail is given their folder (it holds each open as it's made)
# What's unpacked of itself (pictures as they come into view, videos' clips) isn't, where it's of a
# file that unpacks to more than LOOSE bytes, and to more than TIGHT times what's packed: photos
# and videos hardly shrink, text to a tenth
_LOOSE = 1 << 30
_TIGHT = 100


class Locked(Exception):
    """It has a password: none was given, or the wrong one."""


class Unreadable(Exception):
    """It can't be read: it isn't an archive, or it's damaged (what it says is for the page)."""


# --- its files ------------------------------------------------------------------------------------

_KINDS = "zip|cbz|7z|cb7|rar|cbr|tar|cbt"
_ONE = re.compile(rf".+\.(?:{_KINDS})(?:\.part)?", re.I)  # (.part: as gallery-dl downloads one)
# In volumes: "x.part1.rar"; "x.7z.001"; "x.rar", "x.r00"; "x.z01", its last "x.zip"
_PARTS = re.compile(r"(.+\.part)(\d+)(\.(?:rar|cbr))", re.I)
_SPLIT = re.compile(rf"(.+\.(?:{_KINDS})\.)(\d{{3,}})()", re.I)
_OLD_RAR = re.compile(r"(.+\.r)(\d\d)()", re.I)
_OLD_ZIP = re.compile(r"(.+\.z)(\d\d)()", re.I)


def is_archive(name: str) -> bool:
    """Whether a file is an archive dl-ui opens, or a volume of one, by its name."""
    return any(how.fullmatch(name) for how in (_ONE, _SPLIT, _OLD_RAR, _OLD_ZIP))


@dataclass(frozen=True)
class Volumes:
    """An archive's files, by name: all of them in their order; the one that's opened; the first
    one missing between them (None: none is, as far as names tell), and what the one after the
    last would be called (None: it's not in volumes, or its last is known by its name)."""

    names: list[str]
    opens: str
    missing: str | None = None
    after: str | None = None


def volumes(name: str, beside: Iterable[str]) -> Volumes:
    """The volumes of the archive that the file called ``name`` is, or is one of, by the names
    ``beside`` it in its folder."""
    beside = list(beside)
    for how in (_PARTS, _SPLIT):
        if found := how.fullmatch(name):
            numbered = _numbered(how, found, beside) or {int(found[2]): name}
            names = [numbered[n] for n in sorted(numbered)]
            last = max(numbered)
            gap = next((n for n in range(1, last) if n not in numbered), None)
            missing = None if gap is None else _called(found, gap)
            return Volumes(names, names[0], missing, _called(found, last + 1))
    stem, _, ext = name.rpartition(".")
    for how, whole in ((_OLD_RAR, "rar"), (_OLD_ZIP, "zip")):
        if ext.lower() != whole and not how.fullmatch(name):
            continue
        opens = next((n for n in beside if n.lower() == f"{stem}.{whole}".lower()), None)
        found = how.fullmatch(f"{stem}.{whole[0]}01")
        numbered = _numbered(how, found, beside) if found else {}
        if not found or not numbered or opens is None:
            return Volumes([name], name)
        others = [numbered[n] for n in sorted(numbered)]
        start = 0 if whole == "rar" else 1
        gap = next((n for n in range(start, max(numbered)) if n not in numbered), None)
        missing = None if gap is None else _called(found, gap)
        # (a RAR's first is its .rar, a zip's last its .zip: which is opened, either way)
        if whole == "rar":
            return Volumes([opens, *others], opens, missing, _called(found, max(numbered) + 1))
        return Volumes([*others, opens], opens, missing)
    return Volumes([name], name)


def _numbered(how: re.Pattern[str], one: re.Match[str], beside: Iterable[str]) -> dict[int, str]:
    """The files named as ``one`` is but for their number, by it."""
    alike = (one[1].lower(), one[3].lower())
    found: dict[int, str] = {}
    for other in sorted(beside, key=lambda other: other != one[0]):  # (itself first)
        if (named := how.fullmatch(other)) and (named[1].lower(), named[3].lower()) == alike:
            found.setdefault(int(named[2]), other)
    return found


def _called(one: re.Match[str], n: int) -> str:
    return f"{one[1]}{n:0{len(one[2])}}{one[3]}"


@dataclass(frozen=True)
class Tail:
    """The end of a file still downloading, fetched ahead of the rest (``queue.ends``): from
    ``start``, of a file of ``total`` bytes, kept at ``path``, in dl-ui's ``cache``."""

    path: Path
    cache: Path
    start: int
    total: int


@dataclass(frozen=True)
class Files:
    """An archive's own files, in the folder dl-ui trusts, ``root``: its volumes in their order,
    ``opens`` the one 7-Zip is given; how big each is, and when it changed; what's missing of them
    (``Volumes``); whether it's still being written (``growing``), and its end, where that's there
    already."""

    root: Path
    paths: tuple[Path, ...]
    opens: Path
    sizes: tuple[int, ...]
    changed: tuple[int, ...]
    missing: str | None = None
    after: str | None = None
    growing: bool = False
    tail: Tail | None = None

    @property
    def there(self) -> int:
        """How much of it is there: all of it, but for one still being written."""
        return sum(self.sizes)

    @contextlib.contextmanager
    def reading(self) -> Iterator[stored.Read]:
        """What reads its volumes as if they were one file: bytes from a place on, so many, or up
        to a volume's end."""
        ends = list(itertools.accumulate(self.sizes))
        opened: tuple[int, int] | None = None  # (the volume read last, and its descriptor)

        def read(at: int, size: int) -> bytes:
            nonlocal opened
            n = bisect.bisect_right(ends, at)
            if n == len(ends) or at < 0:
                return b""
            if opened is None or opened[0] != n:
                if opened:
                    os.close(opened[1])
                    opened = None
                opened = n, safefs.opened(self.paths[n], self.root, resolve=safefs.LINKS)
            return os.pread(opened[1], min(size, ends[n] - at), at - ends[n] + self.sizes[n])

        try:
            yield read
        finally:
            if opened:
                os.close(opened[1])

    def read(self, at: int, size: int) -> bytes:
        with self.reading() as read:
            return read(at, size)

    def jail(self, what: str, idle: bool) -> sandbox.Jail:
        """One that reaches nothing, and reads these files alone (of too many to hold open at
        once, or by a name 7-Zip looks for in their folder: "x*.rar", their folder's)."""
        alone = len(self.paths) <= _MANY and not set(self.opens.name) & set("*?")
        paths = self.paths if alone or len(self.paths) == 1 else (self.opens.parent,)
        read = tuple(sandbox.Beneath(self.root, path, links=True) for path in paths)
        return sandbox.Jail(to=frozenset(), read=read, what=what, idle=idle)

    @contextlib.contextmanager
    def named(self) -> Iterator[sandbox.Held]:
        """What 7-Zip is to call it, while in the block: open already, as a "*" or a "?" on the way
        there would stand for others too. One in volumes, in its folder, where the others are."""
        alone = len(self.paths) == 1
        path, flags = (self.opens, os.O_RDONLY) if alone else (self.opens.parent, os.O_PATH)
        fd = safefs.opened(path, self.root, flags, resolve=safefs.LINKS)
        try:
            yield sandbox.Held(fd, rest="" if alone else f"/{self.opens.name}")
        finally:
            os.close(fd)


class _Alone:
    """What reads an archive in memory (``Unpacking.listed_alone``): a jail with nothing of the
    disk in it."""

    @staticmethod
    def jail(what: str, idle: bool) -> sandbox.Jail:
        return sandbox.Jail(to=frozenset(), what=what, idle=idle)


_ALONE = _Alone()


# --- what's in it ---------------------------------------------------------------------------------


@dataclass(slots=True)
class Inner:
    """A file in an archive, as 7-Zip lists it: its path (as it's asked for by), its size, and
    how big it is packed (a 7z's: all of its block, said of the first file in it); when it
    changed, its checksum; how it's packed; whether it's locked, a folder, or a link (to somewhere
    else: nothing of its own); and if it's the same file as another in the archive, kept once,
    that one's path. In a zip, where its header is, and in which volume."""

    path: str
    size: int
    packed: int
    modified: str | None
    crc: int | None
    method: str
    locked: bool
    folder: bool
    link: bool
    same: str | None
    volume: int
    offset: int | None
    n: int  # its place in the list
    named: str | None = None  # what 7-Zip knows it by, where that isn't its path (``_legible``)
    # And what the list says between the lines (``_measured``): those it's packed with, as one, by
    # the first of them (None: it's by itself); how much there is to unpack to have all of it,
    # those before it too, and from how much that's packed; where its packed bytes are, and end
    block: int | None = None
    through: int = 0
    within: int = 0
    spans: stored.Spans | None = None
    ends: int | None = None

    @property
    def plain(self) -> bool:
        """Whether it's in the archive as it is: packed by nothing."""
        return self.method in ("Store", "Copy") or _PLAIN.search(self.method) is not None

    @property
    def jumps(self) -> bool:
        """Whether any part of it is had at once, or nearly."""
        if self.locked or (self.spans is None and self.offset is None):
            return False
        return self.plain or (self.offset is not None and self.method == "Deflate")

    @property
    def tight(self) -> bool:
        """Whether it unpacks to so much more than it is that nothing's unpacked of itself."""
        return self.through > _LOOSE and self.through > _TIGHT * self.within

    @property
    def needs(self) -> int:
        """The memory it takes to unpack it: its dictionary's, mostly."""
        takes = 0
        for number, unit in _DICTIONARY.findall(self.method):
            size = int(number[:12])
            takes += size << _UNITS[unit.lower()] if unit else 1 << min(size, 63)
        return max(_LEAST, takes + _BESIDES)

    @property
    def unpacks(self) -> bool:
        """Whether there's memory enough for that."""
        return self.jumps or self.needs <= _MEMORY


_PLAIN = re.compile(r"(?:^|:)m0(?::|$)")  # (a RAR's: "m0:17", "v6:m0:128K")
_ODD = re.compile(r"[\udc80-\udcff]")  # (a byte that isn't UTF-8, as Python has it)
# "LZMA2:26" (2 to the 26th), "LZMA:768m", "PPMD:o16:mem29", "v6:m3:32M"
_DICTIONARY = re.compile(r":(?:mem|d)?(\d+)([bkmg]?)(?=[:\s]|$)", re.I)
_UNITS = {"b": 0, "k": 10, "m": 20, "g": 30}
_LINK = re.compile(r"(?:^|\s)l[r-][w-]")  # ("lrwxrwxrwx")


@dataclass
class Listing:
    files: list[Inner]
    cut: bool = False  # (it isn't all there, or it's damaged)
    more: bool = False  # (more files than MOST_LISTED)


class _Reading:
    """7-Zip's list (``l -slt``), read as it comes: a paragraph a file, a line ("Size = 12") for
    each thing said of it."""

    def __init__(self) -> None:
        self.files: list[Inner] = []
        self.start = b""  # (what it began with: what 7-Zip asked for, say)
        self.full = False
        self._said = 0
        self._left = b""

    def feed(self, piece: bytes) -> None:
        self.start = self.start or piece[:4096]
        self._said += len(piece)
        *whole, self._left = (self._left + piece).split(b"\n\n")
        for paragraph in whole:
            self._one(paragraph)
        self.full = self.full or self._said >= _MOST_SAID

    def end(self) -> Listing:
        self._one(self._left)
        return Listing(self.files, more=self.full)

    def _one(self, paragraph: bytes) -> None:
        said: dict[str, str] = {}
        for line in paragraph.decode("utf-8", "surrogateescape").split("\n"):
            name, is_one, value = line.partition(" = ")
            if is_one:
                said[name] = value
        named = said.get("Path")
        if self.full or not named or len(named) > _LONGEST:
            return
        path = _legible(named)
        if len(self.files) == MOST_LISTED:
            self.full = True
            return
        kind = said.get("Attributes", "")
        block = said.get("Block")  # (a 7z's)
        crc = said.get("CRC")
        one = Inner(
            path=path,
            size=_number(said.get("Size")) or 0,
            packed=_number(said.get("Packed Size")) or 0,
            modified=_when(said.get("Modified", "")),
            crc=int(crc, 16) if crc else None,
            method=sys.intern(said.get("Method", "")),
            locked=said.get("Encrypted") == "+",
            folder=said.get("Folder") == "+" or kind.startswith("D"),
            link=bool(said.get("Symbolic Link")) or _LINK.search(kind) is not None,
            same=_legible(said.get("Hard Link") or said.get("Copy Link") or "") or None,
            volume=_number(said.get("Volume Index")) or 0,
            offset=_number(said.get("Offset")),
            n=len(self.files),
            named=None if path == named else named,
            # (for _measured: a 7z's block; else whether it's packed on from the one before)
            block=_number(block) if block else -1 if said.get("Solid") == "+" else None,
        )
        self.files.append(one)


def _legible(path: str) -> str:
    """A path as it's shown, and asked for by: an old zip's names may not be in UTF-8, but in what
    its machine had. Each that isn't is read as zips say (code page 437), so none is another's."""
    if not _ODD.search(path):
        return path
    each = (name.encode("utf-8", "surrogateescape") for name in path.split("/"))
    return "/".join(_said_in(name) for name in each)


def _said_in(name: bytes) -> str:
    try:
        return name.decode()
    except UnicodeDecodeError:
        return name.decode("cp437")


def _number(text: str | None) -> int | None:
    return int(text) if text and text.isdigit() and len(text) < 20 else None


def _when(text: str) -> str | None:
    """7-Zip's "2026-12-27 12:49:50.8865548" as listings say it."""
    try:
        when = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    return when.isoformat(timespec="seconds")


def _measured(files: Files, listing: Listing) -> None:
    """What the list says of each file between the lines (``Inner``)."""
    blocks: list[list[Inner]] = []
    was: int | None = None
    for one in listing.files:
        if one.folder or one.same or not one.size:  # (in none)
            one.block = None
            continue
        if blocks and (one.block == -1 or (one.block is not None and one.block == was)):
            blocks[-1].append(one)
        else:
            blocks.append([one])
        was = one.block
    copied = _copied(files, [block[0].packed for block in blocks], listing)
    at = 32
    for block in blocks:
        through = within = 0
        for one in block:
            if copied and one.plain:
                one.spans = ((at + through, one.size),)
            through += one.size
            within += one.packed
            one.through, one.within = through, within
            one.block = block[0].n if len(block) > 1 else None
        at += block[0].packed
    for one in listing.files:
        if one.offset is not None:
            header = 30 + len((one.named or one.path).encode("utf-8", "surrogateescape"))
            one.ends = sum(files.sizes[: one.volume]) + one.offset + header + one.packed
    _in_rar(files, listing)


def _copied(files: Files, packed: list[int], listing: Listing) -> bool:
    """Whether it's a 7z with files packed by nothing, whose places are to be told by its blocks'
    sizes (``packed``)."""
    if not any(one.method == "Copy" for one in listing.files) or files.tail:
        return False
    with files.reading() as read:
        return stored.seven(read, packed)


def _in_rar(files: Files, listing: Listing) -> None:
    """Where a RAR's files are, packed, as its headers say (its list doesn't)."""
    if files.missing is not None:
        return
    ends = list(itertools.accumulate(files.sizes))
    with files.reading() as read:
        begins = [end - size for end, size in zip(ends, files.sizes, strict=True)]
        found = stored.rar(read, list(zip(begins, ends, strict=True)), MOST_LISTED)
    if len(found) < len(listing.files) or any(
        one.size != its.size for one, its in zip(listing.files, found, strict=False)
    ):
        return  # (not as 7-Zip has them: left to it)
    for one, its in zip(listing.files, found, strict=False):
        one.ends = sum(its.spans[-1])
        if its.plain and one.plain and sum(size for _, size in its.spans) == one.size:
            one.spans = its.spans


# --- a file of it, read ---------------------------------------------------------------------------


class Source(Protocol):
    """A file, wherever its bytes come from: read from any place in it. ``quick``: a jump in it
    takes no time to speak of."""

    @property
    def size(self) -> int: ...
    @property
    def quick(self) -> bool: ...

    def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        """Its bytes from ``start`` up to ``stop``: fewer, where there are no more."""
        ...


@dataclass(frozen=True)
class Stored:
    """A file that's a part of its archive's own (``spans``, in its volumes as if one)."""

    files: Files
    spans: stored.Spans
    size: int
    quick = True

    async def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        begins = 0
        for at, size in self.spans:
            ends = begins + size
            while begins <= start < min(stop, ends):
                piece = await asyncio.to_thread(
                    self.files.read, at + start - begins, min(PIECE, min(stop, ends) - start)
                )
                if not piece:
                    return  # (not there yet, or not anymore)
                start += len(piece)
                yield piece
            begins = ends


Key = tuple[str, int, bool]  # a file of an archive (its own, its number), read at what priority


@dataclass(frozen=True)
class Inflated:
    """A file that a zip deflated."""

    by: Unpacking
    files: Files
    one: Inner
    idle: bool
    quick = True

    @property
    def size(self) -> int:
        return self.one.size

    async def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        inflater, whole = await self.by.inflater(self.files, self.one, self.idle), not start
        inflater.readers += 1
        try:
            while inflater.far + _STEP < start:  # (a step at a time: what reads it may go away)
                if not await inflater.piece(inflater.far + _STEP, 1):
                    return
            while start < stop and (piece := await inflater.piece(start, min(PIECE, stop - start))):
                start += len(piece)
                yield piece
        finally:
            inflater.readers -= 1
            if whole and start == self.size and not inflater.readers:  # (nothing's left to read)
                inflater.close()
            self.by.tidy(inflater.key)


@dataclass(frozen=True)
class Flowing:
    """A file that 7-Zip unpacks, from its start: each read goes on from where one before it
    ended, if it can, else from the start again."""

    by: Unpacking
    files: Files
    one: Inner
    password: str | None
    idle: bool
    quick = False

    @property
    def size(self) -> int:
        return self.one.size

    async def read(self, start: int, stop: int) -> AsyncGenerator[bytes]:
        key = str(self.files.opens), self.one.n, self.idle
        flow = self.by.nearest(key, start)
        if not flow:
            flow = await self.by.flow(self.files, [self.one], self.password, self.idle, key)
        flow.busy = True
        try:
            if await flow.to(start):
                while start < stop and (piece := await flow.piece(stop - start)):
                    start += len(piece)
                    yield piece
        finally:
            self.by.done(flow)


# --- what unpacks ---------------------------------------------------------------------------------


class Inflater:
    """What inflates a zip's file, in a jail of its own (``inflate``), asked for a piece at a time:
    it goes on from the nearest place it kept."""

    def __init__(self, key: Key, proc: asyncio.subprocess.Process) -> None:
        self.key, self.proc = key, proc
        self.far = 0  # the furthest it's been
        self.open = True
        self.readers = 0
        self._turn = asyncio.Lock()
        self._used = time.monotonic()

    async def piece(self, start: int, size: int) -> bytes:
        """``size`` bytes from ``start``; fewer, or none, where it ends. (What asks for it going
        away, it comes all the same: it's what comes first on its output.)"""
        return await asyncio.shield(self._piece(start, size))

    async def _piece(self, start: int, size: int) -> bytes:
        async with self._turn:
            self._used = time.monotonic()
            assert self.proc.stdin and self.proc.stdout
            try:
                self.proc.stdin.write(f"{start} {size}\n".encode())
                piece = await self.proc.stdout.readexactly(size)
            except asyncio.IncompleteReadError as exc:
                self.open = False
                _ended_well(await self.proc.wait())
                piece = exc.partial  # (it's damaged, or not all there)
            self.far = max(self.far, start + len(piece))
            return piece

    @property
    def unused(self) -> float:
        """For how long nothing has read it (s)."""
        busy = self.readers or self._turn.locked()  # (a piece comes, its reader gone or not)
        return 0.0 if busy else time.monotonic() - self._used

    def close(self) -> None:
        self.open = False
        _kill(self.proc)


class Flow:
    """What 7-Zip unpacks, as it comes: read, or passed over. (Its pipe is read in the loop: a few
    waited for in threads, till 7-Zip gets that far, would hold up all else dl-ui does in them.)"""

    def __init__(
        self, key: Key | None, proc: asyncio.subprocess.Process, pipe: int, size: int
    ) -> None:
        self.key, self.proc, self.size = key, proc, size
        self.at = 0  # how far it is
        self.busy = False
        self._used = time.monotonic()
        self._pipe: int | None = pipe
        self._waits: asyncio.Future[None] | None = None
        os.set_blocking(pipe, False)

    async def to(self, start: int) -> bool:
        """What's before ``start`` passed over, in the kernel: whether it's there."""
        nowhere = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
        try:
            while self.at < start:
                size = min(PIECE, start - self.at)
                if not (passed := await self._when(os.splice, nowhere, size)):
                    return False
                self.at += passed
        finally:
            os.close(nowhere)
        return True

    async def piece(self, most: int) -> bytes:
        """What comes next: ``most`` bytes, at most; none at its end."""
        got = await self._when(os.read, min(most, PIECE))
        self.at += len(got)
        if not got and self.at < self.size:
            _ended_well(await self.proc.wait())
        return got

    async def _when(self, how: Callable[..., Any], *given: int) -> Any:
        """What ``how`` makes of its pipe, once there's something in it, or it's at its end. An
        OSError if it was stopped meanwhile."""
        loop = asyncio.get_running_loop()
        await asyncio.sleep(0)  # (all else has its turn, however fast it comes)
        while self._pipe is not None:
            try:
                return how(self._pipe, *given)
            except BlockingIOError:
                self._waits = loop.create_future()
                loop.add_reader(self._pipe, _wake, self._waits)
                try:
                    await self._waits
                finally:
                    if self._pipe is not None:
                        loop.remove_reader(self._pipe)
        raise OSError("unpacking was stopped")

    def done(self) -> None:
        """Not read for now."""
        self.busy, self._used = False, time.monotonic()
        if self.at >= self.size:
            self.close()

    @property
    def open(self) -> bool:
        return self._pipe is not None

    @property
    def unused(self) -> float:
        return 0.0 if self.busy else time.monotonic() - self._used

    def close(self) -> None:
        _kill(self.proc)
        if self._pipe is None:
            return
        asyncio.get_running_loop().remove_reader(self._pipe)
        os.close(self._pipe)
        self._pipe = None
        if self._waits:
            _wake(self._waits)


def _ended_well(code: int) -> None:
    """What ended before all of a file came: at what's damaged of it, or an OSError, if it was
    stopped, or had no memory left."""
    if code < 0 or code == _NO_MEMORY:
        raise OSError("unpacking was stopped")


def _wake(waiting: asyncio.Future[None]) -> None:
    if not waiting.done():
        waiting.set_result(None)


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    sandbox.close_pipes(proc)


class Unpacking:
    """All that lists and unpacks archives now. What unpacks a file is kept a while, for what's
    read of it next (``KEPT``), and all of them together have so much memory (``_MEMORY``): one
    there's none left for waits till others end, those nothing reads first."""

    def __init__(self) -> None:
        self.taken = 0  # bytes of memory, by those running
        self.kept: list[Inflater | Flow] = []
        # (each with the memory it may have)
        self._running: dict[asyncio.subprocess.Process, int] = {}
        self._ending: set[asyncio.Task[None]] = set()
        self._waiting: list[asyncio.Future[None]] = []

    # --- asked of an archive ----------------------------------------------------------------------

    async def listed(self, files: Files, password: str | None = None) -> Listing:
        """What's in an archive. Raises Locked if its list is locked (and ``password`` isn't its),
        and Unreadable if it isn't one 7-Zip reads."""
        with contextlib.ExitStack() as stack:
            if files.tail:  # (a file in memory: its start and its end, the rest of it empty)
                fd = await asyncio.to_thread(_ends_alone, files, files.tail)
                stack.callback(os.close, fd)
                named = sandbox.Held(fd)
            else:
                named = stack.enter_context(files.named())
            argv = ["l", "-slt", "-ba", "-sccUTF-8", "--", named]
            proc = await self._seven(argv, files, password, "an archive's list", _LISTS)
        listing = await _list_read(proc)
        await asyncio.to_thread(_measured, files, listing)
        return listing

    async def listed_alone(self, image: int) -> Listing:
        """What's in an archive that dl-ui has parts of alone, in a file in memory (``image``):
        its start, and what its list is in, each where it is in the archive, the rest of it empty
        (one not downloaded: ``queue.inside``). As ``listed`` (raising as it does), of nothing on
        the disk; and nothing more is read of it."""
        argv = ["l", "-slt", "-ba", "-sccUTF-8", "--", sandbox.Held(image)]
        return await _list_read(await self._seven(argv, _ALONE, None, "an archive's list", _LISTS))

    async def opens(self, files: Files, some: Iterable[Inner], password: str) -> bool:
        """Whether ``password`` is that of an archive's files (its list isn't locked): the one of
        ``some`` that takes the least to unpack, tried. One it takes long to tell of is taken for
        it: a wrong one shows at once, mostly."""
        locked = [one for one in some if one.locked and one.size]
        if not locked:
            return True
        least = min(locked, key=lambda one: one.through)
        with _names([least]) as names, files.named() as named:
            argv = ["t", "-bso0", "-bsp0", *names, "--", named]
            proc = await self._seven(argv, files, password, "an archive's password", least.needs)
        assert proc.stdout and proc.stderr
        try:
            async with asyncio.timeout(_TRYING):
                said = await _start_of(proc.stderr)
                return await proc.wait() == 0 or b"password" not in said.lower()
        except TimeoutError:
            return True
        finally:
            _kill(proc)

    async def source(
        self, files: Files, one: Inner, password: str | None = None, idle: bool = False
    ) -> Source:
        """How a file of an archive is best read. ``idle``: at the lowest priority (a picture
        made of it, say, rather than what someone waits for)."""
        if one.jumps:
            spans = one.spans or await asyncio.to_thread(_in_zip, files, one)
            if spans:
                one.spans = spans
                if one.plain:
                    return Stored(files, spans, one.size)
                return Inflated(self, files, one, idle)
        return Flowing(self, files, one, password, idle)

    # --- what unpacks a file ----------------------------------------------------------------------

    async def flow(
        self,
        files: Files,
        some: list[Inner],
        password: str | None,
        idle: bool = False,
        key: Key | None = None,
    ) -> Flow:
        """A file from its start on (kept as ``key`` says, for what reads it next), or ``some``,
        one right after another, in the order their archive has them."""
        ours, theirs = os.pipe()
        try:
            with contextlib.suppress(OSError):  # (a bigger pipe: fewer, longer turns)
                fcntl.fcntl(ours, fcntl.F_SETPIPE_SZ, PIECE)
            needs, what = max(one.needs for one in some), "an archive's file"
            with _names(some) as names, files.named() as named:
                argv = ["e", "-so", "-bse0", "-bsp0", *names, "--", named]
                proc = await self._seven(argv, files, password, what, needs, idle, stdout=theirs)
        except BaseException:
            os.close(ours)
            raise
        finally:
            os.close(theirs)
        flow = Flow(key, proc, ours, sum(one.size for one in some))
        self.kept.append(flow)
        return flow

    def nearest(self, key: Key, start: int) -> Flow | None:
        """Of a file's flows that nothing reads now, the one that's the furthest on, but not past
        ``start``."""
        behind = [
            flow
            for flow in self.kept
            if isinstance(flow, Flow) and flow.key == key and flow.open and not flow.busy
        ]
        return max((f for f in behind if f.at <= start), key=lambda flow: flow.at, default=None)

    async def inflater(self, files: Files, one: Inner, idle: bool) -> Inflater:
        key = str(files.opens), one.n, idle
        for kept in self.kept:
            if isinstance(kept, Inflater) and kept.key == key and kept.open:
                return kept
        assert one.spans
        ((at, packed),) = one.spans
        about = {"at": at, "packed": packed, "size": one.size, "sizes": files.sizes}
        proc = await self._start(
            [sys.executable, "-I", "-S", str(_INFLATE)],
            files,
            "a zip's file, inflated",
            _LEAST,
            idle,
            stderr=asyncio.subprocess.DEVNULL,
            limit=2 * PIECE,
        )
        assert proc.stdin
        proc.stdin.write(json.dumps(about | {"files": [str(p) for p in files.paths]}).encode())
        proc.stdin.write(b"\n")
        self.kept.append(inflater := Inflater(key, proc))
        return inflater

    def done(self, flow: Flow) -> None:
        """A flow isn't read for now: others may have its room."""
        flow.done()
        self.tidy(flow.key)

    def tidy(self, key: Key | None = None) -> None:
        """What nothing has read for a while stopped; and of a file's (``key``), all but the last
        few used. (What waits for room looks again: one more may be unused.)"""
        for one in self.kept:
            if one.unused > KEPT:
                one.close()
        if key:
            its = [one for one in self.kept if one.key == key and one.open]
            its.sort(key=lambda one: one.unused)
            for one in its[_MOST_KEPT:]:
                if one.unused:
                    one.close()
        # (those stopped, till they've ended: their memory's on its way back)
        self.kept = [one for one in self.kept if one.open or one.proc in self._running]
        for waiting in self._waiting:
            _wake(waiting)

    def close(self, files: Files, one: Inner | None = None) -> None:
        """What unpacks an archive's files stopped (it isn't as it was, say); or what unpacks one
        of them at the lowest priority (what it was for is made)."""
        for kept in self.kept:
            if kept.key and kept.key[0] == str(files.opens):
                its = one and kept.key[1:] == (one.n, True) and kept.unused
                if one is None or its:
                    kept.close()

    async def stop(self) -> None:
        for one in self.kept:
            one.close()
        for proc in self._running:
            _kill(proc)
        await asyncio.gather(*self._ending, return_exceptions=True)

    # --- their processes --------------------------------------------------------------------------

    async def _seven(
        self,
        args: list[str],
        files: Files | _Alone,
        password: str | None,
        what: str,
        needs: int,
        idle: bool = False,
        stdout: int = asyncio.subprocess.PIPE,
    ) -> asyncio.subprocess.Process:
        """7-Zip, given a password on its input. In one thread, or it takes gigabytes to unpack
        what needs a few megabytes; its names are names (no "*" in them)."""
        if not (found := shutil.which(BINARY)):
            raise Unreadable("Cannot open archives: 7-Zip is not installed")
        argv = [found, args[0], "-mmt1", "-spd", "-scsUTF-16LE", *args[1:]]
        proc = await self._start(argv, files, what, needs, idle, stdout=stdout)
        assert proc.stdin
        with contextlib.suppress(OSError):
            proc.stdin.write(f"{password or ''}\n".encode())
            proc.stdin.close()
        return proc

    async def _start(
        self,
        argv: list[str],
        files: Files | _Alone,
        what: str,
        needs: int,
        idle: bool,
        *,
        stdout: int = asyncio.subprocess.PIPE,
        stderr: int = asyncio.subprocess.PIPE,
        **kwargs: Any,
    ) -> asyncio.subprocess.Process:
        """A process in its jail, once there's the memory it needs: so much, and no more."""
        env = scrubbed_env(dict(os.environ)) | {"TZ": "UTC", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        await self._room(needs)
        self.taken += needs
        try:
            proc = await sandbox.spawn(
                argv,
                files.jail(what, idle),
                env=env,
                memory=needs,
                stdin=asyncio.subprocess.PIPE,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,  # (no terminal: it asks for a password on its input)
                **kwargs,
            )
        except BaseException:
            self._left(needs)
            raise
        self._running[proc] = needs
        ending = asyncio.create_task(self._ended(proc))
        self._ending.add(ending)
        ending.add_done_callback(self._ending.discard)
        return proc

    async def _ended(self, proc: asyncio.subprocess.Process) -> None:
        try:
            await proc.wait()
        finally:
            self._left(self._running.pop(proc))

    def _left(self, needs: int) -> None:
        self.taken -= needs
        for waiting in self._waiting:
            _wake(waiting)

    async def _room(self, needs: int) -> None:
        """There being that much memory left: those that nothing reads stopped, the longest
        unused first, then others waited for. A TimeoutError if they take too long."""
        if needs > _MEMORY:
            raise Unreadable("Unpacking needs more memory than dl-ui allows")
        async with asyncio.timeout(_WAITS):
            while (short := self.taken + needs - _MEMORY) > 0:
                for one in self.kept:
                    short -= 0 if one.open else self._running.get(one.proc, 0)  # (on its way)
                for one in sorted(self.kept, key=lambda one: one.unused, reverse=True):
                    if short > 0 and one.unused and one.open:
                        short -= self._running.get(one.proc, 0)
                        one.close()
                waiting = asyncio.get_running_loop().create_future()
                self._waiting.append(waiting)
                try:
                    await waiting
                finally:
                    self._waiting.remove(waiting)


async def _list_read(proc: asyncio.subprocess.Process) -> Listing:
    """What 7-Zip lists (``l -slt``), as it comes. Raises as ``Unpacking.listed`` does."""
    assert proc.stdout and proc.stderr
    reading, errors = _Reading(), asyncio.ensure_future(_start_of(proc.stderr))
    try:
        async with asyncio.timeout(_LISTING):
            while not reading.full and (piece := await proc.stdout.read(PIECE)):
                await asyncio.to_thread(reading.feed, piece)
            if reading.full:
                _kill(proc)
            code, said = await proc.wait(), await errors
    except TimeoutError:
        raise Unreadable("Listing this archive takes too long") from None
    finally:
        errors.cancel()
        _kill(proc)
    listing = reading.end()
    if not listing.files:
        if b"password" in reading.start + said:
            raise Locked
        if code:
            raise Unreadable("Cannot open this archive")
    listing.cut = bool(code) and not listing.more
    return listing


async def _start_of(said: asyncio.StreamReader) -> bytes:
    """The start of what a process says, all of it read (or it would wait)."""
    start = b""
    while piece := await said.read(1 << 16):
        start = (start + piece)[: 1 << 16]
    return start


# Bytes that aren't UTF-8, from what Python has them as to what 7-Zip does (0x80: U+EF80); and those
# characters themselves, each to its own bytes
_AS_BYTES = {0xDC00 + byte: chr(0xEF00 + byte) for byte in range(0x80, 0x100)} | {
    own: "".join(chr(0xEF00 + byte) for byte in chr(own).encode()) for own in range(0xEF80, 0xF000)
}


@contextlib.contextmanager
def _names(some: Iterable[Inner]) -> Iterator[list[sandbox.Held | str]]:
    """How 7-Zip's asked for files by their names, while in the block: in a file in memory, of
    thousands, maybe, and none for other processes to see. (In quotes: it leaves out the spaces
    around one, else. In UTF-16, the one way that a byte that isn't UTF-8 can be said.) One with
    a "\\r" in it (a Mac's "Icon\\r") would be two there, another file's, say: it's asked for by
    itself."""
    apart = []
    with os.fdopen(os.memfd_create("dl-ui-names", os.MFD_CLOEXEC), "wb") as file:
        for one in some:
            name = one.named or one.path
            if "\r" in name:
                apart.append(f"-i!{name}")
            else:
                file.write(f'"{name.translate(_AS_BYTES)}"\n'.encode("utf-16-le"))
        file.flush()
        yield [sandbox.Held(file.fileno(), "-i@"), *apart]


def _ends_alone(files: Files, tail: Tail) -> int:
    fd = os.memfd_create("dl-ui-archive", os.MFD_CLOEXEC)
    try:
        os.ftruncate(fd, tail.total)
        os.pwrite(fd, files.read(0, 1 << 16), 0)
        os.pwrite(fd, safefs.read(tail.path, tail.cache, _MOST_SAID) or b"", tail.start)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _in_zip(files: Files, one: Inner) -> stored.Spans | None:
    """Where a zip's file is, packed: after a header of its own."""
    assert one.offset is not None
    at = sum(files.sizes[: one.volume]) + one.offset
    head = files.read(at, 30)
    if len(head) < 30 or not head.startswith(b"PK\x03\x04"):
        return None
    named, more = struct.unpack("<HH", head[26:30])
    return ((at + 30 + named + more, one.packed),)
