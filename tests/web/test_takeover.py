"""Take over, on the page: a file host's browser that its recipe got stuck in (a stand-in's here,
tests/support/browser.py), opened from its card's hand in Inspect's window, the user's hand going to
it: a desktop's mouse, wheel and keys; a phone's taps, fingers and keyboard."""

from __future__ import annotations

import base64
import queue
import threading
from typing import Any

from tests.support.browser import Over, Visit
from tests.support.servers import picture
from tests.web.conftest import DESKTOP, PHONE, Hand, until
from tests.web.test_inspect import GLASS, NEAR, RED, solving  # noqa: F401

TAKE = '.job[data-id="{}"] [data-action="take"]'
OPEN = "() => document.querySelector('#inspect').open"
PICTURE = base64.b64encode(picture("white", (8, 8))).decode()


class Stuck:
    """A stand-in browser that its recipe got stuck in: it says so, and where its page's text
    fields are; its screen (red) is sent to each page that watches it; and what the user does to it
    is kept (``did``), till dl-ui ends it, or it leads to its file (``leads``)."""

    def __init__(self, files: Any, size: tuple[int, int] = (320, 200), fields: list | None = None):
        self.files, self.size, self.fields = files, size, fields or []
        self.did: queue.Queue[dict] = queue.Queue()
        self.leads = threading.Event()
        self.done = threading.Event()
        self.let_go = threading.Event()  # dl-ui has, with a page that watched

    def script(self, visit: Visit) -> None:
        page = {"address": visit.order["link"], "title": "a.rar", "status": 200}
        why = "free: something is in its way"
        visit.say("stuck", why=why, page=page, picture=PICTURE, html="<p>")
        if self.fields:
            visit.say("fields", boxes=self.fields)
        threading.Thread(target=self._shown, args=(visit,), daemon=True).start()
        while not self.leads.is_set():
            try:
                told = visit.told.get(timeout=0.05)
            except queue.Empty:
                continue
            if told["do"] == "end":
                self.done.set()
                raise Over
            self.did.put(told)
        self.done.set()
        visit.leads_to(self.files.url("/files/a.rar?size=1000"))

    def _shown(self, visit: Visit) -> None:
        while not self.done.is_set():
            try:
                shown = visit.screen(timeout=0.5)
            except queue.Empty:
                continue
            shown.send(self.size, [((0, 0, *self.size), RED)], mouse=(5, 5, False))
            while not (self.done.is_set() or shown.closed(0.2)):  # (till dl-ui lets go of it)
                pass
            self.let_go.set()

    def next(self, do: str) -> dict:
        """What the user did next of this kind (their mouse's moves, before it, passed over)."""
        while True:
            told = self.did.get(timeout=10)
            if told["do"] == do and not (do == "mouse" and told["down"] is None):
                return told

    def clicked(self) -> tuple[float, float]:
        """Where they pressed their mouse (or tapped), then let go."""
        while not (pressed := self.next("mouse"))["down"]:
            pass
        while (lifted := self.next("mouse"))["down"]:
            pass
        assert (lifted["x"], lifted["y"]) == (pressed["x"], pressed["y"])
        return pressed["x"], pressed["y"]


def on_window(page: Any, x: int, y: int, size: tuple[int, int]) -> tuple[float, float]:
    """Where a pixel of its screen is in the window, as its canvas is drawn: as big as fits, from
    its top (a desktop's), or as its canvas is (a phone's, taken over)."""
    box = page.locator("#inspect .inspect-screen").bounding_box()
    width, height = size
    if page.evaluate("() => document.querySelector('#inspect .inspect-screen').style.width"):
        scale, left, top = box["width"] / width, box["x"], box["y"]
    else:
        scale = min(box["width"] / width, box["height"] / height)
        left, top = box["x"] + (box["width"] - width * scale) / 2, box["y"]
    return left + (x + 0.5) * scale, top + (y + 0.5) * scale


def test_a_stuck_browser_is_taken_over_from_its_card(solving):  # noqa: F811
    """Its hand opens Inspect's window with the user's hand going to it: a click, where it is on
    its screen; keys; a wheel's turn there. Esc closes the window, none of it the browser's. Opened
    by the glass, nothing's sent of what's done in it."""
    stuck = Stuck(solving.files)
    solving.script = stuck.script
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(GLASS.format(job))  # (a look, no more)
    until(page, NEAR, [10, 10, RED])
    page.mouse.click(*on_window(page, 20, 30, stuck.size))
    page.keyboard.press("a")
    page.keyboard.press("Escape")
    until(page, f"() => !({OPEN})()")
    assert stuck.let_go.wait(20)
    stuck.let_go.clear()
    page.click(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    page.mouse.click(*on_window(page, 100, 50, stuck.size))
    assert stuck.clicked() == (100, 50)  # (not where the glass's window was clicked)
    page.keyboard.press("a")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Control+w")  # (none that closes the browser)
    page.keyboard.press("Control+a")
    key = {"do": "key", "run": stuck.next("key")["run"]}
    assert stuck.next("key") == {**key, "key": "Tab", "ctrl": False, "shift": True}
    assert stuck.next("key") == {**key, "key": "a", "ctrl": True, "shift": False}
    page.mouse.wheel(0, 120)
    turned = stuck.next("wheel")
    assert (turned["x"], turned["y"], turned["down"], turned["right"]) == (100, 50, 2, 0)
    page.keyboard.press("Escape")
    until(page, f"() => !({OPEN})()")
    assert stuck.let_go.wait(20)
    now = page.evaluate(f"async () => (await fetch('api/jobs/{job}')).json()")
    assert now["solve"]["phase"] == "stuck" and stuck.did.empty()  # (it waits still)
    stuck.done.set()


def test_on_a_phone_a_tap_clicks_and_a_text_field_brings_up_the_keyboard(solving):  # noqa: F811
    """Its middle in view at first. A tap is a click there; on one of its page's text fields, the
    keyboard comes up for it, what's typed going to the browser as it changes (a word as it's
    composed, a Backspace, Enter); a tap off them, it goes. Two fingers scroll its page, also as
    they come to a busy page (all of their way at once), and a pinch makes it bigger."""
    stuck = Stuck(solving.files, size=(1920, 1080), fields=[[800, 400, 300, 40]])
    solving.script = stuck.script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.tap(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    hand = Hand(page)
    hand.tap_at(*on_window(page, 950, 420, stuck.size))
    assert stuck.clicked() == (950, 420)
    keys = "document.activeElement === document.querySelector('#inspect .inspect-keys')"
    hand.waits(keys)
    hand.composes("ab")
    typed = ""
    while typed != "ab":
        typed += stuck.next("type")["text"]
    page.keyboard.press("Backspace")
    assert stuck.next("key")["key"] == "Backspace"
    page.keyboard.press("Enter")
    assert stuck.next("key")["key"] == "Enter"
    hand.tap_at(*on_window(page, 950, 600, stuck.size))  # (off it)
    assert stuck.clicked() == (950, 600)
    hand.waits(f"!({keys})")
    x, y = on_window(page, 950, 500, stuck.size)
    # (up: its page goes down; 50 px a click, half a click over, as a fraction of a pixel's lost
    # where the window is drawn on the device's pixels; that half, and 4 more, in one move)
    hand.two((x - 40, y), (x + 40, y), (0, -225), (0, -225))
    down = 0
    while down < 4:
        down += stuck.next("wheel")["down"]
    assert down == 4
    hand.two((x - 40, y), (x + 40, y), (0, -200), (0, -200), steps=1)
    while down < 8:
        down += stuck.next("wheel")["down"]
    assert down == 8
    width = page.locator("#inspect .inspect-screen").bounding_box()["width"]
    hand.two((x - 40, y), (x + 40, y), (-80, 0), (80, 0))
    assert page.locator("#inspect .inspect-screen").bounding_box()["width"] > width * 1.5
    stuck.done.set()


def test_taken_over_it_says_what_its_card_does_as_its_browser_closes(solving):  # noqa: F811
    """Then the window goes, a moment after."""
    stuck = Stuck(solving.files)
    solving.script = stuck.script
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    hint = "document.querySelector('#inspect .inspect-hint')"
    first = page.evaluate(f"() => {hint}.textContent")  # (what a desktop's hand does, at first)
    stuck.leads.set()  # (to its file: its browser closes)
    new = f"![first, ''].includes({hint}.textContent)"
    until(page, f"(first) => ({OPEN})() && !{hint}.hidden && {new}", first)
    until(page, f"() => !({OPEN})()")
