"""What the page takes of a browser: each thing done in its windows keeps it busy for so many
seconds at most, and a window has so many elements at most, however many files it's of."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.perf.conftest import BIG_ID, PER_TAB, PROFILES, Cost, Costs, DlUi
from tests.web.conftest import DESKTOP, FADED_IN, until

BUSY = 4  # seconds, for each step
CARDS, FILES = 20_000, 5000  # elements (a card has some 30, a tab's alone; a window, its files in
# view alone)
TASKS = 40_000  # elements in Tasks, of so many downloads at work, on so many sites
WORKING, SITES = 300, 50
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
SORT = "#files-sort [data-sort={}]"
SORTED = "() => document.querySelector('#files-sort [data-sort={}]').ariaPressed === 'true'"
# Whether the file of the ``n``th of what ``selector`` finds is in view: the window draws only
# what's near the view, so till it's drawn anew after a scroll, those it has are from where it was
SEEN = """([selector, n]) => {
  const el = document.querySelectorAll(selector)[n];
  if (!el) return false;
  const at = el.closest('[data-idx]').getBoundingClientRect();
  const view = document.querySelector('#files-modal .modal-body').getBoundingClientRect();
  return at.bottom > view.top && at.top < view.bottom; }"""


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
        loaded = f"() => document.querySelectorAll('#jobs .job').length >= {PER_TAB}"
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

    def sort(self, key: str) -> None:
        """A step: the window's files sorted anew, by ``key``."""
        self.take(f"by {key}", lambda: self.page.click(SORT.format(key)), SORTED.format(key))

    def scroll(self) -> None:
        self.page.mouse.move(640, 450)
        for _ in range(30):
            self.page.mouse.wheel(0, 800)
            self.page.wait_for_timeout(30)

    def over(self) -> list[Cost]:
        self.context.close()
        most = {"#jobs": CARDS, "#tasks-modal": TASKS}.get(self.within, FILES)
        return [*self.costs, Cost(f"{self.name}: elements", self.most, most, "")]


def test_the_queue(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """A thousand downloads, as many in each profile's tab: one scrolled, each other one opened,
    and all of them filtered."""
    cards, box = "document.querySelectorAll('#jobs .job').length", "#queue-filter"
    tab = "document.querySelector('.queue-tab[aria-selected=\"true\"]')?.dataset.proxy"

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Queue", "#jobs")
        page = steps.page
        steps.take("scrolled", steps.scroll)
        for n, proxy in enumerate(PROFILES[1:], 2):
            opened = f"() => {tab} === '{proxy}' && {cards} === {PER_TAB}"
            steps.take(f"tab {n}", lambda its=f"#queue-tab-{proxy}": page.click(its), opened)
        steps.take("filtered", lambda: page.fill(box, "gallery 1"), f"() => {cards} < 50")
        steps.take("all shown", lambda: page.fill(box, ""), f"() => {cards} === {PER_TAB}")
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
    """Five thousand files in one folder of the downloads, some of them viewed; then two thousand
    copies of one picture, by how many each matches."""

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
        page.keyboard.press("Backspace")  # (up: the downloads)
        until(page, f"() => {some('removed')}")
        copies = page.get_by_text("removed", exact=True)
        steps.take("a folder of copies", copies.click, f"() => {some('00005.jpg')}")
        steps.sort("matches")
        return steps.over()

    costs.check(goes)


@pytest.mark.skipif(not shutil.which("7zz"), reason="7-Zip isn't installed")
def test_an_archive_of_thousands(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """Twenty thousand files in a zip in the downloads, opened as a folder."""
    others = f"[...{TILES}].some((el) => !el.textContent.includes('1234'))"

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Archive")
        page = steps.page
        page.click("#open-downloads")
        until(page, FADED_IN)
        page.get_by_text("archives", exact=True).click()
        until(page, f"() => {some('big.zip')}")
        zipped = page.get_by_text("big.zip", exact=True)
        steps.take("opened", zipped.click, f"() => {some('file 00005')}")
        steps.take("scrolled", steps.scroll)
        steps.take("searched", lambda: page.fill("#files-filter", "1234"), f"() => !{others}")
        steps.take("all shown", lambda: page.fill("#files-filter", ""), f"() => {others}")
        return steps.over()

    costs.check(goes)


def test_thousands_of_duplicates(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """Three thousand sets of duplicates: some trashed at once (and put back after), some looked at
    one by one."""
    boxes = "#files-list .stack input"  # (the first's: thousands of files)

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Duplicates")
        page = steps.page

        def choose() -> None:
            page.locator(boxes).nth(1).click()
            page.evaluate(TOP, 3000)
            page.wait_for_timeout(300)
            page.locator(boxes).nth(20).click(modifiers=["Shift"])

        steps.take("opened", lambda: page.click("#open-dupes"), THERE, FADED_IN)
        steps.take("scrolled", steps.scroll)
        page.evaluate(TOP, 0)
        until(page, SEEN, [boxes, 0])  # (else the second box may be one from where it was)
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
        steps.sort("updated")
        measured = steps.over()
        if gone := [entry["id"] for entry in dlui.ask("/api/trash")[0]["entries"]]:
            dlui.ask("/api/trash/restore", {"ids": gone})  # (for its next try, and what's next)
        return measured

    costs.check(goes)


def at_work(look: int) -> list[dict]:
    """What Tasks is told at its ``look``th look: downloads at work on their sites, over three
    profiles, each finding its files' sizes, thumbnails and previews, one of each under way or
    waiting, and more waiting. At each look, a tenth of them are on their next files."""
    began, kinds = datetime.now(UTC).isoformat(timespec="seconds"), ("sizes", "pictures", "clips")
    working: dict[str, list[dict]] = {}
    for n in range(WORKING):
        on = (look + n) // 10  # (the file it's on)
        groups = [
            {
                "kind": kind,
                "tasks": [{"id": f"{kind}{on}", "what": f"{on:04d}.jpg", "began": began}],
                "waiting": 20,
            }
            for kind in kinds
        ]
        for k, group in enumerate(groups):
            if (n + k + on) % 2:
                group["tasks"][0]["began"] = None
        job = {"id": f"done{n:06d}", "site": f"site{n % SITES}.example", "groups": groups}
        working.setdefault(PROFILES[n % 3], []).append(job)
    return [{"profile": profile, "jobs": jobs} for profile, jobs in working.items()]


def test_tasks(browser: Any, dlui: DlUi, costs: Costs) -> None:
    """Three hundred downloads at work, on fifty sites, over three profiles: the window opened, told
    anew at each look, and all of it folded and unfolded."""
    looks: list[int] = []
    hosts = "document.querySelectorAll('#tasks-tree .task-host').length"
    sites = len({(one["profile"], job["site"]) for one in at_work(0) for job in one["jobs"]})

    def answer(route: Any) -> None:
        looks.append(len(looks))
        route.fulfill(json=at_work(len(looks)))

    def goes() -> list[Cost]:
        steps = Steps(browser, dlui.url, "Tasks", "#tasks-modal")
        page = steps.page
        page.route("**/api/tasks", answer)

        def looked_again() -> None:
            till = len(looks) + 5
            while len(looks) < till:
                page.wait_for_timeout(50)

        opened = f"() => {hosts} === {sites}"
        steps.take("opened", lambda: page.click("[data-bs-target='#tasks-modal']"), opened)
        steps.take("told anew 5 times", looked_again)
        steps.take("all folded", lambda: page.click("#tasks-folds [data-fold=all]"))
        steps.take("all unfolded", lambda: page.click("#tasks-folds [data-fold=none]"))
        return steps.over()

    costs.check(goes)
