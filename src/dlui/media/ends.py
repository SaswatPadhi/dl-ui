"""What of a file's end a reader needs before the rest, so that the file opens as it downloads:
a video's index (an MP4's, a Matroska's cues), what an Ogg or FLAC file's player reads at its
end first (how long it is), an archive's list of its files (a zip's, a 7z's, a RAR's copy of it
for opening quickly).

A download writes its file from its start; such a file's end is fetched beside it, once, and
kept apart from it (``queue.ends``), each byte where it is in the file. How the file starts says
where that end begins, where it can (an MP4's boxes, a Matroska's seek head, a 7z's start header,
a RAR's locator); else its last bytes are fetched first, which say it (a zip's), or which are it
(an Ogg's last page, a FLAC's last frame). What came is checked against what its format has
there, so that a file that changed meanwhile isn't taken for the one being downloaded.
"""

from __future__ import annotations

import os
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace

# Settings' kinds of file (File ends), by their names' extensions
GROUPS = {
    "videos": frozenset({"mp4", "m4v", "mov", "3gp", "mkv", "mk3d", "webm", "ogv"}),
    "audio": frozenset({"m4a", "m4b", "mka", "weba", "opus", "ogg", "oga", "flac"}),
    "archives": frozenset({"zip", "cbz", "7z", "cb7", "rar", "cbr"}),
}
HEAD = 1 << 20  # what's read of a file's start, at most, to find where its end is
_OGG_PAGE = 27 + 255 + 255 * 255  # an Ogg page, at most: its last one says how long it is
_ZIP_END = 22 + 0xFFFF  # a zip's end of its list, with the longest comment it can have
BLOCK = 1 << 15  # Chrome and Firefox ask for a video or music from the start of one of these
# The formats of those that don't start to play without their end (an MP4's index); the others are
# only jumped around in by it
NEEDED = frozenset({"mp4", "ogg"})

Read = Callable[[int, int], bytes]  # up to n bytes of a file from a place, as far as it's there


@dataclass(frozen=True)
class Part:
    """A part of a file: from ``start`` up to ``stop`` (None: its end); or, ``start`` None, its
    last ``last`` bytes."""

    start: int | None = None
    stop: int | None = None
    last: int | None = None


class Later(Exception):
    """What says where a file's end is isn't downloaded yet."""


class _Beyond(Exception):
    """What would say where a file's end is lies further into it than ``HEAD``."""


def group(name: str) -> str | None:
    """Which of Settings' kinds of file one is, by its name: videos, audio or archives."""
    ext = os.path.splitext(name)[1][1:].lower()
    return next((kind for kind, exts in GROUPS.items() if ext in exts), None)


def first(read: Read) -> tuple[str, Part] | None:
    """A file's format, and the first part of its end to fetch, by how it starts (``read``: what's
    downloaded of it); None if it needs none (an MP4 with its index first), or isn't one of
    these formats. Raises Later if what says isn't downloaded yet."""

    def head(at: int, size: int) -> bytes:
        if at + size > HEAD:
            raise _Beyond
        return read(at, size)

    start = head(0, 8)
    if len(start) < 8:
        raise Later
    if (kind := _format(start)) is None:
        return None
    try:
        part = _FIRST[kind](head)
    except _Beyond:
        return None
    return (kind, part) if part else None


def plays_with(read: Read) -> bool:
    """Whether a video or music (``read``: as for ``first``) doesn't start to play without its end:
    an MP4 with its index there, an Ogg. Raises Later if what says isn't downloaded yet."""
    found = first(read)
    return found is not None and found[0] in NEEDED


def in_blocks(part: Part) -> Part:
    """A part up to a file's end as a browser's player asks for it: from the start of the block
    where it begins."""
    if part.start is not None:
        return replace(part, start=part.start - part.start % BLOCK)
    return replace(part, last=(part.last or 0) + BLOCK)  # (where that is isn't known yet)


def then(kind: str, read: Read, piece: bytes, start: int, total: int) -> Part | None:
    """What more of a file's end to fetch, now that ``piece`` came (from ``start``, of a file of
    ``total`` bytes; ``kind``: its format, as ``first`` found it): None if that's all of it.
    Raises ValueError if it isn't what its format has there (the file changed, say)."""
    return _THEN[kind](read, piece, start, total)


def _format(start: bytes) -> str | None:
    """A file's format, by its first bytes."""
    if start[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"):
        return "mp4"  # (QuickTime's older ones begin with a box other than ftyp)
    for magic, kind in _MAGIC:
        if start.startswith(magic):
            return kind
    return None


# --- MP4, QuickTime: its index (moov) after what it plays (mdat) ----------------------------------


def _box(data: bytes, at: int) -> tuple[bytes, int, int] | None:
    """The box at ``at``: its type, size (to the end of ``data``: one that says 0) and how big
    its own head is; None if that isn't all there, or isn't one."""
    if at + 8 > len(data):
        return None
    size, kind, own = int.from_bytes(data[at : at + 4], "big"), data[at + 4 : at + 8], 8
    if size == 1:
        if at + 16 > len(data):
            return None
        size, own = int.from_bytes(data[at + 8 : at + 16], "big"), 16
    elif size == 0:
        size = len(data) - at
    return (kind, size, own) if size >= own else None


def _mp4(read: Read) -> Part | None:
    at = 0
    while True:
        head = read(at, 16)
        if len(head) < 8:
            raise Later
        size, kind, own = int.from_bytes(head[:4], "big"), head[4:8], 8
        if size == 1:
            if len(head) < 16:
                raise Later
            size, own = int.from_bytes(head[8:16], "big"), 16
        if size < own or kind == b"moov":
            return None  # its index first; or a box to the end of the file (0), or none
        if kind == b"mdat":
            return Part(start=at + size)
        at += size


def _mp4_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    at = 0
    while found := _box(piece, at):
        kind, size, _ = found
        if kind == b"moov":
            if at + size <= len(piece):
                return None
            break
        at += size
    raise ValueError("no index at the offset in its boxes")


# --- Matroska, WebM: its cues, where its seek head says -------------------------------------------

_EBML, _SEGMENT, _SEEKHEAD, _SEEK = 0x1A45DFA3, 0x18538067, 0x114D9B74, 0x4DBB
_SEEK_ID, _SEEK_AT, _CLUSTER = 0x53AB, 0x53AC, 0x1F43B675
_CUES = b"\x1c\x53\xbb\x6b"


def _vint(data: bytes, at: int, marked: bool = False) -> tuple[int, int] | None:
    """An EBML number at ``at`` (an ID keeps its length's mark: ``marked``), and where what follows
    it begins; None if it isn't all there, or isn't one. A size of all ones isn't known: -1."""
    if at >= len(data) or not data[at]:
        return None
    length = 9 - data[at].bit_length()
    if at + length > len(data) or (marked and length > 4):
        return None
    value = int.from_bytes(data[at : at + length], "big")
    if not marked:
        value &= (1 << 7 * length) - 1
        if value == (1 << 7 * length) - 1:
            value = -1
    return value, at + length


def _element(read: Read, at: int) -> tuple[int, int, int] | None:
    """The element at ``at``: its ID, size (-1: not known) and where its body begins; None if it
    isn't one. Raises Later if it isn't all there yet."""
    head = read(at, 12)
    found = _vint(head, 0, marked=True)
    size = found and _vint(head, found[1])
    if not (found and size):
        if len(head) < 12:
            raise Later
        return None
    return found[0], size[0], at + size[1]


def _matroska(read: Read) -> Part | None:
    found = _element(read, 0)
    if not found or found[0] != _EBML or found[1] < 0:
        return None
    found = _element(read, found[2] + found[1])
    if not found or found[0] != _SEGMENT:
        return None
    segment = at = found[2]  # (its size may not be known: what's in it is gone through)
    while (found := _element(read, at)) and found[1] >= 0:
        kind, size, body = found
        if kind == _SEEKHEAD:
            seeks = read(body, size)
            if len(seeks) < size:
                raise Later
            if (cues := _sought(seeks, _CUES)) is None:
                return None
            place = segment + cues
            return None if place < HEAD else Part(start=place)  # (near its start: they come)
        if kind in (_CLUSTER, int.from_bytes(_CUES, "big")):
            return None  # what it plays begins, with no seek head before it; or its cues first
        at = body + size
    return None


def _sought(seeks: bytes, wanted: bytes) -> int | None:
    """Where a seek head's entries (``seeks``) say an element (by its ``wanted`` ID) is, from the
    segment's body; None if they don't."""
    at = 0
    while (seek := _vint(seeks, at, marked=True)) and (size := _vint(seeks, seek[1])):
        body, end = size[1], size[1] + size[0]
        if seek[0] == _SEEK and size[0] >= 0:
            found, place, inner = None, None, body
            while inner < end and (kind := _vint(seeks, inner, marked=True)):
                if not (length := _vint(seeks, kind[1])) or length[0] < 0:
                    break
                value = seeks[length[1] : length[1] + length[0]]
                if kind[0] == _SEEK_ID:
                    found = value
                elif kind[0] == _SEEK_AT:
                    place = int.from_bytes(value, "big")
                inner = length[1] + length[0]
            if found == wanted and place is not None:
                return place
        if size[0] < 0:
            break
        at = end
    return None


def _matroska_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    if not piece.startswith(_CUES):
        raise ValueError("no cues at the offset in its seek head")
    return None


# --- Ogg, FLAC: their last page, or frame, which says how long they are ---------------------------


def _ogg(read: Read) -> Part | None:
    return Part(last=_OGG_PAGE)


def _ogg_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    if b"OggS" not in piece:
        raise ValueError("no Ogg page at the end")
    return None


def _flac(read: Read) -> Part | None:
    head = read(0, 42)  # its mark, its first block's head, and that block: its stream's info
    if len(head) < 42:
        raise Later
    if head[4] & 0x7F:
        return None  # (not its stream's info first: not one)
    info = head[8:42]
    biggest, bits = int.from_bytes(info[7:10], "big"), int.from_bytes(info[10:18], "big")
    if not biggest:  # (not known: as big as one can be, with room for its heads)
        channels, depth = (bits >> 41 & 0x7) + 1, (bits >> 36 & 0x1F) + 1
        biggest = int.from_bytes(info[2:4], "big") * channels * depth // 8 + 64
    return Part(last=2 * biggest)  # (a whole frame in it, whatever the last one's length)


def _flac_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    if not any(piece[n + 1] in (0xF8, 0xF9) for n in range(len(piece) - 1) if piece[n] == 0xFF):
        raise ValueError("no FLAC frame at the end")
    return None


# --- Zip: its list of files (central directory), where its very end says --------------------------


def _zip(read: Read) -> Part | None:
    return Part(last=_ZIP_END)


def _zip_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    end = piece.rfind(b"PK\x05\x06", 0, len(piece) - 18)  # (22 bytes at least, from it)
    while (
        end >= 0
        and end + 22 + int.from_bytes(piece[end + 20 : end + 22], "little") != total - start
    ):
        end = piece.rfind(b"PK\x05\x06", 0, end)  # (in its comment: not where the file ends)
    if end < 0:
        raise ValueError("no end of central directory record")
    count = int.from_bytes(piece[end + 10 : end + 12], "little")
    size, offset = (int.from_bytes(piece[end + n : end + n + 4], "little") for n in (12, 16))
    before = start + end  # (its list comes just before it: wherever the zip begins in the file)
    if end >= 20 and piece[end - 20 : end - 16] == b"PK\x06\x07":  # a Zip64's: its record says
        record = end - 20 - 56  # (just before its locator)
        if record < 0 or piece[record : record + 4] != b"PK\x06\x06":
            raise ValueError("no Zip64 end of central directory record")
        before, size = start + record, int.from_bytes(piece[record + 40 : record + 48], "little")
    elif 0xFFFFFFFF in (size, offset) or count == 0xFFFF:
        raise ValueError("no Zip64 locator")
    listed = before - size
    if listed < 0:
        raise ValueError("central directory starts before the file")
    if listed < start:
        return Part(start=listed)
    if size and piece[listed - start : listed - start + 4] != b"PK\x01\x02":
        raise ValueError("no central directory at the recorded offset")
    return None


# --- 7z: its header, where its start header says --------------------------------------------------


def _7z_start(read: Read) -> tuple[int, int, int] | None:
    """Where a 7z's header is, how big, and its CRC, as its start header says; None if that
    isn't one."""
    head = read(0, 32)
    if len(head) < 32:
        raise Later
    if zlib.crc32(head[12:32]) != int.from_bytes(head[8:12], "little"):
        return None
    at, size = (int.from_bytes(head[n : n + 8], "little") for n in (12, 20))
    return 32 + at, size, int.from_bytes(head[28:32], "little")


def _7z(read: Read) -> Part | None:
    found = _7z_start(read)
    if not found or not found[1]:
        return None  # (not one; or empty)
    at, size, _ = found
    return Part(start=at, stop=at + size)


def _number(data: bytes, at: int) -> tuple[int, int]:
    """A 7z number at ``at``, and where what follows it begins: its first byte's first bits say
    how many bytes more it has. Raises ValueError if it isn't all there."""
    first, at = data[at], at + 1
    value = 0
    for n in range(8):
        mask = 0x80 >> n
        if not first & mask:
            return value | (first & (mask - 1)) << 8 * n, at
        if at >= len(data):
            raise ValueError("truncated 7z number")
        value |= data[at] << 8 * n
        at += 1
    return value, at


def _7z_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    found = _7z_start(read)
    if not found:
        raise ValueError("no 7z start header")
    at, size, crc = found
    header = piece[at - start : at - start + size] if at >= start else b""
    if len(header) != size or zlib.crc32(header) != crc:
        raise ValueError("no 7z header at the offset in its start header")
    if start < at or header[0] == 0x01:
        return None  # its list, whole; or packed, with what it's packed in before it
    if header[0] != 0x17 or len(header) < 3 or header[1] != 0x06:
        raise ValueError("unexpected 7z header type")
    packed = 32 + _number(header, 2)[0]  # (where it says what it's packed in is, from its start)
    if packed >= at:
        raise ValueError("unexpected packed header after the 7z header")
    return Part(start=packed, stop=at + size)


# --- RAR 5: its list's copy for opening quickly (quick open), where its locator says --------------


def _rvint(data: bytes, at: int) -> tuple[int, int]:
    """A RAR 5 number at ``at`` (7 bits a byte, the lowest first, each but the last with its top
    bit set), and where what follows it begins. Raises ValueError if it isn't all there."""
    value = 0
    for n in range(10):
        if at + n >= len(data):
            raise ValueError("truncated RAR number")
        value |= (data[at + n] & 0x7F) << 7 * n
        if not data[at + n] & 0x80:
            return value, at + n + 1
    raise ValueError("RAR number too long")


def _rar_block(data: bytes) -> tuple[int, bytes] | None:
    """The type and head of the block that ``data`` begins with, if it's all there and its CRC is
    right; None if not."""
    try:
        size, at = _rvint(data, 4)
    except ValueError:
        return None
    head = data[at : at + size]
    if len(head) < size or zlib.crc32(data[4 : at + size]) != int.from_bytes(data[:4], "little"):
        return None
    try:
        return _rvint(head, 0)[0], head
    except ValueError:
        return None


def _rar(read: Read) -> Part | None:
    start = read(8, 14)  # its main header's CRC, and how big it is
    try:
        size, at = _rvint(start, 4)
    except ValueError:
        if len(start) < 14:
            raise Later from None
        return None
    data = read(8, at + size)
    if len(data) < at + size:
        raise Later
    found = _rar_block(data)
    if not found or found[0] != 1:
        return None  # not its main header (its headers encrypted, say)
    head = found[1]
    try:
        flags, at = _rvint(head, _rvint(head, 0)[1])
        extra = 0
        if flags & 0x01:
            extra, at = _rvint(head, at)
        if flags & 0x02:
            at = _rvint(head, at)[1]
        _rvint(head, at)  # (its own flags: whether it's a volume of several, and so on)
        records, at = head[len(head) - extra :] if extra else b"", 0
        while at < len(records):
            length, inner = _rvint(records, at)
            kind, inner = _rvint(records, inner)
            if kind == 1:  # its locator: where its quick open copy, and recovery record, are
                said, inner = _rvint(records, inner)
                quick = recovery = 0
                if said & 0x01:
                    quick, inner = _rvint(records, inner)
                if said & 0x02:
                    recovery = _rvint(records, inner)[0]
                if not quick:
                    return None
                stop = 8 + recovery if recovery > quick else None
                return Part(start=8 + quick, stop=stop)  # (from its main header, at 8)
            at = inner if length <= 0 else _rvint(records, at)[1] + length
    except ValueError:
        return None
    return None


def _rar_then(read: Read, piece: bytes, start: int, total: int) -> Part | None:
    found = _rar_block(piece)
    if not found or found[0] != 3:
        raise ValueError("no RAR quick open block at the offset in its locator")
    return None


_MAGIC = (
    (b"\x1a\x45\xdf\xa3", "matroska"),
    (b"OggS", "ogg"),
    (b"fLaC", "flac"),
    (b"PK\x03\x04", "zip"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07\x01\x00", "rar"),  # (RAR 5's: RAR 4 keeps no list in one place)
)
_FIRST: dict[str, Callable[[Read], Part | None]] = {
    "mp4": _mp4,
    "matroska": _matroska,
    "ogg": _ogg,
    "flac": _flac,
    "zip": _zip,
    "7z": _7z,
    "rar": _rar,
}
_THEN: dict[str, Callable[[Read, bytes, int, int], Part | None]] = {
    "mp4": _mp4_then,
    "matroska": _matroska_then,
    "ogg": _ogg_then,
    "flac": _flac_then,
    "zip": _zip_then,
    "7z": _7z_then,
    "rar": _rar_then,
}
