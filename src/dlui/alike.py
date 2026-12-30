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
But a name that matches many files' (more than ``Rules.named_most``: "01.jpg", one in every
gallery) says nothing of any of them by itself.

Most pairs are never compared. Two pictures over the overall threshold look much like each other
(``Rules.look_apart`` bits apart at most: a part of their fingerprints is the same), or their
names, of the same numbers, make up for it (``Rules.most_apart``); of two videos, a frame of each
is of the same moment (``frame_apart``: a part of those is the same). See ``Index``.

Files that are all the same, past MANY of them (a site's picture for those it removed, a blank
page), are copies of one another as a group, not each of each: a thousand would make half a million
pairs.
"""

from __future__ import annotations

import functools
import itertools
import json
import logging
import math
import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any

from rapidfuzz import fuzz, process

log = logging.getLogger("dlui")

BITS = 64  # a fingerprint's
MANY = 50  # files all the same: each one's copies up to so many, past it a group (``Index.group``)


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
    ``named``, while what one of them looks like isn't known: those of names with no more matches
    than ``named_most``. What they look like is shown as alike over ``visual``. A thumbnail of
    another shape than the file it's compared with (the narrower over the wider, under 1 -
    ``crop``) is cropped: what it looks like isn't compared. Pictures are looked for by what they
    look like ``picture_apart`` bits apart at most (further, by their names: which copies are found
    doesn't change, only how), and videos' frames are of the same moment ``frame_apart`` bits apart
    at most (near twins: their fingerprints in one part more than that, one of them is the same).
    And so many files are fingerprinted at once (``fingerprints``, of each kind: queue.dupes), and
    checksummed (``checksums``)."""

    fingerprints: int = 1
    checksums: int = 1
    overall: float = 0.7
    weight: float = 0.75
    named: float = 0.85
    named_most: int = 10
    shapes: bool = True
    lengths: bool = True
    visual: float = 0.9
    crop: float = 0.03
    picture_apart: int = 6
    frame_apart: int = 2  # (fewer than pictures': a video has dozens of frames)

    def __post_init__(self) -> None:
        """Raises ValueError if it isn't one Settings offers."""
        counts = (self.fingerprints, self.checksums, self.named_most)
        counts += (self.picture_apart, self.frame_apart)
        shares = (self.overall, self.weight, self.named, self.visual, self.crop)
        if any(isinstance(n, bool) or not isinstance(n, int) for n in counts):
            raise ValueError("Counts must be whole numbers")
        if any(isinstance(n, bool) or not isinstance(n, int | float) for n in shares):
            raise ValueError("Weights must be numbers")
        if not (isinstance(self.shapes, bool) and isinstance(self.lengths, bool)):
            raise ValueError("Aspect ratio and video length must be on or off")
        if not (1 <= self.fingerprints <= 8 and 1 <= self.checksums <= 8):
            raise ValueError("Fingerprints and checksums: 1 to 8 at once")
        if not all(
            math.isfinite(s) and 0.5 <= s <= 1 for s in (self.overall, self.named, self.visual)
        ):
            raise ValueError("Thresholds must be 50% to 100%")
        if not 5 <= self.named_most <= 100:
            raise ValueError("Max. name-only matches must be 5 to 100")
        if not (math.isfinite(self.weight) and 0 <= self.weight <= 1):
            raise ValueError("Appearance weight must be 0% to 100%")
        if not (math.isfinite(self.crop) and 0 <= self.crop <= 0.2):
            raise ValueError("Cropped thumbnail cutoff must be 0% to 20%")
        if not (0 <= self.picture_apart <= 10 and 0 <= self.frame_apart <= 6):
            raise ValueError(
                "Image search radius must be 0 to 10 bits, and video frame tolerance 0 to 6"
            )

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
                log.warning("Duplicates settings: invalid saved value %r for %s", value, name)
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
        or further while what they look like alone makes copies of them, whatever their names.
        Those further still are looked for among names of the same numbers alone."""
        apart = self.picture_apart
        while self.weight * looks(0, (1 << apart + 1) - 1) >= self.overall:  # (as ``compare``'s)
            apart += 1
        return apart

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


@functools.lru_cache(1 << 14)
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


def _parts(fingerprint: int, parts: int) -> list[tuple[int, int]]:
    """A fingerprint in so many ``parts``, each with where it is."""
    edges = [round(n * BITS / parts) for n in range(parts + 1)]
    return [
        (n, fingerprint >> lo & (1 << hi - lo) - 1)
        for n, (lo, hi) in enumerate(itertools.pairwise(edges))
    ]


@dataclass
class _Name:
    """A name some files have: those files, the names like it, over Settings' threshold (itself not
    among them), and how many files have one of these, or it."""

    files: set[str] = field(default_factory=set)
    like: set[str] = field(default_factory=set)
    many: int = 0


class Index:
    """The files as they're compared: each one's ``Print``, and what finds those that could be its
    copies without looking at all the others (``candidates``). It's made for some rules
    (``made_for``); it goes by the others as they are (``rules``)."""

    def __init__(self, rules: Rules = DEFAULT) -> None:
        self.rules = rules
        self.prints: dict[str, Print] = {}
        # Pictures' fingerprints, by each part of them (which part, and its bits), and by the
        # numbers in their names; and the videos, by each part of their frames'
        self._looks: dict[tuple[int, int], dict[str, int]] = {}
        self._numbered: dict[tuple[int, ...], dict[str, int]] = {}
        self._frames: dict[tuple[int, int], set[str]] = {}
        # Files' names: pictures' or videos', by the numbers in them
        self._names: dict[tuple[bool, tuple[int, ...]], dict[str, _Name]] = {}
        # Those that are the same, in the order they came: by what (``_same_by``); and by two of
        # those, where both have MANY (``group``)
        self._same: dict[Any, dict[str, None]] = {}
        self._both: dict[Any, dict[str, None]] = {}

    @staticmethod
    def made_for(rules: Rules) -> tuple[Any, ...]:
        """What an index is made for: how many parts fingerprints are in, which names match, and
        whether two pictures that look just the same are copies whatever their names."""
        same = rules.weight >= rules.overall
        return rules.look_apart, rules.frame_apart, rules.named, same

    def add(self, p: Print) -> set[str]:
        """A file, or what's known of it now. The others whose copies may change by that: those
        whose names match too many files from now on, or no longer do (``telling``); and those
        that are a group from now on, or no longer (``group``)."""
        was, others = self.prints.get(p.key), set()
        renamed = was is None or (was.video, was.name) != (p.video, p.name)
        if renamed or was.footage != p.footage:
            self._unlook(was)
            self._look(p)
        if renamed:
            others = self._unname(was) | self._name(p)
        before, now = self._same_by(was) if was else (), self._same_by(p)
        for by in before:
            if by not in now:
                others |= self._leave(by, p.key)
        for by in now:
            if by not in before:
                others |= self._join(by, p.key)
        self.prints[p.key] = p
        return others - {p.key}

    def remove(self, key: str) -> set[str]:
        """A file no longer compared (gone, say). The others whose copies may change by that, as
        ``add``'s."""
        p = self.prints.pop(key, None)
        self._unlook(p)
        others = self._unname(p)
        for by in self._same_by(p) if p else ():
            others |= self._leave(by, key)
        return others

    def _look(self, p: Print) -> None:
        if p.video:
            for part in self._parts(p):
                self._frames.setdefault(part, set()).add(p.key)
        elif p.picture is not None:
            for part in self._parts(p):
                self._looks.setdefault(part, {})[p.key] = p.picture
            self._numbered.setdefault(numbers(p.name), {})[p.key] = p.picture

    def _unlook(self, p: Print | None) -> None:
        if p is None:
            return
        for part in self._parts(p):
            _drop(self._frames if p.video else self._looks, part, p.key)
        if not p.video and p.picture is not None:
            _drop(self._numbered, numbers(p.name), p.key)

    def _parts(self, p: Print) -> set[tuple[int, int]]:
        """The parts of a file's fingerprints: a picture's; a video's frames' and picture's, of
        fewer bits apart."""
        if p.video:
            return {part for f in p.footage for part in _parts(f, self.rules.frame_apart + 1)}
        return set() if p.picture is None else {*_parts(p.picture, self.rules.look_apart + 1)}

    def _same_by(self, p: Print) -> tuple[Any, ...]:
        """By what others are the same as a file: its bytes; and a picture, its fingerprint and the
        size of what it's of, if those alone make copies, whatever their names."""
        same: list[Any] = [(p.video, p.checksum)] if p.checksum else []
        if not p.video and p.picture is not None and self.rules.weight >= self.rules.overall:
            same.append((p.picture, p.width, p.height))
        return tuple(same)

    def _join(self, by: Any, key: str) -> set[str]:
        """One more of those that are the same: all of them, as they're a group from now on."""
        same = self._same.setdefault(by, {})
        same[key] = None
        self._both.clear()
        return set(same) if len(same) == MANY + 1 else set()

    def _leave(self, by: Any, key: str) -> set[str]:
        """One fewer of those: the others, as they're no longer a group."""
        same = self._same[by]
        _drop(self._same, by, key)
        self._both.clear()
        return set(same) if len(same) == MANY else set()

    def group(self, p: Print) -> Collection[str]:
        """The files that are all the same as ``p``, itself among them, where they're more than MANY
        (else none): copies of one another, which ``copies`` leaves to be told so. (The same object
        for each of them, till one comes or goes.)"""
        big = tuple(by for by in self._same_by(p) if len(self._same.get(by, ())) > MANY)
        if len(big) < 2:
            return self._same[big[0]] if big else ()
        if big not in self._both:
            self._both[big] = self._same[big[0]] | self._same[big[1]]
        return self._both[big]

    def _group(self, p: Print) -> dict[str, _Name]:
        """The names with the numbers a file's has, of files of its kind."""
        return self._names[p.video, numbers(p.name)]

    def _name(self, p: Print) -> set[str]:
        if not p.name:
            return set()
        group = self._names.setdefault((p.video, numbers(p.name)), {})
        if (mine := group.get(p.name)) is None:
            like = _alike(p.name, group, self.rules.named)
            many = sum(len(group[name].files) for name in like)
            mine = group[p.name] = _Name(set(), like, many)
            for name in like:
                group[name].like.add(p.name)
        mine.files.add(p.key)
        return self._more(group, mine, 1)

    def _unname(self, p: Print | None) -> set[str]:
        if not p or not p.name:
            return set()
        group = self._group(p)
        mine = group[p.name]
        mine.files.discard(p.key)
        others = self._more(group, mine, -1)
        if not mine.files:
            for name in mine.like:
                group[name].like.discard(p.name)
            _drop(self._names, (p.video, numbers(p.name)), p.name)
        return others

    def _more(self, group: dict[str, _Name], mine: _Name, n: int) -> set[str]:
        """One file more (``n``) of a name, or one fewer: the files whose names match too many by
        that, or no longer do."""
        changed: set[str] = set()
        for one in (mine, *(group[name] for name in mine.like)):
            told = self._tells(one)
            one.many += n
            if self._tells(one) != told:
                changed |= one.files
        return changed

    def _tells(self, name: _Name) -> bool:
        return name.many - 1 <= self.rules.named_most

    def telling(self, p: Print) -> bool:
        """Whether a file's name says something of it by itself: no more others match it than
        ``named_most``."""
        return bool(p.name) and self._tells(self._group(p)[p.name])

    def candidates(self, p: Print) -> set[str]:
        """The files that could be copies of ``p`` (one of the index's): all others are too unlike
        to be."""
        found: set[str] = set()
        if p.video:
            for part in self._parts(p):
                found |= self._frames[part]
        elif p.picture is not None:
            look, apart = p.picture, self.rules.most_apart
            near = [self._looks[part] for part in self._parts(p)]
            for pictures in (*near, self._numbered[numbers(p.name)]):
                found.update(
                    key for key, other in pictures.items() if (look ^ other).bit_count() <= apart
                )
        if p.checksum:
            found.update(self._same[p.video, p.checksum])
        if p.name:
            found |= self._by_name(p)
        found.discard(p.key)
        return found.difference(self.group(p))

    def _by_name(self, p: Print) -> set[str]:
        """The files that could be copies of ``p`` for their names, whatever they look like."""
        group, rules, found = self._group(p), self.rules, set()
        if self.telling(p):  # (while what one looks like isn't known)
            for name in (p.name, *group[p.name].like):
                if self._tells(group[name]):
                    found |= group[name].files
        if p.video and p.footage and rules.overall <= 1 - rules.weight:  # (names count for so much)
            for name in _alike(p.name, group, rules.overall / (1 - rules.weight)):
                found |= group[name].files
        return found

    def copies(self, p: Print) -> dict[str, Likeness]:
        """The files that are copies of ``p`` (or may well be), and how alike each is; but those of
        its ``group``."""
        found = {}
        for key in self.candidates(p):
            other = self.prints[key]
            if (
                (likeness := compare(p, other, self.rules))
                and likeness.copy(self.rules)
                and (likeness.visual is not None or (self.telling(p) and self.telling(other)))
            ):
                found[key] = likeness
        return found


def _drop(by: dict[Any, Any], at: Any, key: str) -> None:
    """What's kept of a file (``key``) at a place, gone; and the place, if that was the last."""
    kept = by[at]
    kept.pop(key) if isinstance(kept, dict) else kept.discard(key)
    if not kept:
        del by[at]


def _alike(name: str, among: Iterable[str], share: float) -> set[str]:
    """The names at least so alike to one (``named``; all of the same numbers), itself too."""
    cutoff = 100 * share - 1e-9  # (0.55 times 100 is a little over 55)
    alike = process.extract(name, list(among), scorer=fuzz.ratio, score_cutoff=cutoff, limit=None)
    return {other for other, *_ in alike}
