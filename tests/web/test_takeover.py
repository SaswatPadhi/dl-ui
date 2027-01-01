"""Take over, on the page: a file host's browser that its plugin got stuck in (a stand-in's here,
tests/support/browser.py), opened from its card's hand in Inspect's window, the user's hand going to
it: a desktop's mouse, wheel and keys; a phone's taps, fingers and keyboard."""

from __future__ import annotations

import base64
import queue
import threading
import time
from typing import Any

import pytest

from tests.support.browser import Over, Visit
from tests.support.servers import picture
from tests.web.conftest import DESKTOP, PHONE, Hand, until
from tests.web.test_inspect import GLASS, NEAR, RED, solving  # noqa: F401

TAKE = '.job[data-id="{}"] [data-action="take"]'
OPEN = "() => document.querySelector('#inspect').open"
PICTURE = base64.b64encode(picture("white", (8, 8))).decode()


class Stuck:
    """A stand-in browser that its plugin got stuck in (or that has none): it says so, and where its
    page's text fields are; its screen (red) is sent to each page that watches it; and what the user
    does to it is kept (``did``), till dl-ui ends it, or it leads to its file (``leads``)."""

    def __init__(self, files: Any, size: tuple[int, int] = (320, 200), fields: list | None = None):
        self.files, self.size, self.fields = files, size, fields or []
        self.did: queue.Queue[dict] = queue.Queue()
        self.leads = threading.Event()
        self.done = threading.Event()
        self.let_go = threading.Event()  # dl-ui has, with a page that watched

    def script(self, visit: Visit) -> None:
        page = {"address": visit.order["link"], "title": "a.rar", "status": 200}
        why = "free: another element covers it"
        if visit.order["plugin"]:
            visit.say("stuck", why=why, page=page, picture=PICTURE, html="<p>")
        if self.fields:
            visit.say("fields", boxes=self.fields)
        threading.Thread(target=self.shows, args=(visit,), daemon=True).start()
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

    def shows(self, visit: Visit) -> None:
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


CLOSES = """([id, closes]) => document.querySelector(`.job[data-id="${id}"] .foot .aside`)
  ?.textContent.startsWith("Closes in") === closes"""


def test_a_stuck_browser_is_taken_over_from_its_card(solving):  # noqa: F811
    """Its hand opens Inspect's window with the user's hand going to it: a click, where it is on
    its screen; keys; a wheel's turn there. Esc closes the window, none of it the browser's. So does
    the glass, as it's stuck. Its card says when it closes, but for while it's taken over, as it
    doesn't then."""
    stuck = Stuck(solving.files)
    solving.script = stuck.script
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(GLASS.format(job))
    until(page, NEAR, [10, 10, RED])
    page.mouse.click(*on_window(page, 20, 30, stuck.size))
    assert stuck.clicked() == (20, 30)
    page.keyboard.press("Escape")
    until(page, f"() => !({OPEN})()")
    assert stuck.let_go.wait(20)
    stuck.let_go.clear()
    until(page, CLOSES, [job, True])
    page.click(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    until(page, CLOSES, [job, False])
    page.mouse.click(*on_window(page, 100, 50, stuck.size))
    assert stuck.clicked() == (100, 50)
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
    until(page, CLOSES, [job, True])
    stuck.done.set()


def test_on_a_phone_a_tap_clicks_and_a_text_field_brings_up_the_keyboard(solving):  # noqa: F811
    """Its middle in view at first. A tap is a click there; on one of its page's text fields, the
    keyboard comes up for it, what's typed going to the browser as it changes (a word as it's
    composed, a Backspace, Enter); a tap off them, it goes. A drag up scrolls its page down, also
    as it comes to a busy page (all of its way at once), and a pinch makes it bigger."""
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
    # where the window is drawn on the device's pixels; that half, and 4 more, in one move. The
    # finger rests before it lifts: no flick)
    hand.down_at(x, y)
    hand.move(0, -225)
    page.wait_for_timeout(200)
    hand.up()
    down = 0
    while down < 4:
        down += stuck.next("wheel")["down"]
    assert down == 4
    hand.down_at(x, y)
    hand.move(0, -200, steps=1)
    page.wait_for_timeout(200)
    hand.up()
    while down < 8:
        down += stuck.next("wheel")["down"]
    assert down == 8
    width = page.locator("#inspect .inspect-screen").bounding_box()["width"]
    hand.two((x - 40, y), (x + 40, y), (-80, 0), (80, 0))
    assert page.locator("#inspect .inspect-screen").bounding_box()["width"] > width * 1.5
    stuck.done.set()


def heard(stuck: Stuck, quiet: float) -> list[tuple[float, dict]]:
    """What the user did, each with when it was taken, till nothing more comes for ``quiet``
    seconds."""
    came = []
    while True:
        try:
            told = stuck.did.get(timeout=quiet)
        except queue.Empty:
            return came
        came.append((time.monotonic(), told))


def test_on_a_phone_a_flick_scrolls_on_till_a_finger_stops_it(solving):  # noqa: F811
    """A drag up that lifts while it moves fast scrolls the page on, past its own way (not one that
    rests first); a finger that touches the window stops it, and clicks nothing. A drag sideways
    moves the view, not the page, and two fingers scroll nothing."""
    stuck = Stuck(solving.files, size=(1920, 1080))
    solving.script = stuck.script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.tap(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    hand = Hand(page)
    x, y = on_window(page, 950, 600, stuck.size)
    hand.down_at(x, y)
    hand.move(0, -300)
    page.wait_for_timeout(200)
    hand.up()
    rested = heard(stuck, 1.5)
    assert sum(told["down"] for _, told in rested if told["do"] == "wheel") <= 6
    hand.down_at(x, y)
    hand.move(0, -300)
    hand.up()
    flicked = heard(stuck, 1.5)
    assert sum(told["down"] for _, told in flicked if told["do"] == "wheel") > 7  # (its own: 6)
    hand.down_at(x, y)
    hand.move(0, -300)
    hand.up()
    page.wait_for_timeout(150)
    tapped = time.monotonic()
    hand.tap_at(x, y)
    stopped = heard(stuck, 1.5)
    assert stopped and {told["do"] for _, told in stopped} == {"wheel"}
    assert max(when for when, _ in stopped) - tapped < 0.5
    screen = page.locator("#inspect .inspect-screen")
    before = screen.bounding_box()["x"]
    hand.down_at(x, y)
    hand.move(-120, 0)
    hand.up()
    assert screen.bounding_box()["x"] < before - 100
    hand.two((x - 40, y), (x + 40, y), (0, -150), (0, -150))
    assert heard(stuck, 0.5) == []
    stuck.done.set()


KEYBOARD = """(high) => { const view = window.visualViewport;
  Object.defineProperty(view, 'height', { get: () => innerHeight - high, configurable: true });
  view.dispatchEvent(new Event('resize')); }"""


def test_on_a_phone_the_window_ends_where_the_keyboard_begins(solving):  # noqa: F811
    """It comes over the page, which only what's in view of it tells: the window's as high as that,
    where the field was tapped in it, and its picture isn't any smaller. Typed into, nothing's
    scrolled: what takes it is never under the keyboard. It's all there again as that goes."""
    stuck = Stuck(solving.files, size=(1920, 1080), fields=[[800, 900, 300, 40]])
    solving.script = stuck.script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.tap(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    hand = Hand(page)
    screen, window = page.locator("#inspect .inspect-screen"), page.locator("#inspect")
    at_first = screen.bounding_box()
    hand.tap_at(*on_window(page, 950, 920, stuck.size))
    assert stuck.clicked() == (950, 920)
    hand.waits("document.activeElement.className === 'inspect-keys'")
    page.evaluate(KEYBOARD, 344)
    left = window.bounding_box()
    assert (left["y"], left["height"]) == (0, PHONE["height"] - 344)
    assert screen.bounding_box()["width"] == at_first["width"]
    assert 60 < on_window(page, 950, 920, stuck.size)[1] < left["height"] - 20
    page.evaluate(KEYBOARD, 0)
    assert screen.bounding_box() == at_first
    # (as little of it in view, by the browser's own zoom: it scrolls to what's typed into)
    hand.cdp.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 2})
    page.keyboard.type("a")
    assert stuck.next("type")["text"] == "a"
    page.wait_for_timeout(300)
    assert page.evaluate("() => [visualViewport.offsetTop, scrollY]") == [0, 0]
    stuck.done.set()


@pytest.mark.parametrize("button", [GLASS, TAKE], ids=["watched", "taken over"])
def test_on_a_phone_it_is_pinched_down_to_all_of_its_screen(solving, button):  # noqa: F811
    """Watched or taken over: from as high as the phone's down to as wide, and no further; the
    button beside it's for the other of the two then."""
    stuck = Stuck(solving.files, size=(1920, 1080))
    solving.script = stuck.script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.tap(button.format(job))
    until(page, NEAR, [10, 10, RED])
    hand, screen, fit = (
        Hand(page),
        page.locator("#inspect .inspect-screen"),
        "#inspect .inspect-fit",
    )
    filled = screen.bounding_box()["width"]
    assert filled > 2 * PHONE["width"] and page.get_attribute(fit, "title") == "Whole screen"
    (left, right), y = (40, PHONE["width"] - 40), PHONE["height"] / 2
    hand.two((left, y), (right, y), (60, 0), (-60, 0))
    assert PHONE["width"] < screen.bounding_box()["width"] < filled
    for _ in range(2):
        hand.two((left, y), (right, y), (140, 0), (-140, 0))
    whole = screen.bounding_box()
    assert (whole["x"], round(whole["width"])) == (0, PHONE["width"])
    assert page.get_attribute(fit, "title") == "Fill the screen"
    page.tap(fit)
    assert screen.bounding_box()["width"] == filled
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


def test_a_pen_pointer_hovers_and_clicks_as_a_mouse_on_a_desktop(solving):  # noqa: F811
    """Linux Chromium can report a desktop mouse or trackpad as a pen; moves and clicks with
    ``pointerType="pen"`` still go to the browser instead of being dropped as touch."""
    stuck = Stuck(solving.files)
    solving.script = stuck.script
    page = solving.page(DESKTOP)
    hand = Hand(page)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(TAKE.format(job))
    until(page, NEAR, [10, 10, RED])
    mx, my = on_window(page, 10, 20, stuck.size)
    hand.cdp.send(
        "Input.dispatchMouseEvent",
        {"type": "mouseMoved", "x": mx, "y": my, "pointerType": "pen"},
    )
    while (moved := stuck.next("mouse"))["down"] or (moved["x"], moved["y"]) != (10, 20):
        pass
    cx, cy = on_window(page, 40, 50, stuck.size)
    for kind in ("mousePressed", "mouseReleased"):
        click = {"type": kind, "button": "left", "clickCount": 1, "x": cx, "y": cy}
        hand.cdp.send("Input.dispatchMouseEvent", {**click, "pointerType": "pen"})
    assert stuck.clicked() == (40, 50)
    stuck.done.set()
