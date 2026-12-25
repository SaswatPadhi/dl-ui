"""How alike two files are, and so whether one is a copy of the other.

A picture is compared with pictures alone, a video with videos: by what they look like (a
picture's fingerprint, ``media.shrink.phash``, 64 bits; a video's, the clips they share: those of
their clips' frames, wherever they are, and of their pictures), by their names, and by their
bytes (exact copies, both downloaded).

Overall, two files are as alike as (3 x what they look like + their names) / 4, times how close
their shapes are (the narrower's over the wider's) and, videos, their lengths (the shorter over
the longer); exact copies, 1. One is a copy of the other if they're exact copies, if overall
they're over its threshold, or, while what one of them looks like isn't known yet, if their
names are over theirs: that's still to be seen.

Most pairs are never compared. One over the overall threshold either looks much like the other
(PICTURE_APART bits apart at most; a video, a frame of it FRAME_APART bits from one of the
other's: so a part of their fingerprints is the same, ``Index``), or has a name much like its
(NAME_CUTOFF or more: among the names with its numbers).
"""

from __future__ import annotations

import functools
import itertools
import math
import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz, process

THRESHOLDS = {"overall": 0.7, "visual": 0.9, "named": 0.85}  # (over which they're alike)
# Of two shapes, the narrower over the wider, at least, for a thumbnail to be of the same picture
# as a file it's compared with (its sides rounded): under it, it's cropped (a square of a photo)
SAME_SHAPE = 0.97
BITS = 64  # a fingerprint's
PICTURE_APART = 6  # bits, at most, between two that look alike enough without their names
_PARTS = 7  # of a fingerprint: PICTURE_APART bits apart, one of them is the same
# Bits, at most, between two videos' frames of the same moment (near twins); a frame's fingerprint
# in so many parts that, FRAME_APART bits apart, one of them is the same (a video has dozens of
# frames: parts of fewer bits, a picture's, would find some of nearly every other video's)
FRAME_APART = 2
_FRAME_PARTS = FRAME_APART + 1


# The 8 lowest frequencies of a 32-point DCT (type II), at each of its points (as shrink.py's)
_COS = [[math.cos(math.pi * k * (2 * n + 1) / 64) for n in range(32)] for k in range(8)]
FRAME = 32  # pixels a side: a video's frame, as FFmpeg makes it to be fingerprinted (in gray)
FLAT = 3.0  # gray levels, its pixels' spread at least: under it, a frame has nothing in it


def looks_of(gray: bytes) -> int | None:
    """The fingerprint of a video's frame (FRAME x FRAME gray pixels, a byte each, as FFmpeg
    writes them: worked out here, from them alone), as shrink.py's of a picture (``phash``,
    of its 32 x 32 gray copy). None for one with nothing in it (a black screen, say): it would
    look like any other."""
    if len(gray) != FRAME * FRAME:
        return None
    mean = sum(gray) / len(gray)
    if (sum((p - mean) ** 2 for p in gray) / len(gray)) ** 0.5 < FLAT:
        return None
    rows = [gray[n * FRAME : n * FRAME + FRAME] for n in range(FRAME)]
    across = [[sum(c * p for c, p in zip(cos, row, strict=True)) for cos in _COS] for row in rows]
    low = [
        sum(c * a[k] for c, a in zip(cos, across, strict=True)) for cos in _COS for k in range(8)
    ]
    middle = sorted(low)
    median = (middle[31] + middle[32]) / 2
    return sum(1 << (63 - n) for n, value in enumerate(low) if value > median)


def looks(a: int, b: int) -> float:
    """How alike two fingerprints are: 1 the same, 0 for half their bits apart or more (as for
    pictures unlike, at random)."""
    return max(0.0, 1 - (a ^ b).bit_count() / (BITS / 2))


# Under it, a name too unlike to make a copy of a file that doesn't look like it at all closely
# (more than PICTURE_APART bits apart): overall, they wouldn't reach the threshold
NAME_CUTOFF = (
    math.floor(100 * (4 * THRESHOLDS["overall"] - 3 * looks(0, (1 << PICTURE_APART + 1) - 1))) / 100
)
# Bits apart, at most, of two pictures that may be copies: further, they wouldn't reach the
# overall threshold, whatever their names
MOST_APART = math.floor(BITS / 2 * (1 - (4 * THRESHOLDS["overall"] - 1) / 3))

_EXTENSION = re.compile(r"\.[^\W_]{1,5}$")
_BRACKETED = re.compile(r"\[[^\]]*\]|\{[^}]*\}")  # ids: [dQw4w9WgXcQ]
_COPIED = re.compile(r"\(\d{1,3}\)|\bcopy\b")  # what a copy's name gets: (1), copy
_QUALITY = re.compile(r"\b(?:\d{3,4}p|[2-8]k|u?hd|fhd|hq)\b")  # 1080p, 4k
_NUMBER = re.compile(r"\d+")


def name_of(name: str) -> str:
    """A file's name as it's compared: its stem, its letters folded (case, width, accents' ways
    of being written), without what copies' names add (ids in brackets, (1), copy, a quality),
    any run of what isn't a letter or a digit one space, and numbers as they are (007 is 7)."""
    stem = _EXTENSION.sub("", name.rpartition("/")[2])
    folded = unicodedata.normalize("NFKC", stem).casefold()
    for added in (_BRACKETED, _COPIED, _QUALITY):
        folded = added.sub(" ", folded)
    folded = _NUMBER.sub(lambda number: str(int(number[0])), folded)
    return " ".join(re.sub(r"[\W_]+", " ", folded).split())


def numbers(name: str) -> tuple[int, ...]:
    """The numbers in a name (``name_of``'s), in order."""
    return tuple(int(n) for n in _NUMBER.findall(name))


def named(a: str, b: str) -> float:
    """How alike two names are (``name_of``'s), 0 to 1. Unlike, whatever else, if their numbers
    aren't the same (a camera's pictures, a series' episodes); a name of nothing, unlike any."""
    if not a or not b or numbers(a) != numbers(b):
        return 0.0
    return fuzz.ratio(a, b) / 100


def closeness(a: float | None, b: float | None) -> float:
    """The smaller of two sizes over the larger; 1 if one isn't known."""
    if not a or not b or a <= 0 or b <= 0:
        return 1.0
    return min(a, b) / max(a, b)


@dataclass(frozen=True)
class Clip:
    """A video's clip, as it's compared: its frames' fingerprints (a few a second of it), and
    whether it's from the video's start (a short video's, or one of unknown length's: its only
    one), not from one of Settings' places (fractions of it)."""

    frames: tuple[int, ...]
    at_start: bool = False


@dataclass(frozen=True)
class Print:
    """What a file is compared by, as far as it's known."""

    key: str  # which file it is
    video: bool  # (else a picture)
    name: str  # as compared (name_of's)
    picture: int | None = None  # a picture's fingerprint (a video's: a site's cover, maybe)
    clips: tuple[Clip, ...] = ()  # a video's, as they were cut
    checksum: str | None = None  # its bytes' (SHA-256): downloaded
    width: int | None = None
    height: int | None = None
    duration: float | None = None  # seconds, a video's
    # Whether its picture is of the file itself (and its width and height the file's), not of a
    # thumbnail of it (a site's, maybe cropped: of the thumbnail's size)
    own: bool = True

    def seen(self) -> bool:
        """Whether what it looks like is known (a video's, as far as it is)."""
        return self.picture is not None or bool(self.clips)

    @functools.cached_property
    def footage(self) -> frozenset[int]:
        """A video's frames' fingerprints, of all its clips, and its picture's."""
        frames = {f for clip in self.clips for f in clip.frames}
        return frozenset(frames if self.picture is None else frames | {self.picture})


@dataclass(frozen=True)
class Likeness:
    """How alike two files are, 0 to 1."""

    visual: float | None  # what they look like; None while one of them isn't known
    named: float
    overall: float | None  # (None as visual is)
    exact: bool = False  # the same bytes

    def copy(self) -> bool:
        """Whether one is a copy of the other (or may well be, as far as it's known)."""
        if self.exact or (self.overall is not None and self.overall >= THRESHOLDS["overall"]):
            return True
        return self.visual is None and self.named >= THRESHOLDS["named"]


def compare(a: Print, b: Print) -> Likeness | None:
    """How alike two files are; None if they're of two kinds (a picture, a video)."""
    if a.video != b.video:
        return None
    names = named(a.name, b.name)
    if a.checksum and a.checksum == b.checksum:
        return Likeness(1.0, names, 1.0, exact=True)
    if not a.video:
        visual = None
        if a.picture is not None and b.picture is not None and _comparable(a, b):
            visual = looks(a.picture, b.picture)
    else:
        visual = _shared(a, b)
    if visual is None:
        return Likeness(None, names, None)
    shape = closeness(*(_shape(p) if p.own else None for p in (a, b)))  # (a thumbnail's isn't its)
    length = closeness(a.duration, b.duration) if a.video else 1.0
    return Likeness(visual, names, (3 * visual + names) / 4 * shape * length)


def _shared(a: Print, b: Print) -> float | None:
    """How much of two videos is the same footage, as far as their clips show: of each clip of
    either, how alike its frame closest to one of the other's is (any frame of any of its clips,
    or its picture: at any moment), if they're near twins (FRAME_APART bits apart, at most); over
    the clips of both. A clip without a twin counts against them only if the other has clips of
    the same parts of a video (both from the start, or both from Settings' places): else they
    were cut from other moments. A picture (a site's cover, maybe) counts only for them, as a
    clip of one frame with a twin. None if nothing counts."""
    got, counted = 0.0, 0
    for mine, theirs in ((a, b), (b, a)):
        if not (frames := theirs.footage):
            continue
        kinds = {clip.at_start for clip in theirs.clips}
        clips = [(clip.frames, clip.at_start in kinds) for clip in mine.clips if clip.frames]
        if mine.picture is not None:
            clips.append(((mine.picture,), False))
        for some, against in clips:
            apart = min((x ^ y).bit_count() for x in some for y in frames)
            if apart <= FRAME_APART:
                got, counted = got + 1 - apart / (BITS / 2), counted + 1
            elif against:
                counted += 1
    return got / counted if counted else None


def _shape(p: Print) -> float | None:
    """A picture's width over its height (that of what was fingerprinted), if it's known."""
    return p.width / p.height if p.width and p.height else None


def _comparable(a: Print, b: Print) -> bool:
    """Whether two pictures' fingerprints tell how alike they look: not where one is a thumbnail
    of another shape than the other picture (cropped: a square of a photo, say)."""
    return (a.own and b.own) or closeness(_shape(a), _shape(b)) >= SAME_SHAPE


def _unlike(a: Print, b: Print, score: float | None) -> bool:
    """Whether two files can't be copies, as it's quickly told (``compare`` tells the rest):
    pictures further apart than MOST_APART; or, how alike they look not known (or not told: a
    cropped thumbnail), names under the threshold (``score``: fuzz.ratio's, where their names
    found them)."""
    if a.checksum and a.checksum == b.checksum:
        return False
    if a.video != b.video:
        return True
    if not a.video and a.picture is not None and b.picture is not None and _comparable(a, b):
        return (a.picture ^ b.picture).bit_count() > MOST_APART
    both = a.video and a.footage and b.footage
    return not both and score is not None and score < 100 * THRESHOLDS["named"]


def _parts(fingerprint: int, parts: int) -> list[tuple[int, int]]:
    """A fingerprint in so many ``parts``, each with where it is."""
    edges = [round(n * BITS / parts) for n in range(parts + 1)]
    return [
        (n, fingerprint >> lo & (1 << hi - lo) - 1)
        for n, (lo, hi) in enumerate(itertools.pairwise(edges))
    ]


class Index:
    """The files as they're compared: each one's ``Print``, and what finds those that could be its
    copies without looking at all the others (``candidates``)."""

    def __init__(self) -> None:
        self.prints: dict[str, Print] = {}
        self._looks: dict[tuple[bool, int, int], set[str]] = {}  # (video, part, its bits)
        self._names: dict[tuple[bool, tuple[int, ...]], dict[str, str]] = {}  # by their numbers
        self._bytes: dict[str, set[str]] = {}  # by checksum

    def _keys(
        self, p: Print
    ) -> tuple[set[tuple[bool, int, int]], tuple[bool, tuple[int, ...]] | None]:
        """What finds a file: the parts of its fingerprints (a picture's; a video's frames' and
        picture's, of fewer bits apart: ``FRAME_APART``), and its name's numbers."""
        if p.video:
            looks = {(True, *part) for f in p.footage for part in _parts(f, _FRAME_PARTS)}
        else:
            prints = () if p.picture is None else _parts(p.picture, _PARTS)
            looks = {(False, *part) for part in prints}
        return looks, ((p.video, numbers(p.name)) if p.name else None)

    def add(self, p: Print) -> None:
        """A file, or what's known of it now."""
        self.remove(p.key)
        self.prints[p.key] = p
        looks, names = self._keys(p)
        for key in looks:
            self._looks.setdefault(key, set()).add(p.key)
        if names:
            self._names.setdefault(names, {})[p.key] = p.name
        if p.checksum:
            self._bytes.setdefault(p.checksum, set()).add(p.key)

    def remove(self, key: str) -> None:
        """A file no longer compared (gone, say)."""
        if (p := self.prints.pop(key, None)) is None:
            return
        looks, names = self._keys(p)
        for found in looks:
            keys = self._looks[found]
            keys.discard(key)
            if not keys:
                del self._looks[found]
        if names:
            group = self._names[names]
            del group[key]
            if not group:
                del self._names[names]
        if p.checksum:
            same = self._bytes[p.checksum]
            same.discard(key)
            if not same:
                del self._bytes[p.checksum]

    def candidates(self, p: Print) -> set[str]:
        """The files that could be copies of ``p``: all others are too unlike to be."""
        return set(self._candidates(p))

    def _candidates(self, p: Print) -> dict[str, float | None]:
        """``candidates``, each with how alike its name is to ``p``'s where that's what found it
        (fuzz.ratio's: ``named`` times 100), else None. While what ``p`` looks like isn't known,
        it's a copy by its name alone, if at all: names less alike aren't looked at."""
        looks, names = self._keys(p)
        found = dict.fromkeys(set().union(*(self._looks.get(key, ()) for key in looks)))
        if names and (group := self._names.get(names)):
            cutoff = NAME_CUTOFF if p.seen() else THRESHOLDS["named"]
            alike = process.extract(
                p.name, group, scorer=fuzz.ratio, score_cutoff=100 * cutoff, limit=None
            )
            found |= {key: score for _, score, key in alike}
        if p.checksum:
            for key in self._bytes.get(p.checksum, ()):
                found.setdefault(key, None)
        found.pop(p.key, None)
        return found

    def copies(self, p: Print) -> dict[str, Likeness]:
        """The files that are copies of ``p`` (or may well be), and how alike each is."""
        found = {}
        for key, score in self._candidates(p).items():
            other = self.prints[key]
            if not _unlike(p, other, score) and (likeness := compare(p, other)) and likeness.copy():
                found[key] = likeness
        return found
