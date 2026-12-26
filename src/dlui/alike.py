"""How alike two files are, and so whether one is a copy of the other.

A picture is compared with pictures alone, a video with videos: by what they look like (a
picture's fingerprint, ``media.shrink.phash``, 64 bits; a video's, the clips they share: those of
their clips' frames, wherever they are, and of their pictures), by their names, and by their
bytes (exact copies, both downloaded).

Overall, two files are as alike as what they look like and their names are, each counting as
Settings has it (``Rules``: 3 to 1, by default), times how close their shapes are (the narrower's
over the wider's) and, videos, their lengths (the shorter over the longer); exact copies, 1. One is
a copy of the other if they're exact copies, if overall they're over its threshold, or, while what
one of them looks like isn't known yet, if their names are over theirs: that's still to be seen.

Most pairs are never compared. One over the overall threshold either looks much like the other
(``Rules.look_apart`` bits apart at most; a video, a frame of it ``frame_apart`` bits from one of
the other's: so a part of their fingerprints is the same, ``Index``), or has a name much like its
(``Rules.name_cutoff`` or more: among the names with its numbers).
"""

from __future__ import annotations

import functools
import itertools
import json
import logging
import math
import re
import unicodedata
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from rapidfuzz import fuzz, process

log = logging.getLogger("dlui")

BITS = 64  # a fingerprint's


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


@dataclass(frozen=True)
class Rules:
    """When files are copies, as Settings has it (Duplicates): overall, over ``overall``, what
    they look like counting ``weight`` of it (their names, the rest), times how close their shapes
    are (with ``shapes``) and videos' lengths (with ``lengths``); by their names alone, over
    ``named``, while what one of them looks like isn't known. What they look like is shown as alike
    over ``visual``. A thumbnail of another shape than the file it's compared with (the narrower
    over the wider, under 1 - ``crop``) is cropped: what it looks like isn't compared. Pictures are
    looked for by what they look like ``picture_apart`` bits apart at most (further, by their
    names: which copies are found doesn't change, only how), and videos' frames are of the same
    moment ``frame_apart`` bits apart at most (near twins: their fingerprints in one part more than
    that, one of them is the same). And so many files are fingerprinted at once (``fingerprints``,
    of each kind: copies.py), and checksummed (``checksums``)."""

    fingerprints: int = 1
    checksums: int = 1
    overall: float = 0.7
    weight: float = 0.75
    named: float = 0.85
    shapes: bool = True
    lengths: bool = True
    visual: float = 0.9
    crop: float = 0.03
    picture_apart: int = 6
    frame_apart: int = 2  # (fewer than pictures': a video has dozens of frames)

    def __post_init__(self) -> None:
        """Raises ValueError if it isn't one Settings offers."""
        counts = (self.fingerprints, self.checksums, self.picture_apart, self.frame_apart)
        shares = (self.overall, self.weight, self.named, self.visual, self.crop)
        if any(isinstance(n, bool) or not isinstance(n, int) for n in counts):
            raise ValueError("Counts are whole numbers")
        if any(isinstance(n, bool) or not isinstance(n, int | float) for n in shares):
            raise ValueError("Shares are numbers")
        if not (isinstance(self.shapes, bool) and isinstance(self.lengths, bool)):
            raise ValueError("Shapes and lengths count, or not")
        if not (1 <= self.fingerprints <= 8 and 1 <= self.checksums <= 8):
            raise ValueError("1 to 8 fingerprints, and checksums, at once")
        if not all(
            math.isfinite(s) and 0.5 <= s <= 1 for s in (self.overall, self.named, self.visual)
        ):
            raise ValueError("Thresholds from 50% to 100%")
        if not (math.isfinite(self.weight) and 0 <= self.weight <= 1):
            raise ValueError("What they look like counts 0% to 100%")
        if not (math.isfinite(self.crop) and 0 <= self.crop <= 0.2):
            raise ValueError("A thumbnail's shape, 0% to 20% off at most")
        if not (0 <= self.picture_apart <= 10 and 0 <= self.frame_apart <= 6):
            raise ValueError("Pictures 0 to 10 bits apart, and frames 0 to 6")

    def public(self) -> dict[str, Any]:
        return asdict(self)

    def changed(self, changes: dict[str, Any]) -> Rules:
        """These, as ``changes`` say (as the API's settings name them). Raises ValueError if that
        isn't one Settings offers, TypeError if it names none."""
        return replace(self, **changes)

    @classmethod
    def loaded(cls, text: str | None) -> Rules:
        """As saved (``public``, JSON); what's missing or no longer offered, as by default."""
        rules = cls()
        try:
            saved = json.loads(text) if text else {}
        except ValueError:
            return rules
        for name, value in saved.items() if isinstance(saved, dict) else ():
            try:
                rules = rules.changed({name: value})
            except (TypeError, ValueError):  # (an older dl-ui's, or not one)
                log.warning("Settings' duplicates: %s isn't %r, as saved", name, value)
        return rules

    def matching(self) -> tuple[Any, ...]:
        """What tells which files are copies: changed, they're compared anew."""
        shown = {"fingerprints", "checksums", "visual"}
        return tuple(getattr(self, f.name) for f in fields(self) if f.name not in shown)

    def thresholds(self) -> dict[str, float]:
        """Over which they're alike: overall, by what they look like, by their names."""
        return {"overall": self.overall, "visual": self.visual, "named": self.named}

    @functools.cached_property
    def look_apart(self) -> int:
        """Bits apart, at most, of pictures looked for by what they look like: ``picture_apart``,
        or further while what they look like alone makes copies of them (a name counting too
        little to make up for it, as copies of no name alike, with other numbers, aren't found by
        it): ``name_cutoff`` finds the rest."""
        apart = self.picture_apart
        while self.weight * looks(0, (1 << apart + 1) - 1) >= self.overall:  # (as ``compare``'s)
            apart += 1
        return apart

    @functools.cached_property
    def name_cutoff(self) -> float:
        """Under it, a name too unlike to make a copy of a file that doesn't look like it at all
        closely (more than ``look_apart`` bits apart): overall, they wouldn't reach the threshold,
        nor by their names alone (``named``: where what one looks like isn't told)."""
        if self.weight >= 1:  # (names don't count overall)
            return self.named
        far = looks(0, (1 << self.look_apart + 1) - 1)
        least = math.floor(100 * (self.overall - self.weight * far) / (1 - self.weight)) / 100
        return min(self.named, least)

    @functools.cached_property
    def most_apart(self) -> int:
        """Bits apart, at most, of two pictures that may be copies: further, they wouldn't reach
        the overall threshold, whatever their names."""
        least = (self.overall - (1 - self.weight)) / self.weight if self.weight else 0
        return BITS if least <= 0 else math.floor(BITS / 2 * (1 - least))


DEFAULT = Rules()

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

    def copy(self, rules: Rules = DEFAULT) -> bool:
        """Whether one is a copy of the other (or may well be, as far as it's known)."""
        if self.exact or (self.overall is not None and self.overall >= rules.overall):
            return True
        return self.visual is None and self.named >= rules.named


def compare(a: Print, b: Print, rules: Rules = DEFAULT) -> Likeness | None:
    """How alike two files are; None if they're of two kinds (a picture, a video)."""
    if a.video != b.video:
        return None
    names = named(a.name, b.name)
    if a.checksum and a.checksum == b.checksum:
        return Likeness(1.0, names, 1.0, exact=True)
    if not a.video:
        visual = None
        if a.picture is not None and b.picture is not None and _comparable(a, b, rules):
            visual = looks(a.picture, b.picture)
    else:
        visual = _shared(a, b, rules)
    if visual is None:
        return Likeness(None, names, None)
    shape = 1.0
    if rules.shapes:  # (a thumbnail's isn't its)
        shape = closeness(*(_shape(p) if p.own else None for p in (a, b)))
    length = closeness(a.duration, b.duration) if a.video and rules.lengths else 1.0
    overall = (rules.weight * visual + (1 - rules.weight) * names) * shape * length
    return Likeness(visual, names, overall)


def _shared(a: Print, b: Print, rules: Rules = DEFAULT) -> float | None:
    """How much of two videos is the same footage, as far as their clips show: of each clip of
    either, how alike its frame closest to one of the other's is (any frame of any of its clips,
    or its picture: at any moment), if they're near twins (``frame_apart`` bits apart, at most);
    over the clips of both. A clip without a twin counts against them only if the other has clips of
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
            if apart <= rules.frame_apart:
                got, counted = got + 1 - apart / (BITS / 2), counted + 1
            elif against:
                counted += 1
    return got / counted if counted else None


def _shape(p: Print) -> float | None:
    """A picture's width over its height (that of what was fingerprinted), if it's known."""
    return p.width / p.height if p.width and p.height else None


def _comparable(a: Print, b: Print, rules: Rules = DEFAULT) -> bool:
    """Whether two pictures' fingerprints tell how alike they look: not where one is a thumbnail
    of another shape than the other picture (cropped: a square of a photo, say; their sides are
    rounded, so a little off is the same)."""
    return (a.own and b.own) or closeness(_shape(a), _shape(b)) >= 1 - rules.crop


def _unlike(a: Print, b: Print, score: float | None, rules: Rules = DEFAULT) -> bool:
    """Whether two files can't be copies, as it's quickly told (``compare`` tells the rest):
    pictures further apart than ``most_apart``; or, how alike they look not known (or not told: a
    cropped thumbnail), names under the threshold (``score``: fuzz.ratio's, where their names
    found them)."""
    if a.checksum and a.checksum == b.checksum:
        return False
    if a.video != b.video:
        return True
    if not a.video and a.picture is not None and b.picture is not None and _comparable(a, b, rules):
        return (a.picture ^ b.picture).bit_count() > rules.most_apart
    both = a.video and a.footage and b.footage
    return not both and score is not None and score < 100 * rules.named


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

    def __init__(self, rules: Rules = DEFAULT) -> None:
        self.rules = rules  # (their fingerprints' parts by its ``look_apart``, ``frame_apart``)
        self.prints: dict[str, Print] = {}
        self._looks: dict[tuple[bool, int, int], set[str]] = {}  # (video, part, its bits)
        self._names: dict[tuple[bool, tuple[int, ...]], dict[str, str]] = {}  # by their numbers
        self._bytes: dict[str, set[str]] = {}  # by checksum

    def _keys(
        self, p: Print
    ) -> tuple[set[tuple[bool, int, int]], tuple[bool, tuple[int, ...]] | None]:
        """What finds a file: the parts of its fingerprints (a picture's; a video's frames' and
        picture's, of fewer bits apart: ``frame_apart``), and its name's numbers."""
        if p.video:
            parts = self.rules.frame_apart + 1
            looks = {(True, *part) for f in p.footage for part in _parts(f, parts)}
        else:
            prints = () if p.picture is None else _parts(p.picture, self.rules.look_apart + 1)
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
            cutoff = self.rules.name_cutoff if p.seen() else self.rules.named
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
            if (
                not _unlike(p, other, score, self.rules)
                and (likeness := compare(p, other, self.rules))
                and likeness.copy(self.rules)
            ):
                found[key] = likeness
        return found
