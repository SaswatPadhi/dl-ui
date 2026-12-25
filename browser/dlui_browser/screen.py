"""A run's display, as the person at it has it: what's on it, its mouse, its keyboard. Everything
done to a page is done here, by the X server's own events, so that it's a person's for the page
too (``isTrusted``); nothing tells Firefox that it's driven.
"""

from __future__ import annotations

import asyncio
import random
import time

from Xlib import XK, X, display, error
from Xlib.ext import xtest

from dlui_browser.desktops import Desktop

Box = tuple[int, int, int, int]  # x, y, width, height

LETTER = 0.008  # seconds between a link's letters, in the address bar (no page sees them)


class Screen:
    def __init__(self, name: str) -> None:
        self.x = display.Display(name)
        self.root = self.x.screen().root
        self.pressed = False
        self.at = (0, 0)

    def close(self) -> None:
        self.x.close()

    # --- its window -----------------------------------------------------------------------------

    async def window(self, desktop: Desktop, wait: float) -> None:
        """Firefox's window, once it's there, put where the desktop has it, with the keyboard."""
        until = time.monotonic() + wait
        while (window := self._window()) is None:
            if time.monotonic() > until:
                raise TimeoutError("Firefox showed no window")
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

    def _key(self, sym: int, *held: int) -> None:
        """A key by what it types (its keysym), with others held down."""
        code, level = next(iter(self.x.keysym_to_keycodes(sym)))
        codes = [self.x.keysym_to_keycode(k) for k in held]
        if level:
            codes.append(self.x.keysym_to_keycode(XK.XK_Shift_L))
        for down in codes:
            xtest.fake_input(self.x, X.KeyPress, down)
        xtest.fake_input(self.x, X.KeyPress, code)
        xtest.fake_input(self.x, X.KeyRelease, code)
        for up in reversed(codes):
            xtest.fake_input(self.x, X.KeyRelease, up)
        self.x.sync()

    async def open(self, link: str) -> None:
        """A link typed into the address bar: sent to Firefox any other way, its first request
        isn't one that a person made (it lacks ``Sec-Fetch-User``)."""
        self._key(ord("l"), XK.XK_Control_L)
        await asyncio.sleep(0.25)
        for letter in link:
            self._key(ord(letter))
            await asyncio.sleep(LETTER)
        self._key(XK.XK_Return)

    async def write(self, text: str, over: bool = False) -> None:
        """Text typed into the page, where its cursor is, at a person's pace (ASCII alone, whose
        letters are their own keysyms); ``over``: all that's in that field is marked first, so
        that it's in place of that."""
        keys = [(ord("a"), XK.XK_Control_L)] if over else []
        for key in [*keys, *((XK.XK_Return if t == "\n" else ord(t),) for t in text)]:
            self._key(*key)
            await asyncio.sleep(random.uniform(0.05, 0.16))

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

    async def press(self, x: int, y: int) -> None:
        """A click there, as long as one lasts."""
        self.point(x, y, False)
        await asyncio.sleep(random.uniform(0.04, 0.12))
        self.point(x, y, True)
        await asyncio.sleep(random.uniform(0.06, 0.14))
        self.point(x, y, False)

    # --- what's on it ---------------------------------------------------------------------------

    def look(self, box: Box) -> bytes:
        """A part of it: its pixels, blue, green, red and nothing, a byte each."""
        return self.root.get_image(*box, X.ZPixmap, 0xFFFFFFFF).data
