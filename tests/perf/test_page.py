"""What the page takes of a browser: each thing done in its windows keeps it busy for so many
seconds at most, and a window has so many elements at most, however many files it's of."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tests.perf.conftest import BIG_ID, Cost, Costs, DlUi
from tests.web.conftest import DESKTOP, FADED_IN, until

BUSY = 4  # seconds, for each step
CARDS, FILES = 40_000, 5000  # elements (a card has some 40; a window, its files in view alone)
# As a password manager's extension does: each time the page changes, it looks at where its fields
# are, and whether they're seen
LOOKS = """addEventListener('DOMContentLoaded', () => {
let soon = false;
new MutationObserver(() => {
  if (soon) return;
  soon = true;
  setTimeout(() => { soon = false; for (const el of document.querySelectorAll('input, button, a')) {
    el.getBoundingClientRect(); getComputedStyle(el).visibility; } }, 50);
}).observe(document.body, { attributes: true, childList: true, subtree: true }); });"""
TILES = "document.querySelectorAll('#files-list [data-idx]')"
THERE = f"() => {TILES}.length > 5"
SHOWS = "() => document.querySelector('#files-modal').dataset.window"
TOP = "(y) => { document.querySelector('#files-modal .modal-body').scrollTop = y; }"


def some(name: str) -> str:
    """Whether one of the files on the page has ``name`` in its own."""
    return f"[...{TILES}].some((el) => el.textContent.includes('{name}'))"


class Steps:
    """The page, freshly loaded, and what each step taken in it costs."""

    def __init__(self, browser: Any, url: str, name: str, within: str = "#files-modal") -> None:
        self.context = browser.new_context(viewport=DESKTOP)
        self.context.add_init_script(LOOKS)
        self.page = self.context.new_page()
        self.name, self.within, self.costs, self.most = name, within, [], 0
        self.cdp = self.context.new_cdp_session(self.page)
        self.cdp.send("Performance.enable")
        loaded = "() => document.querySelectorAll('#jobs .job').length > 400"
        self.take("the page loaded", lambda: self.page.goto(url), loaded, before=0)

    def busy(self) -> float:
        """The seconds its main thread has worked since it was loaded."""
        said = self.cdp.send("Performance.getMetrics")["metrics"]
        return next(one["value"] for one in said if one["name"] == "TaskDuration")

    def take(
        self, what: str, act: Callable[[], Any], *then: str, before: float | None = None
    ) -> None:
        """A step: ``act``, till what's to come of it is (``then``), and it has settled.
        (``before``: how long the page had been busy till then: a page loaded counts anew.)"""
        before = self.busy() if before is None else before
        act()
        self.settles(*then)
        self.costs.append(Cost(f"{self.name}: {what}", self.busy() - before, BUSY, "s"))
        count = self.page.evaluate(
            "(s) => document.querySelector(s).querySelectorAll('*').length", self.within
        )
        self.most = max(self.most, count)

    def settles(self, *scripts: str) -> None:
        for script in scripts:
            until(self.page, script, timeout=60_000)
        self.page.wait_for_timeout(500)

    def scroll(self) -> None:
        self.page.mouse.move(640, 450)
        for _ in range(30):
            self.page.mouse.wheel(0, 800)
            self.page.wait_for_timeout(30)

    def over(self) -> list[Cost]:
        self.context.close()
        most = CARDS if self.within == "#jobs" else FILES
        return [*self.costs, Cost(f"{self.name}: elements", self.most, most, "")]


def test_the_queue(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """Five hundred downloads."""

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Queue", "#jobs")
        steps.take("scrolled", steps.scroll)
        return steps.over()

    costs.check(goes)


def test_a_gallery_of_thousands(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """The file picker of ten thousand files."""

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "File picker")
        page, others = steps.page, f"[...{TILES}].some((el) => !el.textContent.includes('0123'))"
        card = f".job[data-id={BIG_ID}] .job-open"
        steps.take("opened", lambda: page.click(card), THERE, FADED_IN)
        steps.take("scrolled", steps.scroll)
        steps.take("searched", lambda: page.fill("#files-filter", "0123"), f"() => !{others}")
        steps.take("all shown", lambda: page.fill("#files-filter", ""), f"() => {others}")
        steps.take("none chosen", lambda: page.click("#files-modal [data-select=none]"))
        steps.take("all chosen", lambda: page.click("#files-modal [data-select=all]"))
        steps.take("as pictures", lambda: page.click("#files-modal [data-view=grid]"))
        return steps.over()

    costs.check(goes)


def test_a_folder_of_thousands(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """Five thousand files in one folder of the downloads, some of them viewed."""

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Downloads")
        page, viewer = steps.page, "document.querySelector('#viewer').open"
        steps.take("opened", lambda: page.click("#open-downloads"), THERE, FADED_IN)
        notes = page.get_by_text("notes", exact=True)
        steps.take("a big folder", notes.click, f"() => {some('note 00005')}")
        steps.take("scrolled", steps.scroll)
        page.evaluate(TOP, 0)
        until(page, f"() => {some('note 00000')}")
        play = page.locator("#files-list [data-play]").first
        steps.take("a file viewed", play.click, f"() => {viewer}")
        steps.take("ten more", lambda: [page.keyboard.press("ArrowRight") for _ in range(10)])
        steps.take("back", lambda: page.keyboard.press("Escape"), f"() => !{viewer}")
        return steps.over()

    costs.check(goes)


def test_thousands_of_duplicates(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """Three thousand sets of duplicates: some trashed at once, some looked at one by one."""

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Duplicates")
        page = steps.page

        def choose() -> None:
            boxes = page.locator("#files-list .stack input")  # (the first's: thousands of files)
            boxes.nth(1).click()
            page.evaluate(TOP, 3000)
            page.wait_for_timeout(300)
            boxes.nth(20).click(modifiers=["Shift"])

        steps.take("opened", lambda: page.click("#open-dupes"), THERE, FADED_IN)
        steps.take("scrolled", steps.scroll)
        page.evaluate(TOP, 0)
        page.wait_for_timeout(300)
        steps.take("some chosen", choose)
        trashed = "() => !document.querySelector('#sets-trash .spinner-border')"
        steps.take("trashed", lambda: page.click("#sets-trash"), trashed)
        for n in range(1, 4):
            page.evaluate(TOP, 2000 * n)
            page.wait_for_timeout(300)
            one = page.locator("#files-list .stack .pic").nth(18)
            steps.take(
                f"one opened ({n})",
                one.click,
                f"() => ({SHOWS})() === 'dupes' && {TILES}.length > 1",
            )
            title = page.locator("#files-path [data-to]")
            steps.take(
                f"and left ({n})",
                title.click,
                f"() => ({SHOWS})() === 'sets' && {TILES}.length > 5",
            )
        return steps.over()

    costs.check(goes)
