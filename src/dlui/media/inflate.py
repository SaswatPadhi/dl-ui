"""Inflates a file that a zip deflated, for dl-ui (``dlui.media.unpack``), in a jail of its own:
run as

    python -I -S inflate.py

What to inflate comes on its input, a line of JSON: the zip's ``files`` (its volumes, in their
order) and how big each is (``sizes``), where in them, as if they were one, the file is (``at``),
how big it is ``packed``, and its ``size``. Then a line for each piece asked for: from where, and
how many bytes ("1048576 65536"), which are written to its output, all of them. It ends as its
input does, or where what's packed is damaged, or cut short.

As it goes, it keeps a place to go on from every STEP bytes (40 KB each), so that what's asked for
further back isn't inflated from the start again; twice as far apart each time there are PLACES.
"""

from __future__ import annotations

import bisect
import json
import os
import sys
import zlib
from itertools import accumulate

STEP = 16 << 20
PLACES = 1000
READ = 1 << 18  # packed bytes read at a time
MOST = 2 << 20  # bytes inflated at a time: a few packed ones may be hundreds of times as many


class Inflate:
    def __init__(self, files: list[str], sizes: list[int], at: int, packed: int, size: int) -> None:
        self.files, self.ends = files, list(accumulate(sizes))
        self.open = -1, -1  # (the volume read last, and its descriptor: there may be thousands)
        self.at, self.packed, self.size = at, packed, size
        # Places to go on from: how much is inflated there, how much of what's packed was read, and
        # the inflater as it was
        self.places = [(0, 0, zlib.decompressobj(-15))]
        self.step = STEP
        self.go(0)

    def go(self, n: int) -> None:
        """On from a place kept."""
        self.out, self.read, inflate = self.places[n]
        self.inflate = inflate.copy()
        self.left = b""  # (inflated already, and not asked for yet)

    def raw(self, size: int) -> bytes:
        """What's packed, on from where it is."""
        at = self.at + self.read
        n = bisect.bisect_right(self.ends, at)
        if n == len(self.ends) or self.read >= self.packed:
            return b""
        begins = self.ends[n - 1] if n else 0
        size = min(size, self.packed - self.read, self.ends[n] - at)
        if self.open[0] != n:
            if self.open[1] >= 0:
                os.close(self.open[1])
            self.open = n, os.open(self.files[n], os.O_RDONLY)
        got = os.pread(self.open[1], size, at - begins)
        self.read += len(got)
        return got

    def more(self) -> bytes:
        """What comes next, as much as a read of what's packed gives; nothing at its end."""
        while not self.inflate.eof:
            if self.out - self.places[-1][0] >= self.step and not self.inflate.unconsumed_tail:
                self.places.append((self.out, self.read, self.inflate.copy()))
                if len(self.places) > PLACES:
                    self.places, self.step = self.places[::2], 2 * self.step
            raw = self.inflate.unconsumed_tail or self.raw(READ)
            got = self.inflate.decompress(raw, MOST)
            self.out += len(got)
            if got or not raw:
                return got
        return b""

    def piece(self, start: int, size: int) -> bytes:
        """``size`` bytes from ``start``; fewer where it ends."""
        nearest = bisect.bisect_right([place[0] for place in self.places], start) - 1
        if start < self.out - len(self.left) or self.places[nearest][0] > self.out:
            self.go(nearest)
        found = bytearray()
        while len(found) < size:
            if not self.left and not (left := self.more()):
                break
            self.left = self.left or left
            before = start + len(found) - (self.out - len(self.left))  # (of it, not wanted)
            part = self.left[before : before + size - len(found)]
            found += part
            self.left = self.left[before + len(part) :]
        return bytes(found)


def main() -> None:
    asked, out = sys.stdin.buffer, sys.stdout.buffer
    inflate = Inflate(**json.loads(asked.readline()))
    for line in asked:
        start, size = map(int, line.split())
        try:
            piece = inflate.piece(start, min(size, inflate.size - start))
        except zlib.error:
            return
        out.write(piece)
        out.flush()
        if len(piece) < size:
            return


if __name__ == "__main__":
    main()
