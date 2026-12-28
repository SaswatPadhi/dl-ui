"""A run's screen, for dl-ui to show as it changes (its Inspect), only while dl-ui watches it:
Firefox's window, bars and all, where it was put (its desktop's), not where its page says it is
(which came out wrong, the bars in it and the page's foot cut off). Where Firefox drew, as its
display says (DAMAGE), grabbed and set against what was sent last, in tiles of 64 px; those that
changed go to dl-ui as they are, with where the mouse is, on a socket of dl-ui's in the folder they
share. A frame at a time: the next once dl-ui says it has the last, and 30 a second at most. What a
frame is: docs/BROWSER.md, *Its screen*.

The grab is python-xlib's, a row of tiles at a time: at once, it reads a big image slowly (it joins
the pieces it gets over and over: 13 ms for a 1080p screen, 5 ms in rows). Shared memory would be
faster still, but the display's jail has none of System V's (dlui.jail.jailer).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time
from collections.abc import Callable, Iterable

from Xlib import X, display, error
from Xlib.ext import damage

log = logging.getLogger(__name__)

TILE = 64  # px, a tile's side: what's sent is the tiles that changed, as rectangles
EVERY = 1 / 30  # seconds at least from one frame to the next
NOWHERE = 0xFFFF  # where the mouse is, if that isn't known
GOT = b"\x01"  # what dl-ui says of each frame, once it has it

Box = tuple[int, int, int, int]  # x, y, width, height
Mouse = tuple[int, int, bool]  # where it is, and whether its button's down

# What ends it, but dl-ui closing its socket: the display gone (the run's over), or one that isn't
# as it should be
_GONE = (OSError, ValueError, error.DisplayError, error.XError, error.ConnectionClosedError)
_HEAD = struct.Struct("<HHHHBH")  # the screen's width and height, the mouse, and how many parts
_PART = struct.Struct("<HHHH")  # where a part is, and how big


def tiles(rects: Iterable[Box], width: int, height: int) -> set[tuple[int, int]]:
    """The tiles (row, column) that these rectangles touch, on a screen of that size."""
    found: set[tuple[int, int]] = set()
    for x, y, w, h in rects:
        left, top = max(0, x), max(0, y)
        right, bottom = min(width, x + w), min(height, y + h)
        if right <= left or bottom <= top:
            continue
        for row in range(top // TILE, (bottom - 1) // TILE + 1):
            found.update((row, column) for column in range(left // TILE, (right - 1) // TILE + 1))
    return found


def boxes(found: set[tuple[int, int]], width: int, height: int) -> list[Box]:
    """Those tiles as few rectangles: runs of them in each row, merged with the same run below."""
    out: list[Box] = []
    begun: dict[tuple[int, int], int] = {}  # a run (its first column, the one after): its 1st row
    rows = -(-height // TILE)
    for row in range(rows + 1):
        runs: list[tuple[int, int]] = []
        for column in sorted(column for r, column in found if r == row):
            if runs and runs[-1][1] == column:
                runs[-1] = (runs[-1][0], column + 1)
            else:
                runs.append((column, column + 1))
        for run in [run for run in begun if run not in runs]:
            first = begun.pop(run)
            x, y = run[0] * TILE, first * TILE
            out.append((x, y, min(width, run[1] * TILE) - x, min(height, row * TILE) - y))
        for run in runs:
            begun.setdefault(run, row)
    return out


def changed(
    shadow: bytearray, pixels: bytes, box: Box, width: int, everything: bool = False
) -> set[tuple[int, int]]:
    """The tiles of ``box`` whose ``pixels`` (its rows, as X has them: 4 bytes each) aren't as in
    ``shadow``, the whole screen as it was last sent; that, as they are now. ``everything``: all of
    them, as for dl-ui's first frame."""
    x, y, w, h = box
    stride, found = w * 4, set()
    columns = [(left, min(w, left + TILE)) for left in range(0, w, TILE)]
    for row in range(h):
        new = pixels[row * stride : (row + 1) * stride]
        at = ((y + row) * width + x) * 4
        if not everything and new == shadow[at : at + stride]:
            continue
        line = (y + row) // TILE
        for left, right in columns:
            tile = (line, (x + left) // TILE)
            if tile in found:
                continue
            if everything or new[left * 4 : right * 4] != shadow[at + left * 4 : at + right * 4]:
                found.add(tile)
        shadow[at : at + stride] = new
    return found


def cut(shadow: bytearray, box: Box, width: int) -> bytes:
    """A part of the screen, its rows one after another."""
    x, y, w, h = box
    starts = (((y + r) * width + x) * 4 for r in range(h))
    return b"".join(shadow[at : at + w * 4] for at in starts)


def frame(size: tuple[int, int], mouse: Mouse | None, parts: list[tuple[Box, bytes]]) -> bytes:
    """A frame, as dl-ui reads it: ``F``, how many bytes follow, the screen's size, the mouse, and
    each part that changed, where it is and its pixels."""
    mx, my, down = mouse if mouse else (NOWHERE, NOWHERE, False)
    said = [_HEAD.pack(*size, mx, my, down, len(parts))]
    for box, pixels in parts:
        said += [_PART.pack(*box), pixels]
    body = b"".join(said)
    return b"F" + struct.pack("<I", len(body)) + body


class Watch:
    """A run's screen, sent to dl-ui while it watches: ``name`` is its display's, ``mouse`` says
    where the mouse is on it, and ``part`` is what's sent of it (Firefox's window)."""

    def __init__(self, name: str, mouse: Callable[[], Mouse], part: Box) -> None:
        self.name, self.mouse, self.part = name, mouse, part
        self.shadow: bytearray | None = None  # what's sent, as it was last sent (None: not yet)
        self.at: Mouse | None = None  # the mouse on it, as it was last sent
        self.x: display.Display | None = None

    def open(self) -> None:
        """A connection of its own to the display, told of what's drawn on it."""
        self.x = display.Display(self.name)
        self.x.damage_query_version()  # (first, as the extension has it)
        self.root = self.x.screen().root
        self.root.damage_create(damage.DamageReportRawRectangles)
        self.drawn = self.x.extension_event.DamageNotify
        self.x.sync()

    def close(self) -> None:
        if self.x:
            with contextlib.suppress(Exception):  # (the display's gone first)
                self.x.close()

    def look(self) -> bytes | None:
        """What changed since the frame before, as the next one (None: nothing did)."""
        assert self.x
        drawn: list[Box] = []
        while self.x.pending_events():
            event = self.x.next_event()
            if event.type == self.drawn:
                area = event.area
                drawn.append((area.x, area.y, area.width, area.height))
        left, top, width, height = self.part
        if self.shadow is None:  # (all of it, the first time)
            self.shadow, everything = bytearray(width * height * 4), True
            drawn = [(0, 0, width, height)]
        else:  # (as it is on what's sent)
            everything = False
            drawn = [(x - left, y - top, w, h) for x, y, w, h in drawn]
        shadow = self.shadow
        mouse = self._mouse()
        if not drawn and mouse == self.at:
            return None
        found: set[tuple[int, int]] = set()
        for box in boxes(tiles(drawn, width, height), width, height):
            found |= self._changed(box, everything)
        parts = [(box, cut(shadow, box, width)) for box in boxes(found, width, height)]
        if not parts and mouse == self.at:
            return None
        self.at = mouse
        return frame((width, height), mouse, parts)

    def _mouse(self) -> Mouse | None:
        """Where the mouse is on what's sent (None: elsewhere)."""
        left, top, width, height = self.part
        x, y, down = self.mouse()
        x, y = x - left, y - top
        return (x, y, down) if 0 <= x < width and 0 <= y < height else None

    def _changed(self, box: Box, everything: bool) -> set[tuple[int, int]]:
        assert self.shadow is not None
        left, top, width, _ = self.part
        x, y, w, h = box
        found: set[tuple[int, int]] = set()
        for at in range(y, y + h, TILE):  # (a row of tiles at a time: see above)
            rows = min(TILE, y + h - at)
            pixels = self.root.get_image(left + x, top + at, w, rows, X.ZPixmap, 0xFFFFFFFF).data
            if len(pixels) != w * rows * 4:
                raise ValueError(f"its display has other pixels ({len(pixels)} B for {w}x{rows})")
            found |= changed(self.shadow, pixels, (x, at, w, rows), width, everything)
        return found

    async def send(self, path: str) -> None:
        """Frames to dl-ui's socket at ``path``, till dl-ui closes it, or the run ends."""
        try:
            reader, writer = await asyncio.open_unix_connection(path)
        except OSError as exc:  # (dl-ui has let go of it already)
            log.info("its screen can't be sent: %s", exc)
            return
        try:
            await asyncio.to_thread(self.open)
            began = 0.0
            while True:
                await asyncio.sleep(max(0.0, began + EVERY - time.monotonic()))
                if reader.at_eof():  # (it has let go of it, though nothing's changed to send)
                    return
                began = time.monotonic()  # (a frame's every 1/30 s at most, however long it takes)
                said = await asyncio.to_thread(self.look)
                if said is None:
                    continue
                writer.write(said)
                await writer.drain()
                if await reader.read(1) != GOT:  # (it has let go of it)
                    return
        except _GONE as exc:
            log.info("its screen isn't sent any more: %s", exc)
        finally:
            writer.close()
            await asyncio.to_thread(self.close)
