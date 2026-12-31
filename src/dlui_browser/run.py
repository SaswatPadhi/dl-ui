"""One run: what happens in a browser of its own, for one link, from dl-ui's order till it knows
how it ended.

The extension says what's on the page, by the host's plugin (``extension/page.js``). It's done
here: buttons are pressed, by the display's mouse; the captcha is shown to the user (its part of
the display, and no other), and their finger moved on it. dl-ui is told how it ended once there's
nothing left of the browser.

A run that the plugin gets stuck in (``stuck``) has failed; or, if dl-ui says to hold it, it's the
user's to take over: dl-ui is told how it is, as it would be of its failure, and the browser waits,
till dl-ui ends it, for the user's hand, anywhere on its window (``mouse``, ``wheel``, ``key``,
``type``). Nothing of the plugin's is done from then on but what ends it: the file's request, or
the host's word that there's none. A run without a plugin is theirs from the start.

What happens in a run is recorded (``extension/record.js``), and dl-ui told as it does (``seen``),
for a plugin to be made of what the user did, and for plugins to be tried on it.

A profile's browser (``browse``) is the user's from the start too, at a blank page, till dl-ui
ends it: no plugin, no file, nothing but where they go and what they type, Firefox's address bar
among its text fields.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import time
from collections.abc import Callable, Coroutine

from dlui_browser import protocol
from dlui_browser.browser import Browser
from dlui_browser.picture import png
from dlui_browser.protocol import Order, Wrong
from dlui_browser.screen import Screen
from dlui_browser.watch import Watch

log = logging.getLogger(__name__)

SILENCE = 120  # seconds the page may say nothing (longer than page.js's own PATIENCE)
ANSWER = 900  # seconds a captcha waits for the user, where its host doesn't say
LONGEST = 2 * 3600  # seconds a run may last
LOOK = 0.25  # seconds between two looks at the captcha
ANOTHER = 5  # seconds without any, from which on the next is another, with its own time
SETTLE = 0.1  # seconds after the user's mouse is moved, before it's pressed (50 ms will do)
GAP = 0.25  # longest gap kept between two of the user's inputs that had to wait (dl-ui's PAUSE)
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
        self._marks: list[dict] = []  # what's outlined on its page
        self._hands = asyncio.Lock()  # one thing pressed or typed at a time
        self._came = 0.0  # when the user's last input arrived (time.monotonic())
        self._played = 0.0  # when it was played
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._doing: set[asyncio.Task] = set()  # what the user does, till it's done
        self._over = False
        self._shown = asyncio.Event()  # its display's there
        self._watched: asyncio.Task | None = None  # its screen, sent to dl-ui
        self._stuck: dict | None = None  # how it failed, held for the user: theirs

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
        self._over = True
        for task in self._doing:
            task.cancel()
        await asyncio.gather(*self._doing, return_exceptions=True)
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
        await self.browser.open()
        self.say("opened", desktop=dataclasses.asdict(self.browser.desktop))
        if self.order.taken:
            self._stuck = {"how": "taken"}  # (the user's, from the start)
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
            if "seen" in said:  # (it's record.js's: nothing to go by here)
                self.say("seen", seen=said["seen"])
                continue
            if "fields" in said:
                self._fields(said["fields"])
                continue
            if "marks" in said:  # (nor here: it's for those who watch)
                self._mark(said["marks"])
                continue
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
            elif "back" in said:  # (its page led to another site's)
                async with self._hands:
                    await self.browser.screen.back()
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
                failed = self._failed(protocol.words(said["stuck"]), html=html)
                if not self.order.hold:
                    return failed
                self._asked(None)  # (a captcha that was there is the user's too, from now on)
                self._stuck = failed
                self.say("stuck", **{key: value for key, value in failed.items() if key != "how"})

    def _yours(self, said: dict) -> dict | None:
        """What the extension says while the run's the user's, as they take it over: where the
        page's text fields are, what's at the place they asked about, and what ends it (how it
        ended, then)."""
        window = self.browser.desktop.window
        if "fields" in said:
            self._fields(said["fields"])
        elif "read" in said:
            found = said["read"]
            self.say("read", found=protocol.element(found, window) if found else None)
        elif "page" in said:
            self._at(said["page"])
        elif "title" in said:
            self.say("title", text=protocol.words(said["title"], 300))
        elif self.order.browse:  # (a file it'd save is stopped, as ever, but ends nothing)
            return None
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

    def _mark(self, given: object) -> None:
        """What's to be outlined on its page now, as dl-ui's told, if it's anything else."""
        marks = protocol.marks(given, self.browser.desktop.window)
        if marks != self._marks:
            self._marks = marks
            self.say("marks", marks=marks)

    def _at(self, page: object) -> None:
        """At another page: nothing of the last one's is there any more."""
        page = page if isinstance(page, dict) else {}
        self._page = {key: protocol.words(page.get(key), 8000) for key in ("address", "title")}
        self._page["status"] = int(protocol.number(page.get("status"), 999)) or None
        if self._stuck or self._captcha:  # (its own are told as it finds them)
            self._fields([])
        self._mark([])
        self._asked(None)
        self._answer_by = None  # (another captcha has its own time)

    async def _press(self, spot: object) -> None:
        if not isinstance(spot, list) or len(spot) != 2:
            raise Wrong("the extension returned no position to click")
        width, height = self.browser.desktop.screen
        x, y = protocol.number(spot[0], width - 1), protocol.number(spot[1], height - 1)
        async with self._hands:
            await self.browser.screen.press(int(x), int(y))

    def _told(self, said: dict) -> dict:
        """In the host's own words, why there's no file: not now (a limit), or not at all."""
        ended = {"how": said["ended"], "text": protocol.words(said.get("text"))}
        if by := protocol.words(said.get("by")):  # (what has them, where the plugin doesn't say)
            ended["by"] = by
        if ended["how"] == "limit":
            ended["seconds"] = protocol.number(said.get("seconds"), WEEK) or None
        return ended

    def _failed(self, why: str | None, **more) -> dict:
        """With the page as it was: a plugin is mended by it."""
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
            within = self.order.plugin["captcha"]["within"] or ANSWER
            self._answer_by = time.monotonic() + within

    async def _show(self) -> None:
        """Its picture, each time it changes."""
        limited = self.order.plugin["captcha"]["within"] is not None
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
        if self._theirs():  # (nobody watches now: they may have closed it with its button down)
            async with self._hands:
                screen.release()

    async def unwatch(self) -> None:
        """No more of its screen."""
        if watched := self._watched:
            watched.cancel()
            await asyncio.gather(watched, return_exceptions=True)

    def does(self, work: Coroutine) -> asyncio.Task | None:
        """Something the user does on its screen (``point``, ``mouse``...), dropped where it is as
        the run ends: its screen goes then."""
        if self._over:
            return work.close()
        task = asyncio.create_task(work)
        self._doing.add(task)
        task.add_done_callback(self._doing.discard)
        return task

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

    def _theirs(self) -> Screen | None:
        """Its screen, if the user's hand goes there: it's theirs, as its plugin's stuck; or a
        captcha waits for them, after which the plugin goes on."""
        return self.browser.screen if self._stuck or self._captcha else None

    def _on(self, x: object, y: object) -> tuple[int, int]:
        """A place on its window, as it's sent (``watch``), on the display: never out of it."""
        left, top, width, height = self.browser.desktop.window
        return left + int(protocol.number(x, width - 1)), top + int(protocol.number(y, height - 1))

    async def _due(self, came: float) -> None:
        """Waits until an input of the user's that arrived at ``came`` is due: as long after the
        previous one was played as it arrived after it (``GAP`` at most). Input that waited behind
        a glide or a press's pause keeps its own gaps (a click's release, a drag's moves) instead
        of following all at once; after a pause of the user's, it is played as it arrives."""
        due = self._played + min(came - self._came, GAP)
        if (wait := due - time.monotonic()) > 0:
            await asyncio.sleep(wait)
        self._came, self._played = came, time.monotonic()

    async def mouse(self, x: object, y: object, down: bool) -> None:
        """Their mouse, moved there, its button down or up. Pressed where the mouse isn't (a
        phone's tap), it glides there first, as a hand moves a mouse: a mouse that jumps to where
        it clicks is a script's. Pressed where it is already, it's moved aside and back, and Firefox
        given a moment: a page that's new to the mouse takes no press that comes with its first
        move, nor one that comes with none. Either way, what arrives meanwhile keeps its own
        timing (``_due``)."""
        came = time.monotonic()
        async with self._hands:
            if not (screen := self._theirs()):
                return
            spot = self._on(x, y)
            if down and not screen.pressed:
                if spot != screen.at:
                    await screen.glide(*spot)
                else:
                    screen.point(spot[0] - 1 if spot[0] else 1, spot[1], False)
                    screen.point(*spot, False)
                    await asyncio.sleep(SETTLE)
            await self._due(came)
            screen.point(*spot, down)

    async def wheel(self, x: object, y: object, down: int, right: int) -> None:
        """Their wheel, turned there: so many clicks down (or up), and right (or left). Turned
        where the mouse isn't (a phone's drag), the mouse glides there first."""
        came = time.monotonic()
        async with self._hands:
            if screen := self._theirs():
                spot = self._on(x, y)
                if spot != screen.at and not screen.pressed:
                    await screen.glide(*spot)
                await self._due(came)
                await screen.wheel(*spot, down, right)

    async def key(self, name: str, ctrl: bool, shift: bool) -> None:
        """A key they pressed (``protocol.key``)."""
        came = time.monotonic()
        async with self._hands:
            if screen := self._theirs():
                await self._due(came)
                await screen.key(name, ctrl, shift)

    async def typed(self, text: str) -> None:
        """What they typed, where the page's cursor is."""
        came = time.monotonic()
        async with self._hands:
            if screen := self._theirs():
                await self._due(came)
                await screen.write(text)

    def open(self, link: str) -> None:
        """A pop-up that was closed, which they want after all."""
        if self._stuck:
            self.browser.asks.put_nowait({"open": link})

    def read(self, x: object, y: object) -> None:
        """What's at a place on its window, which dl-ui is told then (``read``)."""
        if self._stuck:
            self.browser.asks.put_nowait({"read": self._on(x, y)})

    def mark(self, kind: object) -> None:
        """What was there is the page's countdown (``count``), or its ``captcha``: recorded."""
        if self._stuck and kind in ("count", "captcha"):
            self.browser.asks.put_nowait({"mark": kind})
