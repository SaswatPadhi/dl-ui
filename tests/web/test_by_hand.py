"""Downloads from hosts without a plugin, on the page: taken over from their cards, what else can be
done in that window, and the plugin learned from one, looked through (review.js). The browser is a
stand-in (tests/support/browser.py)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from dlui.filehosts.hosts import PLUGINS
from tests.support.browser import Visit
from tests.test_by_hand import FREE, gets, goes_by
from tests.web.conftest import DESKTOP, PHONE, Hand, until
from tests.web.test_inspect import NEAR, RED, solving  # noqa: F401
from tests.web.test_takeover import OPEN, TAKE, Stuck, on_window

SAYS = """([id, text]) => document.querySelector(`.job[data-id="${id}"] .foot .says`)?.textContent
  === text"""
REVIEW = '.job[data-id="{}"] [data-action="review"]'
SHOWN = "() => document.querySelector('#review-sheet').open"


def add(solving: Any, page: Any, link: str, tool: str = "filehost") -> str:  # noqa: F811
    script = """async ([url, tool]) => {
      const headers = {'content-type': 'application/json'}, body = JSON.stringify({url, tool});
      const res = await fetch('api/jobs', {method: 'POST', headers, body});
      return (await res.json())[0].id; }"""
    return page.evaluate(script, [solving.files.url(link), tool])


def folder(solving: Any) -> Path:  # noqa: F811
    return solving.container.folder.parent / "config" / PLUGINS


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_host_without_a_plugin_is_taken_over(solving, viewport):  # noqa: F811
    """Its card says so, and its hand opens the browser: nothing did before, and its window waits
    till there's something to see. The window's menu opens a pop-up that was closed, and says what
    the page means: what's tapped then is the sentence that says so, not the page."""
    one = Stuck(solving.files)
    opens = threading.Event()
    closed = {"k": "ad", "t": 1, "url": "https://a.ads.test/1"}
    says: list[str | None] = [None, "Wait 2 hours"]

    def script(visit: Visit) -> None:
        assert opens.is_set()
        visit.say("seen", seen=closed)
        one.script(visit)

    solving.script = script
    page = solving.page(viewport)
    hand = Hand(page) if viewport == PHONE else None

    def tap(x: float, y: float) -> None:
        if hand:
            hand.tap_at(x, y)
        else:
            page.mouse.click(x, y)

    job = add(solving, page, "/page/9k2m7x4t1q")
    until(page, SAYS, [job, "No plugin"])
    opens.set()
    page.click(TAKE.format(job))
    assert page.evaluate(OPEN)
    until(page, NEAR, [10, 10, RED])
    tap(*on_window(page, 160, 100, one.size))
    assert one.clicked() == (160, 100)
    page.click("#inspect .inspect-more")
    page.click('#inspect [data-popup="ads.test"]')
    assert one.next("open")["link"] == closed["url"]
    page.click("#inspect .inspect-more")
    page.click('#inspect [data-means="limit"]')
    for text in says:
        tap(*on_window(page, 150, 90, one.size))
        told = one.did.get(timeout=10)
        while told["do"] == "mouse" and not told["down"]:  # (moved there; not pressed)
            told = one.did.get(timeout=10)
        assert (told["do"], told["x"], told["y"]) == ("read", 150, 90)
        solving.container.say(say="read", run=told["run"], text=text)
        if text is None:  # (another tap is waited for)
            until(page, "() => document.querySelector('.inspect-stage').matches('.pointing')")
    until(page, f"() => !({OPEN})()")
    until(page, SAYS, [job, "Bandwidth limit reached"])


def reviewed(
    solving: Any,  # noqa: F811
    link: str,
    viewport: dict = DESKTOP,
    ways: tuple[str, ...] = (),
) -> tuple[Any, str]:
    """A download done by hand (its plugin, if its host has one, got stuck), what was learned of it
    open to be looked through. ``ways``: the buttons that it went by, each after the other."""

    def script(visit: Visit) -> None:
        if visit.order["plugin"]:
            why = "no plugin step matched this page"
            visit.say("stuck", why=why, page=None, picture=None, html=None)
        if ways:
            goes_by(solving.files, visit, *ways)
        else:
            gets(solving.files)(visit)

    solving.script = script
    page = solving.page(viewport)
    job = add(solving, page, link)
    page.click(f'.job[data-id="{job}"] :is([data-action="take"], [data-action="solve"])')
    page.click(REVIEW.format(job), timeout=20_000)
    until(page, SHOWN)
    return page, job


def test_a_learned_plugin_is_looked_through_then_merged(solving):  # noqa: F811
    """Each part says where it's from. Merged, it's the host's plugin, and nothing's to be looked
    through any more."""
    page, job = reviewed(solving, "/page/9k2m7x4t1q", PHONE)
    text = page.inner_text("#review-code")
    assert "From the added link" in text and f"Clicked “{FREE['says']}”" in text
    assert page.inner_text("#review-title") == "Review Plugin file-host · 127"
    assert page.locator("#review-new").is_visible()
    page.click("#review-merge")
    until(page, f"() => !({SHOWN})()")
    until(page, f"() => !document.querySelector('{REVIEW.format(job)}')")
    made = json.loads((folder(solving) / "127.json").read_text())
    assert made["steps"] == [{"name": "free download", "press": "#free"}]


@pytest.mark.parametrize(
    ("link", "plugin"), [("/page/9k2m7x4t1q", "127.json"), ("/one/a/a.rar", "one.json")]
)
def test_a_learned_plugin_is_edited_before_its_saved(solving, link, plugin):  # noqa: F811
    """In the plugin editor, where it's saved: a new one, or one with what was added to it."""
    page, job = reviewed(solving, link)
    page.click("#review-edit")
    until(page, "() => document.querySelector('#plugins-text').value.includes('#free')")
    assert page.evaluate(REVIEWS, job)  # (not saved yet)
    typed = page.input_value("#plugins-text").replace("#free", "#slow")
    page.fill("#plugins-text", typed)
    page.click("#plugins-save")
    until(page, f"(id) => !({REVIEWS})(id)", job)
    assert (folder(solving) / plugin).read_text() == typed
    assert [*(folder(solving).parent / "recordings").glob("*/*")]  # (as it is once merged)


REVIEWS = "(id) => Boolean(document.querySelector(`.job[data-id='${id}'] [data-action=review]`))"


def test_what_a_plugin_gets_is_marked_and_the_rest_is_folded(solving):  # noqa: F811
    """A plugin that got stuck: what's far from the lines it would get is a tap away. Ignored, it
    stays as it was."""
    path = folder(solving) / "one.json"
    given = json.loads(path.read_text())
    given["steps"] = [{"name": f"step {n}", "press": f"#n{n}"} for n in range(12)]
    steps = ",\n    ".join(json.dumps(step) for step in given["steps"])
    text = json.dumps(given | {"steps": []}, indent=2).replace("[]", f"[\n    {steps}\n  ]")
    path.write_text(text)
    page, job = reviewed(solving, "/one/a/a.rar")
    added = "() => [...document.querySelectorAll('#review-code .code-line.added')]"
    lines = page.evaluate(f"{added}.map((line) => [line.textContent, line.checkVisibility()])")
    assert lines == [['    {"name": "free download", "press": "#free"}', True]]
    first = page.locator("#review-code .code-line").first
    assert not first.is_visible() and "· one" in page.inner_text("#review-title")
    page.click("#review-code .fold")
    assert first.is_visible() and not page.locator("#review-new").is_visible()
    page.click("#review-ignore")
    page.click(".ask .btn-danger")
    until(page, f"(id) => !({SHOWN})() && !({REVIEWS})(id)", job)
    assert path.read_text() == text


ROWS = """() => [...document.querySelectorAll('#review-parts .part')].map((row) =>
  ['.what', '.tag'].map((part) => row.querySelector(part)?.innerText.trim() ?? ''))"""
FOOT = "() => document.querySelector('#review-tried').innerText.trim()"


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_what_each_part_was_is_said_in_a_menu(solving, viewport):  # noqa: F811
    """The plugin's made anew as it's said, and tried on the recording: what it stops at says why,
    there and at the foot, which leads to it."""
    page, _ = reviewed(solving, "/page/9k2m7x4t1q", viewport, ("more", "free"))
    assert page.evaluate(FOOT) == "Reaches the download link"
    page.click("#review-tab-parts")
    assert not page.locator("#review-code").is_visible()
    as_it_was = [["“more”", "Step 1"], ["“free”", "Step 2"], ["a.rar\n4.9\u00a0KB", ""]]
    assert page.evaluate(ROWS) == as_it_was
    ticked = "() => document.querySelectorAll('#review-parts .tick').length"
    assert page.evaluate(ticked) == 3
    until(page, f"() => !({ticked})()")  # (for a moment)
    first = "#review-parts .part:nth-of-type(2)"
    page.click(f"{first} .tag")
    page.click(f"{first} [data-tag=out]")
    now = [["“more”", "Excluded"], ["“free”\nAppears only after “more”", "Step 1"], as_it_was[2]]
    until(page, f"(now) => JSON.stringify(({ROWS})()) === JSON.stringify(now)", now)
    assert page.evaluate(FOOT) == "Stops at “free”" and page.evaluate(ticked) == 0
    page.click("#review-tab-plugin")
    assert "#more" not in page.inner_text("#review-code")
    page.click("#review-tried [data-own]")
    assert page.locator(f"{first} .tag").is_visible()
    page.click(f"{first} .tag")
    page.click(f"{first} [data-tag=step]")
    until(page, f"(now) => JSON.stringify(({ROWS})()) === JSON.stringify(now)", as_it_was)
    page.click("#review-tab-plugin")
    assert "#more" in page.inner_text("#review-code")


def test_a_plugin_is_tried_on_the_saved_recordings_as_its_edited(solving):  # noqa: F811
    """In the plugin editor, where they're listed, and deleted. What isn't a plugin, as it's typed,
    leaves what there was."""
    page, _ = reviewed(solving, "/page/9k2m7x4t1q")
    page.click("#review-merge")
    until(page, f"() => !({SHOWN})()")
    page.click("[data-bs-target='#settings-modal']")
    page.click("#tab-btn-tools")
    page.click("#tool-list [data-plugins=filehost]")
    until(page, "() => document.querySelector('#plugins-text').value.includes('#free')")
    said = "(text) => document.querySelector('#plugins-tried .line').innerText.trim() === text"
    until(page, said, "Works on 1 of 1 saved recordings")
    text = page.input_value("#plugins-text")
    page.fill("#plugins-text", text.replace("#free", "#paid"))
    until(page, said, "Works on 0 of 1 saved recordings")
    page.click("#plugins-tried [data-saved]")
    row = page.inner_text("#plugins-tried .saved")
    assert "Stops at “Free download”: leads to the file, but no step clicks it" in row
    page.fill("#plugins-text", text.replace("#free", "#paid")[:-3])
    until(page, "() => document.querySelector('#plugins-tried').matches('.stale')")
    assert page.evaluate(said, "Works on 0 of 1 saved recordings")
    page.fill("#plugins-text", text)
    until(page, said, "Works on 1 of 1 saved recordings")
    page.click("#plugins-tried [data-delete]")
    page.click(".ask .btn-danger")
    until(page, "() => document.querySelector('#plugins-tried').hidden")
    recordings = solving.container.folder.parent / "config/file-host/recordings/127"
    assert [*recordings.iterdir()] == []
