"""A file host's browser as it's watched (Inspect): what its plugin does is said, and outlined; and
the window becomes the user's as it needs them."""

from __future__ import annotations

import threading

from tests.support.browser import Visit
from tests.web.conftest import PHONE, Hand, until
from tests.web.test_by_hand import OUTLINED, reads
from tests.web.test_inspect import BLUE, GLASS, NEAR, OPEN, RED, Screen, solving  # noqa: F401
from tests.web.test_takeover import Stuck, on_window


def test_watched_it_says_what_its_plugin_does(solving):  # noqa: F811
    """Each thing by a line, that part of its page outlined: what it clicks for a moment, a
    countdown as it goes; and how it ended, till the window closes. On a phone, its view goes
    there."""
    screen, over = Screen(), threading.Event()
    shows = screen.script((1920, 1080), (5, 5))

    def script(visit: Visit) -> None:
        threading.Thread(target=shows, args=(visit,), daemon=True).start()
        assert over.wait(30)
        limit = {"as": "limit", "box": [900, 500, 200, 50], "text": "Wait", "seconds": 3900}
        visit.say("marks", marks=[limit])
        visit.ends("limit", text="Wait", seconds=3900)
        screen.done.set()

    solving.script = script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.tap(GLASS.format(job))
    until(page, NEAR, [96, 32, BLUE])

    def marks(*given: dict) -> None:
        solving.container.say(say="marks", run=solving.container.seen[-1].name, marks=[*given])

    in_view = """() => { const { x, width } = document.querySelector('.inspect-outline')
      .getBoundingClientRect(); return x > 0 && x + width < innerWidth; }"""
    free = [1500, 500, 120, 40]
    marks({"as": "press", "box": free, "text": "Free", "seconds": None})
    reads(page, "Clicking “Free”")
    until(page, in_view)
    assert page.evaluate(OUTLINED) == free
    marks({"as": "count", "box": [300, 200, 90, 40], "text": None, "seconds": 42})
    until(page, f"(was) => String(({OUTLINED})()) !== String(was)", free)  # (its page may be gone)
    reads(page, "Countdown: 0:42")
    until(page, in_view)
    marks()
    reads(page, "")
    over.set()
    reads(page, "Download limit: 1 h 5 min")
    assert page.evaluate(OPEN)
    until(page, f"() => !({OPEN})()")


def test_a_captcha_is_solved_in_the_window_that_watches_its_browser(solving):  # noqa: F811
    """It's the user's hand's while there's one: a tap clicks there, and a drag on the captcha is
    its mouse's; then the plugin goes on, and it's only watched again. Once the plugin's stuck, it's
    theirs to take over."""
    stuck, asks, over = (
        Stuck(solving.files, size=(1920, 1080)),
        threading.Event(),
        threading.Event(),
    )
    box = [860, 440, 200, 200]

    def script(visit: Visit) -> None:
        visit.say("wait", seconds=600, alone=True)
        threading.Thread(target=stuck.shows, args=(visit,), daemon=True).start()
        assert asks.wait(30)
        visit.say("marks", marks=[{"as": "captcha", "box": box, "text": None, "seconds": None}])
        visit.captcha("white")
        for _ in range(2):  # (a tap, and a drag)
            while not (did := visit.heard("mouse"))["down"]:
                pass
            way = [did]
            while way[-1]["down"]:
                way.append(visit.heard("mouse"))
            stuck.did.put(way)
        visit.captcha(None)
        visit.say("marks", marks=[])
        assert over.wait(30)
        stuck.script(visit)

    solving.script = script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.tap(GLASS.format(job))
    until(page, NEAR, [10, 10, RED])
    taking = "document.querySelector('#inspect').classList.contains('taking')"
    assert not page.evaluate(f"() => {taking}")
    asks.set()
    reads(page, "Solve the captcha on the page")
    hand = Hand(page)
    hand.waits(taking)
    hand.tap_at(*on_window(page, 900, 500, stuck.size))
    tap = stuck.did.get(timeout=10)
    assert {(did["x"], did["y"]) for did in tap} == {(900, 500)}
    hand.down_at(*on_window(page, 900, 600, stuck.size))
    hand.move(60, 0)
    hand.up()
    drag = [(did["x"], did["y"]) for did in stuck.did.get(timeout=10)]
    assert drag[0] == (900, 600) and drag[-1][0] > 930 and len(drag) > 4
    reads(page, "")
    hand.waits(f"!{taking}")
    over.set()
    hand.waits(f"{taking} && !document.querySelector('#inspect .inspect-select').hidden")
    stuck.done.set()
