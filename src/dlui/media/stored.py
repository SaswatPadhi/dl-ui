"""Where an archive has the files it keeps as they are, unpacked by nothing, so that any part of one
is read at once from there: a RAR's headers gone through, one after another, in all its volumes;
a 7z's packed blocks, whose sizes its list says, one after another. (A zip's list says where each of
its files is.)

An archive says what it likes: what's here is taken for no more than places in the archive's own
files, read as if they were one (``Read``).
"""

from __future__ import annotations

import struct
from collections.abc import Callable, Iterator
from typing import NamedTuple

Read = Callable[[int, int], bytes]  # bytes from a place on, so many (fewer at the end)
Spans = tuple[tuple[int, int], ...]  # (from where, how many bytes), one after another

_RAR4 = b"Rar!\x1a\x07\x00"
_RAR5 = b"Rar!\x1a\x07\x01\x00"
_SEVEN = b"7z\xbc\xaf\x27\x1c"
_HEADERS = 4  # to a file, at most (a RAR's: those of what's kept beside it too)


class Part(NamedTuple):
    """A file of a RAR's, or the part of it in a volume, as its header says: where it is, packed;
    how big all of it is; whether it's as it is; and whether it goes on from the volume before."""

    at: int
    packed: int
    size: int
    plain: bool
    goes_on: bool


class Found(NamedTuple):
    size: int
    plain: bool
    spans: Spans


def rar(read: Read, volumes: list[tuple[int, int]], most: int) -> list[Found]:
    """A RAR's files, in their order (``most`` of them, at most), each with where it is, packed.
    ``volumes``: where each begins, and ends. As far as their headers can be read: of one whose
    headers are locked, none."""
    found: list[tuple[int, bool, list[tuple[int, int]]]] = []
    left = _HEADERS * most
    for begins, ends in volumes:
        start = read(begins, 8)
        if start == _RAR5:
            heads = _rar5(read, begins + 8, ends)
        elif start.startswith(_RAR4):
            heads = _rar4(read, begins + 7, ends)
        else:
            break
        for part in heads:
            left -= 1
            if not left:
                return []
            if part is None:  # (something else's)
                continue
            if not part.goes_on:
                found.append((part.size, part.plain, []))
            elif not found:  # (its first volume isn't the first)
                return []
            found[-1][2].append((part.at, part.packed))
    return [Found(size, plain, tuple(spans)) for size, plain, spans in found]


def _rar4(read: Read, at: int, end: int) -> Iterator[Part | None]:
    """RAR 1.5 to 4: each header's checksum (2 bytes), kind, flags (2) and size (2), then what's its
    kind's own; what's packed comes after a file's."""
    while at < end:
        head = read(at, 40).ljust(40, b"\0")
        kind, flags, size, packed, unpacked = struct.unpack_from("<xxBHHII", head)
        if size < 7 or kind == 0x7B or (kind == 0x73 and flags & 0x80):  # (its end; it's locked)
            return
        if kind not in (0x74, 0x7A) and not flags & 0x8000:
            packed = 0
        elif kind in (0x74, 0x7A) and flags & 0x100:  # (4 GB or more)
            high, higher = struct.unpack_from("<II", head, 32)
            packed, unpacked = packed | high << 32, unpacked | higher << 32
        if kind == 0x74:
            yield Part(at + size, packed, unpacked, head[25] == 0x30, bool(flags & 1))
        else:
            yield None
        at += size + packed


def _rar5(read: Read, at: int, end: int) -> Iterator[Part | None]:
    """RAR 5 on: each header's checksum (4 bytes), then numbers of as many bytes as they need: its
    size (from there on), kind and flags, and what they say follows."""
    while at < end:
        head = _Numbers(read(at, 128), 4)
        try:
            size = head.next()
            after = at + head.at + size
            kind, flags = head.next(), head.next()
            if flags & 1:
                head.next()  # (how much more there is to it)
            packed = head.next() if flags & 2 else 0
            if kind in (4, 5):  # (it's locked, from here on; its end)
                return
            part = None
            if kind == 2:
                has, unpacked, _ = head.next(), head.next(), head.next()
                head.at += 4 * bool(has & 2) + 4 * bool(has & 4)  # (its date, its checksum)
                plain = not (head.next() >> 7) & 7
                part = Part(after, packed, unpacked, plain, bool(flags & 8))
        except IndexError:  # (not all there)
            return
        yield part
        at = after + packed


class _Numbers:
    """A RAR 5's numbers: 7 bits to a byte, the lowest first, the last byte's top bit off."""

    def __init__(self, data: bytes, at: int) -> None:
        self.data, self.at = data, at

    def next(self) -> int:
        value = 0
        for shift in range(0, 70, 7):
            byte = self.data[self.at]
            self.at += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
        return value


def seven(read: Read, packed: list[int]) -> bool:
    """Whether a 7z's packed blocks (``packed``: how big each is) are one after another from its
    first header's end (byte 32), as they are but in one that's been changed oddly: whether its
    last header, itself packed, comes right after them; or, if it isn't packed, says so."""
    head = read(0, 32)
    if len(head) < 32 or head[:6] != _SEVEN:
        return False
    last = read(32 + int.from_bytes(head[12:20], "little"), 16)
    if last[:2] == b"\x17\x06":
        return _seven_number(last[2:]) == sum(packed)
    return last[:4] == b"\x01\x04\x06\x00"


def _seven_number(data: bytes) -> int | None:
    """A 7z's number: as many bits on, at the top of its first byte, as bytes follow, the lowest
    first; the rest of the first are its highest. None if it isn't all there."""
    first, more = data[0] if data else 0, 0
    while more < 8 and first & 0x80 >> more:
        more += 1
    if len(data) <= more:
        return None
    high = first & (0x7F >> more)
    return int.from_bytes(data[1 : 1 + more], "little") | high << 8 * more
