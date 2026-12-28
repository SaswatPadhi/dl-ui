"""One run: what happens in a browser of its own, for one link, from dl-ui's order till it knows
how it ended.

The extension says what's on the page, by the host's recipe (``extension/page.js``). It's done
here: buttons are pressed, by the display's mouse; the captcha is shown to the user (its part of
the display, and no other), and their finger moved on it. dl-ui is told how it ended once there's
nothing left of the browser.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import time
from collections.abc import Callable

from dlui_browser import protocol
from dlui_browser.browser import Browser
from dlui_browser.picture import png
from dlui_browser.protocol import Order, Wrong
from dlui_browser.watch import Watch

log = logging.getLogger(__name__)

SILENCE = 120  # seconds the page may say nothing (longer than page.js's own PATIENCE)
ANSWER = 900  # seconds a captcha waits for the user, where its host doesn't say
LONGEST = 2 * 3600  # seconds a run may last
LOOK = 0.25  # seconds between two looks at the captcha
ANOTHER = 5  # seconds without any, from which on the next is another, with its own time
WEEK = 7 * 86400


class Run:
    def __init__(
        self,
        order: Order,
        slot: int,
        say: Callable[[dict], bool],
        hears: tuple[int, ...] = (),
    ) -> None:
        self.order = order
        self.browser = Browser(order, slot, hears)
        self._say = say
        self._page: dict = {}  # the page it's at: its address, its title, its status
        self._captcha: tuple[int, int, int, int] | None = None  # where it is on the display
        self._typing = False  # whether it has a field to type in
        self._filled = False  # and whether there's something in that
        self._answer_by: float | None = None  # when it's too late to answer it
        self._gone = 0.0  # when there was none any more
        self._hands = asyncio.Lock()  # one thing pressed or typed at a time
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._shown = asyncio.Event()  # its display's there
        self._watched: asyncio.Task | None = None  # its screen, sent to dl-ui

    def say(self, what: str, **more) -> bool:
        return self._say({"say": what, "run": self.order.run, **more})

    async def go(self) -> None:
        began = time.monotonic()
        self._task = asyncio.create_task(self._browse())
        if self._stopped:  # (before it began)
            self._task.cancel()
        try:
            ended = await asyncio.wait_for(self._task, LONGEST)
        except asyncio.CancelledError:
            ended = {"how": "stopped"}
        except (Wrong, RuntimeError, OSError) as exc:  # (a time-out is an OSError)
            ended = {"how": "failed", "why": str(exc) or "it took too long"}
        except Exception as exc:
            log.exception("run %s", self.order.run)
            ended = {"how": "failed", "why": f"{type(exc).__name__}: {exc}"}
        await self.unwatch()
        await asyncio.shield(self.browser.wipe())
        lasted = time.monotonic() - began
        log.info("run %s ended after %.0f s: %s", self.order.run, lasted, ended["how"])
        self.say("ended", **ended)

    def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()

    async def _browse(self) -> dict:
        """How it ended, as dl-ui is told (docs/BROWSER.md)."""
        await self.browser.start()
        self._shown.set()
        await self.browser.screen.open(self.order.link)
        self.say("opened", desktop=dataclasses.asdict(self.browser.desktop))
        # (the last two end only by going wrong)
        parts = (self._follow(), self._show(), self.browser.broken())
        tasks = [asyncio.create_task(part) for part in parts]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            return done.pop().result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _follow(self) -> dict:
        """What the extension says, one thing after another, up to what ends it."""
        until, lost = time.monotonic() + SILENCE, None
        while True:
            by = self._answer_by if self._captcha else until
            try:
                left = max(0, by - time.monotonic())
                said = await asyncio.wait_for(self.browser.heard.get(), left)
            except TimeoutError:
                if self._captcha:
                    return {"how": "late"}
                why = f"its host can't be reached ({lost})" if lost else "its page says nothing"
                return self._failed(why)
            wait, lost = protocol.number(said.get("wait"), WEEK), None
            until = time.monotonic() + SILENCE + wait
            if "pressed" in said:
                self.say("pressed", step=protocol.words(said["pressed"], 100))
            if wait:  # (that a button started, or the page itself)
                self.say("wait", seconds=wait, alone=said.get("alone") is True)
            if "page" in said:
                self._at(said["page"])
            elif "title" in said:
                self.say("title", text=protocol.words(said["title"], 300))
            elif "press" in said:
                await self._press(said["press"])
            elif "captcha" in said:
                self._asked(said["captcha"])
            elif "solved" in said:
                self._asked(None)
                self._answer_by = None
            elif "lost" in said:  # (another try may follow, say without TLS)
                until, lost = time.monotonic() + 5, protocol.words(said["lost"], 100)
            elif "link" in said:
                return {"how": "link", "link": protocol.link(said["link"])}
            elif said.get("ended") in ("limit", "gone", "refused"):
                return self._told(said)
            elif "stuck" in said:
                html = protocol.words(said.get("html"), 4 << 20)
                return self._failed(protocol.words(said["stuck"]), html=html)

    def _at(self, page: object) -> None:
        """At another page: nothing of the last one's is there any more."""
        page = page if isinstance(page, dict) else {}
        self._page = {key: protocol.words(page.get(key), 8000) for key in ("address", "title")}
        self._page["status"] = int(protocol.number(page.get("status"), 999)) or None
        self._asked(None)
        self._answer_by = None  # (another captcha has its own time)

    async def _press(self, spot: object) -> None:
        if not isinstance(spot, list) or len(spot) != 2:
            raise Wrong("the extension said nowhere to press")
        width, height = self.browser.desktop.screen
        x, y = protocol.number(spot[0], width - 1), protocol.number(spot[1], height - 1)
        async with self._hands:
            await self.browser.screen.press(int(x), int(y))

    def _told(self, said: dict) -> dict:
        """In the host's own words, why there's no file: not now (a limit), or not at all."""
        ended = {"how": said["ended"], "text": protocol.words(said.get("text"))}
        if ended["how"] == "limit":
            ended["seconds"] = protocol.number(said.get("seconds"), WEEK) or None
        return ended

    def _failed(self, why: str | None, **more) -> dict:
        """With the page as it was: a recipe is mended by it."""
        size = self.browser.desktop.screen
        picture = png(self.browser.screen.look((0, 0, *size)), *size)
        shown = base64.b64encode(picture).decode()
        return {"how": "failed", "why": why, "page": self._page, "picture": shown, **more}

    # --- the captcha ----------------------------------------------------------------------------

    def _asked(self, where: object) -> None:
        """A captcha is there, or another part of it (a challenge it opened), or none any more."""
        before, self._captcha = self._captcha, protocol.box(where, self.browser.desktop.screen)
        said = where if isinstance(where, dict) else {}
        self._typing, self._filled = (said.get(key) is True for key in ("typing", "filled"))
        if before and not self._captcha:
            self._gone = time.monotonic()
            if self.browser.screen:
                self.browser.screen.release()  # (the user's finger may be down on it still)
            self.say("captcha", picture=None)
        elif self._captcha and not before and time.monotonic() - self._gone > ANOTHER:
            self._answer_by = None  # (another one: not the same, drawn again)
        if self._captcha and self._answer_by is None:
            within = self.order.recipe["captcha"]["within"] or ANSWER
            self._answer_by = time.monotonic() + within

    async def _show(self) -> None:
        """Its picture, each time it changes."""
        limited = self.order.recipe["captcha"]["within"] is not None
        last = None
        while True:
            await asyncio.sleep(LOOK)
            if (box := self._captcha) is None:
                last = None
                continue
            pixels = self.browser.screen.look(box)
            if (box, pixels) == last:
                continue
            _, _, width, height = box
            picture = await asyncio.to_thread(png, pixels, width, height)
            left = max(0, round((self._answer_by or 0) - time.monotonic())) if limited else None
            if box == self._captcha and self.say(
                "captcha",
                picture=base64.b64encode(picture).decode(),
                width=width,
                height=height,
                typing=self._typing,
                seconds=left,
            ):
                last = (box, pixels)

    # --- its screen, as dl-ui shows it ------------------------------------------------------------

    def watch(self, path: str) -> None:
        """Its screen, to dl-ui's socket at ``path``, from its display's first frame on (in place of
        one it's sent to already)."""
        if self._watched:
            self._watched.cancel()
        self._watched = asyncio.create_task(self._watch(path))

    async def _watch(self, path: str) -> None:
        await self._shown.wait()
        if (screen := self.browser.screen) is None:  # (gone again)
            return
        mouse = lambda: (*screen.at, screen.pressed)  # noqa: E731
        await Watch(f":{self.browser.slot}", mouse, self.browser.desktop.window).send(path)

    async def unwatch(self) -> None:
        """No more of its screen."""
        if watched := self._watched:
            watched.cancel()
            await asyncio.gather(watched, return_exceptions=True)

    async def point(self, x: object, y: object, down: bool) -> None:
        """The user's finger, on its picture: never out of it. (After what's typed before.)"""
        async with self._hands:
            if self._captcha:
                left, top, width, height = self._captcha
                across, along = protocol.number(x, width - 1), protocol.number(y, height - 1)
                self.browser.screen.point(left + int(across), top + int(along), down)

    async def write(self, text: str) -> None:
        """What they typed, into its field (which they've tapped), in place of what's in it."""
        async with self._hands:
            if self._captcha and self._typing:  # (still)
                await self.browser.screen.write(text, over=self._filled)
                self._filled = True
