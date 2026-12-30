"""Archives' lists of their files, read from the parts of them that are fetched, for an archive
that isn't downloaded (``queue.inside``): a zip's, its central directory at its end; a RAR 5's, its
files' headers, those at its start and the copies of them that its quick open block keeps at its end
(each volume's, of one in several). A 7z's list is packed: 7-Zip reads that (``unpack``).

An archive says what it likes: each length it gives is checked against what's there, nothing is
read past what was fetched, and so many files are listed, at most (``unpack.MOST_LISTED``).
"""

from __future__ import annotations

import stat
import struct
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from dlui.media.unpack import MOST_LISTED, Inner, Listing

_LONGEST = 4096  # characters of a file's path: one with more isn't listed (as 7-Zip's lists)
_FILETIME = 11_644_473_600  # s from 1601 (Windows' times) to 1970

# --- a zip's ----------------------------------------------------------------------------------

_ZIP_METHODS = {0: "Store", 8: "Deflate", 9: "Deflate64", 12: "BZip2", 14: "LZMA", 93: "Zstd",
                95: "XZ", 98: "PPMd", 99: "AES"}  # fmt: skip


class Damaged(ValueError):
    """It isn't what its format has there."""


def zip_list(data: bytes, start: int, total: int) -> Listing:
    """A zip's list of files: ``data``, its bytes from ``start`` up to its end (of ``total``
    bytes), has it and what ends it (``ends.then``: from where). Of one in volumes (".z01" to
    ".zip"), its last one's. Raises Damaged if they aren't there."""
    end = data.rfind(b"PK\x05\x06", 0, max(0, len(data) - 18))  # (22 bytes at least, from it)
    while end >= 0 and end + 22 + int.from_bytes(data[end + 20 : end + 22], "little") != len(data):
        end = data.rfind(b"PK\x05\x06", 0, end)  # (in its comment: not where the file ends)
    if end < 0 or start + len(data) != total:
        raise Damaged("no end of central directory record")
    count = int.from_bytes(data[end + 10 : end + 12], "little")
    size = int.from_bytes(data[end + 12 : end + 16], "little")
    before = end
    if end >= 76 and data[end - 20 : end - 16] == b"PK\x06\x07":  # a Zip64's: its record says
        record = end - 76
        if data[record : record + 4] != b"PK\x06\x06":
            raise Damaged("no Zip64 end of central directory record")
        count, size = struct.unpack_from("<QQ", data, record + 32)
        before = record
    if size > before:
        raise Damaged("incomplete central directory")
    listing = Listing([])
    at, read = before - size, 0
    while at + 46 <= before and data[at : at + 4] == b"PK\x01\x02":
        one, at = _zip_file(data, at, len(listing.files))
        if at > before:
            break
        read += 1
        if one is None:
            continue
        if len(listing.files) == MOST_LISTED:
            listing.more = True
            break
        listing.files.append(one)
    listing.cut = not listing.more and read < count  # (damaged on the way)
    return listing


def _zip_file(data: bytes, at: int, n: int) -> tuple[Inner | None, int]:
    """The file whose entry in a zip's list is at ``at``, and where the next one is."""
    (made, flags, method, time, date, crc, packed, size, named, extra, said, disk, external,
     offset) = struct.unpack_from("<4xHxxHHHHIIIHHHHxxII", data, at)  # fmt: skip
    name = data[at + 46 : at + 46 + named]
    extras = data[at + 46 + named : at + 46 + named + extra]
    after = at + 46 + named + extra + said
    modified = _dos_time(date, time)
    locked = bool(flags & 1)
    for kind, body in _extras(extras):
        if kind == 0x0001:  # Zip64: those that didn't fit, in this order
            values = iter(struct.unpack_from(f"<{len(body) // 8}Q", body))
            size = next(values, size) if size == 0xFFFFFFFF else size
            packed = next(values, packed) if packed == 0xFFFFFFFF else packed
            offset = next(values, offset) if offset == 0xFFFFFFFF else offset
        elif kind == 0x7075 and len(body) > 5 and body[0] == 1:  # its name, in UTF-8
            if int.from_bytes(body[1:5], "little") == zlib.crc32(name):
                name, flags = body[5:], flags | 0x800
        elif kind == 0x5455 and len(body) >= 5 and body[0] & 1:  # when, in Unix time
            modified = _unix_time(int.from_bytes(body[1:5], "little"))
        elif kind == 0x000A and len(body) >= 32 and body[4:8] == b"\x01\x00\x18\x00":  # NTFS's
            modified = _windows_time(int.from_bytes(body[8:16], "little")) or modified
        elif kind == 0x9901:
            locked = True
    path = _legible(name, utf8=bool(flags & 0x800))
    if not path or len(path) > _LONGEST:
        return None, after
    mode = external >> 16 if made >> 8 == 3 else 0  # (made on Unix: its mode, as it was)
    folder = path.endswith(("/", "\\")) or stat.S_ISDIR(mode) or bool(not mode and external & 0x10)
    one = Inner(
        path=path.rstrip("/\\") if folder else path,
        size=0 if folder else size,
        packed=packed,
        modified=modified,
        crc=None if folder else crc,
        method=_ZIP_METHODS.get(method, str(method)),
        locked=locked,
        folder=folder,
        link=stat.S_ISLNK(mode),
        same=None,
        volume=disk,
        offset=offset,
        n=n,
    )
    return one, after


def _extras(data: bytes) -> Iterator[tuple[int, bytes]]:
    """A zip's extra fields: each one's kind, and what it says."""
    at = 0
    while at + 4 <= len(data):
        kind, size = struct.unpack_from("<HH", data, at)
        if at + 4 + size > len(data):
            return
        yield kind, data[at + 4 : at + 4 + size]
        at += 4 + size


def _legible(name: bytes, utf8: bool = False) -> str:
    """A file's path: in UTF-8, where it says so or is; else, each name on the way to it, as zips
    say (code page 437), as 7-Zip's paths are read (``unpack._legible``)."""
    if utf8:
        return name.decode("utf-8", "replace")
    return "/".join(_said(part) for part in name.split(b"/"))


def _said(name: bytes) -> str:
    try:
        return name.decode()
    except UnicodeDecodeError:
        return name.decode("cp437")


def _dos_time(date: int, time: int) -> str | None:
    """A zip's date and time (DOS's: its machine's clock), as 7-Zip says them (as UTC)."""
    day = (1980 + (date >> 9), date >> 5 & 15, date & 31)
    try:
        when = datetime(*day, time >> 11, time >> 5 & 63, (time & 31) * 2, tzinfo=UTC)
    except ValueError:
        return None
    return when.isoformat(timespec="seconds")


def _unix_time(seconds: int) -> str | None:
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return None


def _windows_time(ticks: int) -> str | None:
    """Windows' time (100 ns ticks from 1601)."""
    return _unix_time(ticks // 10_000_000 - _FILETIME) if ticks else None


# --- a RAR 5's ----------------------------------------------------------------------------------

RAR5 = b"Rar!\x1a\x07\x01\x00"
RAR4 = b"Rar!\x1a\x07\x00"
_MOST_HEADERS = 4 * MOST_LISTED  # read in a volume, at most (those of what's kept beside files too)
_RAR_FOLDER, _RAR_TIME, _RAR_CRC = 0x01, 0x02, 0x04  # a file header's own flags
_BEFORE, _AFTER = 0x08, 0x10  # (its data goes on from the volume before; in the one after)


class Locked(Exception):
    """Its headers are encrypted: its list has a password."""


@dataclass(frozen=True)
class Volume:
    """What's fetched of a RAR 5 (or of one of its volumes), a file of ``size`` bytes: its start
    (``head``); other parts of it (``pieces``: where each begins, and its bytes), its end and its
    quick open block among them; and where that block begins (``quick``), as its locator says."""

    head: bytes
    size: int
    pieces: tuple[tuple[int, bytes], ...] = ()
    quick: int | None = None


@dataclass
class _Header:
    kind: int
    flags: int
    length: int  # its own bytes
    data: int  # and those after it, of what it keeps (a file's, packed)
    body: bytes  # from its type on, its extra area too
    fields: int  # where its kind's own begin, in body
    extra: int  # how big its extra area is (at the end of body)


@dataclass
class _Found:
    """What's found in a volume: its files' headers in their order, whether that's all of them,
    and whether another volume comes after it (as its end says)."""

    files: list[_Header]
    whole: bool
    more: bool


def rar_list(volumes: list[Volume]) -> tuple[Listing, bool]:
    """A RAR 5's list of files, from what's fetched of each of its volumes, in their order; and
    whether a volume after the last one is missing (its end says another comes). ``cut``: some
    of its files may not be listed (their headers are between those fetched). Raises Locked if
    its headers are encrypted, Damaged if a volume isn't a RAR 5's."""
    listing = Listing([])
    going_on: Inner | None = None  # (the last file, which goes on in the next volume)
    more = False
    for volume in volumes:
        found = _volume(volume)
        listing.cut = listing.cut or not found.whole
        for header in found.files:
            one = _rar_file(header, len(listing.files))
            if one is None:
                continue
            if header.flags & _BEFORE and going_on and going_on.path == one.path:
                going_on.packed += header.data
            elif len(listing.files) == MOST_LISTED:
                listing.more = True
                return listing, False
            else:
                listing.files.append(one)
            going_on = listing.files[-1] if header.flags & _AFTER else None
        more = found.more
    return listing, more


class _Pieces:
    """What's fetched of a volume: its bytes where they are, as many pieces."""

    def __init__(self, volume: Volume) -> None:
        self.pieces: list[tuple[int, bytes]] = []
        for at, data in sorted([(0, volume.head), *volume.pieces]):  # (one after another: as one)
            last, had = self.pieces[-1] if self.pieces else (0, b"")
            if self.pieces and at <= last + len(had):
                self.pieces[-1] = (last, had + data[last + len(had) - at :])
            elif data:
                self.pieces.append((at, data))

    def add(self, at: int, data: bytes) -> None:
        self.pieces.append((at, data))

    def read(self, at: int, size: int) -> bytes | None:
        """So many bytes from ``at``, from a piece that has them all, else the most there are of
        them in one (None: none has ``at``)."""
        found = None
        for start, data in self.pieces:
            if start <= at < start + len(data):
                some = data[at - start : at - start + size]
                if len(some) == size:
                    return some
                found = some if found is None or len(some) > len(found) else found
        return found


def _header(pieces: _Pieces, at: int) -> _Header | None:
    """The header at ``at``, if it's all there and its CRC is right."""
    start = pieces.read(at, 14)
    if not start or len(start) < 5:
        return None
    try:
        size, inner = _vint(start, 4)
    except IndexError:
        return None
    if not 0 < size <= 2 << 20:  # (2 MB: RAR 5's most)
        return None
    head = pieces.read(at, inner + size)
    if head is None or len(head) < inner + size:
        return None
    if zlib.crc32(head[4:]) != int.from_bytes(head[:4], "little"):
        return None
    body = head[inner:]
    try:
        kind, field = _vint(body, 0)
        flags, field = _vint(body, field)
        extra = data = 0
        if flags & 0x01:
            extra, field = _vint(body, field)
        if flags & 0x02:
            data, field = _vint(body, field)
    except IndexError:
        return None
    if extra > len(body) - field:
        return None
    return _Header(kind, flags, inner + size, data, body, field, extra)


def _volume(volume: Volume) -> _Found:
    """The files' headers in a volume: from its main header on, each after the one before; where
    one isn't there (its start had those before it, its quick open block didn't copy it), from the
    next one its quick open block has, if any."""
    pieces = _Pieces(volume)
    if (volume.head[:8] if len(volume.head) >= 8 else b"") != RAR5:
        raise Damaged("not a RAR 5 archive")
    main = _header(pieces, 8)
    if main is None or main.kind not in (1, 4):
        raise Damaged("no RAR 5 main header")
    if main.kind == 4:
        raise Locked
    copies = _copies(pieces, volume.quick) if volume.quick is not None else []
    for at, data in copies:
        pieces.add(at, data)
    later = sorted(at for at, _ in copies)
    files: list[_Header] = []
    at, whole, more, past = 8 + main.length, True, False, False
    for _ in range(_MOST_HEADERS):
        header = _header(pieces, at) if at < (volume.size or at + 1) else None
        if header is None:
            if past or (volume.size and at >= volume.size) or not later or at >= later[-1]:
                whole = whole and (past or (bool(volume.size) and at >= volume.size))
                break
            whole = False  # (what's between isn't known)
            at = next(spot for spot in later if spot > at)
            continue
        if header.kind == 4:
            raise Locked
        if header.kind == 5:  # its end
            try:
                more = bool(_vint(header.body, header.fields)[0] & 1)
            except IndexError:
                more = False
            break
        if header.kind == 2 and not past:
            files.append(header)
        elif header.kind == 3 and _service(header) in (b"QO", b"RR"):
            past = True  # (what's kept beside its files, at its end: they're all before it)
        at += header.length + header.data
    else:
        whole = False
    return _Found(files, whole, more)


def _copies(pieces: _Pieces, at: int) -> list[tuple[int, bytes]]:
    """The copies of headers that the quick open block at ``at`` keeps: where each is in the
    volume, and its bytes."""
    block = _header(pieces, at)
    if block is None or block.kind != 3 or _service(block) != b"QO":
        return []
    data = pieces.read(at + block.length, block.data)
    if data is None or len(data) < block.data:
        return []
    found: list[tuple[int, bytes]] = []
    spot = 0
    while spot + 5 < len(data) and len(found) < _MOST_HEADERS:
        try:
            size, inner = _vint(data, spot + 4)
            record = data[spot + 4 : inner + size]
            if not size or len(record) < inner + size - spot - 4:
                break
            if zlib.crc32(record) != int.from_bytes(data[spot : spot + 4], "little"):
                break
            _, field = _vint(data, inner)  # (its flags: none yet)
            offset, field = _vint(data, field)
            length, field = _vint(data, field)
        except IndexError:
            break
        if field + length > inner + size or offset > at:
            break
        found.append((at - offset, data[field : field + length]))
        spot = inner + size
    return found


def _service(header: _Header) -> bytes:
    """A service header's name ("QO", its quick open block's; "RR", its recovery record's)."""
    try:
        at = header.fields
        has, at = _vint(header.body, at)
        at = _vint(header.body, _vint(header.body, at)[1])[1]  # (its size, its attributes)
        at += 4 * bool(has & _RAR_TIME) + 4 * bool(has & _RAR_CRC)
        at = _vint(header.body, _vint(header.body, at)[1])[1]  # (how it's packed, on which OS)
        length, at = _vint(header.body, at)
    except IndexError:
        return b""
    return header.body[at : at + length]


def _rar_file(header: _Header, n: int) -> Inner | None:
    """A file, as its header says."""
    body = header.body
    try:
        at = header.fields
        has, at = _vint(body, at)
        size, at = _vint(body, at)
        _, at = _vint(body, at)  # (its attributes)
        modified = None
        if has & _RAR_TIME:
            modified = _unix_time(int.from_bytes(body[at : at + 4], "little"))
            at += 4
        crc = None
        if has & _RAR_CRC:
            crc = int.from_bytes(body[at : at + 4], "little")
            at += 4
        how, at = _vint(body, at)
        _, at = _vint(body, at)  # (on which OS it was)
        length, at = _vint(body, at)
    except IndexError:
        return None
    name = body[at : at + length]
    extra = body[len(body) - header.extra :] if header.extra else b""
    locked, link, same = False, False, None
    for kind, record in _records(extra):
        try:
            if kind == 1:  # it's encrypted
                locked = True
            elif kind == 3:  # its times
                said, inner = _vint(record, 0)
                if said & 2:  # (when it changed: Unix's, or Windows')
                    unix = said & 1
                    ticks = int.from_bytes(record[inner : inner + (4 if unix else 8)], "little")
                    modified = (_unix_time(ticks) if unix else _windows_time(ticks)) or modified
            elif kind == 5:  # it's a link (1 to 3), or the same as another (4, 5)
                what, inner = _vint(record, 0)
                _, inner = _vint(record, inner)
                named, inner = _vint(record, inner)
                if what in (4, 5):
                    same = record[inner : inner + named].decode("utf-8", "replace") or None
                link = what in (1, 2, 3)
        except IndexError:
            continue
    path = name.decode("utf-8", "replace")
    if not path or len(path) > _LONGEST or len(name) < length:
        return None
    folder = bool(has & _RAR_FOLDER)
    return Inner(
        path=path,
        size=0 if folder else size,
        packed=header.data,
        modified=modified,
        crc=crc,
        method=f"m{how >> 7 & 7}",
        locked=locked,
        folder=folder,
        link=link,
        same=same,
        volume=0,
        offset=None,
        n=n,
    )


def _records(extra: bytes) -> Iterator[tuple[int, bytes]]:
    """A RAR 5 header's extra area: each record's kind, and what it says."""
    at = 0
    while at < len(extra):
        try:
            length, inner = _vint(extra, at)
            kind, field = _vint(extra, inner)
        except IndexError:
            return
        if not length or inner + length > len(extra):
            return
        yield kind, extra[field : inner + length]
        at = inner + length


def _vint(data: bytes, at: int) -> tuple[int, int]:
    """A RAR 5 number at ``at`` (7 bits a byte, the lowest first, each but the last with its top
    bit set), and where what follows it begins. Raises IndexError if it isn't all there."""
    value = 0
    for n in range(10):
        byte = data[at + n]
        value |= (byte & 0x7F) << 7 * n
        if not byte & 0x80:
            return value, at + n + 1
    raise IndexError("a RAR number too long")
