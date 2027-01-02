"""A file's copies, in a browser: the icon of a file that has some, which shows them in the file
window, and the way back to where it was (what was chosen there kept); each as it's compared;
their orders; to the trash or ignored, and back by Undo; Downloads' files' too. What the server
says of copies (planned) is answered here."""

from __future__ import annotations

import io
import re
from typing import Any

import pytest

from dlui.downloaders import Item
from dlui.media import shrink
from dlui.media.thumbs import thumb_id
from dlui.queue.dupes import folder as dupes_folder
from tests.support.servers import scene
from tests.web.conftest import (
    AT,
    DESKTOP,
    NAMES,
    close_files,
    gallery,
    open_page,
    scrolled_to,
    serve,
    settled,
    stays,
    until,
)

CARD = ".job[data-id=done00]"
SAVE = "() => document.querySelector('#files-save').textContent.split(' \u00b7 ')[0]"
WINDOW = "() => document.querySelector('#files-modal').dataset.window"
# Each file with an icon: its name, and what its icon says
ICONS = """() => [...document.querySelectorAll('#files-list [data-dupes]')].map((btn) => [
  btn.closest('[data-idx]').querySelector('.name-clamp, .name').textContent,
  btn.getAttribute('aria-label')])"""
# A job's file (b.jpg, downloaded), and its copies: the same bytes elsewhere; a bigger one that
# looks alike, in Downloads; and one not downloaded, still being compared
FILE = {
    "job": "done00",
    "idx": 1,
    "name": "b.jpg",
    "size": 3_000_000,
    "width": 4032,
    "height": 3024,
    "done": True,
}
COPIES = [
    {
        "job": "done01",
        "idx": 7,
        "name": "dump/b.jpg",
        "size": 3_000_000,
        "width": 4032,
        "height": 3024,
        "done": True,
        "exact": True,
        "visual": 1,
        "named": 1,
        "overall": 1,
    },
    {
        "path": "misc/b-full.jpg",
        "name": "b-full.jpg",
        "size": 9_000_000,
        "width": 8064,
        "height": 6048,
        "done": True,
        "visual": 0.97,
        "named": 0.22,
        "overall": 0.78,
    },
    {
        "job": "done02",
        "idx": 3,
        "name": "b (1).jpg",
        "size": 2_000_000,
        "done": False,
        "visual": None,
        "named": 0.96,
        "overall": None,
    },
]


def row(name: str) -> str:
    """A file's row, by its name."""
    return f"#files-list [data-idx]:has([title='{name}'])"


def at(n: int) -> str:
    """The row ``n``th in the order shown."""
    return f"#files-list .files-block > .file-row:nth-child({n})"


def says(page: Any, label: str) -> None:
    """Save's button says how many are chosen."""
    until(page, f"(label) => ({SAVE})() === label", label)


def shown(page: Any, names: list[str]) -> None:
    """The window's files are those, in that order."""
    until(page, f"(names) => JSON.stringify(({NAMES})()) === JSON.stringify(names)", names)


def asked(page: Any, posted: list, n: int) -> None:
    """Once ``n`` requests are in (their answers run here, as the page waits)."""
    for _ in range(100):
        if len(posted) >= n:
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"asked {len(posted)} times, not {n}: {posted}")


def counted(listed: str, dupes: dict) -> Any:
    """Its files as the server lists them, with how many copies some have (``dupes``, by number or
    name)."""

    def answer(route: Any) -> None:
        if route.request.method != "GET":
            return route.continue_()
        try:
            said = route.fetch().json()
        except Exception:  # (the page closed meanwhile)
            return None
        add = lambda it: it | ({"dupes": dupes[it[listed]]} if it[listed] in dupes else {})  # noqa: E731
        route.fulfill(
            json=[add(it) for it in said]
            if isinstance(said, list)
            else said | {"entries": [add(e) for e in said["entries"]]}
        )
        return None

    return answer


def test_a_files_copies_open_from_its_icon_and_back_as_it_was(browser):
    """A file with copies has an icon that says how many, and how many are downloaded (one that's
    alone has none): tapped, its copies are shown in the file window, the file itself first, the
    surest next. Back (by its title's first, or the browser's), the job's files are as they were,
    what was chosen but not saved too; closed from its copies, the window asks first, as there."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg")]
    files[1].done = True
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3], 2: [1, 1]}))
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": FILE, "copies": COPIES})
        )
        page.click(CARD)
        until(page, f"() => ({ICONS})().length")
        assert page.evaluate(ICONS) == [["b.jpg", "Duplicates: 4 items, 3 downloaded"]]
        page.uncheck(f"{row('d.jpg')} input")
        says(page, "Save 3 files")
        with page.expect_request(re.compile(r"/api/dupes\?job=done00&idx=1$")):
            page.click(f"{row('b.jpg')} [data-dupes]")
        shown(
            page, ["b.jpg", "b.jpg", "b-full.jpg", "b (1).jpg"]
        )  # (the same bytes, 78%, still compared)
        page.click("#files-path [data-to]")
        until(page, f"() => ({WINDOW})() === 'job'")
        says(page, "Save 3 files")
        assert not page.is_checked(f"{row('d.jpg')} input")
        page.click(f"{row('b.jpg')} [data-dupes]")
        until(page, f"() => ({WINDOW})() === 'dupes'")
        page.click("#files-modal .btn-close")
        page.click("dialog.ask button[value='']")  # (Keep choosing)
        page.wait_for_selector("dialog.ask", state="detached")
        assert page.is_visible("#files-modal")
        page.go_back()
        until(page, f"() => ({WINDOW})() === 'job'")
        says(page, "Save 3 files")
        page.click(f"{row('b.jpg')} [data-dupes]")
        until(page, f"() => ({WINDOW})() === 'dupes'")
        page.click("#files-modal .btn-close")
        with page.expect_request("**/api/jobs/done00/items") as saved:
            page.click("dialog.ask button[value=ok]")  # (Save: the choice it came from)
        assert 3 not in saved.value.post_data_json["selected"]
        page.wait_for_selector("#files-modal", state="hidden")
        page.context.close()
        assert not page.errors


def test_each_files_copies_have_a_search_of_their_own(browser):
    """What was typed in Search over a file's copies last is there as they're shown again, and not
    over another file's."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg", "c.jpg")]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3], 2: [4, 3]}))
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": FILE, "copies": COPIES})
        )
        page.click(CARD)

        def copies(name: str, text: str, count: int) -> None:
            page.click(f"{row(name)} [data-dupes]")
            until(
                page,
                f"""([text, count]) => ({WINDOW})() === 'dupes' && ({NAMES})().length === count
                  && document.querySelector('#files-filter').value === text""",
                [text, count],
            )

        def back() -> None:
            page.click("#files-path [data-to]")
            until(page, f"() => ({WINDOW})() === 'job'")

        copies("b.jpg", "", 4)
        page.fill("#files-filter", "full")
        back()
        copies("c.jpg", "", 4)
        back()
        copies("b.jpg", "full", 1)
        page.context.close()
        assert not page.errors


def test_a_copy_still_compared_fills_in_as_it_is(browser):
    """While a file's copies are still being compared, the window asks for them again soon, and
    draws each as it's compared: how alike it is overall and by its picture, and its place in the
    order. Once they all are, its title no longer says so, and it asks less often."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg")]
    files[1].done = True
    compared = {"file": FILE, "copies": [*COPIES[:2], COPIES[2] | {"visual": 0.95, "overall": 0.9}]}
    asks, held = [], []

    def answer(route: Any) -> None:
        asks.append(route.request.url)
        if len(asks) == 1:
            route.fulfill(json={"file": FILE, "copies": COPIES, "comparing": True})
        elif len(asks) == 2:
            held.append(route)  # (answered once what was shown till then is checked)
        else:
            route.fulfill(json=compared)

    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.clock.install()  # (its time stepped on here)
        page.reload()
        page.wait_for_selector("#conn.ok")
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3]}))
        page.route("**/api/dupes?*", answer)
        page.click(CARD)
        page.click(f"{row('b.jpg')} [data-dupes]")
        shown(page, ["b.jpg", "b.jpg", "b-full.jpg", "b (1).jpg"])
        via = "() => document.querySelector('#files-via').textContent"
        assert page.evaluate(via) == "4 items \u00b7 3 downloaded \u00b7 Still comparing"
        copy = row("b (1).jpg")
        assert page.get_attribute(f"{copy} .dupe-pill", "title") == "Still comparing"
        assert page.get_attribute(f"{copy} .dupe-ring", "aria-label") == "Picture: still comparing"
        page.clock.run_for(3000)
        asked(page, asks, 2)
        held[0].fulfill(json=compared)
        shown(page, ["b.jpg", "b.jpg", "b (1).jpg", "b-full.jpg"])
        assert page.get_attribute(f"{copy} .dupe-pill", "title") == "90% alike overall"
        assert page.get_attribute(f"{copy} .dupe-ring", "aria-label") == "Picture 95% alike"
        assert page.evaluate(via) == "4 items \u00b7 3 downloaded"
        page.clock.run_for(5000)
        page.wait_for_timeout(200)  # (an answer to wait for, if it had asked)
        assert len(asks) == 2
        page.clock.run_for(12000)
        asked(page, asks, 3)
        page.context.close()
        assert not page.errors


# Where each tile's picture, its tool's chip and its rings are, and the first of these (null: none):
# [left, right, top, bottom]; and what the chip says: its words, how big they are, whether there's
# an ellipsis for them, and what it says hovered
BOX = """(el) => {
  if (!el) return null;
  const { left, right, top, bottom } = el.getBoundingClientRect();
  return [left, right, top, bottom]; }"""
MARKS = f"""() => [...document.querySelectorAll('#files-list .file-tile')].map((tile) => {{
  const [pic, chip, rings, ring] = ['.pic', '.pic > .tool', '.pic > .dupe-rings', '.dupe-ring']
    .map((part) => tile.querySelector(part));
  const said = chip && {{ words: chip.textContent, title: chip.title,
    size: parseFloat(getComputedStyle(chip).fontSize),
    dots: getComputedStyle(chip, '::after').content !== 'none' }};
  return [...[pic, chip, rings, ring].map({BOX}), said]; }})"""
# The same of each row in the list: the row, its rings and its chip
SIDES = f"""() => [...document.querySelectorAll('#files-list .file-row')].map((row) =>
  [row, row.querySelector('.dupe-rings'), row.querySelector('.tool')].map({BOX}))"""


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_a_copys_tool_is_beside_its_rings(browser, width):
    """Each copy's tool, the one that its download has (none: it's in the download folder alone). In
    the grid, a chip at its picture's bottom left, on its rings' middle line and clear of them,
    however many to a row: they're smaller on smaller tiles; where there's no room for its name,
    the chip has an ellipsis for it, and says it hovered. In the list, under its rings, both
    together on the row's middle line, at its end."""
    tools = ["curl", "gallerydl", None, "megatools"]
    names = ["curl", "gallery-dl", None, "megatools"]
    file, *found = (it | {"tool": tool} for it, tool in zip([FILE, *COPIES], tools, strict=True))
    files = [Item("a.jpg", "a.jpg"), Item("b.jpg", "b.jpg", done=True)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, {"width": width, "height": 800})
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3]}))
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": file, "copies": found})
        )
        page.click(CARD)
        page.click(f"{row('b.jpg')} [data-dupes]")
        until(page, f"() => ({WINDOW})() === 'dupes'")
        smallest = 24.0  # (px: how big a ring is at most)
        for cols in range(1, 5):
            choose = "(n) => document.querySelector(`#files-modal [data-cols='${n}']`).click()"
            page.evaluate(choose, cols)
            until(page, "() => document.querySelectorAll('#files-list .file-tile').length === 4")
            tiles = settled(page, MARKS)
            assert [said and (said["words"], said["title"]) for *_, said in tiles] == [
                name and (name, name) for name in names
            ]
            for (left, right, top, bottom), chip, rings, ring, said in tiles:
                if chip:
                    assert left < chip[0] < left + 8 and top < chip[2] and chip[3] < bottom
                    assert said["dots"] == (said["size"] == 0)
                if rings:
                    assert right - 8 < rings[1] < right and rings[3] < bottom
                    size = ring[1] - ring[0]
                    assert 12 <= round(size, 1) <= min(24, max(12, round(0.12 * (right - left), 1)))
                    smallest = min(smallest, size)
                if chip and rings:
                    assert abs((chip[2] + chip[3]) - (rings[2] + rings[3])) < 1.2
                    assert chip[1] + 4 < rings[0]
            assert [bool(rings) for _, _, rings, _, _ in tiles] == [False, True, True, True]
            dots = {said["dots"] for *_, said in tiles if said}
            assert len(dots) == 1  # (all of them, or none)
            assert not (dots == {True} and (width == 1280 or cols < 3))
        assert smallest < 24 and dots == {width < 600}  # (four to a row)

        page.click("#files-modal [data-view=list]")
        until(page, "() => document.querySelectorAll('#files-list .file-row').length === 4")
        ends = set()
        for row_, rings, chip in settled(page, SIDES):
            parts = [part for part in (rings, chip) if part]
            middle = (min(part[2] for part in parts) + max(part[3] for part in parts)) / 2
            assert abs(middle - (row_[2] + row_[3]) / 2) <= 1
            ends |= {round(part[1]) for part in parts}
            if rings and chip:
                assert rings[3] < chip[2]
        assert max(ends) - min(ends) <= 1
        page.context.close()
        assert not page.errors


def test_copies_in_their_orders_to_the_trash_or_ignored_and_back(browser):
    """A file's copies, the file itself first whatever the order: the surest first; by how alike
    their names are; by size, the biggest first. Those chosen are counted, and go: the downloaded
    ones to the trash (Trash says how big they are), the others no longer chosen; Undo puts them
    back, chosen again. Ignored, they're not copies of it; Undo, they are again."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg")]
    files[1].done = True
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3]}))
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": FILE, "copies": COPIES})
        )
        posted = []

        def answer(said: dict) -> Any:
            def taken(route: Any) -> None:
                posted.append((route.request.url.split("/api/")[1], route.request.post_data_json))
                route.fulfill(json=said)

            return taken

        binned = {
            "entries": [{"id": "0123456789ab"}],
            "unchosen": [{"job": "done02", "idx": 3}],
            "failed": [],
        }
        page.route("**/api/dupes/trash", answer(binned))
        page.route(re.compile(r"/api/dupes/(un)?ignore$"), answer({}))
        page.route("**/api/trash/restore", answer({"failed": []}))
        page.route("**/api/jobs/done02/items/choose", answer({}))
        page.click(CARD)
        page.click(f"{row('b.jpg')} [data-dupes]")
        shown(page, ["b.jpg", "b.jpg", "b-full.jpg", "b (1).jpg"])
        page.click("#files-modal [data-sort=named]")
        shown(page, ["b.jpg", "b.jpg", "b (1).jpg", "b-full.jpg"])
        page.click("#files-modal .files-orders [data-sort=size]")
        shown(page, ["b.jpg", "b-full.jpg", "b.jpg", "b (1).jpg"])
        page.check(f"{at(3)} input")
        page.check(f"{at(4)} input")
        trash = "() => document.querySelector('#dupes-trash').textContent.trim()"
        until(page, f"() => ({trash})() === 'Trash \u00b7 2.9\u00a0MB'")
        assert page.inner_text("#files-modal #dupes-count").startswith("2 ")
        page.click("#dupes-trash")
        until(page, "() => document.querySelector('#toasts .toast')")
        path, body = posted[0]
        mine = {"job": "done00", "idx": 1}
        theirs = [{"job": "done01", "idx": 7}, {"job": "done02", "idx": 3}]
        assert (path, body["file"], sorted(body["copies"], key=str)) == (
            "dupes/trash",
            mine,
            theirs,
        )
        assert page.inner_text("#toasts .toast").strip() == "1 file \u00b7 1 unselected"
        page.click("#toasts [aria-label=Undo]")
        asked(page, posted, 3)
        assert posted[1:] == [
            ("trash/restore", {"ids": ["0123456789ab"]}),
            ("jobs/done02/items/choose", {"items": [3]}),
        ]
        page.wait_for_selector("#toasts .toast", state="detached")
        page.check(f"{at(2)} input")
        page.click("#dupes-ignore")
        until(page, "() => document.querySelector('#toasts .toast')")
        assert page.inner_text("#toasts .toast").strip() == "Ignored b-full.jpg"
        page.click("#toasts [aria-label=Undo]")
        asked(page, posted, 5)
        ignored = {"file": mine, "copies": [{"path": "misc/b-full.jpg"}]}
        assert posted[3:] == [("dupes/ignore", ignored), ("dupes/unignore", ignored)]
        page.context.close()
        assert not page.errors


def test_a_copy_put_back_is_shown_soon(browser):
    """A copy moved to the trash and put back by Undo is in the window again within a second or so
    of the server having it (it looks for it anew first), not as it's asked again by and by."""
    left, soon = COPIES, 0  # (those there are; and how many asks till they're all back)

    def listed(route: Any) -> None:
        nonlocal left, soon
        soon -= 1
        left = COPIES if soon == 0 else left
        route.fulfill(json={"file": FILE, "copies": left})

    def trashed(route: Any) -> None:
        nonlocal left
        left = COPIES[1:]
        route.fulfill(json={"entries": [{"id": "t1"}], "unchosen": [], "failed": []})

    def restored(route: Any) -> None:
        nonlocal soon
        soon = 3
        route.fulfill(json={"restored": [], "failed": []})

    files = [Item(name, name) for name in ("a.jpg", "b.jpg")]
    files[1].done = True
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3]}))
        page.route("**/api/dupes?*", listed)
        page.route("**/api/dupes/trash", trashed)
        page.route("**/api/trash/restore", restored)
        page.click(CARD)
        page.click(f"{row('b.jpg')} [data-dupes]")
        there = ["b.jpg", "b.jpg", "b-full.jpg", "b (1).jpg"]
        shown(page, there)
        page.check(f"{at(2)} input")
        page.click("#dupes-trash")
        shown(page, [there[0], *there[2:]])
        page.click("#toasts [aria-label=Undo]")
        shown(page, there)
        page.context.close()
        assert not page.errors


def test_exact_copies_come_before_those_as_alike(browser):
    """A copy of the same bytes comes before one 100% alike (by looks and name), most alike first,
    overall and by looks, and moves there as it's found to be one; least alike first, after it."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg")]
    files[1].done = True
    alike = COPIES[1] | {
        "path": "misc/b.jpeg",
        "name": "b.jpeg",
        "visual": 1,
        "named": 1,
        "overall": 1,
    }
    answers = [{"file": FILE, "copies": [alike, COPIES[0] | {"exact": False}], "comparing": True}]
    answers.append({"file": FILE, "copies": [alike, COPIES[0]]})  # (its checksum, the same)
    found = []
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {1: [3, 3]}))
        page.route("**/api/dupes?*", lambda route: route.fulfill(json=answers[bool(found)]))
        page.click(CARD)
        page.click(f"{row('b.jpg')} [data-dupes]")
        shown(page, ["b.jpg", "b.jpeg", "b.jpg"])  # (as alike: by name)
        found.append(True)
        shown(page, ["b.jpg", "b.jpg", "b.jpeg"])  # (as it's asked for again)
        page.click("#files-modal [data-sort=overall]")
        shown(page, ["b.jpg", "b.jpeg", "b.jpg"])
        page.click("#files-modal [data-sort=visual]")
        shown(page, ["b.jpg", "b.jpg", "b.jpeg"])
        page.context.close()
        assert not page.errors


def test_files_in_downloads_show_their_copies_too(browser):
    """A file of the download folder's with copies has the icon too: tapped, that file's copies, by
    its path; back, the folder it's in."""
    with serve(files=["misc/a.jpg", "misc/b.jpg"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/files?*", counted("name", {"a.jpg": [2, 2]}))
        file = {"path": "misc/a.jpg", "name": "a.jpg", "size": 1, "done": True}
        copy = {
            "path": "a.jpg",
            "name": "a.jpg",
            "size": 1,
            "done": True,
            "exact": True,
            "visual": 1,
            "named": 1,
            "overall": 1,
        }
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": file, "copies": [copy]})
        )
        page.evaluate("() => localStorage.setItem('dlui.explorer.path', JSON.stringify('misc'))")
        page.click("#open-downloads")
        until(page, f"() => ({ICONS})().length")
        assert page.evaluate(ICONS) == [["a.jpg", "Duplicates: 2 items, all downloaded"]]
        with page.expect_request(re.compile(r"/api/dupes\?path=misc%2Fa\.jpg$")):
            page.click("#files-list [data-dupes]")
        until(page, f"() => ({WINDOW})() === 'dupes'")
        page.keyboard.press("Backspace")
        until(page, f"() => ({WINDOW})() === 'downloads'")
        until(page, "() => document.querySelector('#files-path .here')?.textContent === 'misc'")
        page.context.close()
        assert not page.errors


def test_copies_as_the_server_finds_them(browser):
    """With nothing answered for it: files of two jobs whose pictures are the same (kept, with
    their fingerprints) are copies, as the server finds them. The window shows them, how alike;
    Ignore takes the copy away, and Undo brings it back."""
    kept, items = {}, {}
    files = {"done00": [("sunset.jpg", 1), ("cat.jpg", 2)], "done01": [("Sunset (1).jpg", 1)]}
    for job, listed in files.items():
        items[job] = []
        for n, (name, seed) in enumerate(listed):
            url = f"http://127.0.0.1:9/{job}/{seed}.png"
            items[job].append(Item(f"k{n}", name, thumb=url))
            picture, buf = scene(seed), io.BytesIO()
            picture.save(buf, "WEBP")
            kept[f"{job}/thumbs/{thumb_id(url)}.webp"] = buf.getvalue()
            said = f"{shrink.phash(picture):016x} {picture.width} {picture.height}"
            kept[f"{job}/thumbs/{thumb_id(url)}.phash"] = said.encode()
    with serve(jobs=[gallery(0), gallery(1)], items=items, cached=kept) as site:
        page = open_page(browser, site.url, DESKTOP)
        tags = []  # (each asking of the window's, after its first, with the tag it was given)
        page.on(
            "request",
            lambda r: "/api/dupes?" in r.url and tags.append(r.headers.get("if-none-match")),
        )
        page.click(CARD)
        until(page, f"() => ({ICONS})().length")
        assert page.evaluate(ICONS) == [["sunset.jpg", "Duplicates: 2 items, none downloaded"]]
        page.click(f"{row('sunset.jpg')} [data-dupes]")
        shown(page, ["sunset.jpg", "Sunset (1).jpg"])
        copy = row("Sunset (1).jpg")
        assert page.get_attribute(f"{copy} .dupe-pill", "title") == "100% alike overall"
        page.check(f"{copy} input")
        page.click("#dupes-ignore")
        shown(page, ["sunset.jpg"])
        page.click("#toasts [aria-label=Undo]")
        shown(page, ["sunset.jpg", "Sunset (1).jpg"])
        assert tags[0] is None and all(tags[1:]) and len(tags) >= 3
        page.context.close()
        assert not page.errors


def test_downloads_copies_as_the_server_finds_them(browser, monkeypatch):
    """With nothing answered for it: two pictures of the download folder's that are the same, by
    other names, are copies once it's walked (their fingerprints made from them): the icon on
    each, and the window shows them, how alike."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    kept = {}
    for path, seed in (("misc/sunset.jpg", 1), ("misc/IMG_0001.png", 1), ("misc/lake.jpg", 2)):
        level = 1 if path.endswith("IMG_0001.png") else 6  # (the same picture, not the same bytes)
        scene(seed).save(buf := io.BytesIO(), "PNG", compress_level=level)
        kept[path] = buf.getvalue()
    with serve(kept=kept) as site:
        page = open_page(browser, site.url, DESKTOP)
        counted = """async () => (await (await fetch('api/files?path=misc')).json()).entries
          .filter((e) => e.dupes).length === 2"""
        until(page, counted, timeout=15000)  # (walked, and fingerprinted, at the lowest priority)
        page.evaluate("() => localStorage.setItem('dlui.explorer.path', JSON.stringify('misc'))")
        page.click("#open-downloads")
        until(page, f"() => ({ICONS})().length === 2")
        both = "Duplicates: 2 items, all downloaded"
        assert sorted(page.evaluate(ICONS)) == [["IMG_0001.png", both], ["sunset.jpg", both]]
        page.click(f"{row('sunset.jpg')} [data-dupes]")
        shown(page, ["sunset.jpg", "IMG_0001.png"])
        copy = row("IMG_0001.png")
        assert page.get_attribute(f"{copy} .dupe-pill", "title") == "75% alike overall"
        assert page.query_selector(f"{copy} [aria-label=downloaded]")  # (as the folder's are)
        page.check(f"{copy} input")
        assert page.inner_text("#dupes-trash").strip().startswith("Trash \u00b7 ")  # (its size)
        page.context.close()
        assert not page.errors


def test_back_from_a_files_copies_is_where_it_was(browser):
    """In a job's files, and in Downloads, searched and scrolled: a file's copies shown, and back,
    what was searched for is there still, and the file where it was; where those above it turn out
    higher than they were taken to be, too, once they're laid out (a moment later, in Safari, which
    then moves what's under them)."""
    names = [f"{i:03d}.jpg" for i in range(400)]
    items = {"done00": [Item(name, name) for name in names]}
    with serve(jobs=[gallery()], items=items, files=[f"d/{name}" for name in names]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {373: [4, 3]}))
        page.route("**/api/files?*", counted("name", {"373.jpg": [4, 3]}))
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": FILE, "copies": COPIES})
        )
        page.evaluate("() => localStorage.setItem('dlui.explorer.path', JSON.stringify('d'))")
        # (as in WebKit: Chromium keeps what's in view where it is by itself)
        page.add_style_tag(content="#files-modal .modal-body { overflow-anchor: none; }")
        grow = """(window) => { let frames = 0; const list = document.querySelector('#files-list');
          const look = () => {
            if (document.querySelector('#files-modal').dataset.window === window
              && list.querySelector("[title='373.jpg']") && ++frames === 4) {
              list.style.setProperty('--file-h', '80px');
            } else requestAnimationFrame(look); };
          look(); }"""
        for opened, window in ((CARD, "job"), ("#open-downloads", "downloads")):
            page.click(opened)
            until(page, f"(window) => ({WINDOW})() === window", window)
            page.fill("#files-filter", "3")
            until(page, f"() => ({NAMES})().length && ({NAMES})().every((n) => n.includes('3'))")
            was = scrolled_to(page, row("373.jpg"))
            page.click(f"{row('373.jpg')} [data-dupes]")
            until(page, f"() => ({WINDOW})() === 'dupes'")
            assert page.input_value("#files-filter") == ""
            page.evaluate(grow, window)
            page.click("#files-path [data-to]")
            until(page, f"(window) => ({WINDOW})() === window", window)
            until(
                page, "() => document.querySelector('#files-list').style.cssText.includes('80px')"
            )
            stays(page, AT, [row("373.jpg"), was])
            assert page.input_value("#files-filter") == "3", window
            close_files(page)
        page.context.close()
        assert not page.errors


def test_files_in_order_of_how_many_matches_each_has(browser):
    """A download's files, and the download folder's, by how many copies of each are found so far,
    once one has any: the most first, those with none after; pressed again, the other way round.
    Downloads' are in order again as more are found."""
    names = [f"{n}.jpg" for n in "abcdef"]
    matches = {"b.jpg": [3, 1], "d.jpg": [2, 2], "f.jpg": [4, 0]}
    sort = "#files-sort [data-sort=matches]"
    with serve(
        jobs=[gallery()],
        items={"done00": [Item(name, name) for name in names]},
        files=[*(f"misc/{name}" for name in names), "plain/x.jpg", "plain/y.jpg"],
    ) as site:
        page = open_page(browser, site.url, DESKTOP)
        by_idx = {n: matches[name] for n, name in enumerate(names) if name in matches}
        page.route("**/jobs/done00/items*", counted("idx", by_idx))
        page.route("**/api/files?*", counted("name", matches))
        page.click(CARD)
        page.click(sort)
        shown(page, ["f.jpg", "b.jpg", "d.jpg", "a.jpg", "c.jpg", "e.jpg"])
        page.click(sort)
        shown(page, ["a.jpg", "c.jpg", "e.jpg", "d.jpg", "b.jpg", "f.jpg"])
        page.click("#files-modal .btn-close")
        page.wait_for_selector("#files-modal", state="hidden")
        page.evaluate("() => localStorage.setItem('dlui.explorer.path', JSON.stringify('plain'))")
        page.click("#open-downloads")
        shown(page, ["x.jpg", "y.jpg"])
        page.wait_for_selector("#files-sort [data-sort=name]", state="visible")
        assert page.is_hidden(sort)  # (none of its files has any)
        page.click("#files-path [data-to]")
        page.click("#files-list [title='misc']")
        page.click(sort)
        shown(page, ["f.jpg", "b.jpg", "d.jpg", "a.jpg", "c.jpg", "e.jpg"])
        matches["a.jpg"] = [6, 1]  # (found as the window's open)
        shown(page, ["a.jpg", "f.jpg", "b.jpg", "d.jpg", "c.jpg", "e.jpg"])
        page.context.close()
        assert not page.errors


def test_dupes_viewer_unqueue_and_trash(browser):
    """Tapping any copy in Duplicates opens the unified viewer: an undownloaded copy has the
    pressed Unqueue button (toggling to unpressed Queue on click) and Ignore; a downloaded copy
    has Ignore (unless own) and Trash pinned right."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg")]
    files[1].done = True
    posted = []
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/jobs/done00/items*", counted("idx", {1: [4, 3]}))
        page.route(
            "**/api/dupes?*", lambda route: route.fulfill(json={"file": FILE, "copies": COPIES})
        )
        binned = {"entries": [], "unchosen": [{"job": "done02", "idx": 3}], "failed": []}
        page.route(
            "**/api/dupes/trash",
            lambda route: (
                posted.append(("trash", route.request.post_data_json)),
                route.fulfill(json=binned),
            ),
        )
        page.route(
            "**/api/jobs/done02/items/choose",
            lambda route: (
                posted.append(("choose", route.request.post_data_json)),
                route.fulfill(json={}),
            ),
        )
        page.click(CARD)
        page.click(f"{row('b.jpg')} [data-dupes]")
        shown(page, ["b.jpg", "b.jpg", "b-full.jpg", "b (1).jpg"])
        page.click(f"{row('b (1).jpg')} .name-clamp")
        opened = (
            "() => document.querySelector('#viewer')?.open"
            " && document.querySelector('#viewer-name').textContent === 'b (1).jpg'"
        )
        until(page, opened)
        assert page.is_visible("#viewer-queue")
        assert page.text_content("#viewer-queue").strip() == "Unqueue"
        assert page.get_attribute("#viewer-queue", "aria-pressed") == "true"
        assert page.is_visible("#viewer-ignore")
        assert page.is_hidden("#viewer-trash")
        q_label = "() => document.querySelector('#viewer-queue').textContent.trim()"
        page.click("#viewer-queue")
        until(page, f"() => ({q_label})() === 'Queue'")
        assert page.get_attribute("#viewer-queue", "aria-pressed") == "false"
        page.click("#viewer-queue")
        until(page, f"() => ({q_label})() === 'Unqueue'")
        assert [kind for kind, _ in posted] == ["trash", "choose"]
        page.keyboard.press("ArrowLeft")
        until(page, "() => document.querySelector('#viewer-name').textContent === 'b-full.jpg'")
        assert page.is_hidden("#viewer-queue")
        assert page.is_visible("#viewer-ignore")
        assert page.is_visible("#viewer-trash")
        page.context.close()
        assert not page.errors
