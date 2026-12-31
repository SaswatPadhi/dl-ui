"""Inspect, on the page: a file host's browser, watched from its card while it's open, its screen
drawn as it comes (from a stand-in's browser here, tests/support/browser.py), till the browser
closes, or the window is closed."""

from __future__ import annotations

import platform
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from dlui.filehosts import browser as the_browser
from dlui.jail import sandbox
from tests.support.browser import Shown, Visit
from tests.web.conftest import DESKTOP, PHONE, Hand, until
from tests.web.test_solve import Solving, served

RED, BLUE = (230, 20, 20), (20, 20, 230)
GLASS = '.job[data-id="{}"] [data-action="inspect"]'
OPEN = "() => document.querySelector('#inspect').open"
MENU = "document.querySelector('#inspect .inspect-qualities')"  # its qualities'
# What the window's canvas has at a place on the screen: its color, near enough (a JPEG's)
NEAR = """([x, y, want]) => {
  const canvas = document.querySelector('#inspect canvas');
  if (!canvas.width) return false;
  const got = canvas.getContext('2d').getImageData(x, y, 1, 1).data;
  return want.every((c, i) => Math.abs(c - got[i]) <= 16); }"""


@pytest.fixture
def solving(browser: Any, monkeypatch: Any) -> Iterator[Solving]:
    monkeypatch.setattr(sandbox, "EXTRA_REACH", {"127.0.0.1", "::1"})
    monkeypatch.setattr(the_browser, "_MACHINES", (platform.machine(),))  # (as its stand-in is)
    with served(browser) as solving:
        yield solving


def waited(page: Any, check: Callable[[], Any], timeout: float = 5000) -> None:
    """Till ``check``, of this side's, is so, the page going on meanwhile."""
    waited = 0
    while not check():
        assert waited < timeout, "never"
        page.wait_for_timeout(50)
        waited += 50


class Screen:
    """A stand-in browser's screen, sent as a page watches it: each test says what's on it."""

    def __init__(self) -> None:
        self.shown: list[Shown] = []
        self.done = threading.Event()
        self.let_go = threading.Event()  # dl-ui has, with a page that watched
        self.go = threading.Event()  # what's on it is sent (a test that holds it clears this)
        self.go.set()
        self.sent = 0  # frames dl-ui has had

    def script(self, size: tuple[int, int], mouse: tuple[int, int]) -> Any:
        """A host's browser that counts down by itself, and sends a red screen, then a blue part,
        as each page watches it, again and again till the test's done (the window counts frames)."""

        def browse(visit: Visit) -> None:
            visit.say("wait", seconds=600, alone=True)
            while not self.done.is_set():
                try:
                    shown = visit.screen(timeout=0.5)
                except Exception:  # (none asked for it yet)
                    continue
                self.shown.append(shown)
                while not (self.go.wait(0.1) or self.done.is_set()):
                    pass
                shown.send(size, [((0, 0, *size), RED)], mouse=(*mouse, False))
                blue = [((64, 0, 64, 64), BLUE)]
                while not self.done.is_set() and shown.send(size, blue, (*mouse, False)):
                    self.sent += 1
                    self.done.wait(0.05)
                if not self.done.is_set():
                    self.let_go.set()
            visit.ends("gone", text="No such file")

        return browse


def test_a_file_hosts_browser_is_watched_from_its_card_till_it_closes(solving):
    screen = Screen()
    solving.script = screen.script((320, 200), (100, 40))
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(GLASS.format(job))
    until(page, OPEN)
    until(page, NEAR, [96, 32, BLUE])
    assert page.evaluate(NEAR, [200, 150, RED])
    until(page, "() => /^[1-9]\\d* fps$/.test(document.querySelector('.inspect-fps').textContent)")
    mouse = page.locator(".inspect-pointer").bounding_box()  # (where it is: on the canvas)
    shown = page.locator(".inspect-screen").bounding_box()
    assert mouse and mouse["width"] > 0 and shown["x"] < mouse["x"] < shown["x"] + shown["width"]
    screen.done.set()  # (its browser closes)
    gone = f"!document.querySelector('{GLASS.format(job)}')"
    until(page, f"() => !document.querySelector('#inspect').open && {gone}")


def test_a_spinner_shows_till_its_first_picture_and_its_quality_is_chosen_as_it_goes(solving):
    """Chosen from its menu, the picture's of that quality from then on, as it was in the
    meantime: the browser's sent no more for it, nor let go of. Esc closes the menu, then the
    window. And it is as this device chose it last."""
    screen = Screen()
    screen.go.clear()
    solving.script = screen.script((320, 200), (100, 40))
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    asked: list[str] = []  # its screen's requests

    def heard(request: Any) -> None:
        if "/screen" in request.url:
            asked.append(request.url)

    page.on("request", heard)
    waiting = "() => !document.querySelector('.inspect-wait').hidden"
    page.click(GLASS.format(job))
    until(page, OPEN)
    waited(page, lambda: screen.shown)
    assert page.evaluate(waiting)
    screen.go.set()
    until(page, NEAR, [96, 32, BLUE])
    assert not page.evaluate(waiting)
    assert asked == [asked[0]] and asked[0].endswith("quality=75")
    page.click("#inspect .inspect-quality")
    page.click('#inspect [data-quality="90"]')
    waited(page, lambda: len(asked) == 2)
    assert asked[1].endswith("quality=90")
    sent = screen.sent
    waited(page, lambda: screen.sent > sent + 10)  # (its stream of that quality drawing)
    assert page.evaluate(NEAR, [96, 32, BLUE]) and not page.evaluate(waiting)
    assert len(screen.shown) == 1 and not screen.let_go.is_set()
    page.click("#inspect .inspect-quality")
    until(page, f"() => {MENU}.classList.contains('show')")
    page.keyboard.press("Escape")
    until(page, f"() => !{MENU}.classList.contains('show')")
    assert page.evaluate(OPEN)
    page.keyboard.press("Escape")  # (on its button still)
    until(page, "() => !document.querySelector('#inspect').open")
    assert screen.let_go.wait(20)
    screen.go.clear()
    page.click(GLASS.format(job))
    waited(page, lambda: len(screen.shown) == 2)
    assert page.evaluate(waiting)
    screen.go.set()
    until(page, NEAR, [96, 32, BLUE])
    assert asked[-1].endswith("quality=90")
    assert page.evaluate(f"() => {MENU}.querySelector('[aria-current]').dataset.quality") == "90"
    screen.done.set()


def test_the_glass_is_there_only_while_its_browser_is_open(solving):
    """Not while its captcha waits for Solve: no browser's open for it yet."""
    asked = threading.Event()

    def script(visit: Visit) -> None:
        visit.captcha("white")
        assert asked.wait(20)
        visit.ends("gone", text="No such file")

    solving.script = script
    page = solving.page(DESKTOP)
    job = solving.add(page, "/one/a/a.rar")[0]
    card = f'.job[data-id="{job}"]'
    page.wait_for_selector(f"{card} .solve")
    assert page.locator(GLASS.format(job)).count() == 0
    page.click(f"{card} .solve")
    page.wait_for_selector(GLASS.format(job))  # (its browser's open: a captcha's in it)
    asked.set()
    until(page, f"() => !document.querySelector('{GLASS.format(job)}')")


def test_back_closes_it_and_the_browser_sends_no_more(solving):
    screen = Screen()
    solving.script = screen.script((320, 200), (100, 40))
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(GLASS.format(job))
    until(page, NEAR, [96, 32, BLUE])
    page.go_back()
    until(page, "() => !document.querySelector('#inspect').open")
    assert screen.let_go.wait(20)
    screen.done.set()


def test_on_a_phone_it_fills_the_height_with_its_mouse_in_view(solving):
    """And all of it is shown at once, as asked. A pinch before there's a picture does nothing."""
    screen = Screen()
    solving.script = screen.script((1920, 1080), (1800, 500))
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    screen.go.clear()
    page.tap(GLASS.format(job))
    until(page, OPEN)
    Hand(page).two((60, 400), (330, 400), (60, 0), (-60, 0), steps=2)
    screen.go.set()
    until(page, NEAR, [96, 32, BLUE])
    inside = """() => {
      const stage = document.querySelector('.inspect-stage').getBoundingClientRect();
      const mouse = document.querySelector('.inspect-pointer').getBoundingClientRect();
      return mouse.width > 0 && mouse.left >= stage.left && mouse.right <= stage.right
        && mouse.top >= stage.top; }"""
    until(page, inside)
    fills = """([side]) => {
      const [screen, stage] = ['screen', 'stage'].map((part) =>
        document.querySelector(`.inspect-${part}`).getBoundingClientRect());
      return Math.abs(screen[side] - stage[side]) < 1; }"""
    until(page, fills, ["height"])
    assert not page.evaluate(fills, ["width"])  # (its sides are cut)
    page.tap("#inspect .inspect-fit")
    until(page, fills, ["width"])
    assert not page.evaluate(fills, ["height"])  # (all of it's there)
    until(page, inside)
    screen.done.set()
