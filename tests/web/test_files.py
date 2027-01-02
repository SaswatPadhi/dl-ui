"""The download folder's window, in a browser: what an empty folder shows, and one on its way; a
folder listed again as it was; a row drawn again as it's held down, or after its box was ticked,
or as its picture is on its way; a right or middle click, which ticks no box; the trash, its
folders, and what goes back from it or for good; what Delete takes; the way back; a job's Undo
elsewhere; answers that come once another window is shown."""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from dlui.downloaders import Item
from tests.support.servers import FileServer, picture
from tests.web.conftest import (
    AT,
    CORNERS,
    DESKTOP,
    FADED_IN,
    HERE,
    MARK,
    NAMES,
    PHONE,
    SEARCHED,
    WEBKIT,
    close_files,
    finished_job,
    gallery,
    into,
    open_page,
    rounded,
    scrolled_to,
    serve,
    stays,
    until,
)

COUNT = "() => document.querySelector('#files-count').textContent"
SHOWN = "() => document.querySelector('#downloads-shown').textContent.trim()"
NONE = """() => { const none = document.querySelector('#files-none');
  return none.classList.contains('d-none') ? null : none.textContent; }"""
SORTS = "() => document.querySelector('#files-sort').checkVisibility()"
SCROLLED = "() => document.querySelector('#files-modal .modal-body').scrollTop"
# The folder "g" opened, as a download's
OPEN_G = """() => import('./js/downloads.js')
  .then((m) => m.openDownloads({ id: 'done00', folder: 'g' }))"""


def test_an_empty_folder_counts_0_items(page, site):
    """An empty folder of the download folder's says so, and its count 0 items; so does the
    download folder itself, and the trash. None has the order's buttons, with nothing to sort; a
    search that finds nothing keeps them."""
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    until(page, f"() => ({SHOWN})() === '0 items'")
    assert page.evaluate(NONE) == "Downloads is empty"
    assert not page.evaluate(SORTS)
    (site.downloads / "nothing").mkdir()
    until(page, f"() => ({SHOWN})() === '1 item'")  # (listed again every second)
    assert page.evaluate(NONE) is None
    assert page.evaluate(SORTS)
    page.fill("#files-filter", "zzz")
    until(page, f"() => ({NONE})() === 'No names match'")
    assert page.evaluate(SORTS)
    page.fill("#files-filter", "")
    until(page, f"() => ({NONE})() === null")
    page.click("#files-list [data-open]")
    page.wait_for_selector("#files-list [data-up]")
    until(page, f"() => ({SHOWN})() === '0 items'")
    assert page.evaluate(NONE) == "This folder is empty"  # (".." alone)
    assert not page.evaluate(SORTS)
    page.click("#files-trash")
    until(page, f"() => ({NONE})() === 'The trash is empty'")
    assert page.evaluate(COUNT) == ""
    assert not page.evaluate(SORTS)


# What an empty window says: where its icon and its words are, and how big its icon is
HOLLOW = """() => {
  const box = (el) => { const { left, top, width, height } = el.getBoundingClientRect();
    return [left + width / 2, top, height].map(Math.round); };
  const [icon, words] = document.querySelector('#files-none .hollow').children;
  return [box(icon), box(words)]; }"""


@pytest.mark.parametrize("device", ["page", "phone"])
def test_an_empty_window_says_so_in_the_same_place_in_any_view(device, request):
    """Downloads, the trash and Duplicates, empty: a big icon and words under it, in the middle, as
    a list and as pictures in the same place."""
    page = request.getfixturevalue(device)
    middle = page.evaluate("() => Math.round(document.documentElement.clientWidth / 2)")

    def says(words: str) -> None:
        until(page, f"(words) => ({NONE})() === words", words)
        places = []
        for view in ("list", "grid", "list"):
            page.click(f"#files-modal [data-view={view}]")
            until(page, f"() => !!document.querySelector('[data-view={view}].active')")
            places.append(page.evaluate(HOLLOW))
        assert places[0] == places[1] == places[2]
        icon, line = places[0]
        assert abs(icon[0] - middle) <= 1 and abs(line[0] - middle) <= 1
        assert icon[2] >= 40 and line[1] >= icon[1] + icon[2]

    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    says("Downloads is empty")
    page.click("#files-trash")
    says("The trash is empty")
    close_files(page)
    page.click("#open-dupes")
    page.wait_for_selector("#files-modal.show")
    says("No duplicates")


def test_at_most_four_pictures_to_a_row(page, site):
    """One to four to choose from, and as many as chosen: four, where it was more (up to six,
    once)."""
    for n in range(7):
        (site.downloads / f"{n}.txt").write_text("x")
    row = """() => {
      const tops = [...document.querySelectorAll('#files-list .file-tile')]
        .map((el) => el.getBoundingClientRect().top);
      return tops.filter((top) => top === tops[0]).length; }"""
    page.evaluate("() => localStorage.setItem('dlui.explorer.view', '\"grid\"')")
    page.evaluate("() => localStorage.setItem('dlui.explorer.cols', '6')")
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    until(page, f"() => ({row})() === 4")
    assert page.locator("#files-modal [data-cols]").all_text_contents() == ["1", "2", "3", "4"]
    page.click("#files-cols-menu")
    page.click("#files-modal [data-cols='3']")
    until(page, f"() => ({row})() === 3")


def test_a_folder_in_the_trash_is_looked_through_and_a_part_put_back(page, site):
    """A folder in the trash opens as the download folder's do: its folders and files, how many
    and how big, a picture's picture; one chosen there and put back is where it was, the folders
    on its way made again, the rest staying in the trash (a folder emptied so, gone: the one
    above it shown)."""
    (site.downloads / "g" / "sub").mkdir(parents=True)
    (site.downloads / "g" / "sub" / "a.png").write_bytes(picture("red"))
    (site.downloads / "g" / "b.txt").write_text("b")
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    assert (
        page.evaluate("async () => (await fetch('api/files/g', {method: 'DELETE'})).status") == 200
    )
    page.click("#files-trash")
    page.click("#files-list [data-open]")  # (g)
    until(page, "() => document.querySelector('#files-list [data-up]')")
    until(page, f"() => ({COUNT})().startsWith('2 items · ')")  # (sub, b.txt)
    page.click("#files-list [data-open]")  # (sub)
    until(page, "() => document.querySelector('#files-path').textContent.includes('sub')")
    with page.expect_request(lambda req: "/thumb?path=sub%2Fa.png" in req.url) as asked:
        page.click('#files-modal [data-view="grid"]')  # (its picture: made by the server, as
    assert "/api/trash/" in asked.value.url  # test_trash's test makes one, where it can)
    page.check("#files-list [data-idx]:not([data-up]) input")
    page.click("#files-restore")
    until(page, "() => !document.querySelector('#files-path').textContent.includes('sub')")
    assert (site.downloads / "g" / "sub" / "a.png").is_file()
    until(page, f"() => ({COUNT})().startsWith('1 item · ')")  # (b.txt, still in the trash)


# Each file's row: whether it was marked (drawn again: not), and what it says of the file
ROWS = """() => Object.fromEntries(
  [...document.querySelectorAll('#files-list .file-row:not(.up-row)')].map((el) => [
    el.querySelector('.name-clamp').textContent,
    [!!el.dataset.kept, el.querySelector('.meta').textContent]]))"""


def test_a_folder_listed_again_as_it_was_draws_nothing_anew(page, site):
    """A folder is listed again every second or so, by its tag: as it was, the server says so
    (304), and nothing is drawn again; a file that changed is drawn again, alone."""
    folder = site.downloads / "g"
    folder.mkdir()
    for name in ("a.bin", "b.bin", "c.bin"):
        (folder / name).write_bytes(b"x" * 10)
    page.evaluate(
        """() => { const { fetch } = window;  // (told as the page is: Playwright's WebKit says 200)
             window.told = [];
             window.fetch = async (...asked) => {
               const res = await fetch(...asked);
               if (asked[0].includes('/files?')) window.told.push(res.status);
               return res;
             }; }"""
    )
    page.evaluate(OPEN_G)
    until(page, f"() => Object.keys(({ROWS})()).length === 3")
    page.evaluate(MARK)
    until(page, "() => window.told.includes(304)")  # (listed again, as it was)
    before = page.evaluate(ROWS)
    assert all(kept for kept, _ in before.values())  # (none drawn again)
    (folder / "b.bin").write_bytes(b"x" * 2000)
    rows = until(
        page, f"() => {{ const r = ({ROWS})(); return !r['b.bin'][0] && r; }}", timeout=8000
    )
    assert rows["a.bin"][0] and rows["c.bin"][0] and rows["b.bin"][1] != before["b.bin"][1]


def test_files_stay_where_they_are_as_theyre_drawn(browser):
    """A file is where it stays from its first frame on, so that a tap lands on it: as the window
    opens, and as one above it is drawn again, though that one's name takes two lines."""
    long = "06 is a file whose name is too long for a phone to show on less than two lines.txt"
    names = [f"{i:02d}.txt" for i in range(60) if i != 6]
    with serve(files=[*names, long]) as site:
        page = open_page(browser, site.url, PHONE)
        page.evaluate(
            """(names) => { const at = window.at = {};
              const top = (el) => el.getBoundingClientRect().top;
              const row = (name) => document.querySelector(
                `#files-list [data-idx]:has([title='${name}'])`);
              const look = () => {
                for (const name of names) {
                  const el = row(name);
                  if (!el?.checkVisibility({contentVisibilityAuto: true})) continue; // (unpainted)
                  const y = top(el) - top(document.querySelector('#files-modal .modal-body'));
                  (at[name] ??= new Set()).add(Math.round(y));
                }
                requestAnimationFrame(look);
              };
              look(); }""",
            ["05.txt", "07.txt"],
        )
        page.click("#open-downloads")
        said = "() => document.querySelector('#files-list').textContent"
        until(page, f"() => ({said})().includes('07.txt')")
        page.wait_for_timeout(1500)  # (it's listed again meanwhile)
        moved = "(name) => Math.max(...window.at[name]) - Math.min(...window.at[name])"
        assert page.evaluate(moved, "05.txt") <= 1  # (browsers round)
        page.evaluate("() => window.at['07.txt'].clear()")
        (site.downloads / long).write_bytes(b"0" * 1234)
        until(page, f"() => ({said})().includes('1.2')")  # (KB)
        page.wait_for_timeout(300)
        assert page.evaluate(moved, "07.txt") <= 1
        # As pictures, those out of view are as high as those in it, however many go in a row
        for button in ("[data-view='grid']", "[data-cols='1']", "[data-view='list']"):
            page.evaluate("(of) => document.querySelector(`#files-modal ${of}`).click()", button)
        page.click("#files-modal [data-view='grid']")
        until(
            page,
            """() => {
              const high = (n) => [...document.querySelectorAll('#files-list .file-tile')].at(n)
                ?.getBoundingClientRect().height;
              return Math.abs(high(-1) - high(1)) <= 1; }""",
        )
        page.context.close()
        assert not page.errors


def test_a_file_is_taken_to_be_as_high_as_its_own_windows(browser):
    """Files out of view are taken to be as high as one that's shown: of the window they're in (the
    download folder's say more of a file than those of a job whose sizes aren't known), not of the
    one shown before, by which they moved as they came into view."""
    names = [f"{i:03d}.jpg" for i in range(300)]
    items = {"done00": [Item(name, name) for name in names]}
    with serve(jobs=[gallery()], items=items, files=[f"d/{name}" for name in names]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.explorer.path', JSON.stringify('d'))")
        # (how high a file is, once it's what they're taken to be)
        height = """() => { const list = document.querySelector('#files-list');
          const row = list.querySelector('.file-row:nth-child(4)');
          const taken = Math.round(parseFloat(list.style.getPropertyValue('--file-h')));
          return row && Math.round(row.getBoundingClientRect().height) === taken && taken; }"""
        seen = []
        for opened in (".job[data-id=done00]", "#open-downloads"):
            page.click(opened)
            page.wait_for_selector("#files-list .file-row:nth-child(4)")
            seen.append(until(page, height))
            close_files(page)
        assert seen[0] != seen[1]  # (else this tells nothing)
        page.context.close()
        assert not page.errors


def test_the_sort_buttons_shown_are_a_group(browser):
    """Of the sort buttons, those that sort by nothing the files have are hidden: the others are a
    group all the same, round at both ends, in a job's window and in Downloads'."""
    items = {"done00": [Item(name, name) for name in ("a.jpg", "b.jpg")]}
    with serve(jobs=[gallery()], items=items, files=["a.txt"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        for opened, shown in ((".job[data-id=done00]", 2), ("#open-downloads", 4)):
            page.click(opened)
            page.wait_for_selector("#files-list [data-idx]")
            groups = f"JSON.stringify(({CORNERS})())"
            until(page, f"(groups) => {groups} === JSON.stringify(groups)", rounded(shown))
            close_files(page)
        page.context.close()
        assert not page.errors


def test_files_chosen_on_a_phone_leave_the_list_where_it_is(browser):
    """What's chosen is said in the footer's one line, how much there is making room for it."""
    with serve(files=[f"a file {n}.txt" for n in range(12)]) as site:
        page = open_page(browser, site.url, PHONE)
        page.click("#open-downloads")
        until(page, f"() => ({SHOWN})().startsWith('All 12 items')")
        high = "() => document.querySelector('#files-modal .modal-footer').offsetHeight"
        line = until(page, high)
        for n in range(3):
            page.check(f"#files-list [data-idx='{n}'] input")
        assert page.inner_text("#files-delete").startswith("Delete 3 files")
        assert page.is_hidden("#downloads-shown > span")
        assert page.evaluate(high) < line + 10  # (another line is 30 or more)
        page.click("#files-modal [data-select=none]")
        assert page.is_visible("#downloads-shown > span")
        page.context.close()
        assert not page.errors


def test_a_folder_on_its_way_says_so(page, site):
    """Until a folder's first listing comes, the window says it's being listed, not empty."""
    (site.downloads / "g").mkdir()
    (site.downloads / "g" / "a.bin").write_bytes(b"x")
    held = []
    page.route("**/api/files?*", lambda route: held.append(route))
    page.evaluate(OPEN_G)
    until(page, "() => !!document.querySelector('#files-none:not(.d-none) .spinner-border')")
    assert page.evaluate(NONE) == "Listing…"
    for route in held:
        route.continue_()
    page.unroute("**/api/files?*")
    until(page, f"() => Object.keys(({ROWS})()).length === 1")
    assert page.evaluate(NONE) is None


def test_deep_in_a_folder_in_the_trash(page, site):
    """In the trash: no tagline at top; each item shows its expiry ring (repeated inside folders),
    files open in the viewer without a trash button; deep in a folder there, the folders between
    are one menu, that goes to each; an empty one says so; ".." isn't purged (Delete: nothing)."""
    (site.downloads / "g" / "a" / "b" / "c").mkdir(parents=True)
    (site.downloads / "g" / "z.txt").write_text("hello from trash")
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    assert (
        page.evaluate("async () => (await fetch('api/files/g', {method: 'DELETE'})).status") == 200
    )
    # Its size, counted once it's there: the last the trash tells of it. Told with the trash shown,
    # it's listed again (its first listing, if still on its way, then old, and that one held)
    until(page, "() => document.querySelector('#files-trash').title.startsWith('Trash: 1 item, ')")
    trash, later = re.compile(r"/api/trash$"), []

    def first_alone(route):  # (those after it, polls: held, till what it said is looked at)
        later.append(route)
        if len(later) == 1:
            route.continue_()

    page.route(trash, first_alone)
    page.click("#files-trash")
    until(page, "() => document.querySelector('#files-list .trash-ring.ok')")
    via_display = "() => getComputedStyle(document.querySelector('#files-via')).display"
    assert page.evaluate(via_display) == "none"
    page.unroute(trash)
    for route in later[1:]:
        route.continue_()
    here = "() => document.querySelector('#files-path .here')?.textContent"
    page.click("#files-list [data-open]")  # (g)
    until(page, f"() => ({here})() === 'g'")
    until(page, "() => document.querySelectorAll('#files-list .trash-ring.ok').length === 2")
    page.click("#files-list [data-play]")  # (z.txt opens in viewer with Restore & Purge)
    shown = (
        "() => document.querySelector('#viewer')?.open"
        " && document.querySelector('#viewer .viewer-stage').textContent"
        ".includes('hello from trash')"
    )
    until(page, shown)
    assert page.is_visible("#viewer-restore")
    assert page.is_visible("#viewer-trash")
    assert page.text_content("#viewer-trash").strip() == "Purge"
    page.keyboard.press("Escape")
    until(page, "() => !document.querySelector('#viewer')?.open")
    for name in ("a", "b", "c"):
        page.click("#files-list [data-open]")  # (the one folder there)
        until(page, f"() => ({here})() === '{name}'")
    until(page, f"() => ({NONE})() === 'This folder is empty'")
    page.click("#files-path [data-bs-toggle]")  # (a and b)
    page.click('#files-path .dropdown-menu >> text="a"')
    until(page, f"() => ({here})() === 'a'")
    page.focus("#files-list [data-up]")
    page.keyboard.press("Delete")
    page.wait_for_timeout(300)  # (a question, asked: open by now)
    assert not page.query_selector("dialog.ask")


def test_a_folder_chosen_with_a_file_in_it_goes_as_one(page, site):
    """A search's folder and a file in it, both chosen: Delete counts the folder alone, and sends it
    alone (the file goes with it)."""
    (site.downloads / "pics").mkdir()
    (site.downloads / "pics" / "pic1.bin").write_bytes(b"x" * 3000)
    (site.downloads / "pics" / "other.bin").write_bytes(b"x" * 1000)
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    page.fill("#files-filter", "pic")
    until(page, "() => document.querySelectorAll('#files-list [data-idx] input').length === 2")
    for box in page.query_selector_all("#files-list [data-idx] input"):
        box.check()
    until(page, "() => document.querySelector('#files-delete').textContent.startsWith('Delete 1 ')")
    assert page.inner_text("#files-delete") == "Delete 1 folder \u00b7 3.9\u00a0KB"
    with page.expect_request(lambda r: r.url.endswith("/api/files/delete")) as sent:
        page.click("#files-delete")
    assert sent.value.post_data_json == {"paths": ["pics"]}
    until(page, "() => document.querySelector('#files-delete').disabled")


def test_what_is_chosen_in_the_trash_goes_back_or_for_good(browser):
    """In the trash, Restore puts what's chosen back where it was; Purge asks first, as Delete on
    one of its files does: answered no, it stays; else it's gone for good."""
    with serve(files=["a.txt", "b.txt", "g/c.txt"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        until(page, f"() => ({NAMES})().length === 3")
        page.click("#files-modal [data-select=all]")
        page.click("#files-delete")
        until(page, f"() => ({NONE})() === 'Downloads is empty'")
        page.click("#files-trash")

        def left(*names):
            until(page, f"(n) => ({NAMES})().sort().join() === n", ",".join(names))

        def choose(name):
            page.check(f"#files-list [data-idx]:has([title='{name}']) input")

        left("a.txt", "b.txt", "g")
        choose("a.txt")
        page.click("#files-restore")
        left("b.txt", "g")
        assert (site.downloads / "a.txt").is_file()
        choose("b.txt")
        page.click("#files-purge")
        page.click("dialog.ask button[value='']")
        page.wait_for_selector("dialog.ask", state="detached")
        left("b.txt", "g")
        page.click("#files-purge")
        page.click("dialog.ask .btn-danger")
        left("g")
        page.focus("#files-list [data-idx]")
        page.keyboard.press("Delete")
        page.click("dialog.ask .btn-danger")
        until(page, f"() => ({NONE})() === 'The trash is empty'")
        assert [p.name for p in site.downloads.rglob("*.txt")] == ["a.txt"]
        page.context.close()
        assert not page.errors


def test_a_folder_held_down_as_its_row_is_drawn_again_opens(browser):
    """Pressed, then drawn again before it's let go of (its size has come): it opens, as ever.
    (Its row was drawn anew, and the click went nowhere.)"""
    with serve(files=["g/a.txt"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        later = []

        def first_alone(route):  # (the folder's size isn't known yet: those after it, held)
            later.append(route)
            if len(later) == 1:
                route.continue_()

        page.route("**/api/files?*", first_alone)
        page.click("#open-downloads")
        meta = "document.querySelector('#files-list [data-open] .meta')?.textContent"
        until(page, FADED_IN)
        until(page, f"() => {meta} !== undefined")
        box = page.locator("#files-list [data-open] .name-clamp").bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        page.unroute("**/api/files?*")
        for route in later[1:]:
            route.continue_()
        until(page, f"() => {meta}.startsWith('1 file')")
        page.mouse.up()
        until(page, f"(name) => ({HERE})() === name", "g")


def test_a_row_held_down_keeps_its_place_till_its_click(page, site):
    """By size, as another grows past it: the one held down stays where it is till it's let go, and
    opens; then they're in their order."""
    (site.downloads / "a.txt").write_text("a")
    (site.downloads / "b.txt").write_text("bbbbb")
    page.click("#open-downloads")
    page.click("#files-sort [data-sort=size]")
    until(page, f"() => ({NAMES})().join() === 'b.txt,a.txt'")  # (the largest first)
    box = page.locator("#files-list [title='b.txt']").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    (site.downloads / "a.txt").write_text("a" * 9)
    for _ in range(2):  # (listed again since: the second asked for after it grew)
        with page.expect_response(lambda answer: "/api/files?" in answer.url):
            pass
    page.wait_for_timeout(100)  # (drawn, were it to be)
    assert page.evaluate(NAMES) == ["b.txt", "a.txt"]
    page.mouse.up()
    until(page, "() => document.querySelector('#viewer-name').textContent === 'b.txt'")
    page.keyboard.press("Escape")
    until(page, f"() => ({NAMES})().join() === 'a.txt,b.txt'")


def test_a_right_or_middle_click_ticks_no_box(page, site):
    """A right click on a file's row, or on its box, is for the browser's menu alone, and a middle
    one isn't a click either: nothing's chosen (WebKit took them for clicks), and a click after
    opens the file."""
    (site.downloads / "a.txt").write_text("a")
    (site.downloads / "b.txt").write_text("b")
    page.click("#open-downloads")
    until(page, f"() => ({NAMES})().join() === 'a.txt,b.txt'")
    ticked = "() => document.querySelectorAll('#files-list input:checked').length"
    for button in ("right", "middle"):
        page.click("#files-list [title='a.txt']", button=button)
        row = page.locator("#files-list .file-row", has=page.locator("[title='b.txt']"))
        row.hover()
        row.locator("input").click(button=button)
        assert page.evaluate(ticked) == 0, button
    page.click("#files-list [title='a.txt']")
    until(page, "() => document.querySelector('#viewer-name').textContent === 'a.txt'")


@pytest.mark.parametrize("thumb", ["a", "b"], ids=["the same", "another"])
def test_a_picture_on_its_way_comes_as_its_file_is_drawn_again(page, thumb):
    """Videos are drawn again as their pictures are on their way (their lengths come just before
    those; or they've grown, and have others): each has its picture all the same, and so have
    those after them. (The browser dropped its load, and its turn was never over: after three,
    no window's pictures came.)"""
    video = {"size": 1, "modified": "2026-12-31T10:00:00Z", "kind": "video", "clips": []}
    video |= {"thumb": "a", "preview": "c", "duration": None}
    held = []

    def listing(route):
        entries = [{"name": f"{n}.mp4"} | video for n in range(5)]
        route.fulfill(json={"path": "", "entries": entries, "counts": {"all": 5}})

    def pictured(route):
        if len(held) < 3:  # (as many as load at once)
            held.append(route)
        else:
            route.fulfill(body=picture("red"), content_type="image/png")

    page.route("**/api/files?*", listing)
    page.route("**/api/thumbs/**", pictured)
    page.evaluate("() => localStorage.setItem('dlui.explorer.view', '\"grid\"')")
    page.click("#open-downloads")
    until(page, "() => document.querySelectorAll('.file-tile .pic img[src]').length === 3")
    video |= {"thumb": thumb, "duration": 61}
    said = """() => [...document.querySelectorAll('.file-tile .meta')]
      .filter((el) => el.textContent.includes('1:01')).length === 5"""
    until(page, said)
    for route in held:
        route.fulfill(body=picture("red"), content_type="image/png")
    come = """(thumb) => [...document.querySelectorAll('.file-tile .pic img')]
      .filter((img) => img.naturalWidth > 0 && img.src.endsWith(`?v=${thumb}`)).length === 5"""
    until(page, come, thumb)


def test_a_file_being_downloaded_shows_its_sites_picture(page):
    """The one its download has of it, once the listing says so; its icon till then."""
    video = {"name": "a.mp4", "size": 1, "modified": "2026-12-31T10:00:00Z", "kind": "video"}
    video |= {"writing": True, "clips": [], "preview": "c", "duration": None, "thumb": None}
    page.route(
        "**/api/files?*",
        lambda r: r.fulfill(json={"path": "", "entries": [video], "counts": {"all": 1}}),
    )
    page.route(
        "**/api/jobs/one/items/3/thumb?v=s",
        lambda r: r.fulfill(body=picture("red"), content_type="image/png"),
    )
    page.evaluate("() => localStorage.setItem('dlui.explorer.view', '\"grid\"')")
    page.click("#open-downloads")
    page.wait_for_selector(".file-tile .pic > .bi")
    video |= {"thumb": "s", "download": {"job": "one", "idx": 3}}
    until(page, "() => document.querySelector('.file-tile .pic img')?.naturalWidth > 0")


def test_a_box_ticked_by_hand_goes_with_the_choice(page, site):
    """Ticked, then nothing chosen by Esc: unticked, its row drawn again in its place."""
    for name in ("a.txt", "b.txt"):
        (site.downloads / name).write_text(name)
    page.click("#open-downloads")
    until(page, f"() => ({NAMES})().length === 2")
    box = "#files-list [data-idx]:has([title='a.txt']) input"
    page.check(box)
    page.keyboard.press("Escape")
    until(page, f"() => !document.querySelector({box!r}).checked")
    assert page.is_visible("#files-modal")


def test_back_and_backspace_go_the_way_there_again(browser):
    """Back retraces each step taken in the window (into a folder, to the trash, into a folder
    there), and closes it once there are none left. Backspace goes up: out of a folder in the
    trash, then to the folder that the trash was opened from, then above that."""
    with serve(files=["g/a.txt", "g/sub/b.txt"]) as site:
        page = open_page(browser, site.url, DESKTOP)

        def at(name):
            until(page, f"(name) => ({HERE})() === name", name)

        def to_the_folder_in_the_trash():
            page.click("#open-downloads")
            at("Downloads")
            page.click("#files-list [data-open]")
            at("g")
            page.click("#files-trash")
            at("Trash")
            page.click("#files-list [data-open]")
            at("sub")

        page.evaluate("async () => (await fetch('api/files/g/sub', {method: 'DELETE'})).status")
        to_the_folder_in_the_trash()
        for name in ("Trash", "g", "Downloads"):
            page.go_back()
            at(name)
        page.go_forward()  # (to what's closed since: nothing's there, so it comes back)
        page.wait_for_timeout(400)  # (a window's time to fade out, were it closed)
        assert page.evaluate("() => history.state?.dialog") == 1
        assert page.is_visible("#files-modal")
        page.go_back()
        page.wait_for_selector("#files-modal", state="hidden")
        to_the_folder_in_the_trash()
        for name in ("Trash", "g", "Downloads", "Downloads"):
            page.keyboard.press("Backspace")
            at(name)
        assert page.is_visible("#files-modal")
        page.context.close()
        assert not page.errors


def test_a_folder_gone_back_to_is_as_it_was_left(browser):
    """However it's gone back to (Back, "..", Backspace, the title, from two folders deep too), a
    folder is as it was left: the one opened from it where it was in view, and what was searched
    for there. So is the download folder from the trash, and a folder in the trash. Opened anew, a
    folder is at its top."""
    files = [f"{n:02}/a.txt" for n in range(60)] + [f"40/s{n:02}/a.txt" for n in range(60)]
    with serve(files=files) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        until(page, FADED_IN)
        was = into(page, "40")
        page.go_back()
        stays(page, AT, was)
        was = into(page, "40")
        page.click("#files-list [data-up]")
        stays(page, AT, was)
        was = into(page, "40")
        deeper = into(page, "s30")
        page.keyboard.press("Backspace")
        stays(page, AT, deeper)
        into(page, "s30")
        page.click("#files-path .root")
        stays(page, AT, was)
        into(page, "40")
        assert page.evaluate(SCROLLED) == 0
        deeper[1] = scrolled_to(page, deeper[0])
        page.click("#files-trash")
        until(page, f"() => ({HERE})() === 'Trash'")
        page.click("#files-trash")
        stays(page, AT, deeper)
        page.keyboard.press("Backspace")
        page.fill("#files-filter", "5")
        until(page, f"() => ({NAMES})().includes('s05')")
        found = into(page, "s55")
        page.go_back()
        stays(page, AT, found)
        assert page.input_value("#files-filter") == "5"
        page.evaluate("async () => (await fetch('api/files/40', {method: 'DELETE'})).status")
        page.click("#files-trash")
        page.click("#files-list [data-open]")
        deeper = into(page, "s30")
        page.keyboard.press("Backspace")
        stays(page, AT, deeper)
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("soon", [True, False])
def test_search_keeps_the_focus_as_a_folder_comes(browser, soon):
    """A folder gone back to, and Search tapped while it's on its way (typed in, or not yet): as it
    comes, Search has the focus still, for what's typed next; what's found is shown from its top."""
    with serve(files=[f"{n:02}/a.txt" for n in range(60)]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        until(page, FADED_IN)
        into(page, "40")
        page.evaluate("() => document.activeElement.blur()")  # (a button tapped, in Safari)
        late = []  # (its first listing alone)
        page.route(
            lambda url: url.endswith("/api/files?path="),
            lambda route: route.continue_() if late else late.append(route),
        )
        page.keyboard.press("Backspace")
        page.focus("#files-filter")
        if soon:
            page.keyboard.type("0")
        while not late:
            page.wait_for_timeout(20)
        late[0].continue_()
        if not soon:
            until(page, f"() => ({HERE})() === 'Downloads'")
            page.keyboard.type("0")
        # (00 to 09, 10, 20…)
        until(page, f"() => ({NAMES})().length === 15 && ({SCROLLED})() === 0")
        page.keyboard.type("4")
        until(page, f"() => ({NAMES})().join() === '04'")
        page.context.close()
        assert not page.errors


# The names drawn in the window from now on (and "-", for a job's files that can't be listed)
SEEN = f"""() => {{ const list = document.querySelector('#files-list'); window.seen = new Set();
  new MutationObserver(() => {{ ({NAMES})().forEach((name) => window.seen.add(name));
    if (list.textContent.includes("cannot be listed")) window.seen.add('-'); }})
  .observe(list, {{ childList: true, subtree: true, characterData: true }}); }}"""


def test_the_viewer_over_many_files_looks_at_none_of_them(browser):
    """A file shown over a folder of hundreds, and the focus moving on in the viewer: none of the
    folder's files is looked at for that (Bootstrap, which keeps the focus in its window, looked at
    each for one to give it to: with 10,000 files, the viewer was a minute in coming)."""
    names = [f"{n:03d}.txt" for n in range(300)]
    with serve(files=names) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        page.wait_for_selector("#files-list [data-idx]")
        until(page, FADED_IN)
        page.evaluate("""() => { window.looked = 0; const real = Element.prototype.getClientRects;
          Element.prototype.getClientRects = function () {
            if (this.closest('#files-list')) window.looked += 1;
            return real.call(this); }; }""")
        page.click("#files-list [data-idx]:has([title='001.txt']) .name-clamp")
        until(page, "() => document.querySelector('#viewer-name').textContent === '001.txt'")
        inside = "() => document.querySelector('#viewer').contains(document.activeElement)"
        for _ in range(3):
            until(page, inside)
            page.keyboard.press("Tab")
        assert page.evaluate("() => window.looked") == 0
        # Closed, the list is at the file shown last, however far down it that is
        for n in range(2, 61):
            page.click("#viewer [data-go='1']")
            until(
                page,
                "(n) => document.querySelector('#viewer-name').textContent === n",
                f"{n:03d}.txt",
            )
        page.keyboard.press("Escape")
        until(page, "() => !document.querySelector('#viewer').open")
        until(
            page,
            """() => { const el = document.activeElement.closest('#files-list [data-idx]');
              if (!el?.textContent.includes('060.txt')) return false;
              const box = document.querySelector('#files-modal .modal-body');
              const [its, view] = [el, box].map((one) => one.getBoundingClientRect());
              return its.top >= view.top && its.bottom <= view.bottom; }""",
        )
        page.context.close()
        assert not page.errors


def song(name: str, seconds: int) -> tuple[bytes, int, int]:
    """A silent song, as many bytes each second: a WAV, its length said first; or Opus in an MP4,
    its index last. With where its sound begins, and how many bytes a second of it is."""
    if name.endswith(".wav"):
        second = 48_000 * 4  # (16 bits, stereo)
        size = seconds * second
        head = struct.pack("<4sI4s", b"RIFF", size + 36, b"WAVE")
        head += struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 2, 48_000, second, 4, 16)
        return head + struct.pack("<4sI", b"data", size) + bytes(size), 44, second
    with tempfile.TemporaryDirectory() as tmp:
        argv = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"anullsrc=d={seconds}"]
        argv += ["-c:a", "libopus", "-b:a", "128k", "-vbr", "off", "-movflags", "-faststart"]
        subprocess.run([*argv, f"{tmp}/song.mp4"], check=True)
        data = Path(tmp, "song.mp4").read_bytes()
    return data, data.index(b"mdat") + 4, 16_000


@pytest.mark.parametrize("name", ["song.wav", "song.m4a"])
def test_a_song_still_downloading_plays_on_as_more_comes(browser, name):
    """A song (as a video) opened as it downloads plays as far as it's there: jumped past that,
    it's back where it was; at that end it waits, and goes on by itself once there's more. Then
    it's jumped around in, as it's still coming: a WAV as big as it was as it was opened (Chrome
    gives up on a file that's another size from one part to the next); an MP4 that needs its end,
    fetched ahead, as big as it's to be. (Its download paused meanwhile, it only waits.)"""
    if WEBKIT:
        pytest.skip("Playwright's WebKit plays by GStreamer, not as Safari does")
    data, start, second = song(name, 300)
    # (Chrome plays it by whole blocks of 32 KB; curl keeps its last 4 KB till there's more)
    there = (start + 200 * second) // 32768 * 32768 + 4096
    download = """(url) => fetch('api/jobs', { method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ url, tool: 'curl' }) })
      .then((r) => r.json()).then(([job]) => job.id)"""
    is_there = """([name, size]) => fetch(`api/files/127.0.0.1/${name}`, { method: 'HEAD' })
      .then(({ headers }) => headers.get('cache-control') === 'no-store'
        && headers.get('content-length') > size)"""
    view = """(name) => import('./js/viewer.js').then((m) => m.openViewer(
      [{ name, src: `/files/127.0.0.1/${name}`, partial: true }], 0, () => {}))"""
    plays = """([start, end]) => { const song = document.querySelector('#viewer audio');
      return song && !song.paused && !song.seeking && !song.error && !song.ended
        && song.currentTime > start && song.currentTime < end; }"""
    waits = """() => { const song = document.querySelector('#viewer audio');
      return song.currentTime > 198 && (song.ended || song.readyState < 3); }"""
    jump = "(to) => { document.querySelector('#viewer audio').currentTime = to; }"
    act = "([id, what]) => fetch(`api/jobs/${id}/${what}`, { method: 'POST' }).then((r) => r.ok)"
    with FileServer() as files, serve() as site:
        files.given[f"/{name}"] = data
        page = open_page(browser, site.url, DESKTOP)
        job = page.evaluate(download, files.url(f"/{name}?pause={there}"))
        until(page, is_there, [name, there - 65536], timeout=15_000)  # (curl keeps some a while)
        page.evaluate(view, name)
        until(page, plays, [0.3, 5])
        page.evaluate(jump, 290)
        until(page, plays, [0.3, 10])
        page.evaluate(jump, 196)
        until(page, waits, timeout=15_000)
        if name == "song.m4a":
            assert page.evaluate(act, [job, "pause"])
            until(page, "() => !!document.querySelector('#viewer audio').error")
        files.held.set()
        if name == "song.m4a":
            assert page.evaluate(act, [job, "resume"])
        until(page, plays, [200.3, 210], timeout=15_000)
        for to in (150, 20, 190):
            page.evaluate(jump, to)
            until(page, plays, [to + 0.3, to + 5])
        page.context.close()
        assert not page.errors


def test_a_jobs_undo_in_the_download_folders_window(browser):
    """A job's file moved to the trash from the viewer, its Undo tapped once the window shows the
    download folder: put back, the download folder shown as it was (not the job's files)."""
    job = gallery(status="completed")
    listed = [Item("a", "a.txt", done=True), Item("b", "b.txt", selected=False)]
    with serve(jobs=[job], items={"done00": listed}) as site:
        (site.downloads / "a.txt").write_text("a")
        (site.downloads / "x").mkdir()
        page = open_page(browser, site.url, DESKTOP)
        page.wait_for_selector(".job[data-id=done00]")  # (there's nothing to open before it's in)
        page.evaluate("() => import('./js/jobfiles.js').then((m) => m.openFiles('done00'))")
        page.wait_for_selector("#files-list [data-play]")
        page.focus("#files-list [data-play]")  # (a downloaded file's box can't be ticked: no click)
        page.keyboard.press("Enter")
        page.click("#viewer .viewer-delete")
        until(page, "() => document.querySelector('#viewer-name').textContent === 'b.txt'")
        page.keyboard.press("Escape")
        until(page, "() => !document.querySelector('#viewer').open")
        close_files(page)
        page.click("#open-downloads")
        until(page, f"() => ({NAMES})().length")
        page.evaluate(SEEN)
        page.click("#toasts [aria-label=Undo]")
        for _ in range(50):
            if (site.downloads / "a.txt").is_file():
                break
            page.wait_for_timeout(50)
        page.wait_for_timeout(500)  # (as the job's files would be drawn)
        assert set(page.evaluate("() => [...window.seen]")) <= {"x", "a.txt"}
        page.context.close()
        assert not page.errors


def test_a_late_answer_leaves_what_is_shown_by_then_alone(browser):
    """What a window asked for, answered once another is shown: a purge leaves a job's choice as it
    is; a job's Save holds up no other job's, and closes nothing else; a file downloaded now (⚡)
    chooses none in the download folder."""
    jobs = [gallery(0), gallery(1)]
    listed = {job.id: [Item(str(n), f"{n}.jpg") for n in range(3)] for job in jobs}
    with serve(jobs=jobs, items=listed) as site:
        for n in range(4):
            (site.downloads / f"{n}.txt").write_text("x")
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("""() => { const modal = document.querySelector('#files-modal');
          modal.addEventListener('shown.bs.modal', () => { window.faded_in = true; });
          modal.addEventListener('hide.bs.modal', () => { window.faded_in = false; }); }""")
        late = []  # requests, not answered yet

        def ask(path, *clicks):
            page.route(f"**/api/{path}", lambda route: late.append(route), times=1)
            with page.expect_request(f"**/api/{path}"):
                for click in clicks:
                    page.click(click)

        def show(button):
            if page.is_visible("#files-modal"):
                page.click("#files-modal .btn-close")
            page.click(button)  # (faded in: till then, Bootstrap's don't close)
            until(page, f"() => window.faded_in && ({NAMES})().length === 3")

        def answer():
            while late:
                late.pop().fulfill(json={"failed": []})
            page.wait_for_timeout(200)

        page.evaluate("async () => (await fetch('api/files/3.txt', {method: 'DELETE'})).status")
        show("#open-downloads")
        page.click("#files-trash")
        page.check("#files-list [data-idx] input")
        ask("trash/purge", "#files-purge", "dialog.ask .btn-danger")
        show(".job[data-id=done00]")
        answer()
        page.uncheck("#files-list [data-idx='0'] input")
        assert page.inner_text("#files-save") == "Save 2 files"
        ask("jobs/done00/items/1/now", "#files-list [data-idx='1'] [data-now]")
        ask("jobs/done00/items", "#files-save")
        show(".job[data-id=done01]")
        page.uncheck("#files-list [data-idx='0'] input")
        with page.expect_request("**/api/jobs/done01/items"):
            page.click("#files-save")
        page.wait_for_selector("#files-modal", state="hidden")  # (by its own answer)
        show("#open-downloads")
        answer()
        assert page.is_visible("#files-modal.show") and page.is_disabled("#files-delete")
        page.context.close()
        assert not page.errors


# The window's all there: faded in
OPENED = """() => document.querySelector('#files-modal.show')
  && !document.querySelector('#files-modal .modal-dialog').getAnimations().length"""


def test_search_keeps_the_focus_as_its_window_opens(page):
    """Tapped while the window's still fading in, Search has the focus once it's open too (what was
    typed next was lost); else the window has it, for keys."""
    focused = "() => document.activeElement.id"
    page.click("#open-downloads")
    page.wait_for_selector("#files-filter")  # (there, if hardly to be seen yet)
    page.focus("#files-filter")
    until(page, OPENED)
    page.wait_for_timeout(300)
    assert page.evaluate(focused) == "files-filter"
    page.keyboard.press("Escape")
    page.wait_for_selector("#files-modal", state="hidden")
    page.click("#open-downloads")
    until(page, f"() => ({focused})() === 'files-modal'")


def test_downloads_opened_again_show_what_they_were(browser):
    """The download folder's files, as its window is opened again: as they were listed last, at
    once, however long the server takes; then as they are."""
    names = "() => [...document.querySelectorAll('#files-list [data-idx]')].map((e) => e.innerText)"
    with serve(files=["a.txt", "b.txt"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        until(page, f"() => ({names})().length === 2")
        until(page, OPENED)
        page.keyboard.press("Escape")
        page.wait_for_selector("#files-modal", state="hidden")
        (site.downloads / "c.txt").write_text("x")
        held = []
        page.route("**/api/files?*", held.append)
        page.click("#open-downloads")
        page.wait_for_selector("#files-list [data-idx] >> text=b.txt")
        assert len(page.evaluate(names)) == 2 and page.is_hidden("#files-none")
        held[0].continue_()
        page.unroute("**/api/files?*")
        until(page, f"() => ({names})().length === 3")
        page.context.close()
        assert not page.errors


def has(page, text: str, *names: str) -> None:
    """The file window's open, its Search with that text, and shows those files alone."""
    until(page, FADED_IN)
    until(page, SEARCHED, [text, names])


def reopen(page, button: str = "#open-downloads") -> None:
    """The file window closed, and opened again."""
    close_files(page)
    page.click(button)


def test_a_window_opened_again_has_what_was_searched_for_there(browser):
    """As its order is, what was typed in a window's Search last is there as it's opened again, the
    page loaded anew too, or the window closed by Esc in it (a browser would empty it), and what it
    finds alone is shown: in the trash's list, in Duplicates, and in Downloads, in the folder it was
    at, each its own. Another folder opened has none, in Downloads (opened there next) and in the
    trash (its list, gone back to, has its own); nor has the one above a folder that's gone."""
    files = ["d/cat.txt", "d/cats/tom.txt", "d/dog.txt", "old/a.txt", "older.txt"]
    with serve(files=files) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.explorer.path', '\"d\"')")
        for path in ("old", "older.txt"):
            page.evaluate("(path) => fetch(`api/files/${path}`, { method: 'DELETE' })", path)
        page.click("#open-downloads")
        has(page, "", "cat.txt", "cats", "dog.txt")
        page.fill("#files-filter", "cat")
        page.click("#files-trash")
        has(page, "", "old", "older.txt")
        page.fill("#files-filter", "old")
        page.click("#files-list [title='old']")
        has(page, "", "a.txt")
        page.fill("#files-filter", "a")
        page.click("#files-path [title='Trash']")
        has(page, "old", "old", "older.txt")
        page.click("#files-trash")
        has(page, "cat", "cat.txt", "cats")
        reopen(page, "#open-dupes")
        has(page, "")
        page.fill("#files-filter", "moon")
        page.reload()
        page.click("#open-dupes")
        has(page, "moon")
        reopen(page)
        has(page, "cat", "cat.txt", "cats")
        page.press("#files-filter", "Escape")
        page.wait_for_selector("#files-modal", state="hidden")
        page.click("#open-downloads")
        has(page, "cat", "cat.txt", "cats")
        page.click("#files-trash")
        has(page, "old", "old", "older.txt")
        page.click("#files-trash")
        page.click("#files-list [title='cats']")
        has(page, "", "tom.txt")
        reopen(page)
        has(page, "", "tom.txt")
        page.fill("#files-filter", "to")
        close_files(page)
        page.wait_for_selector(".modal-backdrop", state="detached")  # (closed: it lists no more)
        shutil.rmtree(site.downloads / "d" / "cats")
        page.click("#open-downloads")
        has(page, "", "cat.txt", "dog.txt")
        reopen(page)
        has(page, "", "cat.txt", "dog.txt")
        page.context.close()
        assert not page.errors


def test_a_downloads_folder_has_a_search_of_its_own(browser):
    """What was typed in Search over a download's folder last is there as that folder's opened from
    its card again, the page loaded anew too, whatever folder was opened from there since (what's
    typed in one that isn't its isn't its): not over another download's, nor in Downloads opened by
    itself, which has its own. Typed there before the page knows its downloads, theirs stay."""
    jobs = [finished_job(0), finished_job(1)]
    for job, folder in zip(jobs, ("one", "two"), strict=True):
        job.files = [f"{folder}/{name}.bin" for name in ("cat", "dog")]
    cards = [f".job[data-id={job.id}] .job-open" for job in jobs]
    with serve(jobs=jobs, files=[path for job in jobs for path in job.files]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(cards[0])
        has(page, "", "cat.bin", "dog.bin")
        page.fill("#files-filter", "cat")
        reopen(page, cards[1])
        has(page, "", "cat.bin", "dog.bin")
        page.fill("#files-filter", "dog")
        reopen(page)
        has(page, "", "one", "two")
        page.fill("#files-filter", "tw")
        page.reload()
        page.click(cards[0])
        has(page, "cat", "cat.bin")
        page.keyboard.press("Alt+ArrowUp")
        has(page, "", "one", "two")
        page.fill("#files-filter", "one")
        page.click("#files-trash")
        has(page, "")
        page.click("#files-trash")
        has(page, "one", "one")
        reopen(page, cards[0])
        has(page, "cat", "cat.bin")
        page.fill("#files-filter", "")
        reopen(page, cards[1])
        has(page, "dog", "dog.bin")
        reopen(page, cards[0])
        has(page, "", "cat.bin", "dog.bin")
        page.route("**/api/events", lambda route: None)  # (its downloads aren't here yet)
        page.reload()
        page.click("#open-downloads")
        has(page, "tw", "two")
        page.fill("#files-filter", "on")
        page.unroute("**/api/events")
        page.reload()
        page.click(cards[1])
        has(page, "dog", "dog.bin")
        page.context.close()
        assert not page.errors


def test_hidden_items_and_partial_files_are_shown_by_their_eyes(page, site):
    """Hidden items and the tools' partial files are left out till their eyes show them (in every
    folder, from then on): the eyes' button says how many are shown of how many, each eye how many
    are of its kind, and the eye before it shows them all, greyed out while nothing's hidden. A
    partial file still being written can't be chosen; one left over can, and goes to the trash."""
    (site.downloads / "a.txt").write_text("a")
    (site.downloads / ".hidden.txt").write_text("h")
    (site.downloads / "old.mp4.part").write_text("o")
    long_ago = time.time() - 3600
    os.utime(site.downloads / "old.mp4.part", (long_ago, long_ago))
    (site.downloads / "new.mp4.part").write_text("n")  # (just written: being written)
    page.click("#open-downloads")
    until(page, f"() => ({SHOWN})() === '1 of 4 shown · 1\u00a0B'")
    assert page.evaluate(NAMES) == ["a.txt"]
    assert page.is_enabled("#downloads-show-all")
    page.click("#downloads-shown")
    counts = [page.inner_text(f"#downloads-{kind}-count") for kind in ("hidden", "partial")]
    assert counts == ["1", "2"]
    page.click("#downloads-show-hidden")
    until(page, f"() => ({SHOWN})() === '2 of 4 shown · 2\u00a0B'")
    assert page.evaluate(NAMES) == [".hidden.txt", "a.txt"]
    assert page.evaluate("() => localStorage.getItem('dlui.explorer.show-hidden')") == "true"
    page.click("#downloads-show-all")
    until(page, f"() => ({SHOWN})() === 'All 4 items · 4\u00a0B'")
    assert page.evaluate(NAMES) == [".hidden.txt", "a.txt", "new.mp4.part", "old.mp4.part"]
    assert page.is_disabled("#downloads-show-all")
    assert page.is_disabled("#files-list .file-row:has-text('new.mp4.part') input")
    page.check("#files-list .file-row:has-text('old.mp4.part') input")
    with page.expect_request(lambda r: r.url.endswith("/api/files/delete")) as sent:
        page.click("#files-delete")
    assert sent.value.post_data_json == {"paths": ["old.mp4.part"], "partial": True}
    until(page, f"() => ({NAMES})().length === 3")
    assert not (site.downloads / "old.mp4.part").exists()
    assert (site.downloads / "new.mp4.part").exists()
