"""Solving file hosts' captchas on the page: their cards, and the sheet their pictures come to,
where a finger or a mouse, and what's typed, go on to dl-ui's browser (a stand-in's here)."""

from __future__ import annotations

import base64
import io
import json
import platform
import re
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from dlui.app import create_app
from dlui.config import Settings
from dlui.downloaders import default_registry
from dlui.downloaders.opendir import OpenDirectory
from dlui.filehosts import browser as the_browser
from dlui.filehosts.hosts import KNOWN, PLUGINS
from dlui.jail import sandbox
from tests.support.browser import StandIn, Visit
from tests.support.servers import FileServer, picture, serve_app
from tests.web.conftest import DESKTOP, MORNING, PASSWORD, PHONE, Page, open_page, stays, until

LINKS = r"^https?://[^/]+/{}/(?<id>\w+)(/(?<name>[^/?#]+))?$"
ASKS = "() => document.querySelector('#solve-box img') !== null"
OPEN = "() => document.querySelector('#solve-sheet').open"


class Solving:
    """dl-ui with a stand-in's browser, whose ``script`` a test sets, and three hosts of its own,
    the last one's downloads starting by themselves."""

    def __init__(self, files: FileServer, browser: Any) -> None:
        self.files, self.browser = files, browser
        self.script: Callable[[Visit], None] = lambda visit: visit.ends("late")
        self.pages: list[Page] = []
        self.url = ""
        self.container: StandIn

    def page(self, viewport: dict, **context: Any) -> Page:
        self.pages.append(page := open_page(self.browser, self.url, viewport, **context))
        return page

    def add(self, page: Page, *links: str) -> list[str]:
        """Downloads of links to the hosts' (``/one/a/a.rar``, say): their ids."""
        script = """async (url) => {
          const headers = {'content-type': 'application/json'}, body = JSON.stringify({url});
          const res = await fetch('api/jobs', {method: 'POST', headers, body});
          return (await res.json())[0].id; }"""
        return [page.evaluate(script, self.files.url(link)) for link in links]


@contextmanager
def served(browser: Any) -> Iterator[Solving]:
    with tempfile.TemporaryDirectory(prefix="dlui-web-") as tmp, FileServer() as files:
        root = Path(tmp)
        settings = Settings(
            config_dir=root / "config",
            cache_dir=root / "cache",
            download_dir=root / "downloads",
            browser_dir=root / "b",
            min_free_gb=0,
            password=PASSWORD,
            proxy_test_url=files.url("/ip"),
        )
        settings.browser_dir.mkdir()
        (plugins := settings.config_dir / PLUGINS).mkdir(parents=True)
        for name in ("One", "Two", "Three"):
            plugin = {"name": name, "links": LINKS.format(name.lower()), "pages": ".", "steps": []}
            plugin["alone"] = name == "Three"
            (plugins / f"{name.lower()}.json").write_text(json.dumps(plugin))
        solving = Solving(files, browser)
        with (
            serve_app(create_app(settings, default_registry())) as port,
            StandIn(settings.browser_dir, lambda visit: solving.script(visit)) as container,
        ):
            solving.container = container
            solving.url = f"http://127.0.0.1:{port}/"
            yield solving
            for page in solving.pages:
                page.context.close()
                assert not page.errors
        KNOWN.look(root / "none")


@pytest.fixture
def solving(browser: Any, monkeypatch: Any) -> Iterator[Solving]:
    monkeypatch.setattr(sandbox, "EXTRA_REACH", {"127.0.0.1", "::1"})
    monkeypatch.setattr(the_browser, "_MACHINES", (platform.machine(),))  # (as its stand-in is)
    with served(browser) as solving:
        yield solving


def at(page: Page, x: float, y: float) -> tuple[float, float]:
    """A place on the captcha's picture, on the page."""
    box = page.locator("#solve-box").bounding_box()
    w, h = page.evaluate(
        """() => ['--w', '--h'].map((name) =>
          Number(document.querySelector('#solve-box').style.getPropertyValue(name)))"""
    )
    return box["x"] + x * box["width"] / w, box["y"] + y * box["height"] / h


def big(visit: Visit) -> None:
    """A captcha wider and taller than a phone's sheet."""
    look = base64.b64encode(picture("green", (500, 700))).decode()
    visit.say("captcha", picture=look, width=500, height=700)


def test_captchas_one_after_another(solving: Solving) -> None:
    """On a phone: Solve opens those ready, and the sheet has them in turn, by touch; then it
    closes: what's left of each, its host's countdown, say, needs nobody."""
    hands: dict[str, Any] = {}
    over = threading.Event()

    def script(visit: Visit) -> None:
        name = visit.order["link"].split("/")[-1]
        if name == "a.rar":
            visit.captcha("white", seconds=90)
            hands["box"] = visit.tapped()
            big(visit)
            hands["big"] = visit.tapped()
            visit.captcha(None)
            visit.say("wait", seconds=3000)
            assert over.wait(30)
        else:
            visit.captcha("white", typing=True)
            hands["field"], hands["typed"] = visit.tapped(), visit.heard("write")["text"]
            visit.captcha(None)
        visit.leads_to(solving.files.url(f"/files/{name}?size=1000"))

    solving.script = script
    page = solving.page(PHONE, has_touch=True, is_mobile=True)
    links = ("/one/a/a.rar", "/two/b/b.rar", "/one/c/c.rar")
    first, second, third = solving.add(page, *links)
    card = f'.job[data-id="{first}"]'
    page.wait_for_selector(f"{card} .solve")
    assert page.inner_text(f"{card} .foot") == "Captcha needed"
    line = f'.job[data-id="{third}"]'  # (behind the first, at its host)
    assert page.inner_text(f"{line} .says") == "Limited to 1 download per host"
    assert page.inner_text(f"{line} .aside") == "#2 in line"
    assert "3 stuck" in page.inner_text("#queue-counts").replace("\n", " ")  # (each, by its host)
    page.tap(f"{card} .solve")
    until(page, ASKS)
    assert page.inner_text("#solve-title") == "a.rar"
    assert page.inner_text("#solve-via").split() == ["One", "Direct"]
    assert page.inner_text("#solve-more") == "1 more after this"
    assert page.inner_text("#solve-left").endswith(" left")
    page.touchscreen.tap(*at(page, 27, 39))
    until(
        page, "() => document.querySelector('#solve-box').style.getPropertyValue('--w') === '500'"
    )
    until(page, "() => document.querySelector('#solve-box img').naturalWidth === 500")
    sheet, box = (page.locator(e).bounding_box() for e in ("#solve-sheet", "#solve-box"))
    assert box["x"] >= sheet["x"] and box["width"] <= sheet["width"]  # as big as fits, all of it
    assert box["y"] + box["height"] < sheet["y"] + sheet["height"] <= PHONE["height"]
    assert abs(box["width"] / box["height"] - 500 / 700) < 0.01
    page.touchscreen.tap(*at(page, 450, 650))
    until(page, "() => document.querySelector('#solve-title').textContent === 'b.rar'")
    until(page, ASKS)
    page.touchscreen.tap(*at(page, 100, 20))
    page.fill("#solve-text", "7Kq")
    page.press("#solve-text", "Enter")
    until(page, f"() => !({OPEN})()", timeout=15_000)
    assert page.inner_text(f"{card} .foot").startswith("Countdown till ")
    assert page.locator(f'{card} [data-action="pause"]').count() == 1
    over.set()
    # (Their files: tests/test_solving.py's. The runner isn't found here: Playwright is, of a
    # Python environment laid over dl-ui's.)
    for job in (first, second):
        until(page, f"""() => !document.querySelector('.job[data-id="{job}"] .solve')""")
    assert hands["typed"] == "7Kq"
    for name, (x, y) in {"box": (27, 39), "big": (450, 650), "field": (100, 20)}.items():
        assert abs(hands[name][0] - x) < 2 and abs(hands[name][1] - y) < 2, (name, hands)


def test_closed_it_leaves_them(solving: Solving) -> None:
    """With a mouse: it's followed on the picture, held down too; Esc closes the sheet, and what
    wasn't solved waits as it is for a while, its card saying how long, for the sheet to be opened
    again; or for Inspect, a button in it."""
    hands: list[Any] = []
    came = threading.Event()

    def script(visit: Visit) -> None:
        visit.captcha("white")
        visit.say("title", text="Part 1")
        hands.append(visit.dragged())
        came.set()
        while True:
            visit.heard("point")

    solving.script = script
    page = solving.page(DESKTOP)
    [job] = solving.add(page, "/one/a")
    page.click(f'.job[data-id="{job}"] .solve')
    until(page, ASKS)
    until(page, "() => document.querySelector('#solve-title').textContent === 'Part 1'")
    page.mouse.move(*at(page, 20, 40))
    page.mouse.down()
    for step in range(1, 13):  # (at a hand's pace: those within 12 ms of each other count as one)
        page.mouse.move(*at(page, 20 + 230 * step / 12, 40 + 5 * step / 12))
        page.wait_for_timeout(20)
    page.mouse.up()
    assert came.wait(5)
    card = f'.job[data-id="{job}"]'
    closes = (
        f"""() => document.querySelector('{card} .aside').textContent.startsWith('Closes in ')"""
    )
    page.keyboard.press("Escape")
    until(page, closes)
    assert "Part 1" in page.inner_text(card)
    page.wait_for_timeout(700)  # (past the card's double-tap guard)
    page.click(f"{card} .solve")
    until(page, ASKS)
    until(page, f"() => !({closes})()")
    page.click("#solve-inspect")
    until(page, f"() => document.querySelector('#inspect').open && !({OPEN})()")
    assert not page.evaluate(closes)
    page.keyboard.press("Escape")
    until(page, closes)
    assert len(solving.container.seen) == 1
    way = hands[0]
    assert abs(way[0][0] - 20) < 2 and abs(way[-1][0] - 250) < 2 and len(way) > 6
    assert [x for x, _ in way] == sorted(x for x, _ in way)  # in its order


def test_one_that_started_by_itself_has_a_captcha(solving: Solving) -> None:
    """Its card has Solve only then. With the sheet open for another, it's the next there."""
    comes, hands = threading.Event(), []

    def script(visit: Visit) -> None:
        name = visit.order["link"].split("/")[-1]
        if name == "c.rar":
            visit.say("wait", seconds=3000)
            assert comes.wait(20)
        visit.captcha("white")
        hands.append((name, visit.tapped()))
        visit.captcha(None)
        visit.leads_to(solving.files.url(f"/files/{name}?size=1000"))

    solving.script = script
    page = solving.page(DESKTOP)
    [own] = solving.add(page, "/three/c/c.rar")
    card = f'.job[data-id="{own}"]'
    page.locator(f"{card} .foot", has_text="Countdown").wait_for()
    assert page.locator(f"{card} .solve").count() == 0
    [first] = solving.add(page, "/one/a/a.rar")
    page.click(f'.job[data-id="{first}"] .solve')
    until(page, ASKS)
    assert page.inner_text("#solve-more") == ""
    comes.set()
    until(page, "() => document.querySelector('#solve-more').textContent === '1 more after this'")
    page.wait_for_selector(f"{card} .solve")
    page.mouse.click(*at(page, 40, 30))
    until(page, "() => document.querySelector('#solve-title').textContent === 'c.rar'")
    until(page, ASKS)
    page.mouse.click(*at(page, 60, 50))
    until(page, f"() => !({OPEN})()", timeout=15_000)
    assert [name for name, _ in hands] == ["a.rar", "c.rar"]


def shown(page: Page) -> str:
    return page.inner_text("#solve-title")


def seconds(page: Page) -> int:
    """How many the sheet says there are left ("1:05 left")."""
    minutes, rest = page.inner_text("#solve-left").removesuffix(" left").split(":")
    return 60 * int(minutes) + int(rest)


def left(page: Page) -> float:
    """How much of the time its bar shows, of 1."""
    of = "getComputedStyle(document.querySelector('#solve-left .progress-bar')).transform"
    return page.evaluate(f"() => new DOMMatrix({of}).a")


def told(page: Page, what: str, *ids: str) -> None:
    """Solve, as another of the user's devices would tell it."""
    page.evaluate(
        """([what, ids]) => fetch(`api/jobs/${what}`, {method: 'POST', body: JSON.stringify({ids}),
          headers: {'content-type': 'application/json'}})""",
        [what, ids],
    )


def test_the_time_left_goes_on(solving: Solving) -> None:
    """Whatever comes meanwhile of another download's: its captcha, as it changes. Its bar too."""
    over = threading.Event()

    def script(visit: Visit) -> None:
        if "/one/" in visit.order["link"]:
            visit.captcha("white", seconds=60)
            assert over.wait(30)
        for color in ("white", "red", "green", "blue") * 8:
            visit.captcha(color)
            if over.wait(0.25):
                break
        visit.tapped()

    solving.script = script
    page = solving.page(DESKTOP)
    first, _ = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    page.click(f'.job[data-id="{first}"] .solve')
    until(page, ASKS)
    page.wait_for_timeout(4000)
    assert shown(page) == "a.rar" and seconds(page) <= 57 and left(page) < 0.96
    page.keyboard.press("Escape")
    over.set()


def test_the_time_left_of_one_thats_there(solving: Solving) -> None:
    """Opened for a captcha that's been there for a while, its bar goes on from there too."""

    def script(visit: Visit) -> None:
        visit.captcha("white", seconds=60)
        visit.tapped()

    solving.script = script
    page = solving.page(DESKTOP)
    [job] = solving.add(page, "/one/a/a.rar")
    card = f'.job[data-id="{job}"]'
    page.wait_for_selector(f"{card} .solve")
    told(page, "solve", job)  # (by another of the user's devices, say)
    until(page, f"() => document.querySelector('{card}.status-running') !== null")
    page.wait_for_timeout(1000)
    page.click(f"{card} .solve")
    until(page, ASKS)
    page.wait_for_timeout(500)
    assert 50 <= seconds(page) < 60 and 0.8 < left(page) < 1
    page.keyboard.press("Escape")


def test_closed_at_once_its_left_once_its_begun(solving: Solving) -> None:
    """However slow the way is: what's told goes in its order."""
    solving.script = lambda visit: visit.captcha("white") or visit.tapped()
    page = solving.page(DESKTOP)
    [job] = solving.add(page, "/one/a/a.rar")
    card = f'.job[data-id="{job}"]'
    page.wait_for_selector(f"{card} .solve")
    slow: list[Any] = []
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "/jobs/solve" in r.url else None)
    page.route("**/api/jobs/solve", slow.append)
    page.click(f"{card} .solve")
    until(page, OPEN)
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    assert len(asked) == 1
    with page.expect_request("**/api/jobs/solve/leave"):
        slow[0].continue_()


def test_one_that_isnt_begun_after_all(solving: Solving) -> None:
    """Paused by another of the user's devices, say: the sheet doesn't wait for it."""
    solving.script = lambda visit: visit.captcha("white") or visit.tapped()
    page = solving.page(DESKTOP)
    first, second = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    page.wait_for_selector(f'.job[data-id="{first}"] .solve')
    page.route("**/api/jobs/solve", lambda r: r.fulfill(json={"solving": [second]}))
    page.click(f'.job[data-id="{first}"] .solve')
    until(page, "() => document.querySelector('#solve-title').textContent === 'b.rar'")
    page.keyboard.press("Escape")


def test_signed_out_meanwhile(solving: Solving) -> None:
    """The sign-in isn't under the sheet; and nothing more's asked, which only it could."""
    solving.script = lambda visit: visit.captcha("white") or visit.tapped()
    page = solving.page(DESKTOP)
    [job] = solving.add(page, "/one/a/a.rar")
    page.click(f'.job[data-id="{job}"] .solve')
    until(page, ASKS)
    stops: list[str] = []
    page.on("request", lambda r: stops.append(r.url) if r.url.endswith("/solve/leave") else None)
    page.context.clear_cookies()
    page.evaluate("() => import('./js/util.js').then(({api}) => api('/jobs').catch(() => {}))")
    page.wait_for_selector("#login-view:not(.d-none)")
    until(page, f"() => !({OPEN})()")
    page.wait_for_timeout(300)
    assert not stops and "session has ended" in page.inner_text("#login-error")


def test_a_countdowns_end_is_when_it_is(solving: Solving) -> None:
    """On the card, however often it's drawn again; with its day, if that's another. What's left,
    counting down, once it's close."""
    over = threading.Event()

    def script(visit: Visit) -> None:
        visit.say("wait", seconds=100_000 if "/one/" in visit.order["link"] else 3700)
        assert over.wait(30)

    solving.script = script
    page = solving.page(DESKTOP, timezone_id=MORNING)
    one, two = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    page.click(f'.job[data-id="{one}"] .solve')
    feet = [page.locator(f'.job[data-id="{job}"] .foot') for job in (one, two)]
    for foot in feet:
        foot.filter(has_text="Countdown").wait_for()
    assert re.search(r"till [A-Z][a-z]+ \d+, \d+:\d\d", feet[0].inner_text())
    page.evaluate("() => import('./js/state.js').then(({emit}) => emit('tools'))")
    assert re.fullmatch(r"Countdown till \d+:\d\d [AP]M", feet[1].inner_text())
    page.evaluate(  # (as if an hour had gone by since that was said)
        """() => { const [now, day] = [performance.now.bind(performance), Date.now];
        performance.now = () => now() + 3600e3; Date.now = () => day() + 3600e3; }"""
    )
    page.evaluate("() => import('./js/state.js').then(({emit}) => emit('tools'))")
    left, first = re.compile(r"Countdown: 1:[0-4]\d"), feet[1].inner_text()  # (of 3700 s)
    assert left.fullmatch(first), first
    until(  # (a second on)
        page,
        "([sel, was]) => document.querySelector(sel).textContent !== was",
        [f'.job[data-id="{two}"] .foot', first],
    )
    assert left.fullmatch(feet[1].inner_text())
    over.set()


def test_one_captcha_after_another_of_a_download(solving: Solving) -> None:
    """A wrong answer's, say. What was typed for the first isn't for the second; nor is a finger
    down on it still. The same words are sent again, as often as they're typed."""
    hands: list[Any] = []

    def script(visit: Visit) -> None:
        visit.captcha("white", typing=True)
        hands.append(visit.heard("write")["text"])
        hands.append(visit.heard("write")["text"])
        while not visit.heard("point")["down"]:
            pass
        visit.captcha(None)
        time.sleep(0.5)
        visit.captcha("red", typing=True)
        while True:
            hands.append(visit.told.get(timeout=20))
            if hands[-1]["do"] != "point":
                break

    solving.script = script
    page = solving.page(DESKTOP)
    [job] = solving.add(page, "/one/a/a.rar")
    page.click(f'.job[data-id="{job}"] .solve')
    until(page, ASKS)
    for _ in range(2):
        page.fill("#solve-text", "7Kq")
        page.press("#solve-text", "Enter")
    page.mouse.move(*at(page, 100, 40))
    page.mouse.down()
    until(page, "() => document.querySelector('#solve-box').hidden")
    until(page, ASKS)
    assert page.input_value("#solve-text") == ""
    page.mouse.move(*at(page, 200, 40), steps=5)
    page.mouse.up()
    page.fill("#solve-text", "7Kq")
    page.press("#solve-text", "Enter")
    deadline = time.monotonic() + 10
    while not (len(hands) > 2 and hands[-1]["do"] == "write"):
        assert time.monotonic() < deadline, hands
        page.wait_for_timeout(50)
    assert hands[:2] == ["7Kq", "7Kq"] and hands[-1]["text"] == "7Kq"
    assert not any(hand["down"] for hand in hands[2:-1]), hands
    page.keyboard.press("Escape")


def test_what_theyve_done_gets_there_in_order(solving: Solving) -> None:
    """However slow the way is; and what didn't get there is to be done again."""
    hands: list[Any] = []

    def script(visit: Visit) -> None:
        visit.captcha("white", typing=True)
        for _ in range(4):
            hands.append(visit.heard("write")["text"])

    solving.script = script
    page = solving.page(DESKTOP)
    [job] = solving.add(page, "/one/a/a.rar")
    page.click(f'.job[data-id="{job}"] .solve')
    until(page, ASKS)
    slow = [0.8, 0.4, 0.0, None, 0.0]

    def way(route: Any) -> None:
        if (wait := slow.pop(0)) is None:
            return route.fulfill(status=500, json={"detail": "No way"})
        time.sleep(wait)
        return route.continue_()

    page.route("**/captcha", way)
    for text in ("a", "ab", "abc", "abcd"):
        page.fill("#solve-text", text)
        page.press("#solve-text", "Enter")
    page.locator(".toast", has_text="No way").wait_for()
    page.press("#solve-text", "Enter")
    deadline = time.monotonic() + 10
    while slow or len(hands) < 4:  # (each of the way's answers given: the last, the retry's)
        assert time.monotonic() < deadline, (slow, hands)
        page.wait_for_timeout(50)
    assert hands == ["a", "ab", "abc", "abcd"]
    page.keyboard.press("Escape")


def test_the_next_ones_picture_is_its_own(solving: Solving) -> None:
    """Till it's there, the last one's isn't shown in its place, nor does a tap go to it."""
    hands: list[Any] = []

    def script(visit: Visit) -> None:
        visit.captcha("white" if "/one/" in visit.order["link"] else "red")
        hands.append(visit.tapped())
        visit.captcha(None)
        visit.say("wait", seconds=3000)
        visit.told.get(timeout=30)

    solving.script = script
    page = solving.page(DESKTOP)
    first, second = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    looks: list[Any] = []
    page.route(f"**/jobs/{second}/captcha?*", looks.append)
    page.click(f'.job[data-id="{first}"] .solve')
    until(page, ASKS)
    page.wait_for_selector(f'.job[data-id="{second}"] .solve')
    page.mouse.click(*at(page, 40, 30))
    until(page, "() => document.querySelector('#solve-title').textContent === 'b.rar'")
    page.wait_for_timeout(300)
    assert looks and not page.evaluate(ASKS)
    page.mouse.click(*at(page, 80, 30))
    for look in looks:
        look.continue_()
    until(page, ASKS)
    page.mouse.click(*at(page, 120, 30))
    until(page, f"() => !({OPEN})()", timeout=15_000)
    assert [round(x) for x, _ in hands] == [40, 120]


def test_one_that_cant_be_begun_leaves_the_others(solving: Solving) -> None:
    """What was there to be solved still is, in the sheet; with nothing left, that closes."""

    def script(visit: Visit) -> None:
        visit.captcha("white")
        visit.tapped()
        visit.captcha(None)
        visit.say("wait", seconds=3000)
        visit.told.get(timeout=30)

    solving.script = script
    page = solving.page(DESKTOP)
    first, second = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    here = f'.job[data-id="{first}"] .solve'
    page.wait_for_selector(here)
    told(page, "solve", second)
    until(page, f"""() => document.querySelector('.job[data-id="{second}"].status-running')""")
    stops: list[Any] = []
    page.route("**/api/jobs/solve", lambda r: r.fulfill(status=409, json={"detail": "Not now"}))
    page.on("request", lambda r: stops.append(r.url) if r.url.endswith("/solve/stop") else None)
    page.click(here)
    page.locator(".toast", has_text="Not now").wait_for()
    until(page, ASKS)
    assert shown(page) == "b.rar" and page.evaluate(OPEN) and not stops
    page.mouse.click(*at(page, 80, 30))
    until(page, f"() => !({OPEN})()", timeout=15_000)
    page.click(here)
    until(page, f"() => !({OPEN})()")
    assert not stops


def test_closed_elsewhere_or_too_late(solving: Solving) -> None:
    """Why one's to be solved again is said, where that's known."""
    late = threading.Event()

    def script(visit: Visit) -> None:
        visit.captcha("white")
        if "/one/" in visit.order["link"]:
            visit.tapped()
        assert late.wait(20)
        visit.ends("late")

    solving.script = script
    page = solving.page(DESKTOP)
    first, _ = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    page.click(f'.job[data-id="{first}"] .solve')
    until(page, ASKS)
    page.evaluate("(id) => fetch(`api/jobs/${id}/pause`, { method: 'POST' })", first)
    until(page, "() => document.querySelector('#solve-title').textContent === 'b.rar'")
    assert page.locator(".toast").count() == 0
    late.set()
    page.locator(".toast", has_text="b.rar: the captcha was not answered in time").wait_for()
    until(page, f"() => !({OPEN})()")


def test_on_a_screen_thats_low(solving: Solving) -> None:
    """A phone on its side, say, or with its keyboard up: it's still as big as a finger needs."""

    def script(visit: Visit) -> None:
        big(visit)
        visit.tapped()

    solving.script = script
    page = solving.page({"width": 740, "height": 260})
    [job] = solving.add(page, "/one/a/a.rar")
    page.click(f'.job[data-id="{job}"] .solve')
    until(page, ASKS)
    box = page.locator("#solve-box").bounding_box()
    assert box["height"] >= 250 and abs(box["width"] / box["height"] - 500 / 700) < 0.01
    page.keyboard.press("Escape")


def test_a_page_that_isnt_known_and_a_hosts_wait(solving: Solving) -> None:
    """The sheet closes, and their cards say why: the failed one's has the page to be had, the
    other's when the wait ends, and can be tried sooner."""

    def script(visit: Visit) -> None:
        if "/one/" in visit.order["link"]:
            visit.ends("failed", why="nothing to press", page={"title": "New"}, html="<p>New")
        else:
            visit.ends("limit", text="Wait", seconds=7000)

    solving.script = script
    page = solving.page(DESKTOP)
    failed, waits = solving.add(page, "/one/a/a.rar", "/two/b/b.rar")
    page.wait_for_selector(f'.job[data-id="{waits}"] .solve')
    page.click(f'.job[data-id="{failed}"] .solve')
    until(page, f"() => !({OPEN})()")
    assert page.inner_text(f'.job[data-id="{failed}"] .says') == "Can't read page"
    card = page.locator(f'.job[data-id="{waits}"]')
    assert card.locator(".says").inner_text() == "Bandwidth limit reached"
    assert card.locator(".aside").inner_text().startswith("Retry at ")
    with page.expect_download() as download:
        page.click(f'.job[data-id="{failed}"] a[download]')
    with zipfile.ZipFile(io.BytesIO(Path(download.value.path()).read_bytes())) as pack:
        assert "page.html" in pack.namelist()
    card.locator('[data-action="next"]').click()
    page.wait_for_selector(f'.job[data-id="{waits}"] .solve')


TOOL = """([id, says]) => {
  const row = document.querySelector(`#tool-list .tool-${id}`)?.closest('.tool-row');
  const version = row?.querySelector('.tool-version').cloneNode(true);
  for (const cross of version?.querySelectorAll('.bi-x-lg') ?? []) cross.replaceWith('X');
  const lines = [...row?.querySelectorAll('.tool-about > *') ?? []].slice(2); // (but what it's for)
  return [version, ...lines].map((e) => e?.textContent.trim()).join('|') === says;
}"""


def test_settings_say_whats_wrong_with_a_tool(solving: Solving) -> None:
    """All that it runs on is there with its version, whatever's wrong, and a cross before that; and
    why, where its plugins are otherwise. As the browser comes and goes, only its own tool
    changes."""
    page = solving.page(DESKTOP)
    page.click('[data-bs-target="#settings-modal"]')
    folder, mine = solving.container.folder, the_browser.VERSION
    plugins = "Loaded plugins: one, three, two"

    def says(*lines: str, tool: str = "filehost") -> None:
        until(page, TOOL, [tool, "|".join(lines)])

    good = f"Versions: {mine} · browser {mine}, Firefox 162.0.2"
    known = """() => { const said = document.querySelector('#tool-list').textContent;
      return said && !said.includes('checking…'); }"""
    until(page, known, timeout=30_000)  # (once each tool has said its version)
    says(good, plugins)
    solving.container.__exit__(None, None, None)
    says(f"Versions: {mine} · X browser, X Firefox", "dl-ui's browser is not running")
    old = "dl-ui's browser is too old for this dl-ui: update it"
    with StandIn(folder, big, version="1.1"):
        says(f"Versions: {mine} · X browser 1.1, Firefox 162.0.2", old)
    with StandIn(folder, big, version="9.0"):
        old = "dl-ui is too old for this dl-ui's browser: update it"
        says(f"Versions: X {mine} · browser 9.0, Firefox 162.0.2", old)
    with StandIn(folder, big, built="2020-01-01"):
        old = "Firefox is out of date: update dl-ui's browser"
        says(f"Versions: {mine} · browser {mine}, X Firefox 162.0.2", old)
    curl = page.locator(".tool-row", has=page.locator(".tool-curl")).locator(".tool-version a")
    says(f"Versions: {OpenDirectory.VERSION} · curl {curl.text_content()}", tool="opendir")
    gone = """async ([id, says]) => {
      const { emit, state } = await import('./js/state.js');
      state.tools.find((tool) => tool.id === id).version = null;
      emit('tools');
      return (%s)([id, says]); }"""  # (at once: Settings may be about to be told of it anew)
    assert page.evaluate(gone % TOOL, ["gallerydl", "Version: X not installed"])


def test_settings_keep_the_news_over_an_older_answer(solving: Solving) -> None:
    """Settings asks for the tools as it opens. dl-ui's browser stops before that's answered: as the
    answer comes, from before, Settings goes on saying that it isn't running (it asks again)."""
    page = solving.page(DESKTOP)
    before = page.evaluate("async () => (await fetch('api/tools')).text()")
    assert "is not running" not in before
    asked: list[Any] = []

    def late(route: Any) -> None:
        asked.append(route)
        if len(asked) > 1:
            route.continue_()

    page.route("**/api/tools", late)
    page.click('[data-bs-target="#settings-modal"]')
    solving.container.__exit__(None, None, None)
    gone = "() => document.querySelector('#tool-list').textContent.includes('is not running')"
    until(page, gone)
    asked[0].fulfill(body=before, content_type="application/json")
    stays(page, gone)
    assert len(asked) == 2
