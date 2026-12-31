"""A browser's screen, as pages show it (Inspect): the container sends it as it changes, on a socket
of dl-ui's in the folder they share, a frame at a time (docs/BROWSER.md, *Its screen*). It's kept
whole here, and each page that watches it is sent what changed since it was sent anything last, as
JPEGs (made in a jail of their own: ``jpegs.py``): a page that's slow to take them gets fewer
frames, never older ones, and dl-ui doesn't wait for it. What the container sends is its word: each
frame is checked before it's taken.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import struct
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from dlui.jail import sandbox
from dlui.proxies import scrubbed_env

log = logging.getLogger(__name__)

TILE = 64  # px, a tile's side: what's sent is the tiles that changed, as rectangles
QUALITY = 75  # of the JPEGs, if a page doesn't say (1 to 95: Pillow's)
SIDE = 8192  # px, the most a screen's side may be
LONGEST = SIDE * SIDE * 4 + (1 << 20)  # bytes a frame may be
FIRST = 15  # seconds the container has to begin sending, told to
STILL = 30  # seconds without anything new to send, till a page is sent something all the same
NOWHERE = 0xFFFF  # where the mouse is, if that isn't known
GOT = b"\x01"

Box = tuple[int, int, int, int]  # x, y, width, height
Mouse = tuple[int, int, bool]

_HEAD = struct.Struct("<HHHHBH")  # the screen's width and height, the mouse, how many parts
_PART = struct.Struct("<HHHH")  # where a part is, and how big
_SIZE = struct.Struct("<HH")
_SHOWN = struct.Struct("<HHBH")  # to a page: the mouse, and how many parts
_JPEG = struct.Struct("<HHHHI")  # where a part is, how big, and its JPEG's length
_LENGTH = struct.Struct("<I")
_COUNT = struct.Struct("<H")
_ASKED = struct.Struct("<HHB")  # a part, to the encoder: its width and height, and its quality
_JPEGS = Path(__file__).with_name("jpegs.py")


class Wrong(ValueError):
    """A frame that isn't as docs/BROWSER.md has it."""


def tiles(boxes: list[Box]) -> set[tuple[int, int]]:
    """The tiles (row, column) of these parts of the screen."""
    found: set[tuple[int, int]] = set()
    for x, y, w, h in boxes:
        for row in range(y // TILE, (y + h - 1) // TILE + 1):
            found.update((row, column) for column in range(x // TILE, (x + w - 1) // TILE + 1))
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


def cut(pixels: bytearray, box: Box, width: int) -> bytes:
    """A part of the screen, its rows one after another."""
    x, y, w, h = box
    starts = (((y + r) * width + x) * 4 for r in range(h))
    return b"".join(pixels[at : at + w * 4] for at in starts)


class Lost(Exception):
    """The JPEGs' encoder died (of a part of the screen, say)."""


class Encoder:
    """What makes a screen's JPEGs: a jail of its own, which reaches nothing (``jpegs.py``), started
    as it's first needed, a part at a time. One left between a part and its JPEG (the page that
    waited for it gone) is stopped: the next part has another."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._turn = asyncio.Lock()

    async def jpegs(self, parts: list[tuple[Box, bytes]], quality: int) -> list[tuple[Box, bytes]]:
        """Parts of the screen (as X has them: blue, green, red and nothing, a byte each), as
        JPEGs of that quality."""
        async with self._turn:
            proc = self._proc or await self._start()
            assert proc.stdin and proc.stdout and proc.stderr
            out = []
            try:
                for box, raw in parts:
                    proc.stdin.write(_ASKED.pack(*box[2:], quality))
                    proc.stdin.write(raw)
                    await proc.stdin.drain()
                    (length,) = _LENGTH.unpack(await proc.stdout.readexactly(_LENGTH.size))
                    out.append((box, await proc.stdout.readexactly(length)))
            except (OSError, EOFError) as exc:  # (it died: IncompleteReadError's an EOFError)
                self.close()
                said = (await proc.stderr.read()).decode(errors="replace").strip()
                why = said.splitlines()[-1][:300] if said else f"exit code {await proc.wait()}"
                raise Lost(why) from exc
            except BaseException:  # (cancelled, maybe between a part and its JPEG)
                self.close()
                raise
            return out

    async def _start(self) -> asyncio.subprocess.Process:
        jail = sandbox.Jail(to=frozenset(), what="a browser's screen's JPEG encoder")
        try:
            self._proc = await sandbox.spawn(
                [sys.executable, "-I", str(_JPEGS)],
                jail,
                env=scrubbed_env(dict(os.environ)),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise Lost(f"it couldn't start: {exc}") from exc
        return self._proc

    def close(self) -> None:
        """Stopped, if it's running (and started anew if it's needed)."""
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()


class Screen:
    """A run's screen while pages watch it: the socket its container sends it to, and the screen
    as it is (``pixels``, of ``size``), with where the mouse is."""

    def __init__(self, folder: Path, run: str, say: Callable[..., bool]) -> None:
        self.path = folder / f"{run}.screen.sock"
        self.run, self.say = run, say
        self.size: tuple[int, int] | None = None
        self.pixels = bytearray()
        self.mouse: Mouse | None = None
        self.watchers: set[Watcher] = set()
        self.encoder = Encoder()
        self.over = False  # nothing more comes: the browser's closed, or what it sent was wrong
        self.typed: list[Box] = []  # where its page's text fields are (a stuck one's, taken over)
        self.marks: list[dict[str, Any]] = []  # and what's to be outlined on that
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._late: asyncio.TimerHandle | None = None

    async def start(self) -> None:
        """Ready for its frames, and the container told to send them."""
        with contextlib.suppress(OSError):
            self.path.unlink()  # (a run's of before, if any)
        self._server = await asyncio.start_unix_server(self._serve, str(self.path))
        self.path.chmod(0o666)  # (the container's user is another)
        self._late = asyncio.get_running_loop().call_later(FIRST, self._too_late)
        if not self.say(do="watch", run=self.run, screen=self.path.name):  # (it has just gone)
            self.end()

    def _too_late(self) -> None:
        if self._writer is None:
            log.warning("Run %s: the browser sent no screen", self.run)
            self.end()

    def end(self) -> None:
        """Nothing more of it: those that watch it are told, once they have what's come."""
        if self.over:
            return
        self.over = True
        if self._late:
            self._late.cancel()
        if self._server:
            self._server.close()
        if self._writer:
            self._writer.close()
        with contextlib.suppress(OSError):
            self.path.unlink()
        for watcher in self.watchers:
            watcher.wake.set()

    # --- what the container sends -------------------------------------------------------------

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._writer is not None or self.over:  # (one at a time: the container's)
            writer.close()
            return
        self._writer = writer
        try:
            while True:
                head = await reader.readexactly(5)
                (length,) = struct.unpack("<I", head[1:])
                if head[:1] != b"F" or length > LONGEST:
                    raise Wrong(f"not a frame ({head[:1]!r}, {length} bytes)")
                changed = self.take(await reader.readexactly(length))  # (a few ms, at most)
                for watcher in self.watchers:
                    watcher.dirty |= changed
                    watcher.wake.set()
                writer.write(GOT)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Wrong as exc:
            log.warning("Run %s: the browser sent an invalid screen: %s", self.run, exc)
        finally:
            self.end()

    def take(self, body: bytes) -> set[tuple[int, int]]:
        """A frame, put on the screen as it's kept; the tiles it changed."""
        if len(body) < _HEAD.size:
            raise Wrong("truncated frame")
        width, height, mx, my, down, count = _HEAD.unpack_from(body)
        if not (0 < width <= SIDE and 0 < height <= SIDE):
            raise Wrong(f"invalid screen size {width}×{height}")
        if count > -(-width // TILE) * -(-height // TILE):
            raise Wrong(f"{count} parts")
        resized = self.size != (width, height)
        if resized:
            self.size, self.pixels = (width, height), bytearray(width * height * 4)
        at, changed = _HEAD.size, []
        for _ in range(count):
            if at + _PART.size > len(body):
                raise Wrong("truncated frame")
            x, y, w, h = _PART.unpack_from(body, at)
            at += _PART.size
            if not (w and h and x + w <= width and y + h <= height):
                raise Wrong(f"region outside the screen: {w}×{h} at {x}, {y}")
            if at + w * h * 4 > len(body):
                raise Wrong("truncated frame")
            for row in range(h):
                start = ((y + row) * width + x) * 4
                self.pixels[start : start + w * 4] = body[at : at + w * 4]
                at += w * 4
            changed.append((x, y, w, h))
        if at != len(body):
            raise Wrong(f"{len(body) - at} extra bytes after the regions")
        known = mx < width and my < height
        self.mouse = (mx, my, bool(down)) if known else None
        return tiles([(0, 0, width, height)] if resized else changed)

    # --- those that watch it ------------------------------------------------------------------

    def join(self, quality: int = QUALITY, fields: bool = False) -> Watcher:
        """A page that watches it, sent JPEGs of that quality (and with ``fields``, where its
        page's text fields are, and what's to be outlined on it)."""
        watcher = Watcher(self, quality, fields)
        self.watchers.add(watcher)
        if self.size:  # (all of it, at once)
            watcher.dirty = tiles([(0, 0, *self.size)])
        if self.size or self.typed or self.marks:
            watcher.wake.set()
        return watcher

    def type_at(self, boxes: list[Box]) -> None:
        """Where its page's text fields are now: told to the pages that asked."""
        self.typed = boxes
        for watcher in self.watchers:
            watcher.wake.set()

    def mark_at(self, marks: list[dict[str, Any]]) -> None:
        """What's to be outlined on its page now (each ``as``: "count", its countdown; "limit" or
        "gone", what may be its host's, or say that there's no file): told to them too."""
        self.marks = marks
        for watcher in self.watchers:
            watcher.wake.set()

    def leave(self, watcher: Watcher) -> None:
        self.watchers.discard(watcher)
        if not self.watchers:
            self.encoder.close()


class Watcher:
    """A page that watches a screen: what's to be sent to it, as JPEGs of its ``quality``, and
    (``fields``) where the page's text fields are, and what's to be outlined on it."""

    def __init__(self, screen: Screen, quality: int, fields: bool = False) -> None:
        self.screen, self.quality, self.fields = screen, quality, fields
        self.dirty: set[tuple[int, int]] = set()  # tiles changed since it was sent them
        self.wake = asyncio.Event()
        self._size: tuple[int, int] | None = None  # as it was told
        self._mouse: Mouse | None = None
        self._typed: list[Box] = []
        self._marks: list[dict[str, Any]] = []

    async def said(self) -> AsyncIterator[bytes]:
        """What the page is sent, as docs/API.md has it: ``S`` and the screen's size, first and
        as it changes; ``T``, where its page's text fields are, and ``M``, what's to be outlined
        on it, as that changes, if it asked; ``F`` for each frame, the mouse and the parts that
        changed (JPEGs); ``E`` once the browser's closed."""
        screen = self.screen
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), STILL)
            except TimeoutError:  # (said again, for one that has gone without a word to be noticed)
                if self._size:
                    yield b"S" + _SIZE.pack(*self._size)
                continue
            self.wake.clear()
            if screen.size and screen.size != self._size:
                self._size = screen.size
                yield b"S" + _SIZE.pack(*screen.size)
            if self.fields and screen.typed != self._typed:
                self._typed = typed = screen.typed
                yield b"T" + _COUNT.pack(len(typed)) + b"".join(_PART.pack(*box) for box in typed)
            if self.fields and screen.marks != self._marks:
                self._marks = marks = screen.marks
                told = json.dumps(marks).encode()
                yield b"M" + _LENGTH.pack(len(told)) + told
            if screen.size != self._size:  # (another came as that was sent: it's told first)
                continue
            if screen.size and (self.dirty or screen.mouse != self._mouse):
                found, self.dirty = self.dirty, set()
                width, pixels = screen.size[0], screen.pixels
                parts = [(box, cut(pixels, box, width)) for box in boxes(found, *screen.size)]
                try:
                    shown = await screen.encoder.jpegs(parts, self.quality)  # (copies: it changes)
                except Lost as exc:
                    log.warning("Run %s: cannot show the screen: %s", screen.run, exc)
                    screen.end()
                    yield b"E"
                    return
                self._mouse = mouse = screen.mouse
                mx, my, down = mouse if mouse else (NOWHERE, NOWHERE, False)
                said = [b"F", _SHOWN.pack(mx, my, down, len(shown))]
                for box, jpeg in shown:
                    said += [_JPEG.pack(*box, len(jpeg)), jpeg]
                yield b"".join(said)
            if screen.over and not self.dirty:
                yield b"E"
                return
