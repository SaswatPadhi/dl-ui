"""The page itself, in a browser, through Playwright (sync API), against dl-ui served from a
temporary folder; downloads added here link to nowhere on this machine, so that no lookup leaves
it. In Chromium, or in WebKit, Safari's engine (``DLUI_WEB_BROWSER=webkit``). Skipped where
Playwright or that browser isn't installed: CI's web jobs add both (``uv run --with playwright``).
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from dlui.app import create_app
from dlui.config import Settings
from dlui.db import Database
from dlui.downloaders import Item, default_registry
from dlui.store import Job, Store, now
from tests.support.servers import serve_app

# Without Playwright, each test is skipped, not the folder: given on its own, a skip here would
# stop pytest.
try:
    from playwright import sync_api
except ImportError:
    sync_api = None

PASSWORD = "web-tests-pass"
DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}
# A time zone where it's 11 in the morning now: an hour from now is today there
MORNING = f"Etc/GMT{datetime.now(UTC).hour - 11:+}"
NOWHERE = "http://127.0.0.1:9/files/{}.bin"  # (nothing listens there: a lookup fails at once)
# In CI's web jobs, no browser is a failure, not a skip
REQUIRED = bool(os.environ.get("DLUI_WEB_TESTS"))
WEBKIT = os.environ.get("DLUI_WEB_BROWSER") == "webkit"  # else Chromium


def unavailable(why: str) -> None:
    if REQUIRED:
        pytest.fail(why)
    pytest.skip(why)


@pytest.fixture(scope="session")
def browser() -> Iterator[Any]:
    """Playwright's Chromium (``playwright install chromium``; the browser itself, not its headless
    shell, which has no Back), else Google Chrome, as installed; or Playwright's WebKit."""
    if sync_api is None:
        unavailable("Playwright isn't installed: uv run --with playwright pytest tests/web")
    with sync_api.sync_playwright() as pw:
        started, why = None, ""
        for channel in (None,) if WEBKIT else ("chromium", "chrome"):
            try:
                started = (pw.webkit if WEBKIT else pw.chromium).launch(channel=channel)
                break
            except Exception as exc:
                why = str(exc).splitlines()[0]
        if started is None:
            unavailable(f"no {'WebKit' if WEBKIT else 'Chromium'} here: {why}")
        yield started
        started.close()


class Site(NamedTuple):
    url: str  # its address
    downloads: Path  # its download folder


@contextmanager
def serve(
    finished: int = 0,
    jobs: Iterable[Job] = (),
    items: dict[str, list[Item]] | None = None,
    files: Iterable[str] = (),
    kept: dict[str, bytes] | None = None,
    cached: dict[str, bytes] | None = None,
) -> Iterator[Site]:
    """dl-ui, served from a folder of its own, with so many finished downloads (and ``jobs``,
    with the files listed of those ``items`` has), ``files`` in its download folder, what it
    ``kept`` there, and what it has ``cached`` (pictures, by where they are), as it starts."""
    with tempfile.TemporaryDirectory(prefix="dlui-web-") as tmp:
        settings = Settings(
            config_dir=Path(tmp) / "config",
            cache_dir=Path(tmp) / "cache",
            download_dir=Path(tmp) / "downloads",
            min_free_gb=0,
            password=PASSWORD,
        )
        seeded = [*(finished_job(i) for i in range(finished)), *jobs]
        if seeded:  # (in a thread of its own: Playwright's loop runs in this one)
            settings.ensure_dirs()
            with ThreadPoolExecutor(1) as seeding:
                seeding.submit(lambda: asyncio.run(_seed(settings, seeded, items or {}))).result()
        for name in files:  # (there before it looks: else they'd be deleted, as far as it knows)
            (path := settings.download_dir / name).parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        for folder, its in ((settings.download_dir, kept), (settings.cache_dir, cached)):
            for name, data in (its or {}).items():
                (path := folder / name).parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        with serve_app(create_app(settings, default_registry())) as port:
            yield Site(f"http://127.0.0.1:{port}/", settings.download_dir)


def finished_job(i: int) -> Job:
    """A finished download (curl's, of a file nowhere), to seed dl-ui with: ``done00``, say."""
    return Job(
        f"done{i:02d}",
        NOWHERE.format(i),
        "curl",
        "curl",
        status="completed",
        title=f"{i:02d}.bin",
        progress=100.0,
        file_count=1,
        finished_at=now(),
    )


def gallery(i: int = 0, status: str = "paused", **listing: Any) -> Job:
    """A gallery's download (gallery-dl's: its files in folders, by their names), its files listed
    and their sizes found."""
    job = finished_job(i)
    job.requested_tool = job.tool = "gallerydl"
    job.status = status
    job.listing = {"state": "ready", "looked_up": True, **listing}
    return job


async def _seed(settings: Settings, jobs: list[Job], items: dict[str, list[Item]]) -> None:
    db = Database(settings.db_path)
    await db.connect()
    store = Store(db)
    for job in jobs:
        await store.add_job(job)
        if job.id in items:
            await store.save_items(job.id, items[job.id])
    await db.close()


@pytest.fixture
def site() -> Iterator[Site]:
    with serve() as served:
        yield served


@pytest.fixture
def base(site: Site) -> str:
    return site.url


class Page:
    """A signed-in page, and the errors it has met (none, by the end of a test)."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.errors: list[str] = []
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        page.on(
            "console",
            lambda m: (
                m.type == "error"
                and "Failed to load resource" not in m.text
                and self.errors.append(m.text)
            ),
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.page, name)


class Hand:
    """A hand on the page, for what Playwright has no word for: a finger that holds or moves, as
    the browser takes one (it may scroll with it); a phone's keyboard; and the browser's own Back
    button, which passes over entries the page made with no tap since the last (``page.go_back()``
    doesn't). By Chromium's protocol, so in it alone. ``sees`` looks without it counting as a tap
    to the browser, as ``page.evaluate()`` does."""

    def __init__(self, page: Page) -> None:
        if WEBKIT:
            pytest.skip("by Chromium's protocol alone")
        self.page, self.cdp = page, page.context.new_cdp_session(page.page)
        self.wide, self.high = page.evaluate("() => [innerWidth, innerHeight]")
        self.finger = (0.0, 0.0)

    def sees(self, script: str) -> Any:
        """What an expression is now."""
        said = self.cdp.send("Runtime.evaluate", {"expression": script, "returnByValue": True})
        assert "exceptionDetails" not in said, said
        return said["result"].get("value")

    def waits(self, script: str, timeout: float = 5000) -> None:
        """Till an expression is true."""
        waited = 0
        while not self.sees(script):
            assert waited < timeout, f"never: {script}"
            self.page.wait_for_timeout(50)
            waited += 50

    def _touch(self, kind: str, *points: tuple[float, float]) -> None:
        at = [{"x": x, "y": y} for x, y in points]
        for x, y in points:  # (a finger can't: past the edge, the browser may lose track of it)
            assert 0 <= x < self.wide and 0 <= y < self.high, f"off the screen: {x:.0f}, {y:.0f}"
        self.cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": at})

    def down(self, selector: str) -> None:
        """A finger down, in the middle of the first ``selector`` there is."""
        found = f"document.querySelector({json.dumps(selector)})"
        self.waits(f"{found} !== null")
        middle = """(el) => { const { x, y, width, height } = el.getBoundingClientRect();
          return [x + width / 2, y + height / 2]; }"""
        self.finger = tuple(self.sees(f"({middle})({found})"))
        self._touch("touchStart", self.finger)

    def down_at(self, x: float, y: float) -> None:
        """A finger down at ``x``, ``y`` (CSS pixels, from the window's top left corner)."""
        self.finger = (x, y)
        self._touch("touchStart", self.finger)

    def move(self, dx: float, dy: float, steps: int = 10) -> None:
        """The finger moved so far, in a sixth of a second (in fewer ``steps``: as a page that's
        busy gets them, each move all of a frame's)."""
        x, y = self.finger
        for step in range(1, steps + 1):
            self._touch("touchMove", (x + dx * step / steps, y + dy * step / steps))
            self.page.wait_for_timeout(160 / steps)
        self.finger = x + dx, y + dy

    def up(self) -> None:
        self._touch("touchEnd")

    def tap(self, selector: str) -> None:
        self.down(selector)
        self.up()

    def tap_at(self, x: float, y: float) -> None:
        self._touch("touchStart", (x, y))
        self._touch("touchEnd")

    def two(
        self,
        a: tuple[float, float],
        b: tuple[float, float],
        da: tuple[float, float],
        db: tuple[float, float],
        steps: int = 10,
    ) -> None:
        """Two fingers down at ``a`` and ``b``, moved so far each in a sixth of a second, lifted (in
        fewer ``steps``: as a page that's busy gets them, each move all of a frame's)."""
        self._touch("touchStart", a, b)
        for step in range(1, steps + 1):
            pairs = ((a, da), (b, db))
            at = [(x + dx * step / steps, y + dy * step / steps) for (x, y), (dx, dy) in pairs]
            self._touch("touchMove", *at)
            self.page.wait_for_timeout(16)
        self._touch("touchEnd")

    def composes(self, word: str) -> None:
        """A word typed as a phone's keyboard does: given anew with each letter, then put in."""
        for end in range(1, len(word) + 1):
            now = {"text": word[:end], "selectionStart": end, "selectionEnd": end}
            self.cdp.send("Input.imeSetComposition", now)
        self.cdp.send("Input.insertText", {"text": word})

    def back(self) -> None:
        """The browser's Back (its mouse button's: the browser takes it, the page isn't told)."""
        button = {"type": "mouseReleased", "button": "back", "clickCount": 1, "x": 1, "y": 1}
        self.cdp.send("Input.dispatchMouseEvent", button)


def open_page(browser: Any, base: str, viewport: dict, **context: Any) -> Page:
    ctx = browser.new_context(viewport=viewport, **context)
    # (WebKit has none to grant for writing: a page may, after a tap)
    ctx.grant_permissions(["clipboard-read"] if WEBKIT else ["clipboard-read", "clipboard-write"])
    page = Page(ctx.new_page())
    page.goto(base)
    page.fill("#login-user", "admin")
    page.fill("#login-pass", PASSWORD)
    page.click("#login-btn")
    page.wait_for_selector("#conn.ok")
    # (the icons' font: what's measured before it's in moves as it comes)
    page.evaluate("() => document.fonts.load('1em bootstrap-icons').then(() => true)")
    return page


@pytest.fixture
def page(browser: Any, base: str) -> Iterator[Page]:
    """A desktop's page, signed in."""
    page = open_page(browser, base, DESKTOP)
    yield page
    page.context.close()
    assert not page.errors


@pytest.fixture
def phone(browser: Any, base: str) -> Iterator[Page]:
    """A phone's page (touch, dark), signed in."""
    page = open_page(browser, base, PHONE, has_touch=True, is_mobile=True, color_scheme="dark")
    page.evaluate("() => document.documentElement.setAttribute('data-bs-theme', 'dark')")
    yield page
    page.context.close()
    assert not page.errors


def add(page: Any, n: int = 0, tool: str = "ytdlp") -> str:
    """A download added paused, the queue held too (its link: nowhere): its id."""
    return page.evaluate(
        """async ([url, tool]) => {
             await fetch('api/queue/pause', {method: 'POST'});
             const res = await fetch('api/jobs', {method: 'POST',
               headers: {'content-type': 'application/json'},
               body: JSON.stringify({url, tool, paused: true})});
             return (await res.json())[0].id;
           }""",
        [NOWHERE.format(n), tool],
    )


def until(page: Any, script: str, arg: Any = None, timeout: float = 5000) -> Any:
    """What ``script`` returns once it's true (the page's policy turns Playwright's own waits for a
    function down: they run code from a string). If it never is, what the page says is told, and its
    errors: a test that fails once in a while can be found out by that."""
    waited = 0
    while not (value := page.evaluate(script, arg)):
        if waited >= timeout:
            raise AssertionError(f"never: {script}\n{page.errors}\n{page.inner_text('body')}")
        page.wait_for_timeout(50)
        waited += 50
    return value


def settled(page: Any, script: str, arg: Any = None) -> Any:
    """What ``script`` returns once it's the same three times running, 50 ms apart (a smooth
    scroll over, say). Not for what's still to begin, which may take longer: ``until`` or
    ``stays``, with what's to come of it."""
    values = [page.evaluate(script, arg)]
    while len(values) < 3 or values[-1] != values[-2] or values[-2] != values[-3]:
        assert len(values) < 100, f"never settled: {values[-5:]}"
        page.wait_for_timeout(50)
        values.append(page.evaluate(script, arg))
    return values[-1]


def stays(page: Any, script: str, arg: Any = None) -> None:
    """``script`` comes true, and is so half a second later still (a list where it was, say: come to
    rest there, not on its way past)."""
    until(page, script, arg)
    page.wait_for_timeout(500)
    assert page.evaluate(script, arg), f"no longer: {script}"


# The sort buttons shown in the file window, a list for each group of them: whether each has round
# corners [at its left, at its right]
CORNERS = """() => [...document.querySelectorAll('#files-modal .files-order')]
  .filter((group) => group.checkVisibility())
  .map((group) => [...group.children].filter((btn) => !btn.hidden)
    .map((btn) => ['Left', 'Right'].map((side) =>
      parseFloat(getComputedStyle(btn)[`borderTop${side}Radius`]) > 0)))"""


def rounded(*groups: int) -> list[list[list[bool]]]:
    """CORNERS of groups of so many buttons: round at the ends of each alone."""
    return [[[n == 0, n == size - 1] for n in range(size)] for size in groups]


# How far down the window something is (not a number, while it isn't there), and whether it's so far
# down, or near enough: browsers round
TOP = "(sel) => Math.round(document.querySelector(sel)?.getBoundingClientRect().top)"
AT = f"([sel, top]) => Math.abs(({TOP})(sel) - top) <= 2"


# The folder that the file window shows, as its title has it
HERE = """() => document.querySelector('#files-path :is(.here, .root-now)')?.textContent.trim()"""


def into(page: Any, name: str) -> list[Any]:
    """A folder, far down a list of them, tapped: where it was then (AT's)."""
    row = f"#files-list .folder-row:has([title='{name}'])"
    top = scrolled_to(page, row)
    page.click(f"{row} .name-clamp")
    until(page, f"(name) => ({HERE})() === name", name)
    return [row, top]


def scrolled_to(page: Any, selector: str) -> int:
    """How far down the window a file is, scrolled to, once the list is as it's searched (drawn from
    its top again, maybe, as its finds come). (Screen by screen, from the top again after the end:
    those far from what's in view aren't on the page.)"""
    for _ in range(200):
        there = page.evaluate(
            """(sel) => { const el = document.querySelector(sel);
              const box = document.querySelector('#files-modal .modal-body');
              if (el) el.scrollIntoView({ block: 'center' });
              else if (box.scrollTop + box.clientHeight >= box.scrollHeight - 1) box.scrollTop = 0;
              else box.scrollTop += box.clientHeight;
              return !!el; }""",
            selector,
        )
        page.wait_for_timeout(400 if there else 50)
        if not there:
            continue
        if 0 < (settled(page, TOP, selector) or 0) < page.viewport_size["height"] - 100:
            return page.evaluate(TOP, selector)
    raise AssertionError(f"never in view: {selector}")


# Whether the file window has faded in, with the focus in it: Bootstrap keeps it there from then on
FADED_IN = """() => { const el = document.querySelector('#files-modal');
  return getComputedStyle(el).opacity === '1' && el.contains(document.activeElement); }"""


def close_files(page: Any) -> None:
    """Close the file window by its ✕, once it has faded in: till then, Bootstrap's don't close."""
    until(page, FADED_IN)
    page.click("#files-modal .btn-close")
    page.wait_for_selector("#files-modal", state="hidden")


# The names of the files (and folders) shown in the file window's list, in its order
NAMES = """() => [...document.querySelectorAll('#files-list .file-row:not(.up-row) .name-clamp')]
  .map((el) => el.textContent)"""
# Whether Search has some text, and the files (and folders) shown are those (any order)
SEARCHED = f"""([text, names]) => document.querySelector('#files-filter').value === text
  && JSON.stringify(({NAMES})().sort()) === JSON.stringify([...names].sort())"""
# Its rows, marked: one drawn anew has no mark
MARK = """() => document.querySelectorAll('#files-list .file-row')
  .forEach((el) => { el.dataset.kept = 1; })"""
