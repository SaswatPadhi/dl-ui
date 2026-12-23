"""The files window, in a browser: what an empty folder shows, and a download's files all hidden."""

from __future__ import annotations

from dlui.downloaders import Item
from dlui.store import Job
from tests.web.conftest import DESKTOP, NOWHERE, open_page, serve, until

COUNT = "() => document.querySelector('#files-count').textContent"
NONE = """() => { const none = document.querySelector('#files-none');
  return none.classList.contains('d-none') ? null : none.textContent; }"""
SORTS = "() => document.querySelector('#files-sort').checkVisibility()"


def test_an_empty_folder_counts_0_items(page, site):
    """An empty folder of the download folder's: its count says 0 items, with nothing under "..";
    the download folder itself, empty, says so (there's no ".." there), as the trash does. None has
    the order's buttons, with nothing to sort; a search that finds nothing keeps them."""
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    until(page, f"() => ({COUNT})() === '0 items'")
    assert page.evaluate(NONE) == "This folder is empty."
    assert not page.evaluate(SORTS)
    (site.downloads / "nothing").mkdir()
    until(page, f"() => ({COUNT})() === '1 item'")  # (listed again every second)
    assert page.evaluate(NONE) is None
    assert page.evaluate(SORTS)
    page.fill("#files-filter", "zzz")
    until(page, f"() => ({NONE})() === 'No names match.'")
    assert page.evaluate(SORTS)
    page.fill("#files-filter", "")
    until(page, f"() => ({NONE})() === null")
    page.click("#files-list [data-open]")
    page.wait_for_selector("#files-list [data-up]")
    until(page, f"() => ({COUNT})() === '0 items'")
    assert page.evaluate(NONE) is None  # (the count says it: ".." alone)
    assert not page.evaluate(SORTS)
    page.click("#files-trash")
    until(page, f"() => ({NONE})() === 'The trash is empty.'")
    assert page.evaluate(COUNT) == ""
    assert not page.evaluate(SORTS)


def test_a_downloads_files_every_one_hidden(browser):
    """A download's files, every one hidden by the eyes: "No files to show.", and Show all (how
    many, the eyes' button says: "0 of 3 shown"); shown all, they're there again."""
    job = Job("album01", NOWHERE.format("album"), "gallerydl", "gallerydl", status="paused")
    files = [Item(f"f{n}", f"{n}.jpg", 1000 * (n + 1), idx=n, selected=n != 2) for n in range(3)]
    with serve(jobs=[job], files={job.id: files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click('#jobs .job[data-id="album01"] .job-open')
        page.wait_for_selector("#files-list input")
        page.click("#files-shown")
        for kind in ("selected", "unselected"):  # (every file is one or the other)
            page.click(f"#files-show-{kind}")
        until(page, f"() => ({NONE})() !== null")
        assert page.evaluate(NONE) == "No files to show. Show all"
        assert page.inner_text("#files-shown").strip() == "0 of 3 shown"
        page.click("#files-shown")  # (the menu closed: it's over the files)
        page.click("#files-none [data-show-all]")
        until(page, f"() => ({NONE})() === null")
        assert page.inner_text("#files-shown").strip() == "All 3 files"
        page.context.close()
        assert not page.errors
