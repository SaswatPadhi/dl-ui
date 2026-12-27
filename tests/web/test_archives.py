"""Archives in the Downloads window, in a browser: opened as folders, looked through and shown from
where they are, nothing in them to choose or delete; one with a password, one with a part missing,
one still downloading; and a job's, opened from its files and left for them again."""

from __future__ import annotations

import re

from dlui.downloaders import Item
from tests.support.archives import pack, rar
from tests.support.servers import picture
from tests.web.conftest import (
    AT,
    DESKTOP,
    FADED_IN,
    NAMES,
    SEARCHED,
    WEBKIT,
    Hand,
    close_files,
    gallery,
    open_page,
    scrolled_to,
    serve,
    stays,
    until,
)

NONE = """() => { const none = document.querySelector('#files-none');
  return none.classList.contains('d-none') ? null : none.textContent; }"""
SHOWS = f"(names) => JSON.stringify(({NAMES})()) === JSON.stringify(names)"
LACKS = """() => { const el = document.querySelector('#files-cut');
  return el.checkVisibility() && el.textContent.trim(); }"""
# What would choose or delete something in the window: those shown
CHANGES = """() => ['[aria-label="Select"]', '#files-trash', '#files-delete', '.form-check-input']
  .filter((sel) => document.querySelector(`#files-modal ${sel}`)?.checkVisibility()).length"""
VIEWED = "() => document.querySelector('.viewer-text')?.textContent"


def opened(page, name: str) -> None:
    page.click(f"#files-list [title='{name}']")


def test_an_archive_opens_as_a_folder_does(page, site):
    """Its folders and files, searched and shown as others are, with no box to tick, no Delete and
    no trash, nor in the viewer; and out of it again, they're there."""
    files = {"Day 1/a.png": picture("red"), "Day 1/b.txt": b"hello", "c.txt": b"bye"}
    pack(site.downloads / "trip.7z", files)
    (site.downloads / "z.txt").write_text("z")
    asked = []
    page.on("request", lambda request: asked.append((request.method, request.url)))
    page.click("#open-downloads")
    until(page, SHOWS, ["trip.7z", "z.txt"])
    until(page, CHANGES)
    opened(page, "trip.7z")
    until(page, SHOWS, ["Day 1", "c.txt"])
    assert not page.evaluate(CHANGES)
    opened(page, "c.txt")
    until(page, f"() => ({VIEWED})() === 'bye'")
    assert not page.is_visible(".viewer-delete")
    page.keyboard.press("Delete")  # (nor by its key)
    page.keyboard.press("Escape")
    page.wait_for_selector("#viewer", state="hidden")
    page.keyboard.press("Delete")  # (nor the file that has the focus)
    page.fill("#files-filter", "b.t")
    until(page, SHOWS, ["b.txt"])
    page.fill("#files-filter", "")
    until(page, SHOWS, ["Day 1", "c.txt"])
    opened(page, "Day 1")
    until(page, SHOWS, ["a.png", "b.txt"])
    page.click("#files-modal [data-view=grid]")
    until(page, "() => document.querySelector('#files-list .pic img')?.naturalWidth > 0")
    page.click("#files-modal [data-view=list]")
    page.click("#files-list [data-up]")
    until(page, SHOWS, ["Day 1", "c.txt"])
    page.click("#files-list [data-up]")
    until(page, SHOWS, ["trip.7z", "z.txt"])
    assert page.evaluate(CHANGES)
    assert {method for method, _ in asked} == {"GET", "HEAD"}  # (nothing to be deleted)


def test_an_archive_with_a_password_asks_for_it(page, site):
    """The wrong one says so, and is typed over; the right one opens it, and it isn't asked for
    again, till dl-ui's started anew."""
    pack(site.downloads / "locked.7z", {"a.txt": b"a"}, "-psecret", "-mhe=on")
    page.click("#open-downloads")
    until(page, SHOWS, ["locked.7z"])
    opened(page, "locked.7z")
    page.wait_for_selector("#files-none input")
    page.fill("#files-none input", "wrong")
    page.keyboard.press("Enter")
    until(page, f"() => ({NONE})()?.includes('Wrong password')")
    page.keyboard.type("secret")
    page.keyboard.press("Enter")
    until(page, SHOWS, ["a.txt"])
    page.click("#files-list [data-up]")
    until(page, SHOWS, ["locked.7z"])
    opened(page, "locked.7z")
    until(page, SHOWS, ["a.txt"])


def test_an_archive_says_which_part_is_missing(page, site):
    """Of one in volumes: what's in those that are there, and which one isn't; or that alone, where
    nothing's to be had without it."""
    files = {"a.txt": b"a" * 3000, "b.txt": b"b" * 9000}
    rar(site.downloads / "set.rar", files, volume=5000)
    (site.downloads / "set.part2.rar").unlink()
    pack(site.downloads / "split.7z", {"c.bin": bytes(range(256)) * 40}, "-mx0", "-v4k")
    (site.downloads / "split.7z.002").unlink()
    page.click("#open-downloads")
    until(page, SHOWS, ["set.part1.rar", "set.part3.rar", "split.7z.001", "split.7z.003"])
    opened(page, "set.part1.rar")
    until(page, f"() => ({LACKS})() === 'set.part2.rar is missing'")
    assert "a.txt" in page.evaluate(NAMES)
    page.click("#files-list [data-up]")
    until(page, f"() => ({LACKS})() === false")
    opened(page, "split.7z.001")
    until(page, f"() => ({NONE})() === 'split.7z.002 is missing'")


def test_what_isnt_downloaded_yet_of_an_archive_is_faint(page, site):
    """A file further on than an archive still downloading is there, by its name, but doesn't
    open."""
    (site.downloads / "coming.zip").write_text("x")
    entry = {"size": 5, "modified": None, "saved": None, "kind": "text"}
    listed = {
        "path": "coming.zip",
        "entries": [{"name": "a.txt", **entry}, {"name": "b.txt", **entry, "later": True}],
        "counts": {"all": 2, "hidden": 0, "partial": 0},
        "archive": {"path": "coming.zip"},
    }
    page.route(re.compile(r"/api/files\?path=coming"), lambda route: route.fulfill(json=listed))
    page.click("#open-downloads")
    until(page, SHOWS, ["coming.zip"])
    opened(page, "coming.zip")
    until(page, SHOWS, ["a.txt", "b.txt"])
    assert page.locator("#files-list .later .name-clamp").all_text_contents() == ["b.txt"]
    opened(page, "b.txt")
    assert not page.is_visible("#viewer")


def test_what_an_archive_says_is_only_text(page, site):
    """A file's name may be markup: shown as it is, and no more."""
    pack(site.downloads / "odd.zip", {"<img src=x onerror=alert(1)>.txt": b"x"})
    page.click("#open-downloads")
    until(page, SHOWS, ["odd.zip"])
    opened(page, "odd.zip")
    until(page, SHOWS, ["<img src=x onerror=alert(1)>.txt"])
    assert not page.locator("#files-list img[src='x']").count()


def test_a_jobs_archive_opens_and_back_is_the_job_as_it_was(browser, tmp_path):
    """An archive in a job's files, tapped, opens where it is in the download folder; Back is the
    job's files, with what was chosen and searched for there, and the archive where it was in view.
    The download folder opens next where it was, with what was searched for there."""
    items = [Item(f"g/{n:02}", f"{n:02}.jpg", size=9, selected=True) for n in range(60)]
    items[40] = Item("g/40", "40.zip", size=9, done=True, selected=True, path="g/40.zip")
    job = gallery()
    packed = pack(tmp_path / "x.zip", {"in.txt": b"in"}).read_bytes()
    with serve(jobs=[job], items={job.id: items}, kept={"g/40.zip": packed, "h/z": b"z"}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        until(page, SHOWS, ["g", "h"])
        opened(page, "h")
        until(page, SHOWS, ["z"])
        page.fill("#files-filter", "z")
        close_files(page)
        page.click("[data-open=files]")
        until(page, "() => document.querySelectorAll('#files-list .file-row').length > 9")
        until(page, FADED_IN)
        page.uncheck("#files-list [data-idx='2'] input")
        page.fill("#files-filter", ".")
        zipped = "#files-list [data-idx='40']"
        top = scrolled_to(page, zipped)
        page.click(f"{zipped} .name-clamp", force=True)  # (its box can't be ticked: "disabled")
        until(page, SHOWS, ["in.txt"])
        assert page.evaluate("() => document.querySelector('#files-filter').value") == ""
        if WEBKIT:  # (its Back is a script's)
            page.go_back()
        else:
            Hand(page).back()
        stays(page, AT, [zipped, top])
        assert page.evaluate("() => document.querySelector('#files-filter').value") == "."
        scrolled_to(page, "#files-list [data-idx='2']")
        assert not page.is_checked("#files-list [data-idx='2'] input")
        page.evaluate("() => import('./js/downloads.js').then((m) => m.openDownloads())")
        until(page, SEARCHED, ["z", ["z"]])
        assert not page.errors
        page.context.close()
