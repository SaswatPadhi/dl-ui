"""Every file that has copies, in a browser: the Duplicates window, opened from the page's bar, its
sets as stacks or a list, in their orders, searched, opened and back to where it was; and what's
extra in them, gone, and back by Undo. What the server says of them is answered here (planned),
or is its own."""

from __future__ import annotations

import io
import random
import re
from typing import Any
from urllib.parse import unquote

from PIL import Image

from dlui.api import dupes
from dlui.queue.dupes import folder as dupes_folder
from tests.support.servers import scene
from tests.web.conftest import (
    AT,
    CORNERS,
    DESKTOP,
    PHONE,
    TOP,
    Hand,
    close_files,
    open_page,
    rounded,
    scrolled_to,
    serve,
    stays,
    until,
)
from tests.web.test_dupes import asked

WINDOW = "() => document.querySelector('#files-modal').dataset.window"
# The numbers of the files on the page
IDXS = "() => [...document.querySelectorAll('#files-list [data-idx]')].map((el) => +el.dataset.idx)"
# The names of the sets shown, in their order
SETS = """() => [...document.querySelectorAll('#files-list [data-idx]')]
  .map((el) => el.querySelector('.name, .name-clamp').textContent)"""
# What the title says after its name, and what the red button does (null: nothing)
SAID = """() => { const btn = document.querySelector('#sets-trash');
  return [document.querySelector('#sets-summary').textContent, btn.disabled ? null : btn.innerText]
    .map((said) => said && said.trim().replaceAll('\\u00a0', ' ')); }"""
# What the navbar's button for them says on its corner ('': nothing)
BADGE = """() => { const badge = document.querySelector('#dupes-badge');
  return badge.classList.contains('d-none') ? '' : badge.textContent; }"""


def here(path: str, size: int, **more: Any) -> dict:
    """A file that's downloaded, as the server says."""
    return {"path": path, "name": path.rpartition("/")[2], "size": size, **more}


def to_be(job: str, idx: int, name: str, size: int | None, **more: Any) -> dict:
    """One that isn't yet."""
    return {"job": job, "idx": idx, "name": name, "size": size, **more}


# The same bytes three times; one downloaded, with a copy to be, of no size known; one to be, better
# than one that's here and one that isn't; and two that may be copies, by their names alone
MOON = {
    "file": here("a/moon.jpg", 9_000_000),
    "copies": [
        here("b/moon.jpg", 9_000_000, overall=1, twin=0),
        here("c/moon (1).jpg", 9_000_000, overall=1, twin=0),
    ],
    "updated": "2024-03-05T10:00:00.000000+00:00",
}
HARBOUR = {
    "file": here("a/harbour.jpg", 5_000_000),
    "copies": [to_be("done00", 1, "x/Harbour at dusk.jpg", None, overall=0.91, twin=None)],
    "updated": "2025-11-02T10:00:00.000000+00:00",
}
AURORA = {
    "file": to_be("done00", 2, "x/aurora.jpg", 8_000_000),
    "copies": [
        to_be("done01", 0, "aurora (2).jpg", 2_000_000, overall=0.95, twin=None),
        here("a/aurora small.jpg", 1_000_000, overall=0.88, twin=None),
    ],
    "updated": "2024-12-24T10:00:00.000000+00:00",
}
SUNRISE = {
    "file": to_be("done00", 3, "sunrise.jpg", 1_000_000),
    "copies": [to_be("done01", 3, "sunrise.jpg", 900_000, overall=None, twin=None)],
    "updated": "2023-07-01T10:00:00.000000+00:00",
}


def planned(page: Any, sets: list[dict], comparing: bool = False) -> None:
    """The server says there are those sets."""
    page.route(
        "**/api/dupes/sets",
        lambda route: route.fulfill(json={"sets": sets, "comparing": comparing}),
    )


def shown(page: Any, names: list[str]) -> None:
    """The window's sets are those, in that order."""
    until(page, f"(names) => JSON.stringify(({SETS})()) === JSON.stringify(names)", names)


def says(page: Any, summary: str, button: str | None) -> None:
    """The title's counts and the button say so."""
    said = [summary, button]
    until(page, f"(said) => JSON.stringify(({SAID})()) === JSON.stringify(said)", said)


def tile(name: str) -> str:
    return f"#files-list [data-idx][title='{name}']"


# What the file itself is called, among its copies
OWN = "() => document.querySelector('#files-list .dupe-pill.own')?.textContent"


def test_the_sets_of_copies_in_their_orders_searched_and_as_a_list(browser):
    """The button in the page's bar, as big as the others, shows every set of copies: a stack each,
    those with the most extra first; the title says how many there are, and how much they take (a
    "+" while a size isn't known), of those searched for alone. By how alike they are (exact ones
    before any), how many, their names, or when they were last updated (each says when, then), too;
    and as a list, as every file window's are."""
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, [SUNRISE, AURORA, HARBOUR, MOON])
        size = """(sel) => { const { width, height, top } = document.querySelector(sel)
          .getBoundingClientRect(); return [width, height, top].map(Math.round); }"""
        # (once the others' icons, a font's, are there)
        until(
            page,
            f"() => JSON.stringify(({size})('#open-dupes')) "
            f"=== JSON.stringify(({size})('#open-downloads'))",
        )
        page.click("#open-dupes")
        shown(page, ["moon.jpg", "aurora.jpg", "harbour.jpg", "sunrise.jpg"])
        assert page.inner_text("#files-path").strip() == "Duplicates"
        says(page, "· 4 sets · 20.0 MB+ extra", "Trash exact extras · 17.2 MB")
        marks = """() => [...document.querySelectorAll('.stack')].map((el) =>
          ['.dupe-pill', '.meta'].map((part) =>
            el.querySelector(part).textContent.replaceAll('\\u00a0', ' ')))"""
        assert page.evaluate(marks) == [
            ["Exact", "3 items · 17.2 MB extra"],
            ["88%", "3 items · 2.9 MB extra"],
            ["91%", "2 items"],  # (how much isn't known)
            ["", "2 items"],  # (nor whether they are)
        ]
        for order, names in {
            "alike": ["moon.jpg", "harbour.jpg", "aurora.jpg", "sunrise.jpg"],
            "copies": ["aurora.jpg", "moon.jpg", "harbour.jpg", "sunrise.jpg"],
            "updated": ["harbour.jpg", "aurora.jpg", "moon.jpg", "sunrise.jpg"],
            "name": ["aurora.jpg", "harbour.jpg", "moon.jpg", "sunrise.jpg"],
        }.items():
            page.click(f"#files-sort [data-sort={order}]")
            shown(page, names)
            if order == "updated":
                assert page.evaluate(marks)[:2] == [
                    ["91%", "2 items · Nov 2, 2025"],
                    ["88%", "3 items · Dec 24, 2024"],
                ]
        page.click("#files-sort [data-sort=name]")  # (again: the other way round)
        shown(page, ["sunrise.jpg", "moon.jpg", "harbour.jpg", "aurora.jpg"])
        buttons = page.evaluate(
            "() => [...document.querySelectorAll('#files-sort button')].filter((b) => !b.hidden)"
            ".map((b) => b.textContent.trim())"
        )
        assert buttons == ["Extra", "Alike", "Items", "Name", "Updated"]
        assert page.evaluate(CORNERS) == rounded(5)

        page.fill("#files-filter", "dusk")  # (one of its copies' names)
        shown(page, ["harbour.jpg"])
        says(page, "· 1 set", None)
        page.fill("#files-filter", "moon")
        says(page, "· 1 set · 17.2 MB extra", "Trash exact extras · 17.2 MB")
        page.fill("#files-filter", "zzz")
        shown(page, [])
        assert page.inner_text("#files-none").strip() == "No names match"
        page.fill("#files-filter", "")
        page.click("[data-view=list]")
        shown(page, ["sunrise.jpg", "moon.jpg", "harbour.jpg", "aurora.jpg"])
        assert page.locator("#files-list .file-row").count() == 4
        assert page.locator(".stack").count() == 0
        close_files(page)
        page.click("#open-dupes")  # (again: as it was left)
        until(page, "() => document.querySelectorAll('#files-list .file-row').length === 4")
        page.context.close()
        assert not page.errors


def test_no_sets_of_copies(browser):
    """With none, it says so; or that files are still being compared, while some are."""
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, [], comparing=True)
        page.click("#open-dupes")
        text = "() => document.querySelector('#files-none').innerText.trim()"
        until(page, f"() => ({text})() === 'Comparing files…'")
        assert not page.is_visible("#files-sort")
        planned(page, [])
        until(page, f"() => ({text})() === 'No duplicates'")
        says(page, "", None)
        planned(page, [MOON])
        shown(page, ["moon.jpg"])
        assert page.is_hidden("#files-none")
        page.context.close()
        assert not page.errors


def test_what_is_extra_in_the_sets_chosen(browser):
    """Of the sets chosen, every copy but the best goes: not one that's downloaded while the best
    isn't, nor one whose name alone is alike. The button says how many, and how big those that are
    downloaded are; that they're unselected, if none is. With none chosen, the copies that are the
    same bytes as another go, of the sets shown. The server's told what stays for each."""
    posted: list[dict] = []

    def gone(route: Any) -> None:
        posted.append(route.request.post_data_json)
        route.fulfill(json={"entries": [], "unchosen": [], "failed": []})

    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, [SUNRISE, AURORA, HARBOUR, MOON])
        page.route("**/api/dupes/sets/trash", gone)
        page.click("#open-dupes")
        shown(page, ["moon.jpg", "aurora.jpg", "harbour.jpg", "sunrise.jpg"])
        everything = "· 4 sets · 20.0 MB+ extra"
        page.check(f"{tile('sunrise.jpg')} input")
        says(page, everything, None)
        page.check(f"{tile('aurora.jpg')} input")
        says(page, everything, "Unselect 1 extra")  # (not the one that's here)
        assert page.inner_text("#sets-count") == "2 sets selected"
        page.click(tile("harbour.jpg"))  # (once some are, a tap chooses)
        says(page, everything, "Unselect 2 extras")
        page.click("[data-select=all]")
        says(page, everything, "Trash 4 extras · 17.2 MB")
        page.click("#sets-trash")
        until(page, "() => document.querySelector('#sets-count').textContent === ''")
        moon = {
            "file": {"path": "a/moon.jpg"},
            "copies": [{"path": "b/moon.jpg"}, {"path": "c/moon (1).jpg"}],
        }
        assert sorted(posted.pop()["sets"], key=str) == [
            {"file": {"job": "done00", "idx": 2}, "copies": [{"job": "done01", "idx": 0}]},
            {"file": {"path": "a/harbour.jpg"}, "copies": [{"job": "done00", "idx": 1}]},
            moon,
        ]
        says(page, everything, "Trash exact extras · 17.2 MB")
        page.click("#sets-trash")
        until(page, f"() => ({SAID})()[1] !== null")
        assert [one["sets"] for one in posted] == [[moon]]
        page.context.close()
        assert not page.errors


def test_a_copy_like_one_that_is_here_goes_for_it_while_the_best_is_to_come(browser):
    """The same bytes twice, and a better copy still to come: one of the two stays till it's here,
    the other goes for that one."""
    best = {
        "file": to_be("done00", 0, "lake.jpg", 9_000_000),
        "copies": [
            here("a/lake.jpg", 2_000_000, overall=0.9, twin=None),
            here("b/lake.jpg", 2_000_000, overall=0.9, twin=1),
            to_be("done01", 0, "lake.jpg", 1_000_000, overall=0.9, twin=None),
        ],
    }
    posted: list[dict] = []
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, [best])
        page.route(
            "**/api/dupes/sets/trash",
            lambda route: (posted.append(route.request.post_data_json), route.fulfill(json={})),
        )
        page.click("#open-dupes")
        says(page, "· 1 set · 4.8 MB extra", "Trash exact extras · 1.9 MB")
        page.check(f"{tile('lake.jpg')} input")
        says(page, "· 1 set · 4.8 MB extra", "Trash 2 extras · 1.9 MB")
        page.focus(tile("lake.jpg"))
        page.keyboard.press("Delete")  # (as the button)
        until(page, "() => document.querySelector('#sets-count').textContent === ''")
        assert posted[0]["sets"] == [
            {"file": {"path": "a/lake.jpg"}, "copies": [{"path": "b/lake.jpg"}]},
            {"file": {"job": "done00", "idx": 0}, "copies": [{"job": "done01", "idx": 0}]},
        ]
        page.context.close()
        assert not page.errors


def test_thousands_of_extras_go_a_part_at_a_time(browser):
    """Many extras go a hundred in a request, each once, the button saying how many have; Undo puts
    them all back, those of a request that failed being where they were."""
    sets = [
        {"file": here(f"a/{i}.jpg", 10), "copies": [here(f"b/{i}.jpg", 10, overall=1, twin=0)]}
        for i in range(250)
    ]
    posted: list[list[str]] = []
    back: list[list[str]] = []
    failing = False

    def gone(route: Any) -> None:
        if failing and len(posted) == 2:
            route.fulfill(status=503, json={"detail": "Not now"})
            return
        asked = [c["path"] for one in route.request.post_data_json["sets"] for c in one["copies"]]
        posted.append(asked)
        route.fulfill(json={"entries": [{"id": path} for path in asked]})

    def restored(route: Any) -> None:
        back.append(route.request.post_data_json["ids"])
        route.fulfill(json={"restored": [], "failed": []})

    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, sets)
        page.route("**/api/dupes/sets/trash", gone)
        page.route("**/api/trash/restore", restored)
        page.click("#open-dupes")
        says(page, "· 250 sets · 2.4 KB extra", "Trash exact extras · 2.4 KB")
        page.evaluate(
            """() => { window.said = []; new MutationObserver(() => window.said.push(
              document.querySelector('#sets-trash').innerText.trim()))
              .observe(document.querySelector('#sets-trash'), { childList: true }); }"""
        )
        page.click("#sets-trash")
        page.click(".toast:has-text('250 files') [aria-label=Undo]")
        assert [len(part) for part in posted] == [100, 100, 50]
        assert sorted(path for part in posted for path in part) == sorted(
            f"b/{i}.jpg" for i in range(250)
        )
        said = page.evaluate("() => window.said")
        assert said[:3] == ["0 of 250", "100 of 250", "200 of 250"]
        until(page, f"() => ({SAID})()[1] === 'Trash exact extras · 2.4 KB'")
        assert [sorted(ids) for ids in back] == [sorted(path for part in posted for path in part)]
        failing, posted[:], back[:] = True, [], []
        page.click("#sets-trash")
        page.wait_for_selector(".toast:has-text('Not now')")
        page.click(".toast:has-text('200 files') [aria-label=Undo]")
        asked(page, back, 1)
        page.wait_for_timeout(300)  # (for a second one, were there any)
        assert [len(ids) for ids in back] == [200]
        page.context.close()
        assert not page.errors


def _many(n: int) -> list[dict]:
    """So many sets, some of longer names than others."""
    return [
        {
            "file": here(
                f"a/{i:03d}{' of a long name, on two lines' * (i % 3 == 0)}.jpg", 5000 - i
            ),
            "copies": [here(f"b/{i:03d}.jpg", 5000 - i, overall=0.9, twin=None)],
        }
        for i in range(n)
    ]


def test_back_from_a_set_is_where_it_was(browser):
    """A set opened, far down the list, with something searched for; and back (by the title's first,
    or the browser's): what was searched for is there still, and the set where it was."""
    sets = _many(700)
    with serve() as site:
        for viewport, how in ((DESKTOP, "title"), (PHONE, "browser")):
            page = open_page(browser, site.url, viewport, has_touch=viewport is PHONE)
            planned(page, sets)
            page.route(
                "**/api/dupes?*",
                lambda route: route.fulfill(
                    json={"file": sets[602]["file"], "copies": sets[602]["copies"]}
                ),
            )
            page.click("#open-dupes")
            page.fill("#files-filter", "0")  # (some three hundred)
            name = sets[602]["file"]["name"]
            finds = "() => [...document.querySelectorAll('#files-list [data-idx]')]"
            until(page, f"{finds}.every((el) => el.title.includes('0'))")  # (drawn anew)
            was = scrolled_to(page, tile(name))
            count = page.inner_text("#sets-summary")
            page.click(f"{tile(name)} .pic")
            until(page, f"() => ({WINDOW})() === 'dupes'")
            assert page.input_value("#files-filter") == ""
            until(page, f"() => ({OWN})() === 'Best'")
            if how == "title":
                assert page.inner_text("#files-path [data-to]") == "Duplicates"
                page.click("#files-path [data-to]")
            else:
                page.go_back()
            until(page, f"() => ({WINDOW})() === 'sets'")
            stays(page, AT, [tile(name), was])
            assert page.input_value("#files-filter") == "0"
            assert page.inner_text("#sets-summary") == count
            if how == "title":  # (held there for a moment, but not from a hand that scrolls on)
                page.click(f"{tile(name)} .pic")
                until(page, f"() => ({WINDOW})() === 'dupes'")
                page.click("#files-path [data-to]")
                until(page, f"() => ({WINDOW})() === 'sets'")
                page.mouse.move(600, 500)
                page.mouse.wheel(0, -300)
                until(page, f"([sel, top]) => ({TOP})(sel) - top > 200", [tile(name), was])
            page.context.close()
            assert not page.errors


def test_thousands_of_sets_take_no_more_than_those_in_view(browser):
    """Thousands of sets, their pictures too: those near what's in view are on the page, and some
    hundreds of pictures are fetched ahead, not all; and as a set far down is opened, and on the
    way back, no picture is asked for again but those there. (Each was, all at once, each time: a
    few sets looked at took the browser gigabytes, and it with them.)"""
    Image.new("RGB", (72, 48), "teal").save(buf := io.BytesIO(), "WEBP")
    sets = _many(3000)
    for one in sets:
        one["file"]["thumb"] = "t"
    fetched: list[str] = []

    def fetch(route: Any) -> None:
        fetched.append(route.request.url)
        route.fulfill(body=buf.getvalue(), content_type="image/webp")

    def quiet() -> int:
        """How many pictures were asked for, once no more are."""
        before = -1
        while before != len(fetched):
            before = len(fetched)
            page.wait_for_timeout(600)
        return before

    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, sets)
        copies = {"file": sets[1500]["file"], "copies": sets[1500]["copies"]}
        page.route("**/api/dupes?*", lambda route: route.fulfill(json=copies))
        page.route("**/api/thumbs/**", fetch)
        page.click("#open-dupes")
        page.wait_for_selector("#files-list .stack img[src]")
        assert 240 <= quiet() <= 300
        there = "() => document.querySelectorAll('#files-list [data-idx]').length"
        assert page.evaluate(there) <= 60
        page.evaluate(
            """() => { const box = document.querySelector('#files-modal .modal-body');
              box.scrollTop = box.scrollHeight / 2; }"""
        )
        page.wait_for_timeout(300)
        quiet()
        before = set(fetched)
        fetched.clear()
        page.locator("#files-list .stack .pic").nth(20).click()
        until(page, f"() => ({WINDOW})() === 'dupes'")
        page.click("#files-path [data-to]")
        until(page, f"() => ({WINDOW})() === 'sets'")
        quiet()
        on = page.evaluate(IDXS)
        # Of those asked for again (new ones load ahead, as ever): none but of the sets near where
        # it is, as many again either way as are on the page (drawn as it came back: none of the
        # top's, say)
        asked = before & set(fetched)
        again = {int(n) for url in asked for n in re.findall(r"/a/(\d+)", unquote(url))}
        assert all(min(on) - len(on) <= n <= max(on) + len(on) for n in again), (again, on)
        assert page.evaluate(there) <= 60
        page.context.close()
        assert not page.errors


def test_a_set_opened_is_never_shown_as_another(browser):
    """One set opened after another, the server slow to say what its copies are: none are shown till
    it does (those of the one before were, as if they were its own). Opened again, a set has its own
    at once, as they were."""
    names = "() => [...document.querySelectorAll('#files-list .name')].map((el) => el.textContent)"
    copies = {
        one["file"]["path"]: {"file": one["file"], "copies": one["copies"], "comparing": False}
        for one in (MOON, HARBOUR)
    }
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        planned(page, [MOON, HARBOUR])
        held: list[Any] = []
        page.route("**/api/dupes?*", held.append)

        def answer(path: str) -> None:
            asked(page, held, 1)
            route = held.pop()
            assert route.request.url.endswith(f"path={path.replace('/', '%2F')}")
            route.fulfill(json=copies[path], headers={"ETag": f'"{path}"'})

        def back() -> None:
            page.click("#files-path [data-to]")
            until(page, f"() => ({WINDOW})() === 'sets'")

        page.click("#open-dupes")
        page.click(f"{tile('moon.jpg')} .pic")
        answer("a/moon.jpg")
        moon = ["moon.jpg", "moon (1).jpg", "moon.jpg"]
        until(page, f"(names) => JSON.stringify(({names})()) === JSON.stringify(names)", moon)
        back()
        page.click(f"{tile('harbour.jpg')} .pic")
        asked(page, held, 1)
        assert page.inner_text("#files-path .here").strip() == "harbour.jpg"
        assert page.evaluate(names) == []
        assert page.inner_text("#files-none") == "Listing…"
        answer("a/harbour.jpg")
        harbour = ["harbour.jpg", "Harbour at dusk.jpg"]
        until(page, f"(names) => JSON.stringify(({names})()) === JSON.stringify(names)", harbour)
        back()
        page.click(f"{tile('moon.jpg')} .pic")
        asked(page, held, 1)
        assert page.evaluate(names) == moon
        assert held[0].request.headers["if-none-match"] == '"a/moon.jpg"'
        page.context.close()
        assert not page.errors


def test_a_finger_on_the_sets(browser):
    """A finger held on a set toggles its selection without opening it; a single tap always opens
    the set, even while another set is selected."""
    with serve() as site:
        page = open_page(browser, site.url, PHONE, has_touch=True, is_mobile=True)
        planned(page, [AURORA, HARBOUR, MOON])
        page.route("**/api/dupes?*", lambda route: route.fulfill(json=MOON | {"copies": []}))
        hand = Hand(page)
        hand.tap("#open-dupes")
        shown(page, ["moon.jpg", "aurora.jpg", "harbour.jpg"])
        page.wait_for_selector(tile("harbour.jpg"))  # (the window's open)
        hand.down(f"{tile('harbour.jpg')} .pic")
        hand.waits("document.querySelector('#sets-count').textContent === '1 set selected'")
        hand.up()
        hand.down(f"{tile('harbour.jpg')} .pic")
        hand.waits("document.querySelector('#sets-count').textContent === ''")
        hand.up()
        hand.down(f"{tile('harbour.jpg')} .pic")
        hand.waits("document.querySelector('#sets-count').textContent === '1 set selected'")
        hand.up()
        hand.tap(f"{tile('moon.jpg')} .pic")
        until(page, f"() => ({WINDOW})() === 'dupes'")
        page.context.close()
        assert not page.errors


def test_exact_extras_go_and_come_back_as_the_server_has_them(browser, monkeypatch):
    """With nothing answered for it: two pictures of the download folder's that are the same bytes,
    and a smaller one like them, are a set as they're compared. The exact one goes at a tap, at
    once, and Undo brings it back (so does one that went from the set opened); the set chosen,
    both go."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.05)
    scene(1).save(big := io.BytesIO(), "PNG")
    scene(1, (400, 300)).save(small := io.BytesIO(), "PNG")
    more = random.Random(1).randbytes(3_000_000)  # (after a picture's end: not looked at)
    kept = {
        "a/sunset.png": big.getvalue() + more,
        "b/sunset (1).png": big.getvalue() + more,
        "c/sunset.png": small.getvalue(),
    }
    with serve(kept=kept) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-dupes")
        until(page, f"() => ({SAID})()[1] === 'Trash exact extras · 2.9 MB'", timeout=20000)
        until(page, f"() => ({SETS})().join() === 'sunset.png'")  # (the small one's, once compared)
        page.click("#sets-trash")
        until(page, f"() => ({SAID})()[1] === null")
        until(
            page, "() => document.querySelector('.stack .meta').textContent.startsWith('2 items')"
        )

        def there() -> list[str]:
            return sorted(str(p.relative_to(site.downloads)) for p in site.downloads.glob("?/*"))

        assert there() == ["a/sunset.png", "c/sunset.png"]
        gone = ".toast:has([aria-label='Moved to the trash'])"
        assert page.inner_text(gone).strip() == "sunset (1).png"
        page.click(".toast [aria-label=Undo]")
        until(page, f"() => ({SAID})()[1] === 'Trash exact extras · 2.9 MB'", timeout=10000)
        assert there() == ["a/sunset.png", "b/sunset (1).png", "c/sunset.png"]
        page.click(".stack .pic")  # (one of its copies gone from there, and back as soon)
        shown = "() => document.querySelectorAll('#files-list .dupe-pill').length"
        until(page, f"() => ({WINDOW})() === 'dupes' && ({shown})() === 3")
        page.check("#files-list .files-block > :nth-child(3) input")
        page.click("#dupes-trash")
        until(page, f"() => ({shown})() === 2")
        page.click(".toast [aria-label=Undo]")
        until(page, f"() => ({shown})() === 3", timeout=8000)
        page.click("#files-path [data-to]")
        page.check(".stack input")
        until(page, f"() => ({SAID})()[1].startsWith('Trash 2 extras')")
        page.click("#sets-trash")
        page.wait_for_selector("#files-none :text-is('No duplicates')")
        assert there() == ["a/sunset.png"]
        page.context.close()
        assert not page.errors


def test_the_navbar_counts_the_sets_as_the_server_says(browser, monkeypatch):
    """The navbar's count of the sets of copies is the server's: as they're found, as the page
    opens, then as they change (a copy deleted, then another's); the page never asks for them."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.05)
    monkeypatch.setattr(dupes, "READY", 0.05)
    kept = {}
    for name, n in (("sunset", 1), ("harbour", 3)):
        scene(n).save(pic := io.BytesIO(), "PNG")
        kept |= {f"a/{name}.png": pic.getvalue(), f"b/{name}.png": pic.getvalue()}
    with serve(kept=kept) as site:
        page = open_page(browser, site.url, DESKTOP)
        asked: list[Any] = []
        page.on("request", lambda request: "/api/dupes" in request.url and asked.append(request))
        until(page, f"() => ({BADGE})() === '2'", timeout=20000)
        assert page.get_attribute("#open-dupes", "title") == "Duplicates (2)"
        page.reload()  # (told as it opens)
        page.wait_for_selector("#conn.ok")
        until(page, f"() => ({BADGE})() === '2'")
        for path, said in (("b/sunset.png", "1"), ("b/harbour.png", "")):
            page.evaluate("(path) => fetch(`api/files/${path}`, { method: 'DELETE' })", path)
            until(page, f"() => ({BADGE})() === '{said}'", timeout=10000)
        assert page.get_attribute("#open-dupes", "title") == "Duplicates"
        assert not asked
        page.context.close()
        assert not page.errors


def test_no_two_elements_of_the_page_have_the_same_id(page):
    """Asked for by an id that two have, a script gets the first of them: what the copies window
    says of those chosen went to the navbar's count."""
    twice = """() => { const ids = [...document.querySelectorAll('[id]')].map((el) => el.id);
      return ids.filter((id, i) => ids.indexOf(id) !== i); }"""
    assert page.evaluate(twice) == []


def test_duplicates_opened_again_show_what_they_were(browser):
    """Every set of copies, as the window is opened again: as they were listed last, at once,
    however long the server takes; then as they are (asked for by their tag)."""
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        asked: list[Any] = []

        def answer(route: Any) -> None:
            asked.append(route)
            if len(asked) == 1:
                route.fulfill(
                    json={"sets": [MOON, HARBOUR], "comparing": False}, headers={"ETag": '"1"'}
                )

        page.route("**/api/dupes/sets", answer)
        page.click("#open-dupes")
        shown(page, ["moon.jpg", "harbour.jpg"])
        close_files(page)
        held = len(asked)
        page.click("#open-dupes")
        page.wait_for_selector(tile("harbour.jpg"))
        shown(page, ["moon.jpg", "harbour.jpg"])
        assert page.is_hidden("#files-none")
        assert asked[held].request.headers["if-none-match"] == '"1"'
        asked[held].fulfill(json={"sets": [MOON], "comparing": False}, headers={"ETag": '"2"'})
        shown(page, ["moon.jpg"])
        page.context.close()
        assert not page.errors
