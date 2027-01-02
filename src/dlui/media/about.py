"""What a picture says of itself in its first bytes and, of a few formats, in a part further on:
how big it is, and from its EXIF when it was taken, with which camera and lens, its exposure, and
where. It's read through ``read(at, size)``: a downloaded file's, or a remote one's parts as they're
fetched (its first HEAD bytes, then, where those say the rest is, a part as big from there), so
little of any picture is read, MOST_READS parts at most. Every length and offset in it is checked
against what came: a picture made to trip it up says what it said before that, if anything.

JPEG (its EXIF's APP1, then its frame's size), PNG (its header; eXIf, before its picture's data),
GIF, WebP (lossy, lossless, extended: its EXIF after its picture's data), HEIC and AVIF (the primary
picture's size and turn, its EXIF where its start says), TIFF and BMP."""

from __future__ import annotations

import contextlib
import os
import re
import struct
from collections.abc import Callable, Iterator

HEAD = 64 << 10  # bytes of a picture's start, fetched for what it says of itself (his OK, Dec 27)
MOST_READS = 4  # parts of a picture read at most, its start among them
_MOST_EXIF = 4 * HEAD  # bytes of an EXIF block read at most (a WebP's, a HEIC's: where they say)
_MOST_ENTRIES = 512  # of an EXIF directory
_MOST_TEXT = 128  # characters of a camera's or lens's name
_MOST_SIDE = 1 << 20  # pixels a side: more, and it's not a size

# Its kinds, by their extensions: those looked at
PICTURES = frozenset("jpg jpeg jpe jfif png gif webp heic heif avif tif tiff bmp dng".split())

Read = Callable[[int, int], bytes]  # (at, size): that many bytes from there, or fewer at its end


def picture(name: str) -> bool:
    """Whether a file is a picture of a kind looked at here, by its name."""
    _, dot, kind = name.rpartition(".")
    return bool(dot) and kind.lower() in PICTURES


class _Bad(Exception):
    """Not as it says it is, or not there: what was read so far is what it says."""


_BROKEN = (_Bad, struct.error, ValueError, IndexError, OverflowError)  # (what a broken one raises)


class _Parts:
    """A picture's bytes, as they're asked for: from those read already, else read now (HEAD bytes
    from there at least, as far as its end), MOST_READS times at most."""

    def __init__(self, read: Read, total: int) -> None:
        self.read, self.total = read, total
        self.blocks: list[tuple[int, bytes]] = []
        self.reads = 0

    def __call__(self, at: int, size: int) -> bytes:
        if at < 0 or size < 0 or at + size > self.total:
            raise _Bad("beyond the end of the file")
        for start, data in self.blocks:
            if start <= at and at + size <= start + len(data):
                return data[at - start : at - start + size]
        if self.reads >= MOST_READS:
            raise _Bad("read limit reached")
        self.reads += 1
        data = self.read(at, min(max(size, HEAD), self.total - at))
        if len(data) < size:
            raise _Bad("truncated")
        self.blocks.append((at, data))
        return data[:size]

    def there(self, at: int, size: int) -> bool:
        """Whether those bytes were read already (nothing's read for what may not be there)."""
        return any(start <= at and at + size <= start + len(data) for start, data in self.blocks)


def look(read: Read, total: int) -> dict[str, object]:
    """What a picture of ``total`` bytes says of itself: ``width`` and ``height`` (as it's shown,
    turned as it says), and from its EXIF ``taken`` (as its camera's clock said:
    "2026-07-01T10:29:00"), ``camera``, ``lens``, ``aperture`` (its f-number), ``shutter`` (in
    seconds), ``iso`` and ``place`` ([latitude, longitude]): those it says. Nothing of a file that
    isn't a picture of a kind known here."""
    parts = _Parts(read, total)
    said: dict[str, object] = {}
    try:
        head = parts(0, min(16, total))
        for test, reader in _FORMATS:
            if test(head):
                reader(parts, said)
                break
    except _BROKEN:
        pass  # (what it said till then)
    return _shown(said)


def look_fd(fd: int, total: int) -> dict[str, object]:
    """``look`` on an open file descriptor (the caller's to close)."""
    return look(lambda at, size: os.pread(fd, size, at), total)


def _shown(said: dict[str, object]) -> dict[str, object]:
    out = {
        k: said[k]
        for k in ("taken", "camera", "lens", "aperture", "shutter", "iso", "place")
        if said.get(k)
    }
    size = (said.get("width"), said.get("height"))
    if not all(isinstance(n, int) and 0 < n <= _MOST_SIDE for n in size):
        size = said.get("pixels") or (None, None)  # (its EXIF's, if nothing else said it)
    if all(isinstance(n, int) and 0 < n <= _MOST_SIDE for n in size):
        out["width"], out["height"] = size[::-1] if said.get("turned") else size
    return out


# --- JPEG -----------------------------------------------------------------------------------------

_FRAMES = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}  # (SOFn)


def _jpeg(parts: _Parts, said: dict[str, object]) -> None:
    """Its segments up to its frame's (its size): its EXIF (APP1) before that."""
    at = 2
    for _ in range(256):
        mark, kind = parts(at, 2)
        if mark != 0xFF:
            return
        if kind == 0xFF:  # (a fill byte)
            at += 1
            continue
        if kind == 0x01 or 0xD0 <= kind <= 0xD8:  # (none of these has a length)
            at += 2
            continue
        if kind in (0xD9, 0xDA):  # its end, or its picture's data: its size came before, if at all
            return
        size = int.from_bytes(parts(at + 2, 2), "big")
        if size < 2:
            return
        if kind == 0xE1 and size > 8 and "exif" not in said:
            body = parts(at + 4, size - 2)
            if body[:6] == b"Exif\0\0":
                said["exif"] = True
                _exif(_bytes(body[6:]), said)
        elif kind in _FRAMES:
            frame = parts(at + 4, 5)
            said["height"], said["width"] = struct.unpack(">HH", frame[1:5])
            return
        at += 2 + size


# --- PNG, GIF, BMP ------------------------------------------------------------------------------


def _png(parts: _Parts, said: dict[str, object]) -> None:
    """Its header's size; its EXIF (eXIf), if it comes before its picture's data, in what's read."""
    size, kind, width, height = struct.unpack(">I4sII", parts(8, 16))
    if kind != b"IHDR":
        return
    said["width"], said["height"] = width, height
    at = 8
    for _ in range(256):
        if not parts.there(at, 8):
            return
        size, kind = struct.unpack(">I4s", parts(at, 8))
        if kind == b"IDAT":
            return
        if kind == b"eXIf":
            if size <= _MOST_EXIF:
                _exif(_bytes(parts(at + 8, size)), said)
            return
        at += 12 + size


def _gif(parts: _Parts, said: dict[str, object]) -> None:
    said["width"], said["height"] = struct.unpack("<HH", parts(6, 4))


def _bmp(parts: _Parts, said: dict[str, object]) -> None:
    (header,) = struct.unpack("<I", parts(14, 4))
    if header == 12:  # (an OS/2 one's)
        said["width"], said["height"] = struct.unpack("<HH", parts(18, 4))
    else:
        width, height = struct.unpack("<ii", parts(18, 8))
        said["width"], said["height"] = abs(width), abs(height)  # (less than 0: upside down)


# --- WebP -----------------------------------------------------------------------------------------


def _webp(parts: _Parts, said: dict[str, object]) -> None:
    """Its size, by its first chunk's kind; an extended one's EXIF, after its picture's data."""
    kind = parts(12, 4)
    if kind == b"VP8 ":
        frame = parts(20, 10)
        if frame[3:6] != b"\x9d\x01\x2a":
            return
        width, height = struct.unpack("<HH", frame[6:10])
        said["width"], said["height"] = width & 0x3FFF, height & 0x3FFF
    elif kind == b"VP8L":
        head = parts(20, 5)
        if head[0] != 0x2F:
            return
        bits = int.from_bytes(head[1:5], "little")
        said["width"], said["height"] = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    elif kind == b"VP8X":
        head = parts(20, 10)
        said["width"] = int.from_bytes(head[4:7], "little") + 1
        said["height"] = int.from_bytes(head[7:10], "little") + 1
        if not head[0] & 0x08:  # (no EXIF, by its flags)
            return
        at = 12
        for _ in range(64):
            kind, size = struct.unpack("<4sI", parts(at, 8))
            if kind == b"EXIF":
                if size <= _MOST_EXIF:
                    body = parts(at + 8, size)
                    _exif(_bytes(body[6:] if body[:6] == b"Exif\0\0" else body), said)
                return
            at += 8 + size + (size & 1)


# --- HEIC, AVIF (ISO base media files) ------------------------------------------------------------

_BRANDS = {b"heic", b"heix", b"hevc", b"heim", b"heis", b"hevm", b"mif1", b"msf1", b"avif", b"avis"}


def _boxes(
    parts: Callable[[int, int], bytes], start: int, end: int
) -> Iterator[tuple[bytes, int, int]]:
    """The boxes from ``start`` to ``end``: each one's kind, where its body begins and ends."""
    at = start
    for _ in range(256):
        if at + 8 > end:
            return
        size, kind = struct.unpack(">I4s", parts(at, 8))
        head = 8
        if size == 1:
            (size,) = struct.unpack(">Q", parts(at + 8, 8))
            head = 16
        elif size == 0:
            size = end - at
        if size < head or at + size > end:
            return
        yield kind, at + head, at + size
        at += size


def _bmff(parts: _Parts, said: dict[str, object]) -> None:
    """The primary picture's size (its ``ispe``) and turn (``irot``), and its EXIF (the ``Exif``
    item, where ``iloc`` says), by what its ``meta`` box says. Its EXIF's own turn is the turn
    already: it isn't taken again."""
    if parts(8, 4) not in _BRANDS:
        return
    meta = next(((s, e) for kind, s, e in _boxes(parts, 0, parts.total) if kind == b"meta"), None)
    if not meta or meta[1] - meta[0] > _MOST_EXIF:
        return
    start, end = meta[0] + 4, meta[1]  # (a full box: its version and flags first)
    primary, exif, props, has, places = None, None, [], {}, {}
    for kind, s, e in _boxes(parts, start, end):
        if kind == b"pitm":
            wide = parts(s, 1)[0] > 0
            primary = int.from_bytes(parts(s + 4, 4 if wide else 2), "big")
        elif kind == b"iinf":
            wide = parts(s, 1)[0] > 0
            for k, fs, _ in _boxes(parts, s + 4 + (4 if wide else 2), e):
                version = parts(fs, 1)[0]
                if k != b"infe" or version < 2:
                    continue
                n = 2 if version == 2 else 4
                if parts(fs + 4 + n + 2, 4) == b"Exif":
                    exif = int.from_bytes(parts(fs + 4, n), "big")
        elif kind == b"iprp":
            for k, ps, pe in _boxes(parts, s, e):
                if k == b"ipco":
                    props = list(_boxes(parts, ps, pe))
                elif k == b"ipma":
                    has = _associations(parts, ps)
        elif kind == b"iloc":
            places = _places(parts, s)
    sizes = {}
    for i, (kind, s, _) in enumerate(props, 1):
        if kind == b"ispe":
            sizes[i] = struct.unpack(">II", parts(s + 4, 8))
    mine = [sizes[i] for i in has.get(primary, []) if i in sizes]
    if mine or sizes:
        said["width"], said["height"] = (
            mine[0] if mine else max(sizes.values(), key=lambda s: s[0] * s[1])
        )
    for i in has.get(primary, []):
        if 0 < i <= len(props) and props[i - 1][0] == b"irot" and parts(props[i - 1][1], 1)[0] & 1:
            said["turned"] = True
    if exif is not None and (place := places.get(exif)) and 4 < place[1] <= _MOST_EXIF:
        data = parts(*place)
        (skip,) = struct.unpack(">I", data[:4])  # (where its TIFF header is in it)
        _exif(_bytes(data[4 + skip :]), said, turns=False)


def _associations(parts: _Parts, at: int) -> dict[int, list[int]]:
    """Which properties each item has (``ipma``): by its id, their numbers in ``ipco``, from 1."""
    version, flags = parts(at, 1)[0], int.from_bytes(parts(at + 1, 3), "big")
    (count,) = struct.unpack(">I", parts(at + 4, 4))
    at += 8
    has: dict[int, list[int]] = {}
    for _ in range(min(count, 4096)):
        n = 4 if version >= 1 else 2
        item, many = int.from_bytes(parts(at, n), "big"), parts(at + n, 1)[0]
        at += n + 1
        for _ in range(many):
            if flags & 1:
                has.setdefault(item, []).append(int.from_bytes(parts(at, 2), "big") & 0x7FFF)
                at += 2
            else:
                has.setdefault(item, []).append(parts(at, 1)[0] & 0x7F)
                at += 1
    return has


def _places(parts: _Parts, at: int) -> dict[int, tuple[int, int]]:
    """Where items of one piece in the file itself are (``iloc``): by their ids, (offset, size)."""
    version = parts(at, 1)[0]
    a, b = parts(at + 4, 2)
    # (its offsets', lengths', base offsets' and indices' sizes)
    sizes = (a >> 4, a & 15, b >> 4, b & 15 if version in (1, 2) else 0)
    if any(n not in (0, 4, 8) for n in sizes):
        return {}
    offset_size, length_size, base_size, index_size = sizes
    at += 6

    def number(n: int) -> int:
        nonlocal at
        value = int.from_bytes(parts(at, n), "big") if n else 0
        at += n
        return value

    found: dict[int, tuple[int, int]] = {}
    for _ in range(min(number(2 if version < 2 else 4), 4096)):
        item = number(2 if version < 2 else 4)
        method = number(2) & 15 if version in (1, 2) else 0
        number(2)  # (its data's reference: the file itself, 0)
        base, extents = number(base_size), number(2)
        place = None
        for _ in range(min(extents, 64)):
            number(index_size)
            offset, length = number(offset_size), number(length_size)
            place = place or (base + offset, length)
        if method == 0 and extents == 1 and place:
            found[item] = place
    return found


# --- TIFF, and EXIF (a TIFF's directories) --------------------------------------------------------

_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}  # a value's bytes, by its type
_TAKEN = re.compile(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)")

Entries = dict[int, tuple[int, int, bytes]]  # tag -> (type, count, its values' bytes)


def _bytes(data: bytes) -> Callable[[int, int], bytes]:
    """``data``, read as a file is: ``(at, size)``."""

    def get(at: int, size: int) -> bytes:
        if at < 0 or size < 0 or at + size > len(data):
            raise _Bad("beyond the end of the file")
        return data[at : at + size]

    return get


def _tiff(parts: _Parts, said: dict[str, object]) -> None:
    _exif(parts, said, own=True)


def _exif(
    get: Callable[[int, int], bytes], said: dict[str, object], own: bool = False, turns: bool = True
) -> None:
    """What a TIFF block says (an EXIF block is one, from its header): ``own``, a TIFF file's,
    its size too; ``turns``, its turn taken (a HEIC's is its own)."""
    order = {b"II": "<", b"MM": ">"}.get(get(0, 2))
    if not order or struct.unpack(f"{order}H", get(2, 2))[0] != 42:
        return
    first = _entries(get, struct.unpack(f"{order}I", get(4, 4))[0], order)
    if own:
        said["width"], said["height"] = _number(first, 0x0100, order), _number(first, 0x0101, order)
    if turns and _number(first, 0x0112, order) in (5, 6, 7, 8):
        said["turned"] = True
    make, model = _text(first, 0x010F), _text(first, 0x0110)
    if model or make:
        said["camera"] = (
            model
            if make and model and model.lower().startswith(make.split()[0].lower())
            else " ".join(filter(None, (make, model)))
        )
    with contextlib.suppress(*_BROKEN):  # (that part broken: the rest stands)
        if exif := _number(first, 0x8769, order):
            found = _entries(get, int(exif), order)
            if (taken := _TAKEN.fullmatch(_text(found, 0x9003) or "")) and int(taken[1]) > 1900:
                y, mo, d, h, mi, s = taken.groups()
                said["taken"] = f"{y}-{mo}-{d}T{h}:{mi}:{s}"
            if (aperture := _number(found, 0x829D, order)) and 0 < aperture < 1000:
                said["aperture"] = round(aperture, 1)
            if (shutter := _number(found, 0x829A, order)) and 0 < shutter < 100000:
                said["shutter"] = shutter
            if (iso := _number(found, 0x8827, order)) and 0 < iso < 10_000_000:
                said["iso"] = int(iso)
            if lens := _text(found, 0xA434):
                said["lens"] = lens
            pixels = (_number(found, 0xA002, order), _number(found, 0xA003, order))
            if all(isinstance(n, int) for n in pixels):
                said["pixels"] = pixels
    with contextlib.suppress(*_BROKEN):
        if gps := _number(first, 0x8825, order):
            found = _entries(get, int(gps), order)
            lat, lon = _degrees(found, 2, order), _degrees(found, 4, order)
            north, east = _text(found, 1), _text(found, 3)
            if lat is not None and lon is not None and north in ("N", "S") and east in ("E", "W"):
                lat, lon = (lat if north == "N" else -lat), (lon if east == "E" else -lon)
                if abs(lat) <= 90 and abs(lon) <= 180 and (lat or lon):
                    said["place"] = [round(lat, 6), round(lon, 6)]


def _entries(get: Callable[[int, int], bytes], at: int, order: str) -> Entries:
    """A directory's entries: those whose values can be read (one out of reach is left out)."""
    (count,) = struct.unpack(f"{order}H", get(at, 2))
    found: Entries = {}
    for i in range(min(count, _MOST_ENTRIES)):
        tag, kind, n, inline = struct.unpack(f"{order}HHI4s", get(at + 2 + 12 * i, 12))
        if not (width := _SIZES.get(kind)) or n > 1 << 16:
            continue
        size = width * n
        try:
            found[tag] = (
                kind,
                n,
                inline[:size] if size <= 4 else get(struct.unpack(f"{order}I", inline)[0], size),
            )
        except _Bad:
            continue
    return found


def _text(entries: Entries, tag: int) -> str | None:
    kind, _, data = entries.get(tag, (0, 0, b""))
    if kind != 2:
        return None
    return data.split(b"\0", 1)[0].decode("utf-8", "replace").strip()[:_MOST_TEXT] or None


def _number(entries: Entries, tag: int, order: str, i: int = 0) -> int | float | None:
    kind, n, data = entries.get(tag, (0, 0, b""))
    if kind not in (1, 3, 4, 5, 9, 10) or i >= n:
        return None
    width = _SIZES[kind]
    chunk = data[i * width : (i + 1) * width]
    if kind in (5, 10):
        top, bottom = struct.unpack(f"{order}{'II' if kind == 5 else 'ii'}", chunk)
        return top / bottom if bottom else None
    if kind == 1:
        return chunk[0]
    return struct.unpack(order + {3: "H", 4: "I", 9: "i"}[kind], chunk)[0]


def _degrees(entries: Entries, tag: int, order: str) -> float | None:
    """GPS degrees, minutes and seconds, as degrees."""
    parts = [_number(entries, tag, order, i) for i in range(3)]
    if any(p is None or p < 0 for p in parts):
        return None
    degrees, minutes, seconds = parts
    return degrees + minutes / 60 + seconds / 3600


_FORMATS: list[tuple[Callable[[bytes], bool], Callable[[_Parts, dict[str, object]], None]]] = [
    (lambda h: h[:3] == b"\xff\xd8\xff", _jpeg),
    (lambda h: h[:8] == b"\x89PNG\r\n\x1a\n", _png),
    (lambda h: h[:6] in (b"GIF87a", b"GIF89a"), _gif),
    (lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP", _webp),
    (lambda h: h[4:8] == b"ftyp", _bmff),
    (lambda h: h[:4] in (b"II*\0", b"MM\0*"), _tiff),
    (lambda h: h[:2] == b"BM", _bmp),
]
