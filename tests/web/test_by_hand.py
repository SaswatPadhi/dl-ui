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
from tests.test_by_hand import FREE, counted, gets, goes_by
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


GUIDE = """() => document.querySelector('.inspect-guide').innerText.trim()
  .replace(/\\s*\\n\\s*/g, '|')"""
# Where the outline is on the picture, in the screen's pixels (null: there's none)
OUTLINED = """() => {
  const outline = document.querySelector('.inspect-outline');
  if (outline.hidden) return null;
  const canvas = document.querySelector('.inspect-screen'), on = canvas.getBoundingClientRect();
  const { x, y, width, height } = outline.getBoundingClientRect();
  const scale = on.width / canvas.width; // (its edge is 3 px around it)
  return [x + 3 - on.x, y + 3 - on.y, width - 6, height - 6].map((n) => Math.round(n / scale));
}"""


def reads(page: Any, said: str) -> None:
    until(page, f"(said) => ({GUIDE})() === said", said)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_host_without_a_plugin_is_taken_over(solving, viewport):  # noqa: F811
    """Its card says so, and its hand opens the browser: nothing did before, and its window waits
    till there's something to see. A pop-up that's blocked is said, and opened by a button. With
    Select element, what's tapped is dl-ui's, not the page's: it's outlined, and marked as what it
    is."""
    one = Stuck(solving.files)
    opens = threading.Event()
    closed = {"k": "ad", "t": 1, "url": "https://a.ads.test/1"}
    found = {"box": [140, 80, 60, 20], "text": "Wait 2 hours", "seconds": 7200, "by": "#sorry"}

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
    reads(page, "Pop-up blocked: ads.test|Open")
    page.click("#inspect [data-open]")
    assert one.next("open")["link"] == closed["url"]
    until(page, NEAR, [10, 10, RED])
    tap(*on_window(page, 160, 100, one.size))
    assert one.clicked() == (160, 100)
    page.click("#inspect .inspect-select")
    for there in (None, found):
        reads(page, "Select an element on the page")  # (nothing's there: another tap is waited for)
        tap(*on_window(page, 150, 90, one.size))
        told = one.did.get(timeout=10)
        while told["do"] == "mouse" and not told["down"]:  # (moved there; not pressed)
            told = one.did.get(timeout=10)
        assert (told["do"], told["x"], told["y"]) == ("read", 150, 90)
        solving.container.say(say="read", run=told["run"], found=there)
    marks = "Countdown|Captcha|Download limit|File removed|Premium only"
    reads(page, f"Mark selection as|{marks}")
    assert page.evaluate(OUTLINED) == found["box"]
    page.click('#inspect [data-as="limit"]')
    until(page, f"() => !({OPEN})()")
    until(page, SAYS, [job, "Bandwidth limit reached"])


def test_what_dl_ui_finds_on_a_page_is_outlined_and_asked_about(solving):  # noqa: F811
    """What the plugin lacks is said till the page is touched. A countdown is said as it goes; what
    may be a limit, or a removed file, is asked about, and once dismissed, not again, though it
    counts down. Each is outlined where it's in view, and as the picture's moved. A captcha that's
    marked is the browser's to record. Esc puts Select element away before the window."""
    one = Stuck(solving.files)
    solving.script = one.script
    page = solving.page(DESKTOP)
    job = solving.add(page, "/three/a/a.rar")[0]
    page.click(f'.job[data-id="{job}"] [data-action="take"]')
    until(page, NEAR, [10, 10, RED])
    reads(page, "Button covered: “Free”|Continue manually")
    page.mouse.click(*on_window(page, 100, 50, one.size))
    reads(page, "")
    run = one.next("mouse")["run"]

    def marks(*given: dict) -> None:
        solving.container.say(say="marks", run=run, marks=list(given))

    marks({"as": "count", "box": [20, 10, 30, 20], "text": None, "seconds": 65})
    reads(page, "Countdown: 1:05")
    assert page.evaluate(OUTLINED) == [20, 10, 30, 20]
    page.click("#inspect .inspect-fit")  # (as big as it is)
    until(page, f"() => String(({OUTLINED})()) === '20,10,30,20'")
    marks({"as": "count", "box": None, "text": None, "seconds": 64})
    reads(page, "Countdown: 1:04")
    assert page.evaluate(OUTLINED) is None  # (out of view)
    gone = {"as": "gone", "box": [0, 0, 9, 9], "text": "Not found", "seconds": None}
    marks({"as": "limit", "box": None, "text": "Wait 1:05:00", "seconds": 3900}, gone)
    reads(page, "Possible download limit: 1 h 5 min|Confirm|Dismiss")
    page.click("#inspect [data-dismiss]")
    reads(page, "Possible file removal|Confirm|Dismiss")
    page.click("#inspect [data-dismiss]")
    reads(page, "")
    later = {"as": "limit", "box": None, "text": "Wait 1:04:59", "seconds": 3899}
    marks(later, gone, {"as": "count", "box": None, "text": None, "seconds": 9})
    reads(page, "Countdown: 0:09")  # (neither is asked about anew)
    marks()
    reads(page, "")
    page.click("#inspect .inspect-select")
    page.keyboard.press("Escape")
    reads(page, "")
    page.click("#inspect .inspect-select")
    page.mouse.click(*on_window(page, 100, 50, one.size))
    found = {"box": [90, 40, 40, 30], "text": None, "seconds": None, "by": "#puzzle"}
    solving.container.say(say="read", run=one.next("read")["run"], found=found)
    page.click('#inspect [data-as="captcha"]')
    assert one.next("mark")["as"] == "captcha"
    reads(page, "Captcha marked")
    assert page.evaluate(OUTLINED) == found["box"]
    marks({"as": "gone", "box": None, "text": "No such file", "seconds": None, "by": "#sorry"})
    reads(page, "Possible file removal|Confirm|Dismiss")  # (once the notice has gone)
    page.click("#inspect [data-confirm]")
    until(page, f"() => !({OPEN})()")
    until(page, SAYS, [job, "Three: No such file"])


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
    # (it's there to review before its file is, whose size it says)
    page.locator(f'.job[data-id="{job}"]', has_text="Finished").wait_for(timeout=20_000)
    page.click(REVIEW.format(job))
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
    """In the Config Editor, where it's saved: a new one, or one with what was added to it."""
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


def test_the_editor_closed_before_a_learned_plugin_is_in_it(solving):  # noqa: F811
    """Nothing's left of it there, once what its file has comes."""
    page, _ = reviewed(solving, "/one/a/a.rar")
    held: list = []
    page.route("**/plugins/one.json", held.append)
    page.click("#review-edit")
    with page.expect_request("**/plugins/one.json"):
        pass
    page.click("#plugins-sheet .btn-close")
    with page.expect_response("**/plugins/one.json"):
        held[0].continue_()
    page.wait_for_timeout(100)
    assert page.evaluate("() => document.querySelector('#plugins-text').value") == ""
    assert not page.errors


def test_a_plugin_that_works_is_improved_from_its_downloads_card(solving):  # noqa: F811
    """What's in place of a line is under it, and says why. Ignored, it stays as it was."""
    path = folder(solving) / "three.json"
    free = {"name": "free", "press": "#free", "wait": "x"}
    given = {**json.loads(path.read_text()), "file": ["/files/"], "steps": []}
    text = json.dumps(given, indent=2).replace("[]", f"[\n    {json.dumps(free)}\n  ]")
    path.write_text(text)
    solving.script = lambda visit: counted(solving.files, visit)
    page = solving.page(DESKTOP)
    job = add(solving, page, "/three/a/a.rar")
    chip = REVIEW.format(job)
    page.wait_for_selector(chip)
    assert page.inner_text(chip) == "Improve plugin"
    page.click(chip)
    until(page, SHOWN)
    assert page.inner_text("#review-title") == "Improve Plugin file-host · three"
    code = page.inner_text("#review-code")
    assert "Reads the countdown from its own element, not the whole page" in code
    lines = """() => [...document.querySelectorAll('#review-code :is(.added, .removed).code-line')]
      .map((line) => [line.classList.contains('removed'), line.textContent.replace(/,$/, '')])
      .map(([removed, text]) => [removed, JSON.parse(text)])"""
    wait = {"name": "countdown", "wait": r"^\d+$", "in": "#left"}
    rest = {"name": "free", "press": "#free"}
    assert page.evaluate(lines) == [[True, free], [False, wait], [False, rest]]
    page.click("#review-ignore")
    assert "will not be suggested again" in page.inner_text("dialog.ask")
    page.click(".ask .btn-danger")
    until(page, f"(id) => !({SHOWN})() && !({REVIEWS})(id)", job)
    assert path.read_text() == text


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
    """In the Config Editor, where they're listed, and deleted. What isn't a plugin, as it's typed,
    leaves what there was."""
    page, _ = reviewed(solving, "/page/9k2m7x4t1q")
    page.click("#review-merge")
    until(page, f"() => !({SHOWN})()")
    page.click("[data-bs-target='#settings-modal']")
    page.click("#tab-btn-tools")
    page.click("#tool-list [data-config=filehost]")
    page.click("#plugins-list [data-path='127.json']")
    until(page, "() => document.querySelector('#plugins-text').value.includes('#free')")
    said = "(text) => document.querySelector('#plugins-tried .line').innerText.trim() === text"
    until(page, said, "Works on 1 of 1 saved recordings")
    text = page.input_value("#plugins-text")
    page.fill("#plugins-text", text.replace("#free", "#paid"))
    until(page, said, "Works on 0 of 1 saved recordings")
    page.click("#plugins-tried [data-saved]")
    row = page.inner_text("#plugins-tried .saved")
    assert "Stops at “Free download”: leads to the file, but no step clicks it" in row
    wrong = "(text) => document.querySelector('#plugins-tried .wrong')?.textContent.includes(text)"
    marked = "() => document.querySelectorAll('.code-line.wrong').length"
    page.fill("#plugins-text", text.replace("#free", "#paid")[:-3])
    until(page, wrong, "Invalid JSON")
    assert page.evaluate(marked) == 1
    page.fill("#plugins-text", text.replace('"steps":', '"step":'))
    until(page, wrong, "unknown keys: step")
    assert page.evaluate(marked) == 1
    page.fill("#plugins-text", "{}")
    until(page, wrong, 'missing "name", "links", "pages"')
    assert page.evaluate(marked) == 0
    page.fill("#plugins-text", text)
    until(page, said, "Works on 1 of 1 saved recordings")
    assert page.locator("#plugins-tried .wrong").count() == 0
    assert page.evaluate(marked) == 0
    page.click("#plugins-tried [data-delete]")
    page.click(".ask .btn-danger")
    until(page, "() => document.querySelector('#plugins-tried').hidden")
    recordings = solving.container.folder.parent / "config/file-host/recordings/127"
    assert [*recordings.iterdir()] == []
