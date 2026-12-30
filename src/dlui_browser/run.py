"""One run: what happens in a browser of its own, for one link, from dl-ui's order till it knows
how it ended.

The extension says what's on the page, by the host's recipe (``extension/page.js``). It's done
here: buttons are pressed, by the display's mouse; the captcha is shown to the user (its part of
the display, and no other), and their finger moved on it. dl-ui is told how it ended once there's
nothing left of the browser.

A visit (``visit``) is to a site that checks who comes: once it's let in, it's over. Where all that
takes is a box ticked (*Verify you are human*), it's ticked here, once; what else there is to it is
the user's, as any captcha is.

A run that the recipe gets stuck in (``stuck``) has failed; or, if dl-ui says to hold it, it's the
user's to take over: dl-ui is told how it is, as it would be of its failure, and the browser waits,
till dl-ui ends it, for the user's hand, anywhere on its window (``mouse``, ``wheel``, ``key``,
``type``). Nothing of the recipe's is done from then on but what ends it: the file's request, or
the host's word that there's none.

A profile's browser (``browse``) is the user's from the start, at a blank page, till dl-ui ends
it: no recipe, no file, nothing but where they go and what they type, Firefox's address bar
among its text fields.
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
REST = 4  # looks in a row that find it as it was: it's come to rest (it turns a wheel as it works)
TICKING = 20  # seconds a visit has to be let in by its box, ticked here, till that's the user's
SETTLE = 0.1  # seconds after the user's mouse is moved, before it's pressed (50 ms will do)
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
        self._tick: tuple[int, int] | None = None  # where to tick a visit's, if it's a box to tick
        self._ticked = False
        self._rests = 0  # looks in a row that found it as it was
        self._tick_by = 0.0  # till when it's seen to here (0: it hasn't come yet)
        self._gone = 0.0  # when there was none any more
        self._hands = asyncio.Lock()  # one thing pressed or typed at a time
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._shown = asyncio.Event()  # its display's there
        self._watched: asyncio.Task | None = None  # its screen, sent to dl-ui
        self._stuck: dict | None = None  # how it failed, held for the user to take over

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
            ended = {"how": "failed", "why": str(exc) or "timed out"}
        except Exception as exc:
            log.exception("Run %s failed", self.order.run)
            ended = {"how": "failed", "why": f"{type(exc).__name__}: {exc}"}
        await self.unwatch()
        await asyncio.shield(self.browser.wipe())
        lasted = time.monotonic() - began
        how = f"{ended['how']} ({ended['why']})" if ended.get("why") else ended["how"]
        log.info("Run %s ended after %.0f s: %s", self.order.run, lasted, how)
        self.say("ended", **ended)

    def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()

    async def _browse(self) -> dict:
        """How it ended, as dl-ui is told (docs/BROWSER.md)."""
        await self.browser.start()
        self._shown.set()
        if self.order.link:
            await self.browser.screen.open(self.order.link)
        self.say("opened", desktop=dataclasses.asdict(self.browser.desktop))
        if self.order.browse:
            self._stuck = {"how": "browse"}  # (the user's, from the start)
            self._fields([])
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
            by = None if self._stuck else self._answer_by if self._captcha else until
            try:
                left = None if by is None else max(0, by - time.monotonic())
                said = await asyncio.wait_for(self.browser.heard.get(), left)
            except TimeoutError:
                if self._captcha:
                    return {"how": "late"}
                why = f"the host cannot be reached ({lost})" if lost else "the page is empty"
                return self._failed(why)
            if self._stuck:
                if (ended := self._yours(said)) is not None:
                    return ended
                continue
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
            elif "in" in said:
                return {"how": "in", **protocol.visited(said["in"])}
            elif said.get("ended") in ("limit", "gone", "refused"):
                return self._told(said)
            elif "stuck" in said:
                html = protocol.words(said.get("html"), 4 << 20)
                failed = self._failed(protocol.words(said["stuck"]), html=html)
                if not self.order.hold:
                    return failed
                self._asked(None)  # (a captcha that was there is the user's too, from now on)
                self._stuck = failed
                self.say("stuck", **{key: value for key, value in failed.items() if key != "how"})

    def _yours(self, said: dict) -> dict | None:
        """What the extension says while the run's held for the user, as they take it over: where
        the page's text fields are, and what ends it (how it ended, then)."""
        if "fields" in said:
            self._fields(said["fields"])
        elif "page" in said:
            self._at(said["page"])
        elif "title" in said:
            self.say("title", text=protocol.words(said["title"], 300))
        elif self.order.browse:  # (a file it'd save is stopped, as ever, but ends nothing)
            return None
        elif "in" in said:
            return {"how": "in", **protocol.visited(said["in"])}
        elif "link" in said:
            return {"how": "link", "link": protocol.link(said["link"])}
        elif said.get("ended") in ("limit", "gone", "refused"):
            return self._told(said)
        return None

    def _fields(self, given: object) -> None:
        """Where the page's text fields are, on its window, as dl-ui's told: in a profile's
        browser, its address bar first."""
        boxes = protocol.boxes(given, self.browser.desktop.window)
        if bar := self.browser.bar:
            boxes = [bar, *boxes][:32]
        self.say("fields", boxes=boxes)

    def _at(self, page: object) -> None:
        """At another page: nothing of the last one's is there any more."""
        page = page if isinstance(page, dict) else {}
        self._page = {key: protocol.words(page.get(key), 8000) for key in ("address", "title")}
        self._page["status"] = int(protocol.number(page.get("status"), 999)) or None
        self._asked(None)
        self._answer_by = None  # (another captcha has its own time)

    async def _press(self, given: object) -> None:
        if (spot := self._spot(given)) is None:
            raise Wrong("the extension returned no position to click")
        async with self._hands:
            await self.browser.screen.press(*spot)

    def _spot(self, given: object) -> tuple[int, int] | None:
        """A place on the display, as the extension says it; None if it isn't one."""
        if not isinstance(given, list) or len(given) != 2:
            return None
        width, height = self.browser.desktop.screen
        x, y = protocol.number(given[0], width - 1), protocol.number(given[1], height - 1)
        return int(x), int(y)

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
        self._tick = self._spot(said.get("tick")) if self.order.visit else None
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
        last = seen = None
        while True:
            await asyncio.sleep(LOOK)
            if (box := self._captcha) is None:
                last = seen = None
                continue
            pixels = self.browser.screen.look(box)
            self._rests = self._rests + 1 if (box, pixels) == seen else 0
            seen = (box, pixels)
            if (box, pixels) == last or (self._tick and await self._ticks(self._tick)):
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

    async def _ticks(self, spot: tuple[int, int]) -> bool:
        """A visit's box to tick, at ``spot``: whether that's seen to here, for now. At first it
        works by itself; once it rests, it's ticked, and works on. If it's there still as it rests
        again, or it's back, or this takes too long, it's the user's."""
        self._tick_by = self._tick_by or time.monotonic() + TICKING
        rests = self._rests >= REST
        if time.monotonic() > self._tick_by or (rests and self._ticked):
            self._tick_by = -1.0  # (theirs from now on)
            return False
        if rests:
            self._ticked, self._rests = True, -REST  # (it may take a moment to begin)
            async with self._hands:
                await self.browser.screen.press(*spot)
            self.say("pressed", step="the captcha box")
        return True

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

    # --- the user's hand, anywhere on its window, as they take it over ----------------------------

    def _on(self, x: object, y: object) -> tuple[int, int]:
        """A place on its window, as it's sent (``watch``), on the display: never out of it."""
        left, top, width, height = self.browser.desktop.window
        return left + int(protocol.number(x, width - 1)), top + int(protocol.number(y, height - 1))

    async def mouse(self, x: object, y: object, down: bool) -> None:
        """Their mouse, moved there, its button down or up. Before it's pressed, it's moved there
        (aside and back, if it's there already), and Firefox given a moment: a page that's new to
        the mouse takes no press that comes with its first move, nor one that comes with none."""
        async with self._hands:
            if not (self._stuck and (screen := self.browser.screen)):
                return
            spot = self._on(x, y)
            if down and not screen.pressed:
                if spot == screen.at:
                    screen.point(spot[0] - 1 if spot[0] else 1, spot[1], False)
                screen.point(*spot, False)
                await asyncio.sleep(SETTLE)
            screen.point(*spot, down)

    async def wheel(self, x: object, y: object, down: int, right: int) -> None:
        """Their wheel, turned there: so many clicks down (or up), and right (or left)."""
        async with self._hands:
            if self._stuck and (screen := self.browser.screen):
                await screen.wheel(*self._on(x, y), down, right)

    async def key(self, name: str, ctrl: bool, shift: bool) -> None:
        """A key they pressed (``protocol.key``)."""
        async with self._hands:
            if self._stuck and (screen := self.browser.screen):
                await screen.key(name, ctrl, shift)

    async def typed(self, text: str) -> None:
        """What they typed, where the page's cursor is."""
        async with self._hands:
            if self._stuck and (screen := self.browser.screen):
                await screen.write(text)
