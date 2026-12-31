"""A run's display, as the person at it has it: what's on it, its mouse, its keyboard. Everything
done to a page is done here, by the X server's own events, so that it's a person's for the page
too (``isTrusted``); nothing tells Firefox that it's driven.
"""

from __future__ import annotations

import asyncio
import math
import random
import time

from Xlib import XK, X, display, error
from Xlib.ext import xtest

from dlui_browser.desktops import Desktop
from dlui_browser.protocol import KEYS

Box = tuple[int, int, int, int]  # x, y, width, height

LETTER = 0.008  # seconds between a link's letters, in the address bar (no page sees them)


def _curve(
    start: tuple[int, int], end: tuple[int, int], chance: random.Random | None = None
) -> list[tuple[int, int]]:
    """A hand's path from ``start`` to ``end``: a gentle curve, faster in the middle, ending on
    ``end``."""
    rng = chance or random
    dx, dy = end[0] - start[0], end[1] - start[1]
    dist = math.hypot(dx, dy)
    if dist < 2:
        return [end]
    along = rng.uniform(0.35, 0.65)
    bend = rng.choice((-1, 1)) * rng.uniform(0.06, 0.22) if dist >= 20 else rng.uniform(-0.15, 0.15)
    cx = start[0] + dx * along - dy * bend
    cy = start[1] + dy * along + dx * bend
    steps = max(8, min(28, int(dist / 25) + rng.randint(6, 10)))
    points: list[tuple[int, int]] = []
    for i in range(1, steps + 1):
        t = i / steps
        u = t * t * (3 - 2 * t)  # smoothstep: slow at the ends, faster in the middle
        inv = 1 - u
        px = inv * inv * start[0] + 2 * inv * u * cx + u * u * end[0]
        py = inv * inv * start[1] + 2 * inv * u * cy + u * u * end[1]
        if i < steps:
            spot = (
                max(0, round(px + rng.uniform(-1.2, 1.2))),
                max(0, round(py + rng.uniform(-1.2, 1.2))),
            )
        else:
            spot = end
        if not points or spot != points[-1]:
            points.append(spot)
    return points


class Screen:
    def __init__(self, name: str) -> None:
        self.x = display.Display(name)
        self.root = self.x.screen().root
        self.pressed = False
        there = self.root.query_pointer()  # (in its middle, at first)
        self.at = (there.root_x, there.root_y)

    def close(self) -> None:
        self.x.close()

    # --- its window -----------------------------------------------------------------------------

    async def window(self, desktop: Desktop, wait: float) -> None:
        """Firefox's window, once it's there, put where the desktop has it, with the keyboard."""
        until = time.monotonic() + wait
        while (window := self._window()) is None:
            if time.monotonic() > until:
                raise TimeoutError("Firefox did not show a window")
            await asyncio.sleep(0.05)
        x, y, width, height = desktop.window
        window.configure(x=x, y=y, width=width, height=height)
        window.set_input_focus(X.RevertToParent, X.CurrentTime)
        self.x.sync()

    def _window(self):
        for window in self.root.query_tree().children:
            try:
                size = window.get_geometry()
                if window.get_attributes().map_state == X.IsViewable and size.width > 600:
                    return window
            except error.XError:  # (gone since)
                continue
        return None

    # --- the keyboard ---------------------------------------------------------------------------

    async def _key(self, sym: int, *held: int, hold: float = 0) -> None:
        """A key by what it types (its keysym), with others held down, held for ``hold`` s."""
        code, level = next(iter(self.x.keysym_to_keycodes(sym)))
        codes = [self.x.keysym_to_keycode(k) for k in held]
        if level:
            codes.append(self.x.keysym_to_keycode(XK.XK_Shift_L))
        for down in codes:
            xtest.fake_input(self.x, X.KeyPress, down)
        xtest.fake_input(self.x, X.KeyPress, code)
        try:
            if hold > 0:
                self.x.sync()
                await asyncio.sleep(hold)
        finally:
            xtest.fake_input(self.x, X.KeyRelease, code)
            for up in reversed(codes):
                xtest.fake_input(self.x, X.KeyRelease, up)
            self.x.sync()

    async def open(self, link: str) -> None:
        """A link typed into the address bar: sent to Firefox any other way, its first request
        isn't one that a person made (it lacks ``Sec-Fetch-User``)."""
        await self._key(ord("l"), XK.XK_Control_L)
        await asyncio.sleep(0.25)
        for letter in link:
            await self._key(ord(letter))
            await asyncio.sleep(LETTER)
        await self._key(XK.XK_Return)

    async def key(self, name: str, ctrl: bool = False, shift: bool = False) -> None:
        """A key that the user pressed, held as long as a person's is: by its name
        (``protocol.KEYS``, or a letter's own), with Ctrl, or Shift, held down (Shift for a named
        key: a letter has its own)."""
        sym = XK.string_to_keysym(KEYS[name]) if name in KEYS else ord(name)
        held = [XK.XK_Control_L] if ctrl else []
        if shift and name in KEYS:
            held.append(XK.XK_Shift_L)
        await self._key(sym, *held, hold=random.uniform(0.03, 0.08))

    async def back(self) -> None:
        """Back to the page before, by the keyboard: Firefox passes over those that nobody touched,
        however many an ad makes. What an ad says over itself (``alert``) is put away first."""
        for key in ((XK.XK_Escape,), (XK.XK_Left, XK.XK_Alt_L)):
            await self._key(*key, hold=random.uniform(0.03, 0.08))
            await asyncio.sleep(random.uniform(0.2, 0.4))

    async def write(self, text: str, over: bool = False) -> None:
        """Text typed into the page, where its cursor is, at a person's pace (ASCII alone, whose
        letters are their own keysyms); ``over``: all that's in that field is marked first, so
        that it's in place of that."""
        keys = [(ord("a"), XK.XK_Control_L)] if over else []
        for key in [*keys, *((XK.XK_Return if t == "\n" else ord(t),) for t in text)]:
            await self._key(*key, hold=random.uniform(0.035, 0.095))
            await asyncio.sleep(random.uniform(0.03, 0.12))

    # --- the mouse ------------------------------------------------------------------------------

    def point(self, x: int, y: int, down: bool) -> None:
        """The mouse, moved there, its button down or up."""
        self.at = (x, y)
        xtest.fake_input(self.x, X.MotionNotify, 0, x=x, y=y)
        if down != self.pressed:
            xtest.fake_input(self.x, X.ButtonPress if down else X.ButtonRelease, 1)
            self.pressed = down
        self.x.sync()

    def release(self) -> None:
        """Its button up, if it's down, where it is."""
        if self.pressed:
            self.point(*self.at, False)

    async def wheel(self, x: int, y: int, down: int, right: int) -> None:
        """Its wheel, turned there: so many clicks down (up, if fewer than none), then right."""
        self.point(x, y, self.pressed)
        for clicks, ahead, back in ((down, 5, 4), (right, 7, 6)):
            for _ in range(abs(clicks)):
                button = ahead if clicks > 0 else back
                xtest.fake_input(self.x, X.ButtonPress, button)
                xtest.fake_input(self.x, X.ButtonRelease, button)
                self.x.sync()
                await asyncio.sleep(random.uniform(0.01, 0.02))

    async def glide(self, x: int, y: int) -> None:
        """Move there as a hand would: along a gentle curve, then a moment's pause."""
        for px, py in _curve(self.at, (x, y)):
            self.point(px, py, False)
            await asyncio.sleep(random.uniform(0.008, 0.018))
        await asyncio.sleep(random.uniform(0.04, 0.12))

    async def press(self, x: int, y: int) -> None:
        """Move there as a hand would, then click, as long as one lasts."""
        await self.glide(x, y)
        self.point(x, y, True)
        try:
            await asyncio.sleep(random.uniform(0.06, 0.14))
        finally:
            self.release()

    # --- what's on it ---------------------------------------------------------------------------

    def look(self, box: Box) -> bytes:
        """A part of it: its pixels, blue, green, red and nothing, a byte each."""
        return self.root.get_image(*box, X.ZPixmap, 0xFFFFFFFF).data
