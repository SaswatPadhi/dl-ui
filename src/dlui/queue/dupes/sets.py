"""Sets of copies, as the Duplicates window shows them: a file to keep, the best of its copies, and
those copies (``queue.dupes``).

Each of them is a copy of the one kept itself, not of another copy of it: whatever goes from a set,
what stays is like it. Files each like the next, the first and the last not (a burst's photos), are
so as many sets as that takes. No file kept is a copy of another that is; one that's a copy of two
of them is in both of their sets.

Files whose names alone are alike, so far (what one of them looks like isn't known yet), are
copies too, of which nothing's sure: which file is kept is told by the others, where there are any.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from dlui.alike import Likeness

# A file still to come is better than one that's downloaded if it's this many times as big, at
# least: else the one that's here is kept (sites' sizes are rounded, for one)
CLEARLY = 1.1


class File(NamedTuple):
    """What tells how good a file is, as far as it's known."""

    size: int | None
    pixels: int | None  # a picture's own
    here: bool  # downloaded
    name: str = ""
    checksum: str | None = None


@dataclass(frozen=True)
class Extra:
    """A file of a set, but the one kept."""

    key: str  # which file it is, as compared
    size: int | None
    overall: float | None  # how alike it is to the one kept (None: by their names alone, so far)
    # The first file of the set that's the same bytes, if one before it is: 0 is the one kept, 1
    # the first of these. (So it's one too many, whatever goes.)
    twin: int | None


@dataclass(frozen=True)
class CopySet:
    kept: str  # which file it is, as compared
    extras: tuple[Extra, ...]  # its copies, the best first


def sets_of(
    pairs: Mapping[str, Mapping[str, Likeness]],
    files: Mapping[str, File],
    groups: Mapping[str, Collection[str]] | None = None,
    apart: Collection[tuple[str, str]] = (),
    overall: Callable[[str, str], float] = lambda a, b: 1.0,
) -> list[CopySet]:
    """The sets that files (``files``: what's known of each) make by their copies (``pairs``, both
    ways: each file that has any, and how alike they are). Those of a file's group (``groups``) are
    copies of it too, all the same as it, too many to be in ``pairs`` (how alike they are:
    ``overall``); but those said not to be (``apart``: each pair, the lesser first)."""
    groups = groups or {}
    # The same bytes are the same picture: what's known of one's pixels is known of all of them, so
    # which of them is kept doesn't turn on which was looked at first
    pixels = {one.checksum: one.pixels for one in files.values() if one.checksum and one.pixels}
    files = {
        key: file._replace(pixels=pixels[file.checksum])
        if file.pixels is None and file.checksum in pixels
        else file
        for key, file in files.items()
    }

    def same(key: str, other: str) -> bool:
        return not apart or (min(key, other), max(key, other)) not in apart

    def mates(key: str) -> Iterator[str]:
        return (other for other in groups.get(key, ()) if other != key and same(key, other))

    def order(key: str) -> tuple[float, int, int, int, str]:
        """The biggest first (one that's here, as if CLEARLY as big as it is), then the one with
        the most pixels; then the one of the plainest name ("a.jpg", not "a (1).jpg")."""
        file = files[key]
        size = (file.size or 0) * (CLEARLY if file.here else 1)
        return -size, -(file.pixels or 0), len(file.name), len(key), key

    def best(keys: Collection[str]) -> str:
        """The one to keep: of those with the most pixels, or whose pixels aren't known, the first
        in that order."""
        most = max(files[key].pixels or 0 for key in keys)
        return min((key for key in keys if (files[key].pixels or most) == most), key=order)

    def kept(copies: Mapping[str, Collection[str]], left: set[str]) -> Iterator[str]:
        """The files to keep of those ``left``, each the best of itself and its ``copies`` left,
        till each of the others is a copy of one of them."""
        for first in sorted(left, key=order):
            while first in left:
                key, been = first, set()
                while key not in been:
                    been.add(key)
                    both = itertools.chain(copies.get(key, ()), mates(key))
                    key = best([key, *(other for other in both if other in left)])
                left.difference_update((key, *copies.get(key, ()), *mates(key)))
                yield key

    sure = {
        key: [other for other, likeness in found.items() if likeness.overall is not None]
        for key, found in pairs.items()
    }
    keep = list(kept(sure, {key for key, found in sure.items() if found} | groups.keys()))
    shown = {each for key in keep for each in (key, *pairs.get(key, ()), *mates(key))}
    keep += kept(pairs, pairs.keys() - shown)  # (by their names alone)

    sets = []
    for key in keep:
        mine = {**dict.fromkeys(mates(key)), **pairs.get(key, {})}
        extras, before = [], {key: 0}
        grouped = {files[key].checksum: [key]} if key in groups else {}  # (those before, by bytes)
        for other in sorted(mine, key=lambda k: (-(files[k].pixels or 0), *order(k))):
            exact = [
                before[k] for k, to in pairs.get(other, {}).items() if to.exact and k in before
            ]
            if other in groups and (checksum := files[other].checksum):
                first = (before[k] for k in grouped.setdefault(checksum, []) if same(k, other))
                exact += itertools.islice(first, 1)
                grouped[checksum].append(other)
            alike = overall(key, other) if (how := mine[other]) is None else how.overall
            extras.append(Extra(other, files[other].size, alike, min(exact, default=None)))
            before[other] = len(extras)
        sets.append(CopySet(key, tuple(extras)))
    return sets
